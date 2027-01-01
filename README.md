<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="brand/pystino-mark-reversed.svg" />
    <img src="brand/pystino-mark.svg" alt="The Pystino logo" width="240" />
  </picture>
</p>

# Pystino

A self-hosted **OpenAI-compatible LLM gateway** with per-user and per-group
accounting and quotas, PII redaction and OIDC sign-in, plus an admin console.
Point any OpenAI (or Anthropic) client at it; every request is admitted
against quotas, redacted, metered and written to a ledger you can report on.

> The name is *pistino*: Turin dialect for a nitpicker, the person who checks
> every last detail. Which is what an accounting gateway is for.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshot-dark.webp" />
    <img src="docs/screenshot.webp" alt="The Pystino console" />
  </picture>
</p>


## Pystino and Cerea

Pystino is one half of a pair. Each half solves a different problem, and each
runs on its own:

- **Pystino** (this repository) serves the organisation paying for models:
  who may call which model, what it costs, who pays, and what leaves the
  building.
- **[Cerea](https://github.com/paoloviviani/Cerea)** serves the users
  behind them: a self-hosted chat with knowledge bases, artifacts, Python in the
  browser, and **galopin**, which pairs coding agents on a user's own
  machine.

Pystino alone serves any OpenAI or Anthropic client: scripts, IDEs, coding
agents. Cerea alone runs against any OpenAI-compatible endpoint with one
shared key. Together they are the intended setup: the chat calls Pystino's
`/v1` with each user's own sign-in token, so spend, quotas, model access and
redaction follow the user, and the chat gains Pystino's web search, document
reader and metered coding agents. The full stack is deployed with Cerea's
deploy kit (`kit/` in the Cerea repository); `deploy/` here runs Pystino alone.

## Features

- **One API for many providers.** OpenAI-compatible surfaces in front of any
  number of upstreams (OpenAI, Anthropic, Mistral, OpenRouter, Cortecs and
  any OpenAI-compatible endpoint), with per-group model access, aliases and
  failover. A provider that is not listed can be
  [added with a file](docs/add-provider-file.md).
- **Accounting you can bill from.** Every request lands in a PostgreSQL
  ledger: caller, billing group, tokens, and cost computed from your prices
  and recorded beside the provider's own figure. Usage is never silently
  zero: if the upstream reports none, tokens are counted locally and marked
  estimated.
- **Quotas that hold under concurrency**, per user and per group, with a
  reservation between the check and the upstream call.
- **PII redaction** before anything leaves: detected entities become
  deterministic placeholders and are restored in the answer, with per-group
  and per-model policy.
- **OIDC-only sign-in** against one identity provider, the bundled Authelia
  or your own issuer, with groups from claims, directory sync or SCIM. To
  combine several sources of users, federate them in your own IdP. Programs
  use revocable API keys or OIDC access tokens.
- **More than chat.** Embeddings, reranking, decision models, image
  generation, speech to text and text to speech, document extraction (OCR, or a
  local reader that keeps documents inside the deployment) and web search
  across several backends, each recorded in the ledger like any other call.
- **Coding agents on the same footing.** One script points opencode at the
  gateway ([docs/coding-agents.md](docs/coding-agents.md)), so an agent's
  calls are billed and limited like a user's.
- **An admin console** for spend, reports, quotas, providers, models and
  prices, users, groups and redaction rules.

## Quick start

`deploy/` is a self-contained Pystino deployment: the gateway, its console
and, optionally, the bundled Authelia and redaction. No chat: that is the
Pystino-alone setup.

```sh
cp deploy/.env.example deploy/.env && chmod 600 deploy/.env
$EDITOR deploy/.env          # every variable is explained; every secret names its command
cd deploy && docker compose up -d --wait
```

The first sign-in with `PYSTINO_BOOTSTRAP_ADMIN_EMAIL` becomes the
administrator. To upgrade, [back up the database](docs/deployment.md#backups),
then `git pull && docker compose pull && docker compose up -d --wait`. For the full stack with the Cerea chat, use the
**deploy kit** instead (`kit/` in the [Cerea repository](https://github.com/paoloviviani/Cerea)); it uses the same variable names, so a
`deploy/.env` carries over. Details: [docs/deployment.md](docs/deployment.md).

## Configuration

Settings come from the environment (`deploy/.env`; a gateway setting that
`deploy/compose.yaml` does not pass on goes in a `compose.override.yaml`). The groups that matter:

| | |
|---|---|
| Origin and TLS | `PUBLIC_ORIGIN`, `TLS_MODE` (`acme`, `internal`, or `upstream` when TLS ends in front) |
| Identity | `OIDC_ISSUER`, `OIDC_CONSOLE_CLIENT_*`, `PYSTINO_BOOTSTRAP_ADMIN_EMAIL`; the `authelia` profile for the bundled IdP |
| Secrets | `GATEWAY_SECRET_KEY` (encrypts provider keys at rest, and API keys where they can be shown again), `GATEWAY_SESSION_SECRET`, `POSTGRES_PASSWORD` |
| Features | `GATEWAY_ACCOUNTING__ENABLED`, `GATEWAY_QUOTA__ENABLED`, `GATEWAY_REDACTION__ENGINE` and the `redaction` profile |
| First provider | `GATEWAY_UPSTREAM__BASE_URL`, `GATEWAY_UPSTREAM__API_KEY`; more are added in the console |

Every gateway setting is in `apps/gateway/src/gateway/config.py`
(`GATEWAY_*`, nested with `__`).

## The console

Served at `/console` and signed in through OIDC. Administrators manage
providers and their credentials, models with prices and access, users and
groups, quotas, redaction rules and the identity provider's settings, and
read spend and usage reports. Everyone else sees their own usage, limits and API keys. The
management API behind it is under `/api`. A generated reference at `/docs`
is off by default.

## The API

| Surface | Path |
|---|---|
| Chat completions (streaming and not) | `POST /v1/chat/completions` |
| Responses | `POST /v1/responses` |
| Anthropic Messages | `POST /v1/messages` |
| Embeddings | `POST /v1/embeddings` |
| Reranking | `POST /v1/rerank` |
| Decisions | `POST /v1/decisions` |
| Speech to text, file and live | `POST /v1/audio/transcriptions`, `GET /v1/realtime` |
| Text to speech | `POST /v1/audio/speech`, `GET /v1/audio/voices` |
| Image generation | `POST /v1/images/generations` |
| Document extraction (OCR) | `POST /v1/ocr` |
| Web search, priced per search | `POST /v1/search` |
| Models, the caller's view | `GET /v1/models` |
| Who am I, my billing groups, my usage | `GET /v1/me`, `GET /v1/billing/groups`, `GET /v1/pystino/usage` |

Authenticate with an API key (`Authorization: Bearer gwk_…`) or an OIDC access
token carrying the configured audience. A caller in several groups picks the
one to bill with `x-bill-to`.

## Development

```sh
uv sync && pnpm install
uv run pytest -q                                  # SQLite and a fake upstream: no services needed
uv run ruff check . && uv run ruff format --check .
uv run mypy apps/gateway/src packages/shared-py/src services
pnpm -r test && pnpm -r typecheck                 # the console and the UI package
./scripts/smoke_test.sh                           # end to end over real HTTP
```

Toolchains, git hooks, every test layer, CI, releasing and the repository's
conventions are in [CONTRIBUTING.md](CONTRIBUTING.md), which is also the
[Development](https://paoloviviani.github.io/Pystino/development/) page of the
documentation. `deploy/dev/smoke.yml` adds a fake upstream to the compose
deployment. External-IdP paths are developed against any OIDC provider you
run separately. The console is `apps/console` (React, pnpm), built into the
gateway image. Live checks against a running stack are in `scripts/*_live.py`.

## Documentation

The documentation site is <https://paoloviviani.github.io/Pystino/>, built from
`docs/` (`uv run mkdocs build --strict`):
[getting started](docs/getting-started.md) ·
[deployment](docs/deployment.md) ·
[using the API](docs/gateway.md) ·
[configure opencode](docs/coding-agents.md#point-opencode-at-the-gateway-with-a-script) ·
[your account](docs/your-usage.md) ·
[console map](docs/console.md) ·
[identity](docs/identity.md) ·
[models and providers](docs/models.md) ·
[quotas](docs/quotas.md) ·
[privacy](docs/privacy.md) ·
[operations](docs/operations.md) ·
[development](docs/development.md). The gateway package has its own
[README](apps/gateway/README.md).

## Contributing, security, licence

See [CONTRIBUTING.md](CONTRIBUTING.md) and, for vulnerabilities,
[SECURITY.md](SECURITY.md). Pystino is Copyright 2026 Paolo Viviani and
licensed under the [Apache-2.0](LICENSE); attributions are in
[NOTICE](NOTICE). How this code was written is disclosed in
[AI-DISCLOSURE.md](AI-DISCLOSURE.md).

## Acknowledgments

This work is supported by [LINKS Foundation](https://linksfoundation.com/en/).
