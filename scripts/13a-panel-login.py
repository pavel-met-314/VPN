"""Interactive localhost-panel login for pilot 5A; never store the password."""

import argparse
import getpass
import http.cookiejar
import json
import re
import tarfile
import urllib.request
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--backup", type=Path, required=True)
    parser.add_argument("--private-dir", type=Path, required=True)
    parser.add_argument("--local-port", type=int, default=42425)
    arguments = parser.parse_args()
    with tarfile.open(arguments.backup, "r:gz") as archive:
        inventory = json.load(archive.extractfile("snapshot/inventory.json"))
    if not 1024 <= arguments.local_port <= 65535:
        raise RuntimeError("INVALID_LOCAL_PORT")
    origin = "http://127.0.0.1:" + str(arguments.local_port)
    base = origin + inventory["panel_settings"]["webBasePath"]
    cookies = http.cookiejar.LWPCookieJar(str(arguments.private_dir / "panel-cookies.txt"))
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookies))
    page = opener.open(base, timeout=15).read().decode()
    csrf = re.search(r'<meta[^>]*name="csrf-token"[^>]*content="([^\"]+)"', page)
    headers = {"Content-Type": "application/json", "Referer": base, "Origin": origin}
    if csrf:
        headers["X-CSRF-Token"] = csrf.group(1)

    def post(path, value):
        request = urllib.request.Request(base.rstrip("/") + path,
                                         data=json.dumps(value).encode(), headers=headers)
        return json.load(opener.open(request, timeout=15))

    print("Family VPN: sign in to the existing 3X-UI panel through the local SSH tunnel.")
    username = input("3X-UI username: ").strip()
    password = getpass.getpass("3X-UI password (hidden): ")
    factor = post("/getTwoFactorEnable", {})
    code = getpass.getpass("3X-UI 2FA code (hidden): ") if factor.get("obj") else ""
    response = post("/login", {"username": username, "password": password, "twoFactorCode": code})
    password = ""
    if not response.get("success"):
        print("PANEL LOGIN: FAIL; no panel settings changed.")
        return 1
    cookies.save(ignore_discard=True, ignore_expires=True)
    (arguments.private_dir / "panel-session.json").write_text(
        json.dumps({"base": base, "csrf": headers.get("X-CSRF-Token"), "authenticated": True}),
        encoding="utf-8",
    )
    print("PANEL LOGIN: PASS; password not saved; no panel settings changed.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print("PANEL LOGIN: ERROR (" + type(error).__name__ + "); no panel settings changed.")
        raise SystemExit(1)
