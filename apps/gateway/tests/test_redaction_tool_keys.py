"""A tool call's argument is screened alone, so its field name goes with it.

``{"partita_iva": "00743110157"}`` reaches the detector as eleven bare digits,
which it rightly ignores unless it is told what field they were in.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from gateway.redaction.http import screened_texts
from llmp_shared import DetectionRequest
from pydantic import ValidationError
from test_redaction_http import FakeDetector

VAT = "00743110157"
ARGUMENTS = f'{{"customer": {{"partita_iva": "{VAT}", "codes": ["{VAT}"]}}}}'
INPUT = {"customer": {"partita_iva": VAT, "codes": [VAT]}}

SURFACES = {
    "chat": {
        "role": "assistant",
        "tool_calls": [{"function": {"name": "f", "arguments": ARGUMENTS}}],
    },
    "responses": {"type": "function_call", "name": "f", "arguments": ARGUMENTS},
    "messages": {
        "role": "assistant",
        "content": [{"type": "tool_use", "id": "t", "name": "f", "input": INPUT}],
    },
}


@pytest.mark.parametrize("message", SURFACES.values(), ids=SURFACES.keys())
async def test_keys_reach_the_detector(message: dict[str, Any]) -> None:
    detector = FakeDetector({VAT: "IT_VAT_CODE"})
    outcome = await detector.redactor().redact_request([message])
    [request] = detector.requests
    assert request["texts"] == [VAT, VAT]
    assert request["keys"] == ["customer\x1fpartita_iva", "customer\x1fcodes"]
    assert VAT not in str(outcome.messages)


async def test_plain_text_sends_no_keys() -> None:
    detector = FakeDetector()
    await detector.redactor().redact_request([{"role": "user", "content": VAT}])
    assert detector.requests[0]["keys"] is None


async def test_the_cache_keeps_keys_apart() -> None:
    detector = FakeDetector()
    redactor = detector.redactor()

    async def ask(field: str) -> None:
        call = {"name": "f", "arguments": f'{{"{field}": "{VAT}"}}'}
        await redactor.redact_request([{"role": "assistant", "tool_calls": [{"function": call}]}])

    await ask("size")
    await ask("size")
    assert detector.call_count == 1
    await ask("piva")
    await redactor.redact_request([{"role": "user", "content": VAT}])
    assert detector.call_count == 3


async def test_the_pipelines_texts_keep_their_keys() -> None:
    detector = FakeDetector()
    await detector.redactor().detect(screened_texts([SURFACES["chat"]]))
    assert detector.requests[0]["keys"] == ["customer\x1fpartita_iva", "customer\x1fcodes"]


def test_keys_must_match_the_texts() -> None:
    with pytest.raises(ValidationError):
        DetectionRequest(texts=["a", "b"], keys=["x"])


async def call(detector: FakeDetector, arguments: str) -> None:
    message = {"role": "assistant", "tool_calls": [{"function": {"arguments": arguments}}]}
    await detector.redactor().redact_request([message])


async def test_a_huge_key_is_not_copied_for_every_leaf() -> None:
    detector = FakeDetector()
    leaves = {f"leaf{i}": f"v{i}" for i in range(5000)}
    await call(detector, json.dumps({"k" * 200_000: {"deep" * 100: leaves}}))
    keys = [key for request in detector.requests for key in request["keys"]]
    assert len(keys) == 5000
    assert max(map(len, keys)) <= 200
    assert keys[0].endswith("\x1fleaf0")


async def test_a_lone_surrogate_in_a_key_is_posted() -> None:
    detector = FakeDetector()
    await call(detector, '{"\\ud800": "hello"}')
    assert detector.requests[0]["keys"] == ["?"]
