"""Transactional read-only ledger access; never creates or migrates files."""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3

from app.quota_store import QuotaStore, _identity, _number


class QuotaSnapshotReader:
    def __init__(self, path: Path) -> None:
        self.path = Path(path).resolve()

    def snapshot(self, account: str, now_ms: int) -> dict:
        _identity(account)
        _number(now_ms)
        # mode=ro is mandatory: a missing deployment must return unavailable,
        # never initialize an empty ledger or use a native-counter fallback.
        with closing(sqlite3.connect(
            self.path.as_uri() + "?mode=ro", uri=True, timeout=1,
        )) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            connection.execute("BEGIN")
            return QuotaStore._view(connection, account, now_ms)
