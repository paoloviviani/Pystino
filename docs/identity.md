# Identity

For administrators and operators: how a deployment decides who may sign in and who is an administrator. Registering your own provider is on [OIDC provider](oidc-generic-provider.md); groups and capabilities are on [Groups](groups.md).

Users sign in to the console and the chat through OpenID Connect only, with the [bundled Authelia](bundled-accounts.md) or your own provider. The gateway has no password sign-in. Multi-factor authentication is the provider's job: the bundled Authelia is password-only.

## One provider, set in the environment

One provider at a time, named by `OIDC_*` variables in `.env`. To combine several sources of users, federate them in your own identity provider (Keycloak, Authentik and the like).

| Variable | Meaning |
|---|---|
| `OIDC_ISSUER` | the issuer URL exactly as its discovery document states it |
| `OIDC_INTERNAL_BASE_URL` | where the gateway reaches the issuer inside the network (bundled: `http://authelia:9091/authelia`); empty means the issuer |
| `OIDC_KIND` | `authelia` for the bundled one, otherwise `generic` (`entra`, `okta`, `authentik`, `google`) |
| `OIDC_CONSOLE_CLIENT_ID`, `_SECRET` | the console's client |
| `OIDC_CHAT_CLIENT_ID`, `_SECRET` | the chat's client. Only tokens of this client can sign a user in to the chat. The secret is needed here only when the provider's access tokens are opaque ([GitLab](oidc-generic-provider.md#worked-example-gitlab)) |
| `OIDC_MACHINE_CLIENT_ID` | the public client of agent machines, default `opencode-enrollment` |
| `OIDC_AUDIENCE` | audience `/v1` requires on access tokens, default `pystino-api` |
| `OIDC_ACCEPTED_CLIENTS` | clients a token may come from; empty means console, chat and machine |
| `OIDC_GROUPS_CLAIM` | which claim carries groups |
| `OIDC_GROUP_SYNC` | when the claimed groups are applied: `every_login` (default), `first_login` or `never`. No effect with the bundled Authelia, whose groups are managed in the console |
| `OIDC_GROUP_IMPORT` | unknown group names: `manual` (default) or `auto` ([Groups](groups.md#mapping-the-providers-groups)) |
| `OIDC_GROUP_ALLOWLIST` | consider only these claimed names (comma-separated); empty means all. A listed name still needs a mapping |
| `OIDC_DEFAULT_GROUP` | the group everyone joins once, `users`; empty turns it off |
| `OIDC_JOIN_MODE` | `open`, `approval`, `invite` or `group` ([Who may join](#who-may-join)) |
| `OIDC_REQUIRED_GROUPS`, `OIDC_GROUP_FALLBACK` | for `group` mode: the names of the groups here that give access, comma-separated; what others get, `refuse` (default) or `approval` |
| `OIDC_ADMIN_EMAIL` | comma-separated addresses whose users are [administrators](#administrators) |
| `OIDC_ADMIN_CLAIM`, `OIDC_ADMIN_CLAIM_VALUE` | or: a claim, and the comma-separated values that make a user an administrator |
| `OIDC_LINK_BY_EMAIL` | attach a first sign-in to an existing account by email; off by default |
| `OIDC_SCOPES_JSON` | scopes the console requests ([providers without `groups`](oidc-generic-provider.md#providers-that-reject-the-groups-scope)) |
| `OIDC_LOGOUT_URL` | where signing out sends the browser, `{redirect}` being where to land. It replaces the provider's own end-session endpoint, and `.env.example` sets the bundled Authelia's: **empty it when you use another provider** |
| `PYSTINO_BOOTSTRAP_ADMIN_EMAIL` | first administrator, bundled Authelia only, once per deployment |
| `ACCESS_CONSOLE`, `ACCESS_API_KEYS`, `ACCESS_CODE_AGENTS`, `ACCESS_LOCAL_CONNECTORS`, `ACCESS_BYOK` | defaults for new groups, `on` or `off` ([capabilities](groups.md#capabilities)) |
| `ACCESS_BYOK_PRIVATE_NETWORKS` | let users' own providers be on private networks, default `false` ([network guard](byok-admin.md#the-network-guard)) |

Set these names in `.env`: the compose file passes them to the gateway, whose own settings are called `GATEWAY_OIDC__…` and `GATEWAY_ACCESS__…`. Log messages use the gateway's names. Restart with `docker compose up -d` after a change.

## What the gateway checks at startup

In production mode the gateway **refuses to start** if:

- an external provider has neither `OIDC_ADMIN_EMAIL` nor the claim pair;
- only half the claim pair is set;
- an audience is set but the accepted-clients list is empty;
- `OIDC_JOIN_MODE=group` has no `OIDC_REQUIRED_GROUPS` (it would refuse everyone but administrators);
- a removed variable is set (`GATEWAY_OIDC__LINK_LOCAL_BY_EMAIL`, `GATEWAY_LOCAL_AUTH__*`, `GATEWAY_IDP__ENABLED`, `GATEWAY_OIDC__ADMIN_GROUPS`); the message names the replacement.

It warns, without stopping, when `OIDC_LINK_BY_EMAIL` is on; when the bootstrap email is set for a non-Authelia provider (ignored); when an audience is set without the chat client id (every chat sign-in is refused; harmless if you run no chat); and when the machine client id matches no accepted client, so code-agent limits would not reach machines.

## The provider row follows the environment

At every start the gateway rewrites the provider it shows under **Settings** from `.env`. If the issuer changed, the old provider is renamed `previous-<date>-<id>` and disabled, never deleted. Users are identified by the issuer and their id there (the *subject*), so switching back restores everyone's account. **A new issuer creates new, empty accounts**; see [link by email](#link-by-email).

### Removing a previous provider nobody used

On **Settings**, **Remove** clears a disabled provider nobody ever used (and its directory history). It is refused while the provider is enabled, has users or linked identities, or has bound directory logins.

## Who may join

Set it under **Settings → Sign-in**, or with `OIDC_JOIN_MODE`. A choice made in the console wins, and takes effect within ten seconds. Before saving **Group**, the console says how many users would lose access.

| Mode | A new user who signs in… | Existing users |
|---|---|---|
| `open` | gets an active account | unaffected |
| `approval` | gets a disabled account under *Awaiting approval* on **Users** | unaffected |
| `invite` | is refused unless invited or created by the directory | unaffected |
| `group` | gets an active account if one of their claimed groups [maps](groups.md#mapping-the-providers-groups) to a required group; otherwise they are refused, or wait for approval | must be in a required group at every sign-in and every `/v1` call |

In every mode:

- **Invited users always get in** (**Users → Invite**). The first sign-in claims the invitation by *verified* email and keeps the pre-assigned groups. Invitations expire after 14 days.
- **Administrators are never refused**, so a wrong mode cannot lock you out.
- A group name from a token reaches a local group **only through a [mapping](groups.md#mapping-the-providers-groups)**.
- The gate never disables an account: a user who loses the group is refused, and one who regains it is let in again. On `/v1`, API keys included, the refusal is 403 `outside_access_groups`. A user's agent machines disconnect and come back by themselves.

The invite link points at this gateway (`/chat` if deployed, else `/console`). If the chat runs on another host, tell invitees its address.

## Administrators

Checked at every sign-in:

- **`OIDC_ADMIN_EMAIL`**: the provider must assert `email_verified` as the boolean `true` (not the string), and the address must be ASCII.
- **`OIDC_ADMIN_CLAIM` + `_VALUE`**: the claim carries one of the values, as spelled or after group mappings.

Rules only revoke what they granted. Administrators made by hand, by `pystino admin grant`, the bootstrap or break-glass are never revoked by a rule. Removing an address from `OIDC_ADMIN_EMAIL` takes admin away at that user's next sign-in, and at the next restart. A claim grant lapses at the next sign-in. Rules never make an administrator of someone who has not signed in.

You can also tick **Administrator** in a user's edit panel on **Users**. With the bundled Authelia, the first administrator is the user who signs in with the address in `PYSTINO_BOOTSTRAP_ADMIN_EMAIL`; that works once per deployment.

### The last-admin guard

The last active administrator can never be revoked, disabled or deleted, by any path. An invited user who never signed in does not count.

## Link by email

With `OIDC_LINK_BY_EMAIL=true`, a first sign-in from an unknown identity joins the one existing account with that address, if the provider says `email_verified: true`, the account's address was verified or set by an administrator, and the account is active, **not an administrator**, has signed in before and has no identity at this issuer. Turn it off when the migration to the new provider is done. Administrators switching providers use [merge](accounts-recovery.md#merging-and-deleting-accounts) or [break-glass](accounts-recovery.md#break-glass).

## Bearer tokens

Programs and the chat can call `/v1` with a user's OIDC access token instead of an API key. The gateway checks its signature, issuer, expiry and audience (`OIDC_AUDIENCE`), and that the client it was issued to (`azp`, or `client_id`) is one of the accepted clients. A token that names another client is refused.

!!! warning "Tokens that name no client"

    If a provider's tokens carry neither `azp` nor `client_id`, only the audience can be checked. The gateway then logs a warning. Make sure the provider puts your audience only in tokens meant for this gateway.
