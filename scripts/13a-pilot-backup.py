#!/usr/bin/env python3
"""Approved pilot 5A: new backups and read-only inventory, without rotation."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pwd
import re
import shutil
import sqlite3
import subprocess
import tarfile
from datetime import datetime, timezone
from pathlib import Path


def sqlite_backup(source: Path, destination: Path) -> None:
    with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as original:
        original.execute("PRAGMA query_only=ON")
        with sqlite3.connect(destination) as snapshot:
            original.backup(snapshot)
            if snapshot.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise RuntimeError("BACKUP_INTEGRITY_FAILED")
    destination.chmod(0o600)


def read_command(command: list[str]) -> str:
    result = subprocess.run(command, capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        raise RuntimeError("INVENTORY_COMMAND_FAILED")
    return result.stdout


def perform_backup(result_path: Path) -> dict:
    if os.geteuid() != 0:
        raise RuntimeError("ROOT_REQUIRED")
    owner = pwd.getpwnam("vpnadmin")
    if result_path.parent.resolve() != Path(__file__).resolve().parent:
        raise RuntimeError("INVALID_RESULT_DIRECTORY")
    os.umask(0o077)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    root = Path("/var/backups/family-vpn") / f"reserve-pilot-{stamp}"
    root.mkdir(mode=0o700, exist_ok=False)
    snapshot_root = root / "snapshot"
    snapshot_root.mkdir(mode=0o700)
    database_root = snapshot_root / "db"
    database_root.mkdir(mode=0o700)
    for name, source in (
        ("x-ui.db", "/etc/x-ui/x-ui.db"),
        ("bot.db", "/var/lib/family-portal/bot.db"),
        ("visits.db", "/var/lib/family-portal/visits.db"),
    ):
        if name != "visits.db" or Path(source).exists():
            sqlite_backup(Path(source), database_root / name)

    config_root = snapshot_root / "config"
    config_root.mkdir(mode=0o700)
    shutil.copy2("/etc/family-portal/config.yaml", config_root / "config.yaml")
    (config_root / "config.yaml").chmod(0o600)
    inventory = {
        "created_utc": stamp,
        "ufw": read_command(["/usr/sbin/ufw", "status", "verbose"]),
        "iptables": read_command(["/usr/sbin/iptables-save"]),
        "ip6tables": read_command(["/usr/sbin/ip6tables-save"]),
        "services": read_command([
            "systemctl", "is-active", "x-ui", "family-portal",
            "family-billing.timer", "family-health.timer",
        ]),
        "sockets": read_command(["ss", "-H", "-ltnp"]),
        "units": {},
    }
    for unit in ("x-ui.service", "family-portal.service", "family-billing.service",
                 "family-billing.timer", "family-health.service", "family-health.timer"):
        inventory["units"][unit] = read_command(["systemctl", "cat", unit])

    version_result = subprocess.run(
        ["/usr/local/x-ui/x-ui", "-v"], capture_output=True, text=True, timeout=10,
    )
    version_text = version_result.stdout + version_result.stderr
    versions = re.findall(r"\b\d+\.\d+\.\d+\b", version_text)
    inventory["panel_version_candidates"] = versions
    xray_paths = list(Path("/usr/local/x-ui/bin").glob("xray*"))
    for binary in xray_paths:
        if binary.is_file() and os.access(binary, os.X_OK):
            xray_result = subprocess.run(
                [str(binary), "version"], capture_output=True, text=True, timeout=10,
            )
            if xray_result.returncode == 0:
                inventory["xray_version"] = xray_result.stdout.splitlines()[0]
                break

    with sqlite3.connect((database_root / "x-ui.db").as_uri() + "?mode=ro",
                         uri=True) as connection:
        connection.execute("PRAGMA query_only=ON")
        settings = dict(connection.execute("SELECT key, value FROM settings"))
        # Do not include the private panel base path in console/result output.
        inventory["panel_settings"] = {
            name: settings.get(name)
            for name in ("webListen", "webPort", "webBasePath", "webCertFile", "webKeyFile")
        }
        primary = connection.execute(
            "SELECT id,port,enable FROM inbounds ORDER BY id"
        ).fetchall()
        inventory["inbounds"] = primary
        inventory["client_count"] = connection.execute("SELECT COUNT(*) FROM clients").fetchone()[0]
        inventory["binding_count"] = connection.execute("SELECT COUNT(*) FROM client_inbounds").fetchone()[0]
    (snapshot_root / "inventory.json").write_text(
        json.dumps(inventory, ensure_ascii=False, indent=2), encoding="utf-8",
    )

    archive = root / "snapshot.tar.gz"

    def code_filter(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
        # The runtime venv can be recreated; preserve all application code/config.
        if any(part in {"venv", ".venv", ".git", "__pycache__"}
               for part in Path(info.name).parts):
            return None
        return info

    with tarfile.open(archive, "w:gz") as package:
        package.add(snapshot_root, arcname="snapshot")
        package.add("/opt/family-portal", arcname="code/family-portal", filter=code_filter)
    with tarfile.open(archive, "r:gz") as package:
        required = {"snapshot/db/x-ui.db", "snapshot/db/bot.db", "snapshot/config/config.yaml"}
        if not required.issubset(set(package.getnames())):
            raise RuntimeError("INCOMPLETE_ARCHIVE")
        for member in package:
            if member.isfile():
                with package.extractfile(member) as stream:
                    while stream.read(1024 * 1024):
                        pass
    archive_hash = hashlib.sha256()
    with archive.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            archive_hash.update(chunk)
    digest = archive_hash.hexdigest()
    checksum = root / "snapshot.sha256"
    checksum.write_text(f"{digest}  snapshot.tar.gz\n", encoding="ascii")
    # Only the new archive is readable by vpnadmin; raw snapshots stay root-only.
    os.chown(root, 0, owner.pw_gid)
    root.chmod(0o750)
    for item in (archive, checksum):
        os.chown(item, owner.pw_uid, owner.pw_gid)
        item.chmod(0o600)
    return {
        "status": "PASS", "archive": str(archive), "sha256": digest,
        "panel_version_candidates": versions,
        "xray_version": inventory.get("xray_version", "unknown"),
        "ufw_active": "Status: active" in inventory["ufw"],
        "inbounds": primary, "client_count": inventory["client_count"],
        "binding_count": inventory["binding_count"],
        "runtime_changes": False,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--result", type=Path, required=True)
    arguments = parser.parse_args()
    try:
        result = perform_backup(arguments.result)
    except Exception as error:
        # Never print exception contents: commands and file data may contain secrets.
        result = {"status": "FAIL", "error_type": type(error).__name__}
    arguments.result.write_text(json.dumps(result), encoding="utf-8")
    owner = pwd.getpwnam("vpnadmin")
    os.chown(arguments.result, owner.pw_uid, owner.pw_gid)
    arguments.result.chmod(0o600)
    print("PILOT BACKUP: " + result["status"], flush=True)
    raise SystemExit(0 if result["status"] == "PASS" else 1)


if __name__ == "__main__":
    main()
