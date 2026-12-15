"""Pure-stdlib YAML 1.2 Core Schema subset parser and canonical emitter.

Supports the full YAML construct set used by CLIProxyAPI v8 and LiteLLM
configs (block mappings/sequences, compact mapping-in-sequence items, single
and double quoted scalars, block scalars `|`/`>`, flow collections `{}`/`[]`,
comments, and YAML 1.2 Core Schema types) while failing closed on duplicate
keys, tab indentation, multi-document streams, anchors/aliases, and explicit
tags.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any


class YamlError(ValueError):
    """Raised when YAML input is malformed or uses unsupported syntax."""


_INT_DEC_RE = re.compile(r"^[+-]?[0-9]+$")
_INT_HEX_RE = re.compile(r"^0x[0-9a-fA-F]+$")
_INT_OCT_RE = re.compile(r"^0o[0-7]+$")
_FLOAT_RE = re.compile(
    r"^[+-]?(?:(?:\.[0-9]+|[0-9]+\.[0-9]*)(?:[eE][+-]?[0-9]+)?|[0-9]+[eE][+-]?[0-9]+)$"
)
_BLOCK_SCALAR_HEADER_RE = re.compile(r"^([|>])([+-]?)([1-9]?)(?:\s*(?:#.*)?)?$")
_BLOCK_SCALAR_HEADER_ALT_RE = re.compile(r"^([|>])([1-9])([+-]?)(?:\s*(?:#.*)?)?$")

_YAML_SPECIAL_LEADING = frozenset("-?:,[]{}#&*!|>'\"%@`")
_YAML_EMIT_RESERVED = frozenset(
    {
        "null",
        "Null",
        "NULL",
        "~",
        "true",
        "True",
        "TRUE",
        "false",
        "False",
        "FALSE",
        "yes",
        "Yes",
        "YES",
        "no",
        "No",
        "NO",
        "on",
        "On",
        "ON",
        "off",
        "Off",
        "OFF",
        "y",
        "Y",
        "n",
        "N",
        ".inf",
        ".Inf",
        ".INF",
        "+.inf",
        "+.Inf",
        "+.INF",
        "-.inf",
        "-.Inf",
        "-.INF",
        ".nan",
        ".NaN",
        ".NAN",
    }
)


@dataclass(frozen=True)
class _Line:
    lineno: int
    indent: int
    text: str  # content after leading spaces (raw, before comment stripping)
    raw: str


def _preprocess_lines(text: str) -> list[_Line]:
    if "\r\n" in text:
        text = text.replace("\r\n", "\n")
    if "\r" in text:
        text = text.replace("\r", "\n")
    result: list[_Line] = []
    for lineno, raw in enumerate(text.split("\n"), 1):
        stripped_leading = raw.lstrip(" ")
        indent = len(raw) - len(stripped_leading)
        if stripped_leading.startswith("\t"):
            raise YamlError(f"Line {lineno}: tab indentation is not allowed in YAML")
        result.append(_Line(lineno=lineno, indent=indent, text=stripped_leading, raw=raw))
    return result


def _strip_comment(text: str, lineno: int) -> str:
    """Strip an unquoted YAML `# ...` comment from a single-line value/key.

    In YAML 1.2, quotes only open quoted scalars at the start of a scalar or
    inside flow collections (`[` / `{`). Quotes/apostrophes inside plain
    scalars (e.g. `the request's value`) are literal characters.
    """
    stripped = text.lstrip(" ")
    if not stripped:
        return ""
    if stripped[0] not in ("'", '"', "[", "{"):
        for i, ch in enumerate(text):
            if ch == "#" and (i == 0 or text[i - 1].isspace()):
                return text[:i].rstrip()
        return text.rstrip()

    in_single = False
    in_double = False
    escaped = False
    for i, ch in enumerate(text):
        if in_single:
            if ch == "'":
                in_single = False
            continue
        if in_double:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch == "#" and (i == 0 or text[i - 1].isspace()):
            return text[:i].rstrip()
    if in_single or in_double:
        raise YamlError(f"Line {lineno}: unterminated quoted string")
    return text.rstrip()


def _parse_double_quoted(text: str, start: int, lineno: int) -> tuple[str, int]:
    """Parse a YAML 1.2 double-quoted scalar starting at index `start`."""
    assert text[start] == '"'
    i = start + 1
    n = len(text)
    out: list[str] = []
    simple_escapes = {
        "0": "\x00",
        "a": "\x07",
        "b": "\x08",
        "t": "\t",
        "\t": "\t",
        "n": "\n",
        "v": "\x0b",
        "f": "\x0c",
        "r": "\r",
        "e": "\x1b",
        " ": " ",
        '"': '"',
        "/": "/",
        "\\": "\\",
        "N": "\x85",
        "_": "\xa0",
        "L": "\u2028",
        "P": "\u2029",
    }
    while i < n:
        ch = text[i]
        if ch == '"':
            return "".join(out), i + 1
        if ch == "\\":
            i += 1
            if i >= n:
                raise YamlError(f"Line {lineno}: trailing backslash in double-quoted string")
            esc = text[i]
            if esc in simple_escapes:
                out.append(simple_escapes[esc])
                i += 1
            elif esc in ("x", "u", "U"):
                width = {"x": 2, "u": 4, "U": 8}[esc]
                hex_part = text[i + 1 : i + 1 + width]
                if len(hex_part) != width or not all(c in "0123456789abcdefABCDEF" for c in hex_part):
                    raise YamlError(f"Line {lineno}: invalid \\{esc} escape sequence")
                codepoint = int(hex_part, 16)
                if codepoint > 0x10FFFF:
                    raise YamlError(f"Line {lineno}: Unicode code point out of range")
                out.append(chr(codepoint))
                i += 1 + width
            else:
                raise YamlError(f"Line {lineno}: unsupported escape sequence '\\{esc}'")
        else:
            out.append(ch)
            i += 1
    raise YamlError(f"Line {lineno}: unterminated double-quoted string")


def _parse_single_quoted(text: str, start: int, lineno: int) -> tuple[str, int]:
    """Parse a YAML single-quoted scalar (`''` -> `'`)."""
    assert text[start] == "'"
    i = start + 1
    n = len(text)
    out: list[str] = []
    while i < n:
        ch = text[i]
        if ch == "'":
            if i + 1 < n and text[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            return "".join(out), i + 1
        out.append(ch)
        i += 1
    raise YamlError(f"Line {lineno}: unterminated single-quoted string")


def _parse_plain_scalar(token: str, lineno: int) -> Any:
    if not token:
        return None
    if token[0] in ("&", "*", "!"):
        raise YamlError(f"Line {lineno}: unsupported YAML anchor/alias/tag syntax")
    if token in ("null", "Null", "NULL", "~"):
        return None
    if token in ("true", "True", "TRUE"):
        return True
    if token in ("false", "False", "FALSE"):
        return False
    if _INT_DEC_RE.fullmatch(token):
        return int(token, 10)
    if _INT_HEX_RE.fullmatch(token):
        return int(token, 16)
    if _INT_OCT_RE.fullmatch(token):
        return int(token, 8)
    if _FLOAT_RE.fullmatch(token):
        return float(token)
    return token


def _parse_flow_value(
    text: str, pos: int, lineno: int, *, stop_at_colon: bool = False
) -> tuple[Any, int]:
    n = len(text)
    while pos < n and text[pos].isspace():
        pos += 1
    if pos >= n:
        raise YamlError(f"Line {lineno}: unexpected end of flow collection")
    ch = text[pos]
    if ch == "[":
        return _parse_flow_list(text, pos, lineno)
    if ch == "{":
        return _parse_flow_dict(text, pos, lineno)
    if ch == '"':
        return _parse_double_quoted(text, pos, lineno)
    if ch == "'":
        return _parse_single_quoted(text, pos, lineno)
    start = pos
    while pos < n and text[pos] not in (",", "]", "}"):
        if stop_at_colon and text[pos] == ":" and (
            pos + 1 == n or text[pos + 1] in (" ", "\t", ",", "]", "}")
        ):
            break
        pos += 1
    token = text[start:pos].strip()
    return _parse_plain_scalar(token, lineno), pos


def _parse_flow_list(text: str, pos: int, lineno: int) -> tuple[list[Any], int]:
    assert text[pos] == "["
    pos += 1
    n = len(text)
    items: list[Any] = []
    while True:
        while pos < n and text[pos].isspace():
            pos += 1
        if pos >= n:
            raise YamlError(f"Line {lineno}: unterminated flow sequence '['")
        if text[pos] == "]":
            return items, pos + 1
        val, pos = _parse_flow_value(text, pos, lineno)
        items.append(val)
        while pos < n and text[pos].isspace():
            pos += 1
        if pos >= n:
            raise YamlError(f"Line {lineno}: unterminated flow sequence '['")
        if text[pos] == ",":
            pos += 1
            continue
        if text[pos] == "]":
            return items, pos + 1
        raise YamlError(f"Line {lineno}: expected ',' or ']' in flow sequence")


def _parse_flow_dict(text: str, pos: int, lineno: int) -> tuple[dict[str, Any], int]:
    assert text[pos] == "{"
    pos += 1
    n = len(text)
    mapping: dict[str, Any] = {}
    while True:
        while pos < n and text[pos].isspace():
            pos += 1
        if pos >= n:
            raise YamlError(f"Line {lineno}: unterminated flow mapping '{{'")
        if text[pos] == "}":
            return mapping, pos + 1
        key_val, pos = _parse_flow_value(text, pos, lineno, stop_at_colon=True)
        if not isinstance(key_val, str):
            key = str(key_val)
        else:
            key = key_val
        while pos < n and text[pos].isspace():
            pos += 1
        if pos >= n or text[pos] != ":":
            raise YamlError(f"Line {lineno}: expected ':' in flow mapping")
        pos += 1
        while pos < n and text[pos].isspace():
            pos += 1
        if pos < n and text[pos] in (",", "}"):
            val: Any = None
        else:
            val, pos = _parse_flow_value(text, pos, lineno)
        if key in mapping:
            raise YamlError(f"Line {lineno}: duplicate mapping key {key!r}")
        mapping[key] = val
        while pos < n and text[pos].isspace():
            pos += 1
        if pos >= n:
            raise YamlError(f"Line {lineno}: unterminated flow mapping '{{'")
        if text[pos] == ",":
            pos += 1
            continue
        if text[pos] == "}":
            return mapping, pos + 1
        raise YamlError(f"Line {lineno}: expected ',' or '}}' in flow mapping")


def _parse_inline_value(text: str, lineno: int) -> Any:
    cleaned = _strip_comment(text, lineno).strip()
    if not cleaned:
        return None
    first = cleaned[0]
    if first == '"':
        val, end = _parse_double_quoted(cleaned, 0, lineno)
        if cleaned[end:].strip():
            raise YamlError(f"Line {lineno}: unexpected trailing content after double-quoted string")
        return val
    if first == "'":
        val, end = _parse_single_quoted(cleaned, 0, lineno)
        if cleaned[end:].strip():
            raise YamlError(f"Line {lineno}: unexpected trailing content after single-quoted string")
        return val
    if first == "[":
        val, end = _parse_flow_list(cleaned, 0, lineno)
        if cleaned[end:].strip():
            raise YamlError(f"Line {lineno}: unexpected trailing content after flow sequence")
        return val
    if first == "{":
        val, end = _parse_flow_dict(cleaned, 0, lineno)
        if cleaned[end:].strip():
            raise YamlError(f"Line {lineno}: unexpected trailing content after flow mapping")
        return val
    return _parse_plain_scalar(cleaned, lineno)


def _split_mapping_entry(text: str, lineno: int) -> tuple[str, str] | None:
    """Split a block mapping entry `key: rest` -> `(key, rest)`, or `None` if not a mapping."""
    if not text:
        return None
    if text[0] == "?":
        if len(text) == 1 or text[1].isspace():
            raise YamlError(f"Line {lineno}: explicit complex mapping keys ('?') are not supported")
    if text[0] == '"':
        key, end = _parse_double_quoted(text, 0, lineno)
        rest = text[end:]
        stripped = rest.lstrip(" ")
        if not stripped.startswith(":"):
            return None
        after_colon = stripped[1:]
        if after_colon and not after_colon[0].isspace():
            return None
        return key, after_colon.lstrip(" ")
    if text[0] == "'":
        key, end = _parse_single_quoted(text, 0, lineno)
        rest = text[end:]
        stripped = rest.lstrip(" ")
        if not stripped.startswith(":"):
            return None
        after_colon = stripped[1:]
        if after_colon and not after_colon[0].isspace():
            return None
        return key, after_colon.lstrip(" ")
    if text[0] in ("[", "{"):
        return None

    for i, ch in enumerate(text):
        if ch == "#" and (i == 0 or text[i - 1].isspace()):
            return None
        if ch == ":":
            if i + 1 == len(text) or text[i + 1].isspace():
                raw_key = text[:i].strip()
                if not raw_key:
                    raise YamlError(f"Line {lineno}: empty mapping key")
                if raw_key == "<<":
                    raise YamlError(f"Line {lineno}: YAML merge key '<<' is not supported")
                if raw_key[0] in ("&", "*", "!"):
                    raise YamlError(f"Line {lineno}: unsupported YAML anchor/alias/tag on key")
                return raw_key, text[i + 1 :].lstrip(" ")
    return None


def _is_sequence_line(text: str) -> bool:
    return text == "-" or (text.startswith("-") and len(text) > 1 and text[1] == " ")


def _parse_block_scalar_header(rest: str) -> tuple[str, str, int | None] | None:
    stripped = rest.strip()
    m = _BLOCK_SCALAR_HEADER_RE.fullmatch(stripped)
    if m:
        style, chomp, indent_str = m.groups()
        return style, chomp, (int(indent_str) if indent_str else None)
    m2 = _BLOCK_SCALAR_HEADER_ALT_RE.fullmatch(stripped)
    if m2:
        style, indent_str, chomp = m2.groups()
        return style, chomp, int(indent_str)
    return None


class _Parser:
    def __init__(self, lines: list[_Line]) -> None:
        self.lines = lines
        self.idx = 0

    def _skip_ignorable(self) -> None:
        while self.idx < len(self.lines):
            txt = self.lines[self.idx].text
            if not txt or txt.startswith("#"):
                self.idx += 1
                continue
            break

    def _peek(self) -> _Line | None:
        self._skip_ignorable()
        if self.idx >= len(self.lines):
            return None
        return self.lines[self.idx]

    def parse_document(self) -> Any:
        line = self._peek()
        if line is None:
            return None
        if line.indent == 0 and line.text in ("---", "--- "):
            self.idx += 1
            line = self._peek()
            if line is None:
                return None
        if line.indent == 0 and line.text.startswith("--- "):
            # Inline scalar on document start marker
            val = _parse_inline_value(line.text[4:], line.lineno)
            self.idx += 1
        else:
            val = self._parse_node(line.indent)

        nxt = self._peek()
        if nxt is not None and nxt.indent == 0 and nxt.text == "...":
            self.idx += 1
            nxt = self._peek()
        if nxt is not None:
            raise YamlError(
                f"Line {nxt.lineno}: unexpected trailing content or multiple YAML documents"
            )
        return val

    def _parse_block_scalar(self, parent_indent: int, style: str, chomp: str, explicit_indent: int | None) -> str:
        raw_lines: list[tuple[int, str]] = []
        block_indent: int | None = (
            parent_indent + explicit_indent if explicit_indent is not None else None
        )
        while self.idx < len(self.lines):
            line = self.lines[self.idx]
            if line.text == "":
                raw_lines.append((line.indent, ""))
                self.idx += 1
                continue
            if block_indent is None:
                if line.indent <= parent_indent:
                    break
                block_indent = line.indent
            elif line.indent < block_indent:
                break
            raw_lines.append((line.indent, line.raw[block_indent:]))
            self.idx += 1

        if not raw_lines:
            return ""
        # Trim trailing empty lines, counting them for chomping
        trailing_empties = 0
        while raw_lines and raw_lines[-1][1] == "":
            raw_lines.pop()
            trailing_empties += 1

        if style == "|":
            body = "\n".join(content for _, content in raw_lines)
        else:
            # Folded scalar `>`
            parts: list[str] = []
            for idx, (_, content) in enumerate(raw_lines):
                if idx == 0:
                    parts.append(content)
                elif content == "" or raw_lines[idx - 1][1] == "":
                    parts.append("\n" + content)
                elif content.startswith(" ") or raw_lines[idx - 1][1].startswith(" "):
                    parts.append("\n" + content)
                else:
                    parts.append(" " + content)
            body = "".join(parts)

        if not body and chomp == "-":
            return ""
        if chomp == "-":
            return body
        if chomp == "+":
            return body + ("\n" * (trailing_empties + (1 if raw_lines else 0)))
        return (body + "\n") if raw_lines else ""

    def _parse_node(self, expected_indent: int) -> Any:
        line = self._peek()
        if line is None:
            return None
        if line.indent != expected_indent:
            raise YamlError(
                f"Line {line.lineno}: unexpected indentation {line.indent} (expected {expected_indent})"
            )
        if _is_sequence_line(line.text):
            return self._parse_sequence(expected_indent)
        if _split_mapping_entry(line.text, line.lineno) is not None:
            return self._parse_mapping(expected_indent)
        val = _parse_inline_value(line.text, line.lineno)
        self.idx += 1
        return val

    def _parse_mapping(self, indent: int, initial_entry: tuple[str, str, int] | None = None) -> dict[str, Any]:
        mapping: dict[str, Any] = {}

        def _consume_entry(key: str, rest: str, lineno: int) -> None:
            if key in mapping:
                raise YamlError(f"Line {lineno}: duplicate mapping key {key!r}")
            block_header = _parse_block_scalar_header(rest)
            if block_header is not None:
                style, chomp, explicit_indent = block_header
                mapping[key] = self._parse_block_scalar(indent, style, chomp, explicit_indent)
                return
            rest_clean = _strip_comment(rest, lineno).strip()
            if rest_clean:
                mapping[key] = _parse_inline_value(rest, lineno)
                return
            nxt = self._peek()
            if nxt is None or nxt.indent < indent:
                mapping[key] = None
                return
            if nxt.indent == indent and _is_sequence_line(nxt.text):
                # YAML allows sequence items at the same indent as the parent mapping key
                mapping[key] = self._parse_sequence(nxt.indent)
                return
            if nxt.indent > indent:
                mapping[key] = self._parse_node(nxt.indent)
                return
            mapping[key] = None

        if initial_entry is not None:
            key, rest, lineno = initial_entry
            _consume_entry(key, rest, lineno)

        while True:
            line = self._peek()
            if line is None or line.indent < indent:
                break
            if line.indent > indent:
                raise YamlError(
                    f"Line {line.lineno}: unexpected indentation {line.indent} inside mapping at {indent}"
                )
            if _is_sequence_line(line.text):
                break
            if line.indent == 0 and line.text in ("---", "..."):
                break
            split = _split_mapping_entry(line.text, line.lineno)
            if split is None:
                raise YamlError(f"Line {line.lineno}: expected mapping entry 'key: value'")
            self.idx += 1
            _consume_entry(split[0], split[1], line.lineno)
        return mapping

    def _parse_sequence(self, indent: int) -> list[Any]:
        items: list[Any] = []
        while True:
            line = self._peek()
            if line is None or line.indent < indent:
                break
            if line.indent > indent:
                raise YamlError(
                    f"Line {line.lineno}: unexpected indentation {line.indent} inside sequence at {indent}"
                )
            if not _is_sequence_line(line.text):
                break
            self.idx += 1
            after_dash = line.text[1:]
            spaces = len(after_dash) - len(after_dash.lstrip(" "))
            rest = after_dash[spaces:]
            item_indent = indent + 1 + max(spaces, 1)

            block_header = _parse_block_scalar_header(rest)
            if block_header is not None:
                style, chomp, explicit_indent = block_header
                items.append(self._parse_block_scalar(indent, style, chomp, explicit_indent))
                continue

            rest_clean = _strip_comment(rest, line.lineno).strip()
            if not rest_clean:
                nxt = self._peek()
                if nxt is not None and nxt.indent > indent:
                    items.append(self._parse_node(nxt.indent))
                else:
                    items.append(None)
                continue

            if _is_sequence_line(rest):
                # Nested sequence on the same line: `- - item`
                nested_line = _Line(
                    lineno=line.lineno,
                    indent=item_indent,
                    text=rest,
                    raw=(" " * item_indent) + rest,
                )
                self.lines.insert(self.idx, nested_line)
                items.append(self._parse_sequence(item_indent))
                continue

            split = _split_mapping_entry(rest, line.lineno)
            if split is not None:
                items.append(
                    self._parse_mapping(item_indent, initial_entry=(split[0], split[1], line.lineno))
                )
                continue

            items.append(_parse_inline_value(rest, line.lineno))
        return items


def loads_yaml(text: str) -> Any:
    """Parse a YAML 1.2 subset document into Python primitives."""
    if not isinstance(text, str):
        raise YamlError("YAML input must be a string")
    lines = _preprocess_lines(text)
    return _Parser(lines).parse_document()


def _needs_quoting(value: str) -> bool:
    if value == "":
        return True
    if value != value.strip():
        return True
    if value in _YAML_EMIT_RESERVED:
        return True
    if _INT_DEC_RE.fullmatch(value) or _INT_HEX_RE.fullmatch(value) or _INT_OCT_RE.fullmatch(value):
        return True
    if _FLOAT_RE.fullmatch(value):
        return True
    if value[0] in _YAML_SPECIAL_LEADING:
        return True
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        return True
    if ": " in value or value.endswith(":") or " #" in value:
        return True
    if any(ch in value for ch in ('"', "'", "\\", "\n", "\r", "\t")):
        return True
    return False


def _format_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise YamlError("Non-finite float values are not supported")
        return repr(value)
    if isinstance(value, str):
        if not _needs_quoting(value):
            return value
        # Use single quotes when string has backslashes/double quotes and no control chars or single quotes
        if (
            ("\\" in value or '"' in value)
            and "'" not in value
            and not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)
        ):
            return f"'{value}'"
        return json.dumps(value, ensure_ascii=False)
    raise YamlError(f"Unsupported value type for YAML serialization: {type(value).__name__}")


def _format_key(key: Any) -> str:
    if not isinstance(key, str):
        raise YamlError(f"YAML mapping keys must be strings, got {type(key).__name__}")
    if not key or _needs_quoting(key) or ":" in key:
        return json.dumps(key, ensure_ascii=False)
    return key


def _emit_lines(value: Any, indent: int, out: list[str]) -> None:
    prefix = " " * indent
    if isinstance(value, dict):
        if not value:
            out.append(f"{prefix}{{}}")
            return
        for key, item in value.items():
            k = _format_key(key)
            if isinstance(item, dict):
                if not item:
                    out.append(f"{prefix}{k}: {{}}")
                else:
                    out.append(f"{prefix}{k}:")
                    _emit_lines(item, indent + 2, out)
            elif isinstance(item, list):
                if not item:
                    out.append(f"{prefix}{k}: []")
                else:
                    out.append(f"{prefix}{k}:")
                    _emit_lines(item, indent + 2, out)
            else:
                out.append(f"{prefix}{k}: {_format_scalar(item)}")
        return

    if isinstance(value, list):
        if not value:
            out.append(f"{prefix}[]")
            return
        for item in value:
            if isinstance(item, dict):
                if not item:
                    out.append(f"{prefix}- {{}}")
                    continue
                entries = list(item.items())
                first_k, first_v = entries[0]
                fk = _format_key(first_k)
                if isinstance(first_v, dict):
                    if not first_v:
                        out.append(f"{prefix}- {fk}: {{}}")
                    else:
                        out.append(f"{prefix}- {fk}:")
                        _emit_lines(first_v, indent + 4, out)
                elif isinstance(first_v, list):
                    if not first_v:
                        out.append(f"{prefix}- {fk}: []")
                    else:
                        out.append(f"{prefix}- {fk}:")
                        _emit_lines(first_v, indent + 4, out)
                else:
                    out.append(f"{prefix}- {fk}: {_format_scalar(first_v)}")
                for rest_k, rest_v in entries[1:]:
                    rk = _format_key(rest_k)
                    if isinstance(rest_v, dict):
                        if not rest_v:
                            out.append(f"{prefix}  {rk}: {{}}")
                        else:
                            out.append(f"{prefix}  {rk}:")
                            _emit_lines(rest_v, indent + 4, out)
                    elif isinstance(rest_v, list):
                        if not rest_v:
                            out.append(f"{prefix}  {rk}: []")
                        else:
                            out.append(f"{prefix}  {rk}:")
                            _emit_lines(rest_v, indent + 4, out)
                    else:
                        out.append(f"{prefix}  {rk}: {_format_scalar(rest_v)}")
            elif isinstance(item, list):
                if not item:
                    out.append(f"{prefix}- []")
                else:
                    out.append(f"{prefix}-")
                    _emit_lines(item, indent + 2, out)
            else:
                out.append(f"{prefix}- {_format_scalar(item)}")
        return

    out.append(f"{prefix}{_format_scalar(value)}")


def dumps_yaml(data: Any) -> str:
    """Serialize Python primitives into deterministic 2-space block YAML."""
    out: list[str] = []
    _emit_lines(data, 0, out)
    return "\n".join(out) + "\n"
