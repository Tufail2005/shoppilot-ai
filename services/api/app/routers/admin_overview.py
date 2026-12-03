import logging
from typing import Annotated
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from psycopg_pool import AsyncConnectionPool, PoolClosed, PoolTimeout, TooManyRequests

from app.auth import require_role
from app.core.observability import log_dependency_failure
from app.db import DATABASE_UNAVAILABLE_ERRORS, get_db
from app.schemas.admin_overview import AdminOverviewOut
from app.services.admin_overview import read_overview

logger = logging.getLogger(__name__)
_NO_STORE = {"Cache-Control": "private, no-store"}
overview_access = require_role("admin")


class OverviewRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def no_store(request: Request):
            try:
                response = await handler(request)
            except HTTPException as exc:
                exc.headers = {**(exc.headers or {}), **_NO_STORE}
                raise
            except (*DATABASE_UNAVAILABLE_ERRORS, PoolTimeout, PoolClosed, TooManyRequests) as exc:
                log_dependency_failure(logger, "database_unavailable", exc)
                response = JSONResponse(
                    {"detail": "Overview unavailable"}, status_code=503,
                    headers={"Retry-After": "1"},
                )
            except psycopg.Error as exc:
                log_dependency_failure(logger, "database_unavailable", exc)
                response = JSONResponse({"detail": "Overview unavailable"}, status_code=500)
            response.headers.update(_NO_STORE)
            return response

        return no_store


router = APIRouter(prefix="/admin", tags=["admin"], route_class=OverviewRoute)


@router.get("/overview", response_model=AdminOverviewOut)
async def overview(
    actor: Annotated[dict, Depends(overview_access)],
    pool: Annotated[AsyncConnectionPool, Depends(get_db)],
) -> AdminOverviewOut:
    return await read_overview(pool, UUID(actor["id"]))
