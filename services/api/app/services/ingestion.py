"""Embedded-document ingestion for the knowledge-base pipeline.

Phase 5.6 of the roadmap: turn an uploaded PDF into fully embedded
``document_chunks`` rows. The service orchestrates the existing Phase
5.3-5.5 building blocks instead of reimplementing them:

    download PDF bytes from Storage (Phase 5.2 bucket)
        -> extract_text()          (Phase 5.3)
        -> chunk_text()            (Phase 5.4)
        -> embed_documents()       (Phase 5.5 provider, bounded batches)
        -> insert_document_chunks  (repositories, one transaction)

Explicitly out of scope for Phase 5.6:

- Document status transitions to ``ready``/``failed`` and upload-route
  wiring. This module is a callable service; Phase 5.7 will perform
  the status lifecycle and decide the call site.
- Retry infrastructure, background jobs, queues, or concurrency.
  Everything below is strictly sequential.

Batching
--------

``EMBEDDING_BATCH_SIZE`` is an application-side conservative default
(16), not a verified provider request cap. This codebase has not
verified the synchronous ``embed_content`` request limits against
current official Google documentation, so no such limit is relied on
or stated here. What is documented and relied on is bounded per-input
size: Gemini embedding models accept up to 8,192 tokens per input text
(see ``app/services/embeddings.py``), and a chunk is at most about 800
*estimated* tokens by the approximate 4-characters-per-token heuristic
of ``app/services/chunking.py`` — estimates are not exact token
counts. Cutting the chunk flow into bounded, sequential batches keeps
every request small in both item count and total estimated size; the
batch size may be revisited if providers ever return limit errors,
which surface as ``EmbeddingError`` and fail ingestion atomically.

Validation
----------

Every embedding vector is re-validated by this service, independent of
the provider's own checks, before any SQL runs: exactly one vector per
chunk, exactly 768 values per vector (``EMBEDDING_DIMENSIONS``), every
value finite and numeric (bools rejected), and ordering aligned
chunk-for-chunk. A misbehaving or future provider implementation can
therefore never reach the database through a partial, truncated,
padded, or reordered embedding set.

Transaction and duplicates
--------------------------

Extraction, chunking, embedding, and validation all complete before
the database transaction opens. The repo call then deletes the
document's existing chunks and inserts the new ones inside one
transaction (see ``insert_document_chunks``), so a failure rolls back
completely: no partial chunk set is ever persisted, re-ingestion is
idempotent, and the schema's ``unique (document_id, chunk_index)``
constraint backstops any duplicate rows regardless.

Security
--------

This module never logs the internal storage path, bucket URLs,
PDF/extracted/chunk text, or embedding values. Failures are logged
with the document ID, the failure stage, and the exception type only —
exception *messages* are deliberately excluded because they are
uncontrolled content. ``IngestionError`` messages are static strings
that never restate path-like or vector values.
"""

import asyncio
import logging
import math
import threading
import time
import uuid
from collections.abc import Sequence
from functools import partial

from psycopg_pool import AsyncConnectionPool
from storage3 import SyncStorageClient

from app.core.bounded_executor import (
    BoundedExecutor,
    BoundedExecutorBusy,
    BoundedExecutorClosed,
)
from app.core.config import settings
from app.core.observability import provider_metrics as _provider_metrics
from app.core.provider_concurrency import (
    SHUTDOWN_GRACE_SECONDS,
    ADMISSION_DEADLINE_MARGIN_SECONDS,
    ProviderBusyError,
    ProviderLimiters,
    run_bounded,
)
from app.repositories import documents as documents_repository
from app.services.chunking import DEFAULT_CHUNK_SIZE, DEFAULT_OVERLAP, chunk_text
from app.services.documents import PDFExtractionError, extract_text
from app.services.embeddings import EMBEDDING_DIMENSIONS, EmbeddingProvider
from app.storage import DOCUMENTS_BUCKET, get_upload_executor


logger = logging.getLogger(__name__)


EMBEDDING_BATCH_SIZE = 16


# Phase 6.11: PDF extraction and chunking are synchronous CPU work. They
# run on a bounded executor so they never block the event loop and a
# burst of uploads cannot queue unbounded work. Threads are not
# cancellable: a cancelled request abandons the result, and
# ``ingestion_cpu_max_concurrency`` is the hard cap on outstanding work.
_cpu_executor_lock = threading.Lock()
_cpu_executor: BoundedExecutor | None = None


def get_cpu_executor() -> BoundedExecutor:
    global _cpu_executor

    if _cpu_executor is None:
        with _cpu_executor_lock:
            if _cpu_executor is None:
                _cpu_executor = BoundedExecutor(
                    name="ingestion-cpu",
                    max_workers=settings.ingestion_cpu_max_concurrency,
                    max_waiting=settings.ingestion_cpu_max_waiting,
                    admission_timeout_seconds=(
                        settings.ingestion_cpu_admission_wait_seconds
                    ),
                )

    return _cpu_executor


def start_cpu_executor() -> None:
    global _cpu_executor
    if _cpu_executor is not None and _cpu_executor.closed:
        if _cpu_executor.active:
            raise RuntimeError("Previous ingestion executor is still draining")
        _cpu_executor = None
    get_cpu_executor()


async def close_cpu_executor() -> None:
    """Drain and close the CPU executor (shutdown only).

    The closed instance is kept so late work is refused rather than
    silently restarting a pool during teardown.
    """
    await get_cpu_executor().aclose(timeout=SHUTDOWN_GRACE_SECONDS)


class IngestionError(Exception):
    """Raised when a document cannot be fully ingested.

    All pipeline failures are normalized to this type (with the
    original exception chained) so Phase 5.7's status lifecycle can
    handle every failure mode — Storage download, extraction, chunking
    output, embedding generation/validation, and database insertion —
    through a single catch. The message is a static string and never
    contains storage paths, URLs, document text, or vector values.
    """

    def __init__(self, message: str, *, stage: str):
        super().__init__(message)
        self.stage = stage


# One vector item is exactly one (chunk_index, content, embedding)
# tuple, aligned to the chunk's position in document order.
_ChunkWithEmbedding = tuple[int, str, list[float]]


def _log_failure(stage: str, document_id: uuid.UUID, exc: Exception) -> None:
    """Log a pipeline failure without any uncontrolled error content.

    Only the stage, the document ID (an opaque internal UUID), and the
    exception type name are logged. Exception messages can carry
    storage paths, bucket URLs, or provider request details, so they
    are never included, and no traceback is emitted for the same
    reason.
    """

    logger.error(
        "Document ingestion failed at stage %s for document %s: %s",
        stage,
        document_id,
        type(exc).__name__,
    )


def _download_pdf(
    storage: SyncStorageClient,
    storage_path: str,
    document_id: uuid.UUID,
) -> bytes:
    """Download the stored PDF bytes from the private documents bucket.

    Synchronous (the Supabase client is synchronous); the caller runs
    this in a worker thread so the download never blocks the event
    loop. ``storage_path`` is used only to address the object — it is
    never logged. Raises ``IngestionError`` when the object cannot be
    read; the underlying exception is chained but neither its message
    nor the storage path is exposed through logging.
    """

    try:
        return storage.from_(DOCUMENTS_BUCKET).download(storage_path)
    except Exception as exc:
        _log_failure("storage_download", document_id, exc)

        raise IngestionError(
            "The uploaded document could not be downloaded from Storage",
            stage="storage_download",
        ) from exc


def _extracted_text(pdf_bytes: bytes, document_id: uuid.UUID) -> str:
    """Extract document text, mapping extraction failures to 5.6 errors."""

    try:
        return extract_text(pdf_bytes)
    except PDFExtractionError as exc:
        _log_failure("text_extraction", document_id, exc)

        raise IngestionError(
            "Text could not be extracted from the uploaded PDF",
            stage="text_extraction",
        ) from exc


def _chunked(
    text: str,
    document_id: uuid.UUID,
    *,
    chunk_size: int,
    overlap: int,
) -> list[str]:
    """Chunk extracted text and reject an empty chunk set.

    ``extract_text`` already rejects textless PDFs, so an empty chunk
    list can only indicate a pipeline configuration problem; it is
    never silently persisted as "nothing".
    """

    chunks = chunk_text(text, chunk_size=chunk_size, overlap=overlap)

    if not chunks:
        exc = IngestionError(
            "The document produced no chunks; nothing to embed or insert",
            stage="chunking",
        )
        _log_failure("chunking", document_id, exc)

        raise exc

    return chunks


def _extract_and_chunk(
    pdf_bytes: bytes,
    document_id: uuid.UUID,
    *,
    chunk_size: int,
    overlap: int,
) -> list[str]:
    """Synchronous extraction + chunking, run off the event loop."""
    text = _extracted_text(pdf_bytes, document_id)
    return _chunked(text, document_id, chunk_size=chunk_size, overlap=overlap)


async def _extract_and_chunk_bounded(
    pdf_bytes: bytes,
    document_id: uuid.UUID,
    *,
    chunk_size: int,
    overlap: int,
) -> list[str]:
    """Run extraction + chunking under bounded CPU admission.

    A refusal is reported through the existing ``text_extraction`` stage
    so the document lifecycle and HTTP contract are unchanged.
    """
    work = partial(
        _extract_and_chunk,
        pdf_bytes,
        document_id,
        chunk_size=chunk_size,
        overlap=overlap,
    )

    try:
        return await get_cpu_executor().run(work)
    except (BoundedExecutorBusy, BoundedExecutorClosed) as exc:
        _log_failure("text_extraction", document_id, exc)

        raise IngestionError(
            "Text extraction capacity is exhausted",
            stage="text_extraction",
        ) from exc


def _validated_vector(vector: Sequence[float]) -> list[float]:
    """Validate one embedding vector before it reaches SQL.

    The vector must be a real sequence of exactly
    ``EMBEDDING_DIMENSIONS`` values, each numeric (``bool`` values are
    rejected even though ``bool`` subclasses ``int``), finite, and
    returned as plain floats. Any deviation fails the entire
    ingestion — vectors are never truncated, padded, or "repaired".
    """

    if isinstance(vector, (str, bytes)) or not isinstance(vector, Sequence):
        raise IngestionError(
            "An embedding vector is not a sequence of numbers",
            stage="embedding_validation",
        )

    try:
        length = len(vector)
    except TypeError as exc:
        raise IngestionError(
            "An embedding vector is not a sequence of numbers",
            stage="embedding_validation",
        ) from exc

    if length != EMBEDDING_DIMENSIONS:
        raise IngestionError(
            "An embedding vector does not match the configured "
            f"dimensionality: expected {EMBEDDING_DIMENSIONS}, got {length}",
            stage="embedding_validation",
        )

    validated: list[float] = []

    for position, value in enumerate(vector):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise IngestionError(
                "An embedding vector contains a non-numeric value",
                stage="embedding_validation",
            )

        numeric = float(value)

        if not math.isfinite(numeric):
            raise IngestionError(
                "An embedding vector contains a non-finite value",
                stage="embedding_validation",
            )

        validated.append(numeric)

    return validated


def _aligned_chunks(
    chunks: list[str],
    vectors: list[list[float]],
) -> list[_ChunkWithEmbedding]:
    """Validate the embedding set against the chunk set, fully.

    Checks one embedding per chunk (aggregate count), the 768-value
    shape and content of every vector, and strict pairwise alignment
    so chunk *i* is embedded with chunk *i*'s vector. Returns the
    ``(chunk_index, content, embedding)`` rows ready for insertion,
    in document order.
    """

    if len(vectors) != len(chunks):
        raise IngestionError(
            "The embedding count does not match the chunk count: "
            f"expected {len(chunks)} chunk(s), got {len(vectors)}",
            stage="embedding_validation",
        )

    rows: list[_ChunkWithEmbedding] = []

    for index, (content, vector) in enumerate(zip(chunks, vectors, strict=True)):
        validated = _validated_vector(vector)
        rows.append((index, content, validated))

    return rows


def _abort_if_claim_lost(
    abort_event,
    document_id: uuid.UUID | None,
) -> None:
    """Stop dispatching new work once the ingestion claim is gone.

    Called immediately before every provider batch. A synchronous batch
    that is already running is never interrupted (threads are not
    cancellable); its result is discarded by the caller. Only *new*
    dispatch is stopped.
    """
    if abort_event is None or not abort_event.is_set():
        return

    exc = IngestionError(
        "The ingestion attempt no longer owns the document",
        stage="claim_lost",
    )
    _log_failure("claim_lost", document_id, exc)

    raise exc


def _embed_batches(
    embedding_provider: EmbeddingProvider,
    chunks: list[str],
    batch_size: int,
    abort_event=None,
    document_id: uuid.UUID | None = None,
    *,
    cancel_event=None,
    deadline_at: float | None = None,
) -> list[list[float]]:
    """Embed every chunk batch from inside ONE worker call.

    Phase 6.7: this runs as the single worker function of one
    :func:`~app.core.provider_concurrency.run_bounded` admission, so the
    ingestion gate and the shared embedding permit are each acquired
    exactly once per document and held for the whole embedding stage.
    Batches stay strictly sequential — never concurrent — and the
    provider's own bounded retry policy applies inside each call.

    Phase 6.11: the absolute deadline is forwarded so each batch caps
    its attempt's transport timeout at the remaining budget.

    Phase 6.12: `abort_event` is checked before every batch, so a lost
    claim stops further provider dispatch without cancelling a batch
    that is already running.
    """

    vectors: list[list[float]] = []

    for start in range(0, len(chunks), batch_size):
        _abort_if_claim_lost(abort_event, document_id)
        batch = chunks[start:start + batch_size]
        vectors.extend(
            embedding_provider.embed_documents(
                batch,
                cancel_event=cancel_event,
                deadline_at=deadline_at,
            )
        )

    return vectors


async def _embedded(
    embedding_provider: EmbeddingProvider,
    chunks: list[str],
    document_id: uuid.UUID,
    *,
    batch_size: int,
    limiters: ProviderLimiters | None = None,
    deadline_at: float | None = None,
    abort_event=None,
) -> list[list[float]]:
    """Embed chunks in bounded, strictly sequential batches.

    Each batch is handled by one ``embed_documents`` call executed in a
    worker thread — the provider is a synchronous, potentially slow
    client, and each batch is awaited to completion before the next one
    starts. Batches are never issued concurrently.

    Phase 6.7: when `limiters` is supplied the whole batch sequence runs
    under ONE combined admission (``ingestion_gate`` then
    ``embedding``), so only one ingestion embeds at a time and the
    shared embedding budget is respected. A capacity/shutdown refusal is
    reported as the sanitized ``embedding_saturated`` stage.
    ``limiters=None`` keeps the exact Phase 6.5 behavior (a bare
    ``asyncio.to_thread`` per batch).

    Raises ``IngestionError`` when any batch fails, with the original
    exception chained.
    """

    if limiters is not None:
        if deadline_at is None:
            batches = math.ceil(len(chunks) / batch_size)
            batch_budget = (
                settings.gemini_embedding_timeout_seconds
                + settings.gemini_retry_window_seconds
            )
            deadline_at = (
                asyncio.get_running_loop().time()
                + limiters.ingestion_wait_seconds
                + batches * batch_budget
            )
        try:
            return await run_bounded(
                ("ingestion_gate", "embedding"),
                limiters,
                _embed_batches,
                embedding_provider,
                chunks,
                batch_size,
                abort_event,
                document_id,
                deadline_at=deadline_at,
                margin=ADMISSION_DEADLINE_MARGIN_SECONDS,
                operation="ingestion_embedding",
            )
        except ProviderBusyError as exc:
            # ProviderBusyError covers ProviderShutdownError: both are
            # transient refusals, and neither is an embedding failure.
            _log_failure("embedding_saturated", document_id, exc)

            raise IngestionError(
                "Embedding capacity is temporarily unavailable",
                stage="embedding_saturated",
            ) from exc
        except IngestionError:
            raise
        except Exception as exc:
            # Same normalization as the unlimited path below, so the
            # recorded failure stage does not depend on admission.
            _log_failure("embedding_generation", document_id, exc)

            raise IngestionError(
                "Embedding generation failed for a document",
                stage="embedding_generation",
            ) from exc

    vectors: list[list[float]] = []

    for start in range(0, len(chunks), batch_size):
        _abort_if_claim_lost(abort_event, document_id)
        batch = chunks[start:start + batch_size]

        try:
            batch_vectors = await asyncio.to_thread(
                embedding_provider.embed_documents,
                batch,
            )
        except Exception as exc:
            _log_failure("embedding_generation", document_id, exc)
            raise IngestionError(
                "Embedding generation failed for a document",
                stage="embedding_generation",
            ) from exc

        vectors.extend(batch_vectors)

    return vectors


def now_seconds() -> float:
    """The shared Phase 6.8 instrumentation clock (never a decision)."""
    return time.monotonic()


def _record_pipeline(outcome: str, started: float) -> None:
    """Record one ingestion pipeline outcome and duration; NEVER raise.

    Exactly one terminal observation per document ingestion:
    ``succeeded``, ``failed`` (any non-cancellation exception), or
    ``caller_cancelled``.
    """
    labels = {"ingestion_outcome": outcome}

    try:
        _provider_metrics.record_counter(
            "ingestion_pipelines_total", labels
        )
        _provider_metrics.record_duration(
            "ingestion_pipeline_seconds",
            labels,
            now_seconds() - started,
        )
    except Exception:  # pragma: no cover - metrics must be invisible
        pass


def _record_failure_stage(exc: BaseException) -> None:
    """Record the failure stage of one failed ingestion; NEVER raise.

    Only configured stage slugs are accepted by the registry; anything
    else (including a stage-less ``ValueError``) records no stage row.
    The two ``request_cancelled``-adjacent lifecycle stages are never
    recorded here by design (correction C3).
    """
    stage = getattr(exc, "stage", None)

    if not isinstance(stage, str):
        return

    try:
        _provider_metrics.record_counter(
            "ingestion_failure_stages_total", {"stage": stage}
        )
    except Exception:  # pragma: no cover - metrics must be invisible
        pass


class IngestionCommitUnconfirmed(IngestionError):
    """Finalization reached COMMIT but its acknowledgment was lost."""


async def ingest_document(
    pool: AsyncConnectionPool,
    storage: SyncStorageClient,
    embedding_provider: EmbeddingProvider,
    *,
    document_id: uuid.UUID,
    storage_path: str,
    ingestion_attempt: uuid.UUID,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    overlap: int = DEFAULT_OVERLAP,
    batch_size: int = EMBEDDING_BATCH_SIZE,
    limiters: ProviderLimiters | None = None,
    deadline_at: float | None = None,
    abort_event=None,
) -> dict:
    """Ingest one uploaded document (Phase 6.8: pipeline observed).

    Thin metrics boundary around :func:`_ingest_document`: exactly one
    terminal pipeline outcome and duration per document, plus the
    failure stage of a failed pipeline. Recording is best-effort and
    never changes pipeline order, transaction semantics, or errors.

    Phase 6.12: ``succeeded`` is recorded only after the atomic
    finalization transaction has committed. A pipeline that prepares
    chunks but loses its claim is ``failed(claim_lost)``, never a
    success.
    """
    started = now_seconds()

    try:
        document = await _ingest_document(
            pool,
            storage,
            embedding_provider,
            document_id=document_id,
            storage_path=storage_path,
            ingestion_attempt=ingestion_attempt,
            chunk_size=chunk_size,
            overlap=overlap,
            batch_size=batch_size,
            limiters=limiters,
            deadline_at=deadline_at,
            abort_event=abort_event,
        )
    except asyncio.CancelledError:
        _record_pipeline("caller_cancelled", started)
        raise
    except Exception as exc:
        _record_pipeline("failed", started)
        _record_failure_stage(exc)
        raise

    _record_pipeline("succeeded", started)

    return document


async def _ingest_document(
    pool: AsyncConnectionPool,
    storage: SyncStorageClient,
    embedding_provider: EmbeddingProvider,
    *,
    document_id: uuid.UUID,
    storage_path: str,
    ingestion_attempt: uuid.UUID,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    overlap: int = DEFAULT_OVERLAP,
    batch_size: int = EMBEDDING_BATCH_SIZE,
    limiters: ProviderLimiters | None = None,
    deadline_at: float | None = None,
    abort_event=None,
) -> dict:
    """Ingest one uploaded document into ``document_chunks``.

    Downloads the PDF the caller uploaded for `document_id` from the
    private ``documents`` Storage bucket at its internal
    `storage_path` (a parameter only — never logged), extracts and
    chunks its text, embeds every chunk through the supplied
    ``EmbeddingProvider`` in bounded sequential batches, validates the
    complete embedding set (one 768-value vector per chunk, aligned
    and finite), and then performs the ATOMIC finalization:

        lock the document row
            -> re-check status + attempt + unexpired lease (DB clock)
            -> replace the chunk set
            -> verify the persisted count and embedding invariants
            -> set status='ready' and clear the claim
            -> commit

    All of that is one transaction: there is no crash window between
    "chunks committed" and "ready committed". Nothing above the final
    transaction holds a database lock across a Storage or Gemini call.

    `ingestion_attempt` is the claim token written when the document row
    was created. It is the fence: a stale attempt cannot write chunks and
    cannot make a document `ready`.

    Returns the finalized `ready` document row.

    Phase 6.7: when `limiters` is supplied, the whole embedding stage
    runs under one combined provider admission (``ingestion_gate`` then
    ``embedding``) bounded by `deadline_at`; a capacity or shutdown
    refusal is normalized to ``IngestionError(stage="embedding_saturated")``.
    ``limiters=None`` keeps the previous direct-provider behavior.

    Phase 6.12: `abort_event` is a ``threading.Event`` set by the lease
    watchdog when the claim is lost. Already-running provider batches
    settle; no new batch is dispatched.

    Raises ``IngestionError`` when any stage fails; the original
    exception is always chained for debugging. Raises ``ValueError``
    for an invalid `batch_size`. Any failure inside the finalization
    transaction rolls back the chunk replacement AND the status change
    together.
    """

    document_id = uuid.UUID(str(document_id))

    if batch_size < 1:
        raise ValueError(f"batch_size must be at least 1, got {batch_size}")

    # Storage download and extraction/chunking happen before any
    # embedding call: nothing is sent to the provider unless the
    # document is verifiably usable.
    try:
        pdf_bytes = await get_upload_executor().run(
            _download_pdf, storage, storage_path, document_id
        )
    except (BoundedExecutorBusy, BoundedExecutorClosed) as exc:
        _log_failure("storage_download", document_id, exc)
        raise IngestionError(
            "The uploaded document could not be downloaded from Storage",
            stage="storage_download",
        ) from exc
    _abort_if_claim_lost(abort_event, document_id)
    chunks = await _extract_and_chunk_bounded(
        pdf_bytes,
        document_id,
        chunk_size=chunk_size,
        overlap=overlap,
    )
    vectors = await _embedded(
        embedding_provider,
        chunks,
        document_id,
        batch_size=batch_size,
        limiters=limiters,
        deadline_at=deadline_at,
        abort_event=abort_event,
    )
    chunk_rows = _aligned_chunks(chunks, vectors)
    _abort_if_claim_lost(abort_event, document_id)

    try:
        async with pool.connection() as conn:
            async with conn.cursor() as cursor:
                document = await documents_repository.finalize_document_ingestion(
                    cursor,
                    document_id=document_id,
                    ingestion_attempt=ingestion_attempt,
                    chunks=chunk_rows,
                )

            try:
                await conn.commit()
            except Exception as exc:
                raise IngestionCommitUnconfirmed(
                    "Document finalization could not be confirmed",
                    stage="database_insertion",
                ) from exc
    except IngestionCommitUnconfirmed as exc:
        _log_failure("database_insertion", document_id, exc)
        raise
    except documents_repository.DocumentClaimLost as exc:
        _log_failure("claim_lost", document_id, exc)
        raise IngestionError(
            "The ingestion attempt no longer owns the document",
            stage="claim_lost",
        ) from exc
    except documents_repository.DocumentChunkCountMismatch as exc:
        _log_failure("chunk_count_mismatch", document_id, exc)
        raise IngestionError(
            "The persisted document chunks could not be verified",
            stage="chunk_count_mismatch",
        ) from exc
    except Exception as exc:
        _log_failure("database_insertion", document_id, exc)
        raise IngestionError(
            "The document chunks could not be stored",
            stage="database_insertion",
        ) from exc

    logger.info(
        "Document %s ingested: %d chunk(s) stored.",
        document_id,
        len(chunk_rows),
    )

    return document
