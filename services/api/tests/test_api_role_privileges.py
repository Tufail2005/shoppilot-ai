"""Phase 6.9.2b regression tests for the backend application role.

The FastAPI backend connects as ``shoppilot_api`` since Phase 6.9.2b.
These tests assert the role's real, effective privileges from the
database itself, connecting with the application DSN (never with the
admin DSN): the boundary under test is the one the application actually
holds.

Covered:

* role attributes, memberships, and object ownership,
* the exact table/column privilege matrix (nothing extra, nothing
  missing for the operations the backend performs),
* no SET ROLE escape hatch into a privileged role,
* no DDL, TRUNCATE, auth, or storage access,
* the configured ``search_path`` and the documented PUBLIC residuals,
* the application pool really authenticates as this role.

The module fails (never skips) when the database is unreachable: a
skipped privilege test would prove nothing.
"""

import asyncio
import os
import uuid

import psycopg
import pytest

from app.db import create_pool
from tests.conftest import TEST_USERS

DATABASE_URL = os.environ["DATABASE_URL"]

APP_ROLE = "shoppilot_api"

PUBLIC_TABLES = (
    "audit_logs",
    "cart_items",
    "conversations",
    "document_chunks",
    "documents",
    "escalations",
    "feedback",
    "messages",
    "order_items",
    "orders",
    "payments",
    "pending_confirmations",
    "products",
    "profiles",
    "returns",
    "ticket_messages",
    "tickets",
    "tool_runs",
)

TABLE_PRIVILEGES = (
    "SELECT",
    "INSERT",
    "UPDATE",
    "DELETE",
    "TRUNCATE",
    "REFERENCES",
    "TRIGGER",
    "MAINTAIN",
)

# The complete table-level matrix from the M2 migration. ``profiles`` is
# intentionally absent: it is granted at column level only.
EXPECTED_TABLE_PRIVILEGES = {
    "products": {"SELECT"},
    "cart_items": {"SELECT", "INSERT", "UPDATE", "DELETE"},
    "orders": {"SELECT", "INSERT"},
    "payments": {"SELECT", "INSERT"},
    "pending_confirmations": {"SELECT", "INSERT"},
    "returns": {"SELECT", "INSERT"},
    # Phase 6.13: order detail reads its line items; order creation inserts them.
    "order_items": {"SELECT", "INSERT"},
    "tickets": {"SELECT", "INSERT", "UPDATE"},
    "documents": {"SELECT", "INSERT", "UPDATE", "DELETE"},
    "document_chunks": {"SELECT", "INSERT", "DELETE"},
    # Phase 6.9.8: the ticket audit writer inserts, never reads back.
    "audit_logs": {"INSERT"},
    # Phase 6.9.7: messages are read-only for the backend this phase.
    "ticket_messages": {"SELECT"},
    # Phase 7: customer chat history is append-only. Recency and rating
    # updates are column-level grants asserted separately.
    "conversations": {"SELECT", "INSERT"},
    "messages": {"SELECT", "INSERT"},
    "feedback": {"SELECT", "INSERT"},
}

# Phase 7 column-level grants: exactly one mutable column per table.
EXPECTED_CHAT_COLUMN_PRIVILEGES = {
    "conversations": {
        "updated_at": {"UPDATE"},
        "summary": {"UPDATE"},
        "summary_through_message_id": {"UPDATE"},
    },
    "feedback": {"rating": {"UPDATE"}},
    "products": {
        "stock": {"UPDATE"},
        "updated_at": {"UPDATE"},
    },
}

# Only the two columns the backend needs; ``full_name`` is PII the API
# never reads.
EXPECTED_PROFILE_COLUMNS = {"id", "role"}


def _connect():
    return psycopg.connect(DATABASE_URL, connect_timeout=5)


@pytest.fixture(scope="module", autouse=True)
def _require_database():
    try:
        with _connect() as conn, conn.cursor() as cursor:
            cursor.execute("select current_user")
            current_user = cursor.fetchone()[0]
    except Exception as exc:  # noqa: BLE001 - surfaced as a hard failure
        pytest.fail(
            "Application-role tests require the local database at "
            f"{DATABASE_URL}: {exc}. Start the local Supabase stack; "
            "privilege tests must never skip."
        )

    if current_user != APP_ROLE:
        pytest.fail(
            f"DATABASE_URL must authenticate as {APP_ROLE!r}, "
            f"got {current_user!r}"
        )


def _scalar(sql: str, params: tuple = ()):
    with _connect() as conn:
        return conn.execute(sql, params).fetchone()[0]


# ---------------------------------------------------------------------------
# Role shape
# ---------------------------------------------------------------------------


def test_role_attributes_are_least_privilege():
    with _connect() as conn:
        row = conn.execute(
            """
            select rolcanlogin, rolinherit, rolsuper, rolcreatedb,
                   rolcreaterole, rolreplication, rolbypassrls
            from pg_roles
            where rolname = %s
            """,
            (APP_ROLE,),
        ).fetchone()

    assert row is not None, f"role {APP_ROLE!r} does not exist"
    can_login, inherit, superuser, createdb, createrole, replication, bypassrls = row

    assert can_login is True
    # NOINHERIT: privileges of granted roles are never inherited.
    assert inherit is False
    assert superuser is False
    assert createdb is False
    assert createrole is False
    assert replication is False
    # BYPASSRLS is deliberate: M1 policies target the client roles, so
    # application SQL remains the visibility boundary.
    assert bypassrls is True


def test_role_has_no_role_memberships():
    with _connect() as conn:
        member_of = conn.execute(
            """
            select granted.rolname
            from pg_auth_members m
            join pg_roles granted on granted.oid = m.roleid
            where m.member = (select oid from pg_roles where rolname = %s)
            """,
            (APP_ROLE,),
        ).fetchall()

        granted_to = conn.execute(
            """
            select member.rolname, m.admin_option, m.inherit_option,
                   m.set_option
            from pg_auth_members m
            join pg_roles member on member.oid = m.member
            where m.roleid = (select oid from pg_roles where rolname = %s)
            """,
            (APP_ROLE,),
        ).fetchall()

    assert member_of == [], f"{APP_ROLE} inherits from {member_of}"

    # PostgreSQL grants the creating role (the migration role) an implicit
    # ADMIN OPTION on the new role. ADMIN only: no SET ROLE, no
    # inheritance, so it cannot act as the application role. Any other
    # grantee would be a regression.
    assert granted_to == [("postgres", True, False, False)], granted_to


def test_role_owns_no_database_objects():
    queries = {
        "relations": "select count(*) from pg_class where relowner = oid_of_role",
        "schemas": "select count(*) from pg_namespace where nspowner = oid_of_role",
        "functions": "select count(*) from pg_proc where proowner = oid_of_role",
        "types": "select count(*) from pg_type where typowner = oid_of_role",
        "databases": "select count(*) from pg_database where datdba = oid_of_role",
    }

    with _connect() as conn:
        role_oid = conn.execute(
            "select oid from pg_roles where rolname = %s", (APP_ROLE,)
        ).fetchone()[0]

        for label, sql in queries.items():
            count = conn.execute(
                sql.replace("oid_of_role", "%s"), (role_oid,)
            ).fetchone()[0]
            assert count == 0, f"{APP_ROLE} owns {count} {label}"


def test_role_cannot_set_role_to_a_privileged_role():
    for target in ("postgres", "service_role", "authenticated", "anon"):
        with _connect() as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(f"set role {target}")


# ---------------------------------------------------------------------------
# Exact privilege matrix
# ---------------------------------------------------------------------------


def test_table_privilege_matrix_is_exact():
    with _connect() as conn:
        for table in PUBLIC_TABLES:
            expected = EXPECTED_TABLE_PRIVILEGES.get(table, set())
            for privilege in TABLE_PRIVILEGES:
                actual = conn.execute(
                    "select has_table_privilege(%s, %s, %s)",
                    (APP_ROLE, f"public.{table}", privilege),
                ).fetchone()[0]
                assert actual is (privilege in expected), (
                    f"{APP_ROLE} {privilege} on public.{table} is {actual}, "
                    f"expected {privilege in expected}"
                )


def test_chat_column_privileges_are_limited_to_mutable_columns():
    with _connect() as conn:
        for table, allowed in EXPECTED_CHAT_COLUMN_PRIVILEGES.items():
            columns = [
                row[0]
                for row in conn.execute(
                    """
                    select column_name
                    from information_schema.columns
                    where table_schema = 'public' and table_name = %s
                    """,
                    (table,),
                ).fetchall()
            ]

            for column in columns:
                # Column-level privileges are only SELECT/INSERT/UPDATE/
                # REFERENCES; table-wide DELETE/TRIGGER are covered by the
                # exact table matrix above.
                for privilege in ("UPDATE", "REFERENCES"):
                    actual = conn.execute(
                        "select has_column_privilege(%s, %s, %s, %s)",
                        (APP_ROLE, f"public.{table}", column, privilege),
                    ).fetchone()[0]
                    expected = (
                        privilege in allowed.get(column, set())
                    )
                    assert actual is expected, (
                        f"{APP_ROLE} {privilege} on {table}.{column} is "
                        f"{actual}, expected {expected}"
                    )


def test_profiles_column_privileges_are_limited_to_id_and_role():
    with _connect() as conn:
        columns = [
            row[0]
            for row in conn.execute(
                """
                select column_name
                from information_schema.columns
                where table_schema = 'public' and table_name = 'profiles'
                """
            ).fetchall()
        ]

        for column in columns:
            selectable = conn.execute(
                "select has_column_privilege(%s, 'public.profiles', %s, 'SELECT')",
                (APP_ROLE, column),
            ).fetchone()[0]
            assert selectable is (column in EXPECTED_PROFILE_COLUMNS), (
                f"{APP_ROLE} SELECT on profiles.{column} is {selectable}"
            )

            for privilege in ("INSERT", "UPDATE", "REFERENCES"):
                assert not conn.execute(
                    "select has_column_privilege(%s, 'public.profiles', %s, %s)",
                    (APP_ROLE, column, privilege),
                ).fetchone()[0], f"{APP_ROLE} {privilege} on profiles.{column}"


def test_profiles_pii_columns_are_not_readable():
    for sql in (
        "select full_name from public.profiles limit 1",
        "select * from public.profiles limit 1",
    ):
        with _connect() as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql)


# ---------------------------------------------------------------------------
# Denied surface
# ---------------------------------------------------------------------------


def test_role_cannot_run_ddl_or_truncate():
    statements = (
        "create table public.m2_probe_table (id int)",
        "create function public.m2_probe_function() returns int "
        "language sql as 'select 1'",
        "create schema m2_probe_schema",
        "create view public.m2_probe_view as select 1 as id",
        "create index m2_probe_index on public.documents (title)",
        "alter table public.documents add column m2_probe int",
        "drop table public.documents",
        "truncate public.documents",
    )

    for sql in statements:
        with _connect() as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
                conn.execute(sql)


def test_auth_and_storage_schemas_are_inaccessible():
    with _connect() as conn:
        assert not conn.execute(
            "select has_schema_privilege(%s, 'auth', 'USAGE')", (APP_ROLE,)
        ).fetchone()[0]
        assert not conn.execute(
            "select has_schema_privilege(%s, 'storage', 'USAGE')", (APP_ROLE,)
        ).fetchone()[0]

    for sql in (
        "select count(*) from auth.users",
        "select count(*) from storage.objects",
    ):
        with _connect() as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql)


def test_role_cannot_grant_privileges_to_client_roles():
    # PostgreSQL answers GRANT without grant option with a warning rather
    # than an error, so assert the privilege really did not appear.
    with _connect() as conn:
        with conn.transaction(force_rollback=True):
            conn.execute("grant select on public.documents to authenticated")
            assert not conn.execute(
                "select has_table_privilege("
                "'authenticated', 'public.documents', 'SELECT')"
            ).fetchone()[0], "the application role granted itself an escape hatch"


def test_sequences_cannot_be_advanced():
    with _connect() as conn:
        sequences = conn.execute(
            "select c.oid, c.relname from pg_class c "
            "where c.relkind = 'S' "
            "and c.relnamespace = 'public'::regnamespace"
        ).fetchall()

        for oid, name in sequences:
            assert not conn.execute(
                "select has_sequence_privilege(%s, %s, 'USAGE')",
                (APP_ROLE, oid),
            ).fetchone()[0], f"{APP_ROLE} can advance sequence public.{name}"


# ---------------------------------------------------------------------------
# Allowed surface: the operations the backend actually performs
# ---------------------------------------------------------------------------


def test_required_application_operations_are_allowed():
    customer_id = TEST_USERS["customer"]

    with _connect() as conn:
        with conn.transaction(force_rollback=True):
            role = conn.execute(
                "select role from public.profiles where id = %s",
                (customer_id,),
            ).fetchone()[0]
            assert role == "customer"

            for table in (
                "products",
                "orders",
                "order_items",
                "tickets",
                "documents",
                "document_chunks",
            ):
                conn.execute(f"select count(*) from public.{table}").fetchone()

            ticket_id = conn.execute(
                "insert into public.tickets (customer_id, subject) "
                "values (%s, %s) returning id",
                (customer_id, "M2 privilege probe"),
            ).fetchone()[0]
            # Phase 6.9.6: open -> in_progress is a legal transition;
            # open -> closed is not.
            conn.execute(
                "update public.tickets set status = 'in_progress' where id = %s",
                (ticket_id,),
            )

            document_id = conn.execute(
                "insert into public.documents (title, storage_path) "
                "values (%s, %s) returning id",
                ("M2 privilege probe", f"uploads/{uuid.uuid4()}.pdf"),
            ).fetchone()[0]
            conn.execute(
                "update public.documents set status = 'ready', "
                "version = version + 1 where id = %s",
                (document_id,),
            )
            conn.execute(
                "insert into public.document_chunks "
                "(document_id, content, chunk_index) values (%s, %s, 0)",
                (document_id, "M2 privilege probe chunk"),
            )
            conn.execute(
                "delete from public.document_chunks where document_id = %s",
                (document_id,),
            )
            conn.execute(
                "delete from public.documents where id = %s", (document_id,)
            )


def test_ticket_assignment_columns_are_available_to_the_application_role():
    with _connect() as conn:
        columns = {
            row[0]
            for row in conn.execute(
                "select column_name from information_schema.columns "
                "where table_schema = 'public' and table_name = 'tickets'"
            )
        }
        assert {"assigned_to_type", "assigned_admin_id"} <= columns
        assert "assigned_to" not in columns
        assert "assigned_agent_id" not in columns

        with conn.transaction(force_rollback=True):
            ticket_id, assignee_type, admin_id = conn.execute(
                "insert into public.tickets (customer_id, subject) "
                "values (%s, 'M2 assignment probe') "
                "returning id, assigned_to_type::text, assigned_admin_id",
                (TEST_USERS["customer"],),
            ).fetchone()
            assert (assignee_type, admin_id) == ("ai", None)

            conn.execute(
                "update public.tickets set status = 'in_progress' where id = %s",
                (ticket_id,),
            )


# ---------------------------------------------------------------------------
# Session configuration and documented residuals
# ---------------------------------------------------------------------------


def test_search_path_contains_only_trusted_schemas():
    search_path = _scalar("select current_setting('search_path')")
    entries = [entry.strip() for entry in search_path.split(",")]

    assert "$user" not in entries, (
        "the application role must never resolve objects through a "
        f"role-named schema: {search_path}"
    )
    assert entries == ["pg_catalog", "public", "extensions"], search_path


def test_schema_and_database_privileges():
    with _connect() as conn:
        def granted(sql: str) -> bool:
            return conn.execute(sql, (APP_ROLE,)).fetchone()[0]

        assert granted("select has_schema_privilege(%s, 'public', 'USAGE')")
        assert granted("select has_schema_privilege(%s, 'extensions', 'USAGE')")
        assert not granted("select has_schema_privilege(%s, 'public', 'CREATE')")

        assert granted(
            "select has_database_privilege(%s, current_database(), 'CONNECT')"
        )
        assert not granted(
            "select has_database_privilege(%s, current_database(), 'CREATE')"
        )

        # Residual (cannot be revoked for one role): PUBLIC keeps TEMP on
        # the database. Recorded in docs/architecture.md.
        assert granted(
            "select has_database_privilege(%s, current_database(), 'TEMP')"
        ), "PUBLIC TEMP residual changed; update the remediation notes"


def test_application_pool_authenticates_as_the_restricted_role():
    async def scenario():
        pool = create_pool()
        await pool.open()
        await pool.wait()
        try:
            async with pool.connection() as conn:
                async with conn.cursor() as cursor:
                    await cursor.execute(
                        "select current_user, session_user, "
                        "current_setting('search_path')"
                    )
                    return await cursor.fetchone()
        finally:
            await pool.close()

    current_user, session_user, search_path = asyncio.run(scenario())

    assert current_user == APP_ROLE
    assert session_user == APP_ROLE
    assert "$user" not in search_path
