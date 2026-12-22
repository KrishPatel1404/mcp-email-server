"""Fork: Yahoo OAuth (PKCE) helpers for the connect page (mcp_email_server/yahoo_oauth.py)."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlparse

import pytest
from pydantic import ValidationError

from mcp_email_server import yahoo_oauth
from mcp_email_server.yahoo_oauth import (
    YahooConnectSettings,
    YahooOAuthError,
    build_auth_url,
    exchange_code,
    new_pkce,
    parse_redirect,
)

# Obvious fakes only.
CLIENT_ID = "fake-client-id"
STATE = "fake-state-value"


def make(**overrides: object) -> YahooConnectSettings:
    values: dict[str, object] = {
        "enabled": True,
        "client_id": CLIENT_ID,
        "redirect_uri": "http://127.0.0.1",
        "scope": "mail-w",
    }
    values.update(overrides)
    return YahooConnectSettings(**values)  # type: ignore[arg-type]


def test_auth_url_has_pkce_state_and_mail_scope() -> None:
    settings = make()
    _verifier, challenge = new_pkce()
    url = build_auth_url(settings, STATE, challenge)
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    assert url.startswith(settings.auth_endpoint)
    assert query["client_id"] == [CLIENT_ID]
    assert query["redirect_uri"] == ["http://127.0.0.1"]
    assert query["scope"] == ["mail-w"]
    assert query["response_type"] == ["code"]
    assert query["state"] == [STATE]
    assert query["code_challenge_method"] == ["S256"]
    assert query["code_challenge"] == [challenge]
    assert "ycal" not in url and "sdct" not in url


def test_pkce_verifier_and_challenge_differ_between_calls() -> None:
    a = new_pkce()
    b = new_pkce()
    assert a[0] != b[0]
    assert a[1] != a[0]


@pytest.mark.parametrize("scope", ["mail-r", "mail-w mail-r", "mail-w mail-w"])
def test_mail_scopes_accepted(scope: str) -> None:
    settings = make(scope=scope)
    assert set(settings.scopes) <= {"mail-w", "mail-r"}


@pytest.mark.parametrize("scope", ["mail-w ycal-w sdct-w", "openid", "", "ycal-r"])
def test_non_mail_scopes_rejected(scope: str) -> None:
    with pytest.raises(ValueError):
        make(scope=scope)


def test_enabled_requires_client_id_and_https() -> None:
    with pytest.raises(ValueError):
        make(client_id="")
    with pytest.raises(ValueError):
        make(token_endpoint="http://api.example.test/token")
    with pytest.raises(ValueError):
        make(auth_endpoint="http://api.example.test/auth")


def test_disabled_needs_nothing() -> None:
    settings = YahooConnectSettings(enabled=False)  # type: ignore[call-arg]
    assert settings.enabled is False


def test_parse_full_redirect_url() -> None:
    code = parse_redirect(f"http://127.0.0.1/?code=fake-code&state={STATE}", STATE)
    assert code == "fake-code"


def test_parse_query_only_and_bare_code() -> None:
    assert parse_redirect(f"code=fake-code&state={STATE}", STATE) == "fake-code"
    assert parse_redirect("fake-code", STATE) == "fake-code"


def test_parse_rejects_wrong_state_text() -> None:
    with pytest.raises(YahooOAuthError):
        parse_redirect("http://127.0.0.1/?code=fake-code&state=other", STATE)


def test_parse_requires_state_in_url() -> None:
    with pytest.raises(YahooOAuthError):
        parse_redirect("http://127.0.0.1/?code=fake-code", STATE)


def test_parse_surfaces_yahoo_error_code_only() -> None:
    with pytest.raises(YahooOAuthError) as info:
        parse_redirect(f"http://127.0.0.1/?error=access_denied&error_description=secretive&state={STATE}", STATE)
    assert "access_denied" in str(info.value)
    assert "secretive" not in str(info.value)


def test_parse_rejects_empty_other_scheme_and_oversize() -> None:
    with pytest.raises(YahooOAuthError):
        parse_redirect("   ", STATE)
    with pytest.raises(YahooOAuthError):
        parse_redirect("javascript:alert(1)", STATE)
    with pytest.raises(YahooOAuthError):
        parse_redirect("http://127.0.0.1/?code=" + "a" * 20000, STATE)


class FakeEndpoint:
    def __init__(self, response: dict | bytes) -> None:
        self.response = response
        self.calls: list[tuple[str, dict[str, list[str]]]] = []

    def __call__(self, url: str, body: bytes, headers: dict[str, str]) -> bytes:
        self.calls.append((url, parse_qs(body.decode())))
        return self.response if isinstance(self.response, bytes) else json.dumps(self.response).encode()


def test_exchange_code_sends_verifier_and_returns_fields() -> None:
    endpoint = FakeEndpoint({
        "access_token": "fake-access",
        "refresh_token": "fake-refresh",
        "expires_in": 3600,
        "scope": "mail-w",
        "token_type": "bearer",
    })
    settings = make()
    out = exchange_code(settings, "fake-code", "fake-verifier", endpoint)
    assert out["refresh_token"] == "fake-refresh"  # noqa: S105
    assert out["expires_in"] == 3600
    url, form = endpoint.calls[0]
    assert url == settings.token_endpoint
    assert form["grant_type"] == ["authorization_code"]
    assert form["code_verifier"] == ["fake-verifier"]
    assert form["redirect_uri"] == ["http://127.0.0.1"]
    assert "client_secret" not in form


def test_exchange_refuses_plain_http_endpoint() -> None:
    settings = make(enabled=False, token_endpoint="http://api.example.test/token")
    with pytest.raises(YahooOAuthError):
        exchange_code(settings, "fake-code", "fake-verifier", FakeEndpoint({}))


def test_exchange_errors_are_safe() -> None:
    settings = make()
    with pytest.raises(YahooOAuthError) as info:
        exchange_code(settings, "fake-code", "v", FakeEndpoint({"error": "invalid_grant"}))
    assert "invalid_grant" in str(info.value)
    with pytest.raises(YahooOAuthError):
        exchange_code(settings, "fake-code", "v", FakeEndpoint({"access_token": "fake-access"}))
    with pytest.raises(YahooOAuthError):
        exchange_code(settings, "fake-code", "v", FakeEndpoint(b"not json"))
    with pytest.raises(YahooOAuthError):
        exchange_code(settings, "fake-code", "v", FakeEndpoint(b"{" + b" " * 70000 + b"}"))


def test_settings_errors_hide_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_YAHOO_ENABLED", "1")
    monkeypatch.setenv("MCP_YAHOO_CLIENT_ID", "")
    with pytest.raises(ValidationError):
        YahooConnectSettings()  # type: ignore[call-arg]


def test_b64url_has_no_padding() -> None:
    assert "=" not in yahoo_oauth.b64url(b"\xff\xfe")
