"""``thinking_field``: earlier thinking sent under the name a provider reads.

A client replays a model's thinking under whatever name it received it
(``reasoning_content``, ``reasoning``, ``reasoning_text``); a provider may read
only one of them. The names are the ones redaction screens, so moving a text
between them can never carry it past redaction.
"""

from __future__ import annotations

import textwrap
from pathlib import Path
from typing import Any, get_args

import httpx
import orjson
import pytest
from conftest import FakeUpstream, Seeded
from fastapi import FastAPI
from gateway.catalogue import CatalogueError, ThinkingField, load_catalogue
from gateway.models import ModelDef, Provider
from gateway.protocols import REASONING_FIELDS
from gateway.redaction import http as redaction_http
from gateway.secrets import SecretBox
from helpers import completion_body
from sqlalchemy import select, update
from test_byok import Member, add_member, chat, fake_dns, own
from test_redaction_restore_surfaces import CF, delta_chunk, frames, install
from test_routing_policies import COMPLETION, ERROR, make_route

__all__ = ["fake_dns"]


def link_catalogue(app: FastAPI, tmp_path: Path) -> None:
    (tmp_path / "t.yaml").write_text(
        textwrap.dedent(
            """
            providers:
              - id: thinks
                name: Thinks
                plugin: openai
                thinking_field: reasoning
              - id: plain
                name: Plain
                plugin: openai
            """
        )
    )
    app.state.catalogue = load_catalogue(builtin_dir=tmp_path)


async def link(session_factory: Any, provider_id: Any, catalogue_id: str, **values: Any) -> None:
    async with session_factory() as db:
        await db.execute(
            update(Provider)
            .where(Provider.id == provider_id)
            .values(catalogue_id=catalogue_id, **values)
        )
        await db.commit()


def history(**thought: Any) -> list[dict[str, Any]]:
    return [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello", **thought},
        {"role": "user", "content": "again"},
    ]


async def ask(
    client: httpx.AsyncClient,
    seeded: Seeded,
    messages: list[dict[str, Any]],
    model: str | None = None,
    **extra: Any,
) -> httpx.Response:
    body = {"model": model or seeded.model.name, "messages": messages, **extra}
    response = await client.post("/v1/chat/completions", json=body, headers=seeded.auth)
    assert response.status_code == 200, response.text
    return response


@pytest.fixture
async def thinks(app: FastAPI, seeded: Seeded, session_factory: Any, tmp_path: Path) -> None:
    link_catalogue(app, tmp_path)
    await link(session_factory, seeded.provider.id, "thinks")


class TestTheRename:
    @pytest.mark.parametrize("name", ["reasoning_content", "reasoning_text"])
    async def test_it_moves_to_the_providers_name(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        fake_upstream: FakeUpstream,
        thinks: None,
        name: str,
    ) -> None:
        fake_upstream.set_json(completion_body("ok"))
        await ask(client, seeded, history(**{name: "because"}))
        assert fake_upstream.last_body["messages"] == history(reasoning="because")

    async def test_it_moves_when_streaming(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        fake_upstream: FakeUpstream,
        thinks: None,
    ) -> None:
        fake_upstream.set_stream(frames([delta_chunk({"content": "ok"}, "stop")]))
        await ask(client, seeded, history(reasoning_content="because"), stream=True)
        assert fake_upstream.last_body["messages"] == history(reasoning="because")

    @pytest.mark.parametrize("empty", [None, ""])
    async def test_an_empty_target_is_filled(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        fake_upstream: FakeUpstream,
        thinks: None,
        empty: str | None,
    ) -> None:
        fake_upstream.set_json(completion_body("ok"))
        await ask(client, seeded, history(reasoning=empty, reasoning_content="because"))
        assert fake_upstream.last_body["messages"] == history(reasoning="because")

    async def test_a_target_with_text_leaves_the_message_alone(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        fake_upstream: FakeUpstream,
        thinks: None,
    ) -> None:
        fake_upstream.set_json(completion_body("ok"))
        sent = history(reasoning="mine", reasoning_content="other")
        await ask(client, seeded, sent)
        assert fake_upstream.last_body["messages"] == sent

    async def test_only_assistant_messages_change(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        fake_upstream: FakeUpstream,
        thinks: None,
    ) -> None:
        fake_upstream.set_json(completion_body("ok"))
        sent = [{"role": "user", "content": "hi", "reasoning_content": "typed"}]
        await ask(client, seeded, sent)
        assert fake_upstream.last_body["messages"] == sent

    async def test_without_the_field_nothing_changes(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        fake_upstream: FakeUpstream,
        session_factory: Any,
        tmp_path: Path,
    ) -> None:
        link_catalogue(app, tmp_path)
        await link(session_factory, seeded.provider.id, "plain")
        fake_upstream.set_json(completion_body("ok"))
        sent = history(reasoning_content="because", reasoning="")
        await ask(client, seeded, sent)
        assert fake_upstream.last_body["messages"] == sent

    @pytest.mark.parametrize("plugin", ["mistral", "anthropic"])
    async def test_a_row_of_a_type_that_writes_thinking_itself_is_left_alone(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        fake_upstream: FakeUpstream,
        session_factory: Any,
        thinks: None,
        plugin: str,
    ) -> None:
        await link(session_factory, seeded.provider.id, "thinks", plugin=plugin)
        fake_upstream.set_json(
            completion_body("ok")
            if plugin == "mistral"
            else {
                "id": "m",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "text", "text": "ok"}],
                "usage": {"input_tokens": 1, "output_tokens": 1},
            }
        )
        await ask(client, seeded, history(reasoning_content="because"))
        assert '"reasoning":' not in orjson.dumps(fake_upstream.last_body).decode()

    async def test_the_screened_text_is_what_moves(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        fake_upstream: FakeUpstream,
        thinks: None,
    ) -> None:
        install(app)
        fake_upstream.set_json(completion_body("ok"))
        await ask(client, seeded, history(reasoning_content=f"the code is {CF}"))
        # Redaction adds a note of its own ahead of the conversation.
        (message,) = [m for m in fake_upstream.last_body["messages"] if m["role"] == "assistant"]
        assert CF not in orjson.dumps(fake_upstream.last_body).decode()
        assert message["reasoning"].startswith("the code is <IT_FISCAL_CODE_")
        assert "reasoning_content" not in message

    async def test_a_private_provider_linked_to_the_entry_gets_it(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        fake_upstream: FakeUpstream,
        session_factory: Any,
        tmp_path: Path,
    ) -> None:
        link_catalogue(app, tmp_path)
        alice: Member = await add_member(session_factory, "alice")
        mine = await own(app, client, session_factory, alice)
        async with session_factory() as db:
            row = (
                await db.execute(select(ModelDef).where(ModelDef.name == mine.model["name"]))
            ).scalar_one()
            provider_id = row.provider_id
        await link(session_factory, provider_id, "thinks")
        fake_upstream.set_json(completion_body("ok"))
        response = await chat(
            client, alice, "my/mine", messages=history(reasoning_content="because")
        )
        assert response.status_code == 200, response.text
        assert fake_upstream.last_body["messages"] == history(reasoning="because")


class TestFallback:
    @pytest.mark.parametrize("first_has_it", [True, False])
    async def test_each_attempt_uses_its_own_providers_name(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
        seeded: Seeded,
        fake_upstream: FakeUpstream,
        session_factory: Any,
        tmp_path: Path,
        first_has_it: bool,
    ) -> None:
        link_catalogue(app, tmp_path)
        bodies: dict[str, Any] = {}

        def respond(request: httpx.Request) -> httpx.Response:
            body = orjson.loads(request.content)
            bodies[body["model"]] = body["messages"]
            if body["model"] == "up-t-a":
                return httpx.Response(503, json=ERROR)
            return httpx.Response(200, json=COMPLETION)

        fake_upstream._responder = respond
        await make_route(session_factory, seeded, ("t-a", 1), ("t-b", 1))
        first, second = ("thinks", "plain") if first_has_it else ("plain", "thinks")
        await link(session_factory, seeded.provider.id, first)
        async with session_factory() as db:
            other = Provider(
                name="second",
                base_url="http://second.test/v1",
                catalogue_id=second,
                api_key_encrypted=SecretBox(["test-encryption-key-not-for-production"]).encrypt(
                    "k"
                ),
            )
            db.add(other)
            await db.flush()
            await db.execute(
                update(ModelDef).where(ModelDef.name == "t-b").values(provider_id=other.id)
            )
            await db.commit()

        sent = history(reasoning_content="because")
        await ask(client, seeded, sent, model="routed")
        moved = history(reasoning="because")
        assert bodies["up-t-a"] == (moved if first_has_it else sent)
        assert bodies["up-t-b"] == (sent if first_has_it else moved)


class TestTheFile:
    def _load(self, tmp_path: Path, body: str) -> Any:
        (tmp_path / "t.yaml").write_text(body)
        return load_catalogue(builtin_dir=tmp_path)

    @pytest.mark.parametrize(
        ("body", "message"),
        [
            ("{id: p, name: P, plugin: openai, thinking_field: thoughts}", "thinking_field"),
            ("{id: p, name: P, plugin: anthropic, thinking_field: reasoning}", "thinking itself"),
            ("{id: p, name: P, plugin: mistral, thinking_field: reasoning}", "thinking itself"),
        ],
    )
    def test_refused_at_load(self, tmp_path: Path, body: str, message: str) -> None:
        with pytest.raises(CatalogueError, match=message):
            self._load(tmp_path, f"providers: [{body}]")

    def test_an_override_sets_and_clears_it_with_its_origin(self, tmp_path: Path) -> None:
        builtin, overrides = tmp_path / "b", tmp_path / "o"
        builtin.mkdir()
        overrides.mkdir()
        (builtin / "a.yaml").write_text(
            "providers: [{id: p, name: P, plugin: openai, thinking_field: reasoning_text},"
            " {id: q, name: Q, plugin: openai, thinking_field: reasoning}]"
        )
        (overrides / "o.yaml").write_text(
            "providers: [{id: p, thinking_field: reasoning}, {id: q, thinking_field: null}]"
        )
        catalogue = load_catalogue(builtin_dir=builtin, override_dir=overrides)
        p, q = catalogue.entries["p"], catalogue.entries["q"]
        assert (p.thinking_field, q.thinking_field) == ("reasoning", None)
        assert p.origins["thinking_field"].layer == "override"

    def test_the_names_are_the_ones_redaction_screens(self) -> None:
        assert set(get_args(ThinkingField)) == set(REASONING_FIELDS)
        screened = {name for name in redaction_http._MESSAGE if name.startswith("reasoning")}
        assert screened == set(REASONING_FIELDS)
        assert all(redaction_http._MESSAGE[n] is redaction_http._TEXT for n in REASONING_FIELDS)


@pytest.mark.parametrize("catalogue_id", ["plain", "thinks"])
async def test_a_linked_provider_whose_plugin_is_gone_still_chats(
    app: FastAPI,
    client: httpx.AsyncClient,
    seeded: Seeded,
    fake_upstream: FakeUpstream,
    session_factory: Any,
    tmp_path: Path,
    catalogue_id: str,
) -> None:
    link_catalogue(app, tmp_path)
    await link(session_factory, seeded.provider.id, catalogue_id, plugin="gone_plugin")
    fake_upstream.set_json(completion_body("ok"))
    await ask(client, seeded, history(reasoning_content="because"))
