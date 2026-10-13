"""Local cooperative executor. Runtime and policy adapters must be supplied."""
from __future__ import annotations

import copy
import sqlite3
from typing import Callable

from app.quota_service import _decode
from app.quota_store import _number
from app.xui_admin import XuiNativeDepleted, XuiTargetDrift


class QuotaExecutor:
    def __init__(self, commands, store, xui, *, gate, runtime_verifier,
                 policy_finalizer, clock: Callable[[], int], expected_roles: tuple[str, ...],
                 runtime_applier=None):
        if (not expected_roles or len(set(expected_roles)) != len(expected_roles)
                or any(not isinstance(r, str) or not r for r in expected_roles)):
            raise ValueError("EXPECTED_ROLES_REQUIRED")
        self.expected_roles = expected_roles
        if gate is None or commands.gate is not gate or store.gate is not gate:
            raise ValueError("SHARED_WORKER_GATE_REQUIRED")
        if commands.path.resolve() != store.path.resolve():
            raise ValueError("SHARED_LEDGER_REQUIRED")
        self.commands, self.store, self.xui = commands, store, xui
        self.gate, self.runtime, self.policy = gate, runtime_verifier, policy_finalizer
        self.clock = clock
        self.runtime_applier = runtime_applier

    def _blocked(self, command_id, state, execution, reason):
        execution = dict(execution or {}, issue=reason)
        self.commands.transition(command_id, state, "blocked", execution)
        return self.commands.get(command_id)

    def _snapshot(self, account, now, command_id):
        raw = self.store.snapshot(account, now)
        # Only the command being reconciled is exempt from its own pending marker.
        raw["apply_pending"] = raw["intent_pending"] or any(
            identifier != command_id for identifier in raw["pending_commands"])
        return _decode(raw, account, now)

    def _runtime_matches(self, proof, execution):
        applied = execution["applied"]
        now = self.clock()
        return (isinstance(proof, dict) and proof.get("verified") is True
                and type(proof.get("schema_version")) is int and proof["schema_version"] == 2
                and proof.get("new_connections_state_verified") is True
                and proof.get("existing_sessions_terminated") is False
                and type(proof.get("checked_at")) is int
                and 0 <= now - proof["checked_at"] <= 5000
                and isinstance(proof.get("roles_checked"), dict)
                and set(proof["roles_checked"]) == set(self.expected_roles)
                and all(value in ("present", "absent", "inactive")
                        for value in proof["roles_checked"].values())
                and (applied["enable"] or all(value != "present"
                     for value in proof["roles_checked"].values()))
                and isinstance(proof.get("policy"), dict)
                and type(proof["policy"].get("enable")) is bool
                and type(proof["policy"].get("expiry")) is int
                and isinstance(proof.get("generation"), str) and bool(proof["generation"])
                and all(proof["policy"].get(key) == applied[key]
                        for key in ("fingerprint", "expiry", "enable")))

    def step(self, command_id: str, *, inbound_remark: str, fault=None) -> dict:
        """One journal stage; release the gate before the caller schedules more work."""
        return self.run(command_id, inbound_remark=inbound_remark, fault=fault,
                        max_steps=1)

    def run(self, command_id: str, *, inbound_remark: str, fault=None,
            max_steps: int = 6) -> dict:
        if type(max_steps) is not int or not 1 <= max_steps <= 6:
            raise ValueError("INVALID_STAGE_BUDGET")
        with self.gate.hold():
            for _ in range(max_steps):
                record = self.commands.get(command_id)
                prepared, state = record["prepared"], record["state"]
                execution = record["execution"]
                if state in ("confirmed", "blocked"):
                    return record
                try:
                    now = _number(self.clock())
                    quota, reasons = self._snapshot(prepared["account"], now, command_id)
                    if quota.period_id != prepared["period_id"]:
                        return self._blocked(command_id, state, execution, "PERIOD_CHANGED")
                    native = self.xui.capture_target_state(
                        inbound_remark=inbound_remark, client_email=prepared["email"])
                except (LookupError, ValueError, TypeError, OSError, sqlite3.Error, XuiTargetDrift):
                    return self._blocked(command_id, state, execution, "STATE_UNAVAILABLE_OR_DRIFT")
                if execution is None:
                    source = prepared["source"]
                    if not source.get("fingerprint"):
                        return self._blocked(command_id, state, None, "SOURCE_FINGERPRINT_REQUIRED")
                    if native["fingerprint"] != source["fingerprint"]:
                        return self._blocked(command_id, state, None, "SOURCE_DRIFT")
                    if any(native[k] != source[k] for k in ("expiry", "enable")):
                        return self._blocked(command_id, state, None, "SOURCE_DRIFT")
                    execution = dict(source=native, target=copy.deepcopy(prepared["target"]),
                                     accepted=[{k: native[k] for k in ("expiry", "enable")}])
                if (native["fingerprint"] != execution["source"]["fingerprint"]
                        or {k: native[k] for k in ("expiry", "enable")} not in execution["accepted"]):
                    return self._blocked(command_id, state, execution, "SOURCE_DRIFT")
                safe = (not reasons and not quota.apply_pending and not native["native_depleted"]
                        and (not prepared["target"]["paid"] or execution["target"]["expiry"] > now)
                        and (execution["target"]["expiry"] == 0 or execution["target"]["expiry"] > now))
                downgrade = execution["target"]["enable"] and not safe
                execution["checked_revision"] = quota.revision
                if downgrade:
                    execution["target"]["enable"] = False
                if state == "prepared" or downgrade:
                    self.commands.transition(command_id, state, "applying", execution)
                    state = "applying"
                    if fault:
                        fault("applying")
                if state == "applying":
                    # Persist the possible committed state before touching another DB.
                    pair = {k: execution["target"][k] for k in ("expiry", "enable")}
                    if pair not in execution["accepted"]:
                        execution["accepted"].append(pair)
                    self.commands.transition(command_id, state, state, execution)
                    try:
                        applied = self.xui.apply_absolute_target(
                            inbound_remark=inbound_remark, client_email=prepared["email"],
                            expected=native, target=execution["target"])
                    except XuiNativeDepleted:
                        execution["target"]["enable"] = False
                        self.commands.transition(command_id, state, state, execution)
                        continue
                    except XuiTargetDrift:
                        return self._blocked(command_id, state, execution, "SOURCE_DRIFT")
                    if fault:
                        fault("xui_committed")
                    execution["applied"] = applied
                    self.commands.transition(command_id, state, "awaiting_runtime", execution)
                    if fault:
                        fault("awaiting_runtime")
                    continue
                proof = self.runtime(copy.deepcopy(prepared), copy.deepcopy(execution))
                if (state == "awaiting_runtime" and self.runtime_applier is not None
                        and isinstance(proof, dict)
                        and proof.get("reason") == "RUNTIME_STATE_NOT_APPLIED"):
                    self.runtime_applier(copy.deepcopy(prepared), copy.deepcopy(execution), proof)
                    proof = self.runtime(copy.deepcopy(prepared), copy.deepcopy(execution))
                if not self._runtime_matches(proof, execution):
                    return record
                execution["runtime_proof"] = proof
                if state == "awaiting_runtime":
                    self.commands.transition(command_id, state, "awaiting_policy", execution)
                    if fault:
                        fault("awaiting_policy")
                    continue
                policy = self.policy(copy.deepcopy(prepared), copy.deepcopy(execution))
                if (not isinstance(policy, dict) or policy.get("verified") is not True
                        or type(policy.get("paid")) is not bool
                        or policy["paid"] != execution["target"]["paid"]
                        or policy.get("command_id") != command_id
                        or policy.get("payment_request_id") != prepared["payment_request_id"]):
                    return record
                if fault:
                    fault("policy_applied")
                # Re-read clock/ledger after potentially slow external verification.
                final_now = _number(self.clock())
                latest, latest_reasons = self._snapshot(prepared["account"], final_now, command_id)
                if latest.period_id != prepared["period_id"]:
                    return self._blocked(command_id, state, execution, "PERIOD_CHANGED")
                if execution["target"]["enable"] and (latest_reasons or latest.apply_pending
                        or 0 < execution["target"]["expiry"] <= final_now):
                    execution["target"]["enable"] = False
                    self.commands.transition(command_id, state, "applying", execution)
                    continue
                # A concrete fresh generation proof is required again after policy.
                final_proof = self.runtime(copy.deepcopy(prepared), copy.deepcopy(execution))
                if not self._runtime_matches(final_proof, execution) or final_proof["generation"] != proof["generation"]:
                    return self.commands.get(command_id)
                current = self.xui.capture_target_state(
                    inbound_remark=inbound_remark, client_email=prepared["email"])
                if any(current[k] != execution["applied"][k] for k in ("fingerprint", "expiry", "enable")):
                    return self._blocked(command_id, state, execution, "SOURCE_DRIFT")
                checked_now = _number(self.clock())
                checked, checked_reasons = self._snapshot(prepared["account"], checked_now, command_id)
                if checked.period_id != prepared["period_id"]:
                    return self._blocked(command_id, state, execution, "PERIOD_CHANGED")
                if execution["target"]["enable"] and (checked_reasons or checked.apply_pending
                        or current["native_depleted"] or 0 < execution["target"]["expiry"] <= checked_now):
                    execution["target"]["enable"] = False
                    self.commands.transition(command_id, state, "applying", execution)
                    continue
                if not self._runtime_matches(final_proof, execution):
                    return self.commands.get(command_id)
                execution["policy_proof"] = policy
                execution["runtime_proof"] = final_proof
                self.commands.transition(command_id, state, "confirmed", execution)
                if fault:
                    fault("confirmed")
                return self.commands.get(command_id)
            return self.commands.get(command_id)
