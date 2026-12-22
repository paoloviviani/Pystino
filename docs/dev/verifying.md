# Verifying a change (developer notes)

The commands are in CONTRIBUTING.md and AGENTS.md (ruff, mypy, pytest, pnpm, `mkdocs build --strict`). Live checks against a running stack, not covered by the SQLite suite:

| Script | Covers |
|---|---|
| `test_reporting_live.py` | dialect-specific SQL |
| `test_redaction_live.py` | the detection service over HTTP |
| `test_console_live.py` | console, CSP, pagination |
| `test_providers_live.py` | encrypted credentials, routing, per-user access |
| `test_surfaces_live.py` | responses, messages, images |
| `test_quota_race_live.py` | admission under concurrency, real Valkey |
| `test_cache_accounting_live.py` | a real cache hit in the ledger |
| `test_bill_to_live.py` | `x-bill-to` with a real token |
| `test_pystino_usage_live.py` | usage under both credentials |
| `test_citations_live.py` | citation offsets after a placeholder |
| `test_web_search_live.py` | per-search billing and CSV |
| `test_public_tls_live.py` | TLS, IdP refusal, Secure cookie, nothing else exposed |
| `test_byok_live.py` | BYOK end to end |
| `test_privacy_routing_live.py` | privacy pipelines on embeddings and OCR |
| `benchmark_live.py` | per-layer cost |

Run them with the deployment `.env` sourced and `PYSTINO_LIVE_ADMIN_PASSWORD` set (`PYSTINO_LIVE_USER`/`_PASSWORD` for a non-admin; `PYSTINO_LIVE_RESOLVE=127.0.0.1` and `GATEWAY_CA_BUNDLE` for internal TLS). The fake upstream bills about a million tokens per request, so a small cost cap is used up legitimately; flushing Valkey alone does not reset it (clear `usage_records` too).

The query budget is pinned by `test_query_counts.py`: 4 selects for `GET /v1/models`, 5 selects and 2 writes for a metered request. Prefer `joinedload` for many-to-one.

## Open items

- Counters rebuild only at startup.
- Cortecs accepts `stream_options`; whether it narrows its routing pool is unverified (`scripts/check_cortecs_stream_options.py`).

## Where decisions live

ADRs are kept with the project's private planning material. Number sequentially, never renumber or delete; supersede instead.
