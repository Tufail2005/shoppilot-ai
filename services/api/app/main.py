import asyncio
import logging
import os
import re
import time
from contextlib import aclosing, asynccontextmanager
from pathlib import Path

import psycopg
from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from psycopg_pool import PoolClosed, PoolTimeout, TooManyRequests
from starlette.datastructures import MutableHeaders

from app.auth import close_auth_executor, start_auth_executor
from app.core.checkpoint_pool import checkpoint_connections
from app.core.config import settings, validate_production_settings, validate_provider_budget
from app.core.observability import (
    CorrelationMiddleware,
    configure_logging,
    log_dependency_failure,
    record_guardrail_outcome,
)
from app.core.provider_budget import SharedProviderBudget
from app.core.provider_concurrency import ProviderLimiters, SHUTDOWN_GRACE_SECONDS
from app.core.request_limits import RequestLimitMiddleware, sanitized_validation_response
from app.db import DATABASE_UNAVAILABLE_ERRORS, init_db
from app.routers import (
    admin,
    admin_escalations,
    admin_orders,
    admin_overview,
    admin_tickets,
    admin_workspaces,
    cart,
    chat,
    me,
    orders,
    products,
    rag,
    tickets,
)
from app.services.document_cleanup import get_cleanup_manager, reset_cleanup_manager
from app.services.chat_graph import ChatGraph
from app.services.document_recovery import (
    start_document_recovery,
    stop_document_recovery,
)
from app.services.order_expiry import (
    start_order_expiry_sweep,
    stop_order_expiry_sweep,
)
from app.services.documents import aclose_document_cancellation
from app.services.embeddings import EMBEDDING_MODEL
from app.services.ingestion import close_cpu_executor, start_cpu_executor
from app.storage import (
    close_cleanup_executor,
    close_upload_executor,
    start_storage_executors,
)


logger = logging.getLogger(__name__)

# Phase 6.8 (steps 1-2): activate the logging mode once, before the app
# exists. "text" (the default) is a no-op, so this line cannot change
# any pre-existing behavior.
configure_logging(settings.log_format)

# Phase 6.11: one sanitized database failure response for every
# pool/connection/statement failure. Never echo SQL, DSN, host, role, or
# driver text.
DETAIL_DATABASE_UNAVAILABLE = "Database temporarily unavailable"
_DATABASE_RETRY_AFTER = {"Retry-After": "1"}


def _database_unavailable(exc: Exception) -> JSONResponse:
    if isinstance(exc, (PoolTimeout, TooManyRequests)):
        kind = "database_pool_exhausted"
    elif isinstance(exc, PoolClosed):
        kind = "database_pool_closed"
    elif isinstance(exc, psycopg.errors.QueryCanceled):
        kind = "database_statement_cancelled"
    else:
        kind = "database_unavailable"
    log_dependency_failure(logger, kind, exc)

    return JSONResponse(
        status_code=503,
        content={"detail": DETAIL_DATABASE_UNAVAILABLE},
        headers=_DATABASE_RETRY_AFTER,
    )


async def _database_capacity_handler(request, exc):
    return _database_unavailable(exc)


async def _queue_capacity_handler(request, exc):
    if exc.diag.constraint_name != "ticket_queue_capacity":
        return _database_unavailable(exc)
    record_guardrail_outcome("queue_capacity")
    headers = {"Retry-After": "5"}
    if request.url.path.startswith("/admin/"):
        headers["Cache-Control"] = "no-store"
    return JSONResponse(status_code=503, content={"detail": "Ticket processing is at capacity."}, headers=headers)


class PrivateAccountReads:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (scope["type"] != "http" or scope["method"] not in ("GET", "HEAD")
                or scope["path"].split("/", 2)[1] not in ("me", "cart", "orders", "tickets", "conversations")):
            return await self.app(scope, receive, send)

        async def private_response(message):
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).setdefault("Cache-Control", "private, no-store")
            await send(message)

        return await self.app(scope, receive, private_response)


_STARTUP_CREDENTIAL_RE = re.compile(r"(://[^:\s/]+:)[^@\s]+(@)")


def _sanitize_startup_error(exc: Exception) -> str:
    if isinstance(exc, psycopg.Error):
        sqlstate = getattr(exc, "sqlstate", None)
        return f"database error (sqlstate={sqlstate})" if sqlstate else "database connection or query failed"
    if isinstance(exc, PoolTimeout):
        return "database pool timeout"
    if isinstance(exc, (ValueError, RuntimeError)):
        return _STARTUP_CREDENTIAL_RE.sub(r"\1[REDACTED]@", str(exc))
    return type(exc).__name__


@asynccontextmanager
async def lifespan(app: FastAPI):
    started = False
    try:
        validate_provider_budget(settings)
        validate_production_settings(settings)
        if settings.gemini_shared_budget:
            for group, model in (("generation", settings.gemini_generation_model), ("embedding", EMBEDDING_MODEL)):
                budget = SharedProviderBudget(str(settings.database_url), group, model)
                await asyncio.to_thread(budget.ensure_ready)

        limiters = ProviderLimiters.from_settings(settings)
        app.state.provider_limiters = limiters

        async with (
            aclosing(init_db(app)) as database,
            checkpoint_connections(str(settings.database_url)) as checkpoint_pool,
        ):
            await anext(database)
            app.state.chat_graph = ChatGraph(checkpoint_pool)
            try:
                start_auth_executor()
                start_cpu_executor()
                start_storage_executors()
                reset_cleanup_manager()
                await start_document_recovery(app.state.db)
                await start_order_expiry_sweep(app.state.db)
                started = True
                yield
            finally:
                # Phase 6.12 shutdown order. Each step is bounded and none
                # claims completion it did not observe.
                #
                # Refuse uploads/downloads before draining owned cleanup.
                await close_upload_executor()
                # 2. Stop periodic maintenance loops so no new database work
                #    starts while the pool is still open.
                await stop_order_expiry_sweep(grace=SHUTDOWN_GRACE_SECONDS)
                await stop_document_recovery(grace=SHUTDOWN_GRACE_SECONDS)
                # 3. Drain cancellation markers (short, fenced DB writes).
                await aclose_document_cancellation(grace=SHUTDOWN_GRACE_SECONDS)
                # 4. Let cleanup operations this process already owns finish.
                #    The cleanup executor stays OPEN for that drain, and is
                #    closed only afterwards.
                await get_cleanup_manager().aclose(
                    grace=settings.document_cleanup_shutdown_grace_seconds
                )
                await close_cleanup_executor()
                await asyncio.gather(
                    limiters.aclose(), close_auth_executor(), close_cpu_executor()
                )
    except Exception as exc:
        if not started:
            logger.error(
                "FastAPI startup failed (%s): %s",
                type(exc).__name__,
                _sanitize_startup_error(exc),
            )
        raise


app = FastAPI(
    title="ShopPilot AI API",
    version="0.1.0",
    lifespan=lifespan,
)

app.add_exception_handler(PoolTimeout, _database_capacity_handler)
app.add_exception_handler(TooManyRequests, _database_capacity_handler)
app.add_exception_handler(PoolClosed, _database_capacity_handler)
app.add_exception_handler(psycopg.errors.QueryCanceled, _database_capacity_handler)
app.add_exception_handler(psycopg.OperationalError, _database_capacity_handler)
app.add_exception_handler(psycopg.errors.RaiseException, _queue_capacity_handler)
app.add_exception_handler(RequestValidationError, sanitized_validation_response)


app.add_middleware(
    RequestLimitMiddleware,
    json_limit=settings.max_json_body_bytes,
    multipart_limit=settings.max_multipart_body_bytes,
    # The only route that parses multipart. Everything else stays at the
    # JSON ceiling even if it claims multipart/form-data.
    multipart_paths=("/admin/documents",),
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.parsed_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)



app.add_middleware(CorrelationMiddleware)
app.add_middleware(PrivateAccountReads)

app.include_router(products.router)
app.include_router(cart.router)
app.include_router(orders.router)
app.include_router(tickets.router)
app.include_router(admin.router)
app.include_router(admin_overview.router)
app.include_router(admin_orders.router)
app.include_router(admin_workspaces.router)
app.include_router(admin_escalations.router)
app.include_router(admin_tickets.router)
app.include_router(rag.router)
app.include_router(chat.router)
app.include_router(chat.feedback_router)
app.include_router(me.router)


@app.api_route("/health", methods=["GET", "HEAD"])
async def health():
    return {"status": "ok"}


async def _probe_database(pool) -> None:
    async with pool.connection() as conn:
        result = await conn.execute("SELECT 1")
        await result.fetchone()


async def _check_database_readiness():
    try:
        pool = app.state.db
        probe = asyncio.create_task(_probe_database(pool))
        done, _ = await asyncio.wait({probe}, timeout=3.0)
        if probe not in done:
            probe.cancel()
            return JSONResponse(
                status_code=503,
                content={"detail": DETAIL_DATABASE_UNAVAILABLE},
                headers=_DATABASE_RETRY_AFTER,
            )
        await probe

        return {
            "status": "ok",
            "database": "connected",
        }
    except (PoolTimeout, TooManyRequests, PoolClosed, *DATABASE_UNAVAILABLE_ERRORS):
        raise
    except TimeoutError:
        return JSONResponse(
            status_code=503,
            content={"detail": DETAIL_DATABASE_UNAVAILABLE},
            headers=_DATABASE_RETRY_AFTER,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Database unavailable",
        ) from exc


@app.get("/health/ready")
async def readiness_health():
    return await _check_database_readiness()


@app.get("/health/db")
async def database_health():
    return await _check_database_readiness()


@app.get("/health/worker")
async def worker_health():
    if os.getenv("TICKET_WORKER_ENABLED", "0") != "1":
        return {"status": "disabled", "worker": "disabled"}

    health_path = Path(
        os.getenv("TICKET_WORKER_HEALTH_PATH", settings.ticket_worker_health_path)
    )
    try:
        elapsed = time.time() - health_path.stat().st_mtime
    except OSError:
        elapsed = -1.0

    if not 0 <= elapsed <= 50:
        return JSONResponse(
            status_code=503,
            content={"status": "unhealthy", "worker": "unhealthy"},
            headers={"Cache-Control": "no-store"},
        )

    return {"status": "ok", "worker": "healthy"}
