# app/main.py
"""
NLPForge FastAPI Application Entry Point.

Middleware order (Starlette processes outer-to-inner for requests,
inner-to-outer for responses):

    1. CORSMiddleware          — must be outermost so preflight passes first
    2. TracingMiddleware        — injects request_id / trace_id into context
    3. SecurityHeadersMiddleware — attaches CSP / HSTS headers
    4. SlowAPI rate limiter     — applied per-route via decorator
"""

import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import psutil
import uvicorn
from fastapi import APIRouter, FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi.errors import RateLimitExceeded

from app.core.config import REDIS_HOST, REDIS_PASSWORD, REDIS_PORT, settings
from app.core.context_vars import request_id_ctx, trace_id_ctx
from app.core.exceptions import (
    ErrorCategory,
    ErrorCode,
    NLPForgeError,
)
from app.core.logger import log_event, log_shutdown, log_startup, logger
from app.core.postgres import db_manager
from app.core.tracing import TracingMiddleware
from app.models.schemas.common_schemas import ErrorDetail, ErrorResponse

# ── Helpers ───────────────────────────────────────────────────────────────────

def _get_trace_headers(request: Request) -> dict:
    return {
        "request_id": request_id_ctx.get(),
        "trace_id":   trace_id_ctx.get(),
    }


def _error_json_response(
    request: Request,
    status_code: int,
    code: str,
    category: str,
    user_message: str,
    developer_message: str | None = None,
    recovery_suggestions: list[str] | None = None,
    cors_origins: list[str] | None = None,
) -> JSONResponse:
    """Build a CORS-safe JSONResponse with the standard ErrorResponse envelope."""
    ids = _get_trace_headers(request)
    body = ErrorResponse(
        error=ErrorDetail(
            code=code,
            category=category,
            request_id=ids.get("request_id"),
            trace_id=ids.get("trace_id"),
            user_message=user_message,
            developer_message=developer_message if not settings.environment == "production" else None,
            recovery_suggestions=recovery_suggestions or [],
        )
    )
    response = JSONResponse(status_code=status_code, content=body.model_dump(mode="json"))

    # Manually re-inject CORS headers (CORS middleware doesn't process error paths)
    origin = request.headers.get("origin")
    if origin and cors_origins and origin in cors_origins:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Credentials"] = "true"
    return response


# ── Lifespan ──────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage application startup & shutdown."""
    log_startup(settings.app_name)

    # PostgreSQL
    postgres_connected = False
    postgres_error = None
    try:
        await db_manager.connect()
        logger.info("PostgreSQL connected successfully",
                    extra={"extra": {"event_name": "db_connect", "database": "postgres", "status": "success"}})
        postgres_connected = True
    except Exception as exc:
        postgres_error = str(exc)
        logger.error(
            f"PostgreSQL connection failed: {type(exc).__name__}",
            extra={"extra": {
                "event_name": "db_connect",
                "database": "postgres",
                "status": "failed",
                "failure_cause": str(exc),
                "recovery_action": "Check POSTGRES_* env vars and DB container health",
            }},
        )

    # Encryption
    encryption_configured = False
    try:
        from app.core.encryption import is_encryption_configured
        encryption_configured = is_encryption_configured()
        if encryption_configured:
            logger.info("API key encryption configured",
                        extra={"extra": {"event_name": "encryption_check", "status": "configured"}})
        else:
            logger.warning(
                "SECRET_KEY_ENCRYPTION not set — LLM provider API keys cannot be stored securely",
                extra={"extra": {
                    "event_name": "encryption_check",
                    "status": "not_configured",
                    "suggested_fix": "Set SECRET_KEY_ENCRYPTION in Backend/.env",
                }},
            )
    except Exception as exc:
        logger.warning(f"Encryption check failed: {type(exc).__name__}: {exc}")

    app.state.encryption_configured = encryption_configured

    # Redis
    redis_connected = False
    redis_error = None
    try:
        import redis as redis_lib
        redis_client = redis_lib.Redis(
            host=REDIS_HOST,
            port=REDIS_PORT,
            password=REDIS_PASSWORD,
            decode_responses=True,
        )
        redis_client.ping()
        redis_connected = True
        logger.info("Redis connected successfully",
                    extra={"extra": {"event_name": "redis_connect", "status": "success"}})
    except Exception as exc:
        redis_error = str(exc)
        logger.warning(
            f"Redis not available: {type(exc).__name__}",
            extra={"extra": {
                "event_name": "redis_connect",
                "status": "failed",
                "failure_cause": str(exc),
                "recovery_action": "Vector search features will be disabled until Redis is available",
            }},
        )

    app.state.startup_time       = datetime.now(timezone.utc)
    app.state.request_count      = 0
    app.state.postgres_connected = postgres_connected
    app.state.postgres_error     = postgres_error
    app.state.redis_connected    = redis_connected
    app.state.redis_error        = redis_error

    # Recover stale embedding tasks
    if postgres_connected:
        try:
            from app.services.stale_task_recovery import recover_stale_embedding_tasks
            recovered = await recover_stale_embedding_tasks()
            if recovered > 0:
                logger.info(
                    f"Recovered {recovered} stale embedding task(s)",
                    extra={"extra": {"event_name": "stale_task_recovery", "count": recovered}},
                )
        except Exception as exc:
            logger.warning(f"Stale task recovery failed: {type(exc).__name__}: {exc}")

    # Tenancy check: report, loudly, whether the database will actually enforce
    # RLS for this connection. A superuser (the default role the official
    # postgres image creates) bypasses every policy -- isolation then rests on
    # the explicit tenant predicates in the query path alone.
    app.state.rls_enforced = None
    if postgres_connected:
        try:
            from app.core.tenancy import rls_status
            status_ = await rls_status()
            app.state.rls_enforced = status_["enforced"]
            log = logger.info if status_["enforced"] else logger.warning
            log(f"Tenancy: {status_['detail']}")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"RLS status check failed: {exc}")

    # Warm models in the background so the first query does not pay load time,
    # without delaying startup (a CPU-only LLM load takes tens of seconds).
    import asyncio

    async def _warm_models() -> None:
        try:
            from app.core.runtime import EXECUTION_MODE, get_embedder
            emb = get_embedder()
            if hasattr(emb, "warm"):
                await emb.warm()
            else:
                await emb.embed_one("warm-up")
            if EXECUTION_MODE == "local":
                from app.services.structured_extraction_service import (
                    get_structured_extraction_service,
                )
                await get_structured_extraction_service().warm()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Model warm-up skipped: {exc}")

    app.state.warmup_task = asyncio.create_task(_warm_models())

    log_event(
        "application_startup_complete",
        category="infrastructure",
        level="INFO",
        output_result={
            "postgres": "connected" if postgres_connected else "unavailable",
            "redis": "connected" if redis_connected else "unavailable",
            "encryption": "configured" if encryption_configured else "not_configured",
        },
    )

    yield

    # ── Shutdown ──
    log_shutdown(settings.app_name)
    if postgres_connected:
        try:
            await db_manager.disconnect()
            logger.info("PostgreSQL disconnected gracefully")
        except Exception as exc:
            logger.exception(f"Error during PostgreSQL shutdown: {exc}")
    log_event("application_shutdown_complete", category="infrastructure", level="INFO")


# ── App factory ───────────────────────────────────────────────────────────────

def create_app() -> FastAPI:
    """Create and configure the FastAPI application."""
    app = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        description=settings.description,
        docs_url="/docs",
        redoc_url="/redoc",
        lifespan=lifespan,
    )

    # ── CORS (must be outermost) ──────────────────────────────────────────
    cors_origins = os.getenv(
        "CORS_ORIGINS",
        "http://localhost:3000,http://localhost:3001,http://localhost:19000,"
        "http://127.0.0.1:3000,http://127.0.0.1:3001,http://127.0.0.1:19000,"
        "http://[::1]:3000",
    ).split(",")

    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS", "PATCH"],
        allow_headers=["*"],
        expose_headers=["X-Request-ID", "X-Trace-ID", "X-Correlation-ID", "*"],
    )

    # ── Tracing (request_id / trace_id / correlation_id) ─────────────────
    app.add_middleware(TracingMiddleware, service_name="nlpforge-backend")

    # ── Security headers ──────────────────────────────────────────────────
    from starlette.middleware.base import BaseHTTPMiddleware

    class SecurityHeadersMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            response = await call_next(request)
            response.headers["X-Content-Type-Options"]  = "nosniff"
            response.headers["X-Frame-Options"]         = "DENY"
            response.headers["X-XSS-Protection"]        = "0"
            response.headers["Referrer-Policy"]         = "strict-origin-when-cross-origin"

            if settings.environment == "production":
                csp = (
                    "default-src 'self'; "
                    "script-src 'self'; "
                    "style-src 'self'; "
                    "img-src 'self' data: blob:; "
                    "font-src 'self' data:; "
                    "connect-src 'self' wss:; "
                    "frame-ancestors 'none'; "
                    "base-uri 'self'; "
                    "form-action 'self'"
                )
                response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
            else:
                csp = (
                    "default-src 'self'; "
                    "script-src 'self'; "
                    "style-src 'self' 'unsafe-inline'; "
                    "img-src 'self' data: blob:; "
                    "font-src 'self' data:; "
                    "connect-src 'self' ws: wss: http://localhost:* http://127.0.0.1:* http://10.0.0.1:*;"
                )
            response.headers["Content-Security-Policy"] = csp
            return response

    app.add_middleware(SecurityHeadersMiddleware)

    # ── Rate limiter (shared, Redis-backed, see app/core/rate_limit.py) ────
    from app.core.rate_limit import limiter

    app.state.limiter = limiter

    # ── Exception handlers ────────────────────────────────────────────────

    @app.exception_handler(NLPForgeError)
    async def nlpforge_exception_handler(request: Request, exc: NLPForgeError):
        """Handle all application-level NLPForgeError subclasses."""
        log_level = "WARNING" if exc.http_status < 500 else "ERROR"
        logger.log(
            __import__("logging").getLevelName(log_level),
            f"application_error code={exc.code} status={exc.http_status}",
            extra={"extra": {
                "event_name": "application_error",
                "error_code": exc.code,
                "error_category": exc.category,
                "http_status": exc.http_status,
                "developer_message": exc.developer_message,
                **exc.extra,
            }},
        )
        return _error_json_response(
            request,
            exc.http_status,
            exc.code,
            exc.category,
            exc.user_message,
            exc.developer_message,
            exc.recovery_suggestions,
            cors_origins,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        """Convert Pydantic validation errors into standard 422 responses."""
        errors = exc.errors()
        logger.warning(
            f"request_validation_error path={request.url.path} errors={len(errors)}",
            extra={"extra": {
                "event_name": "request_validation_error",
                "path": request.url.path,
                "method": request.method,
                "errors": errors,
            }},
        )
        ids = _get_trace_headers(request)
        body = ErrorResponse(
            error=ErrorDetail(
                code=ErrorCode.VALIDATION_FAILED,
                category=ErrorCategory.VALIDATION,
                request_id=ids.get("request_id"),
                trace_id=ids.get("trace_id"),
                user_message="The request contained invalid data. Please check your input.",
                developer_message=str(errors),
                recovery_suggestions=["Review the request schema", "Check required fields and data types"],
            )
        )
        response = JSONResponse(status_code=422, content=body.model_dump(mode="json"))
        origin = request.headers.get("origin")
        if origin and origin in cors_origins:
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Access-Control-Allow-Credentials"] = "true"
        return response

    @app.exception_handler(RateLimitExceeded)
    async def rate_limit_handler(request: Request, exc: RateLimitExceeded):
        """SlowAPI rate limit exceeded — return structured 429."""
        logger.warning(
            f"rate_limit_exceeded path={request.url.path}",
            extra={"extra": {
                "event_name": "rate_limit_exceeded",
                "path": request.url.path,
                "client_ip": request.client.host if request.client else None,
            }},
        )
        return _error_json_response(
            request, 429,
            ErrorCode.RATE_LIMIT_EXCEEDED,
            ErrorCategory.RATE_LIMIT,
            "Too many requests. Please slow down and try again shortly.",
            recovery_suggestions=["Wait before retrying", "Reduce request frequency"],
            cors_origins=cors_origins,
        )

    @app.exception_handler(Exception)
    async def global_exception_handler(request: Request, exc: Exception):
        """Last-resort handler for any unhandled exception."""
        logger.exception(
            f"unhandled_exception {type(exc).__name__} on {request.method} {request.url.path}",
            extra={"extra": {
                "event_name": "unhandled_exception",
                "error_type": type(exc).__name__,
                "method": request.method,
                "path": str(request.url.path),
                "failure_cause": str(exc),
                "recovery_action": "Investigate traceback above",
            }},
        )
        return _error_json_response(
            request, 500,
            ErrorCode.INTERNAL_ERROR,
            ErrorCategory.INTERNAL,
            "An unexpected error occurred. Our team has been notified. Please try again.",
            developer_message=f"{type(exc).__name__}: {exc}",
            recovery_suggestions=["Retry the request", "Contact support with the request_id"],
            cors_origins=cors_origins,
        )

    # ── Trailing-slash normalisation (no redirects) ───────────────────────
    # Collection routes are declared as "/templates/". A request for
    # "/templates" would get Starlette's 307 redirect to an ABSOLUTE URL built
    # from the Host header -- which, behind the Next.js proxy, is the internal
    # "http://backend:8000/...", unreachable from the browser. Match the slash
    # form internally instead of redirecting.
    slash_routes: set[str] = set()

    @app.middleware("http")
    async def normalize_trailing_slash(request: Request, call_next):
        if not slash_routes:
            # From the OpenAPI schema: recent FastAPI nests included routers, so
            # app.routes no longer lists every path.
            slash_routes.update(
                p.rstrip("/") for p in app.openapi().get("paths", {})
                if p.endswith("/") and p != "/" and "{" not in p
            )
        path = request.scope["path"]
        if path in slash_routes:
            request.scope["path"] = path + "/"
        return await call_next(request)

    # ── Request counter middleware (lightweight) ──────────────────────────
    @app.middleware("http")
    async def count_requests(request: Request, call_next):
        app.state.request_count += 1
        return await call_next(request)

    # ── Health endpoints ──────────────────────────────────────────────────
    health_router = APIRouter()

    @health_router.get("/health")
    async def health_check():
        """Comprehensive health check endpoint with live PostgreSQL, Redis, and system telemetry."""
        probe_start = time.perf_counter()
        uptime = (datetime.now(timezone.utc) - app.state.startup_time).total_seconds()

        # Live PostgreSQL probe
        db_ok = False
        db_err = app.state.postgres_error
        db_latency_ms = 0.0
        db_pool = None
        try:
            from sqlalchemy import text

            from app.core.postgres import AsyncSessionLocal, engine

            db_t0 = time.perf_counter()
            async with AsyncSessionLocal() as session:
                await session.execute(text("SELECT 1"))
            db_latency_ms = round((time.perf_counter() - db_t0) * 1000, 2)
            db_ok = True
            db_err = None
            if hasattr(engine.pool, "size") and hasattr(engine.pool, "checkedout"):
                db_pool = f"{engine.pool.checkedout()}/{engine.pool.size()}"
        except Exception as exc:  # noqa: BLE001
            db_err = str(exc)

        app.state.postgres_connected = db_ok
        app.state.postgres_error = db_err

        # Live Redis probe
        rd_ok = False
        rd_err = app.state.redis_error
        rd_latency_ms = 0.0
        rd_memory = None
        try:
            import redis.asyncio as aioredis

            rd_t0 = time.perf_counter()
            rd_client = aioredis.Redis(
                host=REDIS_HOST,
                port=REDIS_PORT,
                password=REDIS_PASSWORD,
                decode_responses=True,
                socket_connect_timeout=0.5,
                socket_timeout=0.5,
            )
            try:
                await rd_client.ping()
                rd_latency_ms = round((time.perf_counter() - rd_t0) * 1000, 2)
                info = await rd_client.info("memory")
                rd_memory = info.get("used_memory_human")
                rd_ok = True
                rd_err = None
            finally:
                await rd_client.close()
        except Exception as exc:  # noqa: BLE001
            rd_err = str(exc)

        app.state.redis_connected = rd_ok
        app.state.redis_error = rd_err

        # Host / container system metrics
        vm = psutil.virtual_memory()
        cpu_pct = round(psutil.cpu_percent(interval=None), 1)
        system_info = {
            "process_id": os.getpid(),
            "cpu": {"usage_percent": cpu_pct},
            "memory": {
                "usage_percent": round(vm.percent, 1),
                "available_mb": round(vm.available / (1024 * 1024)),
                "total_mb": round(vm.total / (1024 * 1024)),
            },
        }

        overall = "healthy" if db_ok and rd_ok else ("degraded" if db_ok else "unhealthy")
        from app.core.runtime import runtime_info
        try:
            runtime = runtime_info()
        except Exception as exc:  # noqa: BLE001
            runtime = {"error": str(exc)}
        runtime["rls_enforced"] = getattr(app.state, "rls_enforced", None)
        total_duration_ms = round((time.perf_counter() - probe_start) * 1000, 2)

        return {
            "status": overall,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "version": settings.app_version,
            "environment": settings.environment,
            "runtime": runtime,
            "checks": {
                "health_check": {"duration_ms": total_duration_ms},
                "application": {"uptime_seconds": int(uptime)},
                "system": system_info,
                "database": {
                    "status": "healthy" if db_ok else "unhealthy",
                    "message": "PostgreSQL operational" if db_ok else "PostgreSQL unavailable",
                    "error": db_err if not db_ok else None,
                    "response_time_ms": db_latency_ms,
                    "connection_pool": db_pool,
                    "critical": True,
                },
                "redis": {
                    "status": "healthy" if rd_ok else "degraded",
                    "message": "Redis operational" if rd_ok else "Redis unavailable",
                    "error": rd_err if not rd_ok else None,
                    "response_time_ms": rd_latency_ms,
                    "used_memory": rd_memory,
                    "critical": False,
                },
            },
            "metrics": {
                "uptime_seconds": uptime,
                "uptime_formatted": f"{int(uptime // 3600)}h {int((uptime % 3600) // 60)}m {int(uptime % 60)}s",
                "total_requests": app.state.request_count,
            },
            "summary": {
                "services_total": 2,
                "services_healthy": sum([db_ok, rd_ok]),
                "services_critical_down": 0 if db_ok else 1,
                "operational": db_ok,
            },
        }

    @health_router.get("/health/postgres")
    async def postgres_health():
        if app.state.postgres_connected:
            return {"status": "connected", "message": "PostgreSQL is operational"}
        return JSONResponse(status_code=503, content={
            "status": "disconnected",
            "message": "PostgreSQL is not available",
            "error": app.state.postgres_error,
            "impact": "Authentication, templates, and data persistence unavailable",
        })

    @health_router.get("/health/redis")
    async def redis_health():
        if app.state.redis_connected:
            return {"status": "connected", "message": "Redis is operational"}
        return JSONResponse(status_code=503, content={
            "status": "disconnected",
            "message": "Redis is not available",
            "error": app.state.redis_error,
            "impact": "Vector search and embedding features unavailable",
        })

    app.include_router(health_router, prefix="/api/v1", tags=["Health"])

    # ── Metrics (Prometheus) ──────────────────────────────────────────────
    from app.core.metrics import metrics_router
    app.include_router(metrics_router, prefix="/api/v1")

    # ── API routes ────────────────────────────────────────────────────────
    from app.api.v1 import router as v1_router
    app.include_router(v1_router, prefix="/api")

    # ── Root ──────────────────────────────────────────────────────────────
    @app.get("/")
    async def root():
        return {
            "name": settings.app_name,
            "version": settings.app_version,
            "status": "running",
            "docs": "/docs",
            "health": "/api/v1/health",
        }

    # ── WebSocket: system log stream ──────────────────────────────────────
    @app.websocket("/ws/system-logs")
    async def websocket_endpoint(websocket: WebSocket, token: str = None):
        from app.core.cookie_config import ACCESS_TOKEN_COOKIE
        from app.core.log_manager import log_manager
        from app.core.token_denylist import is_token_revoked
        from app.services.auth_service import AuthService

        auth_token = token or websocket.cookies.get(ACCESS_TOKEN_COOKIE)

        logger.debug("WebSocket connection attempt", extra={"extra": {
            "event_name": "ws_connect_attempt", "token_present": bool(auth_token),
        }})

        try:
            await websocket.accept()
        except Exception as exc:
            logger.error(f"WebSocket accept failed: {exc}")
            return

        if not auth_token:
            logger.warning("WebSocket rejected — no token or session cookie provided")
            try:
                await websocket.send_json({"error": "Authentication required", "detail": "Token is required"})
                await websocket.close(code=4001)
            except Exception:
                pass
            return

        payload = AuthService.decode_token(auth_token)
        if not payload or payload.get("type") != "access":
            logger.warning("WebSocket token verification failed")
            try:
                await websocket.send_json({"error": "Authentication failed", "detail": "Invalid or expired token"})
                await websocket.close(code=4001)
            except Exception:
                pass
            return

        jti = payload.get("jti")
        if jti and await is_token_revoked(jti):
            logger.warning("WebSocket rejected — revoked token")
            try:
                await websocket.send_json({"error": "Authentication failed", "detail": "Session revoked"})
                await websocket.close(code=4001)
            except Exception:
                pass
            return

        user_id = payload.get("sub")

        if not user_id:
            logger.error("WebSocket: user_id missing from token payload")
            try:
                await websocket.send_json({"error": "Authentication failed", "detail": "User ID not found in token"})
                await websocket.close(code=4001)
            except Exception:
                pass
            return

        await log_manager.connect(websocket, user_id)
        logger.info("WebSocket connected", extra={"extra": {"event_name": "ws_connected"}})

        try:
            while True:
                await websocket.receive_text()
        except WebSocketDisconnect:
            logger.info("WebSocket client disconnected", extra={"extra": {"event_name": "ws_disconnected"}})
            log_manager.disconnect(websocket, user_id)
        except Exception as exc:
            logger.error(f"WebSocket error: {exc}", extra={"extra": {"event_name": "ws_error", "error": str(exc)}})
            log_manager.disconnect(websocket, user_id)

    return app


app = create_app()


def main():
    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        workers=settings.workers,
        reload=settings.debug,
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    main()