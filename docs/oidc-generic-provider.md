# OIDC provider

Register an external OpenID Connect provider: the clients to create, the claims to send and what goes wrong between it and the gateway. The variables are on [Identity](identity.md#one-provider-set-in-the-environment).

## Registering the clients on your provider

| Client | Redirect URI | Scopes |
|---|---|---|
| console (confidential) | `<origin>/auth/callback/default` | `openid profile email groups` |
| chat (confidential) | `<origin>/chat/login/callback` | `openid profile email groups` |
| machine (public, device flow and refresh token, no secret) | loopback `http://localhost/callback` | `openid profile email groups offline_access` |

- Redirect URIs match exactly; **never use a wildcard**.
- Copy the issuer from `<provider>/.well-known/openid-configuration`; it must match byte for byte. Restart the gateway after changing it.
- **For `/v1`**, the access token must be an RS256 JWT with `OIDC_AUDIENCE` in `aud`, an accepted client in `azp` and the groups claim itself (no userinfo call). GitLab's opaque tokens are handled [separately](#worked-example-gitlab).

## Groups claim by provider

The console merges userinfo into the ID token, but `/v1` sees only the access token.

| Provider | Claim | Where |
|---|---|---|
| Bundled Authelia | `groups` | ID token, access token, userinfo |
| GitLab | `groups_direct` (direct) or `groups` (inherited) | `groups_direct` in ID token; `groups` in userinfo only |
| Microsoft Entra ID | `groups` (object ids unless transformed) | either |
| Keycloak | `realm_access.roles` or a groups mapper | ID token |
| Auth0 and others | namespaced, such as `https://example\.org/groups` | either |

Dotted paths walk nested objects; escape a literal dot. A string is one group.

## `email_verified` by provider, and what it means for invitations

Invitations are claimed by **verified** email. `pystino idp check` shows what yours sends.

| Provider | Sends it | Note |
|---|---|---|
| Bundled Authelia | yes | |
| Google | yes | with `email` scope |
| GitLab | conditionally | needs a public email on the profile |
| Keycloak | yes | through the `email` client scope |
| Okta | yes | `email` scope |
| Authentik | value varies | since 2025.10 `false` until verified |
| Microsoft Entra ID | **no** | invitations cannot be claimed; use SCIM or `approval` |

!!! warning "Authentik before 2025.10 with self-registration"

    It reports **every** address as verified, so anyone who registers with an invited address can claim the invitation. Use SCIM or `approval`, or turn self-registration off.

## Turning on provisioning per provider

Create the token in [User sync](#user-sync). SCIM base URL: `https://<gateway>/scim/v2/<provider name>`.

- **Entra ID:** an enterprise application from the *SCIM* template with that URL and token. Map `externalId` to `objectId`, `mail`, `displayName`, `active` to `accountEnabled`, and set the gateway provider's `subject_claim` to `oid` (console, or `PUT /api/admin/identity-providers/{id}`).
- **Okta:** a SCIM 2.0 app with *HTTP Header* authentication. Leave `externalId` as is.
- **Authentik:** its outbound SCIM provider type with that URL and token; no `subject_claim` change.

## Providers that reject the `groups` scope

Some publish a claim but no scope, and answer `invalid_scope` (Infomaniak, for one). Remove `groups` from the gateway's scopes and the chat's: with the deploy kit, `./configure --idp external` asks only for listed scopes (`--check` warns; `--oidc-scopes 'openid profile email'` sets them). In `deploy/`, edit `GATEWAY_OIDC__SCOPES` in `compose.yaml`.

Without a groups claim, users have no memberships from the provider; an admin rule by email still works. galopin asks for `offline_access` only if the provider lists it, and stops if no refresh token comes back.

## Access tokens without an audience (for example Keycloak)

Keycloak's access tokens carry no `aud` unless a mapper adds it. Add an *Audience* mapper for `OIDC_AUDIENCE` to the console, chat and machine clients. Without it **every chat sign-in fails** and the only trace is a warning in the gateway log:

```
access token rejected: access token audience ['account'] does not include 'pystino-api'; the client needs an audience mapper naming this gateway
```

## Signing out

Sign-out ends both sessions and the provider's, through its `end_session_endpoint`. Without one, set `OIDC_LOGOUT_URL` (bundled Authelia: `<origin>/authelia/logout?rd={redirect}`, set for you).

## User sync

Optional, external providers only: **User sync…** on the provider's card under **Settings** creates users with their groups before first sign-in and disables those removed. It never deletes anyone, changes only what it granted and never disables half the deployment on an empty list.

| Adapter | How users arrive |
|---|---|
| Off (default) | at first sign-in |
| SCIM 2.0 | the provider pushes to `/scim/v2/<provider>` |
| Authelia users file | not needed: use **Users** |

A first sync is a **dry run** until an administrator confirms it.

## Worked example: GitLab

1. On GitLab add a confidential application with the console's redirect URI and scopes `openid profile email` (`openid` carries groups). Add another for the chat. For agent machines add a **non-confidential** application with the same scopes and the device grant; its application id is the machine client id.
2. In `.env`, leave `authelia` out of `COMPOSE_PROFILES`:

    ```bash
    OIDC_ISSUER='https://gitlab.com'
    OIDC_INTERNAL_BASE_URL=''
    OIDC_KIND='generic'
    OIDC_CONSOLE_CLIENT_ID='<id>'
    OIDC_CONSOLE_CLIENT_SECRET='<secret>'
    OIDC_GROUPS_CLAIM='groups_direct'
    OIDC_ADMIN_EMAIL='you@example.org'
    OIDC_CHAT_CLIENT_ID='<chat id>'          # with a chat
    OIDC_CHAT_CLIENT_SECRET='<chat secret>'
    OIDC_MACHINE_CLIENT_ID='<machine id>'    # with agent machines
    ```

    The machine id replaces `opencode-enrollment`: pair with `galopin enroll --client-id`, or GitLab answers *unknown client*.
3. `docker compose up -d --wait`, sign in, then run `pystino idp check --device` to see what GitLab sent.

What to know:

- **Set `OIDC_CHAT_CLIENT_SECRET` on the gateway too.** GitLab's access tokens are opaque, so the gateway asks GitLab about each, with the chat's own credentials for chat tokens. Without it every chat sign-in is refused.
- Machine tokens are checked at `/oauth/token/info`.
- A token revoked at GitLab keeps working for up to 60 seconds.
- Group names are full paths (`acme/staff`). **Map full paths**: a user can create a top-level `staff` of their own.
- Every group of a user arrives; with `manual` import none is created. Map the few you need on **Groups**. To clean up groups created earlier, delete them.
- No end-session endpoint: sign-out does not end GitLab's session.
- Users with no public email sign in but show by subject.
- galopin 0.10.13 or later finds GitLab's device endpoint.
- Why a chat sign-in failed: `docker compose logs gateway`, lines starting `announce: token rejected:`.
