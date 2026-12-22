"""Fork-only: browser flow that connects a Yahoo mailbox to the server.

Three routes, all behind the login-network IP gate:

- ``GET  /yahoo/connect``          owner password form, or the connect page for a live flow
- ``POST /yahoo/connect``          check password, open a one-time flow
- ``POST /yahoo/connect/callback`` take the pasted ``http://127.0.0.1/?code=...`` URL,
                                   exchange it, prove IMAP login, save tokens

No cookies or sessions: the flow id doubles as the capability for one flow, is single
use, expires, and only exists after the owner password was checked. Pasted URLs, codes and
tokens are never logged or echoed back.
"""

from __future__ import annotations

import html
import secrets
import time
import urllib.parse
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime

import aioimaplib
import anyio
from loguru import logger
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mcp_email_server import xoauth2, yahoo_accounts, yahoo_oauth, yahoo_tokens
from mcp_email_server.config import get_settings
from mcp_email_server.remote_auth.provider import SECURITY_HEADERS, OwnerOAuthProvider
from mcp_email_server.remote_auth.settings import RemoteAuthSettings

CONNECT_PATH = "/yahoo/connect"
CALLBACK_PATH = "/yahoo/connect/callback"
YAHOO_PATHS = (CONNECT_PATH, CALLBACK_PATH)
MAX_PENDING_FLOWS = 20
IMAP_VERIFY_TIMEOUT_SECONDS = 20


@dataclass(frozen=True)
class YahooTarget:
    account_name: str
    user: str
    host: str
    port: int
    use_ssl: bool


@dataclass
class ConnectFlow:
    verifier: str
    state: str
    challenge: str
    target: YahooTarget
    expires_at: float


def resolve_target() -> YahooTarget | None:
    """Find the configured account that logs in with XOAUTH2 and its IMAP endpoint."""
    try:
        oauth = xoauth2.settings()
    except Exception:
        return None
    if not oauth.enabled or not oauth.user:
        return None
    user = oauth.user
    try:
        settings = get_settings()
    except Exception:
        return None
    for account in settings.emails:
        incoming = account.incoming
        if incoming.user_name.casefold() == user.casefold() or account.email_address.casefold() == user.casefold():
            return YahooTarget(
                account_name=account.account_name,
                user=user,
                host=incoming.host,
                port=incoming.port,
                use_ssl=incoming.use_ssl,
            )
    return None


def inbox_target(address: str) -> YahooTarget | None:
    """With several inboxes: the target for any address, on the same mail server as the first inbox."""
    first = resolve_target()
    if first is None:
        return None
    return replace(first, account_name=yahoo_accounts.account_id(address), user=address)


async def verify_imap(target: YahooTarget, access_token: str) -> bool:
    """Prove the token really belongs to the configured mailbox with one XOAUTH2 login."""
    imap_class = aioimaplib.IMAP4_SSL if target.use_ssl else aioimaplib.IMAP4
    imap = imap_class(target.host, target.port, timeout=IMAP_VERIFY_TIMEOUT_SECONDS)
    try:
        await imap._client_task
        await imap.wait_hello_from_server()
        response = await imap.xoauth2(target.user, access_token)  # type: ignore[arg-type]
        return getattr(response, "result", None) == "OK"
    except Exception:
        return False
    finally:
        with suppress(Exception):
            await imap.logout()


def _page(body: str, status: int = 200) -> HTMLResponse:
    doc = (
        "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'><title>Connect Yahoo</title>"
        "<style>body{font:16px system-ui,sans-serif;max-width:560px;margin:10vh auto;padding:0 16px}"
        "input,button{font:inherit;width:100%;padding:10px;margin-top:8px;box-sizing:border-box}"
        "textarea{font:14px ui-monospace,monospace;width:100%;padding:10px;margin-top:8px;box-sizing:border-box;"
        "word-break:break-all}code{word-break:break-all}</style></head>"
        f"<body>{body}</body></html>"
    )
    return HTMLResponse(doc, status_code=status, headers=SECURITY_HEADERS)


def _denied(message: str, status: int = 400) -> HTMLResponse:
    return _page(f"<p>{html.escape(message)}</p>", status)


class YahooConnect:
    def __init__(
        self,
        settings: RemoteAuthSettings,
        provider: OwnerOAuthProvider,
        yahoo: yahoo_oauth.YahooConnectSettings,
        *,
        clock: Callable[[], float] = time.time,
        fetch: yahoo_oauth.Fetch = yahoo_oauth._post,
        verify: Callable[[YahooTarget, str], Awaitable[bool]] = verify_imap,
        targets: Callable[[], YahooTarget | None] = resolve_target,
        on_connected: Callable[[], None] | None = None,
    ) -> None:
        self.settings = settings
        self.provider = provider
        self.yahoo = yahoo
        self._clock = clock
        self._fetch = fetch
        self._verify = verify
        self._targets = targets
        self._on_connected = on_connected
        self._flows: dict[str, ConnectFlow] = {}

    def _now(self) -> float:
        return self._clock()

    def _purge(self) -> None:
        now = self._now()
        for key in [k for k, v in self._flows.items() if v.expires_at <= now]:
            del self._flows[key]

    def _same_origin_post(self, request: Request) -> bool:
        """Reject cross-site form posts. Browsers always send Origin on POST.

        Accept the Origin host when it matches the configured public host or the Host the
        request actually arrived with, so opening the page via another home/Tailscale name
        still works. A cross-site form keeps its own Origin and is refused.
        """
        site = request.headers.get("sec-fetch-site")
        if site is not None and site.casefold() not in {"same-origin", "none"}:
            logger.info("Yahoo connect: rejected POST (sec-fetch-site {})", site[:32])
            return False
        origin = request.headers.get("origin")
        if origin is None:
            return True
        stripped = origin.strip()
        if stripped.casefold() == "null":
            # Safari sends an opaque origin from no-referrer pages. Only trust it when the
            # browser itself marks the request same-origin; otherwise treat it as invalid.
            return site is not None and site.casefold() == "same-origin"
        parsed = urllib.parse.urlparse(stripped)
        origin_host = parsed.netloc.casefold() if parsed.scheme in {"http", "https"} else ""
        public_host = urllib.parse.urlparse(self.settings.base_url).netloc.casefold()
        request_host = request.headers.get("host", "").casefold()
        if not origin_host or (origin_host != public_host and origin_host != request_host):
            logger.info("Yahoo connect: rejected POST (origin {})", (origin_host or stripped[:40])[:64])
            return False
        return True

    # ---- pages -----------------------------------------------------------
    def _password_page(self) -> HTMLResponse:
        address_field = (
            "<label for='address'>Yahoo address to add or reconnect</label>"
            "<input id='address' name='address' type='email' autocomplete='off' required>"
            if self.yahoo.multi_account
            else ""
        )
        return _page(
            "<h1>Connect Yahoo</h1>"
            f"<form method='post' action='{CONNECT_PATH}'>{address_field}"
            "<label for='password'>Owner password</label>"
            "<input id='password' name='password' type='password' autocomplete='current-password' required autofocus>"
            "<button type='submit'>Continue</button></form>"
        )

    def _connect_page(self, flow_id: str, flow: ConnectFlow) -> HTMLResponse:
        auth_url = yahoo_oauth.build_auth_url(self.yahoo, flow.state, flow.challenge)
        escaped_url = html.escape(auth_url, quote=True)
        return _page(
            "<h1>Connect Yahoo</h1>"
            f"<p>Mailbox: <strong>{html.escape(flow.target.user)}</strong></p>"
            f"<p>1. <a href='{escaped_url}' target='_blank' rel='noreferrer noopener'>Sign in to Yahoo</a> "
            "with that address and approve access.</p>"
            "<p>2. The browser then lands on a <code>http://127.0.0.1/?code=...</code> page that does not load. "
            "Copy the full URL from the address bar and paste it here.</p>"
            f"<form method='post' action='{CALLBACK_PATH}'>"
            f"<input type='hidden' name='id' value='{html.escape(flow_id, quote=True)}'>"
            "<label for='pasted'>Redirect URL</label>"
            "<textarea id='pasted' name='pasted' rows='4' autocomplete='off' spellcheck='false' required></textarea>"
            "<button type='submit'>Connect</button></form>"
        )

    # ---- routes ----------------------------------------------------------
    async def page(self, request: Request) -> Response:
        self._purge()
        if self.provider.lockout_active():
            return _page("<p>Too many wrong passwords. Try again later.</p>", 429)
        flow_id = request.query_params.get("id", "")
        flow = self._flows.get(flow_id)
        if flow is not None:
            return self._connect_page(flow_id, flow)
        return self._password_page()

    def _target_for(self, address: object) -> YahooTarget | None:
        """The mailbox to connect: the typed address with several inboxes, otherwise the configured one."""
        if not self.yahoo.multi_account:
            return self._targets()
        cleaned = yahoo_accounts.clean_address(address) if isinstance(address, str) else None
        if cleaned is None:
            raise ValueError("That is not an email address.")
        known = yahoo_accounts.inboxes()
        if cleaned not in known.values() and len(known) >= yahoo_accounts.MAX_INBOXES:
            raise ValueError(f"This server already has {yahoo_accounts.MAX_INBOXES} inboxes.")
        return inbox_target(cleaned)

    async def submit(self, request: Request) -> Response:
        self._purge()
        if not self._same_origin_post(request):
            return _denied("Cross-site form posts are not allowed.", 403)
        if self.provider.lockout_active():
            return _page("<p>Too many wrong passwords. Try again later.</p>", 429)
        form = await request.form()
        password = form.get("password")
        if not isinstance(password, str):
            return _denied("Bad request.")
        result = self.provider.check_owner_password(password)
        if result == "locked":
            return _page("<p>Too many wrong passwords. Try again later.</p>", 429)
        if result == "wrong":
            return _page(
                f"<p>Wrong password.</p><p><a href='{CONNECT_PATH}'>Try again</a></p>",
                401,
            )
        try:
            target = self._target_for(form.get("address"))
        except ValueError as exc:
            return _denied(str(exc))
        if target is None:
            return _denied("No XOAUTH2 account is configured on the server.", 503)
        self._purge()
        if len(self._flows) >= MAX_PENDING_FLOWS:
            oldest = min(self._flows, key=lambda key: self._flows[key].expires_at)
            del self._flows[oldest]
        verifier, challenge = yahoo_oauth.new_pkce()
        flow_id = secrets.token_urlsafe(32)
        self._flows[flow_id] = ConnectFlow(
            verifier=verifier,
            state=yahoo_oauth.new_state(),
            challenge=challenge,
            target=target,
            expires_at=self._now() + self.yahoo.flow_ttl_seconds,
        )
        return RedirectResponse(f"{CONNECT_PATH}?id={flow_id}", status_code=303, headers={"Cache-Control": "no-store"})

    async def callback(self, request: Request) -> Response:
        self._purge()
        if not self._same_origin_post(request):
            return _denied("Cross-site form posts are not allowed.", 403)
        form = await request.form()
        flow_id = form.get("id")
        pasted = form.get("pasted")
        if not isinstance(flow_id, str) or not isinstance(pasted, str):
            return _denied("Bad request.")
        if len(pasted) > 16 * 1024:
            return _denied("Pasted URL is too long.")
        # Single use: the flow is gone whatever happens next.
        flow = self._flows.pop(flow_id, None)
        if flow is None:
            return _denied("This connect link has expired. Start again.")
        try:
            code = yahoo_oauth.parse_redirect(pasted, flow.state)
        except yahoo_oauth.YahooOAuthError as exc:
            logger.info("Yahoo connect: callback rejected ({})", type(exc).__name__)
            return _denied(f"{exc}. Start again.")
        try:
            tokens = await anyio.to_thread.run_sync(
                lambda: yahoo_oauth.exchange_code(self.yahoo, code, flow.verifier, self._fetch)
            )
        except yahoo_oauth.YahooOAuthError as exc:
            logger.warning("Yahoo connect: token exchange failed ({})", type(exc).__name__)
            return _denied(f"Yahoo sign-in failed: {exc}. Start again.", 502)
        if not await self._verify(flow.target, str(tokens["access_token"])):
            logger.warning("Yahoo connect: mailbox check failed for account {}", flow.target.account_name)
            return _denied("That Yahoo account did not pass the mailbox check for the configured address.", 400)
        record = yahoo_tokens.new_record(
            user=flow.target.user,
            client_id=self.yahoo.client_id,
            redirect_uri=self.yahoo.redirect_uri,
            token_endpoint=self.yahoo.token_endpoint,
            scope=self.yahoo.scope,
            refresh_token=str(tokens["refresh_token"]),
            now=self._now(),
        )
        try:
            await anyio.to_thread.run_sync(
                lambda: yahoo_tokens.save(self.yahoo.token_dir, flow.target.account_name, record)
            )
        except yahoo_tokens.YahooTokenStoreError as exc:
            logger.error("Yahoo connect: could not store tokens for account {} ({})", flow.target.account_name, exc)
            return _denied("Could not save the tokens on the server.", 500)
        xoauth2.reload()
        if self._on_connected is not None:
            self._on_connected()
        connected = datetime.fromtimestamp(record.connected_at, tz=UTC).strftime("%Y-%m-%d %H:%M UTC")
        logger.info(
            "Yahoo connect: account {} connected (scope {})",
            flow.target.account_name,
            yahoo_oauth.scopes_summary(self.yahoo.scope),
        )
        return _page(
            "<h1>Yahoo connected</h1>"
            f"<p>Mailbox: <strong>{html.escape(flow.target.user)}</strong></p>"
            f"<p>Account: <code>{html.escape(flow.target.account_name)}</code></p>"
            f"<p>Connected: {connected}</p>"
            f"<p>Scope: <code>{html.escape(self.yahoo.scope)}</code> (read mail only on our side; "
            "Yahoo offers no read-only mail scope)</p>"
            "<p>The server uses the new token on the next mail request. Its emails load in the background, newest first. "
            "<a href='/yahoo/status'>See how far it is</a>.</p>"
        )
