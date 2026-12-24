# Embeddings and rerank

For developers: two routes that turn text into vectors, and rank documents against a query.

## Embeddings

`POST /v1/embeddings` takes OpenAI's shape and serves models of kind **embedding**. It is metered per input token, checked against quotas and [redacted](redaction.md) like a chat request.

If an administrator changes the [placeholder key](redaction.md#what-happens-to-a-detected-entity-the-rule-mode), it changes the placeholders in redacted text, so documents already embedded must be embedded again.

## Reranking: `/v1/rerank`

`POST /v1/rerank` scores documents against a query, in the Cohere and Jina shape. It serves models of kind **rerank**; other kinds get a 400 naming the right route.

```json
{"model": "qwen3-reranker-4b", "query": "capital of France?",
 "documents": ["Paris is the capital of France.", {"text": "Berlin is in Germany."}],
 "top_n": 1, "return_documents": true}
```

```json
{"id": "score-1", "model": "qwen3-reranker-4b",
 "results": [{"index": 0, "relevance_score": 0.96, "document": {"text": "Paris is the capital of France."}}],
 "usage": {"prompt_tokens": 251, "total_tokens": 251}}
```

| Field | Meaning |
|---|---|
| `query` | required |
| `documents` | 1 to 1000 strings or `{"text": …}` objects (`GATEWAY_RERANK__MAX_DOCUMENTS`); query and documents together at most 2 MiB (`GATEWAY_RERANK__MAX_TOTAL_BYTES`); set both in [a `compose.override.yaml`](deployment.md#settings-that-envexample-does-not-list) |
| `top_n` | optional, cuts the results |
| `return_documents` | optional, default `false`; returns your own document text |
| other fields | passed to the provider |

Results are ordered by descending score; `index` is the document's position in your request.

**Cost** is per input token at the model's input price. If the provider reports no count, an estimate is used and marked as such. The amount reserved before the call counts the query once per document.

**Redaction** applies to the query and every document. The reply echoes your own text, not the redacted one.

Cortecs and Melious reranking models are found by discovery; a rerank model can also be added by hand on **Models** (kind **Rerank**).
