# Privacy

For administrators: an overview of what may leave for a model provider and how to control it. Privacy rules are two objects in one console area, **Privacy**:

| | Redaction policy | Pipeline |
|---|---|---|
| Says | **what to look for** | **when and how** to handle a request |
| Holds | patterns and entities, thresholds, allow-list; **no mode** | scope (who, target, model type) and ordered rules "When policies + conditions → mode" |
| Where | [Redaction](redaction.md) | [Privacy pipelines](privacy-routing.md) |

**By default nothing is hidden.** Protection needs the [redaction service switched on](redaction-service.md#turn-it-on), a policy, and a pipeline that applies it.

## How a request is handled

1. The endpoint gives the **kind**: extracting a file (`/v1/ocr`) or content (chat, embeddings, rerank, decisions, image prompts, speech synthesis and web search).
2. Every rule of every pipeline in scope is evaluated, administrators' first, then the user's. There is no first match.
3. A rule that **blocks** refuses the request (403 naming the rule, never the content). Otherwise each matching rule hides what its policies find, and **the first rule to hide a piece of text decides how**. An extract rule may choose the extractor.
4. What is left goes to the provider.

Nothing is remembered between requests, and every OpenAI-compatible client gets the same protection.

- **Whole files leave whole.** A file sent to a remote extractor goes as is; only the returned text is screened. Use the built-in or an in-house extractor to keep files here.
- **There is no "local".** Scope decides which pipelines guard which targets; leave your own servers out of the pipelines that guard remote providers. To keep text in-house, block it and point the client at your own model.

## The console

![The Privacy page: the switch, and two pipelines with their rules.](screenshots/privacy.webp)

| Tab | What it holds |
|---|---|
| **Pipelines** | the **Privacy: On / Off** switch (off means nothing runs and nothing is hidden), pipelines by kind, reorder, turn off |
| **Redaction policies** | patterns and entities, templates and a **Try it** box |
| **Classifiers** | decision models used by "classified as"; classifying sends the text to their provider |
| **Detectors** | what the [redaction service](redaction-service.md) offers, on or off, and which entity types users may name |
| **Test** | a kind of request, user, target and text or file; every pipeline with each rule's outcome. Nothing is stored |

Users have their own [pipelines and log](your-privacy.md).

## Not covered

Redaction does not inspect [recorded audio](redaction.md#audio-is-not-screened), images, tool definitions or schemas. See [what redaction covers](redaction.md#what-redaction-covers).
