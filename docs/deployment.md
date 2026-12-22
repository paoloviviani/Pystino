# Deployment

`deploy/` in this repository runs Pystino on its own: the gateway and its console, with no chat. It is a compose file, a documented `.env.example`, and the configuration for the Caddy proxy and the bundled Authelia identity provider.

**Want the chat too?** Use the Cerea deploy kit (`kit/` in the [Cerea repository](https://github.com/paoloviviani/Cerea)). It uses the same variable names, so you can move later: copy this `.env` and the compose project name over, run `./configure` to add the chat's secrets, then `docker compose up -d`.

## What runs

`deploy/compose.yaml` builds nothing: every service names a published image. Add-ons are compose **profiles**, chosen by `COMPOSE_PROFILES` in `.env`.

| Service | Profile | What it is |
|---|---|---|
| `postgres` | always | the database |
| `bootstrap` | always | creates the bundled Authelia's signing key and first user, only if absent |
| `valkey`, `migrate`, `gateway` | always | the gateway, its console and quota counters |
| `proxy` | always | Caddy |
| `authelia` | `authelia` | the bundled identity provider at `/authelia` |
| `redaction`, `extractor` | `redaction` | detection for [redaction](redaction.md), pattern-only as published, and the [document reader](extractor-engines.md) |

Only the proxy is published. The gateway is also on `127.0.0.1` of the host.

## Setting up

```bash
cp deploy/.env.example deploy/.env
chmod 600 deploy/.env
$EDITOR deploy/.env      # every variable is explained where it stands
cd deploy && docker compose up -d --wait
```

There is no `./configure` here: you fill in `.env` by hand. Each secret names the command that creates it (`openssl rand -hex 32`, or for Authelia digests `docker run --rm authelia/authelia:4.39.22 authelia crypto hash generate …`).

The first person to sign in with the email in `PYSTINO_BOOTSTRAP_ADMIN_EMAIL` becomes an administrator. This works **once per deployment**: after any administrator exists it never fires again, even if all are deactivated. With the bundled Authelia, that account's password is the one you chose when you created `AUTHELIA_ADMIN_PASSWORD_DIGEST`.

The gateway and redaction images are public (`ghcr.io/paoloviviani/pystino-gateway`, `pystino-redaction`); pulling needs no login.

## TLS modes

Set `TLS_MODE`; `.env.example` gives the matching `SITE_ADDRESS` and `TLS_DIRECTIVE`.

- **`acme`**: a public DNS name with ports 80 and 443 reachable. Caddy gets a Let's Encrypt certificate.
- **`internal`**: Caddy's own certificate authority. Browsers warn. For development and private networks.
- **`upstream`**: TLS ends in front of this host (load balancer or edge proxy), which reaches Caddy over plain HTTP on `HTTP_PORT`. The edge must pass the original `Host`, forward WebSocket upgrades and not buffer responses. The proxy trusts `X-Forwarded-For` only from `TRUSTED_PROXIES` (default `private_ranges`).

## Identity

Users sign in through one OpenID Connect provider: the bundled Authelia or your own, named by the `OIDC_*` variables. There is no password sign-in in the gateway. The gateway re-reads these variables at every start and shows the provider read-only in the console. Variables, administrators and startup checks are on [Identity](identity.md). The bundled Authelia's accounts are managed on the console's **Users** page ([Bundled accounts](bundled-accounts.md)). If nobody can administer, use [break-glass](accounts-recovery.md#break-glass).

## Serving chats deployed elsewhere

One Pystino can serve chats that run elsewhere (the deploy kit's `satellite` preset): each runs only the chat, sets `OPENAI_BASE_URL` to this gateway's `/v1`, signs users in against this gateway's identity provider and reads usage with each user's own token. Quotas and model access stay here.

Two limits:

- **One chat client.** `GATEWAY_OIDC__CHAT_CLIENT_ID` is a single value, and chat sign-in (`/v1/session/announce`) refuses tokens of any other client. All satellite chats share that client id, with each chat's redirect URI registered on it. `GATEWAY_OIDC__ACCEPTED_CLIENTS` names the clients that may sign in at all.
- **Deleting a user erases one chat.** `GATEWAY_CHAT__ERASURE_URL` is a single address. Data on any other chat must be erased by its operator.

`GATEWAY_CHAT__ENABLED` (default `false`) says this gateway serves a chat; the deploy kit sets it. When `false`, the code-agent and local-connector settings are hidden in the console and refused by the API.

## Upgrading

Snapshot the volumes first: database downgrades are not promised.

```bash
git pull
docker compose pull
docker compose up -d --wait
```

A release that changes the Caddy or Authelia files recreates those containers. If you edit them yourself, run `docker compose up -d --force-recreate proxy authelia`. A later `git pull` overwrites edits to generated files, so put your own Caddy snippets in `deploy/proxy.d/`.

### Where `deploy/` comes from

`compose.yaml`, `.env.example`, `caddy/`, `authelia/`, `tools/pin` and the third-party image lines of `release.env` are generated from the Cerea deploy kit; each file says "do not edit". To change them, change the kit. The rest of `deploy/` is hand-kept, including `providers.d/` and `proxy.d/`.

### Upgrading from files that were hand-written

The first release with generated files keeps your `.env` and volumes. What you will notice:

- **Every container is recreated once**, including the database, so the gateway is down briefly. Recreating Authelia signs everyone out of it. Upgrade at a quiet moment.
- Authelia gains rate limits and an SMTP password-reset template, inactive unless `SMTP_HOST` and `AUTHELIA_RESET_PASSWORD_JWT_SECRET` are both set.
- The proxy answers 404 on `/internal/*`, and unknown addresses get an HTML "Page not found" page in a browser.
- `ACCESS_CODE_AGENTS` and `ACCESS_API_KEYS` now read `on` or `off`. The old `everyone` and `groups` still work, with a warning.
- New optional variables: `DEFAULT_SNI_DIRECTIVE`, `OIDC_SCOPES_JSON`, `GATEWAY_TRANSCRIPT_RETENTION_HOURS` (default 24), the `EXTRACTOR_*` settings, `AUTHELIA_RESET_PASSWORD_JWT_SECRET`.
- `deploy/pin.py` is now `deploy/tools/pin`.

## Adding a component

- A Caddy snippet goes in `deploy/proxy.d/` (git-ignored). Reload with `docker compose exec proxy caddy reload --config /etc/caddy/Caddyfile`.
- A provider catalogue override goes in `deploy/providers.d/` (YAML, git-ignored); see [Provider catalogue](provider-catalogue.md). Restart the gateway after a change.

## Backups

Back up:

- **`deploy/.env`**. `GATEWAY_SECRET_KEY` decrypts provider keys and `AUTHELIA_STORAGE_KEY` protects every user's identity; losing either loses data. `GATEWAY_REDACTION__PLACEHOLDER_KEY` keeps placeholders consistent with stored transcripts.
- **The volumes** `postgres-data`, `authelia-config` and `authelia-data`.
