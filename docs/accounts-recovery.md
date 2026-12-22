# Accounts and recovery

Merging and deleting accounts, the identity audit trail, and getting back in when nobody can administer.

## Merging and deleting accounts

**Merge into…** (a user's edit panel) moves one account's identities, memberships, model access, keys, spend history and rules onto another. You confirm by typing the source's address. **A merge cannot be undone**; restore a backup instead.

**Delete** erases the user everywhere, the chat included: conversations, files, projects, assistants, knowledge bases, memories, skills, connectors, settings, sessions and machine links. The preview lists what goes and what is shared with others. Spend history stays, anonymised. If the chat cannot be reached, the erasure is retried (30 seconds up to an hour) until confirmed; `pystino erasure list` and `retry <id>` show and force it.

Reply text is removed from usage records after `GATEWAY_TRANSCRIPT_RETENTION_HOURS` (default 24, `0` keeps it) and immediately on delete.

## The audit trail

Every identity action (users, administrators, passwords, links, merges, break-glass, provider changes, bootstrap) is recorded with actor, target and reason, and cannot be changed or deleted. It is kept forever. Read it per user under **Activity** on **Users**, or with `GET /api/admin/identity-events?user_id=…&action=…&before=…`.

## Break-glass

For when nobody can administer, or the identity provider is gone. It needs shell access to the host, and the gateway must use the **bundled Authelia**, because it creates a bundled login. If you run an external provider that is unreachable, switch `.env` to the bundled one first.

With the deploy kit one command does both:

```sh
./configure --break-glass --admin-email ops@example.org --reason "IdP outage"
```

It rewrites `.env` to the bundled Authelia (your external settings are only in the `.env.bak-<timestamp>` it makes), runs the recovery, starts the stack and prints the sign-in address, login and a one-time password, once. **Users with agent machines must pair them again**, because their tokens name the old issuer.

In a Pystino-only deployment, edit `deploy/.env` yourself, then:

```bash
docker compose run --rm --no-deps gateway pystino break-glass \
  --email you@example.org --reason "…"
```

It finds or creates the account, creates or re-enables its bundled login, grants admin (by hand, so no rule removes it) and prints the password once, to the terminal only. Data is untouched. If several accounts share the email, pass `--user-id`.

To return to your provider, restore the values from the backup file.

**If you think the deployment was compromised**, rotate `GATEWAY_SESSION_SECRET` (`openssl rand -hex 32`, restart) to sign everyone out. Do not rotate `GATEWAY_SECRET_KEY` casually: it decrypts provider keys.

If you can still sign in, grant admin without anything else: `docker compose exec gateway pystino admin grant you@example.org`.

## The command line

Run as `docker compose exec gateway pystino …` (or `run --rm --no-deps gateway pystino …` if it is down).

| Command | What it does |
|---|---|
| `break-glass --email <address> [--reason] [--login]` | recover admin access |
| `admin grant\|revoke <email> [--issuer]` | grant or remove admin for an existing account |
| `idp check [--device\|--token <jwt>\|--discovery-only]` | probe the provider: discovery, claims, audience, whether the admin rules would grant |
| `erasure list`, `erasure retry <id>` | pending chat erasures |
| `email export-env` | the mail settings in force, password included |
| `quota health` | quota counters against the records, as JSON |
