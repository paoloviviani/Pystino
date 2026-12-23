# Operations

For the operator of a running gateway: health checks, what to watch and what to do when something fails. Backups and upgrades are on [Deployment](deployment.md#backups).

## Health

| Address | Meaning |
|---|---|
| `/healthz` | the process is up (no dependencies) |
| `/readyz` | `503` when the database is not reachable. Otherwise `200`, with `"status": "degraded"` and a reason when Valkey does not answer or a privacy rule could not be read |

The console's **Summary** lists what needs a look. [Metrics](metrics.md) gives Prometheus figures.

## What can go wrong

- **Valkey down at start:** the gateway logs `COUNTER STORE DOWN` and checks quotas against the database, which is slower. It does not reconnect by itself: **restart the gateway** once Valkey is back. Two settings change what happens without counters (set them in [a `compose.override.yaml`](deployment.md#settings-that-envexample-does-not-list)): `GATEWAY_QUOTA__FALLBACK_TO_DATABASE=false` skips the database check and refuses every request, and `GATEWAY_QUOTA__FAIL_OPEN=true` then admits them all **without limits**.
- **Valkey wiped while running:** counters read zero and limits are too loose. **Restart the gateway.** [Quota health](quotas.md#quota-health-and-reconcile) shows drift; **Reconcile** fixes it.
- **A provider out of credit:** [it is marked and you are mailed](providers.md#a-provider-that-is-out-of-credit).
- **Privacy rules never loaded** (`/readyz` says so): the requests those rules govern are refused until the first successful read. Check the database, then the gateway's log.
- **A request that stays in progress in the log**, because a worker died or its final write failed: a clean-up closes it after an hour, with estimated usage.

## Reply text retention

Reply text stored for recovery is cleared after `GATEWAY_TRANSCRIPT_RETENTION_HOURS` (default 24, `0` keeps it), checked every ten minutes. This is the copy a client can fetch again after losing its connection, not a chat archive.

## Behind a proxy

The gateway must trust your proxy's forwarded headers; otherwise it believes requests arrive over http, and sign-out can break. `deploy/compose.yaml` already trusts private address ranges. If you run the gateway another way, set `FORWARDED_ALLOW_IPS` to the proxy's address. Always use the console on the address in `PUBLIC_ORIGIN`: a session on another address does not work.

## Upgrading safely

Migrations only go forward: once upgraded, you cannot return to the old version without the old database, unless the [changelog](changelog.md) of the release gives the steps. Take a [backup](deployment.md#backups) first.

## The live checks

Scripts under `scripts/` check a running stack (database dialect, quota races, cache billing, TLS and more). They are for development; see [the developer notes](https://github.com/paoloviviani/Pystino/blob/main/docs/dev/verifying.md).
