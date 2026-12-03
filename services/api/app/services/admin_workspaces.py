from datetime import datetime, timezone
from uuid import UUID

from fastapi import HTTPException
from psycopg.errors import InsufficientPrivilege, InvalidParameterValue
from psycopg_pool import AsyncConnectionPool
from pydantic import ValidationError

from app.core.observability import provider_metrics
from app.repositories import admin_workspaces as repository
from app.schemas.admin_workspaces import (
    AIOperationsOut,
    AdminDocumentListOut,
    AdminDocumentOut,
    BudgetEntry,
    BudgetPolicy,
    IngestionDuration,
    QueueOut,
    ServingApiMetrics,
)

# Stored failure text is never returned: a fixed, human-readable message is
# selected from the persisted controlled stage slug.
_FAILURE_MESSAGES = {
    "storage_download": "The stored PDF could not be read.",
    "text_extraction": "Text could not be extracted from the PDF.",
    "chunking": "The extracted text could not be prepared for retrieval.",
    "embedding_validation": "The document embeddings failed validation.",
    "embedding_saturated": "Embedding capacity was temporarily unavailable during ingestion.",
    "embedding_generation": "The document embeddings could not be generated.",
    "database_insertion": "The document content could not be saved.",
    "claim_lost": "Ingestion stopped because another operation took ownership of the document.",
    "chunk_count_mismatch": "The saved document content did not match the prepared content.",
    "request_cancelled": "Ingestion was interrupted before it finished.",
    "stale_recovery": "Ingestion did not finish and was abandoned.",
    "unexpected": "Document ingestion failed.",
}
_GENERIC_FAILURE = "Document ingestion failed for an unreported reason."

_RETRY_KINDS = ("timeout", "rate_limited", "transient", "fatal")
_GUARDRAIL_OUTCOMES = ("provider_budget", "provider_cooldown", "provider_budget_unavailable")
_INGESTION_OUTCOMES = ("succeeded", "failed", "caller_cancelled")
_SCOPES = ("generation", "embedding")


def _document(item: dict) -> AdminDocumentOut:
    stage = item.get("failure_stage")
    status = item["status"]
    message = None
    if status == "failed":
        message = _FAILURE_MESSAGES.get(stage, _GENERIC_FAILURE)
    return AdminDocumentOut.model_validate({**item, "failure_message": message})


async def read_documents(
    pool: AsyncConnectionPool,
    actor: UUID,
    *,
    limit: int,
    offset: int,
    status: str | None,
    visibility: str | None,
    document_id: UUID | None,
) -> AdminDocumentListOut:
    try:
        async with pool.connection() as conn:
            async with conn.transaction(), conn.cursor() as cursor:
                await cursor.execute("SET TRANSACTION READ ONLY")
                await cursor.execute("SET LOCAL statement_timeout = '2s'")
                result = await repository.document_list(
                    cursor, actor, limit, offset, status, visibility, document_id
                )
    except InsufficientPrivilege:
        raise HTTPException(403, "Insufficient permissions") from None
    except InvalidParameterValue:
        raise HTTPException(422, "Invalid query parameters") from None

    try:
        projected = AdminDocumentListOut.model_validate(result)
        return projected.model_copy(update={"items": [_document(item.model_dump()) for item in projected.items]})
    except ValidationError:
        raise HTTPException(500, "Documents unavailable") from None


def _budget_entries(rows: object) -> list[BudgetEntry]:
    if not isinstance(rows, list):
        raise HTTPException(500, "AI operations unavailable")
    configured: dict[str, BudgetPolicy] = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("scope") not in _SCOPES:
            raise HTTPException(500, "AI operations unavailable")
        scope = row["scope"]
        if scope in configured:
            raise HTTPException(500, "AI operations unavailable")
        try:
            configured[scope] = BudgetPolicy.model_validate(
                {key: value for key, value in row.items() if key != "scope"}
            )
        except ValidationError:
            # Malformed policy is a contract fault, never "not configured".
            raise HTTPException(500, "AI operations unavailable") from None
    return [
        BudgetEntry(
            scope=scope,
            state="configured" if scope in configured else "not_configured",
            policy=configured.get(scope),
        )
        for scope in _SCOPES
    ]


def _counter(snapshot, name: str, label: str, value: str) -> int:
    return sum(
        int(entry["value"])
        for entry in snapshot.counters.get(name, ())
        if entry["labels"].get(label) == value
    )


def _serving_metrics() -> ServingApiMetrics | None:
    """Selected, process-local counters; a copy failure is unavailable."""
    try:
        snapshot = provider_metrics.snapshot()
    except Exception:
        return None

    durations: dict[str, IngestionDuration] = {}
    for outcome in _INGESTION_OUTCOMES:
        series = [
            stats
            for stats in snapshot.durations.get("ingestion_pipeline_seconds", ())
            if stats.labels.get("ingestion_outcome") == outcome
        ]
        durations[outcome] = IngestionDuration(
            count=sum(stats.count for stats in series),
            sum_seconds=sum(stats.sum_seconds for stats in series),
            max_seconds=max((stats.max_seconds or 0.0 for stats in series), default=0.0),
        )

    return ServingApiMetrics(
        as_of=datetime.now(timezone.utc),
        provider_logical_calls=sum(
            int(entry["value"]) for entry in snapshot.counters.get("provider_retry_calls_total", ())
        ),
        retry_failures={
            kind: _counter(snapshot, "provider_retry_attempts_total", "kind", kind)
            for kind in _RETRY_KINDS
        },
        guardrail_observations={
            outcome: _counter(snapshot, "guardrail_outcomes_total", "outcome", outcome)
            for outcome in _GUARDRAIL_OUTCOMES
        },
        ingestion_outcomes={
            outcome: _counter(snapshot, "ingestion_pipelines_total", "ingestion_outcome", outcome)
            for outcome in _INGESTION_OUTCOMES
        },
        ingestion_durations=durations,
    )


async def read_ai_operations(pool: AsyncConnectionPool, actor: UUID) -> AIOperationsOut:
    try:
        async with pool.connection() as conn:
            async with conn.transaction(), conn.cursor() as cursor:
                await cursor.execute("SET TRANSACTION READ ONLY")
                await cursor.execute("SET LOCAL statement_timeout = '2s'")
                result = await repository.ai_operations(cursor, actor)
    except InsufficientPrivilege:
        raise HTTPException(403, "Insufficient permissions") from None

    if not isinstance(result, dict):
        raise HTTPException(500, "AI operations unavailable")

    try:
        queue = QueueOut.model_validate(result["queue"])
        budgets = _budget_entries(result["budgets"])
    except (KeyError, ValidationError):
        raise HTTPException(500, "AI operations unavailable") from None

    return AIOperationsOut(
        as_of=result["as_of"],
        queue=queue,
        budgets=budgets,
        worker_health="unknown",
        metrics=_serving_metrics(),
    )
