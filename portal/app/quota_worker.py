"""Local inbox consumer; no service startup, broker or automatic runtime restart."""
from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import Callable, Protocol

from app.quota_commands import QuotaCommands
from app.quota_executor import QuotaExecutor
from app.quota_gate import WorkerBusy
from app.quota_transport import Authorization, Command, Inbox, Principal, TransportError
from app.quota_finance import QuotaFinance

logger = logging.getLogger(__name__)


class CommandBackend(Protocol):
    """Trusted adapter: prepare is durable/idempotent, step advances one stage."""

    gate: object
    path: object

    def supports(self, command: Command) -> bool: ...

    def prepare(self, command: Command) -> None: ...

    def step(self, command: Command) -> str: ...


@dataclass(frozen=True)
class WorkerResult:
    command_id: str | None
    state: str
    code: str | None = None


class InboxWorker:
    """Call tick from the future scheduler, between observation/safety work.

    No SQLite transaction spans backend calls. The shared gate serializes
    one preparation or executor stage, never the entire command lifecycle.
    """

    def __init__(self, inbox: Inbox, authorization: Authorization,
                 backend: CommandBackend):
        if (backend.gate is not inbox.gate
                or backend.path.resolve() != inbox.path):
            raise ValueError("SHARED_WORKER_LEDGER_REQUIRED")
        self.inbox, self.authorization, self.backend = inbox, authorization, backend
        self._last_id: str | None = None

    def tick(self, *, fault: Callable[[str], None] | None = None) -> WorkerResult:
        identifier = None
        try:
            with self.inbox.gate.hold():
                pending = self.inbox.pending()
                if not pending:
                    return WorkerResult(None, "idle")
                # Round robin includes unsupported/unavailable commands: one
                # waiting account must not starve another. Order is deterministic.
                ids = [item.command.command_id for item in pending]
                index = ((ids.index(self._last_id) + 1) % len(ids)
                         if self._last_id in ids else 0)
                record = pending[index]
                command = record.command
                identifier = self._last_id = command.command_id
                self.authorization.command(command)
                if not self.backend.supports(command):
                    return WorkerResult(identifier, record.state, "ADAPTER_NOT_CONNECTED")
                if record.state == "accepted":
                    self.inbox.transition(identifier, "accepted", "preparing")
                    if fault:
                        fault("preparing")
                    # Accepted boundary was already committed by transport.
                    return WorkerResult(identifier, "preparing")
                if record.state == "preparing":
                    self.backend.prepare(command)
                    if fault:
                        fault("prepared")
                    self.inbox.transition(identifier, "preparing", "executing")
                    return WorkerResult(identifier, "executing")
                state = self.backend.step(command)
                if fault:
                    fault("executed")
                if state not in {"prepared", "applying", "awaiting_runtime",
                                 "awaiting_policy", "confirmed", "blocked"}:
                    raise ValueError("INVALID_EXECUTOR_RESULT")
                terminal = {"confirmed": "completed", "blocked": "blocked"}.get(state)
                if terminal:
                    self.inbox.transition(identifier, "executing", terminal)
                    if fault:
                        fault("terminal")
                return WorkerResult(identifier, terminal or "executing")
        except WorkerBusy:
            return WorkerResult(identifier, "unavailable", "WORKER_BUSY")
        except TransportError as exc:
            # Only sanitized allowlist codes; never return backend exception text.
            code = exc.code if exc.code in {
                "ACTOR_FORBIDDEN", "ACCOUNT_FORBIDDEN", "ACTION_FORBIDDEN",
            } else "WORKER_UNAVAILABLE"
            return WorkerResult(identifier, "unavailable", code)
        except Exception:
            logger.warning("Quota inbox worker stage unavailable")
            return WorkerResult(identifier, "unavailable", "WORKER_UNAVAILABLE")


class ExecutorBackend:
    """Typed financial bridge; historical numeric commands retain old identity.

    System/expiry/access reconciliation remains a separate safety adapter.
    No actor substitution and no fallback to legacy writers.
    """

    def __init__(self, commands: QuotaCommands, *, accounts: dict[str, tuple[str, str]],
                 xui, policy_store, clock: Callable[[], int],
                 executor_factory: Callable[[int], QuotaExecutor],
                 typed_executor_factory: Callable[[Principal], QuotaExecutor] | None = None,
                 finance: QuotaFinance | None = None):
        if commands.gate is None:
            raise ValueError("SHARED_WORKER_GATE_REQUIRED")
        self.commands, self.gate, self.path = commands, commands.gate, commands.path
        self.accounts = dict(accounts)
        if (not self.accounts or any(
                type(value) is not tuple or len(value) != 2
                or any(not isinstance(part, str) or not part for part in value)
                for value in self.accounts.values())):
            raise ValueError("TRUSTED_ACCOUNT_MAPPING_REQUIRED")
        self.xui, self.policy_store, self.clock = xui, policy_store, clock
        self.executor_factory = executor_factory
        if typed_executor_factory is not None and finance is None:
            raise ValueError("TYPED_FINANCIAL_STORE_REQUIRED")
        if finance is not None and finance.store is not policy_store:
            raise ValueError("FINANCIAL_STORE_MISMATCH")
        self.typed_executor_factory, self.finance = typed_executor_factory, finance

    def supports(self, command: Command) -> bool:
        actions = {"extend", "require_payment", "set_free", "disable"}
        if self.typed_executor_factory is not None and self.finance is not None:
            actions.add("approve_payment")
        return (command.principal.kind != "system" and command.account in self.accounts
                and command.action in actions and (command.principal.kind == "telegram_admin"
                    or self.typed_executor_factory is not None))

    def _identity(self, command: Command, *, typed: bool = False) -> dict:
        if not self.supports(command):
            raise ValueError("ADAPTER_NOT_CONNECTED")
        identity = dict(account=command.account, email=self.accounts[command.account][0],
                    action=command.action,
                    days=command.days, payment_request_id=command.payment_request_id)
        if typed:
            identity["principal"] = command.principal
        elif command.principal.kind == "telegram_admin":
            identity["actor_id"] = command.principal.subject
        else:
            raise ValueError("INVALID_LEGACY_ACTOR")
        return identity

    def _existing(self, command: Command) -> dict | None:
        try:
            previous = self.commands.get(command.command_id)
        except LookupError:
            return None
        typed = "principal" in previous["prepared"]
        identity = self._identity(command, typed=typed)
        if typed:
            identity["principal"] = command.principal.to_dict()
        if any(previous["prepared"].get(key) != value for key, value in identity.items()):
            raise ValueError("IDEMPOTENCY_CONFLICT")
        return previous

    def prepare(self, command: Command) -> None:
        with self.gate.hold():
            # Recovery must reuse original absolute target before observing a
            # newly changed native expiry; never add days a second time.
            if self._existing(command) is not None:
                return
            email, remark = self.accounts[command.account]
            if command.action == "approve_payment":
                self.finance.claim(command, email)
            native = self.xui.capture_target_state(
                inbound_remark=remark, client_email=email)
            self.commands.prepare(command.command_id, **self._identity(
                command, typed=self.typed_executor_factory is not None),
                                  current_expiry=native["expiry"],
                                  current_enable=native["enable"],
                                  current_paid=self.policy_store.get_requires_payment(
                                      command.account),
                                  native_depleted=native["native_depleted"],
                                  source_fingerprint=native["fingerprint"],
                                  now_ms=self.clock())

    def step(self, command: Command) -> str:
        with self.gate.hold():
            previous = self._existing(command)
            if previous is None:
                raise ValueError("COMMAND_NOT_PREPARED")
            if "principal" in previous["prepared"]:
                if self.typed_executor_factory is None:
                    raise ValueError("TYPED_EXECUTOR_REQUIRED")
                executor = self.typed_executor_factory(command.principal)
            else:
                executor = self.executor_factory(command.principal.subject)
            if (not isinstance(executor, QuotaExecutor) or executor.gate is not self.gate
                    or executor.commands is not self.commands or executor.xui is not self.xui
                    or executor.clock is not self.clock):
                raise ValueError("EXECUTOR_COMPOSITION_MISMATCH")
            record = executor.step(command.command_id,
                                   inbound_remark=self.accounts[command.account][1])
            return record["state"]
