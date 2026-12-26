"""Text a request carries beside its messages: chat ``prediction``, Responses prompt variables."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import Seeded
from gateway.accounting.tokens import HeuristicTokenEstimator
from gateway.models import ModelDef
from gateway.redaction.http import screened_texts
from gateway.schemas import ChatCompletionRequest, ResponsesRequest
from helpers import completion_body
from test_redaction_http import FakeDetector

NAME = "Mario Rossi"
LONG = "word " * 1_000
USER = [{"role": "user", "content": "Rewrite the file"}]


@pytest.fixture
def send(app: Any, client: httpx.AsyncClient, seeded: Seeded, fake_upstream: Any) -> Any:
    """Post a body and return what the provider received."""

    async def call(path: str, body: dict[str, Any], *, hide: bool = True) -> dict[str, Any]:
        app.state.redactor = FakeDetector({NAME: "PERSON"} if hide else {}).redactor()
        app.state.redaction = None
        fake_upstream.set_json(
            completion_body("ok")
            if "chat" in path
            else {"id": "r", "object": "response", "output": [], "usage": {}}
        )
        response = await client.post(
            path, json={"model": seeded.model.name, **body}, headers=seeded.auth
        )
        assert response.status_code == 200, response.text
        sent: dict[str, Any] = fake_upstream.last_body
        return sent

    return call


@pytest.fixture
def chat(send: Any) -> Any:
    async def call(prediction: Any, messages: Any = USER, **options: Any) -> dict[str, Any]:
        body = {"messages": messages, "prediction": prediction}
        sent: dict[str, Any] = await send("/v1/chat/completions", body, **options)
        return sent

    return call


@pytest.fixture
def responses(send: Any) -> Any:
    async def call(prompt: Any, input: Any = "Hello", **options: Any) -> dict[str, Any]:
        sent: dict[str, Any] = await send(
            "/v1/responses", {"input": input, "prompt": prompt}, **options
        )
        return sent

    return call


def turns(sent: dict[str, Any], key: str = "messages") -> list[Any]:
    return [m for m in sent[key] if m["role"] != "system"]


async def test_a_prediction_is_screened(chat: Any) -> None:
    sent = await chat({"type": "content", "content": f"owner: {NAME}"})
    assert NAME not in str(sent)
    assert sent["prediction"]["type"] == "content"
    assert sent["prediction"]["content"].startswith("owner: <PERSON_")
    assert turns(sent) == USER


async def test_a_prediction_in_parts_is_screened(chat: Any) -> None:
    parts = [{"type": "text", "text": "a"}, {"type": "text", "text": f"b {NAME}"}]
    sent = await chat({"type": "content", "content": parts})
    first, second = sent["prediction"]["content"]
    assert first == parts[0]
    assert second["type"] == "text" and second["text"].startswith("b <PERSON_")


async def test_a_prediction_gets_the_placeholder_of_the_messages(chat: Any) -> None:
    messages = [{"role": "user", "content": NAME}]
    sent = await chat({"type": "content", "content": NAME}, messages)
    assert turns(sent)[0]["content"] == sent["prediction"]["content"] != NAME


@pytest.mark.parametrize(
    "prediction", [None, "text", [], {}, {"type": "content"}, {"type": "content", "content": None}]
)
async def test_a_prediction_with_nothing_to_read_is_forwarded(chat: Any, prediction: Any) -> None:
    sent = await chat(prediction, [{"role": "user", "content": NAME}])
    assert sent["prediction"] == prediction
    assert len(turns(sent)) == 1


async def test_a_clean_prediction_is_unchanged(chat: Any) -> None:
    prediction = {"type": "content", "content": f"owner: {NAME}"}
    assert (await chat(prediction, hide=False))["prediction"] == prediction


async def test_no_prediction_is_not_added(send: Any) -> None:
    assert "prediction" not in await send("/v1/chat/completions", {"messages": USER})


def test_privacy_conditions_read_both_fields() -> None:
    chat = ChatCompletionRequest(
        model="m", messages=USER, prediction={"type": "content", "content": "p"}
    )
    assert screened_texts(chat.as_messages()) == ["Rewrite the file", "p"]
    prompt = {"id": "x", "variables": {"a": "one", "b": {"type": "input_text", "text": "two"}}}
    body = ResponsesRequest(model="m", input="in", instructions="sys", prompt=prompt)
    assert screened_texts(body.as_messages()) == ["sys", "in", "one", "two"]


async def test_prompt_variables_are_screened(responses: Any) -> None:
    prompt = {
        "id": "pmpt_1",
        "version": "2",
        "variables": {
            "who": NAME,
            "type": "text",
            "part": {"type": "input_text", "text": f"ask {NAME}"},
            "file": {"type": "input_file", "file_id": "f1", "filename": f"{NAME}.pdf"},
        },
    }
    sent = await responses(prompt)
    assert NAME not in str(sent)
    got = sent["prompt"]
    assert (got["id"], got["version"]) == ("pmpt_1", "2")
    assert list(got["variables"]) == ["who", "type", "part", "file"]
    assert got["variables"]["who"].startswith("<PERSON_")
    assert got["variables"]["type"] == "text"
    assert got["variables"]["part"]["type"] == "input_text"
    assert got["variables"]["file"]["file_id"] == "f1"
    assert got["variables"]["file"]["filename"].endswith(".pdf")
    assert sent["input"] == "Hello"


async def test_prompt_variables_are_not_added_to_the_input(responses: Any) -> None:
    items = [{"role": "user", "content": "Hello"}]
    sent = await responses({"id": "p", "variables": {"who": NAME}}, items)
    assert turns(sent, "input") == items


@pytest.mark.parametrize(
    "prompt", [None, {"id": "p"}, {"id": "p", "variables": None}, {"id": "p", "variables": {}}]
)
async def test_a_prompt_without_variables_is_forwarded(responses: Any, prompt: Any) -> None:
    assert (await responses(prompt))["prompt"] == prompt


def test_an_image_variable_is_not_counted_by_its_size() -> None:
    part = {"type": "input_image", "image_url": "data:image/png;base64," + "A" * 200_000}
    count = HeuristicTokenEstimator().count_messages
    alone = ResponsesRequest(model="m", input="in", prompt={"id": "p", "variables": {"v": part}})
    listed = [{"role": "user", "content": "in"}, {"role": "user", "content": [part]}]
    assert count(alone.as_messages()) == count(listed) < 2_000


@pytest.mark.parametrize(
    ("path", "extra", "status"),
    [
        ("/v1/chat/completions", {"prediction": {"type": "content", "content": LONG}}, 200),
        ("/v1/responses", {"prompt": {"id": "p", "variables": {"v": LONG}}}, 400),
    ],
)
async def test_what_counts_towards_the_input_limit(
    app: Any,
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Any,
    fake_upstream: Any,
    path: str,
    extra: dict[str, Any],
    status: int,
) -> None:
    """A stored prompt's variables are input; a prediction is not."""
    async with session_factory() as db:
        model = await db.get(ModelDef, seeded.model.id)
        model.max_input_tokens = 500
        await db.commit()
    fake_upstream.set_json(completion_body("ok"))
    key = "messages" if "chat" in path else "input"
    response = await client.post(
        path, json={"model": seeded.model.name, key: USER, **extra}, headers=seeded.auth
    )
    assert response.status_code == status, response.text
    if status == 400:
        assert response.json()["error"]["code"] == "prompt_too_long"
