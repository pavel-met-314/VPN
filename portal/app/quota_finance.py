"""Explicit command-owned payment claims; no legacy claim adoption or release."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

from app.quota_transport import Command


class PaymentOwnershipConflict(RuntimeError):
    pass


def require_financial_version(conn) -> None:
    versions = [tuple(row) for row in conn.execute("SELECT version FROM quota_financial_schema")]
    if versions != [(1,)]:
        raise ValueError("UNKNOWN_FINANCIAL_SCHEMA")


def claim_payload(command: Command, email: str) -> str:
    if (command.action != "approve_payment"
            or command.principal.kind != "telegram_admin"
            or not isinstance(email, str) or not email):
        raise ValueError("INVALID_PAYMENT_CLAIM")
    return json.dumps(dict(command.to_dict(), email=email),
                      sort_keys=True, separators=(",", ":"))


def claim_from_prepared(command: dict) -> str:
    from app.quota_transport import Principal
    request = Command(command["command_id"], command["account"], command["action"],
                      Principal.from_dict(command["principal"]), command["days"],
                      command["payment_request_id"])
    return claim_payload(request, command["email"])


class QuotaFinance:
    """Initialize only when composing typed worker, on its existing bot DB.

    Claim journal and pending -> processing change commit in one bot transaction.
    A processing request without this journal cannot be recovered by same admin.
    No cross-DB transaction: recovery retries this exact immutable command claim.
    """

    def __init__(self, store, *, migration_fault: Callable[[], None] | None = None):
        self.store = store
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"payment_requests", "quota_policy_receipts"} <= tables:
                raise ValueError("FINANCIAL_STORE_REQUIRED")
            owned = {"quota_payment_claims", "quota_financial_schema"}
            if tables & owned:
                if not owned <= tables:
                    raise ValueError("UNKNOWN_FINANCIAL_SCHEMA")
                versions = [tuple(row) for row in conn.execute(
                    "SELECT version FROM quota_financial_schema")]
                columns = [tuple(row[1:4]) + (row[5],) for row in conn.execute(
                    "PRAGMA table_info(quota_payment_claims)")]
                if versions != [(1,)] or columns != [
                        ("request_id", "INTEGER", 0, 1), ("command_id", "TEXT", 1, 0),
                        ("payload", "TEXT", 1, 0), ("created_at", "TEXT", 1, 0)]:
                    raise ValueError("UNKNOWN_FINANCIAL_SCHEMA")
                indexes = conn.execute("PRAGMA index_list(quota_payment_claims)").fetchall()
                if not any(row[2] == 1 and row[4] == 0 and
                           [entry[2] for entry in conn.execute(
                               "SELECT seqno,cid,name FROM pragma_index_info(?)",
                               (row[1],))] == ["command_id"]
                           for row in indexes):
                    raise ValueError("UNKNOWN_FINANCIAL_SCHEMA")
            else:
                conn.execute("""CREATE TABLE quota_payment_claims (
                    request_id INTEGER PRIMARY KEY, command_id TEXT NOT NULL UNIQUE,
                    payload TEXT NOT NULL, created_at TEXT NOT NULL)""")
                conn.execute("CREATE TABLE quota_financial_schema(version INTEGER NOT NULL)")
                conn.execute("INSERT INTO quota_financial_schema VALUES(1)")
            if migration_fault:
                migration_fault()
            conn.commit()

    @contextmanager
    def _connect(self):
        # Do not silently replace a removed bot database with an empty one.
        conn = sqlite3.connect(Path(self.store.db_path).resolve().as_uri() + "?mode=rw",
                               uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def claim(self, command: Command, email: str, *,
              fault: Callable[[str], None] | None = None) -> None:
        payload = claim_payload(command, email)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            require_financial_version(conn)
            prior = conn.execute(
                "SELECT * FROM quota_payment_claims WHERE request_id=? OR command_id=?",
                (command.payment_request_id, command.command_id)).fetchall()
            request = self.store._get_payment_request(conn, command.payment_request_id)
            if prior:
                if (len(prior) != 1 or prior[0]["payload"] != payload
                        or prior[0]["command_id"] != command.command_id
                        or prior[0]["request_id"] != command.payment_request_id):
                    raise PaymentOwnershipConflict("PAYMENT_CLAIM_CONFLICT")
                if (request is None or request.status != "processing"
                        or request.admin_chat_id != command.principal.subject
                        or request.username != command.account or request.client_email != email):
                    raise PaymentOwnershipConflict("PAYMENT_CLAIM_DRIFT")
                conn.rollback()
                return
            if (request is None or request.status != "pending" or request.admin_chat_id is not None
                    or request.username != command.account or request.client_email != email
                    or conn.execute("SELECT 1 FROM quota_policy_receipts WHERE request_id=?",
                                    (command.payment_request_id,)).fetchone()):
                raise PaymentOwnershipConflict("PAYMENT_NOT_AVAILABLE")
            changed = conn.execute("""UPDATE payment_requests
                SET status='processing',admin_chat_id=?
                WHERE id=? AND status='pending' AND admin_chat_id IS NULL""",
                                   (command.principal.subject, command.payment_request_id))
            if changed.rowcount != 1:
                raise PaymentOwnershipConflict("PAYMENT_NOT_AVAILABLE")
            conn.execute("INSERT INTO quota_payment_claims VALUES(?,?,?,?)",
                         (command.payment_request_id, command.command_id, payload,
                          self.store._now_iso()))
            if fault:
                fault("before_commit")
            conn.commit()
            if fault:
                fault("after_commit")


def has_owned_claim(conn, request_id: int) -> bool:
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                          "AND name='quota_payment_claims'").fetchone()
    return bool(exists and conn.execute(
        "SELECT 1 FROM quota_payment_claims WHERE request_id=?", (request_id,)).fetchone())
