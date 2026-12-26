"""A custom tool's free-text input is restored like other tool input, as plain text."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import Seeded
from helpers import completion_body
from test_redaction_http import FakeDetector
from test_redaction_restore_surfaces import event_frames, frames, pieces, post_stream

PHONE = "3331234567"
#: A value that JSON would escape, to show none of that happens to plain input.
NAME = 'Anna "Nan" Bo\\i'
SURFACES = ("chat", "responses")


def custom_chunk(calls: list[dict[str, Any]], finish: str | None = None) -> dict[str, Any]:
    choice: dict[str, Any] = {"index": 0, "delta": {"tool_calls": calls}}
    if finish:
        choice["finish_reason"] = finish
    return {"id": "c", "object": "chat.completion.chunk", "model": "m", "choices": [choice]}


def streamed_input(events: list[dict[str, Any]], call: int) -> str:
    return "".join(
        c.get("custom", {}).get("input") or ""
        for event in events
        for choice in event.get("choices") or []
        for c in choice.get("delta", {}).get("tool_calls") or []
        if c.get("index") == call
    )


class Call:
    def __init__(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        fake_upstream: Any,
        surface: str,
        *,
        restore: bool = True,
    ) -> None:
        self.client, self.seeded, self.upstream, self.surface = (
            client,
            seeded,
            fake_upstream,
            surface,
        )
        self.redactor = FakeDetector({PHONE: "PHONE_NUMBER", NAME: "PERSON"}).redactor(
            restore_in_tool_arguments=restore
        )
        app.state.redactor = self.redactor
        app.state.redaction = None
        messages = [{"role": "user", "content": f"{NAME} is on {PHONE}"}]
        self.body: dict[str, Any] = {"model": seeded.model.name}
        self.body["input" if surface == "responses" else "messages"] = messages
        self.path = "/v1/responses" if surface == "responses" else "/v1/chat/completions"

    async def text(self) -> tuple[str, str]:
        """Input as the model writes it, and as the tool should get it."""
        outcome = await self.redactor.redact_request(
            [{"role": "user", "content": NAME}, {"role": "user", "content": PHONE}]
        )
        name, phone = (m["content"] for m in outcome.messages)
        return f'say "{name}"\n{phone}', f'say "{NAME}"\n{PHONE}'

    async def streamed(self, written: str, size: int) -> str:
        parts = pieces(written, size)
        if self.surface == "chat":
            chunks = [
                custom_chunk([{"index": 0, "type": "custom", "custom": {"input": p}}])
                for p in parts
            ]
            chunks.append(custom_chunk([], finish="tool_calls"))
            self.upstream.set_stream(frames(chunks))
        else:
            events: list[dict[str, Any]] = [
                {"type": "response.custom_tool_call_input.delta", "delta": p, "output_index": 0}
                for p in parts
            ]
            events.append({"type": "response.custom_tool_call_input.done", "input": written})
            events.append(
                {
                    "type": "response.output_item.done",
                    "item": {"type": "custom_tool_call", "input": written},
                }
            )
            self.upstream.set_stream(event_frames(events))
        got = await post_stream(self.client, self.path, {**self.body, "stream": True}, self.seeded)
        if self.surface == "chat":
            end = next(i for i, e in enumerate(got) if e["choices"][0].get("finish_reason"))
            assert not streamed_input(got[end + 1 :], 0)
            return streamed_input(got, 0)
        kinds = [e["type"] for e in got]
        done = kinds.index("response.custom_tool_call_input.done")
        assert "response.custom_tool_call_input.delta" not in kinds[done:]
        joined = "".join(e["delta"] for e in got[:done])
        assert got[done]["input"] == joined
        assert got[done + 1]["item"]["input"] == joined
        return joined

    async def whole(self, written: str) -> str:
        if self.surface == "chat":
            body = completion_body("")
            body["choices"][0]["message"]["tool_calls"] = [
                {"id": "c", "type": "custom", "custom": {"name": "f", "input": written}}
            ]
        else:
            body = {
                "id": "r",
                "object": "response",
                "output": [{"type": "custom_tool_call", "name": "f", "input": written}],
                "usage": {},
            }
        self.upstream.set_json(body)
        response = await self.client.post(self.path, json=self.body, headers=self.seeded.auth)
        assert response.status_code == 200, response.text
        out = response.json()
        if self.surface == "chat":
            return str(out["choices"][0]["message"]["tool_calls"][0]["custom"]["input"])
        return str(out["output"][0]["input"])


@pytest.fixture
def make(app: Any, client: httpx.AsyncClient, seeded: Seeded, fake_upstream: Any) -> Any:
    def build(surface: str, **options: Any) -> Call:
        return Call(app, client, seeded, fake_upstream, surface, **options)

    return build


@pytest.mark.parametrize("surface", SURFACES)
async def test_input_is_restored_as_plain_text(surface: str, make: Any) -> None:
    call = make(surface)
    written, expected = await call.text()
    for size in (1, 2, 5, 19, len(written), len(written) + 1):
        assert await call.streamed(written, size) == expected, size
    assert await call.whole(written) == expected


@pytest.mark.parametrize("surface", SURFACES)
async def test_input_is_left_when_tool_input_is_not_restored(surface: str, make: Any) -> None:
    call = make(surface, restore=False)
    written, _ = await call.text()
    assert await call.streamed(written, 4) == written
    assert await call.whole(written) == written


async def test_a_custom_call_and_a_function_call_do_not_share_a_buffer(make: Any) -> None:
    call = make("chat")
    written, expected = await call.text()
    half = len(written) // 2
    arguments = '{"a": "b"}'
    chunks = [
        custom_chunk([{"index": 0, "id": "x", "custom": {"name": "f", "input": written[:half]}}]),
        custom_chunk([{"index": 1, "id": "y", "function": {"arguments": arguments}}]),
        custom_chunk([{"index": 0, "custom": {"input": written[half:]}}]),
        custom_chunk([], finish="tool_calls"),
    ]
    call.upstream.set_stream(frames(chunks))
    got = await post_stream(call.client, call.path, {**call.body, "stream": True}, call.seeded)
    assert streamed_input(got, 0) == expected
    assert arguments == "".join(
        c["function"].get("arguments") or ""
        for e in got
        for c in e["choices"][0]["delta"].get("tool_calls") or []
        if "function" in c
    )
