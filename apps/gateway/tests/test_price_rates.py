"""Which rates an appended price must carry depends on the model's kind.

A kind metered in its own unit (a minute of audio, a page) must not demand token
rates, and a kind metered on tokens must never have a missing one stored as zero.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import httpx
import pytest
from conftest import Seeded
from gateway.models import ModelDef, ModelKind, ModelPrice, PriceSource, Provider
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_admin import as_user, make_admin

IN, OUT = "input_per_mtok", "output_per_mtok"

#: kind, body sent, stored (input, output); None means refused.
CASES: list[tuple[ModelKind, dict[str, Any], tuple[int, int] | None]] = [
    (ModelKind.TRANSCRIPTION, {"per_minute": "0.006"}, (0, 0)),
    (ModelKind.TRANSCRIPTION, {IN: "2", OUT: "8"}, (2, 8)),
    (ModelKind.TRANSCRIPTION, {IN: "2", "per_minute": "0.006"}, None),
    (ModelKind.TRANSCRIPTION, {OUT: "8"}, None),
    (ModelKind.TRANSCRIPTION, {}, None),
    (ModelKind.TRANSCRIPTION, {"per_page": "0.01"}, None),
    (ModelKind.OCR, {"per_page": "0.01"}, (0, 0)),
    (ModelKind.OCR, {IN: "2", OUT: "8"}, None),
    (ModelKind.OCR, {IN: "2", OUT: "8", "per_page": "0.01"}, (2, 8)),
    (ModelKind.OCR, {IN: "2", "per_page": "0.01"}, (2, 0)),
    (ModelKind.OCR, {IN: "2"}, None),
    (ModelKind.OCR, {}, None),
    (ModelKind.EMBEDDING, {IN: "2"}, (2, 0)),
    (ModelKind.EMBEDDING, {OUT: "2"}, None),
    (ModelKind.RERANK, {IN: "2"}, (2, 0)),
    (ModelKind.RERANK, {}, None),
    (ModelKind.IMAGE, {"per_image": "0.04"}, (0, 0)),
    (ModelKind.IMAGE, {"per_image_by_size": {"1024x1024": "0.04"}}, (0, 0)),
    (ModelKind.IMAGE, {IN: "2", "per_image": "0.04"}, None),
    (ModelKind.IMAGE, {}, None),
    (ModelKind.SPEECH, {"per_mchar": "15"}, (0, 0)),
    (ModelKind.SPEECH, {IN: "2"}, (2, 0)),
    (ModelKind.SPEECH, {OUT: "2"}, None),
    (ModelKind.CHAT, {IN: "2", OUT: "8"}, (2, 8)),
    (ModelKind.CHAT, {IN: "2"}, None),
    (ModelKind.CHAT, {OUT: "8"}, None),
    (ModelKind.CHAT, {IN: "2", "per_minute": "0.006"}, None),
    (ModelKind.DECISION, {IN: "2"}, None),
    (ModelKind.SEARCH, {"per_search": "0.005"}, (0, 0)),
    (ModelKind.SEARCH, {IN: "2", OUT: "8"}, (2, 8)),
    (ModelKind.SEARCH, {IN: "2"}, None),
    (ModelKind.SEARCH, {}, None),
]

#: The least each kind takes, with no rate of anything else beside it.
MINIMUM: dict[ModelKind, dict[str, Any]] = {
    ModelKind.CHAT: {IN: "2", OUT: "8"},
    ModelKind.EMBEDDING: {IN: "2"},
    ModelKind.RERANK: {IN: "2"},
    ModelKind.IMAGE: {"per_image": "0.04"},
    ModelKind.TRANSCRIPTION: {"per_minute": "0.006"},
    ModelKind.SPEECH: {"per_mchar": "15"},
    ModelKind.OCR: {"per_page": "0.01"},
    ModelKind.DECISION: {IN: "2", OUT: "8"},
    ModelKind.SEARCH: {"per_search": "0.005"},
}


async def _set_kind(
    session_factory: async_sessionmaker[AsyncSession], seeded: Seeded, kind: ModelKind
) -> None:
    async with session_factory() as db:
        await db.execute(update(ModelDef).where(ModelDef.id == seeded.model.id).values(kind=kind))
        await db.commit()


async def _rows(session_factory: async_sessionmaker[AsyncSession]) -> list[ModelPrice]:
    async with session_factory() as db:
        query = select(ModelPrice).order_by(ModelPrice.created_at)
        return list((await db.execute(query)).scalars().all())


@pytest.mark.parametrize(("kind", "body", "stored"), CASES)
async def test_the_rates_a_price_needs_follow_the_kind(
    app: object,
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: async_sessionmaker[AsyncSession],
    kind: ModelKind,
    body: dict[str, Any],
    stored: tuple[int, int] | None,
) -> None:
    await _set_kind(session_factory, seeded, kind)
    as_user(app, await make_admin(session_factory, seeded))
    before = len(await _rows(session_factory))

    response = await client.post(f"/api/admin/models/{seeded.model.id}/prices", json=body)

    rows = await _rows(session_factory)
    if stored is None:
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == "price_rate_missing"
        assert len(rows) == before
    else:
        assert response.status_code == 201, response.text
        new = next(row for row in rows if str(row.id) == response.json()["id"])
        assert (new.input_per_mtok, new.output_per_mtok) == stored
        assert new.source is PriceSource.MANUAL


@pytest.mark.parametrize("kind", list(ModelKind))
async def test_every_kind_accepts_a_price_of_its_own_rates_alone(
    app: object,
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: async_sessionmaker[AsyncSession],
    kind: ModelKind,
) -> None:
    await _set_kind(session_factory, seeded, kind)
    as_user(app, await make_admin(session_factory, seeded))

    response = await client.post(f"/api/admin/models/{seeded.model.id}/prices", json=MINIMUM[kind])

    assert response.status_code == 201, response.text


@pytest.mark.parametrize(
    ("kind", "body", "status"),
    [
        (ModelKind.TRANSCRIPTION, {"per_minute": "0.006"}, 201),
        (ModelKind.EMBEDDING, {IN: "0"}, 201),
        (ModelKind.OCR, {IN: "2", OUT: "8"}, 201),
        (ModelKind.OCR, {IN: "2"}, 400),
        (ModelKind.CHAT, {}, 400),
        (ModelKind.CHAT, {IN: "0"}, 400),
    ],
)
async def test_self_hosted_follows_the_same_rule(
    app: object,
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: async_sessionmaker[AsyncSession],
    kind: ModelKind,
    body: dict[str, Any],
    status: int,
) -> None:
    await _set_kind(session_factory, seeded, kind)
    async with session_factory() as db:
        await db.execute(
            update(Provider).where(Provider.id == seeded.provider.id).values(plugin="vllm")
        )
        await db.commit()
    as_user(app, await make_admin(session_factory, seeded))

    response = await client.post(f"/api/admin/models/{seeded.model.id}/prices", json=body)

    assert response.status_code == status, response.text
    if status == 201:
        rows = await _rows(session_factory)
        row = next(row for row in rows if str(row.id) == response.json()["id"])
        assert row.output_per_mtok == Decimal(body.get(OUT, "0")) and row.per_page == 0
        assert row.source is PriceSource.SELF_HOSTED_DEFAULT
