"""Fork: owner OAuth + OpenAI IP gate for ChatGPT custom MCP (mcp_email_server/remote_auth)."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
from collections.abc import Iterator
from urllib.parse import parse_qs, urlparse

import anyio
import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import ValidationError
from starlette.testclient import TestClient

from mcp_email_server.remote_auth.ipgate import OpenAIRanges, classify, parse_openai_ranges
from mcp_email_server.remote_auth.server import build_app
from mcp_email_server.remote_auth.settings import RemoteAuthSettings

# Obvious fakes only. Documentation ranges (RFC 5737) stand in for OpenAI and the internet.
PASSWORD = "test-owner-password-not-real"  # noqa: S105
CLIENT_ID = "test-client-id"
CLIENT_SECRET = "test-client-secret-not-real"  # noqa: S105
REDIRECT = "https://chatgpt.com/connector_platform_oauth_redirect"
PUBLIC_URL = "https://mcp.example.test"
PROXY_IP = "192.168.50.10"
OPENAI_IP = "203.0.113.7"
STRANGER_IP = "198.51.100.9"
LAN_IP = "192.168.50.20"
TAILSCALE_IP = "100.100.1.2"
RANGES = json.dumps({"creationTime": "x", "prefixes": [{"ipv4Prefix": "203.0.113.0/24"}]}).encode()
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
}


def make_settings(**overrides: object) -> RemoteAuthSettings:
    values: dict[str, object] = {
        "public_url": PUBLIC_URL,
        "owner_password": PASSWORD,
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "redirect_uris": REDIRECT,
        "trusted_proxies": PROXY_IP,
        "login_allowed_cidrs": "192.168.50.0/24,100.64.0.0/10",
    }
    values.update(overrides)
    return RemoteAuthSettings(**values)  # type: ignore[arg-type]


@pytest.fixture
def client() -> Iterator[TestClient]:
    mcp = FastMCP("test", transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))

    @mcp.tool()
    def ping() -> str:
        return "pong"

    ranges = OpenAIRanges("https://ranges.test", fetch=lambda _url: RANGES)
    assert anyio.run(ranges.refresh)
    app = build_app(mcp, make_settings(), ranges)
    with TestClient(app, base_url=PUBLIC_URL, client=(PROXY_IP, 50000), follow_redirects=False) as test_client:
        yield test_client


def via(ip: str) -> dict[str, str]:
    return {"X-Real-IP": ip}


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def start_login(client: TestClient, challenge: str, redirect: str = REDIRECT, ip: str = LAN_IP):
    return client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": CLIENT_ID,
            "redirect_uri": redirect,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "st4te",
            "resource": f"{PUBLIC_URL}/mcp",
        },
        headers=via(ip),
    )


def login_id(response) -> str:
    location = response.headers["location"]
    assert location.startswith(f"{PUBLIC_URL}/login?id=")
    return parse_qs(urlparse(location).query)["id"][0]


def full_login(client: TestClient) -> dict[str, str]:
    verifier, challenge = pkce()
    lid = login_id(start_login(client, challenge))
    done = client.post("/login", data={"id": lid, "password": PASSWORD}, headers=via(LAN_IP))
    assert done.status_code == 303
    query = parse_qs(urlparse(done.headers["location"]).query)
    assert done.headers["location"].startswith(REDIRECT)
    assert query["state"] == ["st4te"]
    token = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": query["code"][0],
            "redirect_uri": REDIRECT,
            "code_verifier": verifier,
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "resource": f"{PUBLIC_URL}/mcp",
        },
        headers=via(OPENAI_IP),
    )
    assert token.status_code == 200, token.text
    return token.json()


# ---- discovery -------------------------------------------------------------


def test_discovery_is_public_and_has_no_registration(client: TestClient) -> None:
    meta = client.get("/.well-known/oauth-authorization-server", headers=via(STRANGER_IP))
    assert meta.status_code == 200
    body = meta.json()
    assert body["issuer"].rstrip("/") == PUBLIC_URL
    assert "S256" in body["code_challenge_methods_supported"]
    assert "registration_endpoint" not in body
    assert "revocation_endpoint" not in body
    prm = client.get("/.well-known/oauth-protected-resource/mcp", headers=via(STRANGER_IP))
    assert prm.status_code == 200
    assert prm.json()["resource"] == f"{PUBLIC_URL}/mcp"


def test_register_endpoint_does_not_exist(client: TestClient) -> None:
    assert client.post("/register", json={}, headers=via(OPENAI_IP)).status_code == 404


# ---- IP gate -----------------------------------------------------------------


def test_mcp_blocked_for_strangers_even_with_token(client: TestClient) -> None:
    tokens = full_login(client)
    response = client.post(
        "/mcp",
        json=INIT,
        headers={**MCP_HEADERS, **via(STRANGER_IP), "Authorization": f"Bearer {tokens['access_token']}"},
    )
    assert response.status_code == 403


def test_mcp_from_openai_without_token_gets_401_with_discovery(client: TestClient) -> None:
    response = client.post("/mcp", json=INIT, headers={**MCP_HEADERS, **via(OPENAI_IP)})
    assert response.status_code == 401
    assert "oauth-protected-resource" in response.headers["www-authenticate"]


def test_login_page_blocked_from_internet(client: TestClient) -> None:
    _, challenge = pkce()
    assert start_login(client, challenge, ip=STRANGER_IP).status_code == 403
    assert start_login(client, challenge, ip=OPENAI_IP).status_code == 403
    assert client.get("/login", headers=via(STRANGER_IP)).status_code == 403


def test_login_allowed_from_tailscale(client: TestClient) -> None:
    _, challenge = pkce()
    assert start_login(client, challenge, ip=TAILSCALE_IP).status_code == 302


def test_token_endpoint_blocked_for_strangers(client: TestClient) -> None:
    response = client.post("/token", data={"grant_type": "authorization_code"}, headers=via(STRANGER_IP))
    assert response.status_code == 403


def test_spoofed_header_from_untrusted_peer_is_ignored() -> None:
    mcp = FastMCP("test", transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
    ranges = OpenAIRanges("https://ranges.test", fetch=lambda _url: RANGES)
    assert anyio.run(ranges.refresh)
    app = build_app(mcp, make_settings(), ranges)
    with TestClient(app, base_url=PUBLIC_URL, client=(STRANGER_IP, 1)) as direct:
        response = direct.post("/mcp", json=INIT, headers={**MCP_HEADERS, **via(OPENAI_IP)})
        assert response.status_code == 403


def test_trusted_proxy_without_real_ip_header_is_denied(client: TestClient) -> None:
    assert client.post("/mcp", json=INIT, headers=MCP_HEADERS).status_code == 403


def test_unknown_paths_are_404(client: TestClient) -> None:
    assert client.get("/", headers=via(OPENAI_IP)).status_code == 404
    assert client.get("/admin", headers=via(LAN_IP)).status_code == 404


# ---- OAuth flow ------------------------------------------------------------


def test_full_flow_then_mcp_call_and_refresh_rotation(client: TestClient) -> None:
    tokens = full_login(client)
    assert tokens["token_type"].lower() == "bearer"
    assert tokens["expires_in"] == 3600
    response = client.post(
        "/mcp",
        json=INIT,
        headers={**MCP_HEADERS, **via(OPENAI_IP), "Authorization": f"Bearer {tokens['access_token']}"},
    )
    assert response.status_code == 200, response.text

    refresh_form = {
        "grant_type": "refresh_token",
        "refresh_token": tokens["refresh_token"],
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
    }
    refreshed = client.post("/token", data=refresh_form, headers=via(OPENAI_IP))
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["refresh_token"] != tokens["refresh_token"]
    reused = client.post("/token", data=refresh_form, headers=via(OPENAI_IP))
    assert reused.status_code == 400


def test_code_is_single_use(client: TestClient) -> None:
    verifier, challenge = pkce()
    lid = login_id(start_login(client, challenge))
    done = client.post("/login", data={"id": lid, "password": PASSWORD}, headers=via(LAN_IP))
    code = parse_qs(urlparse(done.headers["location"]).query)["code"][0]
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT,
        "code_verifier": verifier,
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
    }
    assert client.post("/token", data=form, headers=via(OPENAI_IP)).status_code == 200
    assert client.post("/token", data=form, headers=via(OPENAI_IP)).status_code == 400


def test_wrong_pkce_verifier_rejected(client: TestClient) -> None:
    _, challenge = pkce()
    lid = login_id(start_login(client, challenge))
    done = client.post("/login", data={"id": lid, "password": PASSWORD}, headers=via(LAN_IP))
    code = parse_qs(urlparse(done.headers["location"]).query)["code"][0]
    response = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT,
            "code_verifier": secrets.token_urlsafe(48),
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
        },
        headers=via(OPENAI_IP),
    )
    assert response.status_code == 400


def test_wrong_client_secret_rejected(client: TestClient) -> None:
    response = client.post(
        "/token",
        data={"grant_type": "refresh_token", "refresh_token": "x", "client_id": CLIENT_ID, "client_secret": "nope"},
        headers=via(OPENAI_IP),
    )
    assert response.status_code == 401


def test_unknown_redirect_uri_rejected(client: TestClient) -> None:
    _, challenge = pkce()
    response = start_login(client, challenge, redirect="https://evil.example/cb")
    assert response.status_code == 400


def test_unknown_client_rejected(client: TestClient) -> None:
    _, challenge = pkce()
    response = client.get(
        "/authorize",
        params={"response_type": "code", "client_id": "someone-else", "code_challenge": challenge},
        headers=via(LAN_IP),
    )
    assert response.status_code == 400


def test_bogus_bearer_rejected(client: TestClient) -> None:
    response = client.post("/mcp", json=INIT, headers={**MCP_HEADERS, **via(OPENAI_IP), "Authorization": "Bearer abc"})
    assert response.status_code == 401


# ---- login page ------------------------------------------------------------


def test_lockout_after_five_wrong_passwords(client: TestClient) -> None:
    _, challenge = pkce()
    lid = login_id(start_login(client, challenge))
    for _ in range(4):
        assert client.post("/login", data={"id": lid, "password": "wrong"}, headers=via(LAN_IP)).status_code == 401
    assert client.post("/login", data={"id": lid, "password": "wrong"}, headers=via(LAN_IP)).status_code == 429
    locked = client.post("/login", data={"id": lid, "password": PASSWORD}, headers=via(LAN_IP))
    assert locked.status_code == 429


def test_login_page_has_security_headers_and_escapes(client: TestClient) -> None:
    _, challenge = pkce()
    lid = login_id(start_login(client, challenge))
    page = client.get("/login", params={"id": lid}, headers=via(LAN_IP))
    assert page.status_code == 200
    assert page.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    bad = client.get("/login", params={"id": "<script>"}, headers=via(LAN_IP))
    assert bad.status_code == 400
    assert "<script>" not in bad.text


def test_login_page_csp_allows_redirect_back_to_client(client: TestClient) -> None:
    """Browsers apply form-action to the redirect after the login post, so the client's origin must be listed."""
    _, challenge = pkce()
    lid = login_id(start_login(client, challenge))
    csp = client.get("/login", params={"id": lid}, headers=via(LAN_IP)).headers["content-security-policy"]
    directives = [part.strip() for part in csp.split(";")]
    assert "form-action 'self' https://chatgpt.com" in directives
    expired = client.get("/login", params={"id": "nope"}, headers=via(LAN_IP))
    assert "form-action 'self';" in expired.headers["content-security-policy"]


# ---- ranges + settings -----------------------------------------------------


def test_classify_paths() -> None:
    assert classify("/mcp") == classify("/mcp/") == "openai"
    assert classify("/login") == "login"
    assert classify("/.well-known/oauth-authorization-server") == "public"
    assert classify("/register") == "unknown"


@pytest.mark.parametrize(
    "payload",
    [
        b"{}",
        b'{"prefixes": []}',
        b'{"prefixes": [{"ipv4Prefix": "0.0.0.0/0"}]}',
        b'{"prefixes": [{"ipv4Prefix": "not-an-ip"}]}',
        b"not json",
    ],
)
def test_bad_range_lists_rejected(payload: bytes) -> None:
    with pytest.raises(ValueError):
        parse_openai_ranges(payload)


def test_failed_refresh_keeps_last_good_list() -> None:
    responses = [RANGES, b"garbage"]
    ranges = OpenAIRanges("https://ranges.test", fetch=lambda _url: responses.pop(0))
    assert anyio.run(ranges.refresh)
    assert not anyio.run(ranges.refresh)
    assert len(ranges.networks) == 1


def test_empty_ranges_fail_closed() -> None:
    ranges = OpenAIRanges("https://ranges.test", fetch=lambda _url: b"garbage")
    assert not anyio.run(ranges.refresh)
    assert ranges.networks == []


@pytest.mark.parametrize(
    "override",
    [
        {"owner_password": "short"},
        {"client_secret": "short"},
        {"public_url": "http://mcp.example.test"},
        {"redirect_uris": " , "},
        {"trusted_proxies": "not-an-ip"},
        {"login_allowed_cidrs": "nope"},
        {"login_allowed_cidrs": ""},
        {"trusted_proxies": ""},
    ],
)
def test_settings_validation(override: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        make_settings(**override)


# ---- CLI hook --------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "env", "remote"), [([], {}, False), (["--remote-auth"], {}, True), ([], {"MCP_REMOTE_AUTH": "1"}, True)]
)
def test_cli_routes_remote_auth(
    monkeypatch: pytest.MonkeyPatch, args: list[str], env: dict[str, str], remote: bool
) -> None:
    from typer.testing import CliRunner

    from mcp_email_server import cli

    calls: list[str] = []
    monkeypatch.setattr(cli, "_validate_managed_runtime", lambda: None)
    monkeypatch.setattr(cli, "_configure_http_transport", lambda host, port: None)
    monkeypatch.setattr(cli, "_run_remote_auth", lambda host, port: calls.append("remote"))
    monkeypatch.setattr(cli.mcp, "run", lambda transport: calls.append(transport))
    monkeypatch.delenv("MCP_REMOTE_AUTH", raising=False)
    result = CliRunner().invoke(cli.app, ["streamable-http", *args], env=env)
    assert result.exit_code == 0, result.output
    assert calls == (["remote"] if remote else ["streamable-http"])


def test_settings_errors_never_echo_secrets() -> None:
    with pytest.raises(ValidationError) as info:
        make_settings(owner_password="hunter2short")
    assert "hunter2short" not in str(info.value)


def test_trusted_proxies_and_login_cidrs_are_required(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("MCP_REMOTE_TRUSTED_PROXIES", "MCP_REMOTE_LOGIN_ALLOWED_CIDRS"):
        monkeypatch.delenv(name, raising=False)
    values = {
        "public_url": PUBLIC_URL,
        "owner_password": PASSWORD,
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "redirect_uris": REDIRECT,
    }
    with pytest.raises(ValidationError):
        RemoteAuthSettings(**values)  # type: ignore[arg-type]


def _direct_client(peer: str) -> TestClient:
    mcp = FastMCP("test", transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
    ranges = OpenAIRanges("https://ranges.test", fetch=lambda _url: RANGES)
    assert anyio.run(ranges.refresh)
    return TestClient(
        build_app(mcp, make_settings(), ranges), base_url=PUBLIC_URL, client=(peer, 1), follow_redirects=False
    )


def test_unknown_proxy_forwarding_headers_fail_closed() -> None:
    # A proxy we weren't told about (or a spoof) must not make its own LAN IP count as the client.
    _, challenge = pkce()
    with _direct_client(LAN_IP) as direct:
        assert start_login(direct, challenge, ip=LAN_IP).status_code == 403
        forwarded = direct.get("/authorize", headers={"X-Forwarded-For": STRANGER_IP})
        assert forwarded.status_code == 403


def test_direct_lan_peer_without_headers_can_log_in() -> None:
    _, challenge = pkce()
    with _direct_client(LAN_IP) as direct:
        response = direct.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": CLIENT_ID,
                "redirect_uri": REDIRECT,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
        )
        assert response.status_code == 302


def test_pending_logins_are_capped() -> None:
    from mcp.server.auth.provider import AuthorizationParams
    from pydantic import AnyUrl

    from mcp_email_server.remote_auth.provider import MAX_PENDING_LOGINS, OwnerOAuthProvider

    provider = OwnerOAuthProvider(make_settings())
    params = AuthorizationParams(
        state=None,
        scopes=None,
        code_challenge="x" * 43,
        redirect_uri=AnyUrl(REDIRECT),
        redirect_uri_provided_explicitly=True,
    )

    async def many() -> str:
        url = ""
        for _ in range(MAX_PENDING_LOGINS + 20):
            url = await provider.authorize(provider.client, params)
        return url

    last = anyio.run(many)
    assert len(provider.store.pending) == MAX_PENDING_LOGINS
    assert parse_qs(urlparse(last).query)["id"][0] in provider.store.pending


def test_lockout_rechecked_after_form_is_read() -> None:
    # A guess whose body arrives after a lockout started (concurrent burst) must not succeed.
    from mcp.server.auth.provider import AuthorizationParams
    from pydantic import AnyUrl

    from mcp_email_server.remote_auth.provider import Lockout, OwnerOAuthProvider

    provider = OwnerOAuthProvider(make_settings())
    params = AuthorizationParams(
        state=None,
        scopes=None,
        code_challenge="x" * 43,
        redirect_uri=AnyUrl(REDIRECT),
        redirect_uri_provided_explicitly=True,
    )

    class SlowBodyRequest:
        def __init__(self, lid: str) -> None:
            self.lid = lid

        async def form(self) -> dict[str, str]:
            provider.lockout = Lockout(locked_until=provider._now() + 60)  # lockout starts while body is in flight
            return {"id": self.lid, "password": PASSWORD}

    async def attempt() -> int:
        url = await provider.authorize(provider.client, params)
        lid = parse_qs(urlparse(url).query)["id"][0]
        response = await provider.login_submit(SlowBodyRequest(lid))  # type: ignore[arg-type]
        return response.status_code

    assert anyio.run(attempt) == 429
    assert provider.store.codes == {}


def test_range_fetch_refuses_plain_http() -> None:
    from mcp_email_server.remote_auth.ipgate import _fetch

    with pytest.raises(ValueError):
        _fetch("http://openai.com/chatgpt-connectors.json")


def test_refresh_tracks_creation_time_and_changes() -> None:
    first = json.dumps({"creationTime": "t1", "prefixes": [{"ipv4Prefix": "203.0.113.0/24"}]}).encode()
    second = json.dumps({
        "creationTime": "t2",
        "prefixes": [{"ipv4Prefix": "203.0.113.0/24"}, {"ipv4Prefix": "198.18.0.0/24"}],
    }).encode()
    responses = [first, second]
    ranges = OpenAIRanges("https://ranges.test", fetch=lambda _url: responses.pop(0))
    assert anyio.run(ranges.refresh)
    assert ranges.creation_time == "t1"
    assert anyio.run(ranges.refresh)
    assert ranges.creation_time == "t2"
    assert len(ranges.networks) == 2


def test_default_refresh_is_hourly() -> None:
    assert make_settings().openai_refresh_seconds == 3600
