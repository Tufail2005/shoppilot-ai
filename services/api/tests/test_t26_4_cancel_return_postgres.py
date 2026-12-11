"""Phase 26 (T-26.4) PostgreSQL integration tests for confirmed AI cancellation & returns."""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from app.core import observability
from app.core.checkpoint_pool import create_checkpoint_pool
from app.core.provider_concurrency import ProviderLimiters
from app.schemas.chat import ConfirmationActionIn
from app.schemas.orders import OrderCreateItemIn
from app.services import chat_graph, orders as orders_service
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
        (uid, f"t26_4_{uid}@example.com"),
    )
    return uid


def _create_conversation(cur, user_id: uuid.UUID) -> uuid.UUID:
    return cur.execute(
        "insert into public.conversations (user_id, title) values (%s, 'T-26.4 Test') returning id",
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


def _create_product(cur, *, price: str = "400.00", currency: str = "INR", stock: int = 5) -> uuid.UUID:
    sku = f"T264-{uuid.uuid4().hex[:8].upper()}"
    return cur.execute(
        "insert into public.products (sku, name, description, category, price, currency, stock) "
        "values (%s, 'T264 Kettle', 'Electric kettle', 'Home', %s, %s, %s) returning id",
        (sku, Decimal(price), currency, stock),
    ).fetchone()[0]


async def _create_order_via_service(pool, cust_id: uuid.UUID, prod_id: uuid.UUID, qty: int = 2) -> uuid.UUID:
    async with pool.connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cur:
                order, _ = await orders_service.create_order(
                    cur,
                    user_id=cust_id,
                    mode="direct",
                    items=[OrderCreateItemIn(product_id=prod_id, quantity=qty)],
                    client_request_id=uuid.uuid4(),
                )
                return order["id"]


def _cleanup_test_data(created_users: list[uuid.UUID], created_products: list[uuid.UUID]) -> None:
    with _admin_conn() as admin:
        admin.autocommit = True
        for uid in created_users:
            admin.execute("delete from public.audit_logs where actor_id = %s", (uid,))
            admin.execute("delete from public.pending_confirmations where customer_id = %s", (uid,))
            admin.execute("delete from public.order_cancellations where actor_id = %s", (uid,))
            admin.execute("delete from public.returns where customer_id = %s", (uid,))
            admin.execute(
                "delete from public.escalations where refund_decision_id in "
                "(select id from shoppilot_ticket.refund_decisions where order_id in "
                "(select id from public.orders where customer_id = %s))",
                (uid,),
            )
            admin.execute("delete from shoppilot_ticket.refund_decisions where order_id in (select id from public.orders where customer_id = %s)", (uid,))
            admin.execute("delete from public.payments where customer_id = %s", (uid,))
            admin.execute("delete from public.orders where customer_id = %s", (uid,))
            admin.execute("delete from auth.users where id = %s", (uid,))
        for pid in created_products:
            admin.execute("delete from public.products where id = %s", (pid,))


def _mark_order_paid_confirmed(cur, *, order_id: uuid.UUID, customer_id: uuid.UUID, amount: str, currency: str = "INR"):
    cur.execute(
        "insert into public.payments (order_id, customer_id, amount, currency, status, client_request_id, request_fingerprint) "
        "values (%s, %s, %s, %s, 'succeeded', %s, %s)",
        (order_id, customer_id, Decimal(amount), currency, uuid.uuid4(), b"\x01" * 32),
    )
    cur.execute("update public.orders set status = 'confirmed' where id = %s", (order_id,))


def _mark_order_delivered(cur, *, order_id: uuid.UUID, customer_id: uuid.UUID, days_ago: int = 2):
    delivered_at = datetime.now(timezone.utc) - timedelta(days=days_ago)
    cur.execute("update public.orders set status = 'processing' where id = %s", (order_id,))
    cur.execute("update public.orders set status = 'shipped' where id = %s", (order_id,))
    cur.execute("update public.orders set status = 'delivered', created_at = %s where id = %s", (delivered_at - timedelta(days=2), order_id))
    cur.execute(
        "insert into public.audit_logs (actor_id, actor_type, action, resource, metadata, created_at) "
        "values (%s, 'admin', 'order.fulfilment_updated', 'public.orders', %s::jsonb, %s)",
        (customer_id, json.dumps({"order_id": str(order_id), "new_status": "delivered"}), delivered_at),
    )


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
        raise AssertionError("Deterministic Path A must not call synthesize_response")


def test_ai_cancel_unpaid_pending_order_and_journey10_recovery():
    created_users: list[uuid.UUID] = []
    created_products: list[uuid.UUID] = []
    try:
        with _admin_conn() as admin:
            admin.autocommit = True
            cust = _create_user(admin)
            created_users.append(cust)
            conv = _create_conversation(admin, cust)
            prod = _create_product(admin, price="300.00", stock=5)
            created_products.append(prod)

        async def _run():
            token = observability._REQUEST_ID.set("test-t26-4-unpaid")
            try:
                async with (
                    AsyncConnectionPool(DATABASE_URL, min_size=1, max_size=4) as pool,
                    create_checkpoint_pool(DATABASE_URL) as checkpoint_pool,
                ):
                    order_id = await _create_order_via_service(pool, cust, prod, qty=2)
                    with _admin_conn() as admin:
                        assert admin.execute("select stock from public.products where id = %s", (prod,)).fetchone()[0] == 3
                        m1 = _insert_user_msg(admin, conv, f"Cancel my order {order_id}")

                    graph = chat_graph.ChatGraph(checkpoint_pool)
                    limiters = ProviderLimiters(embedding_limit=1, generation_limit=1, rag_wait_seconds=2.0, ingestion_wait_seconds=2.0)
                    provider = _CountingProvider(json.dumps({
                        "intent": "order",
                        "operation": "cancel_order",
                        "entity": {"type": "order", "selector": "id", "id": str(order_id)},
                        "parameters": {"reason": "Ordered by mistake"},
                    }))
                    exec1 = chat_graph.Execution(
                        pool=pool,
                        embedding_provider=None,
                        scope={"customer": cust, "conversation": conv},
                        message_id=m1,
                        work=MemoryWork((0, datetime.now(timezone.utc), m1), f"Cancel my order {order_id}", time.monotonic() + 20, limiters, provider),
                    )
                    ans1 = await graph.run(exec1)
                    assert exec1.confirmation_proposal is not None
                    assert "no refund is needed" in ans1.answer.lower()
                    assert provider.planner_calls == 1
                    assert provider.synth_calls == 0

                    with _admin_conn() as admin:
                        m_yes = _insert_user_msg(admin, conv, "Yes, cancel it")
                    exec2 = chat_graph.Execution(
                        pool=pool,
                        embedding_provider=None,
                        scope={"customer": cust, "conversation": conv},
                        message_id=m_yes,
                        work=MemoryWork((0, datetime.now(timezone.utc), m_yes), "Yes, cancel it", time.monotonic() + 20, limiters, provider),
                    )
                    ans2 = await graph.run(exec2)
                    assert "cancelled" in ans2.answer.lower()
                    assert "unpaid" in ans2.answer.lower()
                    assert provider.planner_calls == 1
                    assert provider.synth_calls == 0

                    with _admin_conn() as admin:
                        row = admin.execute("select status, stock_restored_at from public.orders where id = %s", (order_id,)).fetchone()
                        assert row[0] == "cancelled"
                        assert row[1] is not None
                        assert admin.execute("select stock from public.products where id = %s", (prod,)).fetchone()[0] == 5
                        assert admin.execute("select count(*) from shoppilot_ticket.refund_decisions where order_id = %s", (order_id,)).fetchone()[0] == 0

                    # Journey 10 recovery bound to EXACT response_message_id (m_yes)
                    restarted = chat_graph.ChatGraph(checkpoint_pool)
                    exec_retry = chat_graph.Execution(
                        pool=pool,
                        embedding_provider=None,
                        scope={"customer": cust, "conversation": conv},
                        message_id=m_yes,
                        work=MemoryWork((0, datetime.now(timezone.utc), m_yes), "Yes, cancel it", time.monotonic() + 20, limiters, provider),
                    )
                    ans_retry = await restarted.run(exec_retry)
                    assert str(order_id) in ans_retry.answer
                    assert "cancelled" in ans_retry.answer.lower()
                    assert provider.planner_calls == 1

                    # Different message ID must NOT trigger Journey 10 recovery
                    with _admin_conn() as admin:
                        m_other = _insert_user_msg(admin, conv, "Yes")
                    exec_other = chat_graph.Execution(
                        pool=pool,
                        embedding_provider=None,
                        scope={"customer": cust, "conversation": conv},
                        message_id=m_other,
                        work=MemoryWork((0, datetime.now(timezone.utc), m_other), "Yes", time.monotonic() + 20, limiters, provider),
                    )
                    ans_other = await restarted.run(exec_other)
                    assert exec_other.route == "clarify"
                    assert "cancelled" not in ans_other.answer.lower()
            finally:
                observability._REQUEST_ID.reset(token)

        asyncio.run(_run())
    finally:
        _cleanup_test_data(created_users, created_products)


def test_ai_cancel_paid_confirmed_within_threshold_and_above_threshold():
    created_users: list[uuid.UUID] = []
    created_products: list[uuid.UUID] = []
    try:
        with _admin_conn() as admin:
            admin.autocommit = True
            cust = _create_user(admin)
            created_users.append(cust)
            conv1 = _create_conversation(admin, cust)
            conv2 = _create_conversation(admin, cust)
            prod_low = _create_product(admin, price="200.00", currency="INR", stock=4)
            prod_high = _create_product(admin, price="700.00", currency="INR", stock=4)
            created_products.extend([prod_low, prod_high])

        async def _run():
            token = observability._REQUEST_ID.set("test-t26-4-paid")
            try:
                async with (
                    AsyncConnectionPool(DATABASE_URL, min_size=1, max_size=4) as pool,
                    create_checkpoint_pool(DATABASE_URL) as checkpoint_pool,
                ):
                    low_order = await _create_order_via_service(pool, cust, prod_low, qty=2)  # 400 INR <= 500
                    high_order = await _create_order_via_service(pool, cust, prod_high, qty=2)  # 1400 INR > 500
                    with _admin_conn() as admin:
                        _mark_order_paid_confirmed(admin, order_id=low_order, customer_id=cust, amount="400.00")
                        _mark_order_paid_confirmed(admin, order_id=high_order, customer_id=cust, amount="1400.00")
                        m_low1 = _insert_user_msg(admin, conv1, f"Cancel order {low_order}")
                        m_high1 = _insert_user_msg(admin, conv2, f"Cancel order {high_order}")

                    graph = chat_graph.ChatGraph(checkpoint_pool)
                    limiters = ProviderLimiters(embedding_limit=1, generation_limit=1, rag_wait_seconds=2.0, ingestion_wait_seconds=2.0)

                    # 1. Within threshold -> auto-settled -> refunded
                    p_low = _CountingProvider(json.dumps({
                        "intent": "order",
                        "operation": "cancel_order",
                        "entity": {"type": "order", "selector": "id", "id": str(low_order)},
                        "parameters": {},
                    }))
                    await graph.run(chat_graph.Execution(
                        pool=pool, embedding_provider=None, scope={"customer": cust, "conversation": conv1},
                        message_id=m_low1, work=MemoryWork((0, datetime.now(timezone.utc), m_low1), f"Cancel order {low_order}", time.monotonic() + 20, limiters, p_low),
                    ))
                    with _admin_conn() as admin:
                        m_low2 = _insert_user_msg(admin, conv1, "Yes")
                    ans_low = await graph.run(chat_graph.Execution(
                        pool=pool, embedding_provider=None, scope={"customer": cust, "conversation": conv1},
                        message_id=m_low2, work=MemoryWork((0, datetime.now(timezone.utc), m_low2), "Yes", time.monotonic() + 20, limiters, p_low),
                    ))
                    assert "settled" in ans_low.answer.lower()
                    with _admin_conn() as admin:
                        assert admin.execute("select status from public.orders where id = %s", (low_order,)).fetchone()[0] == "refunded"
                        assert admin.execute("select stock from public.products where id = %s", (prod_low,)).fetchone()[0] == 4
                        rd = admin.execute("select disposition, settlement from shoppilot_ticket.refund_decisions where order_id = %s", (low_order,)).fetchone()
                        assert rd == ("internally_approved", "settled")

                    # 2. Above threshold -> cancelled + stock restored + pending_review escalation
                    p_high = _CountingProvider(json.dumps({
                        "intent": "order",
                        "operation": "cancel_order",
                        "entity": {"type": "order", "selector": "id", "id": str(high_order)},
                        "parameters": {},
                    }))
                    await graph.run(chat_graph.Execution(
                        pool=pool, embedding_provider=None, scope={"customer": cust, "conversation": conv2},
                        message_id=m_high1, work=MemoryWork((0, datetime.now(timezone.utc), m_high1), f"Cancel order {high_order}", time.monotonic() + 20, limiters, p_high),
                    ))
                    with _admin_conn() as admin:
                        m_high2 = _insert_user_msg(admin, conv2, "Confirm")
                    ans_high = await graph.run(chat_graph.Execution(
                        pool=pool, embedding_provider=None, scope={"customer": cust, "conversation": conv2},
                        message_id=m_high2, work=MemoryWork((0, datetime.now(timezone.utc), m_high2), "Confirm", time.monotonic() + 20, limiters, p_high),
                    ))
                    assert "awaiting administrator approval" in ans_high.answer.lower()
                    assert "is settled" not in ans_high.answer.lower()
                    with _admin_conn() as admin:
                        assert admin.execute("select status from public.orders where id = %s", (high_order,)).fetchone()[0] == "cancelled"
                        assert admin.execute("select stock from public.products where id = %s", (prod_high,)).fetchone()[0] == 4
                        rd_h = admin.execute("select disposition, settlement from shoppilot_ticket.refund_decisions where order_id = %s", (high_order,)).fetchone()
                        assert rd_h == ("pending_review", "not_settled")
            finally:
                observability._REQUEST_ID.reset(token)

        asyncio.run(_run())
    finally:
        _cleanup_test_data(created_users, created_products)


def test_ai_initiate_return_pending_inspection_and_expired_window_rejected():
    created_users: list[uuid.UUID] = []
    created_products: list[uuid.UUID] = []
    try:
        with _admin_conn() as admin:
            admin.autocommit = True
            cust = _create_user(admin)
            created_users.append(cust)
            conv = _create_conversation(admin, cust)
            prod = _create_product(admin, price="400.00", currency="INR", stock=5)
            created_products.append(prod)

        async def _run():
            token = observability._REQUEST_ID.set("test-t26-4-return")
            try:
                async with (
                    AsyncConnectionPool(DATABASE_URL, min_size=1, max_size=4) as pool,
                    create_checkpoint_pool(DATABASE_URL) as checkpoint_pool,
                ):
                    eligible_order = await _create_order_via_service(pool, cust, prod, qty=1)  # stock=4
                    expired_order = await _create_order_via_service(pool, cust, prod, qty=1)   # stock=3
                    with _admin_conn() as admin:
                        _mark_order_paid_confirmed(admin, order_id=eligible_order, customer_id=cust, amount="400.00")
                        _mark_order_delivered(admin, order_id=eligible_order, customer_id=cust, days_ago=2)
                        _mark_order_paid_confirmed(admin, order_id=expired_order, customer_id=cust, amount="400.00")
                        _mark_order_delivered(admin, order_id=expired_order, customer_id=cust, days_ago=35)
                        m_exp = _insert_user_msg(admin, conv, f"Return order {expired_order} because damaged")

                    graph = chat_graph.ChatGraph(checkpoint_pool)
                    limiters = ProviderLimiters(embedding_limit=1, generation_limit=1, rag_wait_seconds=2.0, ingestion_wait_seconds=2.0)

                    # Expired return window -> rejected cleanly, no confirmation created
                    p_exp = _CountingProvider(json.dumps({
                        "intent": "refund",
                        "operation": "initiate_return",
                        "entity": {"type": "order", "selector": "id", "id": str(expired_order)},
                        "parameters": {"reason": "Damaged"},
                    }))
                    ans_exp = await graph.run(chat_graph.Execution(
                        pool=pool, embedding_provider=None, scope={"customer": cust, "conversation": conv},
                        message_id=m_exp, work=MemoryWork((0, datetime.now(timezone.utc), m_exp), f"Return order {expired_order} because damaged", time.monotonic() + 20, limiters, p_exp),
                    ))
                    assert "expired" in ans_exp.answer.lower()
                    with _admin_conn() as admin:
                        assert admin.execute("select count(*) from public.pending_confirmations where target_resource_id = %s", (expired_order,)).fetchone()[0] == 0

                    # Eligible return -> proposal + confirm -> pending_inspection, stock NOT restored
                    with _admin_conn() as admin:
                        m_ret1 = _insert_user_msg(admin, conv, f"Return order {eligible_order} because arrived damaged")
                    p_ret = _CountingProvider(json.dumps({
                        "intent": "refund",
                        "operation": "initiate_return",
                        "entity": {"type": "order", "selector": "id", "id": str(eligible_order)},
                        "parameters": {"reason": "Arrived damaged"},
                    }))
                    exec_ret1 = chat_graph.Execution(
                        pool=pool, embedding_provider=None, scope={"customer": cust, "conversation": conv},
                        message_id=m_ret1, work=MemoryWork((0, datetime.now(timezone.utc), m_ret1), f"Return order {eligible_order} because arrived damaged", time.monotonic() + 20, limiters, p_ret),
                    )
                    ans_ret1 = await graph.run(exec_ret1)
                    assert exec_ret1.confirmation_proposal is not None
                    assert "pending inspection" in ans_ret1.answer.lower()

                    with _admin_conn() as admin:
                        m_ret2 = _insert_user_msg(admin, conv, "Yes, proceed")
                    ans_ret2 = await graph.run(chat_graph.Execution(
                        pool=pool, embedding_provider=None, scope={"customer": cust, "conversation": conv},
                        message_id=m_ret2, work=MemoryWork((0, datetime.now(timezone.utc), m_ret2), "Yes, proceed", time.monotonic() + 20, limiters, p_ret),
                    ))
                    assert "pending inspection" in ans_ret2.answer.lower()
                    assert "settled" in ans_ret2.answer.lower()
                    with _admin_conn() as admin:
                        ret_row = admin.execute("select status, inventory_disposition, restocked_at from public.returns where order_id = %s", (eligible_order,)).fetchone()
                        assert ret_row[1] == "pending_inspection"
                        assert ret_row[2] is None
                        assert admin.execute("select stock from public.products where id = %s", (prod,)).fetchone()[0] == 3
            finally:
                observability._REQUEST_ID.reset(token)

        asyncio.run(_run())
    finally:
        _cleanup_test_data(created_users, created_products)


def test_state_mismatch_rollback_and_create_order_price_change():
    created_users: list[uuid.UUID] = []
    created_products: list[uuid.UUID] = []
    try:
        with _admin_conn() as admin:
            admin.autocommit = True
            cust = _create_user(admin)
            other_cust = _create_user(admin)
            created_users.extend([cust, other_cust])
            conv_a = _create_conversation(admin, cust)
            conv_b = _create_conversation(admin, cust)
            prod = _create_product(admin, price="450.00", currency="INR", stock=5)
            created_products.append(prod)

        async def _run():
            token = observability._REQUEST_ID.set("test-t26-4-mismatch")
            try:
                async with (
                    AsyncConnectionPool(DATABASE_URL, min_size=1, max_size=4) as pool,
                    create_checkpoint_pool(DATABASE_URL) as checkpoint_pool,
                ):
                    order_id = await _create_order_via_service(pool, cust, prod, qty=1)
                    graph = chat_graph.ChatGraph(checkpoint_pool)
                    limiters = ProviderLimiters(embedding_limit=1, generation_limit=1, rag_wait_seconds=2.0, ingestion_wait_seconds=2.0)

                    # 1. Pending order becomes confirmed (paid) after cancel_order preparation -> state_mismatch
                    with _admin_conn() as admin:
                        m1 = _insert_user_msg(admin, conv_a, f"Cancel order {order_id}")
                    p_cancel = _CountingProvider(json.dumps({
                        "intent": "order",
                        "operation": "cancel_order",
                        "entity": {"type": "order", "selector": "id", "id": str(order_id)},
                        "parameters": {},
                    }))
                    exec1 = chat_graph.Execution(
                        pool=pool, embedding_provider=None, scope={"customer": cust, "conversation": conv_a},
                        message_id=m1, work=MemoryWork((0, datetime.now(timezone.utc), m1), f"Cancel order {order_id}", time.monotonic() + 20, limiters, p_cancel),
                    )
                    await graph.run(exec1)
                    conf_id = exec1.confirmation_proposal["id"]

                    with _admin_conn() as admin:
                        _mark_order_paid_confirmed(admin, order_id=order_id, customer_id=cust, amount="450.00")
                        m_yes = _insert_user_msg(admin, conv_a, "Yes")

                    ans_mismatch = await graph.run(chat_graph.Execution(
                        pool=pool, embedding_provider=None, scope={"customer": cust, "conversation": conv_a},
                        message_id=m_yes, work=MemoryWork((0, datetime.now(timezone.utc), m_yes), "Yes", time.monotonic() + 20, limiters, p_cancel),
                    ))
                    assert "state changed" in ans_mismatch.answer.lower()
                    with _admin_conn() as admin:
                        assert admin.execute("select status from public.orders where id = %s", (order_id,)).fetchone()[0] == "confirmed"
                        assert admin.execute("select status from public.pending_confirmations where id = %s", (conf_id,)).fetchone()[0] == "pending"

                    # 2. create_order: product price changes between prepare_order and confirmation -> invalidated!
                    with _admin_conn() as admin:
                        m_buy1 = _insert_user_msg(admin, conv_b, f"Buy 1 {prod}")
                    p_buy = _CountingProvider(json.dumps({
                        "intent": "purchase",
                        "operation": "prepare_order",
                        "entity": {"type": "product", "selector": "id", "id": str(prod)},
                        "parameters": {"quantity": 1},
                    }))
                    exec_buy = chat_graph.Execution(
                        pool=pool, embedding_provider=None, scope={"customer": cust, "conversation": conv_b},
                        message_id=m_buy1, work=MemoryWork((0, datetime.now(timezone.utc), m_buy1), f"Buy 1 {prod}", time.monotonic() + 20, limiters, p_buy),
                    )
                    await graph.run(exec_buy)
                    buy_conf_id = exec_buy.confirmation_proposal["id"]

                    with _admin_conn() as admin:
                        admin.execute("update public.products set price = 590.00 where id = %s", (prod,))
                        m_buy2 = _insert_user_msg(admin, conv_b, "Yes")

                    ans_price = await graph.run(chat_graph.Execution(
                        pool=pool, embedding_provider=None, scope={"customer": cust, "conversation": conv_b},
                        message_id=m_buy2, work=MemoryWork((0, datetime.now(timezone.utc), m_buy2), "Yes", time.monotonic() + 20, limiters, p_buy),
                        confirmation_action=ConfirmationActionIn(confirmation_id=buy_conf_id, decision="confirm"),
                    ))
                    assert "state changed" in ans_price.answer.lower()
                    with _admin_conn() as admin:
                        assert admin.execute("select count(*) from public.orders where customer_id = %s", (cust,)).fetchone()[0] == 1
            finally:
                observability._REQUEST_ID.reset(token)

        asyncio.run(_run())
    finally:
        _cleanup_test_data(created_users, created_products)
