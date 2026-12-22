"""Fork: IMAP XOAUTH2 login with a refresh token (mcp_email_server/xoauth2.py)."""

from __future__ import annotations

import json
import stat
from pathlib import Path
from urllib.parse import parse_qs

import anyio
import pytest

from mcp_email_server import xoauth2
from mcp_email_server.emails.classic import ImapAuthenticationError, _imap_login
from mcp_email_server.xoauth2 import TokenManager, XOAuth2Error, XOAuth2Settings

# Obvious fakes only.
USER = "someone@example.test"
REFRESH = "fake-refresh-token"
SECRET = "fake-client-secret"  # noqa: S105


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


class FakeEndpoint:
    def __init__(self, responses: list[dict | bytes]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, dict[str, list[str]], dict[str, str]]] = []

    def __call__(self, url: str, body: bytes, headers: dict[str, str]) -> bytes:
        self.calls.append((url, parse_qs(body.decode()), headers))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item if isinstance(item, bytes) else json.dumps(item).encode()


def make(tmp_path: Path | None = None, **overrides: object) -> XOAuth2Settings:
    values: dict[str, object] = {
        "enabled": True,
        "user": USER,
        "client_id": "fake-client-id",
        "client_secret": SECRET,
        "refresh_token": REFRESH,
        "redirect_uri": "http://127.0.0.1",
    }
    if tmp_path is not None:
        values["state_path"] = str(tmp_path / "state" / "xoauth2.json")
    values.update(overrides)
    return XOAuth2Settings(**values)  # type: ignore[arg-type]


def test_refresh_request_and_caching() -> None:
    clock = Clock()
    endpoint = FakeEndpoint([{"access_token": "a1", "expires_in": 3600}, {"access_token": "a2", "expires_in": 3600}])
    manager = TokenManager(make(), fetch=endpoint, clock=clock)
    assert anyio.run(manager.access_token) == "a1"
    url, form, headers = endpoint.calls[0]
    assert url == xoauth2.YAHOO_TOKEN_ENDPOINT
    assert form["grant_type"] == ["refresh_token"]
    assert form["refresh_token"] == [REFRESH]
    assert form["client_id"] == ["fake-client-id"]
    assert form["client_secret"] == [SECRET]
    assert form["redirect_uri"] == ["http://127.0.0.1"]
    assert "Authorization" not in headers

    clock.now += 3000  # still more than the 300 s margin left
    assert anyio.run(manager.access_token) == "a1"
    assert len(endpoint.calls) == 1
    clock.now += 400  # inside the margin -> refresh
    assert anyio.run(manager.access_token) == "a2"
    assert len(endpoint.calls) == 2


def test_no_client_secret_omits_it() -> None:
    endpoint = FakeEndpoint([{"access_token": "a1"}])
    manager = TokenManager(make(client_secret=""), fetch=endpoint)
    anyio.run(manager.access_token)
    assert "client_secret" not in endpoint.calls[0][1]


def test_rotated_refresh_token_is_saved_and_preferred(tmp_path: Path) -> None:
    endpoint = FakeEndpoint([{"access_token": "a1", "refresh_token": "rotated-1"}])
    manager = TokenManager(make(tmp_path), fetch=endpoint)
    anyio.run(manager.access_token)
    state = tmp_path / "state" / "xoauth2.json"
    saved = json.loads(state.read_text())
    assert saved["refresh_token"] == "rotated-1"  # noqa: S105
    assert REFRESH not in json.dumps(saved)  # only a fingerprint of the env token
    assert stat.S_IMODE(state.stat().st_mode) == 0o600

    endpoint2 = FakeEndpoint([{"access_token": "a2"}])
    restarted = TokenManager(make(tmp_path), fetch=endpoint2)
    anyio.run(restarted.access_token)
    assert endpoint2.calls[0][1]["refresh_token"] == ["rotated-1"]


def test_new_env_token_beats_stale_saved_token(tmp_path: Path) -> None:
    endpoint = FakeEndpoint([{"access_token": "a1", "refresh_token": "rotated-1"}])
    anyio.run(TokenManager(make(tmp_path), fetch=endpoint).access_token)
    endpoint2 = FakeEndpoint([{"access_token": "a2"}])
    reconsented = TokenManager(make(tmp_path, refresh_token="brand-new-env-token"), fetch=endpoint2)
    anyio.run(reconsented.access_token)
    assert endpoint2.calls[0][1]["refresh_token"] == ["brand-new-env-token"]


def test_unwritable_state_does_not_break_login(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("a file where a directory should be")
    settings = make(state_path=str(blocker / "sub" / "xoauth2.json"))
    endpoint = FakeEndpoint([{"access_token": "a1", "refresh_token": "rotated-1"}])
    manager = TokenManager(settings, fetch=endpoint)
    assert anyio.run(manager.access_token) == "a1"


def test_backoff_after_failure_then_recovers() -> None:
    clock = Clock()
    endpoint = FakeEndpoint([{"error": "server_error"}, {"access_token": "a1"}])
    manager = TokenManager(make(), fetch=endpoint, clock=clock)
    with pytest.raises(XOAuth2Error):
        anyio.run(manager.access_token)
    with pytest.raises(XOAuth2Error, match="waiting"):
        anyio.run(manager.access_token)
    assert len(endpoint.calls) == 1  # no hammering during backoff
    clock.now += xoauth2.FAILURE_BACKOFF_SECONDS + 1
    assert anyio.run(manager.access_token) == "a1"


def test_invalid_grant_backs_off_longer() -> None:
    clock = Clock()
    manager = TokenManager(make(), fetch=FakeEndpoint([{"error": "invalid_grant"}]), clock=clock)
    with pytest.raises(XOAuth2Error, match="invalid_grant"):
        anyio.run(manager.access_token)
    clock.now += xoauth2.FAILURE_BACKOFF_SECONDS + 1
    with pytest.raises(XOAuth2Error, match="waiting"):
        anyio.run(manager.access_token)


def test_short_lived_token_is_still_cached() -> None:
    clock = Clock()
    endpoint = FakeEndpoint([{"access_token": "a1", "expires_in": 120}])
    manager = TokenManager(make(), fetch=endpoint, clock=clock)
    anyio.run(manager.access_token)
    clock.now += 30
    assert anyio.run(manager.access_token) == "a1"
    assert len(endpoint.calls) == 1


def test_sasl_lines_are_dropped_from_logs(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    wire = logging.getLogger("aioimaplib.aioimaplib")
    assert wire.getEffectiveLevel() >= logging.INFO
    with caplog.at_level(logging.DEBUG, logger="aioimaplib.aioimaplib"):
        wire.warning("Sending : b'A001 AUTHENTICATE XOAUTH2 dXNlcj1zZWNyZXQ='")
        wire.warning("Sending : b'A002 SELECT INBOX'")
    messages = [r.getMessage() for r in caplog.records]
    assert not any("XOAUTH2" in m for m in messages)
    assert any("SELECT" in m for m in messages)


def test_invalidate_forces_refresh() -> None:
    endpoint = FakeEndpoint([{"access_token": "a1"}, {"access_token": "a2"}])
    manager = TokenManager(make(), fetch=endpoint)
    assert anyio.run(manager.access_token) == "a1"
    manager.invalidate()
    assert anyio.run(manager.access_token) == "a2"


@pytest.mark.parametrize(
    "response",
    [b"not json", {"error": "invalid_grant"}, {"access_token": ""}, b"x" * (xoauth2.MAX_TOKEN_RESPONSE_BYTES + 1)],
)
def test_bad_responses_raise_without_secrets(response: dict | bytes) -> None:
    manager = TokenManager(make(), fetch=FakeEndpoint([response]))
    with pytest.raises(XOAuth2Error) as info:
        anyio.run(manager.access_token)
    assert REFRESH not in str(info.value)
    assert SECRET not in str(info.value)


def test_transport_error_is_wrapped() -> None:
    manager = TokenManager(make(), fetch=FakeEndpoint([OSError("boom " + REFRESH)]))
    with pytest.raises(XOAuth2Error) as info:
        anyio.run(manager.access_token)
    assert REFRESH not in str(info.value)


def test_requires_client_id_and_refresh_token() -> None:
    with pytest.raises(XOAuth2Error):
        TokenManager(make(client_id=""))
    with pytest.raises(XOAuth2Error):
        TokenManager(make(refresh_token=""))


def test_plain_http_endpoint_refused() -> None:
    with pytest.raises(XOAuth2Error):
        xoauth2._post("http://example.test/token", b"", {})


def test_settings_errors_hide_secrets() -> None:
    with pytest.raises(Exception) as info:
        XOAuth2Settings(refresh_margin_seconds="nope-" + REFRESH)  # type: ignore[arg-type]
    assert REFRESH not in str(info.value)


# ---- _imap_login hook ----------------------------------------------------------


class FakeResponse:
    def __init__(self, result: str) -> None:
        self.result = result
        self.lines: list[bytes] = []


class FakeImap:
    def __init__(self, result: str = "OK") -> None:
        self.result = result
        self.calls: list[tuple[str, str, str]] = []

    async def login(self, user: str, password: str) -> FakeResponse:
        self.calls.append(("login", user, password))
        return FakeResponse(self.result)

    async def xoauth2(self, user: str, token: str) -> FakeResponse:
        self.calls.append(("xoauth2", user, token))
        return FakeResponse(self.result)


@pytest.fixture
def oauth_env(monkeypatch: pytest.MonkeyPatch) -> FakeEndpoint:
    endpoint = FakeEndpoint([{"access_token": "a1"}, {"access_token": "a2"}])
    xoauth2.reset_for_tests()
    monkeypatch.setattr(xoauth2, "_settings", make())
    monkeypatch.setattr(xoauth2, "_manager", TokenManager(make(), fetch=endpoint))
    yield endpoint
    xoauth2.reset_for_tests()


def test_login_uses_xoauth2_for_configured_user(oauth_env: FakeEndpoint) -> None:
    imap = FakeImap()
    anyio.run(_imap_login, imap, USER.upper(), "ignored-password")
    assert imap.calls == [("xoauth2", USER.upper(), "a1")]


def test_login_uses_password_for_other_users(oauth_env: FakeEndpoint) -> None:
    imap = FakeImap()
    anyio.run(_imap_login, imap, "other@example.test", "pw")
    assert imap.calls == [("login", "other@example.test", "pw")]
    assert oauth_env.calls == []


def test_rejected_token_is_invalidated(oauth_env: FakeEndpoint) -> None:
    with pytest.raises(ImapAuthenticationError):
        anyio.run(_imap_login, FakeImap("NO"), USER, "x")
    imap = FakeImap()
    anyio.run(_imap_login, imap, USER, "x")
    assert imap.calls == [("xoauth2", USER, "a2")]


def test_transport_failure_also_invalidates(oauth_env: FakeEndpoint) -> None:
    class Broken(FakeImap):
        async def xoauth2(self, user: str, token: str) -> FakeResponse:
            raise RuntimeError("continuation not answered")

    from mcp_email_server.emails.classic import ImapTransportError

    with pytest.raises(ImapTransportError):
        anyio.run(_imap_login, Broken(), USER, "x")
    imap = FakeImap()
    anyio.run(_imap_login, imap, USER, "x")
    assert imap.calls == [("xoauth2", USER, "a2")]


def test_token_failure_becomes_auth_error(monkeypatch: pytest.MonkeyPatch) -> None:
    xoauth2.reset_for_tests()
    monkeypatch.setattr(xoauth2, "_settings", make())
    monkeypatch.setattr(xoauth2, "_manager", TokenManager(make(), fetch=FakeEndpoint([{"error": "invalid_grant"}])))
    imap = FakeImap()
    with pytest.raises(ImapAuthenticationError):
        anyio.run(_imap_login, imap, USER, "x")
    assert imap.calls == []
    xoauth2.reset_for_tests()


def test_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("MCP_XOAUTH2_ENABLED", "MCP_XOAUTH2_USER"):
        monkeypatch.delenv(name, raising=False)
    xoauth2.reset_for_tests()
    assert not xoauth2.applies_to(USER)
    xoauth2.reset_for_tests()


# ---- fork: disk store mode + refresh lock ---------------------------------------


def test_stored_refresh_token_mode_rotates_via_callback() -> None:
    saved: list[str] = []
    endpoint = FakeEndpoint([{"access_token": "a1", "refresh_token": "new-refresh"}])
    settings = make(refresh_token="")
    manager = TokenManager(
        settings,
        fetch=endpoint,
        stored_refresh_token="stored-refresh",
        on_refresh_token=saved.append,
    )
    assert manager._refresh_token == "stored-refresh"  # noqa: S105
    assert anyio.run(manager.access_token) == "a1"
    assert saved == ["new-refresh"]
    assert manager._refresh_token == "new-refresh"  # noqa: S105


def test_stored_mode_save_failure_keeps_token_in_memory() -> None:
    def boom(_token: str) -> None:
        raise OSError("disk full")

    endpoint = FakeEndpoint([{"access_token": "a1", "refresh_token": "new-refresh"}])
    manager = TokenManager(
        make(refresh_token=""),
        fetch=endpoint,
        stored_refresh_token="stored-refresh",
        on_refresh_token=boom,
    )
    assert anyio.run(manager.access_token) == "a1"
    assert manager._refresh_token == "new-refresh"  # noqa: S105


def test_manager_prefers_stored_record_and_reload_clears(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp_email_server import yahoo_tokens

    for key in list(os_environ_keys()):
        if key.startswith(("MCP_XOAUTH2_", "MCP_YAHOO_", "MCP_EMAIL_SERVER_ACCOUNT_NAME")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MCP_XOAUTH2_ENABLED", "1")
    monkeypatch.setenv("MCP_XOAUTH2_USER", USER)
    monkeypatch.setenv("MCP_XOAUTH2_CLIENT_ID", "env-client-id")
    monkeypatch.setenv("MCP_XOAUTH2_REFRESH_TOKEN", "")
    monkeypatch.setenv("MCP_YAHOO_ENABLED", "1")
    monkeypatch.setenv("MCP_YAHOO_CLIENT_ID", "store-client-id")
    monkeypatch.setenv("MCP_YAHOO_TOKEN_DIR", str(tmp_path))
    xoauth2.reset_for_tests()
    try:
        record = yahoo_tokens.new_record(
            user=USER,
            client_id="store-client-id",
            redirect_uri="http://127.0.0.1",
            token_endpoint="https://api.login.yahoo.com/oauth2/get_token",
            scope="mail-w",
            refresh_token="stored-refresh",
            now=1.0,
        )
        yahoo_tokens.save(tmp_path, yahoo_tokens.current_account_name(), record)
        manager = xoauth2.manager()
        assert manager._stored_mode
        assert manager._refresh_token == "stored-refresh"  # noqa: S105  # noqa: S105
        assert manager.settings.client_id == "store-client-id"
        assert manager.settings.redirect_uri == "http://127.0.0.1"
        assert manager._on_refresh_token is not None
        xoauth2.reload()
        assert xoauth2._manager is None
    finally:
        xoauth2.reset_for_tests()


def test_manager_ignores_record_for_other_user(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp_email_server import yahoo_tokens

    for key in list(os_environ_keys()):
        if key.startswith(("MCP_XOAUTH2_", "MCP_YAHOO_", "MCP_EMAIL_SERVER_ACCOUNT_NAME")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MCP_XOAUTH2_ENABLED", "1")
    monkeypatch.setenv("MCP_XOAUTH2_USER", USER)
    monkeypatch.setenv("MCP_XOAUTH2_CLIENT_ID", "fake-client-id")
    monkeypatch.setenv("MCP_XOAUTH2_REFRESH_TOKEN", REFRESH)
    monkeypatch.setenv("MCP_YAHOO_ENABLED", "1")
    monkeypatch.setenv("MCP_YAHOO_CLIENT_ID", "fake-yahoo-client")
    monkeypatch.setenv("MCP_YAHOO_TOKEN_DIR", str(tmp_path))
    xoauth2.reset_for_tests()
    try:
        record = yahoo_tokens.new_record(
            user="other@example.test",
            client_id="fake-yahoo-client",
            redirect_uri="http://127.0.0.1",
            token_endpoint="https://api.login.yahoo.com/oauth2/get_token",
            scope="mail-w",
            refresh_token="other-refresh",
            now=1.0,
        )
        yahoo_tokens.save(tmp_path, yahoo_tokens.current_account_name(), record)
        manager = xoauth2.manager()
        assert not manager._stored_mode
        assert manager._refresh_token == REFRESH
    finally:
        xoauth2.reset_for_tests()


def os_environ_keys() -> list[str]:
    import os

    return list(os.environ)


def test_slow_refresh_does_not_block_event_loop() -> None:
    import json as json_module
    import time as time_module

    def slow(url: str, body: bytes, headers: dict[str, str]) -> bytes:
        time_module.sleep(0.3)
        return json_module.dumps({"access_token": "a1"}).encode()

    manager = TokenManager(make(), fetch=slow)
    ticks = 0
    results: list[str] = []

    async def call() -> None:
        results.append(await manager.access_token())

    async def ticker() -> None:
        nonlocal ticks
        for _ in range(6):
            await anyio.sleep(0.05)
            ticks += 1

    async def main() -> None:
        async with anyio.create_task_group() as tg:
            tg.start_soon(call)
            await anyio.sleep(0.02)
            tg.start_soon(call)
            await anyio.sleep(0.02)
            tg.start_soon(ticker)

    started = time_module.perf_counter()
    anyio.run(main)
    elapsed = time_module.perf_counter() - started
    assert results == ["a1", "a1"]
    assert ticks >= 4
    assert elapsed < 1.0


def test_revoked_refresh_token_tells_owner_to_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    xoauth2.reset_for_tests()
    monkeypatch.setattr(xoauth2, "_settings", make())
    monkeypatch.setattr(
        xoauth2,
        "_manager",
        TokenManager(make(), fetch=FakeEndpoint([{"error": "invalid_grant"}])),
    )
    imap = FakeImap()
    with pytest.raises(ImapAuthenticationError) as info:
        anyio.run(_imap_login, imap, USER, "x")
    assert "invalid_grant" in str(info.value)
    assert "/yahoo/connect" in str(info.value)
    assert imap.calls == []
    xoauth2.reset_for_tests()


def test_other_refresh_errors_do_not_mention_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    xoauth2.reset_for_tests()
    monkeypatch.setattr(xoauth2, "_settings", make())
    monkeypatch.setattr(
        xoauth2,
        "_manager",
        TokenManager(make(), fetch=FakeEndpoint([{"error": "temporarily_unavailable"}])),
    )
    imap = FakeImap()
    with pytest.raises(ImapAuthenticationError) as info:
        anyio.run(_imap_login, imap, USER, "x")
    assert "/yahoo/connect" not in str(info.value)
    xoauth2.reset_for_tests()


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("list_emails_metadata", {}),
        ("get_emails_content", {"email_ids": ["1", "2"]}),
        ("list_mailboxes", {}),
        ("get_attachment_content", {"email_id": "1", "attachment_name": "a.txt"}),
    ],
)
@pytest.mark.parametrize(("error", "reconnect"), [("invalid_grant", True), ("temporarily_unavailable", False)])
def test_read_tools_surface_reconnect_message(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    tool: str,
    arguments: dict[str, object],
    error: str,
    reconnect: bool,
) -> None:
    """The adapters hide provider errors, but a dead grant must reach the MCP client and the log."""
    from types import SimpleNamespace

    from loguru import logger

    from mcp_email_server import config
    from mcp_email_server.app import mcp
    from mcp_email_server.emails.classic import EmailClient

    for name, value in {
        "ACCOUNT_NAME": "yahoo",
        "EMAIL_ADDRESS": USER,
        "PASSWORD": "placeholder",
        "IMAP_HOST": "imap.example.test",
        "ENABLE_ATTACHMENT_CONTENT": "true",
    }.items():
        monkeypatch.setenv(f"MCP_EMAIL_SERVER_{name}", value)
    config.get_settings(reload=True).db_location = str(tmp_path / "db.sqlite3")

    async def connect(self: EmailClient, **_: object) -> SimpleNamespace:
        async def logout() -> None:
            return None

        return SimpleNamespace(logout=logout, protocol=SimpleNamespace(transport=None))

    monkeypatch.setattr(EmailClient, "_connect_imap", connect)
    endpoint = FakeEndpoint([{"error": error}])
    monkeypatch.setattr(xoauth2, "_settings", make())
    monkeypatch.setattr(xoauth2, "_manager", TokenManager(make(), fetch=endpoint))

    lines: list[str] = []
    sink = logger.add(lines.append, level="WARNING")
    message = ""
    try:
        anyio.run(mcp.call_tool, tool, {"account_name": "yahoo", **arguments})
    except Exception as exc:
        message = str(exc)
    finally:
        logger.remove(sink)
        xoauth2.reset_for_tests()

    log = "".join(lines)
    assert ("/yahoo/connect" in message) is reconnect
    assert ("/yahoo/connect" in log) is reconnect
    assert f"token refresh failed: token response has no access_token ({error})" in log
    assert len(endpoint.calls) == 1
    for secret in (REFRESH, SECRET):
        assert secret not in message + log
