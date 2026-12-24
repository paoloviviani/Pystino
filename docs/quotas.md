# Quotas

For administrators. Quotas are limits on requests, tokens, cost or web searches, set on the **Quotas** page. Rules stack: global, group, user and API key rules can all apply, and **every one must pass**.

![The Quotas page.](screenshots/quotas.webp)

<!-- shot: the Quotas page with its Rules, Usage and resets and Health tabs -->

## How it works

- Before a request goes to the provider, the gateway **reserves** its estimated use. When the answer ends, the real figure replaces the estimate. This way, requests running at the same time cannot all slip under a limit.
- The request that crosses a limit is admitted; the **next** gets 429 `quota_exceeded` with `retry-after`. Nothing is cut mid-answer.
- Rules use a **rolling** window or a **calendar** period (days cut at [the deployment time zone](your-usage.md#days-and-time-zone)).
- A refused request writes no usage record.
- Counters live in Valkey and are rebuilt from the usage records, so quotas need [accounting](accounting-and-quotas.md) switched on. With Valkey down, quotas are checked against the database: slower, but correct.

## What a request reserves, and how far a cap can be passed

Chat requests reserve the prompt plus a **typical** completion (the 90th percentile of the model's recent ones, at least 512, `max_tokens` at most; 4,096 for a model with little history). Embeddings, images, OCR, audio and search reserve their expected units.

A request is refused when the counter has reached the cap, or, for **cost**, when the room left is less than the least it can cost (its prompt, or a search, page, image or audio minute). Token and request caps refuse only at the limit.

So a cap can be passed by the last admitted request's usage, plus, for each request still running, what it uses beyond its typical completion. A request with `n > 1` reserves only one completion.

## Group rules: the total, or each member

Fixed when the rule is created:

- **Total** (`aggregate`, default): one budget for everything billed to the group, keys included.
- **Each member** (`each_member`): one budget per member, counting only what that user bills to the group. Spend on an API key counts for its owner.

Both can exist on one group and both apply. A €500 total plus €50 each: a member who reaches €50 is refused while others go on; if the group reaches €500, everyone is refused. A member sees their own share only.

## Everyone's own ceiling: a global rule per user

A **global** rule can be a single total for the deployment, or **each user**: one budget per user counting all their spend, through every group and key. New users are covered at once. "Each user at most €20 a month" is one rule.

Group and total rules still apply beside it, and a rule on one user can only tighten it.

### Overriding the per-user ceiling for one person

Create a user rule with **Overrides everyone's ceiling**. For that user it **replaces** the each-user rules with the same metric, window and filter, higher or lower. Everything else (group, total, key rules) still applies.

## Limiting a rule to one provider or one model

Any rule can name a provider, a model or both (a model rule is just the model). It counts requests **served** by it, through aliases too. "OpenAI at most €500 a month" or "this CI key at most 1,000 requests a day on one model" are one rule each.

- A rule cannot name an alias or a user's own provider or model.
- With an alias, an exhausted provider or model rule on the rule's first choice **refuses**; it does not move to the next target (unless one already failed upstream). A session pinned to another target [goes on to that choice](model-aliases.md#quotas-and-aliases).
- Web search count and cost belong to the request that made it, so these filters do not apply to the search metric or backends. Limit standalone searches with a search-count rule.
- The filter cannot be changed later. Deleting a model or provider a rule names is refused (409).

## Quotas users set on themselves

Users can cap themselves or their keys ([Your quotas](your-quotas.md)). These can only tighten; they appear in your rule list marked as their own, and you can switch them off or delete them. Deleting a key or user removes them.

## Seeing use and resetting

**Usage and resets** shows every rule that applies to each user with its use, window, next reset and last reset. A reset zeroes consumption, never the billing history, with an optional reason kept in the audit log. A shared total is reset for everyone it counts; a per-user rule can be reset for one user. A rule replaced by an override has no reset. API: `GET /api/admin/quota-usage[/{user_id}]`, `POST /api/admin/limits/{id}/reset` (`user_id` for one user), `GET .../resets`.

Rules live at `/api/admin/limits` (`applies_to`, `overrides_each_user`, `provider_id`, `model_id`). One rule per scope, metric, window, `applies_to` and filter.

## Quota health and reconcile

The **Health** tab (and `GET /api/admin/quota/health`, or `pystino quota health`) shows each counter, the records' total, what running requests have **reserved** and the **difference** (positive: counting too much, so refusing early), plus stuck requests. A difference that is only reservations is not drift.

**Reconcile** recomputes every active rule from the records; it replaces, so running it twice is harmless, and it can lose a request in flight at that moment (erring low). An automatic reconcile runs every four hours when a counter is off by at least 2% of the limit (and, for a cost rule, at least €0.50) and nothing is running in its window.

**Abandoned requests** still in progress after an hour are closed every 15 minutes as `client_disconnected` (`error_code=abandoned`) with an estimated cost, and their reservation is released.

If Valkey is wiped while the gateway runs, counters start again from zero and limits are too loose until a restart or a reconcile rebuilds them: **restart the gateway after any cache loss.** To clear a user's use on purpose, [reset the rule](#seeing-use-and-resetting); do not flush Valkey.
