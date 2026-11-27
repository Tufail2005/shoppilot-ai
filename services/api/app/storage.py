import threading

from storage3 import SyncStorageClient

from app.auth import get_supabase_client
from app.core.bounded_executor import BoundedExecutor
from app.core.config import settings
from app.core.provider_concurrency import SHUTDOWN_GRACE_SECONDS


# The private Storage bucket that holds uploaded knowledge-base PDFs
# (see supabase/config.toml). Server-side code reaches it through the
# service-role client; the bucket name is internal and must never be
# exposed to customers or logged.
DOCUMENTS_BUCKET = "documents"


def get_storage() -> SyncStorageClient:
    """Return the Storage client using the backend service-role credentials."""
    # Return Storage facade, not the full client.
    # The client's from_() method accesses database tables, not Storage.
    return get_supabase_client().storage


# Phase 6.12: two bounded executors, deliberately separate.
#
# - The I/O executor admits new uploads and downloads. It is
#   closed first at shutdown, so new external work stops immediately.
# - The cleanup executor runs operations the application already owns.
#   It stays open until the cleanup drain finishes, so a handoff made
#   just before shutdown can still complete.
#
# Both hold their permit until the worker thread actually returns, so a
# cancelled request can never free a slot while its thread is still
# using the Storage client.
_upload_executor_lock = threading.Lock()
_upload_executor: BoundedExecutor | None = None

_cleanup_executor_lock = threading.Lock()
_cleanup_executor: BoundedExecutor | None = None


def get_upload_executor() -> BoundedExecutor:
    global _upload_executor

    if _upload_executor is None:
        with _upload_executor_lock:
            if _upload_executor is None:
                _upload_executor = BoundedExecutor(
                    name="storage-io",
                    max_workers=settings.storage_io_max_concurrency,
                    max_waiting=settings.storage_io_max_waiting,
                    admission_timeout_seconds=(
                        settings.storage_io_admission_wait_seconds
                    ),
                )

    return _upload_executor


def get_cleanup_executor() -> BoundedExecutor:
    global _cleanup_executor

    if _cleanup_executor is None:
        with _cleanup_executor_lock:
            if _cleanup_executor is None:
                _cleanup_executor = BoundedExecutor(
                    name="storage-cleanup",
                    max_workers=settings.document_cleanup_max_concurrency,
                    max_waiting=settings.document_cleanup_max_outstanding,
                    admission_timeout_seconds=(
                        settings.storage_io_admission_wait_seconds
                    ),
                )

    return _cleanup_executor


def start_storage_executors() -> None:
    """Reset closed executors between app lifetimes (tests, reloads)."""
    global _upload_executor, _cleanup_executor

    if _upload_executor is not None and _upload_executor.closed:
        if _upload_executor.active:
            raise RuntimeError("Previous upload executor is still draining")
        _upload_executor = None

    if _cleanup_executor is not None and _cleanup_executor.closed:
        if _cleanup_executor.active:
            raise RuntimeError("Previous cleanup executor is still draining")
        _cleanup_executor = None

    get_upload_executor()
    get_cleanup_executor()


async def close_upload_executor() -> None:
    """Refuse new external Storage work and wait for running work."""
    await get_upload_executor().aclose(timeout=SHUTDOWN_GRACE_SECONDS)


async def close_cleanup_executor() -> None:
    """Close the cleanup executor after the cleanup drain finished."""
    await get_cleanup_executor().aclose(timeout=0)
