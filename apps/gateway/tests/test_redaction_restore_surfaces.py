"""Restoring placeholders in what a provider sends back, on every surface.

Router-level: a fake detector finds a fiscal code, a fake provider answers with
the placeholder the gateway issued, and the caller must read the real value
back, wherever the provider put the text and however it cut the stream.
"""

from __future__ import annotations

from typing import Any, ClassVar

import httpx
import orjson
from conftest import Seeded
from helpers import completion_body, sse
from test_redaction_http import FakeDetector

CF = "RSSMRA80A01F205X"


def install(app: Any, **settings: Any) -> FakeDetector:
    detector = FakeDetector({CF: "IT_FISCAL_CODE"})
    app.state.redactor = detector.redactor(**settings)
    app.state.redaction = None
    return detector


async def issued(app: Any) -> str:
    """The placeholder the gateway derives for the fiscal code."""
    outcome = await app.state.redactor.redact_request([{"role": "user", "content": CF}])
    return str(outcome.messages[0]["content"])


def frames(chunks: list[dict[str, Any]]) -> list[bytes]:
    return [sse(c) for c in chunks] + [sse("[DONE]")]


def delta_chunk(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
    choice: dict[str, Any] = {"index": 0, "delta": delta}
    if finish:
        choice["finish_reason"] = finish
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "upstream/test-model",
        "choices": [choice],
    }


def pieces(text: str, size: int) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size)]


async def read_stream(
    client: httpx.AsyncClient, seeded: Seeded, path: str = "/v1/chat/completions"
) -> list[dict[str, Any]]:
    response = await client.post(
        path,
        json={
            "model": seeded.model.name,
            "stream": True,
            "messages": [{"role": "user", "content": f"my code is {CF}"}],
        },
        headers=seeded.auth,
    )
    assert response.status_code == 200, response.text
    out: list[dict[str, Any]] = []
    for line in response.text.splitlines():
        if line.startswith("data: ") and line != "data: [DONE]":
            out.append(orjson.loads(line[6:]))
    return out


def joined(events: list[dict[str, Any]], key: str) -> str:
    return "".join(
        str(choice["delta"][key])
        for event in events
        for choice in event.get("choices") or []
        if isinstance(choice.get("delta", {}).get(key), str)
    )


def in_order(events: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """What a client reading deltas as they come sees: runs of ``(field, text)``."""
    runs: list[tuple[str, str]] = []
    for event in events:
        for choice in event.get("choices") or []:
            delta = choice.get("delta") or {}
            for key in ("reasoning_content", "reasoning", "content", "tool_calls"):
                value = delta.get(key)
                if not value:
                    continue
                text = (
                    "".join(c["function"].get("arguments", "") for c in value)
                    if key == "tool_calls"
                    else value
                )
                if runs and runs[-1][0] == key:
                    runs[-1] = (key, runs[-1][1] + text)
                else:
                    runs.append((key, text))
    return runs


class TestChatStream:
    async def test_content_is_restored_at_any_cut(
        self, app: Any, client: httpx.AsyncClient, seeded: Seeded, fake_upstream: Any
    ) -> None:
        install(app)
        placeholder = await issued(app)
        text = f"Non posso usare `{placeholder}`: e' un segnaposto."
        for size in (1, 2, 3, 5, 7, 11, 26, 27, 28):
            chunks = [delta_chunk({"content": p}) for p in pieces(text, size)]
            chunks.append(delta_chunk({}, "stop"))
            fake_upstream.set_stream(frames(chunks))
            events = await read_stream(client, seeded)
            assert joined(events, "content") == text.replace(placeholder, CF), size

    async def test_reasoning_is_restored_in_both_spellings(
        self, app: Any, client: httpx.AsyncClient, seeded: Seeded, fake_upstream: Any
    ) -> None:
        install(app)
        placeholder = await issued(app)
        thought = f"The user wrote {placeholder} and asks me to use it."
        for key in ("reasoning_content", "reasoning"):
            chunks = [delta_chunk({key: p}) for p in pieces(thought, 4)]
            chunks.append(delta_chunk({"content": "ok"}, "stop"))
            fake_upstream.set_stream(frames(chunks))
            events = await read_stream(client, seeded)
            assert joined(events, key) == thought.replace(placeholder, CF), key
            assert joined(events, "content") == "ok"

    async def test_reasoning_and_content_do_not_share_a_buffer(
        self, app: Any, client: httpx.AsyncClient, seeded: Seeded, fake_upstream: Any
    ) -> None:
        """A placeholder begun in the thinking must not complete in the answer."""
        install(app)
        placeholder = await issued(app)
        half = len(placeholder) // 2
        chunks = [
            delta_chunk({"reasoning_content": f"see {placeholder[:half]}"}),
            delta_chunk({"content": placeholder[half:]}),
            delta_chunk({}, "stop"),
        ]
        fake_upstream.set_stream(frames(chunks))
        events = await read_stream(client, seeded)
        assert joined(events, "content") == placeholder[half:]
        assert joined(events, "reasoning_content") == f"see {placeholder[:half]}"

    async def test_the_end_of_the_reasoning_arrives_before_the_answer(
        self, app: Any, client: httpx.AsyncClient, seeded: Seeded, fake_upstream: Any
    ) -> None:
        """Its held-back tail used to wait for the finish frame.

        A client that shows the parts in the order they arrive then ended the
        reply with a second thinking block holding a few leftover characters.
        """
        install(app)
        thought = "The user wants a greeting.\n\nNow respond."
        answer = "Hello, and welcome. What can I do for you today?"
        # The answer starts in its own frame, or beside the last of the reasoning.
        for shared in (False, True):
            for key in ("reasoning_content", "reasoning"):
                parts = pieces(thought, 5)
                chunks = [delta_chunk({key: p, "content": ""}) for p in parts[:-1]]
                last: dict[str, Any] = {key: parts[-1]}
                if shared:
                    chunks.append(delta_chunk({**last, "content": answer[:5]}))
                else:
                    chunks.append(delta_chunk(last))
                    chunks.append(delta_chunk({"content": answer[:5]}))
                chunks += [delta_chunk({"content": p}) for p in pieces(answer[5:], 5)]
                chunks.append(delta_chunk({}, "stop"))
                fake_upstream.set_stream(frames(chunks))
                events = await read_stream(client, seeded)
                assert in_order(events) == [(key, thought), ("content", answer)], (key, shared)

    async def test_text_before_a_tool_call_arrives_before_the_call(
        self, app: Any, client: httpx.AsyncClient, seeded: Seeded, fake_upstream: Any
    ) -> None:
        """A call often opens with its name alone, which is no text to restore."""
        for restore_arguments in (True, False):
            install(app, restore_tool_arguments=restore_arguments)
            for key in ("content", "reasoning_content"):
                text = "I will look that up for you."
                opening = {"index": 0, "id": "c1", "function": {"name": "find", "arguments": ""}}
                rest = {"index": 0, "function": {"arguments": '{"q": "weather"}'}}
                chunks = [delta_chunk({key: p}) for p in pieces(text, 5)]
                # Several providers send an empty answer beside the call.
                chunks.append(delta_chunk({"content": "", "tool_calls": [opening]}))
                chunks.append(delta_chunk({"tool_calls": [rest]}))
                chunks.append(delta_chunk({}, "tool_calls"))
                fake_upstream.set_stream(frames(chunks))
                events = await read_stream(client, seeded)
                assert in_order(events) == [(key, text), ("tool_calls", '{"q": "weather"}')], key
                assert not any(
                    choice["delta"].get("tool_calls") and choice["delta"].get("content")
                    for event in events
                    for choice in event["choices"]
                )

    async def test_one_frame_with_everything_keeps_the_reading_order(
        self, app: Any, client: httpx.AsyncClient, seeded: Seeded, fake_upstream: Any
    ) -> None:
        install(app)
        placeholder = await issued(app)
        call = {"index": 0, "id": "c1", "function": {"name": "find", "arguments": "{}"}}
        together = {"content": f"Checking {placeholder}.", "tool_calls": [call]}
        thought = f"They sent {placeholder}, so I search."
        for chunks in (
            [delta_chunk({"reasoning": thought, **together})],
            [delta_chunk({"reasoning": thought}), delta_chunk(together)],
        ):
            fake_upstream.set_stream(frames([*chunks, delta_chunk({}, "tool_calls")]))
            assert in_order(await read_stream(client, seeded)) == [
                ("reasoning", f"They sent {CF}, so I search."),
                ("content", f"Checking {CF}."),
                ("tool_calls", "{}"),
            ]

    async def test_an_answer_interrupted_by_reasoning_keeps_its_order(
        self, app: Any, client: httpx.AsyncClient, seeded: Seeded, fake_upstream: Any
    ) -> None:
        install(app)
        runs = [
            ("reasoning_content", "First I think about the question."),
            ("content", "Here is the first half of it."),
            ("reasoning_content", "Then I think about it some more."),
            ("content", "And here is the second half of it."),
        ]
        # A thought shorter than what is held back, and an empty answer beside it.
        short = [("content", "First."), ("reasoning_content", "Hmm."), ("content", " Second.")]
        for expected in (runs, short):
            for beside in ({}, {"content": ""}):
                chunks = [
                    delta_chunk({**beside, key: p})
                    for key, text in expected
                    for p in pieces(text, 4)
                ]
                chunks.append(delta_chunk({}, "stop"))
                fake_upstream.set_stream(frames(chunks))
                assert in_order(await read_stream(client, seeded)) == expected, beside

    async def test_an_answer_in_strings_and_lists_keeps_its_order(
        self, app: Any, client: httpx.AsyncClient, seeded: Seeded, fake_upstream: Any
    ) -> None:
        """A list of parts with a reference in the middle of a streamed string."""
        install(app)
        middle = [{"type": "text", "text": "SECOND claim"}, {"type": "reference"}]
        chunks = [
            delta_chunk({"content": content})
            for content in ("The first claim about something long ", middle, " and the THIRD part.")
        ]
        chunks.append(delta_chunk({}, "stop"))
        fake_upstream.set_stream(frames(chunks))
        text = ""
        for event in await read_stream(client, seeded):
            for choice in event.get("choices") or []:
                content = choice["delta"].get("content") or ""
                parts = [{"text": content}] if isinstance(content, str) else content
                text += "".join(part.get("text", "") for part in parts)
        assert text == "The first claim about something long SECOND claim and the THIRD part."

    async def test_blank_content_beside_reasoning_does_not_cut_a_placeholder(
        self, app: Any, client: httpx.AsyncClient, seeded: Seeded, fake_upstream: Any
    ) -> None:
        install(app)
        placeholder = await issued(app)
        thought = f"They wrote {placeholder} and I use it."
        for blank in ("", "\n", [{"type": "text", "text": ""}]):
            chunks = [
                delta_chunk({"reasoning_content": p, "content": blank}) for p in pieces(thought, 5)
            ]
            chunks += [delta_chunk({"content": "ok"}), delta_chunk({}, "stop")]
            fake_upstream.set_stream(frames(chunks))
            events = await read_stream(client, seeded)
            assert joined(events, "reasoning_content") == thought.replace(placeholder, CF), blank

    async def test_an_answer_that_opens_with_a_blank_line_comes_after_the_reasoning(
        self, app: Any, client: httpx.AsyncClient, seeded: Seeded, fake_upstream: Any
    ) -> None:
        install(app)
        thought, answer = "A greeting is enough. Now respond.", "\n\nHello there."
        chunks = [delta_chunk({"reasoning_content": p}) for p in pieces(thought, 5)]
        chunks += [delta_chunk({"content": p}) for p in ("\n\n", "Hello there.")]
        chunks.append(delta_chunk({}, "stop"))
        fake_upstream.set_stream(frames(chunks))
        assert in_order(await read_stream(client, seeded)) == [
            ("reasoning_content", thought),
            ("content", answer),
        ]

    async def test_text_held_back_arrives_before_the_finish_frame(
        self, app: Any, client: httpx.AsyncClient, seeded: Seeded, fake_upstream: Any
    ) -> None:
        """A client that stops reading at finish_reason must already have it all."""
        install(app)
        placeholder = await issued(app)
        text = f"Code {placeholder}"
        chunks = [delta_chunk({"content": p}) for p in pieces(text[:-3], 6)]
        chunks.append(delta_chunk({"content": text[-3:]}, "stop"))
        fake_upstream.set_stream(frames(chunks))
        events = await read_stream(client, seeded)
        seen = ""
        for event in events:
            for choice in event.get("choices") or []:
                seen += choice["delta"].get("content") or ""
                if choice.get("finish_reason"):
                    assert seen == text.replace(placeholder, CF)
                    return
        raise AssertionError("no finish frame")


class TestChatBuffered:
    async def test_content_and_reasoning_are_restored(
        self, app: Any, client: httpx.AsyncClient, seeded: Seeded, fake_upstream: Any
    ) -> None:
        install(app)
        placeholder = await issued(app)
        body = completion_body(f"Use `{placeholder}`")
        message = body["choices"][0]["message"]
        message["reasoning_content"] = f"thinking about {placeholder}"
        message["reasoning"] = f"thinking about {placeholder}"
        fake_upstream.set_json(body)
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": seeded.model.name,
                "messages": [{"role": "user", "content": f"code {CF}"}],
            },
            headers=seeded.auth,
        )
        got = response.json()["choices"][0]["message"]
        assert got["content"] == f"Use `{CF}`"
        assert got["reasoning_content"] == f"thinking about {CF}"
        assert got["reasoning"] == f"thinking about {CF}"


def event_frames(events: list[dict[str, Any]], *, named: bool = False) -> list[bytes]:
    out = []
    for event in events:
        data = b"data: " + orjson.dumps(event) + b"\n\n"
        out.append(b"event: " + str(event["type"]).encode() + b"\n" + data if named else data)
    return out


async def post_stream(
    client: httpx.AsyncClient, path: str, body: dict[str, Any], seeded: Seeded
) -> list[dict[str, Any]]:
    response = await client.post(path, json=body, headers=seeded.auth)
    assert response.status_code == 200, response.text
    return [
        orjson.loads(line[6:])
        for line in response.text.splitlines()
        if line.startswith("data: ") and line != "data: [DONE]"
    ]


class TestResponsesSurface:
    BODY: ClassVar[dict[str, Any]] = {"input": f"my code is {CF}", "stream": True}

    async def test_a_wire_body_without_output_text_is_restored(
        self, app: Any, client: httpx.AsyncClient, seeded: Seeded, fake_upstream: Any
    ) -> None:
        """The wire format has no `output_text`; an SDK adds it afterwards."""
        install(app)
        placeholder = await issued(app)
        fake_upstream.set_json(
            {
                "id": "r1",
                "object": "response",
                "output": [
                    {
                        "type": "reasoning",
                        "summary": [{"type": "summary_text", "text": f"saw {placeholder}"}],
                    },
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": f"Use `{placeholder}`"}],
                    },
                ],
                "usage": {},
            }
        )
        response = await client.post(
            "/v1/responses",
            json={"model": seeded.model.name, "input": f"code {CF}"},
            headers=seeded.auth,
        )
        output = response.json()["output"]
        assert output[0]["summary"][0]["text"] == f"saw {CF}"
        assert output[1]["content"][0]["text"] == f"Use `{CF}`"

    async def test_streamed_text_reasoning_and_the_done_events(
        self, app: Any, client: httpx.AsyncClient, seeded: Seeded, fake_upstream: Any
    ) -> None:
        install(app)
        placeholder = await issued(app)
        answer = f"Use `{placeholder}` now"
        thought = f"saw {placeholder}"
        events: list[dict[str, Any]] = [{"type": "response.created", "response": {"output": []}}]
        events += [
            {"type": "response.reasoning_summary_text.delta", "delta": p, "output_index": 0}
            for p in pieces(thought, 3)
        ]
        events.append(
            {"type": "response.reasoning_summary_text.done", "text": thought, "output_index": 0}
        )
        events += [
            {"type": "response.output_text.delta", "delta": p, "output_index": 1}
            for p in pieces(answer, 5)
        ]
        done_part = {"type": "output_text", "text": answer}
        events += [
            {"type": "response.output_text.done", "text": answer, "output_index": 1},
            {"type": "response.content_part.done", "part": done_part},
            {
                "type": "response.output_item.done",
                "item": {"type": "message", "content": [dict(done_part)]},
            },
            {
                "type": "response.completed",
                "response": {"output": [{"type": "message", "content": [dict(done_part)]}]},
            },
        ]
        fake_upstream.set_stream(event_frames(events))
        got = await post_stream(
            client, "/v1/responses", {"model": seeded.model.name, **self.BODY}, seeded
        )
        text = "".join(e["delta"] for e in got if e["type"] == "response.output_text.delta")
        reasoning = "".join(
            e["delta"] for e in got if e["type"] == "response.reasoning_summary_text.delta"
        )
        assert text == answer.replace(placeholder, CF)
        assert reasoning == thought.replace(placeholder, CF)
        assert placeholder not in orjson.dumps(got).decode()


class TestMessagesSurface:
    BODY: ClassVar[dict[str, Any]] = {
        "max_tokens": 100,
        "stream": True,
        "messages": [{"role": "user", "content": f"my code is {CF}"}],
    }

    async def test_a_buffered_answer_is_restored_and_signed_thinking_is_left_alone(
        self, app: Any, client: httpx.AsyncClient, seeded: Seeded, fake_upstream: Any
    ) -> None:
        install(app)
        placeholder = await issued(app)
        fake_upstream.set_json(
            {
                "id": "m1",
                "type": "message",
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": f"saw {placeholder}", "signature": "sig"},
                    {"type": "text", "text": f"Use {placeholder}"},
                ],
                "usage": {"input_tokens": 1, "output_tokens": 1},
            }
        )
        response = await client.post(
            "/v1/messages",
            json={**self.BODY, "model": seeded.model.name, "stream": False},
            headers=seeded.auth,
        )
        content = response.json()["content"]
        assert content[0]["thinking"] == f"saw {placeholder}"
        assert content[1]["text"] == f"Use {CF}"
