"""Phase 6.9.5 migration rehearsal on throwaway databases.

Replays the real files in ``supabase/migrations`` against databases
created from ``template0`` on the local cluster. The development
database is never touched by these tests.

Covered:

* fresh replay + seed: one assignment model, AI default, seed does not
  rewrite existing ticket state,
* existing-database backfill: valid admin assignments preserved,
  everything else migrated to AI, ids/ownership/data unchanged,
* atomicity: a failure before ``COMMIT`` leaves both legacy columns and
  every original row value intact and creates no new enum/columns.
"""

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

M2 = "20261125100000_phase_6_9_2b_backend_api_role.sql"
M3 = "20261125110000_phase_6_9_3_m3_audit_actor_identity.sql"
M4 = "20261125120000_phase_6_9_3_m4_remove_legacy_support_agent.sql"
M5 = "20261125130000_phase_6_9_5_ticket_assignment.sql"

CLUSTER_ROLES = ("anon", "authenticated", "service_role", "shoppilot_api")

ADMIN_A = "4447a78a-8b83-4982-8e1e-18f894115645"
ADMIN_B = "00000000-0000-0000-0000-0000000000b2"
CUSTOMER_A = "00000000-0000-0000-0000-0000000000c2"
CUSTOMER_B = "00000000-0000-0000-0000-0000000000c3"
DEMOTED = "00000000-0000-0000-0000-0000000000d2"
ORPHAN = "00000000-0000-0000-0000-0000000000e2"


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
    name = f"shoppilot_p695_{uuid.uuid4().hex[:12]}"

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


def _apply(conn: psycopg.Connection, names: list[str]) -> None:
    for name in names:
        conn.execute((MIGRATIONS_DIR / name).read_text(encoding="utf-8"))


def _apply_seed(conn: psycopg.Connection) -> None:
    conn.execute(SEED_PATH.read_text(encoding="utf-8"))


def _apply_seed_tickets(conn: psycopg.Connection) -> None:
    """Run only the seed's ticket statement (the rest is not idempotent)."""

    text = SEED_PATH.read_text(encoding="utf-8")
    start = text.index("INSERT INTO public.tickets (")
    end = text.index("ON CONFLICT (id) DO NOTHING;", start)
    conn.execute(text[start : end + len("ON CONFLICT (id) DO NOTHING;")])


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


def _columns(conn: psycopg.Connection, table: str) -> dict[str, tuple]:
    return {
        row[0]: row
        for row in conn.execute(
            """
            select column_name, is_nullable, column_default, udt_name
            from information_schema.columns
            where table_schema = 'public' and table_name = %s
            """,
            (table,),
        )
    }


def _constraints(conn: psycopg.Connection, table: str) -> dict[str, str]:
    return {
        row[0]: row[1]
        for row in conn.execute(
            """
            select conname, pg_get_constraintdef(oid)
            from pg_constraint
            where conrelid = %s::regclass
            """,
            (f"public.{table}",),
        )
    }


def _triggers(conn: psycopg.Connection, table: str) -> dict[str, str]:
    return {
        row[0]: row[1]
        for row in conn.execute(
            """
            select tgname, pg_get_triggerdef(oid)
            from pg_trigger
            where tgrelid = %s::regclass and not tgisinternal
            """,
            (f"public.{table}",),
        )
    }


def _ticket_rows(conn: psycopg.Connection) -> dict[str, tuple]:
    columns = (
        "id, customer_id, order_id, subject, description, status::text, "
        "priority::text, created_at, updated_at"
    )
    return {
        str(row[0]): row
        for row in conn.execute(
            f"select {columns} from public.tickets order by id"
        )
    }


def _create_user(
    conn: psycopg.Connection, user_id: str, *, role: str | None = None
) -> None:
    conn.execute(
        "insert into auth.users (id, email, raw_user_meta_data) "
        "values (%s, %s, %s)",
        (user_id, f"p695_{user_id}@local.test", '{"full_name": "P695"}'),
    )
    if role is not None and role != "customer":
        conn.execute(
            "update public.profiles set role = %s where id = %s",
            (role, user_id),
        )


def _assert_single_assignment_model(conn: psycopg.Connection) -> None:
    assert _enum_labels(conn, "ticket_assignee_type") == ["ai", "admin"]

    columns = _columns(conn, "tickets")
    assert "assigned_to" not in columns
    assert "assigned_agent_id" not in columns
    assert columns["assigned_to_type"][1] == "NO"
    assert "'ai'::ticket_assignee_type" in columns["assigned_to_type"][2]
    assert columns["assigned_admin_id"][1] == "YES"

    constraints = _constraints(conn, "tickets")
    assert "tickets_assigned_admin_id_fkey" in constraints
    assert "ON DELETE RESTRICT" in constraints["tickets_assigned_admin_id_fkey"]
    assert "tickets_assignment_consistency" in constraints

    assert "tickets_require_admin_assignee" in _triggers(conn, "tickets")
    assert (
        "profiles_prevent_assigned_admin_demotion"
        in _triggers(conn, "profiles")
    )

    assert conn.execute(
        "select to_regprocedure('private.enforce_ticket_admin_assignee()')"
    ).fetchone()[0] is not None
    assert conn.execute(
        "select to_regprocedure('private.prevent_assigned_admin_demotion()')"
    ).fetchone()[0] is not None


def _assert_all_tickets_ai(conn: psycopg.Connection) -> None:
    assert conn.execute(
        "select count(*) from public.tickets where assigned_to_type = 'ai' "
        "and assigned_admin_id is null"
    ).fetchone()[0] == conn.execute(
        "select count(*) from public.tickets"
    ).fetchone()[0]


def test_fresh_database_replays_and_seeds_ai_assignments():
    _assert_cluster_roles_exist()

    with _scratch_database() as dsn, _connect(dsn) as conn:
        _bootstrap(conn)
        _apply(conn, _migration_names())
        _apply_seed(conn)

        _assert_single_assignment_model(conn)
        _assert_all_tickets_ai(conn)

        seeded = conn.execute(
            "select count(*) from public.tickets where id::text like "
            "'30000000-%'"
        ).fetchone()[0]
        assert seeded == 8

        # Re-running the seed ticket statement must not reset a live
        # admin assignment or ticket status.
        ticket_id = "30000000-0000-0000-0000-000000000001"
        conn.execute(
            "update public.tickets set assigned_to_type = 'admin', "
            "assigned_admin_id = %s, status = 'closed' where id = %s",
            (ADMIN_A, ticket_id),
        )
        _apply_seed_tickets(conn)

        assert conn.execute(
            "select assigned_to_type::text, assigned_admin_id, status::text "
            "from public.tickets where id = %s",
            (ticket_id,),
        ).fetchone() == ("admin", uuid.UUID(ADMIN_A), "closed")


def test_existing_database_backfills_legacy_assignments():
    _assert_cluster_roles_exist()

    with _scratch_database() as dsn, _connect(dsn) as conn:
        _bootstrap(conn)
        _apply(conn, _names_through(M2))
        _create_user(conn, ADMIN_A, role="admin")
        _create_user(conn, ADMIN_B, role="admin")
        _create_user(conn, CUSTOMER_A)
        _create_user(conn, CUSTOMER_B)
        _create_user(conn, DEMOTED, role="support_agent")
        _create_user(conn, ORPHAN)
        conn.execute("delete from public.profiles where id = %s", (ORPHAN,))

        fixtures = {
            "assigned_to_admin": (ADMIN_A, None),
            "assigned_to_customer": (CUSTOMER_A, None),
            "assigned_agent_admin": (None, ADMIN_B),
            "assigned_agent_customer": (None, CUSTOMER_B),
            "both_admin_precedence": (ADMIN_A, ADMIN_B),
            "customer_then_admin": (CUSTOMER_A, ADMIN_B),
            "unassigned": (None, None),
            "demoted_agent": (DEMOTED, None),
            "orphan_auth_user": (None, ORPHAN),
        }

        ids: dict[str, str] = {}
        for name, (assigned_to, assigned_agent_id) in fixtures.items():
            row = conn.execute(
                "insert into public.tickets "
                "(customer_id, subject, description, assigned_to, "
                "assigned_agent_id) "
                "values (%s, %s, %s, %s, %s) returning id",
                (
                    CUSTOMER_A,
                    f"legacy {name}",
                    f"description {name}",
                    assigned_to,
                    assigned_agent_id,
                ),
            ).fetchone()
            ids[name] = str(row[0])

        before = _ticket_rows(conn)

        _apply(conn, [M3, M4, M5])

        _assert_single_assignment_model(conn)

        expected = {
            "assigned_to_admin": ("admin", ADMIN_A),
            "assigned_to_customer": ("ai", None),
            "assigned_agent_admin": ("admin", ADMIN_B),
            "assigned_agent_customer": ("ai", None),
            "both_admin_precedence": ("admin", ADMIN_A),
            "customer_then_admin": ("admin", ADMIN_B),
            "unassigned": ("ai", None),
            "demoted_agent": ("ai", None),
            "orphan_auth_user": ("ai", None),
        }

        for name, (assignee_type, admin_id) in expected.items():
            row = conn.execute(
                "select assigned_to_type::text, assigned_admin_id "
                "from public.tickets where id = %s",
                (ids[name],),
            ).fetchone()
            assert row == (
                assignee_type,
                uuid.UUID(admin_id) if admin_id else None,
            ), name

        # Nothing except the assignment model changed.
        assert _ticket_rows(conn) == before

        # A demoted administrator cannot keep an assignment.
        with pytest.raises(psycopg.errors.CheckViolation):
            with conn.transaction():
                conn.execute(
                    "update public.profiles set role = 'customer' where id = %s",
                    (ADMIN_A,),
                )

        # Once reassigned, the demotion is allowed.
        conn.execute(
            "update public.tickets set assigned_to_type = 'ai', "
            "assigned_admin_id = null where assigned_admin_id = %s",
            (ADMIN_A,),
        )
        conn.execute(
            "update public.profiles set role = 'customer' where id = %s",
            (ADMIN_A,),
        )


def test_migration_rolls_back_atomically():
    _assert_cluster_roles_exist()

    with _scratch_database() as dsn, _connect(dsn) as conn:
        _bootstrap(conn)
        _apply(conn, _names_through(M4))
        _create_user(conn, ADMIN_A, role="admin")
        _create_user(conn, CUSTOMER_A)

        conn.execute(
            "insert into public.tickets "
            "(customer_id, subject, assigned_to, assigned_agent_id) "
            "values (%s, 'atomic admin', %s, null)",
            (CUSTOMER_A, ADMIN_A),
        )
        conn.execute(
            "insert into public.tickets "
            "(customer_id, subject, assigned_to, assigned_agent_id) "
            "values (%s, 'atomic customer', null, %s)",
            (CUSTOMER_A, CUSTOMER_A),
        )
        before = _ticket_rows(conn)
        legacy_before = conn.execute(
            "select id, assigned_to, assigned_agent_id from public.tickets "
            "order by id"
        ).fetchall()

        m5_sql = (MIGRATIONS_DIR / M5).read_text(encoding="utf-8")
        assert m5_sql.rstrip().endswith("commit;")
        broken_sql = m5_sql.rstrip()[: -len("commit;")] + "select 1/0;\ncommit;"

        with pytest.raises(psycopg.errors.DivisionByZero):
            conn.execute(broken_sql)

        conn.execute("rollback")

        # The failed transaction left the legacy schema and data intact.
        assert conn.execute(
            "select to_regtype('public.ticket_assignee_type')"
        ).fetchone()[0] is None
        columns = _columns(conn, "tickets")
        assert "assigned_to" in columns
        assert "assigned_agent_id" in columns
        assert "assigned_to_type" not in columns
        assert "assigned_admin_id" not in columns
        assert _ticket_rows(conn) == before
        assert conn.execute(
            "select id, assigned_to, assigned_agent_id from public.tickets "
            "order by id"
        ).fetchall() == legacy_before
        assert conn.execute(
            "select to_regprocedure('private.enforce_ticket_admin_assignee()')"
        ).fetchone()[0] is None
        assert conn.execute(
            "select to_regprocedure('private.prevent_assigned_admin_demotion()')"
        ).fetchone()[0] is None

        # The real migration then applies cleanly.
        _apply(conn, [M5])
        _assert_single_assignment_model(conn)


def test_dev_database_has_the_single_assignment_model():
    """Post-state of the development database after applying M5."""

    with _connect(ADMIN_DATABASE_URL) as conn:
        columns = _columns(conn, "tickets")
        if "assigned_to" in columns:
            pytest.fail(
                "Phase 6.9.5 is not applied to the local database. Run "
                "`npx --yes supabase migration up --local`."
            )

        _assert_single_assignment_model(conn)
        _assert_all_tickets_ai(conn)

        applied = {
            row[0]
            for row in conn.execute(
                "select version from supabase_migrations.schema_migrations"
            )
        }
        assert "20261125130000" in applied
