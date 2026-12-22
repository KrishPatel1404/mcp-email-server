"""Fork-only: per-account Yahoo OAuth token storage on disk.

One JSON file per account under the token directory (0700 dir, 0600 files, atomic replace).
The file is the source of truth for the refresh token; the env variable only seeds a first
start when no file exists yet.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

ACCOUNT_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
DEFAULT_ACCOUNT_ENV = "MCP_EMAIL_SERVER_ACCOUNT_NAME"
DEFAULT_ACCOUNT = "default"


class YahooTokenStoreError(Exception):
    """Reading or writing the token file failed. Never includes token material."""


@dataclass(frozen=True)
class YahooTokenRecord:
    user: str
    client_id: str
    redirect_uri: str
    token_endpoint: str
    scope: str
    refresh_token: str
    connected_at: int
    rotated_at: int | None = None


def current_account_name() -> str:
    return os.getenv(DEFAULT_ACCOUNT_ENV) or DEFAULT_ACCOUNT


def account_file(token_dir: str | Path, account: str) -> Path:
    if not ACCOUNT_PATTERN.fullmatch(account):
        raise YahooTokenStoreError("invalid account name for token storage")
    return Path(token_dir) / f"{account}.json"


def load(token_dir: str | Path, account: str) -> YahooTokenRecord | None:
    path = account_file(token_dir, account)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    fields = ("user", "client_id", "redirect_uri", "token_endpoint", "scope", "refresh_token")
    if not all(isinstance(data.get(name), str) for name in fields):
        return None
    if not data["user"] or not data["refresh_token"]:
        return None
    return YahooTokenRecord(
        user=data["user"],
        client_id=data["client_id"],
        redirect_uri=data["redirect_uri"],
        token_endpoint=data["token_endpoint"],
        scope=data["scope"],
        refresh_token=data["refresh_token"],
        connected_at=int(data.get("connected_at") or 0),
        rotated_at=int(data["rotated_at"]) if isinstance(data.get("rotated_at"), int) else None,
    )


def save(token_dir: str | Path, account: str, record: YahooTokenRecord) -> None:
    path = account_file(token_dir, account)
    directory = path.parent
    tmp: str | None = None
    try:
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".yahoo-")
        with os.fdopen(fd, "w") as handle:
            json.dump(asdict(record), handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        tmp = None
    except OSError as exc:
        raise YahooTokenStoreError(f"could not save tokens ({type(exc).__name__})") from None
    finally:
        if tmp is not None:
            Path(tmp).unlink(missing_ok=True)


def update_refresh_token(token_dir: str | Path, account: str, refresh_token: str, now: float) -> None:
    """Persist a refresh token the provider rotated, keeping the rest of the record."""
    record = load(token_dir, account)
    if record is None:
        raise YahooTokenStoreError("token record vanished before rotation could be saved")
    save(
        token_dir,
        account,
        YahooTokenRecord(**{
            **asdict(record),
            "refresh_token": refresh_token,
            "rotated_at": int(now),
        }),
    )


def new_record(
    *,
    user: str,
    client_id: str,
    redirect_uri: str,
    token_endpoint: str,
    scope: str,
    refresh_token: str,
    now: float,
) -> YahooTokenRecord:
    return YahooTokenRecord(
        user=user,
        client_id=client_id,
        redirect_uri=redirect_uri,
        token_endpoint=token_endpoint,
        scope=scope,
        refresh_token=refresh_token,
        connected_at=int(now),
    )
