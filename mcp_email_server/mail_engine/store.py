"""On-disk copy of the index, so a restart doesn't have to ask Yahoo for every message's structure again.

Holds headers, read/starred/replied flags and attachment names only. Losing or deleting the file is harmless.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

VERSION = 2  # raise it when saved rows should be read from the mail server again
_SCHEMA = """
CREATE TABLE IF NOT EXISTS mail (
    account TEXT NOT NULL, folder TEXT NOT NULL, uidvalidity INTEGER NOT NULL, uid INTEGER NOT NULL,
    data TEXT NOT NULL, PRIMARY KEY (account, folder, uidvalidity, uid)
) WITHOUT ROWID
"""


class MailStore:
    def __init__(self, path: str) -> None:
        self._path = Path(path) if path else None

    def _open(self) -> sqlite3.Connection:
        if self._path is None:
            raise RuntimeError("mail store has no path")
        self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.close(os.open(self._path, os.O_CREAT | os.O_RDWR, 0o600))
        db = sqlite3.connect(self._path, timeout=30)
        db.execute(_SCHEMA)
        if db.execute("PRAGMA user_version").fetchone()[0] != VERSION:
            self._start_over(db)
        return db

    @staticmethod
    def _start_over(db: sqlite3.Connection) -> None:
        """Rows from an older version were parsed differently, so load them again."""
        with db:
            db.execute("BEGIN IMMEDIATE")  # another inbox may be doing the same
            if db.execute("PRAGMA user_version").fetchone()[0] != VERSION:
                db.execute("DELETE FROM mail")
                db.execute(f"PRAGMA user_version = {VERSION}")

    def load(self, account: str, folder: str, uidvalidity: int) -> Iterator[tuple[int, dict[str, Any]]]:
        """One row at a time, so a big mailbox doesn't need its whole index in memory twice."""
        if self._path is None:
            return
        with closing(self._open()) as db:
            for uid, data in db.execute(
                "SELECT uid, data FROM mail WHERE account=? AND folder=? AND uidvalidity=?",
                (account, folder, uidvalidity),
            ):
                yield uid, json.loads(data)

    def save(self, account: str, folder: str, uidvalidity: int, rows: Iterable[tuple[int, dict[str, Any]]]) -> None:
        if self._path is None:
            return
        values = [(account, folder, uidvalidity, uid, json.dumps(data, ensure_ascii=False)) for uid, data in rows]
        with closing(self._open()) as db, db:
            db.executemany("INSERT OR REPLACE INTO mail VALUES (?,?,?,?,?)", values)

    def prune(self, account: str, folder: str, uidvalidity: int, gone: Iterable[int]) -> None:
        """Forget deleted messages, and everything from an older numbering of the folder."""
        if self._path is None:
            return
        with closing(self._open()) as db, db:
            db.execute(
                "DELETE FROM mail WHERE account=? AND folder=? AND uidvalidity<>?", (account, folder, uidvalidity)
            )
            db.executemany(
                "DELETE FROM mail WHERE account=? AND folder=? AND uidvalidity=? AND uid=?",
                [(account, folder, uidvalidity, uid) for uid in gone],
            )
