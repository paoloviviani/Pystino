"""``IT_VAT_CODE_IN_CONTEXT``: an Italian VAT number that something nearby says is one.

Presidio's ``ItVatCodeRecognizer`` (``IT_VAT_CODE``, left as it is) accepts any 11 digits
whose check digit passes, at score 1.0, so about one in ten file sizes, counters and
identifiers is one too. This is a second type for a policy to choose instead: 11 digits
are one only with a VAT word near them in the text, in the header of their table column
or in a row of that table with the wrong number of cells, in the JSON field name they
arrived under, or in a list after one that was accepted. A bare number with none of these
is not reported: that is the price. In every other doubtful case the number is.

The words are read from the raw text, not from Presidio's context enhancer: the image
without a language model has no lemmas, and the checksum has already set the score to
1.0, so there is nothing left for context to raise.

Everything except :func:`make_recognizer_class` is plain Python, so it is tested where
Presidio is not installed.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from contextvars import ContextVar
from itertools import pairwise
from typing import Any, NamedTuple

from llmp_shared import KEY_SEPARATOR

ENTITY = "IT_VAT_CODE_IN_CONTEXT"

#: The path of JSON field names the text being analysed was found under, if any.
TEXT_KEY: ContextVar[str | None] = ContextVar("vat_text_key", default=None)

_BEFORE = 100
_AFTER = 40
#: The most characters between two numbers of one list, a run of spaces counting as one,
#: and the most before that collapse (deeply indented JSON).
_LIST_GAP = 10
_RAW_LIST_GAP = 200

# A few trailing digits are part of a field name: "vat1", "partitaIva2".
_WORD = re.compile(
    r"\b(?:(?:partit[ae]|p)?iva|i\.v\.a|vat(?:id|nr|no|number|code|in)?|v\.a\.t"
    r"|(?:codic[ei]|cod\.?|c\.)\s*fisc(?:al[ei])?|(?:tax|fiscal)\s*codes?)(?=\d{0,3}\b)",
    re.IGNORECASE,
)
# Too short to mean anything at a distance: directly before the number ("C.F. n. IT"),
# or a whole field name or column header, so that "cf_ray" and "pi_id" are not one.
_SHORT = r"(?:c\.?\s?f|p\.?\s?i)"
_SHORT_BEFORE = re.compile(
    rf"\b{_SHORT}\b\.?\W{{0,6}}(?:n(?:r|o|um)?[.°º]?\W{{0,4}})?(?:it\W{{0,3}})?$", re.IGNORECASE
)
_SHORT_LABEL = re.compile(rf"{_SHORT}\.?\d{{0,3}}", re.IGNORECASE)
# A quote also bounds a label: the first cell of a CSV inside a JSON string.
_LABEL_BOUND = re.compile(rf'["{KEY_SEPARATOR}]')

# The company register's number is the codice fiscale: "C.F. e n. iscrizione al Registro
# delle Imprese di Milano".
_REGISTER_BEFORE = re.compile(rf"\b{_SHORT}\b.{{0,60}}\bimprese\b\D{{0,30}}$", re.I | re.S)
_NOT_HEADER = re.compile(r"(?::|[a-z]{5}\.)$")

_ESCAPE = re.compile(r"\\[ntr]")
_LOWER_UPPER = re.compile(r"(?<=[a-z])(?=[A-Z])")
_ACRONYM = re.compile(r"(?<=[A-Z])(?=[A-Z][a-z]{2})")

# A tool result wrapped in JSON carries its line breaks as a backslash and an "n".
_BREAK = re.compile(r"\r?\n|(?:\\r)?\\n")
_DELIMITERS = ("|", "\t", ";", ",")
_QUOTED_DELIMITERS = (";", ",")
# Presidio's own pattern: what it offers, and what it would if the checksum passed.
_RUN = re.compile(r"\b(?:[0-9][ _]?){11}\b")
_SPACES = re.compile(r"\s+")
_ORDINAL = re.compile(r"(?<!\w)\d{1,3}[.)](?!\w)")


def _readings(fragment: str) -> tuple[str, ...]:
    """The fragment as words: as written, and with camelCase taken apart.

    All three are tried, because each split helps one spelling and breaks another:
    ``customerVat`` needs the first, ``VATNumber`` the second, ``VATnumber`` neither.
    """
    plain = _ESCAPE.sub(" ", fragment).replace("_", " ")
    camel = _LOWER_UPPER.sub(" ", plain)
    return plain, camel, _ACRONYM.sub(" ", camel)


def has_vat_word(label: str) -> bool:
    """Whether a field path or a column header says VAT number."""
    parts = _LABEL_BOUND.split(label)
    if any(_SHORT_LABEL.fullmatch(part.strip(" *\\\r")) for part in parts):
        return True
    return any(_WORD.search(reading) for reading in _readings(label))


def near_vat_word(text: str, start: int, end: int) -> bool:
    """Whether a VAT word is within 100 characters before the number or 40 after it."""
    low = max(0, start - _BEFORE)
    # A word cut by the window's edge is dropped: "oliva" must not be read as "iva".
    if low and text[low - 1].isalnum():
        while low < start and text[low].isalnum():
            low += 1
    high = min(len(text), end + _AFTER)
    if high < len(text) and text[high].isalnum():
        while high > end and text[high - 1].isalnum():
            high -= 1
    before = _readings(text[low:start])
    if any(_SHORT_BEFORE.search(r) or _REGISTER_BEFORE.search(r) for r in before):
        return True
    return any(_WORD.search(reading) for reading in (*before, *_readings(text[end:high])))


def _delimiter_positions(line: str, delimiter: str) -> list[int]:
    if delimiter not in _QUOTED_DELIMITERS or '"' not in line:
        return [match.start() for match in re.finditer(re.escape(delimiter), line)]
    found: list[int] = []
    quoted = False
    # \" is a quote of a CSV that is itself inside a JSON string.
    for match in re.finditer(rf'\\"\\"|""|\\?"|{re.escape(delimiter)}', line):
        mark, at = match.group(), match.start()
        quote = mark in ('"', '\\"')
        if quoted:
            quoted = not quote
        elif mark == delimiter:
            found.append(at)
        elif quote:
            # A quote opens a field only at its start. Without this, a CSV inside a
            # JSON string would be one quoted field and have no columns at all.
            before = at - 1
            while before >= 0 and line[before] == " ":
                before -= 1
            quoted = before < 0 or line[before] == delimiter
    return found


class _Row(NamedTuple):
    positions: list[int]  # of the delimiter
    width: int  # the header's number of cells
    vat_columns: frozenset[int]
    filled: int  # cells that are not empty


def _header_columns(line: str, cells: list[str], delimiter: str) -> frozenset[int]:
    """The columns a line of labels heads as VAT numbers; empty when it is not a header.

    A sentence or a log line can hold a VAT word and a comma too, and taken as a header
    it would hide every size after it: labels are short, do not start with a digit, and
    do not end in a full stop. ":" introduces a list, and one filled cell is a JSON line
    with its trailing comma.
    """
    if (
        _NOT_HEADER.search(line.rstrip()[-6:])
        or _RUN.search(line)
        or any(map(_starts_with_digit, cells))
    ):
        return frozenset()
    if delimiter != "|" and sum(bool(cell.strip()) for cell in cells) < 2:
        return frozenset()
    return frozenset(
        i for i, cell in enumerate(cells) if len(cell.split()) <= 5 and has_vat_word(cell)
    )


def _starts_with_digit(cell: str) -> bool:
    return cell.lstrip(' "')[:1].isdigit()


def _rows(lines: list[str], delimiter: str) -> dict[int, _Row]:
    """The lines that lie under a VAT column header, for one delimiter, in one pass.

    A header stays in force past blank lines and borders, until a line of text without
    the delimiter, or a line of labels after a blank line, which starts another table.
    With no blank line that is as likely a row with an empty VAT cell.
    """
    rows: dict[int, _Row] = {}
    header: tuple[int, frozenset[int]] | None = None
    began = -1
    fits = numbers = False  # whether a row had the header's number of cells, or 11 digits
    for index, line in enumerate(lines):
        positions = _delimiter_positions(line, delimiter) if delimiter in line else []
        if not positions:
            if header and any(character.isalnum() for character in line):
                header = None
            continue
        bounds = [-1, *positions, len(line)]
        cells = [line[a + 1 : b] for a, b in pairwise(bounds)]
        columns = _header_columns(line, cells, delimiter)
        if header:
            labels = sum(any(c.isalpha() for c in cell) for cell in cells)
            other = labels > 1 and not any(map(_starts_with_digit, cells))
            # A line above the real header is not one: nothing under it had a number.
            if (
                (other and not lines[index - 1].strip())
                or (columns and not numbers)
                or (other and began == index - 1 and len(cells) != header[0])
            ):
                header = None
            elif columns and len(cells) == header[0]:
                header = header[0], header[1] | columns
        if header is None:
            if columns:
                header, began = (len(cells), columns), index
                fits = numbers = False
            continue
        filled = sum(bool(cell.strip()) for cell in cells)
        same = len(cells) == header[0]
        numbers = numbers or bool(_RUN.search(line))
        fits = fits or (same and any(character.isalnum() for character in line))
        if same or fits:
            rows[index] = _Row(positions, *header, filled)
    return rows


class _Tables:
    """The delimiter-separated tables of one text, each delimiter read once."""

    def __init__(self, text: str) -> None:
        self._starts = [0]
        ends = []
        for match in _BREAK.finditer(text):
            ends.append(match.start())
            self._starts.append(match.end())
        ends.append(len(text))
        self._lines = [text[a:b] for a, b in zip(self._starts, ends, strict=True)]
        self._rows = {d: _rows(self._lines, d) for d in _DELIMITERS if d in text}

    def look_up(self, start: int) -> tuple[bool, bool]:
        """Whether the column of *start* hides it, and whether it rules out a list.

        A row with more or fewer cells than the header, once one has fitted, is hidden:
        which column is which cannot be told. In a row with other cells, a comma between two of them
        is not a list, or the size beside the VAT column would be taken with it.
        """
        line = bisect_right(self._starts, start) - 1
        offset = start - self._starts[line]
        hidden = in_row = False
        for rows in self._rows.values():
            row = rows.get(line)
            if row:
                column = bisect_left(row.positions, offset)
                ragged = len(row.positions) + 1 != row.width
                hidden = hidden or ragged or column in row.vat_columns
                in_row = in_row or row.filled > 1
        return hidden, in_row


def _only_separators(text: str, begin: int, end: int) -> bool:
    """Whether nothing but punctuation, space and item numbers lies between two numbers."""
    if end - begin > _RAW_LIST_GAP:  # not sliced: the distance can be the whole text
        return False
    gap = _SPACES.sub(" ", _ESCAPE.sub(" ", text[begin:end]))
    gap = _ORDINAL.sub("", gap)
    return len(gap) <= _LIST_GAP and not any(character.isalnum() for character in gap)


def vat_numbers(
    text: str, candidates: Sequence[tuple[int, int]], key: str | None = None
) -> set[tuple[int, int]]:
    """Those of the checksum-valid *candidates* that something says are VAT numbers."""
    if key and has_vat_word(key):
        return set(candidates)
    accepted: set[tuple[int, int]] = set()
    offered = dict(candidates)
    # Every 11-digit run, so that one mistyped number does not end a list.
    runs = {match.start(): match.end() for match in _RUN.finditer(text)} | offered
    tables: _Tables | None = None
    previous: int | None = None  # where the list so far ends
    for start, end in sorted(runs.items()):
        listed = previous is not None and _only_separators(text, previous, start)
        if start not in offered:
            if listed:
                previous = end
            continue
        keep = near_vat_word(text, start, end)
        if not keep:
            tables = tables or _Tables(text)
            hidden, in_row = tables.look_up(start)
            keep = hidden or (listed and not in_row)
        if keep:
            accepted.add((start, end))
            previous = end
    return accepted


def make_recognizer_class() -> type:
    """Presidio's pattern and checksum plus the rule above, imported on first use."""
    from presidio_analyzer.predefined_recognizers import ItVatCodeRecognizer

    class ItVatInContextRecognizer(ItVatCodeRecognizer):  # type: ignore[misc,unused-ignore]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            # Not the stock name: the registry removes recognisers by name, and
            # neither of the two may take the other with it.
            kwargs.setdefault("name", "ItVatInContextRecognizer")
            kwargs.setdefault("supported_entity", ENTITY)
            super().__init__(*args, **kwargs)

        def analyze(self, text: str, *args: Any, **kwargs: Any) -> list[Any]:
            results = super().analyze(text, *args, **kwargs)
            if not results:
                return []
            kept = vat_numbers(text, [(r.start, r.end) for r in results], TEXT_KEY.get())
            return [r for r in results if (r.start, r.end) in kept]

    return ItVatInContextRecognizer
