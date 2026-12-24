"""Text to speech through the gateway's metering pipeline."""

from __future__ import annotations

import io
import struct
import wave
from decimal import Decimal

import httpx
import pytest
from conftest import FakeUpstream, Seeded
from fastapi import FastAPI
from gateway.config import Settings, SpeechSettings
from gateway.model_status import has_rate_for_kind
from gateway.models import (
    ApiSurface,
    BillingMode,
    CostSource,
    FXRate,
    GroupModelAccess,
    LimitMetric,
    LimitRule,
    LimitScope,
    ModelDef,
    ModelKind,
    ModelPrice,
    Provider,
    UsageRecord,
)
from gateway.oidc import issue_session_token
from gateway.plugins import registry as plugin_registry
from gateway.plugins.kokoro import KokoroPlugin
from gateway.pricing import _kind_of, is_callable_entry, parse_catalogue
from gateway.types import utcnow
from gateway.upstream import UpstreamResponse
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_admin import as_user, make_admin
from test_embeddings import _ShoutyRedactor
from test_routing_policies import make_route


async def add_speech_model(
    session: AsyncSession,
    seeded: Seeded,
    *,
    name: str = "kokoro",
    grant: bool = True,
    plugin: str = "kokoro",
) -> ModelDef:
    await session.execute(
        update(Provider).where(Provider.id == seeded.provider.id).values(plugin=plugin)
    )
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
            "stream": False,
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
        assert response.json() == {
            "voices": [{"id": "af_heart", "name": "Heart"}],
            "default_voice": None,
        }
        assert fake_upstream.urls[-1].endswith("/audio/voices?model=kokoro-82m")

    @pytest.mark.parametrize(
        "overrides, expected",
        [
            ({"input": "  "}, "input"),
            ({"speed": 0}, "speed"),
            ({"speed": 5}, "speed"),
            ({"response_format": "docx"}, "response_format"),
            ({"voice": " "}, "voice"),
            ({"voice": "v" * 201}, "voice"),
            ({"stream": True}, "Streaming"),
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
        error = response.json()["error"]
        assert error["code"] == "wrong_model_kind"
        assert error["message"] == (
            f"{seeded.model.name!r} is a chat model. Use /v1/chat/completions, "
            "/v1/responses or /v1/messages for it."
        )

    async def test_a_speech_model_cannot_be_used_for_chat(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
    ) -> None:
        model = await add_speech_model(session, seeded)
        response = await client.post(
            "/v1/chat/completions",
            json={"model": model.name, "messages": [{"role": "user", "content": "hi"}]},
            headers=seeded.auth,
        )
        assert response.status_code == 400
        assert response.json()["error"]["message"] == (
            f"{model.name!r} is a speech model. Use /v1/audio/speech for it."
        )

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

    async def test_another_provider_type_gets_no_stream_field(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        model = await add_speech_model(session, seeded, plugin="generic")
        fake_upstream.set_raw(b"audio", status=200, content_type="audio/mpeg")

        response = await post_speech(client, seeded, model.name)

        assert response.status_code == 200, response.text
        assert "stream" not in fake_upstream.last_body

    @pytest.mark.parametrize("voice", [{}, {"voice": None}])
    async def test_no_voice_leaves_the_providers_default(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
        voice: dict[str, object],
    ) -> None:
        model = await add_speech_model(session, seeded)
        fake_upstream.set_raw(b"audio", status=200, content_type="audio/mpeg")

        response = await client.post(
            "/v1/audio/speech",
            json={"model": model.name, "input": "Hello", **voice},
            headers=seeded.auth,
        )

        assert response.status_code == 200, response.text
        assert "voice" not in fake_upstream.last_body

    async def test_instructions_are_screened_and_counted_like_the_input(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        model = await add_speech_model(session, seeded)
        app.state.redactor = _ShoutyRedactor()
        fake_upstream.set_raw(b"audio", status=200, content_type="audio/mpeg")
        text = "Read this aloud."
        style = "Sound like Mario Rossi, slowly and very warmly."

        response = await post_speech(client, seeded, model.name, input=text)
        assert response.status_code == 200, response.text
        alone = (await latest_record(session)).prompt_tokens
        response = await post_speech(client, seeded, model.name, input=text, instructions=style)
        assert response.status_code == 200, response.text

        assert fake_upstream.last_body["instructions"] == (
            "Sound like <PERSON_X>, slowly and very warmly."
        )
        assert fake_upstream.last_body["input"] == text
        assert (await latest_record(session)).prompt_tokens > alone

    async def test_undeclared_fields_are_not_forwarded(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        model = await add_speech_model(session, seeded)
        app.state.redactor = _ShoutyRedactor()
        fake_upstream.set_raw(b"audio", status=200, content_type="audio/mpeg")

        response = await post_speech(
            client,
            seeded,
            model.name,
            lang_code="a",
            prompt="Mario Rossi",
            normalization_options={"note": "Mario Rossi"},
        )

        assert response.status_code == 200, response.text
        assert set(fake_upstream.last_body) == {
            "model",
            "input",
            "voice",
            "speed",
            "response_format",
            "stream",
        }

    async def test_the_character_limit_covers_input_and_instructions_together(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        model = await add_speech_model(session, seeded)
        app.state.settings.speech.max_input_characters = 10

        response = await post_speech(
            client, seeded, model.name, input="123456", instructions="123456"
        )

        assert response.status_code == 400
        assert response.json()["error"]["code"] == "input_too_long"
        assert fake_upstream.bodies == []

    async def test_voices_from_any_server_have_one_shape(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        model = await add_speech_model(session, seeded)
        fake_upstream.set_json(
            {
                "voices": [
                    "af_bella",
                    {"id": "af_heart", "name": "Heart", "extra": 1},
                    {"id": "am_adam", "name": 7},
                    {"name": "no id"},
                    {"id": 3},
                    "",
                    None,
                ],
                "default_voice": "af_heart",
            }
        )

        response = await client.get(f"/v1/audio/voices?model={model.name}", headers=seeded.auth)

        assert response.status_code == 200, response.text
        assert response.json() == {
            "voices": [
                {"id": "af_bella", "name": None},
                {"id": "af_heart", "name": "Heart"},
                {"id": "am_adam", "name": None},
            ],
            "default_voice": "af_heart",
        }

    async def test_eden_voices_are_named_with_their_languages(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        """Eden AI's shape: the list under `data`, the default marked on the entry."""
        model = await add_speech_model(session, seeded, plugin="edenai")
        await session.execute(
            update(ModelDef).where(ModelDef.id == model.id).values(upstream_model="openai/tts-1")
        )
        await session.commit()
        fake_upstream.set_json(
            {
                "object": "list",
                "data": [
                    {"id": "Amy", "name": "Amy", "languages": ["en-GB"], "default": False},
                    {
                        "id": "0b1e",
                        "name": "Marie",
                        "languages": ["fr-FR", "en-US", "de-DE", "it-IT"],
                        "default": True,
                    },
                    {"id": "x1", "languages": ["es-ES"]},
                ],
            }
        )

        response = await client.get(f"/v1/audio/voices?model={model.name}", headers=seeded.auth)

        assert response.status_code == 200, response.text
        assert response.json() == {
            "voices": [
                {"id": "Amy", "name": "Amy (en-GB)"},
                {"id": "0b1e", "name": "Marie (fr-FR, en-US, de-DE, ...)"},
                {"id": "x1", "name": "x1 (es-ES)"},
            ],
            "default_voice": "0b1e",
        }
        assert fake_upstream.urls[-1].endswith("/audio/voices?model=openai%2Ftts-1")

    @pytest.mark.parametrize(
        "content_type, requested, extension",
        [
            ("audio/mpeg", "wav", "mp3"),
            ("audio/x-wav", "mp3", "wav"),
            ("audio/ogg; codecs=opus", "opus", "opus"),
            ("audio/flac", "mp3", "flac"),
            ("audio/aac", "mp3", "aac"),
            ("audio/L16; rate=24000", "pcm", "pcm"),
            ("application/octet-stream", "flac", "flac"),
        ],
    )
    async def test_the_filename_follows_what_came_back(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
        content_type: str,
        requested: str,
        extension: str,
    ) -> None:
        model = await add_speech_model(session, seeded)
        fake_upstream.set_raw(b"RIFF....WAVE", status=200, content_type=content_type)

        response = await post_speech(client, seeded, model.name, response_format=requested)

        assert response.status_code == 200, response.text
        assert response.headers["content-disposition"] == f'inline; filename="speech.{extension}"'

    @pytest.mark.parametrize("stated", [(0xFFFFFFFF, 0xFFFFFFFF), (0xFFFFFFFF, 4800), None])
    async def test_placeholder_wav_lengths_are_filled_in(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
        stated: tuple[int, int] | None,
    ) -> None:
        """Kokoro-FastAPI leaves 0xFFFFFFFF, and puts a LIST chunk before the data."""
        samples = b"\x01\x00" * 2400
        fmt = b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, 24000, 48000, 2, 16)
        note = b"LIST" + struct.pack("<I", 5) + b"INFOx\x00"
        total = 4 + len(fmt) + len(note) + 8 + len(samples)

        def wav(riff: int, data: int) -> bytes:
            head = b"RIFF" + struct.pack("<I", riff) + b"WAVE" + fmt + note
            return head + b"data" + struct.pack("<I", data) + samples

        correct = wav(total, len(samples))
        sent = correct if stated is None else wav(*stated)
        model = await add_speech_model(session, seeded)
        fake_upstream.set_raw(sent, status=200, content_type="audio/wav")

        response = await post_speech(client, seeded, model.name, response_format="wav")

        assert response.status_code == 200, response.text
        assert response.content == correct
        with wave.open(io.BytesIO(response.content)) as audio:
            assert audio.getnframes() == 2400

    @pytest.mark.parametrize(
        "content_type, requested",
        [("audio/wav", "mp3"), ("application/octet-stream", "wav")],
    )
    async def test_a_wav_without_a_header_is_a_bad_upstream_response(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
        content_type: str,
        requested: str,
    ) -> None:
        model = await add_speech_model(session, seeded)
        fake_upstream.set_raw(b"\x00\x01raw pcm", status=200, content_type=content_type)

        response = await post_speech(client, seeded, model.name, response_format=requested)

        assert response.status_code == 502, response.text
        assert response.json()["error"]["code"] == "invalid_audio_response"
        assert response.json()["error"]["message"] == (
            "The speech provider returned a WAV file that cannot be played. Choose another format."
        )
        assert (await latest_record(session)).status == "upstream_error"

    @pytest.mark.parametrize("status", [404, 405])
    async def test_a_provider_with_no_voice_list_has_no_voices(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
        status: int,
    ) -> None:
        model = await add_speech_model(session, seeded, plugin="generic")
        fake_upstream.set_json({"error": {"message": "no such route"}}, status=status)

        response = await client.get(f"/v1/audio/voices?model={model.name}", headers=seeded.auth)

        assert response.status_code == 200, response.text
        assert response.json() == {"voices": [], "default_voice": None}

    async def test_another_voice_list_error_is_passed_on(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        model = await add_speech_model(session, seeded)
        fake_upstream.set_json({"error": {"message": "down"}}, status=500)

        response = await client.get(f"/v1/audio/voices?model={model.name}", headers=seeded.auth)

        assert response.status_code == 500

    async def test_no_database_connection_is_held_while_the_provider_works(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        model = await add_speech_model(session, seeded)
        held: list[int] = []

        def responder(request: httpx.Request) -> httpx.Response:
            held.append(app.state.engine.sync_engine.pool.checkedout())
            if request.method == "GET":
                return httpx.Response(200, json={"voices": []})
            return httpx.Response(200, content=b"audio", headers={"content-type": "audio/mpeg"})

        fake_upstream._responder = responder
        # The test's own session must not be counted.
        await session.close()

        voices = await client.get(f"/v1/audio/voices?model={model.name}", headers=seeded.auth)
        speech = await post_speech(client, seeded, model.name)

        assert (voices.status_code, speech.status_code) == (200, 200)
        assert held == [0, 0]

    async def test_a_speech_model_is_created_and_edited_through_the_api(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        as_user(app, await make_admin(session_factory, seeded))
        created = await client.post(
            "/api/admin/models",
            json={
                "name": "tts",
                "upstream_model": "tts-1",
                "provider_id": str(seeded.provider.id),
                "kind": "speech",
            },
        )
        assert created.status_code == 201, created.text
        assert created.json()["kind"] == "speech"

        edited = await client.patch(
            f"/api/admin/models/{created.json()['id']}",
            json={"kind": "speech", "display_name": "Voice"},
        )
        assert edited.status_code == 200, edited.text
        assert (edited.json()["kind"], edited.json()["display_name"]) == ("speech", "Voice")

    async def test_a_model_can_be_imported_as_speech(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        as_user(app, await make_admin(session_factory, seeded))
        # The catalogue is read on the control-plane client, not the provider pool.
        app.state.control_http = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"data": [{"id": "tts-1"}]})
            )
        )

        response = await client.post(
            f"/api/admin/models/import?provider_id={seeded.provider.id}",
            json={
                "models": [
                    {
                        "upstream_model": "tts-1",
                        "kind": "speech",
                        "manual_price": {"input_per_mtok": "2", "currency": "EUR"},
                    }
                ]
            },
        )

        assert response.status_code == 201, response.text
        assert response.json()["results"][0]["imported"] is True, response.text
        imported = (
            await session.execute(select(ModelDef).where(ModelDef.upstream_model == "tts-1"))
        ).scalar_one()
        assert imported.kind is ModelKind.SPEECH

    @pytest.mark.parametrize(
        "mode, cost, source",
        [
            (BillingMode.OWN_PRICES, None, CostSource.OWN_PRICES),
            (BillingMode.PROVIDER_REPORTED, Decimal("0.000184"), CostSource.PROVIDER_REPORTED),
        ],
    )
    async def test_eden_reports_its_charge_and_who_served_in_headers(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
        mode: BillingMode,
        cost: Decimal | None,
        source: CostSource,
    ) -> None:
        model = await add_speech_model(session, seeded, plugin="edenai")
        await session.execute(
            update(Provider).where(Provider.id == seeded.provider.id).values(billing_mode=mode)
        )
        session.add(FXRate(base="USD", quote="EUR", rate=Decimal("0.5"), fetched_at=utcnow()))
        await session.commit()
        fake_upstream.set_raw(
            b"audio",
            status=200,
            content_type="audio/mpeg",
            headers={"x-edenai-cost": "0.000368", "x-edenai-provider": "bedrock"},
        )

        response = await post_speech(client, seeded, model.name)

        assert response.status_code == 200, response.text
        assert "x-edenai-cost" not in response.headers
        record = await latest_record(session)
        assert record.upstream_cost == Decimal("0.000368")
        assert record.upstream_cost_currency == "USD"
        assert record.upstream_provider == "bedrock"
        assert record.cost_source is source
        assert record.cost == (cost if cost is not None else record.computed_cost)

    async def test_characters_of_the_redacted_text_are_billed(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        """Counted on what is sent, spaces included, input and instructions."""
        model = await add_speech_model(session, seeded)
        await session.execute(
            update(ModelPrice)
            .where(ModelPrice.model_id == model.id)
            .values(input_per_mtok=Decimal("0"), per_mchar=Decimal("15"))
        )
        await session.commit()
        app.state.redactor = _ShoutyRedactor()
        fake_upstream.set_raw(b"audio", status=200, content_type="audio/mpeg")

        response = await post_speech(
            client, seeded, model.name, input="Read this aloud.", instructions="As Mario Rossi."
        )

        assert response.status_code == 200, response.text
        sent = fake_upstream.last_body
        characters = len(sent["input"]) + len(sent["instructions"])
        assert characters != len("Read this aloud.") + len("As Mario Rossi.")
        record = await latest_record(session)
        assert record.cost == Decimal(characters) * 15 / Decimal(1_000_000)
        assert record.computed_cost == record.cost

    async def test_a_cost_ceiling_reserves_the_characters(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        model = await add_speech_model(session, seeded)
        await session.execute(
            update(ModelPrice)
            .where(ModelPrice.model_id == model.id)
            .values(input_per_mtok=Decimal("0"), per_mchar=Decimal("1000000"))
        )
        session.add(
            LimitRule(
                scope=LimitScope.GROUP,
                scope_id=seeded.group.id,
                metric=LimitMetric.COST,
                window_seconds=86400,
                limit_value=Decimal("5"),
            )
        )
        await session.commit()

        # Ten characters at 1 EUR each.
        response = await post_speech(client, seeded, model.name, input="0123456789")

        assert response.status_code == 429, response.text
        assert fake_upstream.bodies == []

    @pytest.mark.parametrize(
        "per_mchar, input_rate, self_hosted, expected",
        [
            ("15", "0", False, True),
            (None, "2", False, True),
            (None, "0", False, False),
            (None, "0", True, True),
        ],
    )
    def test_a_speech_model_is_priced_by_either_rate(
        self, per_mchar: str | None, input_rate: str, self_hosted: bool, expected: bool
    ) -> None:
        price = ModelPrice(
            input_per_mtok=Decimal(input_rate),
            output_per_mtok=Decimal(0),
            per_mchar=None if per_mchar is None else Decimal(per_mchar),
            currency="EUR",
        )
        assert has_rate_for_kind(ModelKind.SPEECH, price, self_hosted=self_hosted) is expected

    async def test_a_per_character_price_can_be_typed_at_import_and_appended(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        as_user(app, await make_admin(session_factory, seeded))
        app.state.control_http = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"data": [{"id": "tts-1"}]})
            )
        )

        imported = await client.post(
            f"/api/admin/models/import?provider_id={seeded.provider.id}",
            json={
                "models": [
                    {
                        "upstream_model": "tts-1",
                        "kind": "speech",
                        "manual_price": {"per_mchar": "15", "currency": "EUR"},
                    }
                ]
            },
        )
        assert imported.json()["results"][0]["imported"] is True, imported.text
        models = (await client.get("/api/admin/models")).json()
        entry = next(m for m in models["items"] if m["upstream_model"] == "tts-1")
        assert Decimal(entry["current_price"]["per_mchar"]) == 15

        appended = await client.post(
            f"/api/admin/models/{entry['id']}/prices",
            json={"input_per_mtok": "0", "output_per_mtok": "0", "per_mchar": "30"},
        )
        assert appended.status_code == 201, appended.text
        assert Decimal(appended.json()["per_mchar"]) == 30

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

    @pytest.mark.asyncio
    async def test_listed_models_are_speech_models(self) -> None:
        # Kokoro-FastAPI v0.10.0 lists ids and nothing that says what they do.
        listing = {
            "object": "list",
            "data": [
                {"id": "tts-1", "object": "model", "owned_by": "kokoro"},
                {"id": "kokoro", "object": "model", "owned_by": "kokoro"},
            ],
        }
        transport = httpx.MockTransport(lambda _request: httpx.Response(200, json=listing))
        async with httpx.AsyncClient(transport=transport) as http:
            payload = await KokoroPlugin().fetch_catalogue(http, "http://kokoro/v1/models", None)
        assert [entry["id"] for entry in payload["data"]] == ["tts-1", "kokoro"]
        assert all(is_callable_entry(entry) for entry in payload["data"])
        assert {_kind_of(entry) for entry in payload["data"]} == {ModelKind.SPEECH}


async def sign_in(
    app: FastAPI,
    client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded: Seeded,
    *,
    admin: bool,
) -> None:
    """A real session cookie, as the browser holds after signing in."""
    user = await make_admin(session_factory, seeded, admin=admin)
    settings = app.state.settings
    client.cookies.set(
        settings.session_cookie_name,
        issue_session_token(
            user.id, secret=settings.session_secret.get_secret_value(), ttl_seconds=600
        ),
    )


class TestConsoleSpeech:
    """The console's Speech screen: a session cookie, no key, and `/v1`'s rules."""

    async def test_it_synthesizes_and_bills_the_admins_group(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        fake_upstream: FakeUpstream,
    ) -> None:
        model = await add_speech_model(session, seeded)
        await sign_in(app, client, session_factory, seeded, admin=True)

        listed = await client.get("/api/admin/speech/models")
        assert listed.status_code == 200, listed.text
        assert listed.json() == {"data": [{"id": model.name, "display_name": None}]}

        fake_upstream.set_json({"voices": ["af_heart"]})
        voices = await client.get(f"/api/admin/speech/voices?model={model.name}")
        assert voices.json() == {
            "voices": [{"id": "af_heart", "name": None}],
            "default_voice": None,
        }

        fake_upstream.set_raw(b"audio", status=200, content_type="audio/mpeg")
        response = await client.post("/api/admin/speech", json=speech_body(model.name))

        assert response.status_code == 200, response.text
        assert response.content == b"audio"
        record = await latest_record(session)
        assert record.api_surface is ApiSurface.SPEECH
        assert record.status == "completed"
        assert record.user_id == seeded.user.id
        assert record.group_id == seeded.group.id
        assert record.api_key_id is None
        assert record.cost > 0

    async def test_v1_still_takes_no_session_cookie(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        model = await add_speech_model(session, seeded)
        await sign_in(app, client, session_factory, seeded, admin=True)

        response = await client.post("/v1/audio/speech", json=speech_body(model.name))

        assert response.status_code == 401

    @pytest.mark.parametrize("signed_in, status", [(False, 401), (True, 403)])
    async def test_only_an_administrator_may(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        fake_upstream: FakeUpstream,
        signed_in: bool,
        status: int,
    ) -> None:
        model = await add_speech_model(session, seeded)
        if signed_in:
            await sign_in(app, client, session_factory, seeded, admin=False)

        answers = [
            await client.get("/api/admin/speech/models"),
            await client.get(f"/api/admin/speech/voices?model={model.name}"),
            await client.post("/api/admin/speech", json=speech_body(model.name)),
        ]

        assert [a.status_code for a in answers] == [status] * 3
        assert fake_upstream.bodies == []

    async def test_an_ungranted_model_is_refused(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        fake_upstream: FakeUpstream,
    ) -> None:
        model = await add_speech_model(session, seeded, name="private", grant=False)
        await sign_in(app, client, session_factory, seeded, admin=True)

        assert (await client.get("/api/admin/speech/models")).json() == {"data": []}
        voices = await client.get(f"/api/admin/speech/voices?model={model.name}")
        response = await client.post("/api/admin/speech", json=speech_body(model.name))

        assert (voices.status_code, response.status_code) == (404, 404)
        assert fake_upstream.bodies == []
        assert (await session.execute(select(UsageRecord))).first() is None


@pytest.mark.parametrize(
    "tags, kind",
    [
        (["speech"], ModelKind.SPEECH),
        (["TTS"], ModelKind.SPEECH),
        (["speech", "transcription"], ModelKind.TRANSCRIPTION),
        (["speech", "STT"], ModelKind.TRANSCRIPTION),
    ],
)
def test_transcription_tags_win_over_speech_tags(tags: list[str], kind: ModelKind) -> None:
    assert _kind_of({"id": "model", "tags": tags}) is kind


class TestUnpricedSpeech:
    """A speech model with no rate on a paid provider must not be served free."""

    @staticmethod
    async def _model(
        session: AsyncSession,
        seeded: Seeded,
        *,
        plugin: str,
        mode: BillingMode = BillingMode.OWN_PRICES,
        row: bool = True,
    ) -> ModelDef:
        model = await add_speech_model(session, seeded, plugin=plugin)
        await session.execute(
            update(Provider).where(Provider.id == seeded.provider.id).values(billing_mode=mode)
        )
        if row:
            await session.execute(
                update(ModelPrice)
                .where(ModelPrice.model_id == model.id)
                .values(input_per_mtok=Decimal("0"), per_mchar=None)
            )
        else:
            await session.execute(delete(ModelPrice).where(ModelPrice.model_id == model.id))
        await session.commit()
        return model

    @pytest.mark.parametrize(
        "plugin, mode, row",
        [
            ("cortecs", BillingMode.OWN_PRICES, True),
            ("cortecs", BillingMode.PROVIDER_REPORTED, True),
            # Another Pystino: an audio reply carries no charge to bill from.
            ("pystino", BillingMode.PROVIDER_REPORTED, True),
            ("pystino", BillingMode.PROVIDER_REPORTED, False),
        ],
    )
    async def test_it_is_refused_before_the_provider(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
        plugin: str,
        mode: BillingMode,
        row: bool,
    ) -> None:
        model = await self._model(session, seeded, plugin=plugin, mode=mode, row=row)

        response = await post_speech(client, seeded, model.name)

        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == "no_speech_price"
        assert fake_upstream.bodies == []
        assert (await session.execute(select(UsageRecord))).first() is None

    @pytest.mark.parametrize(
        "plugin, mode, row",
        [
            # The administrator's own machine: zero is the true price.
            ("kokoro", BillingMode.OWN_PRICES, True),
            # Eden AI states its charge in a header, so there is one to bill.
            ("edenai", BillingMode.PROVIDER_REPORTED, True),
            # No price row at all stays unmetered by cost, as for every kind.
            ("cortecs", BillingMode.OWN_PRICES, False),
        ],
    )
    async def test_it_is_still_served_where_zero_is_right(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
        plugin: str,
        mode: BillingMode,
        row: bool,
    ) -> None:
        model = await self._model(session, seeded, plugin=plugin, mode=mode, row=row)
        fake_upstream.set_raw(b"audio", status=200, content_type="audio/mpeg")

        response = await post_speech(client, seeded, model.name)

        assert response.status_code == 200, response.text

    async def test_an_output_rate_alone_is_not_a_price(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
    ) -> None:
        # Audio output is never counted, so this row would charge nothing.
        model = await self._model(
            session, seeded, plugin="cortecs", mode=BillingMode.OWN_PRICES, row=True
        )
        await session.execute(
            update(ModelPrice)
            .where(ModelPrice.model_id == model.id)
            .values(output_per_mtok=Decimal("12"))
        )
        await session.commit()

        response = await post_speech(client, seeded, model.name)

        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == "no_speech_price"

    async def test_an_alias_target_is_checked(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        fake_upstream: FakeUpstream,
    ) -> None:
        await session.execute(
            update(Provider).where(Provider.id == seeded.provider.id).values(plugin="cortecs")
        )
        await session.commit()
        await make_route(
            session_factory,
            seeded,
            ("voice-a", 1),
            kind=ModelKind.SPEECH,
            prices={"voice-a": ("0", "0")},
        )

        response = await post_speech(client, seeded, "routed")

        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == "no_speech_price"
        assert fake_upstream.bodies == []

    async def test_a_model_through_another_pystino_needs_a_typed_price(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        model = await self._model(
            session, seeded, plugin="pystino", mode=BillingMode.PROVIDER_REPORTED, row=False
        )
        as_user(app, await make_admin(session_factory, seeded))

        listed = (await client.get("/api/admin/models?status=needs_price")).json()["items"]
        assert str(model.id) in [entry["id"] for entry in listed]

        app.state.control_http = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200, json={"data": [{"id": "tts-1", "task": "text-to-speech"}]}
                )
            )
        )
        found = await client.get(f"/api/admin/models/discover?provider_id={seeded.provider.id}")
        assert found.status_code == 200, found.text
        offered = next(m for m in found.json()["available"] if m["upstream_model"] == "tts-1")
        assert offered["price_source"] is None
        assert offered["blocked_reason"]
        imported = await client.post(
            f"/api/admin/models/import?provider_id={seeded.provider.id}",
            json={"models": [{"upstream_model": "tts-1"}]},
        )
        assert imported.json()["results"][0]["imported"] is False, imported.text


@pytest.mark.parametrize(
    "entry, kind",
    [
        ({"output_modalities": ["text"]}, ModelKind.CHAT),
        ({"input_modalities": ["text"], "output_modalities": ["audio", "text"]}, ModelKind.CHAT),
        ({"input_modalities": ["audio", "text"]}, ModelKind.CHAT),
        ({"input_modalities": ["text"], "output_modalities": ["audio"]}, ModelKind.SPEECH),
        ({}, ModelKind.SPEECH),
    ],
)
def test_the_bare_speech_tag_yields_to_the_modalities(
    entry: dict[str, object], kind: ModelKind
) -> None:
    assert _kind_of({"id": "model", "tags": ["speech"], **entry}) is kind
    # The unambiguous tags do not yield.
    assert _kind_of({"id": "model", "tags": ["tts"], **entry}) is ModelKind.SPEECH


@pytest.mark.parametrize(
    "extra, priced",
    [
        ({"completion": "12"}, False),
        ({"completion": "12", "per_mchar": "15"}, True),
        ({"completion": "0"}, True),
    ],
)
def test_a_speech_entry_billing_audio_output_is_unpriced(
    extra: dict[str, str], priced: bool
) -> None:
    prices, unparsable = parse_catalogue(
        {
            "data": [
                {"id": "v", "tags": ["tts"], "pricing": {"prompt": "1", "currency": "EUR", **extra}}
            ]
        }
    )
    assert [p.model_id for p in prices] == (["v"] if priced else [])
    assert unparsable == ([] if priced else ["v"])


@pytest.mark.parametrize("name", ["MAX_INPUT_CHARACTERS", "TIMEOUT_SECONDS"])
def test_an_empty_setting_means_the_default(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv(f"GATEWAY_SPEECH__{name}", "")
    assert Settings().speech == SpeechSettings()
