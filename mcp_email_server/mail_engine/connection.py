"""One warm IMAP connection: logged in once, reused, and reopened when it dies."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, TypeVar

import aioimaplib
from aioimaplib.aioimaplib import SELECTED

from mcp_email_server.emails.classic import (
    EmailClient,
    ImapAuthenticationError,
    _discard_metadata_imap,
    _imap_login,
    _quote_mailbox,
    _send_imap_id,
)

T = TypeVar("T")
# Yahoo drops an idle connection somewhere between 1 and 5 minutes, and a dead one hangs instead of failing.
MAX_IDLE_SECONDS = 120


class MailUnavailableError(RuntimeError):
    """The mail server refused or dropped a request. Safe to show to the client."""


@dataclass
class ImapStats:
    """Work done for one tool call. Durations and counts only."""

    commands: int = 0
    seconds: float = 0.0
    connects: int = 0


stats: ContextVar[ImapStats | None] = ContextVar("mail_engine_stats", default=None)


def ok(response: Any, operation: str) -> list[Any]:
    """Return the response lines, or fail without echoing server text."""
    if str(response.result).upper() != "OK":
        raise MailUnavailableError(f"mail server refused {operation}")
    return list(response.lines)


class MailConnection:
    def __init__(self, client: Callable[[], EmailClient], *, timeout: float = 15.0) -> None:
        self._client = client
        self._timeout = timeout
        self._lock = asyncio.Lock()
        self._imap: Any = None
        self._folder: str | None = None
        self._used = 0.0

    async def run(self, work: Callable[[Any], Awaitable[T]], *, folder: str | None = None) -> T:
        """Run ``work`` with ``folder`` open. Retries once when a reused connection turns out dead.

        ``work`` that changes anything must not raise after it has started the change, or the retry would repeat it.
        """
        async with self._lock:
            if self._imap is not None and time.monotonic() - self._used > MAX_IDLE_SECONDS:
                self.drop()
            reused = self._imap is not None
            try:
                return await self._attempt(work, folder)
            except (MailUnavailableError, ImapAuthenticationError):
                raise
            except (aioimaplib.Abort, aioimaplib.Error, aioimaplib.CommandTimeout, OSError, TimeoutError) as exc:
                if not reused:
                    raise MailUnavailableError(f"mail server connection failed ({type(exc).__name__})") from None
            try:
                return await self._attempt(work, folder)
            except (aioimaplib.Abort, aioimaplib.Error, aioimaplib.CommandTimeout, OSError, TimeoutError) as exc:
                if isinstance(exc, ImapAuthenticationError):
                    raise
                raise MailUnavailableError(f"mail server connection failed ({type(exc).__name__})") from None

    async def _attempt(self, work: Callable[[Any], Awaitable[T]], folder: str | None) -> T:
        current = stats.get()
        started = time.perf_counter()
        try:
            if self._imap is None:
                await self._open()
                if current:
                    current.connects += 1
            if folder is not None and folder != self._folder:
                self._folder = None
                # EXAMINE opens the folder read-only, so nothing here can change flags.
                imap: Any = self._imap
                ok(await imap.examine(_quote_mailbox(folder)), "opening a folder")
                imap.protocol.state = SELECTED  # aioimaplib only tracks this for SELECT
                self._folder = folder
            result = await work(self._imap)
        except MailUnavailableError:
            raise  # a clean refusal leaves the connection usable
        except BaseException:
            self.drop()  # an interrupted command leaves unread data behind
            raise
        finally:
            self._used = time.monotonic()
            if current:
                current.commands += 1
                current.seconds += time.perf_counter() - started
        return result

    async def _open(self) -> None:
        client = self._client()
        server = client.email_server
        async with asyncio.timeout(self._timeout * 2):
            self._imap = await client._connect_imap(timeout=self._timeout)
            self._folder = None
            await _imap_login(self._imap, server.user_name, server.password.get_secret_value())
            await _send_imap_id(self._imap)

    def drop(self) -> None:
        imap, self._imap, self._folder = self._imap, None, None
        if imap is not None:
            _discard_metadata_imap(imap)

    async def aclose(self) -> None:
        async with self._lock:
            self.drop()
