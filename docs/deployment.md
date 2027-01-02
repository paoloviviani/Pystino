# Deployment

For operators. `deploy/` in this repository runs Pystino on its own: the gateway and its console, with no chat. It is a compose file, a documented `.env.example`, and the configuration for the Caddy proxy and the bundled Authelia identity provider.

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

You must decide at least: the address and [TLS mode](#tls-modes), who signs users in ([Identity](#identity)), the secrets, and `COMPOSE_PROFILES`. To try it on one machine first, follow [Getting started](getting-started.md), which lists every value.

With the bundled Authelia, the first user to sign in with the email in `PYSTINO_BOOTSTRAP_ADMIN_EMAIL` becomes an administrator. This works **once per deployment**: after any administrator exists it never fires again, even if all are deactivated. That account's password is the one you chose when you created `AUTHELIA_ADMIN_PASSWORD_DIGEST`. With your own provider, name the administrators with `OIDC_ADMIN_EMAIL` or a claim instead.

Then, in the console at `<PUBLIC_ORIGIN>/console`: add a [provider](providers.md), import [models](models.md), and grant them to [groups](groups.md). Redaction is off until you turn on its profile: see [Redaction service](redaction-service.md).

The gateway and redaction images are public (`ghcr.io/paoloviviani/pystino-gateway`, `pystino-redaction`); pulling needs no login.

### Settings that `.env.example` does not list

`compose.yaml` passes the gateway only the variables that `.env.example` names. Some pages name a gateway setting that is not among them (`GATEWAY_…`): writing it in `.env` has no effect. Put it in a file next to `compose.yaml`, called `compose.override.yaml`, which Docker Compose reads by itself:

```yaml
services:
  gateway:
    environment:
      GATEWAY_BILLING_TIMEZONE: "Europe/Rome"
```

Then run `docker compose up -d`. If you name files with `-f`, name this one too.

## TLS modes

Set `TLS_MODE`; `.env.example` gives the matching `SITE_ADDRESS` and `TLS_DIRECTIVE`.

- **`acme`**: a public DNS name with ports 80 and 443 reachable. Caddy gets a Let's Encrypt certificate for the account `ACME_EMAIL`.
- **`internal`**: Caddy's own certificate authority. Browsers warn. For development and private networks. If the host is an IP address, also set `DEFAULT_SNI_DIRECTIVE='default_sni <ip>'`.
- **`upstream`**: TLS ends in front of this host (load balancer or edge proxy), which reaches Caddy over plain HTTP on `HTTP_PORT`. `PUBLIC_ORIGIN` is still `https://`. The edge must pass the original `Host`, forward WebSocket upgrades and not buffer responses, or streamed answers arrive all at once. The proxy trusts `X-Forwarded-For` only from `TRUSTED_PROXIES` (default `private_ranges`): add the edge's addresses if they are public, or logs show the edge instead of the client. Plain HTTP on that port is unencrypted, so keep it reachable only from the edge (`PUBLIC_BIND`, or a firewall).

## Identity

Users sign in through one OpenID Connect provider: the bundled Authelia or your own, named by the `OIDC_*` variables. There is no password sign-in in the gateway. The gateway re-reads these variables at every start and shows the provider read-only in the console. Variables, administrators and startup checks are on [Identity](identity.md). The bundled Authelia's accounts are managed on the console's **Users** page ([Bundled accounts](bundled-accounts.md)). If nobody can administer, use [break-glass](accounts-recovery.md#break-glass).

## Showing API keys again

By default an API key is shown once: the gateway keeps only a hash. With `GATEWAY_SHOW_API_KEYS=true` (default `false`; with Cerea's deploy kit set it in `.env`, with this repository's `deploy/` in [`compose.override.yaml`](#settings-that-envexample-does-not-list)), a key created from then on is also stored encrypted with `GATEWAY_SECRET_KEY`, and its owner can see it again on the console's **API keys** page. The gateway does not start with the setting on and no `GATEWAY_SECRET_KEY`. The hash is still the only thing that authenticates a request. Keys created before, keys the gateway issues itself and keys made by `gateway seed` have no stored copy.

**What it costs.** Whoever has both the database and `GATEWAY_SECRET_KEY` can read those keys; without the setting, nobody can. A stolen database without the encryption key still gives no usable key. Someone who can write to the database can move a user's account or keys to themselves and read them in the console, so protect write access as you protect `.env`. The same goes for an administrator who can change the identity provider, who can sign in as any user.

**The fresh sign-in.** **Show key** sends the user back to the identity provider to authenticate again, and the key is shown only if the ID token's `auth_time` says they just did. A provider that sends no `auth_time`, or answers from its own session without asking again, means keys cannot be shown; the gateway logs a warning naming the provider. Its clock and the gateway's must agree to within `GATEWAY_OIDC__LEEWAY_SECONDS` (default 60). Each showing is written to the [audit trail](accounts-recovery.md#the-audit-trail) as `api_key.show`, with the key's prefix.

**When a stored copy is deleted.** The key itself keeps working as before:

- the key is revoked, or deleted;
- the key expires (within an hour);
- the setting is turned off: every copy is deleted when the gateway next starts. Database backups made while it was on still hold them;
- an administrator merges two accounts: both users' copies;
- an administrator uses **Reset password** or **Create sign-in** for a user, or `break-glass` gives an existing user a login or a new password;
- another sign-in is linked to the user's account.

Whenever an administrator has set a user's password (**Add user**, **Reset password**, **Create sign-in** or `break-glass`), they can sign in as that user until the user changes it, and could be shown any key created before then.

**Rotating `GATEWAY_SECRET_KEY`.** Put the new value first and keep the old one after a comma: the gateway re-encrypts the stored copies within an hour of starting. A copy that no listed key can read is kept, counted in a warning, and cannot be shown until its key is listed again.

## Serving chats deployed elsewhere

One Pystino can serve chats that run elsewhere (the deploy kit's `satellite` preset): each runs only the chat, sets `OPENAI_BASE_URL` to this gateway's `/v1`, signs users in against this gateway's identity provider and reads usage with each user's own token. Quotas and model access stay here.

Two limits:

- **One chat client.** `OIDC_CHAT_CLIENT_ID` is a single value, and chat sign-in (`/v1/session/announce`) refuses tokens of any other client. All satellite chats share that client id, with each chat's redirect URI registered on it. `OIDC_ACCEPTED_CLIENTS` names the clients whose tokens `/v1` accepts at all; left empty, it includes that one.
- **Deleting a user erases one chat.** `GATEWAY_CHAT__ERASURE_URL` (with `GATEWAY_CHAT__ERASURE_TOKEN`) is a single address, and without it a user who has signed in [cannot be deleted](accounts-recovery.md#merging-and-deleting-accounts). Data on any other chat must be erased by its operator.

`GATEWAY_CHAT__ENABLED` (default `false`) says this gateway serves a chat; the deploy kit sets it. When `false`, the code-agent and local-connector settings are hidden in the console and refused by the API, and those two capabilities do not restrict agent machines. The `GATEWAY_CHAT__…` settings go in [`compose.override.yaml`](#settings-that-envexample-does-not-list).

## Upgrading

[Back up](#backups) first: an upgrade changes the database, and an older version cannot read it afterwards. To go back you restore that backup, unless the changelog of the release gives a shorter way. Read the [changelog](changelog.md) for anything to do by hand.

```bash
git pull
docker compose pull
docker compose up -d --wait
```

Run it from `deploy/`. The gateway is down for a moment while it restarts. A release that changes the Caddy or Authelia files recreates those containers too, and recreating Authelia signs users out of it. If you edit them yourself, run `docker compose up -d --force-recreate proxy authelia`. A later `git pull` overwrites edits to generated files, so put your own Caddy snippets in `deploy/proxy.d/`.

### Where `deploy/` comes from

`compose.yaml`, `.env.example`, `caddy/`, `authelia/`, `tools/pin` and the third-party image lines of `release.env` are generated from the Cerea deploy kit; each file says "do not edit". To change them, change the kit. The rest of `deploy/` is hand-kept, including `providers.d/` and `proxy.d/`.

### Upgrading from files that were hand-written

The first release with generated files keeps your `.env` and volumes. What you will notice:

- **Every container is recreated once**, including the database, so the gateway is down briefly. Recreating Authelia signs everyone out of it. Upgrade at a quiet moment.
- Authelia gains rate limits and an SMTP password-reset template, inactive unless `SMTP_HOST` and `AUTHELIA_RESET_PASSWORD_JWT_SECRET` are both set.
- The proxy answers 404 on `/internal/*`, and unknown addresses get an HTML "Page not found" page in a browser.
- `ACCESS_CODE_AGENTS` and `ACCESS_API_KEYS` now read `on` or `off`. The old `everyone` and `groups` still work for now, with a warning in the log.
- New optional variables: `DEFAULT_SNI_DIRECTIVE`, `OIDC_SCOPES_JSON`, `GATEWAY_TRANSCRIPT_RETENTION_HOURS` (default 24), the `EXTRACTOR_*` settings, `AUTHELIA_RESET_PASSWORD_JWT_SECRET`.
- `deploy/pin.py` is now `deploy/tools/pin`.

## Adding a component

- A Caddy snippet goes in `deploy/proxy.d/` (git-ignored). Reload with `docker compose exec proxy caddy reload --config /etc/caddy/Caddyfile`.
- A provider catalogue override goes in `deploy/providers.d/` (YAML, git-ignored), or can be managed live under **Providers → Provider catalogue** in the console; see [Provider catalogue](provider-catalogue.md). Changes apply within 10 seconds without restarting (or immediately via **Reload files**).

## Backups

Back up:

- **`deploy/.env`**, kept somewhere safe and apart from the data, because it holds every secret. Without `GATEWAY_SECRET_KEY` the stored provider keys, and [stored API keys](#showing-api-keys-again), cannot be read. Without `AUTHELIA_STORAGE_KEY` every user of the bundled Authelia comes back as a new, empty account. `REDACTION_PLACEHOLDER_KEY` keeps placeholders consistent with stored conversations.
- **The database**, in the volume `postgres-data`.
- **The bundled Authelia's** users, signing key and user ids, in the volumes `authelia-config` and `authelia-data`.
- Your own files in `deploy/proxy.d/`, `deploy/providers.d/` and `deploy/compose.override.yaml`.

Do not copy a database volume while PostgreSQL runs: the copy may not start. Dump it instead, from `deploy/`:

```bash
docker compose exec -T postgres pg_dump -U gateway gateway | gzip > pystino-db.sql.gz
docker run --rm -v pystino_authelia-config:/c:ro -v pystino_authelia-data:/d:ro \
  -v "$PWD":/out alpine tar czf /out/pystino-authelia.tar.gz /c /d
```

(`gateway` is `POSTGRES_USER` and `POSTGRES_DB`; `pystino_` is `COMPOSE_PROJECT_NAME`.) Both files hold personal data.

To restore on an empty deployment, with the same `.env` and the same Pystino version:

```bash
docker compose up -d --wait postgres
gunzip -c pystino-db.sql.gz | docker compose exec -T postgres psql -U gateway gateway
docker compose create authelia
docker run --rm -v pystino_authelia-config:/c -v pystino_authelia-data:/d \
  -v "$PWD":/out alpine tar xzf /out/pystino-authelia.tar.gz -C /
docker compose up -d --wait
```

Usage counters need no backup, but after restoring only the database they still show the later figures: press **Reconcile** under **Quotas**, [Health](quotas.md#quota-health-and-reconcile).
