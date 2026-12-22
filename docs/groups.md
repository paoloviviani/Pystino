# Groups and capabilities

For administrators. Groups decide which models a user may use, who pays and what a user may do. Manage them on **Groups**; grant a group its models on **Models**. How a request chooses a group is on [Billing groups](billing-groups.md).

A group's members come from the console (added by hand), the *groups claim* (the list of groups the identity provider puts in a user's token), or [user sync](oidc-generic-provider.md#user-sync). The provider only changes the memberships it created.

`OIDC_GROUP_SYNC` says when the claim is applied: at `every_login`, at `first_login` only, or `never`. Which claim and which token carry it depends on the [provider](oidc-generic-provider.md#groups-claim-by-provider). A string claim is one group.

## Mapping the provider's groups

A directory reports every group a user is in; most mean nothing here. A claimed name grants nothing until it is mapped. With `OIDC_GROUP_IMPORT=manual` (default), unknown names are listed on **Groups** under *Groups from your identity provider*, with how many users carry each and when it was last seen.

- **Map…** asks what the name means here: a new group of the same name, a new group with another name, or an existing group. Users already carrying it get the group at once under `every_login`, otherwise at their next sign-in.
- **Unmap** takes effect at each user's next sign-in. **Ignore** hides a name (*Show dismissed* brings it back).

With `auto`, each new name creates a group of that name and maps it; names that gate who may join are never mapped automatically.

**A mapping trusts a name.** If you delete the group at the provider and someone creates one with the same name, it is trusted again: remove the mapping when the provider's group goes.

A local group with the same name as a claimed one is not granted until mapped. Upgrades keep the memberships claims already gave; The older `GATEWAY_OIDC__AUTO_CREATE_GROUPS` is still read (`true` is `auto`, `false` is `manual`); if both are set and disagree, the gateway refuses to start.

## The default group

Every user joins `OIDC_DEFAULT_GROUP` (`users`) once, at first sign-in, so a new user has a group to bill and can use public models. It grants no model. An administrator's removal of a user sticks. It never counts as a billing choice: a user in `users` and one other group bills the other.

## Capabilities

Each capability is a switch on a group. A user has it if any of their active groups has it (administrators have all). A user in no group has none.

| Capability | Gates | New groups |
|---|---|---|
| `console` | signing in to the console | on (`ACCESS_CONSOLE`) |
| `api_keys` | creating and using API keys | on (`ACCESS_API_KEYS`) |
| `code_agents` | agent machines and the chat's agent sessions | on (`ACCESS_CODE_AGENTS`) |
| `local_connectors` | a machine that serves local connectors to the chat, with no model access | on (`ACCESS_LOCAL_CONNECTORS`) |
| `byok` | [own providers and keys](byok.md); needs `console` | **off** (`ACCESS_BYOK`) |

`code_agents` and `local_connectors` exist only where a chat is deployed. **Settings → Capabilities** sets the default for new groups and can **Turn on for all** or **Turn off for all**, after a preview of who gains or loses it. A change applies at the next request.

**Losing a capability refuses, never deletes.** An agent machine of a user without `code_agents` gets 403 `agents_not_allowed` on `/v1` (except `/v1/me` with `local_connectors`); a key gets 403 `api_keys_not_allowed`. Regaining the capability restores them. Switching `code_agents` or `local_connectors` off is refused (400) while `OIDC_MACHINE_CLIENT_ID` is not among the [accepted clients](identity.md#bearer-tokens), because the limit would silently not apply to machines.

### Chat-only people

To give users the chat and nothing else, turn `code_agents`, `api_keys`, `local_connectors`, `byok` and `console` off in every group they are in, `users` included. **Users** badges a user with neither `code_agents` nor `api_keys` as **Chat only**.

### Console access

Without `console`, a signed-in user who opens the console is redirected to the chat's usage page (`GATEWAY_CHAT__URL` plus `/settings/usage`); with no chat address, a page says the account is managed through the chat. The deploy kit sets that address. Their `/v1` access and the chat keep working. `/api/me/*` answers 403 `console_not_allowed`. Administrators always have it.

## Billing and quotas

The group a request is billed to decides which models it can use and which [group quotas](quotas.md#group-rules-the-total-or-each-member) apply.
