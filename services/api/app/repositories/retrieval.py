"""Parameterized, visibility-scoped pgvector retrieval for ready documents."""

from collections.abc import Sequence

from psycopg import AsyncCursor

# Reuse of the ingestion vector literal: validated floats only, bound
# with the same %s::extensions.vector cast as insert_document_chunks.
from app.repositories.documents import _vector_literal  # noqa: PLC2701


_RETRIEVAL_LIMIT = 5

# Score authorized IDs before sorting so IVFFlat cannot omit qualifying
# rows before the cutoff and tie-breakers. Fetch text only for the top five.
_RETRIEVE_CHUNKS_SQL = f"""
    WITH eligible AS MATERIALIZED (
        SELECT c.id, c.document_id, c.chunk_index,
               c.embedding <=> %s::extensions.vector AS distance
        FROM public.document_chunks AS c
        JOIN public.documents AS d ON d.id = c.document_id
        WHERE d.status = 'ready'
          AND d.visibility::text = ANY(%s)
    ), nearest AS (
        SELECT id, document_id, chunk_index, distance
        FROM eligible
        WHERE distance >= 0
          AND distance < %s
        ORDER BY distance, document_id, chunk_index
        LIMIT {_RETRIEVAL_LIMIT}
    )
    SELECT
        nearest.id,
        nearest.document_id,
        d.title,
        d.visibility,
        nearest.chunk_index,
        c.content,
        nearest.distance
    FROM nearest
    JOIN public.documents AS d ON d.id = nearest.document_id
    JOIN public.document_chunks AS c ON c.id = nearest.id
    ORDER BY nearest.distance, nearest.document_id, nearest.chunk_index
"""


async def retrieve_chunks(
    cursor: AsyncCursor,
    *,
    query_embedding: Sequence[float],
    visibility: Sequence[str],
    max_cosine_distance: float = 1.0,
) -> list[dict]:
    """Return the closest permitted chunks below the strict cosine distance cutoff.

    The finite interval also excludes undefined distances: PostgreSQL
    compares NaN above finite numbers, and WHERE excludes NULL.
    """

    literal = _vector_literal(list(query_embedding))
    await cursor.execute(
        _RETRIEVE_CHUNKS_SQL,
        [literal, list(visibility), max_cosine_distance],
    )
    rows = await cursor.fetchall()

    column_names = [column.name for column in cursor.description]

    return [dict(zip(column_names, row, strict=True)) for row in rows]


async def get_public_kb_fingerprint(cursor: AsyncCursor) -> str:
    """Return a lightweight cross-process fingerprint of ready public documents."""
    await cursor.execute(
        """
        SELECT
            COUNT(*)::bigint,
            COALESCE(MAX(updated_at), 'epoch'::timestamptz)::text,
            COALESCE(
                SUM(pg_catalog.hashtext(id::text || ':' || version::text || ':' || updated_at::text)::bigint),
                0
            )::bigint
        FROM public.documents
        WHERE status = 'ready'
          AND visibility = 'public'
        """
    )
    row = await cursor.fetchone()
    if not row:
        return "0:epoch:0"
    return f"{row[0]}:{row[1]}:{row[2]}"


async def citations_still_visible(cursor, *, pairs, user_id, role, visibility) -> bool:
    chunks, documents = zip(*pairs)
    await cursor.execute(
        """
        SELECT NOT EXISTS (
            SELECT 1 FROM unnest(%s::uuid[], %s::uuid[]) AS cited(chunk_id, document_id)
            WHERE NOT EXISTS (
                SELECT 1 FROM public.document_chunks c
                JOIN public.documents d ON d.id=c.document_id
                WHERE c.id=cited.chunk_id AND d.id=cited.document_id
                  AND d.status='ready' AND d.visibility::text=ANY(%s)
            )
        ) AND EXISTS (
            SELECT 1 FROM public.profiles WHERE id=%s AND role::text=%s
        )
        """,
        (list(chunks), list(documents), list(visibility), user_id, role),
    )
    return (await cursor.fetchone())[0]
