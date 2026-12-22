"""Fork: Yahoo connect page flow (mcp_email_server/remote_auth/yahoo_connect.py)."""

from __future__ import annotations

import json
import re
import stat
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import anyio
import pytest
from loguru import logger
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.testclient import TestClient

from mcp_email_server import xoauth2, yahoo_tokens
from mcp_email_server.remote_auth.ipgate import IPGate, OpenAIRanges, classify
from mcp_email_server.remote_auth.provider import OwnerOAuthProvider
from mcp_email_server.remote_auth.server import configure_auth
from mcp_email_server.remote_auth.settings import RemoteAuthSettings
from mcp_email_server.remote_auth.yahoo_connect import (
    CALLBACK_PATH,
    CONNECT_PATH,
    YahooConnect,
    YahooTarget,
)
from mcp_email_server.yahoo_oauth import YahooConnectSettings

# Obvious fakes only. Documentation ranges (RFC 5737) stand in for the internet.
PUBLIC_URL = "https://mail.example.test"
PASSWORD = "fake-owner-password-1234"  # noqa: S105
CLIENT_ID = "fake-chatgpt-client"
CLIENT_SECRET = "fake-client-secret-1234"  # noqa: S105
REDIRECT = "https://chatgpt.example.test/connector_oauth_redirect"
PROXY_IP = "192.0.2.10"
LAN_IP = "192.168.50.20"
STRANGER_IP = "203.0.113.9"
RANGES = b'{"prefixes": [{"ipv4Prefix": "198.51.100.0/24"}], "creationTime": "2026-01-01T00:00:00Z"}'
USER = "someone@example.test"
TARGET = YahooTarget(account_name="yahoo", user=USER, host="imap.example.test", port=993, use_ssl=True)
ACCESS = "fake-access-token"
REFRESH = "fake-refresh-token"
CODE = "fake-auth-code"


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


def make_settings() -> RemoteAuthSettings:
    return RemoteAuthSettings(  # type: ignore[call-arg]
        public_url=PUBLIC_URL,
        owner_password=PASSWORD,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        redirect_uris=REDIRECT,
        trusted_proxies=PROXY_IP,
        login_allowed_cidrs="192.168.50.0/24,100.64.0.0/10",
    )


def make_yahoo(tmp_path: Path, **overrides: object) -> YahooConnectSettings:
    values: dict[str, object] = {
        "enabled": True,
        "client_id": "fake-yahoo-client",
        "redirect_uri": "http://127.0.0.1",
        "scope": "mail-w",
        "token_dir": str(tmp_path / "tokens"),
    }
    values.update(overrides)
    return YahooConnectSettings(**values)  # type: ignore[arg-type]


class FakeEndpoint:
    def __init__(self, response: dict | Exception) -> None:
        self.response = response
        self.calls: list[dict[str, list[str]]] = []

    def __call__(self, url: str, body: bytes, headers: dict[str, str]) -> bytes:
        self.calls.append(parse_qs(body.decode()))
        if isinstance(self.response, Exception):
            raise self.response
        return json.dumps(self.response).encode()


def via(ip: str) -> dict[str, str]:
    return {"X-Real-IP": ip}


class Harness:
    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        fetch: FakeEndpoint | None = None,
        verify_ok: bool = True,
        target: YahooTarget | None = TARGET,
        clock: Clock | None = None,
    ) -> None:
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch
        self.settings = make_settings()
        self.provider = OwnerOAuthProvider(self.settings)
        self.clock = clock or Clock()
        self.fetch = fetch or FakeEndpoint({
            "access_token": ACCESS,
            "refresh_token": REFRESH,
            "expires_in": 3600,
            "scope": "mail-w",
        })
        self.verify_calls: list[tuple[YahooTarget, str]] = []
        verify_ok_flag = verify_ok

        async def verify(t: YahooTarget, token: str) -> bool:
            self.verify_calls.append((t, token))
            return verify_ok_flag

        self.reloads = 0
        monkeypatch.setattr(xoauth2, "reload", lambda: setattr(self, "reloads", self.reloads + 1))
        mcp = FastMCP("test", transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
        configure_auth(mcp, self.settings)
        # configure_auth builds its own provider; use that one so the lockout is shared.
        provider = mcp._auth_server_provider
        self.connect = YahooConnect(
            self.settings,
            provider,  # type: ignore[arg-type]
            make_yahoo(tmp_path),
            clock=self.clock,
            fetch=self.fetch,
            verify=verify,
            targets=lambda: target,
        )
        mcp.custom_route(CONNECT_PATH, methods=["GET"])(self.connect.page)
        mcp.custom_route(CONNECT_PATH, methods=["POST"])(self.connect.submit)
        mcp.custom_route(CALLBACK_PATH, methods=["POST"])(self.connect.callback)
        ranges = OpenAIRanges("https://ranges.test", fetch=lambda _url: RANGES)
        anyio.run(ranges.refresh)
        self.app = IPGate(mcp.streamable_http_app(), self.settings, ranges, yahoo_pages=True)

    def client(self, ip: str = LAN_IP) -> TestClient:
        return TestClient(
            self.app,
            base_url=PUBLIC_URL,
            client=(PROXY_IP, 50000),
            follow_redirects=False,
            headers=via(ip),
        )


@pytest.fixture
def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Harness:
    return Harness(tmp_path, monkeypatch)


def open_flow(h: Harness) -> tuple[TestClient, str, str]:
    """Password check then read the auth URL params from the connect page."""
    client = h.client()
    response = client.post(CONNECT_PATH, data={"password": PASSWORD}, headers={"Origin": PUBLIC_URL})
    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith(f"{CONNECT_PATH}?id=")
    page = client.get(location)
    assert page.status_code == 200
    match = re.search(r"href='(https://api\.login\.yahoo\.com/oauth2/request_auth\?[^']+)'", page.text)
    assert match is not None
    url = match.group(1).replace("&amp;", "&")
    query = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
    flow_id = location.split("id=", 1)[1]
    return client, flow_id, query["state"]


def test_gate_classifies_yahoo_paths_as_login() -> None:
    assert classify(CONNECT_PATH) == "login"
    assert classify(CALLBACK_PATH) == "login"
    assert classify(CONNECT_PATH + "/") == "login"


def test_page_blocked_from_internet(harness: Harness) -> None:
    client = harness.client(STRANGER_IP)
    assert client.get(CONNECT_PATH).status_code == 403
    assert client.post(CONNECT_PATH, data={"password": PASSWORD}).status_code == 403
    assert client.post(CALLBACK_PATH, data={}).status_code == 403


def test_page_allowed_from_lan_and_tailscale(harness: Harness) -> None:
    assert harness.client(LAN_IP).get(CONNECT_PATH).status_code == 200
    assert harness.client("100.64.1.5").get(CONNECT_PATH).status_code == 200


def test_password_form_has_security_headers_and_no_secrets(harness: Harness) -> None:
    response = harness.client().get(CONNECT_PATH)
    assert response.headers["cache-control"] == "no-store"
    csp = response.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in csp and "form-action 'self'" in csp
    assert PASSWORD not in response.text
    assert REFRESH not in response.text


def test_wrong_password_and_lockout_shared(harness: Harness) -> None:
    client = harness.client()
    for _ in range(4):
        assert client.post(CONNECT_PATH, data={"password": "wrong"}, headers={"Origin": PUBLIC_URL}).status_code == 401
    assert client.post(CONNECT_PATH, data={"password": "wrong"}, headers={"Origin": PUBLIC_URL}).status_code == 429
    assert client.post(CONNECT_PATH, data={"password": PASSWORD}, headers={"Origin": PUBLIC_URL}).status_code == 429
    assert client.get(CONNECT_PATH).status_code == 429


def test_cross_site_post_rejected(harness: Harness) -> None:
    client = harness.client()
    response = client.post(
        CONNECT_PATH,
        data={"password": PASSWORD},
        headers={"Origin": "https://evil.example.test"},
    )
    assert response.status_code == 403
    response = client.post(
        CONNECT_PATH,
        data={"password": PASSWORD},
        headers={"Origin": PUBLIC_URL, "Sec-Fetch-Site": "cross-site"},
    )
    assert response.status_code == 403
    assert harness.fetch.calls == []


def test_full_connect_saves_tokens_and_reloads(harness: Harness, caplog: pytest.LogCaptureFixture) -> None:
    messages: list[str] = []
    sink = logger.add(lambda m: messages.append(str(m)), level="DEBUG")
    try:
        client, flow_id, state = open_flow(harness)
        pasted = f"http://127.0.0.1/?code={CODE}&state={state}"
        response = client.post(
            CALLBACK_PATH,
            data={"id": flow_id, "pasted": pasted},
            headers={"Origin": PUBLIC_URL},
        )
    finally:
        logger.remove(sink)
    assert response.status_code == 200
    assert "Yahoo connected" in response.text
    assert USER in response.text
    assert ACCESS not in response.text
    assert REFRESH not in response.text
    assert CODE not in response.text
    assert "mail-w" in response.text
    path = Path(harness.tmp_path / "tokens" / "yahoo.json")
    # Account name comes from the token store default when no env account is set.
    files = list((harness.tmp_path / "tokens").glob("*.json"))
    assert len(files) == 1
    path = files[0]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    record = json.loads(path.read_text())
    assert record["refresh_token"] == REFRESH
    assert record["user"] == USER
    assert record["scope"] == "mail-w"
    assert harness.reloads == 1
    assert harness.verify_calls == [(TARGET, ACCESS)]
    assert harness.fetch.calls[0]["code_verifier"]
    joined = "\n".join(messages)
    assert ACCESS not in joined and REFRESH not in joined and CODE not in joined and "127.0.0.1" not in joined
    assert "Yahoo connect: account" in joined


def test_flow_is_single_use(harness: Harness) -> None:
    client, flow_id, state = open_flow(harness)
    body = {"id": flow_id, "pasted": f"http://127.0.0.1/?code={CODE}&state={state}"}
    assert client.post(CALLBACK_PATH, data=body, headers={"Origin": PUBLIC_URL}).status_code == 200
    again = client.post(CALLBACK_PATH, data=body, headers={"Origin": PUBLIC_URL})
    assert again.status_code == 400
    assert len(harness.fetch.calls) == 1


def test_state_mismatch_saves_nothing(harness: Harness) -> None:
    client, flow_id, _state = open_flow(harness)
    response = client.post(
        CALLBACK_PATH,
        data={"id": flow_id, "pasted": "http://127.0.0.1/?code=x&state=wrong"},
        headers={"Origin": PUBLIC_URL},
    )
    assert response.status_code == 400
    assert harness.fetch.calls == []
    assert not list((harness.tmp_path / "tokens").glob("*.json"))


def test_expired_flow_rejected(harness: Harness) -> None:
    client, flow_id, state = open_flow(harness)
    harness.clock.now += 601
    response = client.post(
        CALLBACK_PATH,
        data={"id": flow_id, "pasted": f"http://127.0.0.1/?code={CODE}&state={state}"},
        headers={"Origin": PUBLIC_URL},
    )
    assert response.status_code == 400
    assert harness.fetch.calls == []


def test_mailbox_check_failure_saves_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(tmp_path, monkeypatch, verify_ok=False)
    client, flow_id, state = open_flow(h)
    response = client.post(
        CALLBACK_PATH,
        data={"id": flow_id, "pasted": f"http://127.0.0.1/?code={CODE}&state={state}"},
        headers={"Origin": PUBLIC_URL},
    )
    assert response.status_code == 400
    assert not list((tmp_path / "tokens").glob("*.json"))
    assert h.reloads == 0


def test_exchange_failure_has_no_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(tmp_path, monkeypatch, fetch=FakeEndpoint({"error": "invalid_grant"}))
    client, flow_id, state = open_flow(h)
    response = client.post(
        CALLBACK_PATH,
        data={"id": flow_id, "pasted": f"http://127.0.0.1/?code={CODE}&state={state}"},
        headers={"Origin": PUBLIC_URL},
    )
    assert response.status_code == 502
    assert "invalid_grant" in response.text
    assert CODE not in response.text
    assert not list((tmp_path / "tokens").glob("*.json"))


def test_missing_target_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(tmp_path, monkeypatch, target=None)
    response = h.client().post(CONNECT_PATH, data={"password": PASSWORD}, headers={"Origin": PUBLIC_URL})
    assert response.status_code == 503
    assert PASSWORD not in response.text


def test_callback_rejects_cross_site_and_oversize(harness: Harness) -> None:
    client, flow_id, state = open_flow(harness)
    body = {"id": flow_id, "pasted": f"http://127.0.0.1/?code={CODE}&state={state}"}
    assert client.post(CALLBACK_PATH, data=body, headers={"Origin": "https://evil.example.test"}).status_code == 403
    no_headers = TestClient(
        harness.app, base_url=PUBLIC_URL, client=(PROXY_IP, 50000), follow_redirects=False, headers=via(LAN_IP)
    )
    big = no_headers.post(CALLBACK_PATH, data={"id": flow_id, "pasted": "a" * 20000}, headers={"Origin": PUBLIC_URL})
    assert big.status_code == 400
    assert harness.fetch.calls == []


def test_store_record_roundtrip(tmp_path: Path) -> None:
    record = yahoo_tokens.new_record(
        user=USER,
        client_id="fake-yahoo-client",
        redirect_uri="http://127.0.0.1",
        token_endpoint="https://api.login.yahoo.com/oauth2/get_token",
        scope="mail-w",
        refresh_token=REFRESH,
        now=1234.0,
    )
    yahoo_tokens.save(tmp_path / "tokens", "yahoo", record)
    loaded = yahoo_tokens.load(tmp_path / "tokens", "yahoo")
    assert loaded == record
    yahoo_tokens.update_refresh_token(tmp_path / "tokens", "yahoo", "fake-refresh-2", 2000.0)
    rotated = yahoo_tokens.load(tmp_path / "tokens", "yahoo")
    assert rotated is not None and rotated.refresh_token == "fake-refresh-2"  # noqa: S105
    assert rotated.rotated_at == 2000
    with pytest.raises(yahoo_tokens.YahooTokenStoreError):
        yahoo_tokens.account_file(tmp_path, "../escape")
    assert yahoo_tokens.load(tmp_path / "tokens", "missing") is None


def test_no_target_check_only_after_password(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(tmp_path, monkeypatch, target=None)
    client = h.client()
    wrong = client.post(CONNECT_PATH, data={"password": "wrong"}, headers={"Origin": PUBLIC_URL})
    assert wrong.status_code == 401
    ok = client.post(CONNECT_PATH, data={"password": PASSWORD}, headers={"Origin": PUBLIC_URL})
    assert ok.status_code == 503


def test_origin_matching_request_host_is_accepted(harness: Harness) -> None:
    client = harness.client()
    response = client.post(
        CONNECT_PATH,
        data={"foo": "bar"},
        headers={"Origin": "http://192.168.50.5:9557", "Host": "192.168.50.5:9557"},
    )
    # Origin matches the Host it was sent to, so the password check runs (missing password -> 400).
    assert response.status_code == 400


def test_cross_site_origin_rejected_even_with_custom_host(harness: Harness) -> None:
    client = harness.client()
    response = client.post(
        CONNECT_PATH,
        data={"password": PASSWORD},
        headers={"Origin": "https://evil.example.test", "Host": "192.168.50.5:9557"},
    )
    assert response.status_code == 403


def test_null_origin_with_same_origin_fetch_site_accepted(harness: Harness) -> None:
    # Safari sends Origin: null from a no-referrer page; Sec-Fetch-Site still says same-origin.
    response = harness.client().post(
        CONNECT_PATH,
        data={"foo": "bar"},
        headers={"Origin": "null", "Sec-Fetch-Site": "same-origin"},
    )
    assert response.status_code == 400


def test_null_origin_without_same_origin_fetch_site_rejected(harness: Harness) -> None:
    client = harness.client()
    assert client.post(CONNECT_PATH, data={"foo": "bar"}, headers={"Origin": "null"}).status_code == 403
    assert (
        client.post(
            CONNECT_PATH,
            data={"foo": "bar"},
            headers={"Origin": "null", "Sec-Fetch-Site": "cross-site"},
        ).status_code
        == 403
    )


def test_pages_use_same_origin_referrer_policy(harness: Harness) -> None:
    response = harness.client().get(CONNECT_PATH)
    assert response.headers["referrer-policy"] == "same-origin"
