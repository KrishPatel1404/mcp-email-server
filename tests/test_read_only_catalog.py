"""Fork: read-only deployments hide write-capable tools from the catalog."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from mcp.server.fastmcp import FastMCP

from mcp_email_server.remote_auth import server as remote_server

READ_TOOLS = (
    "list_available_accounts",
    "list_email_tags",
    "list_emails_metadata",
    "get_emails_content",
    "list_allowed_recipients",
    "list_allowed_senders",
    "list_mailboxes",
    "get_attachment_content",
)
WRITE_TOOLS = tuple(sorted(remote_server.READ_ONLY_HIDDEN_TOOLS))


def _dummy() -> str:
    return "x"


def _mcp_with_all_tools() -> FastMCP:
    mcp = FastMCP("test")
    for name in READ_TOOLS + WRITE_TOOLS:
        mcp.add_tool(_dummy, name=name)
    return mcp


def test_every_write_tool_name_exists_in_app() -> None:
    from mcp_email_server.app import mcp as app_mcp

    known = set(app_mcp._tool_manager._tools)
    known_read = known - remote_server.READ_ONLY_HIDDEN_TOOLS
    assert known >= remote_server.READ_ONLY_HIDDEN_TOOLS
    assert set(READ_TOOLS) <= known_read


def test_hide_write_tools_leaves_read_tools() -> None:
    mcp = _mcp_with_all_tools()
    removed = remote_server.hide_write_tools(mcp)
    assert set(removed) == set(WRITE_TOOLS)
    left = set(mcp._tool_manager._tools)
    assert left == set(READ_TOOLS)


def test_hide_write_tools_is_idempotent() -> None:
    mcp = _mcp_with_all_tools()
    remote_server.hide_write_tools(mcp)
    assert remote_server.hide_write_tools(mcp) == []


def _settings(**kwargs: object) -> SimpleNamespace:
    base: dict[str, object] = {
        "mode": "legacy",
        "allowed_mutations": [],
        "emails": [SimpleNamespace(allowed_mutations=None)],
    }
    base.update(kwargs)
    return SimpleNamespace(**base)


def test_mutations_granted_legacy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(remote_server, "get_settings", lambda: _settings())
    assert remote_server.mutations_granted() is False
    monkeypatch.setattr(remote_server, "get_settings", lambda: _settings(allowed_mutations=["delete"]))
    assert remote_server.mutations_granted() is True
    monkeypatch.setattr(
        remote_server,
        "get_settings",
        lambda: _settings(emails=[SimpleNamespace(allowed_mutations=["send"])]),
    )
    assert remote_server.mutations_granted() is True
    monkeypatch.setattr(
        remote_server,
        "get_settings",
        lambda: _settings(allowed_mutations=["delete"], emails=[SimpleNamespace(allowed_mutations=[])]),
    )
    assert remote_server.mutations_granted() is False


def test_mutations_granted_managed_keeps_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(remote_server, "get_settings", lambda: _settings(mode="managed"))
    assert remote_server.mutations_granted() is True
