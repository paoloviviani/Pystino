"""A tool call's argument is screened alone, so its field name goes with it.

``{"partita_iva": "00743110157"}`` reaches the detector as eleven bare digits,
which it rightly ignores unless it is told what field they were in.
"""

from __future__ import annotations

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
    assert request["keys"] == ["customer partita_iva", "customer codes"]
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
    assert detector.requests[0]["keys"] == ["customer partita_iva", "customer codes"]


def test_keys_must_match_the_texts() -> None:
    with pytest.raises(ValidationError):
        DetectionRequest(texts=["a", "b"], keys=["x"])
