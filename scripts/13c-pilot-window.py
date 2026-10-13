"""One interactive sudo session: fresh backup, then approved temporary firewall."""

import argparse
import importlib.util
import json
import os
import pwd
import signal
import subprocess
import time
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    folder = args.directory.resolve()
    if os.geteuid() != 0 or folder != Path(__file__).resolve().parent:
        raise RuntimeError("INVALID_PILOT_WINDOW")
    spec = importlib.util.spec_from_file_location("pilot_backup", folder / "13a-pilot-backup.py")
    backup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(backup)
    target = folder / "backup-result.json"
    result = backup.perform_backup(target)
    target.write_text(json.dumps(result))
    owner = pwd.getpwnam("vpnadmin")
    os.chown(target, owner.pw_uid, owner.pw_gid)
    target.chmod(0o600)
    print("PILOT BACKUP: PASS. Waiting for the approved firewall phase.", flush=True)
    deadline = time.monotonic() + 30 * 60
    while time.monotonic() < deadline:
        marker = folder / "firewall-open.txt"
        if marker.exists() and marker.read_text().strip() == "ALLOW_5A":
            command = ["/usr/bin/python3", str(folder / "13a-pilot-firewall.py"),
                       "--directory", str(folder)]
            # The firewall worker catches SIGHUP/SIGTERM and closes only its rule.
            raise SystemExit(subprocess.call(command))
        time.sleep(2)
    print("PILOT WINDOW EXPIRED: no firewall changes made.", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print("PILOT WINDOW ERROR: " + type(error).__name__, flush=True)
        raise SystemExit(1)
