# Performance

For operators sizing a server: what the gateway costs and what limits it. Figures are from a 5-core, 14 GB machine with everything on one host, against a fake upstream; real providers add their own latency.

## Added latency

About 25 ms per request with one request at a time and a short prompt, of which under 1 ms is the web framework. The rest is database work, quota admission, recording and redaction (when on).

## Throughput

Two gateway workers peak at about **130 requests a second at 8 concurrent**; beyond that, latency climbs (p95 13 times higher at 48 concurrent) and throughput falls. Shed load at the edge instead of queueing. Four workers gained 7% on that box: it was limited by cores shared with the database, Valkey and the detector. Raise workers only when the gateway runs alone.

## Redaction dominates everything

About **0.1 ms of CPU per prompt token**. Uncached:

| Prompt | Latency | CPU |
|---|---|---|
| 35 tokens | 74 ms | 61 ms |
| 1,100 tokens | 270 ms | 230 ms |
| 4,500 tokens | 600 ms | 625 ms |

- A chat resends its history, and cached detection is about ten times cheaper. The cache is **per process**, so more workers lower the hit rate.
- The largest saving is to apply no redaction policy to groups and models that do not need one, for example models you host yourself.

## Capacity

What one core serves when kept 70% busy, redaction on:

| Workload | Requests a second per core |
|---|---|
| short, detection cached | about 40 |
| 1,000-token prompt, uncached | about 4 |
| 4,500-token agent prompt | about 1.4 |

A few thousand interactive chat users fit on one modest machine. Agent traffic (10 to 50 calls per task with whole files) needs far more: plan a cluster. The gateway is stateless and quota admission is atomic in Valkey, so replicas are safe.

## What binds before CPU does

1. The upstream connection limit of 200 (long streams hold connections).
2. The usage records table: two writes per request; reports aggregate it.
3. The database pool: 10 plus 20 overflow per worker (`GATEWAY_DATABASE_POOL_SIZE`, `GATEWAY_DATABASE_MAX_OVERFLOW`, set in [a `compose.override.yaml`](deployment.md#settings-that-envexample-does-not-list)). A request holds no connection while it waits for a provider.
4. Valkey: if lost, quotas fall back to the database.
5. Memory: the detector about 750 MB, the gateway about 240 MB.

## Measure your own

Run `uv run python scripts/benchmark_live.py all` against a running stack (or one part: `ladder`, `load`, `redaction`). It creates an unpriced model and its own key, and cleans up, so it does not distort billing.
