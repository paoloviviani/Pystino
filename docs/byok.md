# Your keys and providers

API keys let programs use the gateway as you. With the right capability you can also add your own model providers, with your own keys.

## API keys

On the console's **API keys** page, create a key, choose when it expires (1, 7, 30, 90 or 365 days, or never), and revoke it when you are done. The key is shown once, at creation, unless your deployment [shows keys again](deployment.md#showing-api-keys-again): then **Show key** asks you to sign in again and shows it. Keys created before that was turned on, or whose stored copy was removed, cannot be shown; create a new one. A key bills the group it was created for and can have [its own quotas](your-quotas.md). If your account may not use API keys, ask your administrator.

## Your own providers

With the `byok` capability, **Your providers and models** adds providers and models that only you can see and use. No deployment or administrator quota counts their usage and no group or administrator report includes it; administrators see its totals under **Private providers**. You can [limit them yourself](your-quotas.md#limit-yourself); delete such a quota before you delete the provider or model it names.

Without the capability, your providers stay saved and stop working until it returns. The capability also needs console access.

What you can add:

- language-model providers only, with models of kind chat, embedding, image, transcription or speech;
- at most 25 providers and 500 models;
- never shared, public, or a target of an alias.

Your provider's key is encrypted and never shown again. You can test a provider, discover and import its models, and set your own prices; a model with no price has no cost.

The provider address must be on the public internet, unless your administrator allows private networks ([the network guard](byok-admin.md#the-network-guard)).

A provider or model an administrator has held does not work until released.

Your administrator's redaction rules apply to these requests as to any other.

## Naming on `/v1`

Use a private model as **`my/<name>`** on the `/v1` routes for chat, responses, messages, embeddings, images, speech and file transcription (not live transcription), with an API key or a token. `GET /v1/models` lists yours with `"byok": true`; nobody else sees them.

## Usage

`GET /v1/pystino/usage` and `GET /api/me/usage` show it as `usage.own_keys`. `GET /api/me/reports/usage` and `/api/me/requests` show it with `own_keys=true`, as `my/<name>`.

## The API

Cookie-session routes under `/api/me/`, with the same payloads as the administrator's:

| Route | Does |
|---|---|
| `GET /api/me/provider-plugins`, `/provider-catalogue` | provider types you may pick |
| `GET`, `POST /api/me/providers`; `PATCH`, `DELETE /api/me/providers/{id}`; `POST .../test` | your providers (`api_key` is write-only; `""` clears it) |
| `GET`, `POST /api/me/models`; `GET`, `PATCH`, `DELETE /api/me/models/{id}` | your models (name without `my/`) |
| `GET`, `POST /api/me/models/{id}/prices` | price history, add a price |
| `GET /api/me/models/discover?provider_id=`, `POST /api/me/models/import?provider_id=` | discover and import |

| Status, code | When |
|---|---|
| 403 `byok_not_allowed` | the capability is off (also for a `my/…` model) |
| 404 | the row is not yours |
| 400 `provider_url_blocked` | the address fails the network guard |
| 400 `byok_plugin_not_allowed`, `byok_kind_not_allowed` | not a language-model provider or model kind |
| 400 `byok_header_not_allowed` | `extra_headers` names a reserved header |
| 400 `byok_not_shareable`, `byok_catalogue_url`, `byok_limit_reached` | public, URL override, or over the limit |
| 409 | the name is taken, or the provider still has models |
