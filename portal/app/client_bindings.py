"""Проверенное чтение привязок клиента; никаких записей в 3X-UI."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ClientBinding:
    inbound_id: int
    remark: str
    inbound_enabled: bool
    settings: dict[str, Any]
    client: dict[str, Any]


def table_columns(conn: sqlite3.Connection, name: str) -> set[str]:
    # Имена таблиц задаются кодом, не пользовательским вводом.
    if name not in {"clients", "client_inbounds", "inbounds"}:
        raise ValueError("Unknown table")
    return {row[1] for row in conn.execute(f"PRAGMA table_info({name})")}


def canonical_client(conn: sqlite3.Connection, email: str) -> sqlite3.Row | None:
    columns = table_columns(conn, "clients")
    if not columns:
        return None
    quota = "total_gb" if "total_gb" in columns else "NULL AS total_gb"
    rows = conn.execute(
        f"SELECT id, enable, expiry_time, {quota} FROM clients WHERE email = ?",
        (email,),
    ).fetchall()
    if len(rows) != 1:
        raise LookupError("Canonical client missing or ambiguous")
    return rows[0]


def read_bindings(
    conn: sqlite3.Connection, email: str, *, remark: str | None = None,
) -> list[ClientBinding]:
    canonical = canonical_client(conn, email)
    mapped = bool(table_columns(conn, "client_inbounds"))
    if mapped:
        if canonical is None:
            raise LookupError("Bindings without canonical client")
        ids = [row[0] for row in conn.execute(
            "SELECT inbound_id FROM client_inbounds WHERE client_id = ?",
            (canonical["id"],),
        )]
        if not ids and remark is not None:
            return []
        if not ids or len(ids) != len(set(ids)):
            raise LookupError("Client bindings missing or ambiguous")
        remote = "node_id" if "node_id" in table_columns(conn, "inbounds") else "NULL AS node_id"
        rows = []
        if remark is not None:
            anchors = conn.execute("SELECT id FROM inbounds WHERE remark = ?", (remark,)).fetchall()
            if len(anchors) > 1:
                raise LookupError("Ambiguous inbound remark")
            ids = [row[0] for row in anchors if row[0] in ids]
        for inbound_id in sorted(ids):
            row = conn.execute(
                f"SELECT id, remark, enable, settings, {remote} FROM inbounds WHERE id = ?",
                (inbound_id,),
            ).fetchone()
            if row is None or row["node_id"] not in (None, 0):
                raise LookupError("Missing or unsupported remote binding")
            rows.append(row)
    else:
        if remark is None:
            rows = conn.execute("SELECT id, remark, enable, settings FROM inbounds ORDER BY id").fetchall()
        else:
            rows = conn.execute("SELECT id, remark, enable, settings FROM inbounds WHERE remark = ?", (remark,)).fetchall()
            if len(rows) > 1:
                raise LookupError("Ambiguous inbound remark")
    result = []
    for row in rows:
        settings = json.loads(row["settings"])
        if not isinstance(settings, dict) or not isinstance(settings.get("clients"), list):
            raise LookupError("Invalid inbound clients")
        clients = [value for value in settings["clients"]
                   if isinstance(value, dict) and value.get("email") == email]
        if len(clients) != 1:
            if mapped or clients:
                raise LookupError("Client binding missing or ambiguous")
            continue
        result.append(ClientBinding(int(row["id"]), row["remark"], bool(row["enable"]), settings, clients[0]))
    if remark is None and (not result or (not mapped and len(result) != 1)):
        raise LookupError("Legacy binding missing or ambiguous")
    return result
