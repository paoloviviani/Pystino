# Deployment

`deploy/` in this repository is a self-contained deployment of Pystino: the
gateway and its console, alone, with no chat. Everything is readable files you
edit and `git pull`: a compose file, a documented `.env.example`, and the
Caddy and Authelia configuration mounted into their stock images. Those files
are generated from the Cerea kit ([where `deploy/` comes from](#where-deploy-comes-from)); you still read and run them as they are.

**Want the chat too?** Use the Cerea deploy kit (`kit/` in the [Cerea repository](https://github.com/paoloviviani/Cerea)) instead. It is the same variable names and `.env` conventions, so
moving to it later is: copy this `.env` and the compose project name over,
`./configure` again to add the chat's secrets, then `docker compose up -d`.

## Serving chats you don't deploy here

A central Pystino can serve chat deployments that live elsewhere: each one
(the `satellite` preset in the deploy kit) runs only the chat, pointed here
with `OPENAI_BASE_URL` at this gateway's public `/v1`, signing users in
against this gateway's identity provider, and reading this gateway's
ledger with each person's own token. Quotas, accounting and model access
stay central, administered here.

Two limits are structural, and worth knowing before you promise anything:

- **One chat client.** `GATEWAY_OIDC__CHAT_CLIENT_ID` is a single value, and
  `/v1/session/announce` refuses tokens issued to any other client. Several
  satellite chats must share that one client id, with each chat's redirect
  URI registered on it. `GATEWAY_OIDC__ACCEPTED_CLIENTS` names the clients
  that may sign in at all — add each satellite's identity-provider client
  if it differs from the bundled one.
- **Erasure reaches one chat.** `GATEWAY_CHAT__ERASURE_URL` is a single
  URL: deleting a person here erases their data on _that_ chat, not on any
  other satellite deployment. A person's data on a second chat must be
  erased there, by its operator.

- **`GATEWAY_CHAT__ENABLED`** (default `false`) says this gateway serves a
  chat. The Cerea kit sets it to `true` whenever its chat profile is active;
  Pystino's own `deploy/compose.yaml` leaves it `false`. Code agents and local
  connectors are chat concepts, so when it is `false` their group flags are
  hidden in the console, refused by the admin API (400), left out of the
  `capabilities` that `/v1/me` and `/api/me` report, and the machine-client
  gate does not apply. The data (`groups.code_agents_allowed`,
  `groups.local_connectors_allowed`) exists either way, so turning the setting
  on later needs no migration.

## What runs

`deploy/compose.yaml` builds nothing: every service names an image, and
add-ons are compose **profiles** chosen by `COMPOSE_PROFILES` in `.env`.

| Service                        | Profile     | What it is                                                                                                                    |
| ------------------------------ | ----------- | ----------------------------------------------------------------------------------------------------------------------------- |
| `postgres`                     | always      | the gateway's database (with pgvector)                                                                                        |
| `bootstrap`                    | always      | one-shot on every `up`: the bundled Authelia's signing key and first user — created only if absent, never overwritten         |
| `valkey`, `migrate`, `gateway` | always      | the gateway and its console; there is no `gateway` profile here, because the gateway is the only thing this deployment serves |
| `proxy`                        | always      | stock Caddy, reading `deploy/caddy/` (mounted read-only)                                                                      |
| `authelia`                     | `authelia`  | the bundled identity provider at `/authelia`, stock image, reading `deploy/authelia/`                                         |
| `redaction`, `extractor`       | `redaction` | Presidio, pattern-only in the published image (`extractor` can use an OCR or Docling image, [built locally](extractor-engines.md)) |

## Setting up

```bash
cp deploy/.env.example deploy/.env
chmod 600 deploy/.env
$EDITOR deploy/.env      # every variable is explained where it stands
cd deploy && docker compose up -d --wait
```

There is no `./configure` here (unlike the full stack) — filling in `.env` by
hand is the point of a self-contained, gateway-only deployment: nothing to
read but a compose file and a `.env.example`. Every secret names the command
that mints it (`openssl rand -hex 32`, or, for the bundled Authelia's
digests, `docker run --rm authelia/authelia:4.39.22 authelia crypto hash
generate …`).

The first person to sign in with the email in `PYSTINO_BOOTSTRAP_ADMIN_EMAIL`
becomes an administrator. That bootstrap is honoured once per deployment:
once any administrator exists it never fires again, so deactivating every
administrator does not re-arm it. With the bundled Authelia, the
first account's password is whatever `AUTHELIA_ADMIN_PASSWORD_DIGEST` is a
digest of — you chose it when you minted the digest, so there is nothing to
read back afterwards.

**Images.** The gateway and redaction images are public on the GitHub
Container Registry (`ghcr.io/paoloviviani/pystino-gateway`,
`pystino-redaction`), at the version `deploy/compose.yaml` pins; `docker compose
pull` needs no login.

## TLS modes

Three, chosen by `TLS_MODE` (`deploy/.env.example` has the exact
`SITE_ADDRESS`/`TLS_DIRECTIVE` pair each needs):

- **`acme`** — a public DNS name, ports 80 and 443 reachable: Caddy gets a
  Let's Encrypt certificate.
- **`internal`** — Caddy's own CA; browsers warn. Development and private
  networks.
- **`upstream`** — TLS ends in front of this host (a load balancer, an edge
  proxy such as a NetBird gateway) and reaches Caddy as plain HTTP on
  `HTTP_PORT`. Point the edge at `http://<this host>:<HTTP_PORT>`, and have
  it: pass the original `Host`; **forward WebSocket upgrades**; and not
  buffer responses, because streamed completions need that. The proxy trusts
  `X-Forwarded-For` only from `TRUSTED_PROXIES` (default `private_ranges`) —
  widen it to the edge's own range to see real client addresses in logs.

## Identity

People sign in through an OpenID Connect provider — the bundled Authelia or
your own (`OIDC_ISSUER`, `OIDC_INTERNAL_BASE_URL`, `OIDC_CONSOLE_CLIENT_ID`/
`_SECRET`). There is no password door. One provider at a time, named by the
`OIDC_*` variables in `deploy/.env`; the gateway re-reads them at every
start and the console shows the provider read-only. To combine several
sources of users, federate them in your own IdP (Keycloak, Authentik and the
like, deployed separately) and point the stack at it. Who is an administrator, how groups sync,
and linking accounts by email are all environment settings too — see
[Identity](identity.md) for every variable and what the gateway
checks at startup.

Servers never call the public origin: the gateway reaches the IdP at its
internal URL (`OIDC_INTERNAL_BASE_URL`, `http://authelia:9091/authelia` for
the bundled one), with forwarded headers naming the public issuer. There is no
CA bundle to maintain.

**The bundled Authelia's accounts** are managed from the console's Users
page; see [Bundled accounts](bundled-accounts.md). Groups and roles live in
the console.

**Break-glass**, when nobody can administer or the IdP is gone, is one
command; its preconditions, what it changes and what to do if the deployment
itself may be compromised are in [Identity: break-glass](identity.md#break-glass).

## Upgrading

```bash
git pull
docker compose pull
docker compose up -d --wait
```

A release that changes `deploy/caddy/` or `deploy/authelia/` also changes
their service's `cerea.config-rev` label in `deploy/compose.yaml`
(`deploy/tools/pin` keeps that label in step; CI runs `deploy/tools/pin
--check`), so `up -d` recreates the proxy or Authelia exactly when their
mounted files changed — compose otherwise never notices a mounted file
changing. Snapshot the volumes first: down-migrations are not promised.

Editing `deploy/caddy/` or `deploy/authelia/` yourself, without a release?
`docker compose up -d --force-recreate proxy authelia`, or run
`deploy/tools/pin` and commit the result. (A local edit to a generated file is
overwritten by the next `git pull` that regenerates it: put your own Caddy
snippets in `deploy/proxy.d/` instead.)

### Where `deploy/` comes from

`deploy/` is **generated** from the Cerea deploy kit (`kit/` in the Cerea
repository, which is the one hand-written deployment; ADR 0162), by the kit's
`tools/gen-pystino-deploy`. These files each start with "generated from Cerea
kit vX.Y.Z — do not edit", and Pystino's CI fails if they differ from what the
generator writes:

- `compose.yaml`, `.env.example`, `caddy/`, `authelia/`, `tools/pin`;
- the upstream image lines of `release.env` (`POSTGRES_IMAGE`, `VALKEY_IMAGE`,
  `CADDY_IMAGE`, `AUTHELIA_IMAGE`, `MONGO_IMAGE`), as the kit pins them (the
  kit pins Postgres, Valkey and Mongo by digest). A release's `pystino
  release-pin` pins only `CEREA_IMAGE` and `PLAYWRIGHT_IMAGE`.

These are hand-kept in this repository, and the generator never touches them:
`release.env` (its other lines: `PYSTINO_VERSION`, `CEREA_VERSION` and the
rest), `ci/`, `dev/`, `providers.d/`, `proxy.d/` and `.gitignore`.

A Pystino release can ship a new gateway without a new kit: its deployment
files change only when `deploy/` is regenerated at a newer kit tag. Changing a
service, a Caddy route or the Authelia file is a change to the Cerea kit.

### Upgrading from files that were hand-written

The first release with generated `deploy/` files keeps your `.env` and your
volumes (the compose project name stays `pystino`); `git pull`, `docker compose
pull`, `docker compose up -d` is still the upgrade. What you will notice:

- **Every container is recreated once**, Postgres and Valkey included: their
  images are now named by digest too, and other settings in `compose.yaml`
  changed. The gateway is down for a moment. The label that recreates the proxy
  and Authelia when their files change is now `cerea.config-rev` (it was
  `pystino.config-rev`). Authelia keeps
  its accounts and its signing key (its database is sqlite in the
  `authelia-data` volume), but it holds its sessions in memory: recreating it
  signs everyone out of Authelia, so the next sign-in asks for the password
  again. Do the upgrade at a quiet moment.
- **Authelia gains** the kit's additions: rate limits on the token endpoint, a
  self-service password-reset and SMTP template, and TOTP and WebAuthn switched
  off explicitly. They are inert for an `.env` with no SMTP settings: password
  reset by email switches on only when both `SMTP_HOST` and the new
  `AUTHELIA_RESET_PASSWORD_JWT_SECRET` are set. The sign-in page keeps
  Authelia's own look.
- **The proxy answers 404 on `/internal/*`**, and a browser that opens an
  address the gateway does not know gets an HTML "Page not found" page (with
  Pystino's mark and a link to the console) instead of the gateway's JSON. API
  paths (`/v1`, `/api`, `/auth`, `/scim`) never get the HTML page.
- **Access modes are spelled `on`/`off`.** `.env.example` now says
  `ACCESS_CODE_AGENTS='on'` and `ACCESS_API_KEYS='on'`, and the defaults in
  `compose.yaml` follow. The old spellings still work for now: `everyone` is
  read as `on` and `groups` as `off`, each with a deprecation warning in the
  gateway's log; change them when convenient.
- **New optional variables**, none required: `DEFAULT_SNI_DIRECTIVE`,
  `OIDC_SCOPES_JSON`, `GATEWAY_TRANSCRIPT_RETENTION_HOURS` (default 24), the
  `EXTRACTOR_*` settings, `AUTHELIA_RESET_PASSWORD_JWT_SECRET`.
  `OIDC_LOGOUT_URL` and `GATEWAY_REDACTION__ENGINE` have new example values only;
  an `.env` that sets them is unaffected.
- **`MONGO_IMAGE` in `release.env`** is now the kit's default for new installs
  (`mongo:8.0.38`, pinned by digest like the other upstream images), written by
  the generator, with a comment saying that MongoDB 4.4 stays supported. The
  gateway-only deployment runs no MongoDB, so its `compose.yaml` and
  `.env.example` do not read it: the line is the manifest's record of the pair
  Pystino and the kit were tested with.
- **`deploy/pin.py` is gone**: run `deploy/tools/pin` (the kit's tool, same
  `--check` and `--show`) after editing `caddy/` or `authelia/`.

## Adding a component

A Caddy snippet for `deploy/proxy.d/` (git-ignored, so `git pull` never
conflicts with yours) — a mounted **directory**, so adding a file never meets
the stale-inode trap of a single-file mount. Reload with
`docker compose exec proxy caddy reload --config /etc/caddy/Caddyfile`.

A provider catalogue override for `deploy/providers.d/` (YAML, git-ignored
too) — see [Provider catalogue](provider-catalogue.md). The gateway reads it
once at startup, so restart it after a change.

## Backups

`deploy/.env` (every secret: `GATEWAY_SECRET_KEY` decrypts provider keys,
`AUTHELIA_STORAGE_KEY` every user's subject — neither can be regenerated
without losing data), and the volumes `postgres-data`, `authelia-config` and
`authelia-data`.
