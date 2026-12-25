"""Which 11-digit numbers count as Italian VAT numbers.

The word rule is plain Python, so these run without Presidio. The candidates
stand in for what Presidio's recogniser hands over: the checksum-valid runs.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

import httpx
import pytest
from llmp_redaction.app import create_app
from llmp_redaction.detector import Detector
from llmp_redaction.vat import TEXT_KEY, has_vat_word, vat_numbers

VAT = "00743110157"
SIZE = "10747890290"  # a byte count whose check digit happens to pass
FAR = "x " * 80


def found(text: str, key: str | None = None) -> list[str]:
    """The accepted numbers, every 11-digit run being a candidate."""
    candidates = [match.span() for match in re.finditer(r"(?<!\d)\d{11}(?!\d)", text)]
    return [text[start:end] for start, end in sorted(vat_numbers(text, candidates, key))]


@pytest.mark.parametrize(
    "text",
    [
        f"P.IVA {VAT}",
        f"p. iva: {VAT}",
        f"Partita IVA {VAT}",
        f"partita_iva={VAT}",
        f"partiteiva {VAT}",
        f"PIVA {VAT}",
        f"pIVA {VAT}",
        f'{{"partitaIva": "{VAT}"}}',
        f"customerVat: {VAT}",
        f"customerVATnumber: {VAT}",
        f"VATNumber={VAT}",
        f"vatNumber={VAT}",
        f"vat_id {VAT}",
        f"Please invoice VAT number {VAT}, today",
        f"V.A.T. {VAT}",
        f"Codice Fiscale: {VAT}",
        f"codiceFiscale {VAT}",
        f"cod. fisc. {VAT}",
        f"C.F. {VAT}",
        f"CF: {VAT}",
        f"P.I. {VAT}",
        f"PI {VAT}",
        f'{{"cf": "{VAT}"}}',
        f"{VAT} is our VAT number",
        f"{VAT}{' ' * 36}IVA",
        f"VAT{' ' * 96}{VAT}",
        "Result:\\nIVA " + VAT,
    ],
)
def test_a_word_nearby_makes_it_a_vat_number(text: str) -> None:
    assert found(text) == [VAT]


@pytest.mark.parametrize(
    "text",
    [
        VAT,
        f"-rw-r--r-- 1 u u {SIZE} Jan  1 big.bin",
        f'{{"size": {SIZE}}}',
        f"size {SIZE} bytes",
        f"private {VAT}",
        f"derivative innovative elevator {VAT}",
        f"Vatican {VAT}",
        f"oliva {VAT}",
        f"api: {VAT}",
        f"CF is the code of the client {VAT}",  # CF counts only directly before
        f"{VAT} CF",
        f"{VAT}{' ' * 41}IVA",
        f"VAT{' ' * 101}{VAT}",
        # "oliva" cut by the window's edge to "iva" is not a word.
        f"oliva{' ' * 97}{VAT}",
        f"{VAT}{' ' * 37}ivanov",
    ],
)
def test_a_number_with_no_word_is_let_through(text: str) -> None:
    assert found(text) == []


def test_the_window_edge_case_really_cuts_the_word() -> None:
    text = f"oliva{' ' * 97}{VAT}"
    assert text[text.index(VAT) - 100 :].startswith("iva")


def test_a_json_tool_result() -> None:
    assert found(json.dumps({"partita_iva": VAT})) == [VAT]


@pytest.mark.parametrize("separator", [", ", "\n", "\n- ", ";\n", " | ", ",\n", "\\n"])
def test_a_list_of_any_length(separator: str) -> None:
    numbers = [VAT] * 40
    assert found("Partite IVA: " + separator.join(numbers)) == numbers


def test_a_list_stops_at_a_word() -> None:
    text = f"Partite IVA: {VAT}{FAR}{VAT}, {VAT}"
    assert found(text) == [VAT]
    assert found(f"Partite IVA: {VAT}, size {FAR}{SIZE}") == [VAT]


ROWS = "".join(f"| Cliente {i} | {VAT} | {SIZE} |\n" for i in range(20))


def test_a_markdown_table_with_a_far_header() -> None:
    text = "| Cliente | P.IVA | Size |\n|---|---|---|\n" + ROWS
    assert found(text)[-10:] == [VAT] * 10
    last = text.rstrip().rsplit("\n", 1)[1]
    assert f"| {VAT} | {SIZE} |" in last
    # Far from the header, the VAT column is taken and the size column is not.
    assert found(text)[-2:] == [VAT, VAT]


@pytest.mark.parametrize("delimiter", [",", ";", "\t", "|"])
@pytest.mark.parametrize("newline", ["\n", "\r\n", "\\n"])
def test_a_table_column_in_every_delimiter(delimiter: str, newline: str) -> None:
    header = delimiter.join(["name", "vatNumber", "size"])
    row = delimiter.join(["Rossi", VAT, SIZE])
    padding = [delimiter.join(["a much longer customer name here", "-", "-"])] * 5
    text = newline.join([header, *padding, row])
    assert found(text) == [VAT]


def test_quoted_commas_do_not_move_the_column() -> None:
    padding = '"a much longer customer name, with a comma",-,-\n' * 4
    text = f'name,piva,size\n{padding}"Rossi, Mario","{VAT}",{SIZE}\n'
    assert found(text) == [VAT]


def test_a_csv_inside_a_json_string_still_has_columns() -> None:
    padding = "a much longer customer name here,-\\n" * 5
    text = f'{{"output": "size,piva\\n{padding}{SIZE},{VAT}"}}'
    assert found(text) == [VAT]


@pytest.mark.parametrize("header", ["CF", "P.I.", "**pi**"])
def test_a_column_headed_by_a_short_form(header: str) -> None:
    padding = "a much longer customer name here,-\n" * 5
    assert found(f"name,{header}\n{padding}Rossi,{VAT}") == [VAT]


def test_the_field_name() -> None:
    assert found(VAT, "partita_iva") == [VAT]
    assert found(VAT, "customer vatNumber") == [VAT]
    assert found(VAT, "cliente cf") == [VAT]
    assert found(VAT, "pi") == [VAT]
    assert found(SIZE, "size") == []
    assert found(VAT, "private") == []
    assert has_vat_word("pIVA")
    assert not has_vat_word("apiKey")


def test_large_texts_are_quick() -> None:
    table = "name,piva,size\n" + f"Rossi,{VAT},{SIZE}\n" * 20_000
    one_line = "size " + f"{SIZE} and " * 20_000
    header = ",".join(["column"] * 2_000 + ["piva"])
    wide = header + "\n" + (",".join([SIZE] * 2_000 + [VAT]) + "\n") * 10
    started = time.perf_counter()
    assert found(table).count(VAT) == 20_000
    assert found(one_line) == []
    assert found(wide)[-1] == VAT
    assert time.perf_counter() - started < 10


class KeyReader:
    """Records the field name each text was analysed under."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, str | None]] = []

    def get_supported_entities(self, language: str | None = None) -> list[str]:
        return ["IT_VAT_CODE"]

    def analyze(self, text: str, language: str, **kwargs: Any) -> list[Any]:
        self.seen.append((text, TEXT_KEY.get()))
        return []


async def test_the_service_hands_each_text_its_key() -> None:
    analyzer = KeyReader()
    app = create_app(Detector(analyzer, languages=["en"], models={"en": "m"}))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://d") as client,
    ):
        response = await client.post("/detect", json={"texts": ["a", "b"], "keys": ["piva", None]})
        assert response.status_code == 200, response.text
        assert (await client.post("/detect", json={"texts": ["c"]})).status_code == 200
        short = await client.post("/detect", json={"texts": ["a", "b"], "keys": ["piva"]})
        assert short.status_code == 422
    assert analyzer.seen == [("a", "piva"), ("b", None), ("c", None)]
    assert TEXT_KEY.get() is None
