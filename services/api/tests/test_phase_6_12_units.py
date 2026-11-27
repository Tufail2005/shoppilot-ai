"""Deterministic Phase 6.12 tests for failures across database/Storage boundaries."""

import asyncio
import io
import threading
import uuid

import psycopg
import pytest
from fastapi import HTTPException, UploadFile
from pydantic import ValidationError

from app.core.bounded_executor import BoundedExecutor, BoundedExecutorClosed
from app.core.config import Settings, settings
from app.core.observability import ProviderMetrics
from app.schemas.documents import DocumentOut
from app.services import document_cleanup, document_recovery, documents, ingestion
from tests.test_document_deletion_units import _DOCUMENT_ID, _STORAGE_PATH, _make_service
from tests.test_ingestion_units import FakeConnection, FakePool, _make_storage, _run_ingest, insertion_calls
from tests.ingestion_fakes import FakeEmbeddingProvider


class Storage:
    def __init__(self, *, upload_error=False, upload_release=None, removal_release=None):
        self.objects = {}
        self.upload_error = upload_error
        self.upload_release = upload_release
        self.removal_release = removal_release
        self.upload_started = threading.Event()
        self.removal_started = threading.Event()
        self.removals = []

    def from_(self, bucket):
        assert bucket == "documents"
        return self

    def upload(self, *, path, file, file_options):
        self.upload_started.set()
        if self.upload_release is not None:
            assert self.upload_release.wait(5)
        self.objects[path] = file
        if self.upload_error:
            raise RuntimeError("connection lost after object was created")

    def remove(self, paths):
        self.removals.extend(paths)
        self.removal_started.set()
        if self.removal_release is not None:
            assert self.removal_release.wait(5)
        for path in paths:
            self.objects.pop(path, None)


@pytest.fixture
def metrics(monkeypatch):
    registry = ProviderMetrics()
    for module in (document_cleanup, document_recovery, documents, ingestion):
        monkeypatch.setattr(module, "_provider_metrics", registry)
    return registry


def _count(registry, series, **labels):
    return next(
        (row["value"] for row in registry.snapshot().counters.get(series, [])
         if row["labels"] == labels),
        0,
    )


@pytest.fixture
def cleanup(monkeypatch):
    manager = document_cleanup.DocumentCleanupManager(max_concurrency=1, max_outstanding=2)
    monkeypatch.setattr(documents, "get_cleanup_manager", lambda: manager)
    upload, remove = [
        BoundedExecutor(name=name, max_workers=1, max_waiting=0, admission_timeout_seconds=1)
        for name in ("test-upload", "test-remove")
    ]
    monkeypatch.setattr(documents, "get_upload_executor", lambda: upload)
    monkeypatch.setattr(document_cleanup, "get_cleanup_executor", lambda: remove)
    return manager, upload, remove


async def _upload(storage, pool=None):
    upload = UploadFile(io.BytesIO(b"%PDF-fake"), filename="fixture.pdf")
    return await documents.upload_document(
        pool, storage, user_role="admin", upload=upload,
        visibility=None, embedding_provider=None,
    )


@pytest.mark.parametrize(
    ("registration", "outcome"),
    [(False, "removed"), (True, "skipped_referenced"), (None, "skipped_unverified")],
)
def test_upload_creates_object_then_raises(cleanup, monkeypatch, metrics, registration, outcome):
    _, upload, remove = cleanup
    storage = Storage(upload_error=True)
    checked = []

    async def reference(pool, path):
        assert path in storage.objects and upload.active == 0
        checked.append(path)
        if registration is None:
            raise psycopg.OperationalError("database unavailable")
        return registration

    monkeypatch.setattr(document_cleanup, "storage_object_is_registered", reference)

    async def run():
        try:
            with pytest.raises(HTTPException) as error:
                await _upload(storage)
            assert error.value.status_code == 503
        finally:
            await upload.aclose()
            await remove.aclose()

    asyncio.run(run())
    assert len(checked) == 1
    assert storage.removals == (checked if outcome == "removed" else [])
    assert bool(storage.objects) is (outcome != "removed")
    assert _count(metrics, "document_storage_cleanup_total",
                  cleanup_stage="upload_registration", cleanup_outcome=outcome) == 1


def test_double_cancel_upload_and_shutdown_wait_for_worker_then_clean(cleanup, monkeypatch, metrics):
    manager, upload, remove = cleanup
    release = threading.Event()
    storage = Storage(upload_release=release)

    async def reference(pool, path):
        assert path in storage.objects
        return False

    monkeypatch.setattr(document_cleanup, "storage_object_is_registered", reference)

    async def run():
        task = asyncio.create_task(_upload(storage))
        try:
            assert await asyncio.to_thread(storage.upload_started.wait, 3)
            task.cancel()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert manager.outstanding == 1
            assert not storage.removals
            await upload.aclose(timeout=0)
            with pytest.raises(BoundedExecutorClosed):
                await upload.submit(lambda: None)
            drain = asyncio.create_task(manager.aclose(grace=3))
            await asyncio.sleep(0)
            assert manager.request(None, storage, "other", stage="delete_requested") is None
            release.set()
            await drain
            assert not storage.objects
            assert len(storage.removals) == 1
            assert not manager.outstanding
        finally:
            release.set()
            await upload.aclose()
            await remove.aclose()

    asyncio.run(run())
    assert _count(metrics, "document_storage_cleanup_total",
                  cleanup_stage="upload_cancelled", cleanup_outcome="removed") == 1


def test_cancellation_of_delete_and_joiner_does_not_redispatch(cleanup, caplog):
    manager, upload, remove = cleanup
    pool, _, _, conn, _ = _make_service()
    release = threading.Event()
    storage = Storage(removal_release=release)
    storage.objects[_STORAGE_PATH] = b"fixture"

    async def run():
        task = asyncio.create_task(documents.delete_document(pool, storage, document_id=_DOCUMENT_ID))
        try:
            assert await asyncio.to_thread(storage.removal_started.wait, 3)
            assert conn.commit_calls == 1
            task.cancel()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            joiner = manager.request(pool, storage, _STORAGE_PATH, stage="delete_cancelled")
            joiner.cancel()
            await manager.aclose(grace=0)
            assert manager.outstanding == remove.active == 1
            assert "1 operation(s) still running" in caplog.text
            release.set()
            await manager.aclose(grace=3)
            assert manager.outstanding == 0
        finally:
            release.set()
            await upload.aclose()
            await remove.aclose()

    asyncio.run(run())
    assert storage.removals == [_STORAGE_PATH]
    assert not storage.objects


@pytest.mark.parametrize("row_present", [True, False])
def test_upload_registration_commit_unknown_preserves_even_if_snapshot_sees_no_row(
    cleanup, monkeypatch, metrics, row_present,
):
    _, upload, remove = cleanup
    storage = Storage()
    pool, _, _, conn, _ = _make_service()

    async def create(*args, **kwargs):
        return {"id": _DOCUMENT_ID}

    async def failed_commit():
        raise psycopg.OperationalError("commit acknowledgment lost")

    async def reference(pool, path):
        return row_present

    monkeypatch.setattr(documents.documents_repository, "create_document", create)
    monkeypatch.setattr(conn, "commit", failed_commit)
    monkeypatch.setattr(document_cleanup, "storage_object_is_registered", reference)

    async def run():
        try:
            with pytest.raises(psycopg.OperationalError):
                await _upload(storage, pool)
        finally:
            await upload.aclose()
            await remove.aclose()

    asyncio.run(run())
    assert len(storage.objects) == 1
    assert storage.removals == []
    assert _count(metrics, "document_storage_cleanup_total",
                  cleanup_stage="upload_registration",
                  cleanup_outcome="skipped_referenced" if row_present else "skipped_unverified") == 1


def test_delete_lost_commit_ack_confirms_absence_and_cleans(cleanup, monkeypatch):
    _, upload, remove = cleanup
    pool, storage, state, conn, _ = _make_service()
    commit = conn.commit

    async def lost_ack():
        await commit()
        raise psycopg.OperationalError("commit acknowledgment lost")

    monkeypatch.setattr(conn, "commit", lost_ack)

    async def run():
        try:
            await documents.delete_document(pool, storage, document_id=_DOCUMENT_ID)
        finally:
            await upload.aclose()
            await remove.aclose()

    asyncio.run(run())
    assert state.removes == [_STORAGE_PATH]


@pytest.mark.parametrize("committed", [True, False])
def test_delete_cancelled_during_commit_requires_absence(cleanup, monkeypatch, committed):
    manager, upload, remove = cleanup
    pool, storage, state, conn, _ = _make_service()
    original_commit = conn.commit

    async def cancelled_commit():
        if committed:
            await original_commit()
        raise asyncio.CancelledError

    monkeypatch.setattr(conn, "commit", cancelled_commit)

    async def run():
        try:
            with pytest.raises(asyncio.CancelledError):
                await documents.delete_document(pool, storage, document_id=_DOCUMENT_ID)
            await manager.aclose(grace=1)
        finally:
            await upload.aclose()
            await remove.aclose()

    asyncio.run(run())
    assert state.removes == ([_STORAGE_PATH] if committed else [])


def test_cleanup_outstanding_cap_includes_uploads_waiting_to_settle(cleanup, monkeypatch, metrics):
    manager, upload, remove = cleanup
    storage = Storage()
    release = asyncio.Event()

    async def unregistered(*args):
        return False

    monkeypatch.setattr(document_cleanup, "storage_object_is_registered", unregistered)

    async def run():
        try:
            pending = [
                manager.request(None, storage, path, stage="upload_cancelled", settle=release.wait)
                for path in ("one", "two")
            ]
            assert manager.request(None, storage, "three", stage="upload_cancelled") is None
            assert manager.outstanding == 2
            assert not storage.removals
            release.set()
            assert await asyncio.gather(*pending) == ["removed", "removed"]
        finally:
            await upload.aclose()
            await remove.aclose()

    asyncio.run(run())
    assert set(storage.removals) == {"one", "two"}
    assert _count(metrics, "document_storage_cleanup_total",
                  cleanup_stage="upload_cancelled", cleanup_outcome="capacity_exhausted") == 1


def test_watchdog_retries_failed_renewal_then_signals_proven_loss(monkeypatch, metrics):
    monkeypatch.setattr(settings, "ingestion_lease_renewal_interval_seconds", 0.001)
    outcomes = iter([psycopg.OperationalError(), True, False])
    lost = threading.Event()

    async def renew(cursor, **kwargs):
        assert not lost.is_set()
        result = next(outcomes)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(documents.documents_repository, "renew_ingestion_claim", renew)

    async def run():
        await asyncio.wait_for(documents._renew_claim_until_finished(
            FakePool(FakeConnection()), _DOCUMENT_ID, uuid.uuid4(),
            stop=asyncio.Event(), claim_lost=lost,
        ), timeout=1)

    asyncio.run(run())
    assert lost.is_set()
    for event in ("renew_failed", "renewed", "lost"):
        assert _count(metrics, "document_claim_events_total", claim_event=event) == 1


def test_ambiguous_finalize_commit_has_no_success_or_followup_write(monkeypatch, metrics, insertion_calls):
    connection = FakeConnection()

    async def lost_ack():
        raise psycopg.OperationalError("commit acknowledgment lost")

    async def must_not_fail(*args, **kwargs):
        pytest.fail("an ambiguous commit cannot trigger a second terminal write")

    monkeypatch.setattr(connection, "commit", lost_ack)
    monkeypatch.setattr(documents, "_record_ingestion_failure", must_not_fail)
    storage, _ = _make_storage()
    from tests.test_ingestion_units import _STORAGE_PATH as test_path

    with pytest.raises(HTTPException) as error:
        asyncio.run(documents._ingest_registered_document(
            FakePool(connection), storage, FakeEmbeddingProvider(),
            document={"id": _DOCUMENT_ID, "storage_path": test_path},
            ingestion_attempt=uuid.uuid4(),
        ))
    assert error.value.detail == "Document finalization could not be confirmed"
    assert _count(metrics, "ingestion_pipelines_total", ingestion_outcome="succeeded") == 0
    assert _count(metrics, "ingestion_pipelines_total", ingestion_outcome="failed") == 1
    assert _count(metrics, "document_lifecycle_outcomes_total",
                  document_lifecycle_outcome="ambiguous_commit") == 1


def test_success_metrics_wait_for_commit(monkeypatch, metrics, insertion_calls):
    connection = FakeConnection()

    async def commit():
        assert _count(metrics, "ingestion_pipelines_total", ingestion_outcome="succeeded") == 0

    monkeypatch.setattr(connection, "commit", commit)
    assert _run_ingest(_make_storage()[0], FakeEmbeddingProvider(), connection) > 0
    assert _count(metrics, "ingestion_pipelines_total", ingestion_outcome="succeeded") == 1


def test_recovery_keeps_prior_batch_metric_if_later_batch_fails(monkeypatch, metrics):
    monkeypatch.setattr(settings, "ingestion_recovery_batch_size", 2)
    batches = iter([2, psycopg.OperationalError()])

    async def sweep(pool):
        result = next(batches)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(document_recovery, "_sweep_once", sweep)
    with pytest.raises(psycopg.OperationalError):
        asyncio.run(document_recovery.run_recovery_sweeps(None, max_ticks=2))
    assert _count(metrics, "document_stale_recovery_total", outcome="recovered") == 2


@pytest.mark.parametrize("enabled", [True, False])
def test_recovery_startup_failure_is_nonfatal_and_periodic_retry_runs(monkeypatch, metrics, enabled):
    monkeypatch.setattr(settings, "ingestion_recovery_enabled", enabled)
    monkeypatch.setattr(settings, "ingestion_recovery_interval_seconds", 0.001)
    calls = []
    recovered = asyncio.Event()

    async def sweep(pool, **kwargs):
        calls.append(pool)
        if len(calls) == 1:
            raise psycopg.OperationalError("temporary failure")
        recovered.set()

    monkeypatch.setattr(document_recovery, "run_recovery_sweeps", sweep)

    async def run():
        await document_recovery.start_document_recovery(None)
        try:
            if enabled:
                await asyncio.wait_for(recovered.wait(), timeout=1)
            else:
                assert not calls
        finally:
            await document_recovery.stop_document_recovery(grace=1)

    asyncio.run(run())
    assert _count(metrics, "document_stale_recovery_total", outcome="sweep_failed") == int(enabled)


@pytest.mark.parametrize("with_limiters", [True, False])
def test_claim_loss_stops_provider_before_next_batch(with_limiters):
    from app.core.provider_concurrency import ProviderLimiters

    lost = threading.Event()
    provider = FakeEmbeddingProvider()
    embed = provider.embed_documents

    def lose_claim(*args, **kwargs):
        result = embed(*args, **kwargs)
        lost.set()
        return result

    provider.embed_documents = lose_claim

    async def run():
        limiters = ProviderLimiters.from_settings(settings) if with_limiters else None
        try:
            with pytest.raises(ingestion.IngestionError) as error:
                await ingestion._embedded(
                    provider, ["one", "two"], _DOCUMENT_ID,
                    batch_size=1, limiters=limiters, abort_event=lost,
                )
            assert error.value.stage == "claim_lost"
        finally:
            if limiters is not None:
                await limiters.aclose()

    asyncio.run(run())
    assert provider.calls == [["one"]]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("ingestion_claim_lease_seconds", 29),
        ("ingestion_claim_lease_seconds", float("inf")),
        ("ingestion_lease_renewal_interval_seconds", 61),
        ("ingestion_lease_renewal_interval_seconds", True),
        ("ingestion_recovery_interval_seconds", 9),
        ("ingestion_recovery_batch_size", 0),
        ("ingestion_recovery_batch_size", 1001),
        ("ingestion_recovery_max_ticks_per_run", 0),
        ("ingestion_recovery_max_ticks_per_run", 1.5),
        ("ingestion_legacy_processing_policy", "ignore"),
        ("ingestion_legacy_processing_grace_seconds", -1),
        ("ingestion_legacy_processing_grace_seconds", True),
        ("ingestion_legacy_processing_grace_seconds", float("nan")),
        ("storage_io_max_concurrency", 0),
        ("storage_io_max_waiting", -1),
        ("storage_io_admission_wait_seconds", 0),
        ("document_cleanup_max_concurrency", 0),
        ("document_cleanup_max_outstanding", 257),
        ("document_cleanup_shutdown_grace_seconds", 0),
    ],
)
def test_settings_reject_invalid_bounds(field, value):
    with pytest.raises(ValidationError):
        Settings(**{field: value})


@pytest.mark.parametrize("policy", ["skip", "recover"])
def test_settings_accept_zero_legacy_grace(policy):
    configured = Settings(
        ingestion_legacy_processing_policy=policy, ingestion_legacy_processing_grace_seconds="0"
    )
    assert configured.ingestion_legacy_processing_grace_seconds == 0
    assert configured.ingestion_legacy_processing_policy == policy


def test_document_out_schema_excludes_internal_claim_fields():
    assert {"ingestion_attempt", "ingestion_expires_at"}.isdisjoint(
        DocumentOut.model_json_schema()["properties"]
    )
