"""The VAT rule in the real analyzer. Needs services/redaction's own environment."""

from __future__ import annotations

import json
from collections import Counter

import pytest

pytest.importorskip("presidio_analyzer", reason="needs services/redaction's own environment")
from llmp_redaction.app import build_detector
from llmp_redaction.detector import Detector


@pytest.fixture(scope="module", params=["it,en", "en"])
def detector(request: pytest.FixtureRequest) -> Detector:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("REDACTION_NLP_ENGINE", "disabled")
        patch.setenv("REDACTION_SPACY_MODELS", "")
        patch.setenv("REDACTION_LANGUAGES", request.param)
        patch.delenv("REDACTION_GLINER_MODEL", raising=False)
        patch.delenv("REDACTION_NER_DEFAULT", raising=False)
        return build_detector()


def types(
    detector: Detector, text: str, only: list[str] | None, key: str | None = None
) -> set[str]:
    spans = [
        span
        for language in detector.capabilities().languages
        for span in detector.analyse_one(
            text, language=language, score_threshold=0.5, entity_types=only, key=key
        )
    ]
    return {span.entity_type for span in spans}


@pytest.mark.parametrize("only", [None, ["IT_VAT_CODE"]])
def test_a_byte_size_is_not_a_vat_number(detector: Detector, only: list[str] | None) -> None:
    for text in ("10747890290", '{"size": 10747890290}', "1 u u 10747890290 Jan 1 big"):
        assert "IT_VAT_CODE" not in types(detector, text, only)


@pytest.mark.parametrize("only", [None, ["IT_VAT_CODE"]])
def test_a_named_vat_number_is_found(detector: Detector, only: list[str] | None) -> None:
    # PATTERN_PII of scripts/test_redaction_live.py.
    text = (
        "Please invoice VAT number 00743110157, card 4111 1111 1111 1111, "
        "IBAN IT60X0542811101000000123456, email luca.bianchi@example.org, "
        "phone +39 011 227 6543."
    )
    assert "IT_VAT_CODE" in types(detector, text, only)
    assert "IT_VAT_CODE" in types(detector, "00743110157", only, key="partita_iva")


def test_one_vat_recogniser_per_language(detector: Detector) -> None:
    recognizers = detector._analyzer.registry.recognizers  # type: ignore[attr-defined]
    counts = Counter(r.supported_language for r in recognizers if r.name == "ItVatCodeRecognizer")
    assert counts == dict.fromkeys(detector.capabilities().languages, 1)
    assert "IT_VAT_CODE" in detector.capabilities().pattern_entities


NUMBERS = ["00743110157", "10000000009", "12345670785"]
SIZE = "10747890290"


@pytest.mark.parametrize(
    "text",
    [
        "Come richiesto, ecco le partite IVA:\n" + ",\n".join(NUMBERS),
        json.dumps({"data": {"partite_iva": NUMBERS}}, indent=4),
        "Partite IVA:\n" + "".join(f"{i}. {n}\n" for i, n in enumerate(NUMBERS, 1)),
        " name | P.I.V.A. | size\n------+----------+------\n"
        + "".join(f" a much longer customer name | {n} | {SIZE}\n" for n in NUMBERS),
    ],
    ids=["comma-lines", "json", "numbered", "psql"],
)
def test_every_number_of_a_list_or_column(detector: Detector, text: str) -> None:
    spans = detector.analyse_one(
        text,
        language=detector.capabilities().languages[0],
        score_threshold=0.5,
        entity_types=["IT_VAT_CODE"],
    )
    hidden = [text[span.start : span.end].strip() for span in spans]
    assert [n for n in hidden if n != SIZE] == NUMBERS
    # Only the first row is near enough the header for its size to be "near" the word.
    assert hidden.count(SIZE) <= 1
