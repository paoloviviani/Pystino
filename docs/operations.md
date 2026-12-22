# Operations

Health, what to watch and what to do when something fails. Backups and upgrades are on [Deployment](deployment.md#backups).

## Health

| Address | Meaning |
|---|---|
| `/healthz` | the process is up (no dependencies) |
| `/readyz` | database reachable; `degraded` with a reason if Valkey or the privacy rules are not |

The console's **Summary** lists what needs a look. [Metrics](metrics.md) gives Prometheus figures.

## What can go wrong

- **Valkey down at start:** the gateway logs `COUNTER STORE DOWN` and answers quotas from the database until restarted with Valkey back. With `GATEWAY_QUOTA__FALLBACK_TO_DATABASE=false` it refuses; `GATEWAY_QUOTA__FAIL_OPEN=true` admits. An empty `GATEWAY_VALKEY_URL` is single-process development.
- **Valkey wiped while running:** counters read zero and limits are too loose. **Restart the gateway.** [Quota health](quotas.md#quota-health-and-reconcile) shows drift; **Reconcile** fixes it.
- **A provider out of credit:** [it is marked and you are mailed](providers.md#a-provider-that-is-out-of-credit).
- **A stuck request:** closed after an hour with an estimate.
- **A row left `in_progress` after a failed final write:** the same clean-up closes it.

## Reply text retention

Reply text stored for recovery is cleared after `GATEWAY_TRANSCRIPT_RETENTION_HOURS` (default 24, `0` keeps it), checked every `GATEWAY_TRANSCRIPT_SWEEP_SECONDS` (600).

## Behind a proxy

Set `FORWARDED_ALLOW_IPS` so the gateway trusts the forwarded headers; otherwise it believes requests are http and sign-out can break. Sign in and use the console on one address.

## Upgrading safely

Migrations only go forward. Snapshot the database first.

## The live checks

Scripts under `scripts/` check a running stack (database dialect, quota races, cache billing, TLS and more). They are for development; see [the developer notes](https://github.com/paoloviviani/Pystino/blob/main/docs/dev/verifying.md).
