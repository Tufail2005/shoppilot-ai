"""Phase 6.9.3 migration rehearsal on throwaway databases.

Replays the real files in ``supabase/migrations`` against databases
created from ``template0`` on the local cluster, then checks the
post-conditions. The development database is never touched.

Cluster-global accounting
-------------------------
``anon``, ``authenticated``, ``service_role`` and ``shoppilot_api`` are
cluster roles shared with the development stack. This harness never
creates or drops them, and asserts their attributes are identical
before and after a replay, so a rehearsal cannot silently change the
running stack. ``shoppilot_api`` must already exist (M2 is applied to
the local stack); the harness fails loudly instead of provisioning it.
Default ACLs changed by M2 are database-local, so the replay only
affects the throwaway database.

Each migration file opens and commits its own transaction: the local
CLI applies a file without adding one (verified with a disposable stack;
`LOCK TABLE` fails otherwise). ``test_m4_rolls_back_atomically`` injects
a failure inside M4's transaction and proves nothing survives it.
"""

import json
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from psycopg import sql

from tests.conftest import ADMIN_DATABASE_URL

MIGRATIONS_DIR = Path(__file__).resolve().parents[3] / "supabase" / "migrations"
SEED_PATH = Path(__file__).resolve().parents[3] / "supabase" / "seed.sql"

M3 = "20261125110000_phase_6_9_3_m3_audit_actor_identity.sql"
M4 = "20261125120000_phase_6_9_3_m4_remove_legacy_support_agent.sql"

LEGACY_POLICIES = (
    ("public.orders", "orders_select_customer_or_staff"),
    ("public.tickets", "tickets_select_customer_or_staff"),
    ("public.documents", "documents_select_by_visibility"),
    ("public.order_items", "order_items_select_via_order_access"),
    ("public.document_chunks", "document_chunks_select_via_document_access"),
)

CLUSTER_ROLES = ("anon", "authenticated", "service_role", "shoppilot_api")


def _migration_names() -> list[str]:
    return sorted(path.name for path in MIGRATIONS_DIR.glob("*.sql"))


def _names_through(last: str) -> list[str]:
    names = _migration_names()
    return names[: names.index(last) + 1]


def _scratch_dsn(name: str) -> str:
    parts = urlsplit(ADMIN_DATABASE_URL)
    return urlunsplit(parts._replace(path=f"/{name}"))


def _connect(dsn: str) -> psycopg.Connection:
    return psycopg.connect(dsn, autocommit=True, connect_timeout=10)


@contextmanager
def _scratch_database():
    name = f"shoppilot_p693_{uuid.uuid4().hex[:12]}"

    with _connect(ADMIN_DATABASE_URL) as admin:
        admin.execute(
            sql.SQL("create database {} template template0").format(
                sql.Identifier(name)
            )
        )

    try:
        yield _scratch_dsn(name)
    finally:
        with _connect(ADMIN_DATABASE_URL) as admin:
            admin.execute(
                sql.SQL("drop database if exists {} with (force)").format(
                    sql.Identifier(name)
                )
            )


def _bootstrap(conn: psycopg.Connection) -> None:
    """Minimal Supabase surface the migrations reference."""

    conn.execute("create schema extensions")
    conn.execute("create extension vector with schema extensions")
    conn.execute(
        """
        create schema auth;

        create table auth.users (
            id uuid primary key,
            email text,
            banned_until timestamptz,
            deleted_at timestamptz,
            raw_user_meta_data jsonb not null default '{}'::jsonb
        );

        create function auth.uid()
        returns uuid
        language sql
        stable
        as $$
            select nullif(
                coalesce(
                    current_setting('request.jwt.claim.sub', true),
                    current_setting('request.jwt.claims', true)::jsonb ->> 'sub'
                ),
                ''
            )::uuid
        $$;
        """
    )


def _assert_cluster_roles_exist() -> None:
    with _connect(ADMIN_DATABASE_URL) as conn:
        found = {
            row[0]
            for row in conn.execute(
                "select rolname from pg_roles where rolname = any(%s)",
                (list(CLUSTER_ROLES),),
            )
        }

    missing = sorted(set(CLUSTER_ROLES) - found)
    if missing:
        pytest.fail(
            "Local cluster roles are missing: "
            f"{missing}. Apply Phase 6.9.2b on the local stack "
            "(`npx --yes supabase migration up --local`) before running "
            "the migration rehearsal."
        )


def _role_snapshot() -> list[tuple]:
    with _connect(ADMIN_DATABASE_URL) as conn:
        return conn.execute(
            """
            select rolname, rolcanlogin, rolinherit, rolbypassrls,
                   rolconfig, rolsuper, rolcreatedb, rolcreaterole
            from pg_roles
            where rolname = any(%s)
            order by rolname
            """,
            (list(CLUSTER_ROLES),),
        ).fetchall()


def _apply(conn: psycopg.Connection, names: list[str]) -> None:
    for name in names:
        text = (MIGRATIONS_DIR / name).read_text(encoding="utf-8")
        conn.execute(text)


def _apply_seed(conn: psycopg.Connection) -> None:
    # seed.sql manages its own transaction for the ticket writes.
    conn.execute(SEED_PATH.read_text(encoding="utf-8"))


def _seed_admin_only(conn: psycopg.Connection) -> None:
    """Minimal fixture for pre-6.9.5 databases.

    The current seed writes the 6.9.5 assignment columns, so it cannot
    run before that migration. This test only needs a real admin profile.
    """

    admin_id = "4447a78a-8b83-4982-8e1e-18f894115645"
    conn.execute(
        "insert into auth.users (id, email, raw_user_meta_data) "
        "values (%s, %s, %s)",
        (admin_id, "admintest@gmail.com", '{"full_name": "Admin Test"}'),
    )
    conn.execute(
        "update public.profiles set role = 'admin' where id = %s",
        (admin_id,),
    )


def _enum_labels(conn: psycopg.Connection, type_name: str) -> list[str]:
    return [
        row[0]
        for row in conn.execute(
            """
            select e.enumlabel
            from pg_enum e
            join pg_type t on t.oid = e.enumtypid
            join pg_namespace n on n.oid = t.typnamespace
            where n.nspname = 'public' and t.typname = %s
            order by e.enumsortorder
            """,
            (type_name,),
        )
    ]


def _policy_expression(
    conn: psycopg.Connection, table: str, policy: str
) -> str:
    row = conn.execute(
        """
        select pg_get_expr(p.polqual, p.polrelid)
        from pg_policy p
        join pg_class c on c.oid = p.polrelid
        join pg_namespace n on n.oid = c.relnamespace
        where n.nspname = %s and c.relname = %s and p.polname = %s
        """,
        (table.split(".")[0], table.split(".")[1], policy),
    ).fetchone()
    assert row is not None, f"policy {table}.{policy} is missing"
    return row[0]


def _assert_admin_policies(conn: psycopg.Connection) -> None:
    for table, policy in LEGACY_POLICIES:
        expression = _policy_expression(conn, table, policy)
        assert "is_admin" in expression, (table, policy, expression)
        assert "is_support_agent_or_admin" not in expression, (
            table,
            policy,
            expression,
        )


def _assert_no_legacy_role(conn: psycopg.Connection) -> None:
    labels = _enum_labels(conn, "user_role")
    assert labels == ["customer", "admin"]
    assert conn.execute(
        "select count(*) from public.profiles "
        "where role::text not in ('customer', 'admin')"
    ).fetchone()[0] == 0
    assert conn.execute(
        "select to_regprocedure("
        "'private.is_support_agent_or_admin()')"
    ).fetchone()[0] is None
    assert conn.execute(
        "select to_regprocedure('private.is_admin()')"
    ).fetchone()[0] is not None


def _signup_function_row(conn: psycopg.Connection) -> tuple:
    return conn.execute(
        """
        select pg_get_userbyid(p.proowner), p.prosecdef, p.proconfig
        from pg_proc p
        join pg_namespace n on n.oid = p.pronamespace
        where n.nspname = 'public' and p.proname = 'handle_new_user'
        """
    ).fetchone()


def _public_can_execute(conn: psycopg.Connection, signature: str) -> bool:
    return conn.execute(
        """
        select exists (
            select 1
            from pg_proc p
            cross join lateral aclexplode(
                coalesce(p.proacl, acldefault('f', p.proowner))
            ) acl
            where p.oid = %s::regprocedure
              and acl.grantee = 0
              and acl.privilege_type = 'EXECUTE'
        )
        """,
        (signature,),
    ).fetchone()[0]


def test_fresh_database_replays_migrations_and_seed():
    _assert_cluster_roles_exist()
    roles_before = _role_snapshot()

    with _scratch_database() as dsn, _connect(dsn) as conn:
        _bootstrap(conn)
        _apply(conn, _migration_names())
        _apply_seed(conn)

        _assert_no_legacy_role(conn)
        _assert_admin_policies(conn)

        # Actor model: historical/unknown identity is `legacy`; AI and
        # system actors need no human profile.
        assert _enum_labels(conn, "actor_type") == [
            "customer",
            "admin",
            "ai",
            "system",
            "legacy",
        ]
        assert conn.execute(
            "select attnotnull from pg_attribute "
            "where attrelid = 'public.audit_logs'::regclass "
            "and attname = 'actor_type'"
        ).fetchone()[0] is True
        assert conn.execute("select count(*) from public.audit_logs").fetchone()[0] == 0

        # Phase 6.9.8: the backend writes audit rows and never reads them.
        assert conn.execute(
            "select has_table_privilege('shoppilot_api', "
            "'public.audit_logs', 'INSERT')"
        ).fetchone()[0] is True
        for privilege in ("SELECT", "UPDATE", "DELETE"):
            assert conn.execute(
                "select has_table_privilege('shoppilot_api', "
                "'public.audit_logs', %s)",
                (privilege,),
            ).fetchone()[0] is False
        # Client roles still have no audit access at all.
        for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
            assert conn.execute(
                "select has_table_privilege('authenticated', "
                "'public.audit_logs', %s)",
                (privilege,),
            ).fetchone()[0] is False

        # Signup trigger still creates a customer profile.
        conn.execute(
            "insert into auth.users (id, email, raw_user_meta_data) "
            "values (%s, %s, %s)",
            (
                "00000000-0000-0000-0000-0000000000f1",
                "rehearsal-signup@local.test",
                '{"full_name": "Rehearsal Signup"}',
            ),
        )
        assert conn.execute(
            "select role::text, full_name from public.profiles "
            "where id = '00000000-0000-0000-0000-0000000000f1'"
        ).fetchone() == ("customer", "Rehearsal Signup")

        # The column default is a customer, expressed against the
        # renamed enum.
        assert conn.execute(
            "select column_default from information_schema.columns "
            "where table_schema = 'public' and table_name = 'profiles' "
            "and column_name = 'role'"
        ).fetchone()[0] == "'customer'::user_role"

        # The signup function keeps its owner, SECURITY DEFINER, empty
        # search_path and restricted execution ACL.
        owner, secdef, config = _signup_function_row(conn)
        assert owner == "postgres"
        assert secdef is True
        assert config is not None and len(config) == 1
        assert config[0].replace('"', "") == "search_path="
        assert _public_can_execute(conn, "public.handle_new_user()") is False
        for role in ("anon", "authenticated"):
            assert conn.execute(
                "select has_function_privilege("
                "%s, 'public.handle_new_user()', 'EXECUTE')",
                (role,),
            ).fetchone()[0] is False

        # The legacy value is gone, not just unused.
        with pytest.raises(psycopg.errors.InvalidTextRepresentation):
            with conn.transaction():
                conn.execute("select 'support_agent'::public.user_role")

    assert _role_snapshot() == roles_before, (
        "the rehearsal changed cluster-global role attributes"
    )


def test_existing_database_with_legacy_accounts_demotes_and_audits():
    _assert_cluster_roles_exist()
    roles_before = _role_snapshot()

    legacy_id = "00000000-0000-0000-0000-0000000000a1"
    admin_id = "4447a78a-8b83-4982-8e1e-18f894115645"

    with _scratch_database() as dsn, _connect(dsn) as conn:
        _bootstrap(conn)
        _apply(conn, _names_through("20261125100000_phase_6_9_2b_backend_api_role.sql"))
        _seed_admin_only(conn)

        conn.execute(
            "insert into auth.users (id, email, raw_user_meta_data) "
            "values (%s, %s, %s)",
            (legacy_id, "legacy-rehearsal@local.test", '{"full_name": "Legacy"}'),
        )
        conn.execute(
            "update public.profiles set role = 'support_agent' "
            "where id = %s",
            (legacy_id,),
        )
        conn.execute(
            "insert into public.audit_logs (actor_id, action, resource) "
            "values (%s, 'pre_m3.action', 'public.profiles')",
            (legacy_id,),
        )
        conn.execute(
            "insert into public.tickets (customer_id, subject, assigned_to) "
            "values (%s, 'legacy assignment', %s)",
            (legacy_id, legacy_id),
        )

        # Pre-M3 history has no actor class.
        assert conn.execute(
            "select count(*) from information_schema.columns "
            "where table_schema = 'public' and table_name = 'audit_logs' "
            "and column_name = 'actor_type'"
        ).fetchone()[0] == 0

        _apply(conn, [M3])

        assert conn.execute(
            "select actor_type::text from public.audit_logs "
            "where action = 'pre_m3.action'"
        ).fetchone()[0] == "legacy"

        _apply(conn, [M4])

        _assert_no_legacy_role(conn)
        _assert_admin_policies(conn)

        # Every legacy account is demoted to customer, never admin.
        assert conn.execute(
            "select role::text from public.profiles where id = %s",
            (legacy_id,),
        ).fetchone()[0] == "customer"
        assert conn.execute(
            "select role::text from public.profiles where id = %s",
            (admin_id,),
        ).fetchone()[0] == "admin"

        # One system audit event per demotion, with no human actor.
        rows = conn.execute(
            """
            select actor_id, actor_type::text, action,
                   metadata ->> 'profile_id',
                   metadata ->> 'previous_role',
                   metadata ->> 'new_role'
            from public.audit_logs
            where action = 'role.demoted_legacy_support_agent'
            """
        ).fetchall()
        assert rows == [
            (None, "system", "role.demoted_legacy_support_agent", legacy_id,
             "support_agent", "customer")
        ]

        # Ticket assignment rows are preserved untouched.
        assert conn.execute(
            "select assigned_to, customer_id from public.tickets "
            "where subject = 'legacy assignment'"
        ).fetchone() == (uuid.UUID(legacy_id), uuid.UUID(legacy_id))

        # The demoted account is an ordinary customer for RLS: it cannot
        # see internal documents, while an admin still can.
        conn.execute(
            "insert into public.documents (id, title, storage_path, visibility) "
            "values ('00000000-0000-0000-0000-0000000000d1', "
            "'Internal Handbook', 'rehearsal/internal.pdf', 'internal')"
        )

        with conn.transaction(force_rollback=True):
            conn.execute(
                "grant select on public.documents to authenticated"
            )
            conn.execute("set local role authenticated")
            conn.execute(
                "select set_config('request.jwt.claims', %s, true)",
                (json.dumps({"sub": legacy_id, "role": "authenticated"}),),
            )
            assert conn.execute(
                "select count(*) from public.documents "
                "where visibility = 'internal'"
            ).fetchone()[0] == 0

        with conn.transaction(force_rollback=True):
            conn.execute(
                "grant select on public.documents to authenticated"
            )
            conn.execute("set local role authenticated")
            conn.execute(
                "select set_config('request.jwt.claims', %s, true)",
                (json.dumps({"sub": admin_id, "role": "authenticated"}),),
            )
            assert conn.execute(
                "select count(*) from public.documents "
                "where visibility = 'internal'"
            ).fetchone()[0] == 1

    assert _role_snapshot() == roles_before


def test_m4_rolls_back_atomically():
    """M4 must be all-or-nothing before it touches the dev database."""

    _assert_cluster_roles_exist()

    legacy_id = "00000000-0000-0000-0000-0000000000a2"

    with _scratch_database() as dsn, _connect(dsn) as conn:
        _bootstrap(conn)
        _apply(conn, _names_through(M3))

        conn.execute(
            "insert into auth.users (id, email, raw_user_meta_data) "
            "values (%s, %s, %s)",
            (legacy_id, "atomicity@local.test", '{"full_name": "Atomicity"}'),
        )
        conn.execute(
            "update public.profiles set role = 'support_agent' "
            "where id = %s",
            (legacy_id,),
        )

        m4_sql = (MIGRATIONS_DIR / M4).read_text(encoding="utf-8")

        # Fail inside M4's own transaction, before its final COMMIT.
        assert m4_sql.rstrip().endswith("commit;")
        broken_sql = m4_sql.rstrip()[: -len("commit;")] + "select 1/0;\ncommit;"

        with pytest.raises(psycopg.errors.DivisionByZero):
            conn.execute(broken_sql)

        # PostgreSQL leaves the session in an aborted transaction; end it.
        conn.execute("rollback")

        # Nothing from the failed transaction may survive.
        assert conn.execute(
            "select role::text from public.profiles where id = %s",
            (legacy_id,),
        ).fetchone()[0] == "support_agent"
        assert _enum_labels(conn, "user_role") == [
            "customer",
            "support_agent",
            "admin",
        ]
        assert conn.execute(
            "select to_regprocedure("
            "'private.is_support_agent_or_admin()')"
        ).fetchone()[0] is not None
        assert conn.execute(
            "select to_regprocedure('private.is_admin()')"
        ).fetchone()[0] is None
        assert conn.execute(
            "select count(*) from public.audit_logs "
            "where action = 'role.demoted_legacy_support_agent'"
        ).fetchone()[0] == 0

        # Replaying it for real then succeeds on the same database.
        _apply(conn, [M4])
        _assert_no_legacy_role(conn)
        _assert_admin_policies(conn)


def test_dev_database_has_no_legacy_role_left():
    """Post-state of the development database after applying M3 and M4."""

    with _connect(ADMIN_DATABASE_URL) as conn:
        if conn.execute(
            "select exists (select 1 from information_schema.columns "
            "where table_schema = 'public' and table_name = 'audit_logs' "
            "and column_name = 'actor_type')"
        ).fetchone()[0] is False:
            pytest.fail(
                "Phase 6.9.3 migrations are not applied to the local "
                "database. Run `npx --yes supabase migration up --local`."
            )

        _assert_no_legacy_role(conn)
        _assert_admin_policies(conn)

        applied = {
            row[0]
            for row in conn.execute(
                "select version from supabase_migrations.schema_migrations"
            )
        }
        assert "20261125110000" in applied
        assert "20261125120000" in applied
