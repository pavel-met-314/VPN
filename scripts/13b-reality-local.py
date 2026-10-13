"""Reproduce REALITY with disposable localhost peers and synthetic credentials."""

import argparse
import json
import os
import re
import secrets
import socket
import subprocess
import time
import uuid
from pathlib import Path


def execute(command, timeout=25):
    return subprocess.run(command, capture_output=True, text=True, timeout=timeout,
                          creationflags=subprocess.CREATE_NO_WINDOW)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--primary-snapshot", type=Path, required=True)
    args = parser.parse_args()
    root = args.directory.resolve()
    binary = root / "runtime/xray.exe"
    primary = json.loads(args.primary_snapshot.read_text(encoding="utf-8"))
    stream = primary["streamSettings"]
    stream = json.loads(stream) if isinstance(stream, str) else stream
    original = stream["realitySettings"]
    targets = [
        ("microsoft", "www.microsoft.com:443", "www.microsoft.com"),
        ("existing_primary", original.get("target", original.get("dest")), original["serverNames"][0]),
        ("apple_control", "www.apple.com:443", "www.apple.com"),
    ]
    keypair = execute([str(binary), "x25519"])
    values = dict(line.split(":", 1) for line in keypair.stdout.splitlines() if ":" in line)
    private = values["PrivateKey"].strip()
    public = next(value.strip() for name, value in values.items() if name.startswith("Password"))
    identity = str(uuid.uuid4())
    short_id = secrets.token_hex(8)
    results = []
    for label, target, sni in targets:
        for port in (19443, 19081):
            with socket.socket() as check:
                if check.connect_ex(("127.0.0.1", port)) == 0:
                    raise RuntimeError("LOCAL_TEST_PORT_OCCUPIED")
        folder = root / label
        folder.mkdir(exist_ok=False)
        server = {"log": {"loglevel": "debug"}, "inbounds": [{
            "listen": "127.0.0.1", "port": 19443, "protocol": "vless",
            "settings": {"clients": [{"id": identity, "email": "synthetic-local-pilot",
                                       "flow": "xtls-rprx-vision"}], "decryption": "none"},
            "streamSettings": {"network": "tcp", "security": "reality", "realitySettings": {
                "show": True, "target": target, "serverNames": [sni],
                "privateKey": private, "shortIds": [short_id],
            }},
        }], "outbounds": [{"protocol": "freedom"}]}
        client = {"log": {"loglevel": "debug"}, "inbounds": [{
            "listen": "127.0.0.1", "port": 19081, "protocol": "socks",
            "settings": {"auth": "noauth", "udp": False},
        }], "outbounds": [{"protocol": "vless", "settings": {"vnext": [{
            "address": "127.0.0.1", "port": 19443,
            "users": [{"id": identity, "encryption": "none", "flow": "xtls-rprx-vision"}],
        }]}, "streamSettings": {"network": "tcp", "security": "reality", "realitySettings": {
            "show": True, "fingerprint": "chrome", "serverName": sni,
            "password": public, "shortId": short_id,
        }}}]}
        processes = []
        logs = []
        try:
            for role, config in (("server", server), ("client", client)):
                path = folder / (role + ".json")
                path.write_text(json.dumps(config), encoding="utf-8")
                validation = execute([str(binary), "run", "-test", "-config", str(path)])
                if validation.returncode:
                    raise RuntimeError("LOCAL_CONFIG_REJECTED")
                log = (folder / (role + ".log")).open("w", encoding="utf-8")
                logs.append(log)
                processes.append(subprocess.Popen([str(binary), "run", "-config", str(path)],
                                                  stdout=log, stderr=log,
                                                  creationflags=subprocess.CREATE_NO_WINDOW))
            time.sleep(2)
            if any(p.poll() is not None for p in processes):
                raise RuntimeError("LOCAL_PROCESS_START_FAILED")
            response = execute([
                "curl.exe", "--proxy", "socks5h://127.0.0.1:19081", "--connect-timeout", "5",
                "--max-time", "20", "--silent", "--show-error", "--fail",
                "--output", "NUL", "--write-out", "%{http_code} %{size_download}",
                "https://www.cloudflare.com/cdn-cgi/trace",
            ], timeout=25)
            (folder / "curl-error.log").write_text(response.stderr, encoding="utf-8")
            fields = response.stdout.split()
            result = {"case": label, "curl_exit": response.returncode,
                      "http": fields[0] if fields else None,
                      "downloaded": int(float(fields[1])) if len(fields) > 1 else 0}
        finally:
            for process in processes:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
            for log in logs:
                log.close()
        server_log = (folder / "server.log").read_text(encoding="utf-8", errors="replace")
        client_log = (folder / "client.log").read_text(encoding="utf-8", errors="replace")
        result.update({
            "reality_client_auth_accepted": "hs.c.conn == conn: true" in server_log,
            "server_handshake_nil": "hs.handshake() err: <nil>" in server_log,
            "client_verified": bool(re.search(r"Verified: true", client_log)),
            "server_handshake_complete": "hs.c.isHandshakeComplete.Load(): true" in server_log,
            "client_eof": "[EOF]" in client_log,
        })
        results.append(result)
        print(json.dumps(result), flush=True)
        (root / "local-results.json").write_text(json.dumps(results, indent=2), encoding="utf-8")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print("LOCAL REALITY DIAGNOSIS ERROR: " + type(error).__name__, flush=True)
        raise SystemExit(1)
