# Redaction log and summaries

What users and administrators can see of redaction, in the console and through the API. **No original value is stored anywhere**, not in the database and not in logs.

## The log

When something was hidden or a request refused, the usage record holds per entity type the count, mode, rule, owner (`admin` or `user`) and where it was, plus whether it was blocked. Where a pipeline does routing, every request has an entry. With accounting off there is no log.

- **Privacy → Redactions report** in the console shows your own.
- `GET /api/me/redaction/events` (includes your own-key requests) and `GET /api/admin/redaction/events` (`user_id`, `request_id`; excludes them).

## The per-response summary

Send `x-pystino-redaction-summary: 1` to get `pystino_redaction` on chat completions (body, or a streamed reply's final chunk), OCR and embeddings. Without the header nothing changes. Responses and Messages do not carry it.

```json
{"applied": true, "request_id": "9f2c...", "blocked": false,
 "entities": [{"type": "PERSON", "count": 2, "mode": "anonymise_restore",
   "rule": {"id": "6c1e...", "name": "Cloud providers", "owner": "admin"},
   "sources": ["message", "tool_result"]}]}
```

`applied: false` means nothing was found; the field is absent when redaction is off. A blocked request's 403 carries it too. Cost is not included: it is settled after the response ([Your usage](your-usage.md)).

### The values

With `x-pystino-redaction-values: 1`, **and** authentication by your own sign-in token (never an API key, which may belong to a script that logs), the summary also lists each `original` and `placeholder`. They are in that one response only.

### Routing attribution

The summary and log may carry `routing`: the `kind` (`chat`, `embed`, `read`), what was observed (target, file type, whether it is a scan, counts per policy, classifier answers), how it was handled (extractor, fallback reason, policies, rule), every pipeline in scope and its rule, and an `outcome` (`default`, `rule`, `rerouted`, `refused`, `blocked`), plus `degraded` when something was unavailable. **The file name is never stored**; it appears only in the response summary.
