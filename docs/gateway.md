# API overview

For developers. The gateway serves an OpenAI-compatible API under `/v1`. This page lists the routes and covers what they share: authentication, the model list, the charge on a response, request ids and limits.

## Surfaces

| Route | What it does |
|---|---|
| `POST /v1/chat/completions`, `/v1/responses`, `/v1/messages` | [Chat](chat.md) |
| `POST /v1/embeddings`, `POST /v1/rerank` | [Embeddings and rerank](embeddings.md) |
| `POST /v1/images/generations` | [Images](images.md) |
| `POST /v1/audio/transcriptions`, `/v1/audio/translations`, `GET /v1/realtime` | [Speech](speech.md) |
| `POST /v1/audio/speech`, `GET /v1/audio/voices` | [Text to speech](speech.md#text-to-speech-v1audiospeech) |
| `POST /v1/ocr` | [Documents](documents.md) |
| `POST /v1/search` | [Web search](search.md) |
| `POST /v1/decisions`, `POST /v1/systemone` | [Decision models](decision-models.md) |
| `GET /v1/models` | the models you may use |
| `GET /v1/me`, `GET /v1/billing/groups` | who you are; which [group pays](billing-groups.md) |
| `GET /v1/pystino/usage`, `/v1/pystino/usage/tags` | [your usage](your-usage.md) |
| `GET /v1/pystino/privacy` | what [privacy rules](your-privacy.md) do for you, per embedding and chat model |
| `GET /v1/me/identities`, `POST /v1/session/announce` | used by the chat |
| `GET /opencode/install.sh` | [opencode setup](coding-agents.md) |
| `GET /healthz`, `/readyz` | [health](operations.md) |

Sign-in routes are under `/auth`, the console's management API under `/api` (your own things under `/api/me`, administration under `/api/admin`), and [directory sync](oidc-generic-provider.md) under `/scim/v2/{provider}`.

## Two authentication schemes, on purpose

`/v1` is for programs. Send `Authorization: Bearer …` with either:

- an **API key** (`gwk_…`), created in the console and shown once (or [again after a new sign-in](deployment.md#showing-api-keys-again), where the deployment allows it). It bills the group it was created for. Revoking it takes effect at once.
- an **OIDC access token** from your identity provider, issued for the audience in `OIDC_AUDIENCE` (default `pystino-api`) to an [accepted application](identity.md). It may choose the group to bill with `x-bill-to`; a key may not.

`/api` is for the console and reads only its session cookie. Its lists answer `{items, total, limit, offset}`; `limit` is at most 200. There is no password sign-in.

`GET /v1/models` also answers without authentication, with basic model information only.

## Models a client sees

With authentication, `GET /v1/models` lists exactly what a request would accept: the billing group's models, your personal grants, public models, and your [own providers'](byok.md) models as `my/<name>` (`"byok": true`).

Each entry carries `id`, `display_name`, `kind`, `context_window`, `max_input_tokens`, `max_output_tokens`, `input_modalities`, `output_modalities` and `supported_features`. These are extra fields that OpenAI clients ignore.

- `is_public` is `true` when every user with a group to bill may use the name; an alias says its own setting, not its target's, and a `my/<name>` model is always `false`.
- `supported_features` includes `tool_images` for a vision model that can be shown images returned by a tool, and `realtime_transcription` for [streaming transcription](speech.md#streaming-transcription-v1realtime).
- `max_input_tokens` is enforced by the gateway: a longer prompt is a 400 `prompt_too_long`. Empty means no local limit.
- OCR models carry `ocr.page_selection` ([Documents](documents.md)).
- Search models carry a `search` object ([Web search](search.md)); decision models `decision_forms`.
- `?include=<kind>` (comma-separated, such as `ocr` or `speech`) filters the list. Search models appear only with `search`, and the built-in document reader only with `ocr`.

`id` is what you send and never changes. `display_name` is a label that can ([Models](models.md)).

## The charge on a response

Every response to an authenticated caller carries what this gateway charged, in its billing currency:

```json
"usage": {"prompt_tokens": 251, "completion_tokens": 40, "total_tokens": 291,
          "cost": 0.000451, "cost_currency": "EUR"}
```

It appears on chat completions (the body, or the final usage chunk of a stream when you asked for usage), embeddings, images, transcription (`json` and `verbose_json`), rerank, search, decisions, non-streamed Responses and Messages, and as `usage_info` on OCR. It does not appear on a streamed Responses or Messages reply, a `text`, `srt` or `vtt` transcription, synthesized speech (the reply is audio), or the search passthrough.

No `cost` means the request was refused, had no price, or ran on your own provider key. A priced free model reports `0`. The provider's own cost figures are removed from the reply.

## Request ids

Metered `/v1` HTTP responses carry `x-pystino-request-id`, the id of the request in the usage records (streams included; the realtime WebSocket does not). If you send `x-request-id` (up to 128 letters, digits and `._:-`), the gateway writes it to its log beside its own id.

## Usage tags

Label requests to chat completions, responses and messages with `x-pystino-tag` (printable ASCII, at most 128 characters) to total their cost later; see [Your usage](your-usage.md#usage-tags-a-sessions-own-cost).

## Request size limits

A body over the limit is refused with a 413 (`request_too_large`) before authentication.

| Setting | Default | Routes |
|---|---|---|
| `GATEWAY_REQUEST_LIMITS__MAX_V1_BODY_BYTES` | 64 MB | `/v1` |
| `GATEWAY_REQUEST_LIMITS__MAX_API_BODY_BYTES` | 4 MB | `/api`, `/auth`, `/scim` |

Audio uploads have their own limit ([Speech](speech.md)). The bundled `compose.yaml` does not pass these settings on; set them in [a `compose.override.yaml`](deployment.md#settings-that-envexample-does-not-list).

## Refusals you may meet

| Status, code | Meaning |
|---|---|
| 429 `quota_exceeded` | a [quota](your-quotas.md) is used up; see `retry-after` |
| 429 `rate_limited` | too many requests; wait |
| 400 `prompt_too_long` | over the model's input limit |
| 404 | the model does not exist or you may not use it |
| 503 `alias_unavailable` | the [alias](model-aliases.md) has no working target |
| 403 `api_keys_not_allowed`, `agents_not_allowed`, `outside_access_groups` | your account lacks that [capability](groups.md) or required group |

`/docs` and `/openapi.json` are off by default. Set `GATEWAY_DOCS_ENABLED=true` on a development gateway, in [a `compose.override.yaml`](deployment.md#settings-that-envexample-does-not-list).
