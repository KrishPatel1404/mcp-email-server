"""Single-owner OAuth 2.1 authorization server for the MCP SDK's built-in auth routes.

The SDK handles discovery metadata, PKCE (S256) verification, redirect URI matching,
client authentication and bearer checks. This provider adds:

- one static client (no dynamic registration),
- a password login page for the owner with a lockout,
- short-lived opaque access tokens and rotating refresh tokens, stored as hashes in memory and optionally on disk,
- with several inboxes: a page to pick one, which stays tied to that login.
"""

from __future__ import annotations

import hmac
import html
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mcp_email_server.remote_auth.logins import LoginFile, digest
from mcp_email_server.remote_auth.settings import RemoteAuthSettings

LOGIN_PATH = "/login"
OWNER_SUBJECT = "owner"
MAX_PENDING_LOGINS = 100
PURGE_INTERVAL_SECONDS = 30
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}


@dataclass
class PendingLogin:
    client_id: str
    params: AuthorizationParams
    expires_at: float
    ticket: str = ""  # set once the password was right, needed to pick an inbox


@dataclass
class Lockout:
    failures: int = 0
    locked_until: float = 0.0


@dataclass
class TokenStore:
    pending: dict[str, PendingLogin] = field(default_factory=dict)
    codes: dict[str, AuthorizationCode] = field(default_factory=dict)
    access: dict[str, AccessToken] = field(default_factory=dict)
    refresh: dict[str, RefreshToken] = field(default_factory=dict)


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


class OwnerOAuthProvider:
    def __init__(
        self,
        settings: RemoteAuthSettings,
        clock: Callable[[], float] = time.time,
        *,
        inboxes: Callable[[], dict[str, str]] | None = None,
    ) -> None:
        """``inboxes`` returns ``{account id: address}``. With it, every login belongs to exactly one inbox."""
        self.settings = settings
        self._clock = clock
        self._inboxes = inboxes
        self.store = TokenStore()
        self._file: LoginFile | None = None
        if settings.logins_path:
            secret = f"{settings.owner_password.get_secret_value()}\n{settings.client_secret.get_secret_value()}"
            self._file = LoginFile(settings.logins_path, secret)
            self.store.access, self.store.refresh = self._file.load()
        self.lockout = Lockout()
        self._last_purge = 0.0
        self.client = OAuthClientInformationFull(
            client_id=settings.client_id,
            client_secret=settings.client_secret.get_secret_value(),
            redirect_uris=[AnyUrl(uri) for uri in settings.redirect_uri_list],
            token_endpoint_auth_method=settings.client_auth_method,
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            scope=settings.scope,
        )

    # ---- helpers -------------------------------------------------------
    def _now(self) -> float:
        return self._clock()

    def _purge(self) -> None:
        now = self._now()
        if now - self._last_purge < PURGE_INTERVAL_SECONDS:
            return
        self._last_purge = now
        s = self.store
        s.pending = {k: v for k, v in s.pending.items() if v.expires_at > now}
        s.codes = {k: v for k, v in s.codes.items() if v.expires_at > now}
        s.access = {k: v for k, v in s.access.items() if v.expires_at is None or v.expires_at > now}
        s.refresh = {k: v for k, v in s.refresh.items() if v.expires_at is None or v.expires_at > now}

    def _is_our_client(self, client_id: str | None) -> bool:
        return client_id is not None and _same(client_id, self.settings.client_id)

    def _save(self) -> None:
        if self._file is not None:
            self._file.save(self.store.access, self.store.refresh)

    def _valid_subject(self, subject: str | None) -> bool:
        """Logins stop working when their inbox is gone, or when they were made for another setup."""
        if self._inboxes is None:
            return subject == OWNER_SUBJECT
        return subject is not None and subject in self._inboxes()

    def _issue(self, client_id: str, scopes: list[str], subject: str | None) -> OAuthToken:
        if not self._valid_subject(subject):
            raise TokenError("invalid_grant", "That inbox is no longer connected")
        now = int(self._now())
        access = secrets.token_urlsafe(32)
        refresh = secrets.token_urlsafe(32)
        resource = self.settings.resource_url
        self.store.access[digest(access)] = AccessToken(
            token="",
            client_id=client_id,
            scopes=scopes,
            expires_at=now + self.settings.access_token_ttl,
            resource=resource,
            subject=subject,
        )
        self.store.refresh[digest(refresh)] = RefreshToken(
            token="",
            client_id=client_id,
            scopes=scopes,
            expires_at=now + self.settings.refresh_token_ttl,
            resource=resource,
            subject=subject,
        )
        self._save()
        return OAuthToken(
            access_token=access,
            token_type="Bearer",  # noqa: S106
            expires_in=self.settings.access_token_ttl,
            scope=" ".join(scopes),
            refresh_token=refresh,
        )

    # ---- OAuthAuthorizationServerProvider --------------------------------
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self.client if self._is_our_client(client_id) else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        raise NotImplementedError("Dynamic client registration is disabled")

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if not self._is_our_client(client.client_id):
            raise AuthorizeError("unauthorized_client", "Unknown client")
        if params.resource is not None and params.resource.rstrip("/") not in {
            self.settings.resource_url,
            self.settings.base_url,
        }:
            raise AuthorizeError("invalid_request", "Unknown resource")
        self._purge()
        if len(self.store.pending) >= MAX_PENDING_LOGINS:
            oldest = min(self.store.pending, key=lambda k: self.store.pending[k].expires_at)
            del self.store.pending[oldest]
        login_id = secrets.token_urlsafe(24)
        self.store.pending[login_id] = PendingLogin(
            client_id=self.settings.client_id,
            params=params,
            expires_at=self._now() + self.settings.login_ttl,
        )
        return f"{self.settings.base_url}{LOGIN_PATH}?id={login_id}"

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        self._purge()
        code = self.store.codes.get(authorization_code)
        if code is not None and code.expires_at <= self._now():
            code = None
        if code is None or not self._is_our_client(client.client_id) or code.client_id != client.client_id:
            return None
        return code

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        if self.store.codes.pop(authorization_code.code, None) is None:
            raise TokenError("invalid_grant", "Authorization code already used or expired")
        return self._issue(self.settings.client_id, authorization_code.scopes, authorization_code.subject)

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        self._purge()
        token = self.store.refresh.get(digest(refresh_token))
        if token is not None and token.expires_at is not None and token.expires_at <= self._now():
            token = None
        if token is None or not self._is_our_client(client.client_id) or token.client_id != client.client_id:
            return None
        if not self._valid_subject(token.subject):
            return None
        return token.model_copy(update={"token": refresh_token})

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        stored = self.store.refresh.pop(digest(refresh_token.token), None)
        if stored is None:
            raise TokenError("invalid_grant", "Refresh token already used or expired")
        granted = scopes or refresh_token.scopes
        if not set(granted) <= set(refresh_token.scopes):
            raise TokenError("invalid_scope", "Cannot widen scopes on refresh")
        return self._issue(self.settings.client_id, granted, stored.subject)

    async def load_access_token(self, token: str) -> AccessToken | None:
        self._purge()
        access = self.store.access.get(digest(token))
        if access is None or (access.expires_at is not None and access.expires_at <= self._now()):
            return None
        return access.model_copy(update={"token": token}) if self._valid_subject(access.subject) else None

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        self.store.access.pop(digest(token.token), None)
        self.store.refresh.pop(digest(token.token), None)
        self._save()

    # ---- owner login page ------------------------------------------------
    def _page(self, body: str, status: int = 200, form_redirect: AnyUrl | None = None) -> HTMLResponse:
        """Render a page. `form_redirect` is where a successful form post redirects to.

        Browsers apply CSP `form-action` to redirects after a form post, so that origin must be allowed too.
        """
        doc = (
            "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width, initial-scale=1'><title>Sign in</title>"
            "<style>body{font:16px system-ui,sans-serif;max-width:360px;margin:15vh auto;padding:0 16px}"
            "input,button{font:inherit;width:100%;padding:10px;margin-top:8px}</style></head>"
            f"<body>{body}</body></html>"
        )
        headers = dict(SECURITY_HEADERS)
        if form_redirect is not None:
            port = f":{form_redirect.port}" if form_redirect.port not in (None, 443) else ""
            origin = f"{form_redirect.scheme}://{form_redirect.host}{port}"
            headers["Content-Security-Policy"] = headers["Content-Security-Policy"].replace(
                "form-action 'self'", f"form-action 'self' {origin}"
            )
        return HTMLResponse(doc, status_code=status, headers=headers)

    def _locked(self) -> bool:
        return self.lockout.locked_until > self._now()

    def lockout_active(self) -> bool:
        return self._locked()

    def check_owner_password(self, password: str) -> Literal["ok", "wrong", "locked"]:
        """Check the owner password and update the shared lockout. No awaits inside."""
        if self._locked():
            return "locked"
        if not _same(password, self.settings.owner_password.get_secret_value()):
            self.lockout.failures += 1
            if self.lockout.failures >= self.settings.lockout_attempts:
                self.lockout = Lockout(failures=0, locked_until=self._now() + self.settings.lockout_seconds)
                return "locked"
            return "wrong"
        self.lockout = Lockout()
        return "ok"

    def _pending(self, login_id: str) -> PendingLogin | None:
        pending = self.store.pending.get(login_id)
        if pending is None or pending.expires_at <= self._now():
            return None
        return pending

    async def login_page(self, request: Request) -> Response:
        self._purge()
        login_id = request.query_params.get("id", "")
        pending = self._pending(login_id)
        if pending is None:
            return self._page("<p>This sign-in link has expired. Start again from ChatGPT.</p>", 400)
        if self._locked():
            return self._page("<p>Too many wrong passwords. Try again later.</p>", 429)
        return self._page(
            "<h1>Sign in</h1>"
            f"<form method='post' action='{LOGIN_PATH}'>"
            f"<input type='hidden' name='id' value='{html.escape(login_id, quote=True)}'>"
            "<label for='password'>Password</label>"
            "<input id='password' name='password' type='password' autocomplete='current-password' required autofocus>"
            "<button type='submit'>Sign in</button></form>",
            form_redirect=pending.params.redirect_uri,
        )

    async def login_submit(self, request: Request) -> Response:
        self._purge()
        if self._locked():
            return self._page("<p>Too many wrong passwords. Try again later.</p>", 429)
        form = await request.form()
        login_id = form.get("id")
        ticket, inbox = form.get("ticket"), form.get("inbox")
        if (
            self._inboxes is not None
            and isinstance(login_id, str)
            and isinstance(ticket, str)
            and isinstance(inbox, str)
        ):
            return self._picked(login_id, ticket, inbox)
        password = form.get("password")
        if not isinstance(login_id, str) or not isinstance(password, str):
            return self._page("<p>Bad request.</p>", 400)
        # Check again after the body was read: requests that were waiting on their body
        # must not slip past a lockout that started meanwhile. No await from here on.
        if self._locked():
            return self._page("<p>Too many wrong passwords. Try again later.</p>", 429)
        pending = self._pending(login_id)
        if pending is None:
            return self._page("<p>This sign-in link has expired. Start again from ChatGPT.</p>", 400)

        result = self.check_owner_password(password)
        if result == "locked":
            return self._page("<p>Too many wrong passwords. Try again later.</p>", 429)
        if result == "wrong":
            return self._page(
                "<p>Wrong password.</p>"
                f"<p><a href='{LOGIN_PATH}?id={html.escape(login_id, quote=True)}'>Try again</a></p>",
                401,
            )

        if self._inboxes is not None:
            return self._pick_page(login_id, pending)
        return self._finish(login_id, pending, OWNER_SUBJECT)

    def _pick_page(self, login_id: str, pending: PendingLogin) -> Response:
        """The password was right. Ask which inbox this ChatGPT account gets."""
        known = self._inboxes() if self._inboxes is not None else {}
        pending.ticket = secrets.token_urlsafe(32)
        buttons = "".join(
            f"<button type='submit' name='inbox' value='{html.escape(name, quote=True)}'>{html.escape(address)}</button>"
            for name, address in known.items()
        )
        return self._page(
            "<h1>Pick an inbox</h1>"
            "<p>This ChatGPT account will only ever see the inbox you pick.</p>"
            f"<form method='post' action='{LOGIN_PATH}'>"
            f"<input type='hidden' name='id' value='{html.escape(login_id, quote=True)}'>"
            f"<input type='hidden' name='ticket' value='{pending.ticket}'>{buttons}</form>"
            "<p>Not listed? Connect it at <code>/yahoo/connect</code> first, then start again from ChatGPT.</p>",
            form_redirect=pending.params.redirect_uri,
        )

    def _picked(self, login_id: str, ticket: str, inbox: str) -> Response:
        pending = self._pending(login_id)
        if pending is None:
            return self._page("<p>This sign-in link has expired. Start again from ChatGPT.</p>", 400)
        if not pending.ticket or not _same(ticket, pending.ticket) or not self._valid_subject(inbox):
            return self._page("<p>Bad request.</p>", 400)
        return self._finish(login_id, pending, inbox)

    def _finish(self, login_id: str, pending: PendingLogin, subject: str) -> Response:
        del self.store.pending[login_id]
        params = pending.params
        code = secrets.token_urlsafe(32)
        self.store.codes[code] = AuthorizationCode(
            code=code,
            scopes=params.scopes or self.settings.scope.split(),
            expires_at=self._now() + self.settings.auth_code_ttl,
            client_id=pending.client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=self.settings.resource_url,
            subject=subject,
        )
        target = construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)
        return RedirectResponse(target, status_code=303, headers={"Cache-Control": "no-store"})
