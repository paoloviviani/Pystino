"""Every kind of item the three surfaces forward is screened, and nothing else in it.

Each case is one message or item. ``T`` marks a string that must be hidden, ``K``
one that must be left alone although it holds the same value, and :class:`Json`
a field that holds JSON as text.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from gateway.config import EntityMode, KeywordList, RedactionPolicy
from gateway.redaction.http import RestoreStage, screened_texts
from gateway.redaction.noop import NoOpRedactor
from gateway.sse.events import SSEEvent
from llmp_shared import PlaceholderMap
from test_redaction_http import FakeDetector

VALUE = "3331234567"


class _Mark(str):
    pass


T = _Mark("T")
K = _Mark("K")


class Json:
    def __init__(self, value: Any) -> None:
        self.value = value


def fill(node: Any, hidden: str) -> Any:
    if node is T:
        return hidden
    if node is K:
        return VALUE
    if isinstance(node, Json):
        return json.dumps(fill(node.value, hidden))
    if isinstance(node, dict):
        return {key: fill(value, hidden) for key, value in node.items()}
    if isinstance(node, list):
        return [fill(value, hidden) for value in node]
    return node


def user(*blocks: dict[str, Any]) -> dict[str, Any]:
    return {"role": "user", "content": list(blocks)}


def result(kind: str, content: Any) -> dict[str, Any]:
    return user({"type": kind, "tool_use_id": K, "content": content, "cache_control": {"type": K}})


TEXT = {"type": "text", "text": T}
DOCUMENT = {
    "type": "document",
    "title": T,
    "context": T,
    "source": {"type": "text", "media_type": "text/plain", "data": T},
}

CASES: dict[str, dict[str, Any]] = {
    # -- chat completions
    "chat arguments object": {
        "role": "assistant",
        "tool_calls": [{"id": K, "function": {"name": K, "arguments": {"phone": T}}}],
    },
    "chat custom tool": {
        "role": "assistant",
        "tool_calls": [{"id": K, "type": "custom", "custom": {"name": K, "input": T}}],
    },
    "chat function_call": {
        "role": "assistant",
        "function_call": {"name": K, "arguments": Json({"phone": T})},
    },
    "chat role function": {"role": "function", "name": K, "content": T},
    "chat content object": {"role": "tool", "tool_call_id": K, "content": {"phone": T}},
    "chat content one block": {"role": "user", "content": dict(TEXT)},
    "chat refusal": {"role": "assistant", "refusal": T},
    "chat refusal part": {"role": "assistant", "content": [{"type": "refusal", "refusal": T}]},
    "chat file part": user({"type": "file", "file": {"filename": T, "file_data": K}}),
    "chat image part": user({"type": "image_url", "image_url": {"url": K}}),
    # -- responses
    "output_text sent back": {
        "type": "message",
        "role": "assistant",
        "id": K,
        "status": "completed",
        "content": [
            {
                "type": "output_text",
                "text": T,
                "annotations": [{"type": "url_citation", "title": T, "url": K}],
            }
        ],
    },
    "input_file": user({"type": "input_file", "filename": T, "file_id": K, "file_url": K}),
    "custom_tool_call": {"type": "custom_tool_call", "call_id": K, "name": K, "input": T},
    "custom_tool_call_output": {"type": "custom_tool_call_output", "call_id": K, "output": T},
    "custom_tool_call_output parts": {
        "type": "custom_tool_call_output",
        "output": [{"type": "input_text", "text": T}, {"type": "input_image", "image_url": K}],
    },
    "tool_search_call": {"type": "tool_search_call", "arguments": {"query": T}},
    "mcp_call": {
        "type": "mcp_call",
        "id": K,
        "name": K,
        "server_label": K,
        "arguments": Json({"phone": T}),
        "output": T,
        "error": T,
    },
    "mcp_call protocol error": {
        "type": "mcp_call",
        "error": {"type": "mcp_protocol_error", "code": 1, "message": T},
    },
    "mcp_call execution error": {
        "type": "mcp_call",
        "error": {"type": "mcp_tool_execution_error", "content": [TEXT]},
    },
    "mcp_list_tools": {"type": "mcp_list_tools", "server_label": K, "tools": [], "error": T},
    "mcp_approval_request": {"type": "mcp_approval_request", "arguments": Json({"a": T})},
    "mcp_approval_response": {"type": "mcp_approval_response", "id": K, "reason": T},
    "local_shell_call": {
        "type": "local_shell_call",
        "call_id": K,
        "action": {
            "type": "exec",
            "command": ["echo", T],
            "env": {"PHONE": T},
            "working_directory": T,
            "user": T,
        },
    },
    "local_shell_call_output": {"type": "local_shell_call_output", "output": T},
    "shell_call": {"type": "shell_call", "call_id": K, "action": {"commands": [T]}},
    "shell_call_output": {
        "type": "shell_call_output",
        "output": [{"stdout": T, "stderr": T, "outcome": {"type": "exit", "exit_code": 0}}],
    },
    "apply_patch_call": {
        "type": "apply_patch_call",
        "operation": {"type": "update_file", "path": T, "diff": T},
    },
    "apply_patch_call_output": {"type": "apply_patch_call_output", "status": K, "output": T},
    "code_interpreter_call": {
        "type": "code_interpreter_call",
        "container_id": K,
        "code": T,
        "outputs": [{"type": "logs", "logs": T}, {"type": "image", "url": K}],
    },
    "file_search_call": {
        "type": "file_search_call",
        "queries": [T],
        "results": [{"file_id": K, "filename": T, "text": T, "attributes": {"owner": T}}],
    },
    "web_search_call": {
        "type": "web_search_call",
        "action": {"type": "search", "query": T, "queries": [T], "sources": [{"url": K}]},
        "results": [
            {"type": "text_result", "title": T, "snippet": T, "url": K},
            {"type": "image_result", "caption": T, "image_url": K, "source_website_url": K},
        ],
    },
    "web_search_call find": {
        "type": "web_search_call",
        "action": {"type": "find_in_page", "pattern": T, "url": K},
    },
    "computer_call": {
        "type": "computer_call",
        "call_id": K,
        "action": {"type": "type", "text": T},
        "actions": [{"type": "type", "text": T}],
    },
    "image_generation_call": {
        "type": "image_generation_call",
        "result": K,
        "revised_prompt": T,
        "error": {"code": K, "message": T},
    },
    "program_output": {"type": "program_output", "call_id": K, "result": T},
    "clock_call_output": {"type": "clock_call_output", "call_id": K, "output": T},
    "reasoning": {
        "type": "reasoning",
        "id": K,
        "encrypted_content": K,
        "summary": [{"type": "summary_text", "text": T}],
        "content": [{"type": "reasoning_text", "text": T}],
    },
    "browser_state": result(
        "tool_result",
        [
            {
                "type": "browser_state",
                "tabs": [{"tab_id": K, "title": T, "url": T, "active": True}],
                "state_changes": [
                    {"type": "tab_opened", "tab_id": K},
                    {"type": "download_completed", "download_id": K, "url": T, "path": T},
                    {"type": "download_failed", "download_id": K, "url": T, "error": T},
                ],
            }
        ],
    ),
    "video_read_call_output": {"type": "video_read_call_output", "call_id": K, "output": T},
    "video_metadata_call_output": {
        "type": "video_metadata_call_output",
        "call_id": K,
        "output": T,
    },
    # -- items without a role also take a message's fields
    "function_call with content": {"type": "function_call", "call_id": K, "content": T},
    "function_call_output with content": {
        "type": "function_call_output",
        "call_id": K,
        "content": [TEXT],
        "reasoning_content": T,
    },
    "reasoning item text": {"type": "reasoning", "reasoning_text": T, "refusal": T},
    # -- messages
    "document": user(DOCUMENT),
    "document content": user(
        {"type": "document", "source": {"type": "content", "content": [TEXT]}}
    ),
    "document content string": user(
        {"type": "document", "source": {"type": "content", "content": T}}
    ),
    "document base64": user(
        {
            "type": "document",
            "title": T,
            "source": {"type": "base64", "media_type": K, "data": K},
        }
    ),
    "document in tool_result": result("tool_result", [DOCUMENT]),
    "search_result": user({"type": "search_result", "title": T, "source": T, "content": [TEXT]}),
    "citations": {
        "role": "assistant",
        "content": [
            {
                "type": "text",
                "text": T,
                "citations": [
                    {"type": "char_location", "cited_text": T, "document_title": T},
                    {
                        "type": "search_result_location",
                        "cited_text": T,
                        "source": T,
                        "title": T,
                    },
                    {
                        "type": "web_search_result_location",
                        "cited_text": K,
                        "title": K,
                        "url": K,
                        "encrypted_index": K,
                    },
                ],
            }
        ],
    },
    # -- left whole: the provider wrote these and checks them
    "mcp_tool_result": result("mcp_tool_result", [{"type": "text", "text": K}]),
    "mcp_tool_result string": result("mcp_tool_result", K),
    "mcp_tool_result as the content": {
        "role": "assistant",
        "content": {"type": "mcp_tool_result", "content": K, "text": K},
    },
    "web_fetch_tool_result": result(
        "web_fetch_tool_result",
        {
            "type": "web_fetch_result",
            "url": K,
            "retrieved_at": K,
            "content": {"type": "document", "title": K, "source": {"type": "text", "data": K}},
        },
    ),
    "code_execution_tool_result": result(
        "code_execution_tool_result",
        {
            "type": "code_execution_result",
            "stdout": K,
            "stderr": K,
            "return_code": 0,
            "content": [{"type": "code_execution_output", "file_id": K}],
        },
    ),
    "bash_code_execution_tool_result": result(
        "bash_code_execution_tool_result",
        {"type": "bash_code_execution_result", "stdout": K, "stderr": K},
    ),
    "text_editor view": result(
        "text_editor_code_execution_tool_result",
        {"type": "text_editor_code_execution_view_result", "file_type": "text", "content": K},
    ),
    "text_editor view image": result(
        "text_editor_code_execution_tool_result",
        {"type": "text_editor_code_execution_view_result", "file_type": "image", "content": K},
    ),
    "text_editor replace": result(
        "text_editor_code_execution_tool_result",
        {"type": "text_editor_code_execution_str_replace_result", "lines": [K]},
    ),
    "text_editor error": result(
        "text_editor_code_execution_tool_result",
        {"type": "text_editor_code_execution_tool_result_error", "error_message": K},
    ),
    "tool_search_tool_result": result(
        "tool_search_tool_result",
        {"type": "tool_search_tool_result_error", "error_message": K},
    ),
    "advisor_tool_result": result("advisor_tool_result", {"type": "advisor_result", "text": K}),
    "web_search_tool_result": result(
        "web_search_tool_result",
        [{"type": "web_search_result", "title": K, "url": K, "encrypted_content": K}],
    ),
    "encrypted code execution": result(
        "code_execution_tool_result",
        {"type": "encrypted_code_execution_result", "encrypted_stdout": K, "stderr": K},
    ),
    "thinking": {
        "role": "assistant",
        "content": [{"type": "thinking", "thinking": K, "signature": K}],
    },
    "program": {"type": "program", "code": K, "fingerprint": K},
    "compaction": {"type": "compaction", "encrypted_content": K},
    "unknown item": {"type": "something_new", "input": K},
}


def prompt() -> dict[str, Any]:
    return {"role": "user", "content": "nothing to hide here"}


@pytest.mark.parametrize("name", CASES)
async def test_each_kind_is_screened_and_nothing_else(name: str) -> None:
    detector = FakeDetector({VALUE: "PHONE_NUMBER"})
    case = CASES[name]
    hidden = (
        await detector.redactor().redact_request([{"role": "user", "content": VALUE}])
    ).messages[0]["content"]
    assert hidden != VALUE
    sent = [prompt(), fill(case, VALUE)]
    original = json.dumps(sent)

    outcome = await detector.redactor().redact_request(sent)

    assert outcome.messages[1] == fill(case, str(hidden))
    assert json.dumps(sent) == original
    # What the privacy pipelines read, under any redactor.
    screened = screened_texts(sent)
    assert (VALUE in screened) == (hidden in json.dumps(outcome.messages))


@pytest.mark.parametrize("name", CASES)
async def test_an_item_with_nothing_to_hide_is_byte_identical(name: str) -> None:
    sent = [fill(CASES[name], VALUE)]
    outcome = await FakeDetector().redactor().redact_request(sent)
    assert json.dumps(outcome.messages) == json.dumps(sent)


def call(arguments: str) -> dict[str, Any]:
    return {"type": "function_call", "call_id": "c", "name": "f", "arguments": arguments}


@pytest.mark.parametrize("number", ["1e999", "-1e999", "1.5e400"])
async def test_a_number_that_is_not_finite_leaves_the_arguments_as_text(number: str) -> None:
    raw = f'{{"phone": "{VALUE}", "big": {number}}}'
    detector = FakeDetector({VALUE: "PHONE_NUMBER"})
    outcome = await detector.redactor().redact_request([call(raw)])
    arguments = outcome.messages[0]["arguments"]
    assert VALUE not in arguments
    assert arguments.endswith(f'"big": {number}}}')
    assert raw in screened_texts([call(raw)])


async def test_a_shadowed_value_is_read_by_the_privacy_pipelines() -> None:
    raw = f'{{"a": {{"b": "first", "b": "{VALUE}", "b": "last"}}, "c": 1234567, "c": 2}}'
    screened = screened_texts([call(raw)])
    assert {VALUE, "first", "last", "1234567"} <= set(screened)
    # Forwarded as decoded, without the values it shadows.
    outcome = await FakeDetector().redactor().redact_request([call(raw)])
    assert json.loads(outcome.messages[0]["arguments"]) == {"a": {"b": "last"}, "c": 2}
    assert (await NoOpRedactor().redact_request([call(raw)])).messages == [call(raw)]


@pytest.mark.parametrize(
    "frame",
    [
        SSEEvent(event="ping"),
        SSEEvent(id="7"),
        SSEEvent(retry=100),
        SSEEvent(data_lines=[""]),
        SSEEvent(comments=[" ping"]),
    ],
    ids=["event", "id", "retry", "empty data", "comment"],
)
async def test_a_frame_without_data_releases_nothing(frame: SSEEvent) -> None:
    placeholders = PlaceholderMap()
    placeholders.add("PERSON", "Mario", "<PERSON_ABCDEFGHIJ>")
    stage = RestoreStage(placeholders, tail_size=18)

    def part(text: str) -> SSEEvent:
        return SSEEvent.from_json({"choices": [{"index": 0, "delta": {"content": text}}]})

    async def source() -> AsyncIterator[SSEEvent]:
        yield part("hi <PERSON_")
        yield frame
        yield part("ABCDEFGHIJ> bye")
        yield SSEEvent.done()

    events = [event async for event in stage(source())]
    assert frame in events
    text = "".join(
        e.json()["choices"][0]["delta"]["content"] for e in events if isinstance(e.json(), dict)
    )
    assert text == "hi Mario bye"


PHONE = "PHONE_NUMBER"


@pytest.mark.parametrize(
    ("kind", "extra"),
    [("server_tool_use", {}), ("mcp_tool_use", {"server_name": "s"})],
)
async def test_a_provider_run_tool_turn_is_kept_as_the_model_wrote_it(
    kind: str, extra: dict[str, Any]
) -> None:
    result_kind = "mcp_tool_result" if kind == "mcp_tool_use" else "web_fetch_tool_result"
    turn = {
        "role": "assistant",
        "content": [
            {"type": kind, "id": "t1", "name": "f", "input": {"q": VALUE}, **extra},
            {"type": result_kind, "tool_use_id": "t1", "content": [{"type": "text", "text": "ok"}]},
            {"type": "thinking", "thinking": "hm", "signature": "sig"},
            {"type": "text", "text": "Done."},
        ],
    }
    detector = FakeDetector({VALUE: PHONE})
    outcome = await detector.redactor().redact_request([prompt(), turn])
    assert json.dumps(outcome.messages[1]) == json.dumps(turn)
    assert all(VALUE not in text for request in detector.requests for text in request["texts"])
    # The privacy pipelines still read it.
    assert VALUE in screened_texts([turn])

    # A value hidden elsewhere in the request is hidden here too.
    mine = {"role": "user", "content": f"call {VALUE}"}
    outcome = await detector.redactor().redact_request([mine, turn])
    hidden = outcome.messages[0]["content"].removeprefix("call ")
    assert hidden != VALUE
    assert outcome.messages[1]["content"][0]["input"] == {"q": hidden}
    assert outcome.messages[1]["content"][1:] == turn["content"][1:]


async def test_the_gateways_own_keywords_do_not_match_a_provider_run_tools_input() -> None:
    keyword = KeywordList(name="CODENAME", words=["Heron"], mode=EntityMode.ANONYMISE)
    turn = {
        "role": "assistant",
        "content": [
            {"type": "server_tool_use", "id": "t", "name": "f", "input": {"q": "Heron"}},
        ],
    }
    redactor = FakeDetector().redactor(policy=RedactionPolicy(keywords=[keyword]))
    outcome = await redactor.redact_request([turn])
    assert outcome.messages == [turn]


@pytest.mark.parametrize("holder", ["file", "input_file"])
@pytest.mark.parametrize("extension", [".pdf", ".docx", ".mp4"])
async def test_a_file_name_keeps_its_extension(holder: str, extension: str) -> None:
    def part(name: str) -> dict[str, Any]:
        if holder == "file":
            return user({"type": "file", "file": {"filename": name, "file_data": "x"}})
        return user({"type": "input_file", "filename": name, "file_id": "f"})

    def name_of(message: dict[str, Any]) -> str:
        block = message["content"][0]
        return str(block.get("file", block)["filename"])

    sent = part(f"{VALUE}{extension}")
    # The detector takes the extension for part of the value if it is sent.
    detector = FakeDetector({f"{VALUE}{extension}": PHONE, VALUE: PHONE})
    outcome = await detector.redactor().redact_request([sent])
    name = name_of(outcome.messages[0])
    assert VALUE not in name
    assert name.endswith(extension) and name != extension
    assert VALUE in screened_texts([sent])

    # The same stem found only elsewhere in the request is hidden too.
    mine = {"role": "user", "content": f"call {VALUE}"}

    class OnlyInProse(FakeDetector):
        def _handle(self, request: httpx.Request) -> httpx.Response:
            texts = json.loads(request.content)["texts"]
            findings = [
                {
                    "index": i,
                    "spans": [{"start": 5, "end": len(t), "entity_type": PHONE, "score": 0.9}]
                    if t.startswith("call ")
                    else [],
                }
                for i, t in enumerate(texts)
            ]
            return httpx.Response(200, json={"findings": findings, "engine": "fake"})

    outcome = await OnlyInProse().redactor().redact_request([mine, sent])
    hidden = outcome.messages[0]["content"].removeprefix("call ")
    assert name_of(outcome.messages[1]) == f"{hidden}{extension}"


@pytest.mark.parametrize("name", [VALUE, f"a.{VALUE}", ".pdf", f"{VALUE}.", "mario.rossi"])
async def test_a_name_without_an_extension_is_screened_whole(name: str) -> None:
    sent = user({"type": "input_file", "filename": name})
    assert screened_texts([sent]) == [name]


async def test_an_item_with_a_role_and_a_type_is_counted_once() -> None:
    item = {
        "type": "reasoning",
        "role": "assistant",
        "content": [{"type": "reasoning_text", "text": VALUE}],
    }
    assert screened_texts([item]) == [VALUE]
    outcome = await FakeDetector({VALUE: PHONE}).redactor().redact_request([item])
    assert outcome.entity_count == 1
