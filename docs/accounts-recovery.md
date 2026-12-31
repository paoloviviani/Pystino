# Accounts and recovery

For administrators and operators: merging and deleting accounts, the identity audit trail, and getting back in when nobody can administer.

## Merging and deleting accounts

**Merge into…** (a user's edit panel) moves one account's identities, memberships, model access, keys, spend history and rules onto another. You confirm by typing the source's address. Where API keys [can be shown again](deployment.md#showing-api-keys-again), a merge deletes the stored copies of both users' keys (the keys keep working). **A merge cannot be undone**, except by restoring a backup, so take one first. Before you confirm, the preview names any identity that is dropped because both accounts have one at the same provider, and says whether the result is an administrator: it is if either account was. The target must be active, both users must have signed in at least once, and you cannot merge your own account into another.

**Delete** erases the user everywhere, the chat included: conversations, files, projects, assistants, knowledge bases, memories, skills, connectors, settings, sessions and machine links. The preview lists what goes and what is shared with others. If others use what the user shared, you must confirm that it disappears for them too. Spend history stays, anonymised. If the chat cannot be reached, the erasure is retried (30 seconds up to an hour) until confirmed; `pystino erasure list` and `retry <id>` show and force it.

Without a chat (`GATEWAY_CHAT__ENABLED` not `true`, and `GATEWAY_CHAT__ERASURE_URL`, `GATEWAY_CHAT__URL` and `OIDC_CHAT_CLIENT_ID` all empty, as in this repository's `deploy/`), Delete removes the gateway's data and queues nothing. With a chat that the gateway cannot call (any of those set, but the erasure URL or its token missing), a user who has signed in cannot be deleted: *this deployment's chat is not reachable from the gateway*. **Disable** them until it is configured. An invitation nobody claimed can always be deleted.

Reply text is removed from usage records after `GATEWAY_TRANSCRIPT_RETENTION_HOURS` (default 24, `0` keeps it) and immediately on delete.

## The audit trail

Every identity action (users, administrators, passwords, links, merges, break-glass, provider changes, bootstrap, showing an API key again) is recorded with actor, target and reason, and cannot be changed or deleted. It is kept forever. Read it per user under **Activity** on **Users**, or with `GET /api/admin/identity-events?user_id=…&action=…&before=…`.

## Break-glass

For when nobody can administer, or the identity provider is gone. It needs shell access to the host, and the gateway must use the **bundled Authelia**, because it creates a bundled login. If you run an external provider that is unreachable, switch `.env` to the bundled one first.

With the deploy kit one command does both:

```sh
./configure --break-glass --admin-email ops@example.org --reason "IdP outage"
```

It rewrites `.env` to the bundled Authelia (your external settings are only in the `.env.bak-<timestamp>` it makes), runs the recovery, starts the stack and prints the sign-in address, login and a one-time password, once. **Users with agent machines must pair them again**, because their tokens name the old issuer.

In a Pystino-only deployment, do the same steps by hand:

1. Copy `deploy/.env` aside: it is the only record of your external settings.
2. In `deploy/.env`, add `authelia` to `COMPOSE_PROFILES`, set `OIDC_KIND`, `OIDC_ISSUER`, `OIDC_INTERNAL_BASE_URL`, `OIDC_LOGOUT_URL` and the console client as `.env.example` shows for the bundled Authelia, and fill in every `AUTHELIA_…` value.
3. From `deploy/`, run:

    ```bash
    docker compose up -d --wait postgres
    docker compose run --rm bootstrap
    docker compose run --rm --no-deps gateway pystino break-glass \
      --email you@example.org --reason "…"
    docker compose up -d --wait
    ```

The `break-glass` command finds or creates the account, creates or re-enables its bundled login, grants admin (by hand, so no rule removes it) and prints the password once, to the terminal only. Data is untouched. If several accounts share the email, pass `--user-id`.

To return to your provider, restore the values from the backup file and run `docker compose up -d` again. Users get their old accounts back.

**If you think the deployment was compromised**, rotate `GATEWAY_SESSION_SECRET` (`openssl rand -hex 32`, restart) to sign everyone out. Do not replace `GATEWAY_SECRET_KEY`: without the old value the stored provider keys and [stored API keys](deployment.md#showing-api-keys-again) cannot be read.

If sign-in works and only the administrator is missing, none of this is needed. Sign in once, then run `docker compose exec gateway pystino admin grant you@example.org`.

## The command line

Run as `docker compose exec gateway pystino …` (or `run --rm --no-deps gateway pystino …` if it is down).

| Command | What it does |
|---|---|
| `break-glass --email <address> [--reason] [--login] [--user-id]` | recover admin access |
| `admin grant\|revoke <email> [--issuer]` | grant or remove admin for an existing account |
| `idp check [--device\|--token <jwt>\|--discovery-only]` | test the provider: discovery, claims, audience, and whether the admin rules match. `--device` prints an address to sign in at; it exits non-zero on a problem |
| `erasure list`, `erasure retry <id>` | pending chat erasures |
| `email export-env` | the mail settings in force, password included |
| `quota health` | quota counters against the records, as JSON |
