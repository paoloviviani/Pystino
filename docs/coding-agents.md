# Coding agents

How a coding agent on your own machine uses this gateway: which credential it holds, which group it bills and, for operators, what the identity provider needs. To set up opencode, go to [the script](#point-opencode-at-the-gateway-with-a-script).

The machine agent **galopin** lives in the chat repository: it signs in, runs a local proxy for `/v1`, starts and watches opencode and connects to the chat's agent sessions. Install and run it from [Agent machines](https://paoloviviani.github.io/Cerea/agent-machines/). It needs the full stack, with `CODE_AGENTS_ENABLED=true` in its `.env`; the script below works with any gateway.

The commands on this page use your gateway's address:

```bash
export GATEWAY_BASE_URL=https://pystino.example.org   # your PUBLIC_ORIGIN
```

## Two ways in

| How | Credential | Bills |
|---|---|---|
| the setup script | an API key you create | the key's group |
| galopin (`galopin enroll`, `galopin run`) | a sign-in, renewed by galopin | you, under your chosen group; the machine also appears in the chat |

Use the script if you only want opencode to use this gateway. galopin is for managed machines and holds no standing secret.

## Point opencode at the gateway with a script

1. Create an API key on the console's **Overview** page (it also shows the command with your address filled in).
2. On the machine with opencode:

    ```bash
    curl -fsSL "$GATEWAY_BASE_URL/opencode/install.sh" | bash
    ```

    It asks for the key without echoing it, lists your chat models, shows what it will change and asks before writing.
3. Start opencode and pick a model with `/models`.

It needs `bash` and `python3`. To read it first: `curl -fsSL "$GATEWAY_BASE_URL/opencode/install.sh" | less`.

### What it writes, and where

One block, `provider.pystino`, in `${XDG_CONFIG_HOME:-~/.config}/opencode/opencode.json`, with the address, key and your chat models with their limits, image input and reasoning levels. Embedding, OCR and image models are left out.

- Other settings and your default `model` stay. The old file is saved as `opencode.json.bak-<timestamp>`. Run it again to refresh the model list; entries written by an earlier version of the script do not mark text-only models, so opencode 2 offers them images until you do.
- **A file with comments is never rewritten.** If the config is not strict JSON, or only `opencode.jsonc` exists, the script stops and changes nothing. Use `--print` to get the block to paste in yourself, or `--output` to write a separate file.
- `--output ./opencode.json` configures one project; `--dry-run` shows the result only.

### The key

The key is never a command-line argument. It comes from `PYSTINO_API_KEY` or the hidden prompt. For unattended use:

```bash
curl -fsSL "$GATEWAY_BASE_URL/opencode/install.sh" | PYSTINO_API_KEY=gwk_… bash
```

By default the key is written into the file (mode 600). With `--key-in-env` the file holds `{env:PYSTINO_API_KEY}` instead, so export the variable wherever you start opencode (a desktop launcher does not see one set only in your shell). opencode 2 reads it in its background service, so if that is already running without it, run `opencode service restart` from a shell that has it:

```bash
curl -fsSL "$GATEWAY_BASE_URL/opencode/install.sh" | bash -s -- --key-in-env
```

### Other options

Pass them after `bash -s --`.

| Option | Effect |
|---|---|
| `<address>` or `--base-url` | the gateway's address, if not the one the script came from |
| `--model <id>` | make `pystino/<id>` the default model |
| `--install-opencode` | install opencode first, at the tested version 2.6.0 (`PYSTINO_OPENCODE_VERSION` overrides) |
| `--no-discover` | do not query the gateway; write a placeholder model |
| `--yes` | do not ask |

It writes nothing if the key is refused, the group is over its cap or the gateway cannot be reached, and follows no redirects. An account without the API-keys capability is told so. Losing the capability stops the key (403 `api_keys_not_allowed`); regaining it restores it.

### Undo

Restore the backup, or delete `provider.pystino` from the file. Revoking the key ends access at once.

### For operators

The script is served without authentication at `/opencode/install.sh`. The proxy must pass `Host` unchanged, as Caddy does.

## Other coding agents (Cline, Continue, Cursor, Claude Code)

Use the API key you created on the console's **Overview** page with the right Base URL for your client:

| Client type | Examples | Base URL |
|---|---|---|
| OpenAI-compatible | Cline (VS Code), Continue, Cursor, Aider | `$GATEWAY_BASE_URL/v1` |
| Anthropic-compatible | Claude Code | `$GATEWAY_BASE_URL` *(without `/v1` — it appends `/v1/messages`)* |

For Claude Code, put the key in `ANTHROPIC_AUTH_TOKEN`, which is sent as `Authorization: Bearer`. The gateway does not read the `x-api-key` header that `ANTHROPIC_API_KEY` uses. Name a chat model your key can use, from a provider that serves Anthropic's Messages API: the gateway passes `/v1/messages` through without translating it.

```bash
export ANTHROPIC_BASE_URL="$GATEWAY_BASE_URL"
export ANTHROPIC_AUTH_TOKEN=gwk_…
export ANTHROPIC_MODEL=…   # an "id" from /v1/models
export CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1   # the gateway does not forward anthropic-beta
```

Cursor sends requests through its own servers, even with your own key. It works only with a gateway reachable from the internet, and your prompts pass through Cursor before the gateway's privacy rules apply.

Aider needs `openai/` in front of the model id: `aider --model openai/<id>`.

Do **not** point coding agents at `/chat` or `/chat/`: that is the web chat app, which has no `/v1/models` endpoint.

If a plugin such as Cline reports no model found, list the models your key can use and enter the exact `"id"` of one whose `"kind"` is `"chat"`:

```bash
curl -sS -H "Authorization: Bearer gwk_…" "$GATEWAY_BASE_URL/v1/models"
```

Custom models created in Cerea exist only in Cerea's database and are never returned by `/v1/models`.

## What `/v1` sees from an enrolled machine

- A bearer token for the client `opencode-enrollment`, refreshed by galopin; opencode never holds it.
- `x-bill-to`: the group chosen at enrolment (`--group`). With `galopin enroll --default-group` (or `galopin auth group --default`) the machine sends none and follows your console default. `galopin auth group NAME` switches ([Billing groups](billing-groups.md)).
- `x-pystino-tag`: the coding session, so the chat can show [its cost](your-usage.md#usage-tags-a-sessions-own-cost).
- `x-session-id`, `x-session-affinity` or `x-affinity`, which keep a routed alias [on one target](model-aliases.md#2-session-stickiness).
- An account without `code_agents` is refused on every route with 403 `agents_not_allowed` ([capabilities](groups.md#capabilities)). The chat keeps working.

## What the IdP side needs

The bundled Authelia has the client already. It is public (no secret), requires PKCE S256, and allows only loopback redirects. For your own provider:

- **`offline_access` must be in `scopes` and `refresh_token` in `grant_types`.** Without both there is no refresh token, and galopin stops.
- Authelia needs 4.39.22 or later for the device flow.
- The access token must carry the `groups` claim; `/v1` does not call userinfo.

### An agent machine needs a longer-lived refresh token than a browser does

A machine must still work after a weekend. Authelia's default refresh token lasts 90 minutes; the bundled configuration gives this client 90 days (access token 1 hour). Keycloak's offline idle timeout defaults to 30 days.

## Machine credentials, and how access ends

- **Revoke the grant at the provider**: access ends within one access-token lifetime.
- **Disable or delete the account** in the console: sessions and machine links are refused within about a minute, API keys stop working at once, and the machine is revoked. With an external provider, disable the user there too, or they can still sign in to it.
- **Re-enabling does not restore a revoked machine**: the user must pair it again. Tell them.

If the gateway is briefly unreachable, the chat keeps serving for five minutes, then closes the machine link without revoking it.
