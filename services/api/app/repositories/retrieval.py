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


# The repository module deliberately exposes no helper beyond
# retrieve_chunks: chunk creation/deletion stays with
# repositories/documents.py (ingestion), and results carry no
# embedding values.
