# SPDX-License-Identifier: GPL-3.0-only
"""A small, strict reader for the YAML that Lutris and Bottles write.

Both launchers save their configuration with PyYAML in block style. This reads
that subset: block mappings and sequences (including sequences at the same
indentation as their key, as PyYAML writes them), plain, single-quoted and
double-quoted scalars that may continue over several lines, literal and folded
block scalars, single-line flow collections, and comments. Scalars resolve the
way PyYAML's safe loader resolves them (null, YAML 1.1 booleans, integers and
floats); anything else stays text.

Anchors, aliases, tags, complex keys and multiple documents raise
``YamlError`` instead of being guessed at.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


class YamlError(ValueError):
    pass


_NULLS = {"", "~", "null", "Null", "NULL"}
_TRUE = {"true", "True", "TRUE", "yes", "Yes", "YES", "on", "On", "ON"}
_FALSE = {"false", "False", "FALSE", "no", "No", "NO", "off", "Off", "OFF"}
_INT = re.compile(r"^[-+]?(?:0|[1-9][0-9_]*)$")
_HEX = re.compile(r"^[-+]?0x[0-9a-fA-F_]+$")
_OCTAL = re.compile(r"^[-+]?0[0-7_]+$")
_FLOAT = re.compile(r"^[-+]?(?:[0-9][0-9_]*)?\.[0-9_]*(?:[eE][-+][0-9]+)?$")
_FLOAT_EXPONENT = re.compile(r"^[-+]?[0-9][0-9_]*(?:\.[0-9_]*)?[eE][-+][0-9]+$")
_ESCAPES = {
    "0": "\0",
    "a": "\a",
    "b": "\b",
    "t": "\t",
    "\t": "\t",
    "n": "\n",
    "v": "\v",
    "f": "\f",
    "r": "\r",
    "e": "\x1b",
    " ": " ",
    '"': '"',
    "/": "/",
    "\\": "\\",
    "N": "\x85",
    "_": "\xa0",
    "L": " ",
    "P": " ",
}
_HEX_ESCAPES = {"x": 2, "u": 4, "U": 8}
_INDICATORS = ("&", "*", "!", "%", "@", "`")


def _unsupported(text: str) -> bool:
    """Anchors, aliases, tags, directives, reserved indicators, complex keys."""
    return text.startswith(_INDICATORS) or text == "?" or text.startswith("? ")


def resolve_scalar(text: str) -> Any:
    """Resolve a plain scalar the way PyYAML's safe loader does."""
    if text in _NULLS:
        return None
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    if text.casefold() in {".inf", "+.inf"}:
        return float("inf")
    if text.casefold() == "-.inf":
        return float("-inf")
    if text.casefold() == ".nan":
        return float("nan")
    try:
        if _INT.match(text):
            return int(text.replace("_", ""))
        if _HEX.match(text):
            return int(text.replace("_", ""), 16)
        if _OCTAL.match(text):
            return int(text.replace("_", ""), 8)
        if (_FLOAT.match(text) and text.strip("+-") != ".") or _FLOAT_EXPONENT.match(
            text
        ):
            return float(text.replace("_", ""))
    except ValueError:
        return text
    return text


@dataclass(slots=True)
class _Line:
    indent: int
    text: str
    number: int


def _strip_comment(text: str) -> str:
    """Remove a trailing comment from plain (unquoted) text."""
    if text.startswith("#"):
        return ""
    match = re.search(r"[ \t]#", text)
    return (text[: match.start()] if match else text).rstrip()


def _is_ignorable(line: _Line) -> bool:
    return not line.text or line.text.startswith("#")


def _is_sequence_item(text: str) -> bool:
    return text == "-" or text.startswith(("- ", "-\t"))


def _quoted_end(text: str, quote: str) -> int:
    """Index of the closing quote in ``text`` (which starts after the opening)."""
    index = 0
    while index < len(text):
        character = text[index]
        if quote == '"' and character == "\\":
            index += 2
            continue
        if character == quote:
            if quote == "'" and text[index + 1 : index + 2] == "'":
                index += 2
                continue
            return index
        index += 1
    return -1


def _split_key(text: str) -> tuple[str, str] | None:
    """Split ``key: value`` into its key text and the text after the colon."""
    if text[:1] in {'"', "'"}:
        end = _quoted_end(text[1:], text[0])
        if end < 0:
            return None
        after = text[end + 2 :]
        stripped = after.lstrip(" \t")
        if not stripped.startswith(":"):
            return None
        rest = stripped[1:]
        if rest and rest[0] not in " \t":
            return None
        return text[: end + 2], rest
    if text[:1] in {"[", "{"}:
        return None
    match = re.search(r":(?:[ \t]|$)", text)
    if not match:
        return None
    key = text[: match.start()]
    if re.search(r"[ \t]#", key) or not key.strip():
        return None
    return key.rstrip(), text[match.end() :]


def _unescape_double(text: str, number: int) -> str:
    result: list[str] = []
    index = 0
    while index < len(text):
        character = text[index]
        if character != "\\":
            result.append(character)
            index += 1
            continue
        code = text[index + 1 : index + 2]
        if code in _ESCAPES:
            result.append(_ESCAPES[code])
            index += 2
        elif code in _HEX_ESCAPES:
            width = _HEX_ESCAPES[code]
            digits = text[index + 2 : index + 2 + width]
            if len(digits) != width or not re.fullmatch(r"[0-9a-fA-F]+", digits):
                raise YamlError(f"line {number}: invalid escape \\{code}{digits}")
            result.append(chr(int(digits, 16)))
            index += 2 + width
        else:
            raise YamlError(f"line {number}: invalid escape \\{code}")
    return "".join(result)


def _fold(parts: list[str]) -> str:
    """Join the lines of a multi-line flow scalar (YAML line folding)."""
    if not parts:
        return ""
    result = parts[0]
    blank = 0
    for part in parts[1:]:
        if not part:
            blank += 1
            continue
        result += "\n" * blank if blank else " "
        blank = 0
        result += part
    return result


class _Parser:
    def __init__(self, text: str):
        self.lines: list[_Line] = []
        for number, raw in enumerate(text.splitlines(), start=1):
            content = raw.lstrip(" ")
            if content.startswith("\t") and content.strip():
                raise YamlError(f"line {number}: tabs cannot indent YAML")
            self.lines.append(_Line(len(raw) - len(content), content.rstrip(), number))

    def raw(self, index: int) -> _Line:
        return self.lines[index]

    def skip(self, index: int) -> int:
        while index < len(self.lines) and _is_ignorable(self.lines[index]):
            index += 1
        return index

    def document(self) -> Any:
        index = self.skip(0)
        if index < len(self.lines) and self.lines[index].text.startswith("%"):
            raise YamlError(f"line {self.lines[index].number}: directives unsupported")
        if index < len(self.lines) and self.lines[index].text in {"---", "--- "}:
            index = self.skip(index + 1)
        if index >= len(self.lines) or self.lines[index].text == "...":
            return None
        value, index = self.node(index, -1)
        index = self.skip(index)
        if index < len(self.lines) and self.lines[index].text != "...":
            line = self.lines[index]
            if line.text.startswith("---"):
                raise YamlError(f"line {line.number}: multiple documents unsupported")
            raise YamlError(f"line {line.number}: unexpected content")
        return value

    def node(self, index: int, parent: int) -> tuple[Any, int]:
        line = self.lines[index]
        if _unsupported(line.text):
            raise YamlError(f"line {line.number}: anchors, tags and complex keys")
        if _is_sequence_item(line.text):
            return self.sequence(index, line.indent)
        if _split_key(line.text) is not None:
            return self.mapping(index, line.indent)
        return self.scalar(line.text, index, parent)

    def mapping(self, index: int, indent: int) -> tuple[dict[Any, Any], int]:
        result: dict[Any, Any] = {}
        while True:
            index = self.skip(index)
            if index >= len(self.lines):
                break
            line = self.lines[index]
            if line.indent < indent or line.text in {"...", "---"}:
                break
            if line.indent > indent:
                raise YamlError(f"line {line.number}: unexpected indentation")
            if _is_sequence_item(line.text):
                raise YamlError(f"line {line.number}: sequence inside a mapping")
            if _unsupported(line.text):
                raise YamlError(f"line {line.number}: anchors, tags and complex keys")
            split = _split_key(line.text)
            if split is None:
                raise YamlError(f"line {line.number}: expected a mapping key")
            key_text, rest = split
            key = self.key(key_text, line.number)
            value, index = self.value(rest, index, indent)
            try:
                result[key] = value
            except TypeError as error:
                raise YamlError(f"line {line.number}: unhashable key") from error
        return result, index

    def key(self, text: str, number: int) -> Any:
        if text[:1] == '"':
            return _unescape_double(text[1:-1], number)
        if text[:1] == "'":
            return text[1:-1].replace("''", "'")
        return resolve_scalar(text)

    def value(self, rest: str, index: int, indent: int) -> tuple[Any, int]:
        """Parse the value after ``key:`` on line ``index``."""
        stripped = rest.strip(" \t")
        number = self.lines[index].number
        if not stripped or stripped.startswith("#"):
            following = self.skip(index + 1)
            if following < len(self.lines):
                line = self.lines[following]
                if line.indent > indent:
                    return self.node(following, indent)
                if line.indent == indent and _is_sequence_item(line.text):
                    return self.sequence(following, indent)
            return None, index + 1
        if _unsupported(stripped):
            raise YamlError(f"line {number}: anchors, tags and aliases unsupported")
        if stripped[:1] in {"|", ">"}:
            return self.block_scalar(stripped, index, indent)
        return self.scalar(stripped, index, indent)

    def sequence(self, index: int, indent: int) -> tuple[list[Any], int]:
        result: list[Any] = []
        while True:
            index = self.skip(index)
            if index >= len(self.lines):
                break
            line = self.lines[index]
            if line.indent < indent or line.text in {"...", "---"}:
                break
            if line.indent > indent:
                raise YamlError(f"line {line.number}: unexpected indentation")
            if not _is_sequence_item(line.text):
                break
            content = line.text[1:]
            stripped = content.lstrip(" \t")
            if not stripped or stripped.startswith("#"):
                following = self.skip(index + 1)
                if (
                    following < len(self.lines)
                    and self.lines[following].indent > indent
                ):
                    value, index = self.node(following, indent)
                else:
                    value, index = None, index + 1
            else:
                column = indent + 1 + len(content) - len(stripped)
                # Treat the item's content as a line of its own at its column,
                # so "- key: value" starts a mapping indented to "key".
                self.lines[index] = _Line(column, stripped, line.number)
                if _is_sequence_item(stripped) or _split_key(stripped) is not None:
                    value, index = self.node(index, indent)
                else:
                    value, index = self.scalar(stripped, index, indent)
            result.append(value)
        return result, index

    def continuation(self, index: int, parent: int) -> tuple[list[str], int]:
        """Lines after ``index`` that continue a scalar indented under ``parent``."""
        parts: list[str] = []
        following = index + 1
        consumed = following
        while following < len(self.lines):
            line = self.lines[following]
            if not line.text:
                parts.append("")
                following += 1
                continue
            if line.indent <= parent or line.text.startswith("#"):
                break
            parts.append(line.text)
            following += 1
            consumed = following
        while parts and not parts[-1]:
            parts.pop()
        return parts, consumed

    def scalar(self, text: str, index: int, parent: int) -> tuple[Any, int]:
        number = self.lines[index].number
        if text[:1] in {'"', "'"}:
            return self.quoted(text, index, parent)
        if text[:1] in {"[", "{"}:
            parts, following = self.continuation(index, parent)
            flow = " ".join([_strip_comment(text), *map(_strip_comment, parts)])
            return _FlowParser(flow, number).parse(), following
        if _unsupported(text):
            raise YamlError(f"line {number}: anchors, tags and aliases unsupported")
        first = _strip_comment(text)
        if text.startswith("#") or (first != text and not first):
            return None, index + 1
        parts, following = self.continuation(index, parent)
        lines = [first]
        for part in parts:
            if part and _split_key(part) is not None:
                raise YamlError(f"line {number}: mapping key inside a scalar")
            stripped = _strip_comment(part) if part else part
            lines.append(stripped)
            if part and stripped != part:
                break
        if len(lines) == 1:
            return resolve_scalar(first), following
        return _fold(lines), following

    def quoted(self, text: str, index: int, parent: int) -> tuple[str, int]:
        quote = text[0]
        number = self.lines[index].number
        body = text[1:]
        pieces: list[str] = []
        current = index
        while True:
            end = _quoted_end(body, quote)
            if end >= 0:
                pieces.append(body[:end])
                after = body[end + 1 :].strip(" \t")
                if after and not after.startswith("#"):
                    raise YamlError(f"line {number}: text after a quoted scalar")
                break
            pieces.append(body)
            current += 1
            if current >= len(self.lines):
                raise YamlError(f"line {number}: unterminated quoted scalar")
            line = self.lines[current]
            if line.text and line.indent <= parent:
                raise YamlError(f"line {number}: unterminated quoted scalar")
            body = line.text
        if len(pieces) == 1:
            value = pieces[0]
        else:
            value = _fold_quoted(pieces, quote)
        if quote == '"':
            return _unescape_double(value, number), current + 1
        return value.replace("''", "'"), current + 1

    def block_scalar(self, header: str, index: int, indent: int) -> tuple[str, int]:
        number = self.lines[index].number
        match = re.fullmatch(r"([|>])([-+]?)([1-9]?)([-+]?)\s*(?:#.*)?", header)
        if not match or (match.group(2) and match.group(4)):
            raise YamlError(f"line {number}: invalid block scalar header")
        style = match.group(1)
        chomping = match.group(2) or match.group(4)
        explicit = int(match.group(3)) if match.group(3) else 0
        following = index + 1
        body: list[_Line] = []
        while following < len(self.lines):
            line = self.lines[following]
            if line.text and line.indent <= indent:
                break
            body.append(line)
            following += 1
        content_indent = indent + explicit if explicit else 0
        if not content_indent:
            first = next((line for line in body if line.text), None)
            content_indent = first.indent if first else indent + 1
        texts: list[str] = []
        for line in body:
            if not line.text:
                texts.append("")
            elif line.indent < content_indent:
                raise YamlError(f"line {line.number}: bad block indentation")
            else:
                texts.append(" " * (line.indent - content_indent) + line.text)
        trailing = 0
        while texts and not texts[-1]:
            texts.pop()
            trailing += 1
        value = "\n".join(texts) if style == "|" else _fold_block(texts)
        if not texts:
            return ("\n" * trailing if chomping == "+" else ""), following
        if chomping == "-":
            return value, following
        if chomping == "+":
            return value + "\n" * (trailing + 1), following
        return value + "\n", following


def _fold_quoted(pieces: list[str], quote: str) -> str:
    """Fold the lines of a quoted scalar.

    A line break becomes a space, each empty line in between becomes a line
    feed, and in double quotes a trailing backslash joins lines directly.
    """
    last = len(pieces) - 1
    result = pieces[0].rstrip(" \t")
    empty = 0
    escaped = False
    if quote == '"' and re.search(r"(?<!\\)(?:\\\\)*\\$", pieces[0]):
        result, escaped = pieces[0][:-1], True
    for position, piece in enumerate(pieces[1:], start=1):
        piece = piece.lstrip(" \t")
        if position != last:
            if not piece.strip(" \t"):
                empty += 1
                continue
            if quote == '"' and re.search(r"(?<!\\)(?:\\\\)*\\$", piece):
                separator = "\n" * empty if empty else ("" if escaped else " ")
                result += separator + piece[:-1]
                empty, escaped = 0, True
                continue
            piece = piece.rstrip(" \t")
        separator = "\n" * empty if empty else ("" if escaped else " ")
        result += separator + piece
        empty, escaped = 0, False
    return result


def _fold_block(texts: list[str]) -> str:
    """Fold the lines of a ``>`` block scalar; indented lines keep their breaks."""
    result = texts[0] if texts else ""
    previous_text = texts[0] if texts else ""
    for position in range(1, len(texts)):
        text, previous = texts[position], texts[position - 1]
        if not text:
            result += "\n"
            continue
        more = text.startswith((" ", "\t")) or previous_text.startswith((" ", "\t"))
        if not previous:
            result += ("\n" if more else "") + text
        else:
            result += ("\n" if more else " ") + text
        previous_text = text
    return result


class _FlowParser:
    """Single-line flow collections such as ``[a, b]`` or ``{a: 1}``."""

    def __init__(self, text: str, number: int):
        self.text = text
        self.position = 0
        self.number = number

    def error(self, message: str) -> YamlError:
        return YamlError(f"line {self.number}: {message} in flow collection")

    def spaces(self) -> None:
        while self.position < len(self.text) and self.text[self.position] in " \t":
            self.position += 1

    def parse(self) -> Any:
        value = self.node()
        self.spaces()
        if self.position != len(self.text):
            raise self.error("unexpected text")
        return value

    def node(self) -> Any:
        self.spaces()
        character = self.text[self.position : self.position + 1]
        if character == "[":
            return self.sequence()
        if character == "{":
            return self.mapping()
        if character in {'"', "'"}:
            end = _quoted_end(self.text[self.position + 1 :], character)
            if end < 0:
                raise self.error("unterminated string")
            body = self.text[self.position + 1 : self.position + 1 + end]
            self.position += end + 2
            if character == '"':
                return _unescape_double(body, self.number)
            return body.replace("''", "'")
        if not character or character in _INDICATORS:
            raise self.error("unsupported value")
        start = self.position
        while self.position < len(self.text):
            character = self.text[self.position]
            if character in ",[]{}":
                break
            if character == ":" and self.text[
                self.position + 1 : self.position + 2
            ] in {
                "",
                " ",
                ",",
                "]",
                "}",
            }:
                break
            self.position += 1
        return resolve_scalar(self.text[start : self.position].strip())

    def sequence(self) -> list[Any]:
        self.position += 1
        result: list[Any] = []
        while True:
            self.spaces()
            if self.text[self.position : self.position + 1] == "]":
                self.position += 1
                return result
            result.append(self.node())
            self.spaces()
            character = self.text[self.position : self.position + 1]
            if character == ",":
                self.position += 1
            elif character != "]":
                raise self.error("expected , or ]")

    def mapping(self) -> dict[Any, Any]:
        self.position += 1
        result: dict[Any, Any] = {}
        while True:
            self.spaces()
            if self.text[self.position : self.position + 1] == "}":
                self.position += 1
                return result
            key = self.node()
            self.spaces()
            value = None
            if self.text[self.position : self.position + 1] == ":":
                self.position += 1
                self.spaces()
                if self.text[self.position : self.position + 1] not in {",", "}"}:
                    value = self.node()
            try:
                result[key] = value
            except TypeError as error:
                raise self.error("unhashable key") from error
            self.spaces()
            character = self.text[self.position : self.position + 1]
            if character == ",":
                self.position += 1
            elif character != "}":
                raise self.error("expected , or }")


def loads(text: str) -> Any:
    """Parse one YAML document; raise ``YamlError`` for unsupported input."""
    if text.startswith("﻿"):
        text = text[1:]
    try:
        return _Parser(text).document()
    except RecursionError as error:
        raise YamlError("YAML nesting is too deep") from error
