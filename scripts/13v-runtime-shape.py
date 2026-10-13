"""Read-only response shape probe. Never prints response values or proves runtime."""
from __future__ import annotations

import argparse
import ipaddress
import json
import math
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


KNOWN_KEYS = frozenset({"tags", "tag", "inbounds", "inbound", "users", "user",
                        "email", "account", "id", "level", "flow", "@type", "type"})
VLESS_TYPE = "type.googleapis.com/xray.proxy.vless.Account"


def pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise AuditIssue("DUPLICATE_JSON_KEY")
        result[key] = value
    return result


def decode(raw):
    return json.loads(raw, object_pairs_hook=pairs,
                      parse_constant=lambda value: (_ for _ in ()).throw(AuditIssue("INVALID_JSON")))


def shape(value, depth=0):
    if depth > 8:
        raise AuditIssue("SCHEMA_TOO_DEEP")
    if type(value) is dict:
        return dict(kind="object", fields={key: shape(item, depth + 1)
                    for key, item in value.items() if key in KNOWN_KEYS},
                    unknown_fields=any(key not in KNOWN_KEYS for key in value))
    if type(value) is list:
        # Count and distinct shapes only. No values or arbitrary field names.
        variants = {json.dumps(shape(item, depth + 1), sort_keys=True)
                    for item in value}
        return dict(kind="array", count=len(value),
                    variants=[json.loads(item) for item in sorted(variants)])
    return dict(kind={str: "string", int: "integer", float: "number",
                      bool: "boolean", type(None): "null"}.get(type(value), "unknown"))


def run_read(binary, command, *, server, tag=None, timeout=4):
    if command not in ("lsi", "inbounduser") or not 0 < timeout <= 4:
        raise AuditIssue("COMMAND_NOT_ALLOWED")
    host, port = server.rsplit(":", 1)
    host = host.strip("[]")
    if not ipaddress.ip_address(host).is_loopback or not 1 <= int(port) <= 65535:
        raise AuditIssue("API_NOT_LOOPBACK")
    arguments = [str(binary), "api", command, "--server=" + server,
                 "-t=" + str(math.ceil(timeout))]
    if command == "lsi":
        if tag is not None:
            raise AuditIssue("COMMAND_NOT_ALLOWED")
        arguments.append("--isOnlyTags=true")
    else:
        if not isinstance(tag, str) or not tag or len(tag) > 256:
            raise AuditIssue("INVALID_TAG")
        arguments.append("-tag=" + tag)
    return _bounded_process(arguments, timeout=timeout)


def probe(*, pid, binary, config, reader=None, runner=run_read,
          monotonic=time.monotonic):
    reader = reader or LinuxReader()
    deadline = monotonic() + 12
    generation = reader.generation(pid, binary)
    data = decode(reader.config(config))
    api_tag = data["api"]["tag"]
    inbounds = data["inbounds"]
    endpoints = [item for item in inbounds if item.get("tag") == api_tag]
    if len(endpoints) != 1:
        raise AuditIssue("AMBIGUOUS_API")
    endpoint = endpoints[0]
    address = ipaddress.ip_address(endpoint["listen"])
    port = endpoint["port"]
    if not address.is_loopback or type(port) is not int or not 1 <= port <= 65535:
        raise AuditIssue("API_NOT_LOOPBACK")
    server = (f"[{address}]" if address.version == 6 else str(address)) + f":{port}"
    targets = [item for item in inbounds if item.get("protocol") == "vless"
               and item.get("settings", {}).get("clients")]
    if len(targets) != 1:
        raise AuditIssue("SINGLE_ACTIVE_VLESS_REQUIRED")
    target = targets[0]

    def call(command, tag=None):
        if reader.generation(pid, binary) != generation:
            raise AuditIssue("GENERATION_CHANGED")
        timeout = min(4, deadline - monotonic())
        if timeout <= 0:
            raise AuditIssue("DEADLINE")
        value = decode(runner(binary, command, server=server, tag=tag, timeout=timeout))
        if monotonic() >= deadline or reader.generation(pid, binary) != generation:
            raise AuditIssue("GENERATION_CHANGED_OR_DEADLINE")
        return value

    tags = call("lsi")
    users = call("inbounduser", target["tag"])
    # Detect only the known candidate containers; never silently choose ambiguous ones.
    candidates = ([users] if type(users) is list else
                  [users[key] for key in ("users", "user") if type(users) is dict and key in users])
    records = candidates[0] if len(candidates) == 1 and type(candidates[0]) is list else None
    expected = {item["email"]: item["id"] for item in target["settings"]["clients"]}
    if len(expected) != len(target["settings"]["clients"]):
        raise AuditIssue("DUPLICATE_CONFIG_CLIENT")
    matched = (records is not None and len(records) == len(expected)
               and all(type(item) is dict and item.get("email") in expected
                       and type(item.get("account")) is dict
                       and item["account"].get("id") == expected[item["email"]] for item in records)
               and len({item["email"] for item in records}) == len(records))
    types = [item.get("account", {}).get("@type") for item in records
             if type(item) is dict and type(item.get("account")) is dict] if records is not None else []
    # Only fixed candidate labels/booleans cross the boundary. Unknown type
    # values are never echoed, even if they happen to contain credentials.
    type_candidates = {}
    accounts = [item["account"] for item in records
                if type(item) is dict and type(item.get("account")) is dict] if records is not None else []
    for field in ("@type", "type"):
        for label, value in (("protobuf_url", VLESS_TYPE),
                             ("protobuf_name", "xray.proxy.vless.Account"),
                             ("short_name", "vless")):
            type_candidates[field + ":" + label] = bool(accounts) and all(
                account.get(field) == value for account in accounts)
    return dict(schema_version=1, verified=False, generation_stable=True,
                lsi_shape=shape(tags), users_shape=shape(users),
                candidate_users_list=records is not None,
                all_config_clients_match=matched,
                recognized_vless_account_type=bool(types) and all(t == VLESS_TYPE for t in types),
                account_type_candidates=type_candidates,
                empty_response_observed=records == [],
                limitations=["EMPTY_LIST_SCHEMA_NOT_PROVEN", "MAPPING_NOT_PROVEN",
                             "EXISTING_SESSIONS_NOT_CHECKED"])


class SafeParser(argparse.ArgumentParser):
    def error(self, message):
        raise AuditIssue("INVALID_ARGUMENTS")


def main(argv=None):
    try:
        parser = SafeParser()
        parser.add_argument("--pid", required=True, type=int)
        parser.add_argument("--binary", required=True, type=Path)
        parser.add_argument("--config", required=True, type=Path)
        args = parser.parse_args(argv)
        if args.pid <= 0 or not args.binary.is_absolute() or not args.config.is_absolute():
            raise AuditIssue("INVALID_ARGUMENTS")
        result = probe(pid=args.pid, binary=args.binary, config=args.config)
    except Exception:
        print(json.dumps(dict(schema_version=1, verified=False, reason="PROBE_UNAVAILABLE")))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


