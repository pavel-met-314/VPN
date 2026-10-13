from __future__ import annotations

import json
import hashlib
import logging
import sqlite3
import subprocess
import threading
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.client_bindings import canonical_client, read_bindings

GMT3 = timezone(timedelta(hours=3))
MS_DAY = 24 * 60 * 60 * 1000
logger = logging.getLogger("family-portal.xui_admin")


@dataclass(frozen=True)
class ExtendResult:
    client_email: str
    expiry_ms: int
    expiry_display: str
    enable: bool = True


def format_expiry_ms(expiry_ms: int) -> str:
    if expiry_ms <= 0:
        return "без срока"
    dt = datetime.fromtimestamp(expiry_ms / 1000, tz=GMT3)
    return dt.strftime("%d.%m.%Y %H:%M")


class XuiApplyError(RuntimeError):
    """SQLite commit завершён, но применение runtime не подтверждено."""
    def __init__(self, result: ExtendResult) -> None:
        super().__init__("XUI_RUNTIME_APPLY_FAILED")
        self.result = result


class XuiTargetDrift(RuntimeError):
    pass


class XuiNativeDepleted(RuntimeError):
    pass


class XuiAdmin:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _target_state(self, conn, inbound_remark: str, email: str):
        bindings = read_bindings(conn, email)
        if sum(item.remark == inbound_remark for item in bindings) != 1:
            raise XuiTargetDrift("BINDING_DRIFT")
        canonical = canonical_client(conn, email)
        rows = conn.execute("SELECT * FROM client_traffics WHERE email=?", (email,)).fetchall()
        if canonical is None or len(rows) != 1:
            raise XuiTargetDrift("CANONICAL_STATE_REQUIRED")
        traffic = rows[0]
        pairs = [(int(canonical["expiry_time"] or 0), bool(canonical["enable"])),
                 (int(traffic["expiry_time"] or 0), bool(traffic["enable"]))]
        pairs += [(int(item.client.get("expiryTime") or 0), item.client.get("enable") is not False)
                  for item in bindings]
        if len(set(pairs)) != 1:
            raise XuiTargetDrift("INCONSISTENT_BINDINGS")
        quota = int(canonical["total_gb"] if canonical["total_gb"] is not None else traffic["total"] or 0)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(clients)")}
        uuid = (conn.execute("SELECT uuid FROM clients WHERE id=?", (canonical["id"],)).fetchone()[0]
                if "uuid" in columns else None)
        if uuid is not None and any(item.client.get("id") != uuid for item in bindings):
            raise XuiTargetDrift("UUID_DRIFT")
        fingerprint = []
        for item in bindings:
            settings = json.loads(json.dumps(item.settings))
            for client in settings["clients"]:
                if isinstance(client, dict) and client.get("email") == email:
                    client.pop("enable", None)
                    client.pop("expiryTime", None)
            inbound = dict(conn.execute("SELECT * FROM inbounds WHERE id=?", (item.inbound_id,)).fetchone())
            transport = {key: inbound[key] for key in (
                "port", "listen", "protocol", "stream_settings", "tag", "sniffing", "node_id"
            ) if key in inbound}
            fingerprint.append([item.inbound_id, item.remark, item.inbound_enabled, settings, transport])
        digest = hashlib.sha256(json.dumps(
            [canonical["id"], uuid, quota, traffic["total"], fingerprint], sort_keys=True,
        ).encode()).hexdigest()
        expiry, enable = pairs[0]
        return dict(expiry=expiry, enable=enable, fingerprint=digest,
                    native_depleted=quota > 0 and int(traffic["up"] or 0) + int(traffic["down"] or 0) >= quota), bindings, canonical

    def capture_target_state(self, *, inbound_remark: str, client_email: str) -> dict:
        with closing(self._connect()) as conn:
            conn.execute("BEGIN")
            return self._target_state(conn, inbound_remark, client_email)[0]

    def capture_runtime_snapshot(self, *, inbound_remark: str, client_email: str) -> dict:
        """Internal sensitive snapshot: policy and bindings in one read transaction.

        Does not infer runtime tags or establish that generated config is loaded.
        Never log or expose the returned bindings in public responses.
        """
        uri = self.db_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            state, bindings, _ = self._target_state(conn, inbound_remark, client_email)
            return dict(policy=state, bindings=bindings)

    def apply_absolute_target(self, *, inbound_remark: str, client_email: str,
                              expected: dict, target: dict) -> dict:
        """Compare-and-apply to all local bindings; no restart or expiry calculation."""
        if type(target.get("expiry")) is not int or not 0 <= target["expiry"] <= 2**63-1:
            raise ValueError("INVALID_TARGET_EXPIRY")
        if type(target.get("enable")) is not bool:
            raise ValueError("INVALID_TARGET_ENABLE")
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                current, bindings, canonical = self._target_state(conn, inbound_remark, client_email)
                if any(current[key] != expected[key] for key in ("fingerprint", "expiry", "enable")):
                    raise XuiTargetDrift("SOURCE_DRIFT")
                if current["native_depleted"] and target["enable"]:
                    raise XuiNativeDepleted("NATIVE_DEPLETED")
                if (current["expiry"], current["enable"]) != (target["expiry"], target["enable"]):
                    for binding in bindings:
                        binding.client["expiryTime"] = target["expiry"]
                        binding.client["enable"] = target["enable"]
                        conn.execute("UPDATE inbounds SET settings=? WHERE id=?",
                                     (json.dumps(binding.settings, ensure_ascii=False), binding.inbound_id))
                    conn.execute("UPDATE clients SET expiry_time=?,enable=?,updated_at=? WHERE id=?",
                                 (target["expiry"], int(target["enable"]),
                                  int(datetime.now(GMT3).timestamp()*1000), canonical["id"]))
                    conn.execute("UPDATE client_traffics SET expiry_time=?,enable=? WHERE email=?",
                                 (target["expiry"], int(target["enable"]), client_email))
                applied = self._target_state(conn, inbound_remark, client_email)[0]
                conn.commit()
                return applied
            except BaseException:
                conn.rollback()
                raise

    def _change_client(
        self, *, inbound_remark: str, client_email: str, mode: str,
        expiry_ms: int = 0, enable: bool = True, days: int = 0,
        restart: bool = True,
    ) -> ExtendResult:
        with closing(self._connect()) as conn:
            # Чтение срока и записи всех привязок сериализуются вместе.
            conn.execute("BEGIN IMMEDIATE")
            try:
                now_ms = int(datetime.now(GMT3).timestamp() * 1000)
                bindings = read_bindings(conn, client_email)
                anchors = [item for item in bindings if item.remark == inbound_remark]
                if len(anchors) != 1:
                    raise LookupError("Requested inbound is not a unique client binding")
                canonical = canonical_client(conn, client_email)
                traffic_rows = conn.execute(
                    "SELECT * FROM client_traffics WHERE email = ?", (client_email,),
                ).fetchall()
                if len(traffic_rows) != 1:
                    raise LookupError("Shared traffic state missing or ambiguous")
                traffic = traffic_rows[0]
                current_expiry = int(canonical["expiry_time"] or 0) if canonical is not None else int(anchors[0].client.get("expiryTime") or 0)
                current_enable = (bool(canonical["enable"]) if canonical is not None else
                                  anchors[0].client.get("enable") is not False) and bool(traffic["enable"])
                quota = int(canonical["total_gb"] if canonical is not None and canonical["total_gb"] is not None else traffic["total"] or 0)
                depleted = quota > 0 and int(traffic["up"] or 0) + int(traffic["down"] or 0) >= quota
                if mode == "extend":
                    expiry_ms = max(now_ms, current_expiry) + days * MS_DAY
                    enable = True
                elif mode == "free":
                    expiry_ms, enable = 0, current_enable
                elif mode == "disable":
                    expiry_ms, enable = current_expiry, False
                elif mode == "expire":
                    expiry_ms, enable = now_ms - 1000, current_enable
                elif mode != "set":
                    raise ValueError("Unknown client operation")
                enable = bool(enable) and not depleted
                for binding in bindings:
                    binding.client["expiryTime"] = int(expiry_ms)
                    binding.client["enable"] = enable
                    conn.execute("UPDATE inbounds SET settings = ? WHERE id = ?",
                                 (json.dumps(binding.settings, ensure_ascii=False), binding.inbound_id))
                conn.execute("UPDATE client_traffics SET expiry_time = ?, enable = ? WHERE email = ?",
                             (int(expiry_ms), int(enable), client_email))
                if canonical is not None:
                    conn.execute("UPDATE clients SET expiry_time = ?, enable = ?, updated_at = ? WHERE id = ?",
                                 (int(expiry_ms), int(enable), now_ms, canonical["id"]))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        result = ExtendResult(client_email, int(expiry_ms), format_expiry_ms(int(expiry_ms)), enable)
        logger.info("Client access transaction committed (%d bindings)", len(bindings))
        if restart:
            try:
                self.restart_xui()
            except Exception as exc:
                logger.warning("Client runtime apply failed: %s", type(exc).__name__)
                raise XuiApplyError(result) from exc
        return result

    def extend_client(
        self, *, inbound_remark: str, client_email: str, days: int,
        restart: bool = True,
    ) -> ExtendResult:
        if days <= 0:
            raise ValueError("days must be positive")
        return self._change_client(inbound_remark=inbound_remark, client_email=client_email,
                                   mode="extend", days=days, restart=restart)

    def set_client_expiry(
        self, *, inbound_remark: str, client_email: str, expiry_ms: int,
        enable: bool = True, restart: bool = True,
    ) -> ExtendResult:
        if expiry_ms < 0:
            raise ValueError("expiry_ms must be nonnegative")
        return self._change_client(inbound_remark=inbound_remark, client_email=client_email,
                                   mode="set", expiry_ms=expiry_ms, enable=enable, restart=restart)

    def expire_client_now(
        self, *, inbound_remark: str, client_email: str, restart: bool = True,
    ) -> ExtendResult:
        return self._change_client(inbound_remark=inbound_remark, client_email=client_email,
                                   mode="expire", restart=restart)

    def clear_client_expiry(
        self, *, inbound_remark: str, client_email: str, restart: bool = True,
    ) -> ExtendResult:
        """Снять срок, сохранив отключение и исчерпанную квоту."""
        return self._change_client(inbound_remark=inbound_remark, client_email=client_email,
                                   mode="free", restart=restart)

    def disable_client(
        self, *, inbound_remark: str, client_email: str, restart: bool = True,
    ) -> ExtendResult:
        return self._change_client(inbound_remark=inbound_remark, client_email=client_email,
                                   mode="disable", restart=restart)

    def restart_xui(self) -> None:
        # -n: не ждать пароль (иначе HTTP-запрос висит → пустая страница в браузере)
        result = subprocess.run(
            ["sudo", "-n", "/bin/systemctl", "restart", "x-ui"],
            check=False,
            timeout=60,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(f"x-ui restart failed (exit {result.returncode})")
        active = subprocess.run(
            ["/bin/systemctl", "is-active", "--quiet", "x-ui"],
            check=False, timeout=10, capture_output=True, text=True,
        )
        if active.returncode != 0:
            raise RuntimeError("x-ui inactive after restart")

    def restart_xui_background(self) -> None:
        def _run() -> None:
            try:
                self.restart_xui()
            except Exception:
                logger.exception("background restart x-ui failed")

        threading.Thread(target=_run, name="restart-xui", daemon=True).start()
