"""Serve the gateway and its console on made-up data, for the pictures in ``docs/``.

    pnpm build
    uv run python scripts/docs-screenshots/seed_and_serve.py

It makes a new SQLite database in a temporary directory, fills it with an example organisation
(a user called Ada Lovelace, ``example.org`` addresses), prints one JSON line with the address and
the session cookie of an administrator, and serves until it is stopped. ``shoot.mjs`` starts it and
takes the pictures. Nothing here reaches a provider: no request is sent.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import signal
import sys
import tempfile
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import uvicorn
from gateway.config import PolicyDefinition, QuotaSettings, RedactionSettings, Settings
from gateway.db import create_engine, create_session_factory
from gateway.main import create_app
from gateway.models import (
    ApiSurface,
    Base,
    CostSource,
    Group,
    GroupModelAccess,
    LimitAppliesTo,
    LimitMetric,
    LimitRule,
    LimitScope,
    Membership,
    MembershipSource,
    ModelDef,
    ModelKind,
    ModelPrice,
    ModelRouteTarget,
    PrivacyPipeline,
    Provider,
    ProviderKind,
    RedactionPolicyRecord,
    UsageRecord,
    UsageSource,
    UsageStatus,
    User,
)
from gateway.oidc import issue_session_token
from gateway.periods import PeriodKind
from gateway.secrets import SecretBox, hint_for
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

ROOT = Path(__file__).resolve().parents[2]
PORT = int(os.environ.get("SHOTS_PORT", "8123"))
SESSION_SECRET = "docs-screenshots-session-secret"  # noqa: S105 - of a throwaway database
SECRET_KEY = "docs-screenshots-encryption-key"  # noqa: S105
#: The same sequence at every run. The totals still depend on the day: the data runs up to now.
RNG = random.Random(1843)  # noqa: S311

GROUPS = {
    "Engineering": ("Product and platform", Decimal(400), 1.0),
    "Support": ("Customer support", Decimal(20), 0.5),
    "Research": ("Applied research", Decimal(60), 0.34),
    "Operations": ("Finance and facilities", Decimal(5), 0.07),
}
PEOPLE = [
    ("Ada Lovelace", "ada", "Engineering"),
    ("Grace Hopper", "grace", "Engineering"),
    ("Alan Turing", "alan", "Research"),
    ("Mary Somerville", "mary", "Research"),
    ("Charles Babbage", "charles", "Support"),
    ("Annie Easley", "annie", "Support"),
    ("Joan Clarke", "joan", "Operations"),
]


async def fill(session: AsyncSession, now: datetime) -> User:
    box = SecretBox([SECRET_KEY])

    def provider(name: str, base_url: str, plugin: str | None, key: str = "") -> Provider:
        row = Provider(
            name=name,
            base_url=base_url,
            plugin=plugin,
            api_key_encrypted=box.encrypt(key) if key else "",
            api_key_hint=hint_for(key) if key else "",
        )
        session.add(row)
        return row

    hosted = provider(
        "cortecs", "https://api.cortecs.ai/v1", "cortecs", "example-key-not-real-7Kq2"
    )
    hosted.kind = ProviderKind.ROUTER
    mistral = provider(
        "mistral", "https://api.mistral.ai/v1", "mistral", "example-key-not-real-x9Vd"
    )
    own = provider("own-gpu", "http://vllm.internal.example.org:8000/v1", "vllm")
    own.description = "The model server in our own rack."
    await session.flush()

    groups: dict[str, Group] = {}
    for name, (description, _limit, _share) in GROUPS.items():
        groups[name] = Group(
            name=name,
            description=description,
            code_agents_allowed=True,
            api_keys_allowed=True,
            local_connectors_allowed=True,
            byok_allowed=name == "Engineering",
        )
    session.add_all(groups.values())
    await session.flush()

    people: dict[str, tuple[User, Group]] = {}
    for display_name, login, group_name in PEOPLE:
        user = User(
            issuer="https://auth.example.org",
            subject=login,
            email=f"{login}@example.org",
            username=login,
            display_name=display_name,
            is_admin=login == "ada",
            default_billing_group_id=groups[group_name].id,
            last_login_at=now - timedelta(minutes=RNG.randint(5, 900)),
        )
        session.add(user)
        await session.flush()
        session.add(
            Membership(
                user_id=user.id, group_id=groups[group_name].id, source=MembershipSource.OIDC
            )
        )
        people[login] = (user, groups[group_name])

    models: dict[str, ModelDef] = {}
    prices: dict[str, tuple[Decimal, Decimal]] = {}

    async def model(
        name: str,
        label: str,
        serving: Provider,
        kind: ModelKind,
        price: tuple[str, str] | None,
        grant: tuple[str, ...] = tuple(GROUPS),
        **fields: object,
    ) -> ModelDef:
        row = ModelDef(
            name=name,
            display_name=label,
            upstream_model=name,
            provider_id=serving.id,
            kind=kind,
            **fields,
        )
        session.add(row)
        await session.flush()
        if price:
            prices[name] = (Decimal(price[0]), Decimal(price[1]))
            session.add(
                ModelPrice(
                    model_id=row.id,
                    input_per_mtok=prices[name][0],
                    output_per_mtok=prices[name][1],
                    currency="EUR",
                    effective_from=now - timedelta(days=90),
                )
            )
        for group_name in grant:
            session.add(GroupModelAccess(group_id=groups[group_name].id, model_id=row.id))
        models[name] = row
        return row

    chat = {"supported_features": ["json_mode", "reasoning", "tools"], "context_window": 131_072}
    await model("gpt-oss-120b", "GPT-OSS 120B", hosted, ModelKind.CHAT, ("0.08", "0.40"), **chat)
    await model(
        "mistral-large",
        "Mistral Large",
        mistral,
        ModelKind.CHAT,
        ("1.80", "5.40"),
        ("Engineering", "Research"),
        **chat,
    )
    await model("qwen3-30b", "Qwen3 30B", own, ModelKind.CHAT, ("0.05", "0.15"), **chat)
    await model("bge-m3", "BGE M3", own, ModelKind.EMBEDDING, ("0.01", "0"))
    await model("bge-reranker", "BGE reranker", own, ModelKind.RERANK, ("0.01", "0"))

    async def alias(
        name: str, label: str, rule: str, targets: list[tuple[str, int]], description: str
    ) -> None:
        row = ModelDef(
            name=name,
            display_name=label,
            description=description,
            is_alias=True,
            route_rule=rule,
            is_public=False,
        )
        session.add(row)
        await session.flush()
        for position, (target, weight) in enumerate(targets):
            session.add(
                ModelRouteTarget(
                    alias_id=row.id,
                    target_model_id=models[target].id,
                    position=position,
                    weight=weight,
                )
            )
        for group in groups.values():
            session.add(GroupModelAccess(group_id=group.id, model_id=row.id))

    await alias(
        "default",
        "Default",
        "first_available",
        [("qwen3-30b", 1), ("gpt-oss-120b", 1)],
        "Our own server first, a hosted model when it is busy.",
    )

    ada = people["ada"][0]
    for name, (_description, limit, _share) in GROUPS.items():
        session.add(
            LimitRule(
                name=f"{name} monthly budget",
                scope=LimitScope.GROUP,
                scope_id=groups[name].id,
                metric=LimitMetric.COST,
                applies_to=LimitAppliesTo.AGGREGATE,
                period=PeriodKind.MONTH,
                limit_value=limit,
            )
        )
    session.add(
        LimitRule(
            name="Everyone, each month",
            scope=LimitScope.GLOBAL,
            metric=LimitMetric.COST,
            applies_to=LimitAppliesTo.EACH_USER,
            period=PeriodKind.MONTH,
            limit_value=Decimal(250),
        )
    )
    session.add(
        LimitRule(
            name="My monthly limit",
            scope=LimitScope.USER,
            scope_id=ada.id,
            metric=LimitMetric.COST,
            applies_to=LimitAppliesTo.AGGREGATE,
            period=PeriodKind.MONTH,
            limit_value=Decimal(150),
            self_imposed=True,
        )
    )

    # The month so far, and the one before. Each row stands for one request.
    start = (now.replace(day=1) - timedelta(days=1)).replace(day=1, hour=0, minute=0)
    day = start
    while day.date() <= now.date():
        weekend = day.weekday() >= 5
        for user, group in people.values():
            share = GROUPS[group.name][2]
            count = round(RNG.uniform(16, 30) * (0.15 if weekend else 1))
            for _ in range(count):
                at = day + timedelta(minutes=RNG.randint(7 * 60, 18 * 60))
                if at > now:
                    continue
                names = ["gpt-oss-120b", "qwen3-30b"]
                if group.name in ("Engineering", "Research"):
                    names.append("mistral-large")
                name = RNG.choice(names)
                stopped = RNG.random() < 0.03
                prompt = round(RNG.randint(32_000, 640_000) * share)
                answer = 0 if stopped else RNG.randint(80, 4_000)
                cost = (prompt * prices[name][0] + answer * prices[name][1]) / 1_000_000
                latency = RNG.randint(600, 14_000)
                through_alias = name != "mistral-large" and RNG.random() < 0.4
                session.add(
                    UsageRecord(
                        request_id=f"req_{uuid.UUID(int=RNG.getrandbits(128)).hex}",
                        status=(
                            UsageStatus.CLIENT_DISCONNECTED if stopped else UsageStatus.COMPLETED
                        ),
                        user_id=user.id,
                        group_id=group.id,
                        model_id=models[name].id,
                        provider_id=models[name].provider_id,
                        model_name=name,
                        requested_model="default" if through_alias else None,
                        route_attempt=1 if through_alias else None,
                        streamed=True,
                        prompt_tokens=prompt,
                        completion_tokens=answer,
                        total_tokens=prompt + answer,
                        cached_prompt_tokens=0,
                        usage_source=UsageSource.UPSTREAM_EXACT,
                        api_surface=ApiSurface.CHAT_COMPLETIONS,
                        cost=cost,
                        computed_cost=cost,
                        currency="EUR",
                        cost_source=CostSource.OWN_PRICES,
                        finish_reason=None if stopped else "stop",
                        upstream_status=200,
                        latency_ms=latency,
                        ttfb_ms=latency // 5,
                        created_at=at,
                        updated_at=at,
                        finalised_at=at + timedelta(milliseconds=latency),
                    )
                )
        day += timedelta(days=1)

    def policy(name: str, **definition: object) -> RedactionPolicyRecord:
        row = RedactionPolicyRecord(
            name=name,
            policy=PolicyDefinition.model_validate(definition).model_dump(mode="json"),
            created_by=ada.id,
        )
        session.add(row)
        return row

    contacts = policy(
        "Contact details", formats={"EMAIL_ADDRESS": {}, "PHONE_NUMBER": {}, "IBAN_CODE": {}}
    )
    secrets = policy(
        "Access keys", patterns=[{"name": "ACCESS_KEY", "regex": r"sk-[A-Za-z0-9]{20,}"}]
    )
    await session.flush()

    def pipeline(
        name: str,
        position: int,
        rules: list[tuple[str, RedactionPolicyRecord, str]],
        target: dict[str, object],
    ) -> None:
        session.add(
            PrivacyPipeline(
                kind="content",
                name=name,
                position=position,
                who={"mode": "all", "ids": []},
                target={
                    "mode": "all",
                    "providers": [],
                    "models": [],
                    "model_types": ["chat"],
                    **target,
                },
                rules=[
                    {
                        "id": str(uuid.UUID(int=RNG.getrandbits(128))),
                        "name": rule,
                        "enabled": True,
                        "policies": [str(finds.id)],
                        "match": "all",
                        "conditions": [],
                        "mode": mode,
                        "overrides": {},
                        "action": None,
                        "note": None,
                    }
                    for rule, finds, mode in rules
                ],
                created_by=ada.id,
            )
        )

    pipeline("Keys never leave", 0, [("Refuse access keys", secrets, "block")], {})
    pipeline(
        "Hosted models",
        1,
        [("Hide contact details", contacts, "anonymise_restore")],
        {"mode": "only", "providers": [str(hosted.id), str(mistral.id)]},
    )
    await session.commit()
    return ada


async def detector(scope: dict[str, Any], _receive: Any, send: Any) -> None:
    """Stands in for the detection service: it says it is well, and finds nothing."""
    if scope["type"] != "http":
        return
    patterns = ["EMAIL_ADDRESS", "IBAN_CODE", "PHONE_NUMBER"]
    names = ["LOCATION", "PERSON"]
    body = {
        "status": "ok",
        "engine": "presidio",
        "languages": ["en"],
        "entities": sorted(patterns + names),
        "family_partition": True,
        "pattern_entities": patterns,
        "model_entities": names,
    }
    headers = [(b"content-type", b"application/json")]
    await send({"type": "http.response.start", "status": 200, "headers": headers})
    await send({"type": "http.response.body", "body": json.dumps(body).encode()})


async def main() -> None:
    console = ROOT / "apps" / "console" / "dist"
    if not (console / "index.html").exists():
        sys.exit("The console is not built: run `pnpm build` first.")
    if datetime.now(UTC).day == 1:
        sys.exit(
            "The pictures show the month so far, which is empty today: run it later in the month."
        )
    # The deployment settings of whoever runs this must not end up in a picture.
    for name in [name for name in os.environ if name.upper().startswith("GATEWAY_")]:
        del os.environ[name]
    # uvicorn raises the signal again once it has shut down. As an exit, it lets the directory go.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    with tempfile.TemporaryDirectory(prefix="pystino-shots-") as folder:
        settings = Settings(
            _env_file=None,
            environment="dev",
            database_url=f"sqlite+aiosqlite:///{folder}/gateway.db",
            valkey_url="",
            billing_currency="EUR",
            session_secret=SESSION_SECRET,
            secret_key=SECRET_KEY,
            session_cookie_secure=False,
            console_dir=str(console),
            redaction=RedactionSettings(
                engine="http",
                endpoint=f"http://127.0.0.1:{PORT + 1}",
                placeholder_key=SecretStr(SECRET_KEY),
            ),
            quota=QuotaSettings(enabled=True),
        )
        engine = create_engine(settings)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with create_session_factory(engine)() as session:
            ada = await fill(session, datetime.now(UTC).replace(second=0, microsecond=0))
        await engine.dispose()

        server = uvicorn.Server(
            uvicorn.Config(create_app(settings), host="127.0.0.1", port=PORT, log_level="warning")
        )
        cookie = issue_session_token(ada.id, secret=SESSION_SECRET, ttl_seconds=3600)
        ready = {
            "url": f"http://127.0.0.1:{PORT}",
            "cookie": {"name": settings.session_cookie_name, "value": cookie},
        }
        print(json.dumps(ready), flush=True)
        stand_in = uvicorn.Server(
            uvicorn.Config(
                detector, host="127.0.0.1", port=PORT + 1, log_level="warning", lifespan="off"
            )
        )
        beside = asyncio.create_task(stand_in.serve())
        await server.serve()
        stand_in.should_exit = True
        await beside


if __name__ == "__main__":
    asyncio.run(main())
