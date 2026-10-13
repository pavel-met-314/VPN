"""Unprivileged localhost-only Xray lab. Never writes production acceptance files."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile

ARCHIVE_SHA = "136e822e99e616692550723e8b607cd8858c62a390aea5704938bc27930904ba"
XRAY_PARENT = """
import signal, subprocess, sys
child = subprocess.Popen(sys.argv[1:])
def stop(signum, frame):
    child.terminate()
    try:
        child.wait(timeout=1)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait(timeout=1)
    raise SystemExit(0)
signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)
raise SystemExit(child.wait())
"""


def port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def exact(connection: socket.socket, count: int) -> bytes:
    result = bytearray()
    while len(result) < count:
        chunk = connection.recv(count - len(result))
        if not chunk:
            raise ValueError("STREAM_CLOSED")
        result.extend(chunk)
    return bytes(result)


def stream(inbound: int, echo: int, identity: str) -> socket.socket:
    connection = socket.create_connection(("127.0.0.1", inbound), timeout=2)
    try:
        connection.sendall(b'\x00' + uuid.UUID(identity).bytes + b'\x00\x01'
                           + struct.pack("!H", echo) + b'\x01\x7f\x00\x00\x01' + b"ping")
        header = exact(connection, 2)
        if header[0] != 0:
            raise ValueError("HEADER_INVALID")
        exact(connection, header[1])
        if exact(connection, 4) != b"ping":
            raise ValueError("ECHO_INVALID")
        return connection
    except Exception:
        connection.close()
        raise


def denied(inbound: int, echo: int, identity: str) -> bool:
    try:
        connection = stream(inbound, echo, identity)
    except (ConnectionResetError, BrokenPipeError):
        return True
    except ValueError as exc:
        if str(exc) == "STREAM_CLOSED":
            return True
        raise
    connection.close()
    return False


class Echo(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(30)
        try:
            while data := self.request.recv(1024):
                self.request.sendall(data)
        except OSError:
            pass


class EchoServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __enter__(self):
        self.thread = threading.Thread(target=self.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.shutdown()
        self.thread.join(timeout=2)
        self.server_close()


def run(archive: Path, report: Path, *, account_count: int = 1,
        lease_supervisor: bool = False) -> int:
    result = dict(schema_version=1, scope="isolated_local_unprivileged",
                  runtime_accepted=False, release="26.6.1", archive_sha256=ARCHIVE_SHA,
                  checks={}, status="failed")
    result["lab_source_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    stage = "archive"
    process = None
    connections = []
    try:
        if sys.platform != "linux" or os.geteuid() == 0:
            raise ValueError("UNPRIVILEGED_LINUX_REQUIRED")
        with archive.open("rb") as handle:
            if hashlib.file_digest(handle, "sha256").hexdigest() != ARCHIVE_SHA:
                raise ValueError("ARCHIVE_HASH_MISMATCH")
        broker_path = Path(__file__).with_name("family-quota-broker")
        result["broker_source_sha256"] = hashlib.sha256(broker_path.read_bytes()).hexdigest()
        module = runpy.run_path(str(broker_path))
        with tempfile.TemporaryDirectory(prefix="familyvpn-broker-lab-") as directory:
            root = Path(directory)
            binary = root / "xray"
            with zipfile.ZipFile(archive) as package:
                item = package.getinfo("xray")
                if item.file_size > 128 * 1024 * 1024:
                    raise ValueError("BINARY_TOO_LARGE")
                binary.write_bytes(package.read(item))
            binary.chmod(0o700)
            sha = hashlib.sha256(binary.read_bytes()).hexdigest()
            result["binary_sha256"] = sha
            stage = "version"
            version = module["bounded_command"]([str(binary), "version"],
                                                deadline=time.monotonic() + 4).decode()
            if "Xray 26.6.1 " not in version:
                raise ValueError("VERSION_MISMATCH")
            api_port, primary, reserve = port(), port(), port()
            if len({api_port, primary, reserve}) != 3:
                raise ValueError("PORT_COLLISION")
            fixtures = {("fixture" if index == 0 else f"fixture-{index}"):
                        (str(uuid.uuid4()), f"fixture-{index}@example.invalid")
                        for index in range(account_count)}
            identity, email = fixtures["fixture"]  # Synthetic, never output.
            with EchoServer(("127.0.0.1", 0), Echo) as echo:
                echo_port = echo.server_address[1]
                capability = dict(binary_sha256=sha, rmu_confirmed=True, empty_users="explicit")
                api = module["XrayApi"](binary=binary, server=f"127.0.0.1:{api_port}",
                                        capability=capability)
                reader = module["LinuxProcessIdentity"](binary=binary)

                def start(enabled):
                    nonlocal process
                    clients = [{"id": item[0], "email": item[1]}
                               for item in fixtures.values()] if enabled else []
                    config = {
                        "log": {"loglevel": "none"},
                        "api": {"tag": "api", "services": ["HandlerService"]},
                        "inbounds": [{"tag": "api-in", "listen": "127.0.0.1",
                                      "port": api_port, "protocol": "dokodemo-door",
                                      "settings": {"address": "127.0.0.1"}}] + [
                            {"tag": tag, "listen": "127.0.0.1", "port": number,
                             "protocol": "vless", "settings": {"clients": clients,
                                 "decryption": "none"},
                             "streamSettings": {"network": "tcp", "security": "none"}}
                            for tag, number in (("one", primary), ("two", reserve))],
                        "outbounds": [{"tag": "blocked", "protocol": "blackhole"},
                                      {"tag": "echo", "protocol": "freedom", "settings": {
                                          "finalRules": [{"action": "allow", "network": "tcp",
                                              "ip": ["127.0.0.1/32"], "port": str(echo_port)},
                                              {"action": "block", "blockDelay": "0"}]}}],
                        "routing": {"rules": [
                            {"type": "field", "inboundTag": ["api-in"], "outboundTag": "api"},
                            {"type": "field", "inboundTag": ["one", "two"],
                             "ip": ["127.0.0.1"], "port": str(echo_port),
                             "outboundTag": "echo"}]}}
                    path = root / "config.json"
                    path.write_text(json.dumps(config))
                    # Xray's parent is separate from the broker/CLI parent, as with 3X-UI.
                    process = subprocess.Popen([sys.executable, "-I", "-c", XRAY_PARENT,
                        str(binary), "run", "-config", str(path)],
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL, start_new_session=True)
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline:
                        if process.poll() is not None:
                            raise ValueError("XRAY_EXITED")
                        try:
                            api.tags(deadline=min(deadline, time.monotonic() + 1))
                            return
                        except Exception:
                            time.sleep(0.05)
                    raise ValueError("XRAY_NOT_READY")

                def stop():
                    nonlocal process
                    if process is not None and process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            os.killpg(process.pid, signal.SIGKILL)
                            process.wait(timeout=2)

                class Process:
                    def generation(self, *, deadline):
                        return reader.discover(process.pid)

                    def old_gone(self, old, *, deadline):
                        return reader.old_gone(old)

                    def restart(self, *, deadline):
                        stop()
                        start(False)  # Only this disposable process; never systemctl.

                stage = "startup"
                start(True)
                stage = "session"
                connections.append(stream(primary, echo_port, identity))
                connections.append(stream(reserve, echo_port, identity))
                stage = "remove"
                api.remove("one", email, deadline=time.monotonic() + 4)
                raw = api._call("inbounduser", tag="one", deadline=time.monotonic() + 4)
                if raw == {}:
                    api.capability["empty_users"] = "omitted"
                elif raw != {"users": []} and account_count == 1:
                    raise ValueError("EMPTY_SCHEMA_UNKNOWN")
                if account_count > 1:
                    # Other fixture users remain; probe omitted empty form separately
                    # only after the restart has removed all fixture clients.
                    api.capability["empty_users"] = "omitted"
                result["empty_users_form"] = api.capability["empty_users"]
                result["checks"]["primary_new_connection_denied"] = denied(
                    primary, echo_port, identity)
                connections[0].sendall(b"live")
                result["checks"]["session_survives_membership_removal"] = (
                    exact(connections[0], 4) == b"live")
                policy = dict(fingerprint="a" * 64, expiry=2000, enable=False)
                bindings = {account: {name: dict(tag=tag, email=item[1], uuid=item[0])
                    for name, tag in (("primary", "one"), ("reserve", "two"))}
                    for account, item in fixtures.items()}

                def snapshot(account, deadline):
                    return dict(policy=policy, roles={name: dict(value, inbound_enabled=True)
                                for name, value in bindings[account].items()})

                runtime = module["XrayRuntimeAdapter"](process=Process(), api=api,
                    snapshot_reader=snapshot, bindings=bindings)
                old = runtime.generation(deadline=time.monotonic() + 4)

                class Source:
                    def current(self, account):
                        return dict(account=account, period="p", generation=old, revision=1,
                                    valid_at=1000, attempt_at=1000, limit_bytes=100,
                                    reasons=["manual"], pending=True)

                    def target(self, request):
                        return policy

                broker = module["Broker"](journal_path=root / "broker.db", source=Source(),
                    runtime=runtime, accounts={a: ("primary", "reserve") for a in fixtures},
                    clock=lambda: time.time_ns() // 1_000_000)
                request = dict(action_id="lab:1", account="fixture", period="p", intent_ids=[1],
                               operation="disable_and_terminate",
                               target_hash=module["digest"](policy),
                               old_generation=old)
                stage = "broker_termination"
                broker.reserve(request, deadline=time.monotonic() + 10)
                proof = broker.get("lab:1", deadline=time.monotonic() + 4)
                if api._call("inbounduser", tag="one", deadline=time.monotonic() + 4) != {}:
                    raise ValueError("EMPTY_SCHEMA_UNKNOWN")
                result["checks"]["broker_termination_proof"] = (
                    proof.get("termination", {}).get("existing_sessions_terminated") is True)
                result["checks"]["old_identity_gone"] = reader.old_gone(old)
                result["checks"]["generation_changed"] = (
                    proof["new_connections"]["generation"] != old)
                closed = []
                for connection in connections:
                    try:
                        connection.sendall(b"gone")
                        closed.append(connection.recv(4) == b"")
                    except (ConnectionResetError, BrokenPipeError):
                        closed.append(True)
                result["checks"]["both_old_streams_closed"] = all(closed)
                result["checks"]["both_new_connections_denied"] = all(
                    denied(value, echo_port, identity) for value in (primary, reserve))
                stage = "cold_fence_generation_drift"
                stop()
                start(True)  # Simulated external reload; same disposable config/process.
                if runtime.memberships("fixture", deadline=time.monotonic() + 4) != {
                        "primary": "present", "reserve": "present"}:
                    raise ValueError("RELOAD_NOT_PRESENT")
                fence_started = time.monotonic()
                fenced = broker.fence_tick()
                result["account_count"] = account_count
                result["cold_fence_seconds"] = round(time.monotonic() - fence_started, 3)
                result["checks"]["cold_fence_reapplied_after_reload"] = (
                    fenced == {a: "fenced" for a in fixtures})
                result["checks"]["cold_fence_all_users_absent"] = all(
                    not api.users(tag, deadline=time.monotonic() + 4) for tag in ("one", "two"))
                result["checks"]["fence_denies_both_new_connections"] = all(
                    denied(value, echo_port, identity) for value in (primary, reserve))
                if lease_supervisor:
                    stage = "lease_supervisor"
                    helper_path = Path(__file__).with_name("13ac-broker-lease-lab.py")
                    result["lease_helper_sha256"] = hashlib.sha256(
                        helper_path.read_bytes()).hexdigest()
                    helper = runpy.run_path(str(helper_path))
                    result["lease_supervisor"] = helper["exercise"](module=module, root=root,
                        runtime=runtime, api=api, fixtures=fixtures,
                        ports=dict(primary=primary, reserve=reserve), echo_port=echo_port,
                        connect=stream, denied=denied, echo_exact=exact)
                    result["checks"]["lease_supervisor_functional"] = (
                        result["lease_supervisor"]["functional_checks_passed"])
                stop()
            result["status"] = "passed" if all(result["checks"].values()) else "failed"
            if (lease_supervisor and result["status"] == "passed"
                    and not result["lease_supervisor"]["all_denied_by_15_seconds"]):
                result["status"] = "functional_passed_timing_unaccepted"
    except Exception as exc:
        result["issue"] = "LAB_" + stage.upper() + "_FAILED"
        result["issue_type"] = type(exc).__name__
        if isinstance(exc, ValueError) and str(exc) in {
                "STREAM_CLOSED", "HEADER_INVALID", "ECHO_INVALID", "XRAY_EXITED",
                "XRAY_NOT_READY", "EMPTY_SCHEMA_UNKNOWN", "RELOAD_NOT_PRESENT",
                "LAB_ADD_NOT_VERIFIED", "LAB_SUPERVISOR_STOPPED", "TEN_FIXTURES_REQUIRED",
                "LAB_SOCKET_INVALID"}:
            result["issue_detail"] = str(exc)
    finally:
        for connection in connections:
            connection.close()
        if process is not None and process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=2)
        with report.open("x", encoding="utf-8") as stream_report:
            json.dump(result, stream_report, indent=2, sort_keys=True)
            stream_report.write("\n")
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--accounts", type=int, choices=range(1, 11), default=1)
    parser.add_argument("--lease-supervisor", action="store_true")
    args = parser.parse_args()
    if args.report.exists():
        raise SystemExit("NEW_REPORT_PATH_REQUIRED")
    raise SystemExit(run(args.archive, args.report, account_count=args.accounts,
                        lease_supervisor=args.lease_supervisor))
