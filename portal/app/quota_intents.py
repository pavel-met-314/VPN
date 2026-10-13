"""Local disable-only intent journal. Broker capabilities are explicitly injected."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import logging
from pathlib import Path
import sqlite3
import time
from typing import Callable

from app.quota_gate import WorkerGate, WorkerBusy
from app.quota_store import QuotaStore, _number

logger = logging.getLogger(__name__)
STATES = {"pending", "applying", "awaiting_new_connections", "awaiting_termination",
          "done", "blocked", "superseded"}


class IntentJournal:
    def __init__(self, path: Path, *, gate: WorkerGate, migration_fault=None):
        if not isinstance(gate, WorkerGate):
            raise ValueError("SHARED_GATE_REQUIRED")
        self.path, self.gate = Path(path).resolve(), gate
        with gate.hold(), closing(self.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("SELECT account,period FROM accounts LIMIT 0")
            columns = [row[1] for row in conn.execute("PRAGMA table_info(intents)")]
            version = conn.execute("SELECT 1 FROM sqlite_master "
                                   "WHERE type='table' AND name='intent_schema'").fetchone()
            base = ["id", "account", "period", "revision", "action", "reason", "state"]
            if version:
                versions = [tuple(row) for row in conn.execute(
                    "SELECT version FROM intent_schema")]
                if versions != [(1,)] or columns != base + ["execution"]:
                    raise ValueError("UNKNOWN_INTENT_SCHEMA")
            else:
                unknown = conn.execute(
                    "SELECT 1 FROM intents WHERE state!='pending' OR state IS NULL").fetchone()
                if columns != base or unknown:
                    raise ValueError("UNKNOWN_INTENT_SCHEMA")
                conn.execute("ALTER TABLE intents ADD COLUMN execution TEXT")
                conn.execute("CREATE TABLE intent_schema(version INTEGER NOT NULL)")
                conn.execute("INSERT INTO intent_schema VALUES(1)")
            for row in conn.execute("SELECT * FROM intents"):
                self.decode(row)
            if migration_fault:
                migration_fault()
            conn.commit()

    def connect(self):
        conn = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=1)
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def decode(row) -> dict:
        data = dict(row)
        if (type(data["id"]) is not int or data["id"] <= 0
                or not all(isinstance(data[key], str) and data[key]
                           for key in ("account", "period"))
                or data["state"] not in STATES
                or data["reason"] not in {"quota", "manual", "billing", "expiry", "stale"}
                or data["action"] != ("disable_new" if data["reason"] == "stale"
                                     else "disable_and_terminate")):
            raise ValueError("INVALID_INTENT")
        _number(data["revision"])
        data["execution"] = json.loads(data["execution"]) if data["execution"] else None
        if data["execution"] is not None and type(data["execution"]) is not dict:
            raise ValueError("INVALID_INTENT_EXECUTION")
        return data

    def active(self) -> list[dict]:
        with closing(self.connect()) as conn:
            return [self.decode(row) for row in conn.execute(
                "SELECT * FROM intents WHERE state NOT IN ('done','superseded','blocked') "
                "ORDER BY id")]

    def get(self, identifier: int) -> dict:
        with closing(self.connect()) as conn:
            row = conn.execute("SELECT * FROM intents WHERE id=?", (identifier,)).fetchone()
            if row is None:
                raise LookupError("INTENT_NOT_FOUND")
            return self.decode(row)

    def transition(self, identifier: int, expected: str, state: str, execution) -> None:
        allowed = {
            "pending": {"applying", "superseded", "blocked"},
            "applying": {"awaiting_new_connections", "blocked"},
            "awaiting_new_connections": {"awaiting_new_connections",
                                         "awaiting_termination", "done", "blocked"},
            "awaiting_termination": {"done", "blocked"},
        }
        if state not in allowed.get(expected, set()):
            raise ValueError("INVALID_INTENT_TRANSITION")
        with self.gate.hold(), closing(self.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            changed = conn.execute("UPDATE intents SET state=?,execution=? WHERE id=? AND state=?",
                                   (state, json.dumps(execution) if execution else None,
                                    identifier, expected))
            if changed.rowcount != 1:
                raise ValueError("INTENT_STATE_CHANGED")
            conn.commit()


class SafetyIntents:
    """One disable stage per step. No enable, financial change or direct restart.

    Injected broker must own a durable at-most-once reserve/get protocol with
    absolute deadlines. A worker reservation with unknown broker outcome is
    only polled; it is never resubmitted automatically, even after a crash.
    """

    def __init__(self, *, journal: IntentJournal, store: QuotaStore, xui, policy_store,
                 accounts: dict[str, tuple[str, str]], clock: Callable[[], int],
                 expected_roles: tuple[str, ...], broker=None, monotonic=time.monotonic):
        if (store.gate is not journal.gate or store.path.resolve() != journal.path
                or not accounts or not expected_roles
                or len(set(expected_roles)) != len(expected_roles)
                or any(not isinstance(role, str) or not role for role in expected_roles)):
            raise ValueError("INVALID_SAFETY_COMPOSITION")
        self.journal, self.store, self.gate, self.path = journal, store, journal.gate, journal.path
        self.xui, self.policy_store, self.accounts = xui, policy_store, dict(accounts)
        self.clock, self.roles = clock, expected_roles
        self.broker, self.monotonic = broker, monotonic
        self._last_id = None

    def refresh(self, account: str, event_id: str) -> dict:
        """Latch stale/expiry/billing only; never clear reasons or refresh valid_at."""
        email, remark = self.accounts[account]
        with self.gate.hold():
            now = _number(self.clock())
            view = self.store.tick(event_id + ":stale", account=account, now_ms=now)
            native = self.xui.capture_target_state(inbound_remark=remark, client_email=email)
            _number(native["expiry"])
            paid = self.policy_store.get_requires_payment(account)
            if type(paid) is not bool:
                raise ValueError("POLICY_UNAVAILABLE")
            conditions = {"expiry": 0 < native["expiry"] <= now,
                          "billing": paid and native["expiry"] == 0}
            for reason, blocked in conditions.items():
                if blocked and reason not in view["blocked_reasons"]:
                    view = self.store.set_reason(event_id + ":" + reason, account=account,
                                                 reason=reason, blocked=True, now_ms=now)
            return view

    def _native(self, record):
        email, remark = self.accounts[record["account"]]
        return self.xui.capture_target_state(inbound_remark=remark, client_email=email)

    def _matches(self, native, execution):
        return all(native[key] == execution["target"][key]
                   for key in ("fingerprint", "expiry", "enable"))

    def _execution(self, record):
        execution = record["execution"]
        if type(execution) is not dict:
            raise ValueError("INTENT_EXECUTION_UNAVAILABLE")
        source, target = execution.get("source"), execution.get("target")
        keys = {"fingerprint", "expiry", "enable"}
        if (type(source) is not dict or type(target) is not dict
                or set(source) != keys or set(target) != keys
                or type(source["enable"]) is not bool or target["enable"] is not False
                or source["expiry"] != target["expiry"]
                or source["fingerprint"] != target["fingerprint"]
                or not isinstance(target["fingerprint"], str)
                or len(target["fingerprint"]) != 64
                or any(char not in "0123456789abcdef" for char in target["fingerprint"])
                or type(execution.get("broker_reserved")) is not bool):
            raise ValueError("INVALID_SAFETY_TARGET")
        _number(source["expiry"])
        _number(target["expiry"])
        if execution["broker_reserved"]:
            request = execution.get("request")
            digest = hashlib.sha256(json.dumps(target, sort_keys=True,
                separators=(",", ":")).encode()).hexdigest()
            if (type(request) is not dict or set(request) != {
                    "action_id", "account", "period", "intent_ids", "operation",
                    "target_hash", "old_generation"}
                    or request["action_id"] != "intent:" + str(record["id"])
                    or request["account"] != record["account"]
                    or request["period"] != record["period"]
                    or request["intent_ids"] != [record["id"]]
                    or request["operation"] != record["action"]
                    or request["target_hash"] != digest
                    or not isinstance(request["old_generation"], str)
                    or not request["old_generation"]):
                raise ValueError("INVALID_BROKER_RESERVATION")
        return execution

    def _fresh(self, proof):
        checked = proof.get("checked_at")
        return type(checked) is int and 0 <= self.clock() - checked <= 5000

    def _blocked(self, record, execution, issue):
        self.journal.transition(record["id"], record["state"], "blocked",
                                dict(execution or {}, issue=issue))
        return {"id": record["id"], "state": "blocked"}

    def _membership(self, proof, execution):
        return (type(proof) is dict and type(proof.get("schema_version")) is int
                and proof["schema_version"] == 2 and proof.get("verified") is True
                and proof.get("new_connections_state_verified") is True
                and proof.get("existing_sessions_terminated") is False and self._fresh(proof)
                and isinstance(proof.get("generation"), str) and bool(proof["generation"])
                and proof.get("policy") == execution["target"]
                and type(proof.get("roles_checked")) is dict
                and set(proof["roles_checked"]) == set(self.roles)
                and all(value in ("absent", "inactive")
                        for value in proof["roles_checked"].values()))

    def _termination(self, proof, execution):
        request = execution["request"]
        return (type(proof) is dict and type(proof.get("schema_version")) is int
                and proof["schema_version"] == 1 and self._fresh(proof)
                and all(proof.get(key) == request[key] for key in
                        ("action_id", "target_hash", "intent_ids", "old_generation"))
                and type(proof.get("intent_ids")) is list
                and all(type(item) is int and item > 0 for item in proof["intent_ids"])
                and isinstance(proof.get("new_generation"), str)
                and bool(proof["new_generation"])
                and proof["new_generation"] != request["old_generation"]
                and all(proof.get(key) is True for key in (
                    "old_process_identity_gone", "disabled_membership_verified",
                    "policy_verified", "existing_sessions_terminated"))
                and type(proof.get("roles_checked")) is dict
                and set(proof["roles_checked"]) == set(self.roles)
                and all(value in ("absent", "inactive")
                        for value in proof["roles_checked"].values()))

    def step(self, *, fault=None) -> dict:
        identifier = None
        try:
            with self.gate.hold():
                pending = self.journal.active()
                if not pending:
                    return {"state": "idle"}
                ids = [record["id"] for record in pending]
                index = ((ids.index(self._last_id) + 1) % len(ids)
                         if self._last_id in ids else 0)
                record = pending[index]
                identifier = self._last_id = record["id"]
                state, execution = record["state"], record["execution"]
                if state != "pending":
                    execution = self._execution(record)
                view = self.store.snapshot(record["account"], _number(self.clock()))
                if view["period_id"] != record["period"]:
                    return self._blocked(record, execution, "PERIOD_CHANGED")
                if state == "pending":
                    if record["reason"] not in view["blocked_reasons"]:
                        self.journal.transition(identifier, state, "superseded", None)
                        return {"id": identifier, "state": "superseded"}
                    native = self._native(record)
                    target = {key: native[key] for key in ("fingerprint", "expiry", "enable")}
                    target["enable"] = False
                    execution = dict(source={key: native[key] for key in target},
                                     target=target, broker_reserved=False)
                    self.journal.transition(identifier, state, "applying", execution)
                    if fault:
                        fault("applying")
                    return {"id": identifier, "state": "applying"}
                native = self._native(record)
                if state == "applying":
                    if ({key: native[key] for key in execution["target"]}
                            not in (execution["source"], execution["target"])):
                        return self._blocked(record, execution, "SOURCE_DRIFT")
                    email, remark = self.accounts[record["account"]]
                    self.xui.apply_absolute_target(inbound_remark=remark, client_email=email,
                                                  expected=native, target=execution["target"])
                    if fault:
                        fault("native_committed")
                    self.journal.transition(identifier, state,
                                            "awaiting_new_connections", execution)
                    return {"id": identifier, "state": "awaiting_new_connections"}
                if not self._matches(native, execution):
                    return self._blocked(record, execution, "TARGET_DRIFT")
                if self.broker is None:
                    return {"id": identifier, "state": state, "code": "BROKER_NOT_CONNECTED"}
                deadline = self.monotonic() + 4
                if not execution["broker_reserved"]:
                    old = self.broker.generation(deadline=deadline)
                    if not isinstance(old, str) or not old or self.monotonic() >= deadline:
                        raise ValueError("GENERATION_UNAVAILABLE")
                    digest = hashlib.sha256(json.dumps(execution["target"],
                        sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                    execution["request"] = dict(action_id="intent:" + str(identifier),
                        account=record["account"], period=record["period"],
                        intent_ids=[identifier],
                        operation=record["action"], target_hash=digest, old_generation=old)
                    execution["broker_reserved"] = True
                    self.journal.transition(identifier, state, state, execution)
                    if fault:
                        fault("broker_reserved")
                    self.broker.reserve(dict(execution["request"]), deadline=deadline)
                    if self.monotonic() >= deadline:
                        raise ValueError("DEADLINE")
                    return {"id": identifier, "state": state}
                response = self.broker.get(execution["request"]["action_id"], deadline=deadline)
                if (self.monotonic() >= deadline
                        or not self._matches(self._native(record), execution)
                        or type(response) is not dict):
                    raise ValueError("BROKER_UNAVAILABLE")
                if state == "awaiting_new_connections":
                    proof = response.get("new_connections")
                    if not self._membership(proof, execution):
                        return {"id": identifier, "state": state}
                    execution["new_connections_proof"] = proof
                    next_state = ("done" if record["action"] == "disable_new"
                                  else "awaiting_termination")
                else:
                    proof = response.get("termination")
                    if (not self._termination(proof, execution)
                            or not self._membership(response.get("new_connections"), execution)
                            or proof["new_generation"] !=
                            response["new_connections"]["generation"]):
                        return {"id": identifier, "state": state}
                    execution["termination_proof"] = proof
                    next_state = "done"
                latest = self.store.snapshot(record["account"], _number(self.clock()))
                if latest["period_id"] != record["period"]:
                    return self._blocked(record, execution, "PERIOD_CHANGED")
                self.journal.transition(identifier, state, next_state, execution)
                return {"id": identifier, "state": next_state}
        except WorkerBusy:
            return {"id": identifier, "state": "unavailable", "code": "WORKER_BUSY"}
        except Exception:
            logger.warning("Quota safety intent stage unavailable")
            return {"id": identifier, "state": "unavailable", "code": "SAFETY_UNAVAILABLE"}
