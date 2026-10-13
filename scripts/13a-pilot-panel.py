"""Native localhost 3X-UI API adapter for the approved, isolated 5A pilot."""

import argparse
import copy
import http.cookiejar
import json
import secrets
import time
import urllib.request
from pathlib import Path

EMAIL = "family-pilot-reserve"
REMARK = "family-reality-reserve"
QUOTA = 64 * 1024 * 1024


class Panel:
    def __init__(self, private):
        self.private = Path(private)
        self.session = json.loads((self.private / "panel-session.json").read_text())
        self.cookies = http.cookiejar.LWPCookieJar(str(self.private / "panel-cookies.txt"))
        self.cookies.load(ignore_discard=True, ignore_expires=True)
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookies))
        self.base = self.session["base"]

    def request(self, path, body=None):
        headers = {"X-Requested-With": "XMLHttpRequest"}
        if body is not None:
            token = self.request("/csrf-token")
            headers.update({"Content-Type": "application/json", "X-CSRF-Token": token})
        request = urllib.request.Request(self.base.rstrip("/") + path,
                                         data=json.dumps(body).encode() if body is not None else None,
                                         headers=headers)
        with self.opener.open(request, timeout=30) as response:
            result = json.load(response)
        if not result.get("success"):
            raise RuntimeError("PANEL_API_REJECTED")
        self.cookies.save(ignore_discard=True, ignore_expires=True)
        return result.get("obj")

    def save(self, name, data):
        (self.private / name).write_text(json.dumps(data), encoding="utf-8")

    def inbound(self, inbound_id):
        return self.request(f"/panel/api/inbounds/get/{inbound_id}")

    def client(self):
        return self.request(f"/panel/api/clients/get/{EMAIL}")

    def state(self):
        return json.loads((self.private / "pilot-state.json").read_text())

    def reserve(self):
        state = self.state()
        reserve = self.inbound(state["reserve_id"])
        if reserve["remark"] != REMARK or reserve["port"] != 2443:
            raise RuntimeError("RESERVE_IDENTITY_MISMATCH")
        return reserve


def decoded(value):
    return json.loads(value) if isinstance(value, str) else value


def create(panel):
    inbounds = panel.request("/panel/api/inbounds/list")
    if len(inbounds) != 1 or inbounds[0]["port"] != 443:
        raise RuntimeError("UNEXPECTED_INBOUND_STATE")
    primary = inbounds[0]
    if any(c.get("email") == EMAIL for c in decoded(primary["settings"]).get("clients", [])):
        raise RuntimeError("TEST_CLIENT_ALREADY_EXISTS")
    panel.save("primary-before.json", primary)
    stream = copy.deepcopy(decoded(primary["streamSettings"]))
    if stream.get("security") != "reality":
        raise RuntimeError("PRIMARY_NOT_REALITY")
    pair = panel.request("/panel/api/server/getNewX25519Cert")
    if not isinstance(pair, dict) or not pair.get("privateKey") or not pair.get("publicKey"):
        raise RuntimeError("UNEXPECTED_KEYPAIR_SHAPE")
    reality = stream["realitySettings"]
    target_key = "target" if "target" in reality else "dest"
    reality[target_key] = "www.microsoft.com:443"
    if "target" in reality and "dest" in reality:
        reality["target"] = reality["dest"] = "www.microsoft.com:443"
    reality["serverNames"] = ["www.microsoft.com"]
    reality["privateKey"] = pair["privateKey"]
    reality["shortIds"] = [secrets.token_hex(8)]
    reality["show"] = False
    # 3X-UI keeps client-facing publicKey/serverName in an embedded settings object.
    if isinstance(reality.get("settings"), dict):
        reality["settings"]["publicKey"] = pair["publicKey"]
        if "serverName" in reality["settings"]:
            reality["settings"]["serverName"] = "www.microsoft.com"
    settings = copy.deepcopy(decoded(primary["settings"]))
    settings["clients"] = []
    reserve_payload = {
        "enable": False, "remark": REMARK, "listen": primary.get("listen", ""),
        "port": 2443, "protocol": primary["protocol"], "expiryTime": 0, "total": 0,
        "settings": settings, "streamSettings": stream,
        "sniffing": decoded(primary.get("sniffing", "{}")),
    }
    state = {"primary_id": primary["id"], "reserve_id": None,
             "created_client": False, "created_utc_ms": int(time.time() * 1000),
             "reserve_public_key": pair["publicKey"]}
    panel.save("pilot-state.json", state)
    reserve = panel.request("/panel/api/inbounds/add", reserve_payload)
    state["reserve_id"] = reserve["id"]
    panel.save("pilot-state.json", state)
    panel.save("reserve-created.json", reserve)
    print(json.dumps({"reserve_created": True, "id": reserve["id"], "enabled": reserve["enable"]}))


def attach(panel):
    state = panel.state()
    panel.reserve()
    primary = panel.inbound(state["primary_id"])
    flow = "xtls-rprx-vision"
    result = panel.request("/panel/api/clients/add", {
        "client": {"email": EMAIL, "totalGB": QUOTA,
                   "expiryTime": state["created_utc_ms"] + 2 * 60 * 60 * 1000,
                   "enable": True, "flow": flow},
        "inboundIds": [state["primary_id"], state["reserve_id"]],
    })
    state["created_client"] = True
    panel.save("pilot-state.json", state)
    panel.save("test-client.json", panel.client())
    print(json.dumps({"test_client_created": True, "roles": 2}))


def update_test_client(panel, *, enable, expiry_ms=None):
    data = panel.client()
    state = panel.state()
    if set(data["inboundIds"]) != {state["primary_id"], state["reserve_id"]}:
        raise RuntimeError("TEST_BINDINGS_CHANGED")
    client = data["client"]
    if client["email"] != EMAIL or int(client.get("limitIp", 0)) != 0:
        raise RuntimeError("UNEXPECTED_TEST_CLIENT")
    uuid_before = client["uuid"]
    client.pop("limitIp", None)
    client["id"] = uuid_before
    client["enable"] = enable
    if expiry_ms is not None:
        client["expiryTime"] = expiry_ms
    client["totalGB"] = QUOTA
    panel.request(f"/panel/api/clients/update/{EMAIL}", client)
    actual = panel.client()["client"]
    if actual["uuid"] != uuid_before or int(actual.get("limitIp", 0)) != 0:
        raise RuntimeError("TEST_IDENTITY_CHANGED")


def apple_retry(panel):
    reserve = panel.reserve()
    if reserve["enable"] or panel.client()["client"]["enable"]:
        raise RuntimeError("RETRY_REQUIRES_DISABLED_PILOT")
    state = panel.state()
    state["apple_window_ms"] = int(time.time() * 1000)
    panel.save("pilot-state.json", state)
    panel.save("reserve-before-apple.json", reserve)
    stream = decoded(reserve["streamSettings"])
    original_key = stream["realitySettings"]["privateKey"]
    original_short_ids = stream["realitySettings"]["shortIds"]
    reality = stream["realitySettings"]
    for key in ("target", "dest"):
        if key in reality:
            reality[key] = "www.apple.com:443"
    reality["serverNames"] = ["www.apple.com"]
    if "serverName" in reality.get("settings", {}):
        reality["settings"]["serverName"] = "www.apple.com"
    reserve["streamSettings"] = stream
    panel.request(f'/panel/api/inbounds/update/{reserve["id"]}', reserve)
    actual = panel.reserve()
    actual_reality = decoded(actual["streamSettings"])["realitySettings"]
    if (actual_reality["privateKey"] != original_key or
            actual_reality["shortIds"] != original_short_ids or actual["enable"]):
        raise RuntimeError("RESERVE_IDENTITY_CHANGED")
    panel.save("reserve-after-apple.json", actual)
    update_test_client(panel, enable=True,
                       expiry_ms=state["apple_window_ms"] + 2 * 60 * 60 * 1000)
    panel.save("test-client-apple.json", panel.client())
    print(json.dumps({"reserve_target_updated": "www.apple.com", "keys_preserved": True,
                      "test_client_enabled": True}))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--private-dir", type=Path, required=True)
    parser.add_argument("action", choices=("inspect", "create", "attach", "apple-retry", "enable", "disable", "cleanup"))
    args = parser.parse_args()
    panel = Panel(args.private_dir)
    if args.action == "inspect":
        inbounds = panel.request("/panel/api/inbounds/list")
        panel.save("inbounds-inspected.json", inbounds)
        print(json.dumps({"inbounds": [{"id": i["id"], "port": i["port"], "enable": i["enable"]} for i in inbounds]}))
    elif args.action == "create":
        create(panel)
    elif args.action == "attach":
        attach(panel)
    elif args.action == "apple-retry":
        apple_retry(panel)
    else:
        reserve = panel.reserve()
        enabled = args.action == "enable"
        panel.request(f'/panel/api/inbounds/setEnable/{reserve["id"]}', {"enable": enabled})
        if args.action == "cleanup" and panel.state()["created_client"]:
            update_test_client(panel, enable=False)
        print(json.dumps({"reserve_enabled": enabled, "test_client_disabled": args.action == "cleanup"}))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print("PILOT PANEL ERROR: " + type(error).__name__)
        raise SystemExit(1)
