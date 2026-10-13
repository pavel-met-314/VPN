"""Read-only account access decisions; no runtime or session mutations."""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from typing import Protocol

from app.quota_store import STALE_MS
from app.xui_db import ClientTraffic


class SnapshotReader(Protocol):
    def snapshot(self, account: str, now_ms: int) -> dict: ...


@dataclass(frozen=True)
class QuotaView:
    period_id: str
    used_bytes: int
    limit_bytes: int
    valid_at: int
    revision: int
    quality: str
    gaps: tuple[str, ...]
    apply_pending: bool


@dataclass(frozen=True)
class AccessView:
    # Internal reasons only: this model does not change the HTTP contract.
    status: str
    reasons: tuple[str, ...]
    quota: QuotaView | None

    @property
    def allowed(self) -> bool:
        return self.status == "allowed"


def _integer(value: object) -> int:
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise ValueError("INVALID_QUOTA_NUMBER")
    return value


def _strings(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item for item in value
    ) or len(set(value)) != len(value):
        raise ValueError("INVALID_QUOTA_LIST")
    return tuple(sorted(value))


def _decode(raw: dict, account: str, now_ms: int) -> tuple[QuotaView, set[str]]:
    if raw["account"] != account or not isinstance(raw["period_id"], str) or not raw["period_id"]:
        raise ValueError("INVALID_QUOTA_IDENTITY")
    values = {key: _integer(raw[key]) for key in (
        "used_bytes", "legacy_base", "delta_bytes", "limit_bytes",
        "valid_at", "attempt_at", "revision",
    )}
    if (values["used_bytes"] != values["legacy_base"] + values["delta_bytes"]
            or values["valid_at"] > values["attempt_at"]
            or values["attempt_at"] > now_ms):
        raise ValueError("INVALID_QUOTA_COUNTERS")
    reasons = set(_strings(raw["blocked_reasons"]))
    gaps = _strings(raw["gaps"])
    if not reasons <= {"manual", "billing", "expiry", "quota", "stale"}:
        raise ValueError("INVALID_QUOTA_REASON")
    for key in ("allowed", "exhausted_latched", "apply_pending"):
        if type(raw[key]) is not bool:
            raise ValueError("INVALID_QUOTA_BOOLEAN")
    if (raw["allowed"] != (not reasons)
            or raw["exhausted_latched"] != ("quota" in reasons)
            or raw["quality"] != ("degraded" if gaps else "observed")):
        raise ValueError("INCONSISTENT_QUOTA_VIEW")
    limit = values["limit_bytes"]
    if limit and values["used_bytes"] >= limit and "quota" not in reasons:
        raise ValueError("MISSING_EXHAUSTION_LATCH")
    if limit and now_ms - values["valid_at"] > STALE_MS:
        reasons.add("stale")
    return QuotaView(
        raw["period_id"], values["used_bytes"], limit, values["valid_at"],
        values["revision"], raw["quality"], gaps, raw["apply_pending"],
    ), reasons


class QuotaService:
    """Uses an explicitly supplied reader; never creates a database."""

    def __init__(self, reader: SnapshotReader):
        self.reader = reader

    def access(self, account: str, *, traffic: ClientTraffic | None,
               requires_payment: bool, now_ms: int) -> AccessView:
        _integer(now_ms)
        if not isinstance(account, str) or not account or type(requires_payment) is not bool:
            raise ValueError("INVALID_ACCESS_INPUT")
        if traffic is None:
            return AccessView("unknown", ("account_state_unavailable",), None)
        if type(traffic.enable) is not bool or type(traffic.expiry_time) is not int:
            return AccessView("unknown", ("account_state_unavailable",), None)
        try:
            quota, reasons = _decode(self.reader.snapshot(account, now_ms), account, now_ms)
        except (sqlite3.Error, OSError, LookupError, ValueError, TypeError):
            return AccessView("unknown", ("accounting_unavailable",), None)
        # Native counters are deliberately excluded: ledger owns the common quota.
        if not traffic.enable:
            reasons.add("disabled")
        if traffic.expiry_time > 0 and traffic.expiry_time <= now_ms:
            reasons.add("expiry")
        if requires_payment and traffic.expiry_time <= 0:
            reasons.add("billing")
        if reasons:
            return AccessView("denied", tuple(sorted(reasons)), quota)
        if quota.apply_pending:
            return AccessView("unknown", ("apply_pending",), quota)
        return AccessView("allowed", (), quota)


class _BrokerAccessService:
    """Read-only composition view; fence absence never proves runtime access.

    Kept private until complete runtime access proof and caller cutover are
    accepted. Known denials survive failures of the other independent readers.
    """

    def __init__(self, reader: SnapshotReader, broker, *, monotonic=time.monotonic):
        self.reader, self.broker, self.monotonic = reader, broker, monotonic

    def access(self, account: str, *, traffic: ClientTraffic | None,
               requires_payment: bool, now_ms: int) -> AccessView:
        _integer(now_ms)
        if not isinstance(account, str) or not account or type(requires_payment) is not bool:
            raise ValueError("INVALID_ACCESS_INPUT")
        deadline = self.monotonic() + 4
        quota, reasons, unknown = None, set(), set()
        try:
            quota, ledger_reasons = _decode(self.reader.snapshot(account, now_ms), account, now_ms)
            reasons.update(ledger_reasons)
            if quota.apply_pending:
                unknown.add("apply_pending")
        except Exception:
            # Adapters may include credentials in exceptions; expose fixed codes.
            unknown.add("accounting_unavailable")
        if (traffic is None or type(traffic.enable) is not bool
                or type(traffic.expiry_time) is not int or traffic.expiry_time < 0):
            unknown.add("account_state_unavailable")
        else:
            if not traffic.enable:
                reasons.add("disabled")
            if 0 < traffic.expiry_time <= now_ms:
                reasons.add("expiry")
            if requires_payment and traffic.expiry_time == 0:
                reasons.add("billing")
        try:
            if self.monotonic() >= deadline:
                raise ValueError()
            fence = self.broker.snapshot(account, deadline=deadline)
            if (self.monotonic() >= deadline or type(fence) is not dict
                    or set(fence) != {"account", "fenced", "reason", "lease_verified"}
                    or fence["account"] != account or type(fence["fenced"]) is not bool
                    or type(fence["lease_verified"]) is not bool
                    or not isinstance(fence["reason"], str) or not fence["reason"]):
                raise ValueError()
            if fence["fenced"]:
                # Raw broker text never becomes a user-visible reason.
                reasons.add("broker_fenced")
            elif quota is not None and quota.limit_bytes > 0 and not fence["lease_verified"]:
                unknown.add("lease_unverified")
        except Exception:
            unknown.add("enforcement_unavailable")
        if reasons:
            return AccessView("denied", tuple(sorted(reasons)), quota)
        # A cleared logical fence/lease says nothing about full role membership.
        # Enable recovery and the final runtime proof are a separate stage.
        unknown.add("runtime_access_unverified")
        return AccessView("unknown", tuple(sorted(unknown)), quota)
