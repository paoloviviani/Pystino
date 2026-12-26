"""A hidden number comes back as a number where the tool takes one.

The model saw a placeholder string where a number was, so it writes a string.
In a field that takes a number, a string that held a placeholder and restores to
a JSON number is written without its quotes; everything else is restored as text.
"""

from __future__ import annotations

import json
import random
from typing import Any

import httpx
import pytest
from conftest import Seeded
from gateway.redaction.numbers import (
    HOLD_MAX,
    NumberFields,
    NumberLexer,
    restore_arguments_text,
)
from helpers import completion_body
from llmp_shared import PlaceholderMap
from test_redaction_http import FakeDetector
from test_redaction_restore_surfaces import event_frames, frames, pieces, post_stream
from test_redaction_tool_arguments import streamed_arguments, tool_chunk

PHONE = 3331234567
DIGITS = str(PHONE)
SPACED = "333 1234567"
VAT = "00743110157"
SURFACES = ("chat", "responses", "messages")


def detector() -> FakeDetector:
    return FakeDetector({DIGITS: "PHONE_NUMBER", SPACED: "PHONE_NUMBER", VAT: "IT_VAT_CODE"})


def install(app: Any, **settings: Any) -> FakeDetector:
    fake = detector()
    app.state.redactor = fake.redactor(**settings)
    app.state.redaction = None
    return fake


def tool(surface: str, properties: dict[str, Any]) -> dict[str, Any]:
    schema = {"type": "object", "properties": properties}
    if surface == "chat":
        return {"type": "function", "function": {"name": "f", "parameters": schema}}
    if surface == "responses":
        return {"type": "function", "name": "f", "parameters": schema}
    return {"name": "f", "input_schema": schema}


def history(surface: str, value: Any) -> dict[str, Any]:
    """An earlier call of the tool, as the client sends it back."""
    if surface == "chat":
        function = {"name": "f", "arguments": json.dumps(value)}
        return {"role": "assistant", "tool_calls": [{"id": "c", "function": function}]}
    if surface == "responses":
        return {
            "type": "function_call",
            "call_id": "c",
            "name": "f",
            "arguments": json.dumps(value),
        }
    return {
        "role": "assistant",
        "content": [{"type": "tool_use", "id": "t", "name": "f", "input": value}],
    }


class Exchange:
    """One request on a surface, and the arguments the model answers it with."""

    def __init__(
        self,
        app: Any,
        client: httpx.AsyncClient,
        seeded: Seeded,
        fake_upstream: Any,
        surface: str,
        *,
        properties: dict[str, Any] | None = None,
        earlier: Any = None,
        prompt: str = f"call {DIGITS}",
    ) -> None:
        self.app, self.client, self.seeded = app, client, seeded
        self.upstream, self.surface = fake_upstream, surface
        messages: list[dict[str, Any]] = [{"role": "user", "content": prompt}]
        if earlier is not None:
            messages.append(history(surface, earlier))
        self.messages = messages
        self.body: dict[str, Any] = {"model": seeded.model.name}
        self.body["input" if surface == "responses" else "messages"] = messages
        if surface == "messages":
            self.body["max_tokens"] = 100
        if properties is not None:
            self.body["tools"] = [tool(surface, properties)]
        self.path = {
            "chat": "/v1/chat/completions",
            "responses": "/v1/responses",
            "messages": "/v1/messages",
        }[surface]

    async def placeholder(self, value: str = DIGITS) -> str:
        outcome = await self.app.state.redactor.redact_request([{"role": "user", "content": value}])
        return str(outcome.messages[0]["content"])

    async def streamed(self, arguments: str, size: int) -> str:
        parts = pieces(arguments, size)
        if self.surface == "chat":
            chunks = [tool_chunk(p) for p in parts]
            chunks.append(tool_chunk("", finish="tool_calls"))
            self.upstream.set_stream(frames(chunks))
        elif self.surface == "responses":
            events: list[dict[str, Any]] = [
                {"type": "response.function_call_arguments.delta", "delta": p, "output_index": 0}
                for p in parts
            ]
            events.append({"type": "response.function_call_arguments.done", "arguments": arguments})
            self.upstream.set_stream(event_frames(events))
        else:
            events = [
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "tool_use"},
                }
            ]
            events += [
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "input_json_delta", "partial_json": p},
                }
                for p in parts
            ]
            events += [{"type": "content_block_stop", "index": 0}, {"type": "message_stop"}]
            self.upstream.set_stream(event_frames(events, named=True))
        got = await post_stream(self.client, self.path, {**self.body, "stream": True}, self.seeded)
        if self.surface == "chat":
            # Nothing may follow the frame that finishes the call.
            finished = next(i for i, e in enumerate(got) if e["choices"][0].get("finish_reason"))
            assert not streamed_arguments(got[finished + 1 :], 0)
            return streamed_arguments(got, 0)
        if self.surface == "responses":
            kinds = [e["type"] for e in got]
            done = kinds.index("response.function_call_arguments.done")
            assert "response.function_call_arguments.delta" not in kinds[done:]
            joined = "".join(e["delta"] for e in got[:done])
            assert got[done]["arguments"] == joined
            return joined
        stop = [e["type"] for e in got].index("content_block_stop")
        assert all(e["type"] != "content_block_delta" for e in got[stop:])
        return "".join(
            e["delta"]["partial_json"] for e in got if e["type"] == "content_block_delta"
        )

    async def buffered(self, arguments: str) -> str:
        if self.surface == "chat":
            body = completion_body("")
            body["choices"][0]["message"]["tool_calls"] = [
                {"id": "c", "type": "function", "function": {"name": "f", "arguments": arguments}}
            ]
        elif self.surface == "responses":
            body = {
                "id": "r",
                "object": "response",
                "output": [{"type": "function_call", "name": "f", "arguments": arguments}],
                "usage": {},
            }
        else:
            body = {
                "id": "m",
                "type": "message",
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "t", "name": "f", "input": json.loads(arguments)}
                ],
                "usage": {"input_tokens": 1, "output_tokens": 1},
            }
        self.upstream.set_json(body)
        response = await self.client.post(self.path, json=self.body, headers=self.seeded.auth)
        assert response.status_code == 200, response.text
        out = response.json()
        if self.surface == "chat":
            return str(out["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"])
        if self.surface == "responses":
            return str(out["output"][0]["arguments"])
        return json.dumps(out["content"][0]["input"])


@pytest.fixture
def exchange(app: Any, client: httpx.AsyncClient, seeded: Seeded, fake_upstream: Any) -> Any:
    install(app)

    def make(surface: str, **options: Any) -> Exchange:
        return Exchange(app, client, seeded, fake_upstream, surface, **options)

    return make


NUMBER = {"type": "number"}
STRING = {"type": "string"}


@pytest.mark.parametrize("surface", SURFACES)
async def test_a_declared_number_is_a_number_at_every_fragment_size(
    surface: str, exchange: Any
) -> None:
    properties = {"phone": NUMBER, "list": {"type": "array", "items": {"type": "integer"}}}
    call = exchange(surface, properties=properties)
    p = await call.placeholder()
    arguments = f'{{"phone": "{p}", "list": ["{p}", "-{p}"], "note": "{p}"}}'
    expected = {"phone": PHONE, "list": [PHONE, -PHONE], "note": DIGITS}
    for size in range(1, len(arguments) + 2):
        assert json.loads(await call.streamed(arguments, size)) == expected, size
    assert json.loads(await call.buffered(arguments)) == expected


@pytest.mark.parametrize("surface", SURFACES)
async def test_a_string_field_gets_text(surface: str, exchange: Any) -> None:
    call = exchange(surface, properties={"phone": STRING}, earlier={"phone": PHONE})
    p = await call.placeholder()
    arguments = f'{{"phone": "{p}"}}'
    assert json.loads(await call.streamed(arguments, 3)) == {"phone": DIGITS}
    assert json.loads(await call.buffered(arguments)) == {"phone": DIGITS}


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("declared", [None, {"anyOf": [NUMBER, STRING]}], ids=["none", "both"])
async def test_an_undeclared_field_goes_by_what_it_held(
    surface: str, declared: dict[str, Any] | None, exchange: Any
) -> None:
    properties = None if declared is None else {"phone": declared, "other": declared}
    call = exchange(surface, properties=properties, earlier={"phone": PHONE})
    p = await call.placeholder()
    arguments = f'{{"phone": "{p}", "other": "{p}"}}'
    expected = {"phone": PHONE, "other": DIGITS}
    assert json.loads(await call.streamed(arguments, 4)) == expected
    assert json.loads(await call.buffered(arguments)) == expected


async def test_a_leading_zero_stays_text(exchange: Any) -> None:
    call = exchange("chat", properties={"vat": NUMBER}, prompt=f"VAT {VAT}")
    p = await call.placeholder(VAT)
    arguments = f'{{"vat": "{p}"}}'
    assert json.loads(await call.streamed(arguments, 3)) == {"vat": VAT}
    assert json.loads(await call.buffered(arguments)) == {"vat": VAT}


@pytest.mark.parametrize(
    ("first", "expected"),
    [(SPACED, PHONE), (DIGITS, PHONE)],
    ids=["prose-first", "digits-first"],
)
async def test_prose_and_a_number_sharing_a_placeholder(
    first: str, expected: int, exchange: Any
) -> None:
    """The number's own digits are written, whichever spelling the map holds."""
    call = exchange(
        "chat",
        properties={"phone": NUMBER, "note": STRING},
        prompt=f"call {first}",
        earlier={"phone": PHONE},
    )
    p = await call.placeholder()
    assert p == await call.placeholder(SPACED)
    out = json.loads(await call.buffered(f'{{"phone": "{p}", "note": "{p}"}}'))
    assert out == {"phone": expected, "note": first}


@pytest.mark.parametrize(
    "arguments",
    [
        '{{"{p}": 1}}',
        '{{"phone": "{{\\"phone\\":\\"{p}\\"}}"}}',
        '{{"phone": "call {p}"}}',
        '{{"phone": "3331234567"}}',
    ],
    ids=["key", "nested-json", "with-words", "no-placeholder"],
)
async def test_what_is_never_unquoted(arguments: str, exchange: Any) -> None:
    call = exchange("chat", properties={"phone": NUMBER})
    p = await call.placeholder()
    text = arguments.format(p=p)
    expected = text.replace(p, DIGITS)
    assert await call.streamed(text, 5) == expected
    assert await call.buffered(text) == expected


async def test_brackets_spelled_as_unicode_escapes(exchange: Any) -> None:
    call = exchange("chat", properties={"phone": NUMBER})
    p = await call.placeholder()
    arguments = '{"phone": "\\u003c' + p[1:-1] + '\\u003E"}'
    for size in (1, 7, 100):
        assert await call.streamed(arguments, size) == f'{{"phone": {DIGITS}}}'
    assert await call.buffered(arguments) == f'{{"phone": {DIGITS}}}'


async def test_anonymise_only_keeps_the_placeholder(app: Any, exchange: Any) -> None:
    from gateway.config import EntityMode, RedactionPolicy

    call = exchange("chat", properties={"phone": NUMBER}, earlier={"phone": PHONE})
    install(app, policy=RedactionPolicy(default_mode=EntityMode.ANONYMISE))
    p = await call.placeholder()
    arguments = f'{{"phone": "{p}"}}'
    assert await call.buffered(arguments) == arguments
    assert await call.streamed(arguments, 3) == arguments


async def test_two_interleaved_calls(
    app: Any, client: httpx.AsyncClient, seeded: Seeded, fake_upstream: Any, exchange: Any
) -> None:
    call = exchange("chat", properties={"phone": NUMBER})
    p = await call.placeholder()
    half = len(p) // 2
    chunks = [
        tool_chunk(f'{{"phone": "{p[:half]}', call=0),
        tool_chunk(f'{{"phone": "{p[:half]}', call=1),
        tool_chunk(f'{p[half:]}"}}', call=0),
        tool_chunk(f'{p[half:]}"}}', call=1),
        tool_chunk("", call=0, finish="tool_calls"),
    ]
    fake_upstream.set_stream(frames(chunks))
    events = await post_stream(client, call.path, {**call.body, "stream": True}, seeded)
    assert json.loads(streamed_arguments(events, 0)) == {"phone": PHONE}
    assert json.loads(streamed_arguments(events, 1)) == {"phone": PHONE}


async def test_a_call_cut_short_loses_nothing(exchange: Any) -> None:
    call = exchange("chat", properties={"phone": NUMBER})
    p = await call.placeholder()
    assert await call.streamed(f'{{"phone": "{p}', 4) == f'{{"phone": "{DIGITS}'


# -- the lexer ------------------------------------------------------------------


def mapping() -> PlaceholderMap:
    placeholders = PlaceholderMap()
    placeholders.add("PHONE", DIGITS, "<PHONE_ABCDEFGHIJ>")
    placeholders.add("NAME", 'Ma"rio', "<NAME_ABCDEFGHIJ>")
    return placeholders


def fragments(text: str, rng: random.Random) -> list[str]:
    out, at = [], 0
    while at < len(text):
        size = rng.randint(1, 9)
        out.append(text[at : at + size])
        at += size
    return out


def lex(text: str, fields: NumberFields, rng: random.Random) -> str:
    lexer = NumberLexer(mapping(), fields)
    out = "".join(lexer.feed(part) for part in fragments(text, rng))
    return out + lexer.finish()


KEYS = ["n", "s", "u", "deep", 'q"k', "é\\"]
LEAVES: list[Any] = [
    "<PHONE_ABCDEFGHIJ>",
    "-<PHONE_ABCDEFGHIJ>",
    "<NAME_ABCDEFGHIJ>",
    'a "quoted" \\ {[,:]} text',
    "x" * (HOLD_MAX + 40),
    "",
    12,
    -1.5,
    True,
    None,
]


def document(rng: random.Random, depth: int = 0) -> Any:
    choice = rng.random()
    if depth < 4 and choice < 0.25:
        return {rng.choice(KEYS): document(rng, depth + 1) for _ in range(rng.randint(0, 4))}
    if depth < 4 and choice < 0.4:
        return [document(rng, depth + 1) for _ in range(rng.randint(0, 4))]
    return rng.choice(LEAVES)


def unquoted(node: Any, name: str | None = None) -> Any:
    """What the document should read as when only ``n`` takes a number."""
    if isinstance(node, dict):
        return {k: unquoted(v, k) for k, v in node.items()}
    if isinstance(node, list):
        return [unquoted(v, name) for v in node]
    if name == "n" and node in ("<PHONE_ABCDEFGHIJ>", "-<PHONE_ABCDEFGHIJ>"):
        return int(node.replace("<PHONE_ABCDEFGHIJ>", DIGITS))
    return node


def test_random_documents_and_random_cuts() -> None:
    rng = random.Random(20261226)
    fields = NumberFields(number_names={"n"}, string_names={"s"})
    for _ in range(600):
        value = {"n": document(rng), "rest": document(rng)}
        spacing = rng.choice([(",", ":"), (", ", ": ")])
        text = json.dumps(value, separators=spacing, ensure_ascii=rng.random() < 0.5)
        assert json.loads(lex(text, fields, rng)) == unquoted(value), text
        # No field can take a number: not a character changes.
        assert lex(text, NumberFields(), rng) == text
        assert lex(text, NumberFields(string_names={"n"}), rng) == text


@pytest.mark.parametrize(
    "text",
    [
        '}}]] {"n": "<PHONE_ABCDEFGHIJ>',
        '{"n" "<NAME_ABCDEFGHIJ>" :: ,, [} "n\\',
        '{"n": "\\q<PHONE_ABCDEFGHIJ>"}{"n": "a\nb"}',
        '"<PHONE_ABCDEFGHIJ>" ["<PHONE_ABCDEFGHIJ>"]',
    ],
)
def test_malformed_text_is_passed_through(text: str) -> None:
    rng = random.Random(1)
    for _ in range(50):
        assert lex(text, NumberFields(number_names={"n"}), rng) == text


def test_two_documents_in_one_stream() -> None:
    text = '{"n": "<PHONE_ABCDEFGHIJ>"}{"n": "<PHONE_ABCDEFGHIJ>"}'
    out = lex(text, NumberFields(number_names={"n"}), random.Random(2))
    assert out == f'{{"n": {DIGITS}}}{{"n": {DIGITS}}}'


def test_a_long_string_is_let_go_and_the_whole_text_agrees() -> None:
    fields = NumberFields(number_names={"n"})
    long = "<PHONE_ABCDEFGHIJ>" * 20
    text = f'{{"n": "{long}"}}'
    lexer = NumberLexer(mapping(), fields)
    assert len(lexer.feed(text[: HOLD_MAX + 20])) > HOLD_MAX
    assert restore_arguments_text(text, mapping(), fields) == f'{{"n": "{DIGITS * 20}"}}'


def test_two_spellings_of_a_number_use_the_maps_original() -> None:
    fields = NumberFields(number_names={"n"})
    fields.record("<PHONE_ABCDEFGHIJ>", "n", "3331234567.5")
    fields.record("<PHONE_ABCDEFGHIJ>", "n", "3331234567.25")
    out = restore_arguments_text('{"n": "<PHONE_ABCDEFGHIJ>"}', mapping(), fields)
    assert out == f'{{"n": {DIGITS}}}'


def test_declarations_are_read_from_every_shape_and_never_fail() -> None:
    fields = NumberFields()
    deep: dict[str, Any] = {"type": "number"}
    for _ in range(5000):
        deep = {"properties": {"d": deep}}
    fields.declare(
        [
            None,
            7,
            {"function": "x", "parameters": [1], "input_schema": {"properties": []}},
            {"type": "function", "function": {"parameters": deep}},
            {
                "parameters": {
                    "$defs": {"T": {"properties": {"in_defs": {"type": "integer"}}}},
                    "definitions": {"U": {"properties": {"old": {"type": ["number", "null"]}}}},
                    "properties": {
                        "tuple": {"prefixItems": [{"type": "number"}]},
                        "one": {"oneOf": [{"type": "string"}]},
                        "all": {"allOf": [{"type": "number"}]},
                        "both": {"type": ["number", "string"]},
                        "odd": {"type": [{}, 3], "items": 4, "anyOf": "no"},
                        "ref": {"$ref": "#/$defs/T"},
                    },
                }
            },
        ]
    )
    assert fields.number_names == {"d", "in_defs", "old", "tuple", "all", "both"}
    assert fields.string_names == {"one", "both"}
    fields.declare({"not": "a list"})


@pytest.mark.parametrize(
    "original",
    ["333.1234567", "12e45678", "1e999", "9" * 40, str(2**64), str(-(2**63) - 1)],
    ids=["dotted", "exponent", "infinite", "huge", "over-u64", "under-i64"],
)
def test_text_that_is_not_a_whole_number_stays_a_string(original: str) -> None:
    placeholders = PlaceholderMap()
    placeholders.add("PHONE", original, "<PHONE_ABCDEFGHIJ>")
    text = '{"n": "<PHONE_ABCDEFGHIJ>"}'
    out = restore_arguments_text(text, placeholders, NumberFields(number_names={"n"}))
    assert out == f'{{"n": "{original}"}}'


@pytest.mark.parametrize("original", [str(2**64 - 1), str(-(2**63))])
def test_the_widest_whole_numbers_are_numbers(original: str) -> None:
    placeholders = PlaceholderMap()
    placeholders.add("PHONE", original, "<PHONE_ABCDEFGHIJ>")
    fields = NumberFields(number_names={"n"})
    out = restore_arguments_text('{"n": "<PHONE_ABCDEFGHIJ>"}', placeholders, fields)
    assert out == f'{{"n": {original}}}'


@pytest.mark.parametrize("literal", ["1e999", "9" * 40])
def test_a_recorded_number_too_large_to_write_stays_a_string(literal: str) -> None:
    placeholders = PlaceholderMap()
    placeholders.add("PHONE", literal, "<PHONE_ABCDEFGHIJ>")
    fields = NumberFields(number_names={"n"})
    fields.record("<PHONE_ABCDEFGHIJ>", "n", literal)
    out = restore_arguments_text('{"n": "<PHONE_ABCDEFGHIJ>"}', placeholders, fields)
    assert out == f'{{"n": "{literal}"}}'


def test_a_fraction_needs_a_recorded_literal_for_every_placeholder() -> None:
    placeholders = PlaceholderMap()
    placeholders.add("A", "12", "<A_ABCDEFGHIJ>")
    placeholders.add("B", "34", "<B_ABCDEFGHIJ>")
    fields = NumberFields(number_names={"n"})
    fields.record("<A_ABCDEFGHIJ>", "n", "12")
    text = '{"n": "<A_ABCDEFGHIJ>.<B_ABCDEFGHIJ>"}'
    assert restore_arguments_text(text, placeholders, fields) == '{"n": "12.34"}'
    fields.record("<B_ABCDEFGHIJ>", "n", "34")
    assert restore_arguments_text(text, placeholders, fields) == '{"n": 12.34}'


async def test_a_value_found_in_prose_comes_back_as_the_number_it_was(
    app: Any, exchange: Any
) -> None:
    """12345 is too short to be asked about as a number; the known-values pass finds it."""
    call = exchange("chat", prompt="pin 12345", earlier={"code": 12345})
    fake = FakeDetector({"12345": "PIN"})
    app.state.redactor = fake.redactor()
    p = await call.placeholder("pin 12345")
    p = p.removeprefix("pin ")
    assert json.loads(await call.buffered(f'{{"code": "{p}"}}')) == {"code": 12345}


async def test_a_name_declared_both_ways_goes_by_the_placeholder(app: Any, exchange: Any) -> None:
    other = "987654321"
    call = exchange(
        "chat",
        properties={"phone": {"anyOf": [NUMBER, STRING]}},
        prompt=f"call {DIGITS} or {other}",
        earlier={"phone": PHONE},
    )
    app.state.redactor = FakeDetector({DIGITS: "PHONE_NUMBER", other: "PHONE_NUMBER"}).redactor()
    a, b = await call.placeholder(DIGITS), await call.placeholder(other)
    assert json.loads(await call.buffered(f'{{"phone": "{a}"}}')) == {"phone": PHONE}
    assert json.loads(await call.buffered(f'{{"phone": "{b}"}}')) == {"phone": other}
    assert json.loads(await call.streamed(f'{{"phone": "{b}"}}', 4)) == {"phone": other}


@pytest.mark.parametrize("closer", ["function_call_arguments.done", "output_item.done"])
async def test_a_closed_call_does_not_affect_the_next(
    closer: str,
    client: httpx.AsyncClient,
    seeded: Seeded,
    fake_upstream: Any,
    exchange: Any,
) -> None:
    call = exchange("responses", properties={"phone": NUMBER})
    p = await call.placeholder()
    cut, whole = '{"a": "x', f'{{"phone": "{p}"}}'
    events: list[dict[str, Any]] = []
    for index, arguments in enumerate((cut, whole)):
        events.append(
            {
                "type": "response.function_call_arguments.delta",
                "delta": arguments,
                "output_index": index,
            }
        )
        done: dict[str, Any] = {"type": f"response.{closer}", "output_index": index}
        if closer == "output_item.done":
            done["item"] = {"type": "function_call", "name": "f", "arguments": arguments}
        else:
            done["arguments"] = arguments
        events.append(done)
    fake_upstream.set_stream(event_frames(events))
    got = await post_stream(client, call.path, {**call.body, "stream": True}, seeded)
    second = "".join(
        e["delta"]
        for e in got
        if e["type"] == "response.function_call_arguments.delta" and e["output_index"] == 1
    )
    assert second == f'{{"phone": {DIGITS}}}'


async def test_one_choice_finishing_leaves_the_others_call_open(
    client: httpx.AsyncClient, seeded: Seeded, fake_upstream: Any, exchange: Any
) -> None:
    call = exchange("chat", properties={"phone": NUMBER})
    p = await call.placeholder()

    def chunk(choice: int, arguments: str, finish: str | None = None) -> dict[str, Any]:
        out = tool_chunk(arguments, finish=finish)
        out["choices"][0]["index"] = choice
        return out

    # Choice 1 is inside a string that names a key when choice 0 finishes.
    chunks = [
        chunk(1, '{"pho'),
        chunk(0, "{}", "tool_calls"),
        chunk(1, f'ne": "{p}"}}', "tool_calls"),
    ]
    fake_upstream.set_stream(frames(chunks))
    events = await post_stream(client, call.path, {**call.body, "stream": True}, seeded)
    second = "".join(
        c["function"].get("arguments") or ""
        for e in events
        for choice in e["choices"]
        if choice["index"] == 1
        for c in choice["delta"].get("tool_calls") or []
    )
    assert second == f'{{"phone": {DIGITS}}}'
