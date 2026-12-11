import logging
from typing import Annotated, Literal
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from psycopg_pool import AsyncConnectionPool, PoolClosed, PoolTimeout, TooManyRequests

from app.auth import require_role
from app.core.observability import log_dependency_failure
from app.db import DATABASE_UNAVAILABLE_ERRORS, get_db
from app.schemas.admin_workspaces import (
    AIOperationsOut,
    AdminDocumentListOut,
    DocumentStatus,
)
from app.schemas.documents import DocumentVisibility
from app.schemas.orders import (
    AdminRefundReconcileIn,
    AdminRefundReconcileOut,
    AdminReturnDispositionIn,
    ReturnOut,
)
from app.services import refunds as refunds_service
from app.services import returns as returns_service
from app.services.admin_workspaces import read_ai_operations, read_documents

logger = logging.getLogger(__name__)
_NO_STORE = {"Cache-Control": "private, no-store"}
workspace_access = require_role("admin")
_DOCUMENT_QUERY = frozenset({"limit", "offset", "status", "visibility", "id"})


class WorkspaceRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def no_store(request: Request):
            detail = (
                "AI operations unavailable"
                if request.url.path.endswith("/ai-operations")
                else (
                    "Return disposition unavailable"
                    if "/returns/" in request.url.path
                    else (
                        "Refund reconciliation unavailable"
                        if request.url.path.endswith("/refunds/reconcile")
                        else "Documents unavailable"
                    )
                )
            )
            try:
                response = await handler(request)
            except HTTPException as exc:
                exc.headers = {**(exc.headers or {}), **_NO_STORE}
                raise
            except (*DATABASE_UNAVAILABLE_ERRORS, PoolTimeout, PoolClosed, TooManyRequests) as exc:
                log_dependency_failure(logger, "database_unavailable", exc)
                response = JSONResponse(
                    {"detail": detail}, status_code=503, headers={"Retry-After": "1"}
                )
            except psycopg.Error as exc:
                log_dependency_failure(logger, "database_unavailable", exc)
                response = JSONResponse({"detail": detail}, status_code=500)
            response.headers.update(_NO_STORE)
            return response

        return no_store


router = APIRouter(prefix="/admin", tags=["admin"], route_class=WorkspaceRoute)


def _reject_unknown(request: Request, allowed: frozenset[str]) -> None:
    keys = [key for key, _ in request.query_params.multi_items()]
    if len(keys) != len(set(keys)) or set(keys) - allowed:
        raise HTTPException(422, "Invalid query parameters")


@router.get("/documents", response_model=AdminDocumentListOut)
async def document_list(
    request: Request,
    actor: Annotated[dict, Depends(workspace_access)],
    pool: Annotated[AsyncConnectionPool, Depends(get_db)],
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0, le=100000)] = 0,
    status: Annotated[DocumentStatus | None, Query()] = None,
    visibility: Annotated[DocumentVisibility | None, Query()] = None,
    id: Annotated[UUID | None, Query()] = None,
) -> AdminDocumentListOut:
    _reject_unknown(request, _DOCUMENT_QUERY)
    return await read_documents(
        pool,
        UUID(actor["id"]),
        limit=limit,
        offset=offset,
        status=status,
        visibility=visibility,
        document_id=id,
    )


@router.get("/ai-operations", response_model=AIOperationsOut)
async def ai_operations(
    request: Request,
    actor: Annotated[dict, Depends(workspace_access)],
    pool: Annotated[AsyncConnectionPool, Depends(get_db)],
) -> AIOperationsOut:
    _reject_unknown(request, frozenset())
    return await read_ai_operations(pool, UUID(actor["id"]))


@router.post("/returns/{return_id}/disposition", response_model=ReturnOut)
async def dispose_return(
    return_id: UUID,
    payload: AdminReturnDispositionIn,
    actor: Annotated[dict, Depends(workspace_access)],
    pool: Annotated[AsyncConnectionPool, Depends(get_db)],
) -> ReturnOut:
    # Administrator identity comes exclusively from the verified Supabase JWT.
    admin_id = UUID(actor["id"])
    async with pool.connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cursor:
                row = await returns_service.dispose_return(
                    cursor,
                    admin_id=admin_id,
                    return_id=return_id,
                    disposition=payload.disposition,
                )
    return ReturnOut(**row)


@router.post("/refunds/reconcile", response_model=AdminRefundReconcileOut)
async def reconcile_refunds(
    actor: Annotated[dict, Depends(workspace_access)],
    pool: Annotated[AsyncConnectionPool, Depends(get_db)],
    payload: AdminRefundReconcileIn | None = None,
) -> AdminRefundReconcileOut:
    # Administrator identity comes exclusively from the verified Supabase JWT.
    admin_id = UUID(actor["id"])
    limit = payload.limit if payload is not None else 50
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            settled = await refunds_service.reconcile_unsettled_refunds(
                cursor,
                actor_id=admin_id,
                limit=limit,
            )
    return AdminRefundReconcileOut(settled_count=len(settled), items=settled)
