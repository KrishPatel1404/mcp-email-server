"""Temporary: does a file inside a tool result reach ChatGPT? Made-up files only, never mail.

``MCP_MAIL_ENGINE_FILE_TEST=1`` adds the ``get_test_file`` tool. Remove this once the test is done (``TODO.md``, section 4).
"""

from __future__ import annotations

import base64
import hashlib
import io
import random
import zipfile
from functools import cache
from typing import Annotated, Literal

from mcp.types import BlobResourceContents, CallToolResult, EmbeddedResource, TextContent
from pydantic import AnyUrl, Field

PIECE_BYTES = 256 * 1024
BIG_BYTES = 3 * 1024 * 1024
SECRET_WORD = "tangerine-47"  # noqa: S105 - only readable by opening the file

Kind = Literal["pdf", "word", "excel", "zip", "big_pdf"]
_OFFICE = "application/vnd.openxmlformats-officedocument"
FILES: dict[str, tuple[str, str]] = {
    "pdf": ("test-invoice.pdf", "application/pdf"),
    "word": ("test-letter.docx", f"{_OFFICE}.wordprocessingml.document"),
    "excel": ("test-budget.xlsx", f"{_OFFICE}.spreadsheetml.sheet"),
    "zip": ("test-bundle.zip", "application/zip"),
    "big_pdf": ("test-big.pdf", "application/pdf"),
}


def _pdf(text: str, padding: int = 0) -> bytes:
    stream = f"BT /F1 18 Tf 72 720 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    if padding:  # doesn't compress, like a scan
        noise = random.Random(47).randbytes(padding)  # noqa: S311 - the same bytes every time, not a secret
        objects.append(b"<< /Length %d >>\nstream\n%s\nendstream" % (len(noise), noise))
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for number, item in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, item)
    start = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, start)
    return bytes(out)


def _zip(entries: dict[str, str | bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            archive.writestr(zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0)), content)  # a fixed date keeps the hash fixed
    return buffer.getvalue()


def _office(main: str, main_type: str, parts: dict[str, str]) -> bytes:
    xml = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    package = "http://schemas.openxmlformats.org/package/2006"
    office = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    sheet = f'<Override PartName="/xl/worksheets/sheet1.xml" ContentType="{_OFFICE}.spreadsheetml.worksheet+xml"/>'
    entries = {
        "[Content_Types].xml": f'<Types xmlns="{package}/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        f'<Override PartName="/{main}" ContentType="{main_type}"/>{sheet if main.startswith("xl/") else ""}</Types>',
        "_rels/.rels": f'<Relationships xmlns="{package}/relationships">'
        f'<Relationship Id="rId1" Type="{office}/officeDocument" Target="{main}"/></Relationships>',
        **parts,
    }
    return _zip({name: xml + content for name, content in entries.items()})


def _word() -> bytes:
    space = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    lines = ("Test letter", "This is a made-up Word file.", f"The secret word is {SECRET_WORD}.")
    body = "".join(f"<w:p><w:r><w:t>{line}</w:t></w:r></w:p>" for line in lines)
    return _office(
        "word/document.xml",
        f"{_OFFICE}.wordprocessingml.document.main+xml",
        {"word/document.xml": f'<w:document xmlns:w="{space}"><w:body>{body}</w:body></w:document>'},
    )


def _excel() -> bytes:
    space = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    office = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    package = "http://schemas.openxmlformats.org/package/2006/relationships"
    rows = (("Item", "Cost"), ("Apples", 12), ("Pears", 30), (SECRET_WORD, 5))

    def cell(value: str | int) -> str:
        return f"<c><v>{value}</v></c>" if isinstance(value, int) else f'<c t="inlineStr"><is><t>{value}</t></is></c>'

    data = "".join(f"<row>{''.join(map(cell, row))}</row>" for row in rows)
    return _office(
        "xl/workbook.xml",
        f"{_OFFICE}.spreadsheetml.sheet.main+xml",
        {
            "xl/workbook.xml": f'<workbook xmlns="{space}" xmlns:r="{office}"><sheets>'
            '<sheet name="Budget" sheetId="1" r:id="rId1"/></sheets></workbook>',
            "xl/_rels/workbook.xml.rels": f'<Relationships xmlns="{package}">'
            f'<Relationship Id="rId1" Type="{office}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>',
            "xl/worksheets/sheet1.xml": f'<worksheet xmlns="{space}"><sheetData>{data}</sheetData></worksheet>',
        },
    )


@cache
def made_up_file(kind: str) -> bytes:
    text = f"Made-up invoice. Total 47.00. The secret word is {SECRET_WORD}."
    if kind == "pdf":
        return _pdf(text)
    if kind == "big_pdf":
        return _pdf(text, BIG_BYTES)
    if kind == "word":
        return _word()
    if kind == "excel":
        return _excel()
    return _zip({"readme.txt": f"The secret word is {SECRET_WORD}.\n", "invoice.pdf": _pdf(text)})


async def get_test_file(
    kind: Annotated[Kind, Field(description="Which made-up file to return.")],
    offset: Annotated[int, Field(ge=0, description="Where to continue, from next_offset. 0 for the first piece.")] = 0,
) -> CallToolResult:
    """Return a made-up test file as an attached file. Not from the user's mail. A big file comes in pieces: call again
    with next_offset until there is none, then join the pieces in order. Compare the SHA-256 of the result."""
    name, mime = FILES[kind]
    content = made_up_file(kind)
    if offset >= len(content):
        raise ValueError(f"offset must be below {len(content)}")
    piece = content[offset : offset + PIECE_BYTES]
    after = offset + len(piece)
    whole = len(content) <= PIECE_BYTES
    facts = [f"file={name}", f"size={len(content)}", f"sha256={hashlib.sha256(content).hexdigest()}"]
    if not whole:
        name = f"{name}.part{offset // PIECE_BYTES + 1:02d}"
        facts += [f"piece={name}", f"offset={offset}", f"bytes={len(piece)}"]
        facts.append(f"next_offset={after}" if after < len(content) else "last piece")
    blob = BlobResourceContents(
        uri=AnyUrl(f"attachment://test/{name}"),
        mimeType=mime if whole else "application/octet-stream",
        blob=base64.b64encode(piece).decode(),
    )
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(facts)), EmbeddedResource(type="resource", resource=blob)]
    )
