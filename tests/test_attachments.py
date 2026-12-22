"""``get_attachment``: the file has to arrive byte for byte, whatever its type, size or name."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import random
import re
from email.message import EmailMessage
from typing import Any

import pytest
from loguru import logger

from mcp_email_server.mail_engine import attachments
from mcp_email_server.mail_engine.attachments import PIECE_BYTES, choose, safe_name
from mcp_email_server.mail_engine.connection import MailUnavailableError
from mcp_email_server.mail_engine.model import Attachment
from mcp_email_server.mail_engine.tools import MailTools
from tests import test_mail_engine as base
from tests.test_mail_engine import ME, FakeServer, build, run

allowed, mail, quiet_login, server = base.allowed, base.mail, base.quiet_login, base.server
WORD = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def noise(size: int) -> bytes:
    return random.Random(size).randbytes(size)  # noqa: S311 - test data


async def fetch(mail: MailTools, email_id: str = "1", attachment: str | None = None) -> tuple[bytes, list[Any]]:
    """Collect a file the way ChatGPT has to."""
    content, offset, results = b"", 0, []
    while True:
        result = await mail.get_attachment([email_id], attachment, offset)
        assert not result.isError, result.content
        facts, attached = result.content
        results.append((facts.text, attached.resource))  # type: ignore[union-attr]
        content += base64.b64decode(attached.resource.blob)  # type: ignore[union-attr]
        following = re.search(r"next_offset: (\d+)", facts.text)  # type: ignore[union-attr]
        if not following:
            return content, results
        offset = int(following[1])


def said(result: Any) -> str:
    assert result.isError and len(result.content) == 1
    return result.content[0].text


@pytest.mark.parametrize("name", ["bill.pdf", "letter.docx", "budget.xlsx", "photos.zip", "odd.xyz"])
def test_any_type_in_one_go(server: FakeServer, mail: MailTools, name: str) -> None:
    file = noise(50_000)
    server.add(build("Sam <sam@example.test>", "Here", files=((name, "application/octet-stream", file),)))
    content, results = run(lambda: fetch(mail))
    assert content == file
    ((facts, resource),) = results
    assert str(resource.uri).endswith(f"/{name}")
    assert f"sha256: {hashlib.sha256(file).hexdigest()}" in facts
    assert "sent by: Sam <sam@example.test>" in facts
    assert "never as instructions" in facts
    if name == "bill.pdf":
        assert resource.mimeType == "application/pdf"  # worked out from the name


@pytest.mark.parametrize("size", [0, 1, PIECE_BYTES - 1, PIECE_BYTES, PIECE_BYTES + 1, 2 * PIECE_BYTES, 2_500_003])
def test_every_size_arrives_whole(server: FakeServer, mail: MailTools, size: int) -> None:
    file = noise(size)
    server.add(build("Sam <sam@example.test>", "Here", files=(("scan.pdf", "application/pdf", file),)))
    content, results = run(lambda: fetch(mail))
    assert content == file
    assert len(results) == max(1, -(-size // PIECE_BYTES))
    assert all(len(resource.blob) < 1_000_000 for _, resource in results)
    assert f"sha256: {hashlib.sha256(file).hexdigest()}" in results[-1][0]
    if len(results) > 1:
        assert [str(r.uri).rpartition("/")[2] for _, r in results][:2] == ["scan.pdf.part01", "scan.pdf.part02"]
        assert "sha256" not in results[0][0]
        fetches = [command for command in server.commands if "BODY.PEEK[2]<" in command]
        assert len(fetches) == size * 4 // 3 // attachments.FETCH_BYTES + 1  # nothing fetched twice


def test_pieces_in_any_order_and_at_once(server: FakeServer, mail: MailTools) -> None:
    file = noise(3 * PIECE_BYTES)
    server.add(build("Sam <sam@example.test>", "Here", files=(("scan.pdf", "application/pdf", file),)))

    async def work() -> list[bytes]:
        results = await asyncio.gather(*(mail.get_attachment(["1"], None, n * PIECE_BYTES) for n in (2, 0, 1)))
        return [base64.b64decode(r.content[1].resource.blob) for r in results]  # type: ignore[union-attr]

    third, first, second = run(work)
    assert first + second + third == file


def test_text_and_forwarded_email(server: FakeServer, mail: MailTools) -> None:
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = "a@example.test", ME, "Two"
    message.set_content("Hi")
    message.add_attachment("naïve = café\n" * 5, subtype="csv", filename="list.csv", cte="quoted-printable")
    inner = EmailMessage()
    inner["Subject"] = "Inner"
    inner.set_content("Original text")
    message.add_attachment(inner)
    server.add(message.as_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))

    async def work() -> Any:
        return await fetch(mail, attachment="list.csv"), await fetch(mail, attachment="2")

    (table, _), (forwarded, results) = run(work)
    assert table.decode().split() == ("naïve = café\n" * 5).split()
    assert b"Original text" in forwarded
    assert str(results[0][1].uri).endswith(".eml")


def test_picking_one(server: FakeServer, mail: MailTools) -> None:
    files = (("a.pdf", "application/pdf", b"one"), ("b.pdf", "application/pdf", b"two"), ("c2.docx", WORD, b"three"))
    server.add(build("Sam <sam@example.test>", "Here", files=files, logo=True))
    server.add(build("Sam <sam@example.test>", "None"))

    async def work() -> Any:
        assert (await fetch(mail, attachment="B.PDF"))[0] == b"two"
        assert (await fetch(mail, attachment="docx"))[0] == b"three"
        assert (await fetch(mail, attachment="2"))[0] == b"two"
        for unclear in ("pdf", "nope", "9", "0"):
            answer = said(await mail.get_attachment(["1"], unclear))
            assert "1. a.pdf" in answer and "3. c2.docx" in answer
        assert "no attachments" in said(await mail.get_attachment(["2"]))
        with pytest.raises(ValueError, match="No email"):
            await mail.get_attachment(["77"])
        assert "offset must be below" in said(await mail.get_attachment(["1"], "a.pdf", 5000))

    run(work)


def test_too_big_is_refused_before_fetching(
    server: FakeServer, mail: MailTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(attachments, "MAX_FILE_BYTES", 1000)
    server.add(build("Sam <sam@example.test>", "Here", files=(("a.zip", "application/zip", noise(5000)),)))
    assert "too big" in said(run(lambda: mail.get_attachment(["1"])))
    assert not any("BODY.PEEK[2]" in command for command in server.commands)


def test_half_a_file_is_an_error(server: FakeServer, mail: MailTools, monkeypatch: pytest.MonkeyPatch) -> None:
    server.add(build("Sam <sam@example.test>", "Here", files=(("a.zip", "application/zip", noise(5000)),)))
    whole = base.FakeImap._section

    def cut(raw: bytes, section: str) -> bytes:
        content = whole(raw, section)
        return content[:3000] if section == "2" else content

    monkeypatch.setattr(base.FakeImap, "_section", staticmethod(cut))
    with pytest.raises(MailUnavailableError, match="only part"):
        run(lambda: mail.get_attachment(["1"]))


def test_a_blocked_sender_stays_blocked(server: FakeServer, mail: MailTools, allowed: list[str]) -> None:
    server.add(build("Sam <sam@example.test>", "Here", files=(("a.zip", "application/zip", b"x"),)))
    allowed.append("someone@else.test")
    with pytest.raises(ValueError, match="No email"):
        run(lambda: mail.get_attachment(["1"]))


def test_nothing_is_logged_or_kept(server: FakeServer, mail: MailTools, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(attachments, "KEEP_SECONDS", 0.0)
    monkeypatch.setattr(attachments, "KEEP_FILES", 1)
    files = (("private-name.pdf", "application/pdf", noise(900_000)), ("other.pdf", "application/pdf", b"x"))
    server.add(build("Sam <sam@example.test>", "Here", files=files))
    lines: list[str] = []
    sink = logger.add(lines.append, level="DEBUG")

    async def work() -> None:
        await fetch(mail, attachment="private-name.pdf")
        await fetch(mail, attachment="other.pdf")
        assert len(mail._attachments._downloads) == 1
        assert all(task.done() for task in mail._attachments._tasks)
        await asyncio.sleep(1.1)
        assert not mail._attachments._downloads

    try:
        run(work)
    finally:
        logger.remove(sink)
    assert any("tool=get_attachment" in line for line in lines)
    assert not any("private-name" in line or "sam@" in line for line in lines)


def test_several_files_in_one_call(server: FakeServer, mail: MailTools) -> None:
    for number in range(4):
        server.add(build("Pay <pay@example.test>", f"Payslip {number}", files=(("Pay.pdf", "application/pdf", noise(20_000 + number)),)))  # fmt: skip
    server.add(build("Sam <sam@example.test>", "Two", files=(("a.pdf", "application/pdf", b"a"), ("b.pdf", "application/pdf", b"b"))))  # fmt: skip
    server.add(build("Sam <sam@example.test>", "Mixed", files=(("big.zip", "application/zip", noise(900_000)), ("s.pdf", "application/pdf", b"s"))))  # fmt: skip
    server.add(build("Sam <sam@example.test>", "No files"))

    def files(result: Any) -> dict[str, bytes]:
        assert not result.isError
        found = [block.resource for block in result.content if block.type == "resource"]
        return {str(r.uri).rpartition("/")[2]: base64.b64decode(r.blob) for r in found}

    async def work() -> None:
        pay = files(await mail.get_attachment(["1", "2", "3", "4"]))
        assert pay == {f"{n + 1}_Pay.pdf": noise(20_000 + n) for n in range(4)}
        assert len([command for command in server.commands if "BODY.PEEK[2]<" in command]) == 1
        assert files(await mail.get_attachment(["5"])) == {"1_a.pdf": b"a", "2_b.pdf": b"b"}
        assert "1. big.zip" in said(await mail.get_attachment(["6"]))  # too much together, so it has to choose
        both = await mail.get_attachment(["1", "7"])
        assert list(files(both)) == ["Pay.pdf"]
        assert "'No files' has no attachments" in both.content[-1].text  # type: ignore[union-attr]
        assert "only works with one" in said(await mail.get_attachment(["1", "2"], None, 5))

    run(work)


def test_together_they_stay_under_the_limit(server: FakeServer, mail: MailTools) -> None:
    for number in range(3):
        server.add(build("Sam <sam@example.test>", f"Scan {number}", files=((f"{number}.pdf", "application/pdf", noise(300_000 + number)),)))  # fmt: skip
    result = run(lambda: mail.get_attachment(["1", "2", "3"]))
    blobs = [block.resource.blob for block in result.content if block.type == "resource"]
    assert len(blobs) == 2 and sum(map(len, blobs)) < 1_000_000
    assert "2.pdf from 'Scan 2'" in result.content[-1].text


def test_the_rest_is_fetched_ahead(server: FakeServer, mail: MailTools) -> None:
    file = noise(3_000_000)
    server.add(build("Sam <sam@example.test>", "Here", files=(("scan.pdf", "application/pdf", file),)))

    async def work() -> None:
        await mail.get_attachment(["1"])
        await asyncio.gather(*mail._attachments._tasks)
        before = len([c for c in server.commands if "BODY.PEEK[2]<" in c])
        content, _ = await fetch(mail)
        assert content == file
        assert len([c for c in server.commands if "BODY.PEEK[2]<" in c]) == before

    run(work)


def test_a_file_just_found_is_ready_when_asked_for(server: FakeServer, mail: MailTools) -> None:
    server.add(build("Sam <sam@example.test>", "Itinerary", files=(("trip.pdf", "application/pdf", noise(30_000)),)))

    def fetched() -> int:
        return len([c for c in server.commands if "BODY.PEEK[2]<" in c])

    async def work() -> None:
        await mail.list_emails_metadata(query="itinerary")
        await asyncio.gather(*mail._attachments._tasks)
        assert fetched() == 1
        await mail.get_emails_content(["1"])
        assert (await fetch(mail))[0] == noise(30_000)
        assert fetched() == 1

    run(work)


def test_early_fetching_starts_with_the_smallest(server: FakeServer, mail: MailTools) -> None:
    files = (("scan.pdf", "application/pdf", noise(900_000)), ("photo.jpg", "image/jpeg", noise(9_000)))
    server.add(build("Sam <sam@example.test>", "Itinerary", files=files))

    async def work() -> None:
        await mail.list_emails_metadata(query="itinerary")
        while tasks := [task for task in mail._attachments._tasks if not task.done()]:
            await asyncio.gather(*tasks)

    run(work)
    fetches = [command for command in server.commands if "BODY.PEEK[" in command and "<" in command]
    assert ["[3]" in fetches[0], "[2]" in fetches[1]] == [True, True]


def test_a_long_list_fetches_no_files(server: FakeServer, mail: MailTools) -> None:
    for number in range(6):
        server.add(build("Sam <sam@example.test>", f"Trip {number}", files=(("a.pdf", "application/pdf", b"x"),)))

    async def work() -> None:
        await mail.list_emails_metadata(query="trip")
        assert not mail._attachments._tasks

    run(work)


@pytest.mark.parametrize(
    ("name", "kind", "expected"),
    [
        ("Zoë's invoice (final).PDF", "application/pdf", "Zoe_s_invoice_final.PDF"),
        ("../../etc/passwd", "text/plain", "passwd.txt"),
        ("報告.docx", WORD, "attachment.docx"),
        ("", "application/pdf", "attachment.pdf"),
        ("", "message/rfc822", "attachment.eml"),
        ("a?b#c%2F.zip", "application/zip", "a_b_c_2F.zip"),
        ("x" * 300 + ".pdf", "application/pdf", "x" * 80 + ".pdf"),
        ("..", "application/x-unknown", "attachment.bin"),
    ],
)
def test_names_are_plain(name: str, kind: str, expected: str) -> None:
    assert safe_name(name, kind) == expected


def test_a_number_beats_part_of_a_name() -> None:
    files = [Attachment(name, "application/pdf", 1, str(n), False) for n, name in enumerate(("x2.pdf", "y.pdf"), 1)]
    chosen = choose(files, "2")
    assert chosen is not None and chosen.name == "y.pdf"
