# Provider notes (developer)

Observations that explain plugin behaviour; re-check before relying on them.

- **Cortecs transcription:** `usage.cost` in micro-euros; whisper reports whole seconds; `audio_cost` is per second. Images: `out_images_mpx` can be 1 for a larger requested size (flux-2-klein-4b); `image_generation_cost` in micro-euros; no `response_format` gives `b64_json`. Decisions: `usage.cost` in micro-EUR rounded up.
- **Melious:** `billing_cost.credits` is EUR; `usage: null` on rerank with `meta.billed_units`; `/decisions` is a 404 (System One only). `scripts/check_melious_live.py`.
- **Eden AI (observed 2026-12-03):** streamed usage arrives; non-streamed chat has a top-level `cost` in USD; OCR async answers `processing` then `success` with `number_of_pages`; `/v3/upload`, failed jobs, embeddings, transcription, rerank and images not observed. `state` containing `s3://` or `gs://` is read as a file, so it is sent as `{"text": …}`.
- **Self-hosted probe:** identity from `/version` (vLLM), `/server_info` (SGLang), `/props` (llama.cpp), `/api/version` (Ollama). Ollama metadata (context length, capabilities, embedding task) comes from `POST /api/show` without loading the model. Ollama added the `thinking` capability in 0.9.0; earlier capability lists cannot establish reasoning support.
- **GitLab:** no `nonce`; RS256 only; opaque access tokens (introspection / `/oauth/token/info`); device endpoint derived as `<issuer>/oauth/authorize_device`.
