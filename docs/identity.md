# Identity

How a deployment decides who may sign in and who is an administrator. Registering your own provider is on [OIDC provider](oidc-generic-provider.md); groups and capabilities are on [Groups](groups.md).

Users sign in to the console and the chat through OpenID Connect only, with the [bundled Authelia](bundled-accounts.md) or your own provider. The gateway has no password sign-in. Multi-factor authentication is the provider's job: the bundled Authelia is password-only.

## One provider, set in the environment

One provider at a time, named by `OIDC_*` variables in `.env`. To combine several sources of users, federate them in your own identity provider (Keycloak, Authentik and the like).

| Variable | Meaning |
|---|---|
| `OIDC_ISSUER` | the issuer URL exactly as its discovery document states it |
| `OIDC_INTERNAL_BASE_URL` | where the gateway reaches the issuer inside the network (bundled: `http://authelia:9091/authelia`); empty means the issuer |
| `OIDC_KIND` | `authelia` for the bundled one, otherwise `generic` (`entra`, `okta`, `authentik`, `google`) |
| `OIDC_CONSOLE_CLIENT_ID`, `_SECRET` | the console's client |
| `OIDC_CHAT_CLIENT_ID`, `_SECRET` | the chat's client; the id names who may announce chat sign-ins |
| `OIDC_MACHINE_CLIENT_ID` | the public client of agent machines, default `opencode-enrollment` |
| `OIDC_AUDIENCE` | audience `/v1` requires on access tokens, default `pystino-api` |
| `OIDC_ACCEPTED_CLIENTS` | clients a token may come from; empty means console, chat and machine |
| `OIDC_GROUPS_CLAIM` | which claim carries groups |
| `OIDC_GROUP_SYNC` | apply groups `every_login`, `first_login` or `never` |
| `OIDC_GROUP_IMPORT` | unknown group names: `manual` (default) or `auto` ([Groups](groups.md#mapping-the-providers-groups)) |
| `OIDC_GROUP_ALLOWLIST` | only consider these names |
| `OIDC_DEFAULT_GROUP` | the group everyone joins once, `users`; empty turns it off |
| `OIDC_JOIN_MODE` | `open`, `approval`, `invite` or `group` ([Who may join](#who-may-join)) |
| `OIDC_REQUIRED_GROUPS`, `OIDC_GROUP_FALLBACK` | for `group` mode: required groups; `refuse` or `approval` for others |
| `OIDC_ADMIN_EMAIL` | addresses that become administrators |
| `OIDC_ADMIN_CLAIM`, `OIDC_ADMIN_CLAIM_VALUE` | a claim and the values that do |
| `OIDC_LINK_BY_EMAIL` | attach a first sign-in to an existing account by email; off by default |
| `OIDC_SCOPES_JSON` | scopes the console requests ([providers without `groups`](oidc-generic-provider.md#providers-that-reject-the-groups-scope)) |
| `OIDC_LOGOUT_URL` | where to send the browser when the provider has no end-session endpoint |
| `PYSTINO_BOOTSTRAP_ADMIN_EMAIL` | first administrator, bundled Authelia only, once per deployment |
| `ACCESS_CONSOLE`, `ACCESS_API_KEYS`, `ACCESS_CODE_AGENTS`, `ACCESS_LOCAL_CONNECTORS`, `ACCESS_BYOK` | defaults for new groups ([capabilities](groups.md#capabilities)) |

Gateway settings use the `GATEWAY_OIDC__` and `GATEWAY_ACCESS__` prefixes; the compose files map these variables to them.

## What the gateway checks at startup

In production mode the gateway **refuses to start** if:

- an external provider has neither `OIDC_ADMIN_EMAIL` nor the claim pair;
- only half the claim pair is set;
- an audience is set but the accepted-clients list is empty;
- `OIDC_JOIN_MODE=group` has no `OIDC_REQUIRED_GROUPS` (it would refuse everyone but administrators);
- a removed variable is set (`GATEWAY_OIDC__LINK_LOCAL_BY_EMAIL`, `GATEWAY_LOCAL_AUTH__*`, `GATEWAY_IDP__ENABLED`, `GATEWAY_OIDC__ADMIN_GROUPS`); the message names the replacement.

It warns, without stopping, when `OIDC_LINK_BY_EMAIL` is on; when the bootstrap email is set for a non-Authelia provider (ignored); when an audience is set without the chat client id (every chat sign-in is refused); and when the machine client id matches no accepted client, so code-agent limits would not reach machines.

## The provider row follows the environment

At every start the gateway rewrites the provider from `.env`. If the issuer changed, the old provider is renamed `previous-<date>-<id>` and disabled, never deleted. Users are identified by issuer and subject, so switching back restores everyone's identity. **A new issuer creates new, empty accounts**; see [link by email](#link-by-email).

### Removing a previous provider nobody used

On **Settings**, **Remove** clears a disabled provider nobody ever used (and its directory history). It is refused while the provider is enabled, has users or linked identities, or has bound directory logins.

## Who may join

Set on **Settings**, **Sign-in**, or with `OIDC_JOIN_MODE`; a choice made in the console wins.

| Mode | A new user who signs in… | Existing users |
|---|---|---|
| `open` | gets an active account | unaffected |
| `approval` | gets a disabled account under *Awaiting approval* on **Users** | unaffected |
| `invite` | is refused unless invited or created by the directory | unaffected |
| `group` | is admitted only if a claimed group maps to a required group; else refused or held | must still hold one, on every sign-in and `/v1` call |

In every mode:

- **Invited users always get in** (**Users → Invite**). The first sign-in claims the invitation by *verified* email and keeps the pre-assigned groups. Invitations expire after 14 days.
- **Administrators are never refused**, so a wrong mode cannot lock you out.
- A group name from a token reaches a local group **only through a [mapping](groups.md#mapping-the-providers-groups)**.
- The gate never disables an account: losing the group refuses access, regaining it restores it. On `/v1` that is 403 `outside_access_groups`; the chat closes a machine link without revoking the device.

The invite link points at this gateway (`/chat` if deployed, else `/console`). If the chat runs on another host, tell invitees its address.

## Administrators

Checked at every sign-in:

- **`OIDC_ADMIN_EMAIL`**: the provider must assert `email_verified` as the boolean `true` (not the string), and the address must be ASCII.
- **`OIDC_ADMIN_CLAIM` + `_VALUE`**: the claim carries one of the values, as spelled or after group mappings.

Rules only revoke what they granted. Administrators made by hand, by `pystino admin grant`, the bootstrap or break-glass are never revoked by a rule. Removing an address from `OIDC_ADMIN_EMAIL` takes admin away at that user's next sign-in, and at the next restart. A claim grant lapses at the next sign-in. Rules never make an administrator of someone who has not signed in.

### The last-admin guard

The last active administrator can never be revoked or deleted, by any path. An invited user who never signed in does not count.

## Link by email

With `OIDC_LINK_BY_EMAIL=true`, a first sign-in from an unknown identity joins the one existing account with that address, if the provider says `email_verified: true`, the account's address was verified or set by an administrator, and the account is active, **not an administrator**, has signed in before and has no identity at this issuer. Turn it off when the migration to the new provider is done. Administrators switching providers use [merge](accounts-recovery.md#merging-and-deleting-accounts) or [break-glass](accounts-recovery.md#break-glass).

## Bearer tokens

`/v1` accepts an access token whose signature, issuer, audience and expiry check out and whose `azp` or `client_id` is an accepted client. Any other token is refused.
