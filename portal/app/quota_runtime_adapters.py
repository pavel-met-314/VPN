"""Explicit read-only Xray adapters. Not wired to production callers."""
from __future__ import annotations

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

from app.quota_runtime import Role

MAX_CONFIG = 4 * 1024 * 1024
MAX_OUTPUT = 128 * 1024


class RuntimeReadError(RuntimeError):
    """Fixed safe error codes only; raw CLI output must never escape."""


def read_bounded(path: Path, limit: int) -> bytes:
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise RuntimeReadError("INPUT_TOO_LARGE")
    return data


def parse_stat(raw: str, pid: int) -> str:
    match = re.fullmatch(r"([1-9][0-9]*) \((.*)\) (.*)", raw.strip(), re.DOTALL)
    if match is None or int(match[1]) != pid:
        raise RuntimeReadError("PROCESS_STAT_INVALID")
    fields = match[3].split()
    # Field 22 is starttime; suffix begins at field 3 (state).
    if len(fields) < 20 or not fields[19].isascii() or not fields[19].isdigit():
        raise RuntimeReadError("PROCESS_STAT_INVALID")
    ticks = int(fields[19])
    if not 0 < ticks <= 2**64 - 1:
        raise RuntimeReadError("PROCESS_STAT_INVALID")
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
            raise RuntimeReadError("BOOT_ID_INVALID") from None
        ticks = parse_stat(read_bounded(self.proc / str(pid) / "stat", 8192).decode("utf-8"), pid)
        exe = (self.proc / str(pid) / "exe").stat()
        approved = binary.stat()
        if (exe.st_dev, exe.st_ino) != (approved.st_dev, approved.st_ino):
            raise RuntimeReadError("PROCESS_BINARY_MISMATCH")
        return f"{boot.lower()}:{pid}:{ticks}:{exe.st_dev}:{exe.st_ino}"

    def config(self, path: Path) -> bytes:
        return read_bounded(path, MAX_CONFIG)


class PrivilegedGenerationReader:
    """Calls a root-owned read-only helper, with no paths or arguments supplied."""

    def __call__(self) -> str:
        raw = _bounded_process(
            ['/usr/bin/sudo', '-n', '--', '/usr/local/sbin/family-quota-generation'],
            timeout=4, limit=4096,
        )
        try:
            value = _json(raw)
            if (set(value) != {'schema_version', 'generation'}
                    or type(value['schema_version']) is not int or value['schema_version'] != 1):
                raise ValueError()
            generation = value['generation']
            if not isinstance(generation, str):
                raise ValueError()
            boot, *numbers = generation.split(':')
            if str(uuid.UUID(boot)) != boot or len(numbers) != 4:
                raise ValueError()
            if any(not item.isascii() or not item.isdigit() for item in numbers):
                raise ValueError()
            if any(not 0 <= int(item) <= 2**64 - 1 for item in numbers):
                raise ValueError()
            if int(numbers[0]) <= 0 or int(numbers[1]) <= 0:
                raise ValueError()
        except (ValueError, TypeError, KeyError):
            raise RuntimeReadError('CORE_GENERATION_UNAVAILABLE') from None
        return generation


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
        raise RuntimeReadError("COMMAND_TIMEOUT")
    if overflow.is_set():
        raise RuntimeReadError("COMMAND_OUTPUT_TOO_LARGE")
    if reader.is_alive() or read_error.is_set():
        raise RuntimeReadError("COMMAND_OUTPUT_UNAVAILABLE")
    if process.returncode != 0:
        raise RuntimeReadError("COMMAND_FAILED")
    return b"".join(chunks).decode("utf-8", errors="replace")


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise RuntimeReadError("DUPLICATE_JSON_KEY")
        result[key] = value
    return result


def _json(raw: str) -> dict:
    try:
        if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_OUTPUT:
            raise ValueError()
        value = json.loads(raw, object_pairs_hook=_pairs,
                           parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        if type(value) is not dict:
            raise ValueError()
        return value
    except Exception:
        raise RuntimeReadError("INVALID_RPC_JSON") from None


class XrayReadApi:
    """CLI allowlist. Account type normalization requires observed evidence."""
    def __init__(self, *, binary: Path, server: str, runner=_bounded_process,
                 monotonic=time.monotonic):
        try:
            host, port = server.rsplit(":", 1)
            address = ipaddress.ip_address(host.strip("[]"))
            if (not address.is_loopback or not port.isascii() or not port.isdigit()
                    or not 1 <= int(port) <= 65535 or not binary.is_absolute()):
                raise ValueError()
        except Exception:
            raise RuntimeReadError("INVALID_READ_API_CONFIGURATION") from None
        self.binary, self.server = binary, server
        self.field, self.value = "_TypedMessage_", "xray.proxy.vless.Account"
        self.runner, self.monotonic = runner, monotonic

    def _read(self, command: str, deadline: float, tag=None) -> dict:
        try:
            remaining = min(4, deadline - self.monotonic())
            if remaining <= 0 or command not in ("lsi", "inbounduser"):
                raise ValueError()
            argv = [str(self.binary), "api", command, "--server=" + self.server,
                    "-t=" + str(math.ceil(remaining))]
            if command == "lsi":
                if tag is not None:
                    raise ValueError()
                argv.append("--isOnlyTags=true")
            else:
                if not isinstance(tag, str) or not tag or len(tag) > 256:
                    raise ValueError()
                argv.append("-tag=" + tag)
            data = _json(self.runner(argv, timeout=remaining, limit=MAX_OUTPUT))
            if self.monotonic() >= deadline:
                raise ValueError()
            return data
        except Exception:
            raise RuntimeReadError("READ_RPC_UNAVAILABLE") from None

    def tags(self, *, deadline: float) -> list[str]:
        data = self._read("lsi", deadline)
        if set(data) != {"inbounds"} or type(data["inbounds"]) is not list:
            raise RuntimeReadError("UNKNOWN_TAGS_SCHEMA")
        values = data["inbounds"]
        if (len(values) > 1024 or any(type(item) is not dict or set(item) != {"tag"}
                or not isinstance(item["tag"], str) or not item["tag"] for item in values)):
            raise RuntimeReadError("UNKNOWN_TAGS_SCHEMA")
        tags = [item["tag"] for item in values]
        if len(set(tags)) != len(tags):
            raise RuntimeReadError("DUPLICATE_TAGS")
        return tags

    def users(self, tag: str, *, deadline: float) -> list[dict]:
        data = self._read("inbounduser", deadline, tag)
        # No defaulting {} or null to []: empty RPC representation is not yet
        # observed. Explicit users:[] is accepted only as this defined schema.
        if set(data) != {"users"} or type(data["users"]) is not list:
            raise RuntimeReadError("UNKNOWN_USERS_SCHEMA")
        users = data["users"]
        if len(users) > 10000:
            raise RuntimeReadError("USERS_TOO_LARGE")
        normalized = []
        for user in users:
            if (type(user) is not dict or set(user) != {"email", "account"}
                    or not isinstance(user["email"], str) or not user["email"]
                    or type(user["account"]) is not dict):
                raise RuntimeReadError("UNKNOWN_USERS_SCHEMA")
            account = user["account"]
            if (not {self.field, "id"} <= set(account)
                    or not set(account) <= {self.field, "id", "flow"}
                    or account[self.field] != self.value
                    or ("flow" in account and not isinstance(account["flow"], str))
                    or not isinstance(account["id"], str) or not account["id"]):
                raise RuntimeReadError("UNSUPPORTED_ACCOUNT_SCHEMA")
            normalized.append(dict(email=user["email"], account=dict(id=account["id"], type="vless")))
        if len({u["email"] for u in normalized}) != len(normalized):
            raise RuntimeReadError("DUPLICATE_USERS")
        return normalized


class RuntimePolicyReader:
    """Explicit trusted local account/role mapping, never tag inference."""
    def __init__(self, *, xui, accounts: dict[str, str],
                 roles: dict[str, tuple[int, str, str]]):
        # Each descriptor is inbound_id, remark, exact runtime tag.
        if (not roles or any(not isinstance(k, str) or not k
                or not isinstance(v, tuple) or len(v) != 3
                or type(v[0]) is not int or v[0] <= 0
                or any(not isinstance(s, str) or not s for s in v[1:])
                for k, v in roles.items())
                or len({v[0] for v in roles.values()}) != len(roles)
                or len({v[2] for v in roles.values()}) != len(roles)):
            raise RuntimeReadError("INVALID_ROLE_MAPPING")
        self.xui, self.accounts, self.roles = xui, dict(accounts), dict(roles)

    def __call__(self, prepared: dict, execution: dict) -> dict:
        try:
            if self.accounts.get(prepared["account"]) != prepared["email"]:
                raise ValueError()
            if "primary" not in self.roles:
                raise ValueError()
            snapshot = self.xui.capture_runtime_snapshot(
                inbound_remark=self.roles["primary"][1], client_email=prepared["email"])
            bindings = {b.inbound_id: b for b in snapshot["bindings"]}
            if set(bindings) != {v[0] for v in self.roles.values()}:
                raise ValueError()
            descriptors = []
            for role, (inbound_id, remark, tag) in self.roles.items():
                binding = bindings[inbound_id]
                if binding.remark != remark:
                    raise ValueError()
                descriptors.append(Role(role, inbound_id, tag, prepared["email"],
                                        binding.client["id"], binding.inbound_enabled))
            return dict(**{key: snapshot["policy"][key]
                           for key in ("fingerprint", "expiry", "enable")}, roles=descriptors)
        except Exception:
            raise RuntimeReadError("POLICY_MAPPING_UNAVAILABLE") from None


