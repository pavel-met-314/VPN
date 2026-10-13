"""Temporarily open only pilot TCP 2443; close our rule on signal/timeout."""

import argparse
import json
import os
import pwd
import signal
import subprocess
import time
from pathlib import Path


def command(*arguments):
    result = subprocess.run(["/usr/sbin/ufw", *arguments], capture_output=True,
                            text=True, timeout=30)
    if result.returncode:
        raise RuntimeError("UFW_COMMAND_FAILED")
    return result.stdout


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--close-existing-pilot", action="store_true")
    args = parser.parse_args()
    folder = args.directory.resolve()
    if os.geteuid() != 0 or folder != Path(__file__).resolve().parent:
        raise RuntimeError("INVALID_FIREWALL_CONTEXT")
    owner = pwd.getpwnam("vpnadmin")
    os.umask(0o077)
    before = command("status", "verbose")
    if "Status: active" not in before or ("2443" in before and not args.close_existing_pilot):
        raise RuntimeError("UNEXPECTED_FIREWALL_STATE")
    if not args.close_existing_pilot:
        (folder / "firewall-before.txt").write_text(before)

    def interrupted(signum, frame):
        raise InterruptedError("FIREWALL_SESSION_INTERRUPTED")

    for signum in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, interrupted)

    def publish(status):
        target = folder / "firewall-result.json"
        target.write_text(json.dumps({"status": status, "port": 2443}))
        os.chown(target, owner.pw_uid, owner.pw_gid)
        target.chmod(0o600)
        try:
            print("PILOT FIREWALL: " + status, flush=True)
        except BrokenPipeError:
            pass

    created = args.close_existing_pilot
    if created:
        saved = json.loads((folder / "firewall-result.json").read_text())
        if saved != {"status": "OPEN", "port": 2443}:
            raise RuntimeError("NO_OWN_PILOT_RULE")
    try:
        if not args.close_existing_pilot:
            command("allow", "2443/tcp", "comment", "familyvpn-pilot-5a")
            created = True
            publish("OPEN")
        else:
            return
        deadline = time.monotonic() + 2 * 60 * 60
        while time.monotonic() < deadline:
            marker = folder / "firewall-close.txt"
            if marker.exists() and marker.read_text().strip() == "CLOSE_5A":
                break
            time.sleep(2)
    finally:
        if created:
            matching = [line for line in command("status").splitlines() if "2443" in line]
            if not matching or any("familyvpn-pilot-5a" not in line for line in matching):
                publish("CLOSE_REQUIRES_REVIEW")
            else:
                command("--force", "delete", "allow", "2443/tcp")
                publish("CLOSED")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print("PILOT FIREWALL ERROR: " + type(error).__name__, flush=True)
        raise SystemExit(1)
