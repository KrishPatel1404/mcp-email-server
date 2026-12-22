"""How far an inbox has got with loading. Shown in the logs, on ``/yahoo/status`` and to ChatGPT. Never any content."""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from loguru import logger

LOG_SECONDS = 15.0


def duration(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 90:
        return f"{seconds}s"
    return f"{seconds // 60}m" if seconds < 5400 else f"{seconds // 3600}h {seconds % 3600 // 60}m"


WAITING = "waiting to start"


@dataclass
class Progress:
    account: str
    step: str = WAITING
    done: int = 0
    total: int = 0
    error: str = ""  # an error class or a fixed phrase, never server text
    failures: int = 0  # in a row
    retry_at: float = 0.0
    skipped: int = 0  # emails that could not be read
    finished: bool = False
    _started: float = field(default_factory=time.monotonic)
    _first: int = 0
    _logged: float = 0.0

    def begin(self, step: str, total: int, done: int = 0) -> None:
        """Start a step, or carry on with it when it is already running."""
        self.total = total
        if step != self.step or self.finished:
            self.step, self.done, self._first = step, done, done
            self._started = time.monotonic()
            self.finished = False
            self.log()

    def advance(self, count: int) -> None:
        self.done += count
        self.error, self.failures, self.retry_at = "", 0, 0.0
        if time.monotonic() - self._logged >= LOG_SECONDS:
            self.log()

    def fail(self, error: str, retry_in: float) -> None:
        self.error, self.retry_at = error, time.monotonic() + retry_in
        self.failures += 1
        logger.warning(
            "Mail load: account={} step='{}' {}/{} failed ({}), attempt {}, trying again in {}",
            self.account, self.step, self.done, self.total, error, self.failures, duration(retry_in),
        )  # fmt: skip

    def finish(self) -> None:
        self.error, self.failures, self.retry_at = "", 0, 0.0
        self.step, self.finished = "up to date", True

    @property
    def active(self) -> bool:
        return not self.finished and self.step != WAITING

    @property
    def percent(self) -> int:
        return 100 if self.finished else min(99, self.done * 100 // self.total) if self.total else 0

    @property
    def seconds_left(self) -> float | None:
        """From the speed of this step so far."""
        moved, spent = self.done - self._first, time.monotonic() - self._started
        if self.finished or moved <= 0 or spent < 3:
            return None
        return max(0, self.total - self.done) * spent / moved

    @property
    def retry_in(self) -> float:
        return max(0.0, self.retry_at - time.monotonic()) if self.retry_at else 0.0

    def log(self) -> None:
        self._logged = time.monotonic()
        left = self.seconds_left
        logger.info(
            "Mail load: account={} step='{}' {}/{} ({}%) left={} skipped={}",
            self.account, self.step, self.done, self.total, self.percent,
            "unknown" if left is None else duration(left), self.skipped,
        )  # fmt: skip
