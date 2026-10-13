from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.vless import build_vless_link, parse_json_field
from app.client_bindings import ClientBinding, canonical_client, read_bindings

GMT3 = timezone(timedelta(hours=3))


@dataclass(frozen=True)
class ClientLink:
    remark: str
    email: str
    uuid: str
    port: int
    vless_link: str


@dataclass(frozen=True)
class ClientTraffic:
    up: int
    down: int
    total_limit: int
    expiry_time: int
    last_online: int
    enable: bool = True

    @property
    def used(self) -> int:
        return self.up + self.down

    @property
    def used_human(self) -> str:
        return format_bytes(self.used)

    @property
    def up_human(self) -> str:
        return format_bytes(self.up)

    @property
    def down_human(self) -> str:
        return format_bytes(self.down)

    @property
    def limit_human(self) -> str | None:
        if self.total_limit <= 0:
            return None
        return format_bytes(self.total_limit)

    @property
    def last_online_human(self) -> str | None:
        if self.last_online <= 0:
            return None
        ts = self.last_online / 1000 if self.last_online > 10_000_000_000 else self.last_online
        return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(GMT3).strftime("%d.%m.%Y %H:%M")

    @property
    def expiry_human(self) -> str:
        if self.expiry_time <= 0:
            return "без срока"
        return datetime.fromtimestamp(self.expiry_time / 1000, tz=GMT3).strftime("%d.%m.%Y %H:%M")

    @property
    def is_expired(self) -> bool:
        if self.expiry_time <= 0:
            return False
        return self.expiry_time <= int(datetime.now(GMT3).timestamp() * 1000)

    @property
    def is_depleted(self) -> bool:
        return self.total_limit > 0 and self.used >= self.total_limit


def format_bytes(value: int) -> str:
    units = ("B", "KB", "MB", "GB", "TB")
    size = float(max(value, 0))
    for unit in units:
        if size < 1024 or unit == units[-1]:
            if unit == "B":
                return f"{int(size)} {unit}"
            return f"{size:.2f} {unit}"
        size /= 1024
    return f"{value} B"


class XuiDatabase:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def _connect(self) -> sqlite3.Connection:
        uri = f"file:{self.db_path}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    def get_client_bindings(self, client_email: str) -> list[ClientBinding]:
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            return read_bindings(conn, client_email)
        finally:
            conn.close()

    def get_inbound_endpoint(self, remark: str) -> tuple[int, bool]:
        """Только локальный настроенный inbound для серверного мониторинга."""
        with closing(self._connect()) as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(inbounds)")}
            node = "node_id" if "node_id" in columns else "NULL AS node_id"
            rows = conn.execute(
                f"SELECT port, enable, protocol, {node} FROM inbounds WHERE remark = ?",
                (remark,),
            ).fetchall()
        if len(rows) != 1 or rows[0]["node_id"] not in (None, 0):
            raise LookupError("Local inbound missing or ambiguous")
        row = rows[0]
        port = int(row["port"])
        if row["protocol"] != "vless" or not 1 <= port <= 65535:
            raise ValueError("Unsupported inbound endpoint")
        return port, bool(row["enable"])

    def get_client_binding(self, client_email: str, remark: str) -> list[ClientBinding]:
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            return read_bindings(conn, client_email, remark=remark)
        finally:
            conn.close()

    def get_client_link(
        self,
        *,
        inbound_remark: str,
        client_email: str,
        public_address: str,
    ) -> ClientLink:
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT remark, port, protocol, settings, stream_settings, enable
                FROM inbounds
                WHERE remark = ?
                LIMIT 1
                """,
                (inbound_remark,),
            ).fetchone()

        if row is None:
            raise LookupError(f"Inbound '{inbound_remark}' не найден")

        if not row["enable"]:
            raise LookupError(f"Inbound '{inbound_remark}' отключён")

        if str(row["protocol"]).lower() != "vless":
            raise LookupError("Поддерживается только VLESS")

        inbound_settings = parse_json_field(row["settings"])
        stream_settings = parse_json_field(row["stream_settings"])
        clients = inbound_settings.get("clients", [])
        if not isinstance(clients, list):
            raise LookupError("Некорректный список клиентов в inbound")

        client: dict[str, Any] | None = None
        for item in clients:
            if isinstance(item, dict) and item.get("email") == client_email:
                client = item
                break

        if client is None:
            raise LookupError(f"Клиент '{client_email}' не найден в inbound")

        if client.get("enable") is False:
            raise LookupError(f"Клиент '{client_email}' отключён")

        uuid = str(client.get("id", "")).strip()
        if not uuid:
            raise LookupError(f"У клиента '{client_email}' нет UUID")

        flow = str(client.get("flow", "") or "")
        port = int(row["port"])
        remark = f"{row['remark']}-{client_email}"

        link = build_vless_link(
            uuid=uuid,
            address=public_address,
            port=port,
            remark=remark,
            inbound_settings=inbound_settings,
            stream_settings=stream_settings,
            client_flow=flow,
        )

        return ClientLink(
            remark=remark,
            email=client_email,
            uuid=uuid,
            port=port,
            vless_link=link,
        )

    def get_client_traffic(self, client_email: str) -> ClientTraffic | None:
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            try:
                row = conn.execute(
                    """
                    SELECT up, down, total, expiry_time, last_online, enable
                    FROM client_traffics
                    WHERE email = ?
                    """,
                    (client_email,),
                ).fetchall()
                if len(row) > 1:
                    raise LookupError("Shared traffic state ambiguous")
                row = row[0] if row else None
                inbound_rows = conn.execute(
                    "SELECT enable, settings FROM inbounds"
                ).fetchall()
            except sqlite3.OperationalError:
                return None
            canonical_row = canonical_client(conn, client_email)
        finally:
            conn.close()

        if row is None:
            return None

        settings_states: list[bool] = []
        for inbound in inbound_rows:
            settings = parse_json_field(inbound["settings"])
            clients = settings.get("clients")
            if not isinstance(clients, list):
                continue
            for client in clients:
                if not isinstance(client, dict) or client.get("email") != client_email:
                    continue
                settings_states.append(
                    bool(inbound["enable"]) and client.get("enable") is not False
                )
                break

        traffic_enable = bool(row["enable"]) if row["enable"] is not None else True
        canonical_enable = (
            bool(canonical_row["enable"])
            if canonical_row is not None and canonical_row["enable"] is not None
            else True
        )
        expiry_time = (
            int(canonical_row["expiry_time"] or 0)
            if canonical_row is not None
            else int(row["expiry_time"] or 0)
        )

        return ClientTraffic(
            up=int(row["up"] or 0),
            down=int(row["down"] or 0),
            total_limit=int(canonical_row["total_gb"] if canonical_row is not None and
                            canonical_row["total_gb"] is not None else row["total"] or 0),
            expiry_time=expiry_time,
            last_online=int(row["last_online"] or 0),
            enable=traffic_enable and canonical_enable and
                   (canonical_row is not None or not settings_states or any(settings_states)),
        )
