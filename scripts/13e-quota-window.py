"""Approved temporary splice pilot: backup, detached guardian, timed rollback."""

import argparse
import importlib.util
import json
import os
import pwd
import signal
import socket
import sqlite3
import subprocess
import time
from pathlib import Path

DROPIN = Path("/etc/systemd/system/x-ui.service.d/50-family-quota-pilot.conf")


def validate_quota_restart(request, disabled, bindings):
    if (not isinstance(request, dict)
            or set(request) != {'email', 'expected_pid', 'expected_ticks'}
            or request['email'] != 'family-pilot-reserve'
            or type(request['expected_pid']) is not int or request['expected_pid'] <= 0
            or not isinstance(request['expected_ticks'], str)
            or not request['expected_ticks'].isdecimal()):
        raise ValueError('INVALID_QUOTA_RESTART_REQUEST')
    if disabled != (0, 0, 67108864) or set(bindings) != {1, 3}:
        raise ValueError('QUOTA_RESTART_REQUIRES_DISABLED_SYNTHETIC')


def command(*arguments, timeout=25):
    result = subprocess.run(arguments, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError("COMMAND_FAILED")
    return result.stdout.strip()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument('--allow-quota-restart', action='store_true')
    args = parser.parse_args()
    folder = args.directory.resolve()
    if os.geteuid() != 0 or folder != Path(__file__).resolve().parent:
        raise RuntimeError("INVALID_GUARDIAN_DIRECTORY")
    if DROPIN.exists():
        raise RuntimeError("EXISTING_DROPIN")
    content = (folder / "x-ui-quota-pilot.conf").read_bytes()
    if b'Environment="XRAY_BUF_SPLICE=disable"' not in content:
        raise RuntimeError("UNEXPECTED_DROPIN")
    owner = pwd.getpwnam("vpnadmin")

    def publish(name, value):
        path = folder / name
        temporary = folder / (name + ".new")
        temporary.write_text(json.dumps(value))
        os.chown(temporary, owner.pw_uid, owner.pw_gid)
        temporary.chmod(0o600)
        temporary.replace(path)

    def core():
        parent = command("systemctl", "show", "x-ui", "--property=MainPID", "--value", timeout=3)
        if not parent.isdigit() or parent == "0":
            return None
        child_ids = set()
        for children in Path(f"/proc/{parent}/task").glob("*/children"):
            try:
                child_ids.update(children.read_text().split())
            except FileNotFoundError:
                continue
        for pid in child_ids:
            try:
                executable = Path(f"/proc/{pid}/exe").readlink()
                if not executable.name.startswith("xray-linux"):
                    continue
                environment = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
                flags = [s.decode() for s in environment
                         if s.startswith((b"XRAY_BUF_SPLICE=", b"xray.buf.splice="))]
                return {"pid": int(pid), "start_ticks": Path(f"/proc/{pid}/stat").read_text().split()[21],
                        "splice_flags": flags}
            except (FileNotFoundError, ProcessLookupError):
                continue
        return None

    initial = core()
    if not initial or initial["splice_flags"]:
        raise RuntimeError("EXISTING_SPLICE_OVERRIDE_OR_NO_CORE")
    with sqlite3.connect("file:/etc/x-ui/x-ui.db?mode=ro", uri=True) as c:
        c.execute("PRAGMA query_only=ON")
        primary = c.execute("SELECT listen,port,enable FROM inbounds WHERE id=1").fetchone()
        pilot = c.execute("SELECT enable,limit_ip FROM clients WHERE email=?", ("family-pilot-reserve",)).fetchone()
        reserve = c.execute("SELECT enable FROM inbounds WHERE id=3 AND port=2443").fetchone()
    if not primary or primary[1:] != (443, 1) or pilot != (0, 0) or reserve != (0,):
        raise RuntimeError("UNEXPECTED_BASELINE")
    host = primary[0] if primary[0] not in ("", "0.0.0.0", "::") else "127.0.0.1"
    spec = importlib.util.spec_from_file_location("backup", folder / "13a-pilot-backup.py")
    backup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(backup)
    publish("backup-result.json", backup.perform_backup(folder / "backup-result.json"))
    print("BACKUP PASS. Guardian will wait for off-site verification.", flush=True)
    pid = os.fork()
    if pid:
        print("DETACHED GUARDIAN STARTED: " + str(pid), flush=True)
        return
    os.setsid()
    descriptor = os.open(folder / "guardian.log", os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
    os.dup2(descriptor, 1)
    os.dup2(descriptor, 2)
    null = os.open("/dev/null", os.O_RDONLY)
    os.dup2(null, 0)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    installed = False
    lifecycle = []

    def port_ready():
        try:
            with socket.create_connection((host, 443), timeout=0.2):
                return True
        except OSError:
            return False

    def refresh():
        current = core()
        try:
            config = json.loads(Path("/usr/local/x-ui/bin/config.json").read_text())
            api_port = next(int(i["port"]) for i in config.get("inbounds", [])
                            if i.get("tag") == config.get("api", {}).get("tag"))
        except (OSError, ValueError, StopIteration, KeyError):
            api_port = None
        state = {"time_ms": int(time.time() * 1000), "core": current,
                 "443_ready": port_ready(), "api_port": api_port}
        publish("generation.json", state)
        if current and (not lifecycle or lifecycle[-1]["pid"] != current["pid"]):
            lifecycle.append({"pid": current["pid"], "observed_ms": state["time_ms"]})
        return state

    def restart(label, expect_flag, deadline_seconds):
        before = core()
        started = time.monotonic()
        command("systemctl", "restart", "--no-block", "x-ui")
        samples = []
        while time.monotonic() - started < deadline_seconds:
            state = refresh()
            samples.append({"seconds": round(time.monotonic() - started, 3),
                            "443_ready": state["443_ready"]})
            flags = state["core"]["splice_flags"] if state["core"] else None
            if (state["core"] and (not before or state["core"]["pid"] != before["pid"])
                    and state["443_ready"] and flags == expect_flag):
                outcome = {"status": "READY", "seconds": round(time.monotonic() - started, 3),
                           "port_samples": samples}
                publish(label + "-result.json", outcome)
                return True
            time.sleep(0.25)
        publish(label + "-result.json", {"status": "TIMEOUT", "seconds": deadline_seconds,
                                       "port_samples": samples})
        return False

    try:
        publish("guardian-result.json", {"status": "WAITING", "initial_core": initial})
        deadline = time.monotonic() + 30 * 60
        while time.monotonic() < deadline:
            marker = folder / "apply-splice.txt"
            if marker.exists() and marker.read_text().strip() == "APPLY_SPLICE_DISABLE":
                break
            time.sleep(1)
        else:
            raise RuntimeError("APPLY_WINDOW_EXPIRED")
        DROPIN.parent.mkdir(mode=0o755, exist_ok=True)
        with DROPIN.open("xb") as stream:
            stream.write(content)
        DROPIN.chmod(0o644)
        installed = True
        command("systemctl", "daemon-reload")
        if not restart("apply", ["XRAY_BUF_SPLICE=disable"], 15):
            raise RuntimeError("START_DELAYED_AUTO_ROLLBACK")
        publish("guardian-result.json", {"status": "APPLIED", "initial_core": initial})
        deadline = time.monotonic() + 45 * 60
        quota_handled = False
        while time.monotonic() < deadline:
            marker = folder / "restore-splice.txt"
            if marker.exists() and marker.read_text().strip() == "RESTORE_SPLICE":
                break
            quota_marker = folder/'quota-restart.json'
            if args.allow_quota_restart and not quota_handled and quota_marker.exists():
                request = json.loads(quota_marker.read_text())
                with sqlite3.connect('file:/etc/x-ui/x-ui.db?mode=ro', uri=True) as c:
                    disabled = c.execute('SELECT enable,limit_ip,total_gb FROM clients WHERE email=?',
                                         ('family-pilot-reserve',)).fetchone()
                    bindings = c.execute('SELECT b.inbound_id FROM client_inbounds b '
                                         'JOIN clients c ON c.id=b.client_id WHERE c.email=?',
                                         ('family-pilot-reserve',)).fetchall()
                validate_quota_restart(request, disabled, [r[0] for r in bindings])
                current = core()
                if not current:
                    raise RuntimeError('QUOTA_CORE_UNAVAILABLE')
                quota_handled = True  # Exactly one request in this guardian lifetime.
                if (current['pid'], current['start_ticks']) == (request['expected_pid'], request['expected_ticks']):
                    publish('quota-restart-state.json', {'status':'STARTING', 'before':current})
                    if not restart('quota', ['XRAY_BUF_SPLICE=disable'], 15):
                        raise RuntimeError('QUOTA_RESTART_TIMEOUT')
                else:
                    publish('quota-result.json', {'status':'ALREADY_CHANGED', 'core':current})
                publish('quota-restart-state.json', {'status':'CONFIRMED', 'core':core()})
            refresh()
            time.sleep(0.5)
    except Exception as error:
        publish("guardian-error.json", {"error_type": type(error).__name__})
    finally:
        if installed:
            if DROPIN.read_bytes() != content:
                publish("guardian-result.json", {"status": "ROLLBACK_REQUIRES_REVIEW"})
                os._exit(1)
            DROPIN.unlink()
            command("systemctl", "daemon-reload")
            restored = restart("restore", [], 110)
            publish("guardian-result.json", {"status": "RESTORED" if restored else "RESTORE_TIMEOUT",
                                             "lifecycle": lifecycle})
        else:
            publish("guardian-result.json", {"status": "NO_RUNTIME_CHANGES"})
        os._exit(0)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        if os.geteuid() == 0:
            try:
                target = Path(__file__).resolve().parent / "preparation-error.json"
                label = str(error)
                safe_label = label if label.replace("_", "").isalpha() and label.isupper() else type(error).__name__
                target.write_text(json.dumps({"error": safe_label, "runtime_changes": False}))
                owner = pwd.getpwnam("vpnadmin")
                os.chown(target, owner.pw_uid, owner.pw_gid)
                target.chmod(0o600)
            except Exception:
                pass
        print("GUARDIAN PREPARATION ERROR: " + type(error).__name__, flush=True)
        raise SystemExit(1)
