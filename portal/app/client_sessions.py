from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

ACCESS_TTL = 15 * 60
REFRESH_TTL = 30 * 24 * 60 * 60


class SessionError(ValueError):
    pass


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _new_token(session_id: str) -> str:
    return f"{session_id}.{secrets.token_urlsafe(32)}"


def _session_id(token: str) -> str:
    session_id, sep, secret = token.partition(".")
    if not sep or len(session_id) != 32 or not secret:
        raise SessionError("AUTH_REQUIRED")
    return session_id


class ClientSessionStore:
    """Отдельные отзывные сессии приложения в существующей SQLite бота."""

    def __init__(self, db_path: Path, session_secret: str | None = None) -> None:
        self.db_path = db_path
        self.session_secret = session_secret
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS client_device_sessions (
                    id TEXT PRIMARY KEY,
                    username TEXT NOT NULL,
                    device_name TEXT NOT NULL,
                    access_hash TEXT NOT NULL,
                    access_expires_at INTEGER NOT NULL,
                    refresh_hash TEXT NOT NULL,
                    refresh_expires_at INTEGER NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS client_refresh_replay (
                    session_id TEXT PRIMARY KEY,
                    source_hash TEXT NOT NULL,
                    request_hash TEXT NOT NULL,
                    generation_seed TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS client_device_refresh_history (
                    session_id TEXT NOT NULL,
                    token_hash TEXT NOT NULL,
                    used_at INTEGER NOT NULL,
                    PRIMARY KEY (session_id, token_hash)
                )
                """
            )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def create(self, username: str, device_name: str) -> tuple[str, str]:
        now = int(time.time())
        session_id = secrets.token_hex(16)
        access = _new_token(session_id)
        refresh = _new_token(session_id)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO client_device_sessions
                (id, username, device_name, access_hash, access_expires_at,
                 refresh_hash, refresh_expires_at, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id, username, device_name, _digest(access),
                    now + ACCESS_TTL, _digest(refresh), now + REFRESH_TTL,
                    now, now,
                ),
            )
        return access, refresh

    def username_for_access(self, token: str) -> str:
        session_id = _session_id(token)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT username, access_hash, access_expires_at, revoked
                FROM client_device_sessions WHERE id = ?
                """,
                (session_id,),
            ).fetchone()
        if (
            row is None or row["revoked"] or row["access_expires_at"] <= int(time.time())
            or not hmac.compare_digest(row["access_hash"], _digest(token))
        ):
            raise SessionError("AUTH_REQUIRED")
        return str(row["username"])

    def refresh(self, token: str) -> tuple[str, str]:
        access, refresh, _, _ = self.refresh_result(token)
        return access, refresh

    def _successor(self, session_id: str, seed: str, kind: str) -> str:
        if not self.session_secret:
            raise ValueError("session_secret required for idempotent refresh")
        value = hmac.new(
            self.session_secret.encode(),
            f"family-vpn-refresh-v1:{kind}:{session_id}:{seed}".encode(),
            hashlib.sha256,
        ).digest()
        return f"{session_id}.{base64.urlsafe_b64encode(value).decode().rstrip('=')}"

    def refresh_result(
        self, token: str, request_id: str | None = None,
    ) -> tuple[str, str, int, int]:
        if request_id is not None and not re.fullmatch(r"[a-f0-9]{32}", request_id):
            raise ValueError("Invalid refresh_request_id")
        session_id = _session_id(token)
        now = int(time.time())
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT refresh_hash, refresh_expires_at, access_hash, access_expires_at, revoked
                FROM client_device_sessions WHERE id = ?
                """,
                (session_id,),
            ).fetchone()
            if row is None or row["revoked"]:
                raise SessionError("AUTH_REQUIRED")
            if request_id is not None and row["refresh_expires_at"] > now:
                cached = conn.execute(
                    "SELECT * FROM client_refresh_replay WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                if (cached is not None
                    and hmac.compare_digest(cached["source_hash"], _digest(token))
                    and hmac.compare_digest(cached["request_hash"], _digest(request_id))):
                    access = self._successor(session_id, cached["generation_seed"], "access")
                    refresh = self._successor(session_id, cached["generation_seed"], "refresh")
                    if (hmac.compare_digest(row["refresh_hash"], _digest(refresh))
                        and hmac.compare_digest(row["access_hash"], _digest(access))):
                        return (access, refresh, max(0, row["access_expires_at"] - now),
                                row["refresh_expires_at"] - now)
            if not hmac.compare_digest(row["refresh_hash"], _digest(token)):
                replay = conn.execute(
                    """
                    SELECT 1 FROM client_device_refresh_history
                    WHERE session_id = ? AND token_hash = ?
                    """,
                    (session_id, _digest(token)),
                ).fetchone()
                if replay is not None:
                    conn.execute(
                        "UPDATE client_device_sessions SET revoked = 1, updated_at = ? WHERE id = ?",
                        (now, session_id),
                    )
                    conn.commit()
                raise SessionError("AUTH_REQUIRED")
            if row["refresh_expires_at"] <= now:
                conn.execute(
                    "UPDATE client_device_sessions SET revoked = 1, updated_at = ? WHERE id = ?",
                    (now, session_id),
                )
                conn.commit()
                raise SessionError("AUTH_REQUIRED")
            if request_id is None:
                access = _new_token(session_id)
                refresh = _new_token(session_id)
                conn.execute("DELETE FROM client_refresh_replay WHERE session_id = ?", (session_id,))
            else:
                seed = secrets.token_hex(32)
                access = self._successor(session_id, seed, "access")
                refresh = self._successor(session_id, seed, "refresh")
                conn.execute(
                    """INSERT OR REPLACE INTO client_refresh_replay
                    (session_id, source_hash, request_hash, generation_seed)
                    VALUES (?, ?, ?, ?)""",
                    (session_id, row["refresh_hash"], _digest(request_id), seed),
                )
            conn.execute(
                """
                INSERT INTO client_device_refresh_history (session_id, token_hash, used_at)
                VALUES (?, ?, ?)
                """,
                (session_id, row["refresh_hash"], now),
            )
            conn.execute(
                """
                UPDATE client_device_sessions
                SET access_hash = ?, access_expires_at = ?,
                    refresh_hash = ?, refresh_expires_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    _digest(access), now + ACCESS_TTL, _digest(refresh),
                    now + REFRESH_TTL, now, session_id,
                ),
            )
        return access, refresh, ACCESS_TTL, REFRESH_TTL

    def revoke(self, access_token: str) -> None:
        session_id = _session_id(access_token)
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE client_device_sessions SET revoked = 1, updated_at = ?
                WHERE id = ? AND access_hash = ?
                """,
                (int(time.time()), session_id, _digest(access_token)),
            )

    def revoke_session(self, session_id: str) -> None:
        """Административный отзыв утерянного устройства по ID сессии."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE client_device_sessions SET revoked = 1, updated_at = ? WHERE id = ?",
                (int(time.time()), session_id),
            )
