"""Phase 6.13: account-deletion foreign-key behaviour (investigation only).

No application route deletes an account and this phase adds none. These
tests record what the real schema does today, so the deferred product
decision is based on measured constraints rather than assumptions.

Every test runs on a throwaway database built from ``template0``.
"""

import uuid

import psycopg
import pytest

from tests.test_phase_6_9_5_migrations import (
    _apply,
    _assert_cluster_roles_exist,
    _bootstrap,
    _connect,
    _migration_names,
    _scratch_database,
)


@pytest.fixture()
def conn():
    _assert_cluster_roles_exist()
    with _scratch_database() as dsn, _connect(dsn) as connection:
        _bootstrap(connection)
        _apply(connection, _migration_names())
        yield connection


def _user(conn, *, role: str = "customer") -> uuid.UUID:
    user_id = uuid.uuid4()
    conn.execute(
        "insert into auth.users (id, email, raw_user_meta_data) "
        "values (%s, %s, '{\"full_name\": \"Lifecycle\"}')",
        (user_id, f"{user_id}@local.test"),
    )
    if role != "customer":
        conn.execute(
            "update public.profiles set role = %s where id = %s",
            (role, user_id),
        )
    return user_id


def _order(conn, customer_id) -> uuid.UUID:
    return conn.execute(
        "insert into public.orders (customer_id, status, total) "
        "values (%s, 'pending', 10.00) returning id",
        (customer_id,),
    ).fetchone()[0]


def _ticket(conn, customer_id, **fields) -> uuid.UUID:
    columns = ", ".join(fields)
    placeholders = ", ".join(["%s"] * len(fields))
    suffix = f", {columns}" if columns else ""
    values = f", {placeholders}" if placeholders else ""
    return conn.execute(
        "insert into public.tickets (customer_id, subject" + suffix + ") "
        "values (%s, 'Lifecycle probe'" + values + ") returning id",
        (customer_id, *fields.values()),
    ).fetchone()[0]


def _delete_user(conn, user_id):
    with pytest.raises(psycopg.errors.ForeignKeyViolation) as exc:
        conn.execute("delete from auth.users where id = %s", (user_id,))
    conn.rollback()
    return exc.value.diag.constraint_name


def test_profile_deletion_graph_matches_the_schema(conn):
    rows = conn.execute(
        """
        select conrelid::regclass::text, a.attname, confdeltype
        from pg_constraint c
        join pg_attribute a
          on a.attrelid = c.conrelid and a.attnum = c.conkey[1]
        where c.contype = 'f'
          and c.confrelid in ('public.profiles'::regclass, 'auth.users'::regclass)
        """
    ).fetchall()

    assert {(table, column): rule for table, column, rule in rows} == {
        ("profiles", "id"): "c",
        ("orders", "customer_id"): "r",
        ("order_cancellations", "actor_id"): "r",
        ("payments", "customer_id"): "r",
        ("pending_confirmations", "customer_id"): "c",
        ("returns", "customer_id"): "r",
        ("tickets", "customer_id"): "r",
        ("tickets", "assigned_admin_id"): "r",
        ("ticket_messages", "sender_id"): "n",
        ("audit_logs", "actor_id"): "n",
        ("conversations", "user_id"): "c",
        ("cart_items", "customer_id"): "c",
        ("escalations", "resolved_by"): "n",
    }


def test_customer_with_an_order_cannot_be_deleted(conn):
    customer_id = _user(conn)
    order_id = _order(conn, customer_id)

    assert _delete_user(conn, customer_id) == "orders_customer_id_fkey"
    assert conn.execute(
        "select count(*) from public.orders where id = %s", (order_id,)
    ).fetchone()[0] == 1
    assert conn.execute(
        "select count(*) from public.profiles where id = %s", (customer_id,)
    ).fetchone()[0] == 1


def test_customer_with_a_ticket_cannot_be_deleted(conn):
    customer_id = _user(conn)
    ticket_id = _ticket(conn, customer_id)

    assert _delete_user(conn, customer_id) == "tickets_customer_id_fkey"
    assert conn.execute(
        "select count(*) from public.tickets where id = %s", (ticket_id,)
    ).fetchone()[0] == 1


def test_admin_with_an_assigned_ticket_cannot_be_deleted(conn):
    admin_id = _user(conn, role="admin")
    customer_id = _user(conn)
    ticket_id = _ticket(
        conn,
        customer_id,
        assigned_to_type="admin",
        assigned_admin_id=admin_id,
    )

    assert _delete_user(conn, admin_id) == "tickets_assigned_admin_id_fkey"
    assert conn.execute(
        "select assigned_admin_id from public.tickets where id = %s",
        (ticket_id,),
    ).fetchone()[0] == admin_id


def test_account_without_business_records_can_be_deleted(conn):
    user_id = _user(conn)

    conn.execute("delete from auth.users where id = %s", (user_id,))

    assert conn.execute(
        "select count(*) from public.profiles where id = %s", (user_id,)
    ).fetchone()[0] == 0


def test_attribution_is_cleared_but_history_survives(conn):
    owner_id = _user(conn)
    ticket_id = _ticket(conn, owner_id)
    departing_id = _user(conn)

    message_id = conn.execute(
        "insert into public.ticket_messages "
        "(ticket_id, sender_type, sender_id, content) "
        "values (%s, 'admin', %s, 'survives') returning id",
        (ticket_id, departing_id),
    ).fetchone()[0]
    audit_id = conn.execute(
        "insert into public.audit_logs (actor_id, actor_type, action, resource) "
        "values (%s, 'customer', 'probe', 'public.profiles') returning id",
        (departing_id,),
    ).fetchone()[0]
    conversation_id = conn.execute(
        "insert into public.conversations (user_id) values (%s) returning id",
        (owner_id,),
    ).fetchone()[0]
    escalation_id = conn.execute(
        "insert into public.escalations (conversation_id, type, resolved_by) "
        "values (%s, 'probe', %s) returning id",
        (conversation_id, departing_id),
    ).fetchone()[0]

    conn.execute("delete from auth.users where id = %s", (departing_id,))

    assert conn.execute(
        "select sender_id from public.ticket_messages where id = %s",
        (message_id,),
    ).fetchone()[0] is None
    assert conn.execute(
        "select actor_id from public.audit_logs where id = %s", (audit_id,)
    ).fetchone()[0] is None
    assert conn.execute(
        "select resolved_by from public.escalations where id = %s",
        (escalation_id,),
    ).fetchone()[0] is None
    for table, row_id in (
        ("ticket_messages", message_id),
        ("audit_logs", audit_id),
        ("escalations", escalation_id),
    ):
        assert conn.execute(
            f"select count(*) from public.{table} where id = %s", (row_id,)
        ).fetchone()[0] == 1


def test_chat_history_is_cascade_deleted_with_the_account(conn):
    user_id = _user(conn)
    conversation_id = conn.execute(
        "insert into public.conversations (user_id) values (%s) returning id",
        (user_id,),
    ).fetchone()[0]
    message_id = conn.execute(
        "insert into public.messages "
        "(conversation_id, role, content, client_message_id) "
        "values (%s, 'user', 'history', gen_random_uuid()) returning id",
        (conversation_id,),
    ).fetchone()[0]

    conn.execute("delete from auth.users where id = %s", (user_id,))

    assert conn.execute(
        "select count(*) from public.conversations where id = %s",
        (conversation_id,),
    ).fetchone()[0] == 0
    assert conn.execute(
        "select count(*) from public.messages where id = %s", (message_id,)
    ).fetchone()[0] == 0
