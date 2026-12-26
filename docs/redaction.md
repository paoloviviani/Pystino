# Redaction

For administrators who decide what is hidden from providers. Redaction finds sensitive values in a request and replaces them with placeholders before the text reaches a provider, then restores them (or not) in the answer. This page covers what is looked for and how it is hidden; which requests a rule applies to is on [Privacy pipelines](privacy-routing.md).

**Nothing is redacted until you do three things:** [switch the redaction service on](redaction-service.md#turn-it-on), write a policy (what to look for), and write a pipeline whose rule applies that policy and picks a [mode](#what-happens-to-a-detected-entity-the-rule-mode). Check the result on **Privacy → Test**.

Detection is most of the gateway's CPU and grows with prompt length (about 0.1 ms per token); plan capacity around it ([Performance](performance.md)).

## Items: two groups, never mixed

A **policy** holds what to look for.

| | **Patterns** (deterministic) | **Entities** (model-based) |
|---|---|---|
| What | built-in formats, regular expressions, keyword lists | the types of the policy's NER engine; custom types with GLiNER |
| Can fail | formats: if the redaction service is down. Regular expressions and keyword lists: no | yes |

When something fails, the request is **refused**, never sent unscreened.

- **Built-in formats:** email, IBAN, card, phone, Italian identifiers and others, as the service reports them. Italian VAT numbers have [two types](#italian-vat-numbers-two-types), and phone numbers [limits](#phone-numbers).
- **Regular expressions** run in the gateway under RE2, so no backreferences or lookaround (refused when saved). Templates exist for credentials and common identifiers.
- **Keyword lists:** whole words, any spacing or punctuation between the words of a phrase; accents and case ignored unless case-sensitive; up to 1,000 entries of up to 100 characters and six words.
- **Entities** have a confidence threshold each. A policy picks its engine ([spaCy or GLiNER](redaction-service.md#ner-engines-spacy-and-gliner)) or the default.

A policy has its thresholds, allow-list (values this policy never hides: whole value, case-insensitive; another policy can still hide them) and placeholder style, but no mode and no scope. **Try it** runs real detection on a text without storing it.

**New policy from template** offers secrets, personal and banking data, government ids, contact, network and health examples; anything the service cannot find is skipped and named. Nothing is seeded.

API: send both `formats` and `entities`; a body with only `entities` is split by name.

### Italian VAT numbers: two types

- **`IT_VAT_CODE`:** any 11 digits with a valid check digit, except when `IT` is written directly before them (`IT00743110157`; with a space they are found). About 1 in 10 file sizes and other 11-digit numbers pass it, so they are hidden too.
- **`IT_VAT_CODE_IN_CONTEXT`:** those 11 digits only when a word such as "P.IVA", "partita IVA", "codice fiscale" or "VAT" is near them, in their column header (Markdown, CSV, tab-separated and psql-style tables, not HTML or space-aligned ones) or in their field name, or they follow such a number in a list with nothing but separators between them. A bare VAT number is sent to the provider.

Everything the second type finds, the first finds too, so hiding both gives the same result as hiding `IT_VAT_CODE` alone: when one rule hides both, the number is hidden as `IT_VAT_CODE`. It can still make sense to only record one and hide the other. With both in a policy, one number counts as two items in a condition such as "finds at least 2 items". A policy that hides `IT_VAT_CODE` keeps doing so until its administrator changes it. `IT_VAT_CODE_IN_CONTEXT` needs the updated redaction service, and reading field names needs the updated gateway.

### Phone numbers

A number is taken for a phone number when it is valid in a country the service checks, so some file sizes and counters are hidden too. With spaCy, most phone numbers score below the default threshold and are **not** hidden unless you lower it. [Which countries, how often, and what to set](redaction-service.md#phone-numbers-and-countries).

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

Placeholders are stable across turns: the same value gets the same one, derived with the secret key `REDACTION_PLACEHOLDER_KEY` in `deploy/.env` (`GATEWAY_REDACTION__PLACEHOLDER_KEY` elsewhere). **Back it up with your transcripts.** If you change it, every value gets a new placeholder: old conversations no longer match, and knowledge bases indexed with placeholders must be re-embedded.

### Restoring the answer, and tool calls

`anonymise_restore` restores the answer, streamed reasoning and tool-call **arguments**, so tools receive the real value; a custom tool's free-text input is restored the same way, as plain text. Inputs of tools the provider runs itself (MCP, server tools) keep their placeholders, except in a streamed Messages reply, where they are restored like other arguments. Shell, apply patch, computer and tool search (`tool_search_call`) calls in a Responses reply are not restored. Thinking blocks on the Messages API are left as written, because they are signed. Only `anonymise_restore` placeholders are restored.

- `GATEWAY_REDACTION__RESTORE_IN_RESPONSE` (default on): put values back at all.
- `GATEWAY_REDACTION__RESTORE_IN_TOOL_ARGUMENTS` (default on): also in tool arguments and custom tool input.

Set either in [a `compose.override.yaml`](deployment.md#settings-that-envexample-does-not-list).

**Restored arguments reach the tools**, including external connectors. Turn the second off if a tool must never see a hidden value. What a client sends back (tool calls, reasoning, tool results, Responses `instructions`) is screened again, with one exception. On Messages, the inputs of `server_tool_use` and `mcp_tool_use` blocks are not sent for detection or matched against your patterns and keywords: only values already hidden elsewhere in the same request are replaced in them. What the model wrote there goes back unchanged, because newer Claude models refuse a conversation in which something before a thinking block has changed. So a rule, a blocking one included, does not act on a value found only there; privacy pipeline conditions still read these inputs.

**Numbers in tool-call arguments** are screened like text:

- The detection service is asked about whole numbers of six digits or more.
- Your own patterns and keywords apply to every number, and so does a value already hidden elsewhere in the request.
- A hidden number reaches the provider as a string holding the placeholder: `{"phone": 3331234567}` is sent as `{"phone": "<PHONE_NUMBER_…>"}`.

When the model writes that placeholder into a new call, the restored value is **a number again where the tool takes one**: a property the request's `tools` declare as `number` or `integer`. For a property they do not declare, or declare as both number and string (`$ref` is not followed), it is a number when the same placeholder hid a number under the same name earlier in the request. Properties are told apart by name only, so one name declared as a number by one tool and as a string by another counts as both. A value hidden from a number gets that number's digits back; one known only from text becomes a number only if it is a whole number. Anything else, such as `00743110157` or `+39 333 1234567`, stays a string, and so does a number too large to write (a whole number outside -2^63 to 2^64-1, or one that is not finite).

Limits:

- A JSON number has no leading zeros, so an Italian VAT number that starts with 0, sent as a number, is not recognised. Send it as a string.
- Fractional numbers, and whole numbers under six digits, are not sent to the detection service.
- A whole number of 17 or more digits written with a decimal point (`….0`) is not recognised reliably.

### Telling the model what a placeholder is

Whenever a hiding rule is in scope, a short note is appended to the system prompt so the model uses placeholders without comment. It depends only on the rules, not on the content, so prompt caches survive. It is billed as input.

### Same-length placeholders, for forms

A type can use `placeholder: same_length`: `RSSMRA80A01F205X` becomes `#J45PBO2XY7TXCF#`, for fixed-width fields. It is best effort (values under 8 characters or collisions fall back to the tagged form), applies to `anonymise` and `anonymise_restore`, and **tells the provider the length**, so it applies only if every rule naming the type asks for it.

## Which rule decides

Every matching rule of every pipeline in scope is evaluated: administrators' in console order, then the user's. A block refuses; otherwise rules hide in order and **a span one rule has hidden is not seen by later ones**. So a user's rule can add protection but never loosen an administrator's. Each request records the policy that applied (`redaction_scope`, `redaction_rule_id`).

## Where redaction applies

Scope lives on the pipeline: **who** (all, users, billing groups, keys) and **target** (providers, models). See [Privacy pipelines](privacy-routing.md#scope).

## What redaction covers

Message text, tool results and the arguments of tool calls sent back in the history (strings and numbers), embedding and rerank input (the query and every document; rerank replies echo your own text), decision `input` and `state`, image prompts, the `input` and `instructions` of [speech synthesis](speech.md#redaction) and web search queries. A search sent through a backend's own API ([`/v1/search/{backend}`](search.md)) is **not** redacted.

In a conversation, that means on each surface:

- **Chat completions:** content (text, refusals, file names; a string, parts or an object), reasoning, function and custom tool calls, the deprecated `function_call` and `function` role, and the content of `prediction`.
- **Responses:** messages with their citations, reasoning text and summaries, and the calls and outputs of functions, custom tools, MCP, shell, apply patch, code interpreter, file and web search, computer typing, tool search, programs' results, video read and metadata results given as text, image prompts as revised, and the values of `prompt.variables` (text, not bare numbers).
- **Messages:** text and its citations, `tool_use`, `server_tool_use` and `mcp_tool_use` (only values hidden elsewhere, see above), `tool_result` (including the tab titles, URLs and download details of a `browser_state`), `document` titles, context and text sources, and `search_result`.

A file name (chat `file.filename`, Responses `input_file.filename`) is screened whole; if what is hidden takes a common extension such as `.pdf` or `.docx` with it, the extension is put back.

Limits:

- JSON **property names** are not screened, only values. Do not put personal data in them.
- Ids, names, types, signatures, encrypted fields, base64 data, file ids, media URLs, the page URLs in results of a provider's own web search and fetch (on Responses, those in the calls too, which are left whole), and thinking blocks are never rewritten.
- On Messages, the results of the tools the provider runs itself (MCP, web fetch, code execution, bash, text editor, advisor and tool search results) are left whole, because the provider wrote them and checks them. A conversation moved to another provider therefore carries them as they are. The same holds for a Messages compaction summary.
- Content the provider checks against a sealed value is left whole: `web_search_tool_result` and its citations, encrypted code execution results, compaction items and the code of a `program` item.
- A kind of item or block the gateway does not know is forwarded as it is (its `text`, if it is a content block, is still screened).
- Outside the conversation, only the request fields named above are screened. A field the gateway does not know is forwarded as it is.
- Arguments that are not valid JSON, or that hold a number too large for a floating-point value, are screened as plain text.

**Not** tool definitions, `response_format` schemas, `metadata`, `user`, images or image URLs, because a changed name or enum would break a call. Do not put personal data there.

## Reads

Text extracted from a document (`/v1/ocr`) comes back to the caller unredacted: extract pipelines only choose the reader or refuse the file. The text is redacted when it is next sent to a chat or embedding model that a content pipeline covers. If the deployment sets a policy of its own in the environment (`GATEWAY_REDACTION__POLICY`), that one also screens extracted text.

## Audio is not screened

Audio reaches the provider as recorded, and transcripts are returned as the provider wrote them. `GATEWAY_TRANSCRIPTION__ALLOWED_UNDER_REDACTION` (default `true`) controls callers that redaction rules cover: set `false` to refuse them (403 `transcription_not_allowed_under_redaction`). Rules that are `off` or `detect only` do not count. **A block that depends on what the text says cannot stop audio.** Leave it `true` only if you accept unscreened recordings; otherwise set it to `false`, or do not grant transcription models to those groups. Which callers are covered follows the engine that is running, including one switched on or off in the console.

## Deploying less of it

| You want | How | You get |
|---|---|---|
| **No redaction** | leave `redaction` out of `COMPOSE_PROFILES` | nothing runs; the [document reader](extractor-engines.md) goes too |
| **Patterns only** | [the profile as shipped](redaction-service.md#turn-it-on) (`…-pattern` image, `REDACTION_NLP_ENGINE=disabled`) | pattern formats, about 150 MB, little CPU |
| **Names and places too** | [build the NER image](redaction-service.md#find-names-and-places) and set `REDACTION_NLP_ENGINE=spacy` | names, places, organisations; about 900 MB and CPU that grows with the text |
| **On a small box** | the same, built with medium models (`it_core_news_md`, `en_core_web_md`) | about twice as fast, a bit less accurate. `it_*` weights are CC BY-NC-SA 3.0 |

"Patterns only" still runs the redaction service. NER or pattern-only is read at service start (restart to change); switching privacy on or off is a console action that takes effect within ten seconds. With NER off the service reports no names or places, so the console does not offer them.
