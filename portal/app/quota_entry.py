"""Trusted administrative entry for explicitly migrated accounts only.

Not HTTP endpoints. Caller routing requires explicit trusted composition.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import sqlite3
import time

from app.quota_transport import Command, Principal, decode_json, validate_response

from app.quota_policy import QuotaPolicyFinalizer
from app.quota_executor import QuotaExecutor


class _WorkerExpiryEntry:
    """Trusted cron hint. Worker independently rechecks policy; no target supplied."""

    def __init__(self, *, clients, users, gate, policy_path, xui_ro,
                 clock=lambda: time.time_ns() // 1_000_000):
        self.clients, self.users, self.gate = clients, users, gate
        self.policy_path, self.xui_ro, self.clock = policy_path, xui_ro, clock

    def reconcile(self, account: str) -> str:
        if account not in self.clients.accounts:
            raise ValueError("ACCOUNT_FORBIDDEN")
        try:
            with self.gate.hold():
                now = self.clock()
                if type(now) is not int or now < 0:
                    raise ValueError("CLOCK_UNAVAILABLE")
                view = self.clients.access.reader.snapshot(account, now)
                traffic = self.xui_ro.get_client_traffic(self.users[account].client_email)
                if traffic is None or type(traffic.expiry_time) is not int or traffic.expiry_time < 0:
                    raise ValueError("EXPIRY_UNAVAILABLE")
                # Open existing policy read-only: never initialize a replacement DB.
                with closing(sqlite3.connect(self.policy_path.resolve().as_uri() + '?mode=ro',
                                             uri=True, timeout=1)) as conn:
                    conn.execute('PRAGMA query_only=ON')
                    conn.execute('BEGIN')
                    policy = conn.execute('SELECT requires_payment,updated_at FROM billing_policy '
                                          'WHERE username=?', (account,)).fetchone()
                    if policy is None or policy[0] not in (0, 1) or not isinstance(policy[1], str):
                        raise ValueError("POLICY_UNAVAILABLE")
                    if policy[0] != 1 or not 0 < traffic.expiry_time <= now:
                        return 'not_due'
                    # Financial receipt identity distinguishes policy changes even
                    # when the existing billing timestamp has only second precision.
                    revision = None
                    for identifier, payload in conn.execute(
                            'SELECT command_id,payload FROM quota_policy_receipts ORDER BY rowid DESC'):
                        decoded = decode_json(payload.encode('utf-8'))
                        if type(decoded) is not dict:
                            raise ValueError("POLICY_UNAVAILABLE")
                        if decoded.get('account') == account:
                            revision = identifier
                            break
                identity = [account, view['period_id'], traffic.expiry_time, list(policy), revision]
                digest = hashlib.sha256(json.dumps(identity, separators=(',', ':'),
                    ensure_ascii=True).encode('utf-8')).hexdigest()
                command = Command('expiry:' + digest, account, 'expiry_reconcile',
                                  Principal('system', 'billing_cron'))
            # No gate held across socket IO; receipt acceptance never promises access.
            response = self.clients.submit(command)
            validate_response(response, command.request())
            return 'accepted' if response['status'] == 'accepted' else 'unavailable'
        except Exception:
            return 'unavailable'


class _WorkerAdminEntry:
    """Explicit AdminService bridge; no ledger/native writes or local execution."""

    def __init__(self, *, clients, users, admin_ids, policy_store, xui_ro,
                 clock=lambda: time.time_ns() // 1_000_000):
        if not clients.accounts <= users.keys() or not clients.accounts:
            raise ValueError("INVALID_ADMIN_WORKER_MAPPING")
        self.clients, self.admin_ids = clients, frozenset(admin_ids)
        self.accounts = {account: users[account].client_email for account in clients.accounts}
        self.policy_store, self.xui_ro, self.clock = policy_store, xui_ro, clock

    def submit(self, command_id: str, *, account: str, actor_id: int,
               action: str, days: int = 0, payment_request_id=None) -> dict:
        if type(actor_id) is not int or actor_id not in self.admin_ids or account not in self.accounts:
            raise ValueError("WORKER_PENDING")
        command = Command(command_id, account, action, Principal("telegram_admin", actor_id),
                          days, payment_request_id)
        try:
            response = self.clients.submit(command)
        except Exception:
            # Never dispatch a second time on an ambiguous response.
            raise ValueError("WORKER_PENDING") from None
        if response.get("status") == "conflict":
            raise ValueError("IDEMPOTENCY_CONFLICT")
        if (response.get("status") != "accepted" or response.get("command_id") != command_id
                or response.get("command_state") != "completed"):
            return {"state": "pending"}
        try:
            # Completion status alone is insufficient; bind the durable receipt
            # to this exact typed command in one read-only ledger transaction.
            with closing(sqlite3.connect(self.clients.access.reader.path.as_uri() + "?mode=ro",
                                         uri=True, timeout=1)) as conn:
                conn.execute("PRAGMA query_only=ON")
                conn.execute("BEGIN")
                row = conn.execute("SELECT i.payload,i.state,c.result,c.state,c.execution "
                    "FROM quota_inbox i JOIN commands c ON c.id=i.command_id "
                    "WHERE i.command_id=? AND i.account=? AND c.account=?",
                    (command_id, account, account)).fetchone()
                if row is None or row[1] != "completed" or row[3] != "confirmed":
                    raise ValueError()
                if decode_json(row[0].encode()) != command.to_dict():
                    raise ValueError("IDEMPOTENCY_CONFLICT")
                prepared, execution = decode_json(row[2].encode()), decode_json(row[4].encode())
                expected = dict(command_id=command_id, account=account, action=action, days=days,
                                payment_request_id=payment_request_id, principal=command.principal.to_dict(),
                                email=self.accounts[account])
                if any(prepared.get(key) != value for key, value in expected.items()):
                    raise ValueError("IDEMPOTENCY_CONFLICT")
                target, proof = execution["target"], execution["policy_proof"]
                if (type(target["expiry"]) is not int or target["expiry"] < 0
                        or type(target["enable"]) is not bool or type(target["paid"]) is not bool
                        or any(target[key] != prepared["target"][key] for key in ("expiry", "paid"))
                        or target["enable"] and not prepared["target"]["enable"]
                        or proof.get("verified") is not True or proof.get("command_id") != command_id
                        or proof.get("payment_request_id") != payment_request_id
                        or proof.get("paid") is not target["paid"]):
                    raise ValueError()
        except Exception as exc:
            code = "IDEMPOTENCY_CONFLICT" if str(exc) == "IDEMPOTENCY_CONFLICT" else "WORKER_PENDING"
            raise ValueError(code) from None
        status = "unknown"
        try:
            traffic = self.xui_ro.get_client_traffic(self.accounts[account])
            paid = self.policy_store.get_requires_payment(account)
            status = self.clients.access.access(account, traffic=traffic,
                requires_payment=paid, now_ms=self.clock()).status
        except Exception:
            pass
        # Financial completion is historical; it does not imply live VPN access.
        return dict(state="confirmed", execution=dict(target=target), access_status=status)


class QuotaEntry:
    def __init__(self, *, commands, store, telegram, xui, gate, accounts,
                 admin_ids, runtime_verifier, expected_roles, clock, runtime_applier=None):
        if gate is None or commands.gate is not gate or store.gate is not gate:
            raise ValueError("SHARED_GATE_REQUIRED")
        self.commands, self.store, self.telegram, self.xui = commands, store, telegram, xui
        self.gate, self.accounts, self.admin_ids = gate, dict(accounts), frozenset(admin_ids)
        self.runtime, self.roles, self.clock = runtime_verifier, expected_roles, clock
        self.runtime_applier = runtime_applier

    def submit(self, command_id: str, *, account: str, actor_id: int,
               action: str, days: int = 0, payment_request_id=None) -> dict:
        if type(actor_id) is not int or actor_id not in self.admin_ids:
            raise PermissionError("ADMIN_REQUIRED")
        if account not in self.accounts:
            raise LookupError("ACCOUNT_NOT_MIGRATED")
        email, remark = self.accounts[account]
        with self.gate.hold():
            try:
                previous = self.commands.get(command_id)
            except LookupError:
                previous = None
            identity = dict(account=account, email=email, actor_id=actor_id,
                            action=action, days=days, payment_request_id=payment_request_id)
            if previous is not None:
                if any(previous["prepared"].get(key) != value for key, value in identity.items()):
                    raise ValueError("IDEMPOTENCY_CONFLICT")
            else:
                if action not in ("extend", "approve_payment", "require_payment", "set_free", "disable"):
                    raise ValueError("INVALID_ACTION")
                if (action == "approve_payment") != (payment_request_id is not None):
                    raise ValueError("INVALID_PAYMENT_IDENTITY")
                native = self.xui.capture_target_state(inbound_remark=remark, client_email=email)
                paid = self.telegram.get_requires_payment(account)
                claimed_here = False
                if action == "approve_payment":
                    request = self.telegram.get_payment_request(payment_request_id)
                    if (request is None or request.username != account or request.client_email != email
                            or request.status not in ("pending", "processing")
                            or (request.status == "processing" and request.admin_chat_id != actor_id)):
                        raise ValueError("PAYMENT_REQUEST_UNAVAILABLE")
                    if request.status == "pending":
                        request = self.telegram.claim_payment_request(payment_request_id, admin_chat_id=actor_id)
                        if request is None:
                            raise ValueError("PAYMENT_REQUEST_BUSY")
                        claimed_here = True
                try:
                    self.commands.prepare(command_id, **identity,
                        current_expiry=native["expiry"], current_enable=native["enable"],
                        current_paid=paid, native_depleted=native["native_depleted"],
                        source_fingerprint=native["fingerprint"], now_ms=self.clock())
                except Exception:
                    # Never release a claim if prepare committed but its response
                    # was lost. Its durable journal must be reconciled first.
                    try:
                        self.commands.get(command_id)
                    except LookupError:
                        if claimed_here:
                            self.telegram.release_payment_request(payment_request_id, admin_chat_id=actor_id)
                    raise
            finalizer = QuotaPolicyFinalizer(self.telegram, self.commands, gate=self.gate,
                accounts={key: value[0] for key, value in self.accounts.items()}, actor_id=actor_id)
            executor = QuotaExecutor(self.commands, self.store, self.xui, gate=self.gate,
                runtime_verifier=self.runtime, policy_finalizer=finalizer,
                expected_roles=self.roles, clock=self.clock, runtime_applier=self.runtime_applier)
            return executor.run(command_id, inbound_remark=remark)
