"""FETCH row and BODYSTRUCTURE parsing, plus rebuilding a small message from only the parts we need."""

from __future__ import annotations

import re
import secrets
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, fields
from email.header import decode_header, make_header
from email.message import Message
from email.utils import collapse_rfc2231_value
from typing import Any

from mcp_email_server.emails.classic import _METADATA_FETCH_ROW, _fetch_attribute, _frame_fetch_row

_ERROR = "Provider returned an unreadable FETCH row"
_TOKEN = re.compile(rb'\s*(?:([()])|"((?:[^"\\]|\\.)*)"|(\x00)|([^\s()"\x00]+))', re.DOTALL)
_MAX_DEPTH = 40


@dataclass(frozen=True)
class Nested:
    """A parenthesized FETCH value and the literals that were inside it, in order."""

    raw: bytes
    literals: tuple[bytes, ...] = ()


def fetch_rows(lines: Iterable[Any]) -> Iterator[dict[bytes, bytes | Nested]]:
    """Yield one attribute map per FETCH row. An unreadable row is skipped, never guessed at."""
    data = list(lines)
    last = -1
    for index, line in enumerate(data):
        if index <= last or not isinstance(line, bytes):
            continue
        row = _METADATA_FETCH_ROW.match(line)
        if row is None:
            continue
        try:
            raw, literals, last = _frame_fetch_row(data, index, line[row.end() :], _ERROR)
            yield _attributes(raw, literals)
        except (RuntimeError, IndexError):
            continue


def _attributes(raw: bytes, literals: dict[int, bytearray]) -> dict[bytes, bytes | Nested]:
    if not raw.startswith(b" ("):
        raise RuntimeError(_ERROR)
    pos, found = 2, {}
    while True:
        name, value, end = _fetch_attribute(raw, pos, _ERROR)
        start = end - len(value)
        if value == b"\x00":
            found[name] = bytes(literals[start])
        elif value.startswith(b"("):
            found[name] = Nested(value, tuple(bytes(v) for k, v in sorted(literals.items()) if start <= k < end))
        elif value.startswith(b'"'):
            found[name] = re.sub(rb"\\(.)", rb"\1", value[1:-1], flags=re.DOTALL)
        else:
            found[name] = b"" if value.upper() == b"NIL" else value
        if raw[end : end + 1] == b")":
            return found
        pos = end + 1


def _parse_list(value: Nested) -> list[Any]:
    """Turn a parenthesized IMAP value into nested lists of ``str`` and ``None``."""
    literals = iter(value.literals)
    root: list[Any] = []
    stack = [root]
    pos = 0
    while pos < len(value.raw):
        match = _TOKEN.match(value.raw, pos)
        if match is None:
            break
        pos = match.end()
        paren, quoted, literal, atom = match.groups()
        if paren == b"(":
            if len(stack) > _MAX_DEPTH:
                raise ValueError("BODYSTRUCTURE is nested too deeply")
            child: list[Any] = []
            stack[-1].append(child)
            stack.append(child)
        elif paren == b")":
            if len(stack) == 1:
                raise ValueError("BODYSTRUCTURE is unbalanced")
            stack.pop()
        elif quoted is not None:
            stack[-1].append(re.sub(rb"\\(.)", rb"\1", quoted, flags=re.DOTALL).decode("utf-8", "replace"))
        elif literal is not None:
            stack[-1].append(next(literals, b"").decode("utf-8", "replace"))
        else:
            stack[-1].append(None if atom.upper() == b"NIL" else atom.decode("utf-8", "replace"))
    return root[0] if root and isinstance(root[0], list) else []


@dataclass(slots=True)
class Part:
    """One MIME node. ``section`` is the IMAP part number, empty for multipart containers."""

    kind: str
    section: str = ""
    encoding: str = "7bit"
    charset: str = ""
    size: int = 0
    disposition: str = ""
    name: str = ""
    cid: str = ""
    children: list[Part] = field(default_factory=list)

    def walk(self) -> Iterator[Part]:
        """Yield leaves, without entering an attached message."""
        if self.children:
            for child in self.children:
                yield from child.walk()
        else:
            yield self

    @property
    def is_attachment(self) -> bool:
        """Same rule as ``EmailClient._is_attachment_part``."""
        return self.disposition == "attachment" or self.kind == "message/rfc822" or bool(self.name)

    @property
    def is_embedded_image(self) -> bool:
        """A logo or signature image shown inside the text, not something the sender attached."""
        return self.kind.startswith("image/") and bool(self.cid) and self.disposition != "attachment"

    @property
    def decoded_size(self) -> int:
        return self.size * 3 // 4 if self.encoding == "base64" else self.size

    def dump(self) -> dict[str, Any]:
        data = {f.name: v for f in fields(self) if (v := getattr(self, f.name)) and f.name != "children"}
        if self.children:
            data["children"] = [child.dump() for child in self.children]
        return data

    @classmethod
    def load(cls, data: dict[str, Any]) -> Part:
        return cls(**{**data, "children": [cls.load(child) for child in data.get("children", [])]})


def _params(value: Any) -> dict[str, str]:
    if not isinstance(value, list):
        return {}
    pairs = zip(value[::2], value[1::2], strict=False)
    return {str(k).lower(): v for k, v in pairs if isinstance(k, str) and isinstance(v, str)}


def _filename(disposition: dict[str, str], content: dict[str, str]) -> str:
    """Decode a filename, including RFC 2231 (``filename*0*``) and RFC 2047 (``=?utf-8?``) forms."""
    for params, key in ((disposition, "filename"), (content, "name")):
        if not any(k == key or k.startswith(key + "*") for k in params):
            continue
        carrier = Message()
        rendered = "".join(
            f"; {k}={v}" if k.endswith("*") else '; {}="{}"'.format(k, v.replace("\\", "\\\\").replace('"', '\\"'))
            for k, v in params.items()
            if k.startswith(key)
        )
        carrier["Content-Disposition"] = "attachment" + rendered.replace("\r", "").replace("\n", "")
        raw = carrier.get_param(key, "", header="Content-Disposition")
        name = collapse_rfc2231_value(raw) if raw else ""
        if "=?" in name:
            try:
                name = str(make_header(decode_header(name)))
            except Exception:
                name = str(name)
        name = " ".join("".join(c for c in name if c.isprintable() or c.isspace()).split())
        if name:
            return name
    return ""


def _node(item: list[Any], section: str) -> Part:
    if item and isinstance(item[0], list):
        children = []
        index = 0
        while index < len(item) and isinstance(item[index], list):
            children.append(_node(item[index], f"{section}.{index + 1}" if section else str(index + 1)))
            index += 1
        subtype = item[index] if index < len(item) and isinstance(item[index], str) else "mixed"
        return Part(kind=f"multipart/{subtype.lower()}", children=children)

    def at(position: int) -> Any:
        return item[position] if position < len(item) else None

    main, sub = str(at(0) or "application").lower(), str(at(1) or "octet-stream").lower()
    params = _params(at(2))
    extension = 9 if main == "text" else 11 if (main, sub) == ("message", "rfc822") else 8
    raw_disposition = at(extension)
    disposition, disposition_params = "", {}
    if isinstance(raw_disposition, list) and raw_disposition and isinstance(raw_disposition[0], str):
        disposition = raw_disposition[0].lower()
        disposition_params = _params(raw_disposition[1] if len(raw_disposition) > 1 else None)
    size = at(6)
    return Part(
        kind=f"{main}/{sub}",
        section=section or "1",
        encoding=str(at(5) or "7bit").lower(),
        charset=params.get("charset", ""),
        size=int(size) if isinstance(size, str) and size.isdigit() else 0,
        disposition=disposition,
        name=_filename(disposition_params, params),
        cid=str(at(3) or ""),
    )


def parse_structure(value: Nested) -> Part:
    """Parse one BODYSTRUCTURE value."""
    parsed = _parse_list(value)
    if not parsed:
        raise ValueError("BODYSTRUCTURE is empty")
    return _node(parsed, "")


def body_sections(root: Part) -> list[str]:
    """Sections worth downloading to read a message: its text and calendar parts, never attachments."""
    return [
        part.section
        for part in root.walk()
        if (part.kind.startswith("text/") and not part.is_attachment) or part.kind == "text/calendar"
    ]


_REPLACED = re.compile(
    rb"^(?:content-(?:type|transfer-encoding|disposition|id)|mime-version):[^\n]*\n(?:[ \t][^\n]*\n)*",
    re.IGNORECASE | re.MULTILINE,
)


def rebuild(headers: bytes, root: Part, contents: dict[str, bytes]) -> bytes:
    """Rebuild a parseable message with the given parts filled in and the other parts left empty."""

    def entity(part: Part) -> bytes:
        carrier = Message()
        if part.children:
            boundary = f"=_{secrets.token_hex(16)}"
            carrier.add_header("Content-Type", part.kind, boundary=boundary)
            edge = b"--" + boundary.encode()
            body = b"".join(edge + b"\r\n" + entity(child) + b"\r\n" for child in part.children) + edge + b"--\r\n"
        else:
            filled = contents.get(part.section)
            kind = part.kind
            carrier.add_header("Content-Type", kind, **({"charset": part.charset} if part.charset else {}))
            if part.disposition or part.name:
                name = part.name if part.name.isascii() else ("utf-8", "", part.name)
                extra: dict[str, Any] = {"filename": name} if part.name else {}
                carrier.add_header("Content-Disposition", part.disposition or "inline", **extra)
            if part.cid:
                carrier.add_header("Content-ID", re.sub(r"\s", "", part.cid))
            carrier.add_header("Content-Transfer-Encoding", part.encoding if filled is not None else "7bit")
            body = filled or b""
        block = "".join(f"{key}: {value}\r\n" for key, value in carrier.items())
        return block.encode("utf-8", "replace") + b"\r\n" + body

    kept = _REPLACED.sub(b"", headers.rstrip(b"\r\n") + b"\r\n")
    return kept + b"MIME-Version: 1.0\r\n" + entity(root)
