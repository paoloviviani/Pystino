# Getting started

This page runs Pystino on one machine with a fake upstream, so you need no provider account. For a real deployment see [Deployment](deployment.md).

## Run the stack

From a checkout of the repository:

```bash
cp deploy/.env.example deploy/.env && chmod 600 deploy/.env
```

Fill in `deploy/.env`:

- `TLS_MODE=internal`, `PUBLIC_ORIGIN=https://dev.example.test:8443`, `SITE_ADDRESS=https://dev.example.test`, `TLS_DIRECTIVE='tls internal'`, `HTTPS_PORT=8443`;
- every secret, and for the bundled Authelia its password digests. The comment above each variable names the command that creates it.

Then start it:

```bash
export PYSTINO_SRC="$PWD"    # the fake upstream needs it
cd deploy && docker compose -f compose.yaml -f dev/smoke.yml up -d --wait
```

For a browser, `dev.example.test` must resolve to this machine (a hosts entry is enough). The gateway also listens on `127.0.0.1:8000`, on the machine itself only.

## Create something to talk to

```bash
docker compose exec gateway gateway seed --model my-model --upstream-model gpt-4o-mini
```

It creates a group, a model, a user and an API key, and prints the key once with a ready-made `curl`. Any OpenAI client works:

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8000/v1", api_key="gwk_...")
client.chat.completions.create(
    model="my-model",
    messages=[{"role": "user", "content": "hello"}],
)
```

The request is checked against quotas, metered and recorded. Streaming works the same way, and the gateway gets usage from the upstream whether or not you ask for it.

## Sign in to the console

Open `https://dev.example.test:8443/console` and sign in with `AUTHELIA_ADMIN_USER` and the password behind `AUTHELIA_ADMIN_PASSWORD_DIGEST`. Because its email matches `PYSTINO_BOOTSTRAP_ADMIN_EMAIL`, this first sign-in makes you the administrator. The gateway has no password form of its own: see [Identity](identity.md).

## Use it from opencode

Create an API key on the console's **Overview** page, then run this where you use [opencode](https://opencode.ai):

```bash
export GATEWAY_BASE_URL=https://pystino.example.org
curl -fsSL "$GATEWAY_BASE_URL/opencode/install.sh" | bash
```

Details are on [Coding agents](coding-agents.md).

## Reach it from another machine

On a server you reach over SSH, forward the one port instead of exposing anything:

```bash
ssh -L 8000:localhost:8000 user@your-server
```

Then open <http://localhost:8000/console>. **Use the same port on both ends**: the sign-in cookie belongs to the address you signed in on.

## Develop without Docker

```bash
uv sync
uv run pytest -q              # SQLite and a fake upstream: no services, no network
./scripts/smoke_test.sh       # real server, real database, real streaming, no Docker
```

Against a real database:

```bash
export GATEWAY_DATABASE_URL=postgresql+asyncpg://gateway:gateway@localhost:5432/gateway
uv run alembic -c apps/gateway/alembic.ini upgrade head
uv run gateway seed
uv run gateway serve --reload
```

The full developer guide is [Development](development.md).
