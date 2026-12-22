"""Fork-only: IMAP XOAUTH2 login with an OAuth2 refresh token (e.g. Yahoo Mail).

Opt-in via ``MCP_XOAUTH2_ENABLED=1``. When on, IMAP logins for ``MCP_XOAUTH2_USER`` use
``AUTHENTICATE XOAUTH2`` with an access token from ``MCP_XOAUTH2_TOKEN_ENDPOINT`` instead of
``LOGIN`` with a password. Access tokens are cached until shortly before they expire. If the
provider returns a new refresh token, it is saved to ``MCP_XOAUTH2_STATE_PATH`` (0600) and
preferred over the env value on the next start.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

import anyio
from loguru import logger
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from mcp_email_server import yahoo_accounts, yahoo_oauth, yahoo_tokens

YAHOO_TOKEN_ENDPOINT = "https://api.login.yahoo.com/oauth2/get_token"  # noqa: S105
MAX_TOKEN_RESPONSE_BYTES = 64 * 1024
FAILURE_BACKOFF_SECONDS = 120
INVALID_GRANT_BACKOFF_SECONDS = 900
RECONNECT_HINT = "reconnect Yahoo at /yahoo/connect (needs MCP_YAHOO_PAGES=1)"


class _DropSaslLines(logging.Filter):
    """aioimaplib's ``scrub`` masks the raw token, but the wire line holds it base64-encoded.

    Drop any record that mentions the XOAUTH2 command so a bearer token never reaches logs,
    whatever level someone sets. Also covers asyncio's error log, which can include the command.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return False
        return "XOAUTH2" not in message and "AUTHENTICATE" not in message


def _install_log_scrubbing() -> None:
    for name in ("aioimaplib", "aioimaplib.aioimaplib", "asyncio"):
        target = logging.getLogger(name)
        if not any(isinstance(f, _DropSaslLines) for f in target.filters):
            target.addFilter(_DropSaslLines())
    wire = logging.getLogger("aioimaplib.aioimaplib")
    if wire.getEffectiveLevel() < logging.INFO:
        wire.setLevel(logging.INFO)


_install_log_scrubbing()


def _fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


Fetch = Callable[[str, bytes, dict[str, str]], bytes]


class XOAuth2Error(Exception):
    """Getting an access token failed. The message never contains secrets."""


def needs_reconnect(exc: XOAuth2Error) -> bool:
    """True when retrying cannot help: the provider rejected the grant or the client."""
    return "invalid_grant" in str(exc) or "invalid_client" in str(exc)


class XOAuth2Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="MCP_XOAUTH2_", extra="ignore", hide_input_in_errors=True)

    enabled: bool = False
    user: str = Field(default="", description="IMAP user (email) that logs in with XOAUTH2.")
    token_endpoint: str = YAHOO_TOKEN_ENDPOINT
    client_id: str = ""
    client_secret: SecretStr = SecretStr("")
    redirect_uri: str = ""
    refresh_token: SecretStr = SecretStr("")
    state_path: str = ""
    refresh_margin_seconds: int = Field(default=300, ge=0, le=1800)


def _post(url: str, body: bytes, headers: dict[str, str]) -> bytes:
    if not url.startswith("https://"):
        raise XOAuth2Error("token endpoint must be https")
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
            return response.read(MAX_TOKEN_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        # Provider error bodies are small JSON like {"error": "invalid_grant"}; keep only the code.
        try:
            code = json.loads(exc.read(4096)).get("error", "unknown")
        except Exception:
            code = "unknown"
        raise XOAuth2Error(f"token endpoint returned HTTP {exc.code} ({str(code)[:64]})") from None


class TokenManager:
    def __init__(
        self,
        settings: XOAuth2Settings,
        fetch: Fetch = _post,
        clock: Callable[[], float] = time.time,
        *,
        stored_refresh_token: str = "",
        on_refresh_token: Callable[[str], None] | None = None,
    ) -> None:
        if not settings.client_id:
            raise XOAuth2Error("MCP_XOAUTH2_CLIENT_ID is required")
        self.settings = settings
        self._fetch = fetch
        self._clock = clock
        # A threading lock works no matter which event loop or worker thread calls in.
        # It only guards the refresh itself, which always runs in a worker thread.
        self._lock = threading.Lock()
        self._access_token: str | None = None
        self._expires_at = 0.0
        self._failed_until = 0.0
        self._margin = float(settings.refresh_margin_seconds)
        self._last_error = ""
        self._on_refresh_token = on_refresh_token
        self._stored_mode = bool(stored_refresh_token)
        self._env_fingerprint = _fingerprint(settings.refresh_token.get_secret_value())
        self._refresh_token = stored_refresh_token or self._load_refresh_token()
        if not self._refresh_token:
            raise XOAuth2Error("no refresh token (set MCP_XOAUTH2_REFRESH_TOKEN or connect Yahoo in the browser)")
        if (
            not self._stored_mode
            and settings.token_endpoint == YAHOO_TOKEN_ENDPOINT
            and not settings.client_secret.get_secret_value()
        ):
            logger.warning("XOAUTH2: no client secret set; Yahoo normally requires it to refresh tokens")
        if not self._stored_mode:
            state = self._state_file()
            if state is not None and not os.access(
                state.parent if state.parent.exists() else state.parent.parent, os.W_OK
            ):
                logger.warning(
                    "XOAUTH2: state directory is not writable; a rotated refresh token would be lost on restart"
                )

    # ---- refresh token persistence -----------------------------------------
    def _state_file(self) -> Path | None:
        return Path(self.settings.state_path) if self.settings.state_path else None

    def _load_refresh_token(self) -> str:
        state = self._state_file()
        if state is not None and state.is_file():
            try:
                data = json.loads(state.read_text())
                saved, seeded_from = data.get("refresh_token"), data.get("env_fingerprint")
            except (OSError, ValueError, AttributeError):
                saved, seeded_from = None, None
            # A new env token (re-consent) wins over a token saved from the old one.
            if isinstance(saved, str) and saved and seeded_from == self._env_fingerprint:
                return saved
        return self.settings.refresh_token.get_secret_value()

    def _save_refresh_token(self, token: str) -> None:
        if self._on_refresh_token is not None:
            try:
                self._on_refresh_token(token)
            except Exception as exc:
                logger.warning(
                    "XOAUTH2: could not save rotated refresh token ({}); kept in memory only", type(exc).__name__
                )
            return
        state = self._state_file()
        if state is None:
            logger.warning("XOAUTH2 provider rotated the refresh token but MCP_XOAUTH2_STATE_PATH is unset")
            return
        tmp: str | None = None
        try:
            state.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=state.parent, prefix=".xoauth2-")
            with os.fdopen(fd, "w") as handle:
                json.dump({"refresh_token": token, "env_fingerprint": self._env_fingerprint}, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, state)
            tmp = None
        except OSError as exc:
            logger.warning(
                "XOAUTH2: could not save rotated refresh token ({}); kept in memory only", type(exc).__name__
            )
        finally:
            if tmp is not None:
                Path(tmp).unlink(missing_ok=True)

    # ---- access tokens -----------------------------------------------------
    def invalidate(self) -> None:
        # Plain assignment: never wait on the refresh lock from the event loop thread.
        self._access_token = None
        self._expires_at = 0.0

    def _request(self) -> tuple[bytes, dict[str, str]]:
        form = {
            "grant_type": "refresh_token",
            "refresh_token": self._refresh_token,
            "client_id": self.settings.client_id,
        }
        if self.settings.redirect_uri:
            form["redirect_uri"] = self.settings.redirect_uri
        headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
        secret = self.settings.client_secret.get_secret_value()
        if secret:
            # Yahoo documents client credentials in the form body (one method only, per RFC 6749).
            form["client_secret"] = secret
        return urllib.parse.urlencode(form).encode(), headers

    def _fresh(self, now: float) -> bool:
        if not self._access_token:
            return False
        return now < self._expires_at - self._margin

    async def access_token(self) -> str:
        if self._fresh(self._clock()):
            return self._access_token  # type: ignore[return-value]
        # The blocking refresh (and its lock) stays off the event loop thread.
        return await anyio.to_thread.run_sync(self._refresh_blocking)

    def _refresh_blocking(self) -> str:
        with self._lock:
            now = self._clock()
            if self._fresh(now):
                return self._access_token  # type: ignore[return-value]
            if now < self._failed_until:
                raise XOAuth2Error(f"waiting after previous failure: {self._last_error}")
            try:
                token, lifetime, new_refresh = self._exchange()
            except XOAuth2Error as exc:
                self._last_error = str(exc)
                backoff = INVALID_GRANT_BACKOFF_SECONDS if "invalid_grant" in str(exc) else FAILURE_BACKOFF_SECONDS
                self._failed_until = now + backoff
                # Safe to log: these errors only carry the provider's error code. Callers may hide them.
                logger.warning(
                    "XOAUTH2 token refresh failed: {}{}", exc, f"; {RECONNECT_HINT}" if needs_reconnect(exc) else ""
                )
                raise
            self._failed_until = 0.0
            if new_refresh and new_refresh != self._refresh_token:
                self._refresh_token = new_refresh
                self._save_refresh_token(new_refresh)
                logger.info("XOAUTH2 refresh token rotated")
            self._access_token = token
            # Never let the margin swallow a short-lived token.
            self._expires_at = now + lifetime
            self._margin = min(float(self.settings.refresh_margin_seconds), lifetime / 2)
            logger.info("XOAUTH2 access token refreshed (valid {}s)", int(lifetime))
            return token

    def _exchange(self) -> tuple[str, float, str | None]:
        body, headers = self._request()
        try:
            raw = self._fetch(self.settings.token_endpoint, body, headers)
        except XOAuth2Error:
            raise
        except Exception as exc:
            raise XOAuth2Error(f"token request failed ({type(exc).__name__})") from None
        if len(raw) > MAX_TOKEN_RESPONSE_BYTES:
            raise XOAuth2Error("token response too large")
        try:
            data = json.loads(raw)
        except ValueError:
            raise XOAuth2Error("token response is not JSON") from None
        token = data.get("access_token") if isinstance(data, dict) else None
        if not isinstance(token, str) or not token:
            code = data.get("error") if isinstance(data, dict) else None
            raise XOAuth2Error(f"token response has no access_token ({str(code)[:64] if code else 'no error code'})")
        try:
            lifetime = max(60.0, float(data.get("expires_in", 3600)))
        except (TypeError, ValueError):
            lifetime = 3600.0
        new_refresh = data.get("refresh_token")
        return token, lifetime, new_refresh if isinstance(new_refresh, str) and new_refresh else None


_manager: TokenManager | None = None
_managers: dict[str, TokenManager] = {}  # by address, only with several inboxes
_settings: XOAuth2Settings | None = None


def settings() -> XOAuth2Settings:
    global _settings
    if _settings is None:
        _settings = XOAuth2Settings()
    return _settings


def applies_to(user_name: str) -> bool:
    current = settings()
    if not current.enabled or not current.user:
        return False
    # With several inboxes every account is a Yahoo one, so none may ever fall back to a password login.
    return yahoo_accounts.enabled() or user_name.casefold() == current.user.casefold()


def _store_settings() -> yahoo_oauth.YahooConnectSettings | None:
    try:
        current = yahoo_oauth.YahooConnectSettings()
    except Exception:
        return None
    return current if current.enabled else None


def _store_record(user: str, account: str) -> yahoo_tokens.YahooTokenRecord | None:
    store = _store_settings()
    if store is None or not user:
        return None
    record = yahoo_tokens.load(store.token_dir, account)
    if record is None or record.user.casefold() != user.casefold():
        return None
    return record


def _build(user: str, account: str) -> TokenManager:
    current = settings()
    record = _store_record(user, account)
    if record is None:
        if user.casefold() != current.user.casefold():
            # The token in the environment belongs to the first inbox only.
            raise XOAuth2Error(f"this inbox is not connected; {RECONNECT_HINT}")
        return TokenManager(current)
    merged = current.model_copy(
        update={
            "client_id": record.client_id or current.client_id,
            "redirect_uri": record.redirect_uri or current.redirect_uri,
            "token_endpoint": record.token_endpoint or current.token_endpoint,
        }
    )
    token_dir = _store_settings().token_dir  # type: ignore[union-attr]
    return TokenManager(
        merged,
        stored_refresh_token=record.refresh_token,
        on_refresh_token=lambda token: yahoo_tokens.update_refresh_token(token_dir, account, token, time.time()),
    )


def manager(user_name: str = "") -> TokenManager:
    """The token manager for one inbox. Without several inboxes there is only one."""
    global _manager
    if yahoo_accounts.enabled():
        user = (user_name or settings().user).casefold()
        if user not in _managers:
            _managers[user] = _build(user, yahoo_accounts.account_id(user))
        return _managers[user]
    if _manager is None:
        _manager = _build(settings().user, yahoo_tokens.current_account_name())
    return _manager


def reload() -> None:
    """Drop the cached manager so the next login picks up freshly saved tokens."""
    global _manager
    _manager = None
    _managers.clear()


def reset_for_tests() -> None:
    global _manager, _settings
    _manager = None
    _managers.clear()
    _settings = None
