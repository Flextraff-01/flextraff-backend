"""
FlexTraff ATCS backend.

FastAPI app wiring: routers, lifespan (startup/shutdown), middleware, health
and the authenticated WebSocket log stream.
"""

import logging
import secrets
import time
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.admin_api import router as admin_router
from app.api.control_api import router as controls_router
from app.api.data_api import router as data_router
from app.api.traffic_api import legacy_router
from app.api.traffic_api import router as traffic_router
from app.api.two_factor_api import router as two_factor_router
from app.api.user_api import router as user_router
from app.core.logging_setup import configure_logging, request_id_var
from app.core.permissions import accessible_junction_ids
from app.services.database_service import get_db_service
from app.services.mqtt_handler import (
    MAINTENANCE_INTERVAL_SECS,
    WATCHDOG_INTERVAL_SECS,
    TaskSupervisor,
    get_edge_link,
    maintenance_once,
)
from app.services.token_service import TokenType, decode_token
from app.services.user_management_service import get_user_service
from app.websocket.ws_broadcast import manager
from config import Settings, settings

configure_logging(settings.LOG_LEVEL, settings.LOG_FORMAT)
logger = logging.getLogger("flextraff")

STARTED_AT = time.time()
supervisor = TaskSupervisor()


def _init_sentry() -> None:
    if not settings.SENTRY_DSN:
        return
    try:
        import sentry_sdk

        sentry_sdk.init(dsn=settings.SENTRY_DSN, environment=settings.APP_ENV,
                        release=settings.APP_VERSION, send_default_pii=False, traces_sample_rate=0.05)
        logger.info("Sentry error tracking enabled")
    except ImportError:
        logger.warning("SENTRY_DSN is set but sentry-sdk is not installed")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown (A13: replaces deprecated on_event, no sleep() hacks)."""
    Settings.validate()  # refuse to start with unsafe config (S5, B11)
    _init_sentry()
    dbs = get_db_service()
    health = await dbs.health_check()
    if not health["database_connected"]:
        logger.error("Database not reachable at startup: %s", health.get("error"))
    await dbs.log_event(f"Backend {settings.APP_VERSION} starting ({settings.APP_ENV})", component="startup")

    link = get_edge_link() if settings.MQTT_ENABLED else None
    if link:
        try:
            await link.start()  # gmqtt reconnects on its own if the broker is down
        except Exception:
            logger.exception("MQTT connection failed at startup; will keep retrying")
        supervisor.every("watchdog", WATCHDOG_INTERVAL_SECS, link.watchdog_once)
    supervisor.every("maintenance", MAINTENANCE_INTERVAL_SECS, maintenance_once)

    yield

    await supervisor.stop()
    if link:
        await link.stop()
    await dbs.log_event("Backend shut down", component="shutdown")


app = FastAPI(
    title=settings.APP_NAME,
    description=settings.APP_DESCRIPTION,
    version=settings.APP_VERSION,
    docs_url="/docs" if not settings.is_production() else None,
    redoc_url="/redoc" if not settings.is_production() else None,
    lifespan=lifespan,
)

for r in (user_router, two_factor_router, admin_router, controls_router, data_router, traffic_router, legacy_router):
    app.include_router(r)

# CORS from one config source (S16), preview deployments via regex (F30)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_origin_regex=settings.CORS_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Device-Key", "X-Request-ID"],
    expose_headers=["X-Request-ID", "Retry-After"],
)

METRICS = {"requests": 0, "errors_5xx": 0}


@app.middleware("http")
async def request_context(request: Request, call_next):
    """Request id for log correlation (B14) and baseline security headers."""
    rid = request.headers.get("x-request-id") or secrets.token_hex(8)
    token = request_id_var.set(rid[:64])
    METRICS["requests"] += 1
    try:
        response = await call_next(request)
    finally:
        request_id_var.reset(token)
    if response.status_code >= 500:
        METRICS["errors_5xx"] += 1
    response.headers["X-Request-ID"] = rid[:64]
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-store"
    if settings.is_production():
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


# ── Error envelope: always {"detail": ...} like FastAPI's own errors (I6, A12) ──


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    if exc.status_code >= 500:
        logger.error("HTTP %s on %s: %s", exc.status_code, request.url.path, exc.detail)
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail},
                        headers=getattr(exc, "headers", None))


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    errors = [
        {"loc": e.get("loc"), "msg": e.get("msg"), "type": e.get("type")} for e in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": errors})


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.exception("Unhandled error on %s %s", request.method, request.url.path)  # B13: keep the trace
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


# ── Health (B17) ─────────────────────────────────────────────────────────────


@app.get("/", include_in_schema=False)
async def root():
    return {"service": settings.APP_NAME, "version": settings.APP_VERSION, "health": "/health/ready"}


@app.get("/health/live", tags=["health"])
async def liveness():
    """The process is up. Used by the platform to restart a hung container."""
    return {"status": "alive", "uptime_s": int(time.time() - STARTED_AT)}


@app.get("/health/ready", tags=["health"])
@app.get("/health", tags=["health"], include_in_schema=False)
async def readiness():
    """Ready to serve: database reachable, MQTT connected, background tasks ticking."""
    db_health = await get_db_service().health_check()
    mqtt = get_edge_link().health() if settings.MQTT_ENABLED else {"connected": None, "disabled": True}
    tasks = supervisor.health()
    ok = db_health["database_connected"] and (mqtt["connected"] or not settings.MQTT_ENABLED)
    body = {
        "status": "ready" if ok else "degraded",
        "version": settings.APP_VERSION,
        "environment": settings.APP_ENV,
        "uptime_s": int(time.time() - STARTED_AT),
        "database": db_health,
        "mqtt": mqtt,
        "tasks": tasks,
    }
    return JSONResponse(body, status_code=200 if ok else status.HTTP_503_SERVICE_UNAVAILABLE)


@app.get("/metrics", include_in_schema=False)
async def metrics():
    """Prometheus text format (O3)."""
    lines = [
        f"flextraff_http_requests_total {METRICS['requests']}",
        f"flextraff_http_5xx_total {METRICS['errors_5xx']}",
        f"flextraff_uptime_seconds {int(time.time() - STARTED_AT)}",
        f"flextraff_ws_connections {len(manager.active)}",
    ]
    if settings.MQTT_ENABLED:
        h = get_edge_link().health()
        lines += [
            f"flextraff_mqtt_connected {1 if h['connected'] else 0}",
            f"flextraff_edge_devices_online {h['devices_online']}",
            *(f"flextraff_mqtt_{k}_total {v}" for k, v in h["stats"].items()),
        ]
    return PlainTextResponse("\n".join(lines) + "\n")


# ── Live log stream (S14, M10, I5) ───────────────────────────────────────────


def _origin_allowed(origin: Optional[str]) -> bool:
    if origin is None:
        return False
    if origin in settings.CORS_ORIGINS:
        return True
    if settings.CORS_ORIGIN_REGEX:
        import re

        return re.fullmatch(settings.CORS_ORIGIN_REGEX, origin) is not None
    return False


@app.websocket("/ws/logs")
async def websocket_logs(websocket: WebSocket, ticket: Optional[str] = None):
    """Connect with ?ticket=<from POST /api/v1/users/ws-ticket>. The origin must be an allowed panel origin."""
    if not _origin_allowed(websocket.headers.get("origin")):
        await websocket.close(code=1008)
        return
    payload = decode_token(ticket or "", TokenType.WS)
    if not payload:
        await websocket.close(code=1008)
        return
    users = get_user_service()
    user = await users.get_user(int(payload["sub"]))
    if not user or not user["is_active"]:
        await websocket.close(code=1008)
        return
    if not await manager.connect(websocket, await accessible_junction_ids(user)):
        return
    try:
        while True:
            msg = await websocket.receive_text()
            if msg == "ping":
                await websocket.send_text('{"type":"pong"}')
    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect(websocket)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=settings.PORT, reload=settings.DEBUG,
                proxy_headers=True, forwarded_allow_ips="*")
