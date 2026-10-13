"""Explicit local worker assembly. No listener, daemon or production cutover.

The caller supplies an already migrated ledger and trusted native/runtime
adapters. Assembly initializes command/intent/financial journals, but never
polls, applies a target, binds a socket or restores runtime access.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import signal
import threading
import time

from app.quota_broker_client import BrokerClient
from app.quota_collector import QuotaCollector
from app.quota_commands import QuotaCommands
from app.config import _QuotaClientConfig
from app.quota_executor import QuotaExecutor
from app.quota_entry import _WorkerAdminEntry, _WorkerExpiryEntry
from app.quota_finance import QuotaFinance
from app.quota_gate import WorkerGate
from app.quota_intents import IntentJournal, SafetyIntents
from app.quota_policy import QuotaPolicyFinalizer
from app.quota_reader import QuotaSnapshotReader
from app.quota_scheduler import CombinedBackend, ExpiryBackend, WorkerScheduler
from app.quota_service import _BrokerAccessService
from app.quota_transport import (
    Authorization, Command, CommandEndpoint, Inbox, SocketClient, SocketServer, TransportError,
)
from app.quota_worker import ExecutorBackend, InboxWorker
from app.xui_admin import XuiAdmin


@dataclass(frozen=True)
class _WorkerComposition:
    endpoint: CommandEndpoint
    scheduler: WorkerScheduler
    access: _BrokerAccessService


@dataclass(frozen=True)
class _QuotaPortalClients:
    """Explicit staged clients, not HTTP authorization or a production cutover."""

    accounts: frozenset[str]
    commands: SocketClient
    access: _BrokerAccessService

    def submit(self, command: Command) -> dict:
        if not isinstance(command, Command) or command.account not in self.accounts:
            raise TransportError("ACCOUNT_FORBIDDEN")
        return self.commands.request(command.request())


class _LegacyMutationBlocked(RuntimeError):
    def __init__(self):
        super().__init__("MIGRATED_ACCOUNT_REQUIRES_WORKER")


class _GuardedLegacyXuiAdmin(XuiAdmin):
    """Cooperative legacy adapter. Never supplied to the worker executor."""

    def __init__(self, path, *, managed_emails, gate):
        super().__init__(path)
        self._managed_emails, self._gate = managed_emails, gate

    def _change_client(self, *, inbound_remark, client_email, mode,
                       expiry_ms=0, enable=True, days=0, restart=True):
        with self._gate.hold():
            # Reject global apply before SQLite commit, including other accounts.
            if client_email in self._managed_emails or restart and self._managed_emails:
                raise _LegacyMutationBlocked()
            return super()._change_client(inbound_remark=inbound_remark, client_email=client_email,
                mode=mode, expiry_ms=expiry_ms, enable=enable, days=days, restart=restart)

    def apply_absolute_target(self, **kwargs):
        raise _LegacyMutationBlocked()  # Worker-only operation, not a legacy escape.

    def restart_xui(self):
        with self._gate.hold():
            if self._managed_emails:
                raise _LegacyMutationBlocked()
            return super().restart_xui()

    def restart_xui_background(self):
        # No background thread may outlive the cooperative mutation gate.
        raise _LegacyMutationBlocked()


class _GuardedLegacyStore:
    """Policy/payment guard around existing bot store; no initialization IO.

    Metadata, read and admin-action journal methods delegate unchanged. This is
    a trusted-code adapter, not an OS boundary against arbitrary private SQL.
    """

    def __init__(self, store, *, managed_accounts, gate):
        self._store, self._managed_accounts, self._gate = store, managed_accounts, gate

    def __getattr__(self, name):
        return getattr(self._store, name)

    def set_requires_payment(self, username, requires_payment):
        with self._gate.hold():
            if username in self._managed_accounts:
                raise _LegacyMutationBlocked()
            return self._store.set_requires_payment(username, requires_payment)

    def _payment(self, method, request_id, **kwargs):
        with self._gate.hold():
            request = self._store.get_payment_request(request_id)
            if request is None or request.username in self._managed_accounts:
                raise _LegacyMutationBlocked()
            return getattr(self._store, method)(request_id, **kwargs)

    def claim_payment_request(self, request_id, *, admin_chat_id):
        return self._payment("claim_payment_request", request_id, admin_chat_id=admin_chat_id)

    def release_payment_request(self, request_id, *, admin_chat_id):
        return self._payment("release_payment_request", request_id, admin_chat_id=admin_chat_id)

    def finalize_payment_request(self, request_id, **kwargs):
        return self._payment("finalize_payment_request", request_id, **kwargs)

    def resolve_payment_request(self, request_id, **kwargs):
        return self._payment("resolve_payment_request", request_id, **kwargs)

    def finalize_quota_policy(self, *args, **kwargs):
        raise _LegacyMutationBlocked()  # Financial receipts belong to the worker.


@dataclass(frozen=True)
class _LegacyGuards:
    xui: _GuardedLegacyXuiAdmin
    store: _GuardedLegacyStore


@dataclass(frozen=True)
class _CallerRouting:
    settings: _QuotaClientConfig
    mappings: tuple
    gate: WorkerGate
    clients: _QuotaPortalClients
    deployment: object | None = None


def _prepare_caller_routing(config, *, gate: WorkerGate) -> _CallerRouting:
    """Local trusted injection, not a production deployment acceptance token."""
    if not isinstance(gate, WorkerGate):
        raise ValueError("SHARED_WORKER_GATE_REQUIRED")
    clients = _prepare_quota_clients(config.quota_clients)
    if not clients.accounts <= config.users.keys():
        raise ValueError("CALLER_ROUTING_UNAVAILABLE")
    mappings = tuple(sorted((account, config.users[account].client_email,
        config.users[account].inbound_remark or config.inbound_remark) for account in clients.accounts))
    return _CallerRouting(config.quota_clients, mappings, gate, clients)


def _prepare_session_caller_routing(config, session) -> _CallerRouting:
    from app.quota_deployment import _DeploymentSession, _inspect_deployment
    if (not isinstance(session, _DeploymentSession) or session.role != 'portal'
            or _inspect_deployment(config, session.manifest_path) != session.report):
        raise ValueError('CALLER_ROUTING_UNAVAILABLE')
    session.check()
    prepared = _prepare_caller_routing(config, gate=session.gate)
    return _CallerRouting(prepared.settings, prepared.mappings, prepared.gate,
                          prepared.clients, session)


def _caller_routing(config) -> _CallerRouting | None:
    routing = getattr(config, '_quota_routing', None)
    if routing is None:
        return None
    if not isinstance(routing, _CallerRouting) or routing.settings != config.quota_clients:
        raise ValueError("CALLER_ROUTING_UNAVAILABLE")
    if routing.deployment is not None:
        routing.deployment.check()
    if not routing.clients.accounts <= config.users.keys():
        raise ValueError("CALLER_ROUTING_UNAVAILABLE")
    mappings = tuple(sorted((account, config.users[account].client_email,
        config.users[account].inbound_remark or config.inbound_remark) for account in routing.clients.accounts))
    if mappings != routing.mappings:
        raise ValueError("CALLER_ROUTING_UNAVAILABLE")
    return routing


def _connection_quota_kwargs(config) -> dict:
    routing = _caller_routing(config)
    return {} if routing is None else dict(quota_service=routing.clients.access,
                                          quota_accounts=routing.clients.accounts)


def _expiry_caller_entry(config, store, xui_ro):
    routing = _caller_routing(config)
    if routing is None:
        return None
    return _WorkerExpiryEntry(clients=routing.clients, users=config.users, gate=routing.gate,
                             policy_path=store.db_path, xui_ro=xui_ro)


def _legacy_caller_adapters(config, store, xui):
    routing = _caller_routing(config)
    if routing is None:
        return store, xui
    guards = _prepare_legacy_guards(config, store=store, gate=routing.gate)
    return guards.store, guards.xui


def _admin_caller_kwargs(config, store, xui_ro, xui_admin) -> dict:
    routing = _caller_routing(config)
    guarded_store, guarded_xui = _legacy_caller_adapters(config, store, xui_admin)
    result = dict(config=config, store=guarded_store, xui_ro=xui_ro, xui_admin=guarded_xui)
    if routing is not None:
        entry = _WorkerAdminEntry(clients=routing.clients, users=config.users,
            admin_ids=config.telegram.admin_chat_ids, policy_store=store, xui_ro=xui_ro)
        result.update(quota_entry=entry, quota_service=routing.clients.access)
    return result


def _prepare_legacy_guards(config, *, store, gate: WorkerGate) -> _LegacyGuards:
    """Explicit staged guard injection; config loading never activates it."""
    accounts = config.quota_clients.accounts
    if (not isinstance(gate, WorkerGate) or not isinstance(accounts, frozenset)
            or not accounts or not accounts <= config.users.keys()):
        raise ValueError("INVALID_LEGACY_GUARD_CONFIGURATION")
    emails = frozenset(config.users[account].client_email for account in accounts)
    if any(not isinstance(email, str) or not email for email in emails):
        raise ValueError("INVALID_LEGACY_GUARD_CONFIGURATION")
    return _LegacyGuards(_GuardedLegacyXuiAdmin(config.xui_db_path, managed_emails=emails, gate=gate),
                         _GuardedLegacyStore(store, managed_accounts=accounts, gate=gate))


def _prepare_quota_clients(settings: _QuotaClientConfig) -> _QuotaPortalClients:
    """Construct staged clients without IO; caller activation remains prohibited.

    Reader opens only existing read-only ledger. No writer, scheduler or XuiAdmin
    is constructed; the access implementation performs broker snapshot only.
    """
    if (not isinstance(settings, _QuotaClientConfig) or type(settings.enabled) is not bool
            or settings.enabled
            or not isinstance(settings.accounts, frozenset) or not settings.accounts):
        raise ValueError("INVALID_QUOTA_CLIENT_CONFIGURATION")
    if not all(isinstance(path, Path) for path in
               (settings.ledger_path, settings.command_socket, settings.broker_socket)):
        raise ValueError("INVALID_QUOTA_CLIENT_CONFIGURATION")
    broker = BrokerClient(accounts=settings.accounts, path=settings.broker_socket, expected_uid=0)
    commands = SocketClient(settings.command_socket)
    if (not settings.ledger_path.is_absolute()
            or len({settings.ledger_path, settings.command_socket, settings.broker_socket}) != 3
            or any(".." in path.parts for path in
                   (settings.ledger_path, settings.command_socket, settings.broker_socket))):
        raise ValueError("INVALID_QUOTA_CLIENT_CONFIGURATION")
    return _QuotaPortalClients(settings.accounts, commands,
                              _BrokerAccessService(QuotaSnapshotReader(settings.ledger_path), broker))


def _prepare_worker_admin_entry(config, *, policy_store, xui_ro,
                                clock=lambda: time.time_ns() // 1_000_000) -> _WorkerAdminEntry:
    """Explicit staged bridge for existing Telegram-authenticated AdminService.

    Caller injects returned entry/access together; production auto wiring and
    configuration enabled=true remain unavailable until all callers migrate.
    """
    return _WorkerAdminEntry(clients=_prepare_quota_clients(config.quota_clients),
        users=config.users, admin_ids=config.telegram.admin_chat_ids,
        policy_store=policy_store, xui_ro=xui_ro, clock=clock)


def _prepare_guarded_admin_service(config, *, store, xui_ro, gate: WorkerGate):
    """Prepare one staged AdminService with matching bridge and legacy guards."""
    from app.admin_service import AdminService
    guards = _prepare_legacy_guards(config, store=store, gate=gate)
    entry = _prepare_worker_admin_entry(config, policy_store=store, xui_ro=xui_ro)
    return AdminService(config=config, store=guards.store, xui_ro=xui_ro,
        xui_admin=guards.xui, quota_entry=entry, quota_service=entry.clients.access)


def _compose_worker(*, store, accounts: dict[str, tuple[str, str]],
                    authorization: Authorization, broker: BrokerClient, xui,
                    policy_store, node: str, stats_reader, runtime_verifier,
                    expected_roles: tuple[str, ...], clock,
                    monotonic=time.monotonic) -> _WorkerComposition:
    """Assemble existing contracts; explicitly run scheduler/use inherited listener.

    runtime_verifier must implement the approved full role/policy proof contract.
    No runtime applier is installed: a mismatch stays pending. This private
    factory is not a production acceptance or an enable recovery mechanism.
    """
    if (store.gate is None or not accounts
            or not isinstance(authorization, Authorization)
            or not isinstance(broker, BrokerClient) or broker.expected_uid != 0
            or frozenset(accounts) != authorization.accounts
            or frozenset(accounts) != broker.accounts
            or not isinstance(node, str) or not node
            or not expected_roles or len(set(expected_roles)) != len(expected_roles)
            or any(not isinstance(role, str) or not role for role in expected_roles)
            or not all(callable(adapter) for adapter in
                       (stats_reader, runtime_verifier, clock, monotonic))):
        raise ValueError("INVALID_WORKER_COMPOSITION")
    mappings = dict(accounts)
    for mapping in mappings.values():
        if (not isinstance(mapping, tuple) or len(mapping) != 2
                or any(not isinstance(value, str) or not value for value in mapping)):
            raise ValueError("INVALID_WORKER_COMPOSITION")
    emails = {account: mapping[0] for account, mapping in mappings.items()}
    if len(set(emails.values())) != len(emails):
        raise ValueError("INVALID_WORKER_COMPOSITION")
    # Fail before journal migrations; never silently bootstrap an account.
    now = clock()
    for account in mappings:
        store.snapshot(account, now)

    gate = store.gate
    commands = QuotaCommands(store.path, gate=gate)
    journal = IntentJournal(store.path, gate=gate)
    inbox = Inbox(store.path, gate=gate, clock=clock)
    finance = QuotaFinance(policy_store)

    def executor(*, actor_id=None, principal=None):
        return QuotaExecutor(
            commands, store, xui, gate=gate, runtime_verifier=runtime_verifier,
            clock=clock, expected_roles=expected_roles,
            policy_finalizer=QuotaPolicyFinalizer(
                policy_store, commands, gate=gate, accounts=emails,
                actor_id=actor_id, principal=principal))

    financial = ExecutorBackend(
        commands, accounts=mappings, xui=xui, policy_store=policy_store,
        clock=clock, executor_factory=lambda actor: executor(actor_id=actor),
        typed_executor_factory=lambda principal: executor(principal=principal),
        finance=finance)
    safety = SafetyIntents(
        journal=journal, store=store, xui=xui, policy_store=policy_store,
        accounts=mappings, clock=clock, expected_roles=expected_roles,
        broker=broker, monotonic=monotonic)
    worker = InboxWorker(inbox, authorization,
                         CombinedBackend(financial, ExpiryBackend(safety)))
    collector = QuotaCollector(
        store=store, gate=gate, accounts=emails, node=node,
        generation_reader=lambda: broker.generation(deadline=monotonic() + 4),
        stats_reader=stats_reader, clock=clock, monotonic=monotonic)
    scheduler = WorkerScheduler(safety=safety, worker=worker, collector=collector,
                                broker=broker, monotonic=monotonic)
    access = _BrokerAccessService(QuotaSnapshotReader(store.path), broker, monotonic=monotonic)
    return _WorkerComposition(CommandEndpoint(inbox, authorization), scheduler, access)


class _WorkerRuntime:
    """One-shot supervisor for a prepared listener and cooperative scheduler.

    No daemon threads: an adapter that ignores cancellation must remain visible
    to the process manager, rather than being reported as successfully stopped.
    The listener path belongs to its manager and is never unlinked here.
    """

    def __init__(self, composition: _WorkerComposition, server: SocketServer, *,
                 shutdown_seconds: float = 10, deployment=None):
        if server.endpoint is not composition.endpoint or not 0 < shutdown_seconds <= 10:
            raise ValueError("INVALID_WORKER_RUNTIME")
        self.composition, self.server = composition, server
        self.shutdown_seconds = shutdown_seconds
        self.deployment = deployment
        self._started = False
        self._start_lock = threading.Lock()

    def run(self, stop: threading.Event) -> None:
        with self._start_lock:
            if self._started:
                raise TransportError("WORKER_ALREADY_STARTED")
            self._started = True
        errors = []
        threads = []
        deployment_started = False

        def component(run):
            try:
                run(stop)
                if not stop.is_set():
                    errors.append("WORKER_COMPONENT_STOPPED")
            except BaseException:
                errors.append("WORKER_COMPONENT_UNAVAILABLE")
            finally:
                stop.set()

        try:
            if self.deployment is not None:
                self.deployment.check_worker(self.composition)
                self.deployment.begin_worker()
                deployment_started = True
            if not stop.is_set():
                for run in (self.server.serve, self.composition.scheduler.run):
                    thread = threading.Thread(target=component, args=(run,), daemon=False)
                    thread.start()
                    threads.append(thread)
                next_check = time.monotonic() + 1
                while not stop.wait(0.05):
                    if self.deployment is not None and time.monotonic() >= next_check:
                        self.deployment.check_worker(self.composition)
                        next_check = time.monotonic() + 1
        finally:
            stop.set()
            deadline = time.monotonic() + self.shutdown_seconds
            for thread in threads:
                thread.join(timeout=max(0, deadline - time.monotonic()))
            # The accept loop owns listener use; don't close under a live thread.
            if not threads or not threads[0].is_alive():
                self.server.listener.close()
            if any(thread.is_alive() for thread in threads):
                raise TransportError("WORKER_SHUTDOWN_INCOMPLETE") from None
            if deployment_started:
                self.deployment.finish_worker()
        if errors:
            raise TransportError(errors[0]) from None


def _run_systemd_worker(composition: _WorkerComposition, socket_path: Path, *, deployment=None) -> None:
    """Validate FD3 before starting either loop; handle signals on main thread.

    This entry requires explicitly prepared composition, not deployment config.
    systemd retains socket ownership; original FD3 lives until process exit.
    """
    if threading.current_thread() is not threading.main_thread():
        raise ValueError("MAIN_THREAD_REQUIRED")
    listener_options = {} if deployment is None else dict(owner_uid=0,
                                                         group_gid=deployment.report.shared_gid)
    server = SocketServer.from_systemd(socket_path, composition.endpoint, **listener_options)
    runtime = _WorkerRuntime(composition, server, deployment=deployment)
    stop = threading.Event()
    previous = {}
    try:
        for number in (signal.SIGTERM, signal.SIGINT):
            previous[number] = signal.getsignal(number)
            signal.signal(number, lambda *_: stop.set())
        runtime.run(stop)
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
        if not runtime._started:
            server.listener.close()
