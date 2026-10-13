"""Typed trusted commands and a durable inbox; no command execution or VPN writes.

Only the future worker owns Inbox. Portal callers use SocketClient. The server
accepts an existing listener and never binds/unlinks a deployment socket.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import socket
import sqlite3
import stat
import struct
import threading
import time
from typing import Callable, Mapping

from app.quota_gate import WorkerBusy, WorkerGate
from app.quota_store import QuotaStore

logger = logging.getLogger(__name__)
MAX_FRAME = 16 * 1024
FRAME_SECONDS = 2.0
MAX_INT = 2**63 - 1
HUMAN_ACTIONS = frozenset({
    "require_payment", "set_free", "extend", "approve_payment", "disable",
    "reconcile_access",
})
INBOX_STATES = frozenset({"accepted", "preparing", "executing", "completed", "blocked"})


class TransportError(RuntimeError):
    """Only code is public: never expose payloads or underlying exceptions."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _text(value: object) -> str:
    if (not isinstance(value, str) or not 1 <= len(value) <= 128
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise TransportError("INVALID_REQUEST")
    return value


def _integer(value: object, minimum: int = 0, maximum: int = MAX_INT) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise TransportError("INVALID_REQUEST")
    return value


def _command_id(value: object) -> str:
    if (not isinstance(value, str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", value) is None):
        raise TransportError("INVALID_REQUEST")
    return value


def _fields(value: object, expected: set[str]) -> dict:
    if type(value) is not dict or set(value) != expected:
        raise TransportError("INVALID_REQUEST")
    return value


@dataclass(frozen=True)
class Principal:
    kind: str
    subject: int | str

    def __post_init__(self) -> None:
        if self.kind == "telegram_admin":
            _integer(self.subject, 1)
        elif self.kind == "portal_admin":
            _text(self.subject)
        elif self.kind != "system" or self.subject != "billing_cron":
            raise TransportError("INVALID_REQUEST")

    @classmethod
    def from_dict(cls, raw: object) -> Principal:
        data = _fields(raw, {"kind", "subject"})
        return cls(data["kind"], data["subject"])

    def to_dict(self) -> dict:
        return {"kind": self.kind, "subject": self.subject}


@dataclass(frozen=True)
class Command:
    command_id: str
    account: str
    action: str
    principal: Principal
    days: int = 0
    payment_request_id: int | None = None

    def __post_init__(self) -> None:
        _command_id(self.command_id)
        _text(self.account)
        if not isinstance(self.principal, Principal) or not isinstance(self.action, str):
            raise TransportError("INVALID_REQUEST")
        if self.principal.kind == "system":
            if self.action != "expiry_reconcile":
                raise TransportError("ACTION_FORBIDDEN")
        elif self.action not in HUMAN_ACTIONS:
            raise TransportError("ACTION_FORBIDDEN")
        extending = self.action in {"extend", "approve_payment"}
        _integer(self.days, 1 if extending else 0, 36500 if extending else 0)
        if self.action == "approve_payment":
            if self.principal.kind != "telegram_admin":
                raise TransportError("ACTION_FORBIDDEN")
            _integer(self.payment_request_id, 1)
        elif self.payment_request_id is not None:
            raise TransportError("INVALID_REQUEST")

    def to_dict(self) -> dict:
        return dict(command_id=self.command_id, account=self.account,
                    action=self.action, principal=self.principal.to_dict(),
                    days=self.days, payment_request_id=self.payment_request_id)

    def request(self) -> dict:
        return dict(schema_version=1, operation="submit", **self.to_dict())

    @classmethod
    def from_dict(cls, raw: object) -> Command:
        data = _fields(raw, {"command_id", "account", "action", "principal",
                             "days", "payment_request_id"})
        return cls(**dict(data, principal=Principal.from_dict(data["principal"])))


class Authorization:
    """Trusted portal-process boundary; this does not validate HTTP credentials."""

    def __init__(self, *, peer_uids: frozenset[int], accounts: frozenset[str],
                 telegram_admin_ids: frozenset[int], portal_admin_names: frozenset[str],
                 account_permissions: Mapping[Principal, frozenset[str]] | None = None):
        if (not all(isinstance(value, frozenset) for value in (
                peer_uids, accounts, telegram_admin_ids, portal_admin_names,
            )) or not peer_uids or not accounts):
            raise TransportError("INVALID_CONFIGURATION")
        for uid in peer_uids:
            _integer(uid, 0, 2**32 - 1)
        for name in accounts | portal_admin_names:
            _text(name)
        for actor in telegram_admin_ids:
            _integer(actor, 1)
        self.peer_uids = frozenset(peer_uids)
        self.accounts = frozenset(accounts)
        self.telegram_ids = frozenset(telegram_admin_ids)
        self.portal_names = frozenset(portal_admin_names)
        self.permissions = dict(account_permissions) if account_permissions is not None else None
        if self.permissions is not None:
            for actor, allowed in self.permissions.items():
                if (not isinstance(actor, Principal) or not isinstance(allowed, frozenset)
                        or not allowed <= self.accounts):
                    raise TransportError("INVALID_CONFIGURATION")

    def peer(self, uid: int) -> None:
        if type(uid) is not int or uid not in self.peer_uids:
            raise TransportError("PEER_FORBIDDEN")

    def account(self, account: str) -> None:
        if account not in self.accounts:
            raise TransportError("ACCOUNT_FORBIDDEN")

    def command(self, command: Command) -> None:
        self.account(command.account)
        actor = command.principal
        allowed = ((actor.kind == "telegram_admin" and actor.subject in self.telegram_ids)
                   or (actor.kind == "portal_admin" and actor.subject in self.portal_names)
                   or actor.kind == "system")
        if not allowed:
            raise TransportError("ACTOR_FORBIDDEN")
        if self.permissions is not None and command.account not in self.permissions.get(actor, ()):
            raise TransportError("ACCOUNT_FORBIDDEN")


def _pairs(items: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in items:
        if key in result:
            raise TransportError("INVALID_REQUEST")
        result[key] = value
    return result


def _invalid_constant(_: str) -> object:
    raise TransportError("INVALID_REQUEST")


def decode_json(raw: bytes) -> dict:
    try:
        if not raw or len(raw) > MAX_FRAME:
            raise TransportError("INVALID_REQUEST")
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs,
                           parse_constant=_invalid_constant)
        if type(value) is not dict:
            raise TransportError("INVALID_REQUEST")
        return value
    except (ValueError, UnicodeError, RecursionError):
        raise TransportError("INVALID_REQUEST") from None


def encode_frame(data: dict) -> bytes:
    try:
        if type(data) is not dict:
            raise TransportError("INVALID_RESPONSE")
        raw = json.dumps(data, ensure_ascii=True, allow_nan=False,
                         separators=(",", ":"), sort_keys=True).encode("utf-8")
        if not 0 < len(raw) <= MAX_FRAME:
            raise TransportError("FRAME_TOO_LARGE")
        return struct.pack("!I", len(raw)) + raw
    except (ValueError, TypeError, RecursionError):
        raise TransportError("INVALID_RESPONSE") from None


def parse_request(data: dict) -> Command | tuple[str, str]:
    if (type(data) is not dict or type(data.get("schema_version")) is not int
            or data["schema_version"] != 1):
        raise TransportError("INVALID_REQUEST")
    operation = data.get("operation")
    if operation == "submit":
        body = {key: value for key, value in data.items()
                if key not in {"schema_version", "operation"}}
        return Command.from_dict(body)
    if operation == "get":
        _fields(data, {"schema_version", "operation", "command_id"})
        return operation, _command_id(data["command_id"])
    if operation == "snapshot":
        _fields(data, {"schema_version", "operation", "account"})
        return operation, _text(data["account"])
    raise TransportError("INVALID_REQUEST")


@dataclass(frozen=True)
class InboxRecord:
    command: Command
    accepted_at_ms: int
    state: str = "accepted"


class Inbox:
    """Explicit existing ledger only. Neither payload nor counters are rewritten."""

    def __init__(self, path: Path, *, gate: WorkerGate, max_pending: int = 256,
                 clock: Callable[[], int] = lambda: time.time_ns() // 1_000_000,
                 initialization_fault: Callable[[], None] | None = None):
        if not isinstance(gate, WorkerGate):
            raise TransportError("SHARED_GATE_REQUIRED")
        _integer(max_pending, 1, 10000)
        self.path, self.gate = Path(path).resolve(), gate
        self.max_pending, self.clock = max_pending, clock
        with gate.hold(), closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            # Не создавать вместо отсутствующего ledger новую пустую БД.
            conn.execute("SELECT account,period,revision FROM accounts LIMIT 0")
            conn.execute("SELECT account,period,legacy,delta,limit_bytes FROM periods LIMIT 0")
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            own = {"quota_inbox", "quota_inbox_schema"}
            if tables & own:
                if not own <= tables:
                    raise TransportError("INBOX_SCHEMA_UNAVAILABLE")
                versions = conn.execute("SELECT version FROM quota_inbox_schema").fetchall()
                columns = [row[1:3] + row[3:4] + row[5:6] for row in conn.execute(
                    "PRAGMA table_info(quota_inbox)")]
                expected = [
                    ("command_id", "TEXT", 0, 1), ("account", "TEXT", 1, 0),
                    ("payload", "TEXT", 1, 0), ("state", "TEXT", 1, 0),
                    ("accepted_at_ms", "INTEGER", 1, 0),
                ]
                if versions not in ([(1,)], [(2,)]) or columns != expected:
                    raise TransportError("INBOX_SCHEMA_UNAVAILABLE")
                indexes = conn.execute("PRAGMA index_list(quota_inbox)").fetchall()
                partial = 0 if versions == [(1,)] else 1
                if not any(row[1] == "quota_inbox_account" and row[2] == 1
                           and row[4] == partial
                           for row in indexes):
                    raise TransportError("INBOX_SCHEMA_UNAVAILABLE")
                indexed = [row[2] for row in conn.execute(
                    "PRAGMA index_info(quota_inbox_account)")]
                if indexed != ["account"]:
                    raise TransportError("INBOX_SCHEMA_UNAVAILABLE")
                definitions = dict(conn.execute(
                    "SELECT name,sql FROM sqlite_master WHERE name IN "
                    "('quota_inbox','quota_inbox_account')"))
                normalized = re.sub(r"\s+", "", definitions["quota_inbox"]).lower()
                check = ("check(state='accepted')" if versions == [(1,)] else
                         "check(statein('accepted','preparing','executing',"
                         "'completed','blocked'))")
                if check not in normalized:
                    raise TransportError("INBOX_SCHEMA_UNAVAILABLE")
                if versions == [(2,)]:
                    index_sql = re.sub(r"\s+", "", definitions["quota_inbox_account"]).lower()
                    if not index_sql.endswith("wherestate!='completed'"):
                        raise TransportError("INBOX_SCHEMA_UNAVAILABLE")
                if versions == [(1,)]:
                    for row in conn.execute("SELECT * FROM quota_inbox"):
                        if self._record(row).state != "accepted":
                            raise TransportError("INBOX_SCHEMA_UNAVAILABLE")
                    conn.execute("DROP INDEX quota_inbox_account")
                    conn.execute("ALTER TABLE quota_inbox RENAME TO quota_inbox_v1")
                    self._create_inbox(conn)
                    conn.execute("INSERT INTO quota_inbox SELECT * FROM quota_inbox_v1")
                    conn.execute("DROP TABLE quota_inbox_v1")
                    conn.execute("UPDATE quota_inbox_schema SET version=2")
            else:
                self._create_inbox(conn)
                conn.execute("CREATE TABLE quota_inbox_schema(version INTEGER NOT NULL)")
                conn.execute("INSERT INTO quota_inbox_schema VALUES(2)")
            if initialization_fault is not None:
                initialization_fault()
            conn.commit()

    @staticmethod
    def _create_inbox(conn: sqlite3.Connection) -> None:
        conn.execute("""CREATE TABLE quota_inbox (
            command_id TEXT PRIMARY KEY, account TEXT NOT NULL, payload TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN
            ('accepted','preparing','executing','completed','blocked')),
            accepted_at_ms INTEGER NOT NULL)""")
        conn.execute("""CREATE UNIQUE INDEX quota_inbox_account ON quota_inbox(account)
                        WHERE state!='completed'""")

    def _connect(self, *, read_only: bool = False) -> sqlite3.Connection:
        mode = "ro" if read_only else "rw"
        conn = sqlite3.connect(self.path.as_uri() + "?mode=" + mode,
                               uri=True, timeout=0.5)
        if read_only:
            conn.execute("PRAGMA query_only=ON")
        return conn

    @staticmethod
    def _record(row: tuple) -> InboxRecord:
        identifier, account, payload, state, accepted_at = row
        command = Command.from_dict(decode_json(payload.encode("utf-8")))
        if (state not in INBOX_STATES or command.command_id != identifier
                or command.account != account):
            raise TransportError("INBOX_STATE_UNAVAILABLE")
        return InboxRecord(command, _integer(accepted_at), state)

    def submit(self, command: Command, *, fault: Callable[[str], None] | None = None
               ) -> tuple[InboxRecord, bool]:
        if not isinstance(command, Command):
            raise TransportError("INVALID_REQUEST")
        payload = encode_frame(command.to_dict())[4:].decode("utf-8")
        with self.gate.hold(), closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM quota_inbox WHERE command_id=?",
                               (command.command_id,)).fetchone()
            if row is not None:
                record = self._record(row)
                if record.command != command:
                    raise TransportError("IDEMPOTENCY_CONFLICT")
                conn.rollback()
                return record, False
            now = _integer(self.clock())
            command_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='commands'").fetchone()
            if command_table and conn.execute(
                    "SELECT 1 FROM commands WHERE id=?", (command.command_id,)).fetchone():
                raise TransportError("IDEMPOTENCY_CONFLICT")
            # Проверить текущий ledger в той же transaction, не только account row.
            conn.row_factory = sqlite3.Row
            QuotaStore._view(conn, command.account, now)
            if conn.execute("SELECT 1 FROM quota_inbox WHERE account=? AND state!='completed'",
                            (command.account,)).fetchone():
                raise TransportError("ACCOUNT_COMMAND_BUSY")
            if (command_table and conn.execute(
                        "SELECT 1 FROM commands WHERE account=? AND state!='confirmed'",
                        (command.account,)).fetchone()):
                raise TransportError("ACCOUNT_COMMAND_BUSY")
            count = conn.execute(
                "SELECT COUNT(*) FROM quota_inbox WHERE state!='completed'").fetchone()[0]
            if count >= self.max_pending:
                raise TransportError("INBOX_FULL")
            conn.execute("INSERT INTO quota_inbox VALUES(?,?,?,'accepted',?)",
                         (command.command_id, command.account, payload, now))
            if fault is not None:
                fault("before_commit")
            conn.commit()
            if fault is not None:
                fault("after_commit")
            return InboxRecord(command, now), True

    def get(self, command_id: str) -> InboxRecord:
        _command_id(command_id)
        with closing(self._connect(read_only=True)) as conn:
            row = conn.execute("SELECT * FROM quota_inbox WHERE command_id=?",
                               (command_id,)).fetchone()
            if row is None:
                raise TransportError("COMMAND_NOT_FOUND")
            return self._record(row)

    def pending(self) -> list[InboxRecord]:
        with closing(self._connect(read_only=True)) as conn:
            return [self._record(row) for row in conn.execute(
                "SELECT * FROM quota_inbox WHERE state NOT IN ('completed','blocked') "
                "ORDER BY accepted_at_ms,command_id")]

    def transition(self, command_id: str, expected: str, state: str) -> None:
        _command_id(command_id)
        transitions = {
            "accepted": {"preparing"}, "preparing": {"executing", "blocked"},
            "executing": {"completed", "blocked"},
        }
        if state not in transitions.get(expected, set()):
            raise TransportError("INVALID_INBOX_TRANSITION")
        with self.gate.hold(), closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            changed = conn.execute(
                "UPDATE quota_inbox SET state=? WHERE command_id=? AND state=?",
                (state, command_id, expected))
            if changed.rowcount != 1:
                raise TransportError("INBOX_STATE_CHANGED")
            conn.commit()

    def snapshot(self, account: str) -> dict:
        _text(account)
        now = _integer(self.clock())
        with closing(self._connect(read_only=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            raw = QuotaStore._view(conn, account, now)
            pending = bool(conn.execute(
                "SELECT 1 FROM quota_inbox WHERE account=? AND state!='completed'",
                                        (account,)).fetchone())
            # Broker ещё отсутствует: ledger alone никогда не даёт allowed.
            result = {key: raw[key] for key in (
                "account", "used_bytes", "limit_bytes", "valid_at", "revision",
                "quality", "gaps", "blocked_reasons",
            )}
            for key in ("used_bytes", "limit_bytes", "valid_at", "revision"):
                _integer(result[key])
            if (result["quality"] not in {"observed", "degraded"}
                    or not set(result["blocked_reasons"]) <= {
                        "manual", "quota", "billing", "expiry", "stale",
                    } or not set(result["gaps"]) <= {
                        "legacy_partial", "previous_generation_tail_unknown",
                        "generation_unstable", "api_error", "retired_generation",
                        "counter_regressed",
                    }):
                raise TransportError("INBOX_STATE_UNAVAILABLE")
            result["apply_pending"] = raw["apply_pending"] or pending
            result["access_state"] = "denied" if raw["blocked_reasons"] else "unknown"
            return result


def _error(code: str) -> dict:
    status = ("conflict" if code == "IDEMPOTENCY_CONFLICT" else
              "blocked" if code in {"PEER_FORBIDDEN", "ACTOR_FORBIDDEN",
                                    "ACCOUNT_FORBIDDEN", "ACTION_FORBIDDEN"}
              else "unavailable")
    return dict(schema_version=1, status=status, error={"code": code})


class CommandEndpoint:
    """Accepts only; executor/native adapters cannot be injected here."""

    def __init__(self, inbox: Inbox, authorization: Authorization):
        self.inbox, self.authorization = inbox, authorization

    def handle(self, raw: dict, *, peer_uid: int) -> dict:
        try:
            self.authorization.peer(peer_uid)
            request = parse_request(raw)
            if isinstance(request, Command):
                self.authorization.command(request)
                record, created = self.inbox.submit(request)
                logger.info("Quota inbox command accepted" if created else
                            "Quota inbox command replayed")
                return dict(schema_version=1, status="accepted",
                            command_id=record.command.command_id,
                            command_state=record.state, result={"replayed": not created})
            operation, identifier = request
            if operation == "get":
                record = self.inbox.get(identifier)
                self.authorization.account(record.command.account)
                status = (record.state if record.state in {"completed", "blocked"}
                          else "pending")
                return dict(schema_version=1, status=status, command_id=identifier,
                            command_state=record.state)
            self.authorization.account(identifier)
            return dict(schema_version=1, status="unavailable",
                        result=self.inbox.snapshot(identifier),
                        error={"code": "ENFORCEMENT_NOT_CONNECTED"})
        except TransportError as exc:
            return _error(exc.code)
        except WorkerBusy:
            return _error("WORKER_BUSY")
        except Exception:
            logger.warning("Quota command endpoint unavailable")
            return _error("STORE_UNAVAILABLE")


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TransportError("TRANSPORT_UNAVAILABLE")
    return left


def _receive(sock: socket.socket, size: int, deadline: float) -> bytes:
    chunks = bytearray()
    while len(chunks) < size:
        sock.settimeout(_remaining(deadline))
        data = sock.recv(size - len(chunks))
        if not data:
            raise TransportError("INVALID_FRAME")
        chunks.extend(data)
    return bytes(chunks)


def receive_frame(sock: socket.socket, deadline: float) -> dict:
    length = struct.unpack("!I", _receive(sock, 4, deadline))[0]
    if not 0 < length <= MAX_FRAME:
        raise TransportError("INVALID_FRAME")
    return decode_json(_receive(sock, length, deadline))


def send_frame(sock: socket.socket, data: dict, deadline: float) -> None:
    frame = encode_frame(data)
    sock.settimeout(_remaining(deadline))
    sock.sendall(frame)


def peer_uid(sock: socket.socket) -> int:
    if not hasattr(socket, "SO_PEERCRED") or os.name != "posix":
        raise TransportError("PEER_CREDENTIALS_UNAVAILABLE")
    credentials = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    _, uid, _ = struct.unpack("iII", credentials)
    return _integer(uid, 0, 2**32 - 1)


class SocketServer:
    """Bounded Linux peer-checked server, using an injected listening socket."""

    def __init__(self, listener: socket.socket, endpoint: CommandEndpoint, *,
                 max_connections: int = 8, frame_seconds: float = FRAME_SECONDS):
        _integer(max_connections, 1, 64)
        if (not hasattr(socket, "SO_PEERCRED") or os.name != "posix"
                or listener.family != socket.AF_UNIX
                or listener.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_STREAM
                or listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN) != 1
                or type(frame_seconds) not in {int, float}
                or not 0 < frame_seconds <= FRAME_SECONDS):
            raise TransportError("LISTENER_UNAVAILABLE")
        self.listener, self.endpoint = listener, endpoint
        self.max_connections, self.frame_seconds = max_connections, frame_seconds

    @classmethod
    def from_systemd(cls, path: Path, endpoint: CommandEndpoint, *,
                     owner_uid: int | None = None, group_gid: int | None = None) -> SocketServer:
        """Validate the one inherited listener; never create a fallback socket."""
        listener = None
        descriptor = None
        try:
            path = Path(path)
            if (not path.is_absolute() or os.environ.get("LISTEN_PID") != str(os.getpid())
                    or os.environ.get("LISTEN_FDS") != "1"):
                raise ValueError()
            expected_owner = os.getuid() if owner_uid is None else _integer(owner_uid, 0, 2**32 - 1)
            if group_gid is not None:
                _integer(group_gid, 0, 2**32 - 1)
            metadata, parent = path.lstat(), path.parent.lstat()
            if (not stat.S_ISSOCK(metadata.st_mode) or metadata.st_uid != expected_owner
                    or group_gid is not None and metadata.st_gid != group_gid
                    or stat.S_IMODE(metadata.st_mode) != 0o660
                    or not stat.S_ISDIR(parent.st_mode) or parent.st_uid != 0
                    or parent.st_mode & 0o022):
                raise ValueError()
            descriptor = os.dup(3)
            listener = socket.socket(fileno=descriptor)
            descriptor = None  # Socket теперь владеет только копией descriptor.
            if listener.getsockname() != str(path):
                raise ValueError()
            return cls(listener, endpoint)
        except Exception:
            if listener is not None:
                listener.close()
            elif descriptor is not None:
                os.close(descriptor)
            raise TransportError("LISTENER_UNAVAILABLE") from None

    def _handle(self, connection: socket.socket, deadline: float) -> None:
        with connection:
            try:
                uid = peer_uid(connection)
                self.endpoint.authorization.peer(uid)
                request = receive_frame(connection, deadline)
                response = self.endpoint.handle(request, peer_uid=uid)
                send_frame(connection, response, deadline)
            except TransportError as exc:
                try:
                    send_frame(connection, _error(exc.code), deadline)
                except (TransportError, OSError):
                    pass
            except OSError:
                pass  # Потерянный ответ не отменяет durable accepted.
            except Exception:
                logger.warning("Quota socket request unavailable")

    def serve(self, stop: threading.Event) -> None:
        slots = threading.BoundedSemaphore(self.max_connections)
        self.listener.settimeout(0.1)
        with ThreadPoolExecutor(max_workers=self.max_connections) as pool:
            while not stop.is_set():
                try:
                    connection, _ = self.listener.accept()
                except socket.timeout:
                    continue
                deadline = time.monotonic() + self.frame_seconds
                if not slots.acquire(blocking=False):
                    connection.close()
                    continue
                try:
                    future = pool.submit(self._handle, connection, deadline)
                except BaseException:
                    connection.close()
                    slots.release()
                    raise
                future.add_done_callback(lambda _: slots.release())


class SocketClient:
    def __init__(self, path: Path):
        self.path = Path(path)
        if not self.path.is_absolute():
            raise TransportError("INVALID_CONFIGURATION")

    def request(self, request: dict) -> dict:
        parse_request(request)
        deadline = time.monotonic() + FRAME_SECONDS
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(_remaining(deadline))
                sock.connect(str(self.path))
                send_frame(sock, request, deadline)
                response = receive_frame(sock, deadline)
            validate_response(response, request)
            return response
        except (OSError, TransportError):
            raise TransportError("TRANSPORT_UNAVAILABLE") from None


def validate_response(response: dict, request: dict) -> None:
    """Accept only sanitized command status or a fail-closed ledger snapshot."""
    if (type(response) is not dict or type(response.get("schema_version")) is not int
            or response["schema_version"] != 1):
        raise TransportError("INVALID_RESPONSE")
    status = response.get("status")
    if not isinstance(status, str):
        raise TransportError("INVALID_RESPONSE")
    if status in {"accepted", "pending", "completed"} or (
            status == "blocked" and "command_id" in response):
        operation = "submit" if status == "accepted" else "get"
        keys = {"schema_version", "status", "command_id", "command_state"}
        if status == "accepted":
            keys.add("result")
        if (set(response) != keys or request["operation"] != operation
                or response.get("command_id") != request["command_id"]
                or not isinstance(response.get("command_state"), str)
                or response["command_state"] not in INBOX_STATES):
            raise TransportError("INVALID_RESPONSE")
        state = response["command_state"]
        if ((status == "completed" and state != "completed")
                or (status == "blocked" and state != "blocked")
                or (status == "pending" and state not in
                    {"accepted", "preparing", "executing"})):
            raise TransportError("INVALID_RESPONSE")
        if status == "accepted":
            result = _fields(response["result"], {"replayed"})
            if type(result["replayed"]) is not bool:
                raise TransportError("INVALID_RESPONSE")
        return
    allowed_codes = {
        "INVALID_REQUEST", "INVALID_FRAME", "FRAME_TOO_LARGE", "PEER_FORBIDDEN",
        "ACTOR_FORBIDDEN", "ACCOUNT_FORBIDDEN", "ACTION_FORBIDDEN", "WORKER_BUSY",
        "ACCOUNT_COMMAND_BUSY", "INBOX_FULL", "COMMAND_NOT_FOUND",
        "INBOX_STATE_UNAVAILABLE", "STORE_UNAVAILABLE", "ENFORCEMENT_NOT_CONNECTED",
        "TRANSPORT_UNAVAILABLE", "IDEMPOTENCY_CONFLICT",
    }
    error = _fields(response.get("error"), {"code"})
    if (not isinstance(error["code"], str) or error["code"] not in allowed_codes
            or status != _error(error["code"])["status"]):
        raise TransportError("INVALID_RESPONSE")
    keys = {"schema_version", "status", "error"}
    if "result" in response:
        keys.add("result")
        if (request["operation"] != "snapshot"
                or error["code"] != "ENFORCEMENT_NOT_CONNECTED"):
            raise TransportError("INVALID_RESPONSE")
        result = _fields(response["result"], {
            "account", "access_state", "used_bytes", "limit_bytes", "valid_at",
            "revision", "quality", "gaps", "blocked_reasons", "apply_pending",
        })
        if (result["account"] != request["account"]
                or not isinstance(result["access_state"], str)
                or result["access_state"] not in {"unknown", "denied"}
                or not isinstance(result["quality"], str)
                or result["quality"] not in {"degraded", "observed"}
                or type(result["apply_pending"]) is not bool):
            raise TransportError("INVALID_RESPONSE")
        for key in ("used_bytes", "limit_bytes", "valid_at", "revision"):
            _integer(result[key])
        for key, allowed in (("blocked_reasons", {
                "manual", "quota", "billing", "expiry", "stale",
            }), ("gaps", {
                "legacy_partial", "previous_generation_tail_unknown",
                "generation_unstable", "api_error", "retired_generation", "counter_regressed",
            })):
            if (type(result[key]) is not list or len(result[key]) > len(allowed)
                    or any(not isinstance(value, str) or value not in allowed
                           for value in result[key])):
                raise TransportError("INVALID_RESPONSE")
    if set(response) != keys:
        raise TransportError("INVALID_RESPONSE")
