# The console

!!! info "For administrators"

    A map of the console at `/console`: which screen answers which question, and which page explains it.

The console is the React admin app the gateway serves at `/console`. Everyone
who signs in sees two personal screens; administrators also get a **User | Admin** switch in the top bar, beside their
name. It marks the view you are in and moves to the matching page of the other
one (Usage, Requests, Privacy, Providers) or to its front page; the Admin side
is a landing page with a card per screen.
Each card says what the screen decides, not what it is called.

## For everyone

| Screen | What it shows |
|---|---|
| **Overview** | where you stand this period, your quotas and the API keys you spend with (create and revoke them here; a person without the API-keys capability is told so instead of being offered Create) |
| **Your usage** | what you spent, and what the figures rest on. Administrators have it too: their own spend is not administration |
| **Redactions** | what was hidden from providers in your requests and which rule decided (never the values), with the pipelines and policies that ran. See [What users can see](redaction.md#what-users-can-see) |
| **Privacy pipelines** | your own pipelines and policies (you can only add protection), the administrator's pipelines that already apply to you (read-only), and a test box locked to you. See [User pipelines](privacy-routing.md#user-pipelines) |

Money is shown to three decimal places and never rounds a real amount down to
zero (it reads `< €0.001`). Administrators can switch to full precision with
the **Exact figures** toggle.

## Administration

The first page, **Summary**, lists what needs a look: privacy off, no sign-in provider, a quota at its limit or over 80% used, a provider out of credit or switched off, models with no price, quota counters that differ from the ledger, users waiting for approval. Each line links to the screen that fixes it. It lists nothing it could not read: a check that failed to load says so instead of counting as clear. Every other screen is in the sidebar.

| I want to… | Screen | Read |
|---|---|---|
| see what the deployment spent, by group, user, model, provider or day (the totals come first, then the filters; the chart follows the breakdown you pick) | **Usage** | [Accounting and quotas](accounting-and-quotas.md#the-ledger) |
| list every request, one line each and never its content, filter it and export it | **Requests** | [The request log](accounting-and-quotas.md#the-request-log) |
| set a ceiling — the group's total or each member — see what it has consumed, read a rule's reset history, and, on the other tabs of the same screen, see each user's use and reset a quota (**Usage and resets**) or check a counter against the ledger (**Health**, with **Reconcile**) | **Quotas** | [Quotas](accounting-and-quotas.md#quotas), [Group rules: the total, or each member](accounting-and-quotas.md#group-rules-the-total-or-each-member), [Quota health and reconcile](accounting-and-quotas.md#quota-health-and-reconcile) |
| see each user's quotas: which apply, how much of each they have used, the limit and when it resets, and **reset** any quota on the record, with or without a reason: one user's count of a per-user quota, a user's own quota, or a shared total for everyone it counts | **Quotas**, Usage and resets tab | [Quotas](accounting-and-quotas.md#quotas) |
| decide when and how a request is handled (which reader, refuse), what is stripped from prompts before a provider sees them and for whom, what is looked for (patterns, entities, the NER engine), and try a sample against all of it | **Privacy** (tabs: Pipelines, Redaction policies, Classifiers, Detectors, Test) | [Privacy](privacy.md), [Redaction](redaction.md#operating-it), [Privacy pipelines](privacy-routing.md) |
| add a provider, its credentials and what it reports | **Providers** | [Providers and plugins](gateway.md#providers-and-plugins) |
| change what models are on offer, who may use them and what they cost, and name a model as your clients should show it | **Models** | [Three cost figures](accounting-and-quotas.md#three-cost-figures-one-meaning-each), [A model's name and its display name](gateway.md#a-models-name-and-its-display-name) |
| synthesize text with a Kokoro-compatible voice, speaking speed and audio download | **Speech** | [Text to speech](gateway.md#text-to-speech-v1audiospeech) |
| choose the search backends, set what a search costs per request (0 for billed out of band), and see how many searches each group spent | **Web search** | [Surfaces](gateway.md#surfaces), [Web search: a price per request](accounting-and-quotas.md#web-search-a-price-per-request) |
| offer a model under a name of your own, and change what that name serves without any client changing | **Routing** | [Model aliases](model-aliases.md) |
| add, disable, reset or merge a person | **Users** | [Bundled accounts](bundled-accounts.md), [Identity](identity.md) |
| see at a glance who may use only the chat | **Users** (the **Chat only** badge) | [Chat-only people](identity.md#chat-only-people) |
| decide who belongs together, what a group may use, and who holds coding agents or API keys | **Groups** (the two **Capabilities** toggles) | [Groups](identity.md#groups), [Chat-only people](identity.md#chat-only-people) |
| map or dismiss the group names your identity provider reports | **Groups**, *Groups from your identity provider* | [Mapping the provider's groups](identity.md#mapping-the-providers-groups) |
| configure mail, read the identity provider, decide who may become a user, set what new groups start with, or turn a capability on or off for every group | **Settings** | [Identity](identity.md) |
| see what happened to a person's account, and who did it | **Users → Edit → Activity** | [The audit trail](identity.md#the-audit-trail) |
| see what administrators changed in models, prices, aliases, grants, providers and quota rules, and who did it | **Audit log** | [The administrator audit log](#the-administrator-audit-log) |

Two things on the **Settings** screen are worth knowing before you look for
them. The **identity provider is read-only**: it is set in `.env` and rewritten
at every start ([One provider, set in the environment](identity.md#one-provider-set-in-the-environment)),
so the console shows it and offers **User sync…** only for an external provider
([User sync](oidc-generic-provider.md#user-sync)). What the console *does* edit
is the provisioning policy: who may come to exist, which claim names their
groups, what an IdP group means here, and what new groups start with
([Chat-only people](identity.md#chat-only-people)).

The **Models** screen has one tab per kind of model (chat, embeddings, rerank,
OCR, transcription, speech, decisions, images; the selected tab is kept in the address),
each with its count and, in amber, how many of its models still need a price.
Rows are grouped by provider (collapsible, tagged `local`, `EU` or `router`),
priced in the kind's own unit (per million tokens for chat and speech, per minute, per page, per
image), and carry one status: *Active*, *Needs a price*, *Provider off* or
*Inactive*, with the reason as its tooltip. Aliases are not listed here, and
are not counted in the tabs: they are names, not models of a provider, and are
edited on the **Routing** tab, which a line under the title links to when there
are any. The provider, status and *Local only* filters work on the models
already loaded; the search box asks the server. In a provider's form, the
**Model name prefix** shows the name it produces, because it is used exactly as
typed: end it with `-` or `/` to separate it from the model's own id.

The **Models** screen's **Discover from providers** button reads a provider's catalogue and
offers its models for import. Each model is an entry of two lines: the first is
the choice (tick box, name, upstream id, capabilities, context window), the
second is its whole price in the units its kind is metered on: *In / Out / Cache
read / Cache write* per million tokens for a chat model, *Per minute* for
transcription, *Per page* for OCR, *Per image* (and *Per extra megapixel*) for
an image model, *In* per million tokens for an embedding or rerank model. These
are the same figures, by the same rule, as the Models screen's price cells. A
model the provider publishes no price for in its own unit shows *No price yet*,
never `$0.00`. A model the provider lists without a price is
listed too, marked *No price yet*: tick it and a price field opens on the row —
per million tokens, per page for an OCR model, or per minute of audio for a
transcription model — and typing one there is what
makes the row importable; the import records it in the price history as a price
entered by hand. A chat row also takes optional cache read and cache write rates;
left empty, cached tokens are billed at the input rate. If the provider (or the community file) turns out to publish a
price after all, theirs is the one that is kept and the result says your
figure was not used. A provider can list dozens or hundreds of models, so the
list has a search box (every word must match the model id or name, in any
case; `openai whisper` and `openai/whisper-1` both find `openai/whisper-1`),
kind chips with counts, and a *Show only selected* switch. They only change
what is on screen: ticked models and typed prices are kept while you search, and
**Import** sends every ticked model, shown or not. *Select all shown* ticks the
rows in view that can be imported. Models already in the catalogue are not
listed.

Discovery works out each model's *kind* from what the provider lists, and can be
wrong (a speech model on a server that calls everything a model). Once a row is
ticked it shows a **Kind** box, set to the kind that was found; change it and the
price fields follow (per minute for a transcription model, per page for OCR), and
the model is created as that kind. *Set the kind of all selected models* does the
same for every ticked row. A server you run yourself needs no prices at all:
choose **vLLM, SGLang or llama.cpp** as the provider's type (listed under *Your
own server* when you add one) and its models import free. When the rows of a
provider of another type have no price, the list says so and points to the
Providers screen. See
[Importing models from a provider's catalogue](gateway.md#importing-models-from-a-providers-catalogue).

A model's **Features** (on the model page, and when you add one by hand) are
what it can do. **Images in tool results** is the gateway's own: it lets the
chat show the model page images that come back from a tool, for example the
slides of a document, as users of a vision model expect. It is available only
when the model accepts images (**Accepts: image**), and it starts ticked for
every model that does: for models that already existed when it arrived, for
models imported from a provider's catalogue, and for a model you add by hand
once you tick image input. Turn it off for a model that ignores or mishandles
images placed after a tool result. The chat reads the setting from
`supported_features` on `GET /v1/models`, and the change is recorded in the
[audit log](#the-administrator-audit-log). Removing it from a model stays
removed: the catalogue is read only when a model is created.

**Reasons are optional.** Every form that offers one (resetting a quota, merging
users, a redaction rule, the sign-in policy) labels the field *Reason
(optional)*; a reason you give is kept in the audit log.

A non-administrator who follows a bookmarked admin link is told they are not
one, rather than shown a blank page; the API refuses them regardless.

## The administrator audit log

The **Audit log** screen (`GET /api/admin/audit`, administrators only) lists what
administrators changed in configuration, newest first: when, who (their email at
the time), the action, the target, and an expandable before and after for the
fields that changed. It is separate from the [identity audit
trail](identity.md#the-audit-trail), which records who exists and who may sign
in.

Recorded actions: `model.create|update|delete` (including models imported from a
catalogue), `price.create`, `alias.create|update|delete`,
`grant.group.add|remove` and `grant.user.add|remove` (only when a grant really
changed, so a repeated request records nothing), `provider.create|update|delete`
and `limit.create|update|delete` (quota rules). Each event is written in the
same transaction as the change, so a change that fails leaves no event.

**Credentials are never recorded.** A provider's API key shows only as
`api_key: set`, `rotated` or `cleared`; its extra headers show as header names,
with `extra_headers_values: rotated` when only a value changed; any credential
embedded in a base URL is stripped. Aliases still also write to the identity
events, as before.

Filters: from and to (a day, inclusive), administrator (their id, or part of
their email), action prefix (`grant.` lists every grant change) and target type.
Rows are kept **indefinitely**: there is no retention setting or purge.

## Translations

The console's words live in one catalogue, `apps/console/messages/en.json`:
every button, heading, notice and placeholder on every screen is read from
there, and none is written in the screen's own file. English is the only
language that ships; the machinery exists so that adding one is a file, not a
change to twenty screens.

**Adding a language** is three steps:

1. Copy `messages/en.json` to `messages/<locale>.json` (say, `messages/de.json`)
   and translate the values. The keys and the file's shape stay exactly as they
   are; a `{placeholder}` or a `{#tag}…{/tag}` inside a value is syntax, not
   text, and must survive the translation where it is.
2. Add the locale to `locales` in `apps/console/project.inlang/settings.json`.
3. Run `pnpm --filter @llmp/console i18n:check`. It fails on a key the code uses
   that the new file is missing, and on a message whose placeholders do not
   match the English one, before anything ships.

The language a reader gets is picked in order: an explicit choice stored in the
browser (`localStorage["console.locale"]`), then the browser's own preferred
language if the catalogue has it, then English. Setting the key by hand — say,
`localStorage.setItem("console.locale", "de")` in the console's devtools — is
how you try a translation that has no menu yet.

**Finding what is not yet translated** is what `en-XA` is for. It is a
pseudo-locale generated from the English catalogue
(`pnpm --filter @llmp/console i18n:pseudo`): every message comes back accented
and wrapped in brackets, with the placeholders untouched. Set
`localStorage["console.locale"]` to `en-XA`, reload, and walk the screens: a
string still reading as plain English is one the catalogue does not carry yet.
It is a developer tool — no reader can arrive at it by accident, and no menu
offers it.

`pnpm --filter @llmp/console i18n:check` is the guard, in CI with the console's
own checks: it fails on a key used in code that `en.json` does not have, on
`en-XA.json` being out of date with `en.json`, and on a screen that has been
converted carrying English text in its JSX again.
