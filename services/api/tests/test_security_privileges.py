"""Phase 6.9.2a regression tests for SEC-01..SEC-04 (SQL privilege layer).

These tests assert the client-facing database boundary directly:

* SEC-01 - ``anon``/``authenticated`` hold no privileges on public tables.
* SEC-02 - RLS is enabled on every public table.
* SEC-03 - a customer cannot rewrite ``profiles.role`` through the API roles.
* SEC-04 - ``anon``/``authenticated`` cannot read or write ``products``.

The tests run as the migration/superuser role (``ADMIN_DATABASE_URL``)
and switch to the real ``anon``/``authenticated`` roles inside
transactions that are always rolled back. Temporary users and rows are
created in the same transaction, so no seeded data is read or modified
and nothing is left behind. The application role's own privileges are
covered by ``test_api_role_privileges.py``.

The module fails (never skips) when the database is unreachable: a
skipped security test would not prove anything.
"""

import json
import os
import uuid

import psycopg
import pytest

ADMIN_DATABASE_URL = os.environ["ADMIN_DATABASE_URL"]

PUBLIC_TABLES = (
    "audit_logs",
    "cart_items",
    "conversations",
    "document_chunks",
    "documents",
    "escalations",
    "feedback",
    "messages",
    "order_cancellations",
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

CLIENT_ROLES = ("anon", "authenticated")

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

# The Phase 3.10 policy names must survive M1 and M4. M4 rewrote the
# five helper-dependent policies in place (same names, admin-only
# qualifiers) when the legacy support_agent role was removed.
LEGACY_STAFF_POLICIES = {
    ("conversations", "conversations_select_owner"),
    ("document_chunks", "document_chunks_select_via_document_access"),
    ("documents", "documents_select_by_visibility"),
    ("messages", "messages_select_via_conversation_access"),
    ("order_items", "order_items_select_via_order_access"),
    ("orders", "orders_select_customer_or_staff"),
    ("tickets", "tickets_select_customer_or_staff"),
}


def _connect():
    return psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5)


@pytest.fixture(scope="module", autouse=True)
def _require_database():
    try:
        with _connect() as conn, conn.cursor() as cursor:
            cursor.execute("select 1")
            cursor.fetchone()
    except Exception as exc:  # noqa: BLE001 - surfaced as a hard failure
        pytest.fail(
            "Security regression tests require the local database at "
            f"{ADMIN_DATABASE_URL}: {exc}. Start the local Supabase stack; "
            "security tests must never skip."
        )


def _insert_temp_user(cursor, user_id: uuid.UUID, role: str) -> uuid.UUID:
    cursor.execute(
        "insert into auth.users (id, email, raw_user_meta_data) "
        "values (%s, %s, '{}'::jsonb)",
        (user_id, f"sec_probe_{user_id}@example.com"),
    )
    if role != "customer":
        cursor.execute(
            "update public.profiles set role = %s where id = %s",
            (role, user_id),
        )
    return user_id


def _act_as(cursor, *, role: str, user_id: uuid.UUID | None = None) -> None:
    # Role names come from the CLIENT_ROLES whitelist only.
    assert role in CLIENT_ROLES
    cursor.execute(f"set local role {role}")
    if user_id is not None:
        cursor.execute(
            "select set_config('request.jwt.claims', %s, true)",
            (json.dumps({"sub": str(user_id), "role": role}),),
        )


def _attempt(*, role, action, setup=(), user_id=None):
    """Run setup + action as a client role, always rolling back.

    Returns ``"denied"`` when PostgreSQL raises insufficient_privilege,
    ``"allowed"`` when every statement succeeded, or an ``error:...``
    marker for an unexpected failure.
    """

    with _connect() as conn:
        cursor = conn.cursor()
        try:
            for sql, params in setup:
                cursor.execute(sql, params)
            _act_as(cursor, role=role, user_id=user_id)
            for sql, params in action:
                cursor.execute(sql, params)
        except psycopg.errors.InsufficientPrivilege:
            return "denied"
        except psycopg.Error as exc:  # noqa: BLE001 - reported as a failure
            return f"error:{type(exc).__name__}"
        finally:
            conn.rollback()
        return "allowed"


# ---------------------------------------------------------------------------
# Effective privilege matrix
# ---------------------------------------------------------------------------


def test_client_roles_have_no_table_privileges():
    with _connect() as conn, conn.cursor() as cursor:
        for table in PUBLIC_TABLES:
            for role in CLIENT_ROLES:
                for privilege in TABLE_PRIVILEGES:
                    cursor.execute(
                        "select has_table_privilege(%s, %s, %s)",
                        (role, f"public.{table}", privilege),
                    )
                    granted = cursor.fetchone()[0]
                    assert granted is False, (
                        f"{role} still holds {privilege} on public.{table}"
                    )


def test_client_roles_have_no_column_privileges():
    with _connect() as conn, conn.cursor() as cursor:
        cursor.execute(
            """
            select grantee, table_name, column_name, privilege_type
            from information_schema.column_privileges
            where table_schema = 'public'
              and grantee in ('anon', 'authenticated')
            """
        )
        assert cursor.fetchall() == []


def test_no_client_default_privileges_from_migration_role():
    # The migration role (postgres) is the role that creates application
    # tables. Platform defaults owned by supabase_admin cannot be altered
    # by postgres and are recorded as a residual risk in the 6.9.2a report.
    with _connect() as conn, conn.cursor() as cursor:
        cursor.execute(
            """
            select d.defaclobjtype, d.defaclacl::text
            from pg_default_acl d
            left join pg_namespace n on n.oid = d.defaclnamespace
            where pg_get_userbyid(d.defaclrole) = 'postgres'
              and n.nspname = 'public'
            """
        )
        rows = cursor.fetchall()
        for objtype, acl in rows:
            assert "anon=" not in acl, (
                f"default privileges for object type {objtype!r} still "
                f"grant to anon: {acl}"
            )
            assert "authenticated=" not in acl, (
                f"default privileges for object type {objtype!r} still "
                f"grant to authenticated: {acl}"
            )


def _acl_items(acl: str) -> list[str]:
    return acl.strip("{}").split(",") if acl else []


def _public_execute(acl: str) -> bool:
    # A PUBLIC entry has no grantee name: "=X/owner" (or "=X*").
    return any(item.startswith("=X") for item in _acl_items(acl))


def test_global_function_default_privileges_revoke_public_execute():
    # Phase 6.9.2b: the global (no IN SCHEMA) default ACL for functions
    # created by postgres is the form that actually removes the built-in
    # PUBLIC EXECUTE. The schema-scoped form is a no-op on this cluster.
    with _connect() as conn, conn.cursor() as cursor:
        cursor.execute(
            """
            select d.defaclacl::text
            from pg_default_acl d
            where pg_get_userbyid(d.defaclrole) = 'postgres'
              and d.defaclnamespace = 0
              and d.defaclobjtype = 'f'
            """
        )
        rows = cursor.fetchall()

    assert rows, "M2 must create a global function default ACL for postgres"

    for (acl,) in rows:
        assert not _public_execute(acl), (
            f"PUBLIC still receives EXECUTE by default: {acl}"
        )
        assert "anon=" not in acl
        assert "authenticated=" not in acl


def test_new_function_created_by_migration_role_has_no_public_execute():
    name = f"m2_default_probe_{uuid.uuid4().hex}"

    with _connect() as conn:
        with conn.transaction(force_rollback=True):
            conn.execute(
                psycopg.sql.SQL(
                    "create function public.{}() returns int "
                    "language sql as 'select 1'"
                ).format(psycopg.sql.Identifier(name))
            )
            acl = conn.execute(
                "select proacl::text from pg_proc where proname = %s",
                (name,),
            ).fetchone()[0]

    assert acl is not None
    assert not _public_execute(acl), f"new function still has PUBLIC EXECUTE: {acl}"
    assert "anon=" not in acl
    assert "authenticated=" not in acl


def test_client_roles_have_no_sequence_privileges():
    with _connect() as conn, conn.cursor() as cursor:
        cursor.execute(
            """
            select c.relname, r.role,
                   has_sequence_privilege(r.role, c.oid, 'USAGE'),
                   has_sequence_privilege(r.role, c.oid, 'SELECT'),
                   has_sequence_privilege(r.role, c.oid, 'UPDATE')
            from pg_class c
            join pg_namespace n on n.oid = c.relnamespace
            cross join (values ('anon'), ('authenticated')) as r(role)
            where n.nspname = 'public' and c.relkind = 'S'
            """
        )
        for name, role, usage, select, update in cursor.fetchall():
            assert not usage and not select and not update, (
                f"{role} still holds privileges on sequence public.{name}"
            )


def test_client_roles_cannot_create_in_public_schema():
    with _connect() as conn, conn.cursor() as cursor:
        for role in CLIENT_ROLES:
            cursor.execute(
                "select has_schema_privilege(%s, 'public', 'CREATE')",
                (role,),
            )
            assert cursor.fetchone()[0] is False, (
                f"{role} can create objects in schema public"
            )


# ---------------------------------------------------------------------------
# RLS and policy inventory
# ---------------------------------------------------------------------------


def test_rls_enabled_on_every_public_table():
    with _connect() as conn, conn.cursor() as cursor:
        cursor.execute(
            """
            select c.relname, c.relrowsecurity
            from pg_class c
            join pg_namespace n on n.oid = c.relnamespace
            where n.nspname = 'public' and c.relkind = 'r'
            order by c.relname
            """
        )
        rows = dict(cursor.fetchall())

    assert set(rows) == set(PUBLIC_TABLES)
    disabled = [table for table, enabled in rows.items() if not enabled]
    assert disabled == [], f"RLS is disabled on: {disabled}"


def test_legacy_staff_policies_preserved():
    with _connect() as conn, conn.cursor() as cursor:
        cursor.execute(
            "select tablename, policyname from pg_policies "
            "where schemaname = 'public'"
        )
        policies = {tuple(row) for row in cursor.fetchall()}

    missing = LEGACY_STAFF_POLICIES - policies
    assert missing == set(), f"M1 removed legacy staff policies: {missing}"


# ---------------------------------------------------------------------------
# Exposed functions
# ---------------------------------------------------------------------------


def test_no_public_function_execute_for_client_roles():
    with _connect() as conn, conn.cursor() as cursor:
        cursor.execute(
            """
            select p.proname, p.oid
            from pg_proc p
            join pg_namespace n on n.oid = p.pronamespace
            where n.nspname = 'public'
            """
        )
        functions = cursor.fetchall()

        for name, oid in functions:
            for role in CLIENT_ROLES:
                cursor.execute(
                    "select has_function_privilege(%s, %s, 'EXECUTE')",
                    (role, oid),
                )
                assert cursor.fetchone()[0] is False, (
                    f"{role} can execute public.{name}()"
                )

        # PUBLIC EXECUTE (grantee 0, or the built-in default when
        # proacl is NULL) would also grant anon.
        cursor.execute(
            """
            select distinct p.proname
            from pg_proc p
            join pg_namespace n on n.oid = p.pronamespace
            cross join lateral aclexplode(
                coalesce(p.proacl, acldefault('f', p.proowner))
            ) a
            where n.nspname = 'public'
              and a.grantee = 0
              and a.privilege_type = 'EXECUTE'
            """
        )
        public_execute = [row[0] for row in cursor.fetchall()]
        assert public_execute == [], (
            f"functions still executable by PUBLIC: {public_execute}"
        )


# ---------------------------------------------------------------------------
# Behavioural probes (SEC-02/03/04)
# ---------------------------------------------------------------------------


def test_authenticated_cannot_read_profiles():
    assert (
        _attempt(
            role="authenticated",
            user_id=uuid.uuid4(),
            action=[("select count(*) from public.profiles", ())],
        )
        == "denied"
    )


def test_authenticated_cannot_escalate_own_role():
    user_id = uuid.uuid4()
    setup = [
        (
            "insert into auth.users (id, email, raw_user_meta_data) "
            "values (%s, %s, '{}'::jsonb)",
            (user_id, f"sec_escalate_{user_id}@example.com"),
        )
    ]
    assert (
        _attempt(
            role="authenticated",
            user_id=user_id,
            setup=setup,
            action=[
                (
                    "update public.profiles set role = 'admin' where id = %s",
                    (user_id,),
                )
            ],
        )
        == "denied"
    )


def test_anon_cannot_read_products():
    assert (
        _attempt(
            role="anon",
            action=[("select count(*) from public.products", ())],
        )
        == "denied"
    )


@pytest.mark.parametrize("role", CLIENT_ROLES)
@pytest.mark.parametrize(
    "action_sql",
    [
        "update public.products set price = price + 1",
        "delete from public.products",
        (
            "insert into public.products (sku, name, price, stock) "
            "values ('SEC-PROBE', 'Probe', 1, 1)"
        ),
    ],
    ids=["update", "delete", "insert"],
)
def test_client_roles_cannot_write_products(role, action_sql):
    assert (
        _attempt(role=role, action=[(action_sql, ())])
        == "denied"
    )


@pytest.mark.parametrize("role", CLIENT_ROLES)
def test_client_roles_cannot_truncate(role):
    # TRUNCATE is transactional; the probe is rolled back unconditionally.
    assert (
        _attempt(role=role, action=[("truncate public.products", ())])
        == "denied"
    )


def test_authenticated_cannot_insert_orders_or_tickets():
    user_id = uuid.uuid4()
    setup = [
        (
            "insert into auth.users (id, email, raw_user_meta_data) "
            "values (%s, %s, '{}'::jsonb)",
            (user_id, f"sec_writes_{user_id}@example.com"),
        )
    ]
    assert (
        _attempt(
            role="authenticated",
            user_id=user_id,
            setup=setup,
            action=[
                (
                    "insert into public.orders (customer_id, total) "
                    "values (%s, 1)",
                    (user_id,),
                )
            ],
        )
        == "denied"
    )
    assert (
        _attempt(
            role="authenticated",
            user_id=user_id,
            setup=setup,
            action=[
                (
                    "insert into public.tickets (customer_id, subject) "
                    "values (%s, 'probe')",
                    (user_id,),
                )
            ],
        )
        == "denied"
    )


# ---------------------------------------------------------------------------
# Policy correctness (temporary grants, always rolled back)
# ---------------------------------------------------------------------------


def test_document_visibility_policy_with_temporary_grant():
    customer_id = uuid.uuid4()
    admin_id = uuid.uuid4()
    public_doc = uuid.uuid4()
    internal_doc = uuid.uuid4()

    with _connect() as conn:
        cursor = conn.cursor()
        try:
            _insert_temp_user(cursor, customer_id, "customer")
            _insert_temp_user(cursor, admin_id, "admin")

            cursor.execute(
                "insert into public.documents "
                "(id, title, storage_path, visibility, status) values "
                "(%s, 'sec public', %s, 'public', 'ready'), "
                "(%s, 'sec internal', %s, 'internal', 'ready')",
                (public_doc, f"sec/{public_doc}", internal_doc, f"sec/{internal_doc}"),
            )
            cursor.execute("grant select on public.documents to authenticated")

            _act_as(cursor, role="authenticated", user_id=customer_id)
            cursor.execute(
                "select id from public.documents where id in (%s, %s)",
                (public_doc, internal_doc),
            )
            assert {row[0] for row in cursor.fetchall()} == {public_doc}

            cursor.execute("reset role")
            _act_as(cursor, role="authenticated", user_id=admin_id)
            cursor.execute(
                "select id from public.documents where id in (%s, %s)",
                (public_doc, internal_doc),
            )
            assert {row[0] for row in cursor.fetchall()} == {
                public_doc,
                internal_doc,
            }
        finally:
            conn.rollback()


def test_profiles_select_own_policy_with_temporary_grant():
    user_a = uuid.uuid4()
    user_b = uuid.uuid4()

    with _connect() as conn:
        cursor = conn.cursor()
        try:
            _insert_temp_user(cursor, user_a, "customer")
            _insert_temp_user(cursor, user_b, "customer")
            cursor.execute("grant select on public.profiles to authenticated")

            _act_as(cursor, role="authenticated", user_id=user_a)
            cursor.execute("select id from public.profiles")
            assert {row[0] for row in cursor.fetchall()} == {user_a}
        finally:
            conn.rollback()


def test_products_select_authenticated_policy_with_temporary_grant():
    product_id = uuid.uuid4()
    user_id = uuid.uuid4()

    with _connect() as conn:
        cursor = conn.cursor()
        try:
            _insert_temp_user(cursor, user_id, "customer")
            cursor.execute(
                "insert into public.products (id, sku, name, price, stock) "
                "values (%s, %s, 'Sec Probe', 1, 1)",
                (product_id, f"SEC-{product_id}"),
            )
            cursor.execute(
                "grant select on public.products to authenticated, anon"
            )

            _act_as(cursor, role="authenticated", user_id=user_id)
            cursor.execute(
                "select id from public.products where id = %s", (product_id,)
            )
            assert [row[0] for row in cursor.fetchall()] == [product_id]

            cursor.execute("reset role")
            _act_as(cursor, role="anon")
            cursor.execute(
                "select id from public.products where id = %s", (product_id,)
            )
            assert cursor.fetchall() == []
        finally:
            conn.rollback()

