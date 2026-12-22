# Chat

For developers of clients. Three routes serve chat models, with the same keys, quotas, redaction and accounting:

| Route | Shape |
|---|---|
| `POST /v1/chat/completions` | OpenAI Chat Completions, streamed or not |
| `POST /v1/responses` | OpenAI Responses. Server-side conversation state (`previous_response_id`, `store`) is refused |
| `POST /v1/messages` | Anthropic Messages, over the same models |

```bash
curl https://gateway.example/v1/chat/completions \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"model": "my-model", "messages": [{"role": "user", "content": "Hello"}]}'
```

`model` is a name from `GET /v1/models`. Any OpenAI client library works with the base URL `https://gateway.example/v1`.

Usage is read from the upstream on every request, including streams where you did not ask for it. A disconnected stream is billed from an estimate ([Prices](prices.md)).

Send `x-pystino-redaction-summary: 1` to see [what redaction did](redaction-log.md#the-per-response-summary) to a request.

## Routed models

The model you name may be an [alias](model-aliases.md) that resolves to one of several models. To keep one conversation on the same target, send a session id in `x-session-id`.

## Routing fields are the deployment's

With a router provider (OpenRouter's shape), your `models`, `provider` and `route` fields are removed before the request leaves, so a caller cannot override the deployment's routing.

## Anthropic models over chat completions

A model on an Anthropic provider is called on Anthropic's native Messages API, so prompt caching, thinking and PDFs work. You keep the OpenAI shape on `/v1/chat/completions`; `/v1/messages` passes through unchanged. The provider's address is `https://api.anthropic.com/v1`. Administrators set the `GATEWAY_ANTHROPIC__*` settings below in [a `compose.override.yaml`](deployment.md#settings-that-envexample-does-not-list).

| You send | Anthropic receives |
|---|---|
| leading `system` or `developer` messages | the `system` blocks |
| a later `system` message | a user text block `[system message] …` in place |
| `image_url` (JPEG, PNG, GIF, WebP) | an image block |
| `file` part with `file_data` (PDF or `text/*`) | a `document` block |
| `tool_calls`, `tool` messages, `tools`, `tool_choice` | `tool_use`, `tool_result` and tool settings |
| `max_completion_tokens` / `max_tokens` | `max_tokens`; else the model's output limit, else `GATEWAY_ANTHROPIC__DEFAULT_MAX_TOKENS` (8192) |
| `stop`, `user` | `stop_sequences`, `metadata.user_id` (hashed if it looks like a name or email) |
| `response_format: json_schema` | structured output |
| `reasoning_effort` | thinking, see below |

Roles are merged to alternate, and `(conversation start)` is added if the history does not start with a user turn.

**Refused with 400:** `n` above 1, `logprobs`, audio, non-function tools, `response_format: json_object`, `file_id`, other part types. **Silently dropped:** `frequency_penalty`, `presence_penalty`, `seed`, `logit_bias`, `store`, `service_tier`, `prediction`, `stream_options`.

**Depending on the model id:**

- Claude 4.7 and later take `reasoning_effort` as adaptive thinking (`low`, `medium`, `high`; `xhigh` and `max` pass through). Claude 4.5 and earlier take a token budget (low 1024, medium 4096, high 16000, at most half of `max_tokens`). `none` turns thinking off where the model allows it.
- Claude 4.7 and later do not accept `temperature` or `top_p`, so they are dropped.
- Where the model refuses forced tool use, `tool_choice: "required"` becomes `auto`.

**Thinking with tools.** Anthropic needs its thinking blocks back with tool results, which the OpenAI shape cannot carry. The gateway keeps them for `GATEWAY_ANTHROPIC__THINKING_TTL_SECONDS` (default 3600) and puts them back on the next request. If they are gone, the request is still sent; on Claude 4.5 and earlier, thinking is then switched off for it. Thinking text is returned as `reasoning_content`.

**Prompt caching.** `GATEWAY_ANTHROPIC__PROMPT_CACHE` is `auto` (default) or `off`. With `auto`, up to four cache breakpoints are set on the newest turn, the system block, the tools and the previous turn. Your own `cache_control` marks are kept and count towards the four. A cache write costs more than input (1.25x for 5 minutes), a read much less, so `auto` pays off from the second request. `GATEWAY_ANTHROPIC__PROMPT_CACHE_TTL=1h` makes writes last an hour (2x input); keep the model's cache-write price at the 5-minute rate, as the gateway scales it for one-hour writes. Prompts below the model's minimum cacheable size are not cached.

**Usage.** `prompt_tokens` includes cache reads and writes; `prompt_tokens_details` breaks them down. `refusal` becomes `finish_reason: content_filter`. Anthropic's `529` becomes `503`, which [failover](failover.md) treats like any server error.
