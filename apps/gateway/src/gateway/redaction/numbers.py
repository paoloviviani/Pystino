"""Numbers in a tool call's arguments.

A hidden number reaches the model as a placeholder string, so the model writes a
string back where the tool's schema may want a number. In a field that takes a
number, a string that held a placeholder and restores to a JSON number is
written without its quotes. Everything else passes through as it was, for
:meth:`~llmp_shared.PlaceholderMap.restore_in_json` to restore.

Which fields take a number is decided by the immediate property name (an array's
items take the name of the key that owns the array): what the request's tools
declare, and, where they declare nothing or both, what the request's own
arguments held under that name.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from typing import Any

from llmp_shared import PlaceholderMap

#: A field name is compared cut to this length, as it is sent to the detector.
_NAME_MAX = 100

#: The longest string, as written, that is held back to see whether it is a number.
HOLD_MAX = 256

_JSON_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_WHOLE_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)")
#: The whole numbers a frame can be written with, and the most characters one takes.
_LOWEST, _HIGHEST, _WHOLE_MAX = -(2**63), 2**64 - 1, 20
#: What can change the lexer's state outside a string, and inside one.
_STRUCTURE = re.compile(r'["{}\[\]:,]')
_STRING_STOP = re.compile(r'["\\]')


def _can_be_written(number: str) -> bool:
    """Whether the JSON number *number* fits the frames it is written back into."""
    if _WHOLE_NUMBER.fullmatch(number):
        return len(number) <= _WHOLE_MAX and _LOWEST <= int(number) <= _HIGHEST
    return math.isfinite(float(number))


def field_name(key: str) -> str:
    """A property name as it is recorded and compared."""
    return key[:_NAME_MAX].encode("utf-8", "replace").decode()


@dataclass
class NumberFields:
    """What one request says about which fields take a number."""

    #: Names the tools declare as numbers, and as strings.
    number_names: set[str] = field(default_factory=set)
    string_names: set[str] = field(default_factory=set)
    #: Placeholder -> the names under which it replaced (part of) a number.
    history: dict[str, set[str]] = field(default_factory=dict)
    #: Placeholder -> the digits it replaced there; None when two spellings share it.
    literals: dict[str, str | None] = field(default_factory=dict)

    def record(self, placeholder: str, name: str, literal: str) -> None:
        """*placeholder* replaced *literal* in a number found under *name*."""
        self.history.setdefault(placeholder, set()).add(name)
        if self.literals.setdefault(placeholder, literal) != literal:
            self.literals[placeholder] = None

    def declare(self, tools: Any) -> None:
        """Read which names the request's tools type as numbers and as strings.

        All three tool shapes. The schemas are the caller's data: anything
        malformed is passed over, and the walk is iterative so that no depth of
        nesting can fail it. ``$ref`` is not followed.
        """
        if not isinstance(tools, list):
            return
        pending: list[tuple[Any, str | None]] = []
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            function = tool.get("function")
            if isinstance(function, dict):
                pending.append((function.get("parameters"), None))
            pending.append((tool.get("parameters"), None))
            pending.append((tool.get("input_schema"), None))
        while pending:
            schema, name = pending.pop()
            if not isinstance(schema, dict):
                continue
            if name is not None:
                kinds = schema.get("type")
                for kind in kinds if isinstance(kinds, list) else [kinds]:
                    if kind in ("number", "integer"):
                        self.number_names.add(name)
                    elif kind == "string":
                        self.string_names.add(name)
            properties = schema.get("properties")
            if isinstance(properties, dict):
                pending.extend((v, field_name(str(k))) for k, v in properties.items())
            for keyword in ("items", "prefixItems", "anyOf", "oneOf", "allOf"):
                below = schema.get(keyword)
                if isinstance(below, list):
                    pending.extend((v, name) for v in below)
                else:
                    pending.append((below, name))
            for keyword in ("$defs", "definitions"):
                definitions = schema.get(keyword)
                if isinstance(definitions, dict):
                    pending.extend((v, None) for v in definitions.values())


class NumberLexer:
    """Unquotes restored numbers in one stream of JSON text, fragment by fragment.

    Only as much of JSON as it takes to know whether a string is a value and
    under which key. Text passes straight through, except a string value in a
    field that may take a number, which is held until it closes (or grows past
    :data:`HOLD_MAX`). It does not validate: malformed text and several
    documents one after another pass through, and no character is dropped or
    moved.
    """

    def __init__(self, placeholders: PlaceholderMap, fields: NumberFields) -> None:
        self._placeholders = placeholders
        self._fields = fields
        known = sorted(placeholders.placeholders(), key=len, reverse=True)
        self._pattern = re.compile("|".join(re.escape(p) for p in known) or r"(?!)")
        self._history_names: set[str] = set()
        for placeholder, names in fields.history.items():
            if placeholders.original_for(placeholder) is not None:
                self._history_names |= names
        self.possible = bool(known) and bool(
            (fields.number_names - fields.string_names) or self._history_names
        )
        # One frame per open container: [is an object, current name, a key is next].
        # An array's name is that of the key that owns it.
        self._stack: list[list[Any]] = []
        self._in_string = False
        self._escaped = False
        self._is_key = False
        self._holding = False
        # The string being read, as written, with its opening quote.
        self._held: list[str] = []
        self._length = 0

    def feed(self, fragment: str) -> str:
        """Take the next *fragment* and return what of the text is settled."""
        out: list[str] = []
        at, end = 0, len(fragment)
        while at < end:
            if self._in_string:
                if self._escaped:
                    self._take(fragment[at], out)
                    self._escaped = False
                    at += 1
                    continue
                stop = _STRING_STOP.search(fragment, at)
                upto = stop.start() if stop else end
                if upto > at:
                    self._take(fragment[at:upto], out)
                if stop is None:
                    break
                if stop.group() == "\\":
                    self._take("\\", out)
                    self._escaped = True
                else:
                    self._close(out)
                at = upto + 1
                continue
            stop = _STRUCTURE.search(fragment, at)
            if stop is None:
                out.append(fragment[at:])
                break
            out.append(fragment[at : stop.start()])
            self._structure(stop.group(), out)
            at = stop.end()
        return "".join(out)

    def finish(self) -> str:
        """Release a held string as written. Where the lexer is in the text is kept."""
        if not self._holding:
            return ""
        self._holding = False
        return "".join(self._held)

    def _structure(self, char: str, out: list[str]) -> None:
        top = self._stack[-1] if self._stack else None
        if char == '"':
            self._in_string = True
            self._is_key = bool(top and top[0] and top[2])
            self._held, self._length = ['"'], 0
            self._holding = not self._is_key and self._may_hold(top)
            if not self._holding:
                out.append(char)
            return
        out.append(char)
        if char in "{[":
            # An object's own keys name its values; an array passes its name on.
            is_object = char == "{"
            name = None if is_object or top is None else top[1]
            self._stack.append([is_object, name, is_object])
        elif char in "}]":
            if self._stack:
                self._stack.pop()
        elif top is not None and top[0]:
            top[2] = char == ","
            if char == ",":
                top[1] = None

    def _may_hold(self, top: list[Any] | None) -> bool:
        name = top[1] if top else None
        if name is None:
            return False
        fields = self._fields
        if name in fields.number_names:
            return name not in fields.string_names or name in self._history_names
        return name not in fields.string_names and name in self._history_names

    def _take(self, text: str, out: list[str]) -> None:
        if self._is_key:
            self._held.append(text)
            out.append(text)
        elif self._holding:
            self._held.append(text)
            self._length += len(text)
            if self._length > HOLD_MAX:
                self._holding = False
                out.extend(self._held)
        else:
            out.append(text)

    def _close(self, out: list[str]) -> None:
        self._in_string = False
        if self._is_key:
            out.append('"')
            raw = "".join(self._held)[1:]
            try:
                key = json.loads(f'"{raw}"')
            except ValueError:
                key = raw
            self._stack[-1][1] = field_name(key)
        elif self._holding:
            self._holding = False
            raw = "".join(self._held)
            number = self._as_number(raw[1:], self._stack[-1][1])
            out.append(raw + '"' if number is None else number)
        else:
            out.append('"')

    def _as_number(self, raw: str, name: str) -> str | None:
        """The number to write for the string *raw* under *name*, or None to leave it."""
        try:
            value = json.loads(f'"{raw}"')
        except ValueError:
            return None
        found = self._pattern.findall(value)
        if not found or not all(self._takes_number(name, p) for p in found):
            return None
        restored = self._pattern.sub(lambda match: self._restored(match.group()), value)
        # A value from the map's own text may be a dotted phone number or a code that
        # reads as a fraction or an exponent: only a whole number is taken from it.
        recorded = all(self._fields.literals.get(p) is not None for p in found)
        shape = _JSON_NUMBER if recorded else _WHOLE_NUMBER
        return restored if shape.fullmatch(restored) and _can_be_written(restored) else None

    def _takes_number(self, name: str, placeholder: str) -> bool:
        fields = self._fields
        number, string = name in fields.number_names, name in fields.string_names
        if number != string:
            return number
        return name in fields.history.get(placeholder, ())

    def _restored(self, placeholder: str) -> str:
        literal = self._fields.literals.get(placeholder)
        if literal is not None:
            return literal
        return self._placeholders.original_for(placeholder) or placeholder


def restore_arguments_text(text: str, placeholders: PlaceholderMap, fields: NumberFields) -> str:
    """Restore a whole arguments text, as a stream of it would have been."""
    lexer = NumberLexer(placeholders, fields)
    if lexer.possible:
        text = lexer.feed(text) + lexer.finish()
    return placeholders.restore_in_json(text)
