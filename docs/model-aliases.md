# Model aliases

For administrators. An alias is a model name **you** choose that resolves to one model or several. Callers send it like any other name and do not see what is behind it, except in a quota refusal, which names the model or provider whose quota is used up. Retargeting is one edit, effective on the next request. Manage them on **Routing**.

![The Routing page: the failover defaults, and an alias with its two targets.](screenshots/routing.webp)

## What access to an alias does and does not give

An alias has its own access, set in the **Access** section of its dialog: **Public** (every user can use it, without a grant), groups and users. On an existing alias each change there is saved at once. A new alias can be made public as it is created; give groups and users access afterwards.

**Access is decided on the name sent.** Granting an alias `fast` lets a group use `fast`, even without access to the model behind it. Remember this when you retarget an alias to a more expensive model, or to one in another region: everyone who holds the alias moves with it. **Billing follows the model that served**: prices, quotas and reports treat it as called directly, and the record keeps the alias in `requested_model` (reports show *via alias*). Aliases and models share one namespace.

## The card a caller sees

The alias's own `display_name` and `description`; kind, modalities, features and limits from the first target; nothing naming it. `local` reflects whether the data stays on this server.

## When an alias cannot serve

If no target can serve (deleted, inactive or behind an inactive provider), requests get **503 `alias_unavailable`** and the alias leaves `/v1/models`; **Routing** shows it as **Unavailable** with the reason. An alias with one target is never redirected elsewhere. Deleting a model keeps the aliases that point at it, unavailable.

## Routing: several targets per alias

For each request the alias orders its available targets, keeps a conversation on one, and [falls back](failover.md) when a target fails. Up to 16 targets, each once, all the same kind; an alias cannot target an alias. Routing works on chat, responses, messages, embeddings, rerank, decisions, images and speech synthesis; OCR, search and transcription use the first choice and do not fall back.

### 1. The selection rule

| Rule | Order |
|---|---|
| `first_available` (default) | your list order |
| `weighted` | random in proportion to weights (1 to 1000), for fallback too |
| `cheapest` | lowest list price first: input × input weight + output × output weight (1:1 by default), or per image or page. Speech: characters × 4 + input, per million (about four characters to a token). Unpriced targets come last |

### 2. Session stickiness

A conversation should stay on one upstream, where its prompt cache is. The session key is the first present of: `x-session-id`, `x-session-affinity` (sent by opencode), `x-affinity` (sent by Mistral Vibe), `prompt_cache_key`, `user`. With none, every request is routed fresh. Cerea sends one `x-session-id` per chat, and another for each sub-agent.

- The key is stored hashed with your user id, so nobody can reach another's session.
- The window is 60 minutes by default; `0` turns stickiness off. Use renews it once less than half is left, so a session lapses 30 to 60 minutes after its last request.
- If the pinned target fails, the session moves to the one that serves and stays there. If the pinned model's or provider's quota is used up, a session held away from the rule's first choice goes on to that choice, as a new session would; a pin on the first choice itself is refused ([below](#quotas-and-aliases)). Under `weighted`, the rule's choice is that request's own draw, so a request whose draw lands on the used-up target is still refused.

Only aliases with more than one target are sticky.

**When you change the targets** (`first_available`):

- A new target put first gets new sessions at once. An active session moves only if its target fails or is removed or unavailable, or its pin lapses.
- An alias with one target remembers no session. Add a second and put it first, and everyone moves at their next request.
- To avoid that, add it in second place and move it up later. Sessions used in between stay where they are.

## Quotas and aliases

A quota cannot name an alias; write it against the target model or provider. A [provider or model quota](quotas.md#limiting-a-rule-to-one-provider-or-one-model) that is used up on the rule's first choice **refuses** the request (unless a target already failed upstream) instead of moving to the next target; a [session pinned](#2-session-stickiness) elsewhere goes back to that choice first. A requests quota counts every attempt.

## Records

A request that fell back leaves one record per attempt under one request id, the failed ones at zero cost; the request log shows *try n* and the CSV has `attempt`.

## Admin API

| Route | Does |
|---|---|
| `GET`, `POST /api/admin/aliases`; `PATCH`, `DELETE /api/admin/aliases/{id}` | manage aliases: `name`, `display_name`, `description`, `target_model_id` **or** `targets` (`[{model_id, weight}]`), `route_rule`, `route_sticky_ttl_seconds`, `route_error_mode`, `route_max_attempts`, `route_breaker_*`, `is_active`, `is_public` |
| `PUT`, `DELETE /api/admin/groups/{group_id}/models/{model_id}` and `.../users/{user_id}/models/{model_id}` | grant access, with the alias's id |

Errors: 409 `already_exists`; 400 `unknown_target`, `alias_target_is_alias`, `alias_target_inactive`, `alias_target_provider_inactive`, `alias_kind_mismatch`, `alias_duplicate_target`, `unknown_route_rule`; model endpoints refuse an alias id with 400 `model_is_alias`. Creating, retargeting and deleting are audited.
