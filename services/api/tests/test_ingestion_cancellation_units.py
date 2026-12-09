"""Offline unit tests for Phase 6.7 ingestion admission and cancellation.

No database, Storage service, or Gemini credentials: Storage, the pool,
and the chunk repository are faked exactly like
``test_ingestion_units.py``, and the provider is a plain callable whose
"slow work" is a ``threading.Event`` blocked inside the worker thread.
Blocking a thread (rather than awaiting) keeps every race deterministic:
an executor thread cannot be released by a scheduler tick.

Covered here: the single combined ``ingestion_gate`` + ``embedding``
admission that spans every batch, one-ingestion-at-a-time behavior,
capacity refusal (``embedding_saturated``), shutdown refusal without any
provider attempt, cancellation that keeps the permit held until the
thread returns, and embedding-failure normalization on the admitted
path.
"""

import asyncio
import os
import threading
import time
import uuid
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.core.bounded_executor import BoundedExecutor
from app.core.provider_concurrency import (
    ProviderBusyError,
    ProviderLimiters,
    ProviderShutdownError,
)
from app.main import app
from app.repositories import documents as documents_repository
from app.services import documents, ingestion
from app.services.chunking import chunk_text
from app.services.documents import extract_text
from app.services.embeddings import EmbeddingError
from app.services.ingestion import IngestionError, ingest_document
from tests.ingestion_fakes import FakeStorageClient, FakeStorageState
from tests.test_documents_units import _build_encrypted_pdf, _build_pdf
from tests.test_ingestion_units import FakeConnection, FakePool


_STORAGE_PATH = "uploads/phase-6-7-admission.pdf"
_DOCUMENT_ID = uuid.UUID("00000000-0000-0000-0000-000000000c71")
_BATCH_SIZE = 2
_DIMENSIONS = 768


_PDF = _build_pdf([" ".join(f"w{number}" for number in range(4200))])
_CHUNKS = chunk_text(extract_text(_PDF))
assert len(_CHUNKS) >= 5, "premise: several batches per document"


def _limiters(
    *,
    embedding: int = 4,
    generation: int = 2,
    rag_wait: float = 2.0,
    ingestion_wait: float = 20.0,
) -> ProviderLimiters:
    return ProviderLimiters(
        embedding_limit=embedding,
        generation_limit=generation,
        rag_wait_seconds=rag_wait,
        ingestion_wait_seconds=ingestion_wait,
    )


def _make_storage() -> FakeStorageClient:
    state = FakeStorageState()
    state.objects[_STORAGE_PATH] = _PDF
    return FakeStorageClient(state)


@pytest.fixture
def insertion_calls(monkeypatch) -> list[dict]:
    calls: list[dict] = []

    async def fake_insert(cursor, *, document_id, chunks):
        calls.append({"document_id": document_id, "chunks": list(chunks)})
        cursor._rowcount = len(chunks)
        return len(chunks)

    monkeypatch.setattr(
        documents_repository, "insert_document_chunks", fake_insert
    )
    return calls


class BlockingEmbeddingProvider:
    """A provider whose first call blocks inside the worker thread."""

    def __init__(self, *, dimensions: int = _DIMENSIONS):
        self.dimensions = dimensions
        self.calls: list[list[str]] = []
        self.started = threading.Event()
        self.release = threading.Event()
        self.cancel_events: list[object] = []

    def embed_documents(self, texts, *, cancel_event=None, deadline_at=None):
        self.calls.append(list(texts))
        self.cancel_events.append(cancel_event)
        self.started.set()
        self.release.wait(5.0)

        return [[0.5] * self.dimensions for _ in texts]

    def embed_query(self, texts, *, cancel_event=None, deadline_at=None):  # pragma: no cover
        raise AssertionError("ingestion must only call embed_documents")


class FailingEmbeddingProvider:
    def __init__(self, *, fail_on_call: int = 1):
        self.fail_on_call = fail_on_call
        self.calls = 0

    def embed_documents(self, texts, *, cancel_event=None, deadline_at=None):
        self.calls += 1

        if self.calls == self.fail_on_call:
            raise EmbeddingError("simulated embedding outage")

        return [[0.5] * _DIMENSIONS for _ in texts]

    def embed_query(self, texts, *, cancel_event=None, deadline_at=None):  # pragma: no cover
        raise AssertionError("ingestion must only call embed_documents")


async def _run_ingest(provider, *, limiters=None, connection=None, **kwargs):
    connection = connection or FakeConnection()
    document = await ingest_document(
        FakePool(connection),
        _make_storage(),
        provider,
        document_id=_DOCUMENT_ID,
        storage_path=_STORAGE_PATH,
        ingestion_attempt=_DOCUMENT_ID,
        batch_size=_BATCH_SIZE,
        limiters=limiters,
        **kwargs,
    )
    assert document["status"] == "ready"
    return connection.cursor().rowcount


async def _wait_until(predicate, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)

    raise AssertionError("condition was not reached in time")


def _no_permits_held(limiters: ProviderLimiters) -> bool:
    return (
        not limiters.embedding.locked()
        and not limiters.ingestion_gate.locked()
        and all(value == 0 for value in limiters._pending.values())
        and limiters._inflight == {}
    )


class TestCombinedAdmission:
    def test_one_admission_spans_every_batch(
        self, insertion_calls, monkeypatch
    ):
        """The gate and embedding permit are taken ONCE per document."""
        admissions: list[object] = []
        real_run_bounded = ingestion.run_bounded

        async def spy(resources, limiters, fn, /, *args, **kwargs):
            admissions.append(resources)
            return await real_run_bounded(
                resources, limiters, fn, *args, **kwargs
            )

        monkeypatch.setattr(ingestion, "run_bounded", spy)

        async def scenario():
            limiters = _limiters(embedding=1)
            provider = BlockingEmbeddingProvider()

            task = asyncio.create_task(
                _run_ingest(provider, limiters=limiters)
            )
            await asyncio.to_thread(provider.started.wait, 5.0)

            # While the worker is blocked inside its first batch, both
            # permits are held and no waiter slot is consumed.
            assert limiters.embedding.locked() is True
            assert limiters.ingestion_gate.locked() is True
            assert limiters._pending == {
                "ingestion_gate": 0,
                "embedding": 0,
                "generation": 0,
            }

            provider.release.set()
            inserted = await task

            return inserted, limiters, provider

        inserted, limiters, provider = asyncio.run(scenario())

        assert admissions == [("ingestion_gate", "embedding")]
        # Several batches ran inside that single admission.
        assert len(provider.calls) >= 2
        assert inserted == len(_CHUNKS)
        assert _no_permits_held(limiters)

    def test_second_ingestion_waits_for_the_first_to_finish_embedding(
        self, insertion_calls
    ):
        async def scenario():
            limiters = _limiters(embedding=4, ingestion_wait=5.0)
            first = BlockingEmbeddingProvider()
            second = BlockingEmbeddingProvider()
            second.started = threading.Event()

            first_task = asyncio.create_task(
                _run_ingest(first, limiters=limiters)
            )
            await asyncio.to_thread(first.started.wait, 5.0)

            second_task = asyncio.create_task(
                _run_ingest(second, limiters=limiters)
            )
            await asyncio.sleep(0.15)

            # The ingestion gate admits only one embedding stage at a
            # time, so the second document has not reached the provider.
            assert second_task.done() is False
            assert second.calls == []

            first.release.set()
            second.started.clear()
            second.release.set()

            await first_task
            await second_task

            assert second.calls

        asyncio.run(scenario())

    def test_capacity_refusal_is_saturated_and_releases_the_gate(self):
        async def scenario():
            limiters = _limiters(embedding=1, ingestion_wait=0.05)
            await limiters.embedding.acquire()
            provider = BlockingEmbeddingProvider()

            try:
                with pytest.raises(IngestionError) as raised:
                    await _run_ingest(provider, limiters=limiters)
            finally:
                limiters.embedding.release()

            assert raised.value.stage == "embedding_saturated"
            assert isinstance(raised.value.__cause__, ProviderBusyError)
            assert provider.calls == []
            assert _no_permits_held(limiters)

        asyncio.run(scenario())

    def test_shutdown_refusal_never_attempts_the_provider(self):
        async def scenario():
            limiters = _limiters()
            limiters.signal_shutdown()
            provider = BlockingEmbeddingProvider()

            with pytest.raises(IngestionError) as raised:
                await _run_ingest(provider, limiters=limiters)

            assert raised.value.stage == "embedding_saturated"
            assert provider.calls == []
            assert isinstance(
                raised.value.__cause__, ProviderShutdownError
            )

        asyncio.run(scenario())

    def test_embedding_failure_on_the_admitted_path_is_normalized(self):
        async def scenario():
            limiters = _limiters()
            provider = FailingEmbeddingProvider()

            with pytest.raises(IngestionError) as raised:
                await _run_ingest(provider, limiters=limiters)

            assert raised.value.stage == "embedding_generation"
            assert isinstance(raised.value.__cause__, EmbeddingError)
            assert _no_permits_held(limiters)

        asyncio.run(scenario())

    def test_without_limiters_the_direct_provider_path_is_unchanged(
        self, insertion_calls
    ):
        async def scenario():
            provider = BlockingEmbeddingProvider()
            provider.release.set()

            inserted = await _run_ingest(provider, limiters=None)

            return inserted, provider

        inserted, provider = asyncio.run(scenario())

        assert inserted == len(_CHUNKS)
        assert len(provider.calls) == len(range(0, len(_CHUNKS), _BATCH_SIZE))
        # No admission layer was involved, so no cancel_event was passed.
        assert provider.cancel_events == [None] * len(provider.calls)


class TestCancellation:
    def test_cancelled_ingestion_keeps_the_permit_until_the_thread_returns(
        self, insertion_calls
    ):
        async def scenario():
            limiters = _limiters(embedding=1)
            provider = BlockingEmbeddingProvider()

            task = asyncio.create_task(
                _run_ingest(provider, limiters=limiters)
            )
            await asyncio.to_thread(provider.started.wait, 5.0)

            task.cancel()

            with pytest.raises(asyncio.CancelledError):
                await task

            # The worker thread is still running: its permits are held
            # and its outcome is discarded, and no chunks were written.
            assert limiters.embedding.locked() is True
            assert limiters.ingestion_gate.locked() is True
            assert insertion_calls == []

            provider.release.set()
            await _wait_until(lambda: not limiters._inflight)

            assert _no_permits_held(limiters)

        asyncio.run(scenario())

    def test_cancellation_does_not_start_a_second_admission(self):
        async def scenario():
            limiters = _limiters(embedding=1, ingestion_wait=0.05)
            provider = BlockingEmbeddingProvider()

            task = asyncio.create_task(
                _run_ingest(provider, limiters=limiters)
            )
            await asyncio.to_thread(provider.started.wait, 5.0)

            task.cancel()

            with pytest.raises(asyncio.CancelledError):
                await task

            # While the abandoned worker still holds the only permit,
            # a new admission is refused rather than queued forever.
            with pytest.raises(IngestionError) as raised:
                await _run_ingest(
                    BlockingEmbeddingProvider(), limiters=limiters
                )

            assert raised.value.stage == "embedding_saturated"

            provider.release.set()
            await _wait_until(lambda: not limiters._inflight)

        asyncio.run(scenario())

    def test_batches_never_issued_concurrently(self, insertion_calls):
        peak = []

        class ConcurrencyProbe(BlockingEmbeddingProvider):
            def __init__(self):
                super().__init__()
                self.live = 0

            def embed_documents(self, texts, *, cancel_event=None, deadline_at=None):
                self.live += 1
                peak.append(self.live)

                try:
                    return super().embed_documents(
                        texts, cancel_event=cancel_event
                    )
                finally:
                    self.live -= 1

        async def scenario():
            limiters = _limiters()
            provider = ConcurrencyProbe()
            provider.release.set()

            await _run_ingest(provider, limiters=limiters)

            return provider

        provider = asyncio.run(scenario())

        assert max(peak) == 1
        assert len(provider.calls) >= 2
        assert insertion_calls


class TestBoundedCpuExtraction:
    @pytest.mark.parametrize("case", ["malformed", "encrypted", "memory_error"])
    def test_parser_failure_stops_before_embedding_or_finalization(self, monkeypatch, case):
        state = FakeStorageState()
        if case == "malformed":
            state.objects[_STORAGE_PATH] = b"%PDF-1.4\n1 0 obj"
        elif case == "encrypted":
            state.objects[_STORAGE_PATH] = _build_encrypted_pdf()
        else:
            state.objects[_STORAGE_PATH] = _PDF
            monkeypatch.setattr(
                documents.pypdf, "PdfReader",
                Mock(side_effect=MemoryError("synthetic parser allocation failure")),
            )

        embedded = AsyncMock()
        pool = Mock()
        monkeypatch.setattr(ingestion, "_embedded", embedded)

        async def scenario():
            with pytest.raises(IngestionError) as caught:
                await ingest_document(
                    pool, FakeStorageClient(state), None,
                    document_id=_DOCUMENT_ID,
                    storage_path=_STORAGE_PATH,
                    ingestion_attempt=_DOCUMENT_ID,
                )
            assert caught.value.stage == "text_extraction"
            assert str(caught.value) == "Text could not be extracted from the uploaded PDF"
            if case == "memory_error":
                assert isinstance(caught.value.__cause__.__cause__, MemoryError)

        asyncio.run(scenario())
        embedded.assert_not_awaited()
        pool.connection.assert_not_called()

    def test_health_and_admission_while_cancelled_parse_holds_its_slot(self, monkeypatch):
        executor = BoundedExecutor(
            name="cpu-test",
            max_workers=1,
            max_waiting=1,
            admission_timeout_seconds=0.05,
        )
        monkeypatch.setattr(ingestion, "get_cpu_executor", lambda: executor)
        reader = documents.pypdf.PdfReader
        started = threading.Event()
        release = threading.Event()
        workers = []

        def gated_reader(*args, **kwargs):
            workers.append((os.getpid(), threading.get_ident()))
            started.set()
            assert release.wait(5), "test did not release parser"
            return reader(*args, **kwargs)

        monkeypatch.setattr(documents.pypdf, "PdfReader", gated_reader)

        async def parse():
            return await ingestion._extract_and_chunk_bounded(
                _PDF, _DOCUMENT_ID, chunk_size=512, overlap=50,
            )

        async def scenario():
            first = asyncio.create_task(parse())
            try:
                assert await asyncio.to_thread(started.wait, 2)
                assert len(workers) == 1
                pid, worker_thread = workers[0]
                assert pid == os.getpid()  # Threads share the API process's memory.
                assert worker_thread != threading.get_ident()

                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first

                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test",
                ) as client:
                    response = await asyncio.wait_for(client.get("/health"), timeout=2)
                assert response.status_code == 200
                assert response.json() == {"status": "ok"}

                with pytest.raises(IngestionError, match="capacity is exhausted") as caught:
                    await parse()
                assert caught.value.stage == "text_extraction"
                assert len(workers) == executor.active == 1
            finally:
                release.set()
                await asyncio.gather(first, return_exceptions=True)
                await executor.aclose(timeout=2)
            assert executor.active == 0

        asyncio.run(scenario())

    def test_capacity_refusal_is_a_text_extraction_failure(self, monkeypatch):
        executor = BoundedExecutor(
            name="cpu-test",
            max_workers=1,
            max_waiting=0,
            admission_timeout_seconds=0.01,
        )
        started = threading.Event()
        release = threading.Event()

        def blocker(pdf_bytes, document_id):
            started.set()
            release.wait(2)
            return "text"

        monkeypatch.setattr(ingestion, "_extracted_text", blocker)
        monkeypatch.setattr(
            ingestion,
            "_chunked",
            lambda text, document_id, *, chunk_size, overlap: [],
        )
        monkeypatch.setattr(ingestion, "get_cpu_executor", lambda: executor)

        async def scenario():
            first = asyncio.create_task(
                ingestion._extract_and_chunk_bounded(
                    b"pdf", _DOCUMENT_ID, chunk_size=10, overlap=2
                )
            )
            assert await asyncio.to_thread(started.wait, 1)

            try:
                with pytest.raises(IngestionError) as caught:
                    await ingestion._extract_and_chunk_bounded(
                        b"pdf", _DOCUMENT_ID, chunk_size=10, overlap=2
                    )
            finally:
                release.set()
                await first
                await executor.aclose()

            return caught.value

        error = asyncio.run(scenario())

        assert error.stage == "text_extraction"

    def test_closed_executor_is_a_text_extraction_failure(self, monkeypatch):
        executor = BoundedExecutor(
            name="cpu-test",
            max_workers=1,
            max_waiting=1,
            admission_timeout_seconds=0.01,
        )
        asyncio.run(executor.aclose())
        monkeypatch.setattr(ingestion, "get_cpu_executor", lambda: executor)

        with pytest.raises(IngestionError) as caught:
            asyncio.run(
                ingestion._extract_and_chunk_bounded(
                    b"pdf", _DOCUMENT_ID, chunk_size=10, overlap=2
                )
            )

        assert caught.value.stage == "text_extraction"
