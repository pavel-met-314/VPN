"""Общие права аккаунта и роли подключений без выдачи credentials."""
from __future__ import annotations

from dataclasses import dataclass
import sqlite3
import time
from urllib.parse import parse_qs, urlsplit

from app.config import AppConfig, ManagedConnection, PortalUser
from app.telegram_store import TelegramStore
from app.quota_service import QuotaService, QuotaView
from app.xui_db import ClientLink, ClientTraffic, XuiDatabase


@dataclass(frozen=True)
class ConnectionState:
    connection_id: str
    node_id: str
    inbound_remark: str
    status: str


@dataclass(frozen=True)
class AccountAccess:
    traffic: ClientTraffic
    paid: bool
    allowed: bool
    reason: str | None
    quota: QuotaView | None = None


class AccountStateUnavailable(LookupError):
    """Temporary read/apply uncertainty, never an authorization revocation."""


@dataclass(frozen=True)
class ConnectionEntry:
    state: ConnectionState
    client: ClientLink | None


class ConnectionService:
    def __init__(self, config: AppConfig, store: TelegramStore, xui: XuiDatabase,
                 *, quota_service: QuotaService | None = None,
                 quota_accounts: frozenset[str] | None = None) -> None:
        if quota_accounts is not None and (
            not isinstance(quota_accounts, frozenset)
            or any(not isinstance(account, str) or not account for account in quota_accounts)
            or quota_service is None
        ):
            raise ValueError("EXPLICIT_QUOTA_SERVICE_REQUIRED")
        self.config = config
        self.store = store
        self.xui = xui
        self.quota_service = quota_service
        self.quota_accounts = quota_accounts

    def access(self, user: PortalUser) -> AccountAccess:
        traffic = self.xui.get_client_traffic(user.client_email)
        if traffic is None:
            raise AccountStateUnavailable("Account state unavailable")
        paid = self.store.get_requires_payment(user.username)
        if self.quota_service is not None and (
            self.quota_accounts is None or user.username in self.quota_accounts
        ):
            view = self.quota_service.access(
                user.username, traffic=traffic, requires_payment=paid,
                now_ms=int(time.time() * 1000),
            )
            if view.status == "unknown":
                raise AccountStateUnavailable("Account state unavailable")
            mapping = (("disabled", "disabled"), ("manual", "disabled"),
                       ("quota", "quota_exhausted"), ("expiry", "expired"),
                       ("billing", "unpaid"), ("stale", "accounting_stale"))
            reason = next((target for source, target in mapping
                           if source in view.reasons), None)
            return AccountAccess(traffic, paid, view.allowed, reason, view.quota)
        reason = ("disabled" if not traffic.enable else
                  "quota_exhausted" if traffic.is_depleted else
                  "expired" if traffic.is_expired else
                  "unpaid" if paid and traffic.expiry_time <= 0 else None)
        return AccountAccess(traffic, paid, reason is None, reason)

    def states(self, user: PortalUser) -> tuple[ConnectionState, ...]:
        specs = self.config.connections or (ManagedConnection("primary"),)
        result = []
        for spec in specs:
            remark = (user.inbound_remark or spec.inbound_remark or self.config.inbound_remark
                      if spec.connection_id == "primary" else spec.inbound_remark)
            if not remark:
                raise ValueError("Missing connection inbound")
            try:
                matches = self.xui.get_client_binding(user.client_email, remark)
            except (LookupError, ValueError, OSError, sqlite3.Error):
                matches = None
            status = ("unavailable" if matches is None else "disabled" if not matches else
                      "available" if len(matches) == 1 and matches[0].inbound_enabled and
                      matches[0].client.get("enable") is not False else "disabled")
            result.append(ConnectionState(spec.connection_id, spec.node_id, remark, status))
        return tuple(result)

    def catalog(self, user: PortalUser) -> tuple[ConnectionEntry, ...]:
        """Персональные ссылки: неисправный вариант не скрывает остальные."""
        result = []
        for state in self.states(user):
            client = None
            if state.status == "available":
                try:
                    client = self.xui.get_client_link(
                        inbound_remark=state.inbound_remark,
                        client_email=user.client_email,
                        public_address=self.config.public_address,
                    )
                    link = urlsplit(client.vless_link)
                    fields = parse_qs(link.query)
                    if (link.scheme != "vless" or not link.hostname or not link.port
                            or not link.username or fields.get("security") != ["reality"]
                            or fields.get("type") != ["tcp"] or not fields.get("pbk")
                            or not fields.get("sni")):
                        raise ValueError("Unsupported connection profile")
                except (LookupError, ValueError, TypeError, OSError, sqlite3.Error):
                    client = None
                    state = ConnectionState(state.connection_id, state.node_id,
                                            state.inbound_remark, "unavailable")
            result.append(ConnectionEntry(state, client))
        return tuple(result)
