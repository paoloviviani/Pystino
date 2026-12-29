# Users' own providers

For administrators. Users with the `byok` capability add their own providers and keys and use them privately ([what they can do](byok.md)). This page is what you control.

## The capability

`byok` is a per-group switch, on **Groups** ([capabilities](groups.md#capabilities)). It is **off by default** (`ACCESS_BYOK`), because it lets a user send traffic, with their own key, to a host of their choosing. The default for new groups and **Turn on for all** are on **Settings**. It works only for users who also have console access.

Switching it off deletes nothing: the user's `my/…` models stop working (403 `byok_not_allowed`) and return when you switch it back on.

A user needs no billing group for their own models. Deployment models still need one.

## The network guard

A user chooses the address the gateway calls, so a private provider may only reach **public addresses**. Refused: loopback, private, link-local (including `169.254.169.254`), carrier-grade NAT, multicast and other non-routable ranges; this deployment's service names, single-label hosts, and the `.local`, `.internal`, `.lan`, `.home.arpa` and `.localhost` suffixes; URLs with credentials or a scheme other than http and https.

The check runs when the provider is saved, before each request and at connect time, against the address actually used. Redirects are not followed and `HTTP_PROXY` is ignored.

Replies are limited to `GATEWAY_UPSTREAM__BYOK_MAX_RESPONSE_BYTES` (64 MiB), and the gateway waits at most `GATEWAY_UPSTREAM__BYOK_READ_TIMEOUT_SECONDS` (300) for more data. Both are set in [a `compose.override.yaml`](deployment.md#settings-that-envexample-does-not-list).

**`ACCESS_BYOK_PRIVATE_NETWORKS`** (or **Settings**; default off) lets users reach your own network, for example a lab's vLLM server. Loopback, link-local, this stack's services and the subnets the gateway itself is on stay refused. It takes effect on the next request.

## What is recorded

Usage is written to the records with the user, no billing group and the model name `my/<name>`, priced at the user's own prices. None of your quotas applies; users can [limit their own providers and models themselves](your-quotas.md#limit-yourself). Admin reports, request logs, group totals and reconciliation leave it out. Redaction applies as usual.

## Seeing and holding

**Private providers** in the console (API: `GET /api/admin/byok/providers` and `/models`) lists every user's providers: owner, type, **host only**, models, last use and totals. It never shows the key. You can hold a provider or model there, for example when its address looks wrong; it stops working until you release it.

| Route | Effect |
|---|---|
| `POST /api/admin/byok/providers/{id}/disable`, `/enable` | hold or release a provider |
| `POST /api/admin/byok/models/{id}/disable`, `/enable` | hold or release a model |

A hold is separate from the owner's own on/off, so they cannot undo it. Holds are in the [audit log](console.md#the-administrator-audit-log); a user's own edits are not.

Deleting a user deletes their private providers and models. Merging two accounts deletes the private providers of the account that is merged away.
