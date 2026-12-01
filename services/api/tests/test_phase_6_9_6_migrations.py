"""Phase 6.9.6-6.9.8 migration rehearsal on throwaway databases.

Replays the real files in ``supabase/migrations`` against databases
created from ``template0``. The development database is never modified
by these tests.

Covered:

* M6a commits the ``escalated`` value before M6b references it (and the
  PostgreSQL restriction that forces the split),
* fresh replay: lifecycle triggers, ``ticket_messages``, the audit
  writer grant and the seed all converge,
* existing-database upgrade: every ticket row and legacy audit row is
  preserved byte for byte,
* atomicity: a failure before ``COMMIT`` in M6b/M7/M8 leaves no partial
  object, grant or constraint behind,
* cluster-global roles and the default function ACL still hold,
* the development database's post-state.
"""

import uuid

import psycopg
import pytest

from tests.conftest import ADMIN_DATABASE_URL
from tests.test_phase_6_9_5_migrations import (
    ADMIN_A,
    CUSTOMER_A,
    M5,
    MIGRATIONS_DIR,
    _apply,
    _apply_seed,
    _assert_cluster_roles_exist,
    _bootstrap,
    _connect,
    _constraints,
    _create_user,
    _enum_labels,
    _migration_names,
    _names_through,
    _scratch_database,
    _triggers,
)

M6A = "20261126090000_phase_6_9_6a_ticket_status_escalated.sql"
M6B = "20261126091000_phase_6_9_6b_ticket_lifecycle.sql"
M7 = "20261126092000_phase_6_9_7_ticket_messages.sql"
M8 = "20261126093000_phase_6_9_8_audit_writer_privileges.sql"

NEW_MIGRATIONS = [M6A, M6B, M7, M8]

APP_ROLE = "shoppilot_api"


def _sql(name: str) -> str:
    return (MIGRATIONS_DIR / name).read_text(encoding="utf-8")


def _broken(name: str) -> str:
    text = _sql(name)
    assert text.rstrip().endswith("commit;")
    return text.rstrip()[: -len("commit;")] + "select 1/0;\ncommit;"


def _granted(conn: psycopg.Connection, table: str, privilege: str) -> bool:
    return conn.execute(
        "select has_table_privilege(%s, %s, %s)",
        (APP_ROLE, f"public.{table}", privilege),
    ).fetchone()[0]


def _snapshot(conn: psycopg.Connection) -> list[tuple]:
    return conn.execute(
        "select id, customer_id, order_id, subject, description, "
        "status::text, priority::text, assigned_to_type::text, "
        "assigned_admin_id, created_at, updated_at "
        "from public.tickets order by id"
    ).fetchall()


def _assert_lifecycle_model(conn: psycopg.Connection) -> None:
    assert _enum_labels(conn, "ticket_status") == [
        "open",
        "in_progress",
        "waiting_customer",
        "escalated",
        "resolved",
        "closed",
    ]

    triggers = _triggers(conn, "tickets")
    assert "tickets_set_updated_at" in triggers
    assert "tickets_enforce_status_transition" in triggers

    for function in (
        "private.set_ticket_updated_at()",
        "private.enforce_ticket_status_transition()",
    ):
        assert conn.execute(
            "select to_regprocedure(%s)", (function,)
        ).fetchone()[0] is not None

    # Trigger functions are not callable by client roles.
    for role in ("anon", "authenticated"):
        assert not conn.execute(
            "select has_function_privilege(%s, "
            "'private.set_ticket_updated_at()', 'EXECUTE')",
            (role,),
        ).fetchone()[0]
        assert not conn.execute(
            "select has_function_privilege(%s, "
            "'private.enforce_ticket_status_transition()', 'EXECUTE')",
            (role,),
        ).fetchone()[0]


def _assert_messages_model(conn: psycopg.Connection) -> None:
    assert conn.execute(
        "select to_regclass('public.ticket_messages')"
    ).fetchone()[0] is not None
    assert _enum_labels(conn, "ticket_message_sender") == [
        "customer",
        "ai",
        "admin",
    ]

    columns = {
        row[0]: row
        for row in conn.execute(
            "select column_name, is_nullable, column_default "
            "from information_schema.columns "
            "where table_schema = 'public' and table_name = 'ticket_messages'"
        )
    }
    expected_columns = {
        "id",
        "ticket_id",
        "sender_type",
        "sender_id",
        "content",
        "is_internal",
        "created_at",
    }
    if conn.execute("select to_regclass('shoppilot_ticket.jobs')").fetchone()[0] is not None:
        expected_columns |= {"ai_job_id", "clarification_kind", "client_message_id", "in_reply_to_message_id",
                             "reply_digest", "confirms_whole_refund", "confirmed_order_id", "citations"}
    assert set(columns) == expected_columns
    assert columns["ticket_id"][1] == "NO"
    assert columns["sender_id"][1] == "YES"

    constraints = _constraints(conn, "ticket_messages")
    assert "ticket_messages_ai_sender_has_no_profile" in constraints
    assert "ticket_messages_customer_message_is_visible" in constraints
    assert "ticket_messages_ticket_id_fkey" in constraints
    assert "ON DELETE CASCADE" in constraints["ticket_messages_ticket_id_fkey"]
    assert "ticket_messages_sender_id_fkey" in constraints
    assert "ON DELETE SET NULL" in constraints["ticket_messages_sender_id_fkey"]

    index_columns = [
        row[0]
        for row in conn.execute(
            "select a.attname "
            "from pg_index i "
            "join pg_attribute a on a.attrelid = i.indrelid "
            "and a.attnum = any(i.indkey) "
            "where i.indexrelid = "
            "'public.idx_ticket_messages_ticket_id_created_at_id'::regclass "
            "order by array_position(i.indkey, a.attnum)"
        )
    ]
    assert index_columns == ["ticket_id", "created_at", "id"]

    assert conn.execute(
        "select relrowsecurity from pg_class "
        "where oid = 'public.ticket_messages'::regclass"
    ).fetchone()[0] is True
    assert conn.execute(
        "select count(*) from pg_policies "
        "where schemaname = 'public' and tablename = 'ticket_messages'"
    ).fetchone()[0] == 1

    # Read-only for the backend this phase.
    assert _granted(conn, "ticket_messages", "SELECT")
    for privilege in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
        assert not _granted(conn, "ticket_messages", privilege)


def _assert_audit_writer_model(conn: psycopg.Connection) -> None:
    assert _granted(conn, "audit_logs", "INSERT")
    for privilege in ("SELECT", "UPDATE", "DELETE", "TRUNCATE"):
        assert not _granted(conn, "audit_logs", privilege)

    constraints = _constraints(conn, "audit_logs")
    assert "audit_logs_ai_system_actor_has_no_profile" in constraints


def test_m6a_commits_before_m6b_uses_escalated():
    _assert_cluster_roles_exist()

    # The ordering is structural: M6a sorts before M6b, adds the value
    # alone (no explicit transaction) and M6b references it.
    names = _migration_names()
    assert names.index(M6A) < names.index(M6B)
    assert "begin;" not in _sql(M6A).lower()
    assert "escalated" in _sql(M6B)

    with _scratch_database() as dsn, _connect(dsn) as conn:
        _bootstrap(conn)
        _apply(conn, _names_through(M5))

        _apply(conn, [M6A])
        # Autocommit means M6a is committed here; a later migration can
        # therefore use the value.
        assert "escalated" in _enum_labels(conn, "ticket_status")

        _apply(conn, [M6B])
        _assert_lifecycle_model(conn)


def test_fresh_database_replays_lifecycle_messages_and_audit_writer():
    _assert_cluster_roles_exist()

    with _scratch_database() as dsn, _connect(dsn) as conn:
        _bootstrap(conn)
        _apply(conn, _migration_names())
        _apply_seed(conn)

        _assert_lifecycle_model(conn)
        _assert_messages_model(conn)
        _assert_audit_writer_model(conn)

        # The seed's DO block still applies the expected roles on a
        # fresh database (the signup trigger creates profiles as
        # customer first).
        assert conn.execute(
            "select role::text from public.profiles where id = %s", (ADMIN_A,)
        ).fetchone()[0] == "admin"
        assert conn.execute(
            "select count(*) from public.profiles where role = 'admin'"
        ).fetchone()[0] == 2

        # The default function ACL still keeps new functions away from
        # client roles (cluster-global change from M2).
        conn.execute(
            "create function public.p696_acl_probe() returns int "
            "language sql as 'select 1'"
        )
        assert not conn.execute(
            "select has_function_privilege('authenticated', "
            "'public.p696_acl_probe()', 'EXECUTE')"
        ).fetchone()[0]
        conn.execute("drop function public.p696_acl_probe()")

        # A legal transition moves updated_at; a forbidden one is named.
        ticket_id = "30000000-0000-0000-0000-000000000002"
        before = conn.execute(
            "select status::text, updated_at from public.tickets where id = %s",
            (ticket_id,),
        ).fetchone()
        conn.execute(
            "update public.tickets set status = 'resolved' where id = %s",
            (ticket_id,),
        )
        after = conn.execute(
            "select status::text, updated_at from public.tickets where id = %s",
            (ticket_id,),
        ).fetchone()
        assert after[0] == "resolved"
        assert after[1] > before[1]

        with pytest.raises(psycopg.errors.CheckViolation) as excinfo:
            conn.execute(
                "update public.tickets set status = 'waiting_customer' "
                "where id = %s",
                (ticket_id,),
            )
        assert excinfo.value.diag.constraint_name == "tickets_status_transition"


def test_existing_database_rows_survive_m6_to_m8():
    _assert_cluster_roles_exist()

    with _scratch_database() as dsn, _connect(dsn) as conn:
        _bootstrap(conn)
        _apply(conn, _names_through(M5))
        _create_user(conn, ADMIN_A, role="admin")
        _create_user(conn, CUSTOMER_A)

        statuses = (
            "open",
            "in_progress",
            "waiting_customer",
            "resolved",
            "closed",
        )
        for status in statuses:
            conn.execute(
                "insert into public.tickets "
                "(customer_id, subject, description, status) "
                "values (%s, %s, %s, %s)",
                (CUSTOMER_A, f"existing {status}", f"desc {status}", status),
            )
        conn.execute(
            "insert into public.tickets "
            "(customer_id, subject, assigned_to_type, assigned_admin_id) "
            "values (%s, 'existing admin assignment', 'admin', %s)",
            (CUSTOMER_A, ADMIN_A),
        )

        conn.execute(
            "insert into public.audit_logs "
            "(actor_id, actor_type, action, resource) "
            "values (%s, 'customer', 'legacy.human', 'public.tickets')",
            (CUSTOMER_A,),
        )
        conn.execute(
            "insert into public.audit_logs "
            "(actor_id, actor_type, action, resource) "
            "values (null, 'system', 'legacy.system', 'public.tickets')"
        )

        tickets_before = _snapshot(conn)
        audit_before = conn.execute(
            "select id, actor_id, actor_type::text, action, resource, metadata, "
            "created_at from public.audit_logs order by id"
        ).fetchall()

        _apply(conn, NEW_MIGRATIONS)

        assert _snapshot(conn) == tickets_before
        assert conn.execute(
            "select id, actor_id, actor_type::text, action, resource, metadata, "
            "created_at from public.audit_logs order by id"
        ).fetchall() == audit_before

        _assert_lifecycle_model(conn)
        _assert_messages_model(conn)
        _assert_audit_writer_model(conn)

        # The new actor-pairing invariant rejects a non-compliant row.
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "insert into public.audit_logs "
                "(actor_id, actor_type, action, resource) "
                "values (%s, 'ai', 'bad.actor', 'public.tickets')",
                (CUSTOMER_A,),
            )


@pytest.mark.parametrize(
    "migration, checks",
    [
        (
            M6B,
            [
                "select to_regprocedure('private.set_ticket_updated_at()')",
                "select to_regprocedure("
                "'private.enforce_ticket_status_transition()')",
            ],
        ),
        (
            M7,
            [
                "select to_regtype('public.ticket_message_sender')",
                "select to_regclass('public.ticket_messages')",
            ],
        ),
    ],
)
def test_transactional_migration_rolls_back_atomically(migration, checks):
    _assert_cluster_roles_exist()

    with _scratch_database() as dsn, _connect(dsn) as conn:
        _bootstrap(conn)
        _apply(conn, _names_through(M5))
        # M6b needs the committed enum value; M7 builds on both.
        _apply(conn, [M6A])
        if migration == M7:
            _apply(conn, [M6B])

        with pytest.raises(psycopg.errors.DivisionByZero):
            conn.execute(_broken(migration))

        conn.execute("rollback")

        for check in checks:
            assert conn.execute(check).fetchone()[0] is None

        if migration == M6B:
            assert "tickets_set_updated_at" not in _triggers(conn, "tickets")
            assert "tickets_enforce_status_transition" not in _triggers(
                conn, "tickets"
            )

        # The real migration then applies cleanly.
        _apply(conn, [migration])
        if migration == M6B:
            _assert_lifecycle_model(conn)
        else:
            _assert_messages_model(conn)


def test_audit_grant_rolls_back_atomically():
    _assert_cluster_roles_exist()

    with _scratch_database() as dsn, _connect(dsn) as conn:
        _bootstrap(conn)
        _apply(conn, _names_through(M5))
        _apply(conn, [M6A, M6B, M7])

        assert not _granted(conn, "audit_logs", "INSERT")

        with pytest.raises(psycopg.errors.DivisionByZero):
            conn.execute(_broken(M8))

        conn.execute("rollback")

        assert not _granted(conn, "audit_logs", "INSERT")
        assert (
            "audit_logs_ai_system_actor_has_no_profile"
            not in _constraints(conn, "audit_logs")
        )

        _apply(conn, [M8])
        _assert_audit_writer_model(conn)


def test_dev_database_has_phase_6_9_6_through_8():
    """Post-state of the development database after the local upgrade."""

    with _connect(ADMIN_DATABASE_URL) as conn:
        if conn.execute(
            "select to_regclass('public.ticket_messages')"
        ).fetchone()[0] is None:
            pytest.fail(
                "Phase 6.9.6-6.9.8 is not applied to the local database. "
                "Run `npx --yes supabase migration up --local`."
            )

        _assert_lifecycle_model(conn)
        _assert_messages_model(conn)
        _assert_audit_writer_model(conn)

        applied = {
            row[0]
            for row in conn.execute(
                "select version from supabase_migrations.schema_migrations"
            )
        }
        for version in ("20261126090000", "20261126091000",
                        "20261126092000", "20261126093000"):
            assert version in applied
