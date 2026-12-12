import asyncio
import os
import re
import sys
from pathlib import Path
from typing import Generator
from urllib.parse import urlparse

import pytest
from dotenv import load_dotenv
from psycopg import Connection

# Load local, gitignored credentials (including the provisioned
# `shoppilot_api` password) BEFORE app settings are imported. The
# environment wins over .env, so TEST_DATABASE_URL can override it.
load_dotenv(Path(__file__).resolve().parents[1] / ".env")

LOCAL_HOSTS = {"127.0.0.1", "localhost"}
DEVELOPMENT_DB_PORT = 54322
DEVELOPMENT_HTTP_PORT = 54321
LOCAL_PORT = int(os.environ.get("TEST_SUPABASE_DB_PORT", "54322"))
LOCAL_HTTP_PORT = int(os.environ.get("TEST_SUPABASE_HTTP_PORT", "54321"))
LOCAL_SUPABASE_URL = f"http://127.0.0.1:{LOCAL_HTTP_PORT}"
LOCAL_ADMIN_DATABASE_URL = (
    f"postgresql://postgres:postgres@127.0.0.1:{LOCAL_PORT}/postgres"
)
LOCAL_DATABASE = "/postgres"


def _api_database_url() -> str:
    explicit = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if explicit:
        return explicit

    password = os.environ.get("SHOPPILOT_API_DB_PASSWORD")
    if password:
        return (
            "postgresql://shoppilot_api:"
            f"{password}@127.0.0.1:{LOCAL_PORT}/postgres"
        )

    return ""


ADMIN_DATABASE_URL = (
    os.environ.get("TEST_ADMIN_DATABASE_URL") or LOCAL_ADMIN_DATABASE_URL
)
API_DATABASE_URL = _api_database_url()


def _dsn_identity(name: str, url: str) -> tuple[str, int, str]:
    parsed = urlparse(url)

    if (
        parsed.hostname not in LOCAL_HOSTS
        or parsed.port != LOCAL_PORT
        or parsed.path != LOCAL_DATABASE
    ):
        pytest.exit(
            f"{name} must target the local Supabase database "
            f"(127.0.0.1:{LOCAL_PORT}/postgres), got "
            f"{parsed.hostname}:{parsed.port}{parsed.path}. "
            "Tests never run against a remote database.",
            returncode=1,
        )

    return (parsed.hostname, parsed.port, parsed.path)


if not API_DATABASE_URL:
    pytest.exit(
        "DATABASE_URL is not configured. Provision the local "
        "`shoppilot_api` password and put the DSN in services/api/.env, "
        "or set TEST_DATABASE_URL (and optionally "
        "SHOPPILOT_API_DB_PASSWORD).",
        returncode=1,
    )

API_IDENTITY = _dsn_identity("DATABASE_URL", API_DATABASE_URL)
ADMIN_IDENTITY = _dsn_identity("ADMIN_DATABASE_URL", ADMIN_DATABASE_URL)

if API_IDENTITY != ADMIN_IDENTITY:
    pytest.exit(
        "DATABASE_URL and ADMIN_DATABASE_URL must target the same local "
        f"database: {API_IDENTITY} != {ADMIN_IDENTITY}",
        returncode=1,
    )

os.environ["ADMIN_DATABASE_URL"] = ADMIN_DATABASE_URL
os.environ["DATABASE_URL"] = API_DATABASE_URL

os.environ["SUPABASE_URL"] = LOCAL_SUPABASE_URL
if "TEST_SUPABASE_SERVICE_ROLE_KEY" in os.environ:
    os.environ["SUPABASE_SERVICE_ROLE_KEY"] = os.environ["TEST_SUPABASE_SERVICE_ROLE_KEY"]
else:
    os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "local-test-key")

# Import the app only after DATABASE_URL points at the restricted role;
# app.core.config caches settings at import time.
from fastapi.testclient import TestClient  # noqa: E402

import app.auth as app_auth  # noqa: E402
from app.auth import get_current_user  # noqa: E402
from app.core.config import get_settings, settings  # noqa: E402
from app.main import app  # noqa: E402


if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


_ISOLATION_HELP = (
    "From the repository root run "
    r"powershell.exe -NoProfile -ExecutionPolicy Bypass -File "
    r".\services\api\tests\Invoke-Phase610Tests.ps1 -Mode All"
)


def _require_isolated_stack() -> None:
    stack_id = os.environ.get("TEST_STACK_ID", "")
    if (
        not re.fullmatch(r"shoppilot_phase610_[0-9a-f]{12}", stack_id)
        or {LOCAL_PORT, LOCAL_HTTP_PORT} & {DEVELOPMENT_DB_PORT, DEVELOPMENT_HTTP_PORT}
        or LOCAL_PORT == LOCAL_HTTP_PORT
        or os.environ.get("TEST_DATABASE_URL") != API_DATABASE_URL
        or os.environ.get("TEST_ADMIN_DATABASE_URL") != ADMIN_DATABASE_URL
        or not os.environ.get("TEST_SUPABASE_SERVICE_ROLE_KEY")
    ):
        raise pytest.UsageError(
            "Corpus-dependent RAG tests require an explicitly selected disposable "
            "Supabase stack. The development stack on ports 54321/54322 is unsupported. "
            + _ISOLATION_HELP
        )

    for configured in (settings, get_settings()):
        if (
            str(configured.database_url) != API_DATABASE_URL
            or str(configured.supabase_url).rstrip("/") != LOCAL_SUPABASE_URL
            or configured.supabase_service_role_key.get_secret_value()
            != os.environ["TEST_SUPABASE_SERVICE_ROLE_KEY"]
        ):
            raise pytest.UsageError(
                "Application settings were cached with different test endpoints or credentials. "
                "Start a fresh pytest process using the disposable-stack command. "
                + _ISOLATION_HELP
            )

    _require_test_database()
    with Connection.connect(API_DATABASE_URL, connect_timeout=5) as conn:
        marker = conn.execute(
            "SELECT shobj_description(oid, 'pg_database') "
            "FROM pg_database WHERE datname = current_database()"
        ).fetchone()[0]
    if marker != stack_id:
        raise pytest.UsageError(
            "Disposable database identity marker does not match TEST_STACK_ID. "
            + _ISOLATION_HELP
        )


def assert_empty_rag_corpus() -> None:
    with Connection.connect(API_DATABASE_URL, connect_timeout=5) as conn:
        has_corpus = conn.execute(
            "SELECT EXISTS (SELECT FROM public.documents) "
            "OR EXISTS (SELECT FROM public.document_chunks)"
        ).fetchone()[0]
    if has_corpus:
        raise pytest.UsageError(
            "The disposable RAG database contains documents or chunks outside the "
            "current fixture. Start a fresh disposable stack. " + _ISOLATION_HELP
        )


def pytest_collection_finish(session):
    live = os.environ.get("RAG_ACCEPTANCE") == "1"
    if any(
        item.get_closest_marker("isolated_rag_corpus")
        and (live or not item.get_closest_marker("live_provider"))
        for item in session.items
    ):
        _require_isolated_stack()
        assert_empty_rag_corpus()


@pytest.fixture(autouse=True)
def _clear_t29_caches():
    """Keep bounded in-memory query caches isolated across unit/integration tests."""
    from app.services.embeddings import clear_query_embedding_cache
    from app.services.retrieval import invalidate_public_rag_cache

    clear_query_embedding_cache()
    invalidate_public_rag_cache()
    yield
    clear_query_embedding_cache()
    invalidate_public_rag_cache()


@pytest.fixture
def clean_rag_corpus():
    """Detect unexpected corpus data before setup and after fixture teardown."""
    assert_empty_rag_corpus()
    yield
    assert_empty_rag_corpus()


def _require_test_database() -> None:
    try:
        with Connection.connect(API_DATABASE_URL, connect_timeout=5) as conn:
            api_role = conn.execute("select current_user").fetchone()[0]

        with Connection.connect(ADMIN_DATABASE_URL, connect_timeout=5) as conn:
            admin_role = conn.execute("select current_user").fetchone()[0]
    except Exception as exc:
        pytest.exit(
            "Test database unavailable.\n"
            "Start the local Supabase stack and apply Phase 6.9.2b "
            "(`npx --yes supabase migration up --local`), then provision "
            "the local shoppilot_api password outside Git.\n"
            f"Connection error: {type(exc).__name__}",
            returncode=1,
        )

    if api_role != "shoppilot_api":
        pytest.exit(
            "DATABASE_URL must authenticate as the restricted "
            f"`shoppilot_api` role, got {api_role!r}. "
            "Set TEST_DATABASE_URL or update services/api/.env.",
            returncode=1,
        )

    if admin_role != "postgres":
        pytest.exit(
            "ADMIN_DATABASE_URL must authenticate as the local `postgres` "
            f"role, got {admin_role!r}.",
            returncode=1,
        )


# Seeded user IDs from supabase/seed.sql
TEST_USERS = {
    "customer": "a8add1a9-697d-405d-9870-1b7dd5ea4e3b",
    "admin": "4447a78a-8b83-4982-8e1e-18f894115645",
    # Formerly a support_agent; demoted to customer by Phase 6.9.3 (M4).
    # Phase 6.9.5 removed its ticket assignment references; the account
    # is retained as a legacy placeholder pending an approved cleanup.
    "demoted_agent": "7a23da22-763c-4d79-a03d-70d044c44f38",
    "carol": "0b89b138-8b5f-4d7f-b5c2-ce673679c300",
    "david": "f5b1e608-eadb-40e2-a78b-aa02c14f4854",
    "unknown": "00000000-0000-0000-0000-000000000000",
}


def _override_get_current_user(user_id: str):
    """Override get_current_user to return a test user without JWT validation."""
    async def override():
        return {"id": user_id, "email": None, "claims": {"sub": user_id}}
    return override


class _SharedLifecycleGuard:
    """Detect premature shutdown or replacement of session-owned app resources."""

    def __init__(self) -> None:
        self.active: bool = False
        self.client: TestClient | None = None
        self.app = None
        self.auth_module = app_auth
        self.db = None
        self.checkpoint_pool = None
        self.auth_executor = None
        self.provider_limiters = None
        self.reported_faults: dict[str, str] = {}

    def capture(self, target_app, test_client: TestClient, *, auth_module=app_auth) -> None:
        self.app = target_app
        self.client = test_client
        self.auth_module = auth_module
        self.db = getattr(target_app.state, "db", None)
        chat_graph = getattr(target_app.state, "chat_graph", None)
        self.checkpoint_pool = (
            getattr(chat_graph, "pool", None) if chat_graph is not None else None
        )
        self.auth_executor = getattr(auth_module, "_auth_executor", None)
        self.provider_limiters = getattr(target_app.state, "provider_limiters", None)
        self.reported_faults.clear()
        self.active = True

    def clear(self) -> None:
        self.active = False
        self.client = None
        self.app = None
        self.auth_module = app_auth
        self.db = None
        self.checkpoint_pool = None
        self.auth_executor = None
        self.provider_limiters = None
        self.reported_faults.clear()

    def _inspect_resources(self) -> list[tuple[str, str]]:
        faults: list[tuple[str, str]] = []
        state = self.app.state

        if self.db is not None:
            current_db = getattr(state, "db", None)
            if current_db is None:
                faults.append(("app.state.db", "Database pool (app.state.db) was removed unexpectedly during integration test execution."))
            elif current_db is not self.db:
                faults.append(("app.state.db", "Database pool (app.state.db) was replaced unexpectedly during integration test execution."))
            elif getattr(current_db, "closed", False) is True:
                faults.append(("app.state.db", "Database pool (app.state.db) closed unexpectedly during integration test execution."))

        if self.checkpoint_pool is not None:
            current_graph = getattr(state, "chat_graph", None)
            current_pool = getattr(current_graph, "pool", None) if current_graph is not None else None
            if current_pool is None:
                faults.append(("checkpoint_pool", "Checkpoint connection pool (app.state.chat_graph.pool) was removed unexpectedly during integration test execution."))
            elif current_pool is not self.checkpoint_pool:
                faults.append(("checkpoint_pool", "Checkpoint connection pool (app.state.chat_graph.pool) was replaced unexpectedly during integration test execution."))
            elif getattr(current_pool, "closed", False) is True:
                faults.append(("checkpoint_pool", "Checkpoint connection pool (app.state.chat_graph.pool) closed unexpectedly during integration test execution."))

        if self.auth_executor is not None:
            current_exec = getattr(self.auth_module, "_auth_executor", None)
            if current_exec is None:
                faults.append(("_auth_executor", "Authentication executor (_auth_executor) was cleared unexpectedly during integration test execution."))
            elif current_exec is not self.auth_executor:
                faults.append(("_auth_executor", "Authentication executor (_auth_executor) was replaced unexpectedly during integration test execution."))
            elif getattr(current_exec, "closed", False) is True:
                faults.append(("_auth_executor", "Authentication executor (_auth_executor) closed unexpectedly during integration test execution."))

        if self.provider_limiters is not None:
            current_limiters = getattr(state, "provider_limiters", None)
            if current_limiters is None:
                faults.append(("provider_limiters", "Provider limiters (app.state.provider_limiters) were removed unexpectedly during integration test execution."))
            elif current_limiters is not self.provider_limiters:
                faults.append(("provider_limiters", "Provider limiters (app.state.provider_limiters) were replaced unexpectedly during integration test execution."))
            else:
                shutting_down = getattr(current_limiters, "shutting_down", None)
                if shutting_down is not None and callable(getattr(shutting_down, "is_set", None)) and shutting_down.is_set():
                    faults.append(("provider_limiters", "Provider limiters (app.state.provider_limiters) entered shutdown unexpectedly during integration test execution."))

        return faults

    def check(self, nodeid: str, *, phase: str) -> None:
        if not self.active or self.app is None:
            return

        faults = self._inspect_resources()
        if not faults:
            return

        new_messages: list[str] = []
        prior_notes: list[str] = []
        for resource, description in faults:
            prior_offender = self.reported_faults.get(resource)
            if prior_offender is None:
                self.reported_faults[resource] = nodeid
                new_messages.append(
                    "Shared application lifecycle violation:\n"
                    f"{description}\n"
                    f"Offending test: {nodeid} ({phase})\n"
                    "Expected lifecycle owner: session-scoped client fixture."
                )
            else:
                prior_notes.append(
                    f"Shared application lifecycle already violated by {prior_offender} "
                    f"({resource}); skipping {nodeid} ({phase}) to prevent cascading failures."
                )

        if new_messages:
            pytest.fail("\n\n".join(new_messages), pytrace=False)
        pytest.fail("\n".join(prior_notes), pytrace=False)


_shared_lifecycle_guard = _SharedLifecycleGuard()


@pytest.fixture(scope="session")
def client():
    _require_test_database()
    with TestClient(app) as test_client:
        _shared_lifecycle_guard.capture(app, test_client)
        try:
            yield test_client
        finally:
            _shared_lifecycle_guard.clear()


@pytest.fixture(autouse=True)
def guard_shared_app_lifecycle(request: pytest.FixtureRequest):
    if not _shared_lifecycle_guard.active or "client" not in request.fixturenames:
        yield
        return

    if request.getfixturevalue("client") is not _shared_lifecycle_guard.client:
        yield
        return

    _shared_lifecycle_guard.check(request.node.nodeid, phase="setup")
    yield
    _shared_lifecycle_guard.check(request.node.nodeid, phase="teardown")


@pytest.fixture(scope="session")
def admission_test_database():
    if not os.environ.get("TEST_STACK_ID"):
        yield None
        return
    _require_isolated_stack()
    with Connection.connect(ADMIN_DATABASE_URL, autocommit=True) as conn:
        yield conn


@pytest.fixture(autouse=True)
def isolate_operational_admission(request, admission_test_database):
    """Keep shared seed users from spending another test's admission window."""
    yield
    if admission_test_database is not None and (
        "client" in request.fixturenames or "queue_db" in request.fixturenames
    ):
        admission_test_database.execute("DELETE FROM shoppilot_guardrail.request_windows")
        admission_test_database.execute("DELETE FROM shoppilot_guardrail.request_leases")


@pytest.fixture
def customer_client(client: TestClient) -> Generator[TestClient, None, None]:
    """TestClient authenticated as a customer."""
    app.dependency_overrides[get_current_user] = _override_get_current_user(TEST_USERS["customer"])
    yield client
    app.dependency_overrides.clear()


@pytest.fixture
def admin_client(client: TestClient) -> Generator[TestClient, None, None]:
    """TestClient authenticated as an admin."""
    app.dependency_overrides[get_current_user] = _override_get_current_user(TEST_USERS["admin"])
    yield client
    app.dependency_overrides.clear()


@pytest.fixture
def demoted_agent_client(client: TestClient) -> Generator[TestClient, None, None]:
    """TestClient authenticated as the legacy agent demoted to customer."""
    app.dependency_overrides[get_current_user] = _override_get_current_user(TEST_USERS["demoted_agent"])
    yield client
    app.dependency_overrides.clear()


@pytest.fixture
def carol_client(client: TestClient) -> Generator[TestClient, None, None]:
    """TestClient authenticated as Carol (another customer)."""
    app.dependency_overrides[get_current_user] = _override_get_current_user(TEST_USERS["carol"])
    yield client
    app.dependency_overrides.clear()


@pytest.fixture
def david_client(client: TestClient) -> Generator[TestClient, None, None]:
    """TestClient authenticated as David (another customer)."""
    app.dependency_overrides[get_current_user] = _override_get_current_user(TEST_USERS["david"])
    yield client
    app.dependency_overrides.clear()


@pytest.fixture
def unknown_user_client(client: TestClient) -> Generator[TestClient, None, None]:
    """TestClient authenticated as an unknown user (no profile)."""
    app.dependency_overrides[get_current_user] = _override_get_current_user(TEST_USERS["unknown"])
    yield client
    app.dependency_overrides.clear()
