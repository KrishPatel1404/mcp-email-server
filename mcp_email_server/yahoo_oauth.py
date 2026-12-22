"""Fork-only: Yahoo OAuth 2.0 (PKCE, public client) helpers for the connect flow.

No globals, no logging of pasted URLs, codes or tokens. Every error message is a short
safe code so it can be shown on the page.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

YAHOO_AUTH_ENDPOINT = "https://api.login.yahoo.com/oauth2/request_auth"
YAHOO_TOKEN_ENDPOINT = "https://api.login.yahoo.com/oauth2/get_token"  # noqa: S105
DEFAULT_SCOPE = "mail-w"
ALLOWED_SCOPES = frozenset({"mail-w", "mail-r"})
MAX_TOKEN_RESPONSE_BYTES = 64 * 1024
TOKEN_REQUEST_TIMEOUT_SECONDS = 30

Fetch = Callable[[str, bytes, dict[str, str]], bytes]


class YahooOAuthError(Exception):
    """A Yahoo OAuth step failed. The message is a short safe code, never secret material."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise YahooOAuthError("token endpoint tried to redirect")


class YahooConnectSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="MCP_YAHOO_", extra="ignore", hide_input_in_errors=True)

    enabled: bool = False
    pages: bool = False  # /yahoo/connect and /yahoo/status, only needed while adding or reconnecting an inbox
    multi_account: bool = False
    client_id: str = ""
    redirect_uri: str = "http://127.0.0.1"
    scope: str = DEFAULT_SCOPE
    auth_endpoint: str = YAHOO_AUTH_ENDPOINT
    token_endpoint: str = YAHOO_TOKEN_ENDPOINT
    token_dir: str = "/data/yahoo"  # noqa: S105
    flow_ttl_seconds: int = Field(default=600, ge=60, le=1800)

    @field_validator("scope")
    @classmethod
    def _mail_scope_only(cls, value: str) -> str:
        scopes = [item for item in value.split() if item]
        if not scopes:
            raise ValueError("scope must list mail-w or mail-r")
        if any(item not in ALLOWED_SCOPES for item in scopes):
            raise ValueError("scope may only contain mail-w or mail-r (no calendar or contacts)")
        return " ".join(dict.fromkeys(scopes))

    @model_validator(mode="after")
    def _check(self) -> YahooConnectSettings:
        if self.enabled:
            if not self.client_id:
                raise ValueError("MCP_YAHOO_CLIENT_ID is required when MCP_YAHOO_ENABLED=1")
            if not self.redirect_uri.startswith(("http://", "https://")):
                raise ValueError("MCP_YAHOO_REDIRECT_URI must be http or https")
            if not self.auth_endpoint.startswith("https://") or not self.token_endpoint.startswith("https://"):
                raise ValueError("Yahoo endpoints must be https")
        return self

    @property
    def scopes(self) -> list[str]:
        return self.scope.split()


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def new_pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    challenge = b64url(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge


def new_state() -> str:
    return secrets.token_urlsafe(24)


def build_auth_url(settings: YahooConnectSettings, state: str, challenge: str) -> str:
    params = {
        "response_type": "code",
        "client_id": settings.client_id,
        "scope": settings.scope,
        "redirect_uri": settings.redirect_uri,
        "state": state,
        "code_challenge_method": "S256",
        "code_challenge": challenge,
    }
    return f"{settings.auth_endpoint}?{urllib.parse.urlencode(params)}"


def parse_redirect(pasted: str, expected_state: str) -> str:  # noqa: C901 - explicit input forms
    """Pull the authorization code out of the pasted http://127.0.0.1/?code=... URL."""
    text = pasted.strip()
    if not text:
        raise YahooOAuthError("nothing pasted")
    if len(text) > 8192:
        raise YahooOAuthError("pasted URL is too long")
    if "://" in text:
        parsed = urllib.parse.urlparse(text)
        if parsed.scheme not in {"http", "https"}:
            raise YahooOAuthError("unexpected URL scheme")
        query = parsed.query
    elif re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", text):
        raise YahooOAuthError("unexpected URL scheme")
    else:
        query = text.lstrip("?")
    fields = dict(urllib.parse.parse_qsl(query, keep_blank_values=True))
    if "error" in fields:
        raise YahooOAuthError(f"Yahoo returned an error: {fields.get('error', '')[:64]}")
    code = fields.get("code")
    if not code:
        if "://" not in text and "=" not in text:
            code = text  # bare code pasted by hand
        else:
            raise YahooOAuthError("no code in the pasted URL")
    state = fields.get("state")
    if state is not None and not secrets.compare_digest(state, expected_state):
        raise YahooOAuthError("state mismatch, start again")
    if state is None and "://" in text:
        raise YahooOAuthError("state missing from the pasted URL, start again")
    if len(code) > 4096:
        raise YahooOAuthError("code is too long")
    return code


def _post(url: str, body: bytes, headers: dict[str, str]) -> bytes:
    if not url.startswith("https://"):
        raise YahooOAuthError("token endpoint must be https")
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")  # noqa: S310
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=TOKEN_REQUEST_TIMEOUT_SECONDS) as response:
            return response.read(MAX_TOKEN_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        try:
            code = json.loads(exc.read(4096)).get("error", "unknown")
        except Exception:
            code = "unknown"
        raise YahooOAuthError(f"token endpoint returned HTTP {exc.code} ({str(code)[:64]})") from None
    except YahooOAuthError:
        raise
    except Exception as exc:
        raise YahooOAuthError(f"token request failed ({type(exc).__name__})") from None


def exchange_code(settings: YahooConnectSettings, code: str, verifier: str, fetch: Fetch = _post) -> dict[str, object]:
    """Swap the authorization code for tokens. Returns safe fields, never logs the response."""
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": settings.redirect_uri,
        "client_id": settings.client_id,
        "code_verifier": verifier,
    }
    body = urllib.parse.urlencode(form).encode()
    headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
    raw = fetch(settings.token_endpoint, body, headers)
    if len(raw) > MAX_TOKEN_RESPONSE_BYTES:
        raise YahooOAuthError("token response too large")
    try:
        data = json.loads(raw)
    except ValueError:
        raise YahooOAuthError("token response is not JSON") from None
    if not isinstance(data, dict):
        raise YahooOAuthError("token response has an unexpected shape")
    refresh = data.get("refresh_token")
    access = data.get("access_token")
    if not isinstance(access, str) or not access:
        code_value = data.get("error")
        raise YahooOAuthError(
            f"token response has no access_token ({str(code_value)[:64] if code_value else 'no error code'})"
        )
    if not isinstance(refresh, str) or not refresh:
        raise YahooOAuthError("token response has no refresh_token")
    try:
        lifetime = int(float(data.get("expires_in", 3600)))
    except (TypeError, ValueError):
        lifetime = 3600
    scope = data.get("scope")
    return {
        "access_token": access,
        "refresh_token": refresh,
        "expires_in": max(60, lifetime),
        "scope": scope if isinstance(scope, str) else settings.scope,
    }


def scopes_summary(scope: str) -> str:
    return " ".join(sorted(scope.split()))
