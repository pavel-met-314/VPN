"""Local fence diagnosis: paired clocks, observation identity and complete proof."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import inspect
import json
import os
from pathlib import Path
import runpy
import select
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]
ROLES = {"primary", "reserve"}


def hashed(value: object) -> str:
    return hashlib.sha256(str(value).encode()).hexdigest()


def identity(broker: object, account: str = "fixture") -> dict:
    lease = broker._leases.get(account)
    result = {"session_hash": hashed(broker.session), "boot_hash": hashed(broker.boot)}
    if lease:
        result.update(event_hash=hashed(lease["event_id"]), revision=lease["revision"],
                      valid_at=lease["valid_at"], period_hash=hashed(lease["period"]),
                      generation_hash=hashed(lease["generation"]))
    return result


def sample() -> dict:
    before = time.monotonic_ns()
    wall = time.time_ns() // 1_000_000
    after = time.monotonic_ns()
    return {"wall_ms": wall, "mono_before_ns": before, "mono_after_ns": after}


def ages(origin: dict, moment: dict) -> dict:
    """Bound monotonic age by both paired samples; wall age is independent."""
    return {
        "wall_age_ms": moment["wall_ms"] - origin["wall_ms"],
        "mono_age_lower_ms": (moment["mono_before_ns"] - origin["mono_after_ns"]) / 1e6,
        "mono_age_upper_ms": (moment["mono_after_ns"] - origin["mono_before_ns"]) / 1e6,
    }


def matching_proof(event: dict, expected: dict, after_ns: int, cycle_floor: int) -> bool:
    """Old cold-start markers and incomplete/failed cycles cannot satisfy a run."""
    return bool(
        event.get("kind") == "cycle_complete"
        and event.get("status") == "fenced"
        and event.get("identity") == expected
        and "event_hash" in expected
        and type(event.get("cycle")) is int and event["cycle"] > cycle_floor
        and type(event.get("mono_before_ns")) is int
        and event["mono_before_ns"] > after_ns
        and type(event.get("disable_started_ns")) is int
        and event["disable_started_ns"] > after_ns
        and event.get("full_disable_proof") is True
        and event.get("roles") == {"primary": "absent", "reserve": "absent"}
    )


def read_events(path: Path) -> list[dict]:
    if not path.exists():
        return []
    data = path.read_bytes()
    if len(data) > 2 * 1024 * 1024:
        raise RuntimeError("DIAGNOSTIC_CAP")
    # A concurrently appended partial last line is never accepted as evidence.
    return [json.loads(line) for line in data.splitlines(keepends=True)
            if line.endswith(b"\n")]


def instrument(module: dict, config: dict) -> None:
    """Wrap only the disposable imported module; production source is untouched."""
    state = Path(config["state"])
    trace_path = state / "13bd-events.jsonl"
    write_lock = threading.Lock()
    local = threading.local()
    reasons: dict[str, str] = {}
    sequence = 0
    delayed = False

    def record(kind: str, **values: object) -> dict:
        event = dict(kind=kind, **sample(), **values)
        with write_lock, trace_path.open("a", encoding="utf-8") as output:
            output.write(json.dumps(event, sort_keys=True) + "\n")
        return event

    broker_class = module["Broker"]
    original_tick = broker_class.fence_tick
    original_fence = broker_class._fence
    original_admission = broker_class._admission_deadline
    original_publish = broker_class.publish_observation
    original_reconcile = broker_class.reconcile_fence
    original_generation = broker_class.generation
    original_disable = module["XrayRuntimeAdapter"].disable_new

    def fence(self: object, account: str, reason: str, current: dict) -> None:
        original_fence(self, account, reason, current)
        reasons[account] = reason
        record("fence_reason", cycle=getattr(local, "cycle", 0), reason=reason,
               identity=identity(self, account), valid_at=current.get("valid_at"),
               revision=current.get("revision"), period_hash=hashed(current.get("period")),
               generation_hash=hashed(current.get("generation")))

    def admission(self: object, deadline: float) -> float:
        try:
            effective = original_admission(self, deadline)
        except module["Unavailable"] as exc:
            record("admission_rejected", code=exc.code, requested_deadline=deadline,
                   identity=identity(self))
            raise
        lease = self._leases.get("fixture")
        record("admission", requested_deadline=deadline, effective_deadline=effective,
               lease_expires=lease.get("expires") if lease else None,
               enforced=lease.get("enforced", False) if lease else False,
               identity=identity(self))
        return effective

    def publish(self: object, account: str, event_id: str, *, deadline: float) -> dict:
        before = identity(self, account)
        result = original_publish(self, account, event_id, deadline=deadline)
        record("publication", identity=identity(self, account), prior_identity=before,
               replayed=result["replayed"], expires=self._leases[account]["expires"])
        return result

    def reconcile(self: object, account: str, event_id: str, *, deadline: float) -> dict:
        result = original_reconcile(self, account, event_id, deadline=deadline)
        reasons[account] = "reconciled"
        record("reconciled", identity=identity(self, account))
        return result

    def generation(self: object, *, deadline: float) -> str:
        nonlocal delayed
        budget = getattr(self._budget_local, "deadline", None)
        if (config["competing"] and not delayed and (state / "compete").exists()
                and threading.current_thread().name != "quota-broker-fence"
                and budget is not None and not self._fencing.is_set()):
            delayed = True
            start = time.monotonic()
            record("contention_start", budget_seconds=budget - start,
                   admission_deadline=budget, identity=identity(self))
            time.sleep(max(0, budget - time.monotonic() - 0.12))
            value = original_generation(self, deadline=deadline)
            end = time.monotonic()
            record("contention_end", held_seconds=end - start,
                   released_before_deadline=end < budget, identity=identity(self))
            return value
        return original_generation(self, deadline=deadline)

    def disable(self: object, account: str, *, deadline: float) -> dict:
        local.disable_start = time.monotonic_ns()
        record("disable_start", cycle=getattr(local, "cycle", 0), deadline=deadline)
        result = original_disable(self, account, deadline=deadline)
        local.roles = result
        record("disable_return", cycle=getattr(local, "cycle", 0), roles=result,
               full_disable_proof=(type(result) is dict and set(result) == ROLES
                                   and all(v == "absent" for v in result.values())))
        return result

    def tick(self: object) -> dict:
        nonlocal sequence
        sequence += 1
        local.cycle, local.roles, local.disable_start = sequence, None, None
        lease = self._leases.get("fixture")
        record("cycle_start", cycle=sequence, identity=identity(self),
               broker_wall_ms=self.clock(), broker_mono=self.monotonic(),
               guard_start=self._guard_start(lease) if lease else None,
               expires=lease.get("expires") if lease else None,
               last_wall=self._last_wall, last_mono=self._last_mono)
        result = original_tick(self)
        record("cycle_complete", cycle=sequence, status=result.get("fixture"),
               identity=identity(self), reason=reasons.get("fixture"),
               roles=local.roles, disable_started_ns=local.disable_start,
               full_disable_proof=(type(local.roles) is dict and set(local.roles) == ROLES
                                   and all(v == "absent" for v in local.roles.values())))
        return result

    broker_class._fence = fence
    broker_class._admission_deadline = admission
    broker_class.publish_observation = publish
    broker_class.reconcile_fence = reconcile
    broker_class.generation = generation
    broker_class.fence_tick = tick
    module["XrayRuntimeAdapter"].disable_new = disable

    broker_file = original_tick.__code__.co_filename

    def trace(frame: object, event: str, arg: object) -> object:
        if frame.f_code.co_filename != broker_file:
            return None
        if event == "exception" and isinstance(arg[1], module["Unavailable"]):
            record("unavailable", function=frame.f_code.co_name, code=arg[1].code,
                   cycle=getattr(local, "cycle", 0))
        elif event == "return" and frame.f_code.co_name == "snapshot" and type(arg) is dict:
            record("snapshot", cycle=getattr(local, "cycle", 0), fenced=arg["fenced"],
                   reason=arg["reason"], lease_verified=arg["lease_verified"])
        elif event == "return" and frame.f_code.co_name == "current" and type(arg) is dict:
            record("ledger_read", cycle=getattr(local, "cycle", 0), revision=arg["revision"],
                   valid_at=arg["valid_at"], attempt_at=arg["attempt_at"],
                   period_hash=hashed(arg["period"]), generation_hash=hashed(arg["generation"]),
                   finite=arg["limit_bytes"] > 0, pending=arg["pending"], reason_count=len(arg["reasons"]))
        frame.f_trace_lines = False
        return trace

    sys.settrace(trace)
    threading.settrace(trace)


def worker(path: Path) -> int:
    base = runpy.run_path(str(ROOT / "scripts/13au-worker-broker-xray-lab.py"))

    def observation_clock() -> int:
        origin = sample()
        destination = Path(json.loads(path.read_text())["ledger"]).parent / "13bd-origin.json"
        destination.write_text(json.dumps(origin), encoding="utf-8")
        return origin["wall_ms"]

    source = inspect.getsource(base["worker"])
    needle = "now = lambda: time.time_ns() // 1000000"
    if source.count(needle) != 1:
        raise RuntimeError("COLLECTOR_INSTRUMENTATION_MISMATCH")
    namespace = dict(base["worker"].__globals__, observation_clock=observation_clock)
    exec(source.replace(needle, "now = observation_clock"), namespace)
    return namespace["worker"](path)


def probe(path: Path) -> int:
    config = json.loads(path.read_text())
    base = runpy.run_path(str(Path(config["repo"]) / "scripts/13au-worker-broker-xray-lab.py"))
    source = inspect.getsource(base["probe"])
    needle = "config = module['secure_root_json'](path)"
    if source.count(needle) != 1:
        raise RuntimeError("BROKER_INSTRUMENTATION_MISMATCH")
    namespace = dict(base["probe"].__globals__, instrument=instrument)
    exec(source.replace(needle, needle + "\n    instrument(module, config)"), namespace)
    return namespace["probe"](path)


def prepare(config: dict, module: dict, writer: object, native_dir: Path) -> None:
    config.update(repo=str(ROOT), competing=COMPETING)
    base = runpy.run_path(str(ROOT / "scripts/13au-worker-broker-xray-lab.py"))
    base["prepare"](config, module, writer, native_dir)


def exercise(**context: object) -> dict:
    config, state, checks = (context[key] for key in ("config", "state", "checks"))
    collector_path = Path(config["ledger"]).parent / "13bd-collector.json"
    collector_path.write_text(json.dumps(config))
    os.chown(collector_path, 1000, 1000)
    collector_path.chmod(0o600)
    collector = subprocess.Popen(
        [sys.executable, "-I", "-B", str(ROOT / "scripts/13bd-early-fence-diagnosis-lab.py"),
         "--worker", str(collector_path)], user=1000, group=1000, extra_groups=[65534],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    competitor = None
    events_path = state / "13bd-events.jsonl"

    def read() -> str:
        if not select.select([collector.stdout], [], [], 8)[0]:
            raise RuntimeError("COLLECTOR_TIMEOUT")
        return collector.stdout.readline().strip()

    def valid_at() -> int:
        with closing(sqlite3.connect(Path(config["ledger"]).as_uri() + "?mode=ro", uri=True)) as conn:
            return conn.execute("SELECT valid_at FROM accounts WHERE account='fixture'").fetchone()[0]

    try:
        checks["actual_nonroot_collector_ready"] = read() == "READY"
        collector.stdin.write("poll\n")
        collector.stdin.flush()
        checks["real_observation_published_and_reconciled"] = json.loads(read()) == dict(
            complete=True, published=True, reconciled=True, fresh_lease_unfenced=True)
        origin = json.loads((collector_path.parent / "13bd-origin.json").read_text())
        observed = valid_at()
        checks["collector_clock_sample_matches_durable_valid_at"] = origin["wall_ms"] == observed
        events = read_events(events_path)
        published = [e for e in events if e["kind"] == "publication"]
        expected = published[-1]["identity"]
        checks["lease_identity_matches_valid_at"] = expected["valid_at"] == observed
        old_proofs = [e for e in events if e["kind"] == "cycle_complete" and e["status"] == "fenced"]
        cycle_floor = max(e["cycle"] for e in events if e["kind"] == "cycle_start")

        add = collector_path.parent / "13bd-add-users.json"
        add.write_text(json.dumps(dict(inbounds=[dict(
            tag=tag, listen="127.0.0.1", port=port, protocol="vless", settings=dict(
                clients=[dict(id=context["seed"]["uuid"], email=context["seed"]["email"])],
                decryption="none")) for tag, port in zip(("one", "two"), context["ports"])])))
        added = subprocess.run([config["binary"], "api", "adu", "--server=" + config["api"], str(add)],
                               capture_output=True, timeout=3)
        checks["fixture_api_add_succeeded"] = (added.returncode == 0
                                               and b"Added 2 user(s) in total." in added.stdout)
        checks["both_memberships_present_before_guard"] = all(
            len(context["api"].users(tag, deadline=time.monotonic() + 1)) == 1 for tag in ("one", "two"))
        for port in context["ports"]:
            context["lab"]["stream"](port, context["echo_port"], context["seed"]["uuid"]).close()
        checks["both_new_connections_work_before_loss"] = True
        present = sample()
        checks["old_cold_start_proof_rejected"] = bool(old_proofs) and all(
            not matching_proof(e, expected, present["mono_after_ns"], cycle_floor) for e in old_proofs)
        collector.kill()
        collector.wait(timeout=3)
        loss = sample()
        checks["collector_sigkill_reaped"] = collector.returncode == -signal.SIGKILL

        if config["competing"]:
            while (time.monotonic_ns() - origin["mono_after_ns"]) / 1e6 < 5500:
                time.sleep(0.025)
            (state / "compete").touch()
            # Existing immutable publication; lab-only retry never generates a new event.
            code = """import json,sys,time
from pathlib import Path
c=json.loads(Path(sys.argv[1]).read_text());sys.path.insert(0,c['portal_path'])
from app.quota_broker_client import BrokerClient
b=BrokerClient(accounts=frozenset({'fixture'}),path=Path(c['socket']))
result={'completed':False}
for attempt in range(10):
 try:
  value=b.publish_observation('fixture','actual-worker:0',deadline=time.monotonic()+4)
  result={'completed':True,'replayed':value.get('replayed') is True};break
 except Exception:
  time.sleep(.025)
print(json.dumps(result))
"""
            competitor = subprocess.Popen([sys.executable, "-I", "-B", "-c", code, str(collector_path)],
                user=1000, group=1000, extra_groups=[65534], stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True)

        proof = removal = None
        cutoff = origin["mono_before_ns"] / 1e9 + 16
        while time.monotonic() < cutoff:
            absent = all(not context["api"].users(tag, deadline=time.monotonic() + 1)
                         for tag in ("one", "two"))
            if absent and removal is None:
                removal = sample()
            candidates = [e for e in read_events(events_path)
                          if matching_proof(e, expected, present["mono_after_ns"], cycle_floor)]
            if absent and candidates:
                proof = candidates[0]
                break
            time.sleep(0.025)
        denied = all(context["lab"]["denied"](port, context["echo_port"], context["seed"]["uuid"])
                     for port in context["ports"])
        denial = sample()
        checks["matching_complete_runtime_proof"] = proof is not None
        removal_ages = ages(origin, removal) if removal else None
        proof_ages = ages(origin, proof) if proof else None
        denial_ages = ages(origin, denial)
        checks["ordinary_removal_9000_to_15000_ms"] = bool(removal_ages and
            9000 <= removal_ages["wall_age_ms"] < 15000 and
            9000 <= removal_ages["mono_age_lower_ms"] and removal_ages["mono_age_upper_ms"] < 15000)
        checks["full_proof_before_strict_15_seconds"] = bool(proof_ages and
            9000 <= proof_ages["wall_age_ms"] < 15000 and
            9000 <= proof_ages["mono_age_lower_ms"] and proof_ages["mono_age_upper_ms"] < 15000)
        checks["both_new_connections_denied_before_strict_15_seconds"] = bool(denied and
            denial_ages["wall_age_ms"] < 15000 and denial_ages["mono_age_upper_ms"] < 15000)
        checks["lost_collector_valid_at_unchanged"] = valid_at() == observed
        checks["ordinary_proof_reason_lease_expiring"] = bool(proof and proof["reason"] == "lease_expiring")
        if competitor:
            output, _ = competitor.communicate(timeout=5)
            checks["competing_publication_replays_same_event"] = (competitor.returncode == 0
                and json.loads(output) == dict(completed=True, replayed=True))
        time.sleep(0.6)
        events = read_events(events_path)
        failures = [e for e in events if e["kind"] == "cycle_complete" and e["status"] == "unavailable"
                    or e.get("code") in {"SUPERVISOR_UNAVAILABLE", "FENCE_ENFORCEMENT_UNAVAILABLE"}]
        checks["no_enforcement_or_supervisor_failure_before_stop"] = not failures
        if config["competing"]:
            starts = [e for e in events if e["kind"] == "contention_start"]
            ends = [e for e in events if e["kind"] == "contention_end"]
            checks["real_runtime_lock_contention_observed"] = bool(starts and ends and ends[0]["held_seconds"] > 2)
            checks["competition_respects_guard_admission_deadline"] = bool(starts and ends and
                starts[0]["budget_seconds"] < 4 and ends[0]["released_before_deadline"])
            expiries = [e["expires"] for e in events if e["kind"] == "publication"]
            checks["replay_preserves_original_lease_expiry"] = len(set(expiries)) == 1
        return dict(origin=origin, identity=expected, competing=config["competing"],
                    collector_loss_ages=ages(origin, loss), removal_ages=removal_ages,
                    proof_ages=proof_ages, denial_ages=denial_ages, matched_proof=proof,
                    diagnostics_before_stop=events, runtime_enable_implemented=False,
                    existing_sessions_terminated=False, historical_early_fence_cause_proven=False)
    finally:
        for child in (collector, competitor):
            if child is not None:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=3)
                for pipe in (child.stdin, child.stdout, child.stderr):
                    if pipe:
                        pipe.close()


def controlled_scenarios() -> list[dict]:
    """Actual Broker decision code with synthetic source/runtime and injected clocks."""
    module = runpy.run_path(str(ROOT / "scripts/family-quota-broker"))
    results = []
    scenarios = (
        ("before_guard", 8999, 8.999, None, "fresh", "reconciled"),
        ("at_guard", 9000, 9.0, None, "fenced", "lease_expiring"),
        ("after_guard", 9001, 9.001, None, "fenced", "lease_expiring"),
        ("wall_forward_at_mono_5536", 9000, 5.536, None, "fenced", "lease_expiring"),
        ("wall_backward", -1, 5.536, None, "fenced", "clock_rollback"),
        ("wall_backward_720ms_between_cycles", 1609, 2.428, "prior_cycle",
         "fenced", "clock_rollback"),
        ("mono_rollback", 5536, -0.001, None, "fenced", "clock_rollback"),
        ("missing_lease", 5536, 5.536, "missing", "fenced", "observation_unverified"),
        ("generation_change", 5536, 5.536, "generation", "fenced", "generation_or_period_changed"),
        ("period_change", 5536, 5.536, "period", "fenced", "generation_or_period_changed"),
        ("wall_backward_after_guard", 0, 9.0, None, "fenced", "lease_expiring"),
        ("monotonic_expired_wall_young", 5536, 15.001, None, "fenced", "stale"),
        ("unlimited_wall_backward", -1, 5.536, "unlimited", "unlimited", "unlimited"),
    )
    for name, elapsed_wall, mono, mutation, expected_status, expected_reason in scenarios:
        with tempfile.TemporaryDirectory(prefix="family-quota-13bd-controlled-") as directory:
            clocks = {"wall": 100000, "mono": 0.0}
            current = dict(account="fixture", period="p", generation="g", revision=1,
                           valid_at=100000, attempt_at=100000, limit_bytes=100,
                           reasons=[], pending=False)
            present = {"value": True}
            observation = dict(current, event_id="synthetic:0")
            source = SimpleNamespace(current=lambda account: dict(current),
                                     observation=lambda account, event: dict(observation))
            def disable(account: str, *, deadline: float) -> dict:
                present["value"] = False
                return {"primary": "absent", "reserve": "absent"}
            runtime = SimpleNamespace(
                generation=lambda *, deadline: current["generation"],
                policy=lambda account, *, deadline: {"enable": False},
                memberships=lambda account, *, deadline: {
                    role: "present" if present["value"] else "absent" for role in ROLES},
                disable_new=disable)
            broker = module["Broker"](journal_path=Path(directory) / "broker.db",
                source=source, runtime=runtime, accounts={"fixture": ("primary", "reserve")},
                clock=lambda: clocks["wall"], monotonic=lambda: clocks["mono"], boot_id="synthetic-boot")
            broker.fence_tick()
            broker.publish_observation("fixture", "synthetic:0", deadline=4)
            broker.reconcile_fence("fixture", "synthetic:0", deadline=4)
            before_expiry = broker._leases["fixture"]["expires"]
            present["value"] = True
            if mutation == "prior_cycle":
                # Replay the new evidence: fresh cycle, then a small wall rollback.
                clocks.update(wall=102329, mono=2.328)
                if broker.fence_tick()["fixture"] != "fresh":
                    raise RuntimeError("CONTROL_PRIOR_CYCLE_NOT_FRESH")
            clocks.update(wall=100000 + elapsed_wall, mono=mono)
            if mutation == "missing":
                broker._leases.clear()
            elif mutation == "generation":
                current["generation"] = "other-generation"
            elif mutation == "period":
                current["period"] = "other-period"
            elif mutation == "unlimited":
                current["limit_bytes"] = 0
            guard = broker._guard_start(broker._leases["fixture"]) if broker._leases else None
            try:
                admission = broker._admission_deadline(mono + 4)
                admission_code = None
            except module["Unavailable"] as exc:
                admission, admission_code = None, exc.code
            status = broker.fence_tick()["fixture"]
            reason = broker.snapshot("fixture")["reason"]
            expires = broker._leases.get("fixture", {}).get("expires")
            results.append(dict(name=name, wall_age_ms=elapsed_wall, mono_age_ms=mono * 1000,
                guard_start=guard, admission_deadline=admission, admission_code=admission_code,
                status=status, reason=reason, original_expiry=before_expiry, expiry=expires,
                checks=dict(expected_status=status == expected_status, expected_reason=reason == expected_reason,
                    no_lease_extension=expires is None or expires <= before_expiry,
                    expected_membership=present["value"] == (expected_status != "fenced")),
                synthetic_runtime=True, runtime_accepted=False))
    return results


def source_hashes() -> dict:
    paths = ("scripts/13bd-early-fence-diagnosis-lab.py", "scripts/13au-worker-broker-xray-lab.py",
             "scripts/13ag-broker-xray-sandbox-lab.py", "scripts/family-quota-broker",
             "scripts/tests/test_13bd_early_fence_diagnosis.py", "portal/app/quota_collector.py",
             "portal/app/quota_store.py", "portal/app/quota_broker_client.py",
             "portal/app/quota_runtime_adapters.py", "portal/app/quota_gate.py")
    return {path: hashlib.sha256((ROOT / path).read_bytes()).hexdigest() for path in paths}


def main() -> int:
    parser = argparse.ArgumentParser()
    for option in ("probe", "worker", "archive", "report"):
        parser.add_argument("--" + option, type=Path)
    parser.add_argument("--competing", action="store_true")
    parser.add_argument("--controlled", action="store_true")
    args = parser.parse_args()
    if args.probe:
        return probe(args.probe)
    if args.worker:
        return worker(args.worker)
    if args.report is None:
        parser.error("--report is required")
    if args.report.exists():
        raise SystemExit("NEW_REPORT_PATH_REQUIRED")
    if args.controlled:
        results = controlled_scenarios()
        passed = all(all(item["checks"].values()) for item in results)
        report = dict(schema_version=1, scope="controlled_clocks_synthetic_runtime",
                      status="controlled_checks_passed" if passed else "failed", scenarios=results,
                      runtime_accepted=False, source_sha256=source_hashes())
        with args.report.open("x", encoding="utf-8") as output:
            json.dump(report, output, indent=2, sort_keys=True)
            output.write("\n")
        print(json.dumps(dict(status=report["status"], scenarios=len(results))))
        return 0 if passed else 1
    if args.archive is None:
        parser.error("--archive is required for real Xray labs")
    global COMPETING
    COMPETING = args.competing
    host = runpy.run_path(str(ROOT / "scripts/13ag-broker-xray-sandbox-lab.py"))
    base = runpy.run_path(str(ROOT / "scripts/13au-worker-broker-xray-lab.py"))
    # Capture the host result before exclusive write, without editing its source file.
    source = inspect.getsource(host["run"])
    needle = "if scenario is not None:\n        result['scope']"
    if source.count(needle) != 1:
        raise RuntimeError("HOST_INSTRUMENTATION_MISMATCH")
    namespace = dict(host["run"].__globals__, source_hashes=source_hashes)
    exec(source.replace(needle, "result['source_sha256'].update(source_hashes())\n    " + needle), namespace)
    return namespace["run"](args.archive, args.report, scenario=dict(
        path=Path(__file__).resolve(), writer_transform=lambda code: code,
        prepare=prepare, exercise=exercise, xray_transform=base["xray_transform"],
        socket_group=65534, scope="paired_clocks_observation_bound_real_membership_diagnosis"))


if __name__ == "__main__":
    raise SystemExit(main())
