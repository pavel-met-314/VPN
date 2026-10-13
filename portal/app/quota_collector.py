"""One serialized accounting poll. No daemon, migration or enforcement startup."""
from __future__ import annotations

import math
import time
from typing import Callable

from app.quota_runtime_adapters import RuntimeReadError, XrayReadApi, _json, MAX_OUTPUT


class StatsReader:
    def __init__(self, api: XrayReadApi):
        self.api = api

    def __call__(self, email: str, *, deadline: float) -> dict:
        try:
            remaining = min(4, deadline - self.api.monotonic())
            if not isinstance(email, str) or not email or remaining <= 0:
                raise ValueError()
            raw = self.api.runner([str(self.api.binary), "api", "statsquery",
                "--server=" + self.api.server, "-t=" + str(math.ceil(remaining)),
                "-pattern=user>>>" + email + ">>>traffic>>>", "-reset=false"],
                timeout=remaining, limit=MAX_OUTPUT)
            data = _json(raw)
            if (self.api.monotonic() >= deadline or set(data) != {"stat"}
                    or type(data["stat"]) is not list or len(data["stat"]) > 10000):
                raise ValueError()
            counters = {}
            prefix = "user>>>" + email + ">>>traffic>>>"
            for item in data["stat"]:
                if type(item) is not dict or not set(item) <= {"name", "value"}:
                    raise ValueError()
                name = item.get("name")
                if not isinstance(name, str) or not name.startswith(prefix):
                    raise ValueError()
                direction = name[len(prefix):]
                value = item.get("value", 0)  # protobuf omits an explicit zero
                if isinstance(value, str) and value.isascii() and value.isdigit():
                    value = int(value)
                if (direction not in ("uplink", "downlink") or direction in counters
                        or type(value) is not int or not 0 <= value <= 2**63 - 1):
                    raise ValueError()
                counters[direction] = value
            if set(counters) != {"uplink", "downlink"}:
                raise ValueError()
            return counters
        except Exception:
            raise RuntimeReadError("STATS_UNAVAILABLE") from None


class QuotaCollector:
    def __init__(self, *, store, gate, accounts: dict[str, str], node: str,
                 generation_reader: Callable[[], str], stats_reader, clock,
                 monotonic=time.monotonic):
        if (gate is None or store.gate is not gate or not accounts
                or len(set(accounts.values())) != len(accounts)
                or not isinstance(node, str) or not node):
            raise ValueError("INVALID_COLLECTOR_CONFIGURATION")
        self.store, self.gate, self.accounts, self.node = store, gate, dict(accounts), node
        self.generation, self.stats = generation_reader, stats_reader
        self.clock, self.monotonic = clock, monotonic

    def poll(self, event_id: str) -> dict:
        """Stable complete observations only advance valid_at/checkpoints.

        event_id is unique per poll. Store-level retries use the original payload;
        callers must not reuse it for a later observation with different counters.
        """
        if not isinstance(event_id, str) or not event_id:
            raise ValueError("EVENT_ID_REQUIRED")
        return {account: self.poll_account(event_id + ":" + account, account)
                for account in self.accounts}

    def poll_account(self, event_id: str, account: str) -> dict:
        """One account poll lets the scheduler service safety between RPCs."""
        if not isinstance(event_id, str) or not event_id or account not in self.accounts:
            raise ValueError("INVALID_ACCOUNT_POLL")
        with self.gate.hold():
            generation, counters, stable = "unavailable", None, False
            try:
                deadline = self.monotonic() + 4
                generation = self.generation()
                if not isinstance(generation, str) or not generation:
                    raise ValueError()
                counters = self.stats(self.accounts[account], deadline=deadline)
                stable = (self.generation() == generation and self.monotonic() < deadline)
            except Exception:
                counters, stable = None, False
                if not isinstance(generation, str) or not generation:
                    generation = "unavailable"
            return self.store.observe(event_id, account=account, node=self.node,
                generation=generation, counters=counters if stable else None,
                stable=stable, observed_ms=self.clock())
