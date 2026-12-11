"""Phase 26 (T-26.6) PostgreSQL integration tests for payment and refund status AI reads."""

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
from app.schemas.orders import OrderCreateItemIn
from app.services import cancellations, chat_graph, orders as orders_service, payments as payments_service
from app.services.conversation_memory import MemoryWork

ADMIN_DATABASE_URL = os.environ["ADMIN_DATABASE_URL"]
DATABASE_URL = os.environ["DATABASE_URL"]


def _admin_conn():
    conn = psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5)
    conn.autocommit = True
    return conn


def _create_user(cur) -> uuid.UUID:
    uid = uuid.uuid4()
    cur.execute(
        "insert into auth.users (id, email, raw_user_meta_data) values (%s, %s, '{}'::jsonb)",
        (uid, f"t26_6_{uid}@example.com"),
    )
    return uid


def _create_conversation(cur, user_id: uuid.UUID) -> uuid.UUID:
    return cur.execute(
        "insert into public.conversations (user_id, title) values (%s, 'T-26.6 Test') returning id",
        (user_id,),
    ).fetchone()[0]


def _insert_user_msg(cur, conv_id: uuid.UUID, content: str) -> uuid.UUID:
    msg_id = uuid.uuid4()
    cur.execute(
        "insert into public.messages (id, conversation_id, role, content, client_message_id) "
        "values (%s, %s, 'user', %s, %s)",
        (msg_id, conv_id, content, uuid.uuid4()),
    )
    return msg_id


def _create_product(cur, *, price: str = "800.00", currency: str = "INR", stock: int = 5) -> uuid.UUID:
    sku = f"T266-{uuid.uuid4().hex[:8].upper()}"
    return cur.execute(
        "insert into public.products (sku, name, description, category, price, currency, stock) "
        "values (%s, 'T266 Lamp', 'Desk lamp', 'Home', %s, %s, %s) returning id",
        (sku, Decimal(price), currency, stock),
    ).fetchone()[0]


def _cleanup(users: list[uuid.UUID], products: list[uuid.UUID]) -> None:
    with _admin_conn() as admin:
        for uid in users:
            admin.execute("delete from public.audit_logs where actor_id = %s", (uid,))
            admin.execute("delete from public.order_cancellations where actor_id = %s", (uid,))
            admin.execute(
                "delete from public.escalations where refund_decision_id in "
                "(select id from shoppilot_ticket.refund_decisions where order_id in "
                "(select id from public.orders where customer_id = %s))",
                (uid,),
            )
            admin.execute(
                "delete from shoppilot_ticket.refund_decisions where order_id in "
                "(select id from public.orders where customer_id = %s)",
                (uid,),
            )
            admin.execute("delete from public.payments where customer_id = %s", (uid,))
            admin.execute("delete from public.orders where customer_id = %s", (uid,))
            admin.execute("delete from public.conversations where user_id = %s", (uid,))
            admin.execute("delete from auth.users where id = %s", (uid,))
        for pid in products:
            admin.execute("delete from public.products where id = %s", (pid,))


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
        raise AssertionError("Single-reply Path A read must not call synthesize_response")


async def _run_turn(graph, pool, cust, conv, msg_id, question, provider):
    execution = chat_graph.Execution(
        pool=pool,
        embedding_provider=None,
        scope={"customer": cust, "conversation": conv},
        message_id=msg_id,
        work=MemoryWork(
            (0, datetime.now(timezone.utc), msg_id),
            question,
            time.monotonic() + 30.0,
            ProviderLimiters(embedding_limit=1, generation_limit=2, rag_wait_seconds=2.0, ingestion_wait_seconds=2.0),
            provider,
        ),
    )
    ans = await graph.run(execution)
    return execution, ans


def test_ai_payment_and_refund_status_reads_and_foreign_order_isolation():
    users: list[uuid.UUID] = []
    products: list[uuid.UUID] = []
    try:
        with _admin_conn() as admin:
            cust1 = _create_user(admin)
            cust2 = _create_user(admin)
            users.extend([cust1, cust2])
            conv1 = _create_conversation(admin, cust1)
            prod = _create_product(admin, price="800.00", currency="INR", stock=5)
            products.append(prod)

        async def _run():
            token = observability._REQUEST_ID.set("test-t26-6-pg")
            try:
                async with (
                    AsyncConnectionPool(DATABASE_URL, min_size=1, max_size=4) as pool,
                    create_checkpoint_pool(DATABASE_URL) as checkpoint_pool,
                ):
                    async with pool.connection() as conn:
                        async with conn.transaction():
                            async with conn.cursor() as cur:
                                order, _ = await orders_service.create_order(
                                    cur,
                                    user_id=cust1,
                                    mode="direct",
                                    items=[OrderCreateItemIn(product_id=prod, quantity=1)],
                                    client_request_id=uuid.uuid4(),
                                )
                                order_id = order["id"]
                                foreign_order, _ = await orders_service.create_order(
                                    cur,
                                    user_id=cust2,
                                    mode="direct",
                                    items=[OrderCreateItemIn(product_id=prod, quantity=1)],
                                    client_request_id=uuid.uuid4(),
                                )
                                foreign_id = foreign_order["id"]

                    graph = chat_graph.ChatGraph(checkpoint_pool)

                    # 1. Pending payment check ("Did my payment go through?")
                    plan_get_order = json.dumps({
                        "intent": "order",
                        "operation": "get_order",
                        "entity": {"type": "order", "selector": "latest"},
                        "requested_fields": ["payment_status", "status"],
                        "parameters": {},
                    })
                    p1 = _CountingProvider(plan_get_order)
                    with _admin_conn() as admin:
                        m1 = _insert_user_msg(admin, conv1, "Did my payment go through?")
                    ex1, ans1 = await _run_turn(graph, pool, cust1, conv1, m1, "Did my payment go through?", p1)
                    assert ex1.route == "order"
                    assert "pending" in ans1.answer.lower()
                    assert p1.planner_calls == 1
                    assert p1.synth_calls == 0

                    # 2. Simulate payment failure -> payment_status == failed
                    async with pool.connection() as conn:
                        async with conn.transaction():
                            async with conn.cursor() as cur:
                                await payments_service.simulate_payment(
                                    cur,
                                    user_id=cust1,
                                    order_id=order_id,
                                    outcome="failed",
                                    failure_reason="insufficient_funds",
                                    client_request_id=uuid.uuid4(),
                                )
                    with _admin_conn() as admin:
                        m2 = _insert_user_msg(admin, conv1, "Did my payment go through?")
                    ex2, ans2 = await _run_turn(graph, pool, cust1, conv1, m2, "Did my payment go through?", _CountingProvider(plan_get_order))
                    assert "failed" in ans2.answer.lower()

                    # 3. Simulate payment succeeded -> payment_status == succeeded
                    async with pool.connection() as conn:
                        async with conn.transaction():
                            async with conn.cursor() as cur:
                                await payments_service.simulate_payment(
                                    cur,
                                    user_id=cust1,
                                    order_id=order_id,
                                    outcome="succeeded",
                                    client_request_id=uuid.uuid4(),
                                )
                    with _admin_conn() as admin:
                        m3 = _insert_user_msg(admin, conv1, "Did my payment go through?")
                    ex3, ans3 = await _run_turn(graph, pool, cust1, conv1, m3, "Did my payment go through?", _CountingProvider(plan_get_order))
                    assert "succeeded" in ans3.answer.lower()

                    # 4. Cancel paid order > ₹500 -> refund awaiting administrator approval -> get_refund_status
                    async with pool.connection() as conn:
                        async with conn.transaction():
                            async with conn.cursor() as cur:
                                await cancellations.cancel_order(
                                    cur,
                                    user_id=cust1,
                                    order_id=order_id,
                                    client_request_id=uuid.uuid4(),
                                    reason="Changed mind",
                                )
                    plan_refund = json.dumps({
                        "intent": "refund",
                        "operation": "get_refund_status",
                        "entity": {"type": "order", "selector": "latest"},
                        "requested_fields": ["refund_status"],
                        "parameters": {},
                    })
                    p_ref = _CountingProvider(plan_refund)
                    with _admin_conn() as admin:
                        m4 = _insert_user_msg(admin, conv1, "What is the status of my refund?")
                    ex4, ans4 = await _run_turn(graph, pool, cust1, conv1, m4, "What is the status of my refund?", p_ref)
                    assert ex4.route == "refund"
                    assert "awaiting administrator approval" in ans4.answer.lower()
                    assert p_ref.planner_calls == 1
                    assert p_ref.synth_calls == 0

                    # 5. Foreign order refund status rejected cleanly
                    plan_foreign = json.dumps({
                        "intent": "refund",
                        "operation": "get_refund_status",
                        "entity": {"type": "order", "selector": "id", "id": str(foreign_id)},
                        "parameters": {},
                    })
                    with _admin_conn() as admin:
                        m5 = _insert_user_msg(admin, conv1, f"Refund status for {foreign_id}")
                    ex5, _ = await _run_turn(
                        graph, pool, cust1, conv1, m5, f"Refund status for {foreign_id}", _CountingProvider(plan_foreign)
                    )
                    assert ex5.route == "resolution_failure"
                    assert ex5.resolution.status == "resource_unavailable"
                    assert ex5.response.outcome == "business_unavailable"
            finally:
                observability._REQUEST_ID.reset(token)

        asyncio.run(_run())
    finally:
        _cleanup(users, products)
