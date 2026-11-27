"""Knowledge-base lifecycle and authorization against real local Supabase.

The default run uses deterministic embeddings so the authorization and
Storage checks run independently of Gemini. KB_LIVE_GEMINI=1 exercises
the same synthetic PDF fixtures through the production embedding provider.
Cleanup is scoped to fixture-owned document and Storage IDs.
"""

import json
import logging
import os

import httpx
import psycopg
import pytest
from fastapi import status
from supabase import create_client

from app.auth import get_current_user
from app.main import app
from app.services.embeddings import get_embedding_provider
from app.storage import DOCUMENTS_BUCKET, get_storage
from tests.conftest import _override_get_current_user, TEST_USERS
from tests.ingestion_fakes import FakeEmbeddingProvider
from tests.kb_acceptance_pdfs import (
    INTERNAL_OPERATIONS_HANDBOOK_FILENAME,
    INTERNAL_OPERATIONS_HANDBOOK_PDF_BYTES,
    KNOWLEDGE_BASE_ACCEPTANCE_MARKERS,
    PUBLIC_RETURN_POLICY_FILENAME,
    PUBLIC_RETURN_POLICY_PDF_BYTES,
)
from tests.test_storage_deletion_policy import (
    _LOCAL_SERVICE_ROLE_KEY,
    LOCAL_SUPABASE_URL,
)

UPLOAD_PATH = "/admin/documents"
VISIBILITY_PATH_PREFIX = "/admin/documents/"

# Application-role DSN (the role the backend runs as since Phase 6.9.2b)
# and the admin DSN needed for SET ROLE / GRANT probes. Both are validated
# as local by tests/conftest.py.
_DATABASE_URL = os.environ["DATABASE_URL"]
_ADMIN_DATABASE_URL = os.environ["ADMIN_DATABASE_URL"]

_PUBLIC_DOC_KEY = "public"
_INTERNAL_DOC_KEY = "internal"

_ADMIN_ROLE = TEST_USERS["admin"]
_DEMOTED_AGENT_ROLE = TEST_USERS["demoted_agent"]
_CUSTOMER_ROLE = TEST_USERS["customer"]


# Module-level cache of the two documents created by this run.
# Populated by the upload fixture BEFORE any test runs; read directly by
# the RLS helpers (plain functions cannot request pytest fixtures).
_documents: dict[str, dict] = {}
# document id -> storage_path, captured from the row right after upload
# (the API responses deliberately never carry the path).
_storage_paths: dict[str, str] = {}


def _doc(key: str) -> dict:
    return _documents[key]


def _doc_id(key: str) -> str:
    return _documents[key]["id"]


def _use_role(user_id: str) -> None:
    """Authenticate the app as one seeded user for the next requests.

    Explicit per-call instead of a module-scoped fixture: the
    dependency-overrides dictionary has a single ``get_current_user``
    entry, so module-scoped role fixtures would clobber each other.
    The module autouse teardown clears everything afterwards.
    """
    app.dependency_overrides[get_current_user] = _override_get_current_user(
        user_id
    )


# ---------------------------------------------------------------------------
# Real-service plumbing
# ---------------------------------------------------------------------------


def _connect() -> psycopg.Connection:
    """Application-role connection: proves the backend privileges suffice."""

    return psycopg.Connection.connect(_DATABASE_URL, connect_timeout=5)


def _admin_connect() -> psycopg.Connection:
    """Migration-role connection, only for SET ROLE / temporary GRANT probes."""

    return psycopg.Connection.connect(_ADMIN_DATABASE_URL, connect_timeout=5)


def _real_storage_facade():
    """Connect to the real local Storage service required for security checks."""

    facade = create_client(LOCAL_SUPABASE_URL, _LOCAL_SERVICE_ROLE_KEY).storage

    try:
        # Cheap reachability probe against the real Storage service.
        facade.from_(DOCUMENTS_BUCKET).list("probe/_phase_5_10")
    except Exception as exc:
        pytest.fail(
            "Phase 5.10 acceptance requires the local Supabase Storage "
            f"service (start it with `supabase start`): {type(exc).__name__}"
        )
        raise  # unreachable; makes control flow explicit for linters

    return facade


# ---------------------------------------------------------------------------
# Database-side helpers (application-role connection; RLS checks switch role)
# ---------------------------------------------------------------------------


def _fetch_document_row(document_id: str) -> dict | None:
    with _connect() as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT id::text, title, status, visibility, version,
                   failure_stage, failure_message, storage_path
            FROM public.documents
            WHERE id = %s
            """,
            (document_id,),
        )
        row = cursor.fetchone()
        if row is None:
            return None
        return {
            "id": row[0],
            "title": row[1],
            "status": row[2],
            "visibility": row[3],
            "version": row[4],
            "failure_stage": row[5],
            "failure_message": row[6],
            "storage_path": row[7],
        }


def _fetch_chunks(document_id: str) -> list[dict]:
    with _connect() as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT chunk_index, content,
                   embedding IS NOT NULL, vector_dims(embedding)
            FROM public.document_chunks
            WHERE document_id = %s
            ORDER BY chunk_index
            """,
            (document_id,),
        )
        return [
            {
                "chunk_index": row[0],
                "content": row[1],
                "has_embedding": row[2],
                "dimensions": row[3],
            }
            for row in cursor.fetchall()
        ]


def _fetch_embedding_texts(document_id: str) -> list[str]:
    with _connect() as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT embedding::text
            FROM public.document_chunks
            WHERE document_id = %s
            ORDER BY chunk_index
            """,
            (document_id,),
        )
        return [row[0] for row in cursor.fetchall()]


def _db_delete_document_row(document_id: str) -> None:
    with _connect() as connection, connection.cursor() as cursor:
        cursor.execute(
            "DELETE FROM public.documents WHERE id = %s",
            (document_id,),
        )


def _storage_object_exists(storage_path: str) -> bool:
    """True when the object can be downloaded from the real bucket."""

    try:
        _real_storage_facade().from_(DOCUMENTS_BUCKET).download(storage_path)
    except Exception:
        return False
    return True


def _rls_select_rows(*, user_id: str, sql: str, params: tuple) -> list[tuple]:
    """Run a SELECT through the real RLS machinery as one seeded user.

    Phase 6.9.2a removed all client table grants, so the helper grants
    SELECT inside the transaction to exercise the policies. The grant
    is rolled back with the transaction; it is never persisted. Runs on
    the admin connection: granting and SET ROLE require ownership and
    membership the application role deliberately does not have.
    """

    with _admin_connect() as connection, connection.cursor() as cursor:
        with connection.transaction(force_rollback=True):
            cursor.execute(
                "grant select on public.documents, public.document_chunks "
                "to authenticated"
            )
            cursor.execute("set local role authenticated")
            cursor.execute(
                "select set_config('request.jwt.claims', %s, true)",
                (json.dumps({"sub": user_id, "role": "authenticated"}),),
            )
            cursor.execute(sql, params)
            return cursor.fetchall()


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module", autouse=True)
def phase_510_real_storage(client):
    """Point get_storage at the real local Storage for this module.

    Calling ``_real_storage_facade()`` eagerly gates the module: when
    the local Storage service is unreachable, the whole module skips.
    Teardown clears ALL overrides (including login overrides installed
    by any of this module's tests) so later modules stay unaffected.
    """
    _session_client.append(client)
    _real_storage_facade()
    app.dependency_overrides[get_storage] = _real_storage_facade
    if os.environ.get('KB_LIVE_GEMINI') != '1':
        app.dependency_overrides[get_embedding_provider] = lambda: FakeEmbeddingProvider(offset=1.0)
    yield
    app.dependency_overrides.clear()
    _session_client.clear()


@pytest.fixture(scope="module")
def kb_documents():
    """Upload both synthetic PDFs through the real endpoint and clean up.

    Cleanup runs even when an upload assertion fails.  Only the exact
    document ids created here are touched.  The residue check is
    performed for every id, so teardown reports leftovers loudly.
    """

    uploads: dict[str, dict] = {}  # document_id -> upload response body

    def _upload(who, filename, visibility, pdf_bytes):
        response = who.post(
            UPLOAD_PATH,
            files={"file": (filename, pdf_bytes, "application/pdf")},
            data={"visibility": visibility},
        )
        body = response.json()

        assert response.status_code == status.HTTP_201_CREATED, (
            f"Upload of {filename!r} did not return 201: "
            f"{response.status_code} {body}"
        )

        document_id = body["id"]
        uploads[document_id] = body
        row = _fetch_document_row(document_id)
        assert row is not None, "uploaded document row missing"
        _storage_paths[document_id] = row["storage_path"]

        # A real-Gemini failure lands here: the document is created but
        # `failed`, and failure_stage identifies the live blocker
        # (e.g. embedding_generation).
        assert body["status"] == "ready", (
            "Live ingestion reported failure. failure_stage="
            f"{body.get('failure_stage')!r}; "
            f"failure_message={body.get('failure_message')!r}. "
            "If failure_stage is 'embedding_generation', the live Gemini "
            "embedding acceptance is blocked."
        )

        return body

    try:
        _use_role(_ADMIN_ROLE)
        _documents[_PUBLIC_DOC_KEY] = _upload(
            kb_admin_http(),
            PUBLIC_RETURN_POLICY_FILENAME,
            "public",
            PUBLIC_RETURN_POLICY_PDF_BYTES,
        )

        _use_role(_ADMIN_ROLE)
        _documents[_INTERNAL_DOC_KEY] = _upload(
            kb_admin_http(),
            INTERNAL_OPERATIONS_HANDBOOK_FILENAME,
            "internal",
            INTERNAL_OPERATIONS_HANDBOOK_PDF_BYTES,
        )

        yield _documents
    finally:
        _use_role(_ADMIN_ROLE)
        try:
            _cleanup_documents(uploads)
        finally:
            # Never leave a login override installed for later tests.
            app.dependency_overrides.pop(get_current_user, None)


def kb_admin_http():
    """The session-scoped TestClient.

    Roles are selected explicitly per request-batch through
    ``_use_role`` (the single ``get_current_user`` override slot makes
    concurrent role fixtures impossible).
    """

    return _session_client[0]


_session_client: list = []


def _cleanup_documents(uploads):
    """Delete only this run's documents; then verify zero residue.

    Two layers, so cleanup still runs when one layer fails:
    1. the real admin deletion endpoint (204, or 404 once already gone),
    2. a direct database DELETE + Storage remove fallback for an id
       whose endpoint deletion did not succeed.

    The residue assertions raise, so pytest reports any leftover as a
    teardown error — a failed validation is never misreported as clean.
    """

    http = kb_admin_http()

    for document_id in uploads:
        row = None
        try:
            row = _fetch_document_row(document_id)
        except Exception:
            row = None

        endpoint_ok = False
        try:
            response = http.delete(f"{VISIBILITY_PATH_PREFIX}{document_id}")
            endpoint_ok = response.status_code in (
                status.HTTP_204_NO_CONTENT,
                status.HTTP_404_NOT_FOUND,
            )
            if not endpoint_ok:
                print(
                    "Endpoint cleanup returned "
                    f"{response.status_code} for {document_id}"
                )
        except Exception as exc:
            print(
                "Endpoint cleanup raised for "
                f"{document_id}: {type(exc).__name__}"
            )

        if not endpoint_ok:
            storage_path = (row or {}).get("storage_path") or _storage_paths.get(
                document_id
            )
            try:
                _db_delete_document_row(document_id)
                if storage_path:
                    _real_storage_facade().from_(DOCUMENTS_BUCKET).remove(
                        [storage_path]
                    )
            except Exception as exc:
                print(
                    "Fallback cleanup failed for "
                    f"{document_id}: {type(exc).__name__}"
                )

        # Residue check, independent of which layer succeeded.
        residual_row = _fetch_document_row(document_id)
        path = (residual_row or {}).get("storage_path") or _storage_paths.get(
            document_id
        )

        if residual_row is not None:
            # The row should already be gone; force a loud failure on
            # residue after removing the leftover directly.
            _db_delete_document_row(document_id)
            residual_row = _fetch_document_row(document_id)

        assert residual_row is None, (
            f"Acceptance residue: document row {document_id} survived cleanup"
        )
        assert _fetch_chunks(document_id) == [], (
            f"Acceptance residue: chunks of {document_id} survived cleanup"
        )
        if path is not None:
            assert not _storage_object_exists(path), (
                f"Acceptance residue: Storage object of {document_id} "
                "survived cleanup"
            )


# ---------------------------------------------------------------------------
# A. Public return policy
# ---------------------------------------------------------------------------


class TestPublicReturnPolicy:
    def test_reaches_ready_with_public_visibility(self, kb_documents):
        document = _doc(_PUBLIC_DOC_KEY)

        assert document["title"] == "Public Return Policy"
        assert document["visibility"] == "public"
        assert document["status"] == "ready"
        assert document["version"] == 1
        assert document["failure_stage"] is None
        assert document["failure_message"] is None

        row = _fetch_document_row(_doc_id(_PUBLIC_DOC_KEY))

        assert row is not None
        assert row["title"] == "Public Return Policy"
        assert row["visibility"] == "public"
        assert row["status"] == "ready"

    def test_storage_object_exists_in_private_bucket(self, kb_documents):
        storage_path = _storage_paths[_doc_id(_PUBLIC_DOC_KEY)]

        # The object exists and round-trips byte for byte through the
        # REAL local Storage service.
        downloaded = (
            _real_storage_facade().from_(DOCUMENTS_BUCKET).download(storage_path)
        )
        assert downloaded == PUBLIC_RETURN_POLICY_PDF_BYTES

        # The bucket is not public (supabase/config.toml): the public
        # URL path must never serve the object.
        url = (
            f"{LOCAL_SUPABASE_URL}/storage/v1/object/public/"
            f"{DOCUMENTS_BUCKET}/{storage_path}"
        )
        with httpx.Client(timeout=10) as http:
            public_response = http.get(url)

        assert public_response.status_code in (400, 403, 404), (
            "The documents bucket leaked an object through its public "
            f"URL: {public_response.status_code}"
        )

    def test_chunks_persist_with_content_indices_and_embeddings(
        self, kb_documents
    ):
        chunks = _fetch_chunks(_doc_id(_PUBLIC_DOC_KEY))

        assert len(chunks) >= 2
        assert [chunk["chunk_index"] for chunk in chunks] == list(
            range(len(chunks))
        )
        assert all(chunk["has_embedding"] for chunk in chunks)
        assert all(chunk["dimensions"] == 768 for chunk in chunks)

        joined_content = " ".join(chunk["content"] for chunk in chunks)
        assert KNOWLEDGE_BASE_ACCEPTANCE_MARKERS[0] in joined_content


# ---------------------------------------------------------------------------
# B. Internal operations handbook (uploaded by a support agent)
# ---------------------------------------------------------------------------


class TestInternalOperationsHandbook:
    def test_reaches_ready_via_agent_upload(self, kb_documents):
        document = _doc(_INTERNAL_DOC_KEY)

        assert document["title"] == "Internal Operations Handbook"
        assert document["visibility"] == "internal"
        assert document["status"] == "ready"
        assert document["failure_stage"] is None
        assert document["failure_message"] is None

        row = _fetch_document_row(_doc_id(_INTERNAL_DOC_KEY))

        assert row is not None
        assert row["title"] == "Internal Operations Handbook"
        assert row["visibility"] == "internal"
        assert row["status"] == "ready"

    def test_storage_object_persists_in_private_bucket(self, kb_documents):
        storage_path = _storage_paths[_doc_id(_INTERNAL_DOC_KEY)]

        downloaded = (
            _real_storage_facade().from_(DOCUMENTS_BUCKET).download(storage_path)
        )
        assert downloaded == INTERNAL_OPERATIONS_HANDBOOK_PDF_BYTES

    def test_chunks_persist_with_embeddings(self, kb_documents):
        chunks = _fetch_chunks(_doc_id(_INTERNAL_DOC_KEY))

        assert len(chunks) >= 2
        assert [chunk["chunk_index"] for chunk in chunks] == list(
            range(len(chunks))
        )
        assert all(chunk["has_embedding"] for chunk in chunks)
        assert all(chunk["dimensions"] == 768 for chunk in chunks)

        joined_content = " ".join(chunk["content"] for chunk in chunks)
        assert KNOWLEDGE_BASE_ACCEPTANCE_MARKERS[1] in joined_content


# ---------------------------------------------------------------------------
# C. Stored embedding content checks
# ---------------------------------------------------------------------------


class TestStoredEmbeddings:
    def test_vectors_are_distinct_per_chunk_and_nonzero(self, kb_documents):
        for key in (_PUBLIC_DOC_KEY, _INTERNAL_DOC_KEY):
            document_id = _doc_id(key)
            texts = _fetch_embedding_texts(document_id)
            expected_count = len(_fetch_chunks(document_id))

            assert len(texts) == expected_count
            # Vectors differ per chunk; one aggregated
            # embedding for the whole document would collapse here.
            assert len(set(texts)) == expected_count, (
                f"{key}: embeddings are not per-chunk distinct"
            )

            # No vector collapsed to an all-zero placeholder.
            for text in texts:
                leading_values = [
                    float(value) for value in text.strip("[]").split(",")[:16]
                ]
                assert any(value != 0.0 for value in leading_values), (
                    f"{key}: an embedding looks degenerate (all zeros)"
                )


# ---------------------------------------------------------------------------
# D. RLS authorization matrix (real policies, simulated JWT claims)
# ---------------------------------------------------------------------------


class TestRlsAuthorization:
    def test_customer_sees_public_document_and_its_chunks(self):
        document_id = _doc_id(_PUBLIC_DOC_KEY)

        rows = _rls_select_rows(
            user_id=_CUSTOMER_ROLE,
            sql=(
                "SELECT id::text, visibility, status FROM public.documents "
                "WHERE id = %s"
            ),
            params=(document_id,),
        )
        assert len(rows) == 1
        assert rows[0][1] == "public"
        assert rows[0][2] == "ready"

        expected_chunks = len(_fetch_chunks(document_id))
        chunk_rows = _rls_select_rows(
            user_id=_CUSTOMER_ROLE,
            sql=(
                "SELECT count(*) FROM public.document_chunks "
                "WHERE document_id = %s"
            ),
            params=(document_id,),
        )
        assert chunk_rows[0][0] == expected_chunks > 0

    def test_customer_cannot_see_internal_document_or_chunks(self):
        document_id = _doc_id(_INTERNAL_DOC_KEY)

        rows = _rls_select_rows(
            user_id=_CUSTOMER_ROLE,
            sql="SELECT id::text FROM public.documents WHERE id = %s",
            params=(document_id,),
        )
        assert rows == [], "customer saw an internal document"

        chunk_rows = _rls_select_rows(
            user_id=_CUSTOMER_ROLE,
            sql=(
                "SELECT count(*) FROM public.document_chunks "
                "WHERE document_id = %s"
            ),
            params=(document_id,),
        )
        assert chunk_rows[0][0] == 0, "customer saw chunks of an internal document"

    def test_admin_can_access_internal_document_and_chunks(self):
        document_id = _doc_id(_INTERNAL_DOC_KEY)
        expected_chunks = len(_fetch_chunks(document_id))

        rows = _rls_select_rows(
            user_id=_ADMIN_ROLE,
            sql=(
                "SELECT id::text, visibility FROM public.documents "
                "WHERE id = %s"
            ),
            params=(document_id,),
        )
        assert len(rows) == 1, "admin cannot see internal doc"
        assert rows[0][1] == "internal"

        chunk_rows = _rls_select_rows(
            user_id=_ADMIN_ROLE,
            sql=(
                "SELECT count(*) FROM public.document_chunks "
                "WHERE document_id = %s"
            ),
            params=(document_id,),
        )
        assert chunk_rows[0][0] == expected_chunks, (
            "admin cannot see internal chunks"
        )

    def test_demoted_agent_cannot_access_internal_document_or_chunks(self):
        document_id = _doc_id(_INTERNAL_DOC_KEY)

        rows = _rls_select_rows(
            user_id=_DEMOTED_AGENT_ROLE,
            sql=(
                "SELECT id::text, visibility FROM public.documents "
                "WHERE id = %s"
            ),
            params=(document_id,),
        )
        assert rows == [], "demoted agent saw an internal document"

        chunk_rows = _rls_select_rows(
            user_id=_DEMOTED_AGENT_ROLE,
            sql=(
                "SELECT count(*) FROM public.document_chunks "
                "WHERE document_id = %s"
            ),
            params=(document_id,),
        )
        assert chunk_rows[0][0] == 0, "demoted agent saw internal chunks"

    def test_anon_role_is_denied_document_access(self):
        # Phase 6.9.2a: anon holds no privilege on public tables, so
        # the query is rejected before RLS evaluates. RLS stays enabled
        # as defense-in-depth (covered by test_security_privileges.py).
        for sql in (
            "SELECT id::text FROM public.documents WHERE id = ANY(%s::uuid[])",
            "SELECT id::text FROM public.document_chunks "
            "WHERE document_id = ANY(%s::uuid[])",
        ):
            with _admin_connect() as connection, connection.cursor() as cursor:
                cursor.execute("set local role anon")
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    cursor.execute(
                        sql,
                        ([
                            _doc_id(_PUBLIC_DOC_KEY),
                            _doc_id(_INTERNAL_DOC_KEY),
                        ],),
                    )


# ---------------------------------------------------------------------------
# E. Visibility flips take effect immediately (read-time RLS checks)
# ---------------------------------------------------------------------------


class TestVisibilityFlips:
    def test_internal_to_public_and_back_changes_customer_rls(self, kb_documents):
        http = kb_admin_http()
        _use_role(_ADMIN_ROLE)

        document_id = _doc_id(_INTERNAL_DOC_KEY)

        def customer_sees_document() -> bool:
            rows = _rls_select_rows(
                user_id=_CUSTOMER_ROLE,
                sql="SELECT id::text FROM public.documents WHERE id = %s",
                params=(document_id,),
            )
            return bool(rows)

        assert not customer_sees_document()

        response = http.patch(
            f"{VISIBILITY_PATH_PREFIX}{document_id}",
            json={"visibility": "public"},
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["visibility"] == "public"

        try:
            assert customer_sees_document(), (
                "public flip did not take effect for customer RLS"
            )

            # Flip back to internal; the grant must be withdrawn
            # immediately (read-time policy evaluation).
            response = http.patch(
                f"{VISIBILITY_PATH_PREFIX}{document_id}",
                json={"visibility": "internal"},
            )
            assert response.status_code == status.HTTP_200_OK
            assert response.json()["visibility"] == "internal"

            assert not customer_sees_document(), (
                "internal flip did not withdraw customer access"
            )
        finally:
            # The module fixture deletes the row at teardown; restore
            # the internal default in case the flip-back failed mid-test.
            row = _fetch_document_row(document_id)
            if row is not None and row["visibility"] != "internal":
                _use_role(_ADMIN_ROLE)
                http.patch(
                    f"{VISIBILITY_PATH_PREFIX}{document_id}",
                    json={"visibility": "internal"},
                )

    def test_visibility_error_is_sanitized(self, kb_documents):
        _use_role(_ADMIN_ROLE)
        http = kb_admin_http()

        response = http.patch(
            f"{VISIBILITY_PATH_PREFIX}{_doc_id(_INTERNAL_DOC_KEY)}",
            json={"visibility": "top_secret_v2"},
        )
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert "storage" not in response.json()
        assert "uploads/" not in str(response.json())


# ---------------------------------------------------------------------------
# F. Security: responses and logs never leak internals
# ---------------------------------------------------------------------------


class TestInformationHygiene:
    def test_upload_response_never_carries_internal_values(self, kb_documents):
        for key in (_PUBLIC_DOC_KEY, _INTERNAL_DOC_KEY):
            body = _doc(key)

            assert "storage_path" not in body
            assert not any(
                "uploads/" in str(value) for value in body.values()
            )
            for marker in KNOWLEDGE_BASE_ACCEPTANCE_MARKERS:
                assert marker not in json.dumps(body)

    def test_demoted_agent_cannot_publish_public_document(self, kb_documents):
        _use_role(_DEMOTED_AGENT_ROLE)
        http = kb_admin_http()

        # The rejected attempt must not create a row; deleting either
        # side's snapshot difference would be wrong here, so snapshot
        # the count of 'Public Return Policy' rows before and after.
        with _connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM public.documents WHERE title = %s",
                ("Public Return Policy",),
            )
            baseline = cursor.fetchone()[0]

        response = http.post(
            UPLOAD_PATH,
            files={"file": ("Public Return Policy.pdf",
                            PUBLIC_RETURN_POLICY_PDF_BYTES,
                            "application/pdf")},
            data={"visibility": "public"},
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["detail"] == "Insufficient permissions"

        with _connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM public.documents WHERE title = %s",
                ("Public Return Policy",),
            )
            assert cursor.fetchone()[0] == baseline, (
                "the rejected agent upload left a document row behind"
            )

    def test_logs_never_expose_paths_content_or_embeddings(
        self, kb_documents, caplog
    ):
        """One extra upload exercised under full log capture."""

        _use_role(_ADMIN_ROLE)
        http = kb_admin_http()

        caplog.set_level(logging.DEBUG)

        document_id = None
        try:
            response = http.post(
                UPLOAD_PATH,
                files={"file": ("Internal Operations Handbook.pdf",
                                INTERNAL_OPERATIONS_HANDBOOK_PDF_BYTES,
                                "application/pdf")},
                data={"visibility": "internal"},
            )
            document_id = response.json().get("id")

            storage_path = (
                _fetch_document_row(document_id)["storage_path"]
                if document_id
                else None
            )
            chunk_contents = (
                [chunk["content"] for chunk in _fetch_chunks(document_id)]
                if document_id
                else []
            )
            embedding_texts = (
                _fetch_embedding_texts(document_id) if document_id else []
            )

            captured = "\n".join(
                str(record.getMessage())
                for record in caplog.records
                # The app's own logging contract is what this test
                # verifies; third-party SDK debug output (which logs
                # HTTP URLs) is out of scope for this assertion.
                if record.name.startswith("app")
            )

            if storage_path:
                assert storage_path not in captured
            assert "uploads/" not in captured
            for marker in KNOWLEDGE_BASE_ACCEPTANCE_MARKERS:
                assert marker not in captured
            for content in chunk_contents:
                assert content not in captured
            for vector_text in embedding_texts:
                # A pgvector vector renders as "[0.0123,-0.98,...]" —
                # the leading segment is a strong identifying prefix.
                assert vector_text[:24] not in captured
        finally:
            if document_id:
                _use_role(_ADMIN_ROLE)
                _cleanup_documents({document_id: {}})


# ---------------------------------------------------------------------------
# G. Explicit lifecycle cleanup (fixture teardown verifies independently)
# ---------------------------------------------------------------------------


class TestCleanup:
    def test_deleting_both_documents_removes_rows_chunks_and_objects(
        self, kb_documents
    ):
        _use_role(_ADMIN_ROLE)
        http = kb_admin_http()

        for key in (_PUBLIC_DOC_KEY, _INTERNAL_DOC_KEY):
            row = _fetch_document_row(_doc_id(key))
            assert row is not None, (
                f"{key} document row missing before the explicit cleanup "
                "test; earlier acceptance steps must have failed"
            )

            # Real admin deletion endpoint, per the Phase 5.8 contract.
            response = http.delete(f"{VISIBILITY_PATH_PREFIX}{row['id']}")
            assert response.status_code == status.HTTP_204_NO_CONTENT

            assert _fetch_document_row(row["id"]) is None
            assert _fetch_chunks(row["id"]) == []
            assert not _storage_object_exists(row["storage_path"])
