# Performance measurements (developer)

`scripts/benchmark_live.py`. Method: added latency at concurrency 1; CPU per request from cgroup `usage_usec`; `cores = req/s × CPU s / utilisation`.

- Ladder on 2 cores (2026-08-22): direct 1.6 ms, `/healthz` 1.2, `/readyz` 2.5, `/v1/models` 5.3, chat 19.3 (12.2 ms CPU). Envoy would replace only the 0.4 ms of framework.
- 5 cores (2026-09-08): chat 26.3 ms p50; knee at concurrency 8 (130 req/s, p95 86 ms); 2 vs 4 workers: 130 vs 139 req/s.
- Deferring the final write off the response path cut p50 25.4 to 21.1 ms; peak throughput neutral to worse (lost backpressure). orjson was not worth it (0.009 ms).
- Redaction on 5 cores: 0.116 ms of latency per token.
- Query budget: `/v1/models` went 5 to 3 (now 4) and metered 8 to 5 selects by `joinedload`; no auth cache, to avoid a revocation window.
- Comparison (published, not ours): LiteLLM 12 ms median at 1,036 RPS on 8 cores; bare proxies under 5 ms but with no ledger.
- Not measured: TLS, real providers, long streams, sustained load.
