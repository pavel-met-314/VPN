"""Bounded, authenticated diagnostic intake and durable Telegram outbox."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import io
import json
import logging
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterator, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from telegram import Bot

from app.client_sessions import ClientSessionStore, SessionError
from app.config import AppConfig
from app import diagnostic_health

logger = logging.getLogger(__name__)
GMT3 = timezone(timedelta(hours=3))
RETENTION = 14 * 86400
EVENTS = frozenset("DIAGNOSTIC_STARTED START_ENTER CONFIG_VALID CORE_STARTING TUN_ESTABLISHED CORE_START CORE_RUNNING CONNECTING DISCONNECTED FAILED STOPPING VALIDATING CORE_EVENT NETWORK_CHANGED HTTPS_CHECK HTTPS_TIMEOUT HTTPS_DNS_ERROR HTTPS_TLS_ERROR HTTPS_HTTP_ERROR HTTPS_IO_ERROR NO_NETWORK PRIMARY_FAILED INCIDENT_CREATED RECOVERED OBSERVATION_INTERRUPTED BYPASS_APPLIED BYPASS_REJECTED REPORT_QUEUED REPORT_ACCEPTED REPORT_RETRY REPORT_AUTH_REQUIRED REPORT_EXPIRED".split())
CODES = frozenset("OK TIMEOUT DNS_ERROR TLS_ERROR HTTP_ERROR IO_ERROR NO_NETWORK CORE_ERROR CONFIG_REJECTED BYPASS_CONFLICT CANCELLED PRIMARY SECONDARY AUTH_REQUIRED UNKNOWN".split())
NETWORKS = Literal["WIFI", "CELLULAR", "ETHERNET", "OTHER", "NONE", "UNKNOWN"]
REASONS = Literal["TIMEOUT", "DNS_ERROR", "TLS_ERROR", "HTTP_ERROR", "IO_ERROR", "NO_NETWORK"]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Event(StrictModel):
    time_ms: int = Field(ge=0, le=253402289999000)
    stage: str = Field(max_length=40)
    code: str = Field(max_length=32)
    duration_ms: int | None = Field(default=None, ge=0, le=86400000)


class Incident(StrictModel):
    schema_version: Literal[1]
    incident_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    created_at_ms: int = Field(ge=0, le=253402289999000)
    started_at_ms: int = Field(ge=0, le=253402289999000)
    app_version: str = Field(pattern=r"^\d{1,4}\.\d{1,4}\.\d{1,4}\.\d{1,4}$")
    core_version: str = Field(pattern=r"^[0-9][0-9.a-z-]{0,31}$")
    android_version: str = Field(pattern=r"^[0-9][0-9.]{0,19}$")
    server_id: Literal["primary", "imported", "unknown"]
    network: NETWORKS
    vpn_state: Literal["RUNNING", "STOPPED"]
    last_ping_ms: int | None = Field(default=None, ge=0, le=3600000)
    reason: REASONS
    events: list[Event] = Field(min_length=1, max_length=80)


class Probe(StrictModel):
    time_ms: int = Field(ge=0, le=253402289999000)
    route: Literal["DIRECT", "PROFILE"]
    target: Literal["GOOGLE", "CLOUDFLARE", "VPN_SERVER"]
    phase: Literal["DNS", "TCP", "TLS", "HTTPS"]
    code: Literal["OK", "DNS_ERROR", "DNS_RCODE_ERROR", "TIMEOUT", "TLS_ERROR", "HTTP_ERROR", "IO_ERROR", "CONNECTION_REFUSED", "CONNECT_ERROR", "NO_NETWORK", "DISABLED", "INTERRUPTED", "UNSUPPORTED_PROFILE", "DEADLINE"]
    duration_ms: int = Field(ge=0, le=86400000)
    cache_possible: bool
    dns_rcode: int | None = Field(default=None, ge=0, le=15)


class CoreError(StrictModel):
    time_ms: int = Field(ge=0, le=253402289999000)
    category: Literal["DNS_UPSTREAM_ERROR", "TLS_ERROR", "CONNECTION_REFUSED", "CONNECT_TIMEOUT", "UNCLASSIFIED"]


class IncidentV2(Incident):
    connection_id: Literal["primary", "reserve"] | None = None
    reason: REASONS | Literal["UNKNOWN"]
    schema_version: Literal[2]
    launch: Literal["AUTOMATIC", "MANUAL"]
    failed_rounds: Literal[0, 3]
    diagnostic_state: Literal["COMPLETE", "PARTIAL", "INTERRUPTED", "RATE_LIMITED", "BUSY"]
    diagnostic_finished_at_ms: int = Field(ge=0, le=253402289999000)
    probes: list[Probe] = Field(max_length=24)
    core_errors: list[CoreError] = Field(max_length=80)
    assessment: Literal["UNDETERMINED", "CONTROL_REACHABLE_DURING_TEST", "PROFILE_DNS_PATH", "PROFILE_PATH"]

    @model_validator(mode="after")
    def validate_connection(self) -> IncidentV2:
        if self.server_id != "primary" and self.connection_id is not None:
            raise ValueError("Managed connection requires managed server")
        return self


class Recovery(StrictModel):
    recovered_at_ms: int = Field(ge=0, le=253402289999000)
    duration_ms: int | None = Field(default=None, ge=0, le=RETENTION * 1000)
    observation_interrupted: bool


def report_date(value: int) -> datetime:
    # Arithmetic is portable: Windows CRT rejects some valid far-future timestamps.
    return (datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=value)).astimezone(GMT3)


def stamp(value: int) -> str:
    return report_date(value).strftime("%Y-%m-%d %H:%M:%S GMT+03:00")


def report_text(data: dict, display_name: str) -> str:
    # The display name comes from server configuration, never from uploaded arbitrary text.
    name = " ".join(display_name.split())[:80]
    lines = ["Family VPN diagnostic report", "", f"Date: {stamp(data['created_at_ms'])}",
             f"Incident: {data['incident_id']}", f"App: {data['app_version']}",
             f"Core: {data['core_version']}", f"Android: {data['android_version']}",
             f"Profile: {name}", f"Server: {data['server_id']}", f"Network: {data['network']}",
             f"VPN service: {data['vpn_state']}", f"HTTPS result: {data['reason']}",
             f"Last successful ping: {data['last_ping_ms'] if data['last_ping_ms'] is not None else 'unknown'} ms",
             f"Failed rounds: {data.get('failed_rounds', 3)}", "Probe routing follows the profile, including bypass rules."]
    if data["schema_version"] == 2:
        lines += [f"Connection: {data.get('connection_id') or ('primary' if data['server_id'] == 'primary' else 'unmanaged')}",
                  f"Diagnostic state: {data['diagnostic_state']}",
                  "Profile traversal does not prove proxy traversal.",
                  "Confirmed: individual observations below.",
                  f"Hypothesis / localized path: {data['assessment']}",
                  "Next check: compare failed phases with contemporaneous VPS evidence."]
        explanation = {
            "PROFILE_DNS_PATH": "Прямой HTTPS работает хотя бы для одного контрольного адреса. DNS обоих контрольных адресов через профиль не прошёл; проверенный TCP-порт VPN-сервера доступен. Проверить DNS ядра, доступность его DNS-сервера и историю VPS. Причина недоступности DNS пока не установлена.",
            "PROFILE_PATH": "Прямой HTTPS работает хотя бы для одного контрольного адреса, но оба HTTPS-запроса через профиль не прошли. Проверить неудачные этапы DNS/TCP/TLS и состояние VPS в это время. Блокировка оператором не доказана.",
            "CONTROL_REACHABLE_DURING_TEST": "На каждом пути доступен хотя бы один контрольный адрес. Сбой мог пройти до диагностики; обход доменов также может дать прямой маршрут. Работа VPN-прокси этим не доказана.",
            "UNDETERMINED": "Недостаточно сопоставимых результатов. Проверить пропущенные и неудачные этапы; при смене сети повторить диагностику. Первопричина не установлена.",
        }
        lines.append(explanation[data["assessment"]])
        lines.append("Empty core categories may mean unavailable logs, not absence of errors.")
        for probe in data["probes"]:
            lines.append(f"{stamp(probe['time_ms'])} {probe['route']} {probe['target']} {probe['phase']} {probe['code']} {probe['duration_ms']} ms cache_possible={probe['cache_possible']} dns_rcode={probe.get('dns_rcode')}")
        for error in data["core_errors"]:
            lines.append(f"{stamp(error['time_ms'])} CORE {error['category']}")
    lines += ["", "----- LOG -----"]
    for event in data["events"]:
        duration = f" {event['duration_ms']} ms" if event.get("duration_ms") is not None else ""
        lines.append(f"{stamp(event['time_ms'])} {event['stage']} {event['code']}{duration}")
    return "\n".join(lines) + "\n"


def api_error(status: int, code: str) -> HTTPException:
    return HTTPException(status, detail={"code": code}, headers={"Cache-Control": "no-store"})


class DiagnosticStore:
    def __init__(self, path: Path):
        self.path = path
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS client_diagnostic_incidents (
                    username TEXT NOT NULL, id TEXT NOT NULL, payload TEXT NOT NULL,
                    received_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, recovery TEXT,
                    PRIMARY KEY(username,id));
                CREATE TABLE IF NOT EXISTS client_diagnostic_deliveries (
                    username TEXT NOT NULL, incident_id TEXT NOT NULL, chat_id INTEGER NOT NULL,
                    kind TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                    next_at INTEGER NOT NULL DEFAULT 0, lease_until INTEGER NOT NULL DEFAULT 0,
                    sent_at INTEGER, message_id INTEGER,
                    PRIMARY KEY(username,incident_id,chat_id,kind));
                CREATE TABLE IF NOT EXISTS client_diagnostic_context (username TEXT NOT NULL, incident_id TEXT NOT NULL, context TEXT NOT NULL, PRIMARY KEY(username,incident_id));
                CREATE INDEX IF NOT EXISTS diagnostic_due ON client_diagnostic_deliveries(next_at,sent_at);
            """)
            diagnostic_health.initialize(db)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def accept(self, username: str, data: dict, admins: frozenset[int]) -> bool:
        now = int(time.time())
        payload = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.clean(db, now)
            previous = db.execute("SELECT payload FROM client_diagnostic_incidents WHERE username=? AND id=?", (username, data["incident_id"])).fetchone()
            if previous:
                if previous["payload"] != payload:
                    raise api_error(409, "INCIDENT_CONFLICT")
                return False
            count = db.execute("SELECT count(*) FROM client_diagnostic_incidents WHERE username=? AND received_at>?", (username, now - 3600)).fetchone()[0]
            if count >= 6:
                error = api_error(429, "RATE_LIMITED")
                error.headers["Retry-After"] = "3600"
                raise error
            db.execute("INSERT INTO client_diagnostic_incidents VALUES (?,?,?,?,?,NULL)", (username, data["incident_id"], payload, now, now + RETENTION))
            evidence = diagnostic_health.context(db, data)
            db.execute("INSERT INTO client_diagnostic_context VALUES (?,?,?)", (username, data["incident_id"], json.dumps(evidence)))
            for chat in admins:
                db.execute("INSERT INTO client_diagnostic_deliveries(username,incident_id,chat_id,kind) VALUES (?,?,?,'incident')", (username, data["incident_id"], chat))
        return True

    def recover(self, username: str, incident_id: str, recovery: dict) -> None:
        payload = json.dumps(recovery, sort_keys=True, separators=(",", ":"))
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT payload,recovery FROM client_diagnostic_incidents WHERE username=? AND id=? AND expires_at>?", (username, incident_id, int(time.time()))).fetchone()
            if not row:
                raise api_error(404, "INCIDENT_NOT_FOUND")
            original = json.loads(row["payload"])
            if original.get("launch") == "MANUAL":
                raise api_error(422, "INVALID_REPORT")
            if recovery["recovered_at_ms"] < original["started_at_ms"]:
                raise api_error(422, "INVALID_REPORT")
            if row["recovery"] and row["recovery"] != payload:
                raise api_error(409, "INCIDENT_CONFLICT")
            db.execute("UPDATE client_diagnostic_incidents SET recovery=? WHERE username=? AND id=?", (payload, username, incident_id))
            db.execute("INSERT OR IGNORE INTO client_diagnostic_deliveries(username,incident_id,chat_id,kind) SELECT username,incident_id,chat_id,'recovery' FROM client_diagnostic_deliveries WHERE username=? AND incident_id=? AND kind='incident'", (username, incident_id))

    @staticmethod
    def clean(db: sqlite3.Connection, now: int) -> None:
        db.execute("DELETE FROM diagnostic_health_history WHERE time_ms<?", ((now - RETENTION) * 1000,))
        db.execute("DELETE FROM client_diagnostic_deliveries WHERE EXISTS (SELECT 1 FROM client_diagnostic_incidents i WHERE i.username=client_diagnostic_deliveries.username AND i.id=client_diagnostic_deliveries.incident_id AND i.expires_at<=?)", (now,))
        db.execute("DELETE FROM client_diagnostic_context WHERE EXISTS (SELECT 1 FROM client_diagnostic_incidents i WHERE i.username=client_diagnostic_context.username AND i.id=client_diagnostic_context.incident_id AND i.expires_at<=?)", (now,))
        db.execute("DELETE FROM client_diagnostic_incidents WHERE expires_at<=?", (now,))

    def claim(self, admins: frozenset[int]) -> dict | None:
        now = int(time.time())
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.clean(db, now)
            for row in db.execute("SELECT DISTINCT chat_id FROM client_diagnostic_deliveries WHERE sent_at IS NULL").fetchall():
                if row[0] not in admins:
                    db.execute("DELETE FROM client_diagnostic_deliveries WHERE chat_id=? AND sent_at IS NULL", (row[0],))
            row = db.execute("""SELECT d.*,i.payload,i.recovery,i.received_at FROM client_diagnostic_deliveries d
                JOIN client_diagnostic_incidents i ON i.username=d.username AND i.id=d.incident_id
                WHERE d.sent_at IS NULL AND d.next_at<=? AND d.lease_until<=?
                AND (d.kind='incident' OR EXISTS (SELECT 1 FROM client_diagnostic_deliveries p
                    WHERE p.username=d.username AND p.incident_id=d.incident_id AND p.chat_id=d.chat_id AND p.kind='incident' AND p.sent_at IS NOT NULL))
                ORDER BY i.received_at,d.kind LIMIT 1""", (now, now)).fetchone()
            if not row:
                return None
            db.execute("UPDATE client_diagnostic_deliveries SET lease_until=? WHERE username=? AND incident_id=? AND chat_id=? AND kind=?", (now + 120, row["username"], row["incident_id"], row["chat_id"], row["kind"]))
            return dict(row)

    def purge_expired(self) -> None:
        with self.connect() as db:
            self.clean(db, int(time.time()))

    def complete(self, row: dict, message_id: int | None, retry_after: int = 0) -> None:
        now = int(time.time())
        delay = max(retry_after, (60, 300, 900, 3600)[min(row["attempts"], 3)])
        with self.connect() as db:
            db.execute("UPDATE client_diagnostic_deliveries SET lease_until=0,attempts=attempts+1,next_at=?,sent_at=?,message_id=? WHERE username=? AND incident_id=? AND chat_id=? AND kind=?", (now + delay, now if message_id is not None else None, message_id, row["username"], row["incident_id"], row["chat_id"], row["kind"]))


def server_evidence_text(store: DiagnosticStore, username: str, incident_id: str) -> str:
    with store.connect() as db:
        row = db.execute("SELECT context FROM client_diagnostic_context WHERE username=? AND incident_id=?", (username, incident_id)).fetchone()
    value = json.loads(row[0]) if row else {"status": "NO_HISTORY", "snapshots": []}
    lines = ["", "----- VPS EVIDENCE -----", value["status"],
             "Clock correlation uses unverified client timestamps. Local port success does not prove client reachability."]
    if "connection_id" in value:
        lines.append(f"Connection: {value['connection_id']}; connection history: {value['connection_history_status']}")
    for snapshot in value["snapshots"]:
        lines.append(stamp(snapshot["time_ms"]) + " " + json.dumps(snapshot["checks"], ensure_ascii=False))
    return "\n".join(lines) + "\n"


async def deliver_pending(store: DiagnosticStore, bot: Bot, config: AppConfig) -> None:
    for _ in range(20):
        row = await asyncio.to_thread(store.claim, config.telegram.admin_chat_ids)
        if not row:
            return
        data = json.loads(row["payload"])
        user = config.users.get(row["username"])
        if user is None:
            # Deleted accounts must not cause their queued diagnostics to be disclosed.
            await asyncio.to_thread(store.complete, row, 0)
            continue
        name = " ".join(user.display_name.split())[:80]
        try:
            if row["kind"] == "incident":
                filename = "familyvpn_timeout_" + report_date(data["created_at_ms"]).strftime("%Y-%m-%d_%H-%M-%S") + "_" + data["incident_id"][:8] + ".txt"
                caption = f"Family VPN — {'диагностика' if data.get('launch') == 'MANUAL' else 'сбой HTTPS'}\nПользователь: {name}\nВремя события: {stamp(data['created_at_ms'])}\nСервер: {data['server_id']}\nПричина: {data['reason']}\nНеудачных проверок: {data.get('failed_rounds', 3)}\nИнцидент: {data['incident_id']}\nПолучен сервером: {stamp(row['received_at'] * 1000)}\nОтправка: {stamp(int(time.time() * 1000))}"
                if row["recovery"]:
                    caption += "\nСвязь восстановилась до отправки отчёта."
                message = await bot.send_document(chat_id=row["chat_id"], document=io.BytesIO((report_text(data, name) + server_evidence_text(store, row["username"], data["incident_id"])).encode()), filename=filename, caption=caption)
            else:
                recovery = json.loads(row["recovery"])
                duration = "не определена (наблюдение прерывалось)" if recovery["observation_interrupted"] or recovery["duration_ms"] is None else f"{recovery['duration_ms'] // 1000} с"
                message = await bot.send_message(chat_id=row["chat_id"], text=f"🟢 Family VPN — связь восстановилась\nПользователь: {name}\nВремя: {stamp(recovery['recovered_at_ms'])}\nДлительность сбоя: {duration}\nИнцидент: {data['incident_id']}")
            await asyncio.to_thread(store.complete, row, message.message_id)
        except Exception as error:
            # Do not log exception bodies or request URLs containing the bot token.
            logger.warning("Diagnostic delivery failed: %s", type(error).__name__)
            delay = getattr(error, "retry_after", 0)
            if isinstance(delay, timedelta):
                delay = delay.total_seconds()
            await asyncio.to_thread(store.complete, row, None, int(delay or 0))


async def diagnostic_worker(config: AppConfig, bot: Bot | None) -> None:
    while True:
        try:
            store = await asyncio.to_thread(DiagnosticStore, config.telegram.db_path)
            if bot is None:
                await asyncio.to_thread(store.purge_expired)
            else:
                await deliver_pending(store, bot, config)
        except Exception as error:
            logger.warning("Diagnostic outbox unavailable: %s", type(error).__name__)
        await asyncio.sleep(15)


def create_diagnostics_router(get_config: Callable[[], AppConfig]) -> APIRouter:
    router = APIRouter(prefix="/portal/api/client/v1/diagnostics")

    def account(request: Request, config: AppConfig = Depends(get_config)) -> str:
        if request.url.scheme != "https":
            raise api_error(403, "HTTPS_REQUIRED")
        authorization = request.headers.get("Authorization", "")
        if not authorization.startswith("Bearer "):
            raise api_error(401, "AUTH_REQUIRED")
        try:
            username = ClientSessionStore(config.telegram.db_path).username_for_access(authorization[7:])
        except SessionError:
            raise api_error(401, "AUTH_REQUIRED") from None
        except sqlite3.Error:
            raise api_error(503, "DIAGNOSTICS_UNAVAILABLE") from None
        if username not in config.users:
            raise api_error(401, "AUTH_REQUIRED")
        return username

    async def body(request: Request, model: type[StrictModel]) -> dict:
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 128 * 1024:
                raise api_error(413, "REPORT_TOO_LARGE")
        try:
            chosen = IncidentV2 if model is Incident and json.loads(raw).get("schema_version") == 2 else model
            data = chosen.model_validate_json(raw).model_dump()
            # Не меняем canonical payload старых schema 2 при повторной доставке.
            if data.get("connection_id") is None:
                data.pop("connection_id", None)
            return data
        except (ValidationError, ValueError, TypeError, AttributeError):
            # Pydantic's default error body can echo the submitted secret; return codes only.
            raise api_error(422, "INVALID_REPORT") from None

    @router.post("/incidents", status_code=202)
    async def incident(request: Request, response: Response, username: str = Depends(account), config: AppConfig = Depends(get_config)) -> dict:
        data = await body(request, Incident)
        if data.get("schema_version") == 2 and (data["failed_rounds"] != (0 if data["launch"] == "MANUAL" else 3) or data["diagnostic_finished_at_ms"] < data["created_at_ms"]):
            raise api_error(422, "INVALID_REPORT")
        if data["started_at_ms"] > data["created_at_ms"] or any(e["stage"] not in EVENTS or e["code"] not in CODES for e in data["events"]):
            raise api_error(422, "INVALID_REPORT")
        if len(report_text(data, config.users[username].display_name).encode()) > 64 * 1024:
            raise api_error(413, "REPORT_TOO_LARGE")
        try:
            store = await asyncio.to_thread(DiagnosticStore, config.telegram.db_path)
            await asyncio.to_thread(store.accept, username, data, config.telegram.admin_chat_ids)
        except sqlite3.Error:
            raise api_error(503, "DIAGNOSTICS_UNAVAILABLE") from None
        response.headers["Cache-Control"] = "no-store"
        return {"incident_id": data["incident_id"], "status": "accepted"}

    @router.get("/incidents/{incident_id}")
    async def read_incident(incident_id: str, response: Response, username: str = Depends(account), config: AppConfig = Depends(get_config)) -> dict:
        def read() -> dict:
            store = DiagnosticStore(config.telegram.db_path)
            with store.connect() as db:
                row = db.execute("SELECT payload FROM client_diagnostic_incidents WHERE username=? AND id=? AND expires_at>?", (username, incident_id, int(time.time()))).fetchone()
                if not row:
                    raise api_error(404, "INCIDENT_NOT_FOUND")
                evidence = db.execute("SELECT context FROM client_diagnostic_context WHERE username=? AND incident_id=?", (username, incident_id)).fetchone()
                return {"incident_id": incident_id, "server_context": json.loads(evidence[0]) if evidence else {"status": "NO_HISTORY", "snapshots": []}}
        response.headers["Cache-Control"] = "no-store"
        return await asyncio.to_thread(read)

    @router.post("/incidents/{incident_id}/recovery", status_code=202)
    async def recovery(incident_id: str, request: Request, response: Response, username: str = Depends(account), config: AppConfig = Depends(get_config)) -> dict:
        if len(incident_id) != 32 or any(c not in "0123456789abcdef" for c in incident_id):
            raise api_error(422, "INVALID_REPORT")
        data = await body(request, Recovery)
        if data["observation_interrupted"] and data["duration_ms"] is not None:
            raise api_error(422, "INVALID_REPORT")
        try:
            store = await asyncio.to_thread(DiagnosticStore, config.telegram.db_path)
            await asyncio.to_thread(store.recover, username, incident_id, data)
        except sqlite3.Error:
            raise api_error(503, "DIAGNOSTICS_UNAVAILABLE") from None
        response.headers["Cache-Control"] = "no-store"
        return {"incident_id": incident_id, "status": "accepted"}

    return router
