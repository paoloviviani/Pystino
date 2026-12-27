"""`GET /api/admin/models`: kind, status and local filters, and per-kind counts.

The console's tabs and filters used to be worked out over the one page the
screen had loaded. With more than a page of models that is wrong, so these
tests build more than 50 and assert the numbers over the whole catalogue.
"""

from __future__ import annotations

from decimal import Decimal

import httpx
import pytest
from conftest import Seeded
from gateway.models import ModelDef, ModelKind, ModelPrice, Provider, ProviderKind
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_admin import as_user, make_admin


@pytest.fixture
async def catalogue(
    app: object,
    seeded: Seeded,
    session_factory: async_sessionmaker[AsyncSession],
) -> dict[str, int]:
    """The seeded `test-model` (chat, priced, fake) plus 60 more of assorted state."""
    as_user(app, await make_admin(session_factory, seeded))
    async with session_factory() as db:
        box = Provider(name="box", base_url="http://box/v1", plugin="vllm")
        off = Provider(name="off", base_url="http://off/v1", is_active=False)
        internal = Provider(name="plumbing", base_url="http://x/v1", kind=ProviderKind.INTERNAL)
        db.add_all([box, off, internal])
        await db.flush()

        def add(
            name: str,
            provider: Provider,
            kind: ModelKind = ModelKind.CHAT,
            *,
            price: ModelPrice | None = None,
            active: bool = True,
        ) -> None:
            model = ModelDef(
                name=name,
                upstream_model=f"up/{name}",
                provider_id=provider.id,
                kind=kind,
                is_active=active,
            )
            db.add(model)
            if price is not None:
                model.prices.append(price)

        def tokens() -> ModelPrice:
            return ModelPrice(input_per_mtok=Decimal(1), output_per_mtok=Decimal(2), currency="EUR")

        fake = seeded.provider
        for n in range(52):  # priced chat on the cloud provider: more than a page
            add(f"chat-{n:02}", fake, price=tokens())
        for n in range(3):  # chat with no price at all
            add(f"unpriced-{n}", fake)
        add("switched-off", fake, price=tokens(), active=False)
        add("orphan", off, price=tokens())
        add("local-chat", box, price=tokens())
        # Transcription priced only per token: unpriced for its own unit.
        add("whisper-token-only", fake, ModelKind.TRANSCRIPTION, price=tokens())
        add(
            "whisper-ok",
            fake,
            ModelKind.TRANSCRIPTION,
            price=ModelPrice(
                input_per_mtok=Decimal(0),
                output_per_mtok=Decimal(0),
                per_minute=Decimal("0.005"),
                currency="EUR",
            ),
        )
        # Image at 0/0: unpriced on the cloud, free on the user's own box.
        zero = lambda: ModelPrice(  # noqa: E731
            input_per_mtok=Decimal(0), output_per_mtok=Decimal(0), currency="EUR"
        )
        add("image-zero-cloud", fake, ModelKind.IMAGE, price=zero())
        add("image-zero-local", box, ModelKind.IMAGE, price=zero())
        # Stated as zero per image, as discovery stores a model given away.
        free = zero()
        free.per_image = Decimal(0)
        add("image-free-cloud", fake, ModelKind.IMAGE, price=free)
        # What the catalogue screen does not show.
        add("markitdown", internal, ModelKind.OCR)
        await db.commit()
    return {}


async def listing(client: httpx.AsyncClient, query: str = "") -> dict:  # type: ignore[type-arg]
    response = await client.get(f"/api/admin/models?limit=200&{query}")
    assert response.status_code == 200, response.text
    return response.json()  # type: ignore[no-any-return]


class TestFilters:
    async def test_kind_filter(self, client: httpx.AsyncClient, catalogue: dict[str, int]) -> None:
        body = await listing(client, "kind=transcription")
        assert {item["name"] for item in body["items"]} == {"whisper-token-only", "whisper-ok"}
        assert body["total"] == 2

    @pytest.mark.parametrize(
        ("status", "names"),
        [
            ("needs_price", {"unpriced-0", "unpriced-1", "unpriced-2"}),
            ("inactive", {"switched-off"}),
            ("provider_off", {"orphan"}),
        ],
    )
    async def test_status_filter_chat(
        self, client: httpx.AsyncClient, catalogue: dict[str, int], status: str, names: set[str]
    ) -> None:
        body = await listing(client, f"kind=chat&status={status}")
        assert {item["name"] for item in body["items"]} == names

    async def test_active_status_pages_past_fifty(
        self, client: httpx.AsyncClient, catalogue: dict[str, int]
    ) -> None:
        # 52 cloud + test-model + local-chat = 54 active chat models.
        first = (await client.get("/api/admin/models?kind=chat&status=active&limit=50")).json()
        second = (
            await client.get("/api/admin/models?kind=chat&status=active&limit=50&offset=50")
        ).json()
        assert first["total"] == second["total"] == 54
        assert len(first["items"]) == 50
        assert len(second["items"]) == 4

    async def test_status_follows_the_unit_of_the_kind(
        self, client: httpx.AsyncClient, catalogue: dict[str, int]
    ) -> None:
        body = await listing(client, "status=needs_price&kind=transcription")
        assert [item["name"] for item in body["items"]] == ["whisper-token-only"]
        images = await listing(client, "status=needs_price&kind=image")
        # Zero on a self-hosted provider is the true cost; on a cloud one it is a leftover.
        assert [item["name"] for item in images["items"]] == ["image-zero-cloud"]

    async def test_switched_off_wins_over_provider_off_and_price(
        self, client: httpx.AsyncClient, catalogue: dict[str, int]
    ) -> None:
        assert (await listing(client, "status=inactive&kind=chat"))["total"] == 1

    async def test_local_filter(self, client: httpx.AsyncClient, catalogue: dict[str, int]) -> None:
        body = await listing(client, "local=true")
        assert {item["name"] for item in body["items"]} == {
            "local-chat",
            "image-zero-local",
        }
        remote = await listing(client, "local=false")
        assert "local-chat" not in {item["name"] for item in remote["items"]}

    async def test_catalogue_hides_internal_and_groups_by_provider(
        self, client: httpx.AsyncClient, catalogue: dict[str, int]
    ) -> None:
        everything = await listing(client)
        assert "markitdown" in {item["name"] for item in everything["items"]}
        shown = await listing(client, "catalogue=true&kind=chat")
        names = [item["provider_name"] for item in shown["items"]]
        assert names == sorted(names, key=str.lower)
        ocr = await listing(client, "catalogue=true&kind=ocr")
        assert ocr["total"] == 0

    async def test_no_new_parameter_changes_the_old_answer(
        self, client: httpx.AsyncClient, catalogue: dict[str, int]
    ) -> None:
        body = await listing(client)
        assert body["total"] == 1 + 52 + 3 + 1 + 1 + 1 + 2 + 3 + 1


class TestCounts:
    async def test_counts_cover_the_whole_catalogue_not_the_page(
        self, client: httpx.AsyncClient, catalogue: dict[str, int]
    ) -> None:
        body = (await client.get("/api/admin/models?limit=5&kind=chat")).json()
        assert len(body["items"]) == 5
        counts = body["counts"]
        # chat: test-model + 52 + 3 unpriced + switched-off + orphan + local = 59
        assert counts["chat"] == {"total": 59, "needs_price": 3}
        assert counts["transcription"] == {"total": 2, "needs_price": 1}
        assert counts["image"] == {"total": 3, "needs_price": 1}
        # The deployment's own row is not a tab.
        assert "ocr" not in counts

    async def test_counts_ignore_kind_and_status_but_honour_search_and_local(
        self, client: httpx.AsyncClient, catalogue: dict[str, int]
    ) -> None:
        picked = await listing(client, "kind=image&status=active")
        assert picked["counts"]["chat"]["total"] == 59
        searched = await listing(client, "q=whisper")
        assert searched["counts"] == {"transcription": {"total": 2, "needs_price": 1}}
        local = await listing(client, "local=true")
        assert local["counts"] == {
            "chat": {"total": 1, "needs_price": 0},
            "image": {"total": 1, "needs_price": 0},
        }
