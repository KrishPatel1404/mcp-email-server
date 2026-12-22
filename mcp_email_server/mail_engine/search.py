"""Turn one search request into the right messages."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from time import monotonic
from typing import Literal
from zoneinfo import ZoneInfo

from loguru import logger

from mcp_email_server.mail_engine.connection import MailUnavailableError
from mcp_email_server.mail_engine.engine import SEARCH_LIMIT, Folder, MailEngine
from mcp_email_server.mail_engine.model import Mail, fold, query_groups

LOADING_SECONDS = 2.0  # how long a search waits for the mail server while a mailbox loads
Order = Literal["desc", "asc", "largest", "relevance"]
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_WEIGHTS = {"attachment": 5, "subject": 4, "from": 4, "to": 2, "body": 1}


def parse_when(value: str | None, tz: ZoneInfo, name: str) -> float | None:
    """Accept a plain date or a full timestamp. No offset means the owner's timezone."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"{name} must be a date like 2026-12-21 or 2026-12-21T09:00") from None
    if parsed.tzinfo is None:
        parsed = datetime.combine(parsed.date(), time(parsed.hour, parsed.minute, parsed.second), tz)
    return parsed.timestamp()


@dataclass(frozen=True)
class SearchRequest:
    query: str | None = None
    mailbox: str | None = None
    from_address: str | None = None
    to_address: str | None = None
    person: str | None = None
    subject: str | None = None
    since: str | None = None
    before: str | None = None
    seen: bool | None = None
    flagged: bool | None = None
    answered: bool | None = None
    has_attachment: bool | None = None
    attachment_name: str | None = None
    attachment_type: str | None = None
    from_people: bool | None = None
    needs_reply: bool | None = None
    order: Order = "desc"

    @property
    def wants_files(self) -> bool:
        return self.has_attachment is not None or bool(self.attachment_name or self.attachment_type)

    @property
    def is_search(self) -> bool:
        """Looking for something specific, so look in every folder unless told otherwise."""
        return bool(
            self.query or self.from_address or self.to_address or self.person or self.subject
            or self.attachment_name or self.attachment_type
        )  # fmt: skip


@dataclass
class SearchResult:
    mails: list[Mail] = field(default_factory=list)
    matched: dict[tuple[str, int], list[str]] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


def _words_in(needle: str, haystack: str) -> bool:
    return all(word in haystack for word in fold(needle).split())


def _server_dates(since: float | None, before: float | None) -> list[str]:
    """The date filter for the mail server, a day wider because it ignores the time and timezone."""

    def day(value: float, shift: int) -> str:
        when = datetime.fromtimestamp(value, UTC) + timedelta(days=shift)
        return f"{when.day}-{_MONTHS[when.month - 1]}-{when.year}"

    return [*(("SINCE", day(since, -1)) if since else ()), *(("BEFORE", day(before, 2)) if before else ())]


async def _ask_server(
    engine: MailEngine, folder: Folder, groups: list[list[str]], dates: Sequence[str] = ()
) -> set[int]:
    """Search one folder on the mail server.

    Yahoo silently ignores a word it can't find instead of returning nothing, so a word we have never seen is checked
    on its own first.
    """
    usable: list[list[str]] = []
    texts = [text for mail in engine.visible([folder]) for text in mail.haystack().values()]
    for group in groups:
        unseen = [term for term in group if len(group) > 1 and not any(term in text for text in texts)]
        if all([await engine.server_text_search(folder, [[term]]) for term in unseen]):
            usable.append(group)
    return await engine.server_text_search(folder, usable, dates) if usable else set()


async def _match_query(  # noqa: C901 - local matches, server matches, then partial ones
    engine: MailEngine,
    request: SearchRequest,
    folders: list[Folder],
    mails: list[Mail],
    result: SearchResult,
    dates: Sequence[str] = (),
    *,
    deadline: float,
) -> list[Mail]:
    groups = query_groups(request.query or "")
    if not groups:
        return mails
    # The mail server covers what isn't in memory: the text inside attachments, and messages not downloaded yet.
    server_hits: set[tuple[str, int]] = set()
    uncovered = {mail.folder for mail in mails if mail.text is None or mail.files}
    asked = [folder for folder in folders if folder.name in uncovered]
    answers = await asyncio.gather(
        *(engine.within(_ask_server(engine, folder, groups, dates), deadline) for folder in asked),
        return_exceptions=True,
    )
    for folder, answer in zip(asked, answers, strict=True):
        if isinstance(answer, TimeoutError):
            note = "The mail server is still searching, so matches may be missing. Try again shortly."
            if note not in result.notes:
                result.notes.append(note)
        elif isinstance(answer, BaseException):
            if not isinstance(answer, (MailUnavailableError, ValueError)):
                raise answer
            logger.warning("Mail engine: server text search failed ({})", type(answer).__name__)
            note = "The text inside attachments could not be searched just now."
            if note not in result.notes:
                result.notes.append(note)
        else:
            server_hits.update((folder.name, uid) for uid in answer)
            if len(answer) >= SEARCH_LIMIT:
                note = (
                    "Very common words: older emails may be missing. Add a word, a sender or dates to narrow it down."
                )
                result.notes.append(note)

    scores: dict[tuple[str, int], int] = {}
    partial: dict[tuple[str, int], int] = {}
    for mail in mails:
        key = (mail.folder, mail.uid)
        haystack = mail.haystack()
        where: set[str] = set()
        best = most = 0
        for group in groups:
            places = [[place for place, text in haystack.items() if term in text] for term in group]
            hit = sum(bool(place) for place in places)
            most = max(most, hit)
            if hit == len(group):
                where.update(place for found in places for place in found)
                best = max(best, sum(max(_WEIGHTS[place] for place in found) for found in places))
        if best:
            scores[key] = best
            result.matched[key] = [place for place in _WEIGHTS if place in where]
        elif key in server_hits:
            scores[key] = 0
            result.matched[key] = ["body" if mail.text is None else "attachment text"]
        elif most:
            partial[key] = most
    if scores:
        # Words buried in an attachment are a weaker match, so those go last.
        chosen = [mail for mail in mails if (mail.folder, mail.uid) in scores]
        chosen.sort(key=lambda mail: scores[mail.folder, mail.uid] == 0 and mail.text is not None)
        if request.order == "relevance":
            chosen.sort(key=lambda mail: (scores[mail.folder, mail.uid], mail.received), reverse=True)
        return chosen
    if partial:
        top = max(partial.values())
        result.notes.append("Nothing matched every word, so these match some of them.")
        return [mail for mail in mails if partial.get((mail.folder, mail.uid)) == top]
    return []


async def search(engine: MailEngine, request: SearchRequest) -> SearchResult:
    result = SearchResult()
    # Much shorter while the background is still loading, because it can't finish here anyway.
    started = monotonic()
    patience = 20.0 if engine.progress.finished else LOADING_SECONDS
    tz = engine.settings.tz
    since, before = parse_when(request.since, tz, "since"), parse_when(request.before, tz, "before")
    folders = engine.resolve_folders(request.mailbox, searching=request.is_search)
    if (request.needs_reply or request.from_people) and not request.mailbox:
        folders = engine.resolve_folders("inbox", searching=False)
    if note := engine.loading_note():
        result.notes.append(note)
    elif any(folder.total > len(folder.mails) + len(folder.unreadable) + 5 for folder in folders):
        result.notes.append(f"Only the newest {engine.settings.max_messages} emails per folder are searched.")

    def keep(mail: Mail) -> bool:
        haystack = mail.haystack()
        return (
            (since is None or mail.received >= since)
            and (before is None or mail.received < before)
            and (request.seen is None or mail.unread is not request.seen)
            and (request.flagged is None or mail.flagged is request.flagged)
            and (request.answered is None or mail.answered is request.answered)
            and (not request.from_address or _words_in(request.from_address, haystack["from"]))
            and (not request.to_address or _words_in(request.to_address, haystack["to"]))
            and (
                not request.person
                or _words_in(request.person, haystack["from"])
                or _words_in(request.person, haystack["to"])
            )
            and (not request.subject or _words_in(request.subject, haystack["subject"]))
            and (request.from_people is None or (not engine.is_automated(mail)) is request.from_people)
            and (request.needs_reply is None or engine.needs_reply(mail) is request.needs_reply)
        )

    mails = sorted(filter(keep, engine.visible(folders)), key=lambda m: (m.received, m.uid), reverse=True)
    if request.wants_files:
        # Cheap filters ran first, so this only waits for messages that could still match.
        if not await engine.ensure_structures(mails, seconds=patience):
            result.notes.append("Attachments are still being indexed, so older ones may be missing. Try again shortly.")
        mails = [mail for mail in mails if _files_match(mail, request)]
    result.mails = await _match_query(
        engine,
        request,
        folders,
        _in_order(mails, request.order),
        result,
        _server_dates(since, before),
        deadline=started + (2 * patience if engine.progress.finished else patience),
    )
    return result


def _files_match(mail: Mail, request: SearchRequest) -> bool:
    files = mail.files
    if request.has_attachment is False:
        return not files
    name = request.attachment_name
    kind = request.attachment_type
    return any((not name or _words_in(name, fold(item.name))) and (not kind or item.is_type(kind)) for item in files)


def _in_order(mails: Sequence[Mail], order: Order) -> list[Mail]:
    if order == "asc":
        return sorted(mails, key=lambda m: (m.received, m.uid))
    if order == "largest":
        return sorted(mails, key=lambda m: m.size, reverse=True)
    return list(mails)
