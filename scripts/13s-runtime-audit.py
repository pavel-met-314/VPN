"""Read-only capability inventory. Never produces a runtime verification proof."""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import threading
import time
import uuid

MAX_CONFIG = 4 * 1024 * 1024
MAX_OUTPUT = 128 * 1024
COMMANDS = {("version",), ("api", "--help")}
READ_NAMES = frozenset({"stats", "statsquery", "getinbounduser", "getinboundusers",
                        "getinbounduserscount", "getoutbounduser", "getoutboundusers"})


class AuditIssue(RuntimeError):
    """Only fixed internal codes may cross the CLI boundary."""


def read_bounded(path: Path, limit: int) -> bytes:
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise AuditIssue("INPUT_TOO_LARGE")
    return data


def parse_stat(raw: str, pid: int) -> str:
    match = re.fullmatch(r"([1-9][0-9]*) \((.*)\) (.*)", raw.strip(), re.DOTALL)
    if match is None or int(match[1]) != pid:
        raise AuditIssue("PROCESS_STAT_INVALID")
    fields = match[3].split()
    # Field 22 is starttime; suffix begins at field 3 (state).
    if len(fields) < 20 or not fields[19].isascii() or not fields[19].isdigit():
        raise AuditIssue("PROCESS_STAT_INVALID")
    ticks = int(fields[19])
    if not 0 < ticks <= 2**64 - 1:
        raise AuditIssue("PROCESS_STAT_INVALID")
    return str(ticks)


class LinuxReader:
    def __init__(self, proc: Path = Path("/proc")):
        self.proc = proc

    def generation(self, pid: int, binary: Path) -> str:
        boot = read_bounded(self.proc / "sys/kernel/random/boot_id", 128).decode("ascii").strip()
        try:
            if str(uuid.UUID(boot)) != boot.lower():
                raise ValueError()
        except ValueError:
            raise AuditIssue("BOOT_ID_INVALID") from None
        ticks = parse_stat(read_bounded(self.proc / str(pid) / "stat", 8192).decode("utf-8"), pid)
        exe = (self.proc / str(pid) / "exe").stat()
        approved = binary.stat()
        if (exe.st_dev, exe.st_ino) != (approved.st_dev, approved.st_ino):
            raise AuditIssue("PROCESS_BINARY_MISMATCH")
        return f"{boot.lower()}:{pid}:{ticks}"

    def config(self, path: Path) -> bytes:
        return read_bounded(path, MAX_CONFIG)


def _bounded_process(argv: list[str], *, timeout: float = 4, limit: int = MAX_OUTPUT) -> str:
    kwargs = {"start_new_session": True} if os.name != "nt" else {"creationflags": subprocess.CREATE_NO_WINDOW}
    process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, shell=False, **kwargs)
    chunks = []
    overflow = threading.Event()
    read_error = threading.Event()

    def stop():
        try:
            if os.name == "nt":
                process.kill()
            else:
                os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def drain():
        total = 0
        try:
            while True:
                chunk = os.read(process.stdout.fileno(), 4096)
                if not chunk:
                    return
                total += len(chunk)
                if total > limit:
                    overflow.set()
                    stop()
                    return
                chunks.append(chunk)
        except OSError:
            read_error.set()

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    timed_out = False
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        stop()
        process.wait(timeout=2)
    finally:
        reader.join(timeout=1)
        if reader.is_alive():
            stop()
            reader.join(timeout=1)
        if not reader.is_alive():
            process.stdout.close()
    if timed_out:
        raise AuditIssue("COMMAND_TIMEOUT")
    if overflow.is_set():
        raise AuditIssue("COMMAND_OUTPUT_TOO_LARGE")
    if reader.is_alive() or read_error.is_set():
        raise AuditIssue("COMMAND_OUTPUT_UNAVAILABLE")
    if process.returncode != 0:
        raise AuditIssue("COMMAND_FAILED")
    return b"".join(chunks).decode("utf-8", errors="replace")


def run_read_command(binary: Path, arguments: tuple[str, ...]) -> str:
    if arguments not in COMMANDS:
        raise AuditIssue("COMMAND_NOT_ALLOWED")
    return _bounded_process([str(binary), *arguments])


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise AuditIssue("CONFIG_DUPLICATE_KEY")
        result[key] = value
    return result


def inspect_config(data: bytes) -> dict:
    if len(data) > MAX_CONFIG:
        raise AuditIssue("CONFIG_TOO_LARGE")
    try:
        config = json.loads(data, object_pairs_hook=_pairs)
    except (ValueError, UnicodeError, RecursionError):
        raise AuditIssue("CONFIG_INVALID") from None
    if not isinstance(config, dict) or not isinstance(config.get("inbounds"), list):
        raise AuditIssue("CONFIG_INVALID")
    api = config.get("api", {})
    if not isinstance(api, dict) or not isinstance(api.get("services", []), list):
        raise AuditIssue("CONFIG_INVALID")
    services = api.get("services", [])
    if any(not isinstance(service, str) for service in services):
        raise AuditIssue("CONFIG_INVALID")
    tag = api.get("tag")
    endpoints = []
    clients = 0
    identified = 0
    expiry_fields = 0
    enable_fields = 0
    for inbound in config["inbounds"]:
        if not isinstance(inbound, dict):
            raise AuditIssue("CONFIG_INVALID")
        if isinstance(tag, str) and tag and inbound.get("tag") == tag:
            endpoints.append(inbound)
        settings = inbound.get("settings", {})
        if not isinstance(settings, dict) or not isinstance(settings.get("clients", []), list):
            raise AuditIssue("CONFIG_INVALID")
        for client in settings.get("clients", []):
            if not isinstance(client, dict):
                raise AuditIssue("CONFIG_INVALID")
            clients += 1
            identified += bool(isinstance(client.get("id"), str) and client["id"])
            expiry_fields += "expiryTime" in client
            enable_fields += "enable" in client
    loopback = False
    if len(endpoints) == 1:
        try:
            endpoint = endpoints[0]
            loopback = (isinstance(endpoint.get("listen"), str)
                        and ipaddress.ip_address(endpoint["listen"]).is_loopback
                        and type(endpoint.get("port")) is int and 1 <= endpoint["port"] <= 65535)
        except ValueError:
            pass
    return dict(handler_service="HandlerService" in services, stats_service="StatsService" in services,
                api_loopback=loopback, api_inbound_count=len(endpoints),
                inbound_count=len(config["inbounds"]), client_record_count=clients,
                identified_client_count=identified, expiry_field_count=expiry_fields,
                enable_field_count=enable_fields)


def inspect_help(raw: str) -> list[str]:
    # Copy only exact known read command tokens from CLI command rows.
    found = set()
    for line in raw.splitlines():
        match = re.fullmatch(r"[ \t]+([a-z][a-z0-9]*)[ \t]+.*", line)
        if match and match[1] in READ_NAMES:
            found.add(match[1])
    return sorted(found)


def audit(*, pid: int, binary: Path, config: Path, reader=None,
          runner=run_read_command, clock=lambda: int(time.time() * 1000)) -> dict:
    report = dict(schema_version=1, verified=False, inventory_complete=False,
                  generation_stable=False, evidence_time_ms=clock(),
                  xray_version=None, panel_version=None, read_cli_commands=[],
                  active_users_rpc_support="unknown", unavailable_reasons=[])
    issues = report["unavailable_reasons"]
    if type(pid) is not int or not 0 < pid <= 2**31-1 or not binary.is_absolute() or not config.is_absolute():
        issues.append("INVALID_AUDIT_INPUT")
        return report
    reader = reader or LinuxReader()
    try:
        before = reader.generation(pid, binary)
    except (OSError, UnicodeError, AuditIssue):
        issues.append("PROCESS_UNAVAILABLE")
        return report
    unstable_seen = False
    try:
        report.update(inspect_config(reader.config(config)))
        if not report["api_loopback"]:
            issues.append("LOCAL_API_UNAVAILABLE")
    except (OSError, AuditIssue):
        issues.append("CONFIG_UNAVAILABLE")
    for arguments, field in ((("version",), "xray_version"), (("api", "--help"), "read_cli_commands")):
        try:
            # Re-check executable identity around each approved command.
            if reader.generation(pid, binary) != before:
                unstable_seen = True
                raise AuditIssue("GENERATION_CHANGED")
            raw = runner(binary, arguments)
            if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_OUTPUT:
                raise AuditIssue("COMMAND_OUTPUT_TOO_LARGE")
            if field == "xray_version":
                match = re.search(r"(?m)^Xray ([0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4})(?:[ \t]|$)", raw)
                if match is None:
                    raise AuditIssue("VERSION_UNRECOGNIZED")
                report[field] = match[1]
            else:
                report[field] = inspect_help(raw)
        except (OSError, subprocess.SubprocessError, AuditIssue):
            issues.append("VERSION_UNAVAILABLE" if field == "xray_version" else "API_HELP_UNAVAILABLE")
    try:
        report["generation_stable"] = reader.generation(pid, binary) == before and not unstable_seen
    except (OSError, UnicodeError, AuditIssue):
        pass
    if not report["generation_stable"]:
        issues.append("GENERATION_UNSTABLE")
    report["inventory_complete"] = not issues
    # Help text is an inventory of CLI syntax, not proof of active RPC support.
    issues.extend(["ACTIVE_STATE_NOT_VERIFIED", "PANEL_VERSION_NOT_AUDITED"])
    report["unavailable_reasons"] = sorted(set(issues))
    return report


class SanitizedParser(argparse.ArgumentParser):
    def error(self, message):
        raise AuditIssue("INVALID_ARGUMENTS")


def main(argv=None) -> int:
    parser = SanitizedParser(prog="runtime-audit", description="Read-only Xray capability inventory")
    parser.add_argument("--pid", type=int, required=True)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    try:
        args = parser.parse_args(argv)
        report = audit(pid=args.pid, binary=args.binary, config=args.config)
    except Exception:
        # No raw exception text, paths, command output or config in stdout/stderr.
        print(json.dumps({"schema_version": 1, "verified": False,
                          "unavailable_reasons": ["AUDIT_UNAVAILABLE"]}))
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0 if report["inventory_complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
