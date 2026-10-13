"""Durable command targets only. No panel writes, execution or confirmation."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing, nullcontext
from pathlib import Path
from typing import Callable

from app.quota_service import _decode
from app.quota_store import QuotaStore, _identity, _number
from app.quota_transport import Principal

DAY_MS = 86400000


class QuotaCommands:
    def __init__(self, path: Path, *, gate=None, migration_fault=None):
        self.path = Path(path)
        self.gate = gate
        with self.gate.hold() if self.gate is not None else nullcontext():
            self._initialize(migration_fault)

    def _initialize(self, fault):
        with closing(self._connect()) as connection:
            # Require an existing ledger; never initialize a replacement account DB.
            for table in ("accounts", "periods", "blocks", "gaps", "intents"):
                connection.execute(f'SELECT * FROM "{table}" LIMIT 0')
            connection.execute("BEGIN IMMEDIATE")
            try:
                schema = connection.execute(
                    "SELECT sql FROM sqlite_master WHERE name='commands' AND type='table'"
                ).fetchone()
                version_table = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='command_schema'"
                ).fetchone()
                if version_table:
                    versions = connection.execute("SELECT version FROM command_schema").fetchall()
                    if len(versions) != 1 or versions[0][0] != 2:
                        raise ValueError("UNKNOWN_COMMAND_SCHEMA")
                    if {r[1] for r in connection.execute("PRAGMA table_info(commands)")} != {
                            "id", "account", "payload", "result", "state", "execution"}:
                        raise ValueError("UNKNOWN_COMMAND_SCHEMA")
                    connection.rollback()
                    return
                if schema:
                    if ({r[1] for r in connection.execute("PRAGMA table_info(commands)")} != {
                            "id", "account", "payload", "result", "state"}
                            or "CHECK(state='prepared')" not in schema[0]):
                        raise ValueError("UNKNOWN_COMMAND_SCHEMA")
                    connection.execute("ALTER TABLE commands RENAME TO commands_v1")
                connection.execute("""CREATE TABLE commands (
                    id TEXT PRIMARY KEY, account TEXT NOT NULL, payload TEXT NOT NULL,
                    result TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN
                    ('prepared','applying','awaiting_runtime','awaiting_policy','confirmed','blocked')),
                    execution TEXT)""")
                if schema:
                    connection.execute("INSERT INTO commands SELECT id,account,payload,result,state,NULL FROM commands_v1")
                    connection.execute("DROP TABLE commands_v1")
                connection.execute("CREATE UNIQUE INDEX commands_active ON commands(account) WHERE state!='confirmed'")
                connection.execute("CREATE TABLE command_schema(version INTEGER NOT NULL)")
                connection.execute("INSERT INTO command_schema VALUES(2)")
                if fault is not None:
                    fault()
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path.resolve().as_uri() + "?mode=rw",
                                     uri=True, timeout=10)
        connection.row_factory = sqlite3.Row
        return connection

    def prepare(self, command_id: str, *, account: str, email: str, action: str,
                current_expiry: int, current_enable: bool, current_paid: bool,
                native_depleted: bool, now_ms: int, days: int = 0,
                payment_request_id: int | None = None,
                source_fingerprint: str | None = None,
                actor_id: int | None = None,
                principal: Principal | None = None,
                fault: Callable[[], None] | None = None) -> dict:
        with self.gate.hold() if self.gate is not None else nullcontext():
            return self._prepare(command_id, account=account, email=email, action=action,
                                 current_expiry=current_expiry, current_enable=current_enable,
                                 current_paid=current_paid, native_depleted=native_depleted,
                                 now_ms=now_ms, days=days, payment_request_id=payment_request_id,
                                 source_fingerprint=source_fingerprint, actor_id=actor_id,
                                 principal=principal, fault=fault)

    def _prepare(self, command_id: str, *, account: str, email: str, action: str,
                 current_expiry: int, current_enable: bool, current_paid: bool,
                 native_depleted: bool, now_ms: int, days: int,
                 payment_request_id: int | None, source_fingerprint: str | None,
                 actor_id: int | None, principal: Principal | None, fault) -> dict:
        for identity in (command_id, account, email):
            _identity(identity)
        for value in (current_expiry, now_ms, days):
            _number(value)
        if source_fingerprint is not None and (not isinstance(source_fingerprint, str)
                or len(source_fingerprint) != 64
                or any(char not in "0123456789abcdef" for char in source_fingerprint)):
            raise ValueError("INVALID_SOURCE_FINGERPRINT")
        if any(type(value) is not bool for value in
               (current_enable, current_paid, native_depleted)):
            raise ValueError("BOOLEAN_REQUIRED")
        if actor_id is not None:
            _number(actor_id)
            if actor_id == 0:
                raise ValueError("INVALID_ACTOR")
        if action not in ("extend", "approve_payment", "require_payment", "set_free", "disable"):
            raise ValueError("UNKNOWN_COMMAND")
        extending = action in ("extend", "approve_payment")
        if (extending and not 1 <= days <= 36500) or (not extending and days != 0):
            raise ValueError("INVALID_DAYS")
        if payment_request_id is not None:
            _number(payment_request_id)
            if payment_request_id == 0 or not extending:
                raise ValueError("INVALID_PAYMENT_REQUEST")
        if action == "approve_payment" and payment_request_id is None:
            raise ValueError("PAYMENT_REQUEST_REQUIRED")
        if principal is not None:
            if (not isinstance(principal, Principal) or actor_id is not None
                    or principal.kind == "system"
                    or (action == "approve_payment" and principal.kind != "telegram_admin")):
                raise ValueError("INVALID_PRINCIPAL")
        # Observations/time are first-preparation inputs, not retry identity.
        payload = dict(account=account, email=email, action=action, days=days,
                       payment_request_id=payment_request_id, actor_id=actor_id)
        if principal is not None:
            payload.pop("actor_id")
            payload["principal"] = principal.to_dict()
        serialized = json.dumps(payload, sort_keys=True)
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                prior = connection.execute("SELECT * FROM commands WHERE id=?", (command_id,)).fetchone()
                if prior is not None:
                    old_payload = json.loads(prior["payload"])
                    if "principal" not in old_payload:
                        old_payload.setdefault("actor_id", None)
                    if old_payload != payload:
                        raise ValueError("IDEMPOTENCY_CONFLICT")
                    connection.rollback()
                    return json.loads(prior["result"])
                if action == "extend" and payment_request_id is not None:
                    raise ValueError("USE_APPROVE_PAYMENT")
                if connection.execute("SELECT 1 FROM commands WHERE account=? AND state!='confirmed'", (account,)).fetchone():
                    raise ValueError("ACCOUNT_COMMAND_BUSY")
                # _view uses the supplied transaction, not a second snapshot connection.
                ledger = QuotaStore.__new__(QuotaStore)
                raw = ledger._view(connection, account, now_ms)
                # Only this exact durable inbox identity is exempt while its
                # immutable financial target is prepared. Other pending stays.
                raw["apply_pending"] = raw["intent_pending"] or any(
                    item != command_id for item in raw["pending_commands"])
                quota, reasons = _decode(raw, account, now_ms)
                expiry, paid = current_expiry, current_paid
                enable = current_enable
                if extending:
                    expiry = _number(max(now_ms, current_expiry) + days * DAY_MS)
                    paid = True if action == "extend" else current_paid
                    # Do not infer why a native account was disabled.
                    enable = current_enable and not native_depleted
                elif action == "require_payment":
                    if now_ms < 1000:
                        raise ValueError("EXPIRY_CLOCK_TOO_EARLY")
                    expiry, paid, enable = now_ms - 1000, True, False
                elif action == "set_free":
                    expiry, paid = 0, False
                else:
                    enable = False
                if reasons & {"quota", "manual", "stale"} or quota.apply_pending or native_depleted:
                    enable = False
                # Expiry/billing may be cleared by a future executor only after applying
                # this target. Preparing a target never clears these durable blocks.
                if not extending and reasons & {"billing", "expiry"}:
                    enable = False
                result = dict(command_id=command_id, **payload,
                              period_id=quota.period_id, revision=quota.revision,
                              prepared_at=now_ms, state="prepared",
                              source=dict(expiry=current_expiry, enable=current_enable,
                                          paid=current_paid, native_depleted=native_depleted,
                                          fingerprint=source_fingerprint),
                              target=dict(expiry=expiry, enable=enable, paid=paid),
                              blocked_reasons=sorted(reasons), apply_pending=quota.apply_pending)
                connection.execute("INSERT INTO commands VALUES(?,?,?,?, 'prepared',NULL)",
                                   (command_id, account, serialized, json.dumps(result)))
                if fault is not None:
                    fault()
                connection.commit()
                return result
            except BaseException:
                connection.rollback()
                raise

    def get(self, command_id: str) -> dict:
        _identity(command_id)
        with closing(self._connect()) as connection:
            row = connection.execute("SELECT * FROM commands WHERE id=?", (command_id,)).fetchone()
            if row is None:
                raise LookupError("COMMAND_NOT_FOUND")
            return dict(prepared=json.loads(row["result"]), state=row["state"],
                        execution=json.loads(row["execution"]) if row["execution"] else None)

    def transition(self, command_id: str, expected: str, state: str, execution: dict) -> None:
        if self.gate is None:
            raise ValueError("WORKER_GATE_REQUIRED")
        transitions = {
            "prepared": {"applying", "blocked"},
            "applying": {"applying", "awaiting_runtime", "blocked"},
            "awaiting_runtime": {"applying", "awaiting_runtime", "awaiting_policy", "blocked"},
            "awaiting_policy": {"applying", "awaiting_policy", "confirmed", "blocked"},
        }
        if state not in transitions.get(expected, set()):
            raise ValueError("INVALID_COMMAND_TRANSITION")
        with self.gate.hold(), closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                result = connection.execute(
                    "UPDATE commands SET state=?,execution=? WHERE id=? AND state=?",
                    (state, json.dumps(execution), command_id, expected),
                )
                if result.rowcount != 1:
                    raise ValueError("COMMAND_STATE_CHANGED")
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
