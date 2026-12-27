![Pystino](assets/brand/pystino-mark.svg#only-light){ .hero-logo }
![Pystino](assets/brand/pystino-mark-reversed.svg#only-dark){ .hero-logo }

# Pystino

A self-hosted, OpenAI-compatible model **gateway** with per-user and per-group accounting, quotas, redaction and OIDC sign-in, plus the **console** that runs it. The name is *pistino*: Turin dialect for a nitpicker.
{ .lead }

One address serves the `/v1` API, the management API and the console at `/console`. Pystino pairs with [Cerea](https://github.com/paoloviviani/Cerea), the chat, which calls its `/v1` API. Each runs on its own.

[Get started](getting-started.md){ .md-button .md-button--primary }
[The API](gateway.md){ .md-button }
{ .hero-actions }

![The Pystino console overview](screenshot.webp#only-light){ .hero-shot }
![The Pystino console overview](screenshot-dark.webp#only-dark){ .hero-shot }

## Where to go next

**Start**

- [Getting started](getting-started.md): run it and make a first request.
- [Deployment](deployment.md): TLS, identity, upgrades and backups.

**Use the API**

- [API overview](gateway.md): the routes, authentication and limits.
- [Chat](chat.md), [embeddings and rerank](embeddings.md), [images](images.md), [speech](speech.md), [documents](documents.md), [web search](search.md), [decision models](decision-models.md).
- [Coding agents](coding-agents.md): point opencode at your gateway with one command.
- [Firefox Smart Window](firefox-smart-window.md): use your gateway's models in Firefox's assistant.

**Your account**

- [Your usage](your-usage.md), [your quotas](your-quotas.md), [your keys and providers](byok.md), [your privacy](your-privacy.md).

**Administer**

- [The console](console.md): which screen does what.
- [Identity](identity.md), [groups](groups.md), [models](models.md), [providers](providers.md), [quotas](quotas.md) and [privacy](privacy.md).

**Operate**: [operations](operations.md), [metrics](metrics.md), [performance](performance.md). Changes are in the [changelog](changelog.md); contributors start at [development](development.md).

## The rest of the stack

Pystino controls model calls: access, cost, quotas and redaction. [Cerea](https://paoloviviani.github.io/Cerea/) is the chat that users work in. Cerea's `kit/` directory is the deploy kit that runs both; its [README](https://github.com/paoloviviani/Cerea/blob/stable/kit/README.md) is the runbook.

## Versions

This site follows `main` and is not versioned per release. The [deploy kit's changelog](https://github.com/paoloviviani/Cerea/blob/stable/kit/CHANGELOG.md) records which Pystino and Cerea versions each release of the stack pins together.

## Licence

[Apache-2.0](https://github.com/paoloviviani/Pystino/blob/main/LICENSE) for all first-party code. Dependencies are under OSI-approved licences, with no CLA and no open-core model.
