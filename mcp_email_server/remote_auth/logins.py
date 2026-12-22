"""Keep ChatGPT's logins across restarts. The file holds hashes, so it can't be used to log in."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import tempfile
from pathlib import Path
from typing import TypeVar

from loguru import logger
from mcp.server.auth.provider import AccessToken, RefreshToken
from pydantic import ValidationError

T = TypeVar("T", AccessToken, RefreshToken)


def digest(token: str) -> str:
    """Tokens are 256 random bits, so a plain hash can't be reversed."""
    return hashlib.sha256(token.encode()).hexdigest()


class LoginFile:
    """Saved access and refresh tokens. Changing the owner password or client secret makes the file worthless."""

    def __init__(self, path: str, secret: str) -> None:
        self._path = Path(path)
        self._secret = secret
        self._salt = secrets.token_hex(16)
        self._check = ""

    def _fingerprint(self, salt: str) -> str:
        return hashlib.scrypt(self._secret.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1).hex()

    def load(self) -> tuple[dict[str, AccessToken], dict[str, RefreshToken]]:
        access: dict[str, AccessToken] = {}
        refresh: dict[str, RefreshToken] = {}
        try:
            data = json.loads(self._path.read_text())
            salt, check = str(data["salt"]), str(data["check"])
            if hmac.compare_digest(self._fingerprint(salt), check):
                access = {key: AccessToken(**value) for key, value in data["access"].items()}
                refresh = {key: RefreshToken(**value) for key, value in data["refresh"].items()}
                self._salt, self._check = salt, check
            else:
                logger.info("Saved logins dropped: the owner password or client secret changed")
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError, AttributeError, ValidationError) as exc:
            logger.warning("Saved logins could not be read ({}), so ChatGPT has to sign in again", type(exc).__name__)
            access, refresh = {}, {}
        if not self._check:
            self._check = self._fingerprint(self._salt)
        return access, refresh

    def save(self, access: dict[str, AccessToken], refresh: dict[str, RefreshToken]) -> None:
        data = {
            "salt": self._salt,
            "check": self._check,
            "access": {key: token.model_dump(mode="json") for key, token in access.items()},
            "refresh": {key: token.model_dump(mode="json") for key, token in refresh.items()},
        }
        tmp: str | None = None
        try:
            self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=".logins-")  # created 0600
            with os.fdopen(fd, "w") as handle:
                json.dump(data, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self._path)
            tmp = None
        except OSError as exc:
            logger.warning("Logins could not be saved ({}); they work until the next restart", type(exc).__name__)
        finally:
            if tmp is not None:
                Path(tmp).unlink(missing_ok=True)
