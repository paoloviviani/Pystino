# Metrics

For operators who run Prometheus or Grafana. The gateway serves figures at `GET /metrics`: requests in flight, active users (a count, never names), outcomes, latency, tokens, cost and dependency health. They describe load and health; for charges use the [usage reports](accounting-and-quotas.md).

## Turn it on

```bash
GATEWAY_METRICS__ENABLED='true'
GATEWAY_METRICS__TOKEN='…'        # openssl rand -hex 32; at least 16 characters
```

Put them in `deploy/.env` and run `docker compose up -d`. With metrics on and no token the gateway **refuses to start**. When off (default), the path is a 404. Check it by hand on the host:

```bash
curl -s -H "Authorization: Bearer $GATEWAY_METRICS__TOKEN" http://127.0.0.1:8000/metrics | head
```

## Who may read it

A bearer token, `Authorization: Bearer <GATEWAY_METRICS__TOKEN>`; nothing else (not an API key or session). A wrong token gets a `401`. The bundled proxy also answers 404 for `/metrics`, so scrape the gateway directly: `http://127.0.0.1:8000/metrics` on the host, or `http://gateway:8000/metrics` on the compose network. Behind your own proxy, block it there too.

## Scrape it

```yaml
scrape_configs:
  - job_name: pystino
    metrics_path: /metrics
    scrape_interval: 15s
    authorization:
      type: Bearer
      credentials_file: /etc/prometheus/pystino.token
    static_configs:
      - targets: ["127.0.0.1:8000"]
```

## What is in it

Counters appear in the page with a `_total` suffix and histograms as
`_bucket`, `_sum` and `_count`, as Prometheus expects.

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `pystino_requests_in_flight` | gauge | `surface` | Requests being served, streams until the last byte. |
| `pystino_active_users` | gauge | `window` (`5m`, `15m`) | Distinct signed-in callers seen in the window ([how](#active-callers-and-several-workers)). |
| `pystino_active_api_keys` | gauge | `window` | Distinct API keys seen in the window. |
| `pystino_requests_total` | counter | `surface`, `provider`, `model`, `status` | Requests by how they ended. A routed alias counts each attempt. |
| `pystino_request_duration_seconds` | histogram | `surface`, `provider` | Request duration. |
| `pystino_time_to_first_token_seconds` | histogram | `provider` | Until the first streamed token. Streamed responses only. |
| `pystino_upstream_errors_total` | counter | `provider`, `kind` | Failed provider calls: `timeout`, `network`, `4xx`, `5xx`. |
| `pystino_route_failovers_total` | counter | `alias`, `outcome` | A routed alias: `failover` (an attempt failed and the next was tried), `recovered` (a later attempt served), `exhausted` (the last attempt failed too). |
| `pystino_route_target_down` | gauge | `model` | 1 while the breaker skips this target. With several workers, the highest value among them. |
| `pystino_route_breaker_transitions_total` | counter | `model`, `state` | The breaker marking a routed target down (`open`) or serving again (`closed`). |
| `pystino_tokens_total` | counter | `provider`, `model`, `direction` | `prompt`, `completion`, `cached_read`, `cache_write`; the three prompt slices add up to the prompt. |
| `pystino_cost_total` | counter | `provider`, `currency` | Cost charged (never for own keys). |
| `pystino_quota_refusals_total` | counter | `metric` (`requests`, `tokens`, `cost`, `own_search_requests`), `scope` (`global`, `group`, `user`, `api_key`), `filter` (`none`, `provider`, `model`) | Refusals by kind of limit, never whose; per attempt. |
| `pystino_privacy_actions_total` | counter | `kind` (`content`, `extract`), `action` (`redacted`, `blocked`, `undecidable`) | What privacy rules did; `undecidable` is a refusal because screening could not decide. |
| `pystino_redaction_duration_seconds` | histogram | none | Time spent redacting one request. |
| `pystino_search_requests_total` | counter | `backend` | Calls the gateway made to its own search backends (not a provider's built-in search). |
| `pystino_ocr_pages_total` | counter | `provider` | Pages read by OCR. |
| `pystino_db_pool_connections` | gauge | `state` (`in_use`, `size`) | Database pool connections, summed over the workers. |
| `pystino_valkey_up` | gauge | none | 0 if any worker's probe failed; absent without Valkey. |
| `pystino_redaction_service_up` | gauge | none | 1 if the redaction service answers; absent when not used. |
| `pystino_build_info` | gauge | `version` | Always 1. |
| `pystino_process_start_time_seconds` | gauge | none | When the oldest live worker started. Uptime is `time() - pystino_process_start_time_seconds`. |
| `process_*` | | | CPU, memory and open files of the worker that answered the scrape, not of all of them. |

`surface` is the API route (`chat_completions`, `responses`, `messages`, `embeddings`, `images`, `ocr`, `transcription`, `speech`, `search`, `rerank`, `v1_other`; also `api`, `auth`, `console`, `scim`, `other` on the in-flight gauge). `status` is `completed`, `upstream_error`, `client_disconnected`, `blocked`, `privacy_refused`, `quota_exceeded`, `quota_unavailable`, `privacy_undecidable` or `auth_failed`. `model` and `provider` are catalogue names; a user's own provider shows as `byok`, and a request refused at sign-in (`auth_failed`) as `none`.

### What is never in it

No user, email, group, key, prompt, reply, file name or id is a label or value. A label with over 200 values folds the rest into `other`.

### Active callers and several workers

Active callers are counted per 5 and 15 minute window, as hashes, in Valkey (about 1% error) or, without it, per worker (a lower bound). Several workers are merged into one set of figures. `GATEWAY_METRICS__MULTIPROC_DIR` (or `PROMETHEUS_MULTIPROC_DIR`) is where they keep files, emptied at start; use a directory nothing else uses. If you start the gateway with `uvicorn` or `gunicorn` yourself, set `PROMETHEUS_MULTIPROC_DIR` to an empty directory.

## Settings

| Variable | Default | |
|---|---|---|
| `GATEWAY_METRICS__ENABLED` | `false` | serve `/metrics` |
| `GATEWAY_METRICS__TOKEN` | empty | the token |
| `GATEWAY_METRICS__MULTIPROC_DIR` | empty | worker files |
| `GATEWAY_METRICS__SAMPLE_SECONDS` | `10` | refresh of sampled figures |

The last two are not passed on by `deploy/compose.yaml`; set them in [a `compose.override.yaml`](deployment.md#settings-that-envexample-does-not-list).

## Some queries for Grafana

```promql
# concurrent requests, per surface
sum by (surface) (pystino_requests_in_flight)

# request rate and error share
sum(rate(pystino_requests_total[5m]))
sum(rate(pystino_requests_total{status=~"upstream_error|auth_failed"}[5m])) / sum(rate(pystino_requests_total[5m]))

# p95 latency per provider
histogram_quantile(0.95, sum by (le, provider) (rate(pystino_request_duration_seconds_bucket[5m])))

# time to first token, p95
histogram_quantile(0.95, sum by (le, provider) (rate(pystino_time_to_first_token_seconds_bucket[5m])))

# tokens per second by model and direction; spend per hour
sum by (model, direction) (rate(pystino_tokens_total[5m]))
sum by (provider, currency) (increase(pystino_cost_total[1h]))

# a provider failing, and routes giving up
sum by (provider, kind) (rate(pystino_upstream_errors_total[5m]))
sum by (alias) (increase(pystino_route_failovers_total{outcome="exhausted"}[15m]))

# is anything down? (a dependency that is not configured has no series, so this is quiet)
pystino_valkey_up == 0 or pystino_redaction_service_up == 0
```

