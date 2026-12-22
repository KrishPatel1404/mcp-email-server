"""One indexed message, and the text helpers used to match and trim it."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime
from email.errors import HeaderParseError
from email.header import decode_header, make_header
from email.utils import getaddresses
from functools import lru_cache
from sys import intern
from typing import Any

from mcp_email_server.mail_engine.structure import Part

HEADER_FIELDS = (
    "FROM TO CC REPLY-TO SUBJECT DATE MESSAGE-ID IN-REPLY-TO REFERENCES "
    "LIST-ID LIST-UNSUBSCRIBE PRECEDENCE AUTO-SUBMITTED CONTENT-TYPE "
    "FEEDBACK-ID X-SES-OUTGOING X-SG-EID X-MAILGUN-SID X-PM-MESSAGE-ID X-MC-USER X-SFMC-STACK"
)
# Only bulk and transactional mail services add these.
_SERVICE_HEADERS = HEADER_FIELDS.partition("CONTENT-TYPE ")[2].split()
_FOLD = re.compile(rb"\r?\n(?=[ \t])")
_NEEDS_QUOTES = re.compile(r'[,;:<>@()"\\\[\]]')
MAX_HEADER = 100_000  # a few thousand recipients
_MESSAGE_ID = re.compile(r"<[^<>\s]+>")
_ROLE_ADDRESS = re.compile(
    r"(?:^|[._+-])(?:no-?_?reply|do-?_?not-?_?reply|notifications?|notify|mailer-daemon|postmaster|alerts?|news|"
    r"newsletters?|updates?|marketing|offers?|promo(?:tion)?s?|billing|invoices?|receipts?|orders?|payments?|"
    r"statements?|accounts?|customer-?service|customercare|service|support|info|admin|security|e?mail|bookings?|"
    r"reservations?|welcome|surveys?|feedback)\d*(?:[._+-][^@]*)?@",
    re.IGNORECASE,
)
_INVISIBLE = re.compile(
    "[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180e\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]"
)
_LONG_URL = re.compile(r"(https?://)([^/\s<>()\[\]\"']+)([^\s<>()\[\]\"']{60,})")
_QUOTE_START = re.compile(
    r"^(?:>|-{2,}\s*(?:original|forwarded) message|_{10,}$|on .{5,200} wrote:\s*$|from:\s.+$)", re.IGNORECASE
)

FILE_TYPES: dict[str, tuple[str, ...]] = {
    "pdf": ("pdf",),
    "image": ("jpg", "jpeg", "png", "gif", "webp", "heic", "bmp", "tif", "tiff", "svg"),
    "document": ("pdf", "doc", "docx", "odt", "rtf", "txt", "pages", "md"),
    "spreadsheet": ("xls", "xlsx", "csv", "ods", "numbers", "tsv"),
    "presentation": ("ppt", "pptx", "odp", "key"),
    "calendar": ("ics",),
    "archive": ("zip", "rar", "7z", "gz", "tar"),
    "audio": ("mp3", "wav", "m4a", "ogg", "aac"),
    "video": ("mp4", "mov", "avi", "mkv", "webm"),
}


def fold(value: str) -> str:
    """Case and accent insensitive form, so "Zoe" finds "Zoë"."""
    if value.isascii():
        return value.lower()
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def tidy(text: str, *, keep_links: bool = False) -> str:
    """Drop invisible padding, blank runs and long tracking URLs. They cost tokens and say nothing."""
    text = _INVISIBLE.sub("", text).replace("\xa0", " ").replace("\r\n", "\n")
    if not keep_links:
        text = _LONG_URL.sub(r"\1\2/...", text)
    # Line by line on purpose: a regex over whitespace runs can take minutes on a hostile email.
    lines = "\n".join(" ".join(line.split()) for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", lines).strip()


def new_text(text: str) -> str:
    """The part someone actually wrote, without the quoted conversation below it."""
    lines = text.split("\n")
    for index, line in enumerate(lines):
        joined = f"{line} {lines[index + 1]}" if index + 1 < len(lines) else line
        if _QUOTE_START.match(line.strip()) or (
            line.lower().startswith("on ") and _QUOTE_START.match(" ".join(joined.split()))
        ):
            kept = "\n".join(lines[:index]).strip()
            return kept or text
    return text


def read_headers(raw: bytes) -> dict[str, str]:
    """Header names and unfolded values, the first of each name.

    The standard library's header parser understands more, but one odd recipient list can keep it busy for 40 seconds,
    and everything else waits meanwhile.
    """
    found: dict[str, str] = {}
    for line in _FOLD.sub(b" ", raw).splitlines():
        name, colon, value = line.partition(b":")
        if not colon:
            continue
        value = value[:MAX_HEADER].strip()
        try:
            text = value.decode("utf-8")
        except UnicodeDecodeError:
            text = value.decode("latin-1")
        found.setdefault(name.strip().decode("ascii", "replace").lower(), " ".join(text.split()))
    return found


def decoded(value: str) -> str:
    """``=?utf-8?Q?caf=C3=A9?=`` -> ``café``. Left as it is when that fails."""
    if "=?" not in value:
        return value
    try:
        return " ".join(str(make_header(decode_header(value))).split())
    except (LookupError, ValueError, HeaderParseError):
        return value


def _person(name: str, address: str) -> str:
    if not name:
        return address
    if _NEEDS_QUOTES.search(name):
        name = '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return f"{name} <{address}>"


@dataclass(frozen=True)
class Attachment:
    name: str
    kind: str
    size: int
    section: str
    embedded: bool

    @property
    def extension(self) -> str:
        return self.name.rpartition(".")[2].lower() if "." in self.name else ""

    def is_type(self, wanted: str) -> bool:
        wanted = wanted.lower().lstrip(".")
        extensions = FILE_TYPES.get(wanted, (wanted,))
        subtype = self.kind.partition("/")[2]
        return self.extension in extensions or subtype in extensions or self.kind.partition("/")[0] == wanted


@dataclass(slots=True)
class Mail:
    folder: str
    uid: int
    received: float
    size: int
    sender: str = ""
    to: list[str] = field(default_factory=list)
    cc: list[str] = field(default_factory=list)
    reply_to: str = ""
    subject: str = ""
    message_id: str = ""
    parents: list[str] = field(default_factory=list)
    automated: bool = False
    content_type: str = ""
    structure: Part | None = None
    unreadable: bool = False  # its structure could not be read, so don't keep asking
    flags: frozenset[str] = frozenset()
    text: str | None = None  # memory only, never written to disk
    _haystack: dict[str, str] | None = None

    def __post_init__(self) -> None:
        """The same few senders and types repeat across a mailbox, so keep one copy of each."""
        self.folder, self.sender, self.content_type = (
            intern(self.folder),
            intern(self.sender),
            intern(self.content_type),
        )
        self.to, self.cc = [intern(value) for value in self.to], [intern(value) for value in self.cc]

    @classmethod
    def from_fetch(cls, folder: str, uid: int, received: float, size: int, raw_headers: bytes) -> Mail:
        found_headers = read_headers(raw_headers)

        def get(name: str) -> str:
            return decoded(found_headers.get(name.lower(), ""))

        def people(name: str) -> list[str]:
            # Split into people first: a decoded name can contain a comma.
            pairs = getaddresses([found_headers.get(name.lower(), "")])
            return [_person(decoded(label), address) for label, address in pairs if address]

        sender = next(iter(people("From")), "") or get("From")
        address = address_of(sender)
        automated = bool(
            get("List-Id")
            or get("List-Unsubscribe")
            or get("Precedence").lower() in ("bulk", "list", "junk")
            or get("Auto-Submitted").lower() not in ("", "no")
            or any(get(name) for name in _SERVICE_HEADERS)
            or _ROLE_ADDRESS.search(address)
        )
        ids = _MESSAGE_ID.findall(get("References")) + _MESSAGE_ID.findall(get("In-Reply-To"))
        found = _MESSAGE_ID.search(get("Message-ID"))
        return cls(
            folder=folder,
            uid=uid,
            received=received,
            size=size,
            sender=sender,
            to=people("To"),
            cc=people("Cc"),
            reply_to=", ".join(people("Reply-To")),
            subject=get("Subject"),
            message_id=found[0] if found else "",
            parents=list(dict.fromkeys(ids)),
            automated=automated,
            content_type=get("Content-Type").partition(";")[0].strip().lower(),
        )

    def dump(self) -> dict[str, Any]:
        data: dict[str, Any] = {name: value for name in _SAVED if (value := getattr(self, name))}
        data |= {"received": self.received, "size": self.size, "flags": sorted(self.flags)}
        if self.structure is not None:
            data["structure"] = self.structure.dump()
        return data

    @classmethod
    def load(cls, folder: str, uid: int, data: dict[str, Any]) -> Mail:
        structure = data.pop("structure", None)
        flags = shared_flags(data.pop("flags", ()))
        return cls(folder=folder, uid=uid, structure=Part.load(structure) if structure else None, flags=flags, **data)

    @property
    def unread(self) -> bool:
        return "\\seen" not in self.flags

    @property
    def flagged(self) -> bool:
        return "\\flagged" in self.flags

    @property
    def answered(self) -> bool:
        return "\\answered" in self.flags

    @property
    def when(self) -> datetime:
        return datetime.fromtimestamp(self.received, UTC)

    @property
    def attachments(self) -> list[Attachment]:
        if self.structure is None:
            return []
        leaves = [part for part in self.structure.walk() if part.is_attachment]
        return [
            Attachment(
                name=part.name or ("attached email.eml" if part.kind == "message/rfc822" else "unnamed"),
                kind=part.kind,
                size=part.decoded_size,
                section=part.section,
                embedded=part.is_embedded_image,
            )
            for part in leaves
        ]

    @property
    def files(self) -> list[Attachment]:
        """Attachments a person would call attachments: no logos or signature images."""
        return [item for item in self.attachments if not item.embedded]

    def haystack(self) -> dict[str, str]:
        if self._haystack is None:
            self._haystack = {
                "subject": fold(self.subject),
                "from": fold(self.sender),
                "to": fold(" ".join((*self.to, *self.cc))),
                "attachment": fold(" ".join(item.name for item in self.files)),
                "body": fold(self.text or ""),
            }
        return self._haystack

    def touch(self) -> None:
        self._haystack = None


_SAVED = tuple(
    item.name for item in fields(Mail) if item.name not in {"folder", "uid", "flags", "text", "structure", "_haystack"}
)
_flag_sets: dict[frozenset[str], frozenset[str]] = {}


def shared_flags(values: Iterable[str]) -> frozenset[str]:
    """One object per combination of flags, however many messages have it."""
    flags = frozenset(values)
    return _flag_sets.setdefault(flags, flags) if len(_flag_sets) < 1000 else flags


@lru_cache(maxsize=50_000)
def address_of(value: str) -> str:
    pairs = getaddresses([value])
    return pairs[0][1].lower() if pairs else ""


def query_groups(query: str) -> list[list[str]]:
    """``tower invoice OR receipt`` -> [[tower, invoice], [receipt]]. Quoted phrases stay whole."""
    groups: list[list[str]] = [[]]
    for phrase, word in re.findall(r'"([^"]+)"|(\S+)', query):
        if word in ("|", "OR", "or"):
            groups.append([])
            continue
        if word in ("AND", "and", "&"):
            continue
        term = fold(phrase or word.strip(",.;:!?()'\""))
        if not phrase and len(term) > 4 and term.endswith("s") and not term.endswith("ss"):
            term = term[:-1]  # "receipts" should find "receipt"
        if term:
            groups[-1].append(term)
    return [group for group in groups if group]
