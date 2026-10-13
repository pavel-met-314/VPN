"""Real lease expiry/supervisor scenario, called only from the disposable Xray lab."""
from contextlib import closing
import json
import os
import socket
import sqlite3
import stat
import threading
import time
from unittest.mock import patch


def exercise(*, module, root, runtime, api, fixtures, ports, echo_port,
             connect, denied, echo_exact):
    accounts = list(fixtures)
    if len(accounts) != 10:
        raise ValueError("TEN_FIXTURES_REQUIRED")
    finite, unlimited = accounts[:-1], accounts[-1]
    generation = runtime.generation(deadline=time.monotonic() + 4)
    ledger = root / "lease-ledger.db"
    with closing(sqlite3.connect(ledger)) as conn:
        conn.executescript("""
            CREATE TABLE accounts(account TEXT PRIMARY KEY, period TEXT, generation TEXT,
                revision INTEGER, valid_at INTEGER, attempt_at INTEGER);
            CREATE TABLE periods(account TEXT, period TEXT, legacy INTEGER, delta INTEGER,
                limit_bytes INTEGER);
            CREATE TABLE blocks(account TEXT, reason TEXT);
            CREATE TABLE intents(account TEXT, state TEXT);
            CREATE TABLE checkpoints(account TEXT, generation TEXT, uplink INTEGER,
                downlink INTEGER);
            CREATE TABLE events(id TEXT PRIMARY KEY, payload TEXT, result TEXT);
        """)
        now = time.time_ns() // 1_000_000
        for account in accounts:
            conn.execute("INSERT INTO accounts VALUES(?, 'p', ?, 0, ?, ?)",
                         (account, generation, now, now))
            conn.execute("INSERT INTO periods VALUES(?, 'p', 0, 0, ?)",
                         (account, 100 if account in finite else 0))
            conn.execute("INSERT INTO checkpoints VALUES(?, ?, 0, 0)", (account, generation))
        conn.commit()

    def observe(revision):
        timestamp = time.time_ns() // 1_000_000
        with closing(sqlite3.connect(ledger)) as conn:
            for index, account in enumerate(accounts):
                payload = dict(operation="observe", account=account, generation=generation,
                    stable=True, observed_ms=timestamp, counters=dict(uplink=0, downlink=0))
                result = dict(account=account, period_id="p", revision=revision,
                              observation_issue=None, valid_at=timestamp)
                conn.execute("UPDATE accounts SET revision=?,valid_at=?,attempt_at=? "
                             "WHERE account=?", (revision, timestamp, timestamp, account))
                conn.execute("INSERT INTO events VALUES(?,?,?)", (f"obs:{revision}:{index}",
                             json.dumps(payload), json.dumps(result)))
            conn.commit()
        return timestamp

    source = module["LedgerSource"](ledger, set(accounts))
    broker = module["Broker"](journal_path=root / "lease-journal.db", source=source,
        runtime=runtime, accounts={a: ("primary", "reserve") for a in accounts},
        clock=lambda: time.time_ns() // 1_000_000)
    observe(1)
    # Real absent membership + disabled native fixture proof clears cold logical fences.
    for index, account in enumerate(finite):
        broker.reconcile_fence(account, f"obs:1:{index}", deadline=time.monotonic() + 4)

    # Only the owned disposable Xray. This is lab setup, not production recovery.
    module["bounded_command"]([str(api.binary), "api", "adu", f"--server={api.server}",
        "-t=4", str(root / "config.json")], deadline=time.monotonic() + 5, limit=32768)
    if any(len(api.users(tag, deadline=time.monotonic() + 4)) != 10 for tag in ("one", "two")):
        raise ValueError("LAB_ADD_NOT_VERIFIED")
    live = []
    stop, client_stop = threading.Event(), threading.Event()
    threads = []
    listener = None
    counters = dict(ok=0, replayed=0, unavailable=0, transport_errors=0, slow_frames=0)
    service_errors = []
    released = threading.Event()
    detections, last_success = {}, {}
    try:
        for account in accounts:
            for role, port in ports.items():
                live.append(connect(port, echo_port, fixtures[account][0]))
        last_valid_at = observe(2)
        for index, account in enumerate(finite):
            broker.publish_observation(account, f"obs:2:{index}", deadline=time.monotonic() + 4)
        expires = {a: broker._leases[a]["expires"] for a in finite}
        path = root / "lease.sock"
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(path))
        path.chmod(0o660)
        listener.listen(32)
        endpoint = module["Endpoint"](broker, worker_uid=os.getuid(), portal_uid=os.getuid() + 1)
        service = module["BrokerSupervisor"](broker=broker, endpoint=endpoint,
            socket_path=path, group_id=os.getgid(), release=released.set)

        def validate_lab_listener(value, *, path, group_id):
            # Root ACL acceptance is explicitly excluded. Local UID/socket facts are real.
            info = path.lstat()
            if (value.getsockname() != str(path) or not stat.S_ISSOCK(info.st_mode)
                    or info.st_uid != os.getuid() or info.st_gid != group_id
                    or stat.S_IMODE(info.st_mode) != 0o660):
                raise ValueError("LAB_SOCKET_INVALID")

        def run_service():
            try:
                service.run(listener, stop)
            except Exception as exc:
                service_errors.append(type(exc).__name__)

        def age():
            return (time.time_ns() // 1_000_000 - last_valid_at) / 1000

        def traffic():
            index = 0
            while not client_stop.is_set():
                try:
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                        client.settimeout(3)
                        client.connect(str(path))
                        if index % 2:
                            slot = (index // 2) % len(finite)
                            request = dict(schema_version=1, operation="publish_observation",
                                           account=finite[slot], event_id=f"obs:2:{slot}")
                        else:
                            request = dict(schema_version=1, operation="generation")
                        module["write_frame"](client, request, deadline=time.monotonic() + 3)
                        response = module["read_frame"](client, deadline=time.monotonic() + 3)
                        if response.get("status") == "ok":
                            counters["ok"] += 1
                            if response.get("result", {}).get("replayed") is True:
                                counters["replayed"] += 1
                        else:
                            counters["unavailable"] += 1
                except (OSError, module["Unavailable"]):
                    counters["transport_errors"] += 1
                index += 1
                client_stop.wait(0.02)

        def slow_frame():
            slow_age = 15 - module.get("FENCE_GUARD_SECONDS", 0) - 1.5
            while age() < slow_age and not client_stop.wait(0.05):
                pass
            if client_stop.is_set():
                return
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.settimeout(3)
                    client.connect(str(path))
                    client.sendall(b"\x00")  # Incomplete header across guard; no callback.
                    response = module["read_frame"](client, deadline=time.monotonic() + 3)
                    if response.get("error", {}).get("code") == "FRAME_TIMEOUT":
                        counters["slow_frames"] += 1
            except (OSError, module["Unavailable"]):
                counters["transport_errors"] += 1

        globals_dict = module["BrokerSupervisor"].run.__globals__
        with patch.dict(globals_dict, validate_listener=validate_lab_listener):
            threads = [threading.Thread(target=run_service, daemon=True),
                       threading.Thread(target=traffic, daemon=True),
                       threading.Thread(target=slow_frame, daemon=True)]
            for thread in threads:
                thread.start()
            timeout = time.monotonic() + 24
            while time.monotonic() < timeout and len(detections) < len(finite) * 2:
                if stop.is_set():
                    break
                for account in finite:
                    for role, port in ports.items():
                        key = (account, role)
                        if key in detections:
                            continue
                        if denied(port, echo_port, fixtures[account][0]):
                            detections[key] = age()
                        else:
                            last_success[key] = age()
                client_stop.wait(0.05)
            # Keep replay/peer traffic and the supervisor alive beyond the hard
            # deadline, even when early enforcement has already completed.
            while age() < 15.2 and not stop.wait(0.05):
                pass
            denied_after_threshold = age() >= 15 and all(
                denied(port, echo_port, fixtures[account][0])
                for account in finite for port in ports.values())
            alive_at_denial = threads[0].is_alive() and not stop.is_set()
            survives = True
            for connection in live:
                connection.sendall(b"live")
                survives = survives and echo_exact(connection, 4) == b"live"
            unlimited_works = all(not denied(port, echo_port, fixtures[unlimited][0])
                                  for port in ports.values())
            states = {a: broker.snapshot(a) for a in finite}
            membership = {a: runtime.memberships(a, deadline=time.monotonic() + 4)
                          for a in finite}
            same_generation = runtime.generation(deadline=time.monotonic() + 4) == generation
            client_stop.set()
            stop.set()
            for thread in threads:
                thread.join(timeout=6)
    finally:
        client_stop.set()
        stop.set()
        for thread in threads:
            thread.join(timeout=6)
        if listener is not None:
            listener.close()
        for connection in live:
            connection.close()
    checks = dict(all_finite_roles_denied=len(detections) == 18,
        finite_remains_denied_after_15_seconds=denied_after_threshold,
        finite_was_allowed_before_expiry=len(last_success) == 18,
        all_logical_fences_active=all(v["fenced"] for v in states.values()),
        all_runtime_memberships_absent=all(set(v.values()) == {"absent"}
                                           for v in membership.values()),
        replay_did_not_extend_leases=all(
            broker._leases[a]["expires"] == expires[a] for a in finite),
        real_peer_requests_completed=counters["ok"] > 0 and counters["replayed"] > 0,
        incomplete_frame_timed_out=counters["slow_frames"] == 1,
        existing_streams_survive_stale=survives, unlimited_stays_allowed=unlimited_works,
        no_restart=same_generation, supervisor_alive_at_denial=alive_at_denial,
        clean_shutdown=not service_errors and released.is_set()
                       and all(not t.is_alive() for t in threads))
    maximum = max(detections.values(), default=None)
    return dict(scope="unprivileged_real_xray_supervisor_synthetic_ledger_native",
        finite_accounts=9, unlimited_accounts=1, stale_threshold_seconds=15,
        guard_seconds=module.get("FENCE_GUARD_SECONDS", 0),
        checks=checks, client_counters=counters,
        supervisor_errors=service_errors,
        final_tick_status_counts={status: list((service.last_fence or {}).values()).count(status)
                                  for status in ("fresh", "fenced", "unlimited", "unavailable")},
        first_denial_age_seconds=round(min(detections.values()), 3) if detections else None,
        last_denial_age_seconds=round(maximum, 3) if maximum is not None else None,
        last_denial_after_threshold_seconds=round(maximum - 15, 3)
            if maximum is not None else None,
        denial_intervals=[dict(fixture_index=accounts.index(a), role=role,
            last_success_age_seconds=round(last_success.get((a, role), 0), 3),
            first_denial_age_seconds=round(value, 3))
            for (a, role), value in sorted(detections.items())],
        all_denied_by_15_seconds=len(detections) == 18 and maximum is not None and maximum <= 15,
        functional_checks_passed=all(checks.values()))
