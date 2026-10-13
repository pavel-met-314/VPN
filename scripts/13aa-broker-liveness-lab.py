"""Measure fence head-of-line delay with real bounded Linux child processes."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import threading
import time


def run(report: Path, *, expect_fixed: bool = False) -> int:
    if sys.platform != "linux" or os.geteuid() == 0:
        raise SystemExit("UNPRIVILEGED_LINUX_REQUIRED")
    broker_path = Path(__file__).with_name("family-quota-broker")
    broker_sha = hashlib.sha256(broker_path.read_bytes()).hexdigest()
    module = runpy.run_path(str(broker_path))
    accounts = {f"fixture-{index}": ("primary", "reserve") for index in range(10)}
    delayed = set(list(accounts)[:2])
    attempts = {account: [] for account in accounts}
    disabled = set()
    started = None

    class Source:
        def current(self, account):
            return dict(account=account, period="fixture", generation="fixture-generation",
                        revision=1, valid_at=0, attempt_at=0, limit_bytes=100,
                        reasons=[], pending=False)

        def observation(self, account, event_id):
            return dict(account=account, period="fixture", generation="fixture-generation",
                        revision=1, valid_at=time.time_ns() // 1_000_000)

    class Runtime:
        def generation(self, *, deadline):
            if time.monotonic() >= deadline:
                raise module["Unavailable"]("DEADLINE")
            return "fixture-generation"

        def disable_new(self, account, *, deadline):
            attempts[account].append(round(time.monotonic() - started, 3))
            if account in delayed:
                # No network/systemctl. The production bounded runner must kill/reap
                # this owned sleeper at the deadline supplied by fence_tick.
                module["bounded_command"](
                    [sys.executable, "-I", "-c", "import time; time.sleep(30)"],
                    deadline=deadline)
                raise AssertionError("TIMEOUT_NOT_ENFORCED")
            disabled.add(account)

        def memberships(self, account, *, deadline):
            state = "absent" if account in disabled else "present"
            return dict(primary=state, reserve=state)

    with tempfile.TemporaryDirectory(prefix="familyvpn-liveness-") as directory:
        broker = module["Broker"](journal_path=Path(directory) / "journal.db",
            source=Source(), runtime=Runtime(), accounts=accounts,
            clock=lambda: time.time_ns() // 1_000_000)
        started = time.monotonic()
        statuses = broker.fence_tick()
        duration = time.monotonic() - started
        first_healthy = list(accounts)[2]
        delay = attempts[first_healthy][0]
        persisted = all(broker.snapshot(account)["fenced"] for account in accounts)
        held, release = threading.Event(), threading.Event()

        def hold_runtime_lock():
            with broker._runtime_lock:
                held.set()
                release.wait(2)

        holder = threading.Thread(target=hold_runtime_lock)
        holder.start()
        lock_error = None
        try:
            if not held.wait(1):
                raise AssertionError("LOCK_FIXTURE_FAILED")
            requested_budget = 0.1
            lock_started = time.monotonic()
            try:
                broker.publish_observation(first_healthy, "fixture-observation",
                    deadline=lock_started + requested_budget)
            except module["Unavailable"] as exc:
                lock_error = str(exc)
            lock_wait = time.monotonic() - lock_started
        finally:
            release.set()
            holder.join(timeout=3)
    result = dict(schema_version=1, scope="isolated_local_unprivileged_fault_injection",
        broker_source_sha256=broker_sha,
        runtime_accepted=False, status="acceptance_blocked", account_count=10,
        slow_account_count=2, tick_seconds=round(duration, 3),
        first_healthy_disable_delay_seconds=delay, first_healthy_within_15_seconds=delay <= 15,
        checks=dict(slow_accounts_unavailable=all(statuses[a] == "unavailable" for a in delayed),
                    healthy_accounts_fenced=all(statuses[a] == "fenced" for a in disabled),
                    healthy_accounts_disabled=len(disabled) == 8,
                    all_logical_fences_persisted=persisted,
                    slow_account_attempts_expected=all(
                        len(attempts[a]) == (1 if expect_fixed else 2) for a in delayed)),
        attempts_per_slow_account=[len(attempts[a]) for a in sorted(delayed)],
        lock_requested_budget_seconds=requested_budget,
        lock_response_seconds=round(lock_wait, 3), lock_error=lock_error,
        timing_tolerance_seconds=0.05,
        lock_budget_met=lock_wait <= requested_budget + 0.05,
        limitation="Injected runtime/source; no Xray API, root service or VPS acceptance")
    if expect_fixed:
        passed = (all(result["checks"].values()) and delay < 5.5
                  and result["lock_budget_met"] and lock_error == "DEADLINE")
        result["status"] = "local_fault_checks_passed" if passed else "acceptance_blocked"
    with report.open("x", encoding="utf-8") as handle:
        json.dump(result, handle, indent=2, sort_keys=True)
        handle.write("\n")
    print(json.dumps(result, sort_keys=True))
    # Exit 2 distinguishes a reproduced acceptance gap from a passing acceptance.
    if expect_fixed:
        return 0 if passed else 1
    return 2 if (all(result["checks"].values()) and delay > 15
                 and lock_wait > requested_budget and lock_error == "DEADLINE") else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--expect-fixed", action="store_true")
    args = parser.parse_args()
    if args.report.exists():
        raise SystemExit("NEW_REPORT_PATH_REQUIRED")
    raise SystemExit(run(args.report, expect_fixed=args.expect_fixed))
