# Privacy pipelines

A [policy](redaction.md) says what to look for. A **pipeline** says when and how: which extractor opens a file, whether a request is blocked and what is hidden. This page is for administrators; users write [their own](your-privacy.md) the same way.

A pipeline is a **scope** (which requests) and ordered **rules** (what to do with them). A request no rule matches goes on unchanged.

**An example.** To keep client names away from remote providers: create a policy "Clients" with a keyword list of the names; create a content pipeline for all users, target "all except" your own servers; add one rule, *When Clients → anonymise and restore*. Then try a sentence on the **Test** tab.

## The two objects

A rule is a sentence: **When** ‹policies› + ‹conditions› **→** ‹mode›.

- **Policies** (one or more) say what to look for and what is hidden. A content rule needs one, except a block, or a `detect only` rule with a condition.
- **Conditions** are optional, `all` (default) or `any`, each negatable. With none, a content rule fires when its policies find something.
- **Mode**: `off`, `detect only`, `anonymise and restore`, `anonymise`, `redact`, `block`, with overrides by entity type.

## The kinds

The kind is fixed when a pipeline is saved.

| Kind | Endpoints | A rule can see |
|---|---|---|
| Extract | `/v1/ocr` | file name, type, whether it is a scan; never the text |
| Content | chat, responses, messages, embeddings, rerank, decisions, images, speech synthesis, web search | what policies find; a classifier's verdict |

Content pipelines can be limited to a **model type**: chat, embedding, rerank, or any. Decisions, images, speech synthesis and web search count as chat. As a target, the console lists only chat, embedding and rerank models; to cover another kind, target its provider or everything.

## Scope

- **Who**: all, users, groups (the **billing group** of the request) or keys. A user's own pipeline is fixed to them.
- **Target**: all, only or all except, over providers and models; for extract, the OCR model or provider named. Leave your own servers out of pipelines that guard remote providers.

## Conditions

| Condition | Kind | Meaning |
|---|---|---|
| `filetype` | extract | `pdf`, `word`, `excel`, `powerpoint`, `image`, `text` |
| `scan` | extract | the file is a scan |
| `filename` | extract | globs (`*`, `?`, `[abc]`), case-insensitive, base name |
| `finds` | content | at least N distinct items (1 to 1000), by the rule's policies combined |
| `classified` | content | classified as a classifier; administrators only |

No topic is built in. An extract rule cannot use `finds` or `classified`.

### Finds at least N items

Counted per input (chat: messages and tool results). Two policies finding one name count once. A text over 2,000,000 characters (4,000,000 per request) cannot be checked fully. `detect only` items count and are never hidden.

### Classified as a classifier

A classifier is a chat model plus a topic in plain words; it reads the text in windows of 8,000 characters. **It sends the text to that model's provider.** Text can try to talk the model into "no", so do not rest a must-not-fail rule on it alone.

### An undecidable condition never fails open

If an NER engine or classifier cannot answer, or the text is too large:

- a non-protecting rule (`off`, `detect only`) does not match;
- a protecting rule treats a plain condition as met;
- a **negated** condition ("does not find") on a protecting rule cannot be assumed either way, so the request is refused (503 `privacy_undecidable`).

Items patterns already found count. `fail_open` does not apply. If the redaction service no longer has the engine a policy chose, the request is refused with 503 `redaction_engine_unavailable`; if a policy itself cannot be loaded, with 503 `privacy_policy_unavailable`.

### Files

- A rule on `scan` makes the gateway read the file first on the built-in extractor; if unavailable or the document is a link, it blocks.
- A file with no name or type: protecting rules treat `filename` and `filetype` as met.
- **Name and type are a convenience, not protection**: a renamed file is not caught. Protect content with content rules.

## Order and evaluation

1. Collect enabled pipelines of the kind in scope: **administrators' in console order, then the user's**. Every rule is evaluated.
2. Conditions are judged on the original text.
3. A matching block refuses (403 `routing_refused`, naming the rule and pipeline).
4. Otherwise rules hide in order; **the first to hide a span decides how**. A block rule with type overrides blocks on the blocked types only and hides the others as set.

Rules are reloaded every ten seconds (at once on the worker that saved). A worker that has never loaded them answers 503 `privacy_rules_unavailable`, and `/readyz` shows an error. Unreadable rows are skipped and listed by `GET /api/admin/privacy/status`.

## Extracting

An extract rule has an action instead of a mode:

| Action | Effect |
|---|---|
| default extractor | the model the caller named |
| **extract with** | a chosen OCR model or built-in reader, overriding the caller's |
| block | 403 `routing_refused` |

The first "extract with" wins. Extract rules hide nothing. After a change of extractor, pipelines scoped to the new one also run (at most three hops). If the action cannot be done (a link to a built-in reader, an extractor not granted), the request is refused.

## User pipelines

Users write [their own](your-privacy.md), applied only to themselves, after the administrators'. They may use shared policies, their own patterns and allowed entity types, and granted extractors: at most 25 pipelines and 10 policies. Deleted with the account; on merge, the survivor keeps its own.

## Saving a pipeline

Invalid rules are refused with 422 naming the field. Warnings are returned but do not block: `unavailable_now`, `migrated` (switched off by an upgrade, with a note), `convenience_only`, `unnamed_matches`, `soft_cap` (more than 20 rules).

## The administrator API

Under `/api/admin/privacy`, audited:

| Route | Purpose |
|---|---|
| `pipelines`, `pipelines/reorder`, `pipelines/check` | manage and order; check a draft |
| `policies`, `policies/try` | policies (`shared_with_users`; a used one cannot be deleted); try on a text |
| `engines`, `classifiers`, `settings`, `options`, `status` | engines, classifiers, user-nameable types, editor choices, load state |
| `test` | real evaluation, no side effects, 30 a minute |

## Upgrading

Upgrades convert older rules automatically and **cannot be undone** (back up first). Rules that cannot be expressed are kept switched off with a note. Across pipelines, the first to hide a span now decides, which can be less strict than before.
