"""Explicit local worker loop; no daemon/service registration or VPS operations."""
from __future__ import annotations

import logging
import math
import threading
import time
import uuid

from app.quota_gate import WorkerBusy
from app.quota_transport import Command

logger = logging.getLogger(__name__)


class ExpiryBackend:
    """System cron requests trigger a current policy check, never supply a target."""

    def __init__(self, safety):
        self.safety, self.gate, self.path = safety, safety.gate, safety.path

    def supports(self, command: Command) -> bool:
        return (command.principal.kind == "system" and command.action == "expiry_reconcile"
                and command.account in self.safety.accounts)

    def prepare(self, command: Command) -> None:
        if not self.supports(command):
            raise ValueError("INVALID_SYSTEM_ACTION")
        self.safety.refresh(command.account, "expiry:" + uuid.uuid4().hex)

    def step(self, command: Command) -> str:
        self.prepare(command)
        view = self.safety.store.snapshot(command.account, self.safety.clock())
        # The system request's own inbox marker is not financial execution.
        # Other commands and every unsettled intent still prevent completion.
        pending = view["intent_pending"] or any(
            identifier != command.command_id for identifier in view["pending_commands"])
        return "awaiting_runtime" if pending else "confirmed"


class CombinedBackend:
    def __init__(self, *backends):
        if not backends or any(
                item.gate is not backends[0].gate
                or item.path.resolve() != backends[0].path.resolve() for item in backends):
            raise ValueError("SHARED_BACKEND_COMPOSITION_REQUIRED")
        self.backends, self.gate, self.path = backends, backends[0].gate, backends[0].path

    def supports(self, command):
        return sum(item.supports(command) for item in self.backends) == 1

    def _backend(self, command):
        matches = [item for item in self.backends if item.supports(command)]
        if len(matches) != 1:
            raise ValueError("AMBIGUOUS_OR_UNAVAILABLE_ADAPTER")
        return matches[0]

    def prepare(self, command):
        self._backend(command).prepare(command)

    def step(self, command):
        return self._backend(command).step(command)


class WorkerScheduler:
    """Safety first, one account poll and one financial stage per cycle.

    Injected RPC adapters must enforce absolute deadlines. A cooperative
    Python loop cannot stop a blocked callable or replace the independent
    finite fence broker. Budget overrun suppresses remaining financial work.
    """

    def __init__(self, *, safety, worker, collector=None, monotonic=time.monotonic,
                 interval: float = 5, budget: float = 5, broker=None):
        if (worker.inbox.gate is not safety.gate or worker.inbox.path != safety.path
                or type(interval) not in {int, float} or not 0 < interval <= 5
                or type(budget) not in {int, float} or not 0 < budget <= 5):
            raise ValueError("INVALID_SCHEDULER_CONFIGURATION")
        if collector is not None and (collector.gate is not safety.gate
                or collector.store is not safety.store
                or set(collector.accounts) != set(safety.accounts)):
            raise ValueError("COLLECTOR_COMPOSITION_MISMATCH")
        if broker is not None and collector is None:
            raise ValueError("BROKER_PUBLICATION_REQUIRES_COLLECTOR")
        self.safety, self.worker, self.collector = safety, worker, collector
        self.broker = broker
        self.monotonic, self.interval, self.budget = monotonic, interval, budget
        self._due = {account: float("-inf") for account in safety.accounts}
        self._last_clock = None

    def cycle(self) -> dict:
        start = self.monotonic()
        if (not math.isfinite(start) or self._last_clock is not None
                and start < self._last_clock):
            return {"code": "MONOTONIC_CLOCK_INVALID"}
        self._last_clock = start
        account = min(self._due, key=self._due.get)
        result = {}
        if start >= self._due[account]:
            event = "scheduler:" + uuid.uuid4().hex
            try:
                self.safety.refresh(account, event + ":before")
                result["policy"] = "checked"
            except WorkerBusy:
                result["policy"] = "WORKER_BUSY"
            except Exception:
                logger.warning("Quota scheduler policy check unavailable")
                result["policy"] = "POLICY_UNAVAILABLE"
            if self.monotonic() - start < self.budget:
                self._due[account] = start + self.interval
                if self.collector is not None:
                    try:
                        event_id = event + ":observe"
                        observation = self.collector.poll_account(event_id, account)
                        result["observation"] = "attempted"
                        # poll_account has committed and released WorkerGate. The
                        # broker independently verifies this durable event reference.
                        if (type(observation) is dict
                                and "observation_issue" in observation
                                and observation["observation_issue"] is None
                                and observation.get("account") == account
                                and type(observation.get("valid_at")) is int
                                and observation["valid_at"] == observation.get("attempt_at")):
                            if self.broker is None:
                                result["publication"] = "BROKER_NOT_CONNECTED"
                            elif self.monotonic() - start < self.budget:
                                try:
                                    publication = self.broker.publish_observation(
                                        account, event_id,
                                        deadline=min(start + self.budget, self.monotonic() + 4))
                                    if (type(publication) is not dict
                                            or set(publication) != {"status", "replayed"}
                                            or publication["status"] != "published"
                                            or type(publication["replayed"]) is not bool):
                                        raise ValueError("PUBLICATION_NOT_VERIFIED")
                                    result["publication"] = "published"
                                except Exception:
                                    logger.warning("Quota broker publication unavailable")
                                    result["publication"] = "BROKER_UNAVAILABLE"
                            else:
                                result["publication"] = "CYCLE_BUDGET_EXCEEDED"
                        else:
                            result["publication"] = "OBSERVATION_NOT_COMPLETE"
                    except WorkerBusy:
                        self._due[account] = start
                        result["observation"] = "WORKER_BUSY"
                    except Exception:
                        logger.warning("Quota scheduler observation unavailable")
                        result["observation"] = "OBSERVATION_UNAVAILABLE"
                else:
                    result["observation"] = "COLLECTOR_NOT_CONNECTED"
        if self.monotonic() - start < self.budget:
            result["safety"] = self.safety.step()
        if self.monotonic() - start < self.budget:
            result["command"] = self.worker.tick()
        if self.monotonic() - start >= self.budget:
            result["code"] = "CYCLE_BUDGET_EXCEEDED"
        return result

    def run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            self.cycle()
            stop.wait(0.1)
