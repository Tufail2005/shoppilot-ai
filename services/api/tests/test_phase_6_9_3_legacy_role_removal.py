"""Phase 6.9.3 post-state and authorization regressions.

Two groups:

* database invariants of the applied M3/M4 migrations, and
* authorization regressions that use a REAL JWT for the demoted legacy
  account (the seeded ``agenttest@gmail.com`` profile), not a dependency
  override.

The real-JWT fixture temporarily sets a known password with the local
service-role admin API, signs in through the local GoTrue, and restores
the original password hash, confirmation and timestamps afterwards.
The local stack only; never a remote project.
"""

import json
import uuid

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from supabase import create_client

from tests.conftest import ADMIN_DATABASE_URL, TEST_USERS
from tests.security_support import (
    LOCAL_ANON_KEY,
    LOCAL_SERVICE_ROLE_KEY,
    LOCAL_SUPABASE_URL,
    require_stack,
)

DEMOTED_ID = TEST_USERS["demoted_agent"]
ADMIN_ID = TEST_USERS["admin"]
CUSTOMER_ID = TEST_USERS["customer"]
CAROL_ORDER_1 = "20000000-0000-0000-0000-000000000004"

DEMOTED_PASSWORD = "Phase-6-9-3-Demoted-Probe-123!"

LEGACY_POLICIES = (
    ("public.orders", "orders_select_customer_or_staff"),
    ("public.tickets", "tickets_select_customer_or_staff"),
    ("public.documents", "documents_select_by_visibility"),
    ("public.order_items", "order_items_select_via_order_access"),
    ("public.document_chunks", "document_chunks_select_via_document_access"),
)


def _connect():
    return psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=10)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# Database post-state
# ---------------------------------------------------------------------------


class TestDatabasePostState:
    def test_only_customer_and_admin_remain(self):
        with _connect() as conn:
            labels = conn.execute(
                """
                select enumlabel
                from pg_enum e
                join pg_type t on t.oid = e.enumtypid
                join pg_namespace n on n.oid = t.typnamespace
                where n.nspname = 'public' and t.typname = 'user_role'
                order by e.enumsortorder
                """
            ).fetchall()

            assert [row[0] for row in labels] == ["customer", "admin"]

            assert conn.execute(
                "select count(*) from public.profiles "
                "where role::text not in ('customer', 'admin')"
            ).fetchone()[0] == 0

    def test_legacy_accounts_are_demoted_customers(self):
        with _connect() as conn:
            roles = dict(
                conn.execute(
                    "select id::text, role::text from public.profiles "
                    "where id = any(%s)",
                    ([DEMOTED_ID, "d7cc6c41-6dee-4ae0-a9a1-e1997c2ac6fe"],),
                ).fetchall()
            )

            assert roles[DEMOTED_ID] == "customer"
            assert roles["d7cc6c41-6dee-4ae0-a9a1-e1997c2ac6fe"] == "customer"

            # Nobody was promoted to admin by the demotion.
            assert conn.execute(
                "select role::text from public.profiles where id = %s",
                (ADMIN_ID,),
            ).fetchone()[0] == "admin"

    def test_every_demotion_has_one_system_audit_event(self):
        with _connect() as conn:
            rows = conn.execute(
                """
                select actor_id, actor_type::text, resource,
                       metadata ->> 'profile_id',
                       metadata ->> 'previous_role',
                       metadata ->> 'new_role'
                from public.audit_logs
                where action = 'role.demoted_legacy_support_agent'
                """
            ).fetchall()

            assert rows, "the demotion audit events are missing"
            assert len({row[3] for row in rows}) == len(rows)

            for actor_id, actor_type, resource, profile_id, previous, new in rows:
                assert actor_id is None
                assert actor_type == "system"
                assert resource == "public.profiles"
                assert previous == "support_agent"
                assert new == "customer"
                assert conn.execute(
                    "select role::text from public.profiles where id = %s",
                    (profile_id,),
                ).fetchone()[0] == "customer"

    def test_actor_type_model_is_enforced(self):
        with _connect() as conn:
            assert conn.execute(
                "select attnotnull from pg_attribute "
                "where attrelid = 'public.audit_logs'::regclass "
                "and attname = 'actor_type'"
            ).fetchone()[0] is True

            labels = conn.execute(
                """
                select enumlabel
                from pg_enum e
                join pg_type t on t.oid = e.enumtypid
                join pg_namespace n on n.oid = t.typnamespace
                where n.nspname = 'public' and t.typname = 'actor_type'
                order by e.enumsortorder
                """
            ).fetchall()
            assert [row[0] for row in labels] == [
                "customer",
                "admin",
                "ai",
                "system",
                "legacy",
            ]

    def test_legacy_helper_is_gone_and_policies_are_admin_only(self):
        with _connect() as conn:
            assert conn.execute(
                "select to_regprocedure("
                "'private.is_support_agent_or_admin()')"
            ).fetchone()[0] is None
            assert conn.execute(
                "select to_regprocedure('private.is_admin()')"
            ).fetchone()[0] is not None

            for table, policy in LEGACY_POLICIES:
                expression = conn.execute(
                    """
                    select pg_get_expr(p.polqual, p.polrelid)
                    from pg_policy p
                    join pg_class c on c.oid = p.polrelid
                    join pg_namespace n on n.oid = c.relnamespace
                    where n.nspname = %s and c.relname = %s
                      and p.polname = %s
                    """,
                    (table.split(".")[0], table.split(".")[1], policy),
                ).fetchone()

                assert expression is not None, (table, policy)
                assert "is_admin" in expression[0], (table, policy, expression)
                assert "is_support_agent_or_admin" not in expression[0]

    def test_signup_function_keeps_owner_definer_and_restricted_acl(self):
        with _connect() as conn:
            owner, secdef, config = conn.execute(
                """
                select pg_get_userbyid(p.proowner), p.prosecdef, p.proconfig
                from pg_proc p
                join pg_namespace n on n.oid = p.pronamespace
                where n.nspname = 'public' and p.proname = 'handle_new_user'
                """
            ).fetchone()

            assert owner == "postgres"
            assert secdef is True
            assert config is not None and len(config) == 1
            assert config[0].replace('"', "") == "search_path="

            # PUBLIC must not keep the built-in EXECUTE default.
            assert conn.execute(
                """
                select exists (
                    select 1
                    from pg_proc p
                    cross join lateral aclexplode(
                        coalesce(p.proacl, acldefault('f', p.proowner))
                    ) acl
                    where p.oid = 'public.handle_new_user()'::regprocedure
                      and acl.grantee = 0
                      and acl.privilege_type = 'EXECUTE'
                )
                """
            ).fetchone()[0] is False

            for role in ("anon", "authenticated"):
                assert conn.execute(
                    "select has_function_privilege("
                    "%s, 'public.handle_new_user()', 'EXECUTE')",
                    (role,),
                ).fetchone()[0] is False

    def test_backend_role_can_only_insert_audit_rows(self):
        # Phase 6.9.8 (M8): the ticket audit writer inserts; it never
        # reads, changes or deletes audit records.
        with _connect() as conn:
            assert conn.execute(
                "select has_table_privilege('shoppilot_api', "
                "'public.audit_logs', 'INSERT')"
            ).fetchone()[0] is True

            for privilege in ("SELECT", "UPDATE", "DELETE", "TRUNCATE"):
                assert conn.execute(
                    "select has_table_privilege('shoppilot_api', "
                    "'public.audit_logs', %s)",
                    (privilege,),
                ).fetchone()[0] is False

            # M2 privilege matrix is otherwise untouched.
            assert conn.execute(
                "select has_column_privilege('shoppilot_api', "
                "'public.profiles', 'role', 'SELECT')"
            ).fetchone()[0] is True


def _rls_count(table: str, user_id: str, where: str) -> int:
    with _connect() as conn:
        with conn.transaction(force_rollback=True):
            conn.execute(f"grant select on public.{table} to authenticated")
            conn.execute("set local role authenticated")
            conn.execute(
                "select set_config('request.jwt.claims', %s, true)",
                (json.dumps({"sub": user_id, "role": "authenticated"}),),
            )
            return conn.execute(
                f"select count(*) from public.{table} where {where}"
            ).fetchone()[0]


def test_demoted_account_sees_only_public_documents():
    document_id = str(uuid.uuid4())
    with _connect() as conn:
        conn.execute(
            "insert into public.documents "
            "(id, title, storage_path, visibility) "
            "values (%s, 'Phase 6.9.3 internal probe', %s, 'internal')",
            (document_id, f"p693/{document_id}.pdf"),
        )

    try:
        assert _rls_count(
            "documents", DEMOTED_ID, f"id = '{document_id}'"
        ) == 0
        assert _rls_count(
            "documents", ADMIN_ID, f"id = '{document_id}'"
        ) == 1
    finally:
        with _connect() as conn:
            conn.execute(
                "delete from public.documents where id = %s", (document_id,)
            )


# ---------------------------------------------------------------------------
# Real-JWT authorization for the demoted legacy account
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def demoted_access_token():
    require_stack()

    with _connect() as conn:
        original = conn.execute(
            "select encrypted_password, email_confirmed_at, updated_at, "
            "last_sign_in_at from auth.users where id = %s",
            (DEMOTED_ID,),
        ).fetchone()

    assert original is not None, "the seeded demoted account is missing"

    admin = create_client(LOCAL_SUPABASE_URL, LOCAL_SERVICE_ROLE_KEY)

    try:
        admin.auth.admin.update_user_by_id(
            DEMOTED_ID, {"password": DEMOTED_PASSWORD}
        )

        anon = create_client(LOCAL_SUPABASE_URL, LOCAL_ANON_KEY)
        email = None
        with _connect() as conn:
            email = conn.execute(
                "select email from auth.users where id = %s", (DEMOTED_ID,)
            ).fetchone()[0]

        session = anon.auth.sign_in_with_password(
            {"email": email, "password": DEMOTED_PASSWORD}
        )
        assert session.session is not None
        yield session.session.access_token
    finally:
        # Remove the probe sessions, then put the account back exactly
        # as it was. confirmed_at is generated and is not touched.
        with _connect() as conn:
            conn.execute(
                "delete from auth.sessions where user_id = %s", (DEMOTED_ID,)
            )
            conn.execute(
                "update auth.users set encrypted_password = %s, "
                "email_confirmed_at = %s, updated_at = %s, "
                "last_sign_in_at = %s where id = %s",
                (*original, DEMOTED_ID),
            )


def test_real_jwt_is_a_customer_not_staff(
    client: TestClient, demoted_access_token: str
):
    token = demoted_access_token

    # Own data is reachable.
    listing = client.get("/tickets", headers=_auth(token))
    assert listing.status_code == 200

    # Another customer's order is invisible.
    response = client.get(f"/orders/{CAROL_ORDER_1}", headers=_auth(token))
    assert response.status_code == 404
    assert response.json() == {"detail": "Order not found"}

    # Admin-only endpoints reject the real JWT.
    assert client.get("/admin/metrics", headers=_auth(token)).status_code == 403

    for method, path, kwargs in (
        ("post", "/admin/documents", {"files": {"file": ("x.pdf", b"%PDF-1.4\n", "application/pdf")}}),
        ("delete", f"/admin/documents/{uuid.uuid4()}", {}),
        ("patch", f"/admin/documents/{uuid.uuid4()}", {"json": {"visibility": "public"}}),
    ):
        response = getattr(client, method)(path, headers=_auth(token), **kwargs)
        assert response.status_code == 403, (method, path, response.text)
        assert response.json()["detail"] == "Insufficient permissions"


def test_real_jwt_customer_cannot_patch_tickets(
    client: TestClient, demoted_access_token: str
):
    token = demoted_access_token

    created = client.post(
        "/tickets",
        json={"subject": "Phase 6.9.3 demoted JWT probe"},
        headers=_auth(token),
    )
    assert created.status_code == 201, created.text
    ticket_id = created.json()["id"]

    try:
        response = client.patch(
            f"/tickets/{ticket_id}",
            json={"status": "closed"},
            headers=_auth(token),
        )
        assert response.status_code == 403
        assert response.json()["detail"] == "Only admins can update tickets"
    finally:
        with _connect() as conn:
            # Phase 6.9.8: ticket creation writes an audit row.
            conn.execute(
                "delete from public.audit_logs "
                "where metadata->>'ticket_id' = %s",
                (ticket_id,),
            )
            conn.execute("delete from public.tickets where id = %s", (ticket_id,))


# ---------------------------------------------------------------------------
# Ticket assignment
# ---------------------------------------------------------------------------


def test_admin_cannot_use_legacy_assignment_field(
    admin_client: TestClient,
):
    ticket_id = str(uuid.uuid4())
    with _connect() as conn:
        conn.execute(
            "insert into public.tickets (id, customer_id, subject) "
            "values (%s, %s, 'Phase 6.9.3 assignment probe')",
            (ticket_id, CUSTOMER_ID),
        )

    try:
        rejected = admin_client.patch(
            f"/tickets/{ticket_id}", json={"assigned_to": DEMOTED_ID}
        )
        assert rejected.status_code == 422

        with _connect() as conn:
            row = conn.execute(
                "select assigned_to_type::text, assigned_admin_id "
                "from public.tickets where id = %s",
                (ticket_id,),
            ).fetchone()
            assert row == ("ai", None)

        # Manual assignment is gone; status updates still work and do
        # not disturb the backend-owned assignment.
        accepted = admin_client.patch(
            f"/tickets/{ticket_id}", json={"status": "in_progress"}
        )
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["assigned_to_type"] == "ai"
        assert accepted.json()["assigned_admin_id"] is None
        assert "assigned_to" not in accepted.json()
    finally:
        with _connect() as conn:
            # Phase 6.9.8: the accepted PATCH writes an audit row.
            conn.execute(
                "delete from public.audit_logs "
                "where metadata->>'ticket_id' = %s",
                (ticket_id,),
            )
            conn.execute("delete from public.tickets where id = %s", (ticket_id,))


# ---------------------------------------------------------------------------
# Registration still works through the real trigger
# ---------------------------------------------------------------------------


def test_new_registration_creates_a_customer_profile():
    require_stack()

    admin = create_client(LOCAL_SUPABASE_URL, LOCAL_SERVICE_ROLE_KEY)
    email = f"p693_signup_{uuid.uuid4().hex}@example.com"

    created = admin.auth.admin.create_user(
        {"email": email, "password": "Phase-6-9-3-Signup-Probe-123!", "email_confirm": True}
    )

    try:
        user_id = created.user.id
        with _connect() as conn:
            row = conn.execute(
                "select role::text from public.profiles where id = %s",
                (user_id,),
            ).fetchone()

        assert row == ("customer",)
    finally:
        admin.auth.admin.delete_user(created.user.id)


def test_demoted_account_cannot_use_postgrest_tables(
    demoted_access_token: str,
):
    """Defense in depth: the client role holds no audit or table grants."""

    require_stack()

    with httpx.Client(base_url=LOCAL_SUPABASE_URL, timeout=15) as http:
        response = http.get(
            "/rest/v1/audit_logs",
            headers={
                "apikey": LOCAL_ANON_KEY,
                "Authorization": f"Bearer {demoted_access_token}",
            },
        )

    # No table grant and no RLS policy: the request is rejected before
    # any row could be returned.
    assert response.status_code in (401, 403, 404)
