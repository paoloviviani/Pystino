# Accounting and quotas

A wrong answer here is a wrong invoice, not a stack trace — which is why this
logic has the strictest tests in the repository and why its conventions are
written out at length. Every request that passes through a `/v1` route goes
through the same pipeline in `routers/_metered.py`:

**resolve → reserve → record → settle**

1. **resolve** — authenticate the caller (API key or OIDC bearer), load user,
   billing group and model (a handful of SELECTs; the whole metered request is
   pinned at 5 SELECTs and 2 writes by `test_query_counts.py`).
2. **reserve** — ask the quota engine whether this request may proceed *before*
   the upstream call, and tentatively debit its estimate.
3. **record** — write the in-progress ledger row *before* the upstream call, so
   a crash mid-request is visible.
4. **settle** — when the response (or its terminal SSE frame) arrives, count
   the tokens, compute the cost, and finalize the row.

That ordering is the whole design. Each piece exists because the naive version
fails in a specific, boring, expensive way.

## The ledger

![The Usage page: spend, requests and a daily chart split by group.](screenshots/usage-reports.webp)

Every admitted request writes one row to `usage_records` — before the upstream
call, not after. A request the quota refuses (a `429` with `code:
quota_exceeded`) writes none: it never reached a provider and cost nothing. The row carries the caller, the billing group (see
[Billing groups](billing-groups.md) for what decides it), the requested and served
models (which can differ behind a router),
token counts, status, redaction provenance (`redaction_scope`,
`redaction_rule_id`) and three cost figures.

The statuses are `in_progress` (written before the upstream call; a row that
stays there longer than an hour is closed by the [clean-up of stale
requests](#stale-requests-are-closed-and-their-reservation-handed-back)),
`completed`, `client_disconnected` (the caller
hung up before the terminal frame — tokens are counted locally and stamped
`estimated`), `upstream_error`, and `blocked` (refused by redaction policy —
zero tokens, zero cost, but counted, because "this deployment refused 400
prompts last month" is a number a data-protection review asks for).

**Requested by way of an alias.** `model_id` and `model_name` are always the
model that served the request, even when the caller sent a [model alias](model-aliases.md);
`requested_model` keeps the name they sent, and is null for an ordinary request.
Billing follows the target — prices, quotas and reports read the served model —
and the alias is kept beside it so a report can say "via alias" and a retarget
cannot rewrite the row. It is a copy of a string, not a foreign key, so an
alias that is deleted or retargeted leaves the ledger readable.

**Fallback attempts.** An alias with several targets can try more than one for a
request. Each attempt is its own row under the same `request_id`, numbered in
`route_attempt`: a failed attempt is `upstream_error` at zero cost against the
target that failed, and the attempt that served is billed to the target that
served it. A requests limit counts every attempt. See
[routing policies](model-aliases.md#routing-several-targets-per-alias).

**On a member's own key.** A request served by a [member's own provider and
key](byok.md) writes a row too, with `byok = true`, the member's `user_id`, **no
billing group** and the model name `my/<name>`, priced at the member's own price
rows (an unpriced model has no cost). It is for their information only: it
reserves nothing and counts in no quota (including the rebuilds from the
ledger), and no group, billing or administrator report adds it up. It shows in
the member's own usage as a separate total.

## The request log

![The Requests page: every request, newest first, with filters and CSV export.](screenshots/requests-log.webp)

**Reports by provider, and the console's charts.** `GET /api/admin/reports/usage`
(and `/api/me/reports/usage` for the caller's own) takes `group_by=provider`:
the provider that served the request, read from the model that served it, so a
request sent to an alias and routed to a model on another provider counts for
that provider. Rows whose model has since been deleted appear as
"(unknown provider)". Adding `split_by` (`group`, `user`, `model` or `provider`;
not `user` on the personal route) to a `group_by=day` report returns one row per
day and breakdown value; the console's usage charts draw from exactly this, in
the billing currency, with the largest six series plotted and the rest as
"Other".

The reports add rows up; the request log lists them. It shows one line per
request, newest first: time, person, billing group, the model asked for and the
model that served it (the alias and its target when an alias was used), tokens in,
out and cached, cost, latency, status and source (`api_key` when a gateway API
key authenticated the request, `token` for a sign-in token or session). A request
that fell back to another target of an alias has one line per attempt, with the
attempt number.

**It never carries content.** The listing reads named metadata columns only.
`assistant_text` and `error_message` are not selected, so neither the reply nor a
provider error that echoed the prompt can reach the API, the console or the CSV.

| Route | Who | Notes |
|---|---|---|
| `GET /api/admin/requests` | administrators | Every request. Filters: `period` or `start` and `end` (as for the reports, default the current month), `user_id`, `group_id`, `model`, `status`. |
| `GET /api/admin/requests.csv` | administrators | The same filtered set as CSV. |
| `GET /api/me/requests` | any signed-in person | Only the caller's own requests. Same filters except `user_id`, which is ignored: the user is fixed to the caller. |
| `GET /api/me/requests.csv` | any signed-in person | The caller's own, as CSV. |

Both listings use the standard pagination envelope (`items`, `total`, `limit`,
`offset`; 50 rows by default, 200 at most). `model` matches either the alias the
caller asked for or the model that served the request. `status` is one of
`in_progress`, `blocked`, `completed`, `client_disconnected`, `upstream_error`.
Unlike the reports, the log includes `in_progress` rows, so a request that never
settled is visible.

The CSV writes cost as a plain decimal string, never a float or scientific
notation, and prefixes a text cell that starts with `=`, `+`, `-` or `@` with an
apostrophe so a spreadsheet does not run it as a formula. An export holds at most
100,000 rows; a larger set is refused with `export_too_large` rather than cut, so
narrow the period or add a filter. In the console, administrators find it under
**Requests**, and everyone has **Your requests** in the sidebar.

## Running without a ledger

A deployment that wants routing, keys, model access control and redaction — and
does not care what anything cost — can turn the ledger off:

```bash
GATEWAY_ACCOUNTING__ENABLED=false
GATEWAY_QUOTA__ENABLED=false     # required; see below
```

Three things to know.

**Off means no row, not a row of zeros.** Nothing is written, because a row
saying a request cost nothing cannot be told apart from one where the
arithmetic failed — and keeping those distinguishable is what
`usage_source`, `cost_source` and `own_prices_fallback` exist for. `finalise`
returns before the price arithmetic as well, since every figure it computed
would be discarded.

**The report says so.** An empty usage report is otherwise indistinguishable
from an idle week, so `_disclosures` leads with a line stating that metering is
off, that the report covers nothing, and that requests are still served and
access still enforced.

**Quotas without a ledger are refused at startup**, and the error names the
other flag. Counters are a cache rebuilt from `usage_records` — which is why
flushing Valkey alone does not reset a limit — so with no ledger every counter
comes back at zero and *every ceiling silently passes*. A quota that refuses
nobody is worse than no quota, because somebody configured it and believes in
it. The asymmetry is deliberate: metering without quotas is fine, quotas
without metering is incoherent.

(Knowledge ingestion runs in the chat, metered through the embedding
endpoint.) The consequence this section is here for: ingestion bills through
the same path, so an unmetered deployment records no indexing spend either — and
a large ingestion run can cost more than the chat traffic it serves.

## Three cost figures, one meaning each

| Column | Meaning |
|---|---|
| `cost` | What **we charge**. Quotas and reports read this. |
| `computed_cost` | Always **our arithmetic** — tokens × our price table. |
| `upstream_cost` | Always **the counterparty's** figure, when one is reported. |

`cost_source` says which figure billed: our prices, or the counterparty's
reported cost (billing mode is a per-provider choice). Both figures are recorded in both
modes, so a divergence is always reconstructable.

`own_prices_fallback` is the value that must never appear silently: a
pass-through provider reported nothing, so the row was charged from our price
table instead. It is stamped, not hidden. A client that hangs up mid-stream
always lands here — the provider served the tokens but sent no usage, so the
tokens are counted locally and billed from our prices.

**An unpriced model reserves nothing, so it has no cost ceiling at all.**
`unpriced_model_count` on the provider listing is the warning; treat it as an
open invoice waiting to happen.

### Two prompt conventions, and they are opposites

OpenAI's `prompt_tokens` **includes** cached tokens; Anthropic's
`input_tokens` **excludes** them. Each surface therefore has its own named
reader in `accounting/cost.py`. They must not be merged into one tolerant
parser: a tolerant parser silently double-counts (or under-counts) one of the
two vendors, and neither error is visible on a single request.

What *is* tolerated across names is **spelling**: there are four names for the
cache-write quantity (`_CACHE_WRITE_KEYS`), because vendors name the same
quantity differently. Reading only one would bill those tokens at the input
rate. The distinction from the rule above is the point — those differ in
meaning, these differ only in spelling.

## Images: a price per image, and per extra megapixel

An image model is billed `per_image` for each picture, or its own rate for a size
in `per_image_by_size`; a model that also has `per_extra_megapixel` adds that
rate per megapixel above the first (`per_image + max(0, MP - 1) x rate`). The
megapixels come from the provider's `usage.out_images_mpx` when it reports one,
else from the size. See [Images](gateway.md#images-v1imagesgenerations).

## Speech: input-token pricing

A speech model is priced on the text sent to the synthesizer, using its
`input_per_mtok` rate. The gateway estimates the input tokens before the call and
settles from that estimate when the provider returns only audio bytes; there is
no token usage frame to invent. See [Text to speech](gateway.md#text-to-speech-v1audiospeech).

## Audio: a price per minute

A transcription model is priced per **minute** of audio (`per_minute` on the
price row) and metered per **second**: the ledger's `audio_seconds` is the
billable quantity and the cost is `seconds / 60 × per_minute`. Like an image
row, an audio row shows real cost against zero tokens, and the usage reports
carry an `audio_seconds` figure (and a CSV column) beside `images`. The seconds
come from the provider's reported duration where it gives one, otherwise from
the file's header, otherwise from its size; `audio_seconds_source` on the row
says which, and a size-based figure is counted as an estimate. The reservation
before the call is the file's measured length, or a pessimistic bound from its
size when it cannot be measured. See
[Speech to text](gateway.md#speech-to-text-v1audiotranscriptions).

A live session ([Streaming transcription](gateway.md#streaming-transcription-v1realtime))
is one row too, billed on the audio *received* (always `measured`), with a
reservation of 60 seconds up front and top-ups of 60 seconds as it goes.

## Web search: a price per request

A search this gateway runs against a backend of its own (`POST /v1/search`, or
the passthrough `POST /v1/search/{backend}`) is billed **per request**, at a
price an administrator sets for that backend on the **Web search** screen. One
search is one request, whatever the number of results. The vendor's real
invoice is settled outside the gateway; this price is what Pystino charges and
reports.

**Three states, kept apart on the row.**

| State | `cost` | `search_price_id` | How you get there |
|---|---|---|---|
| unpriced | 0 | null | no price was ever set for the backend: where every backend starts |
| billed out of band | 0 | the price row | a price of **0**: you settle the vendor's invoice yourself, and say so |
| priced | price × requests | the price row | any other price |

Unpriced is the gap, and reports name it ("N web search(es) had no price set",
and a count beside the searches column), so the total reads as a floor. A price
of 0 is a decision and is not reported as a gap. Upgrading therefore bills
nothing you did not set a price for.

**Prices are effective-dated and append-only**, like model prices. Setting a
price adds a row that applies from its start time (now, or a later time to
schedule a change); nothing edits or deletes a row, so a change never rewrites
what an earlier search was billed. A price is per backend (`exa`, `linkup`, the
plugin name the ledger records as `own_search_backend`), with an optional
per-tier override for a backend whose tiers cost differently: a search that
reports a tier takes that tier's price when it has one, else the backend's.
The gateway runs every search at the vendor's default depth and records no
tier, with one exception: a unified search that asks for page text
(`include_text`) on a backend that charges for it records the tier `text`, so
you can price those calls separately ([Web search](search.md#metering-and-prices)).
Without a `text` price row the backend's own price applies. Prices are read at the
moment the request starts.

**What lands on the row.** `cost` (in the billing currency), `cost_native` and
`cost_currency` (in the price's own currency, with `cost_fx_rate` when it
differs), `computed_cost`, and `search_price_id` naming the price row. A price
in another currency converts at the day's rate (ADR 0054); with no rate
available the search is recorded unpriced and an error is logged, never billed
at a guessed rate. A search is billed whether or not the vendor answered, for
the reason it is counted whether or not it did: the request was made.

**Quotas count it like any other cost.** A cost rule sees the search price in
the reservation and in the settled figure, and a request-count ceiling for
searches (`own_search_requests`) still bounds volume as before. The gateway
does not itself run searches inside a chat completion; a provider's own
server-side searches are a different thing (`search_count`, priced by the
model's `per_search` rate, ADR 0058).

**Searches made before a price existed are not repriced.** Their rows keep a
cost of 0 and a null price reference, and reports continue to count them as
unpriced.

## Abandoned streams

When a client disconnects mid-stream, the gateway stops reading from the provider and
bills an estimate from what it saw. Reasoning that the provider never streamed is
therefore not counted for those requests, so the ledger can show less than the
provider charges. This is deliberate: reading on would make the provider finish an
answer nobody reads.

## Money is a string, end to end

- The column type is `Numeric(24,12)` through a `Money` TypeDecorator; in
  Python and JSON, money is a string. `Numeric` round-trips zero as
  `Decimal("0E-12")` — a float anywhere in the path turns that into `0.0` and
  the ledger starts lying in the twelfth decimal.
- **Never parse an amount into a float**, including in the browser.
- Stored precision is twelve places and is real — it is kept. *Displayed*
  precision is at most three, defaulting to milli-units: `formatMoney` in
  `packages/ui`, `format_money_prose` in `gateway/types.py`. The default is
  **opt-out** (`{ exact: true }`), because when it was opt-in four of the five
  screens leaked twelve decimals by saying nothing. `€12.50` is not written
  `€12.500`, and a real amount **never renders as zero** — it reads
  `< €0.001`, because `€0.00` for genuine spend makes the ledger look broken.
- Admins reach full precision with the **Exact figures** toggle in the console
  identity menu (a `MoneyPrecisionContext`); a bare `formatMoney` call made
  outside `<Money>` has to read it by hand.
- All prices and quotas share one currency (`GATEWAY_BILLING_CURRENCY`). A
  model priced in anything else is **refused rather than converted**: a silent
  exchange rate produces invoices that look right and are wrong.

## Usage tags: a session's own cost

A client may label its `/v1` requests (chat completions, responses, messages)
with an `x-pystino-tag` header: printable ASCII, at most 128 characters; an
invalid label is ignored, never an error. The gateway stores it on the usage row.
`GET /v1/pystino/usage/tags?tag=a&tag=b` (1 to 100 tags, optionally between
`since` and `until`) then returns, per tag that has usage, the number of
requests, prompt, completion and cached prompt tokens, the cost with its
currency, and the first and last time. It reads **only the caller's own
requests** (another user's tag of the same name returns nothing) and only
gateway usage: bring-your-own-key rows and requests still running are left out,
which is the figure a quota counts. Cerea's agent proxy tags every request with
the coding session so the chat can show a session's and a turn's cost.

## Quotas

![The Quotas page: each rule with its usage bar, and quota health below.](screenshots/quotas.webp)

The quota engine is reserve-then-settle over stacked,
multi-granularity rolling windows: global, group, user and API-key rules can
all apply to one request, and **all of them must pass** — a permissive rule
must not raise a ceiling someone else set.

- **Why reserve:** without a reservation, N concurrent requests each read the
  same under-limit total and all proceed; the budget is exceeded by however
  much N was. The reservation is a tentative debit that settles into the real
  figure afterwards. Admission under concurrency is verified against real
  Valkey by `scripts/test_quota_race_live.py`, which drives 40 concurrent
  clients and gets exactly the arithmetic number admitted.
- **Overrun policy:** the request that crosses the limit is *admitted* (it
  reserved before anyone knew); the **next** one gets a 429. There is no
  mid-stream cutoff via `max_tokens` clamping — that is a deliberate choice,
  not a gap. What is reserved, and the bound on how far a cap can be passed, is
  [below](#what-a-request-reserves-and-how-far-a-cap-can-be-passed).
- **A spent quota and a rate limit are different 429s.** A request the quota
  refuses answers `429` with `type: insufficient_quota`, `code: quota_exceeded`
  and a `retry-after` header holding the seconds until the window resets; a
  plain rate limit answers `429` with `type: rate_limit_error`, `code:
  rate_limited`. A client that must tell them apart (waiting helps for one, and
  for the other only the reset or a larger quota does) reads the `code`. The
  Cerea chat does, and says the quota is used up instead of asking the user to wait.
- **Billing periods are calendar-based** (monthly, etc.) and are *not* rolling
  windows; a rolling window and a billing period answer different questions and
  the model keeps them apart.
- **Valkey holds the counters; it is never authoritative.** With Valkey gone,
  quotas fall back to the database and evaluate correctly, just more slowly.
  The counters rebuild from the ledger — which is also why flushing Valkey
  alone does **not** reset spent quota: clear both `usage_records` and the
  counters, or let the gateway restart and rebuild.
- An admin reset (`POST /api/admin/limits/{id}/reset`) zeroes a quota's
  *consumption*; a reason is optional and recorded in the audit log when given.
  Billing history is never touched.
- A rule that is enforced **per user** (a group rule applied to each member, or
  a global rule applied to each user) can also be reset **for one user**: the
  same endpoint with `"user_id": "<id>"`. That user's count for that rule goes
  back to zero and nobody else's moves. A shared rule (a group's total, a
  global total) has no per-user count, so naming a user on it is refused
  (`422`); a user who is not subject to the rule (not a member of its group) is
  a `404`. `GET /api/admin/limits/{id}/resets` lists both kinds, the per-user
  ones with the user's email. A per-user reset is stored as a `quota_resets`
  row carrying `user_id`, audited as `limit.reset`, and is deleted with the
  user on erasure (it would otherwise read as a reset of everyone) and moved to
  the surviving account on a merge.
- **Quota usage** (`GET /api/admin/quota-usage`, and `/{user_id}`) shows, per
  user, every active rule that applies to them: their own `scope=user` rules,
  the global each-user rules, their groups' per-member rules, and the shared
  group or global totals they count towards (marked shared, with the shared
  figure). Each carries the figure for that user, read
  through the engine so resets apply, the window, when it next resets (a
  calendar period's end; for a rolling window, the estimated moment its oldest
  counted use leaves it) and the latest reset with who made it. An each-user
  rule that a user's override replaces is listed as *replaced*, not as a
  second budget. Non-administrators get `403`. The console's **Quotas** screen, on its **Usage and resets** tab,
  is the one place quotas are reset: a per-user rule with `user_id`, a user's
  own rule and a shared total whole (the dialog names everyone a shared reset
  counts), and a *replaced* rule offers no reset, matching the API's `422`.

### Group rules: the total, or each member

A group rule caps **who** its budget belongs to, chosen when the rule is
created (`applies_to`; immutable like the scope and window, because either
change would abandon the consumption already counted):

- **`aggregate`** (the default, and every rule that predates the choice): one
  budget for the group's total. Every request *billed to* the group counts,
  by all members together — including an API key's spend, which counts for
  the key's owner as a member.
- **`each_member`**: one budget per member of the group. A request billed to
  group G by user U counts against U's own share and nothing else: U's usage
  billed to other groups does not count, and other members' usage does not
  count. Spend through an API key counts against the key's owner. A member
  is a holder of a membership in the group; a request that has no user at
  all (no path reserves one today) would skip per-member rules, because
  there is nobody to attribute the spend to.

Where both kinds exist on one group, **both are enforced** — a request must
pass every rule that matches it, as everywhere. Neither kind raises the
other: a per-member rule does not lift the group ceiling, and the group
ceiling does not absorb a member's overrun.

A worked example, on one group with a €500 aggregate rule and a €50
per-member rule, both monthly:

| Situation | Aggregate (€500/month) | Per member (€50/month) |
|---|---|---|
| Ada has spent €30 this month, Bill €20 | group total €50 — fine | each share fine |
| Ada reaches €50 | still fine (group at €50) | **Ada refused**, Bill unaffected |
| The group together reaches €500 | **everyone refused** | irrelevant once the aggregate refuses first |
| Ada bills €40 of her spend to a *different* group | does not count here | does not count against her share here |

A member can see their own share on the usage page (`/v1/pystino/usage`,
`/api/me/limits`): a per-member rule appears as *their* limit with *their*
own consumption, marked `"applies_to": "each_member"`. It never shows
another member's spend, and a 429 for a per-member rule says the member's
share ran out — a 429 for an aggregate rule says the group's total did.

Operationally, a per-member rule is one counter key per member: the health
view and **Reconcile** expand to one row per member (each member's budget is
enforced independently, so drift is per member too), and seeding a new rule
primes the members who already spent in the window. The rules list carries
no single consumption figure for a per-member rule — the per-member figures
live in the health table.

### Everyone's own ceiling: a global rule per user

A **global** rule has the same choice (`applies_to`, immutable, and only
offered at global scope):

- **`aggregate`** (the default): one budget for everything the gateway serves,
  all users together.
- **`each_user`**: one budget **per person**, counted over everything that
  person spends: through every group they bill to, personal usage, and API
  keys they own (a key's spend is its owner's). Nobody needs a rule of their
  own and nobody needs configuring: a user created tomorrow is capped from
  their first request. "Each person may spend at most €20 per month" is one
  rule.

A per-user rule counts under the person's ordinary **user counter**,
`user:<id>`, the same one an explicit `scope=user` rule for that person reads.
The two mean the same quantity (that person's total spend), so for the same
metric, window and reset they are one counter: one reserve, one settle and one
refund per request however many such rules apply, and seeding or reconciling
either repairs both. Counters stay apart where it matters, because a quota
**reset** is part of the counter key: resetting the global rule restarts every
person's count for it without touching an explicit user rule's counter, and
the other way round. The same holds for a reset **for one user**: it moves only
that person's counter for the each-user rule to a new key, so for them the rule
counts from zero while their own `scope=user` rule keeps its count, even though
the two normally share one counter.

Interactions, all of them the ordinary *all rules must pass*:

- With a **group aggregate** or **per-member** rule: independent; any of them
  can refuse. A person can be inside their group share and over their personal
  ceiling (they also spend through another group), or the reverse.
- With a **global aggregate** rule: also independent. The aggregate caps
  everyone together, the per-user rule caps each person; whichever is reached
  first refuses.
- With an explicit **`scope=user`** rule for one person: both apply and the
  lower ceiling binds. An ordinary `scope=user` rule **cannot raise** that
  person above the global per-user ceiling. To give one person a different
  figure, higher or lower, mark their rule as an override; see below.
- A request with **no user** (no path reserves one today) skips per-user
  rules, as it skips per-member ones.

A refusal reads `global per user limit of 20 cost per month exceeded (current
20)`: the figure is the person's own total, never anyone else's. A person sees
the rule in `/api/me/limits` and `/v1/pystino/usage` as their own limit with
their own consumption (`"scope": "global"`, `"applies_to": "each_user"`), and
quota notifications (ADR 0052) for it go to the person whose budget it is: one
user's crossing never mails another user who asked to hear about the same rule.

Operationally the rule is one counter per user, and the cost of that is paid
in the maintenance paths, not on the request path (its query budget is
unchanged, which `test_query_counts.py` pins). Seeding a new rule, the cold
rebuild, **Reconcile** and the health view reach every user, and each does it
with one grouped ledger query per rule rather than one per person (seeding and
the cold rebuild first ask which users spent in the window). Health and
Reconcile list a row per user, including users with no usage, because drift
can be a counter that should be zero. The admin rules list carries no single
consumption figure for a per-user rule.

#### Overriding the per-user ceiling for one person

A `scope=user` rule can be created with **`overrides_each_user: true`** (the
console's "Overrides everyone's ceiling" checkbox, offered only for a rule on one
person). For that person it **replaces** every global `each_user` rule with the
**same metric and the same window** (same rolling length, or same calendar
period): they are held to the override's limit, which may be higher or lower
than the global one, instead of the global one. "Everyone has €20 per month,
Ada has €100" is two rules: the global `each_user` rule and Ada's override.

What an override does not touch: it replaces only the matching global per-user
rules, so a per-user rule for another metric or window still applies to that
person; and everything else still applies and can refuse them: the group
aggregate and per-member rules, the global aggregate rule, API-key rules, and
any other ordinary `scope=user` rule for them (a tighter one still binds, and
may sit beside the override for the same metric and window: the override flag is
part of a rule's identity). An inactive override replaces nothing. The flag is
fixed at creation, like `applies_to`, and is only valid on `scope=user`: the
API answers 400 elsewhere and a database check constraint refuses it
regardless of writer.

It is applied when the rules are loaded, so the request path costs no extra
query (`test_query_counts.py`). The override reads the person's `user:<id>`
counter for that metric and window, the same one the global rule reads, so
creating, deactivating or deleting an override moves no counter and loses no
count: the person's total is simply judged against another figure from the next
request. Seeding, the cold rebuild and **Reconcile** are unchanged. In the
health view the person's row for the replaced global rule is **omitted** (it is
not enforced on them); the override's own row, with the same counter and
ledger, is there instead.

A person sees the override in place of the global rule in `/api/me/limits` and
`/v1/pystino/usage` (`"scope": "user"`, `"overrides_each_user": true`, their
real ceiling and consumption), so the chat's usage page needs no change.
Notifications (ADR 0052) follow the rules that are evaluated: the override
notifies like any user rule, and the replaced global rule does not notify that
person.

### Limiting a rule to one provider or one model

Any rule can name a **provider**, a **model**, or both (`provider_id` and
`model_id` on `POST /api/admin/limits`; the console's "Provider" and "Model"
pickers). The rule then counts, and limits, only the requests that provider or
model **serves**. Every scope and every `applies_to` works with it, so one system
covers:

- "OpenAI at most €500 a month" for the deployment (global, aggregate, provider);
- "Research at most €200 a month on Anthropic" (group, aggregate);
- "each user at most €20 a month on Anthropic" (global, `each_user`);
- "this CI key at most 1,000 requests a day on `claude-opus`" (API key, model).

A rule with neither is on all usage, exactly as before. Existing rules are
unchanged.

**What counts.** The model that **served** the request. A request sent to an
[alias](model-aliases.md) is checked, and counted, against the alias's chosen
target and that target's provider, never the alias. A request that failed before
reaching the provider writes no row, so it counts for nothing, as for any rule.
The ledger row records both the serving model (`model_id`) and the serving
**provider** (`provider_id`, written with the row), and a rule sums by whichever it
names, so changing the catalogue later cannot move or lose spend: **repointing a
model to another provider** leaves its past rows with the provider that served
them, and **deleting a model** leaves its rows counted for their provider. (Rows
from before migration 0089 were attributed to their model's provider at upgrade
time, best effort: a model repointed earlier counts for its current provider, and a
row whose model was already deleted has none.) A model rule sums by `model_id`, so
rows of a deleted model are no longer in it. A filtered rule has a counter of its
own and is seeded, rebuilt and reconciled from the ledger like every other rule.

**A rule on a model is the model alone.** Naming both a provider and a model
stores only the model (a provider repoint must not silence the rule); the console
and API show the model's provider beside it.

**Several targets and no fallback.** The check runs before the request is sent,
against the target the alias selected. If that target's provider (or model) is
over a provider or model limit the caller is **refused**: the request is not moved
to the alias's next target, whatever the alias's routing says. A limit with no
filter keeps the alias behaviour described in
[routing](model-aliases.md#3-fallback). The refusal is the usual `429` with
`code: quota_exceeded` and a `retry-after` header, and its message names what was
limited and when it frees up:

    Quota exceeded. global per user limit of 20 cost per month on Anthropic exceeded (current 20.4)

The provider or model name sits in the window's slot, in the same sentence shape
as every other quota refusal, so a client that parses these messages (Cerea does)
keeps working and shows "per month on Anthropic". When it frees up is in the
`retry-after` header (seconds), exactly as for any quota: a calendar window resets
at its boundary, a rolling one by estimate.

**Your own key.** A request served by a member's own provider and key
([BYOK](byok.md)) is in no quota, so it is neither counted by a provider or model
rule nor blocked by it. Because of that, a rule cannot name a member's own
provider or model (400); nor an alias (400: name the target model instead).
The model must belong to the provider when both are given.

**Web search is not a filter target.** A built-in web search's count and cost are
recorded on the *language model's* request and reserved against that model's
target; they are not a separate row on the search backend. So a provider or model
filter is refused (422) on the `own_search_requests` metric and on search backends
and search tiers, and a provider limit such as "Anthropic at most €20" **includes**
the search surcharge of the requests it served. Only a standalone `/v1/search` call
is a search request on its own; limit those with an unfiltered `own_search_requests`
rule.

**Not editable, like the window.** The filter decides which counter the rule
reads, so changing it would abandon the consumption recorded so far. Delete the
rule and add the one you want. At most one rule per scope, metric, window,
`applies_to` and filter (409 otherwise); a provider's rule and one of its model's
are different rules.

**Overrides.** A user rule with `overrides_each_user` replaces only the global
each-user rule with the same metric, window **and filter**: Ada's "€100 a month"
does not lift "each user at most €20 a month on Anthropic".

**Deleting a model or provider a rule names is refused (409).** The answer lists
the rules; delete or change them under Quotas first. (`limit_rules` references both
with ON DELETE RESTRICT: a cost cap must not vanish with the model, nor be widened
to all usage.) No catalogue refresh or import deletes models, so none can remove a
rule's target. Search backends, whose total delete removes their tiers, cannot be
named by a quota.

**Seeing it.** `GET /api/admin/limits` returns `provider_id`, `provider_name`,
`model_id` and `model_name` (null on a rule on all usage). A person's own
`/api/me/limits` and `/v1/pystino/usage` list the provider and model rules that
apply to them with `provider_name` and `model_name`; Quota usage shows the filter
beside the window. Performance: no extra query on the request path (the provider
and model names come in the rule query; the match is made in memory, and a
counter read is one batched read as before). Only the database fallback and
seeding add a `model_id IN (...)` condition, served by `ix_usage_model_created` and `ix_usage_provider_created`, which migration 0090 builds `CONCURRENTLY` on PostgreSQL (no write lock while they build). Migration 0089 adds the columns and backfills `usage_records.provider_id` with one UPDATE; its ADD FOREIGN KEY and that UPDATE block inserts into the ledger until it commits, so run it in a quiet moment on a large ledger.

### Quotas users set on themselves

A user can limit themselves, and any one of their own API keys, from the
self-service API (`POST /api/me/limits`; the console's Quotas page). The options
are the administrators': metric, rolling window or calendar period, and an
optional provider or model. The scope is the caller, or the key named by
`api_key_id` (a key the caller owns); a rule cannot be made per member, per
user, a global rule or an override.

Such a rule is an ordinary rule marked `self_imposed`. Rules add up and every
matching rule must pass, so a self-imposed quota can only **tighten**: one set
above an administrator's ceiling never binds. The Overview page offers this: "Add a quota" on the Quotas card, and a
"Quotas" action on each active key. `POST /api/me/limits` takes the model by
`model_id` or by `model_name`. A user can change the name or limit of, or
delete, only their own self-imposed rules (`PATCH` and `DELETE
/api/me/limits/{id}`; anything else answers 404), and cannot change a rule's
window, filter or scope afterwards: delete it and add the one wanted. At most 20
per user. `GET /api/me/limits` lists them with the rules that constrain the user,
and `GET /api/me/keys/{id}/limits` lists a key's. Administrators see them in the
rule listing (`self_imposed`) and can delete or switch them off. Deleting a key
permanently, or a user, deletes their self-imposed rules.

### Rebuilds replace; they never add

Every path that fills a counter from the ledger (the start-up rebuild, seeding
a new or re-activated rule, and reconcile) **sets** the counter to the
ledger's figure. A calendar counter is overwritten with the period's own TTL;
a rolling window has the buckets it reads deleted and the total written into the
newest one. Because it is an overwrite, running it twice, or on a counter that
is already right, changes nothing. (An earlier version added the ledger onto
the counter, so a restart counted everything since the rule was created twice.)

**Cold is read from the counters, not from a marker.** At start-up each active
rule's current window is read; a window whose counter reads zero is rebuilt from
the ledger and a window with a value is left alone. One worker is elected with a
60-second `q:rebuild-lock` so N workers starting together run one ledger query,
but nothing depends on the election. There is no permanent "seeded" marker any
more: it was a second fact to keep true alongside the counters and it was not.
An idle deployment costs one query per rule and writes nothing.

**What a replace can lose.** The ledger is read, then the counter written; they
are not one transaction and nothing is locked, so admission keeps working. An
increment landing between the two, and a reservation in flight at that instant
(counted by the counter, absent from the ledger until it settles), are
overwritten. The window is one ledger query long, the loss is bounded by the
traffic in flight over it, and it errs *low*, never high, so it cannot refuse a
request that should have been admitted. The next reconcile or the window rolling
over repairs it.

### Quota health and reconcile

`GET /api/admin/quota/health` (admin only, read-only) lists every rule's
current window: the counter value, the ledger total, what running requests have
**reserved**, the **difference** (counter − ledger − reserved; positive means
over-counted, which refuses early), the TTL of
the counter key, the number of rows still `in_progress` after 30 minutes
(excluded from the ledger total, and the first suspect for a difference), and
whether the rebuild lock is held. A counter the store cannot read is reported as
`null`, never as zero. The same figures are the **Quota health** panel on the
Quotas page of the console. Without a browser session, `docker compose exec
gateway pystino quota health` prints the same figures as JSON; it is what
the deploy kit's `tools/diagnose` attaches to a report.

`POST /api/admin/quota/reconcile` (the panel's **Reconcile** button) recomputes
every *active* rule's current window from the ledger with the replace semantics
above and returns each window's before and after. It is recorded in the audit
trail as `quota.reconcile` with the counts of windows and of windows corrected,
and no figures. Run it when the health panel shows a difference.

A **conservative automatic reconcile** also runs every four hours inside the
gateway (no setting, no extra process; one run at a time through the rebuild
lock, and the first run comes one interval after a start). It corrects a window
only when the counter differs from the ledger by at least `max(EUR 0.50 for a
cost rule, 2% of the rule's limit)` **and** the window has no row `in_progress`
at that moment; anything else is left for the next run. The replace is the
manual one's, so resets are honoured. The in-flight guard is what makes an
unattended overwrite safe: a request in flight holds a reservation the ledger
cannot see yet, and a replace would drop it (its later settle would then
subtract what the counter no longer holds). With nothing in flight there is
nothing to lose, so the loss that kept this from running on a timer does not
arise. Each run that corrects something is audited as `quota.reconcile.auto`
(counts of windows checked and corrected, no figures) and logs one line per
corrected window with the rule, before and after.

A large difference while a request is running is not drift: its reservation is
in the counter and its row is not in the ledger until it finishes. The health
view therefore reports it separately. Each `in_progress` row records what
admission reserved for it (`reserved_tokens`, `reserved_cost`,
`reserved_own_searches`), and **Reserved by running requests** is the sum of
those over the rows in the window, plus one request each for a `requests` rule.
The **difference** is then `counter − ledger − reserved`: only what is left
over, which is real drift. It is a measurement and not "counter minus ledger"
on purpose: the subtraction would also swallow genuine drift into the
reservation. A request that began before these columns existed reserved an
unknown amount, so it counts as a request and nothing more, and its window
still shows the whole difference. The automatic run still skips windows with a
row in flight, as above.

The same figure is the `reserved` field beside `current_value` on the quota
usage responses (the limits list, `GET /api/admin/quota-usage/{user_id}`,
`GET /api/me/limits`, and the `limits` of `GET /v1/pystino/usage`). It is
null when it cannot be told (the counter was served by the database fallback,
which holds no reservations, or could not be read); an older client that does
not read it sees `current_value` exactly as before, which is spent plus
reserved. The console draws the spent part of a quota bar solid and the
reserved part after it **hatched**, with the legend *Reserved by requests still
running*; the caption counts only what is spent.

### Stale requests are closed, and their reservation handed back

A request is `in_progress` from admission until its settle. If the process
serving it dies in between, nobody settles: the row stays `in_progress`, the
counter keeps its reservation until the window rolls, and reports say "still in
flight" about something that ended days ago. Every fifteen minutes, in the same
background loop as the automatic reconcile (no setting), the gateway looks for
rows still `in_progress` **after one hour** and, for each:

- finalises it as `client_disconnected` with `error_code = abandoned`, the cost
  **estimated from the prompt** by the same path every estimated row takes
  (`usage_source = estimated`, our own prices): the request ended without a
  final usage report, which is what that status already means, and a new status
  value would reach every consumer that parses it (the console, Cerea) at once.
  The error code is what tells a report the two apart;
- settles its reservation against that estimate, so the counter ends holding
  the row's charge and no longer the reservation. Only windows the reservation
  can still be in are touched: a calendar period that has ended, a rolling
  window the request has aged out of, and a counter reset after the request
  began no longer hold it, and a row from before the reserved amounts were
  recorded reserved an unknown amount, so it is closed without touching the
  counter (the automatic reconcile repairs its window once nothing is running in
  it);
- is audited (`quota.sweep.abandoned`, counts of rows and of windows corrected,
  no figures) and logged with the request id, the user and the model.

One hour is twice the half hour the health view has always used for "stale". The
shared upstream client has no read timeout (a stream idles between tokens), so no
request is bounded in principle; a request that really did run longer than an
hour would be closed early and later settle on top of the sweep, a one-off
counter error the next reconcile repairs, against leaving every crashed
request's reservation in the counter until its window rolls. A report's note
"still in flight; they will appear once complete" is now said only of rows
younger than that: an older one is described as never having reported its usage,
which the clean-up will estimate.

### What a request reserves, and how far a cap can be passed

Admission reserves **the prompt plus a realistic completion**, not the prompt
plus `max_tokens`. `max_tokens` is a ceiling, and agent clients (opencode among
them) send very large ones: reserved at the model's price, a single request on
an expensive model held several euros and refused a user who was nowhere near
their cap. The completion part is now `min(max_tokens, typical)`, where
*typical* is the **90th percentile** (nearest rank) of the completion tokens of
the model's last 500 completed requests over the past week whose provider
reported usage, never below 512, and cached for ten minutes per model. A model
with fewer than 20 such requests has no history to speak of and uses
`default_max_output_tokens` (4096), the figure that already meant "what we
assume a request may cost before we know". This covers the chat-shaped
surfaces (`/v1/chat/completions`, `/v1/responses`, `/v1/messages`); embeddings,
images, OCR, transcription and search reserve what they always did. There is no
new setting. The settle is unchanged: the real cost replaces the reservation.

**The bound.** A request is refused when the counter (spent plus reserved) has
*reached* the cap, **or, for a cost cap, when the headroom left is smaller than
the least the request can cost**: its prompt (or estimated input), and at least
the per-request price of a search, an OCR page, an image or an audio minute. A
cap with EUR 0.001 left therefore refuses a EUR 0.007 search instead of
admitting it. Only the completion of a chat-shaped request and the searches its
model may choose to run are guesses, so only those are left out of the minimum.
Caps on tokens, requests and own searches keep refusing only at the limit
(ADR 0009). The cost check applies to every rule scope (group, per member, per
user) and window kind (rolling or calendar). What changes with realistic
reservations is that a reservation can now be smaller than the
request's real cost, which was impossible while it was the worst case. The cap
can therefore be passed by at most: the last admitted request's own real usage
(as always), plus, for every other request of that window still running at that
moment, the amount by which its real cost exceeds what it reserved, which is at
most `max_tokens − typical` completion tokens at the model's price. About one
request in ten exceeds its reservation at all (that is what a 90th percentile
means), and a window with no request in flight has no excess to count. Once
requests settle the counter holds their real cost, and from the moment it
reaches the cap every further request is refused until the window rolls or is
reset.

Not covered: a request with `n > 1` reserves one typical completion in all, not
one per choice, so its excess is larger in proportion; and a
model whose recent answers are shorter than what a new kind of caller asks for
(a switch from short chats to long code generation) reserves too little until
the ten-minute cache and the week's history catch up.

## Reconciliation

The reports can compare our ledger against a provider's own dashboard, row by
row. A row reconciles only when both sides have a reported figure
(`upstream_cost IS NOT NULL` on both) — which correctly excludes
`client_disconnected` rows, since the counterparty reported nothing for them.

### What the comparison covers

The comparison is per provider and covers only the rows that were compared, so
each provider's entry also says what it left out, by reason. Everything in the
period that is not compared is counted (blocked requests, which were never
billed, are the one exception):

| Reason | What it is |
|---|---|
| `in_progress` | the request had not finished |
| `upstream_error` | the provider returned an error |
| `no_usage` | no usage frame, so no cost |
| `estimated_disconnected` | usage estimated because the client hung up |
| `catalogue_priced` | priced from our catalogue; the provider reported no figure |
| `catalogue_fallback` | pass-through provider that reported nothing, priced from the catalogue |
| `other` | anything else without a provider figure |

The report reads, for example: "Compared: 2,259 request(s), 4.04 EUR. Not
compared: 171 request(s) priced from the catalogue (0.13 EUR), 3 request(s)
estimated after the client disconnected (0.08 EUR)." It is in the disclosures
on screen, in the API (`reconciliation[].not_compared`, `not_compared_requests`,
`not_compared_cost`, `coverage`; all nullable, shown once per provider) and in
the CSV (a second block under the totals, after a blank line, with its own
header). A provider with no compared row at all has no entry, because a
comparison needs at least one figure from the provider.

## Where a day is cut

Every report cuts days, and periods, in the one deployment time zone,
`GATEWAY_BILLING_TIMEZONE` (default `Europe/Rome`; ADR 0024): the user's usage
page, the admin reports, the overview, the CSV exports and calendar quotas all
read it, so they agree with each other. Each report says so: the API returns
`period.timezone` and `period.days_cut` ("Days are cut at 00:00 Europe/Rome
(UTC+01:00 at the start of this period)"; "Days are cut at 00:00 UTC" for UTC),
the console shows that sentence in the report header, and every CSV row carries
`timezone` and `days_cut`. Providers' own dashboards usually cut at UTC, so a
single day's figure can differ from theirs by the hours between the two zones;
a whole month matches once both cover the same instants. Set the variable to
`UTC` for a deployment that wants to reconcile day by day against providers.
(The in-memory SQLite used by unit tests groups by UTC day regardless.)

The estimated-usage disclosure names its cause. A request whose provider did
not report usage, and one whose client disconnected before the provider's final
usage report, are counted and explained separately
(`estimated_disconnected_requests` on each report row is the second kind), so
the report never blames the provider for a client that hung up.
