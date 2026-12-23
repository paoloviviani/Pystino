# Routers and other gateways

For administrators. A router is a provider that forwards requests to other providers. This page covers another Pystino, Melious and Eden AI. Routers show no region, because the location belongs to the upstream and varies.

## Router fields

For router providers, the caller's `models`, `provider` and `route` are removed. The deployment's provider settings decide routing.

## Pystino as an upstream

Your gateway can use the models of another Pystino gateway, for example a department's gateway in front of the organisation's.

1. On the **other** gateway, a user who is allowed the models you want creates an API key. Every request from your gateway is billed to that key's group there.
2. On **yours**, add a provider, choose the **Pystino** entry, and give the other gateway's address ending in `/v1` and that key.
3. Discover and import the models, and grant them to your groups.

- **Catalogue.** Discovery takes each model's kind, limits, modalities, features, names, reasoning efforts and default from its list. The list has no prices, so models import without one.
- **Cost.** The other gateway states what it charged on every response, and by default yours **bills from that** figure (billing *provider reported*), converting other currencies at the day's rate. Both figures are recorded. A price you type is used only when a response carries no cost. **Speech is the exception:** an audio reply carries none, so a speech model needs a typed price (see [Speech](speech.md#price-of-speech)). Without any price, a cost quota cannot reserve ahead, so running requests can pass it by more. With no exchange rate available, the request is billed from your price.
- **Updating.** **Update from the other gateway** on a model's page proposes what changed; you save. It never removes a feature. Discovery lists only models you have not imported yet.
- **Passes through:** streaming, tools, reasoning, images, embeddings, rerank, OCR, search, transcription and both decision forms. It does not pass cost on a streamed Responses or Messages reply, a text transcription or the search passthrough. `x-bill-to` and tags are not forwarded. Its aliases appear as ordinary models.
- **Each gateway applies its own quotas and records.** Its administrators see your traffic as one user's: a quota refusal there reaches your user as a provider error. Your privacy rules run first; then the other gateway applies its own to what it receives. Residency rules see the region as unknown unless a catalogue override sets one.
- A provider seeded from `GATEWAY_UPSTREAM__*` keeps billing from your prices until you set its type to Pystino.

Any OpenAI-compatible server's listed kinds, features and limits are read, with or without prices.

## Melious

`https://api.melious.ai/v1`. Discovery reads each model's type, limits and EUR prices. Its reranker is kind rerank. Decision models are served on both [decision routes](decision-models.md). Billing uses your prices unless you set **provider reported**, which uses Melious's own cost on chat, embeddings and rerank; other surfaces and cut streams fall back to your prices. Melious says it does not log content or train on it.

## Eden AI

`https://api.edenai.run/v3`, a gateway to many vendors. Set the **EU endpoint** (`https://api.eu.edenai.run/v3`) to restrict it to EU-cleared providers.

- **Models** are offered as `provider/model` with their own price. Add `?routed=true` to the catalogue URL to list Eden's own names too; they are priced at the most expensive endpoint, so you never bill less than Eden charges. Models without a usable price are left out.
- **Text to speech** models are offered with Eden's price per million characters. Models Eden prices on output or audio tokens (the Gemini ones) are **not** offered: the gateway cannot count them, so it would bill a wrong amount that looks exact. See [Speech](speech.md#eden-ai) for how to add one by hand.
- **Billing** uses your prices by default. Since Eden reports a cost in USD on chat and speech, you may choose **provider reported** instead. OCR and decisions always use your prices. Eden's checkout fee is not included in any figure.
- Eden stores no content by default; upstream policies apply, and zero data retention is an Eden setting.
- Embeddings, transcription, rerank and images have not been tried against Eden.

### Eden AI OCR and decision models

**OCR.** Only per-page async engines (`ocr/ocr_async/{provider}[/{model}]`) are offered. `pages` is refused with 400 `pages_not_supported`. A document sent as data is uploaded to Eden and kept 7 days. A job over 120 seconds is a 504, and Eden may still bill it. A reply without a page count is a 502 and costs nothing.

**Decisions.** Eden's endpoint is **alpha**: shapes and prices can change. Some listed models are undocumented; check one before relying on it. Billing is your input price.
