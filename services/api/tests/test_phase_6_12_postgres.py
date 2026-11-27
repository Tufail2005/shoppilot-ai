"""Real PostgreSQL fencing, recovery, and transaction tests. Disposable only."""

import asyncio
import uuid

import psycopg
import pytest

from app.repositories import documents
from tests.conftest import API_DATABASE_URL, _require_isolated_stack


_CHUNKS = [(0, "complete replacement", [0.5] * 768)]
_VECTOR = str(_CHUNKS[0][2])


@pytest.fixture
def rows():
    _require_isolated_stack()
    ids = []
    with psycopg.connect(API_DATABASE_URL, autocommit=True) as conn:
        def create(*, lease=None, age=0, status="processing", with_chunk=False):
            document_id, token = uuid.uuid4(), uuid.uuid4() if lease is not None else None
            conn.execute(
                """
                INSERT INTO public.documents
                    (id, title, storage_path, visibility, status, updated_at,
                     ingestion_attempt, ingestion_expires_at)
                VALUES (%s, 'Phase 6.12 test', %s, 'internal', %s,
                        clock_timestamp() - make_interval(secs => %s),
                        %s, clock_timestamp() + make_interval(secs => %s))
                """,
                (document_id, f"uploads/{document_id}.pdf", status, age, token, lease),
            )
            ids.append(document_id)
            if with_chunk:
                conn.execute(
                    "INSERT INTO public.document_chunks (document_id, content, chunk_index) "
                    "VALUES (%s, 'old chunk', 0)",
                    (document_id,),
                )
            return document_id, token

        try:
            yield create, conn
        finally:
            conn.execute("DELETE FROM public.documents WHERE id = ANY(%s)", (ids,))


async def _connect():
    return await psycopg.AsyncConnection.connect(API_DATABASE_URL, connect_timeout=5)


async def _wait_for_blocker(conn, waiter, blocker):
    async with asyncio.timeout(5):
        while True:
            result = await conn.execute("SELECT pg_blocking_pids(%s)", (waiter.info.backend_pid,))
            if blocker.info.backend_pid in (await result.fetchone())[0]:
                return
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("operation", ["finalize", "renew", "fail"])
def test_claim_expires_during_real_row_lock_wait(rows, operation):
    create, inspect = rows

    async def run():
        async with await _connect() as blocker, await _connect() as waiter:
            document_id, token = create(lease=2, with_chunk=True)
            await blocker.execute("SELECT id FROM public.documents WHERE id = %s FOR UPDATE", (document_id,))
            cursor = waiter.cursor()
            await cursor.execute(
                "SELECT ingestion_expires_at > clock_timestamp() FROM public.documents WHERE id = %s",
                (document_id,),
            )
            assert await cursor.fetchone() == (True,)
            args = {"document_id": document_id, "ingestion_attempt": token}
            if operation == "finalize":
                write = documents.finalize_document_ingestion(cursor, chunks=_CHUNKS, **args)
            elif operation == "renew":
                write = documents.renew_ingestion_claim(cursor, lease_seconds=120, **args)
            else:
                write = documents.mark_document_failed(cursor, stage="unexpected", message="test", **args)

            async with asyncio.TaskGroup() as tasks:
                async def attempt():
                    if operation == "finalize":
                        with pytest.raises(documents.DocumentClaimLost):
                            await write
                    else:
                        assert await write is (False if operation == "renew" else None)

                tasks.create_task(attempt())
                await _wait_for_blocker(blocker, waiter, blocker)
                result = await blocker.execute(
                    "SELECT ingestion_expires_at > clock_timestamp() FROM public.documents WHERE id = %s",
                    (document_id,),
                )
                assert await result.fetchone() == (True,)
                await blocker.execute(
                    "SELECT pg_sleep(greatest(0, extract(epoch FROM "
                    "(ingestion_expires_at - clock_timestamp())) + 0.02)) "
                    "FROM public.documents WHERE id = %s", (document_id,),
                )
                await blocker.commit()
        return document_id, token

    document_id, token = asyncio.run(run())
    assert inspect.execute(
        "SELECT status, ingestion_attempt, ingestion_expires_at < clock_timestamp() "
        "FROM public.documents WHERE id = %s", (document_id,),
    ).fetchone() == ("processing", token, True)
    assert _contents(inspect, document_id) == ["old chunk"]


def _contents(conn, document_id):
    return [
        row[0] for row in conn.execute(
            "SELECT content FROM public.document_chunks WHERE document_id = %s ORDER BY chunk_index",
            (document_id,),
        ).fetchall()
    ]


@pytest.mark.parametrize("first", ["delete", "finalize", "delete_again"])
def test_delete_and_finalize_lock_order(rows, first):
    create, inspect = rows
    document_id, token = create(lease=120, with_chunk=True)
    path = f"uploads/{document_id}.pdf"

    async def finalize(conn):
        return await documents.finalize_document_ingestion(
            conn.cursor(), document_id=document_id, ingestion_attempt=token, chunks=_CHUNKS
        )

    async def delete(conn):
        return await documents.delete_document(conn.cursor(), document_id=document_id)

    async def run():
        async with await _connect() as blocker, await _connect() as waiter:
            if first == "finalize":
                assert (await finalize(blocker))["status"] == "ready"
            else:
                assert await delete(blocker) == path

            async def second():
                if first == "delete":
                    with pytest.raises(documents.DocumentClaimLost):
                        await finalize(waiter)
                else:
                    assert await delete(waiter) == (path if first == "finalize" else None)

            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(second())
                await _wait_for_blocker(blocker, waiter, blocker)
                await blocker.commit()

    asyncio.run(run())
    assert inspect.execute("SELECT id FROM public.documents WHERE id = %s", (document_id,)).fetchone() is None
    assert _contents(inspect, document_id) == []


@pytest.mark.parametrize("invalid", ["missing", "embedding", "content", "index"])
def test_invalid_chunk_set_rolls_back_replacement(rows, monkeypatch, invalid):
    create, inspect = rows
    document_id, token = create(lease=120, with_chunk=True)

    async def invalid_insert(cursor, *, document_id, chunks):
        assert len(chunks) == 1
        await cursor.execute("DELETE FROM public.document_chunks WHERE document_id = %s", (document_id,))
        if invalid != "missing":
            await cursor.execute(
                "INSERT INTO public.document_chunks (document_id, content, embedding, chunk_index) "
                "VALUES (%s, %s, %s::extensions.vector, %s)",
                (document_id, "" if invalid == "content" else "bad",
                 None if invalid == "embedding" else _VECTOR,
                 1 if invalid == "index" else 0),
            )
        return len(chunks)  # The count check must not trust the driver count alone.

    monkeypatch.setattr(documents, "insert_document_chunks", invalid_insert)

    async def run():
        with pytest.raises(documents.DocumentChunkCountMismatch):
            async with await _connect() as conn:
                await documents.finalize_document_ingestion(
                    conn.cursor(), document_id=document_id, ingestion_attempt=token, chunks=_CHUNKS
                )

    asyncio.run(run())
    assert _contents(inspect, document_id) == ["old chunk"]
    assert inspect.execute(
        "SELECT status, ingestion_attempt FROM public.documents WHERE id = %s", (document_id,)
    ).fetchone() == ("processing", token)


def test_recovery_skips_locked_rows_and_drains_bounded_batches(rows):
    create, inspect = rows
    locked, _ = create(lease=-30, age=100, with_chunk=True)
    expired, _ = create(lease=-30, age=90)
    active, token = create(lease=120, age=1_000)
    legacy, _ = create(age=60)
    terminal, _ = create(status="ready", age=1_000)

    async def sweep(conn, policy, grace):
        count = await documents.recover_stale_documents(
            conn.cursor(), batch_size=1, legacy_policy=policy, legacy_grace_seconds=grace
        )
        await conn.commit()
        return count

    async def run():
        async with await _connect() as blocker, await _connect() as sweeper:
            await blocker.execute("SELECT id FROM public.documents WHERE id = %s FOR UPDATE", (locked,))
            assert await sweep(sweeper, "skip", 0) == 1
            assert await sweep(sweeper, "skip", 0) == 0
            await blocker.commit()
            assert await sweep(sweeper, "recover", 360) == 1
            assert await sweep(sweeper, "recover", 360) == 0
            assert await sweep(sweeper, "recover", 0) == 1
            assert await sweep(sweeper, "recover", 0) == 0

    asyncio.run(run())
    for document_id, expected in [
        (expired, ("failed", "stale_recovery", None)),
        (locked, ("failed", "stale_recovery", None)),
        (legacy, ("failed", "stale_recovery", None)),
        (active, ("processing", None, token)),
        (terminal, ("ready", None, None)),
    ]:
        assert inspect.execute(
            "SELECT status, failure_stage, ingestion_attempt FROM public.documents WHERE id = %s",
            (document_id,),
        ).fetchone() == expected
    assert _contents(inspect, locked) == ["old chunk"]


@pytest.mark.parametrize("token_matches", [True, False])
def test_renewal_preserves_version_and_updated_at(rows, token_matches):
    create, inspect = rows
    document_id, token = create(lease=30)
    query = (
        "SELECT version, updated_at, ingestion_attempt, ingestion_expires_at "
        "FROM public.documents WHERE id = %s"
    )
    before = inspect.execute(query, (document_id,)).fetchone()

    async def run():
        async with await _connect() as conn:
            return await documents.renew_ingestion_claim(
                conn.cursor(), document_id=document_id,
                ingestion_attempt=token if token_matches else uuid.uuid4(), lease_seconds=120,
            )

    assert asyncio.run(run()) is token_matches
    after = inspect.execute(query, (document_id,)).fetchone()
    assert before[:3] == after[:3]
    assert (after[3] > before[3]) is token_matches


def test_two_recovery_transactions_own_disjoint_rows(rows):
    create, inspect = rows
    first, _ = create(lease=-30, age=20)
    second, _ = create(lease=-30, age=10)

    async def sweep(conn):
        return await documents.recover_stale_documents(
            conn.cursor(), batch_size=1, legacy_policy="skip", legacy_grace_seconds=0
        )

    async def run():
        async with await _connect() as left, await _connect() as right:
            assert await sweep(left) == 1
            async with asyncio.timeout(2):
                assert await sweep(right) == 1
                assert await sweep(right) == 0

    asyncio.run(run())
    for document_id in (first, second):
        assert inspect.execute(
            "SELECT status, ingestion_attempt FROM public.documents WHERE id = %s", (document_id,)
        ).fetchone() == ("failed", None)
