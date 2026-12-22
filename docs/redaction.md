# Redaction

Redaction finds sensitive values in a request and replaces them with placeholders before the text reaches a provider, then restores them (or not) in the answer. With no policy applied, nothing is redacted. A pipeline rule decides the [mode](#what-happens-to-a-detected-entity-the-rule-mode). When rules and the order of pipelines are concerned, see [Privacy pipelines](privacy-routing.md).

Detection is most of the gateway's CPU and grows with prompt length (about 0.1 ms per token); plan capacity around it ([Performance](performance.md)).

## Items: two groups, never mixed

A **policy** holds what to look for.

| | **Patterns** (deterministic) | **Entities** (model-based) |
|---|---|---|
| What | built-in formats, regular expressions, keyword lists | the types of the policy's NER engine; custom types with GLiNER |
| Can fail | only if the redaction service is down (formats) | yes: then the request is refused |

- **Built-in formats:** email, IBAN, card, Italian identifiers and others, as the service reports them.
- **Regular expressions** run in the gateway under RE2, so no backreferences or lookaround (refused when saved). Templates exist for credentials and common identifiers.
- **Keyword lists:** whole words, any spacing or punctuation between the words of a phrase; accents and case ignored unless case-sensitive; up to 1,000 entries of up to 100 characters and six words.
- **Entities** have a confidence threshold each. A policy picks its engine ([spaCy or GLiNER](redaction-service.md#ner-engines-spacy-and-gliner)) or the default.

A policy has its thresholds, allow-list (values never redacted: exact, case-insensitive, taken from the first policy applied) and placeholder style, but no mode and no scope. **Try it** runs real detection on a text without storing it.

**New policy from template** offers secrets, personal and banking data, government ids, contact, network and health examples; anything the service cannot find is skipped and named. Nothing is seeded.

API: send both `formats` and `entities`; a body with only `entities` is split by name.

## What happens to a detected entity: the rule mode

Each rule has a mode, with optional overrides per entity type.

| Mode | Provider sees | You get back |
|---|---|---|
| `off` | the value | the value |
| `detect_only` | the value | the value; found and logged |
| `anonymise_restore` | `<PERSON_xxxx>`, stable | the value, restored |
| `anonymise` | `<PERSON_xxxx>`, stable | the placeholder |
| `redact` | `<PERSON>` | the label |
| `block` | nothing: refused | 403 naming the type and rule, never the value |

Use `block` where the value's presence is the incident, such as a pasted key.

Placeholders are stable across turns: the same value gets the same one, keyed by `GATEWAY_REDACTION__PLACEHOLDER_KEY`. **Back it up with your transcripts.** Rotating it re-labels everything, and embedded knowledge bases must be re-embedded.

### Restoring the answer, and tool calls

`anonymise_restore` restores the answer, streamed reasoning and tool-call **arguments**, so tools receive the real value. Thinking blocks on the Messages API are left as written, because they are signed. Only `anonymise_restore` placeholders are restored.

- `GATEWAY_REDACTION__RESTORE_IN_RESPONSE` (default on): put values back at all.
- `GATEWAY_REDACTION__RESTORE_IN_TOOL_ARGUMENTS` (default on): also in tool arguments.

**Restored arguments reach the tools**, including external connectors. Turn the second off if a tool must never see a hidden value. What a client sends back (tool calls, reasoning, tool results, Responses `instructions`) is screened again.

### Telling the model what a placeholder is

Whenever a hiding rule is in scope, a short note is appended to the system prompt so the model uses placeholders without comment. It depends only on the rules, not on the content, so prompt caches survive. It is billed as input.

### Same-length placeholders, for forms

A type can use `placeholder: same_length`: `RSSMRA80A01F205X` becomes `#J45PBO2XY7TXCF#`, for fixed-width fields. It is best effort (values under 8 characters or collisions fall back to the tagged form), applies to `anonymise` and `anonymise_restore`, and **tells the provider the length**, so it applies only if every rule naming the type asks.

## Which rule decides

Every matching rule of every pipeline in scope is evaluated: administrators' in console order, then the user's. A block refuses; otherwise rules hide in order and **a span one rule has hidden is not seen by later ones**. So a user's rule can add protection but never loosen an administrator's. Each request records the policy that applied (`redaction_scope`, `redaction_rule_id`).

## Where redaction applies

Scope lives on the pipeline: **who** (all, users, billing groups, keys) and **target** (providers, models). See [Privacy pipelines](privacy-routing.md#scope).

## What redaction covers

Message text and tool results, embedding and rerank input (the query and every document; rerank replies echo your own text), decision `input` and `state`, image prompts and search queries (not the passthrough).

**Not** tool definitions, `response_format` schemas, `metadata`, `user` or image URLs, because a changed name or enum would break a call. Do not put personal data there.

## Reads

`/v1/ocr` text is not redacted by extract pipelines; redaction applies where the text is used. A deployment-wide policy (`GATEWAY_REDACTION__POLICY`) still screens it.

## Audio is not screened

Audio reaches the provider as recorded, and transcripts are returned as the provider wrote them. `GATEWAY_TRANSCRIPTION__ALLOWED_UNDER_REDACTION` (default `true`) controls callers that redaction rules cover: set `false` to refuse them (403 `transcription_not_allowed_under_redaction`). Rules that are `off` or `detect only` do not count. **A block that depends on what the text says cannot stop audio.** Leave it `true` only if you accept unscreened recordings.

## Deploying less of it

| You want | How | You get |
|---|---|---|
| **No redaction** | leave `redaction` out of `COMPOSE_PROFILES` | nothing runs; the [document reader](extractor-engines.md) goes too |
| **Patterns only** | the profile as shipped (`…-pattern` image, `REDACTION_NLP_ENGINE=disabled`) | pattern formats, about 150 MB, little CPU |
| **Names and places too** | build the NER image (`SPACY_MODELS=en_core_web_lg`), name it in `REDACTION_IMAGE`, set `REDACTION_NLP_ENGINE=spacy` | NER |
| **On a small box** | build with medium models (`it_core_news_md`, plus `en_core_web_md`) | about twice as fast, a bit less accurate. `it_*` weights are CC BY-NC-SA 3.0 |

"Patterns only" still runs the redaction service. NER or pattern-only is read at service start (restart to change); switching privacy on or off is a console action that takes effect within ten seconds. With NER off the service reports no names or places, so the console does not offer them.
