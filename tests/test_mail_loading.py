"""Fork: loading big mailboxes. Interruptions, bad messages and restarts must never lose or repeat much."""

from __future__ import annotations

import asyncio
import re
import sqlite3
import time
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Any

import aioimaplib
import pytest
from loguru import logger
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from mcp_email_server.emails.classic import ImapAuthenticationError
from mcp_email_server.mail_engine import engine as engine_module
from mcp_email_server.mail_engine.connection import MailRefusedError, MailUnavailableError, read_uidfetch
from mcp_email_server.mail_engine.engine import MailEngine
from mcp_email_server.mail_engine.model import Mail, address_of
from mcp_email_server.mail_engine.progress import Progress
from mcp_email_server.mail_engine.settings import MailEngineSettings
from mcp_email_server.mail_engine.structure import fetch_rows
from mcp_email_server.mail_engine.tools import MailTools
from mcp_email_server.remote_auth.ipgate import classify
from mcp_email_server.remote_auth.status_page import STATUS_PATH, StatusPage, masked
from tests.test_mail_engine import ME, PDF, FakeClient, FakeServer, build, quiet_login, run, subjects

__all__ = ["quiet_login"]  # the shared autouse fixture

PLAIN = build("Shop <shop@example.test>", "Weekly offers", "Everything must go")
WITH_FILE = build("Bank <bank@example.test>", "Statement", files=(PDF,))


def big(count: int, *, files_every: int = 50, seen_every: int = 2) -> FakeServer:
    server = FakeServer()
    server.full = True
    server.short_view = min(10_000, count // 3)
    box = server.folders["Inbox"]
    for uid in range(1, count + 1):
        raw = WITH_FILE if uid % files_every == 0 else PLAIN
        # Gaps in the numbering, like a real mailbox.
        box[uid * 3] = (raw, server.clock + uid * 60, "\\Seen" if uid % seen_every == 0 else "")
    return server


def engine_for(server: FakeServer, path: Path, **settings: Any) -> MailEngine:
    chosen = MailEngineSettings(enabled=True, cache_path=str(path / "index.sqlite3"), **settings)
    return MailEngine("yahoo", lambda: FakeClient(server), chosen, own_addresses=[ME])


async def load(engine: MailEngine) -> None:
    await engine.refresh(max_age=0)
    await engine._load_folders()


def saved(path: Path) -> int:
    with closing(sqlite3.connect(path / "index.sqlite3")) as db:
        return db.execute("SELECT count(*) FROM mail").fetchone()[0]


def test_fifty_thousand_emails(tmp_path: Path) -> None:
    server = big(50_000)
    engine = engine_for(server, tmp_path, warm_bodies=50)

    async def work() -> float:
        await engine.refresh()
        assert len(engine.folders["Inbox"].mails) == 200  # usable after the first look
        assert engine.loading == (200, 50_000)
        await engine._load_folders()
        await engine._fill()
        started = time.perf_counter()
        engine.expect_changes()
        await engine.refresh()
        return time.perf_counter() - started

    run(work)
    inbox = engine.folders["Inbox"]
    assert set(inbox.mails) == set(server.folders["Inbox"])
    assert sum(mail.unread for mail in inbox.mails.values()) == 25_000
    assert sum(bool(mail.files) for mail in inbox.mails.values()) == 1000
    assert engine.loading is None and not engine._more
    assert saved(tmp_path) == 50_000


def test_restart_fetches_nothing_again(tmp_path: Path) -> None:
    server = big(3000)
    run(lambda: _all(engine_for(server, tmp_path, warm_bodies=0)))
    server.commands.clear()
    again = engine_for(server, tmp_path, warm_bodies=0)

    async def work() -> None:
        await again.refresh()
        # Known straight away, with the right read state, before the background has looked at the old ones.
        assert sum(mail.unread for mail in again.folders["Inbox"].mails.values()) == 1500
        await _all(again)

    run(work)
    assert len(again.folders["Inbox"].mails) == 3000
    assert not [c for c in server.commands if "HEADER" in c or "BODYSTRUCTURE" in c]


async def _all(engine: MailEngine) -> None:
    await load(engine)
    await engine._fill()


@pytest.mark.parametrize("after", [3, 9, 14, 20, 31])
def test_dropped_connection_carries_on(tmp_path: Path, after: int) -> None:
    """Every reconnect must bring back the full view, or two thirds of the mailbox would look deleted."""
    server = big(3000)
    engine = engine_for(server, tmp_path, warm_bodies=0)

    async def work() -> None:
        await engine.refresh()
        server.commands.clear()
        server.drop_after = after
        await _all(engine)

    run(work)
    assert server.drop_after is None  # it did hang up
    assert len(engine.folders["Inbox"].mails) == saved(tmp_path) == 3000
    assert server.commands.count("ENABLE") == server.commands.count("CONNECT") >= 1


def test_outage_keeps_what_was_loaded(tmp_path: Path) -> None:
    server = big(3000)
    engine = engine_for(server, tmp_path, warm_bodies=0)
    done = engine._load_headers

    async def outage(*args: Any) -> None:
        await done(*args)
        server.down = len(engine.folders["Inbox"].mails) >= 1500

    async def work() -> int:
        engine._load_headers = outage  # type: ignore[method-assign]
        with pytest.raises(MailUnavailableError):
            await load(engine)
        kept = saved(tmp_path)
        assert kept == len(engine.folders["Inbox"].mails) >= 1500
        server.down = False
        engine._load_headers = done  # type: ignore[method-assign]
        await _all(engine)
        return kept

    run(work)
    assert len(engine.folders["Inbox"].mails) == 3000


def test_short_listing_is_not_mass_deletion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    server = big(3000)
    engine = engine_for(server, tmp_path, warm_bodies=0)

    async def work() -> None:
        await _all(engine)
        read = engine._read_flags

        async def cut(connection: Any, folder: Any, uids: str) -> Any:
            flags, whole = await read(connection, folder, uids)
            return ({}, True) if uids.startswith("1:") and uids != "1:*" else (flags, whole)

        monkeypatch.setattr(engine, "_read_flags", cut)
        with pytest.raises(MailUnavailableError, match="listed 500 of 3000"):
            await engine._load(engine.folders["Inbox"])

    run(work)
    assert len(engine.folders["Inbox"].mails) == saved(tmp_path) == 3000


def test_old_changes_are_noticed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Deleting and reading old mail elsewhere is outside the quick check, so the counts have to give it away."""
    monkeypatch.setattr(engine_module, "RECHECK_SECONDS", -1)
    server = big(3000)
    engine = engine_for(server, tmp_path, warm_bodies=0)

    async def work() -> None:
        await _all(engine)
        assert not any(map(engine._wants_loading, engine.folders.values()))
        del server.folders["Inbox"][30]
        server.set_flags(33, "\\Seen")
        await load(engine)

    run(work)
    inbox = engine.folders["Inbox"]
    assert 30 not in inbox.mails and not inbox.mails[33].unread
    assert saved(tmp_path) == 2999


def test_emptied_folder_and_new_mail(tmp_path: Path) -> None:
    server = big(900)
    engine = engine_for(server, tmp_path, warm_bodies=0)

    async def work() -> None:
        await _all(engine)
        server.commands.clear()
        new = server.add(WITH_FILE)
        await engine.refresh(max_age=0)
        assert new in engine.folders["Inbox"].mails
        assert len(server.commands) == 3  # what changed, the newest messages, the new one
        server.folders["Inbox"].clear()
        await engine.refresh(max_age=0)

    run(work)
    assert engine.folders["Inbox"].mails == {}
    assert saved(tmp_path) == 0


def test_bad_emails_are_skipped_and_not_asked_for_again(tmp_path: Path) -> None:
    server = big(1500, files_every=10)
    server.refuse = {30, 1500, 1503}  # 30 and 1500 have an attachment, 1503 doesn't
    engine = engine_for(server, tmp_path, warm_bodies=0)

    async def work() -> None:
        await _all(engine)
        server.commands.clear()
        await _all(engine)

    run(work)
    inbox = engine.folders["Inbox"]
    assert inbox.unreadable == {30, 1500, 1503}
    assert len(inbox.mails) == 1497
    assert engine.progress.skipped == 3
    assert not [c for c in server.commands if "BODY" in c]


def test_unreadable_structure_is_remembered(tmp_path: Path) -> None:
    server = big(100, files_every=10)
    engine = engine_for(server, tmp_path, warm_bodies=0)

    async def work() -> None:
        await load(engine)
        server.refuse = {30}
        await engine._fill()

    run(work)
    assert engine.folders["Inbox"].mails[30].unreadable
    assert sum(bool(mail.files) for mail in engine.folders["Inbox"].mails.values()) == 9
    again = engine_for(server, tmp_path, warm_bodies=0)
    server.commands.clear()
    run(lambda: _all(again))
    assert not [c for c in server.commands if "BODYSTRUCTURE" in c]


def test_server_refusing_everything_marks_nothing_as_bad(tmp_path: Path) -> None:
    server = big(300, files_every=3)
    engine = engine_for(server, tmp_path, warm_bodies=0)

    async def work() -> None:
        await load(engine)
        server.refuse = set(server.folders["Inbox"])
        with pytest.raises(MailRefusedError):
            await engine._fill()

    run(work)
    assert not any(mail.unreadable for mail in engine.folders["Inbox"].mails.values())


def test_limited_server_falls_back_to_one_listing(tmp_path: Path) -> None:
    server = big(2500)
    server.full = False
    engine = engine_for(server, tmp_path, warm_bodies=0)
    run(lambda: _all(engine))
    assert len(engine.folders["Inbox"].mails) == 2500
    assert "ENABLE" not in server.commands


def test_limit_setting(tmp_path: Path) -> None:
    server = big(3000)
    engine = engine_for(server, tmp_path, warm_bodies=0, max_messages=1000)
    run(lambda: _all(engine))
    assert sorted(engine.folders["Inbox"].mails)[0] == 2001 * 3
    assert engine.loading_note() is None


def test_index_from_an_older_version_is_rebuilt(tmp_path: Path) -> None:
    server = big(300)
    run(lambda: _all(engine_for(server, tmp_path, warm_bodies=0)))
    with closing(sqlite3.connect(tmp_path / "index.sqlite3")) as db, db:
        db.execute("PRAGMA user_version = 0")
        db.execute("UPDATE mail SET data = replace(data, 'Weekly', 'Wrong')")
    again = engine_for(server, tmp_path, warm_bodies=0)
    run(lambda: _all(again))
    assert {mail.subject for mail in again.folders["Inbox"].mails.values()} == {"Weekly offers", "Statement"}
    assert saved(tmp_path) == 300


def test_no_disk_is_not_fatal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    server = big(700)
    engine = engine_for(server, tmp_path, warm_bodies=0)

    def full(*_: Any) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(engine._store, "save", full)
    run(lambda: _all(engine))
    assert len(engine.folders["Inbox"].mails) == 700


def test_tools_answer_while_loading(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    server = big(6000)
    engine = engine_for(server, tmp_path, warm_bodies=20)
    tools = MailTools(engine.settings)
    monkeypatch.setattr(tools, "account_names", lambda: ["yahoo"])
    tools._engines["yahoo"] = engine

    async def work() -> tuple[Any, Any, Any]:
        early = await tools.list_emails_metadata(page_size=3)
        overview = await tools.list_mailboxes()
        task = asyncio.create_task(engine.run_forever())
        slowest = 0.0
        while not engine.progress.finished:
            started = time.perf_counter()
            await tools.list_emails_metadata(page_size=1)
            slowest = max(slowest, time.perf_counter() - started)
            await asyncio.sleep(0.02)
        assert slowest < 2
        task.cancel()
        return early, overview, await tools.list_emails_metadata(from_address="bank", page_size=1)

    early, overview, late = run(work)
    assert len(subjects(early)) == 3
    assert "Older emails are still loading (200 of 6,000 so far)" in early["notes"][0]
    assert overview["folders"][0] == {"name": "inbox", "total": 6000, "unread": 3000}
    assert overview["notes"]
    assert late["total"] == 120
    assert "notes" not in late


def test_background_recovers_and_reports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    server = big(2000)
    engine = engine_for(server, tmp_path, warm_bodies=10)
    waits: list[float] = []
    fail = engine.progress.fail

    def quick(error: str, retry_in: float) -> None:
        waits.append(retry_in)
        fail(error, 0.01)
        server.down = len(waits) < 3

    monkeypatch.setattr(engine.progress, "fail", quick)
    lines: list[str] = []
    sink = logger.add(lines.append, level="INFO")
    real = asyncio.timeout
    monkeypatch.setattr(engine_module.asyncio, "timeout", lambda delay: real(min(delay, 0.02)))
    server.down = True

    async def work() -> None:
        task = asyncio.create_task(engine.run_forever())
        async with real(20):
            while not engine.progress.finished:
                await asyncio.sleep(0.01)
        task.cancel()

    try:
        run(work)
    finally:
        logger.remove(sink)
    text = "".join(lines)
    assert waits[:3] == [15, 30, 60]
    assert "failed (mail server connection failed" in text
    assert "account=yahoo step='email list'" in text and "finished, 2000 emails, 0 skipped" in text
    assert "example.test" not in text and "Statement" not in text
    assert engine.progress.error == ""


def test_common_word_search_says_it_is_partial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    server = big(60)
    monkeypatch.setattr("mcp_email_server.mail_engine.search.SEARCH_LIMIT", 40)
    engine = engine_for(server, tmp_path, warm_bodies=0)
    tools = MailTools(engine.settings)
    monkeypatch.setattr(tools, "account_names", lambda: ["yahoo"])
    tools._engines["yahoo"] = engine
    searched: list[str] = []
    monkeypatch.setattr("tests.test_mail_engine.FakeImap._record", lambda self, c: searched.append(c))

    async def work() -> Any:
        await _all(engine)
        return await tools.list_emails_metadata(query="everything", since="2026-12-01", before="2027-01-01")

    result = run(work)
    assert result["total"] == 59
    assert any("Very common words" in note for note in result["notes"])


def test_draft_in_full_mode_is_saved_once(tmp_path: Path) -> None:
    server = big(50)
    engine = engine_for(server, tmp_path)

    async def work() -> None:
        await load(engine)
        async with engine._back._lock:  # busy loading
            connection = await engine.spare_connection()
            assert connection is engine._side
            await connection.run(lambda imap: imap.append(PLAIN, '"Draft"', "(\\Draft)"))
        await engine.refresh(max_age=0)

    run(work)
    assert server.commands.count("APPEND") == 1
    assert len(engine.folders["Draft"].mails) == 1


def test_searches_never_wait_for_the_loading(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    server = big(300)
    for _ in range(3):
        server.add(PLAIN, folder="Sent")
        server.add(PLAIN, folder="Trash")
    engine = engine_for(server, tmp_path, warm_bodies=0)
    tools = MailTools(engine.settings)
    monkeypatch.setattr(tools, "account_names", lambda: ["yahoo"])
    tools._engines["yahoo"] = engine
    monkeypatch.setattr("mcp_email_server.mail_engine.search.LOADING_SECONDS", 0.3)
    held = asyncio.Event()

    async def slow(imap: Any) -> None:
        held.set()
        await asyncio.sleep(3)

    async def work() -> None:
        await engine.refresh()
        engine.progress.begin("email list", 300)
        # Between two batches the loading connection looks free. It must still be left alone.
        assert await engine.spare_connection() is engine._side
        task = asyncio.create_task(engine._back.run(slow))
        await held.wait()
        started = time.perf_counter()
        found = await tools.list_emails_metadata(query="weekly", page_size=5)
        assert time.perf_counter() - started < 2
        assert found["emails"]
        # The spare connection is stuck too: answer with what we have, say so, and leave the connection alive.
        held.clear()
        stuck = asyncio.create_task(engine._side.run(slow))
        await held.wait()
        engine._searched.clear()
        started = time.perf_counter()
        found = await tools.list_emails_metadata(query="statement", page_size=5)
        assert time.perf_counter() - started < 2
        assert found["emails"]
        assert any("still searching" in note for note in found["notes"])
        await asyncio.gather(task, stuck)
        await asyncio.sleep(0.1)
        assert not engine._late
        assert {key[0] for key in engine._searched} == {"Inbox", "Sent"}  # the late answer was kept

    run(work)


def test_a_quiet_connection_does_not_hold_up_a_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    server = big(50)
    engine = engine_for(server, tmp_path, warm_bodies=0)
    tools = MailTools(engine.settings)
    monkeypatch.setattr(tools, "account_names", lambda: ["yahoo"])
    tools._engines["yahoo"] = engine
    monkeypatch.setattr(engine_module, "CHECK_SECONDS", 2.0)
    read, quiet = engine._list_with_status, [True]

    async def check(imap: Any) -> Any:
        if quiet and quiet.pop():
            await asyncio.sleep(60)
        return await read(imap)

    async def work() -> None:
        await load(engine)
        server.add(PLAIN)
        engine._checked -= 60
        monkeypatch.setattr(engine, "_list_with_status", check)
        started = time.perf_counter()
        found = await tools.list_emails_metadata(page_size=5)
        assert time.perf_counter() - started < 1.9
        assert len(found["emails"]) == 5
        assert any("Could not check for new mail" in note for note in found["notes"])
        await asyncio.sleep(1)  # it replaced the connection and caught up by itself
        found = await tools.list_emails_metadata(page_size=5)
        assert found["total"] == 51
        assert not any("Could not check" in note for note in found.get("notes", []))

    run(work)


def test_a_slow_check_gets_longer_after_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = engine_for(big(20), tmp_path, warm_bodies=0)
    monkeypatch.setattr(engine_module, "CHECK_SECONDS", 0.1)
    read = engine._list_with_status

    async def slow(imap: Any) -> Any:
        await asyncio.sleep(0.25)
        return await read(imap)

    async def work() -> None:
        monkeypatch.setattr(engine, "_list_with_status", slow)
        for _ in range(2):
            with pytest.raises(MailUnavailableError):
                await engine.refresh(max_age=0)
            engine.progress.fail("slow", 0)
        await engine.refresh(max_age=0)
        assert len(engine.folders["Inbox"].mails) == 20

    run(work)


def test_one_refused_folder_check_is_not_for_good(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    server = big(20)
    engine = engine_for(server, tmp_path, warm_bodies=0)
    monkeypatch.setattr(engine_module, "CHECK_SECONDS", 0.1)
    monkeypatch.setattr(engine_module, "LIST_STATUS_RETRY_SECONDS", 0.2)
    quick, one_by_one = engine._list_with_status, engine._read_folders
    refusals, slow = [True], []

    async def hiccup(imap: Any) -> Any:
        return None if refusals and refusals.pop() else await quick(imap)

    async def read(imap: Any, lines: Any) -> None:
        if lines is None:
            slow.append(1)
            await asyncio.sleep(0.15)  # longer than the quick check may take
            lines = await quick(imap)
        await one_by_one(imap, lines)

    async def work() -> None:
        await engine.refresh()
        monkeypatch.setattr(engine, "_list_with_status", hiccup)
        monkeypatch.setattr(engine, "_read_folders", read)
        server.add(PLAIN)
        await engine.refresh(max_age=0)  # slow, but it works
        assert len(engine.folders["Inbox"].mails) == 21
        await asyncio.sleep(0.25)
        await engine.refresh(max_age=0)
        assert len(slow) == 1  # and the quick check is back

    run(work)


def test_the_slow_folder_check_has_its_own_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = engine_for(big(20), tmp_path, warm_bodies=0)
    monkeypatch.setattr(engine_module, "SLOW_CHECK_SECONDS", 0.1)
    quick, one_by_one = engine._list_with_status, engine._read_folders

    async def refused(_imap: Any) -> None:
        return None

    async def read(imap: Any, lines: Any) -> None:
        await asyncio.sleep(0.15)
        await one_by_one(imap, lines or await quick(imap))

    async def work() -> None:
        monkeypatch.setattr(engine, "_list_with_status", refused)
        monkeypatch.setattr(engine, "_read_folders", read)
        with pytest.raises(MailUnavailableError):
            await engine.refresh(max_age=0)
        engine.progress.fail("slow", 0)
        await engine.refresh(max_age=0)  # twice as long after a failure, so it can't get stuck
        assert len(engine.folders["Inbox"].mails) == 20

    run(work)


def test_a_refused_third_connection_is_remembered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = engine_for(big(50), tmp_path)
    tries = 0

    async def refused(*_: object) -> None:
        nonlocal tries
        tries += 1
        raise ImapAuthenticationError("IMAP login failed (NO)")

    async def work() -> None:
        await load(engine)
        engine.progress.begin("message text", 10)
        monkeypatch.setattr("mcp_email_server.mail_engine.connection._imap_login", refused)
        for _ in range(3):
            assert await engine.spare_connection() is engine._back
        assert tries == 1

    run(work)


def test_too_many_connections_falls_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    server = big(50)
    engine = engine_for(server, tmp_path)

    async def refused(*_: object) -> None:
        raise ImapAuthenticationError("IMAP login failed (NO)")

    async def work() -> None:
        await load(engine)
        monkeypatch.setattr("mcp_email_server.mail_engine.connection._imap_login", refused)
        async with engine._back._lock:
            assert await engine.spare_connection() is engine._back
        engine._front.drop()
        with pytest.raises(MailUnavailableError, match="too many connections"):
            await engine.refresh(max_age=0)

    run(work)


# The real parser, fed the bytes Yahoo sends


def protocol_with(name: str) -> tuple[aioimaplib.IMAP4ClientProtocol, aioimaplib.Command]:
    protocol = aioimaplib.IMAP4ClientProtocol(None)
    protocol.state = aioimaplib.aioimaplib.SELECTED
    read_uidfetch(protocol)
    command = aioimaplib.Command(name, "ABCD1", prefix="UID", loop=asyncio.get_running_loop())
    protocol.pending_sync_command = None
    protocol.pending_async_commands[name] = command
    return protocol, command


@pytest.mark.parametrize("piece", [7, 1000, 1 << 20])
def test_uidfetch_rows_reach_us(piece: int) -> None:
    async def work() -> None:
        protocol, command = protocol_with("FETCH")
        header = b"Subject: * 5 UIDFETCH (FLAGS ())\r\n\r\n"
        sent = b"".join(
            b"* %d UIDFETCH (FLAGS (\\Seen $NotJunk) UID %d BODY[HEADER] {%d}\r\n%s)\r\n"
            % (uid, uid, len(header), header)
            for uid in range(700, 900)
        )
        for start in range(0, len(sent), piece):
            protocol.data_received(sent[start : start + piece])
        rows = list(fetch_rows(command.response.lines))
        assert [row[b"UID"] for row in rows] == [str(uid).encode() for uid in range(700, 900)]
        assert all(row[b"BODY[HEADER]"] == header for row in rows)
        command.close(b"", "OK")

    asyncio.run(work())


def test_a_full_page_of_flags_fits_the_parser() -> None:
    async def work() -> None:
        protocol, command = protocol_with("FETCH")
        rows = (b"* %d UIDFETCH (FLAGS ($NotJunk) UID %d)\r\n" % (uid, uid) for uid in range(engine_module.ROW_CHUNK))
        protocol.data_received(b"".join(rows))
        assert len(command.response.lines) == engine_module.ROW_CHUNK
        command.close(b"", "OK")

    asyncio.run(work())


# The status page


def test_status_page_shows_progress_and_no_addresses() -> None:
    running, finished = Progress("yahoo"), Progress("inbox-abc")
    running.begin("email list", 48_000)
    running._started -= 60
    running.advance(12_000)
    running.fail("<b>broken</b>", 30)
    running.skipped = 2
    finished.finish()

    class Tools(MailTools):
        def status(self) -> list[tuple[str, Progress, int]]:
            return [("somebody@example.test", running, 12_000), (ME, finished, 274)]

    page = StatusPage(Tools(MailEngineSettings(enabled=True)))
    with TestClient(Starlette(routes=[Route(STATUS_PATH, page.page)])) as http:
        response = http.get(STATUS_PATH)
    text = response.text
    assert "Email list: 12,000 of 48,000 (25%), about 3m left" in text
    assert "Up to date, 274 emails" in text
    assert "&lt;b&gt;broken&lt;/b&gt;. Trying again in" in text
    assert "2 emails could not be read" in text
    assert "somebody" not in text and "so***@example.test" in text
    assert response.headers["cache-control"] == "no-store"
    assert classify(STATUS_PATH) == "login"  # home and Tailscale only
    assert masked("a@b.test") == "a***@b.test"


def test_progress_counts() -> None:
    assert Counter([Progress("x").percent, Progress("x", done=5, total=5).percent]) == {0: 1, 99: 1}
    assert re.fullmatch(r"\d+s", "30s")


# Headers


def headers(raw: str | bytes) -> Mail:
    return Mail.from_fetch("Inbox", 1, 0.0, 1, raw if isinstance(raw, bytes) else raw.encode())


def test_header_forms() -> None:
    mail = headers(
        "FROM: =?utf-8?B?Wm/DqyBL?= <zoe@example.test>\r\n"
        'To: "Doe, Jane" <jane@example.test>,\r\n\t=?utf-8?Q?Smith=2C_Bob?= <bob@example.test>, plain@example.test\r\n'
        "Reply-To: Desk <desk@example.test>\r\n"
        "Subject: =?utf-8?Q?caf=C3=A9_?=\r\n =?utf-8?Q?menu?= for\r\n Friday\r\n"
        "Subject: second one\r\n"
        "Content-Type: multipart/mixed;\r\n boundary=x\r\n\r\n"
    )
    assert mail.sender == "Zoë K <zoe@example.test>"
    assert mail.to == ['"Doe, Jane" <jane@example.test>', '"Smith, Bob" <bob@example.test>', "plain@example.test"]
    assert [address_of(value) for value in mail.to] == ["jane@example.test", "bob@example.test", "plain@example.test"]
    assert mail.reply_to == "Desk <desk@example.test>"
    assert mail.subject == "café menu for Friday"
    assert mail.content_type == "multipart/mixed"


@pytest.mark.parametrize("raw", [b"", b"\r\n", b"no colon here", b"Subject: =?nope?Q?x?=", b"From: \xff\xfe <"])
def test_odd_headers_never_fail(raw: bytes) -> None:
    assert headers(raw).message_id == ""


def test_raw_bytes_in_a_header() -> None:
    assert headers("Subject: naïve\r\n").subject == "naïve"
    assert headers("Subject: naïve\r\n".encode("latin-1")).subject == "naïve"


@pytest.mark.parametrize(
    "value",
    [
        ", ".join(f"Person {n} <p{n}@example.test>" for n in range(3000)),
        "undisclosed <" * 5000,
        '"' * 20_000,
        "(" * 20_000,
        "a@b," * 20_000,
        "=?utf-8?Q?x?= " * 5000,
        "\\" * 50_000,
        "x" * 1_000_000,
    ],
    ids=["many", "open", "quotes", "comments", "commas", "encoded", "slashes", "long"],
)
def test_no_header_can_hold_everything_up(value: str) -> None:
    started = time.perf_counter()
    headers(f"From: {value}\r\nTo: {value}\r\nCc: {value}\r\nSubject: {value}\r\n")
    assert time.perf_counter() - started < 1.5
