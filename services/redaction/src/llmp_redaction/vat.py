"""An Italian VAT number counts only when something nearby says it is one.

The stock ``ItVatCodeRecognizer`` accepts any 11 digits whose check digit passes, at
score 1.0, so about one in ten file sizes, counters and identifiers was hidden as a VAT
number. Here 11 digits are one only with a VAT word near them in the text, in the header
of their table column, in the JSON field name they arrived under, or in a list after one
that was accepted. A bare number with none of these is let through: that is the price.
In every other doubtful case the number is hidden.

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
from typing import Any

#: The JSON field names the text being analysed was found under, when it has any.
TEXT_KEY: ContextVar[str | None] = ContextVar("vat_text_key", default=None)

_BEFORE = 100
_AFTER = 40
#: The most characters between two numbers of one list.
_LIST_GAP = 10

_WORD = re.compile(
    r"\b(?:(?:partit[ae]|p)?iva|vat(?:id|nr|no|number|code|in)?|v\.a\.t"
    r"|codic[ei]\s*fiscal[ei]|cod\.?\s*fisc)\b",
    re.IGNORECASE,
)
# Too short to mean anything at a distance: directly before the number, or a whole
# field name or column header.
_SHORT = r"(?:c\.?\s?f|p\.?\s?i)\b\.?"
_SHORT_BEFORE = re.compile(rf"\b{_SHORT}\W{{0,6}}$", re.IGNORECASE)
_SHORT_WORD = re.compile(rf"\b{_SHORT}", re.IGNORECASE)

_ESCAPE = re.compile(r"\\[ntr]")
_LOWER_UPPER = re.compile(r"(?<=[a-z])(?=[A-Z])")
_ACRONYM = re.compile(r"(?<=[A-Z])(?=[A-Z][a-z]{2})")

# A tool result wrapped in JSON carries its line breaks as a backslash and an "n".
_BREAK = re.compile(r"\r?\n|(?:\\r)?\\n")
_DELIMITERS = ("|", "\t", ";", ",")
_QUOTED_DELIMITERS = (";", ",")
_ELEVEN_DIGITS = re.compile(r"(?:\d[ _]?){11}")


def _readings(fragment: str) -> tuple[str, ...]:
    """The fragment as words: as written, and with camelCase taken apart.

    All three are tried, because each split helps one spelling and breaks another:
    ``customerVat`` needs the first, ``VATNumber`` the second, ``VATnumber`` neither.
    """
    plain = _ESCAPE.sub(" ", fragment).replace("_", " ")
    camel = _LOWER_UPPER.sub(" ", plain)
    return plain, camel, _ACRONYM.sub(" ", camel)


def has_vat_word(label: str) -> bool:
    """Whether a field name or a column header says VAT number (a bare ``cf`` or ``pi`` does)."""
    return any(_WORD.search(r) or _SHORT_WORD.search(r) for r in _readings(label))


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
    if any(_SHORT_BEFORE.search(reading) for reading in before):
        return True
    return any(_WORD.search(reading) for reading in (*before, *_readings(text[end:high])))


def _delimiter_positions(line: str, delimiter: str) -> list[int]:
    if delimiter not in _QUOTED_DELIMITERS or '"' not in line:
        return [match.start() for match in re.finditer(re.escape(delimiter), line)]
    found: list[int] = []
    quoted = False
    for match in re.finditer(rf'""|"|{re.escape(delimiter)}', line):
        mark, at = match.group(), match.start()
        if quoted:
            quoted = mark != '"'
        elif mark == delimiter:
            found.append(at)
        elif mark == '"':
            # A quote opens a field only at its start. Without this, a CSV inside a
            # JSON string would be one quoted field and have no columns at all.
            before = at - 1
            while before >= 0 and line[before] == " ":
                before -= 1
            quoted = before < 0 or line[before] == delimiter
    return found


class _Tables:
    """The delimiter-separated tables of one text, read once, in linear time.

    A table is a run of consecutive lines with the same non-zero number of one
    delimiter, and its first line is the header.
    """

    def __init__(self, text: str) -> None:
        self._starts = [0]
        ends = []
        for match in _BREAK.finditer(text):
            ends.append(match.start())
            self._starts.append(match.end())
        ends.append(len(text))
        self._lines = [text[a:b] for a, b in zip(self._starts, ends, strict=True)]
        self._positions: dict[str, list[list[int]]] = {}
        self._headers: dict[str, list[int]] = {}
        for delimiter in _DELIMITERS:
            positions = [_delimiter_positions(line, delimiter) for line in self._lines]
            headers: list[int] = []
            for index, found in enumerate(positions):
                same = index and found and len(found) == len(positions[index - 1])
                headers.append(headers[-1] if same else index)
            self._positions[delimiter] = positions
            self._headers[delimiter] = headers
        self._columns: dict[tuple[str, int], set[int]] = {}

    def under_vat_header(self, start: int) -> bool:
        line = bisect_right(self._starts, start) - 1
        offset = start - self._starts[line]
        for delimiter in _DELIMITERS:
            header = self._headers[delimiter][line]
            if header == line:
                continue
            column = bisect_left(self._positions[delimiter][line], offset)
            if column in self._vat_columns(delimiter, header):
                return True
        return False

    def in_labelled_row(self, start: int) -> bool:
        """Whether *start* is a data row under a header of labels (one with no numbers).

        There the column decides: a comma between two cells is not a list, or the
        size column beside the VAT column would be taken with it.
        """
        line = bisect_right(self._starts, start) - 1
        return any(
            self._headers[d][line] != line
            and not _ELEVEN_DIGITS.search(self._lines[self._headers[d][line]])
            for d in _DELIMITERS
        )

    def _vat_columns(self, delimiter: str, header: int) -> set[int]:
        found = self._columns.get((delimiter, header))
        if found is None:
            line = self._lines[header]
            bounds = [-1, *self._positions[delimiter][header], len(line)]
            found = set()
            for column in range(len(bounds) - 1):
                cell = line[bounds[column] + 1 : bounds[column + 1]]
                short = _SHORT_WORD.fullmatch(cell.strip(' "*'))
                if short or any(_WORD.search(r) for r in _readings(cell)):
                    found.add(column)
            self._columns[(delimiter, header)] = found
        return found


def _only_separators(text: str, begin: int, end: int) -> bool:
    """Whether nothing but punctuation and space lies between two numbers of a list."""
    if end - begin > 2 * _LIST_GAP:  # not sliced: the distance can be the whole text
        return False
    gap = _ESCAPE.sub(" ", text[begin:end])
    return len(gap) <= _LIST_GAP and not any(character.isalnum() for character in gap)


def vat_numbers(
    text: str, candidates: Sequence[tuple[int, int]], key: str | None = None
) -> set[tuple[int, int]]:
    """Those of the checksum-valid *candidates* that something says are VAT numbers."""
    if key and has_vat_word(key):
        return set(candidates)
    accepted: set[tuple[int, int]] = set()
    tables: _Tables | None = None
    previous: int | None = None  # where the last accepted number ended
    for start, end in sorted(candidates):
        keep = near_vat_word(text, start, end)
        if not keep:
            tables = tables or _Tables(text)
            keep = tables.under_vat_header(start)
            if not keep and previous is not None and not tables.in_labelled_row(start):
                keep = _only_separators(text, previous, start)
        if keep:
            accepted.add((start, end))
            previous = end
    return accepted


def make_recognizer_class() -> type:
    """Presidio's recogniser plus the rule above, imported on first use."""
    from presidio_analyzer.predefined_recognizers import ItVatCodeRecognizer

    class NearWordItVatCodeRecognizer(ItVatCodeRecognizer):  # type: ignore[misc,unused-ignore]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            # Keeps the stock name: it is what findings and the registry call it.
            kwargs.setdefault("name", "ItVatCodeRecognizer")
            super().__init__(*args, **kwargs)

        def analyze(self, text: str, *args: Any, **kwargs: Any) -> list[Any]:
            results = super().analyze(text, *args, **kwargs)
            if not results:
                return []
            kept = vat_numbers(text, [(r.start, r.end) for r in results], TEXT_KEY.get())
            return [r for r in results if (r.start, r.end) in kept]

    return NearWordItVatCodeRecognizer
