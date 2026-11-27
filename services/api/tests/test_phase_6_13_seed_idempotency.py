"""Phase 6.13: the seed is replay-safe and conflict-aware.

Every test builds a throwaway database from ``template0`` and applies the
real migration chain. The development database is never touched.

The expected fixture counts are derived from ``supabase/seed.sql``
itself, so the tests keep working if the fixture set grows.
"""

import re
import uuid

import psycopg
import pytest

from tests.test_phase_6_9_5_migrations import (
    ADMIN_A,
    SEED_PATH,
    _apply,
    _assert_cluster_roles_exist,
    _bootstrap,
    _connect,
    _migration_names,
    _scratch_database,
)

BOB = "d7cc6c41-6dee-4ae0-a9a1-e1997c2ac6fe"
CAROL = "0b89b138-8b5f-4d7f-b5c2-ce673679c300"

TICKET_3 = "30000000-0000-0000-0000-000000000003"
ORDER_1 = "20000000-0000-0000-0000-000000000001"

UUID_RE = re.compile(
    r"'([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})'"
)


def _seed(conn: psycopg.Connection) -> None:
    conn.execute(SEED_PATH.read_text(encoding="utf-8"))


def _seed_counts() -> dict[str, int]:
    text = SEED_PATH.read_text(encoding="utf-8")
    users = text[text.index("DO $$") : text.index("-- Products")]
    products = text[text.index("-- Products") : text.index("-- Orders and order items")]
    orders = text[text.index("WITH seeded_orders") : text.index("seeded_items (order_id")]
    items = text[text.index("seeded_items (order_id") : text.index("-- Tickets")]
    tickets = text[text.index("INSERT INTO public.tickets (") : text.index("COMMIT;")]

    def unique(block: str, prefix: str = "") -> int:
        return len({value for value in UUID_RE.findall(block) if value.startswith(prefix)})

    return {
        "profiles": unique(users),
        "products": unique(products, "10000000"),
        "orders": unique(orders, "20000000"),
        "order_items": len(
            [value for value in UUID_RE.findall(items) if value.startswith("10000000")]
        ),
        "tickets": unique(tickets, "30000000"),
    }


def _snapshot(conn: psycopg.Connection) -> dict[str, list[tuple]]:
    return {
        "profiles": conn.execute(
            "select id, role::text, full_name from public.profiles order by id"
        ).fetchall(),
        "products": conn.execute(
            "select id, sku, name, description, price, stock, category "
            "from public.products order by id"
        ).fetchall(),
        "orders": conn.execute(
            "select id, customer_id, status::text, total, created_at "
            "from public.orders order by id"
        ).fetchall(),
        "order_items": conn.execute(
            "select id, order_id, product_id, quantity, price, created_at "
            "from public.order_items order by id"
        ).fetchall(),
        "tickets": conn.execute(
            "select id, customer_id, order_id, subject, description, "
            "status::text, priority::text, assigned_to_type::text, "
            "assigned_admin_id, created_at, updated_at "
            "from public.tickets order by id"
        ).fetchall(),
    }


def _counts(conn: psycopg.Connection) -> dict[str, int]:
    return {
        table: conn.execute(f"select count(*) from public.{table}").fetchone()[0]
        for table in ("profiles", "products", "orders", "order_items", "tickets")
    }


def _scratch_seeded():
    _assert_cluster_roles_exist()
    return _scratch_database()


def test_replay_is_idempotent_and_matches_seed_counts():
    expected = _seed_counts()

    with _scratch_seeded() as dsn, _connect(dsn) as conn:
        _bootstrap(conn)
        _apply(conn, _migration_names())

        _seed(conn)
        assert _counts(conn) == expected
        first = _snapshot(conn)

        _seed(conn)
        assert _counts(conn) == expected
        assert _snapshot(conn) == first


def test_replay_preserves_live_changes():
    with _scratch_seeded() as dsn, _connect(dsn) as conn:
        _bootstrap(conn)
        _apply(conn, _migration_names())
        _seed(conn)

        conn.execute(
            "update public.products set price = 1.11, name = 'Live product' "
            "where id = '10000000-0000-0000-0000-000000000001'"
        )
        conn.execute(
            "update public.orders set status = 'cancelled', total = 1.23, "
            "customer_id = %s where id = %s",
            (CAROL, ORDER_1),
        )
        conn.execute(
            "update public.order_items set quantity = 7, price = 0.55 "
            "where order_id = %s and product_id = "
            "'10000000-0000-0000-0000-000000000001'",
            (ORDER_1,),
        )
        conn.execute(
            "update public.tickets set status = 'in_progress', "
            "assigned_to_type = 'admin', assigned_admin_id = %s where id = %s",
            (ADMIN_A, TICKET_3),
        )
        conn.execute(
            "update public.profiles set role = 'admin' where id = %s", (BOB,)
        )

        before = _snapshot(conn)
        _seed(conn)
        assert _snapshot(conn) == before


def test_sku_collision_with_a_different_uuid_aborts():
    with _scratch_seeded() as dsn, _connect(dsn) as conn:
        _bootstrap(conn)
        _apply(conn, _migration_names())

        conn.execute(
            "insert into public.products (id, sku, name, price) "
            "values (%s, 'TSHIRT-001', 'Collision', 1.00)",
            (uuid.uuid4(),),
        )

        with pytest.raises(psycopg.errors.UniqueViolation) as exc:
            _seed(conn)

        conn.rollback()
        assert "belongs to product id" in str(exc.value)
        assert _counts(conn) == {
            "profiles": 0,
            "products": 1,
            "orders": 0,
            "order_items": 0,
            "tickets": 0,
        }


def test_incompatible_seeded_user_id_aborts():
    with _scratch_seeded() as dsn, _connect(dsn) as conn:
        _bootstrap(conn)
        _apply(conn, _migration_names())

        conn.execute(
            "insert into auth.users (id, email) values (%s, 'other@local.test')",
            (ADMIN_A,),
        )

        with pytest.raises(psycopg.errors.UniqueViolation) as exc:
            _seed(conn)

        conn.rollback()
        assert "already exists with email" in str(exc.value)
        assert _counts(conn) == {
            "profiles": 1,
            "products": 0,
            "orders": 0,
            "order_items": 0,
            "tickets": 0,
        }


def test_seeded_email_owned_by_another_id_aborts():
    with _scratch_seeded() as dsn, _connect(dsn) as conn:
        _bootstrap(conn)
        _apply(conn, _migration_names())

        conn.execute(
            "insert into auth.users (id, email) "
            "values (%s, 'admintest@gmail.com')",
            (uuid.uuid4(),),
        )

        with pytest.raises(psycopg.errors.UniqueViolation) as exc:
            _seed(conn)

        conn.rollback()
        assert "belongs to id" in str(exc.value)
        assert _counts(conn)["products"] == 0


def test_failure_midway_commits_nothing():
    with _scratch_seeded() as dsn, _connect(dsn) as conn:
        _bootstrap(conn)
        _apply(conn, _migration_names())

        # The last seeded product collides, after 19 products and all 8
        # users were already inserted by this transaction.
        conn.execute(
            "insert into public.products (id, sku, name, price) "
            "values (%s, 'HOME-002', 'Late collision', 1.00)",
            (uuid.uuid4(),),
        )

        with pytest.raises(psycopg.errors.UniqueViolation):
            _seed(conn)

        conn.rollback()
        assert _counts(conn) == {
            "profiles": 0,
            "products": 1,
            "orders": 0,
            "order_items": 0,
            "tickets": 0,
        }


def test_incomplete_order_is_not_repaired():
    with _scratch_seeded() as dsn, _connect(dsn) as conn:
        _bootstrap(conn)
        _apply(conn, _migration_names())
        _seed(conn)

        conn.execute("delete from public.order_items where order_id = %s", (ORDER_1,))
        assert conn.execute(
            "select count(*) from public.order_items where order_id = %s",
            (ORDER_1,),
        ).fetchone()[0] == 0

        _seed(conn)

        assert conn.execute(
            "select count(*) from public.order_items where order_id = %s",
            (ORDER_1,),
        ).fetchone()[0] == 0
        assert conn.execute("select count(*) from public.orders").fetchone()[0] == 12
