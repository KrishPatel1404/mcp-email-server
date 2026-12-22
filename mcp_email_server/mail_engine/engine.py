"""The mail index for one account: keep it fresh cheaply, answer from memory, download as little as possible."""

from __future__ import annotations

import asyncio
import re
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import cached_property
from typing import Any

import aioimaplib
from loguru import logger

from mcp_email_server.config import sender_allowed
from mcp_email_server.emails.classic import (
    MAX_RAW_EMAIL_BYTES,
    EmailClient,
    ImapReconnectRequiredError,
    _parse_list_responses,
    _quote_mailbox,
    _uid_search,
    decode_mailbox_name,
)
from mcp_email_server.mail_engine.connection import MailConnection, MailUnavailableError, ok
from mcp_email_server.mail_engine.model import HEADER_FIELDS, Mail, address_of, tidy
from mcp_email_server.mail_engine.settings import MailEngineSettings
from mcp_email_server.mail_engine.store import MailStore
from mcp_email_server.mail_engine.structure import Nested, Part, body_sections, fetch_rows, parse_structure, rebuild

ROLES = {"\\drafts": "drafts", "\\sent": "sent", "\\trash": "trash", "\\junk": "spam", "\\archive": "archive"}
ROLE_WORDS = {
    "draft": "drafts", "junk": "spam", "bulk": "spam", "bin": "trash", "deleted": "trash", "all mail": "all",
    "everywhere": "all", "outbox": "sent",
}  # fmt: skip
HIDDEN_ROLES = {"trash", "spam"}
FULL_FETCH_BYTES = 150_000
ROW_CHUNK = 1000
HEADER_CHUNK = 200
STRUCTURE_CHUNK = 10
BODY_CHUNK = 25
MAX_BODY_TEXT = 30_000
SEARCHABLE_BODY_BYTES = 2_000_000
_FOLDER_STATE = "(MESSAGES UIDNEXT UIDVALIDITY UNSEEN HIGHESTMODSEQ)"
_STATUS = re.compile(rb'^("(?:[^"\\]|\\.)*"|[^\s"]+) \(([^)]*)\)\s*$')
_NO_FILES = ("text/", "multipart/alternative")


@dataclass
class Folder:
    name: str
    role: str = ""
    state: dict[str, int] = field(default_factory=dict)
    synced: dict[str, int] | None = None
    mails: dict[int, Mail] = field(default_factory=dict)
    skipped: int = 0  # older messages beyond the index limit

    @property
    def label(self) -> str:
        return self.role or self.name


def uid_set(uids: Iterable[int]) -> str:
    """``1,2,3,7`` -> ``1:3,7``"""
    spans: list[list[int]] = []
    for uid in sorted(uids):
        if spans and uid == spans[-1][1] + 1:
            spans[-1][1] = uid
        else:
            spans.append([uid, uid])
    return ",".join(str(a) if a == b else f"{a}:{b}" for a, b in spans)


def _number(value: bytes | Nested | None) -> int:
    return int(value) if isinstance(value, bytes) and value.isdigit() else 0


def _flags(value: bytes | Nested | None) -> frozenset[str]:
    raw = value.raw if isinstance(value, Nested) else b""
    return frozenset(raw.strip(b"()").decode("ascii", "replace").lower().split())


class MailEngine:
    def __init__(
        self,
        account: str,
        client: Callable[[], EmailClient],
        settings: MailEngineSettings,
        *,
        own_addresses: Iterable[str] = (),
        allowed_senders: Callable[[], Sequence[str]] = tuple,
    ) -> None:
        self.account = account
        self.settings = settings
        self.own_addresses = {value.lower() for value in own_addresses if value}
        self.folders: dict[str, Folder] = {}
        self._client = client
        self._allowed_senders = allowed_senders
        self._store = MailStore(settings.cache_path)
        self._front = MailConnection(client)
        self._back = MailConnection(client, timeout=60)
        self._sync_lock = asyncio.Lock()
        self._checked = 0.0
        self._wake = asyncio.Event()
        self._raw: OrderedDict[tuple[str, int, int], bytes] = OrderedDict()
        self._raw_bytes = 0
        self._list_status = True
        self.version = 0
        self._threads: tuple[int, dict[tuple[str, int], int]] | None = None
        self._my_latest: tuple[int, dict[int, float]] = (-1, {})
        self._contacts: tuple[int, set[str]] = (-1, set())
        self._searched: OrderedDict[tuple[str, str, str], set[int]] = OrderedDict()

    # Keeping the index fresh

    async def refresh(self, *, max_age: float = 2.0, force: bool = False) -> None:
        """One round trip asks Yahoo what changed in every folder. Only changed folders are read again."""
        async with self._sync_lock:
            if not force and self._checked and time.monotonic() - self._checked < max_age:
                return
            await self._front.run(self._read_folders)
            for folder in list(self.folders.values()):
                if force or folder.synced is None or folder.synced != folder.state:
                    await self._sync(folder)
            self._checked = time.monotonic()

    async def _read_folders(self, imap: Any) -> None:
        lines = await self._list_with_status(imap) if self._list_status else None
        if lines is None:
            self._list_status = False
            lines = ok(await imap.list('""', "*"), "listing folders")
        found: dict[str, Folder] = {}
        states: dict[str, dict[str, int]] = {}
        for line in lines:
            match = _STATUS.match(line) if isinstance(line, bytes) else None
            if match and not line.startswith(b"("):
                name = decode_mailbox_name(match[1].decode("utf-8", "replace").strip('"').replace('\\"', '"'))
                pairs = match[2].decode("ascii", "replace").upper().split()
                states[name.casefold()] = {
                    key: int(value) for key, value in zip(pairs[::2], pairs[1::2], strict=False) if value.isdigit()
                }
        for info in _parse_list_responses([line for line in lines if isinstance(line, bytes) and line[:1] == b"("]):
            flags = {flag.lower() for flag in info.flags}
            if flags & {"\\noselect", "\\nonexistent"}:
                continue
            role = "inbox" if info.name.casefold() == "inbox" else next((ROLES[f] for f in flags if f in ROLES), "")
            folder = self.folders.get(info.name) or Folder(info.name)
            folder.role = role
            found[info.name] = folder
        if not found:
            raise MailUnavailableError("mail server listed no folders")
        for name, folder in found.items():
            state = states.get(name.casefold())
            if state is None:
                response = await imap.status(_quote_mailbox(name), "(MESSAGES UIDNEXT UIDVALIDITY UNSEEN)")
                match = re.search(
                    r"\(([^)]*)\)", b" ".join(ok(response, "checking a folder")).decode("ascii", "replace")
                )
                pairs = match[1].upper().split() if match else []
                state = {k: int(v) for k, v in zip(pairs[::2], pairs[1::2], strict=False) if v.isdigit()}
            folder.state = state
        self.folders = found

    @staticmethod
    async def _list_with_status(imap: Any) -> list[Any] | None:
        """RFC 5819: folder list and folder state together. None when the server can't do it."""
        protocol = imap.protocol
        if not any("LIST-STATUS" in str(item).upper() for item in protocol.capabilities):
            return None
        command = aioimaplib.Command(
            "LIST",
            protocol.new_tag(),
            '""',
            '"*"',
            f"RETURN (SPECIAL-USE STATUS {_FOLDER_STATE})",
            loop=asyncio.get_running_loop(),
            timeout=imap.timeout,
        )
        # aioimaplib routes untagged lines by name, and this command gets LIST and STATUS lines back.
        statuses = aioimaplib.Command("STATUS", protocol.new_tag(), loop=asyncio.get_running_loop())
        protocol.pending_async_commands["STATUS"] = statuses
        try:
            response = await protocol.execute(command)
        finally:
            protocol.pending_async_commands.pop("STATUS", None)
            statuses.close(b"", "OK")
        return [*response.lines, *statuses.response.lines] if response.result == "OK" else None

    async def _sync(self, folder: Folder) -> None:  # noqa: C901 - one linear diff of a folder
        previous = folder.synced or {}
        validity = folder.state.get("UIDVALIDITY", 0)
        if previous.get("UIDVALIDITY") != validity:
            folder.mails = {}
            stored = await asyncio.to_thread(self._store.load, self.account, folder.name, validity)
            for uid, data in stored.items():
                try:
                    folder.mails[uid] = Mail.load(folder.name, uid, data)
                except (TypeError, ValueError):
                    continue  # written by a different version
        count = folder.state.get("MESSAGES", 0)
        flags: dict[int, frozenset[str]] = {}
        first = max(1, count - self.settings.max_messages + 1)
        folder.skipped = first - 1

        async def read_flags(imap: Any) -> None:
            # "*" in the last chunk also picks up mail that arrived since the folder check.
            for start in range(first, count + 1, ROW_CHUNK):
                end = "*" if start + ROW_CHUNK > count else str(start + ROW_CHUNK - 1)
                for row in fetch_rows(ok(await imap.fetch(f"{start}:{end}", "(UID FLAGS)"), "reading flags")):
                    if uid := _number(row.get(b"UID")):
                        flags[uid] = _flags(row.get(b"FLAGS"))

        if count:
            await self._front.run(read_flags, folder=folder.name)
        gone = [uid for uid in folder.mails if uid not in flags]
        for uid in gone:
            del folder.mails[uid]
        fresh = sorted((uid for uid in flags if uid not in folder.mails), reverse=True)
        if fresh:
            await self._front.run(lambda imap: self._read_headers(imap, folder, fresh), folder=folder.name)
        for uid, value in flags.items():
            if uid in folder.mails:
                folder.mails[uid].flags = value
        if gone or fresh or previous.get("UIDVALIDITY") != validity:
            await asyncio.to_thread(self._store.prune, self.account, folder.name, validity, gone)
            added = [(uid, folder.mails[uid].dump()) for uid in fresh if uid in folder.mails]
            await asyncio.to_thread(self._store.save, self.account, folder.name, validity, added)
            self._wake.set()
        folder.synced = dict(folder.state)
        self.version += 1

    async def _read_headers(self, imap: Any, folder: Folder, uids: list[int]) -> None:
        items = f"(UID INTERNALDATE RFC822.SIZE BODY.PEEK[HEADER.FIELDS ({HEADER_FIELDS})])"
        for start in range(0, len(uids), HEADER_CHUNK):
            chunk = uid_set(uids[start : start + HEADER_CHUNK])
            for row in fetch_rows(ok(await imap.uid("fetch", chunk, items), "reading headers")):
                uid = _number(row.get(b"UID"))
                headers = next(
                    (v for k, v in row.items() if k.startswith(b"BODY[HEADER") and isinstance(v, bytes)), None
                )
                date = row.get(b"INTERNALDATE")
                if not uid or headers is None or not isinstance(date, bytes):
                    continue
                try:
                    received = datetime.strptime(date.decode("ascii").strip(), "%d-%b-%Y %H:%M:%S %z").timestamp()
                except ValueError:
                    continue
                folder.mails[uid] = Mail.from_fetch(
                    folder.name, uid, received, _number(row.get(b"RFC822.SIZE")), headers
                )

    # Background work: attachment names and body text

    async def run_forever(self) -> None:
        """Keep the connection warm, spot new mail before anyone asks, and fill in the slow parts."""
        delay, rounds = float(self.settings.sync_seconds), 0
        while True:
            self._wake.clear()
            try:
                started = time.perf_counter()
                await self.refresh(max_age=0, force=rounds % 10 == 9)
                worked = await self._fill()
                await self._back.run(lambda imap: imap.noop())
                if worked or not rounds:
                    total = sum(len(folder.mails) for folder in self.folders.values())
                    logger.info(
                        "Mail engine: index ready, {} messages, {} filled in, {:.1f}s",
                        total, worked, time.perf_counter() - started,
                    )  # fmt: skip
                rounds += 1
                delay = float(self.settings.sync_seconds)
            except asyncio.CancelledError:
                raise
            except ImapReconnectRequiredError as exc:
                logger.warning("Mail engine: {}", exc)
                delay = 300.0
            except Exception as exc:
                logger.warning("Mail engine: background sync failed ({})", type(exc).__name__)
                delay = min(delay * 2, 900.0)
            try:
                async with asyncio.timeout(delay):
                    await self._wake.wait()
            except TimeoutError:
                pass

    async def _fill(self) -> int:
        """Attachment names first (they answer the most questions), then body text, newest first."""
        worked = 0
        order = sorted(self.folders.values(), key=lambda f: (f.role in HIDDEN_ROLES, f.role != "inbox"))
        for folder in order:
            missing = [
                mail
                for mail in self._newest(folder.mails.values())
                if mail.structure is None and self._may_have_files(mail)
            ]
            for start in range(0, len(missing), STRUCTURE_CHUNK):
                await self._read_structures(self._back, folder, missing[start : start + STRUCTURE_CHUNK])
            worked += len(missing)
        budget = self.settings.warm_bodies
        for folder in order:
            if folder.role in HIDDEN_ROLES:
                continue
            wanted = self._newest(folder.mails.values())[:budget]
            budget -= len(wanted)
            missing = [mail for mail in wanted if mail.text is None]
            for start in range(0, len(missing), BODY_CHUNK):
                chunk = missing[start : start + BODY_CHUNK]
                raws = await self.raw_messages(chunk, connection=self._back)
                for mail in chunk:
                    if mail.uid in raws:
                        await asyncio.to_thread(self._parse_quietly, mail, raws[mail.uid])
                for mail in chunk:
                    if mail.text is None:
                        mail.text = ""  # unreadable now, still found by its headers
            worked += len(missing)
        return worked

    @staticmethod
    def _may_have_files(mail: Mail) -> bool:
        return not mail.content_type.startswith(_NO_FILES) and bool(mail.content_type)

    @staticmethod
    def _newest(mails: Iterable[Mail]) -> list[Mail]:
        return sorted(mails, key=lambda mail: (mail.received, mail.uid), reverse=True)

    async def _read_structures(self, connection: MailConnection, folder: Folder, mails: list[Mail]) -> None:
        wanted = {mail.uid: mail for mail in mails if mail.structure is None}
        if not wanted:
            return

        async def work(imap: Any) -> list[Any]:
            return ok(await imap.uid("fetch", uid_set(wanted), "(UID BODYSTRUCTURE)"), "reading attachments")

        for row in fetch_rows(await connection.run(work, folder=folder.name)):
            mail, value = wanted.get(_number(row.get(b"UID"))), row.get(b"BODYSTRUCTURE")
            if mail is None or not isinstance(value, Nested):
                continue
            try:
                mail.structure = parse_structure(value)
                mail.touch()
            except (ValueError, RecursionError):
                logger.warning("Mail engine: skipped an unreadable BODYSTRUCTURE")
        rows = [(mail.uid, mail.dump()) for mail in wanted.values() if mail.structure is not None]
        validity = folder.state.get("UIDVALIDITY", 0)
        await asyncio.to_thread(self._store.save, self.account, folder.name, validity, rows)

    async def ensure_structures(self, mails: Sequence[Mail], *, seconds: float = 20.0) -> bool:
        """Make sure attachment names are known for these messages. False when time ran out first."""
        deadline = time.monotonic() + seconds
        missing = [mail for mail in mails if mail.structure is None and self._may_have_files(mail)]
        by_folder: dict[str, list[Mail]] = {}
        for mail in self._newest(missing):
            by_folder.setdefault(mail.folder, []).append(mail)
        for name, group in by_folder.items():
            for start in range(0, len(group), STRUCTURE_CHUNK):
                if time.monotonic() > deadline:
                    return False
                await self._read_structures(self._front, self.folders[name], group[start : start + STRUCTURE_CHUNK])
        return True

    # Reading messages

    async def raw_messages(  # noqa: C901 - cached, small and large messages
        self, mails: Sequence[Mail], *, connection: MailConnection | None = None
    ) -> dict[int, bytes]:
        """Raw messages of one folder by UID. Large ones come back without their attachments' content."""
        connection = connection or self._front
        found: dict[int, bytes] = {}
        small: list[Mail] = []
        large: list[Mail] = []
        for mail in mails:
            cached = self._raw.get(self._key(mail))
            if cached is not None:
                self._raw.move_to_end(self._key(mail))
                found[mail.uid] = cached
            else:
                (small if mail.size <= FULL_FETCH_BYTES else large).append(mail)
        if not small and not large:
            return found
        folder = self.folders[mails[0].folder]
        if large:
            await self._read_structures(connection, folder, large)

        async def work(imap: Any) -> dict[int, bytes]:
            result: dict[int, bytes] = {}
            if small:
                response = await imap.uid("fetch", uid_set(mail.uid for mail in small), "(UID BODY.PEEK[])")
                for row in fetch_rows(ok(response, "reading messages")):
                    if isinstance(body := row.get(b"BODY[]"), bytes) and body:
                        result[_number(row.get(b"UID"))] = body
            alike: dict[tuple[str, ...], dict[int, Part]] = {}
            for mail in large:
                if mail.structure is not None:
                    alike.setdefault(tuple(body_sections(mail.structure)), {})[mail.uid] = mail.structure
            for sections, structures in alike.items():
                peeks = " ".join(f"BODY.PEEK[{section}]" for section in ("HEADER", *sections))
                response = await imap.uid("fetch", uid_set(structures), f"(UID {peeks})")
                for row in fetch_rows(ok(response, "reading messages")):
                    structure, headers = structures.get(_number(row.get(b"UID"))), row.get(b"BODY[HEADER]")
                    if structure is not None and isinstance(headers, bytes) and headers:
                        parts = {s: v for s in sections if isinstance(v := row.get(f"BODY[{s}]".encode()), bytes)}
                        result[_number(row.get(b"UID"))] = rebuild(headers, structure, parts)
            return result

        fetched = await connection.run(work, folder=folder.name)
        by_uid = {mail.uid: mail for mail in mails}
        for uid, raw in fetched.items():
            if uid in by_uid and len(raw) <= MAX_RAW_EMAIL_BYTES:
                found[uid] = raw
                self._remember(self._key(by_uid[uid]), raw)
        return found

    def _key(self, mail: Mail) -> tuple[str, int, int]:
        folder = self.folders.get(mail.folder)
        return mail.folder, folder.state.get("UIDVALIDITY", 0) if folder else 0, mail.uid

    def _remember(self, key: tuple[str, int, int], raw: bytes) -> None:
        self._raw_bytes += len(raw) - len(self._raw.pop(key, b""))
        self._raw[key] = raw
        while self._raw_bytes > self.settings.body_cache_mb * 1024 * 1024 and self._raw:
            self._raw_bytes -= len(self._raw.popitem(last=False)[1])

    def _parse_quietly(self, mail: Mail, raw: bytes) -> None:
        try:
            self.parse(mail, raw)
        except Exception as exc:
            logger.warning("Mail engine: skipped the text of an unreadable message ({})", type(exc).__name__)

    def parse(self, mail: Mail, raw: bytes, *, keep_links: bool = False) -> dict[str, Any]:
        """Parse with the same code as the classic tools, and keep the text for searching."""
        data = self._parser._parse_email_data(
            raw,
            str(mail.uid),
            max_body_length=SEARCHABLE_BODY_BYTES,
            include_calendar=True,
            include_headers=("Authentication-Results",),
        )
        data["body"] = tidy(data["body"], keep_links=keep_links)
        if not mail.text:
            mail.text = (tidy(data["body"]) if keep_links else data["body"])[:MAX_BODY_TEXT]
            mail.touch()
        return data

    async def server_text_search(self, folder: Folder, groups: list[list[str]]) -> set[int]:
        """Let the mail server search message text. Yahoo also looks inside PDFs, which we never open ourselves.

        Answers are kept until the folder changes.
        """
        key = (folder.name, repr(sorted(folder.state.items())), repr(groups))
        if key in self._searched:
            return self._searched[key]
        searches: list[list[Any]] = [
            [token for term in group for token in ("TEXT", EmailClient._sanitize_imap_value(term))] for group in groups
        ]
        if len(searches) > 1 and all(isinstance(token, str) for tokens in searches for token in tokens):
            grouped = [f"({' '.join(tokens)})" for tokens in searches]
            searches = [["OR"] * (len(grouped) - 1) + grouped]

        async def work(imap: Any) -> set[int]:
            hits: set[int] = set()
            for tokens in searches:
                for line in ok(await _uid_search(imap, tokens), "searching"):
                    if isinstance(line, bytes) and re.fullmatch(rb"[\d\s]+", line):
                        hits.update(map(int, line.split()))
            return hits

        # The front connection stays in the inbox. Other folders use the second one, so both can search at once.
        connection = self._front if folder.role == "inbox" else self._back
        found = await connection.run(work, folder=folder.name)
        self._searched[key] = found
        while len(self._searched) > 200:
            self._searched.popitem(last=False)
        return found

    # Looking things up

    def visible(self, folders: Iterable[Folder]) -> list[Mail]:
        """Messages the sender allowlist lets through."""
        allowed = list(self._allowed_senders())
        mails = [mail for folder in folders for mail in folder.mails.values()]
        return [mail for mail in mails if sender_allowed(mail.sender, allowed)] if allowed else mails

    @property
    def write_connection(self) -> MailConnection:
        """For saving drafts. The front connection stays free for reads."""
        return self._back

    def wake(self) -> None:
        """Run the background check now."""
        self._wake.set()

    def expect_changes(self) -> None:
        """Look for changes on the next call, whatever the age of the last check."""
        self._checked = 0.0

    def resolve_folders(self, wanted: str | None, *, searching: bool) -> list[Folder]:
        """``None`` means the inbox when browsing, and everywhere except spam and trash when searching."""
        name = ROLE_WORDS.get((wanted or "").strip().casefold(), (wanted or "").strip().casefold())
        if name == "all" or (not name and searching):
            return [folder for folder in self.folders.values() if folder.role not in HIDDEN_ROLES]
        name = name or "inbox"
        exact = [f for f in self.folders.values() if f.role == name or f.name.casefold() == name]
        if not exact:
            choices = ", ".join(sorted(folder.label for folder in self.folders.values()))
            raise ValueError(f"No folder called '{wanted}'. Folders: {choices}, all")
        return exact[:1]

    def mail_id(self, mail: Mail) -> str:
        """Plain UID for the inbox, ``folder:UID`` elsewhere, so an ID always finds its own message."""
        folder = self.folders.get(mail.folder)
        label = folder.label if folder else mail.folder
        return str(mail.uid) if label == "inbox" else f"{label}:{mail.uid}"

    def find(self, mail_id: str, mailbox: str | None = None) -> Mail | None:
        label, _, number = mail_id.strip().rpartition(":")
        if not number.isdigit():
            return None
        try:
            folder = self.resolve_folders(label or mailbox, searching=False)[0]
        except ValueError:
            return None
        mail = folder.mails.get(int(number))
        return mail if mail is not None and self._permitted(mail) else None

    def _permitted(self, mail: Mail) -> bool:
        allowed = list(self._allowed_senders())
        return not allowed or sender_allowed(mail.sender, allowed)

    def is_mine(self, mail: Mail) -> bool:
        return address_of(mail.sender) in self.own_addresses

    @cached_property
    def _parser(self) -> EmailClient:
        return self._client()

    def threads(self) -> dict[tuple[str, int], int]:
        """Group messages into conversations by their Message-ID and References headers."""
        if self._threads is not None and self._threads[0] == self.version:
            return self._threads[1]
        owner: dict[str, int] = {}
        root: list[int] = []

        def top(index: int) -> int:
            while root[index] != index:
                root[index] = root[root[index]]
                index = root[index]
            return index

        placed: dict[tuple[str, int], int] = {}
        for folder in self.folders.values():
            for mail in folder.mails.values():
                index = len(root)
                root.append(index)
                placed[mail.folder, mail.uid] = index
                for message_id in (mail.message_id, *mail.parents):
                    if message_id:
                        other = owner.setdefault(message_id, index)
                        root[top(other)] = top(index)
        result = {key: top(index) for key, index in placed.items()}
        self._threads = (self.version, result)
        return result

    def thread_of(self, mail: Mail) -> list[Mail]:
        groups = self.threads()
        group = groups.get((mail.folder, mail.uid))
        folders = [folder for folder in self.folders.values() if folder.role != "trash" or folder.name == mail.folder]
        related = [m for m in self.visible(folders) if groups.get((m.folder, m.uid)) == group]
        unique: dict[str, Mail] = {}
        for item in sorted(related, key=lambda m: m.received):
            unique.setdefault(item.message_id or f"{item.folder}:{item.uid}", item)
        return list(unique.values())

    def is_automated(self, mail: Mail) -> bool:
        """Newsletters, receipts and alerts. Anyone the user has written to counts as a person."""
        if not mail.automated:
            return False
        if self._contacts[0] != self.version:
            mine = [m for f in self.folders.values() if f.role != "drafts" for m in f.mails.values() if self.is_mine(m)]
            self._contacts = (self.version, {address_of(value) for m in mine for value in (*m.to, *m.cc)})
        return address_of(mail.sender) not in self._contacts[1]

    def needs_reply(self, mail: Mail) -> bool:
        """A person wrote, it was sent to me, and I haven't answered."""
        if mail.answered or self.is_mine(mail) or self.is_automated(mail):
            return False
        if self.own_addresses and not any(address_of(value) in self.own_addresses for value in mail.to):
            return False
        groups = self.threads()
        if self._my_latest[0] != self.version:
            latest: dict[int, float] = {}
            for folder in self.folders.values():
                for item in folder.mails.values():
                    if folder.role != "drafts" and self.is_mine(item):
                        group = groups[item.folder, item.uid]
                        latest[group] = max(latest.get(group, 0.0), item.received)
            self._my_latest = (self.version, latest)
        return self._my_latest[1].get(groups.get((mail.folder, mail.uid), -1), 0.0) < mail.received

    async def aclose(self) -> None:
        await self._front.aclose()
        await self._back.aclose()
