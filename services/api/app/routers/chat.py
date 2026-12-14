"""Phase 7 customer chat HTTP surface.

Customer-only: ``require_role("customer")`` resolves the identity from
the JWT subject and the database profile. No administrator path exists,
and the request body never carries ``user_id``, ``role``, citations or
assistant content (``extra="forbid"``).

Routes:

* ``GET  /conversations``                          conversation list
* ``GET  /conversations/{id}``                     one conversation
* ``GET  /conversations/{id}/messages``            history (latest page)
* ``POST /conversations/{id}/messages``            send (SSE)
* ``POST /messages/{id}/feedback``                 rating upsert

The send endpoint prepares the user message *before* the response
starts, so every admission, idempotency and ownership failure is a plain
sanitized JSON error. Once the stream has started, failures become SSE
``error`` events instead (see :mod:`app.services.chat`).
"""

import asyncio
import logging
import uuid
from typing import Annotated, AsyncGenerator

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from psycopg_pool import AsyncConnectionPool
from starlette.types import Receive, Scope, Send

from app.auth import require_role
from app.core.config import get_settings
from app.core.observability import log_dependency_failure
from app.core.provider_concurrency import ProviderLimiters, get_provider_limiters
from app.core.admission import admit_attempt
from app.db import DATABASE_UNAVAILABLE_ERRORS, get_db
from app.schemas.chat import (
    ChatIn,
    ChatMessageIn,
    ConfirmationCardOut,
    ConfirmationListOut,
    ConversationListOut,
    ConversationOut,
    FeedbackIn,
    FeedbackOut,
    MessageListOut,
)
from app.services import chat as chat_service
from app.services import rag as rag_service
from app.services.chat_graph import ChatGraph
from app.services.embeddings import EmbeddingProvider
from app.services.generation import GenerationProvider


logger = logging.getLogger(__name__)


class ChatStreamResponse(StreamingResponse):
    def __init__(
        self,
        stream: AsyncGenerator[bytes, None],
        lease: chat_service.ChatLease,
        observation: chat_service.ChatObservation,
    ):
        super().__init__(
            stream,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
            },
        )
        self.stream = stream
        self.lease = lease
        self.observation = observation

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # A failed header write may never enter the generator, and a
            # failed body write may leave it suspended at a yield.
            try:
                await self.stream.aclose()
            finally:
                self.observation.finish(chat_service.OUTCOME_DELIVERY_FAILED)
                await self.lease.release()


class ChatRoute(APIRoute):
    """Observe dependency failures too, and never echo validation input."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def sanitized_handler(request: Request):
            observation = chat_service.ChatObservation()
            request.state.chat_observation = observation
            try:
                response = await handler(request)
            except RequestValidationError:
                observation.finish(chat_service.OUTCOME_FAILED)
                return JSONResponse(
                    status_code=422,
                    content={
                        "detail": [
                            {
                                "type": "invalid_chat_request",
                                "loc": ["request"],
                                "msg": (
                                    "Provide valid chat request fields."
                                ),
                            }
                        ]
                    },
                )
            except asyncio.CancelledError:
                observation.finish(chat_service.OUTCOME_CANCELLED)
                raise
            except HTTPException as exc:
                observation.finish(
                    chat_service.OUTCOME_OWNERSHIP_DENIED
                    if exc.status_code == 404
                    else chat_service.OUTCOME_FAILED
                )
                raise
            except DATABASE_UNAVAILABLE_ERRORS:
                observation.finish(chat_service.OUTCOME_FAILED)
                raise
            except Exception as exc:
                observation.finish(chat_service.OUTCOME_FAILED)
                log_dependency_failure(logger, "chat_pre_stream", exc)
                raise HTTPException(
                    status_code=500,
                    detail="An internal error occurred.",
                ) from None

            if not isinstance(response, ChatStreamResponse):
                observation.finish(chat_service.OUTCOME_SUCCEEDED)
            return response

        return sanitized_handler


router = APIRouter(
    prefix="/conversations",
    tags=["chat"],
    route_class=ChatRoute,
)
feedback_router = APIRouter(
    prefix="/messages",
    tags=["chat"],
    route_class=ChatRoute,
)

# Customer-only: the AI chat is never available to administrators.
customer_access = require_role("customer")


def get_chat_graph(request: Request) -> ChatGraph:
    return request.app.state.chat_graph


def _message_payloads(rows: list[dict]) -> list[dict]:
    return [chat_service.message_payload(row) for row in rows]


@router.get("", response_model=ConversationListOut)
async def list_conversations(
    current_user: Annotated[dict, Depends(customer_access)],
    pool: Annotated[AsyncConnectionPool, Depends(get_db)],
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    user_id = uuid.UUID(current_user["id"])

    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            items, total = await chat_service.list_conversations(
                cursor,
                user_id=user_id,
                limit=limit,
                offset=offset,
            )

    return ConversationListOut(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/{conversation_id}", response_model=ConversationOut)
async def get_conversation(
    conversation_id: uuid.UUID,
    current_user: Annotated[dict, Depends(customer_access)],
    pool: Annotated[AsyncConnectionPool, Depends(get_db)],
):
    user_id = uuid.UUID(current_user["id"])

    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            conversation = await chat_service.get_conversation(
                cursor,
                user_id=user_id,
                conversation_id=conversation_id,
            )

    return conversation


@router.get("/{conversation_id}/messages", response_model=MessageListOut)
async def list_messages(
    conversation_id: uuid.UUID,
    current_user: Annotated[dict, Depends(customer_access)],
    pool: Annotated[AsyncConnectionPool, Depends(get_db)],
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    """History page; ``offset=0`` is the newest page (oldest-first order)."""

    user_id = uuid.UUID(current_user["id"])

    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            items, total = await chat_service.list_messages(
                cursor,
                user_id=user_id,
                conversation_id=conversation_id,
                limit=limit,
                offset=offset,
            )

    return MessageListOut(
        items=_message_payloads(items),
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/{conversation_id}/confirmations", response_model=ConfirmationListOut)
async def list_confirmations(
    conversation_id: uuid.UUID,
    current_user: Annotated[dict, Depends(customer_access)],
    pool: Annotated[AsyncConnectionPool, Depends(get_db)],
):
    """List durable confirmation cards and verified receipts for an owned conversation."""
    user_id = uuid.UUID(current_user["id"])

    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            items = await chat_service.list_conversation_confirmations(
                cursor,
                user_id=user_id,
                conversation_id=conversation_id,
            )

    return ConfirmationListOut(items=items)


@router.post("/{conversation_id}/messages")
async def send_message(
    conversation_id: uuid.UUID,
    payload: ChatMessageIn,
    request: Request,
    current_user: Annotated[dict, Depends(customer_access)],
    pool: Annotated[AsyncConnectionPool, Depends(get_db)],
    embedding_provider: Annotated[
        EmbeddingProvider,
        Depends(rag_service.get_query_embedding_provider),
    ],
    generation_provider: Annotated[
        GenerationProvider,
        Depends(rag_service.get_generation_provider),
    ],
    limiters: Annotated[
        ProviderLimiters,
        Depends(get_provider_limiters),
    ],
    graph: Annotated[ChatGraph, Depends(get_chat_graph)],
):
    user_id = uuid.UUID(current_user["id"])
    observation = request.state.chat_observation

    chat_in = ChatIn(
        conversation_id=conversation_id,
        client_message_id=payload.client_message_id,
        message=payload.message,
        product_id=payload.product_id,
        order_id=payload.order_id,
        confirmation=payload.confirmation,
    )

    deadline_at = asyncio.get_running_loop().time() + get_settings().rag_request_deadline_seconds + 20
    budget = asyncio.timeout_at(deadline_at)
    try:
        async with budget:
            await admit_attempt(pool, "chat_attempt", user_id)
            prepared = await chat_service.prepare_chat(
                pool,
                user_id=user_id,
                payload=chat_in,
                admission=chat_service.get_chat_admission(),
                observation=observation,
            )
    except TimeoutError:
        if not budget.expired():
            raise
        raise HTTPException(504, "The request exceeded its time limit") from None

    return ChatStreamResponse(
        chat_service.stream_chat(
            pool,
            embedding_provider,
            generation_provider,
            limiters,
            user_id=user_id,
            prepared=prepared,
            observation=observation,
            graph=graph,
            deadline_at=deadline_at,
        ),
        prepared.lease,
        observation,
    )


@feedback_router.post(
    "/{message_id}/feedback",
    response_model=FeedbackOut,
)
async def set_feedback(
    message_id: uuid.UUID,
    payload: FeedbackIn,
    current_user: Annotated[dict, Depends(customer_access)],
    pool: Annotated[AsyncConnectionPool, Depends(get_db)],
):
    user_id = uuid.UUID(current_user["id"])
    result = await chat_service.set_feedback(
        pool,
        user_id=user_id,
        message_id=message_id,
        rating=payload.rating,
    )

    return FeedbackOut(**result)
