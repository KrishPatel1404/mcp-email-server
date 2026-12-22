"""The temporary ``get_test_file`` tool: made-up files that ChatGPT has to receive byte for byte."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import re
import zipfile
from typing import Any

import pytest
from mcp.server.fastmcp import FastMCP

from mcp_email_server.mail_engine.file_test import FILES, SECRET_WORD, get_test_file
from mcp_email_server.mail_engine.settings import MailEngineSettings
from mcp_email_server.mail_engine.tools import ENGINE_TOOLS, MailTools
from mcp_email_server.remote_auth.server import lock_to_inbox


def fetch(kind: Any) -> tuple[bytes, str, list[int]]:
    """Read a file the way ChatGPT has to: piece by piece."""
    content, offset, sizes = b"", 0, []
    while True:
        text, attached = asyncio.run(get_test_file(kind, offset)).content
        piece = base64.b64decode(attached.resource.blob)  # type: ignore[union-attr]
        content += piece
        sizes.append(len(attached.resource.blob))  # type: ignore[union-attr]
        following = re.search(r"next_offset=(\d+)", text.text)  # type: ignore[union-attr]
        if not following:
            return content, text.text, sizes  # type: ignore[union-attr]
        offset = int(following[1])


@pytest.mark.parametrize("kind", FILES)
def test_arrives_whole(kind: str) -> None:
    content, facts, sizes = fetch(kind)
    assert f"sha256={hashlib.sha256(content).hexdigest()}" in facts
    assert f"size={len(content)}" in facts
    assert max(sizes) < 1_000_000
    assert len(sizes) == (13 if kind == "big_pdf" else 1)
    assert content.startswith(b"%PDF-" if "pdf" in kind else b"PK")
    if "pdf" not in kind:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            assert archive.testzip() is None
            assert any(SECRET_WORD.encode() in archive.read(name) for name in archive.namelist())


def test_past_the_end() -> None:
    with pytest.raises(ValueError, match="offset"):
        asyncio.run(get_test_file("pdf", 10**9))


@pytest.mark.parametrize("on", [False, True])
def test_only_there_when_asked_for(on: bool) -> None:
    mcp = FastMCP("test")
    tools = MailTools(MailEngineSettings(enabled=True, file_test=on))
    tools.register(mcp, drafts=False)
    names = {tool.name for tool in asyncio.run(mcp.list_tools())}
    assert ("get_test_file" in names) is on
    lock_to_inbox(mcp, tools)
    kept = {tool.name for tool in asyncio.run(mcp.list_tools())}
    assert kept - ENGINE_TOOLS == ({"get_test_file"} if on else set())
    if on:
        result: Any = asyncio.run(mcp.call_tool("get_test_file", {"kind": "word"}))
        assert result.content[1].resource.uri.path == "/test-letter.docx"
