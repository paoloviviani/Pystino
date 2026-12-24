# Failover and circuit breaker

For administrators: what happens when a target of an [alias](model-aliases.md) fails. A model called directly, and an alias with one target, **always show the user every error**.

## What falls back

| What happened | Next target? |
|---|---|
| connection error, timeout, `5xx` (incl. 529), `408`, `429` | yes |
| `401`, `402`, or `403` about credentials, billing or quota (ours, not the caller's) | yes, logged |
| unreadable provider credential | yes |
| the attempt is refused by quota | yes, except a provider or model quota on the rule's first choice (unless a target already failed upstream) |
| other `4xx` | no: shown to the caller |
| blocked by redaction | no |
| quota state unavailable | no (503) |

Each attempt is admitted against quotas, redacted under its target's rules and recorded. A stream falls back only if it cannot be opened; once text flows, a failure ends it. If all fail, you get the last error.

## A target that keeps failing

A circuit breaker stops requests paying for a dead target. A connection error or timeout, a `5xx`, or no first byte of a stream within the limit count; `4xx`, `429` and credit or credential refusals do not.

| State | Behaviour |
|---|---|
| closed | normal; 3 failures in a row open it |
| open | skipped for 30 seconds |
| probing | one request is let through; success closes it |

If **every** target is open, all are still tried. Streams already running are never cut. The state is per gateway process and forgotten on restart. **Routing** marks a skipped target (*Failing, skipped* or *Failing, being tested*); the alias API has `breaker_state`, and `/metrics` `pystino_route_target_down`.

## Configuring failover and the breaker

A deployment default is under **Failover defaults** on **Routing** (`GET`/`PATCH /api/admin/routing/settings`), picked up within ten seconds. An alias can override each (**Failover and circuit breaker** on its form; empty inherits).

| Setting | Default | Range |
|---|---|---|
| Upstream errors (`error_mode`) | `standard` | `standard`, `passthrough`, `all` |
| Targets tried per request (`max_attempts`), not counting a [pinned](model-aliases.md#2-session-stickiness) one refused by quota | 3 | 1 to 8 |
| Failures before a target is skipped (`breaker_failures`) | 3 | 1 to 100 |
| Seconds skipped (`breaker_cooldown_seconds`) | 30 | 1 to 86,400 |
| Seconds to wait for a stream's first byte (`breaker_first_byte_seconds`) | 300 | 1 to 3,600 |

| Mode | Behaviour |
|---|---|
| `standard` | the table above: an exhausted account at one provider is invisible while another target serves |
| `passthrough` | every answer from the upstream is shown, whatever its status; only no-answer failures move on |
| `all` | every error moves on, including `4xx`, so one bad request is asked up to `max_attempts` times |

**Administrators are mailed** when routing hides an error, at most once an hour per model (per gateway process; none without mail). Out-of-credit providers have their [own mail](providers.md#a-provider-that-is-out-of-credit).
