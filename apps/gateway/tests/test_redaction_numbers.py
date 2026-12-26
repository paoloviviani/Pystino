"""Numbers in a tool call's arguments are screened like text.

A number that is hidden leaves as a placeholder string. Only a whole number of
six digits or more is worth a question to the detection service; the gateway's
own patterns and the known-values pass look at every number.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import orjson
import pytest
from conftest import Seeded
from gateway.config import (
    CustomPattern,
    EffectivePolicy,
    EntityMode,
    EntityPolicy,
    KeywordList,
    RedactionPolicy,
)
from gateway.errors import ContentBlockedError
from gateway.privacy.finds import ContentJudge, find_in
from gateway.redaction.http import _Cache, screened_texts
from helpers import completion_body
from test_redaction_http import FakeDetector

PHONE = 3331234567
DIGITS = str(PHONE)


def detector() -> FakeDetector:
    return FakeDetector({DIGITS: "PHONE_NUMBER", "Mario": "PERSON"})


def chat(arguments: str) -> dict[str, Any]:
    call = {"id": "c", "type": "function", "function": {"name": "f", "arguments": arguments}}
    return {"role": "assistant", "content": None, "tool_calls": [call]}


def responses(arguments: str) -> dict[str, Any]:
    return {"type": "function_call", "call_id": "c", "name": "f", "arguments": arguments}


def messages(value: Any) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": [{"type": "tool_use", "id": "t", "name": "f", "input": value}],
    }


def arguments_of(message: dict[str, Any]) -> Any:
    if "tool_calls" in message:
        return json.loads(message["tool_calls"][0]["function"]["arguments"])
    if "arguments" in message:
        return json.loads(message["arguments"])
    return message["content"][0]["input"]


SURFACES = {
    "chat": lambda value: chat(json.dumps(value)),
    "responses": lambda value: responses(json.dumps(value)),
    "messages": messages,
}


@pytest.mark.parametrize("surface", SURFACES)
async def test_a_number_is_hidden_wherever_it_sits(surface: str) -> None:
    value = {
        "phone": PHONE,
        "deep": {"phones": [PHONE, -PHONE], "float": float(PHONE)},
        "flag": True,
        "small": 7,
    }
    fake = detector()
    outcome = await fake.redactor().redact_request([SURFACES[surface](value)])
    sent = arguments_of(outcome.messages[0])
    assert DIGITS not in json.dumps(sent)
    placeholder = sent["phone"]
    assert placeholder.startswith("<PHONE_NUMBER_")
    assert sent["deep"]["phones"] == [placeholder, f"-{placeholder}"]
    assert sent["deep"]["float"] == f"{placeholder}.0"
    assert sent["flag"] is True
    assert sent["small"] == 7


async def test_field_names_go_with_numbers() -> None:
    fake = detector()
    value = {"customer": {"phone": PHONE, "codes": [123456]}}
    await fake.redactor().redact_request([messages(value)])
    [request] = fake.requests
    assert request["texts"] == [DIGITS, "123456"]
    assert request["keys"] == ["customer\x1fphone", "customer\x1fcodes"]


async def test_a_number_with_no_field_name() -> None:
    fake = detector()
    outcome = await fake.redactor().redact_request([chat(f"[{PHONE}]")])
    assert fake.requests[0]["keys"] is None
    assert arguments_of(outcome.messages[0])[0].startswith("<PHONE_NUMBER_")


@pytest.mark.parametrize("surface", SURFACES)
async def test_an_untouched_document_goes_out_byte_for_byte(surface: str) -> None:
    message = SURFACES[surface]({"n": 1, "x": 12.5, "big": 987654, "on": False})
    if "tool_calls" in message:
        message["tool_calls"][0]["function"]["arguments"] = '{"n":1,  "big": 9.87654E5}'
    outcome = await detector().redactor().redact_request([message])
    assert outcome.messages == [message]


async def test_short_and_fractional_numbers_are_not_posted() -> None:
    fake = detector()
    redactor = fake.redactor()
    raw = '{"a": 99999, "b": -99999, "c": 1234567.5, "d": 99999.0, "e": true, "f": NaN}'
    await redactor.redact_request([chat(raw)])
    assert fake.call_count == 0
    assert await redactor.detect(screened_texts([chat(raw)])) == [[], [], [], []]
    assert fake.call_count == 0
    await redactor.redact_request([chat('{"a": 100000, "b": -100000, "c": 123456.0, "d": 5}')])
    assert fake.requests[0]["texts"] == ["100000", "-100000", "123456.0"]


def own_pattern() -> Any:
    policy = RedactionPolicy(
        default_mode=EntityMode.ANONYMISE_RESTORE,
        patterns=[CustomPattern(name="BADGE", regex=r"\b\d{4}(\.\d+)?\b", mode=EntityMode.REDACT)],
    )
    return EffectivePolicy(policy=policy)


async def test_an_administrators_pattern_reads_every_number() -> None:
    fake = detector()
    outcome = await fake.redactor().redact_request(
        [chat('{"badge": 4321, "rate": 4321.5}')], policy=own_pattern()
    )
    assert fake.call_count == 0
    assert arguments_of(outcome.messages[0]) == {"badge": "<BADGE>", "rate": "<BADGE>"}


async def test_the_known_values_pass_reads_every_number() -> None:
    fake = FakeDetector({"4321": "PIN"})
    outcome = await fake.redactor().redact_request(
        [{"role": "user", "content": "the pin is 4321"}, chat('{"pin": 4321}')]
    )
    assert arguments_of(outcome.messages[1])["pin"].startswith("<PIN_")


async def test_block_mode_refuses() -> None:
    policy = EffectivePolicy(policy=RedactionPolicy(default_mode=EntityMode.BLOCK))
    with pytest.raises(ContentBlockedError):
        await detector().redactor().redact_request([chat(f'{{"p": {PHONE}}}')], policy=policy)


async def test_a_number_is_counted_and_not_classified() -> None:
    policy = RedactionPolicy(entities={"PHONE_NUMBER": EntityPolicy(mode=EntityMode.DETECT_ONLY)})
    texts = screened_texts(
        [{"role": "user", "content": "hello"}, chat(f'{{"phone": {PHONE}, "n": 2}}')]
    )
    found = await find_in(policy, texts, redactor=detector().redactor(), default_threshold=0.0)
    assert [item.value for item in found.items] == [DIGITS]

    asked: list[str] = []

    class Backend:
        async def positive(self, classifier: Any, chunk: str) -> bool:
            asked.append(chunk)
            return False

    class Ref:
        name = "topic"
        available = True

    judge = ContentJudge(
        policies={},
        classifiers={"t": Ref()},
        redactor=None,
        default_threshold=0.0,
        backend=Backend(),
    )
    verdict = await judge.classify("t", [*texts, *screened_texts([chat("[1,2,3]")])])
    assert asked == ["hello"]
    assert not verdict.incomplete


@pytest.mark.parametrize("surface", ["chat", "responses", "messages"])
async def test_a_number_is_hidden_on_the_way_to_the_provider(
    surface: str, app: Any, client: httpx.AsyncClient, seeded: Seeded, fake_upstream: Any
) -> None:
    app.state.redactor = detector().redactor()
    app.state.redaction = None
    value = {"phone": PHONE}
    user = {"role": "user", "content": "go"}
    model = seeded.model.name
    if surface == "chat":
        fake_upstream.set_json(completion_body("ok"))
        path, body = "/v1/chat/completions", {"messages": [user, SURFACES[surface](value)]}
    elif surface == "responses":
        fake_upstream.set_json({"id": "r", "object": "response", "output": [], "usage": {}})
        path, body = "/v1/responses", {"input": [user, SURFACES[surface](value)]}
    else:
        fake_upstream.set_json(
            {"id": "m", "type": "message", "role": "assistant", "content": [], "usage": {}}
        )
        path = "/v1/messages"
        body = {"max_tokens": 5, "messages": [user, SURFACES[surface](value)]}
    response = await client.post(path, json={"model": model, **body}, headers=seeded.auth)
    assert response.status_code == 200, response.text
    assert DIGITS not in orjson.dumps(fake_upstream.last_body).decode()


async def test_each_distinct_text_and_field_is_posted_once() -> None:
    fake = detector()
    redactor = fake.redactor(cache_size=0)
    value = {"phone": [PHONE, PHONE], "other": PHONE, "names": ["Mario", "Mario"]}
    outcome = await redactor.redact_request([messages(value), messages(value)])
    [request] = fake.requests
    assert sorted(zip(request["texts"], request["keys"], strict=True)) == [
        (DIGITS, "other"),
        (DIGITS, "phone"),
        ("Mario", "names"),
    ]
    for message in outcome.messages:
        sent = arguments_of(message)
        assert DIGITS not in json.dumps(sent)
        assert "Mario" not in json.dumps(sent)


async def test_no_key_is_built_for_a_number_that_is_not_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[str] = []
    original = _Cache.key

    def key(text: str, *args: Any, **kwargs: Any) -> str:
        built.append(text)
        return original(text, *args, **kwargs)

    monkeypatch.setattr(_Cache, "key", staticmethod(key))
    await detector().redactor().redact_request([chat(f'{{"n": [1, 2.5, {PHONE}]}}')])
    assert built == [DIGITS]


@pytest.mark.parametrize("kind", ["pattern", "keyword", "none"])
async def test_a_short_number_is_still_read_by_patterns_and_keywords(kind: str) -> None:
    items: dict[str, Any] = {}
    if kind == "pattern":
        items["patterns"] = [CustomPattern(name="PIN", regex="4242", mode=EntityMode.REDACT)]
    if kind == "keyword":
        items["keywords"] = [KeywordList(name="PIN", words=["4242"], mode=EntityMode.REDACT)]
    policy = EffectivePolicy(policy=RedactionPolicy(**items))
    outcome = await detector().redactor().redact_request([chat('{"n": 4242}')], policy=policy)
    assert arguments_of(outcome.messages[0]) == {"n": 4242 if kind == "none" else "<PIN>"}
    found = await find_in(
        policy.policy,
        screened_texts([chat('{"n": 4242}')]),
        redactor=detector().redactor(),
        default_threshold=0.0,
    )
    assert [item.value for item in found.items] == ([] if kind == "none" else ["4242"])


@pytest.mark.parametrize("shape", ["chat", "responses"])
async def test_a_document_with_a_repeated_key_is_written_again(shape: str) -> None:
    make = chat if shape == "chat" else responses
    for raw, expected in (
        ('{"a": "Mario", "a": "y"}', {"a": "y"}),
        ('{"a": "Mario", "a": true}', {"a": True}),
        ('{"o": {"a": "Mario",  "a": 2}}', {"o": {"a": 2}}),
    ):
        outcome = await detector().redactor().redact_request([make(raw)])
        sent = json.dumps(outcome.messages[0])
        assert "Mario" not in sent, raw
        assert arguments_of(outcome.messages[0]) == expected, raw


async def test_screened_texts_leaves_the_messages_alone() -> None:
    message = chat('{"a": "x", "a": "y"}')
    before = json.dumps(message)
    # The shadowed value is read too, after what is forwarded.
    assert screened_texts([message]) == ["y", "x"]
    assert json.dumps(message) == before


async def test_a_rewritten_document_with_half_a_surrogate_pair_can_be_sent() -> None:
    arguments = '{"\\ud800": 1, "a": 2, "a": 3}'
    message = {"role": "assistant", "tool_calls": [{"function": {"arguments": arguments}}]}
    outcome = await FakeDetector().redactor().redact_request([message])
    sent = outcome.messages[0]["tool_calls"][0]["function"]["arguments"]
    assert sent.encode() == b'{"\\ud800": 1, "a": 3}'
