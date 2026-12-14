"""Customer chat orchestration and committed-message delivery.

The service connects the existing Phase 6 RAG pipeline to the persistent
``conversations`` / ``messages`` / ``feedback`` tables. It deliberately
does not duplicate retrieval, prompting, generation, citation validation,
provider admission, retries or deadlines: :func:`app.services.rag.answer_query`
is called in-process and its guarantees are inherited unchanged.

Transaction boundaries
----------------------

* ``prepare_chat``: one short transaction creates/reuses the
  conversation, acquires process-local single-flight admission, inserts
  the user message and bumps recency. It commits before any provider
  call.
* ``stream_chat``: no database connection is held while Gemini runs.
* ``persist_assistant``: one short transaction inserts the validated
  assistant message and bumps recency.
* ``set_feedback``: one short transaction verifies ownership and upserts
  the rating.

Admission is process-local, matching the supported single-worker
deployment. It prevents redundant provider work for the same
conversation; database uniqueness remains the final backstop across
processes. No advisory lock, distributed lock, queue or Redis is used.

Never stream or persist raw model output: only the validated
:class:`~app.services.generation.RagAnswer` reaches the database and the
client.
"""

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass
from typing import AsyncGenerator

from anyio import CancelScope
from anyio.lowlevel import checkpoint_if_cancelled
from fastapi import HTTPException, status
from psycopg import AsyncCursor
from psycopg_pool import AsyncConnectionPool, PoolClosed, PoolTimeout, TooManyRequests

from app.core import admission as durable_admission
from app.core.observability import log_dependency_failure, log_stage_event
from app.core.observability import provider_metrics as _metrics
from app.core.provider_concurrency import ProviderLimiters
from app.db import DATABASE_UNAVAILABLE_ERRORS
from app.repositories import confirmations as confirmations_repository
from app.repositories import conversations as conversations_repository
from app.repositories import checkpoints, conversation_memory, products as products_repository, tool_runs
from app.repositories import feedback as feedback_repository
from app.repositories import messages as messages_repository
from app.schemas.chat import ChatIn, ConfirmationActionIn, MessageOut, parse_citations
from app.services import chat_tools, ownership
from app.services import rag as rag_service
from app.services.chat_graph import (
    ChatGraph,
    CheckpointUnavailable,
    ConfirmationOutcomeNotice,
    DEFAULT_CONFIRMATION_RECEIPT_VERIFIERS,
    Execution,
)
from app.services.conversation_memory import MemoryWork, observe
from app.services.rag_prompt import INSUFFICIENT_EVIDENCE_MESSAGE
from app.services.ai_context import (
    AIContext,
    AIContextError,
    ConversationScopeDenied,
    build_customer_request_context,
)
from app.services.embeddings import EmbeddingProvider
from app.services.generation import GenerationProvider, RagAnswer


logger = logging.getLogger(__name__)


DETAIL_CONVERSATION_NOT_FOUND = "Conversation not found"
DETAIL_MESSAGE_NOT_FOUND = "Message not found"
DETAIL_CHAT_BUSY = (
    "Another message is already being processed for this conversation"
)
DETAIL_MESSAGE_CONFLICT = (
    "This message id was already used with different content"
)
DETAIL_FEEDBACK_NOT_ALLOWED = "Feedback is only allowed on assistant messages"
DETAIL_CHAT_CAPACITY = "Chat capacity is temporarily exhausted"
DETAIL_PERSISTENCE_FAILED = "The message could not be saved"
DETAIL_GENERATION_FAILED = "The answer could not be generated"
DETAIL_FORBIDDEN = "Insufficient permissions"

SSE_ERROR_GENERATION_UNAVAILABLE = "generation_unavailable"
SSE_ERROR_GENERATION_TIMEOUT = "generation_timeout"
SSE_ERROR_PROVIDER_CAPACITY = "provider_capacity"
SSE_ERROR_DATABASE_UNAVAILABLE = "database_unavailable"
SSE_ERROR_PERSISTENCE_FAILED = "persistence_failed"
SSE_ERROR_INTERNAL = "internal_error"

SSE_ERROR_MESSAGES = {
    SSE_ERROR_GENERATION_UNAVAILABLE: DETAIL_GENERATION_FAILED,
    SSE_ERROR_GENERATION_TIMEOUT: "The request exceeded its time limit",
    SSE_ERROR_PROVIDER_CAPACITY: "The provider is temporarily at capacity",
    SSE_ERROR_DATABASE_UNAVAILABLE: "Database temporarily unavailable",
    SSE_ERROR_PERSISTENCE_FAILED: DETAIL_PERSISTENCE_FAILED,
    SSE_ERROR_INTERNAL: DETAIL_GENERATION_FAILED,
}

# One heartbeat comment while generation is pending.
HEARTBEAT_SECONDS = 15.0
GRAPH_SETTLE_SECONDS = 2.0

# Process-local admission cap. Provider concurrency is far smaller, so
# this only bounds the registry itself.
MAX_ACTIVE_CHAT_SENDS = 256

TITLE_MAX_LENGTH = 60

# Bounded metric vocabularies (mirrored in app.core.observability).
OUTCOME_SUCCEEDED = "succeeded"
OUTCOME_FAILED = "failed"
OUTCOME_CANCELLED = "cancelled"
OUTCOME_DUPLICATE_REPLAY = "duplicate_replay"
OUTCOME_CONTENT_CONFLICT = "content_conflict"
OUTCOME_CONVERSATION_BUSY = "conversation_busy"
OUTCOME_ADMISSION_CAPACITY = "admission_capacity"
OUTCOME_DELIVERY_FAILED = "delivery_failed"
OUTCOME_PERSISTENCE_FAILED = "persistence_failed"
OUTCOME_OWNERSHIP_DENIED = "ownership_denied"


class ChatBusy(Exception):
    """Another logical send is already active for this conversation."""


class ChatCapacity(Exception):
    """The process-local admission registry is at capacity."""


class ChatLease:
    """One held admission slot; ``release`` is idempotent."""

    def __init__(
        self,
        registry: "ChatAdmissionRegistry",
        conversation_id: uuid.UUID,
        request_id: uuid.UUID,
    ) -> None:
        self._registry = registry
        self._conversation_id = conversation_id
        self._request_id = request_id
        self._released = False
        self.durable: tuple[AsyncConnectionPool, uuid.UUID] | None = None

    async def release(self) -> None:
        if self._conversation_id not in self._registry._settling:
            self._release()
            if self.durable is not None:
                pool, token = self.durable
                self.durable = None
                await durable_admission.release(pool, token)

    def _release(self) -> None:
        if self._released:
            return
        self._released = True
        self._registry._release(self._conversation_id, self._request_id)

    async def settle_graph(self, task: asyncio.Task) -> None:
        self._registry._settling[self._conversation_id] = task
        task.cancel()
        task.add_done_callback(self._graph_settled)
        with CancelScope(shield=True):
            done, _ = await asyncio.wait({task}, timeout=GRAPH_SETTLE_SECONDS)
        if not done:
            observe("graph_cleanup", "timeout")
            logger.warning("Chat graph cleanup exceeded its wait; admission is retained")

    def _graph_settled(self, _task: asyncio.Task) -> None:
        self._registry._settling.pop(self._conversation_id, None)
        self._release()
        if self.durable is not None:
            asyncio.create_task(self.release())


class ChatAdmissionRegistry:
    """At most one active logical send per conversation (per process).

    There is no waiting: a second send is rejected immediately so the
    caller receives a stable 409 instead of holding a request open.

    The registry is touched only from the application event loop, and
    neither :meth:`acquire` nor :meth:`release` awaits between reading
    and writing ``_active``, so no lock is needed and no loop is bound.
    """

    def __init__(self, *, max_active: int = MAX_ACTIVE_CHAT_SENDS) -> None:
        self._max_active = max_active
        self._active: dict[uuid.UUID, uuid.UUID] = {}
        self._settling: dict[uuid.UUID, asyncio.Task] = {}

    @property
    def active_count(self) -> int:
        return len(self._active)

    async def acquire(
        self,
        conversation_id: uuid.UUID,
        request_id: uuid.UUID,
    ) -> ChatLease:
        if conversation_id in self._active:
            raise ChatBusy()
        if len(self._active) >= self._max_active:
            raise ChatCapacity()
        self._active[conversation_id] = request_id

        return ChatLease(self, conversation_id, request_id)

    async def release(
        self,
        conversation_id: uuid.UUID,
        request_id: uuid.UUID,
    ) -> None:
        self._release(conversation_id, request_id)

    def _release(self, conversation_id: uuid.UUID, request_id: uuid.UUID) -> None:
        if self._active.get(conversation_id) == request_id:
            del self._active[conversation_id]


# One registry per process: the supported deployment is a single worker.
# A multi-worker deployment still relies on the database uniqueness
# backstop for correctness (documented in the module docstring).
_admission = ChatAdmissionRegistry()


def get_chat_admission() -> ChatAdmissionRegistry:
    return _admission


class ChatObservation:
    """Exactly one terminal chat metric observation per request."""

    def __init__(self) -> None:
        self._started = time.monotonic()
        self._finished = False

    @property
    def finished(self) -> bool:
        return self._finished

    def finish(self, outcome: str) -> None:
        if self._finished:
            return
        self._finished = True

        labels = {"outcome": outcome}

        try:
            _metrics.record_counter("chat_requests_total", labels)
            _metrics.record_duration(
                "chat_request_seconds",
                labels,
                time.monotonic() - self._started,
            )
        except Exception:  # pragma: no cover - metrics must be invisible
            pass


@dataclass(slots=True)
class PreparedChat:
    conversation: dict
    user_message: dict
    existing_reply: dict | None
    is_new_user_message: bool
    context: AIContext
    lease: ChatLease
    product_id: uuid.UUID | None = None
    order_id: uuid.UUID | None = None
    confirmation_action: ConfirmationActionIn | None = None


def derive_title(message: str) -> str:
    """Deterministic first-message title; no extra model call."""

    normalized = " ".join(message.split())

    if len(normalized) <= TITLE_MAX_LENGTH:
        return normalized

    return normalized[: TITLE_MAX_LENGTH - 3] + "..."


def _record_persistence_failure(stage: str) -> None:
    try:
        _metrics.record_counter(
            "chat_persistence_failures_total", {"stage": stage}
        )
    except Exception:  # pragma: no cover
        pass


def _record_ownership_denial(surface: str) -> None:
    try:
        _metrics.record_counter(
            "chat_ownership_denials_total", {"surface": surface}
        )
    except Exception:  # pragma: no cover
        pass


async def _release_quietly(lease: ChatLease | None) -> None:
    if lease is not None:
        await lease.release()


def _citation_payload(citation) -> dict:
    return {
        "number": citation.number,
        "chunk_id": str(citation.chunk_id),
        "document_id": str(citation.document_id),
        "document_title": citation.document_title,
        "chunk_index": citation.chunk_index,
    }


def message_payload(row: dict) -> dict:
    """Serialize one stored message for HTTP/SSE; citations are validated."""

    return MessageOut(
        id=row["id"],
        role=row["role"],
        content=row["content"],
        citations=parse_citations(row.get("citations")),
        created_at=row["created_at"],
        feedback_rating=row.get("feedback_rating"),
        client_message_id=row.get("client_message_id"),
        reply_to_message_id=row.get("reply_to_message_id"),
    ).model_dump(mode="json")


def sse_event(event: str, data: dict) -> bytes:
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event}\ndata: {payload}\n\n".encode("utf-8")


async def prepare_chat(
    pool: AsyncConnectionPool,
    *,
    user_id: uuid.UUID,
    payload: ChatIn,
    admission: ChatAdmissionRegistry,
    observation: ChatObservation,
) -> PreparedChat:
    """Create/reuse the conversation and persist the user message.

    Admission is acquired before the transaction commits, so a rejected
    concurrent send cannot create an empty conversation or a user
    message.
    """

    lease: ChatLease | None = None

    try:
        async with pool.connection() as conn:
            async with conn.transaction():
                async with conn.cursor() as cursor:
                    await conversations_repository.create_if_absent(
                        cursor,
                        conversation_id=payload.conversation_id,
                        user_id=user_id,
                        title=derive_title(payload.message),
                    )

                    conversation = (
                        await conversations_repository.get_conversation(
                            cursor,
                            conversation_id=payload.conversation_id,
                            user_id=user_id,
                        )
                    )

                    if conversation is None:
                        observation.finish(OUTCOME_OWNERSHIP_DENIED)
                        _record_ownership_denial("chat")
                        raise HTTPException(
                            status_code=status.HTTP_404_NOT_FOUND,
                            detail=DETAIL_CONVERSATION_NOT_FOUND,
                        )

                    try:
                        context = await build_customer_request_context(
                            cursor,
                            user_id=user_id,
                            conversation_id=payload.conversation_id,
                        )
                    except ConversationScopeDenied:
                        observation.finish(OUTCOME_OWNERSHIP_DENIED)
                        _record_ownership_denial("chat")
                        raise HTTPException(
                            status_code=status.HTTP_404_NOT_FOUND,
                            detail=DETAIL_CONVERSATION_NOT_FOUND,
                        ) from None
                    except AIContextError:
                        observation.finish(OUTCOME_FAILED)
                        raise HTTPException(
                            status_code=status.HTTP_403_FORBIDDEN,
                            detail=DETAIL_FORBIDDEN,
                        ) from None

                    try:
                        lease = await admission.acquire(
                            payload.conversation_id,
                            payload.client_message_id,
                        )
                    except ChatBusy:
                        observation.finish(OUTCOME_CONVERSATION_BUSY)
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail=DETAIL_CHAT_BUSY,
                        ) from None
                    except ChatCapacity:
                        observation.finish(OUTCOME_ADMISSION_CAPACITY)
                        raise HTTPException(
                            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail=DETAIL_CHAT_CAPACITY,
                            headers={"Retry-After": "1"},
                        ) from None

                    existing = (
                        await messages_repository.get_by_client_message_id(
                            cursor,
                            conversation_id=payload.conversation_id,
                            client_message_id=payload.client_message_id,
                        )
                    )

                    if existing is not None:
                        if existing["content"] != payload.message:
                            observation.finish(OUTCOME_CONTENT_CONFLICT)
                            raise HTTPException(
                                status_code=status.HTTP_409_CONFLICT,
                                detail=DETAIL_MESSAGE_CONFLICT,
                            )

                        reply = await messages_repository.get_owned_reply(
                            cursor,
                            conversation_id=payload.conversation_id,
                            reply_to_message_id=existing["id"],
                            user_id=user_id,
                        )
                        if reply is None:
                            lease.durable = (pool, await durable_admission.acquire(
                                cursor, "interactive", user_id, conversation=payload.conversation_id,
                            ))

                        return PreparedChat(
                            conversation=conversation,
                            user_message=existing,
                            existing_reply=reply,
                            is_new_user_message=False,
                            context=context,
                            lease=lease,
                            product_id=payload.product_id,
                            order_id=payload.order_id,
                            confirmation_action=payload.confirmation,
                        )

                    inserted = await messages_repository.insert_user_message(
                        cursor,
                        conversation_id=payload.conversation_id,
                        content=payload.message,
                        client_message_id=payload.client_message_id,
                    )

                    if inserted is None:
                        # A concurrent request won the insert. Re-read and
                        # apply the same content comparison.
                        existing = (
                            await messages_repository.get_by_client_message_id(
                                cursor,
                                conversation_id=payload.conversation_id,
                                client_message_id=payload.client_message_id,
                            )
                        )

                        if existing is None:
                            observation.finish(OUTCOME_PERSISTENCE_FAILED)
                            _record_persistence_failure("user_message")
                            raise HTTPException(
                                status_code=(
                                    status.HTTP_503_SERVICE_UNAVAILABLE
                                ),
                                detail=DETAIL_PERSISTENCE_FAILED,
                            )

                        if existing["content"] != payload.message:
                            observation.finish(OUTCOME_CONTENT_CONFLICT)
                            raise HTTPException(
                                status_code=status.HTTP_409_CONFLICT,
                                detail=DETAIL_MESSAGE_CONFLICT,
                            )

                        reply = await messages_repository.get_owned_reply(
                            cursor,
                            conversation_id=payload.conversation_id,
                            reply_to_message_id=existing["id"],
                            user_id=user_id,
                        )
                        if reply is None:
                            lease.durable = (pool, await durable_admission.acquire(
                                cursor, "interactive", user_id, conversation=payload.conversation_id,
                            ))

                        return PreparedChat(
                            conversation=conversation,
                            user_message=existing,
                            existing_reply=reply,
                            is_new_user_message=False,
                            context=context,
                            lease=lease,
                            product_id=payload.product_id,
                            order_id=payload.order_id,
                            confirmation_action=payload.confirmation,
                        )

                    await durable_admission.admit(cursor, "chat_send", user_id)
                    lease.durable = (pool, await durable_admission.acquire(
                        cursor, "interactive", user_id, conversation=payload.conversation_id,
                    ))
                    touched = await conversations_repository.touch(
                        cursor,
                        conversation_id=payload.conversation_id,
                        user_id=user_id,
                    )

                    if touched == 0:
                        observation.finish(OUTCOME_PERSISTENCE_FAILED)
                        _record_persistence_failure("user_message")
                        raise HTTPException(
                            status_code=status.HTTP_404_NOT_FOUND,
                            detail=DETAIL_CONVERSATION_NOT_FOUND,
                        )

                    return PreparedChat(
                        conversation=conversation,
                        user_message=inserted,
                        existing_reply=None,
                        is_new_user_message=True,
                        context=context,
                        lease=lease,
                        product_id=payload.product_id,
                        order_id=payload.order_id,
                        confirmation_action=payload.confirmation,
                    )
    except HTTPException:
        await _release_quietly(lease)
        raise
    except DATABASE_UNAVAILABLE_ERRORS:
        # The commit may have succeeded even though the client saw an
        # error. Keep admission during the fresh read so a retry cannot
        # complete while this request is reconciling stale reply state.
        reconciled = None
        try:
            if lease is not None:
                reconciled = await _reconcile_user_message(
                    pool,
                    user_id=user_id,
                    payload=payload,
                )
        except HTTPException as exc:
            await _release_quietly(lease)
            observation.finish(
                OUTCOME_CONTENT_CONFLICT
                if exc.status_code == status.HTTP_409_CONFLICT
                else OUTCOME_FAILED
            )
            raise
        except DATABASE_UNAVAILABLE_ERRORS:
            pass
        except BaseException:
            await _release_quietly(lease)
            raise

        if reconciled is None or lease is None:
            await _release_quietly(lease)
            observation.finish(OUTCOME_PERSISTENCE_FAILED)
            _record_persistence_failure("user_message")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=DETAIL_PERSISTENCE_FAILED,
            ) from None

        conversation, user_message, reply, context = reconciled
        return PreparedChat(
            conversation=conversation,
            user_message=user_message,
            existing_reply=reply,
            is_new_user_message=False,
            context=context,
            lease=lease,
            product_id=payload.product_id,
            order_id=payload.order_id,
            confirmation_action=payload.confirmation,
        )
    except BaseException:
        # Any other failure (including cancellation) must not strand the
        # admission slot.
        await _release_quietly(lease)
        raise


async def _reconcile_user_message(
    pool: AsyncConnectionPool,
    *,
    user_id: uuid.UUID,
    payload: ChatIn,
) -> tuple[dict, dict, dict | None, AIContext] | None:
    """Resolve an ambiguous user-message commit with full verification."""

    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            conversation = await conversations_repository.get_conversation(
                cursor,
                conversation_id=payload.conversation_id,
                user_id=user_id,
            )

            if conversation is None:
                return None

            existing = await messages_repository.get_by_client_message_id(
                cursor,
                conversation_id=payload.conversation_id,
                client_message_id=payload.client_message_id,
            )

            if existing is None:
                return None

            if existing["content"] != payload.message:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=DETAIL_MESSAGE_CONFLICT,
                )

            owned = await messages_repository.get_owned_message(
                cursor,
                conversation_id=payload.conversation_id,
                message_id=existing["id"],
                user_id=user_id,
            )

            if owned is None or owned["role"] != "user":
                return None

            context = await build_customer_request_context(
                cursor,
                user_id=user_id,
                conversation_id=payload.conversation_id,
            )

            reply = await messages_repository.get_owned_reply(
                cursor,
                conversation_id=payload.conversation_id,
                reply_to_message_id=owned["id"],
                user_id=user_id,
            )

            return conversation, owned, reply, context


async def persist_assistant(
    pool: AsyncConnectionPool,
    *,
    user_id: uuid.UUID,
    conversation_id: uuid.UUID,
    user_message_id: uuid.UUID,
    content: str,
    citations: list[dict],
    business_evidence: chat_tools.Evidence | None = None,
    business_reference_kind: str | None = None,
    business_reference_ids: tuple[uuid.UUID, ...] = (),
    attempt_id: uuid.UUID | None = None,
    deadline_at: float | None = None,
) -> dict:
    """Persist the validated answer and bump recency atomically."""

    loop = asyncio.get_running_loop()
    write_deadline = min(deadline_at, loop.time() + 3) if deadline_at is not None else None
    try:
        async with asyncio.timeout_at(write_deadline), pool.connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute("SET LOCAL lock_timeout = '1s'")
                authorization = await _lock_assistant_scope(
                    cursor, user_id, conversation_id, citations, business_evidence,
                )
                if authorization == "role_denied":
                    raise HTTPException(403, DETAIL_FORBIDDEN)
                if authorization == "ownership_denied":
                    raise HTTPException(404, DETAIL_CONVERSATION_NOT_FOUND)
                if authorization == "evidence_denied":
                    content, citations = INSUFFICIENT_EVIDENCE_MESSAGE, []
                elif authorization == "resource_denied":
                    content, citations = chat_tools.RESOURCE_UNAVAILABLE, []
                    business_evidence, business_reference_kind, business_reference_ids = None, None, ()
                elif authorization != "allowed":
                    raise _PersistenceError()
                references = (
                    dict(business_reference_kind=business_reference_kind, business_reference_ids=business_reference_ids)
                    if business_reference_ids else {}
                )
                await checkpoint_if_cancelled()
                reply = await messages_repository.insert_assistant_message(
                    cursor, conversation_id=conversation_id, content=content,
                    citations=citations, reply_to_message_id=user_message_id, **references,
                )
                if reply is None:
                    reply = await messages_repository.get_owned_reply(
                        cursor, conversation_id=conversation_id, reply_to_message_id=user_message_id, user_id=user_id,
                    )
                    if not _reply_matches(
                        reply, conversation_id=conversation_id, user_message_id=user_message_id,
                        content=content, citations=citations, **references,
                    ):
                        raise _PersistenceError()
                elif not await conversations_repository.touch(cursor, conversation_id=conversation_id, user_id=user_id):
                    raise _PersistenceError()
                elif authorization == "allowed" and attempt_id is not None:
                    await checkpoints.publish_context(
                        cursor, conversation_id=conversation_id, user_message_id=user_message_id,
                        attempt_id=attempt_id,
                    )
            await checkpoint_if_cancelled()
            with CancelScope(shield=True):
                await conn.commit()
            return reply
    except _PersistenceError:
        raise
    except (TimeoutError, *DATABASE_UNAVAILABLE_ERRORS):
        # Ambiguous commit: verify ownership, role, content and linkage.
        try:
            async with asyncio.timeout_at(deadline_at):
                reconciled = await _reconcile_assistant(
                    pool, user_id=user_id, conversation_id=conversation_id,
                    user_message_id=user_message_id, content=content, citations=citations,
                    business_evidence=business_evidence, business_reference_kind=business_reference_kind,
                    business_reference_ids=business_reference_ids,
                )
        except (TimeoutError, *DATABASE_UNAVAILABLE_ERRORS):
            reconciled = None

        if reconciled is None:
            observe("reconcile", "failed")
            raise _PersistenceError() from None

        observe("reconcile", "ok")
        return reconciled


class _PersistenceError(Exception):
    """Sanitized internal marker: the assistant row was not confirmed."""


async def _lock_assistant_scope(cursor, user_id, conversation_id, citations, evidence):
    if evidence is not None:
        if citations:
            raise _PersistenceError()
        return await tool_runs.lock_commerce(cursor, user_id, conversation_id, **evidence.lock_arguments())
    return await conversation_memory.lock_authorization(
        cursor, {"customer": user_id, "conversation": conversation_id}, citations,
    )


def _reply_matches(
    row: dict | None,
    *,
    conversation_id: uuid.UUID,
    user_message_id: uuid.UUID,
    content: str,
    citations: list[dict],
    business_reference_kind: str | None = None,
    business_reference_ids: tuple[uuid.UUID, ...] = (),
) -> bool:
    return (
        row is not None
        and row.get("role") == "assistant"
        and row.get("conversation_id", conversation_id) == conversation_id
        and row.get("reply_to_message_id") == user_message_id
        and row.get("content") == content
        and row.get("citations") == citations
        and row.get("business_reference_kind") == business_reference_kind
        and tuple(row.get("business_reference_ids") or ()) == business_reference_ids
    )


async def _reconcile_assistant(
    pool: AsyncConnectionPool,
    *,
    user_id: uuid.UUID,
    conversation_id: uuid.UUID,
    user_message_id: uuid.UUID,
    content: str,
    citations: list[dict],
    business_evidence: chat_tools.Evidence | None = None,
    business_reference_kind: str | None = None,
    business_reference_ids: tuple[uuid.UUID, ...] = (),
) -> dict | None:
    async with pool.connection() as conn:
        async with conn.transaction(), conn.cursor() as cursor:
            await cursor.execute("SET LOCAL lock_timeout = '1s'")
            authorization = await _lock_assistant_scope(
                cursor, user_id, conversation_id, citations, business_evidence,
            )
            if authorization == "role_denied":
                raise HTTPException(403, DETAIL_FORBIDDEN)
            if authorization == "ownership_denied":
                raise HTTPException(404, DETAIL_CONVERSATION_NOT_FOUND)
            if authorization != "allowed":
                raise _PersistenceError()
            reply = await messages_repository.get_owned_reply(
                cursor,
                conversation_id=conversation_id,
                reply_to_message_id=user_message_id,
                user_id=user_id,
            )

    if not _reply_matches(
        reply,
        conversation_id=conversation_id,
        user_message_id=user_message_id,
        content=content,
        citations=citations,
        business_reference_kind=business_reference_kind,
        business_reference_ids=business_reference_ids,
    ):
        return None

    return reply


async def list_conversations(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    limit: int,
    offset: int,
) -> tuple[list[dict], int]:
    return await conversations_repository.list_conversations(
        cursor,
        user_id=user_id,
        limit=limit,
        offset=offset,
    )


async def get_conversation(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    conversation_id: uuid.UUID,
) -> dict:
    try:
        return await ownership.assert_can_access_conversation(
            cursor,
            user_id=user_id,
            conversation_id=conversation_id,
        )
    except HTTPException:
        _record_ownership_denial("conversation")
        raise


async def list_messages(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    conversation_id: uuid.UUID,
    limit: int,
    offset: int,
) -> tuple[list[dict], int]:
    try:
        await ownership.assert_can_access_conversation(
            cursor,
            user_id=user_id,
            conversation_id=conversation_id,
        )
    except HTTPException:
        _record_ownership_denial("messages")
        raise

    return await messages_repository.list_messages(
        cursor,
        conversation_id=conversation_id,
        limit=limit,
        offset=offset,
    )


async def set_feedback(
    pool: AsyncConnectionPool,
    *,
    user_id: uuid.UUID,
    message_id: uuid.UUID,
    rating: int,
) -> dict:
    try:
        async with pool.connection() as conn:
            async with conn.transaction():
                async with conn.cursor() as cursor:
                    role = await feedback_repository.get_message_role_for_owner(
                        cursor,
                        message_id=message_id,
                        user_id=user_id,
                    )

                    if role is None:
                        _record_ownership_denial("feedback")
                        raise HTTPException(
                            status_code=status.HTTP_404_NOT_FOUND,
                            detail=DETAIL_MESSAGE_NOT_FOUND,
                        )

                    if role != "assistant":
                        raise HTTPException(
                            status_code=(
                                status.HTTP_422_UNPROCESSABLE_ENTITY
                            ),
                            detail=DETAIL_FEEDBACK_NOT_ALLOWED,
                        )

                    result = await feedback_repository.upsert_feedback(
                        cursor,
                        message_id=message_id,
                        rating=rating,
                    )
    except DATABASE_UNAVAILABLE_ERRORS:
        _record_persistence_failure("feedback")
        raise

    try:
        _metrics.record_counter(
            "chat_feedback_total",
            {"rating": "positive" if rating == 1 else "negative"},
        )
    except Exception:  # pragma: no cover
        pass

    return result


async def stream_chat(
    pool: AsyncConnectionPool,
    embedding_provider: EmbeddingProvider,
    generation_provider: GenerationProvider,
    limiters: ProviderLimiters | None,
    *,
    user_id: uuid.UUID,
    prepared: PreparedChat,
    observation: ChatObservation,
    graph: ChatGraph,
    deadline_at: float,
) -> AsyncGenerator[bytes, None]:
    """Yield the Phase 7 SSE event sequence.

    Only committed rows are emitted. The validated answer is persisted
    before ``assistant_message`` is sent; a delivery failure after that
    leaves the committed history intact for a reload or replay.
    """

    phase = "preparing"
    terminal = False
    lease = prepared.lease
    stream_started = time.monotonic()

    try:
        conversation = prepared.conversation
        yield sse_event(
            "conversation",
            {
                "id": str(conversation["id"]),
                "title": conversation["title"],
                "created_at": conversation["created_at"].isoformat(),
                "updated_at": conversation["updated_at"].isoformat(),
            },
        )

        yield sse_event(
            "user_message", message_payload(prepared.user_message)
        )

        if prepared.existing_reply is not None:
            yield sse_event(
                "assistant_message",
                message_payload(prepared.existing_reply),
            )
            yield sse_event(
                "done",
                {
                    "conversation_id": str(conversation["id"]),
                    "user_message_id": str(prepared.user_message["id"]),
                    "assistant_message_id": str(
                        prepared.existing_reply["id"]
                    ),
                },
            )
            terminal = True
            observation.finish(OUTCOME_DUPLICATE_REPLAY)
            return

        yield sse_event("status", {"stage": "generating"})
        phase = "generating"

        scope = {"customer": user_id, "conversation": conversation["id"]}
        work = MemoryWork(
            cutoff=conversation_memory.message_key(prepared.user_message),
            question=prepared.user_message["content"],
            deadline_at=deadline_at - 5,
            limiters=limiters,
            provider=generation_provider,
            product_id=prepared.product_id,
            order_id=prepared.order_id,
        )
        execution = Execution(
            pool, embedding_provider, scope, prepared.user_message["id"], work,
            authorization=prepared.context,
            confirmation_action=prepared.confirmation_action,
        )
        task = asyncio.create_task(_run_graph(graph, execution))
        task.add_done_callback(_consume_task_exception)

        try:
            while True:
                done, _ = await asyncio.wait(
                    {task}, timeout=HEARTBEAT_SECONDS
                )
                if task in done:
                    break
                yield b": keep-alive\n\n"

            answer: RagAnswer = task.result()
        finally:
            if not task.done():
                # One pending cleanup per held lease; its callback releases
                # admission even if the stream has already disconnected.
                await lease.settle_graph(task)

        phase = "persisting"
        citations = [_citation_payload(c) for c in answer.citations]

        try:
            await checkpoint_if_cancelled()
            assistant_row = await persist_assistant(
                pool,
                user_id=user_id,
                conversation_id=conversation["id"],
                user_message_id=prepared.user_message["id"],
                content=answer.answer,
                citations=citations,
                deadline_at=deadline_at,
                business_evidence=execution.business_evidence,
                business_reference_kind=execution.business_reference_kind,
                business_reference_ids=execution.business_reference_ids,
                attempt_id=execution.attempt_id,
            )
        except (_PersistenceError, *DATABASE_UNAVAILABLE_ERRORS, PoolClosed, PoolTimeout, TooManyRequests):
            observation.finish(OUTCOME_PERSISTENCE_FAILED)
            _record_persistence_failure("assistant_message")
            yield sse_event(
                "error",
                {
                    "code": SSE_ERROR_PERSISTENCE_FAILED,
                    "message": SSE_ERROR_MESSAGES[
                        SSE_ERROR_PERSISTENCE_FAILED
                    ],
                },
            )
            terminal = True
            return

        await checkpoint_if_cancelled()
        if work.summary_candidate is not None:
            key, text = work.summary_candidate
            try:
                async with asyncio.timeout_at(min(deadline_at, asyncio.get_running_loop().time() + 1)):
                    saved = await conversation_memory.save_summary(
                        pool, scope, work.summary, key=key, cutoff=work.cutoff,
                        recent_floor=work.recent[0].key, text=text,
                    )
                observe("summary_save", "ok" if saved else "stale")
            except asyncio.CancelledError:
                observe("summary_save", "cancelled")
                raise
            except TimeoutError:
                observe("summary_save", "timeout")
            except Exception as exc:
                observe("summary_save", "failed")
                log_dependency_failure(logger, "chat_summary_save", exc)

        phase = "delivering"
        yield sse_event(
            "assistant_message", message_payload(assistant_row)
        )
        confirmation_card = await _build_stream_confirmation_card(pool, execution)
        if confirmation_card is not None:
            yield sse_event("confirmation", confirmation_card)
        yield sse_event(
            "done",
            {
                "conversation_id": str(conversation["id"]),
                "user_message_id": str(prepared.user_message["id"]),
                "assistant_message_id": str(assistant_row["id"]),
            },
        )
        terminal = True
        observation.finish(OUTCOME_SUCCEEDED)
        log_stage_event(
            logger, stage="chat_stream", operation="chat_stream",
            outcome=OUTCOME_SUCCEEDED, duration_seconds=time.monotonic() - stream_started,
        )
    except asyncio.CancelledError:
        outcome = (
            OUTCOME_DELIVERY_FAILED
            if phase == "delivering"
            else OUTCOME_CANCELLED
        )
        observation.finish(outcome)
        log_stage_event(
            logger, stage="chat_stream", operation="chat_stream",
            outcome=outcome, kind=phase, duration_seconds=time.monotonic() - stream_started,
            level=logging.WARNING,
        )
        raise
    except HTTPException as exc:
        code = _sse_code_for_http(exc)
        outcome = _outcome_for_http(exc)
        observation.finish(outcome)
        log_stage_event(
            logger, stage="chat_stream", operation="chat_stream",
            outcome=outcome, kind=code, duration_seconds=time.monotonic() - stream_started,
            level=logging.WARNING,
        )
        if not terminal:
            yield sse_event(
                "error",
                {"code": code, "message": SSE_ERROR_MESSAGES[code]},
            )
            terminal = True
    except (CheckpointUnavailable, *DATABASE_UNAVAILABLE_ERRORS, PoolClosed, PoolTimeout, TooManyRequests) as exc:
        observation.finish(OUTCOME_FAILED)
        log_stage_event(
            logger, stage="chat_stream", operation="chat_stream",
            outcome=OUTCOME_FAILED, kind=SSE_ERROR_DATABASE_UNAVAILABLE,
            duration_seconds=time.monotonic() - stream_started, error_type=type(exc).__name__,
            level=logging.ERROR,
        )
        yield sse_event(
            "error",
            {
                "code": SSE_ERROR_DATABASE_UNAVAILABLE,
                "message": SSE_ERROR_MESSAGES[
                    SSE_ERROR_DATABASE_UNAVAILABLE
                ],
            },
        )
        terminal = True
    except TimeoutError:
        observation.finish(OUTCOME_FAILED)
        observe("graph" if phase == "generating" else "reconcile", "timeout")
        log_stage_event(
            logger, stage="chat_stream", operation="chat_stream",
            outcome="timeout", kind=phase, duration_seconds=time.monotonic() - stream_started,
            level=logging.WARNING,
        )
        yield sse_event("error", {
            "code": SSE_ERROR_GENERATION_TIMEOUT,
            "message": SSE_ERROR_MESSAGES[SSE_ERROR_GENERATION_TIMEOUT],
        })
        terminal = True
    except Exception as exc:
        log_dependency_failure(logger, "chat_stream", exc)
        observation.finish(OUTCOME_FAILED)
        log_stage_event(
            logger, stage="chat_stream", operation="chat_stream",
            outcome=OUTCOME_FAILED, kind=SSE_ERROR_INTERNAL,
            duration_seconds=time.monotonic() - stream_started, error_type=type(exc).__name__,
            level=logging.ERROR,
        )
        yield sse_event(
            "error",
            {
                "code": SSE_ERROR_INTERNAL,
                "message": SSE_ERROR_MESSAGES[SSE_ERROR_INTERNAL],
            },
        )
        terminal = True
    finally:
        if not observation.finished:
            observation.finish(
                OUTCOME_SUCCEEDED if terminal else OUTCOME_DELIVERY_FAILED
            )
        await lease.release()


def _consume_task_exception(task: asyncio.Task) -> None:
    """Consume a late task exception so cancellation is silent."""

    try:
        task.exception()
    except (asyncio.CancelledError, Exception):
        pass


async def _run_graph(graph: ChatGraph, execution: Execution) -> RagAnswer:
    budget = asyncio.timeout_at(execution.work.deadline_at)
    try:
        async with budget:
            return await graph.run(execution)
    except TimeoutError:
        if not budget.expired():
            raise RuntimeError("Unexpected graph timeout") from None
        raise


def _sse_code_for_http(exc: HTTPException) -> str:
    detail = str(exc.detail)

    if exc.status_code == status.HTTP_504_GATEWAY_TIMEOUT:
        return SSE_ERROR_GENERATION_TIMEOUT

    if detail == rag_service.DETAIL_CAPACITY:
        return SSE_ERROR_PROVIDER_CAPACITY

    if exc.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
        return SSE_ERROR_GENERATION_UNAVAILABLE

    return SSE_ERROR_INTERNAL


def _outcome_for_http(exc: HTTPException) -> str:
    detail = str(exc.detail)

    if exc.status_code == status.HTTP_404_NOT_FOUND:
        return OUTCOME_OWNERSHIP_DENIED

    if exc.status_code == status.HTTP_409_CONFLICT:
        return (
            OUTCOME_CONVERSATION_BUSY
            if detail == DETAIL_CHAT_BUSY
            else OUTCOME_CONTENT_CONFLICT
        )

    if exc.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
        return (
            OUTCOME_ADMISSION_CAPACITY
            if detail == DETAIL_CHAT_CAPACITY
            else OUTCOME_FAILED
        )

    return OUTCOME_FAILED


def _serialize_confirmation_card(
    row: dict,
    *,
    display_details: dict | None = None,
    receipt: dict | None = None,
    outcome: str | None = None,
) -> dict:
    db_now = row.get("db_now") or row["created_at"]
    raw_status = str(row["status"])
    effective_status = (
        "expired"
        if raw_status == "pending" and row["expires_at"] <= db_now
        else raw_status
    )
    return {
        "id": str(row["id"]),
        "conversation_id": str(row["conversation_id"]),
        "user_message_id": str(row["user_message_id"]),
        "response_message_id": str(row["response_message_id"]) if row.get("response_message_id") else None,
        "operation_type": str(row["operation_type"]),
        "target_resource_id": str(row["target_resource_id"]) if row.get("target_resource_id") else None,
        "status": effective_status,
        "expires_at": row["expires_at"].isoformat(),
        "consumed_at": row["consumed_at"].isoformat() if row.get("consumed_at") else None,
        "created_at": row["created_at"].isoformat(),
        "db_now": db_now.isoformat(),
        "parameters": dict(row.get("parameters_json") or {}),
        "display_details": display_details,
        "receipt": receipt,
        "outcome": outcome,
    }


async def _enrich_confirmation_display_details(cursor: AsyncCursor, row: dict) -> dict | None:
    op_type = str(row["operation_type"])
    params = row.get("parameters_json") or {}
    if op_type == "create_order":
        items = params.get("items") or []
        if not items:
            return None
        pid = uuid.UUID(str(items[0]["product_id"]))
        qty = int(items[0]["quantity"])
        product = await products_repository.get_product_by_id(cursor, product_id=pid)
        if product is None:
            return None
        unit_price = product["price"]
        currency = str(product.get("currency") or "INR")
        total = unit_price * qty
        return {
            "product_id": str(product["id"]),
            "product_name": str(product["name"]),
            "product_sku": str(product["sku"]),
            "quantity": qty,
            "unit_price": f"{unit_price:.2f}",
            "currency": currency,
            "total": f"{total:.2f}",
        }
    if op_type in ("cancel_order", "initiate_return"):
        target_id = row.get("target_resource_id")
        if target_id is None:
            return None
        order_state = await confirmations_repository.get_authoritative_order_state(
            cursor,
            actor_id=row["customer_id"],
            order_id=target_id,
            for_update=False,
        )
        if order_state is None:
            return {"order_id": str(target_id), "reason": params.get("reason")}
        total = order_state["total"]
        currency = str(order_state.get("currency") or "INR")
        auto_limit = "500.00" if currency == "INR" else "50.00"
        is_paid = str(order_state["status"]) == "confirmed" or order_state.get("latest_payment_status") == "succeeded"
        requires_admin = is_paid and float(total) > float(auto_limit)
        return {
            "order_id": str(target_id),
            "order_status": str(order_state["status"]),
            "total": f"{total:.2f}",
            "currency": currency,
            "is_paid": is_paid,
            "auto_approval_limit": auto_limit,
            "requires_admin_approval": requires_admin,
            "reason": params.get("reason"),
        }
    if op_type == "create_ticket":
        return {
            "subject": params.get("subject"),
            "description": params.get("body"),
            "order_id": params.get("order_id"),
            "priority": "medium",
            "assigned_to_type": "ai",
        }
    return None


async def _build_stream_confirmation_card(pool: AsyncConnectionPool, execution: Execution) -> dict | None:
    if execution.confirmation_proposal is not None:
        display_details = None
        if execution.resolution is not None and hasattr(execution.resolution.execution, "display_details"):
            display_details = execution.resolution.execution.display_details
        return _serialize_confirmation_card(
            execution.confirmation_proposal,
            display_details=display_details,
            outcome="pending",
        )
    if isinstance(execution.response, ConfirmationOutcomeNotice) and execution.response.confirmation is not None:
        conf = execution.response.confirmation
        display_details = None
        try:
            async with pool.connection() as conn:
                async with conn.cursor() as cursor:
                    display_details = await _enrich_confirmation_display_details(cursor, conf)
        except Exception:
            display_details = None
        return _serialize_confirmation_card(
            conf,
            display_details=display_details,
            receipt=execution.response.receipt,
            outcome=execution.response.outcome,
        )
    return None


async def list_conversation_confirmations(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    conversation_id: uuid.UUID,
) -> list[dict]:
    await get_conversation(cursor, user_id=user_id, conversation_id=conversation_id)
    rows = await confirmations_repository.list_conversation_confirmations(
        cursor,
        customer_id=user_id,
        conversation_id=conversation_id,
    )
    cards: list[dict] = []
    for row in rows:
        display_details = await _enrich_confirmation_display_details(cursor, row)
        receipt = None
        if row["status"] == "executed":
            verifier = DEFAULT_CONFIRMATION_RECEIPT_VERIFIERS.get(row["operation_type"])
            if verifier is not None:
                receipt = await verifier(cursor, row)
        cards.append(
            _serialize_confirmation_card(
                row,
                display_details=display_details,
                receipt=receipt,
                outcome="executed" if row["status"] == "executed" else str(row["status"]),
            )
        )
    return cards
