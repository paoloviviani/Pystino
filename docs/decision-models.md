# Decision models

For administrators who add these models and developers who call them. A **decision model** takes a text and typed questions about it and answers with probabilities instead of prose. That makes routing, triage, moderation and classification cheaper and faster than parsing a chat model's verdict. Cloudflare's Clef and Convai's Laya are examples.

Pystino serves them on two routes with the same keys, groups, quotas and reports as everything else. Providers with a Decisions API are Cortecs, Melious, Eden AI (alpha) and another Pystino. A [yes/no model you run](#a-yesno-model-you-run-yourself) can serve them too.

## Setting one up

1. Have a provider whose type supports decisions. Cortecs, Melious, Eden AI and Pystino have a Decisions API; every OpenAI-compatible type (generic, vLLM, SGLang, llama.cpp, OpenAI and others) can serve a yes/no judge. Anthropic and search types cannot. Ollama Cloud's hosted chat endpoint does not expose logprobs, so it cannot serve a decision judge; Ollama (self-hosted) can serve one through its logprobs-based chat endpoint. Ollama models advertising the native `decision` capability are blocked by this integration; a chat model can be used as a yes/no judge instead.
2. Add the model on **Models**, by import or by hand with kind **Decision**, the provider's model id as the upstream name and input and output prices per million tokens.
3. Grant it to a group or make it public. An [alias](model-aliases.md) and routing work too.

In Cerea, each user picks a decision model to review their coding agent's permission requests, billed to their own group and quota.

## The routes

| Route | Takes | Answers |
|---|---|---|
| `POST /v1/decisions` | the `input` form or the System One form | in the form sent |
| `POST /v1/systemone` | the System One form | System One |

Either works with any decision model: the gateway translates if the provider speaks the other form.

- **`input` form**: `model`, `input` (a string, or messages) and `questions`, an array of `predicate`, `choice` and `score` questions. `answers` is an array; a predicate has `probability`, choice and score have `confidence` and `probabilities`, and there may be a `refusal`.
- **System One form**: `model`, `state` (string, object or array) and `questions`, an object keyed by your ids, with `noul`, `choice` and `score`. `answers` is keyed the same.

Send exactly one form, with a non-empty `questions` of the right type. When the provider speaks your form, unknown fields and new question types pass through unchanged. The answer's `model` is the name you sent.

```bash
curl https://gateway.example/v1/decisions \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"model": "triage",
       "input": "The cold-storage room is at 9 degrees, the maximum is 5.",
       "questions": [{"type": "predicate", "name": "inspect", "instructions": "Needs inspection?"}]}'
```

`GET /v1/models` lists these models with `"kind": "decision"` and `decision_forms`.

## Dialects and the translation

Cortecs speaks both forms; Melious and Eden AI only System One.

| `decisions` | `systemone` |
|---|---|
| `input` string or messages | `state` |
| `predicate`, `probability` | `noul` |
| `choice` with `choices` | `choice` with `criteria` `{value: description}` |
| `score` with ordered `levels` | `score` with `criteria` list |
| `questions[].name` | the id (`q<index>` when unusable) |
| `preference` | none: 400 |
| other question types | none: 400 |

Refusals happen before anything is reserved or billed.

## A yes/no model you run yourself

A provider with no Decisions API can serve a judge model: one trained to answer `yes` or `no` about a text, such as IBM Granite Guardian or Qwen3Guard, on a server that returns `logprobs`. Add it as kind **Decision**; there is no setting.

Each `predicate` question is one chat completion, and `probability` is P(yes) / (P(yes) + P(no)). The answer must be that one word: with an explanation around it, or from a model that is still thinking, it is a `refusal`, so a model that thinks first cannot be a judge. Both request forms work.

- A model name containing `granite-guardian-4` gets Granite's own judging format: put the criterion in `instructions`. To judge a tool call, send the conversation as `input`, with the call as the assistant's turn.
- Any other model gets a plain "answer yes or no" prompt. Models with their own format (Qwen3Guard) do not yet have one.

Only `predicate` questions: `choice` and `score` are refused with 400. Many questions mean many requests to your server. Cost is by tokens at the model's prices.

## Routing belongs to the deployment

Fields that choose providers, regions or fallbacks (for Cortecs: `allowed_providers`, `eu_native`, `provider_order`, `quantizations`, `allow_zero_data_retention`, `enable_model_fallback`, `fallbacks`) are the provider's settings and are refused with 400. `preference` (`speed`, `cost`, `balanced`) is yours.

## Redaction

`input` and every string inside `state` are redacted under the [policy](redaction.md); a blocking rule returns 403. Object keys and your questions are **not** redacted, so keep personal data out of `instructions`.

## Metering

One usage record per request, on both routes. The reservation counts input tokens. Cost comes from the price table, or from the provider's own figure where the provider is set to bill from it ([Prices](prices.md)). Cortecs reports its cost rounded up to the next micro-euro. A provider error passes through unchanged and is not charged. Answers are not streamed.
