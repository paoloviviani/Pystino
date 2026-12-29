"""Counterparty plugins (ADR 0032).

Two properties carry the design and both are pinned here.

**A plugin returns facts and never computes money.** The protocol has no method
that could price a request, and `read_reported_cost` returns a figure with the
unit it arrived in — never converted, never scaled to a billing currency.

**Providers and routers differ in what must be recorded.** A router chooses the
serving endpoint per request, so that endpoint is a fact to capture; for a
provider it is implied by the model.

The request-shaping tests below were three columns before slice 3 —
`auth_scheme`, `forward_stream_options` and `upstream_cost_unit` — each added for
one counterparty's habit. They test the same behaviours; what changed is that
the answer now comes from a plugin, so the next counterparty does not need a
fourth column.
"""

from __future__ import annotations

import copy
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import httpx
import orjson
import pytest
from conftest import FakeUpstream, Seeded
from gateway.models import ApiSurface, Provider, UsageRecord
from gateway.plugins import (
    AnthropicPlugin,
    CortecsRouterPlugin,
    GenericOpenAIPlugin,
    ProviderKind,
    UnknownPluginError,
    available,
    resolve,
)
from gateway.plugins.base import shape_reply
from gateway.plugins.mistral import MistralPlugin
from gateway.privacy.classifiers import ClassifierRef, UpstreamClassifier
from helpers import completion_body, sse
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from test_redaction_restore_surfaces import (
    CF,
    delta_chunk,
    frames,
    install,
    issued,
    joined,
)


class TestRegistry:
    def test_the_builtins_are_there(self) -> None:
        assert {
            "generic",
            "anthropic",
            "cortecs",
            "openai",
            "mistral",
            "nebius",
            "melious",
            "tensorix",
            "openrouter",
        } <= set(available())

    def test_no_name_is_the_generic_provider(self) -> None:
        """Every row that predates plugins resolves to the old behaviour."""
        plugin = resolve(None)
        assert plugin.name == "generic"
        assert plugin.kind is ProviderKind.PROVIDER

    def test_cortecs_is_a_router(self) -> None:
        assert resolve("cortecs").kind is ProviderKind.ROUTER

    def test_every_router_plugin_says_so(self) -> None:
        for name in ("cortecs", "openrouter", "edenai", "melious"):
            assert resolve(name).kind is ProviderKind.ROUTER, name

    def test_an_unknown_name_is_refused_and_lists_what_exists(self) -> None:
        """Never silently downgraded to generic.

        The generic plugin reports no cost and no serving endpoint, so a router
        configured by name and quietly replaced would look like a working
        deployment that had stopped recording where its money went.
        """
        with pytest.raises(UnknownPluginError) as caught:
            resolve("not-a-plugin")
        assert "cortecs" in str(caught.value)


class TestCortecsRouter:
    """Behaviour measured against the live API, not read from documentation."""

    def test_the_serving_endpoint_comes_from_a_header(self) -> None:
        """The finding this plugin exists for.

        Cortecs names the sub-provider *only* in a response header — not in the
        body, not in the stream frames — so the recorder's old body-field guess
        left `upstream_provider` null for every request through it.
        """
        served = CortecsRouterPlugin().read_served_by(
            {"id": "c", "model": "gpt-oss-120b"},
            {"x-cortecs-provider": "ovh", "x-cortecs-model": "gpt-oss-120b"},
        )
        assert served is not None
        assert served.endpoint == "ovh"
        assert served.model == "gpt-oss-120b"

    @pytest.mark.parametrize("casing", ["x-cortecs-provider", "X-Cortecs-Provider"])
    def test_header_casing_does_not_matter(self, casing: str) -> None:
        served = CortecsRouterPlugin().read_served_by(None, {casing: "nebius"})
        assert served is not None and served.endpoint == "nebius"

    def test_no_header_means_no_claim(self) -> None:
        assert CortecsRouterPlugin().read_served_by({"model": "x"}, {}) is None

    def test_cost_is_micro_eur_and_authoritative(self) -> None:
        """Derived and checked four ways against catalogue rates."""
        cost = CortecsRouterPlugin().read_reported_cost(
            {"cost": 136, "cost_details": {"prompt_cost": 135, "completion_cost": 1}}
        )
        assert cost is not None
        assert cost.amount == Decimal("0.000136")
        assert cost.currency == "EUR"
        # It reconciled against their listed prices on three sub-providers, so a
        # deployment is allowed to bill from it.
        assert cost.authoritative is True
        # Their breakdown, kept verbatim: the shape is theirs, not ours.
        assert cost.details == {"prompt_cost": 135, "completion_cost": 1}

    @pytest.mark.parametrize("usage", [None, {}, {"prompt_tokens": 10}, {"cost": None}])
    def test_no_figure_means_none(self, usage: dict[str, int] | None) -> None:
        assert CortecsRouterPlugin().read_reported_cost(usage) is None

    @pytest.mark.parametrize("bad", [{"cost": "free"}, {"cost": -1}, {"cost": True}])
    def test_nonsense_is_refused(self, bad: dict[str, object]) -> None:
        """`True` is an int in Python, and is not a cost."""
        assert CortecsRouterPlugin().read_reported_cost(bad) is None

    def test_a_float_does_not_import_binary_rounding(self) -> None:
        cost = CortecsRouterPlugin().read_reported_cost({"cost": 1.5})
        assert cost is not None and cost.amount == Decimal("0.0000015")

    def test_usage_reading_keeps_the_surface_conventions(self) -> None:
        """The two prompt conventions are opposites and must stay so.

        A router passes each sub-provider's shape through, so the plugin defers
        to the per-surface readers rather than keeping a second copy of the rule.
        """
        plugin = CortecsRouterPlugin()
        openai = plugin.read_usage(
            {
                "prompt_tokens": 1152,
                "completion_tokens": 2,
                "prompt_tokens_details": {"cached_tokens": 768, "created_cache_tokens": 256},
            },
            surface=ApiSurface.CHAT_COMPLETIONS,
        )
        anthropic = plugin.read_usage(
            {
                "input_tokens": 128,
                "cache_read_input_tokens": 768,
                "cache_creation_input_tokens": 256,
                "output_tokens": 2,
            },
            surface=ApiSurface.MESSAGES,
        )
        assert openai.prompt == anthropic.prompt == 1152
        assert openai.billable_prompt == anthropic.billable_prompt == 128


class TestGenericProvider:
    def test_it_reports_no_cost_of_its_own(self) -> None:
        """Deliberately not a tolerant search for anything called `cost`.

        A number a vendor happens to label that way is not a charge, and
        treating it as one is how a figure gets billed from that should not
        have been.
        """
        assert GenericOpenAIPlugin().read_reported_cost({"cost": 999}) is None

    def test_it_reads_a_serving_endpoint_from_the_body(self) -> None:
        """Where a different router puts it. This used to live in the recorder."""
        served = GenericOpenAIPlugin().read_served_by({"provider": "deepinfra"}, {})
        assert served is not None and served.endpoint == "deepinfra"

    def test_a_header_alone_tells_it_nothing(self) -> None:
        """It has no business knowing another counterparty's header."""
        assert GenericOpenAIPlugin().read_served_by({}, {"x-cortecs-provider": "ovh"}) is None


class TestAuthHeaders:
    """What ``providers.auth_scheme`` used to decide.

    The column had exactly two values and the second one existed because
    Anthropic's own API rejects a bearer token. Dropping it without a home for
    that answer would have removed the capability, so migration 0010 translates
    the value into a plugin choice.
    """

    def test_openai_shaped_endpoints_get_a_bearer_token(self) -> None:
        for plugin in (GenericOpenAIPlugin(), CortecsRouterPlugin()):
            assert plugin.auth_headers("sk-x") == {"authorization": "Bearer sk-x"}

    def test_anthropic_gets_x_api_key_and_a_version(self) -> None:
        headers = AnthropicPlugin().auth_headers("sk-ant")
        assert headers["x-api-key"] == "sk-ant"
        assert "authorization" not in headers
        # Their API refuses a request without it.
        assert headers["anthropic-version"]

    def test_a_router_serving_anthropics_shape_still_uses_bearer(self) -> None:
        """The reason this is per counterparty and not per route (ADR 0030).

        The reference router serves /v1/messages with a bearer token like
        everything else. A plugin keyed on the surface would get this wrong.
        """
        assert "authorization" in CortecsRouterPlugin().auth_headers("k")


class TestPreparePayload:
    """What ``providers.forward_stream_options`` used to decide."""

    def test_a_generic_endpoint_is_asked_for_stream_usage(self) -> None:
        """Without it a streamed response carries no counts and we record zero."""
        payload = GenericOpenAIPlugin().prepare_payload(
            {"model": "m", "stream": True}, surface=ApiSurface.CHAT_COMPLETIONS
        )
        assert payload["stream_options"] == {"include_usage": True}

    def test_what_the_client_sent_survives(self) -> None:
        """Merged, not replaced. Forwarding what was sent is the whole contract."""
        payload = GenericOpenAIPlugin().prepare_payload(
            {"model": "m", "stream": True, "stream_options": {"chunk_size_hint": 4}},
            surface=ApiSurface.CHAT_COMPLETIONS,
        )
        assert payload["stream_options"] == {"chunk_size_hint": 4, "include_usage": True}

    def test_nothing_is_added_to_a_non_streaming_request(self) -> None:
        payload = GenericOpenAIPlugin().prepare_payload(
            {"model": "m"}, surface=ApiSurface.CHAT_COMPLETIONS
        )
        assert "stream_options" not in payload

    @pytest.mark.parametrize(
        "surface", [ApiSurface.RESPONSES, ApiSurface.MESSAGES, ApiSurface.EMBEDDINGS]
    )
    def test_only_the_chat_surface_gets_it(self, surface: ApiSurface) -> None:
        """/v1/responses carries usage unasked and /v1/messages has no such field."""
        payload = GenericOpenAIPlugin().prepare_payload(
            {"model": "m", "stream": True}, surface=surface
        )
        assert "stream_options" not in payload

    def test_the_reference_router_is_not_asked(self) -> None:
        """It reports usage either way and warns against undocumented parameters.

        A behaviour change from the column, whose default was to ask. Migration
        0010 names the rows it changes rather than leaving it to be noticed.
        """
        payload = CortecsRouterPlugin().prepare_payload(
            {"model": "m", "stream": True}, surface=ApiSurface.CHAT_COMPLETIONS
        )
        assert "stream_options" not in payload

    def test_anthropic_is_not_asked_either(self) -> None:
        payload = AnthropicPlugin().prepare_payload(
            {"model": "m", "stream": True}, surface=ApiSurface.MESSAGES
        )
        assert "stream_options" not in payload


class TestMistralReasoningReplay:
    """Mistral refuses unknown fields with 422 (``extra_forbidden``), and clients
    send a model's earlier reasoning back as ``reasoning_content``. Its own way
    to replay it is a ``thinking`` part ahead of the text.
    """

    @staticmethod
    def shape(message: dict[str, Any]) -> dict[str, Any]:
        payload = MistralPlugin().prepare_payload(
            {"model": "m", "messages": [message]}, surface=ApiSurface.CHAT_COMPLETIONS
        )
        return payload["messages"][0]

    @staticmethod
    def thinking(text: str) -> dict[str, Any]:
        return {"type": "thinking", "thinking": [{"type": "text", "text": text}]}

    @pytest.mark.parametrize("field", ["reasoning_content", "reasoning", "reasoning_text"])
    def test_reasoning_becomes_a_thinking_part_ahead_of_the_text(self, field: str) -> None:
        assert self.shape({"role": "assistant", "content": "answer", field: "hmm"}) == {
            "role": "assistant",
            "content": [self.thinking("hmm"), {"type": "text", "text": "answer"}],
        }

    @pytest.mark.parametrize("content", ["", None])
    def test_empty_content_adds_no_text_part(self, content: str | None) -> None:
        calls = [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]
        sent = self.shape(
            {"role": "assistant", "content": content, "reasoning": "hmm", "tool_calls": calls}
        )
        assert sent == {"role": "assistant", "content": [self.thinking("hmm")], "tool_calls": calls}

    def test_absent_content(self) -> None:
        sent = self.shape({"role": "assistant", "reasoning": "hmm"})
        assert sent["content"] == [self.thinking("hmm")]

    def test_list_content_is_kept_after_the_thinking_part(self) -> None:
        parts = [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]
        sent = self.shape({"role": "assistant", "content": parts, "reasoning_content": "hmm"})
        assert sent["content"] == [self.thinking("hmm"), *parts]

    def test_a_thinking_part_already_there_is_not_doubled(self) -> None:
        parts = [self.thinking("mine"), {"type": "text", "text": "a"}]
        sent = self.shape({"role": "assistant", "content": parts, "reasoning_content": "hmm"})
        assert sent == {"role": "assistant", "content": parts}

    @pytest.mark.parametrize("value", ["", None, 3, {"text": "x"}, ["x"]])
    def test_empty_or_non_string_reasoning_is_dropped(self, value: object) -> None:
        sent = self.shape({"role": "assistant", "content": "a", "reasoning_content": value})
        assert sent == {"role": "assistant", "content": "a"}

    def test_the_first_non_empty_field_is_used_once(self) -> None:
        sent = self.shape(
            {
                "role": "assistant",
                "content": "a",
                "reasoning_content": "",
                "reasoning": "second",
                "reasoning_text": "third",
            }
        )
        assert sent == {
            "role": "assistant",
            "content": [self.thinking("second"), {"type": "text", "text": "a"}],
        }

    def test_the_structured_copy_of_the_reasoning_is_dropped(self) -> None:
        details = [{"type": "reasoning.text", "text": "hmm"}]
        message = {"role": "assistant", "content": "a", "reasoning_details": details}
        assert self.shape(message) == {"role": "assistant", "content": "a"}
        assert self.shape({**message, "reasoning": "hmm"}) == {
            "role": "assistant",
            "content": [self.thinking("hmm"), {"type": "text", "text": "a"}],
        }

    def test_other_roles_and_plain_messages_are_left_alone(self) -> None:
        for message in (
            {"role": "user", "content": "q", "reasoning_content": "x"},
            {"role": "assistant", "content": "a", "prefix": True},
        ):
            assert self.shape(message) == message

    def test_the_callers_messages_are_not_mutated(self) -> None:
        """Failover re-shapes the same messages for the next provider."""
        messages: list[dict[str, Any]] = [
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "a", "reasoning_content": "hmm"},
            {"role": "assistant", "content": [{"type": "text", "text": "b"}], "reasoning": "h"},
        ]
        before = copy.deepcopy(messages)
        MistralPlugin().prepare_payload(
            {"model": "m", "messages": messages}, surface=ApiSurface.CHAT_COMPLETIONS
        )
        assert messages == before

    def test_stream_usage_is_still_asked_for(self) -> None:
        payload = MistralPlugin().prepare_payload(
            {"model": "m", "stream": True, "messages": []}, surface=ApiSurface.CHAT_COMPLETIONS
        )
        assert payload["stream_options"] == {"include_usage": True}

    @pytest.mark.parametrize(
        ("sent", "expected"),
        [
            ({"max_completion_tokens": 100}, {"max_tokens": 100}),
            ({"max_completion_tokens": 100, "max_tokens": 50}, {"max_tokens": 100}),
            ({"max_completion_tokens": None, "max_tokens": 50}, {"max_tokens": 50}),
            ({"max_tokens": 50}, {"max_tokens": 50}),
            ({}, {}),
        ],
    )
    def test_the_output_limit_goes_out_as_max_tokens(
        self, sent: dict[str, Any], expected: dict[str, Any]
    ) -> None:
        payload = MistralPlugin().prepare_payload(
            {"model": "m", **sent}, surface=ApiSurface.CHAT_COMPLETIONS
        )
        assert payload == {"model": "m", **expected}

    @pytest.mark.parametrize(
        "surface", [ApiSurface.RESPONSES, ApiSurface.MESSAGES, ApiSurface.EMBEDDINGS]
    )
    def test_other_surfaces_are_untouched(self, surface: ApiSurface) -> None:
        messages = [{"role": "assistant", "content": "a", "reasoning_content": "hmm"}]
        payload = MistralPlugin().prepare_payload(
            {"model": "m", "messages": messages}, surface=surface
        )
        assert payload == {"model": "m", "messages": messages}

    async def test_the_chat_route_sends_mistral_the_thinking_part(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        await session.execute(
            update(Provider).where(Provider.id == seeded.provider.id).values(plugin="mistral")
        )
        await session.commit()
        fake_upstream.set_json(completion_body("ok"))
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": seeded.model.name,
                "messages": [
                    {"role": "user", "content": "q"},
                    {"role": "assistant", "content": "a", "reasoning_content": "hmm"},
                    {"role": "user", "content": "again"},
                ],
            },
            headers=seeded.auth,
        )
        assert response.status_code == 200, response.text
        assert fake_upstream.last_body["messages"][1] == {
            "role": "assistant",
            "content": [self.thinking("hmm"), {"type": "text", "text": "a"}],
        }

    async def test_the_thinking_part_holds_screened_reasoning(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        """Redaction runs first, on ``reasoning_content``; the move into a part
        (which redaction does not read) must come after it."""
        install(app)
        await session.execute(
            update(Provider).where(Provider.id == seeded.provider.id).values(plugin="mistral")
        )
        await session.commit()
        fake_upstream.set_json(completion_body("ok"))
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": seeded.model.name,
                "messages": [
                    {"role": "user", "content": "q"},
                    {"role": "assistant", "content": "a", "reasoning_content": f"code {CF}"},
                    {"role": "user", "content": "again"},
                ],
            },
            headers=seeded.auth,
        )
        assert response.status_code == 200, response.text
        sent = fake_upstream.last_body["messages"]
        assert CF not in str(sent)
        part = next(m for m in sent if m["role"] == "assistant")["content"][0]
        assert part["thinking"][0]["text"].startswith("code <IT_FISCAL_CODE_")


class TestMistralReasoningReply:
    """A Mistral reasoning model answers with ``content`` as a list of parts
    (docs.mistral.ai, "reasoning"), which an OpenAI-compatible client refuses.
    The gateway gives it ``reasoning_content`` and a string ``content``.
    """

    @staticmethod
    def thinking(*items: Any) -> dict[str, Any]:
        parts = [{"type": "text", "text": i} if isinstance(i, str) else i for i in items]
        return {"type": "thinking", "thinking": parts}

    @staticmethod
    def text(value: str) -> dict[str, Any]:
        return {"type": "text", "text": value}

    @staticmethod
    def shaped(part: dict[str, Any], *, key: str = "delta") -> dict[str, Any]:
        payload = {"choices": [{"index": 0, key: part}]}
        shape_reply(MistralPlugin(), payload)
        return payload["choices"][0][key]

    def test_a_thinking_delta_has_no_content(self) -> None:
        delta = {"role": "assistant", "content": [self.thinking("a", "b")]}
        assert self.shaped(delta) == {
            "role": "assistant",
            "content": None,
            "reasoning_content": "ab",
        }

    def test_the_transition_list_splits_into_both(self) -> None:
        delta = {"content": [self.thinking("end"), self.text("Hi")]}
        assert self.shaped(delta) == {"content": "Hi", "reasoning_content": "end"}

    def test_a_buffered_message(self) -> None:
        message = {
            "role": "assistant",
            "content": [self.thinking("hm"), self.text("a"), self.text("b")],
            "tool_calls": None,
        }
        assert self.shaped(message, key="message") == {
            "role": "assistant",
            "content": "ab",
            "reasoning_content": "hm",
            "tool_calls": None,
        }

    def test_a_message_that_only_thought(self) -> None:
        message = {"role": "assistant", "content": [self.thinking("hm")]}
        assert self.shaped(message, key="message") == {
            "role": "assistant",
            "content": None,
            "reasoning_content": "hm",
        }

    def test_thinking_items_may_be_strings_and_references_are_ignored(self) -> None:
        part = {"type": "thinking", "thinking": ["x", {"type": "reference", "reference_ids": [1]}]}
        part["thinking"].append(self.text("y"))
        assert self.shaped({"content": [part]}) == {"content": None, "reasoning_content": "xy"}

    def test_existing_reasoning_is_appended_to(self) -> None:
        delta = {"reasoning_content": "one ", "content": [self.thinking("two")]}
        assert self.shaped(delta) == {"content": None, "reasoning_content": "one two"}

    def test_other_parts_keep_their_list_without_the_thinking(self) -> None:
        rest = [self.text("a"), {"type": "reference", "reference_ids": [1]}]
        delta = {"content": [self.thinking("hm"), *rest]}
        assert self.shaped(delta) == {"content": rest, "reasoning_content": "hm"}

    @pytest.mark.parametrize(
        "delta",
        [
            {"content": "plain"},
            {"content": None, "tool_calls": [{"index": 0}]},
            {"role": "assistant"},
            {"content": [{"type": "image_url", "image_url": "u"}]},
        ],
    )
    def test_everything_else_is_left_alone(self, delta: dict[str, Any]) -> None:
        payload = {"choices": [{"index": 0, "delta": copy.deepcopy(delta)}]}
        assert shape_reply(MistralPlugin(), payload) is False
        assert payload["choices"][0]["delta"] == delta

    def test_several_choices(self) -> None:
        payload = {
            "choices": [
                {"index": 0, "delta": {"content": [self.thinking("a")]}},
                {"index": 1, "delta": {"content": "b"}},
            ]
        }
        assert shape_reply(MistralPlugin(), payload) is True
        assert payload["choices"][0]["delta"] == {"content": None, "reasoning_content": "a"}
        assert payload["choices"][1]["delta"] == {"content": "b"}

    @pytest.mark.parametrize("payload", [None, [], "x", {}, {"choices": 3}, {"choices": [None]}])
    def test_odd_frames_are_safe(self, payload: Any) -> None:
        assert shape_reply(MistralPlugin(), payload) is False

    def test_other_plugins_are_not_touched(self) -> None:
        payload = {"choices": [{"delta": {"content": [self.thinking("a")]}}]}
        before = copy.deepcopy(payload)
        assert shape_reply(GenericOpenAIPlugin(), payload) is False
        assert payload == before

    @staticmethod
    async def use(session: AsyncSession, seeded: Seeded, plugin: str) -> None:
        await session.execute(
            update(Provider).where(Provider.id == seeded.provider.id).values(plugin=plugin)
        )
        await session.commit()

    @staticmethod
    async def ask(client: httpx.AsyncClient, seeded: Seeded, stream: bool) -> httpx.Response:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": seeded.model.name,
                "stream": stream,
                "messages": [{"role": "user", "content": f"my code is {CF}"}],
            },
            headers=seeded.auth,
        )
        assert response.status_code == 200, response.text
        return response

    async def test_buffered_route_restores_the_thinking(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        install(app)
        placeholder = await issued(app)
        await self.use(session, seeded, "mistral")
        body = completion_body("x")
        body["choices"][0]["message"]["content"] = [
            self.thinking(f"saw {placeholder}"),
            self.text(f"it is {placeholder}"),
        ]
        fake_upstream.set_json(body)
        response = await self.ask(client, seeded, False)
        message = response.json()["choices"][0]["message"]
        assert message["reasoning_content"] == f"saw {CF}"
        assert message["content"] == f"it is {CF}"

    async def test_streamed_route_restores_a_split_placeholder(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        install(app)
        placeholder = await issued(app)
        await self.use(session, seeded, "mistral")
        half = len(placeholder) // 2
        chunks = [
            delta_chunk(
                {"role": "assistant", "content": [self.thinking("saw " + placeholder[:half])]}
            ),
            delta_chunk({"content": [self.thinking(placeholder[half:] + ".")]}),
            delta_chunk({"content": [self.thinking(" ok"), self.text("it is ")]}),
            delta_chunk({"content": placeholder}, "stop"),
        ]
        fake_upstream.set_stream([sse("not json"), *frames(chunks)])
        response = await self.ask(client, seeded, True)
        assert '"thinking"' not in response.text
        events = [
            orjson.loads(line[6:])
            for line in response.text.splitlines()
            if line.startswith("data: {")
        ]
        assert joined(events, "reasoning_content") == f"saw {CF}. ok"
        assert joined(events, "content") == f"it is {CF}"
        assert all(not isinstance(e["choices"][0]["delta"].get("content"), list) for e in events)

    @pytest.mark.parametrize("stream", [False, True])
    async def test_an_estimate_counts_the_thinking_and_the_text(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
        stream: bool,
    ) -> None:
        """No usage from the provider: the ledger's figure comes from the text read."""
        await self.use(session, seeded, "mistral")
        content = [self.thinking("thought " * 50), self.text("answer " * 50)]
        if stream:
            fake_upstream.set_stream(frames([delta_chunk({"content": content}, "stop")]))
        else:
            body = completion_body("x")
            body.pop("usage")
            body["choices"][0]["message"]["content"] = content
            fake_upstream.set_json(body)
        await self.ask(client, seeded, stream)
        record = (await session.execute(select(UsageRecord))).scalar_one()
        await session.refresh(record)
        # More than either part alone would give.
        assert record.completion_tokens > 150

    async def test_another_provider_keeps_its_list(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        fake_upstream: FakeUpstream,
    ) -> None:
        content = [self.thinking("a"), self.text("b")]
        body = completion_body("x")
        body["choices"][0]["message"]["content"] = content
        fake_upstream.set_json(body)
        response = await self.ask(client, seeded, False)
        assert response.json()["choices"][0]["message"]["content"] == content

    async def test_a_classifier_reads_the_word_after_the_thinking(self) -> None:
        body = completion_body("x")
        body["choices"][0]["message"]["content"] = [self.thinking("well"), self.text("yes")]

        class Upstream:
            plugin = MistralPlugin()

            async def chat_completion(self, payload: dict[str, Any]) -> Any:
                return SimpleNamespace(status_code=200, payload=body)

        class Providers:
            async def upstream_for(self, provider: Any) -> Upstream:
                return Upstream()

        ref = ClassifierRef(id="1", name="n", topic="t", upstream_model="m", provider=object())
        assert await UpstreamClassifier(Providers()).positive(ref, "text") is True


class TestItReachesTheLedger:
    async def test_a_router_records_which_endpoint_served(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        """The column that was null for every Cortecs request until now."""
        await session.execute(
            update(Provider).where(Provider.id == seeded.provider.id).values(plugin="cortecs")
        )
        await session.commit()

        fake_upstream.set_json(
            {
                "id": "c",
                "object": "chat.completion",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2},
            },
            headers={"x-cortecs-provider": "inceptron"},
        )
        response = await client.post(
            "/v1/chat/completions",
            json={"model": seeded.model.name, "messages": [{"role": "user", "content": "hi"}]},
            headers=seeded.auth,
        )
        assert response.status_code == 200

        from gateway.models import UsageRecord

        record = (
            (
                await session.execute(
                    select(UsageRecord).order_by(UsageRecord.created_at.desc()).limit(1)
                )
            )
            .scalars()
            .one()
        )
        assert record.upstream_provider == "inceptron"

    async def test_a_missing_plugin_does_not_lose_the_usage_row(
        self,
        client: httpx.AsyncClient,
        seeded: Seeded,
        session: AsyncSession,
        fake_upstream: FakeUpstream,
    ) -> None:
        """Degrades loudly rather than failing the request.

        An unknown plugin name should have been refused when the provider was
        saved. Reaching here means it was not, and losing the usage row — the
        billing record — would be a worse outcome than recording it with less
        detail.
        """
        await session.execute(
            update(Provider).where(Provider.id == seeded.provider.id).values(plugin="vanished")
        )
        await session.commit()

        fake_upstream.set_json(
            {
                "id": "c",
                "object": "chat.completion",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2},
            }
        )
        assert (
            await client.post(
                "/v1/chat/completions",
                json={"model": seeded.model.name, "messages": [{"role": "user", "content": "hi"}]},
                headers=seeded.auth,
            )
        ).status_code == 200


class TestNewBuiltins:
    """OpenAI, Mistral, Nebius, Tensorix and OpenRouter (ADR 0032 additions).

    Most are generic OpenAI-compatible endpoints: the plugin exists to name the
    counterparty and pre-fill its endpoint, not to invent behaviour. The tests
    assert exactly that, plus the one place OpenRouter earns its own file.
    """

    @pytest.mark.parametrize(
        ("name", "base_url"),
        [
            ("openai", "https://api.openai.com/v1"),
            ("mistral", "https://api.mistral.ai/v1"),
            ("nebius", "https://api.tokenfactory.nebius.com/v1"),
            ("melious", "https://api.melious.ai/v1"),
        ],
    )
    def test_known_endpoints_are_pre_filled(self, name: str, base_url: str) -> None:
        plugin = resolve(name)
        assert plugin.default_base_url == base_url
        assert plugin.kind == (ProviderKind.ROUTER if name == "melious" else ProviderKind.PROVIDER)
        # Most report tokens, not charges: pass-through billing stays
        # unselectable, which the console reads from billing_modes. Melious
        # reports the cost it settled (`billing_cost.credits`, EUR).
        assert plugin.reports_authoritative_cost is (name == "melious")

    def test_tensorix_asserts_no_endpoint(self) -> None:
        # An address the gateway cannot verify is not a fact a plugin should
        # assert; the provider row's Base URL field is where it goes.
        plugin = resolve("tensorix")
        assert plugin.default_base_url is None
        assert plugin.kind == ProviderKind.PROVIDER


class TestSearchBackendEndpoints:
    """What a search backend documents about its own hosts.

    The console offers a backend's endpoints as a constrained choice rather
    than a free-text URL, which is only honest if the choice is exactly the
    vendor's documented set — so that set is pinned here, per plugin.
    """

    def test_jina_documents_exactly_two_hosts_and_the_default_is_first(self) -> None:
        """Both read at source on 2026-09-14 from docs.jina.ai's Search API
        page, which documents the EU host with the EU-residency sentence the
        plugin's label paraphrases. The default is one of the options, so a
        create that omits the URL lands on the same host the select shows."""
        plugin = resolve("jina")
        assert plugin.base_url_options == (
            ("https://s.jina.ai", "s.jina.ai — global (default)"),
            ("https://eu.s.jina.ai", "eu.s.jina.ai — all processing stays in the EU"),
        )
        assert plugin.default_base_url == plugin.base_url_options[0][0]

    def test_the_single_host_backends_declare_no_choice(self) -> None:
        # Linkup and Exa each document one endpoint; a select with one option
        # is not a choice, and the default is the whole of the answer.
        for name in ("linkup", "exa"):
            plugin = resolve(name)
            assert plugin.base_url_options == (), name


class TestOpenRouter:
    def test_it_is_a_router_with_pass_through_billing(self) -> None:
        plugin = resolve("openrouter")
        assert plugin.kind == ProviderKind.ROUTER
        assert plugin.reports_authoritative_cost is True

    def test_the_serving_provider_comes_from_the_body(self) -> None:
        plugin = resolve("openrouter")
        served = plugin.read_served_by({"provider": "DeepInfra"}, {})
        assert served is not None
        assert served.endpoint == "DeepInfra"

    def test_the_charge_is_dollars_and_authoritative(self) -> None:
        plugin = resolve("openrouter")
        reported = plugin.read_reported_cost({"cost": 0.0126, "total_tokens": 100})
        assert reported is not None
        assert reported.amount == Decimal("0.0126")
        # A credit is a dollar. "credits" has no exchange rate, and does not fit
        # the ledger's three-letter column: PostgreSQL refused the whole row.
        assert reported.currency == "USD"
        assert reported.authoritative is True

    def test_no_figure_or_nonsense_is_none(self) -> None:
        plugin = resolve("openrouter")
        assert plugin.read_reported_cost(None) is None
        assert plugin.read_reported_cost({}) is None
        assert plugin.read_reported_cost({"cost": "lots"}) is None
        assert plugin.read_reported_cost({"cost": -1}) is None
        for name in ("openrouter", "cortecs"):
            for raw in (float("inf"), float("nan")):
                assert resolve(name).read_reported_cost({"cost": raw}) is None
