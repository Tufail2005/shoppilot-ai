"""Regression tests for ticket list ordering (created_at DESC, id DESC) across customer, admin, pagination, filters, and AI chat."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from app.repositories import tickets as tickets_repository
from app.schemas.chat_tools import TicketList
from app.services import chat_tools, tickets as tickets_service
from tests.conftest import ADMIN_DATABASE_URL, API_DATABASE_URL
from tests.security_support import TempUser, create_user, delete_user, user_headers


def _admin_conn():
    conn = psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5)
    conn.autocommit = True
    return conn


def _promote_admin(user_id: str) -> None:
    with _admin_conn() as conn:
        conn.execute(
            "UPDATE public.profiles SET role = 'admin', updated_at = now() WHERE id = %s",
            (uuid.UUID(user_id),),
        )


def _insert_ticket(
    conn: psycopg.Connection,
    *,
    ticket_id: uuid.UUID,
    customer_id: uuid.UUID,
    subject: str,
    created_at: datetime,
    status: str = "open",
    priority: str = "medium",
    order_id: uuid.UUID | None = None,
) -> uuid.UUID:
    conn.execute(
        """
        INSERT INTO public.tickets (
            id, customer_id, order_id, subject, description, status, priority,
            assigned_to_type, created_at, updated_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, 'ai', %s, %s)
        """,
        (ticket_id, customer_id, order_id, subject, f"Desc for {subject}", status, priority, created_at, created_at),
    )
    return ticket_id


@pytest.fixture
def ticket_users():
    customer_a: TempUser = create_user(role="customer")
    customer_b: TempUser = create_user(role="customer")
    admin: TempUser = create_user(role="admin")
    try:
        yield customer_a, customer_b, admin
    finally:
        with _admin_conn() as conn:
            uid_list = [uuid.UUID(customer_a.id), uuid.UUID(customer_b.id), uuid.UUID(admin.id)]
            conn.execute("DELETE FROM public.tickets WHERE customer_id = ANY(%s)", (uid_list,))
            conn.execute("DELETE FROM public.orders WHERE customer_id = ANY(%s)", (uid_list,))
        delete_user(customer_a)
        delete_user(customer_b)
        delete_user(admin)


def test_customer_and_admin_ticket_lists_order_newest_first_with_id_desc_tiebreak(client, ticket_users):
    customer_a, customer_b, admin = ticket_users
    cust_a_id = uuid.UUID(customer_a.id)
    cust_b_id = uuid.UUID(customer_b.id)

    base = datetime(2026, 1, 10, 12, 0, 0, tzinfo=timezone.utc)
    # Intentionally give older tickets larger UUIDs and newer tickets smaller UUIDs
    # so sorting by `id` alone would invert the expected order.
    t_oldest = uuid.UUID("ffffffff-0000-4000-8000-000000000001")
    t_tie_low = uuid.UUID("aaaaaaaa-0000-4000-8000-000000000001")
    t_tie_high = uuid.UUID("bbbbbbbb-0000-4000-8000-000000000002")
    t_newest_a = uuid.UUID("00000000-0000-4000-8000-000000000003")
    t_other_b = uuid.UUID("11111111-0000-4000-8000-000000000004")

    with _admin_conn() as conn:
        _insert_ticket(conn, ticket_id=t_oldest, customer_id=cust_a_id, subject="Oldest A", created_at=base, priority="low")
        _insert_ticket(conn, ticket_id=t_tie_low, customer_id=cust_a_id, subject="Tie Low A", created_at=base + timedelta(minutes=5), priority="medium")
        _insert_ticket(conn, ticket_id=t_tie_high, customer_id=cust_a_id, subject="Tie High A", created_at=base + timedelta(minutes=5), priority="high")
        _insert_ticket(conn, ticket_id=t_newest_a, customer_id=cust_a_id, subject="Newest A", created_at=base + timedelta(minutes=10), priority="urgent")
        _insert_ticket(conn, ticket_id=t_other_b, customer_id=cust_b_id, subject="Other B", created_at=base + timedelta(minutes=15), status="resolved")

    # 1 & 2. Customer list: newest first, id DESC tie-breaker, isolated to customer_a
    r_cust = client.get("/tickets?customer_view=true&limit=20&offset=0", headers=user_headers(customer_a.access_token))
    assert r_cust.status_code == 200
    cust_ids = [uuid.UUID(item["id"]) for item in r_cust.json()["items"]]
    assert cust_ids == [t_newest_a, t_tie_high, t_tie_low, t_oldest]

    # 4. Pagination across customer tickets (limit=2)
    p0 = client.get("/tickets?customer_view=true&limit=2&offset=0", headers=user_headers(customer_a.access_token)).json()
    p1 = client.get("/tickets?customer_view=true&limit=2&offset=2", headers=user_headers(customer_a.access_token)).json()
    assert p0["total"] == 4
    assert [uuid.UUID(i["id"]) for i in p0["items"]] == [t_newest_a, t_tie_high]
    assert [uuid.UUID(i["id"]) for i in p1["items"]] == [t_tie_low, t_oldest]

    # 5. Admin list: includes all customers' tickets, newest first
    r_admin = client.get("/tickets?limit=10&offset=0&include_customer_label=true", headers=user_headers(admin.access_token))
    assert r_admin.status_code == 200
    admin_ids = [uuid.UUID(item["id"]) for item in r_admin.json()["items"]]
    # Synthetic tickets created at base+.. may be older or newer than any pre-existing dev rows,
    # so verify relative order of our 5 synthetic tickets in the full list (fetch enough or filter by status).
    # Filter by status=open to isolate our 4 open synthetic tickets if dev DB has rows, or check relative indices:
    positions = [admin_ids.index(tid) for tid in (t_other_b, t_newest_a, t_tie_high, t_tie_low, t_oldest) if tid in admin_ids]
    assert positions == sorted(positions)

    # 6. Filtered lists: status=open excludes t_other_b (resolved), preserves order
    r_filtered = client.get("/tickets?status=open&limit=20&offset=0", headers=user_headers(admin.access_token))
    assert r_filtered.status_code == 200
    filtered_ids = [uuid.UUID(item["id"]) for item in r_filtered.json()["items"]]
    for tid in (t_newest_a, t_tie_high, t_tie_low, t_oldest):
        assert tid in filtered_ids
    assert t_other_b not in filtered_ids
    assert [filtered_ids.index(tid) for tid in (t_newest_a, t_tie_high, t_tie_low, t_oldest)] == sorted(
        filtered_ids.index(tid) for tid in (t_newest_a, t_tie_high, t_tie_low, t_oldest)
    )

    # 9. Updating an older ticket (bumping updated_at) must NOT move it above newer tickets
    r_patch = client.patch(
        f"/tickets/{t_oldest}",
        json={"priority": "urgent"},
        headers=user_headers(admin.access_token),
    )
    assert r_patch.status_code == 200
    r_cust_after = client.get("/tickets?customer_view=true&limit=20&offset=0", headers=user_headers(customer_a.access_token))
    assert [uuid.UUID(item["id"]) for item in r_cust_after.json()["items"]] == [
        t_newest_a, t_tie_high, t_tie_low, t_oldest,
    ]


def test_newly_created_ticket_appears_first_and_preserves_auth_and_duplicate_prevention(client, ticket_users):
    customer_a, customer_b, admin = ticket_users
    cust_a_id = uuid.UUID(customer_a.id)

    # Create an order for customer_a to test order_id filtering & duplicate prevention
    with _admin_conn() as conn:
        order_id = conn.execute(
            "INSERT INTO public.orders (customer_id, status, total) VALUES (%s, 'confirmed', 100.00) RETURNING id",
            (cust_a_id,),
        ).fetchone()[0]
        # Insert 3 older tickets (with high UUIDs) so pagination (limit=2) would hide a new ticket if sorted by id
        old_time = datetime.now(timezone.utc) - timedelta(days=2)
        for idx in range(1, 4):
            _insert_ticket(
                conn,
                ticket_id=uuid.UUID(f"ffffffff-0000-4000-8000-00000000010{idx}"),
                customer_id=cust_a_id,
                subject=f"Older ticket {idx}",
                created_at=old_time + timedelta(minutes=idx),
            )

    # 3. Newly created ticket via POST /tickets appears at index 0 of page 1 for customer and admin
    r_create = client.post(
        "/tickets",
        json={
            "subject": "Fresh damaged parcel issue",
            "description": "Box arrived crushed",
            "order_id": str(order_id),
            "client_request_id": str(uuid.uuid4()),
        },
        headers=user_headers(customer_a.access_token),
    )
    assert r_create.status_code == 201
    new_ticket_id = r_create.json()["id"]

    r_cust_p1 = client.get("/tickets?customer_view=true&limit=2&offset=0", headers=user_headers(customer_a.access_token))
    assert r_cust_p1.status_code == 200
    assert r_cust_p1.json()["items"][0]["id"] == new_ticket_id

    r_admin_p1 = client.get(
        f"/tickets?order_id={order_id}&limit=2&offset=0&include_customer_label=true",
        headers=user_headers(admin.access_token),
    )
    assert r_admin_p1.status_code == 200
    assert r_admin_p1.json()["items"][0]["id"] == new_ticket_id

    # 10. Existing authorization: customer_b cannot list all tickets or read customer_a's ticket
    assert client.get("/tickets?include_customer_label=true", headers=user_headers(customer_b.access_token)).status_code == 403
    r_cust_b = client.get("/tickets?customer_view=false", headers=user_headers(customer_b.access_token))
    assert r_cust_b.status_code == 200
    assert r_cust_b.json()["items"] == []
    assert client.get(f"/tickets/{new_ticket_id}?customer_view=true", headers=user_headers(customer_b.access_token)).status_code == 404

    # 10. Existing duplicate prevention: creating another open ticket for the same order & issue returns 409
    r_dup = client.post(
        "/tickets",
        json={
            "subject": "Fresh damaged parcel issue",
            "description": "Duplicate submission",
            "order_id": str(order_id),
            "client_request_id": str(uuid.uuid4()),
        },
        headers=user_headers(customer_a.access_token),
    )
    assert r_dup.status_code == 409


def test_ai_chat_created_ticket_and_list_customer_page_ordering(client, ticket_users):
    customer_a, _, _ = ticket_users
    cust_a_id = uuid.UUID(customer_a.id)

    base = datetime(2026, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
    t_tie_low = uuid.UUID("aaaaaaaa-0000-4000-8000-000000000201")
    t_tie_high = uuid.UUID("bbbbbbbb-0000-4000-8000-000000000202")
    with _admin_conn() as conn:
        _insert_ticket(conn, ticket_id=t_tie_low, customer_id=cust_a_id, subject="Chat Tie Low", created_at=base)
        _insert_ticket(conn, ticket_id=t_tie_high, customer_id=cust_a_id, subject="Chat Tie High", created_at=base)

    async def _run():
        pool = AsyncConnectionPool(conninfo=API_DATABASE_URL, min_size=1, max_size=2, open=False)
        await pool.open()
        try:
            # 8. Create ticket through AI chat confirmation path (confirmation=True)
            async with pool.connection() as conn:
                async with conn.transaction():
                    async with conn.cursor() as cur:
                        created = await tickets_service.create_ticket(
                            cur,
                            user_id=cust_a_id,
                            subject="AI chat created ticket",
                            description="Created from chat confirmation",
                            order_id=None,
                            client_request_id=uuid.uuid4(),
                            confirmation=True,
                        )
            created_id = uuid.UUID(str(created["id"]))

            async with pool.connection() as conn, conn.cursor() as cur:
                # Verify list_customer_page (used by AI chat list_tickets tool) uses created_at DESC, id DESC
                rows = await tickets_repository.list_customer_page(
                    cur, customer_id=cust_a_id, status=None, limit=10, offset=0,
                )
                assert [row["id"] for row in rows] == [created_id, t_tie_high, t_tie_low]

                # Verify chat_tools.list_tickets tool returns newest first
                tool_model, _, _ = await chat_tools.list_tickets(cur, cust_a_id, TicketList(limit=10, offset=0))
                assert [str(row.id) for row in tool_model.rows] == [
                    str(created_id), str(t_tie_high), str(t_tie_low),
                ]
            return str(created_id)
        finally:
            await pool.close()

    ai_ticket_id = asyncio.run(_run())

    # Also visible at index 0 of REST GET /tickets
    r_cust = client.get("/tickets?customer_view=true&limit=10&offset=0", headers=user_headers(customer_a.access_token))
    assert r_cust.status_code == 200
    assert r_cust.json()["items"][0]["id"] == ai_ticket_id
