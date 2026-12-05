import asyncio
import logging
from typing import Annotated
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from psycopg_pool import AsyncConnectionPool, PoolClosed, PoolTimeout, TooManyRequests

from app.auth import require_role
from app.core.observability import log_dependency_failure
from app.db import get_db
from app.schemas.admin_analytics import AdminAnalyticsOut, AnalyticsQuery
from app.services.admin_analytics import read_analytics

logger = logging.getLogger(__name__)
access = require_role("admin", checkout_timeout=0.4)
NO_STORE = {"Cache-Control": "private, no-store"}


class AnalyticsRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def bounded(request: Request):
            try:
                async with asyncio.timeout(15):
                    response = await handler(request)
            except (TimeoutError, psycopg.errors.QueryCanceled):
                response = JSONResponse({"detail": "Analytics deadline exceeded"}, status_code=504)
            except (RequestValidationError, psycopg.errors.InvalidParameterValue):
                response = JSONResponse({"detail": "Invalid analytics range"}, status_code=422)
            except psycopg.errors.InsufficientPrivilege:
                response = JSONResponse({"detail": "Insufficient permissions"}, status_code=403)
            except HTTPException as exc:
                exc.headers = {**(exc.headers or {}), **NO_STORE}
                raise
            except (psycopg.OperationalError, psycopg.errors.LockNotAvailable, PoolClosed,
                    PoolTimeout, TooManyRequests) as exc:
                log_dependency_failure(logger, "analytics_unavailable", exc)
                response = JSONResponse({"detail": "Analytics temporarily unavailable"}, status_code=503,
                                        headers={"Retry-After": "1"})
            except (psycopg.Error, ValueError) as exc:
                log_dependency_failure(logger, "analytics_failed", exc)
                response = JSONResponse({"detail": "Analytics unavailable"}, status_code=500)
            response.headers.update(NO_STORE)
            return response

        return bounded


router = APIRouter(prefix="/admin", tags=["admin"], route_class=AnalyticsRoute)


@router.get("/analytics", response_model=AdminAnalyticsOut,
            responses={code: {"description": description} for code, description in (
                (401, "Unauthenticated"), (403, "Forbidden"), (422, "Invalid reporting preset"),
                (429, "Refresh cooldown active"), (500, "Analytics unavailable"),
                (503, "Analytics busy or unavailable"), (504, "Deadline exceeded"),
            )})
async def analytics(
    request: Request,
    actor: Annotated[dict, Depends(access)],
    pool: Annotated[AsyncConnectionPool, Depends(get_db)],
    query: Annotated[AnalyticsQuery, Query()],
) -> Response:
    if len(request.query_params) != len(request.query_params.multi_items()):
        raise HTTPException(422, "Invalid analytics range")
    payload = await read_analytics(pool, UUID(actor["id"]), query)
    return Response(payload, media_type="application/json")
