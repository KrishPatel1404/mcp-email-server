"""Fork: several Yahoo inboxes, one per ChatGPT login. The point of these tests is that no login reaches another inbox."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import stat
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.testclient import TestClient

from mcp_email_server import xoauth2, yahoo_accounts, yahoo_tokens
from mcp_email_server.config import clear_settings_cache, get_settings
from mcp_email_server.mail_engine import connection
from mcp_email_server.mail_engine.engine import MailEngine
from mcp_email_server.mail_engine.settings import MailEngineSettings
from mcp_email_server.mail_engine.tools import ENGINE_TOOLS, MailTools
from mcp_email_server.remote_auth import server as remote_server
from mcp_email_server.remote_auth import yahoo_connect
from mcp_email_server.remote_auth.ipgate import OpenAIRanges
from mcp_email_server.yahoo_oauth import YahooConnectSettings
from tests import test_remote_auth as auth
from tests.test_mail_engine import FakeClient, FakeServer, build

ANNA, BEN = "anna@example.test", "ben@example.test"
BEN_ID = f"inbox-{hashlib.sha256(BEN.encode()).hexdigest()[:12]}"


def record(user: str) -> yahoo_tokens.YahooTokenRecord:
    return yahoo_tokens.new_record(
        user=user,
        client_id="fake-yahoo-client",
        redirect_uri="http://127.0.0.1",
        token_endpoint="https://token.example.test",
        scope="mail-w",
        refresh_token=f"fake-refresh-{user}",
        now=1,
    )


@pytest.fixture
def token_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    folder = tmp_path / "yahoo"
    for name, value in {
        "MCP_YAHOO_ENABLED": "1",
        "MCP_YAHOO_MULTI_ACCOUNT": "1",
        "MCP_YAHOO_CLIENT_ID": "fake-yahoo-client",
        "MCP_YAHOO_TOKEN_DIR": str(folder),
        "MCP_XOAUTH2_ENABLED": "1",
        "MCP_XOAUTH2_USER": ANNA,
        "MCP_XOAUTH2_CLIENT_ID": "fake-yahoo-client",
        "MCP_XOAUTH2_REFRESH_TOKEN": "fake-seed-token",
        "MCP_EMAIL_SERVER_ACCOUNT_NAME": "yahoo",
        "MCP_EMAIL_SERVER_EMAIL_ADDRESS": ANNA,
        "MCP_EMAIL_SERVER_PASSWORD": "fake",
        "MCP_EMAIL_SERVER_IMAP_HOST": "imap.example.test",
        "MCP_EMAIL_SERVER_ALLOWED_MUTATIONS": "draft",
        "MCP_EMAIL_SERVER_ALLOWED_RECIPIENTS": "*",
    }.items():
        monkeypatch.setenv(name, value)
    yahoo_tokens.save(folder, "yahoo", record(ANNA))
    yahoo_tokens.save(folder, BEN_ID, record(BEN))
    xoauth2.reset_for_tests()
    get_settings(reload=True)
    yield folder
    xoauth2.reset_for_tests()
    clear_settings_cache()


class Site:
    """The whole server: sign-in, IP gate, tools, with one fake mail server per inbox."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.mail = {"yahoo": FakeServer(), BEN_ID: FakeServer()}
        self.mail["yahoo"].add(build("Bank <bank@example.test>", "Anna secret", to=ANNA))
        self.mail[BEN_ID].add(build("Shop <shop@example.test>", "Ben secret", to=BEN))
        settings = MailEngineSettings(enabled=True, cache_path=str(tmp_path / "mail" / "index.sqlite3"))
        self.tools = MailTools(settings)
        for name, address in (("yahoo", ANNA), (BEN_ID, BEN)):
            self.tools._engines[name] = MailEngine(
                name,
                lambda name=name: FakeClient(self.mail[name]),  # type: ignore[misc]
                settings,
                own_addresses=[address],
                allowed_senders=list,
            )
        monkeypatch.setattr(remote_server, "MailTools", lambda _settings: self.tools)

        async def logged_in(*_: Any) -> None:
            """The Yahoo login itself is tested on its own below."""

        monkeypatch.setattr(connection, "_imap_login", logged_in)
        self.logins = tmp_path / "logins.json"
        self.http = self.start()

    def start(self, **overrides: object) -> TestClient:
        """Start the server. Doing it again is a restart."""
        mcp = FastMCP("test", transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))

        @mcp.tool()
        def list_available_accounts() -> list[str]:
            return [ANNA, BEN]

        @mcp.resource("email://{account_name}")
        def account(account_name: str) -> str:
            return account_name

        mail_tools = remote_server.configure_mail_engine(mcp, MailEngineSettings(enabled=True), {"draft"})
        assert mail_tools is not None
        remote_server.lock_to_inbox(mcp, mail_tools)
        ranges = OpenAIRanges("https://ranges.test", fetch=lambda _url: auth.RANGES)
        assert asyncio.run(ranges.refresh())
        app = remote_server.build_app(
            mcp, auth.make_settings(logins_path=str(self.logins), **overrides), ranges, YahooConnectSettings()
        )
        self.provider: Any = mcp._auth_server_provider
        return TestClient(app, base_url=auth.PUBLIC_URL, client=(auth.PROXY_IP, 50000), follow_redirects=False)

    def pick_page(self) -> tuple[str, str, str]:
        verifier, challenge = auth.pkce()
        login = auth.login_id(auth.start_login(self.http, challenge))
        page = self.http.post("/login", data={"id": login, "password": auth.PASSWORD}, headers=auth.via(auth.LAN_IP))
        assert page.status_code == 200
        assert ANNA in page.text and BEN in page.text
        ticket = re.search(r"name='ticket' value='([^']+)'", page.text)
        assert ticket
        return login, ticket[1], verifier

    def sign_in(self, inbox: str) -> dict[str, Any]:
        login, ticket, verifier = self.pick_page()
        done = self.http.post(
            "/login", data={"id": login, "ticket": ticket, "inbox": inbox}, headers=auth.via(auth.LAN_IP)
        )
        assert done.status_code == 303
        code = parse_qs(urlparse(done.headers["location"]).query)["code"][0]
        return self.token(
            grant_type="authorization_code", code=code, redirect_uri=auth.REDIRECT, code_verifier=verifier
        ).json()

    def token(self, **form: str) -> Any:
        form |= {"client_id": auth.CLIENT_ID, "client_secret": auth.CLIENT_SECRET}
        return self.http.post("/token", data=form, headers=auth.via(auth.OPENAI_IP))

    def post(self, login: dict[str, Any], method: str, params: dict[str, Any]) -> Any:
        return self.http.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            headers={
                **auth.MCP_HEADERS,
                **auth.via(auth.OPENAI_IP),
                "Authorization": f"Bearer {login['access_token']}",
            },
        )

    def call(self, login: dict[str, Any], tool: str, **arguments: Any) -> dict[str, Any]:
        response = self.post(login, "tools/call", {"name": tool, "arguments": arguments})
        assert response.status_code == 200, response.text
        return response.json()["result"]


@pytest.fixture
def site(token_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    made = Site(tmp_path, monkeypatch)
    with made.http:
        yield made


def test_each_login_goes_straight_to_its_own_inbox(site: Site) -> None:
    anna, ben = site.sign_in("yahoo"), site.sign_in(BEN_ID)
    for login, own, other in ((anna, "Anna secret", "Ben secret"), (ben, "Ben secret", "Anna secret")):
        for tool, arguments in {
            "list_emails_metadata": {},
            "get_emails_content": {"email_ids": ["1"]},
            "get_email_thread": {"email_id": "1"},
        }.items():
            text = json.dumps(site.call(login, tool, **arguments))
            assert own in text
            assert other not in text
        search = json.dumps(site.call(login, "list_emails_metadata", query="secret", mailbox="all"))
        assert own in search and other not in search
    assert site.call(ben, "list_mailboxes")["structuredContent"]["inbox_address"] == BEN


@pytest.mark.parametrize("asked", [ANNA, "yahoo", "anything"])
@pytest.mark.parametrize("tool", sorted(ENGINE_TOOLS))
def test_asking_for_another_inbox_by_name_is_refused(site: Site, asked: str, tool: str) -> None:
    ben = site.sign_in(BEN_ID)
    arguments = {
        "get_emails_content": {"email_ids": ["1"]},
        "get_email_thread": {"email_id": "1"},
        "get_attachment": {"email_ids": ["1"]},
        "save_draft": {"subject": "Hi", "body": "Hi"},
        "draft_reply": {"email_id": "1", "body": "Hi"},
    }.get(tool, {})
    result = site.call(ben, tool, account_name=asked, **arguments)
    assert result["isError"]
    assert "Anna" not in json.dumps(result)
    assert "only has its own inbox" in json.dumps(result)
    assert site.mail["yahoo"].commands == []


def test_drafts_land_in_the_right_inbox(site: Site) -> None:
    ben = site.sign_in(BEN_ID)
    result = site.call(ben, "draft_reply", email_id="1", body="Thanks")
    assert result["structuredContent"]["status"] == "saved in Drafts, not sent"
    assert site.mail["yahoo"].folders["Draft"] == {}
    raw = site.mail[BEN_ID].folders["Draft"][1][0].decode()
    assert BEN in raw and ANNA not in raw


def test_requests_at_the_same_time_do_not_mix(site: Site) -> None:
    logins = [(site.sign_in("yahoo"), "Anna secret"), (site.sign_in(BEN_ID), "Ben secret")] * 20
    with ThreadPoolExecutor(8) as pool:
        texts = list(pool.map(lambda pair: json.dumps(site.call(pair[0], "list_emails_metadata")), logins))
    for (_, own), text in zip(logins, texts, strict=True):
        other = "Ben secret" if own == "Anna secret" else "Anna secret"
        assert own in text and other not in text


def test_only_inbox_tools_are_offered(site: Site) -> None:
    ben = site.sign_in(BEN_ID)
    tools = site.post(ben, "tools/list", {}).json()["result"]["tools"]
    assert {tool["name"] for tool in tools} == ENGINE_TOOLS
    assert all("account_name" not in json.dumps(tool["inputSchema"]) for tool in tools)
    assert site.call(ben, "list_available_accounts")["isError"]
    assert site.post(ben, "resources/list", {}).json()["result"]["resources"] == []
    assert site.post(ben, "resources/templates/list", {}).json()["result"]["resourceTemplates"] == []
    assert "error" in site.post(ben, "resources/read", {"uri": f"email://{ANNA}"}).json()


def test_real_catalog_is_reduced_too(token_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp_email_server.app import mcp

    monkeypatch.setattr(mcp._tool_manager, "_tools", dict(mcp._tool_manager._tools))
    for part in ("_resources", "_templates"):
        monkeypatch.setattr(mcp._resource_manager, part, dict(getattr(mcp._resource_manager, part)))
    monkeypatch.setattr(mcp._mcp_server, "instructions", mcp._mcp_server.instructions)
    tools = MailTools(MailEngineSettings(enabled=True))
    tools.register(mcp, drafts=True)
    remote_server.lock_to_inbox(mcp, tools)
    assert set(mcp._tool_manager._tools) == ENGINE_TOOLS
    assert not mcp._resource_manager._resources and not mcp._resource_manager._templates
    assert not mcp._prompt_manager._prompts


def test_refresh_keeps_the_inbox(site: Site) -> None:
    ben = site.sign_in(BEN_ID)
    renewed = site.token(grant_type="refresh_token", refresh_token=ben["refresh_token"]).json()
    assert "Ben secret" in json.dumps(site.call(renewed, "list_emails_metadata"))
    assert site.token(grant_type="refresh_token", refresh_token=ben["refresh_token"]).status_code == 400


def test_picking_needs_the_password_and_a_real_inbox(site: Site) -> None:
    _, challenge = auth.pkce()
    login = auth.login_id(auth.start_login(site.http, challenge))
    lan = auth.via(auth.LAN_IP)
    before = site.http.get("/login", params={"id": login}, headers=lan)
    assert ANNA not in before.text and BEN not in before.text  # addresses only show after the password
    for ticket in ("", "guess"):
        data = {"id": login, "ticket": ticket, "inbox": BEN_ID}
        assert site.http.post("/login", data=data, headers=lan).status_code == 400
    login, ticket, _ = site.pick_page()
    for inbox in ("owner", "nobody", ""):
        data = {"id": login, "ticket": ticket, "inbox": inbox}
        assert site.http.post("/login", data=data, headers=lan).status_code == 400
    data = {"id": login, "ticket": ticket, "inbox": BEN_ID}
    assert site.http.post("/login", data=data, headers=lan).status_code == 303
    assert site.http.post("/login", data=data, headers=lan).status_code == 400  # single use


def test_removing_an_inbox_ends_its_logins(site: Site, token_dir: Path) -> None:
    anna, ben = site.sign_in("yahoo"), site.sign_in(BEN_ID)
    (token_dir / f"{BEN_ID}.json").unlink()
    assert site.post(ben, "tools/list", {}).status_code == 401
    assert site.token(grant_type="refresh_token", refresh_token=ben["refresh_token"]).status_code == 400
    assert site.post(anna, "tools/list", {}).status_code == 200


def test_logins_survive_a_restart_but_not_a_password_change(site: Site) -> None:
    ben = site.sign_in(BEN_ID)
    saved = site.logins.read_text()
    assert stat.S_IMODE(site.logins.stat().st_mode) == 0o600
    assert ben["access_token"] not in saved and ben["refresh_token"] not in saved
    assert auth.PASSWORD not in saved and auth.CLIENT_SECRET not in saved
    site.http.__exit__(None, None, None)
    with site.start() as site.http:
        assert "Ben secret" in json.dumps(site.call(ben, "list_emails_metadata"))
        stolen = next(iter(json.loads(saved)["access"]))
        assert site.post({"access_token": stolen}, "tools/list", {}).status_code == 401  # a hash is no token
        renewed = site.token(grant_type="refresh_token", refresh_token=ben["refresh_token"])
        assert renewed.status_code == 200
    with site.start(owner_password="another-fake-password-9876") as site.http:
        assert site.post(renewed.json(), "tools/list", {}).status_code == 401
    site.logins.write_text("{broken")
    with site.start() as site.http:
        assert site.post(renewed.json(), "tools/list", {}).status_code == 401
    site.http = site.start()
    site.http.__enter__()


def test_single_inbox_login_is_worthless_with_several(site: Site) -> None:
    """A login saved before this was switched on has no inbox, so it must not fall through to one."""
    issued = None
    with pytest.raises(Exception, match="no longer connected"):
        issued = site.provider._issue(auth.CLIENT_ID, ["mail"], "owner")
    assert issued is None


# Accounts and Yahoo tokens


def test_connected_inboxes_become_accounts(token_dir: Path) -> None:
    accounts = {account.account_name: account for account in get_settings().emails}
    assert set(accounts) == {"yahoo", BEN_ID}
    ben = accounts[BEN_ID]
    assert ben.email_address == ben.incoming.user_name == BEN
    assert ben.incoming.host == "imap.example.test"
    assert ben.outgoing is None
    assert BEN not in BEN_ID


def test_off_by_default(token_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MCP_YAHOO_MULTI_ACCOUNT")
    assert [account.account_name for account in get_settings(reload=True).emails] == ["yahoo"]
    assert not xoauth2.applies_to(BEN)


def test_every_inbox_uses_its_own_yahoo_token(token_dir: Path) -> None:
    assert xoauth2.manager(ANNA)._refresh_token == f"fake-refresh-{ANNA}"
    assert xoauth2.manager(BEN.upper())._refresh_token == f"fake-refresh-{BEN}"
    xoauth2.manager(BEN)._save_refresh_token("fake-rotated")
    anna, ben = (yahoo_tokens.load(token_dir, name) for name in ("yahoo", BEN_ID))
    assert anna and anna.refresh_token == f"fake-refresh-{ANNA}"
    assert ben and ben.refresh_token == "fake-rotated"  # noqa: S105


def test_unknown_inbox_never_borrows_a_token_or_password(token_dir: Path) -> None:
    assert xoauth2.applies_to("stranger@example.test")  # so no password login either
    with pytest.raises(xoauth2.XOAuth2Error, match="not connected"):
        xoauth2.manager("stranger@example.test")


@pytest.mark.parametrize(
    "value", ["", "no", "a@b", "a b@example.test", "../x@example.test", "<x>@example.test", "a@b.c\n@d.e"]
)
def test_bad_addresses(value: str) -> None:
    assert yahoo_accounts.clean_address(value) is None


def test_connect_page_adds_an_inbox_while_running(site: Site, token_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lan, cara = auth.via(auth.LAN_IP), "cara@example.test"
    verified: list[str] = []

    async def verify(target: yahoo_connect.YahooTarget, _token: str) -> bool:
        verified.append(target.user)
        return True

    connect = yahoo_connect.YahooConnect(
        auth.make_settings(),
        site.provider,
        YahooConnectSettings(),
        fetch=lambda *_: json.dumps({"access_token": "fake", "refresh_token": "fake-cara"}).encode(),
        verify=verify,
        on_connected=site.tools.accounts_changed,
    )
    from starlette.applications import Starlette
    from starlette.routing import Route

    routes = [
        Route("/yahoo/connect", connect.page, methods=["GET"]),
        Route("/yahoo/connect", connect.submit, methods=["POST"]),
        Route("/yahoo/connect/callback", connect.callback, methods=["POST"]),
    ]
    with TestClient(Starlette(routes=routes), base_url=auth.PUBLIC_URL, follow_redirects=False) as http:
        assert "name='address'" in http.get("/yahoo/connect", headers=lan).text
        bad = http.post("/yahoo/connect", data={"address": "nope", "password": auth.PASSWORD})
        assert bad.status_code == 400
        started = http.post("/yahoo/connect", data={"address": " Cara@Example.test ", "password": auth.PASSWORD})
        assert started.status_code == 303
        flow = parse_qs(urlparse(started.headers["location"]).query)["id"][0]
        state = connect._flows[flow].state
        done = http.post(
            "/yahoo/connect/callback", data={"id": flow, "pasted": f"http://127.0.0.1/?code=fake&state={state}"}
        )
        assert done.status_code == 200, done.text
    assert verified == [cara]
    name = yahoo_accounts.account_id(cara)
    assert yahoo_accounts.inboxes() == {"yahoo": ANNA, BEN_ID: BEN, name: cara}
    assert name in site.tools.account_names()


def test_background_starts_for_new_inboxes(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[str] = []

    async def fake(self: MailEngine) -> None:
        started.append(self.account)
        await asyncio.sleep(60)

    monkeypatch.setattr(MailEngine, "run_forever", fake)
    names = ["yahoo"]
    monkeypatch.setattr(site.tools, "account_names", lambda: names)

    async def work() -> None:
        site.tools._changed = asyncio.Event()
        task = asyncio.create_task(site.tools.run_forever())
        await asyncio.sleep(0.01)
        names.append(BEN_ID)
        site.tools.accounts_changed()
        await asyncio.sleep(0.01)
        task.cancel()

    asyncio.run(work())
    assert started == ["yahoo", BEN_ID]


@pytest.mark.parametrize("pages", [False, True])
def test_yahoo_pages_are_off_unless_asked_for(site: Any, monkeypatch: pytest.MonkeyPatch, pages: bool) -> None:
    if pages:
        monkeypatch.setenv("MCP_YAHOO_PAGES", "1")
    else:
        monkeypatch.delenv("MCP_YAHOO_PAGES", raising=False)
    http = site.start()
    for address, connect in ((auth.LAN_IP, 200 if pages else 404), ("8.8.8.8", 403 if pages else 404)):
        where = {"X-Real-IP": address}
        assert http.get("/yahoo/connect", headers=where).status_code == connect
        assert http.get("/yahoo/connect/", headers=where).status_code != 200
        assert http.post("/yahoo/connect", headers=where, data={}).status_code != 200
        if not pages:
            assert http.post("/yahoo/connect/callback", headers=where, data={}).status_code == 404
            assert http.get("/yahoo/status", headers=where).status_code == 404
    # Signing in from ChatGPT still needs the login page.
    assert http.get("/login", headers=auth.via(auth.LAN_IP)).status_code != 404
