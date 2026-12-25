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


def checksum_passes(run: str) -> bool:
    digits = [int(c) for c in run if c.isdigit()]
    total = sum(digits[0:10:2]) + sum(d * 2 - 9 * (d > 4) for d in digits[1:10:2])
    return any(digits) and (10 - total % 10) % 10 == digits[10]


def found(text: str, key: str | None = None) -> list[str]:
    """The accepted numbers, the candidates being what Presidio would offer."""
    pattern = re.compile(r"\b([0-9][ _]?){11}\b", re.IGNORECASE | re.MULTILINE | re.DOTALL)
    candidates = [m.span() for m in pattern.finditer(text) if checksum_passes(m.group())]
    return [text[start:end].strip() for start, end in sorted(vat_numbers(text, candidates, key))]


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


@pytest.mark.parametrize("separator", [", ", "\n", "\n- ", ";\n", " | ", ",\n", "\\n "])
def test_a_list_of_any_length(separator: str) -> None:
    numbers = [VAT] * 40
    assert found("Partite IVA: " + separator.join(numbers)) == numbers


def test_a_list_stops_at_a_word() -> None:
    text = f"Partite IVA: {VAT} {FAR}{VAT}, {VAT}"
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
    assert found(VAT, "customer\x1fvatNumber") == [VAT]
    assert found(VAT, "cliente\x1fcf") == [VAT]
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


# Forty different numbers, all passing the check digit, and as many sizes that do too.
def valid(prefix: str) -> list[str]:
    runs = (f"{prefix}{i:05d}" for i in range(100_000 // 100))
    return [run + str(d) for run in runs for d in range(10) if checksum_passes(run + str(d))][:40]


NUMBERS = valid("01234")
SIZES = valid("10747")
PAIRS = list(zip(NUMBERS, SIZES, strict=True))


def test_the_sample_numbers() -> None:
    assert checksum_passes(VAT) and checksum_passes(SIZE)
    assert len(set(NUMBERS)) == len(set(SIZES)) == 40


@pytest.mark.parametrize(
    "words",
    [
        "Partita I.V.A.",
        "P.I.V.A.",
        "P. I.V.A.:",
        "I.V.A.",
        "cod. fiscale",
        "cod fiscale",
        "codfiscale",
        "cod_fiscale",
        "codFiscale",
        "C.Fisc.",
        "tax code",
        "tax_code",
        "taxCode",
        "fiscal code",
        "fiscalCode",
        "vat1",
        "partitaIva2",
        "C.F. n.",
        "P.I. n\u00b0",
        "C.F. nr.",
        "PI no.",
        "CF num.",
        "C.F. IT",
        "P.I. n. IT",
    ],
)
def test_more_spellings(words: str) -> None:
    assert found(f"{words} {VAT}") == [VAT]


@pytest.mark.parametrize("word", ["private", "oliva", "elevator", "innovative", "Vatican"])
def test_look_alikes(word: str) -> None:
    assert found(f"{word} {VAT}") == []
    assert found(VAT, word) == []


@pytest.mark.parametrize("path", ["cf", "P.I.", "data\x1fpi", "cf\x1fvalue", "cf1", "vat1"])
def test_a_whole_path_segment(path: str) -> None:
    assert found(VAT, path) == [VAT]


@pytest.mark.parametrize("path", ["cf_ray", "pi_id", "derivative", "data\x1fpi_id", "the cf of"])
def test_a_short_form_inside_a_name(path: str) -> None:
    assert found(VAT, path) == []


def test_a_short_form_inside_a_column_name() -> None:
    padding = "a much longer customer name here,-\n" * 5
    for header in ("cf_ray", "pi_id"):
        assert found(f"name,{header}\n{padding}Rossi,{VAT}") == []


@pytest.mark.parametrize("indent", [2, 4])
@pytest.mark.parametrize("depth", [1, 2, 3])
def test_an_indented_json_list(indent: int, depth: int) -> None:
    document: Any = {"partite_iva": NUMBERS}
    for _ in range(depth - 1):
        document = {"a much longer name of the thing that holds it": document}
    assert found(json.dumps(document, indent=indent)) == NUMBERS


@pytest.mark.parametrize(
    "text",
    [
        "Come richiesto, ecco le partite IVA:\n" + ",\n".join(NUMBERS),
        "Come richiesto, ecco le partite IVA\n" + ",\n".join(NUMBERS),
        "Partite IVA:\n" + "".join(f"{i}. {n}\n" for i, n in enumerate(NUMBERS, 1)),
        "Partite IVA:\n" + "".join(f"{i}) {n}\n" for i, n in enumerate(NUMBERS, 1)),
    ],
    ids=["commas", "no-colon", "dots", "brackets"],
)
def test_a_written_list(text: str) -> None:
    assert found(text) == NUMBERS


def test_a_list_passes_over_a_mistyped_number() -> None:
    wrong = [VAT[:-1] + "0"] * 2
    assert not checksum_passes(wrong[0])
    lines = [*NUMBERS[:20], *wrong, *NUMBERS[20:]]
    assert found("Partite IVA:\n" + "\n".join(lines)) == NUMBERS


def table(header: str, row: str, before: str = "") -> str:
    return before + header + "".join(row.format(i=i, v=v, s=s) for i, (v, s) in enumerate(PAIRS))


TABLES = {
    "csv": table("name,piva,size\n", "Cliente {i},{v},{s}\n"),
    "tsv": table("name\tpiva\tsize\n", "Cliente {i}\t{v}\t{s}\n"),
    "psql": table(
        "   name    |    piva     |    size\n-----------+-------------+------------\n",
        " Cliente {i} | {v} | {s}\n",
    )
    + "(40 rows)\n",
    "mysql": table(
        "+---+---+---+\n| name | piva | size |\n+---+---+---+\n", "| c{i} | {v} | {s} |\n"
    ),
    "markdown": table("| name | piva | size |\n|---|---|---|\n", "| c{i} | {v} | {s} |\n"),
    "prose-first": table(
        "name,piva,size\n", "c{i},{v},{s}\n", "Ciao, ecco, le partite IVA\nA, B, C\n"
    ),
    "json-quoted": json.dumps(
        {"output": table("name,piva,size\n", '"Rossi, Mario {i}",{v},{s}\n')}
    ),
    "json-quoted-field": json.dumps({"output": table("name,piva,size\n", 'c{i},"{v}","{s}"\n')}),
}


@pytest.mark.parametrize("text", TABLES.values(), ids=TABLES.keys())
def test_a_table_keeps_its_other_columns(text: str) -> None:
    hidden = found(text)
    assert [n for n in hidden if n in NUMBERS] == NUMBERS
    # Sizes near the header are near its word; far from it they stay.
    assert not set(hidden) & set(SIZES[5:])


def test_one_ragged_row_is_hidden_whole() -> None:
    lines = TABLES["csv"].split("\n")
    lines[30] += ",extra"
    hidden = found("\n".join(lines))
    assert [n for n in hidden if n in NUMBERS] == NUMBERS
    assert set(hidden) & set(SIZES[5:]) == {SIZES[29]}


def test_one_blank_line_does_not_end_a_table() -> None:
    lines = TABLES["csv"].split("\n")
    lines.insert(20, "")
    hidden = found("\n".join(lines))
    assert [n for n in hidden if n in NUMBERS] == NUMBERS
    assert not set(hidden) & set(SIZES[5:])


@pytest.mark.parametrize("cells", ["x,Rossi,,none", "x,Rossi,IVA esente,none"])
def test_a_row_without_a_number_does_not_end_a_table(cells: str) -> None:
    lines = TABLES["csv"].split("\n")
    lines.insert(8, cells)
    hidden = found("\n".join(lines))
    assert [n for n in hidden if n in NUMBERS] == NUMBERS
    assert not set(hidden) & set(SIZES[12:])  # nearer ones are close to a word


@pytest.mark.parametrize(
    "after",
    ["\nFiles:\n", "\n\nname,size,kind\n"],
    ids=["a line of text", "a header of labels after a blank line"],
)
def test_where_a_table_ends(after: str) -> None:
    rows = "".join(f"a much longer file name {i},{s},bin\n" for i, s in enumerate(SIZES))
    text = TABLES["csv"] + FAR + after + rows
    assert found(text)[-1] == NUMBERS[-1]


@pytest.mark.parametrize(
    "text",
    [
        "".join(f"-rw-r--r-- 1 u u {s} Jan  1 f{i}.bin\n" for i, s in enumerate(SIZES)),
        json.dumps([{"name": f"f{i}", "size": int(s)} for i, s in enumerate(SIZES)], indent=2),
        "name,size\n" + "".join(f"f{i},{s}\n" for i, s in enumerate(SIZES)),
    ],
    ids=["ls", "json", "csv"],
)
def test_sizes_alone_stay_visible(text: str) -> None:
    assert found(text) == []


def test_a_huge_header_line_is_read_once() -> None:
    text = "P.IVA V\n" + "x" * 400_000 + ",b\n" + f"zz,{SIZE}\n" * 4000
    started = time.perf_counter()
    assert found(text) == []
    assert time.perf_counter() - started < 3


class KeyReader:
    """Records the field name each text was analysed under."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, str | None]] = []

    def get_supported_entities(self, language: str | None = None) -> list[str]:
        return ["IT_VAT_CODE_IN_CONTEXT"]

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


FILES = [f"backup-of-the-database-{i}.tar" for i in range(len(SIZES))]


@pytest.mark.parametrize("header", ["nome,citta,piva", "nome;citta;piva", "nome\tcitta\tpiva"])
@pytest.mark.parametrize("empty", ["", "n/a"])
def test_a_first_row_without_a_number_keeps_the_header(header: str, empty: str) -> None:
    cut = header[4]
    rows = [cut.join((f"Fornitore Numero {i} srl", "Milano", n)) for i, n in enumerate(NUMBERS)]
    assert found("\n".join([header, cut.join(("Acme GmbH", "Berlin", empty)), *rows])) == NUMBERS


@pytest.mark.parametrize(
    "text",
    [
        "2025-01-01 10:00:00,118 INFO boot\n2025-01-01 10:00:00,119 INFO loaded vat_check\n"
        + "2025-01-01 10:00:00,120 INFO starting the backup of everything\n" * 2
        + "".join(
            f"2025-01-01 10:00:00,100 INFO wrote {f} bytes={s}\n"
            for f, s in zip(FILES, SIZES, strict=True)
        ),
        "The importer reads the VAT number, the name and the address.\n\n"
        + "".join(f"{f}, {s} bytes, owner root\n" for f, s in zip(FILES, SIZES, strict=True)),
        "I prezzi sono IVA esclusa, salvo diversa indicazione.\n\n"
        + "".join(
            f"{i}. {f}: {s} bytes, ok\n" for i, (f, s) in enumerate(zip(FILES, SIZES, strict=True))
        ),
        '{\n  "vat_included": false,\n'
        + "".join(f'  "{f}": {s},\n' for f, s in zip(FILES, SIZES, strict=True)),
        "nome,vat\nAcme,"
        + NUMBERS[0]
        + "\n\nfile_name,sha256,bytes\n"
        + "".join(f"{f},ab{i},{s}\n" for i, (f, s) in enumerate(zip(FILES, SIZES, strict=True))),
    ],
    ids=["log", "sentence", "numbered list", "json", "second table"],
)
def test_a_vat_word_far_above_does_not_hide_sizes(text: str) -> None:
    assert not set(found(text)) & set(SIZES[4:])


@pytest.mark.parametrize(
    "words",
    [
        "C.F. e n. iscrizione Registro Imprese di Milano",
        "C.F. e iscrizione al Registro delle Imprese di Milano n.",
    ],
)
def test_the_company_register(words: str) -> None:
    assert found(f"Acme srl - {words} {NUMBERS[0]}") == NUMBERS[:1]
