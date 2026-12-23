"""Kokoro-compatible speech synthesis through the gateway's metering pipeline."""

from __future__ import annotations

from decimal import Decimal

import httpx
import pytest
from conftest import FakeUpstream, Seeded
from gateway.models import (
    ApiSurface,
    GroupModelAccess,
    ModelDef,
    ModelKind,
    ModelPrice,
    UsageRecord,
)
from gateway.plugins import registry as plugin_registry
from gateway.plugins.kokoro import KokoroPlugin
from gateway.upstream import UpstreamResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


async def add_speech_model(
    session: AsyncSession,
    seeded: Seeded,
    *,
    name: str = "kokoro",
    grant: bool = True,
) -> ModelDef:
    seeded.provider.plugin = "kokoro"
    model = ModelDef(
        name=name,
        upstream_model="kokoro-82m",
        provider_id=seeded.provider.id,
        kind=ModelKind.SPEECH,
        input_modalities=["text"],
        output_modalities=["audio"],
    )
    session.add(model)
    await session.flush()
    session.add(
        ModelPrice(
            model_id=model.id,
            input_per_mtok=Decimal("2"),
            output_per_mtok=Decimal("0"),
            currency="EUR",
        )
    )
    if grant:
        session.add(GroupModelAccess(group_id=seeded.group.id, model_id=model.id))
    await session.commit()
    return model


async def latest_record(session: AsyncSession) -> UsageRecord:
    return (
        (
            await session.execute(
                select(UsageRecord).order_by(UsageRecord.created_at.desc()).limit(1)
            )
        )
        .scalars()
        .one()
    )


def speech_body(model: str, **overrides: object) -> dict[str, object]:
    return {
        "model": model,
        "input": "Hello from Kokoro",
        "voice": "af_heart",
        "speed": 1.25,
        "response_format": "mp3",
        **overrides,
    }


async def post_speech(
    client: httpx.AsyncClient,
    seeded: Seeded,
    model: str,
    **overrides: object,
) -> httpx.Response:
    return await client.post(
        "/v1/audio/speech",
        json=speech_body(model, **overrides),
        headers=seeded.auth,
    )


class TestSpeech:
    async def test_audio_is_forwarded_and_settled_as_speech(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        model = await add_speech_model(session, seeded)
        fake_upstream.set_raw(b"mp3 audio bytes", status=200, content_type="audio/mpeg")

        response = await post_speech(client, seeded, model.name)

        assert response.status_code == 200, response.text
        assert response.content == b"mp3 audio bytes"
        assert response.headers["content-type"].startswith("audio/mpeg")
        assert "speech.mp3" in response.headers["content-disposition"]
        assert fake_upstream.urls[-1].endswith("/audio/speech")
        assert fake_upstream.last_body == {
            "model": "kokoro-82m",
            "input": "Hello from Kokoro",
            "voice": "af_heart",
            "speed": 1.25,
            "response_format": "mp3",
        }
        assert fake_upstream.headers[-1]["accept"] == "audio/*"
        record = await latest_record(session)
        assert record.api_surface is ApiSurface.SPEECH
        assert record.total_tokens > 0
        assert record.cost > 0

    async def test_voices_are_read_for_the_selected_model(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        model = await add_speech_model(session, seeded)
        fake_upstream.set_json({"voices": [{"id": "af_heart", "name": "Heart"}]})

        response = await client.get(f"/v1/audio/voices?model={model.name}", headers=seeded.auth)

        assert response.status_code == 200, response.text
        assert response.json() == {"voices": [{"id": "af_heart", "name": "Heart"}]}
        assert fake_upstream.urls[-1].endswith("/audio/voices")

    @pytest.mark.parametrize(
        "overrides, expected",
        [
            ({"input": "  "}, "input"),
            ({"speed": 0}, "speed"),
            ({"speed": 5}, "speed"),
            ({"response_format": "docx"}, "response_format"),
            ({"voice": " "}, "voice"),
        ],
    )
    async def test_invalid_fields_are_refused_before_the_provider(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
        overrides: dict[str, object],
        expected: str,
    ) -> None:
        model = await add_speech_model(session, seeded)
        response = await post_speech(client, seeded, model.name, **overrides)
        assert response.status_code == 400
        assert expected in response.text
        assert fake_upstream.bodies == []
        assert (await session.execute(select(UsageRecord))).first() is None

    async def test_a_chat_model_cannot_be_used_for_speech(
        self, client: httpx.AsyncClient, seeded: Seeded
    ) -> None:
        response = await post_speech(client, seeded, seeded.model.name)
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "wrong_model_kind"
        assert "/v1/audio/speech" in response.text

    async def test_an_ungranted_model_is_invisible(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        model = await add_speech_model(session, seeded, name="private", grant=False)
        response = await post_speech(client, seeded, model.name)
        assert response.status_code == 404
        assert fake_upstream.bodies == []

    async def test_a_successful_non_audio_reply_is_a_bad_upstream_response(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        model = await add_speech_model(session, seeded)
        fake_upstream.set_json({"error": "not audio"}, status=200)
        response = await post_speech(client, seeded, model.name)
        assert response.status_code == 502
        assert (await latest_record(session)).status == "upstream_error"

    def test_kokoro_is_a_registered_provider_type(self) -> None:
        plugin = plugin_registry.resolve("kokoro")
        assert plugin.name == "kokoro"
        assert plugin.label == "Kokoro"
        assert plugin.requires_api_key is False

    @pytest.mark.asyncio
    async def test_probe_uses_the_voices_endpoint(self) -> None:
        class Upstream:
            base_url = "http://kokoro/v1"

            async def get_json(self, path: str) -> UpstreamResponse:
                assert path == "/audio/voices"
                return UpstreamResponse(
                    status_code=200,
                    payload={"voices": [{"id": "af_heart"}, "am_michael"]},
                    raw=b"{}",
                )

        result = await KokoroPlugin().probe(Upstream(), None)
        assert result.ok is True
        assert result.sample == ("af_heart", "am_michael")
