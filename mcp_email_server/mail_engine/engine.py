"""The mail index for one account: keep it fresh cheaply, answer from memory, download as little as possible."""

from __future__ import annotations

import asyncio
import re
import sqlite3
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import cached_property
from typing import Any, TypeVar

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
from mcp_email_server.mail_engine.model import HEADER_FIELDS, Mail, address_of, shared_flags, tidy
from mcp_email_server.mail_engine.progress import Progress
from mcp_email_server.mail_engine.settings import MailEngineSettings
from mcp_email_server.mail_engine.store import MailStore
from mcp_email_server.mail_engine.structure import Nested, Part, body_sections, fetch_rows, parse_structure, rebuild

ROLES = {"\\drafts": "drafts", "\\sent": "sent", "\\trash": "trash", "\\junk": "spam", "\\archive": "archive"}
ROLE_WORDS = {
    "draft": "drafts", "junk": "spam", "bulk": "spam", "bin": "trash", "deleted": "trash", "all mail": "all",
    "everywhere": "all", "outbox": "sent",
}  # fmt: skip
HIDDEN_ROLES = {"trash", "spam"}
_MAIN_ROLES = {"inbox", "sent", "drafts"}
FULL_FETCH_BYTES = 150_000
# aioimaplib parses a reply recursively, a few calls per row, and breaks for good at about 1,000.
ROW_CHUNK = 500
HEADER_CHUNK = 200
STRUCTURE_CHUNK = 10
# A quick check covers this many of the newest messages. Everything older is rechecked in the background.
RECENT = 300
RECHECK_SECONDS = 600
FULL_CHECK_SECONDS = 6 * 3600
# Background work stops this often to look for new mail, and picks batch sizes that come back about this quickly.
SLICE_SECONDS = 30
QUICK_REPLY = 6.0
CHECK_SECONDS = 6.0
SLOW_CHECK_SECONDS = 9.0  # folder by folder, about 0.4 s each
LIST_STATUS_RETRY_SECONDS = 60.0
T = TypeVar("T")
SEARCH_LIMIT = 1000
BODY_CHUNK = 25
MAX_BODY_TEXT = 30_000
SEARCHABLE_BODY_BYTES = 2_000_000
_FOLDER_STATE = "(MESSAGES UIDNEXT UIDVALIDITY UNSEEN HIGHESTMODSEQ)"
_STATUS = re.compile(rb'^("(?:[^"\\]|\\.)*"|[^\s"]+) \(([^)]*)\)\s*$')
_ROW = re.compile(rb"\d+ FETCH\b", re.IGNORECASE)
_NO_FILES = ("text/", "multipart/alternative")


@dataclass
class Folder:
    name: str
    role: str = ""
    state: dict[str, int] = field(default_factory=dict)
    synced: dict[str, int] | None = None
    mails: dict[int, Mail] = field(default_factory=dict)
    complete: bool = False  # every message has been seen at least once since the start
    recheck: bool = False  # something older than the recent messages changed
    checked: float = 0.0  # when every message was last looked at
    unreadable: set[int] = field(default_factory=set)

    @property
    def label(self) -> str:
        return self.role or self.name

    @property
    def total(self) -> int:
        """How many messages the server has, loaded or not."""
        return self.state.get("MESSAGES", 0)

    @property
    def drifted(self) -> bool:
        """The server's counts don't add up to what we know, so something old was deleted, moved or read."""
        unseen = sum(mail.unread for mail in self.mails.values())
        return self.total != len(self.mails) + len(self.unreadable) or abs(
            self.state.get("UNSEEN", unseen) - unseen
        ) > len(self.unreadable)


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
    return shared_flags(raw.strip(b"()").decode("ascii", "replace").lower().split())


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
        self._side = MailConnection(client)
        self._sync_lock = asyncio.Lock()
        self._checked = 0.0
        self._wake = asyncio.Event()
        self._raw: OrderedDict[tuple[str, int, int], bytes] = OrderedDict()
        self._raw_bytes = 0
        self._list_status_after = 0.0  # when to try the quick folder check again after it was refused
        self.version = 0
        self._threads: tuple[int, dict[tuple[str, int], int]] | None = None
        self._my_latest: tuple[int, dict[int, float]] = (-1, {})
        self._contacts: tuple[int, set[str]] = (-1, set())
        self._searched: OrderedDict[tuple[str, str, str], set[int]] = OrderedDict()
        self.progress = Progress(account)
        self._batch: dict[int, int] = {}
        self._tries: dict[tuple[str, int], int] = {}
        self._more = False
        self._text_left = False
        self._side_refused = 0.0
        self._late: set[asyncio.Task[Any]] = set()  # work a search stopped waiting for

    # Keeping the index fresh

    async def refresh(self, *, max_age: float = 2.0, force: bool = False) -> None:
        """One round trip asks Yahoo what changed in every folder. Only changed folders are looked at again.

        This is what a tool call waits for, so it only reads recent messages. Older ones load in the background.
        """
        async with self._sync_lock:
            if not force and self._checked and time.monotonic() - self._checked < max_age:
                return
            await self._front.run(self._folder_check)
            for folder in list(self.folders.values()):
                if force or folder.synced is None or folder.synced != folder.state:
                    await self._check(folder)
            self._checked = time.monotonic()

    async def refresh_soon(self) -> bool:
        """``refresh`` for a request that has something to show already. False when the mail server is too slow.

        The check carries on by itself, so the next request gets the result.
        """
        if not self._checked:
            await self.refresh(max_age=5.0)
            return True
        patience = 4.0 if self.progress.finished else 1.5
        try:
            await self.within(self.refresh(max_age=5.0), time.monotonic() + patience)
        except TimeoutError:
            return False
        return True

    async def _folder_check(self, imap: Any) -> None:
        # Normally about half a second. A connection that has gone quiet is replaced instead of waited for.
        # After failures it gets longer each time, in case the mail server is slow and a new connection won't help.
        lines, longer = None, 1 + min(self.progress.failures, 6)
        if time.monotonic() >= self._list_status_after:
            async with asyncio.timeout(CHECK_SECONDS * longer):
                lines = await self._list_with_status(imap)
            if lines is None:
                # One refusal can be a hiccup, and asking folder by folder is much slower, so don't give up for good.
                self._list_status_after = time.monotonic() + LIST_STATUS_RETRY_SECONDS
                logger.info("Mail engine: the quick folder check was refused, asking folder by folder for now")
        async with asyncio.timeout(SLOW_CHECK_SECONDS * longer):
            await self._read_folders(imap, lines)

    async def _read_folders(self, imap: Any, lines: list[Any] | None) -> None:
        if lines is None:  # one round trip per folder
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

    def _load_saved(self, folder: str, validity: int) -> dict[int, Mail]:
        found: dict[int, Mail] = {}
        try:
            for uid, data in self._store.load(self.account, folder, validity):
                try:
                    found[uid] = Mail.load(folder, uid, data)
                except (TypeError, ValueError):
                    continue  # written by a different version
        except (sqlite3.Error, OSError, ValueError) as exc:
            logger.warning("Mail engine: could not read the saved index ({})", type(exc).__name__)
        return found

    async def _save(self, folder: Folder, mails: Iterable[Mail], gone: Iterable[int] = ()) -> None:
        """Keep going without the disk copy when it can't be written. It only makes the next start slower."""
        rows = [(mail.uid, mail.dump()) for mail in mails]
        validity, gone = folder.state.get("UIDVALIDITY", 0), list(gone)
        try:
            if gone:
                await asyncio.to_thread(self._store.prune, self.account, folder.name, validity, gone)
            if rows:
                await asyncio.to_thread(self._store.save, self.account, folder.name, validity, rows)
        except (sqlite3.Error, OSError) as exc:
            logger.warning("Mail engine: could not save the index ({})", type(exc).__name__)

    async def _read_flags(
        self, connection: MailConnection, folder: Folder, uids: str
    ) -> tuple[dict[int, frozenset[str]], bool]:
        """Read and unread state of the newest messages in a UID range. False when some rows were unreadable."""
        items = "(UID FLAGS)" + (f" (PARTIAL -1:-{ROW_CHUNK})" if connection.full else "")

        async def work(imap: Any) -> list[Any]:
            return ok(await imap.uid("fetch", uids, items), "reading flags")

        lines = await connection.run(work, folder=folder.name)
        found = {uid: _flags(row.get(b"FLAGS")) for row in fetch_rows(lines) if (uid := _number(row.get(b"UID")))}
        sent = sum(1 for line in lines if isinstance(line, bytes) and _ROW.match(line))
        return found, sent == len(found)

    def _apply(self, folder: Folder, flags: dict[int, frozenset[str]]) -> list[Mail]:
        changed = [mail for uid, value in flags.items() if (mail := folder.mails.get(uid)) and mail.flags != value]
        for mail in changed:
            mail.flags = flags[mail.uid]
        return changed

    async def _check(self, folder: Folder) -> None:
        """Bring the newest messages of a folder up to date, in one or two round trips."""
        validity = folder.state.get("UIDVALIDITY", 0)
        if folder.synced is None or folder.synced.get("UIDVALIDITY") != validity:
            folder.mails = await asyncio.to_thread(self._load_saved, folder.name, validity)
            folder.unreadable.clear()
            folder.complete = False
            await self._save(folder, (), gone=[0])  # drops rows from an older numbering
        known = sorted(folder.mails, reverse=True)
        lowest = known[RECENT - 1] if folder.total and len(known) >= RECENT else 1
        if self._front.full or folder.total <= ROW_CHUNK:
            flags, whole = await self._read_flags(self._front, folder, f"{lowest}:*") if folder.total else ({}, True)
        else:  # without paging, a new folder is listed first so the reply stays small
            uids = [uid for uid in await self._list_uids(self._front, folder) if uid >= lowest][:ROW_CHUNK]
            flags, whole = await self._read_flags(self._front, folder, f"{min(uids)}:*") if uids else ({}, False)
        covered = lowest if len(flags) < ROW_CHUNK else min(flags)
        gone = [uid for uid in known if uid >= covered and uid not in flags] if whole else []
        if gone and not flags and folder.total:
            gone = []  # an empty reply for a folder with mail in it is not a mass deletion
        for uid in gone:
            del folder.mails[uid]
        fresh = sorted((uid for uid in flags if uid not in folder.mails and uid not in folder.unreadable), reverse=True)
        if fresh:
            await self._read_headers(self._front, folder, fresh[:HEADER_CHUNK])
        changed = {mail.uid: mail for mail in self._apply(folder, flags)}
        changed |= {uid: folder.mails[uid] for uid in fresh if uid in folder.mails}
        await self._save(folder, changed.values(), gone)
        if len(flags) >= folder.total and len(fresh) <= HEADER_CHUNK and whole:
            folder.complete, folder.recheck, folder.checked = True, False, time.monotonic()
        elif folder.drifted:
            folder.recheck = True
        folder.synced = dict(folder.state)
        self.version += 1
        self._wake.set()

    async def _list_uids(self, connection: MailConnection, folder: Folder) -> list[int]:
        """Every UID, newest first. For servers without paging, where one search lists them all."""

        async def work(imap: Any) -> list[Any]:
            return ok(await _uid_search(imap, ["ALL"]), "listing messages")

        lines = await connection.run(work, folder=folder.name)
        found = {
            int(n)
            for line in lines
            if isinstance(line, bytes) and re.fullmatch(rb"[\d\s]+", line)
            for n in line.split()
        }
        return sorted(found, reverse=True)

    def _wants_loading(self, folder: Folder) -> bool:
        age = time.monotonic() - folder.checked
        return bool(folder.total) and (
            not folder.complete or (folder.recheck and age > RECHECK_SECONDS) or age > FULL_CHECK_SECONDS
        )

    async def _load(self, folder: Folder) -> None:
        """Look at every message of a folder, a page at a time. Each page is kept, so an interruption costs little."""
        await self._back.run(lambda imap: imap.noop())  # connected, so ``full`` is known
        validity, first = folder.state.get("UIDVALIDITY", 0), not folder.complete
        expected, seen, whole, below = folder.total, set[int](), True, 0
        limit = self.settings.max_messages or expected + ROW_CHUNK * 20
        listed = None if self._back.full else await self._list_uids(self._back, folder)
        while len(seen) < limit:
            if listed is None:
                flags, readable = await self._read_flags(self._back, folder, f"1:{below - 1}" if below else "1:*")
                if not self._back.full:
                    raise MailUnavailableError("mail server stopped showing the whole folder")
            else:
                page = listed[len(seen) : len(seen) + ROW_CHUNK]
                wanted = f"{page[-1]}:{page[0]}" if page else ""
                flags, readable = await self._read_flags(self._back, folder, wanted) if page else ({}, True)
            flags = {uid: value for uid, value in flags.items() if uid not in seen}
            whole = whole and readable
            if not flags:
                break
            if self.folders.get(folder.name) is not folder or folder.state.get("UIDVALIDITY", 0) != validity:
                return  # renumbered or removed meanwhile, so the next round starts again
            await self._save(folder, self._apply(folder, flags))
            fresh = sorted((u for u in flags if u not in folder.mails and u not in folder.unreadable), reverse=True)
            await self._in_batches(
                folder, fresh, HEADER_CHUNK, lambda uids: self._load_headers(folder, uids), folder.unreadable.add
            )
            seen |= flags.keys()
            below = min(flags)
            if first:
                self.progress.advance(len(flags))
            if below <= 1:
                break
        self._finish_load(folder, seen, min(expected, folder.total), whole=whole)
        await self._save(folder, (), self._drop_gone(folder, seen) if folder.complete and whole else ())

    def _finish_load(self, folder: Folder, seen: set[int], expected: int, *, whole: bool) -> None:
        capped = self.settings.max_messages and len(seen) >= self.settings.max_messages
        folder.checked = time.monotonic()
        folder.recheck = False
        # Never treat a short or damaged listing as deleted mail.
        if not capped and len(seen) < expected - max(5, expected // 100):
            folder.complete = False
            raise MailUnavailableError(f"mail server listed {len(seen)} of {expected} messages")
        folder.complete = True
        if not whole:
            folder.recheck = True

    def _drop_gone(self, folder: Folder, seen: set[int]) -> list[int]:
        newest = max(seen, default=0)  # anything above arrived during the pass
        gone = [uid for uid in folder.mails if uid <= newest and uid not in seen]
        for uid in gone:
            del folder.mails[uid]
        folder.unreadable &= seen
        if gone:
            self.version += 1
        return gone

    async def _load_headers(self, folder: Folder, uids: Sequence[int]) -> None:
        missing = [uid for uid in uids if uid not in folder.mails]
        if not missing:
            return
        flags, _ = await self._read_headers(self._back, folder, missing)
        self._apply(folder, flags)
        self.version += 1
        await self._save(folder, [folder.mails[uid] for uid in missing if uid in folder.mails])
        folder.unreadable.update(uid for uid in missing if uid not in folder.mails)

    async def _in_batches(
        self,
        folder: Folder,
        items: Sequence[Any],
        most: int,
        work: Callable[[Sequence[Any]], Awaitable[None]],
        give_up: Callable[[Any], None],
        *,
        until: float | None = None,
    ) -> int:
        """Work through items in batches that suit the server's speed. One bad message can't stop the rest.

        When a batch fails but the server still answers, it is split up. A message that fails alone is skipped, unless
        several in a row do, which means the server is refusing everything. Returns how many items were handled.
        """
        position, size, failed, worked = 0, self._batch.get(most, max(1, most // 5)), list[Any](), False

        async def skip(item: Any) -> None:
            give_up(item)
            if isinstance(item, Mail):
                await self._save(folder, [item])
            self.progress.skipped += 1
            logger.warning("Mail load: account={} skipped an email that could not be read", self.account)

        while position < len(items) and (until is None or time.monotonic() < until):
            batch = items[position : position + size]
            started = time.monotonic()
            try:
                await work(batch)
            except MailUnavailableError:
                await self._back.run(lambda imap: imap.noop())  # raises when the server is really gone
                if len(batch) > 1:
                    size = max(1, len(batch) // 4)
                    continue
                failed.append(batch[0])
                if len(failed) >= 5:
                    raise
                position += 1
                continue
            worked = True
            for item in failed:
                await skip(item)
            failed.clear()
            position += len(batch)
            spent = time.monotonic() - started
            size = (
                max(1, size // 2) if spent > QUICK_REPLY else min(most, size * 2) if spent < QUICK_REPLY / 2 else size
            )
            self._batch[most] = size
        for item in failed:
            key = (folder.name, item.uid if isinstance(item, Mail) else item)
            self._tries[key] = self._tries.get(key, 0) + 1
            if worked or self._tries[key] >= 3:
                await skip(item)
        return position

    async def _read_headers(
        self, connection: MailConnection, folder: Folder, uids: Sequence[int]
    ) -> tuple[dict[int, frozenset[str]], int]:
        """Add messages to the index. Returns their flags and how many could be read."""
        items = f"(UID FLAGS INTERNALDATE RFC822.SIZE BODY.PEEK[HEADER.FIELDS ({HEADER_FIELDS})])"

        async def work(imap: Any) -> list[Any]:
            return ok(await imap.uid("fetch", uid_set(uids), items), "reading headers")

        flags: dict[int, frozenset[str]] = {}
        for row in fetch_rows(await connection.run(work, folder=folder.name)):
            uid, date = _number(row.get(b"UID")), row.get(b"INTERNALDATE")
            headers = next((v for k, v in row.items() if k.startswith(b"BODY[HEADER") and isinstance(v, bytes)), None)
            if not uid or headers is None or not isinstance(date, bytes):
                continue
            try:
                received = datetime.strptime(date.decode("ascii").strip(), "%d-%b-%Y %H:%M:%S %z").timestamp()
            except ValueError:
                continue
            flags[uid] = _flags(row.get(b"FLAGS"))
            folder.mails[uid] = Mail.from_fetch(folder.name, uid, received, _number(row.get(b"RFC822.SIZE")), headers)
            folder.mails[uid].flags = flags[uid]
        return flags, len(flags)

    # Background work: attachment names and body text

    async def run_forever(self) -> None:
        """Keep the connection warm, spot new mail before anyone asks, and load everything else bit by bit."""
        delay = 0.0
        while True:
            self._wake.clear()
            try:
                await self.refresh(max_age=0)
                await self._load_folders()
                await self._fill(seconds=SLICE_SECONDS)
                if not self._more:
                    self._report_ready()
                    await self._back.run(lambda imap: imap.noop())
                delay = 0.0 if self._more else float(self.settings.sync_seconds)
            except asyncio.CancelledError:
                raise
            except ImapReconnectRequiredError as exc:
                delay = 300.0
                self.progress.fail("Yahoo needs to be reconnected at /yahoo/connect (needs MCP_YAHOO_PAGES=1)", delay)
                logger.warning("Mail engine: {}", exc)
            except Exception as exc:
                # Failures in a row count from zero again as soon as anything succeeds.
                delay = min(15.0 * 2 ** min(self.progress.failures, 6), 900.0)
                self.progress.fail(str(exc) if isinstance(exc, MailUnavailableError) else type(exc).__name__, delay)
            try:
                async with asyncio.timeout(delay):
                    await self._wake.wait()
                    if self.progress.retry_in:  # a tool call must not cut the wait after a failure short
                        await asyncio.sleep(min(self.progress.retry_in, 15.0))
            except TimeoutError:
                pass

    def _report_ready(self) -> None:
        known, self.progress.finished = self.progress.finished, True
        self.progress.finish()
        if not known:
            total = sum(len(folder.mails) for folder in self.folders.values())
            logger.info(
                "Mail load: account={} finished, {} emails, {} skipped", self.account, total, self.progress.skipped
            )

    def _ordered(self) -> list[Folder]:
        """The folders people ask about first, spam and trash last."""
        return sorted(
            self.folders.values(), key=lambda f: (f.role in HIDDEN_ROLES, f.role != "inbox", f.role not in _MAIN_ROLES)
        )

    async def _load_folders(self) -> None:
        waiting = [folder for folder in self._ordered() if self._wants_loading(folder)]
        if any(not folder.complete for folder in waiting):
            finished = sum(folder.total for folder in self.folders.values() if folder.complete)
            self.progress.begin("email list", sum(folder.total for folder in self.folders.values()), finished)
            self.progress.done = finished
        for folder in waiting:
            await self._load(folder)

    @property
    def loading(self) -> tuple[int, int] | None:
        """(emails known, emails there are) while older ones are still loading."""
        if self.folders and all(folder.complete for folder in self.folders.values()):
            return None
        folders = self.folders.values()
        return sum(len(folder.mails) for folder in folders), sum(folder.total for folder in folders)

    def loading_note(self) -> str | None:
        """For ChatGPT, so it doesn't call an email missing when it just hasn't been loaded yet."""
        if self.loading is None or self.loading[0] >= self.loading[1] * 0.99:
            return None
        known, total = self.loading
        return f"Older emails are still loading ({known:,} of {total:,} so far), so older ones may be missing for now."

    async def _fill(self, *, seconds: float | None = None) -> int:
        """Text of the newest messages for previews, then attachment names, newest first.

        Stops after ``seconds`` with ``_more`` set, so new mail is noticed while a big mailbox is filled in.
        """
        until = None if seconds is None else time.monotonic() + seconds
        worked = await self._fill_text(until)
        if self._text_left:
            self._more = True
            return worked
        waiting = [
            (folder, missing)
            for folder in self._ordered()
            if (missing := [m for m in self._newest(folder.mails.values()) if self._needs_structure(m)])
        ]
        left = sum(len(missing) for _, missing in waiting)
        if left:
            done = self.progress.done if self.progress.step == "attachment names" else 0
            self.progress.begin("attachment names", done + left)
        for folder, missing in waiting:
            handled = await self._in_batches(
                folder,
                missing,
                STRUCTURE_CHUNK * 5,
                lambda mails, folder=folder: self._fill_structures(folder, mails),  # type: ignore[misc]
                self._give_up,
                until=until,
            )
            left -= handled
            worked += handled
        self._more = left > 0
        return worked

    async def _fill_structures(self, folder: Folder, mails: Sequence[Mail]) -> None:
        await self._read_structures(self._back, folder, list(mails))
        unreadable = [mail for mail in mails if mail.structure is None]
        for mail in unreadable:
            self._give_up(mail)
        await self._save(folder, unreadable)
        self.progress.advance(len(mails))

    @staticmethod
    def _give_up(mail: Mail) -> None:
        mail.unreadable = True

    async def _fill_text(self, until: float | None) -> int:  # noqa: C901 - budget, then batches
        worked, budget, self._text_left = 0, self.settings.warm_bodies, False
        waiting: list[tuple[Folder, list[Mail]]] = []
        for folder in self._ordered():
            if folder.role not in HIDDEN_ROLES and budget > 0:
                wanted = self._newest(folder.mails.values())[:budget]
                budget -= len(wanted)
                if missing := [mail for mail in wanted if mail.text is None]:
                    waiting.append((folder, missing))
        left = sum(len(missing) for _, missing in waiting)
        if left:
            done = self.progress.done if self.progress.step == "message text" else 0
            self.progress.begin("message text", done + left)

        async def read(mails: Sequence[Mail]) -> None:
            raws = await self.raw_messages(mails, connection=self._back)
            for mail in mails:
                if mail.uid in raws:
                    await asyncio.to_thread(self._parse_quietly, mail, raws[mail.uid])
                if mail.text is None:
                    mail.text = ""  # unreadable now, still found by its headers
            self.progress.advance(len(mails))

        def blank(mail: Mail) -> None:
            mail.text = ""

        for folder, missing in waiting:
            worked += await self._in_batches(folder, missing, BODY_CHUNK, read, blank, until=until)
        self._text_left = until is not None and worked < left
        return worked

    def _needs_structure(self, mail: Mail) -> bool:
        return mail.structure is None and not mail.unreadable and self._may_have_files(mail)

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
        await self._save(folder, [mail for mail in wanted.values() if mail.structure is not None])

    async def ensure_structures(self, mails: Sequence[Mail], *, seconds: float = 20.0) -> bool:
        """Make sure attachment names are known for these messages. False when time ran out first."""
        deadline = time.monotonic() + seconds
        missing = [mail for mail in mails if self._needs_structure(mail)]
        by_folder: dict[str, list[Mail]] = {}
        for mail in self._newest(missing):
            by_folder.setdefault(mail.folder, []).append(mail)
        for name, group in by_folder.items():
            for start in range(0, len(group), STRUCTURE_CHUNK):
                if time.monotonic() > deadline:
                    return False
                batch = group[start : start + STRUCTURE_CHUNK]
                try:
                    await self.within(self._structures_now(self.folders[name], batch), deadline)
                except TimeoutError:
                    return False
        return True

    async def _structures_now(self, folder: Folder, mails: list[Mail]) -> None:
        # During loading this can outlive the request, so it must not hold up the connection every request needs.
        connection = await self.spare_connection() if self.progress.active or self._front.busy else self._front
        await self._read_structures(connection, folder, mails)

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

    async def server_text_search(self, folder: Folder, groups: list[list[str]], dates: Sequence[str] = ()) -> set[int]:
        """Let the mail server search message text. Yahoo also looks inside PDFs, which we never open ourselves.

        Answers are kept until the folder changes. Yahoo gives the newest ``SEARCH_LIMIT`` matches at most.
        """
        key = (folder.name, repr(sorted(folder.state.items())), repr((groups, dates)))
        if key in self._searched:
            return self._searched[key]
        searches: list[list[Any]] = [
            [token for term in group for token in ("TEXT", EmailClient._sanitize_imap_value(term))] for group in groups
        ]
        if len(searches) > 1 and all(isinstance(token, str) for tokens in searches for token in tokens):
            grouped = [f"({' '.join(tokens)})" for tokens in searches]
            searches = [["OR"] * (len(grouped) - 1) + grouped]

        # The front connection stays in the inbox. Other folders use the second one, so both can search at once.
        connection = self._front if folder.role == "inbox" else await self.spare_connection()

        async def work(imap: Any) -> set[int]:
            hits: set[int] = set()
            for tokens in searches:
                # RETURN has to come before the charset, which the library adds in front for other alphabets.
                plain = connection.full and all(isinstance(token, str) and token.isascii() for token in tokens)
                first = ["RETURN", f"(PARTIAL -1:-{SEARCH_LIMIT})"] if plain else []
                for line in ok(await _uid_search(imap, [*first, *tokens, *dates]), "searching"):
                    if isinstance(line, bytes) and re.fullmatch(rb"[\d\s]+", line):
                        hits.update(map(int, line.split()))
            return hits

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

    async def spare_connection(self) -> MailConnection:
        """For drafts and other folders, so the front connection stays free.

        The second connection, or a third during loading. It must not depend on the second one being idle right now:
        that is only a gap between two batches, and the next batch would go first. Waiting behind the loading is the
        fallback, for a minute after the server refuses a third connection, because a refusal takes seconds.
        """
        if not self.progress.active and not self._back.busy:
            return self._back
        if time.monotonic() < self._side_refused:
            return self._back
        try:
            await self._side.run(lambda imap: imap.noop())
        except MailUnavailableError:
            self._side_refused = time.monotonic() + 60
            return self._back
        return self._side

    async def within(self, work: Coroutine[Any, Any, T], deadline: float) -> T:
        """Wait for ``work`` until ``deadline``, then raise TimeoutError and let it finish by itself.

        Cancelling would cost the connection, and what it finds is kept for the next request.
        """
        task = asyncio.create_task(work)
        self._late.add(task)
        task.add_done_callback(self._forget)
        done, _ = await asyncio.wait({task}, timeout=max(0.0, deadline - time.monotonic()))
        if not done:
            raise TimeoutError
        return task.result()

    def _forget(self, task: asyncio.Task[Any]) -> None:
        self._late.discard(task)
        if not task.cancelled() and (exc := task.exception()) is not None:
            logger.debug("Mail engine: a lookup failed ({})", type(exc).__name__)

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
        for task in list(self._late):
            task.cancel()
        await self._front.aclose()
        await self._back.aclose()
        await self._side.aclose()
