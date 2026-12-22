"""Fork: the mail engine against a small in-memory IMAP server. All addresses and messages are made up."""

from __future__ import annotations

import asyncio
import re
import stat
import time
from bisect import bisect_left, bisect_right
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from email import message_from_bytes, policy
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aioimaplib
import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.testclient import TestClient

from mcp_email_server.application.mutations import RecipientPolicyDeniedError
from mcp_email_server.config import EmailServer, clear_settings_cache, get_settings
from mcp_email_server.emails.classic import EmailClient, ImapReconnectRequiredError
from mcp_email_server.mail_engine.connection import MailUnavailableError
from mcp_email_server.mail_engine.engine import MailEngine, uid_set
from mcp_email_server.mail_engine.model import Mail, new_text, query_groups, tidy
from mcp_email_server.mail_engine.settings import MailEngineSettings
from mcp_email_server.mail_engine.structure import Nested, body_sections, fetch_rows, parse_structure, rebuild
from mcp_email_server.mail_engine.tools import MailTools, reply_recipients
from mcp_email_server.remote_auth import server as remote_server
from mcp_email_server.remote_auth.ipgate import OpenAIRanges
from tests import test_remote_auth as auth

ME = "me@example.test"


def build(
    sender: str,
    subject: str,
    body: str = "Hello",
    *,
    to: str = ME,
    files: tuple[tuple[str, str, bytes], ...] = (),
    logo: bool = False,
    **headers: str,
) -> bytes:
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = sender, to, subject
    message["Message-ID"] = headers.pop("message_id", f"<{abs(hash((sender, subject)))}@example.test>")
    for key, value in headers.items():
        message[key.replace("_", "-")] = value
    message.set_content(body)
    if logo:
        message.add_attachment(
            b"img", maintype="image", subtype="png", filename="logo.png", cid="<logo>", disposition="inline"
        )
    for name, kind, content in files:
        main, _, sub = kind.partition("/")
        message.add_attachment(content, maintype=main, subtype=sub, filename=name)
    return message.as_bytes(policy=message.policy.clone(linesep="\r\n"))


def structure_of(raw: bytes) -> bytes:
    """Render BODYSTRUCTURE the way a server does."""
    from email import message_from_bytes

    def quoted(value: Any) -> str:
        if isinstance(value, tuple):  # RFC 2231 name
            value = value[2].encode("latin-1").decode("utf-8")
        return "NIL" if value is None else '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'

    def render(part: Any) -> str:
        if part.get_content_type() == "message/rfc822":
            size = len(part.get_payload()[0].as_bytes())
            return f'("message" "rfc822" NIL NIL NIL "7bit" {size} NIL NIL 5 NIL ("attachment" NIL) NIL NIL)'
        if part.is_multipart():
            return (
                "("
                + "".join(render(p) for p in part.get_payload())
                + f" {quoted(part.get_content_subtype())} NIL NIL NIL)"
            )
        params = part.get_params(failobj=[])[1:]
        rendered = "(" + " ".join(f"{quoted(k)} {quoted(v)}" for k, v in params) + ")" if params else "NIL"
        size = len(part.get_payload().encode())
        lines = " 1" if part.get_content_maintype() == "text" else ""
        disposition = "NIL"
        if part.get("Content-Disposition"):
            extra = part.get_params(failobj=[], header="content-disposition")[1:]
            inner = "(" + " ".join(f"{quoted(k)} {quoted(v)}" for k, v in extra) + ")" if extra else "NIL"
            disposition = f"({quoted(part.get_content_disposition())} {inner})"
        return (
            f"({quoted(part.get_content_maintype())} {quoted(part.get_content_subtype())} {rendered} "
            f"{quoted(part.get('Content-ID'))} NIL {quoted(part.get('Content-Transfer-Encoding', '7bit'))} {size}{lines} "
            f"NIL {disposition} NIL NIL)"
        )

    return render(message_from_bytes(raw)).encode()


class FakeServer:
    """One mailbox shared by every connection. Counts commands so tests can check round trips."""

    def __init__(self) -> None:
        self.folders: dict[str, dict[int, tuple[bytes, float, str]]] = {
            "Inbox": {},
            "Sent": {},
            "Trash": {},
            "Draft": {},
        }
        self.flags_attr = {"Sent": "\\Sent", "Trash": "\\Trash", "Draft": "\\Drafts", "Inbox": "\\Unmarked"}
        self.validity = 7
        self.commands: list[str] = []
        self.inside: dict[int, str] = {}  # text only the server can see, inside an attachment
        self.down = False
        self.hang_up_next = False
        self.append_reply = "OK"
        self.full = False  # offers UIDONLY, and hides older mail until it is on, like Yahoo
        self.short_view = 10_000
        self.refuse: set[int] = set()  # UIDs the server can't fetch
        self.drop_after: int | None = None  # hang up after this many more commands
        self.clock = datetime(2026, 12, 1, tzinfo=UTC).timestamp()

    def add(self, raw: bytes, folder: str = "Inbox", flags: str = "", at: datetime | None = None) -> int:
        box = self.folders[folder]
        uid = max(box, default=0) + 1
        self.clock += 3600
        box[uid] = (raw, at.timestamp() if at else self.clock, flags)
        return uid

    def set_flags(self, uid: int, flags: str, folder: str = "Inbox") -> None:
        raw, when, _ = self.folders[folder][uid]
        self.folders[folder][uid] = (raw, when, flags)

    def state(self, folder: str) -> str:
        box = self.folders[folder]
        stamp = abs(hash(tuple((uid, flags) for uid, (_, _, flags) in box.items()))) % 10**9
        unseen = sum("\\Seen" not in flags for _, _, flags in box.values())
        return (
            f"MESSAGES {len(box)} UIDNEXT {max(box, default=0) + 1} UIDVALIDITY {self.validity} "
            f"UNSEEN {unseen} HIGHESTMODSEQ {stamp}"
        )


class FakeImap:
    timeout = 5

    def __init__(self, server: FakeServer) -> None:
        self.server = server
        self.folder = ""
        self.everything = not server.full
        self.protocol = SimpleNamespace(
            capabilities={"LIST-STATUS"} | ({"UIDONLY"} if server.full else set()),
            _handle_line=lambda line, command: None,
            pending_async_commands={},
            new_tag=lambda: "A1",
            execute=self._execute,
            state="AUTH",
            transport=None,
            capability=self._capability,
        )

    def _record(self, command: str) -> None:
        if self.server.hang_up_next:
            self.server.hang_up_next = False
            raise aioimaplib.Abort("gone")
        if self.server.down:
            raise ConnectionResetError
        if self.server.drop_after is not None:
            self.server.drop_after -= 1
            if self.server.drop_after < 0:
                self.server.drop_after = None
                raise aioimaplib.Abort("gone")
        self.server.commands.append(command)

    async def _execute(self, command: aioimaplib.Command) -> Any:
        if command.name == "ENABLE":
            self._record("ENABLE")
            self.everything = True
            return aioimaplib.Response("OK", [])
        return await self._list_status(command)

    async def _list_status(self, command: aioimaplib.Command) -> Any:
        self._record("LIST-STATUS")
        collector = self.protocol.pending_async_commands["STATUS"]
        lines = []
        for name in self.server.folders:
            lines.append(f'({self.server.flags_attr[name]}) "/" "{name}"'.encode())
            collector.append_to_resp(f'"{name}" ({self.server.state(name)})'.encode())
        command.close(b"", "OK")
        return aioimaplib.Response("OK", lines)

    async def examine(self, mailbox: str) -> Any:
        self._record("EXAMINE")
        self.folder = mailbox.strip('"')
        return aioimaplib.Response("OK", [])

    async def _capability(self) -> None:
        self._record("CAPABILITY")

    async def append(self, message: bytes, mailbox: str, flags: str) -> Any:
        self.server.commands.append("APPEND")
        if self.server.append_reply != "NO":
            self.server.add(message, mailbox.strip('"'), flags.strip("()"))
        if self.server.append_reply == "lost":
            raise aioimaplib.Abort("gone")
        return aioimaplib.Response(self.server.append_reply, [b"[APPENDUID 7 1] done"])

    async def select(self, mailbox: str) -> Any:
        raise AssertionError("the engine must never open a folder for writing")

    def _rows(self, wanted: str, items: str, *, by_uid: bool) -> Any:  # noqa: C901 - one small IMAP server
        box = self.server.folders[self.folder]
        uids = sorted(box)
        if not self.everything:
            uids = uids[-self.server.short_view :]
        chosen: set[int] = set()
        for span in wanted.split(","):
            first, _, last = span.partition(":")
            top = max(uids, default=0) if by_uid else len(uids)
            low, high = int(first), top if last == "*" else int(last or first)
            chosen.update(uids[bisect_left(uids, low) : bisect_right(uids, high)] if by_uid else uids[low - 1 : high])
        lines: list[bytes | bytearray] = []
        if page := re.search(r"PARTIAL -1:-(\d+)", items):
            assert self.server.full
            chosen = set(sorted(chosen)[-int(page[1]) :])
        assert "FLAGS" not in items or "HEADER" in items or len(chosen) <= 1000, "the real parser breaks here"
        if "BODY" in items and chosen & self.server.refuse:
            return aioimaplib.Response("NO", [b"cannot"])
        for uid in sorted(chosen):
            index = bisect_right(uids, uid)
            raw, when, flags = box[uid]
            line = f"{index} FETCH (UID {uid}".encode()
            if "FLAGS" in items:
                line += f" FLAGS ({flags})".encode()
            if "INTERNALDATE" in items:
                line += f' INTERNALDATE "{datetime.fromtimestamp(when, UTC):%d-%b-%Y %H:%M:%S +0000}"'.encode()
            if "RFC822.SIZE" in items:
                line += f" RFC822.SIZE {len(raw)}".encode()
            if "BODYSTRUCTURE" in items:
                line += b" BODYSTRUCTURE " + structure_of(raw)
            for section, start, count in re.findall(r"BODY\.PEEK\[([^\]]*)\](?:<(\d+)\.(\d+)>)?", items):
                content = self._section(raw, section)
                if count:
                    content = content[int(start) : int(start) + int(count)]
                at = f"<{start}>" if count else ""
                lines += [line + f" BODY[{section}]{at} {{{len(content)}}}".encode(), bytearray(content)]
                line = b""
            lines.append(line + b")")
        return aioimaplib.Response("OK", lines)

    @staticmethod
    def _section(raw: bytes, section: str) -> bytes:
        if not section:
            return raw
        if section.startswith("HEADER"):
            return raw.partition(b"\r\n\r\n")[0] + b"\r\n\r\n"
        from email import message_from_bytes

        part: Any = message_from_bytes(raw)
        if part.is_multipart():
            for number in section.split("."):
                part = part.get_payload()[int(number) - 1]
        if part.get_content_type() == "message/rfc822":
            return part.get_payload()[0].as_bytes()
        return part.get_payload().encode()

    async def fetch(self, wanted: str, items: str) -> Any:
        self._record(f"FETCH {items}")
        return self._rows(wanted, items, by_uid=False)

    async def uid(self, command: str, wanted: str, items: str) -> Any:
        assert command == "fetch"
        self._record(f"UID FETCH {items}")
        return self._rows(wanted, items, by_uid=True)

    async def noop(self) -> Any:
        self._record("NOOP")
        return aioimaplib.Response("OK", [])

    async def uid_search(self, *criteria: str, charset: str | None = None) -> Any:
        self._record("SEARCH")
        joined = " ".join(criteria)
        if joined == "ALL":
            return aioimaplib.Response("OK", [" ".join(map(str, self.server.folders[self.folder])).encode()])
        joined = re.sub(r"^RETURN \([^)]*\) ", "", joined)
        groups = re.findall(r"\(([^)]*)\)", joined) or [joined]
        terms = [[t.strip('"').lower() for t in re.findall(r'TEXT ("[^"]*"|\S+)', group)] for group in groups]
        box = self.server.folders[self.folder]

        def text(uid: int, raw: bytes) -> str:
            return f"{raw.decode().lower()} {self.server.inside.get(uid, '')}"

        def known(term: str) -> bool:
            """Yahoo ignores words it has no match for at all."""
            return any(term in text(uid, raw) for uid, (raw, _, _) in box.items())

        hits = [
            str(uid)
            for uid, (raw, _, _) in box.items()
            if any(all(t in text(uid, raw) for t in g if known(t)) and any(map(known, g)) for g in terms)
        ]
        return aioimaplib.Response("OK", [" ".join(hits).encode(), b"SEARCH completed"])


class FakeClient(EmailClient):
    def __init__(self, server: FakeServer) -> None:
        super().__init__(EmailServer(user_name=ME, password="fake", host="imap.example.test", port=993, use_ssl=True))
        self.server = server

    async def _connect_imap(self, *, timeout: float | None = None) -> Any:
        if self.server.down:
            raise ConnectionRefusedError
        self.server.commands.append("CONNECT")
        return FakeImap(self.server)


@pytest.fixture
def server() -> FakeServer:
    return FakeServer()


@pytest.fixture(autouse=True)
def quiet_login(monkeypatch: pytest.MonkeyPatch) -> None:
    async def nothing(*_: object) -> None:
        return None

    monkeypatch.setattr("mcp_email_server.mail_engine.connection._imap_login", nothing)
    monkeypatch.setattr("mcp_email_server.mail_engine.connection._send_imap_id", nothing)


@pytest.fixture
def allowed() -> list[str]:
    return []


@pytest.fixture
def mail(server: FakeServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, allowed: list[str]) -> MailTools:
    settings = MailEngineSettings(
        enabled=True, cache_path=str(tmp_path / "mail" / "index.sqlite3"), timezone="Pacific/Auckland"
    )
    tools = MailTools(settings)
    monkeypatch.setattr(tools, "account_names", lambda: ["yahoo"])
    tools._engines["yahoo"] = MailEngine(
        "yahoo", lambda: FakeClient(server), settings, own_addresses=[ME], allowed_senders=lambda: allowed
    )
    return tools


def run(work: Callable[[], Awaitable[Any]]) -> Any:
    async def main() -> Any:
        return await work()

    return asyncio.run(main())


def subjects(result: dict[str, Any]) -> list[str]:
    return [row["subject"] for row in result["emails"]]


PDF = ("Invoice 0042.pdf", "application/pdf", b"%PDF-fake" * 50)


def fill(server: FakeServer) -> None:
    server.add(
        build("Sarah Jones <sarah@example.test>", "Lunch on Friday?", "Are you free on Friday?", message_id="<lunch@x>")
    )
    server.add(build("Acme Billing <billing@acme.test>", "Your bill", "Amount due is attached.", files=(PDF,)))
    server.add(
        build("Shop <news@shop.test>", "Big sale", "Everything must go", List_Unsubscribe="<mailto:x@shop.test>"),
        flags="\\Seen",
    )
    server.add(
        build(
            "Zoë Brown <zoe@example.test>",
            "Holiday photos",
            "See attached",
            logo=True,
            files=(("beach.jpg", "image/jpeg", b"jpg"),),
        )
    )
    server.add(build("Bank <no-reply@bank.test>", "Statement ready", "Your invoice summary", logo=True))


# Listing, searching and filtering


def test_newest_first_with_small_rows(server: FakeServer, mail: MailTools) -> None:
    fill(server)
    result = run(lambda: mail.list_emails_metadata(page_size=2))
    assert subjects(result) == ["Statement ready", "Holiday photos"]
    assert result["total"] == 5
    assert result["next_page"] == 2
    first = result["emails"][0]
    assert first["email_id"] == "5"
    assert first["unread"] is True
    assert first["date"].endswith("+13:00")
    assert "attachments" not in first  # a logo is not an attachment
    assert "starred" not in first


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ({"attachment_type": "pdf"}, ["Your bill"]),
        ({"attachment_name": "invoice 42"}, ["Your bill"]),
        ({"attachment_type": "image"}, ["Holiday photos"]),
        ({"has_attachment": True}, ["Holiday photos", "Your bill"]),
        ({"has_attachment": False}, ["Statement ready", "Big sale", "Lunch on Friday?"]),
        ({"query": "invoices"}, ["Statement ready", "Your bill"]),
        ({"query": "acme invoice"}, ["Your bill"]),
        ({"query": "lunch OR sale"}, ["Big sale", "Lunch on Friday?"]),
        ({"query": '"must go"'}, ["Big sale"]),
        ({"query": "zoe"}, ["Holiday photos"]),
        ({"from_address": "sarah jones"}, ["Lunch on Friday?"]),
        ({"seen": False, "from_people": True}, ["Holiday photos", "Lunch on Friday?"]),
        ({"seen": True}, ["Big sale"]),
        ({"order": "asc", "page_size": 1}, ["Lunch on Friday?"]),
        ({"order": "largest", "page_size": 1}, ["Your bill"]),
        ({"since": "2026-12-01T15:30", "before": "2026-12-01T16:30"}, ["Big sale"]),
        ({"subject": "nothing like this"}, []),
    ],
)
def test_filters(server: FakeServer, mail: MailTools, filters: dict[str, Any], expected: list[str]) -> None:
    fill(server)
    assert subjects(run(lambda: mail.list_emails_metadata(**filters))) == expected


def test_filters_give_the_same_answer_once_text_is_in_memory(server: FakeServer, mail: MailTools) -> None:
    fill(server)

    async def work() -> tuple[Any, Any, int]:
        cold = await mail.list_emails_metadata(query="invoice")
        await mail.engine()._fill()
        server.commands.clear()
        mail.engine()._checked = 0
        warm = await mail.list_emails_metadata(query="invoice")
        return cold, warm, len(server.commands)

    cold, warm, commands = run(work)
    assert subjects(cold) == subjects(warm) == ["Statement ready", "Your bill"]
    assert commands == 1  # only "anything new?", because an unchanged folder is not searched twice
    assert warm["emails"][1]["matched_in"] == ["attachment"]
    assert warm["emails"][0]["preview"] == "Your invoice summary"


def test_words_inside_attachments_rank_below_direct_matches(server: FakeServer, mail: MailTools) -> None:
    fill(server)
    server.inside[4] = "sale of a boat"

    async def work() -> Any:
        await mail.list_emails_metadata()
        await mail.engine()._fill()
        return await mail.list_emails_metadata(query="sale OR nothing")

    rows = run(work)["emails"]
    assert [(row["subject"], row["matched_in"]) for row in rows] == [
        ("Big sale", ["subject"]),
        ("Holiday photos", ["attachment text"]),
    ]


def test_partial_matches_are_labelled(server: FakeServer, mail: MailTools) -> None:
    fill(server)
    result = run(lambda: mail.list_emails_metadata(query="lunch zebra"))
    assert subjects(result) == ["Lunch on Friday?"]
    assert "some of them" in result["notes"][0]


def test_search_covers_sent_but_not_trash(server: FakeServer, mail: MailTools) -> None:
    fill(server)
    server.add(build(ME, "Re: Lunch on Friday?", to="sarah@example.test"), "Sent")
    server.add(build("sarah@example.test", "Old lunch"), "Trash")

    async def work() -> tuple[Any, Any, Any]:
        return (
            await mail.list_emails_metadata(person="sarah"),
            await mail.list_emails_metadata(mailbox="bin"),
            await mail.list_emails_metadata(),
        )

    person, trash, inbox = run(work)
    assert [row["email_id"] for row in person["emails"]] == ["sent:1", "1"]
    assert subjects(trash) == ["Old lunch"]
    assert inbox["total"] == 5


def test_needs_reply(server: FakeServer, mail: MailTools) -> None:
    fill(server)
    server.add(build(ME, "Re: Lunch on Friday?", to="sarah@example.test", In_Reply_To="<lunch@x>"), "Sent")
    server.add(build("Tom <tom@example.test>", "Copied in", to="other@example.test"))
    result = run(lambda: mail.list_emails_metadata(needs_reply=True))
    assert subjects(result) == ["Holiday photos"]


def test_someone_i_wrote_to_is_a_person(server: FakeServer, mail: MailTools) -> None:
    server.add(build("Plumber <info@plumber.test>", "Your quote"))

    async def work() -> tuple[Any, Any]:
        before = await mail.list_emails_metadata(from_people=True)
        server.add(build(ME, "Leaky tap", to="info@plumber.test"), "Sent")
        mail.engine()._checked = 0
        return before, await mail.list_emails_metadata(from_people=True)

    before, after = run(work)
    assert subjects(before) == []
    assert subjects(after) == ["Your quote"]


def test_bad_input_explains_itself(server: FakeServer, mail: MailTools) -> None:
    fill(server)
    with pytest.raises(ValueError, match=r"Folders: .*inbox"):
        run(lambda: mail.list_emails_metadata(mailbox="nope"))
    with pytest.raises(ValueError, match="2026-12-21"):
        run(lambda: mail.list_emails_metadata(since="last tuesday"))


# Staying fresh


def test_repeat_calls_cost_one_round_trip_and_see_every_change(server: FakeServer, mail: MailTools) -> None:
    fill(server)
    engine = mail.engine()

    async def listing() -> tuple[list[str], list[str]]:
        engine._checked = 0
        server.commands.clear()
        result = await mail.list_emails_metadata(seen=False, page_size=50)
        return subjects(result), list(server.commands)

    async def work() -> None:
        await listing()
        assert (await listing())[1] == ["LIST-STATUS"]

        server.set_flags(5, "\\Seen")
        assert "Statement ready" not in (await listing())[0]

        server.add(build("new@example.test", "Just arrived"))
        names, commands = await listing()
        assert names[0] == "Just arrived"
        assert sum("HEADER" in command for command in commands) == 1

        del server.folders["Inbox"][1]
        assert "Lunch on Friday?" not in (await listing())[0]

    run(work)


def test_new_uidvalidity_starts_over(server: FakeServer, mail: MailTools) -> None:
    fill(server)

    async def work() -> Any:
        await mail.list_emails_metadata()
        server.validity = 8
        server.folders["Inbox"] = {}
        server.add(build("new@example.test", "Renumbered"))
        mail.engine()._checked = 0
        return await mail.list_emails_metadata()

    assert subjects(run(work)) == ["Renumbered"]


def test_index_survives_a_restart_without_bodies_on_disk(server: FakeServer, mail: MailTools, tmp_path: Path) -> None:
    fill(server)

    async def first() -> None:
        await mail.list_emails_metadata(has_attachment=True)
        await mail.engine()._fill()

    run(first)
    path = tmp_path / "mail" / "index.sqlite3"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert b"Are you free on Friday" not in path.read_bytes()

    server.commands.clear()
    mail._engines["yahoo"] = MailEngine("yahoo", lambda: FakeClient(server), mail.settings, own_addresses=[ME])
    assert subjects(run(lambda: mail.list_emails_metadata(attachment_type="pdf"))) == ["Your bill"]
    assert not [c for c in server.commands if "BODYSTRUCTURE" in c or "HEADER" in c]


def test_dead_connection_is_reopened_once(server: FakeServer, mail: MailTools, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mail._attachments, "expect", lambda *_: None)  # counted elsewhere
    fill(server)

    async def work() -> Any:
        await mail.list_emails_metadata()
        mail.engine()._checked = 0
        server.hang_up_next = True
        server.commands.clear()
        return await mail.list_emails_metadata()

    assert run(work)["total"] == 5
    assert server.commands.count("CONNECT") == 1


def test_mail_server_down_serves_the_index_and_says_so(server: FakeServer, mail: MailTools) -> None:
    fill(server)

    async def work() -> Any:
        await mail.list_emails_metadata()
        mail.engine()._checked = 0
        server.down = True
        return await mail.list_emails_metadata()

    result = run(work)
    assert result["total"] == 5
    assert "Could not check for new mail" in result["notes"][0]


def test_mail_server_down_from_the_start_is_an_error(server: FakeServer, mail: MailTools) -> None:
    server.down = True
    with pytest.raises(MailUnavailableError, match="connection failed"):
        run(lambda: mail.list_emails_metadata())


def test_dead_grant_reaches_the_client(server: FakeServer, mail: MailTools, monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(*_: object) -> None:
        raise ImapReconnectRequiredError("reconnect Yahoo at /yahoo/connect")

    monkeypatch.setattr("mcp_email_server.mail_engine.connection._imap_login", refuse)
    with pytest.raises(ImapReconnectRequiredError, match="/yahoo/connect"):
        run(lambda: mail.list_emails_metadata())


def test_sender_allowlist_applies_everywhere(server: FakeServer, mail: MailTools, allowed: list[str]) -> None:
    fill(server)
    allowed.append("*@example.test")

    async def work() -> tuple[Any, Any]:
        return await mail.list_emails_metadata(), await mail.get_emails_content(["1", "2"])

    listing, content = run(work)
    assert subjects(listing) == ["Holiday photos", "Lunch on Friday?"]
    assert content["not_found"] == ["2"]


def test_background_loop_builds_the_index_and_survives_an_outage(server: FakeServer, mail: MailTools) -> None:
    fill(server)
    engine = mail.engine()

    async def work() -> None:
        task = asyncio.create_task(engine.run_forever())
        for _ in range(100):
            await asyncio.sleep(0.01)
            if engine.folders and all(m.text is not None for f in engine.folders.values() for m in f.mails.values()):
                break
        assert engine.folders["Inbox"].mails[2].files[0].name == "Invoice 0042.pdf"
        server.down = True
        engine._wake.set()
        await asyncio.sleep(0.05)
        assert not task.done()
        task.cancel()

    run(work)


# Reading


def test_batch_read_is_one_fetch(server: FakeServer, mail: MailTools, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mail._attachments, "expect", lambda *_: None)  # counted elsewhere
    fill(server)

    async def work() -> tuple[Any, list[str]]:
        await mail.list_emails_metadata(has_attachment=True)
        server.commands.clear()
        return await mail.get_emails_content(["1", "2", "3", "99"]), list(server.commands)

    result, commands = run(work)
    assert [row["body"] for row in result["emails"]] == [
        "Are you free on Friday?",
        "Amount due is attached.",
        "Everything must go",
    ]
    assert result["not_found"] == ["99"]
    assert sum("BODY.PEEK[]" in command for command in commands) == 1
    assert "CONNECT" not in commands


def test_large_message_is_read_without_its_attachment(server: FakeServer, mail: MailTools) -> None:
    big = ("Häuser plan.pdf", "application/pdf", b"x" * 400_000)
    server.add(build("Anna <anna@example.test>", "Plans", "Here are the plans", files=(big,)))

    async def work() -> tuple[Any, int]:
        result = await mail.get_emails_content(["1"])
        return result, mail.engine()._raw_bytes

    result, cached = run(work)
    row = result["emails"][0]
    assert row["body"] == "Here are the plans"
    assert row["attachments"][0]["name"] == "Häuser plan.pdf"
    assert cached < 10_000
    assert not any("BODY.PEEK[]" in command for command in server.commands)


def test_long_bodies_page(server: FakeServer, mail: MailTools) -> None:
    server.add(build("a@example.test", "Long", "word " * 50))

    async def work() -> tuple[Any, Any]:
        first = await mail.get_emails_content(["1"], max_body_length=100)
        rest = await mail.get_emails_content(["1"], body_offset=first["emails"][0]["next_body_offset"])
        return first["emails"][0], rest["emails"][0]

    first, rest = run(work)
    assert (first["body"] + rest["body"]).split() == ["word"] * 50
    assert "next_body_offset" not in rest


def test_thread_includes_my_reply_and_drops_quotes(server: FakeServer, mail: MailTools) -> None:
    fill(server)
    reply = "Yes, noon works.\n\nOn Tue, 1 Dec 2026, Sarah wrote:\n> Are you free on Friday?"
    server.add(build(ME, "Re: Lunch on Friday?", reply, to="sarah@example.test", In_Reply_To="<lunch@x>"), "Sent")
    result = run(lambda: mail.get_email_thread("1"))
    assert sorted(row["body"] for row in result["emails"]) == ["Are you free on Friday?", "Yes, noon works."]
    assert [row["email_id"] for row in result["emails"] if row.get("from_me")] == ["sent:1"]


def test_overview(server: FakeServer, mail: MailTools) -> None:
    fill(server)
    result = run(lambda: mail.list_mailboxes())
    assert {"name": "inbox", "total": 5, "unread": 4} in result["folders"]
    assert result["unread_from_people"] == 2


# Drafts


@pytest.fixture
def drafting(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    """The real settings and permission checks, for an account with no SMTP."""
    for name, value in {
        "ACCOUNT_NAME": "yahoo",
        "EMAIL_ADDRESS": "me@example.test",
        "PASSWORD": "fake",
        "IMAP_HOST": "imap.example.test",
        "ALLOWED_MUTATIONS": "draft",
        "ALLOWED_RECIPIENTS": "*",
    }.items():
        monkeypatch.setenv(f"MCP_EMAIL_SERVER_{name}", value)
    get_settings(reload=True)
    yield monkeypatch
    clear_settings_cache()


def test_draft_reply(server: FakeServer, mail: MailTools, drafting: pytest.MonkeyPatch) -> None:
    fill(server)

    async def work() -> Any:
        await mail.list_emails_metadata()
        await mail.engine()._fill()
        mail.engine()._report_ready()
        server.commands.clear()
        result = await mail.draft_reply("1", "Yes!")
        used = list(server.commands)
        return result, used, await mail.list_emails_metadata(mailbox="drafts")

    result, used, drafts = run(work)
    assert used == ["CAPABILITY", "APPEND"]  # no new connection, no folder opened
    raw, _, flags = server.folders["Draft"][1]
    message = message_from_bytes(raw, policy=policy.default)
    assert flags == "\\Draft"
    assert message["To"] == "sarah@example.test"
    assert message["Subject"] == "Re: Lunch on Friday?"
    assert message["In-Reply-To"] == message["References"] == "<lunch@x>"
    body = message.get_body()
    assert body is not None
    text = body.get_content()
    assert text.startswith("Yes!")
    assert "> Are you free on Friday?" in text
    assert result["status"] == "saved in Drafts, not sent"
    assert result["email_id"] == "drafts:1"
    assert subjects(drafts) == ["Re: Lunch on Friday?"]


@pytest.mark.parametrize(
    ("setting", "error"),
    [("ALLOWED_RECIPIENTS", RecipientPolicyDeniedError), ("ALLOWED_MUTATIONS", PermissionError)],
)
def test_draft_needs_permission(
    server: FakeServer, mail: MailTools, drafting: pytest.MonkeyPatch, setting: str, error: type[Exception]
) -> None:
    fill(server)
    drafting.setenv(f"MCP_EMAIL_SERVER_{setting}", "")
    get_settings(reload=True)
    with pytest.raises(error):
        run(lambda: mail.draft_reply("1", "Yes!"))
    assert "APPEND" not in server.commands


@pytest.mark.parametrize(
    ("trouble", "status", "saved"),
    [
        ("dead connection", "saved in Drafts, not sent", 1),
        ("lost", "unknown, check Drafts before trying again", 1),
        ("NO", "not saved: failed", 0),
    ],
)
def test_draft_is_never_saved_twice(
    server: FakeServer, mail: MailTools, drafting: pytest.MonkeyPatch, trouble: str, status: str, saved: int
) -> None:
    fill(server)

    async def work() -> Any:
        await mail.list_emails_metadata()
        await mail.engine()._fill()
        if trouble == "dead connection":
            server.hang_up_next = True
        else:
            server.append_reply = trouble
        return await mail.save_draft("Hi", "Hello", recipients=["sarah@example.test"])

    assert run(work)["status"] == status
    assert len(server.folders["Draft"]) == saved
    assert server.commands.count("APPEND") == 1


def test_reply_recipients() -> None:
    mail = Mail(
        "Inbox", 1, 0, 0, sender="A <a@x.test>", to=[f"Me <{ME}>", "b@x.test"], cc=["c@x.test"], reply_to="desk@x.test"
    )
    assert reply_recipients(mail, {ME}, reply_all=False) == (["desk@x.test"], [])
    assert reply_recipients(mail, {ME}, reply_all=True) == (["desk@x.test"], ["b@x.test", "c@x.test"])
    mine = Mail("Sent", 1, 0, 0, sender=ME, to=["b@x.test"])
    assert reply_recipients(mine, {ME}, reply_all=False) == (["b@x.test"], [])


# Catalog and server wiring


@pytest.mark.parametrize("drafts", [False, True])
def test_catalog(mail: MailTools, drafts: bool) -> None:
    mcp = FastMCP("test")
    for name in ("list_emails_metadata", "list_email_tags", "save_draft"):
        mcp.add_tool(lambda: "old", name=name)
    mail.register(mcp, drafts=drafts)
    listed = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
    reads = {"list_emails_metadata", "get_emails_content", "get_email_thread", "get_attachment", "list_mailboxes"}
    assert set(listed) == reads | ({"save_draft", "draft_reply"} if drafts else set())
    assert all(listed[name].annotations.readOnlyHint for name in reads)
    assert all("account_name" not in tool.inputSchema.get("required", []) for tool in listed.values())


def test_configure_only_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    mcp = FastMCP("test")
    assert remote_server.configure_mail_engine(mcp, MailEngineSettings(enabled=False), set()) is None
    assert mcp.settings.stateless_http is False
    assert remote_server.configure_mail_engine(mcp, MailEngineSettings(enabled=True), {"draft"}) is not None
    assert mcp.settings.stateless_http is True
    assert "draft_reply" in {tool.name for tool in asyncio.run(mcp.list_tools())}


def test_tool_call_over_http_needs_no_session(
    server: FakeServer, mail: MailTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ChatGPT's first request is a bare tools/call. It must work, and only with a token from an OpenAI address."""
    fill(server)
    monkeypatch.setattr(remote_server, "MailTools", lambda _settings: mail)
    mcp = FastMCP("test", transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
    remote_server.configure_mail_engine(mcp, MailEngineSettings(enabled=True), set())
    ranges = OpenAIRanges("https://ranges.test", fetch=lambda _url: auth.RANGES)
    assert asyncio.run(ranges.refresh())
    app = remote_server.RequestTimer(remote_server.build_app(mcp, auth.make_settings(), ranges))
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "list_emails_metadata", "arguments": {"account_name": "guess", "attachment_type": "pdf"}},
    }
    with TestClient(app, base_url=auth.PUBLIC_URL, client=(auth.PROXY_IP, 50000), follow_redirects=False) as http:
        token = auth.full_login(http)["access_token"]
        headers = {**auth.MCP_HEADERS, "Authorization": f"Bearer {token}"}
        good = http.post("/mcp", json=call, headers={**headers, **auth.via(auth.OPENAI_IP)})
        assert good.status_code == 200, good.text
        assert subjects(good.json()["result"]["structuredContent"]) == ["Your bill"]
        assert http.post("/mcp", json=call, headers={**headers, **auth.via(auth.STRANGER_IP)}).status_code == 403
        anonymous = {**auth.MCP_HEADERS, **auth.via(auth.OPENAI_IP)}
        assert http.post("/mcp", json=call, headers=anonymous).status_code == 401


def test_logs_hold_no_mail_content(server: FakeServer, mail: MailTools) -> None:
    from loguru import logger

    fill(server)
    lines: list[str] = []
    sink = logger.add(lines.append, level="DEBUG")
    try:
        run(lambda: mail.list_emails_metadata(query="secretword sarah"))
    finally:
        logger.remove(sink)
    text = "".join(lines)
    assert "tool=list_emails_metadata account=yahoo status=ok" in text
    assert not re.search(r"secretword|sarah|lunch|@", text, re.IGNORECASE)


# Small pieces


def test_structure_with_literal_and_encoded_names() -> None:
    line = b'1 FETCH (UID 3 BODYSTRUCTURE (("TEXT" "PLAIN" ("CHARSET" "utf-8") NIL NIL "7BIT" 5 1 NIL NIL NIL NIL)("APPLICATION" "PDF" ("NAME" {7}'
    tail = b') NIL NIL "BASE64" 400 NIL ("ATTACHMENT" ("FILENAME*0*" "utf-8\'\'H%C3%A4u" "FILENAME*1" "ser.pdf")) NIL NIL) "MIXED" NIL NIL NIL))'
    row = next(fetch_rows([line, bytearray(b'a"b.pdf'), tail]))
    value = row[b"BODYSTRUCTURE"]
    assert isinstance(value, Nested)
    root = parse_structure(value)
    text, pdf = root.walk()
    assert (text.section, pdf.section) == ("1", "2")
    assert pdf.name == "Häuser.pdf"
    assert pdf.decoded_size == 300
    assert body_sections(root) == ["1"]


def test_unreadable_rows_are_skipped() -> None:
    assert next(fetch_rows([b"1 FETCH (UID 3 BODYSTRUCTURE ((", b"2 FETCH (UID 4 FLAGS (\\Seen))"]))[b"UID"] == b"4"


def test_rebuild_keeps_headers_and_text() -> None:
    raw = build("a@example.test", "Hi", "Text here", files=(PDF,))
    root = parse_structure(Nested(structure_of(raw)))
    rebuilt = rebuild(raw.partition(b"\r\n\r\n")[0], root, {"1": b"Text here"})
    data = FakeClient(FakeServer())._parse_email_data(rebuilt, "1")
    assert data["subject"] == "Hi"
    assert data["body"].strip() == "Text here"
    assert data["attachments"] == ["Invoice 0042.pdf"]


def test_text_helpers() -> None:
    assert uid_set([5, 1, 2, 3, 9]) == "1:3,5,9"
    assert query_groups('tower invoices OR "credit note"') == [["tower", "invoice"], ["credit note"]]
    assert tidy("Hi\u200c\u00ad  there\n\n\n\nhttps://x.test/" + "a" * 90) == "Hi there\n\nhttps://x.test/..."
    assert tidy("https://x.test/" + "a" * 90, keep_links=True).endswith("a" * 90)
    assert new_text("Sure\n\n> old") == "Sure"
    assert new_text("> only a quote") == "> only a quote"


@pytest.mark.parametrize(
    "junk", ["\n \t" * 60_000, " " * 200_000, "https://" * 30_000, "> " * 60_000, "on " * 60_000, "\u200c\n" * 60_000]
)
def test_hostile_text_is_cleaned_quickly(junk: str) -> None:
    started = time.perf_counter()
    new_text(tidy(f"start {junk} end {junk}"))
    assert time.perf_counter() - started < 1
