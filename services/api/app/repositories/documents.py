import uuid
from collections.abc import Sequence

from psycopg import AsyncCursor


_DOCUMENT_COLUMNS = """
    id,
    title,
    storage_path,
    visibility,
    status,
    version,
    failure_stage,
    failure_message,
    created_at
"""

# Phase 6.12: internal claim columns. They are read by the service only
# and are never part of the public document shape (`_DOCUMENT_COLUMNS`),
# so they cannot reach `DocumentOut` or an HTTP response.
_CLAIM_COLUMNS = """
    ingestion_attempt,
    ingestion_expires_at
"""

_INSERT_CHUNK_SQL = """
    INSERT INTO public.document_chunks (
        document_id,
        content,
        embedding,
        chunk_index
    )
    VALUES (%s, %s, %s::extensions.vector, %s)
"""

# Lock the row and evaluate its claim against the DATABASE CLOCK at the
# instant the lock is held. `clock_timestamp()` (not `now()` /
# `transaction_timestamp()`) is deliberate: a finalization or renewal
# statement can wait behind another transaction's row lock, and the
# claim must be re-judged after that wait, not against the instant the
# transaction began. This is what stops an expired claim from being
# resurrected by a lock wait.
_LOCK_DOCUMENT_SQL = """
    SELECT id
    FROM public.documents
    WHERE id = %s
    FOR UPDATE
"""

_LIVE_CLAIM_SQL = """
    SELECT 1
    FROM public.documents
    WHERE id = %s
      AND status = 'processing'
      AND ingestion_attempt = %s
      AND ingestion_expires_at > clock_timestamp()
"""

_MARK_READY_SQL = f"""
    UPDATE public.documents
    SET
        status = 'ready',
        failure_stage = NULL,
        failure_message = NULL,
        ingestion_attempt = NULL,
        ingestion_expires_at = NULL,
        updated_at = now()
    WHERE id = %s
      AND status = 'processing'
      AND ingestion_attempt = %s
    RETURNING {_DOCUMENT_COLUMNS}
"""

_MARK_FAILED_SQL = f"""
    UPDATE public.documents
    SET
        status = 'failed',
        failure_stage = %s,
        failure_message = %s,
        ingestion_attempt = NULL,
        ingestion_expires_at = NULL,
        updated_at = now()
    WHERE id = %s
      AND status = 'processing'
      AND ingestion_attempt = %s
    RETURNING {_DOCUMENT_COLUMNS}
"""

_RENEW_CLAIM_SQL = """
    UPDATE public.documents
    SET ingestion_expires_at =
            clock_timestamp() + make_interval(secs => %s)
    WHERE id = %s
      AND status = 'processing'
      AND ingestion_attempt = %s
      AND ingestion_expires_at > clock_timestamp()
    RETURNING 1
"""

# SKIP LOCKED leaves rows owned by an in-progress writer for a later pass.
_RECOVER_STALE_SQL = """
    WITH stale AS (
        SELECT id
        FROM public.documents
        WHERE status = 'processing'
          AND (
                (
                    ingestion_expires_at IS NOT NULL
                    AND ingestion_expires_at <= clock_timestamp()
                )
                OR (
                    %s AND ingestion_attempt IS NULL
                    AND updated_at
                        < clock_timestamp() - make_interval(secs => %s)
                )
              )
        ORDER BY updated_at, id
        LIMIT %s
        FOR UPDATE SKIP LOCKED
    )
    UPDATE public.documents AS d
    SET
        status = 'failed',
        failure_stage = 'stale_recovery',
        failure_message = 'Ingestion did not finish and was abandoned',
        ingestion_attempt = NULL,
        ingestion_expires_at = NULL,
        updated_at = now()
    FROM stale
    WHERE d.id = stale.id
      AND d.status = 'processing'
    RETURNING d.id
"""

_CHUNK_SET_SQL = """
    SELECT
        count(*),
        count(*) FILTER (WHERE embedding IS NULL),
        count(*) FILTER (WHERE content = ''),
        coalesce(min(chunk_index), -1),
        coalesce(max(chunk_index), -1)
    FROM public.document_chunks
    WHERE document_id = %s
"""


class DocumentClaimLost(Exception):
    """The writing attempt no longer owns the document row.

    Raised inside the finalization transaction when the row is gone, is
    no longer `processing`, carries a different attempt token, or has an
    expired lease. The caller must not write anything and must never
    report success.
    """


class DocumentChunkCountMismatch(Exception):
    """The persisted chunk set does not equal the prepared chunk set."""


async def _lock_live_claim(
    cursor: AsyncCursor, document_id: uuid.UUID, ingestion_attempt: uuid.UUID
) -> bool:
    await cursor.execute(_LOCK_DOCUMENT_SQL, [document_id])
    if await cursor.fetchone() is None:
        return False

    # A predicate or projection in the locking statement can run before the wait.
    await cursor.execute(_LIVE_CLAIM_SQL, [document_id, ingestion_attempt])
    return (await cursor.fetchone()) is not None


async def create_document(
    cursor: AsyncCursor,
    *,
    title: str,
    storage_path: str,
    visibility: str,
    ingestion_attempt: uuid.UUID,
    lease_seconds: float,
) -> dict:
    """Insert one document row together with its ingestion claim.

    The row, its `processing` status, and its claim are written by ONE
    statement, so there is never a window in which a `processing`
    document exists without an owner. Visibility is always explicit
    here; the database's `public` default is never relied upon. The
    returned mapping includes the internal claim columns.
    """
    await cursor.execute(
        f"""
        INSERT INTO public.documents (
            title,
            storage_path,
            visibility,
            status,
            ingestion_attempt,
            ingestion_expires_at
        )
        VALUES (
            %s, %s, %s, 'processing', %s,
            clock_timestamp() + make_interval(secs => %s)
        )
        RETURNING {_DOCUMENT_COLUMNS}, {_CLAIM_COLUMNS}
        """,
        [title, storage_path, visibility, ingestion_attempt, lease_seconds],
    )

    row = await cursor.fetchone()

    if row is None:
        raise RuntimeError("Document creation returned no row")

    column_names = [column.name for column in cursor.description]

    document = dict(zip(column_names, row, strict=True))

    return document


def _vector_literal(values: list[float]) -> str:
    """Render one validated embedding vector as a pgvector text literal.

    The values must already have been validated as finite numbers by
    the ingestion service (768 values, numeric but not bool, finite).
    Every element is rendered through ``repr(float(...))``, so the
    string contains only digits, signs, decimal points, exponents, and
    separators — no quoting or interpolation of external input is
    involved. The literal is then passed to psycopg as a bound text
    parameter cast with ``::extensions.vector`` by the caller.

    Returns e.g. ``"[0.0123,-0.987]"``.
    """

    return "[" + ",".join(repr(float(value)) for value in values) + "]"


async def insert_document_chunks(
    cursor: AsyncCursor,
    *,
    document_id: uuid.UUID,
    chunks: Sequence[tuple[int, str, list[float]]],
) -> int:
    """Replace all chunks of one document, preserving chunk order.

    Each `chunks` item is ``(chunk_index, content, embedding)``, where
    ``chunk_index`` is the chunk's zero-based position in the document
    and ``embedding`` is a validated 768-value vector. The current
    chunk set of the document is deleted first and the new rows are
    inserted afterwards, all as parameterized SQL on the caller's
    cursor/transaction:

    - The ``unique (document_id, chunk_index)`` constraint from the
      initial schema guards against duplicate chunks ever persisting;
      replace-on-ingest keeps re-ingestion idempotent instead of
      failing on duplicate ingestion.
    - Because the DELETE and the INSERTs share the caller's
      transaction, a failure partway through is rolled back together
      with the deletion — the previous chunk set (if any) survives
      untouched and no partial set is left behind.
    - The `embedding` column is kept out of user-facing responses
      upstream; it is transmitted only as a database parameter.

    Returns the number of rows inserted (the caller's transaction is
    not committed here; that is the service's responsibility).

    Raises ``ValueError`` when `chunks` is empty: wiping a document's
    chunks without inserting anything is never an ingestion outcome
    (extraction rejects textless PDFs before chunking) and must not
    happen silently.
    """

    if not chunks:
        raise ValueError(
            "insert_document_chunks requires at least one chunk; "
            "an empty chunk set would delete existing chunks without "
            "replacing them"
        )

    # The schema-sequence-preserving flow relied on by the caller:
    # the DELETE runs on the same cursor/transaction as the INSERTs.
    await cursor.execute(
        """
        DELETE FROM public.document_chunks
        WHERE document_id = %s
        """,
        [document_id],
    )

    # executemany batches the INSERTs onto one prepared statement.
    rows = [
        (
            document_id,
            content,
            _vector_literal(embedding),
            chunk_index,
        )
        for chunk_index, content, embedding in chunks
    ]

    await cursor.executemany(_INSERT_CHUNK_SQL, rows)

    return cursor.rowcount


async def _chunk_set_matches(
    cursor: AsyncCursor,
    *,
    document_id: uuid.UUID,
    expected_count: int,
) -> bool:
    """Verify the persisted chunk set against the prepared one.

    One aggregate statement, inside the caller's transaction, checks the
    row count, that every row has an embedding, that no content is
    empty, and that the indices are exactly ``0 .. expected-1``.
    """
    await cursor.execute(_CHUNK_SET_SQL, [document_id])

    row = await cursor.fetchone()

    if row is None:
        return False

    (count, missing_embeddings, empty_content, lowest, highest) = row

    return (
        count == expected_count
        and missing_embeddings == 0
        and empty_content == 0
        and lowest == 0
        and highest == expected_count - 1
    )


async def finalize_document_ingestion(
    cursor: AsyncCursor,
    *,
    document_id: uuid.UUID,
    ingestion_attempt: uuid.UUID,
    chunks: Sequence[tuple[int, str, list[float]]],
) -> dict:
    """Atomically replace chunks and mark the document `ready`.

    This is the ONLY successful finalization path. On the caller's
    cursor/transaction it:

    1. locks the document row (`FOR UPDATE`),
    2. re-judges status, attempt token and lease against the database
       clock *after* the lock is held,
    3. replaces the chunk set,
    4. verifies the persisted count and embedding invariants,
    5. moves the row to `ready` and clears the claim.

    Nothing is committed here; the service commits, so a crash or a
    failure at any step rolls back the chunk replacement AND the status
    change together. There is no state in which a `ready` document has a
    partial or unverified chunk set.

    Raises :class:`DocumentClaimLost` when the attempt no longer owns the
    row (gone, not `processing`, wrong token, or expired lease) and
    :class:`DocumentChunkCountMismatch` when the persisted set does not
    match the prepared one. Both leave the previous chunk set intact.
    """

    if not chunks:
        raise DocumentChunkCountMismatch(
            "A successful ingestion must persist at least one chunk"
        )

    if not await _lock_live_claim(cursor, document_id, ingestion_attempt):
        raise DocumentClaimLost(
            "The ingestion attempt no longer owns the document"
        )

    inserted = await insert_document_chunks(
        cursor,
        document_id=document_id,
        chunks=chunks,
    )

    # psycopg reports the total affected rows for executemany; -1/None
    # mean "not reported" and are treated as unknown rather than as a
    # mismatch. The aggregate check below is authoritative either way.
    if isinstance(inserted, int) and inserted >= 0 and inserted != len(chunks):
        raise DocumentChunkCountMismatch(
            "The inserted chunk count does not match the prepared chunk count"
        )

    if not await _chunk_set_matches(
        cursor,
        document_id=document_id,
        expected_count=len(chunks),
    ):
        raise DocumentChunkCountMismatch(
            "The persisted chunk set does not match the prepared chunk set"
        )

    document = await _mark_document_ready(
        cursor, document_id=document_id, ingestion_attempt=ingestion_attempt
    )

    if document is None:
        # The token/status predicate no longer matched under the lock.
        raise DocumentClaimLost(
            "The ingestion attempt no longer owns the document"
        )

    return document


async def set_document_visibility(
    cursor: AsyncCursor,
    *,
    document_id: uuid.UUID,
    visibility: str,
) -> dict | None:
    """Set one document's visibility and return the updated row.

    Phase 5.9: a non-transition metadata update. Unlike the guarded
    status transitions above, there is deliberately NO `status` guard
    on this statement: visibility is settable for every document
    status (`processing`/`ready`/`failed`, matching the deletion
    policy), and a single-statement UPDATE serializes safely with a
    concurrent status write through Postgres row locking. Zero updated
    rows therefore means only one thing — the document id does not
    exist — and the caller reports 404.

    The statement touches exactly `visibility` and `updated_at`
    (explicit, because no trigger maintains it). It never alters
    `status`, the failure fields, `title`, `version`, the claim columns
    or the row's `storage_path`, and it never touches document_chunks.
    `visibility` is a Pydantic-validated Literal bound as a parameter.

    The existing SELECT RLS policies evaluate the row's *current*
    visibility value at query time, so the change takes effect
    immediately for readers; no policy change is required.

    Returns the updated document row (exactly one row updated), or
    ``None`` when zero rows matched — the caller must report
    not-found and never claim an update was persisted.
    """

    await cursor.execute(
        f"""
        UPDATE public.documents
        SET
            visibility = %s,
            updated_at = now()
        WHERE id = %s
        RETURNING {_DOCUMENT_COLUMNS}
        """,
        [visibility, document_id],
    )

    return await _fetch_updated_row(cursor)


async def _mark_document_ready(
    cursor: AsyncCursor,
    *,
    document_id: uuid.UUID,
    ingestion_attempt: uuid.UUID,
) -> dict | None:
    """Transition one claimed document from `processing` to `ready`.

    The guard requires `status = 'processing' AND ingestion_attempt =
    :attempt`, so neither a terminal document nor a newer attempt can be
    overwritten by a late writer, and the claim is cleared in the same
    statement that makes the row terminal. The failure fields are
    cleared on `ready`, which the Phase 5.7 check constraint
    (`documents_failure_fields_only_when_failed`) requires.

    `updated_at` is set explicitly because no trigger maintains it.

    Returns the updated document row (exactly one row transitioned
    from `processing`), or ``None`` when zero rows transitioned — the
    caller must then treat the outcome as conflict/failure and never
    claim `ready` was persisted.
    """

    await cursor.execute(_MARK_READY_SQL, [document_id, ingestion_attempt])

    return await _fetch_updated_row(cursor)


async def mark_document_failed(
    cursor: AsyncCursor,
    *,
    document_id: uuid.UUID,
    ingestion_attempt: uuid.UUID,
    stage: str,
    message: str,
) -> dict | None:
    """Transition one claimed document from `processing` to `failed`.

    `stage` and `message` are sanitized, application-controlled values
    (a controlled failure-stage slug and a static message — never
    uncontrolled exception text, storage paths, credentials, or document
    contents). They are bound as parameters; the Phase 5.7 check
    constraint requires exactly this pair on a `failed` document that
    records failure information.

    The `status = 'processing' AND ingestion_attempt = :attempt` guard
    applies: zero updated rows means the document is no longer owned by
    this attempt (conflict), and the caller must treat that as a
    persistence failure rather than claiming `failed` was recorded. A
    failure marker can therefore never overwrite a committed `ready`
    document.
    """

    if not await _lock_live_claim(cursor, document_id, ingestion_attempt):
        return None

    await cursor.execute(
        _MARK_FAILED_SQL,
        [stage, message, document_id, ingestion_attempt],
    )

    return await _fetch_updated_row(cursor)


async def renew_ingestion_claim(
    cursor: AsyncCursor,
    *,
    document_id: uuid.UUID,
    ingestion_attempt: uuid.UUID,
    lease_seconds: float,
) -> bool:
    """Extend one attempt's lease; return False when it no longer owns it.

    The predicate requires the matching token, `processing` status, AND
    an unexpired lease evaluated on the database clock *after* any lock
    wait. An expired claim can therefore never renew itself, before or
    after recovery runs. `updated_at` is deliberately untouched: the
    lease is the liveness signal, not the row's last content change.
    """

    if not await _lock_live_claim(cursor, document_id, ingestion_attempt):
        return False

    await cursor.execute(
        _RENEW_CLAIM_SQL,
        [lease_seconds, document_id, ingestion_attempt],
    )

    return (await cursor.fetchone()) is not None


async def recover_stale_documents(
    cursor: AsyncCursor,
    *,
    batch_size: int,
    legacy_policy: str,
    legacy_grace_seconds: float,
) -> int:
    """Mark expired ingestion attempts `failed(stale_recovery)`.

    Bounded to `batch_size` rows and `SKIP LOCKED`, so concurrent
    recoveries and live finalizations never block each other. The
    transition is idempotent: a second run finds nothing, and terminal
    rows are never selected.

    When `legacy_policy` is ``"recover"``, claim-less (pre-6.12)
    `processing` rows older than `legacy_grace_seconds` are included.
    A grace of 0 makes every claim-less `processing` row eligible, so it
    is NOT a way to disable legacy recovery — ``"skip"`` is.

    Returns the number of rows transitioned. No chunk row and no Storage
    object is touched: an abandoned attempt keeps its (non-retrievable)
    chunks, and its object is still legitimately referenced by the row.
    """

    await cursor.execute(
        _RECOVER_STALE_SQL,
        [legacy_policy == "recover", legacy_grace_seconds, batch_size],
    )

    return len(await cursor.fetchall())


async def delete_document(
    cursor: AsyncCursor,
    *,
    document_id: uuid.UUID,
) -> str | None:
    """Delete one document row and return its internal storage_path.

    The ``RETURNING`` clause yields the row's storage_path in the same
    statement that deletes it. Zero fetched rows means the document id
    does not exist: the caller must report not-found and must not
    attempt any Storage removal, since the object path is only ever
    known from the row.

    The document's chunk rows are removed by the schema's existing
    foreign key (``document_chunks.document_id references
    documents(id) on delete cascade`` from the initial schema) as part
    of this same statement. No separate chunk deletion is performed,
    and this file therefore contains no chunk-deletion statement for
    deletion purposes.

    The storage_path is an internal value: it is used only to address
    the Storage object, never logged, and never returned to callers
    above the service layer or placed in responses.

    Parameterized SQL. Commit semantics follow the repository
    convention in this module: the statement runs on the caller's
    cursor/transaction, and the caller (service) commits. The row lock
    this statement takes serializes it with finalization. A committed
    finalization leaves the row available for deletion.

    Returns the deleted row's storage_path, or ``None`` when no row
    matched ``document_id``.
    """
    await cursor.execute(
        """
        DELETE FROM public.documents
        WHERE id = %s
        RETURNING storage_path
        """,
        [document_id],
    )

    row = await cursor.fetchone()

    if row is None:
        return None

    return row[0]


async def document_exists(
    cursor: AsyncCursor,
    *,
    document_id: uuid.UUID,
) -> bool:
    """Read-only existence probe used only to interpret an unclear commit."""
    await cursor.execute(
        "SELECT EXISTS (SELECT 1 FROM public.documents WHERE id = %s)",
        [document_id],
    )

    row = await cursor.fetchone()

    return bool(row[0]) if row is not None else False


async def _fetch_updated_row(cursor: AsyncCursor) -> dict | None:
    """Return the single RETURNING row, or None for a zero-row update."""

    row = await cursor.fetchone()

    if row is None:
        return None

    column_names = [column.name for column in cursor.description]

    return dict(zip(column_names, row, strict=True))
