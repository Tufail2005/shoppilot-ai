import asyncio
import io
import logging
import re
import threading
import uuid
from typing import BinaryIO

import pypdf
from fastapi import HTTPException, UploadFile, status
from psycopg_pool import AsyncConnectionPool
from storage3 import SyncStorageClient

from app.core.bounded_executor import BoundedExecutorBusy, BoundedExecutorClosed
from app.core.config import settings
from app.core.observability import provider_metrics as _provider_metrics
from app.core.observability import record_guardrail_outcome
from app.core.provider_concurrency import ProviderLimiters
from app.db import DATABASE_UNAVAILABLE_ERRORS
from app.repositories import documents as documents_repository
from app.services.document_cleanup import get_cleanup_manager
from app.services.embeddings import EmbeddingProvider
from app.storage import DOCUMENTS_BUCKET, get_upload_executor


logger = logging.getLogger(__name__)


def format_document_size_limit(limit_bytes: int) -> str:
    """Format a byte limit as a human-readable MiB string."""
    mib = 1024 * 1024
    if limit_bytes % mib == 0:
        return f"{limit_bytes // mib} MiB"
    return f"{limit_bytes / mib:.1f} MiB"


def get_max_document_size() -> int:
    """Return the configured maximum PDF upload size in bytes."""
    return settings.max_document_size


_PDF_SIGNATURE = b"%PDF-"
_READ_CHUNK_SIZE = 64 * 1024
_TITLE_MAX_LENGTH = 200
_DEFAULT_TITLE = "Untitled Document"
_MAX_PDF_PAGES = 500
_MAX_EXTRACTED_UTF8_BYTES = 4 * 1024 * 1024


class PDFExtractionError(Exception):
    """Raised when text cannot be extracted from a PDF.

    Reported for: input of an unsupported type, PDFs that cannot be
    parsed (corrupt, truncated, empty), password-protected (encrypted)
    PDFs, and valid PDFs that contain no extractable text layer.

    pypdf does not perform OCR. A scanned/image-only PDF is a valid PDF
    without a text layer: it is reported the same as any other textless
    PDF by raising this error, and the absence of extractable text
    cannot in general be attributed to a specific cause.
    """


def extract_text(file: bytes | BinaryIO) -> str:
    """Extract the text of a PDF from all pages, preserving page order.

    Accepts raw PDF bytes or a binary file-like object. Seekable
    streams are reset to the beginning before reading.

    Returns a non-empty extracted text string on success.

    Raises PDFExtractionError when the input type is invalid, the PDF
    cannot be parsed, the PDF is encrypted, or the PDF yields no
    extractable text. pypdf does not perform OCR, so the text layer of
    a scanned/image-only PDF looks exactly like that of any other
    textless PDF and extraction fails instead of returning empty text.

    This function never logs document contents or extracted text.
    """
    if isinstance(file, bytes):
        stream: io.BytesIO | BinaryIO = io.BytesIO(file)
    elif callable(getattr(file, "read", None)) and callable(getattr(file, "seek", None)):
        file.seek(0)
        stream = file
    else:
        raise PDFExtractionError(
            "Expected PDF bytes or a binary file-like object, "
            f"got {type(file).__name__}"
        )

    try:
        reader = pypdf.PdfReader(stream)
    except Exception as exc:
        raise PDFExtractionError("PDF could not be parsed") from exc

    if reader.is_encrypted:
        raise PDFExtractionError(
            "PDF is encrypted and cannot be extracted without a password"
        )

    page_texts = []
    extracted_bytes = 0
    try:
        if len(reader.pages) > _MAX_PDF_PAGES:
            record_guardrail_outcome("resource_limit")
            raise PDFExtractionError("PDF exceeds the page limit")
        for page in reader.pages:
            page_text = page.extract_text()
            if page_text.strip():
                extracted_bytes += len(page_text.encode("utf-8")) + bool(page_texts)
                if extracted_bytes > _MAX_EXTRACTED_UTF8_BYTES:
                    record_guardrail_outcome("resource_limit")
                    raise PDFExtractionError("PDF exceeds the extracted text limit")
                page_texts.append(page_text)
    except PDFExtractionError:
        raise
    except Exception as exc:
        raise PDFExtractionError("PDF text could not be extracted") from exc

    text = "\n".join(page_texts)

    if not text.strip():
        raise PDFExtractionError("PDF contains no extractable text")

    return text


def _derive_title(filename: str | None) -> str:
    """Derive a sanitized document title from the client filename.

    The filename is only ever used as a human-readable title,
    never as the Storage object path.
    """
    if not filename:
        return _DEFAULT_TITLE

    # Keep only the final path component to survive odd client filenames.
    base = filename.replace("\\", "/").split("/")[-1].strip()

    if base.lower().endswith(".pdf"):
        base = base[: -len(".pdf")]

    base = base.strip()

    if not base:
        return _DEFAULT_TITLE

    return base[:_TITLE_MAX_LENGTH]


def _generate_storage_path() -> str:
    # Server-generated, unique, and never derived from client input.
    return f"uploads/{uuid.uuid4()}.pdf"


# Bounds of the storage upload failure log's structured attributes.
# Both are derived from untrusted SDK exception objects, so they are
# validated before logging: only a numeric HTTP status and a short,
# strictly-shaped token are allowed through. Anything else — including
# message text, paths, and arbitrary object reprs — is replaced with a
# static placeholder. Values that were never set are logged as None.
_UNSAFE_LOG_PLACEHOLDER = "unsafe"
_LOGGED_STATUS_CODES = range(100, 600)
_LOGGED_CODE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$")


def _storage_upload_log_fields(exc: Exception) -> tuple[int | str | None, str | None]:
    """Sanitized ``(status, code)`` log fields for a Storage error.

    The Storage SDK raises heterogeneous exception objects whose
    attributes are never trusted input to the log stream: a numeric
    HTTP status or a short promoted-code token is fine, but anything
    else (message text, URLs, paths, reprs of arbitrary objects) is
    reduced to a static placeholder.
    """

    raw_status = getattr(exc, "status", None)
    logged_status: int | str | None

    # A bare ``None`` (attribute missing, or the SDK's own "not set")
    # is logged as None. ``bool`` is a subclass of ``int``: True/False
    # are not statuses. Strings ("500"), floats, and out-of-range
    # numbers are never statuses either.
    if raw_status is None:
        logged_status = None
    elif isinstance(raw_status, bool) or not isinstance(raw_status, int):
        logged_status = _UNSAFE_LOG_PLACEHOLDER
    elif raw_status in _LOGGED_STATUS_CODES:
        logged_status = raw_status
    else:
        logged_status = _UNSAFE_LOG_PLACEHOLDER

    raw_code = getattr(exc, "code", None)
    if isinstance(raw_code, str) and _LOGGED_CODE_PATTERN.match(raw_code):
        logged_code: str | None = raw_code
    elif raw_code is None:
        logged_code = None
    else:
        logged_code = _UNSAFE_LOG_PLACEHOLDER

    return logged_status, logged_code


def _upload_to_storage(
    storage: SyncStorageClient,
    storage_path: str,
    data: bytes,
) -> None:
    try:
        storage.from_(DOCUMENTS_BUCKET).upload(
            path=storage_path,
            file=data,
            file_options={"content-type": "application/pdf"},
        )
    except Exception as exc:
        # Log the stage and exception type only. Storage SDK error
        # messages can contain the internal storage path or bucket URL,
        # which must never appear in logs. The SDK's structured fields
        # are logged only after strict validation (_storage_upload_log_
        # fields): malformed values become a safe placeholder, and the
        # exception's message text is never logged.
        status_field, code_field = _storage_upload_log_fields(exc)
        logger.error(
            "Storage upload failed: type=%s status=%s code=%s",
            type(exc).__name__,
            status_field,
            code_field,
        )

        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Document storage is temporarily unavailable",
        ) from exc


async def _read_upload_limited(upload: UploadFile) -> bytes:
    """Read the upload with a bounded strategy and verify PDF content.

    An oversized file is rejected as soon as the limit is exceeded,
    so it is never fully loaded into memory.
    """
    chunks: list[bytes] = []
    size = 0

    limit = get_max_document_size()
    while True:
        chunk = await upload.read(_READ_CHUNK_SIZE)

        if not chunk:
            break

        size += len(chunk)

        if size > limit:
            await upload.close()

            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail=f"Document exceeds the {format_document_size_limit(limit)} upload limit",
            )

        chunks.append(chunk)

    data = b"".join(chunks)

    # Verify the actual content, not the declared MIME type.
    if not data.startswith(_PDF_SIGNATURE):
        await upload.close()

        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="File is not a valid PDF document",
        )

    return data


async def upload_document(
    pool: AsyncConnectionPool,
    storage: SyncStorageClient,
    *,
    user_role: str,
    upload: UploadFile,
    visibility: str | None,
    embedding_provider: EmbeddingProvider,
    limiters: ProviderLimiters | None = None,
    deadline_at: float | None = None,
) -> dict:
    # Public uploads are admin-only. The router admits only admins since
    # Phase 6.9.3, so this remains as defense in depth if the route-level
    # authorization is ever widened.
    # The safe default is explicit and always overrides the DB default.
    requested_visibility = visibility if visibility is not None else "internal"

    if requested_visibility == "public" and user_role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only admins can upload public documents",
        )

    data = await _read_upload_limited(upload)

    storage_path = _generate_storage_path()
    title = _derive_title(upload.filename)
    ingestion_attempt = uuid.uuid4()
    cleanup = get_cleanup_manager()

    # Phase 6.12: the upload runs through a bounded executor that HANDS
    # BACK A HANDLE to the actual worker. That handle is what makes the
    # cancellation path safe: cleanup can wait for the real upload to
    # finish (and possibly create the object) before deciding to delete.
    try:
        handle = await get_upload_executor().submit(
            _upload_to_storage,
            storage,
            storage_path,
            data,
        )
    except (BoundedExecutorBusy, BoundedExecutorClosed) as exc:
        logger.error(
            "Storage upload admission refused: %s", type(exc).__name__
        )

        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Document storage is temporarily unavailable",
        ) from exc

    try:
        await handle.result()
    except asyncio.CancelledError:
        logger.warning(
            "Document upload cancelled; scheduling Storage cleanup."
        )

        cleanup.request(
            pool,
            storage,
            storage_path,
            stage="upload_cancelled",
            settle=handle.wait_settled,
        )

        raise
    except Exception:
        # A raised upload does NOT prove the object was never created: a
        # transport error can surface after the remote write. Hand the
        # settled path to cleanup, which removes it only after a fresh
        # check says no committed row references it.
        removal = cleanup.request(
            pool,
            storage,
            storage_path,
            stage="upload_registration",
            settle=handle.wait_settled,
        )
        if removal is not None:
            await removal

        raise

    # Registration writes the row and its claim in one statement. The
    # object already exists, so a failure here leaves at most a
    # potential orphan (identifiable), never a row without an object.
    registration_commit_started = False
    try:
        async with pool.connection() as conn:
            async with conn.cursor() as cursor:
                document = await documents_repository.create_document(
                    cursor,
                    title=title,
                    storage_path=storage_path,
                    visibility=requested_visibility,
                    ingestion_attempt=ingestion_attempt,
                    lease_seconds=settings.ingestion_claim_lease_seconds,
                )

            registration_commit_started = True
            await conn.commit()

    except asyncio.CancelledError:
        logger.warning(
            "Document registration cancelled; scheduling Storage cleanup."
        )

        cleanup.request(
            pool,
            storage,
            storage_path,
            stage="upload_cancelled",
            settle=handle.wait_settled,
            registration_uncertain=registration_commit_started,
        )

        raise

    except Exception as exc:
        logger.error(
            "Failed to register document after Storage upload: %s",
            type(exc).__name__,
        )

        # The commit outcome may be uncertain: cleanup re-checks for a
        # committed row and preserves the object when it finds one.
        removal = cleanup.request(
            pool,
            storage,
            storage_path,
            stage="upload_registration",
            settle=handle.wait_settled,
            registration_uncertain=registration_commit_started,
        )
        if removal is not None:
            await removal

        if isinstance(exc, DATABASE_UNAVAILABLE_ERRORS):
            raise

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Document could not be registered",
        ) from exc

    # The document exists as `processing` with a live claim; run the
    # ingestion pipeline, which finalizes it atomically.
    return await _ingest_registered_document(
        pool,
        storage,
        embedding_provider,
        document=document,
        ingestion_attempt=ingestion_attempt,
        limiters=limiters,
        deadline_at=deadline_at,
    )


async def delete_document(
    pool: AsyncConnectionPool,
    storage: SyncStorageClient,
    *,
    document_id: uuid.UUID,
) -> None:
    """Delete a document, its chunks, and its Storage object.

    Phase 6.12 ordering: the database transition is committed FIRST and
    only then is the object removed. A `documents` row therefore never
    references an object this code removed. The residue of a failure is
    an unreferenced object (a potential orphan), which is identifiable
    and recoverable; a row pointing at a missing object is not produced.

    An uncertain commit (the exception does not tell us whether it was
    applied) never triggers a removal: the row may still exist and still
    need its object. An ambiguous outcome is resolved only by a read that
    positively shows the row is gone.
    """
    document_id = uuid.UUID(str(document_id))
    cleanup = get_cleanup_manager()
    storage_path = None
    commit_started = False
    committed = False
    removal = None

    try:
        async with pool.connection() as conn:
            async with conn.cursor() as cursor:
                storage_path = await documents_repository.delete_document(
                    cursor,
                    document_id=document_id,
                )

            if storage_path is None:
                # Zero rows: the document does not exist. Raising here
                # exits the pool connection with an exception, which
                # rolls back the (no-op) statement — no Storage call
                # happens for a missing document.
                logger.info(
                    "Document %s does not exist; deletion is a no-op.",
                    document_id,
                )

                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Document not found",
                )

            commit_started = True
            await conn.commit()
            committed = True
            from app.services.retrieval import invalidate_public_rag_cache

            invalidate_public_rag_cache()
            removal = cleanup.request(pool, storage, storage_path, stage="delete_requested")

    except asyncio.CancelledError:
        if commit_started and not committed:
            # The cleanup task may remove only if it can confirm the reference is gone.
            cleanup.request(pool, storage, storage_path, stage="delete_cancelled")
        raise
    except HTTPException:
        raise
    except Exception as exc:
        # Reconcile only after returning the original connection to the pool.
        if (
            commit_started
            and not committed
            and await _ambiguous_delete_says_gone(pool, document_id)
        ):
            committed = True
            removal = cleanup.request(pool, storage, storage_path, stage="delete_requested")
        if not committed:
            if isinstance(exc, DATABASE_UNAVAILABLE_ERRORS):
                raise
            stage = "database_commit" if commit_started else "database_deletion"
            logger.error("Document deletion failed at stage %s: %s", stage, type(exc).__name__)
            detail = (
                "Document deletion could not be confirmed"
                if commit_started else "Document could not be deleted"
            )
            raise HTTPException(500, detail=detail) from exc

    if removal is not None:
        await removal

    logger.info(
        "Document %s deleted with its chunks.",
        document_id,
    )


async def _ambiguous_delete_says_gone(
    pool: AsyncConnectionPool,
    document_id: uuid.UUID,
) -> bool | None:
    """Resolve an uncertain delete commit.

    Returns ``True`` only when a read positively shows the row is gone,
    ``False`` when it positively shows the row still exists, and ``None``
    when the read itself failed. Only ``True`` may authorise a removal.
    """
    try:
        async with pool.connection() as conn:
            async with conn.cursor() as cursor:
                exists = await documents_repository.document_exists(
                    cursor,
                    document_id=document_id,
                )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.error(
            "Document deletion commit is ambiguous and could not be "
            "reconciled for document %s: %s",
            document_id,
            type(exc).__name__,
        )

        return None

    return not exists


async def update_document_visibility(
    pool: AsyncConnectionPool,
    *,
    document_id: uuid.UUID,
    visibility: str,
) -> dict:
    """Update a document's visibility and return the stored record.

    Route policy is admin-only; the repo updates only visibility and
    the service maps DB failures to sanitized HTTP responses.
    """
    document_id = uuid.UUID(str(document_id))

    try:
        async with pool.connection() as conn:
            async with conn.cursor() as cursor:
                document = await documents_repository.set_document_visibility(
                    cursor,
                    document_id=document_id,
                    visibility=visibility,
                )

            if document is None:
                # Zero rows: the document does not exist. Raising here
                # exits the pool connection with an exception, which
                # rolls back the (no-op) statement.
                logger.info(
                    "Document %s does not exist; visibility update is a no-op.",
                    document_id,
                )

                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Document not found",
                )

            try:
                await conn.commit()
                from app.services.retrieval import invalidate_public_rag_cache

                invalidate_public_rag_cache()
            except Exception as exc:
                # Commit failure: the UPDATE statement succeeded, so
                # the commit outcome is UNCERTAIN — the visibility
                # change may already have been applied. The sanitized
                # error explicitly does NOT claim the database state is
                # unchanged; nothing here asserts persistence either
                # way.
                logger.error(
                    "Document visibility update failed at stage "
                    "database_commit for document %s: %s",
                    document_id,
                    type(exc).__name__,
                )

                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Document visibility update could not be confirmed",
                ) from exc
    except (HTTPException, *DATABASE_UNAVAILABLE_ERRORS):
        raise
    except Exception as exc:
        # Statement-stage database failures: the UPDATE itself raised
        # and was rolled back on context exit, so the database state is
        # unchanged. Stage + exception type only — never messages,
        # storage paths, or internal identifiers.
        logger.error(
            "Document visibility update failed at stage database_update "
            "for document %s: %s",
            document_id,
            type(exc).__name__,
        )

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Document could not be updated",
        ) from exc

    logger.info(
        "Document %s visibility set to %s.",
        document_id,
        document["visibility"],
    )

    return document


def _finalized_failure_category(exc: Exception) -> tuple[str, str]:
    """Map ingestion errors to safe persisted stage/message pairs.

    Unknown errors are reduced to a fixed ``unexpected`` outcome so raw
    exception text is never stored.
    """

    # Deferred import: the ingestion service imports extract_text
    # from this module, so a module-level import here would be
    # circular. At call time both modules are fully loaded.
    from app.services.ingestion import IngestionError

    if isinstance(exc, IngestionError):
        return exc.stage, str(exc)

    return "unexpected", "Document ingestion failed"


class _StatusConflictError(Exception):
    """A guarded terminal status write found no owned ``processing`` row.

    Raised by :func:`_record_ingestion_failure` when a newer terminal
    status won, or when the attempt no longer owns the row. The service
    layer translates it into the SAME sanitized ``HTTPException`` those
    helpers used to raise directly, so the HTTP contract is unchanged
    while the lifecycle metric can distinguish a status conflict from a
    persistence failure.
    """

    def __init__(self, message: str, *, detail: str):
        super().__init__(message)
        self.detail = detail


_STATUS_CONFLICT_DETAIL_READY = "Document status could not be finalized"
_STATUS_CONFLICT_DETAIL_FAILED = (
    "Document ingestion outcome could not be recorded"
)


def _record_document_lifecycle(outcome: str) -> None:
    """Record one document lifecycle outcome; NEVER raise.

    Exactly one terminal outcome per registered-document ingest:
    ``ready``, ``failed``, ``conflict`` (a newer terminal status won),
    ``cancelled`` (recorded exactly once, where the cancellation is
    handled — never by the detached marker), ``ambiguous_commit`` (the
    commit outcome of the atomic finalization was unknown), or
    ``unexpected`` (a status-persistence failure). Best-effort: a broken
    registry can never change persistence, cancellation, or HTTP
    behavior.
    """
    try:
        _provider_metrics.record_counter(
            "document_lifecycle_outcomes_total",
            {"document_lifecycle_outcome": outcome},
        )
    except Exception:  # pragma: no cover - metrics must be invisible
        pass


def _record_claim_event(event: str) -> None:
    """Record one claim event; NEVER raise."""
    try:
        _provider_metrics.record_counter(
            "document_claim_events_total", {"claim_event": event}
        )
    except Exception:  # pragma: no cover - metrics must be invisible
        pass


def _document_id(document: dict) -> uuid.UUID:
    # create_document returns a raw uuid.UUID from psycopg.
    identifier = document["id"]
    return identifier if isinstance(identifier, uuid.UUID) else uuid.UUID(str(identifier))


def _log_persistence_failure(
    stage: str,
    document_id: uuid.UUID,
    exc: Exception,
) -> None:
    # Same logging policy as the ingestion service: stage and
    # exception type only — never exception messages or tracebacks,
    # which can carry database error text or internal identifiers.
    logger.error(
        "Document status persistence failed at stage %s for document %s: %s",
        stage,
        document_id,
        type(exc).__name__,
    )


async def _record_ingestion_failure(
    pool: AsyncConnectionPool,
    document_id: uuid.UUID,
    ingestion_attempt: uuid.UUID,
    *,
    stage: str,
    message: str,
) -> dict:
    # Ingestion or cancellation failed; the outcome is recorded on the
    # existing document row, fenced by the attempt token so a stale or
    # already-finalized attempt can never overwrite the row.
    #
    # If this persistence operation fails, the failure must not be
    # misreported as success. A sanitized 500 is raised, and the
    # document may remain `processing` — where the lease will expire and
    # recovery will mark it `failed(stale_recovery)`.
    try:
        async with pool.connection() as conn:
            async with conn.cursor() as cursor:
                document = await documents_repository.mark_document_failed(
                    cursor,
                    document_id=document_id,
                    ingestion_attempt=ingestion_attempt,
                    stage=stage,
                    message=message,
                )

            await conn.commit()
    except Exception as exc:
        _log_persistence_failure("record_failed", document_id, exc)

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Document ingestion outcome could not be recorded",
        ) from exc

    if document is None:
        logger.error(
            "Document status update conflict for document %s: "
            "no owned processing row remaining.",
            document_id,
        )

        raise _StatusConflictError(
            "no owned processing row remaining",
            detail=_STATUS_CONFLICT_DETAIL_FAILED,
        )

    logger.info(
        "Document %s recorded as failed at stage %s.",
        document_id,
        stage,
    )

    return document


# Controlled, persistable category for an ingestion that was cancelled
# before it could finish (client disconnect or shutdown).
_CANCELLATION_STAGE = "request_cancelled"
_CANCELLATION_MESSAGE = "Document ingestion was interrupted before it finished"

# Strong references to the background cancellation-marker tasks: the
# event loop only keeps weak references to tasks, so an unreferenced
# task could otherwise be garbage collected mid-flight.
_CANCELLATION_TASKS: set[asyncio.Task] = set()

# Phase 6.12: the ingestion lease watchdog tasks, per request. Each
# request cancels its own watchdog in a `finally`; this set only makes
# forgotten tasks visible to shutdown.
_WATCHDOG_TASKS: set[asyncio.Task] = set()


async def _mark_cancelled_document(
    pool: AsyncConnectionPool,
    document_id: uuid.UUID,
    ingestion_attempt: uuid.UUID,
) -> None:
    """Best-effort persistence of an interrupted ingestion's outcome.

    Never raises: this runs detached from the cancelled request, and a
    failure to record the marker must not surface anywhere except the
    log (stage + exception type only). The write is fenced by the
    captured attempt token, so it can never overwrite a `ready` document
    or a newer attempt.
    """
    try:
        await _record_ingestion_failure(
            pool,
            document_id,
            ingestion_attempt,
            stage=_CANCELLATION_STAGE,
            message=_CANCELLATION_MESSAGE,
        )
    except _StatusConflictError:
        # The document already reached a terminal state (or a newer
        # attempt owns it): nothing to record, and nothing to report.
        logger.info(
            "Cancellation marker found no owned processing row for "
            "document %s.",
            document_id,
        )
    except Exception as exc:
        _log_persistence_failure("record_cancelled", document_id, exc)


def _record_cancellation(
    pool: AsyncConnectionPool,
    document_id: uuid.UUID,
    ingestion_attempt: uuid.UUID,
) -> None:
    """Schedule a detached marker for a cancelled ingestion.

    Called from the ``asyncio.CancelledError`` handler, so the
    interruption is recorded without delaying the cancellation itself.
    The task is referenced in :data:`_CANCELLATION_TASKS` until it
    completes. A cancellation raised inside the marker is never
    swallowed; it simply ends the marker, and recovery is the backstop.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # The coroutine is never constructed here, so no "coroutine was
        # never awaited" warning can be produced by this path.
        logger.error(
            "Document %s cancellation could not be recorded: no event loop",
            document_id,
        )
        return

    task = loop.create_task(
        _mark_cancelled_document(pool, document_id, ingestion_attempt)
    )
    _CANCELLATION_TASKS.add(task)
    task.add_done_callback(_CANCELLATION_TASKS.discard)


async def aclose_document_cancellation(*, grace: float) -> None:
    """Drain cancellation markers within a bounded grace.

    Never cancels a marker (it is a short database write) and never
    claims one completed after the grace.
    """
    pending = {task for task in _CANCELLATION_TASKS | _WATCHDOG_TASKS if not task.done()}

    if not pending:
        return

    _, still_running = await asyncio.wait(pending, timeout=grace)

    if still_running:
        logger.warning(
            "Document cancellation markers did not drain within %.1fs; "
            "%d still running",
            grace,
            len(still_running),
        )


async def _renew_claim_until_finished(
    pool: AsyncConnectionPool,
    document_id: uuid.UUID,
    ingestion_attempt: uuid.UUID,
    *,
    stop: asyncio.Event,
    claim_lost: threading.Event,
) -> None:
    """Renew the ingestion lease until the attempt finishes.

    A zero-row renewal is proof of claim loss (recovered, deleted, or
    already finalized): it sets `claim_lost` so no further provider batch
    is dispatched. A renewal *error* is not proof of anything and never
    sets the abort event; it is retried on the next tick.

    The renewal itself re-judges the claim against the database clock
    after any lock wait, so an expired lease can never renew itself.
    """
    interval = settings.ingestion_lease_renewal_interval_seconds

    while True:
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
            return
        except TimeoutError:
            pass

        try:
            async with pool.connection() as conn:
                async with conn.cursor() as cursor:
                    renewed = await documents_repository.renew_ingestion_claim(
                        cursor,
                        document_id=document_id,
                        ingestion_attempt=ingestion_attempt,
                        lease_seconds=settings.ingestion_claim_lease_seconds,
                    )

                await conn.commit()
                from app.services.retrieval import invalidate_public_rag_cache

                invalidate_public_rag_cache()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _record_claim_event("renew_failed")
            logger.error(
                "Ingestion claim renewal failed for document %s: %s",
                document_id,
                type(exc).__name__,
            )
            continue

        if not renewed:
            _record_claim_event("lost")
            logger.error(
                "Ingestion claim lost for document %s; stopping new "
                "provider dispatch.",
                document_id,
            )
            claim_lost.set()
            return

        _record_claim_event("renewed")


async def _ingest_registered_document(
    pool: AsyncConnectionPool,
    storage: SyncStorageClient,
    embedding_provider: EmbeddingProvider,
    *,
    document: dict,
    ingestion_attempt: uuid.UUID,
    limiters: ProviderLimiters | None = None,
    deadline_at: float | None = None,
) -> dict:
    """Ingest one registered document and persist its terminal status.

    The document row already exists as `processing` with a live claim
    (`ingestion_attempt`). This coroutine:

    - starts a lease watchdog that renews the claim while the pipeline
      runs, and stops it in a `finally` on every exit path,
    - runs the pipeline, whose finalization is ONE transaction
      (chunks + `ready` + cleared claim),
    - records a sanitized failure when the pipeline fails, fenced by the
      same attempt token,
    - on cancellation, schedules a detached `request_cancelled` marker
      (also fenced) and re-raises immediately.

    Cancellation is never swallowed and never converted into success.
    A marker is best-effort; if it cannot be persisted, the lease expires
    and recovery marks the document `failed(stale_recovery)`.

    Success is reported only after the atomic finalization transaction
    has committed.
    """

    # Deferred import avoids a circular dependency.
    from app.services.ingestion import (
        IngestionCommitUnconfirmed,
        IngestionError,
        ingest_document,
    )

    document_id = _document_id(document)

    stop = asyncio.Event()
    claim_lost = threading.Event()
    watchdog = asyncio.create_task(
        _renew_claim_until_finished(
            pool,
            document_id,
            ingestion_attempt,
            stop=stop,
            claim_lost=claim_lost,
        )
    )
    _WATCHDOG_TASKS.add(watchdog)
    watchdog.add_done_callback(_WATCHDOG_TASKS.discard)

    try:
        try:
            finalized = await ingest_document(
                pool,
                storage,
                embedding_provider,
                document_id=document_id,
                storage_path=document["storage_path"],
                ingestion_attempt=ingestion_attempt,
                limiters=limiters,
                deadline_at=deadline_at,
                abort_event=claim_lost,
            )

        except IngestionCommitUnconfirmed as exc:
            _record_document_lifecycle("ambiguous_commit")
            raise HTTPException(500, detail=str(exc)) from exc

        except Exception as exc:
            if isinstance(exc, IngestionError) and exc.stage == "claim_lost":
                if not claim_lost.is_set():
                    _record_claim_event("lost")
                _record_document_lifecycle("conflict")
                raise HTTPException(500, detail=_STATUS_CONFLICT_DETAIL_READY) from exc

            stage, message = _finalized_failure_category(exc)

            try:
                recorded = await _record_ingestion_failure(
                    pool,
                    document_id,
                    ingestion_attempt,
                    stage=stage,
                    message=message,
                )
            except _StatusConflictError as conflict:
                # A newer terminal status won: the lifecycle outcome is
                # `conflict`, and the identical sanitized 500 propagates.
                _record_document_lifecycle("conflict")
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail=conflict.detail,
                ) from conflict
            except asyncio.CancelledError:
                raise
            except Exception:
                # The failure could not be persisted: not `failed`,
                # not a conflict — the outcome itself is unknown.
                _record_document_lifecycle("unexpected")
                raise

            _record_document_lifecycle("failed")
            return recorded

        _record_document_lifecycle("ready")
        from app.services.retrieval import invalidate_public_rag_cache

        invalidate_public_rag_cache()
        return finalized

    except asyncio.CancelledError:
        _record_cancellation(pool, document_id, ingestion_attempt)
        # Exactly one lifecycle observation for this cancellation; the
        # detached marker task must never record a second one.
        _record_document_lifecycle("cancelled")
        raise

    finally:
        stop.set()
        watchdog.cancel()


__all__ = [
    "format_document_size_limit",
    "get_max_document_size",
    "PDFExtractionError",
    "aclose_document_cancellation",
    "delete_document",
    "extract_text",
    "update_document_visibility",
    "upload_document",
]
