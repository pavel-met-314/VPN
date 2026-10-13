from __future__ import annotations

import hashlib
import hmac
import json
import logging
import sqlite3
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from app.auth import hash_password, verify_password
from app.client_sessions import ACCESS_TTL, REFRESH_TTL, ClientSessionStore, SessionError
from app.config import AppConfig, PortalUser
from app.connections import ConnectionService
from app.quota_composition import _connection_quota_kwargs
from app.telegram_store import TelegramStore
from app.xui_db import ClientLink, ClientTraffic, XuiDatabase

logger = logging.getLogger(__name__)
_DUMMY_HASH = hash_password("not-a-real-account")
_attempts: dict[str, deque[float]] = defaultdict(deque)
_attempt_lock = threading.Lock()


class LoginBody(BaseModel):
    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=1024)
    device_name: str = Field(min_length=1, max_length=100)


class RefreshBody(BaseModel):
    refresh_token: str = Field(min_length=40, max_length=200)


class SafeRefreshBody(RefreshBody):
    refresh_request_id: str = Field(pattern=r"^[a-f0-9]{32}$", min_length=32, max_length=32)

    model_config = ConfigDict(extra="forbid", strict=True)


def _error(status_code: int, code: str) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"code": code},
        headers={"Cache-Control": "no-store"},
    )


def _check_login_limit(ip: str, username: str) -> None:
    now = time.monotonic()
    with _attempt_lock:
        for key in (f"ip:{ip}", f"user:{username}"):
            window = _attempts[key]
            while window and now - window[0] >= 900:
                window.popleft()
            if len(window) >= 5:
                raise _error(429, "RATE_LIMITED")


def _record_login_failure(ip: str, username: str) -> None:
    now = time.monotonic()
    with _attempt_lock:
        _attempts[f"ip:{ip}"].append(now)
        _attempts[f"user:{username}"].append(now)


def _bearer(authorization: str | None) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise _error(401, "AUTH_REQUIRED")
    return authorization[7:]


def _require_https(request: Request) -> None:
    if request.url.scheme != "https":
        raise _error(403, "HTTPS_REQUIRED")


def _tokens(access: str, refresh: str) -> dict[str, str | int]:
    return {
        "access_token": access,
        "expires_in": ACCESS_TTL,
        "refresh_token": refresh,
        "refresh_expires_in": REFRESH_TTL,
    }


def _profile_id(config: AppConfig, user: PortalUser, connection_id: str = "primary") -> str:
    identity = (f"profile-v1:{user.username}" if connection_id == "primary" else
                f"profile-connection-v1:{connection_id}:{user.username}")
    return hmac.new(config.session_secret.encode(), identity.encode(), hashlib.sha256).hexdigest()[:32]


def _profile_payload(config: AppConfig, user: PortalUser, client: ClientLink, traffic: ClientTraffic,
                     connection_id: str = "primary", node_id: str = "primary") -> dict:
    link = urlsplit(client.vless_link)
    params = parse_qs(link.query, keep_blank_values=True)

    def field(name: str, default: str = "") -> str:
        return params.get(name, [default])[0]

    if (
        link.scheme != "vless" or not link.hostname or not link.port
        or not link.username or field("security") != "reality"
        or field("type") != "tcp" or not field("pbk") or not field("sni")
    ):
        raise ValueError("Unsupported client profile")
    profile_id = _profile_id(config, user, connection_id)
    return {
        "schema_version": 1,
        "profile_id": profile_id,
        "server_id": node_id,
        "display_name": user.display_name,
        "expires_at_ms": max(0, traffic.expiry_time),
        "endpoint": {"address": link.hostname, "port": link.port},
        "vless": {
            "uuid": link.username,
            "encryption": field("encryption", "none"),
            "flow": field("flow") or None,
        },
        "reality": {
            "server_name": field("sni"),
            "public_key": field("pbk"),
            "short_id": field("sid"),
            "fingerprint": field("fp", "chrome"),
            "spider_x": field("spx") or None,
        },
        "policy": {"routing": "full_tunnel", "dns": "remote"},
    }


def _profile_set(config: AppConfig, user: PortalUser, *, primary_only: bool = False) -> dict:
    try:
        service = ConnectionService(config, TelegramStore(config.telegram.db_path),
                                    XuiDatabase(config.xui_db_path), **_connection_quota_kwargs(config))
        access = service.access(user)
        if not access.allowed:
            raise _error(403, "VPN_ACCESS_DENIED")
        entries = service.catalog(user)
        connections = []
        for entry in entries:
            state = entry.state
            if primary_only and state.connection_id != "primary":
                continue
            status, profile = state.status, None
            if entry.client is not None:
                try:
                    profile = _profile_payload(config, user, entry.client, access.traffic,
                                               state.connection_id, state.node_id)
                except (ValueError, TypeError):
                    status = "unavailable"
            connections.append({
                "connection_id": state.connection_id,
                "display_name": "Основное" if state.connection_id == "primary" else "Резервное",
                "node_id": state.node_id, "status": status, "profile": profile,
            })
        if not any(c["status"] == "available" for c in connections) and any(
            c["status"] == "unavailable" for c in connections
        ):
            raise _error(503, "PROFILE_UNAVAILABLE")
        return {"schema_version": 1, "profile_set_id": _profile_id(config, user),
                "default_connection_id": "primary", "connections": connections}
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("Client profiles unavailable: %s", type(exc).__name__)
        raise _error(503, "PROFILE_UNAVAILABLE") from None


def _profile(config: AppConfig, user: PortalUser) -> dict:
    result = _profile_set(config, user, primary_only=True)
    primary = next(c for c in result["connections"] if c["connection_id"] == "primary")
    if primary["status"] == "disabled":
        raise _error(403, "VPN_ACCESS_DENIED")
    if primary["profile"] is None:
        raise _error(503, "PROFILE_UNAVAILABLE")
    return primary["profile"]


def create_client_router(get_config: Callable[[], AppConfig]) -> APIRouter:
    router = APIRouter(
        prefix="/portal/api/client/v1", dependencies=[Depends(_require_https)]
    )

    @router.post("/sessions")
    def login(
        body: LoginBody,
        request: Request,
        response: Response,
        config: AppConfig = Depends(get_config),
    ) -> dict:
        response.headers["Cache-Control"] = "no-store"
        username = body.username.strip()
        ip = request.client.host if request.client else "unknown"
        _check_login_limit(ip, username)
        user = config.users.get(username)
        if not verify_password(body.password, user.password_hash if user else _DUMMY_HASH):
            _record_login_failure(ip, username)
            raise _error(401, "INVALID_CREDENTIALS")
        try:
            access, refresh = ClientSessionStore(config.telegram.db_path).create(
                username, body.device_name.strip()
            )
        except sqlite3.Error as exc:
            logger.warning("Client session store unavailable: %s", type(exc).__name__)
            raise _error(503, "PROFILE_UNAVAILABLE") from None
        return _tokens(access, refresh)

    @router.post("/sessions/refresh")
    def refresh(
        body: RefreshBody,
        response: Response,
        config: AppConfig = Depends(get_config),
    ) -> dict:
        response.headers["Cache-Control"] = "no-store"
        try:
            access, refresh_token = ClientSessionStore(config.telegram.db_path).refresh(
                body.refresh_token
            )
        except SessionError:
            raise _error(401, "AUTH_REQUIRED") from None
        except sqlite3.Error as exc:
            logger.warning("Client session store unavailable: %s", type(exc).__name__)
            raise _error(503, "PROFILE_UNAVAILABLE") from None
        return _tokens(access, refresh_token)

    @router.post("/sessions/refresh-safe")
    async def refresh_safe(
        request: Request,
        response: Response,
        config: AppConfig = Depends(get_config),
    ) -> dict:
        response.headers["Cache-Control"] = "no-store"
        # Стандартный 422 отражает input; здесь токены никогда не попадают в ошибку.
        raw = await request.body()
        try:
            if len(raw) > 4096:
                raise ValueError("Body too large")
            body = SafeRefreshBody.model_validate(json.loads(raw))
        except (ValueError, UnicodeError):
            raise _error(422, "INVALID_REFRESH_REQUEST") from None
        try:
            def rotate() -> tuple[str, str, int, int]:
                return ClientSessionStore(
                    config.telegram.db_path, config.session_secret,
                ).refresh_result(body.refresh_token, body.refresh_request_id)

            access, refresh_token, access_ttl, refresh_ttl = await run_in_threadpool(rotate)
        except SessionError:
            raise _error(401, "AUTH_REQUIRED") from None
        except sqlite3.Error as exc:
            logger.warning("Client session store unavailable: %s", type(exc).__name__)
            raise _error(503, "PROFILE_UNAVAILABLE") from None
        return {
            "access_token": access, "refresh_token": refresh_token,
            "expires_in": access_ttl, "refresh_expires_in": refresh_ttl,
            "refresh_request_id": body.refresh_request_id,
        }

    @router.delete("/sessions/current", status_code=204)
    def logout(
        authorization: str | None = Header(default=None),
        config: AppConfig = Depends(get_config),
    ) -> Response:
        token = _bearer(authorization)
        ClientSessionStore(config.telegram.db_path).revoke(token)
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    @router.get("/profiles")
    @router.get("/profile")
    def get_profile(
        request: Request,
        response: Response,
        authorization: str | None = Header(default=None),
        config: AppConfig = Depends(get_config),
    ) -> dict:
        response.headers["Cache-Control"] = "no-store"
        try:
            username = ClientSessionStore(config.telegram.db_path).username_for_access(
                _bearer(authorization)
            )
        except SessionError:
            raise _error(401, "AUTH_REQUIRED") from None
        except sqlite3.Error as exc:
            logger.warning("Client session store unavailable: %s", type(exc).__name__)
            raise _error(503, "PROFILE_UNAVAILABLE") from None
        user = config.users.get(username)
        if user is None:
            raise _error(401, "AUTH_REQUIRED")
        return (_profile_set(config, user) if request.url.path.endswith("/profiles")
                else _profile(config, user))

    return router
