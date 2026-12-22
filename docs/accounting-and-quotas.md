# Accounting

For administrators: what the gateway records about each request, and the reports built on it. Every admitted `/v1` request writes one **usage record** before it goes to the provider and completes it after. [Quotas](quotas.md) are checked first; [prices](prices.md) turn usage into money. A request refused by quota writes nothing.

## The ledger

![The Usage page: spend, requests and a daily chart.](screenshots/usage-reports.webp)

<!-- shot: the current Usage page, with totals first and one Group by control -->

A record holds the user, billing group, model asked and model served, tokens or units, status, redaction rule and the three cost figures. Statuses: `in_progress`, `completed`, `client_disconnected`, `upstream_error`, `blocked` (refused by redaction, zero cost, still counted). Requests on a user's own key carry no group and count in no quota.

**Usage** (**Admin**) reports spend by group, user, model, provider or day, by API with `GET /api/admin/reports/usage` (`group_by`, `split_by`) and CSV. A request routed by an alias counts for the served model's provider.

Reported figures are marked *estimated* when the provider sent no usage (tokens are counted locally) or the client disconnected.

### Usage is never silently zero

If a provider reports no usage, the gateway counts it and marks it estimated.

## The request log

![The Requests page.](screenshots/requests-log.webp)

One line per request: time, user, group, model asked and served, tokens in, out and cached, cost, latency, status and source (`api_key` or `token`). Failover attempts show separately. **It never holds prompt or reply text or provider error messages.**

| Route | Who |
|---|---|
| `GET /api/admin/requests[.csv]` | administrators: filter by `period` or `start`/`end`, `user_id`, `group_id`, `model`, `status` |
| `GET /api/me/requests[.csv]` | any user, their own |

50 rows by default, 200 at most. `model` matches the name asked or served. Unfinished requests are listed. In the CSV, costs are plain decimals, and text that a spreadsheet would run as a formula starts with an apostrophe. An export of more than 100,000 rows is refused (`export_too_large`): narrow the period or add a filter.

## Where a day is cut

All reports and calendar quotas use `GATEWAY_BILLING_TIMEZONE` (default `Europe/Rome`), stated on every report and CSV. Set your own time zone in [a `compose.override.yaml`](deployment.md#settings-that-envexample-does-not-list). Providers usually cut at UTC; set `UTC` to compare with them day by day.

## Reconciliation

Reports can compare your records with what a provider reported. Only rows with a figure on both sides are compared; each provider's entry lists what was left out: unfinished, errors, no usage, estimated after disconnect, priced from your catalogue, and other. Compare that with the provider's dashboard.

## Running without a ledger

```bash
GATEWAY_ACCOUNTING__ENABLED=false
GATEWAY_QUOTA__ENABLED=false     # required
```

Nothing is recorded (not even zeros), reports say metering is off, and access and redaction still apply. With quotas on and accounting off the gateway refuses to start: without records every counter would come back at zero and every limit would silently pass. The embedding calls of a chat's knowledge bases are not recorded either, and indexing can cost more than the chat itself.

Money is stored to twelve decimals and shown to three.

## Limiting a rule to one provider or one model

This is part of [Quotas](quotas.md#limiting-a-rule-to-one-provider-or-one-model).
