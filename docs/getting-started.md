# Getting started

This page runs Pystino on one machine to try it, with a fake model provider (the *upstream*), so you need no provider account. For a real deployment see [Deployment](deployment.md).

You need Docker with the compose plugin, `git` and `openssl`.

## Run the stack

```bash
git clone https://github.com/paoloviviani/Pystino && cd Pystino
cp deploy/.env.example deploy/.env && chmod 600 deploy/.env
```

1. In `deploy/.env`, set the address. Every one of these lines is already there with an example value:

    ```bash
    PUBLIC_ORIGIN='https://dev.example.test:8443'
    TLS_MODE='internal'
    SITE_ADDRESS='https://dev.example.test'
    TLS_DIRECTIVE='tls internal'
    HTTPS_PORT='8443'
    OIDC_ISSUER='https://dev.example.test:8443/authelia'
    OIDC_LOGOUT_URL='https://dev.example.test:8443/authelia/logout?rd={redirect}'
    AUTHELIA_COOKIE_DOMAIN='dev.example.test'
    ```

2. Create the secrets that are plain random strings:

    ```bash
    for name in POSTGRES_PASSWORD GATEWAY_SECRET_KEY GATEWAY_SESSION_SECRET \
        REDACTION_PLACEHOLDER_KEY OIDC_CONSOLE_CLIENT_SECRET AUTHELIA_SESSION_SECRET \
        AUTHELIA_HMAC_SECRET AUTHELIA_STORAGE_KEY AUTHELIA_RESET_PASSWORD_JWT_SECRET; do
      sed -i.tmp "s|^$name=''|$name='$(openssl rand -hex 32)'|" deploy/.env
    done
    rm deploy/.env.tmp
    ```

3. Create two digests and paste what follows `Digest: `, in single quotes. The first is of the `OIDC_CONSOLE_CLIENT_SECRET` you just created, the second of the password you want to sign in with:

    ```bash
    # AUTHELIA_CONSOLE_CLIENT_DIGEST
    docker run --rm authelia/authelia:4.39.22 authelia crypto hash generate \
      pbkdf2 --variant sha512 --password '<OIDC_CONSOLE_CLIENT_SECRET>'
    # AUTHELIA_ADMIN_PASSWORD_DIGEST
    docker run --rm authelia/authelia:4.39.22 authelia crypto hash generate \
      sha2crypt --variant sha512 --password '<your password>'
    ```

4. Tell the fake upstream which image to run:

    ```bash
    grep '^PYSTINO_' deploy/release.env >> deploy/.env
    ```

Then start it, still from the top of the checkout:

```bash
export PYSTINO_SRC="$PWD"    # the fake upstream reads scripts/ from here
cd deploy && docker compose -f compose.yaml -f dev/smoke.yml up -d --wait
```

For a browser, `dev.example.test` must lead to this machine: add `127.0.0.1 dev.example.test` to its hosts file. The gateway also listens on `127.0.0.1:8000`, on the machine itself only.

## Create something to talk to

From `deploy/`:

```bash
docker compose exec gateway gateway seed --model my-model --upstream-model gpt-4o-mini
```

It creates a group, a model, a user and an API key, and prints the key once with a ready-made `curl`. The answers are the fake upstream's, not a real model's. Any OpenAI client works:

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

Open `https://dev.example.test:8443/console`. The browser warns about the certificate, which this stack made itself: accept it. Sign in as `admin` (`AUTHELIA_ADMIN_USER`) with the password you chose. The page is the bundled Authelia's: the gateway has no password form of its own ([Identity](identity.md)).

This first sign-in makes you the administrator, because `AUTHELIA_ADMIN_EMAIL` and `PYSTINO_BOOTSTRAP_ADMIN_EMAIL` are the same address (`admin@example.org` in both, unless you changed them).

Next, in a real deployment: add a [provider](providers.md), import [models](models.md), and give your [groups](groups.md) access to them.

## Use it from opencode

Create an API key on the console's **Overview** page, then run this where you use [opencode](https://opencode.ai), a coding agent for the terminal:

```bash
export GATEWAY_BASE_URL=http://localhost:8000    # a real deployment: its PUBLIC_ORIGIN
curl -fsSL "$GATEWAY_BASE_URL/opencode/install.sh" | bash
```

It asks for the key and adds the gateway to opencode's configuration. Details are on [Coding agents](coding-agents.md).

## Reach it from another machine

If the stack runs on a server you reach over SSH, forward its ports instead of exposing anything:

```bash
ssh -L 8000:localhost:8000 -L 8443:localhost:8443 user@your-server
```

- For the API, use `http://localhost:8000/v1`.
- For the console, add `127.0.0.1 dev.example.test` to the hosts file of the computer with the browser, and open `https://dev.example.test:8443/console`. **Use the same address and port as `PUBLIC_ORIGIN`**: sign-in always returns there, so it does not work on `localhost:8000`.

## Develop without Docker

```bash
uv sync
uv run pytest -q              # SQLite and a fake upstream: no services, no network
./scripts/smoke_test.sh       # real server, real database, real streaming, no Docker
```

Against a real database:

```bash
export GATEWAY_DATABASE_URL=postgresql+asyncpg://gateway:gateway@localhost:5432/gateway
export GATEWAY_UPSTREAM__BASE_URL=https://api.example.com/v1    # any OpenAI-compatible provider
export GATEWAY_UPSTREAM__API_KEY=…
export GATEWAY_SECRET_KEY=$(openssl rand -hex 32)                 # encrypts the provider key; keep it
uv run alembic -c apps/gateway/alembic.ini upgrade head
uv run gateway seed
uv run gateway serve --reload
```

The full developer guide is [Development](development.md).
