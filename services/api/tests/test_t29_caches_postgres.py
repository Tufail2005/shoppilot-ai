"""Real PostgreSQL tests for T-29.3 cross-process cache invalidation & visibility safety."""

from __future__ import annotations

import asyncio
import json
import os
import uuid

import psycopg
from psycopg_pool import AsyncConnectionPool

from app.services import embeddings, retrieval


def test_public_rag_cache_cross_process_visibility_and_delete_postgres():
    dsn = os.environ["TEST_DATABASE_URL"]
    admin_dsn = os.environ["TEST_ADMIN_DATABASE_URL"]
    doc_id = uuid.uuid4()
    vec = [0.01] * embeddings.EMBEDDING_DIMENSIONS
    vec[0] = 1.0
    embed_calls = 0

    class FakeEmbed:
        model = embeddings.EMBEDDING_MODEL

        def embed_query(self, texts):
            nonlocal embed_calls
            embed_calls += 1
            return [list(vec)]

    with psycopg.connect(admin_dsn) as conn:
        with conn.transaction():
            conn.execute(
                """
                INSERT INTO public.documents (id, title, storage_path, visibility, status)
                VALUES (%s, %s, %s, 'public', 'ready')
                """,
                (doc_id, "T29 Cache Test Policy", f"t29/{doc_id}.txt"),
            )
            conn.execute(
                """
                INSERT INTO public.document_chunks (document_id, content, chunk_index, embedding)
                VALUES (%s, %s, 0, %s::extensions.vector)
                """,
                (doc_id, "Returns are accepted within 30 days.", json.dumps(vec)),
            )

    async def _run():
        retrieval.invalidate_public_rag_cache()
        emb = FakeEmbed()
        async with AsyncConnectionPool(dsn, min_size=1, max_size=2, open=False) as pool:
            # 1. Initial public query -> misses cache, finds chunk
            r1 = await retrieval.retrieve(pool, emb, query="t29 cache return policy", user_role="customer")
            assert any(row["document_id"] == doc_id for row in r1)
            assert embed_calls == 1

            # 2. Second query -> hits cache (no new embed call)
            r2 = await retrieval.retrieve(pool, emb, query="t29 cache return policy", user_role="customer")
            assert any(row["document_id"] == doc_id for row in r2)
            assert embed_calls == 1

            # 3. Cross-process public -> internal transition WITHOUT local invalidation
            with psycopg.connect(admin_dsn) as conn:
                with conn.transaction():
                    conn.execute(
                        "UPDATE public.documents SET visibility = 'internal', version = version + 1, updated_at = now() WHERE id = %s",
                        (doc_id,),
                    )

            r_after_internal = await retrieval.retrieve(pool, emb, query="t29 cache return policy", user_role="customer")
            assert not any(row["document_id"] == doc_id for row in r_after_internal)
            assert embed_calls == 2

            # Admin can still see internal document, and never populates public cache
            r_admin = await retrieval.retrieve(pool, emb, query="t29 cache return policy", user_role="admin")
            assert any(row["document_id"] == doc_id for row in r_admin)

            # 4. Restore public -> verify customer sees it, then external DELETE removes it
            with psycopg.connect(admin_dsn) as conn:
                with conn.transaction():
                    conn.execute(
                        "UPDATE public.documents SET visibility = 'public', version = version + 1, updated_at = now() WHERE id = %s",
                        (doc_id,),
                    )
            r_restored = await retrieval.retrieve(pool, emb, query="t29 cache return policy", user_role="customer")
            assert any(row["document_id"] == doc_id for row in r_restored)

            with psycopg.connect(admin_dsn) as conn:
                with conn.transaction():
                    conn.execute("DELETE FROM public.documents WHERE id = %s", (doc_id,))

            r_deleted = await retrieval.retrieve(pool, emb, query="t29 cache return policy", user_role="customer")
            assert not any(row["document_id"] == doc_id for row in r_deleted)

    try:
        asyncio.run(_run())
    finally:
        with psycopg.connect(admin_dsn) as conn:
            with conn.transaction():
                conn.execute("DELETE FROM public.documents WHERE id = %s", (doc_id,))
