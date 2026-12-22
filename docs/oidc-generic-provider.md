# OIDC provider

For operators: how to sign users in with your own OpenID Connect provider (Keycloak, Entra ID, GitLab and others) instead of the bundled Authelia. The variables are explained on [Identity](identity.md#one-provider-set-in-the-environment).

In short:

1. [Register the clients](#registering-the-clients-on-your-provider) on your provider.
2. In `.env`, take `authelia` out of `COMPOSE_PROFILES` and set:

    ```bash
    OIDC_KIND='generic'                  # or entra, okta, authentik, google
    OIDC_ISSUER='https://idp.example.org/realms/acme'
    OIDC_INTERNAL_BASE_URL=''
    OIDC_LOGOUT_URL=''                   # .env.example has the bundled Authelia's
    OIDC_CONSOLE_CLIENT_ID='…'
    OIDC_CONSOLE_CLIENT_SECRET='…'
    OIDC_ADMIN_EMAIL='you@example.org'   # or a claim; without a rule the gateway does not start
    ```

3. Check the [groups claim](#groups-claim-by-provider), the [`groups` scope](#providers-that-reject-the-groups-scope) and, if programs or a chat call `/v1` with users' tokens, the [audience](#access-tokens-without-an-audience-for-example-keycloak).
4. Run `docker compose up -d --wait`, then `docker compose exec gateway pystino idp check`. It tests discovery; with `--device` it also signs you in, through the machine client, and shows what the provider sent and whether the admin rule matches.
5. Sign in to the console.

Everyone who already had an account at the previous provider gets a new, empty one: see [link by email](identity.md#link-by-email) before switching a deployment that is in use.

## Registering the clients on your provider

| Client | Redirect URI | Scopes |
|---|---|---|
| console (confidential) | `<origin>/auth/callback/default` | `openid profile email groups` |
| chat (confidential; only with a chat) | `<origin>/chat/login/callback` | `openid profile email groups` |
| machine (public, device flow and refresh token, no secret; only for agent machines) | loopback `http://localhost/callback` | `openid profile email groups offline_access` |

- Redirect URIs match exactly; **never use a wildcard**.
- Copy the issuer from `<provider>/.well-known/openid-configuration`; it must match byte for byte. Restart the gateway after changing it.
- **For `/v1`**, which the chat and coding agents call with the user's access token, that token must be an RS256 JWT with `OIDC_AUDIENCE` in `aud`, an accepted client in `azp`, and the groups claim in the token itself: the gateway makes no userinfo call there. GitLab's opaque tokens are handled [separately](#worked-example-gitlab).

## Groups claim by provider

`OIDC_GROUPS_CLAIM` names the claim that lists a user's groups. *Where* it appears matters: a sign-in reads the ID token and the userinfo endpoint, but `/v1` sees only the access token.

| Provider | Claim | Where |
|---|---|---|
| Bundled Authelia | `groups` | ID token, access token, userinfo |
| GitLab | `groups_direct` (direct) or `groups` (inherited) | `groups_direct` in ID token; `groups` in userinfo only |
| Microsoft Entra ID | `groups` (object ids unless transformed) | either |
| Keycloak | `realm_access.roles` or a groups mapper | ID token |
| Auth0 and others | namespaced, such as `https://example\.org/groups` | either |

Dotted paths walk nested objects; escape a literal dot. A string is one group.

## `email_verified` by provider, and what it means for invitations

Invitations are claimed by **verified** email: if the provider does not send `email_verified: true`, an invited user is refused in `invite` mode and the invitation stays open. An admin rule by email needs it too. `pystino idp check --device` shows what yours sends.

| Provider | Sends it | Note |
|---|---|---|
| Bundled Authelia | yes | |
| Google | yes | with `email` scope |
| GitLab | conditionally | needs a public email on the profile |
| Keycloak | yes | through the `email` client scope |
| Okta | yes | `email` scope |
| Authentik | value varies | since 2025.10 `false` until verified |
| Microsoft Entra ID | **no** | invitations cannot be claimed and `OIDC_ADMIN_EMAIL` never matches: use `approval` and a claim rule for administrators |

!!! warning "Authentik before 2025.10 with self-registration"

    It reports **every** address as verified, so anyone who registers with an invited address can claim the invitation. Use SCIM or `approval`, or turn self-registration off.

## Turning on provisioning per provider

SCIM lets the provider push its users and groups here before they sign in. In [User sync](#user-sync), choose SCIM 2.0 and **Generate token**; then give the provider the base URL `https://<gateway>/scim/v2/default` (`default` is the name of the provider in use) and the token.

**`externalId` must be the value the provider sends as `sub` when that user signs in.** The gateway recognises a pushed user only by it; with another value the user gets a second account at sign-in.

- **Entra ID:** not usable for creating users in advance. Entra's `sub` is different for every application and cannot be mapped to `externalId`, so pushed accounts are never matched to a sign-in. Let users appear at their first sign-in, with the `approval` or `group` [join mode](identity.md#who-may-join).
- **Okta:** a SCIM 2.0 app with *HTTP Header* authentication. `externalId` is Okta's user id. Check with `idp check --device` that `sub` is the same id: a custom authorization server may send something else.
- **Authentik:** its own SCIM provider type, with that URL and token. Its default `externalId` is the same id as its default `sub`.

## Providers that reject the `groups` scope

Some publish a claim but no scope, and answer `invalid_scope` (Infomaniak, for one). Remove `groups` from the gateway's scopes and the chat's: with the deploy kit, `./configure --idp external` asks only for listed scopes (`--check` warns; `--oidc-scopes 'openid profile email'` sets them). In a Pystino-only deployment, set `OIDC_SCOPES_JSON='["openid","profile","email"]'` in `.env`.

Without a groups claim, users have no memberships from the provider; an admin rule by email still works. galopin asks for `offline_access` only if the provider lists it, and stops if no refresh token comes back.

## Access tokens without an audience (for example Keycloak)

The *audience* (`aud`) says which service a token is for, and `/v1` accepts only tokens for `OIDC_AUDIENCE` (`pystino-api`). Keycloak puts no such value in access tokens unless a mapper adds it. On each client whose tokens reach `/v1` (console, chat, machine), open its dedicated client scope, add a mapper *By configuration* of type **Audience**, type `pystino-api` under *Included Custom Audience* and turn on *Add to access token*. Without it **every chat sign-in fails** and the only trace is a warning in the gateway log:

```
access token rejected: access token audience ['account'] does not include 'pystino-api'; the client needs an audience mapper naming this gateway
```

## Signing out

Signing out of the console or the chat ends the session in both, and the provider's own through its `end_session_endpoint`. If the provider has none, set `OIDC_LOGOUT_URL` to its logout address, with `{redirect}` where the return address goes. If there is no such address, leave it empty: only the sessions here end, and signing in again may not ask for a password. A value set there is used even when the provider has an endpoint, so remove the bundled Authelia's.

## User sync

Optional, external providers only: **User sync…** on the provider's card under **Settings** creates users with their groups before first sign-in and disables those removed. It never deletes anyone and changes only what it granted.

| Adapter | How users arrive |
|---|---|
| Off (default) | at first sign-in |
| SCIM 2.0 | the provider pushes to `/scim/v2/<provider>` |
| Authelia users file | not needed: use **Users** |

SCIM changes apply as they arrive, with no confirmation: a user the provider removes or deactivates is disabled here at once. (An adapter that reads a list, the Authelia file, starts with a **dry run** and stops for confirmation when a run would disable more than 5 users or 10% of them, whichever is more.)

Plain OpenID Connect has no way to list users, so with a provider that cannot push SCIM, users only appear when they sign in.

## Worked example: GitLab

1. On GitLab add a confidential application with the console's redirect URI and scopes `openid profile email` (`openid` carries groups). Copy the secret: GitLab shows it once. Add another for the chat, if you run one. For agent machines add a **non-confidential** application with the same scopes, the device authorization grant enabled and the redirect URI `http://127.0.0.1/callback`; its application id is the machine client id.
2. In `.env`, leave `authelia` out of `COMPOSE_PROFILES`:

    ```bash
    OIDC_ISSUER='https://gitlab.com'         # or your own instance
    OIDC_INTERNAL_BASE_URL=''
    OIDC_KIND='generic'
    OIDC_CONSOLE_CLIENT_ID='<id>'
    OIDC_CONSOLE_CLIENT_SECRET='<secret>'
    OIDC_SCOPES_JSON='["openid","profile","email"]'   # GitLab has no groups scope
    OIDC_LOGOUT_URL=''
    OIDC_GROUPS_CLAIM='groups_direct'
    OIDC_ADMIN_EMAIL='you@example.org'
    OIDC_CHAT_CLIENT_ID='<chat id>'          # with a chat
    OIDC_CHAT_CLIENT_SECRET='<chat secret>'
    OIDC_MACHINE_CLIENT_ID='<machine id>'    # with agent machines
    ```

    The machine id replaces `opencode-enrollment`: pair with `galopin enroll --client-id`, or GitLab answers *unknown client*.
3. Run `docker compose up -d --wait` and sign in. To see what GitLab sends, run `docker compose exec gateway pystino idp check --device` (needs the machine application).

What to know:

- **Set `OIDC_CHAT_CLIENT_SECRET` on the gateway too.** GitLab's access tokens are opaque, so the gateway asks GitLab about each, with the chat's own credentials for chat tokens. Without it every chat sign-in is refused.
- A token revoked at GitLab keeps working for up to 60 seconds.
- Group names are full paths (`acme/staff`). **Map full paths**: a user can create a top-level `staff` of their own.
- Every group of a user arrives; with `manual` import none is created. Map the few you need on **Groups**. To clean up groups created earlier, delete them.
- No end-session endpoint: sign-out does not end GitLab's session.
- `OIDC_ADMIN_EMAIL` and invitations need the user's address to be **public on their GitLab profile**. Set it before the first sign-in, or nobody becomes an administrator. Users without one can sign in, and appear by their GitLab id.
- galopin 0.10.13 or later finds GitLab's device endpoint.
- Why a chat sign-in failed: `docker compose logs gateway`, lines starting `announce: token rejected:`.
