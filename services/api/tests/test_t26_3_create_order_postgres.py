"""Phase 26 (T-26.3) PostgreSQL integration tests for Journey 2 confirmed AI order creation."""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal

import psycopg
from psycopg_pool import AsyncConnectionPool

from app.core import observability
from app.core.checkpoint_pool import create_checkpoint_pool
from app.core.provider_concurrency import ProviderLimiters
from app.services import chat_graph
from app.services.conversation_memory import MemoryWork

ADMIN_DATABASE_URL = os.environ["ADMIN_DATABASE_URL"]
DATABASE_URL = os.environ["DATABASE_URL"]


def _admin_conn():
    return psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5)


def _create_user(cur) -> uuid.UUID:
    uid = uuid.uuid4()
    cur.execute(
        "insert into auth.users (id, email, raw_user_meta_data) values (%s, %s, '{}'::jsonb)",
        (uid, f"t26_3_{uid}@example.com"),
    )
    return uid


def _create_conversation(cur, user_id: uuid.UUID) -> uuid.UUID:
    return cur.execute(
        "insert into public.conversations (user_id, title) values (%s, 'T-26.3 Journey 2') returning id",
        (user_id,),
    ).fetchone()[0]


def _create_product(cur, *, price: str = "450.00", stock: int = 5) -> uuid.UUID:
    sku = f"T263-{uuid.uuid4().hex[:8].upper()}"
    return cur.execute(
        "insert into public.products (sku, name, description, category, price, currency, stock) "
        "values (%s, 'Journey 2 Kettle', 'Quiet electric kettle', 'Home', %s, 'INR', %s) returning id",
        (sku, Decimal(price), stock),
    ).fetchone()[0]


class _CountingProvider:
    def __init__(self, plan_json: str):
        self.plan_json = plan_json
        self.planner_calls = 0
        self.synth_calls = 0

    def plan_request(self, *_args, **_kwargs):
        self.planner_calls += 1
        return self.plan_json

    def synthesize_response(self, *_args, **_kwargs):
        self.synth_calls += 1
        raise AssertionError("Deterministic Path A order creation must not call synthesize_response")


def test_journey_2_prepare_order_confirm_create_and_payment_handoff():
    created_users: list[uuid.UUID] = []
    created_products: list[uuid.UUID] = []
    try:
        with _admin_conn() as admin:
            admin.autocommit = True
            cust = _create_user(admin)
            created_users.append(cust)
            conv = _create_conversation(admin, cust)
            prod = _create_product(admin, price="450.00", stock=5)
            created_products.append(prod)

        async def _run():
            token = observability._REQUEST_ID.set("test-t26-3")
            try:
                async with (
                    AsyncConnectionPool(DATABASE_URL, min_size=1, max_size=4) as pool,
                    create_checkpoint_pool(DATABASE_URL) as checkpoint_pool,
                ):
                    graph = chat_graph.ChatGraph(checkpoint_pool)
                    limiters = ProviderLimiters(
                        embedding_limit=1, generation_limit=1, rag_wait_seconds=2.0, ingestion_wait_seconds=2.0,
                    )

                    # Turn 1: Customer asks to buy 2 units -> prepare_confirmation
                    m1 = uuid.uuid4()
                    with _admin_conn() as admin:
                        admin.autocommit = True
                        admin.execute(
                            "insert into public.messages (id, conversation_id, role, content, client_message_id) "
                            "values (%s, %s, 'user', %s, %s)",
                            (m1, conv, f"Buy 2 of {prod}", uuid.uuid4()),
                        )
                    plan_1 = json.dumps({
                        "intent": "purchase",
                        "operation": "prepare_order",
                        "entity": {"type": "product", "selector": "id", "id": str(prod)},
                        "parameters": {"quantity": 2},
                    })
                    provider = _CountingProvider(plan_1)
                    exec_1 = chat_graph.Execution(
                        pool=pool,
                        embedding_provider=None,
                        scope={"customer": cust, "conversation": conv},
                        message_id=m1,
                        work=MemoryWork((0, datetime.now(timezone.utc), m1), f"Buy 2 of {prod}", time.monotonic() + 20, limiters, provider),
                    )
                    ans_1 = await graph.run(exec_1)
                    assert provider.planner_calls == 1
                    assert provider.synth_calls == 0
                    assert exec_1.confirmation_proposal is not None
                    assert "Journey 2 Kettle" in ans_1.answer
                    assert "INR 900.00" in ans_1.answer

                    # Turn 2: Customer confirms with "Yes" -> creates pending order & hands off to /orders/{id}
                    m2 = uuid.uuid4()
                    with _admin_conn() as admin:
                        admin.autocommit = True
                        admin.execute(
                            "insert into public.messages (id, conversation_id, role, content, client_message_id) "
                            "values (%s, %s, 'user', 'Yes', %s)",
                            (m2, conv, uuid.uuid4()),
                        )
                    exec_2 = chat_graph.Execution(
                        pool=pool,
                        embedding_provider=None,
                        scope={"customer": cust, "conversation": conv},
                        message_id=m2,
                        work=MemoryWork((0, datetime.now(timezone.utc), m2), "Yes", time.monotonic() + 20, limiters, provider),
                    )
                    ans_2 = await graph.run(exec_2)
                    assert provider.planner_calls == 1  # 0 extra planner calls!
                    assert provider.synth_calls == 0

                    with _admin_conn() as admin:
                        order_rows = admin.execute(
                            "select id, status, total, currency from public.orders where customer_id = %s",
                            (cust,),
                        ).fetchall()
                        assert len(order_rows) == 1
                        order_id, order_status, order_total, order_currency = order_rows[0]
                        assert order_status == "pending"
                        assert order_total == Decimal("900.00")
                        assert order_currency == "INR"
                        stock_after = admin.execute(
                            "select stock from public.products where id = %s",
                            (prod,),
                        ).fetchone()[0]
                        assert stock_after == 3

                    assert str(order_id) in ans_2.answer
                    assert f"/orders/{order_id}" in ans_2.answer
                    assert "pending" in ans_2.answer.lower()

                    # Journey 10 recovery: retry m2 -> recovers receipt without creating a second order
                    exec_retry = chat_graph.Execution(
                        pool=pool,
                        embedding_provider=None,
                        scope={"customer": cust, "conversation": conv},
                        message_id=m2,
                        work=MemoryWork((0, datetime.now(timezone.utc), m2), "Yes", time.monotonic() + 20, limiters, provider),
                    )
                    ans_retry = await graph.run(exec_retry)
                    assert f"/orders/{order_id}" in ans_retry.answer
                    with _admin_conn() as admin:
                        assert admin.execute("select count(*) from public.orders where customer_id = %s", (cust,)).fetchone()[0] == 1
                        assert admin.execute("select stock from public.products where id = %s", (prod,)).fetchone()[0] == 3

                    # Turn 3: Stock exhaustion between preparation and confirmation rolls back cleanly
                    m3 = uuid.uuid4()
                    with _admin_conn() as admin:
                        admin.autocommit = True
                        admin.execute(
                            "insert into public.messages (id, conversation_id, role, content, client_message_id) "
                            "values (%s, %s, 'user', %s, %s)",
                            (m3, conv, f"Buy 2 of {prod}", uuid.uuid4()),
                        )
                    exec_3 = chat_graph.Execution(
                        pool=pool,
                        embedding_provider=None,
                        scope={"customer": cust, "conversation": conv},
                        message_id=m3,
                        work=MemoryWork((0, datetime.now(timezone.utc), m3), f"Buy 2 of {prod}", time.monotonic() + 20, limiters, provider),
                    )
                    await graph.run(exec_3)
                    conf_3_id = exec_3.confirmation_proposal["id"]

                    # Reduce stock from 3 to 1 before confirmation
                    with _admin_conn() as admin:
                        admin.autocommit = True
                        admin.execute("update public.products set stock = 1 where id = %s", (prod,))

                    m4 = uuid.uuid4()
                    with _admin_conn() as admin:
                        admin.autocommit = True
                        admin.execute(
                            "insert into public.messages (id, conversation_id, role, content, client_message_id) "
                            "values (%s, %s, 'user', 'Yes', %s)",
                            (m4, conv, uuid.uuid4()),
                        )
                    exec_4 = chat_graph.Execution(
                        pool=pool,
                        embedding_provider=None,
                        scope={"customer": cust, "conversation": conv},
                        message_id=m4,
                        work=MemoryWork((0, datetime.now(timezone.utc), m4), "Yes", time.monotonic() + 20, limiters, provider),
                    )
                    ans_4 = await graph.run(exec_4)
                    assert "insufficient stock" in ans_4.answer.lower()
                    with _admin_conn() as admin:
                        # Confirmation was rolled back to pending; no second order was created
                        assert admin.execute("select status from public.pending_confirmations where id = %s", (conf_3_id,)).fetchone()[0] == "pending"
                        assert admin.execute("select count(*) from public.orders where customer_id = %s", (cust,)).fetchone()[0] == 1
                        assert admin.execute("select stock from public.products where id = %s", (prod,)).fetchone()[0] == 1
            finally:
                observability._REQUEST_ID.reset(token)

        asyncio.run(_run())
    finally:
        with _admin_conn() as admin:
            admin.autocommit = True
            if created_users:
                admin.execute("delete from public.audit_logs where actor_id = any(%s)", (created_users,))
                admin.execute("delete from public.order_items where order_id in (select id from public.orders where customer_id = any(%s))", (created_users,))
                admin.execute("delete from public.orders where customer_id = any(%s)", (created_users,))
                admin.execute("delete from auth.users where id = any(%s)", (created_users,))
            if created_products:
                admin.execute("delete from public.products where id = any(%s)", (created_products,))
