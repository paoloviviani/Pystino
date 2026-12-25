"""A policy may hide both Italian VAT types, and the detector then reports one number twice."""

from __future__ import annotations

import json

import httpx
import pytest
from gateway.config import EntityMode, EntityPolicy, RedactionPolicy
from gateway.redaction.http import resolve_overlaps
from llmp_shared import EntitySpan
from test_redaction_http import FakeDetector

VAT = "00743110157"
TYPES = ("IT_VAT_CODE", "IT_VAT_CODE_IN_CONTEXT")


class BothTypes(FakeDetector):
    def __init__(self, order: tuple[str, ...]) -> None:
        super().__init__()
        self.order = order

    def _handle(self, request: httpx.Request) -> httpx.Response:
        findings = []
        for index, text in enumerate(json.loads(request.content)["texts"]):
            at = text.find(VAT)
            spans = [
                {"start": at, "end": at + len(VAT), "entity_type": kind, "score": 1.0}
                for kind in self.order
            ]
            findings.append({"index": index, "spans": spans if at >= 0 else []})
        return httpx.Response(200, json={"findings": findings, "engine": "fake"})


@pytest.mark.parametrize("order", [TYPES, TYPES[::-1]], ids=["general-first", "context-first"])
async def test_one_number_is_replaced_once_and_restored(order: tuple[str, ...]) -> None:
    hide = EntityPolicy(mode=EntityMode.ANONYMISE_RESTORE)
    policy = RedactionPolicy(default_mode=EntityMode.OFF, formats=dict.fromkeys(TYPES, hide))
    text = f"P.IVA {VAT} ok"
    outcome = (
        await BothTypes(order)
        .redactor(policy=policy)
        .redact_request([{"role": "user", "content": text}])
    )
    sent = outcome.messages[0]["content"]
    # Whatever order the detector answers in, the same placeholder.
    assert sent.startswith("P.IVA <IT_VAT_CODE_") and sent.endswith("> ok")
    assert sent.count("<") == 1 and "IN_CONTEXT" not in sent
    assert outcome.placeholder_map.restore(sent) == text


def test_a_built_in_format_keeps_a_tie_with_an_administrators_regex() -> None:
    """Detected spans come first, whatever the regex is called."""
    built_in = EntitySpan(start=0, end=len(VAT), entity_type="IT_VAT_CODE", score=1.0)
    regex = EntitySpan(start=0, end=len(VAT), entity_type="CUSTOMER_VAT", score=1.0)
    assert resolve_overlaps(VAT, [built_in, regex]) == [built_in]
