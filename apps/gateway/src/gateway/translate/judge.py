"""Decisions over a yes/no chat model: the judge adapter (ADR 0100).

A native decision API (Cortecs, Melious, Eden AI) answers typed questions with
calibrated probabilities. An OpenAI-compatible server such as vLLM has no such
route, but a *judge* model (IBM Granite Guardian, Qwen3Guard and the like) does
the same job through chat completions: it is trained to answer one question
about a text with ``yes`` or ``no``, and the probability it puts on those two
tokens is the calibration. This module turns a ``predicate`` question into one
chat completion in the model's own judging format, with ``logprobs``, and the
two token probabilities into the number the decision route returns.

**What is asked.** Only ``predicate`` questions: they are the question a judge
is trained on. ``choice`` and ``score`` need a distribution over options, which
a yes/no token pair does not give, so they are refused with a 400 naming the
type (before anything is reserved), like any question without a counterpart in
``translate.decisions``.

**Which format.** Vendor knowledge, chosen by the upstream model's name, the way
Mistral's live models are told from its batch ones: a name containing
``granite-guardian-4`` gets Granite Guardian 4.x's documented block (criteria
and scoring schema appended as the last user message, ``<no-think>`` mode); any
other model gets a plain "answer yes or no" prompt. Nothing is configured: a
model opts in by being of kind ``decision`` on an OpenAI-compatible provider.

**The probability.** The ``yes`` or ``no`` that is the answer (after
``<score>`` for Granite, whose answer is ``<think></think><score> yes </score>``)
and its ``top_logprobs``: P(yes) = sum of the probability of every variant of
"yes" (``yes``, `` Yes``, ``YES``) divided by that sum plus the same for "no".
Normalising over the two means a model that spreads mass elsewhere still gives a
number in [0, 1] that reads as "yes against no". An answer whose top tokens hold
neither word is a ``refusal`` for that question, not a guess. What a model writes
while it thinks is not its answer: a server that returns the thinking apart still
lists its tokens first, and "I need respond one word yes/no" would read as a yes.

**Metering.** One chat completion per question; the usage of all of them is
summed into the ``input_tokens`` / ``output_tokens`` the decision route reads,
so the ledger counts exactly what the server processed.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any

from gateway.errors import BadRequestError

#: Enough for Granite's ``<think>\n</think>\n<score> yes </score>`` and nothing
#: that could ramble: the answer is one word.
MAX_TOKENS = 24
#: vLLM's cap on ``top_logprobs`` is 20 by default; 20 covers every spelling of
#: the two words that matter.
TOP_LOGPROBS = 20
#: What one question's prompt costs beyond the text and the criteria (the
#: judging block of Granite Guardian is about 120 tokens), for the reservation.
PROMPT_OVERHEAD_TOKENS = 160

_NO_THINK = (
    "<no-think>As a judge agent, assess whether the provided text meets the given "
    "judging criteria using all available information, including conversations, "
    "documents, and tools. Provide your score immediately without explanation. "
    "Output empty <think>\n</think> tags followed by your score in <score></score> tags."
)
_PROMPT_SCHEMA = "If the last user's text meets the criteria, return 'yes'; otherwise, return 'no'."
_RESPONSE_SCHEMA = (
    "If the last assistant's text meets the criteria, return 'yes'; otherwise, return 'no'."
)

_GRANITE_4 = re.compile(r"granite[-_ ]?guardian[-_ ]?4", re.IGNORECASE)
_ONLY_THINKING = (
    "the model gave no answer apart from its thinking; use a model, or a reasoning "
    "parser on its server, that answers yes or no at once."
)
_NEITHER = "the model's answer held neither yes nor no, or more than that one word."
_THINK_OPEN = re.compile(r"<think>|\[THINK\]", re.IGNORECASE)
_THINK_CLOSE = re.compile(r"</think>|\[/THINK\]", re.IGNORECASE)
_VERDICT_WORD = r"(?P<word>\b(?:yes|no|true|false)\b)"
#: Punctuation, markup and special tokens such as ``</s>`` may stand around the word.
_AROUND = r"(?:<[^<>]*>|[\W_])*"
_PLAIN_VERDICT = re.compile(
    rf"{_AROUND}(?:answer{_AROUND})?{_VERDICT_WORD}{_AROUND}", re.IGNORECASE
)
_GRANITE_VERDICT = re.compile(rf"<score>\s*{_VERDICT_WORD}\s*(?:</score>|$)", re.IGNORECASE)
_YES = {"yes", "true"}
_NO = {"no", "false"}


@dataclass(frozen=True, slots=True)
class Judgement:
    """One question's outcome: a probability, or why there is none."""

    probability: float | None
    refusal: str | None = None


def format_of(upstream_model: str) -> str:
    """``"granite4"`` or ``"plain"``: the judging format for this model name."""
    return "granite4" if _GRANITE_4.search(upstream_model or "") else "plain"


def _text_of(content: Any) -> str:
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text", "")) if isinstance(part, dict) else str(part) for part in content
        )
    return "" if content is None else str(content)


def conversation(value: Any) -> list[dict[str, str]]:
    """The decision ``input`` (a string, or messages) as plain chat messages."""
    if isinstance(value, str):
        return [{"role": "user", "content": value}]
    messages: list[dict[str, str]] = []
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                role = item.get("role")
                role = role if role in ("system", "user", "assistant") else "user"
                messages.append({"role": role, "content": _text_of(item.get("content"))})
            else:
                messages.append({"role": "user", "content": _text_of(item)})
    if not messages:
        raise BadRequestError(
            "'input' must be a string or a non-empty array of messages.",
            code="invalid_decisions_request",
        )
    return messages


def predicate_instructions(question: Any, index: int) -> str:
    """The criteria text of a predicate question, or a 400 naming what is wrong."""
    if not isinstance(question, dict):
        raise BadRequestError(
            f"questions[{index}] must be an object.", code="invalid_decisions_request"
        )
    kind = question.get("type")
    if kind != "predicate":
        raise BadRequestError(
            f"questions[{index}] is a {kind!r} question. A yes/no model behind an "
            "OpenAI-compatible provider answers 'predicate' questions only: choice and "
            "score need a distribution over options, which a yes/no judge does not give.",
            code="invalid_decisions_request",
        )
    instructions = question.get("instructions")
    if not isinstance(instructions, str) or not instructions.strip():
        raise BadRequestError(
            f"questions[{index}] needs 'instructions': the criterion the text is judged against.",
            code="invalid_decisions_request",
        )
    return instructions.strip()


def chat_request(
    upstream_model: str, messages: list[dict[str, str]], instructions: str
) -> dict[str, Any]:
    """The chat completion that asks one predicate question about *messages*."""
    if format_of(upstream_model) == "granite4":
        schema = _RESPONSE_SCHEMA if messages[-1]["role"] == "assistant" else _PROMPT_SCHEMA
        block = (
            f"<guardian>{_NO_THINK}\n\n### Criteria: {instructions}\n\n### Scoring Schema: {schema}"
        )
        # The block is the *last user message*, after the conversation judged.
        asked = [*messages, {"role": "user", "content": block}]
    else:
        text = "\n".join(
            m["content"] if len(messages) == 1 else f"{m['role']}: {m['content']}" for m in messages
        )
        asked = [
            {
                "role": "system",
                "content": "You judge a text against a question. Answer with one word: yes or no.",
            },
            {"role": "user", "content": f"Text:\n{text}\n\nQuestion: {instructions}\nAnswer:"},
        ]
    return {
        "model": upstream_model,
        "messages": asked,
        "temperature": 0,
        "max_tokens": MAX_TOKENS,
        "logprobs": True,
        "top_logprobs": TOP_LOGPROBS,
        "stream": False,
    }


def _word(token: str) -> str:
    return token.strip().strip("<>/").lower()


def judgement_of(upstream_model: str, payload: dict[str, Any] | None) -> Judgement:
    """P(yes) from a chat completion's logprobs, or a refusal saying what was missing."""
    choices = (payload or {}).get("choices")
    choice = choices[0] if isinstance(choices, list) and choices else None
    choice = choice if isinstance(choice, dict) else {}
    logprobs = choice.get("logprobs")
    content = logprobs.get("content") if isinstance(logprobs, dict) else None
    if not isinstance(content, list) or not content:
        return Judgement(
            None,
            "the model returned no log-probabilities; the server must serve logprobs.",
        )
    pieces = [str(e.get("token") or "") if isinstance(e, dict) else "" for e in content]
    start = _verdict_start(upstream_model, choice.get("message"), "".join(pieces))
    if isinstance(start, str):
        return Judgement(None, start)
    seen = 0
    for entry, piece in zip(content, pieces, strict=True):
        seen += len(piece)
        if seen <= start or _word(piece) not in _YES | _NO:
            continue
        alternatives = entry.get("top_logprobs")
        candidates = alternatives if isinstance(alternatives, list) and alternatives else [entry]
        yes = no = 0.0
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            word, logprob = _word(str(candidate.get("token") or "")), candidate.get("logprob")
            if not isinstance(logprob, int | float) or math.isnan(logprob):
                continue
            mass = math.exp(logprob)
            if word in _YES:
                yes += mass
            elif word in _NO:
                no += mass
        if yes + no <= 0:
            break
        return Judgement(yes / (yes + no))
    return Judgement(None, _NEITHER)


def _verdict_start(upstream_model: str, message: Any, generated: str) -> int | str:
    """Where in *generated* the verdict begins, or why the text holds none.

    Strict on purpose: a verdict can let a command run without asking, and a yes
    that is part of a sentence or of the model's thinking is not one.
    """
    closed = max((m.end() for m in _THINK_CLOSE.finditer(generated)), default=0)
    if _THINK_OPEN.search(generated, closed):
        return _ONLY_THINKING
    if format_of(upstream_model) == "granite4":
        found = _GRANITE_VERDICT.search(generated, closed)
        return found.start("word") if found else _NEITHER
    # The server lists the tokens of thinking it returned apart: the answer is the
    # text of the message, and only where the tokens spell it.
    answer = _text_of(message.get("content")).strip() if isinstance(message, dict) else ""
    if not answer:
        return _ONLY_THINKING
    begin = generated.rfind(answer)
    if begin < 0:
        return "the model's answer could not be found among its log-probabilities."
    begin = max(begin, closed)
    found = _PLAIN_VERDICT.fullmatch(generated[begin:])
    return begin + found.start("word") if found else _NEITHER


def answers_payload(
    model: str, names: list[str | None], judgements: list[Judgement], usage: dict[str, int]
) -> dict[str, Any]:
    """The ``decisions``-form answer: one predicate answer per question, in order."""
    answers: list[dict[str, Any]] = []
    for name, judgement in zip(names, judgements, strict=True):
        answer: dict[str, Any] = {"type": "predicate"}
        if name is not None:
            answer["name"] = name
        if judgement.probability is None:
            answer["type"] = "refusal"
            answer["refusal"] = judgement.refusal
        else:
            answer["probability"] = round(judgement.probability, 6)
        answers.append(answer)
    return {"model": model, "answers": answers, "usage": usage}
