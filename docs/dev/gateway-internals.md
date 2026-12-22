# Gateway internals (developer notes)

Condensed from the former user pages. See also AGENTS.md "Non-obvious things".

## Layout

`routers/_metered.py` (resolve, reserve, record, settle), `protocols.py`, `accounting/`, `quota/`, `redaction/`, `privacy/`, `plugins/` (facts, no arithmetic), `translate/` (Anthropic, decisions, judge), `sse/`, `routing.py`, `circuit_breaker.py`, `netguard.py`, `metrics.py` (all instruments, for a later OpenTelemetry export).

## Traps

| Trap | Where |
|---|---|
| Usage must be forced with `stream_options.include_usage` | `routers/chat.py:build_upstream_payload` |
| Strip only the usage-only frame when not asked for | `usage_visibility_stage` |
| Parse SSE at `\n\n`; hold back a trailing `\r` | `sse/parser.py` |
| httpx's default read timeout kills streams | `upstream.py:build_http_client` |
| Disconnect closes upstream and still records; settle survives hang-up | `spawn_finalisation`, `settle_completed` |
| Persist assistant text as it streams | `accounting/recorder.py:maybe_flush` |
| A missing usage frame is never zero | `accounting/tokens.py` |
| Admission must be atomic | `quota/engine.py:check_and_reserve` |
| Money never touches a float | `types.py`, `quota/counters.py` |
| Cold counter cache must rebuild | `rebuild_if_cache_is_cold` |
| Prices append-only; deleting a model keeps spend (`SET NULL`, `model_name` kept) | `admin_models.py` |

## Schema notes

- Money is `Numeric(24,12)` behind a `Money` decorator; display is milli-units unless `{exact: true}`.
- Aliases are `models` rows with a route (`model_route_targets`, `route_sessions`, migrations 0063, 0066).
- Out of credit: `providers.out_of_credit_at`, `credit_probe_at`, `credit_notified_at` (0094).
- Quota filters: `usage_records.provider_id` (0089, indexes 0090); self-imposed rules (0096); reservation columns (0093).
- Anthropic live check: `ANTHROPIC_API_KEY=… uv run pytest apps/gateway/tests/test_anthropic_chat_live.py -s` (test_5 is prompt caching across a tool loop; `test_anthropic_cache_prefix.py` offline).
- Embedding the detector in-process was rejected: about 900 MB per worker and lost crash isolation.
- Privacy migrations 0082-0088 convert old rules; 0086 and 0088 are lossy and refuse downgrade (`PYSTINO_ALLOW_LOSSY_DOWNGRADE`).
