# The console

The console at `/console` is where users see their own account and administrators run the gateway. Administrators switch between **User** and **Admin** in the top bar. When Pystino is installed with Cerea, **Back to Cerea** in the top bar returns to the chat (`GATEWAY_CHAT__URL`, which the deploy kit sets).

## For everyone

| Screen | What it shows |
|---|---|
| **Quotas** | the quotas that apply to you, and your own ones ([your quotas](your-quotas.md)). The console opens here |
| **Your usage** | your spend ([your usage](your-usage.md)) |
| **Your requests** | your requests, one per line |
| **API keys** | your [API keys](byok.md#api-keys), and how to use them with [coding agents](coding-agents.md) |
| **Your providers and models** | your [own providers](byok.md), if you have the capability |
| **Privacy** | your own [pipelines and policies](your-privacy.md), a test box and the redactions report: what was hidden from providers. Tabs **Pipelines**, **Policies**, **Test**, **Redactions report** |
| **User profile** | your default billing group, your password and your groups |

The account menu at the top right has **User profile**, **Dark theme** and **Sign out**. Administrators also have **Exact figures** there, which shows every decimal.

## Administration

**Summary** lists what needs a look: privacy off, no sign-in provider, a quota at its limit or over 80% used, a provider out of credit or switched off, models with no price, quota counters that differ from the records, and users awaiting approval. A check that could not be read says so.

| I want to… | Screen | Read |
|---|---|---|
| see spend by group, user, model, provider or day | **Usage** | [Accounting](accounting-and-quotas.md) |
| list and export every request | **Requests** | [The request log](accounting-and-quotas.md#the-request-log) |
| set limits, see use, reset, check counters | **Quotas** (**Rules**, **Usage and resets**, **Health**) | [Quotas](quotas.md) |
| add a provider, mark it healthy, refresh prices | **Providers** | [Providers](providers.md) |
| see and hold users' own providers | **Private providers** | [Users' own providers](byok-admin.md) |
| add models, prices and access | **Models** | [Models](models.md), [Prices](prices.md) |
| try a speech model: type text, pick a voice, play or download the audio | **Speech** | [Text to speech](speech.md#text-to-speech-v1audiospeech) |
| offer one name over several models | **Routing** | [Aliases](model-aliases.md), [Failover](failover.md) |
| set search backends, prices and who searches with what | **Web search** | [Web search](search.md) |
| hide or block content | **Privacy** (**Pipelines**, **Redaction policies**, **Classifiers**, **Detectors**, **Test**) | [Privacy](privacy.md) |
| add, invite, disable, merge or delete users | **Users** | [Bundled accounts](bundled-accounts.md), [Accounts](accounts-recovery.md) |
| manage groups, their capabilities and provider group names | **Groups** | [Groups](groups.md) |
| set who may join, defaults for new groups and mail | **Settings** | [Identity](identity.md) |
| see what administrators changed | **Audit log** | [below](#the-administrator-audit-log) |
| see one account's history | **Users → Edit → Activity** | [The audit trail](accounts-recovery.md#the-audit-trail) |

**Speech** offers the speech models you are granted. What you synthesize there is an ordinary request of yours: your default billing group pays, your quotas and the privacy rules apply, and it appears in **Requests**. It uses your console session, not an API key (routes `/api/admin/speech`).

**Settings** has four tabs: **Sign-in**, **Capabilities**, **Email** and **About this server**. The identity provider is read-only there, because it comes from `.env` ([Identity](identity.md)). Email is set by the server's environment.

## The administrator audit log

**Audit log** lists what administrators changed, newest first: when, who, the action, the target and the before and after. It records models and imports, prices, aliases, grants, providers, quota rules, holds on users' own providers and the search backend a group searches with. Credentials are never recorded: a key shows only as set, rotated or cleared. Filter by date, administrator, action prefix (`grant.`) and target type. Entries are kept indefinitely.

User and sign-in actions are in the [identity audit trail](accounts-recovery.md#the-audit-trail) instead.

## Translations

The console's words are in `apps/console/messages/en.json`; English is the only language shipped. To add one, copy it to `messages/<locale>.json`, add the locale in `apps/console/project.inlang/settings.json` and run `pnpm --filter @llmp/console i18n:check`. Details are in the [developer notes](https://github.com/paoloviviani/Pystino/blob/main/docs/dev/console-translations.md).
