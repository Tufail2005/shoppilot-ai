"""Phase 26 (T-26.5) PostgreSQL integration tests for confirmed AI ticket creation."""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import psycopg
from psycopg_pool import AsyncConnectionPool

from app.core import observability
from app.core.checkpoint_pool import create_checkpoint_pool
from app.core.provider_concurrency import ProviderLimiters
from app.schemas.chat import ConfirmationActionIn
from app.schemas.orders import OrderCreateItemIn
from app.services import chat_graph, confirmations as confirmations_service, orders as orders_service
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
        (uid, f"t26_5_{uid}@example.com"),
    )
    return uid


def _create_conversation(cur, user_id: uuid.UUID) -> uuid.UUID:
    return cur.execute(
        "insert into public.conversations (user_id, title) values (%s, 'T-26.5 Test') returning id",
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
    sku = f"T265-{uuid.uuid4().hex[:8].upper()}"
    return cur.execute(
        "insert into public.products (sku, name, description, category, price, currency, stock) "
        "values (%s, 'T265 Kettle', 'Electric kettle', 'Home', %s, %s, %s) returning id",
        (sku, Decimal(price), currency, stock),
    ).fetchone()[0]


async def _create_order_via_service(pool, cust_id: uuid.UUID, prod_id: uuid.UUID, qty: int = 1) -> uuid.UUID:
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
            admin.execute("delete from shoppilot_ticket.jobs where ticket_id in (select id from public.tickets where customer_id = %s)", (uid,))
            admin.execute("delete from public.audit_logs where actor_id = %s", (uid,))
            admin.execute("delete from public.pending_confirmations where customer_id = %s", (uid,))
            admin.execute("delete from public.tickets where customer_id = %s", (uid,))
            admin.execute("delete from public.orders where customer_id = %s", (uid,))
            admin.execute("delete from public.conversations where user_id = %s", (uid,))
            admin.execute("delete from auth.users where id = %s", (uid,))
        for pid in created_products:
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
        raise AssertionError("Deterministic Path A must not call synthesize_response")


async def _run_graph_turn(
    *,
    graph: chat_graph.ChatGraph,
    pool,
    cust: uuid.UUID,
    conv: uuid.UUID,
    msg_id: uuid.UUID,
    question: str,
    provider,
    confirmation_action: ConfirmationActionIn | None = None,
) -> tuple[chat_graph.Execution, object]:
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
        confirmation_action=confirmation_action,
    )
    answer = await graph.run(execution)
    return execution, answer


def test_confirmed_ticket_creation_duplicate_prevention_and_journey10():
    created_users: list[uuid.UUID] = []
    created_products: list[uuid.UUID] = []
    try:
        with _admin_conn() as admin:
            cust = _create_user(admin)
            created_users.append(cust)
            conv = _create_conversation(admin, cust)
            prod = _create_product(admin)
            created_products.append(prod)

        async def _run():
            token = observability._REQUEST_ID.set("test-t26-5-main")
            try:
                async with (
                    AsyncConnectionPool(DATABASE_URL, min_size=1, max_size=4) as pool,
                    create_checkpoint_pool(DATABASE_URL) as checkpoint_pool,
                ):
                    order_id = await _create_order_via_service(pool, cust, prod)
                    graph = chat_graph.ChatGraph(checkpoint_pool)

                    # 1. Natural-language damaged order request -> prepare confirmation
                    plan_damaged = json.dumps({
                        "intent": "ticket",
                        "operation": "create_ticket",
                        "entity": {"type": "order", "selector": "latest"},
                        "parameters": {
                            "subject": "Order arrived damaged",
                            "description": "My parcel arrived damaged with a cracked lid",
                        },
                    })
                    provider = _CountingProvider(plan_damaged)
                    with _admin_conn() as admin:
                        m1 = _insert_user_msg(admin, conv, "My order arrived damaged")
                    ex1, ans1 = await _run_graph_turn(
                        graph=graph, pool=pool, cust=cust, conv=conv, msg_id=m1,
                        question="My order arrived damaged", provider=provider,
                    )
                    assert ex1.route == "prepare_confirmation"
                    assert ex1.confirmation_proposal is not None
                    conf_id = ex1.confirmation_proposal["id"]
                    assert provider.planner_calls == 1
                    assert provider.synth_calls == 0

                    # 2. Confirm -> creates ticket + ticket_jobs + verifies receipt
                    with _admin_conn() as admin:
                        m2 = _insert_user_msg(admin, conv, "Yes")
                    ex2, ans2 = await _run_graph_turn(
                        graph=graph, pool=pool, cust=cust, conv=conv, msg_id=m2,
                        question="Yes", provider=provider,
                        confirmation_action=ConfirmationActionIn(confirmation_id=conf_id, decision="confirm"),
                    )
                    assert ex2.route == "handle_confirmation"
                    assert isinstance(ex2.response, chat_graph.ConfirmationOutcomeNotice)
                    assert ex2.response.outcome == "executed"
                    receipt = ex2.response.receipt
                    assert receipt is not None
                    ticket_id = uuid.UUID(receipt["ticket_id"])
                    assert receipt["order_id"] == str(order_id)
                    assert receipt["assigned_to_type"] == "ai"
                    assert str(ticket_id) in ans2.answer
                    assert provider.planner_calls == 1  # zero extra planner calls for confirm
                    assert provider.synth_calls == 0

                    with _admin_conn() as admin:
                        t_row = admin.execute(
                            "select customer_id, order_id, status, assigned_to_type from public.tickets where id = %s",
                            (ticket_id,),
                        ).fetchone()
                        assert t_row == (cust, order_id, "open", "ai")
                        job_count = admin.execute(
                            "select count(*) from shoppilot_ticket.jobs where ticket_id = %s",
                            (ticket_id,),
                        ).fetchone()[0]
                        assert job_count == 1

                    # 3. Journey 10 replay with same response_message_id (m2) -> no duplicate ticket
                    ex2_replay, ans2_replay = await _run_graph_turn(
                        graph=graph, pool=pool, cust=cust, conv=conv, msg_id=m2,
                        question="Yes", provider=provider,
                        confirmation_action=ConfirmationActionIn(confirmation_id=conf_id, decision="confirm"),
                    )
                    assert ex2_replay.route == "handle_confirmation"
                    assert ex2_replay.response.receipt["ticket_id"] == str(ticket_id)

                    # 4. Duplicate open-ticket detection on same order & issue
                    with _admin_conn() as admin:
                        m3 = _insert_user_msg(admin, conv, "My parcel arrived damaged")
                    ex3, ans3 = await _run_graph_turn(
                        graph=graph, pool=pool, cust=cust, conv=conv, msg_id=m3,
                        question="My parcel arrived damaged", provider=provider,
                    )
                    assert ex3.route == "resolution_failure"
                    assert str(ticket_id) in ans3.answer

                    # 5. Legitimate unrelated issue on same order is allowed
                    plan_payment = json.dumps({
                        "intent": "ticket",
                        "operation": "create_ticket",
                        "entity": {"type": "order", "selector": "latest"},
                        "parameters": {
                            "subject": "I need help with my payment",
                            "description": "My card was charged twice for this order",
                        },
                    })
                    provider_pay = _CountingProvider(plan_payment)
                    with _admin_conn() as admin:
                        m4 = _insert_user_msg(admin, conv, "I need help with my payment")
                    ex4, _ = await _run_graph_turn(
                        graph=graph, pool=pool, cust=cust, conv=conv, msg_id=m4,
                        question="I need help with my payment", provider=provider_pay,
                    )
                    assert ex4.route == "prepare_confirmation"
                    conf2_id = ex4.confirmation_proposal["id"]
                    with _admin_conn() as admin:
                        m5 = _insert_user_msg(admin, conv, "Yes")
                    ex5, _ = await _run_graph_turn(
                        graph=graph, pool=pool, cust=cust, conv=conv, msg_id=m5,
                        question="Yes", provider=provider_pay,
                        confirmation_action=ConfirmationActionIn(confirmation_id=conf2_id, decision="confirm"),
                    )
                    assert ex5.route == "handle_confirmation"
                    assert ex5.response.receipt["ticket_id"] != str(ticket_id)
            finally:
                observability._REQUEST_ID.reset(token)

        asyncio.run(_run())
    finally:
        _cleanup_test_data(created_users, created_products)


def test_ticket_rejection_expiry_supersession_missing_details_foreign_order_and_isolation():
    created_users: list[uuid.UUID] = []
    created_products: list[uuid.UUID] = []
    try:
        with _admin_conn() as admin:
            cust1 = _create_user(admin)
            cust2 = _create_user(admin)
            created_users.extend([cust1, cust2])
            conv1a = _create_conversation(admin, cust1)
            conv1b = _create_conversation(admin, cust1)
            prod = _create_product(admin)
            created_products.append(prod)

        async def _run():
            token = observability._REQUEST_ID.set("test-t26-5-neg")
            try:
                async with (
                    AsyncConnectionPool(DATABASE_URL, min_size=1, max_size=4) as pool,
                    create_checkpoint_pool(DATABASE_URL) as checkpoint_pool,
                ):
                    foreign_order = await _create_order_via_service(pool, cust2, prod)
                    graph = chat_graph.ChatGraph(checkpoint_pool)

                    # Missing subject -> clarify without fabricating
                    plan_missing = json.dumps({
                        "intent": "ticket",
                        "operation": "create_ticket",
                        "entity": {"type": "none", "selector": "none"},
                        "parameters": {},
                    })
                    with _admin_conn() as admin:
                        m_miss = _insert_user_msg(admin, conv1a, "Create a support ticket.")
                    ex_miss, _ = await _run_graph_turn(
                        graph=graph, pool=pool, cust=cust1, conv=conv1a, msg_id=m_miss,
                        question="Create a support ticket.", provider=_CountingProvider(plan_missing),
                    )
                    assert ex_miss.route == "clarify"
                    assert ex_miss.confirmation_proposal is None

                    # Foreign order rejection
                    plan_foreign = json.dumps({
                        "intent": "ticket",
                        "operation": "create_ticket",
                        "entity": {"type": "order", "selector": "id", "id": str(foreign_order)},
                        "parameters": {"subject": "Wrong item", "description": "Wrong item"},
                    })
                    with _admin_conn() as admin:
                        m_for = _insert_user_msg(admin, conv1a, f"Open ticket for {foreign_order}")
                    ex_for, _ = await _run_graph_turn(
                        graph=graph, pool=pool, cust=cust1, conv=conv1a, msg_id=m_for,
                        question=f"Open ticket for {foreign_order}", provider=_CountingProvider(plan_foreign),
                    )
                    assert ex_for.route == "resolution_failure"
                    assert ex_for.confirmation_proposal is None

                    # Prepare in conv1a, verify Journey 11 isolation in conv1b
                    plan_valid = json.dumps({
                        "intent": "ticket",
                        "operation": "create_ticket",
                        "entity": {"type": "none", "selector": "none"},
                        "parameters": {"subject": "Wrong product", "description": "Received wrong item"},
                    })
                    with _admin_conn() as admin:
                        m_prep = _insert_user_msg(admin, conv1a, "I received the wrong product")
                    ex_prep, _ = await _run_graph_turn(
                        graph=graph, pool=pool, cust=cust1, conv=conv1a, msg_id=m_prep,
                        question="I received the wrong product", provider=_CountingProvider(plan_valid),
                    )
                    conf_a = ex_prep.confirmation_proposal["id"]

                    # Generic "Yes" in conv1b must clarify (Journey 11)
                    with _admin_conn() as admin:
                        m_b = _insert_user_msg(admin, conv1b, "Yes")
                    ex_b, _ = await _run_graph_turn(
                        graph=graph, pool=pool, cust=cust1, conv=conv1b, msg_id=m_b,
                        question="Yes", provider=_CountingProvider(plan_valid),
                    )
                    assert ex_b.route == "clarify"

                    # Reject in conv1a
                    with _admin_conn() as admin:
                        m_rej = _insert_user_msg(admin, conv1a, "No")
                    ex_rej, _ = await _run_graph_turn(
                        graph=graph, pool=pool, cust=cust1, conv=conv1a, msg_id=m_rej,
                        question="No", provider=_CountingProvider(plan_valid),
                        confirmation_action=ConfirmationActionIn(confirmation_id=conf_a, decision="cancel"),
                    )
                    assert ex_rej.response.outcome == "cancelled"

                    # Supersede old confirmation with a new one, then verify old card is superseded
                    with _admin_conn() as admin:
                        m_p1 = _insert_user_msg(admin, conv1a, "Wrong product 1")
                    ex_p1, _ = await _run_graph_turn(
                        graph=graph, pool=pool, cust=cust1, conv=conv1a, msg_id=m_p1,
                        question="Wrong product 1", provider=_CountingProvider(plan_valid),
                    )
                    old_conf = ex_p1.confirmation_proposal["id"]

                    with _admin_conn() as admin:
                        m_p2 = _insert_user_msg(admin, conv1a, "Wrong product 2")
                    ex_p2, _ = await _run_graph_turn(
                        graph=graph, pool=pool, cust=cust1, conv=conv1a, msg_id=m_p2,
                        question="Wrong product 2", provider=_CountingProvider(plan_valid),
                    )
                    new_conf = ex_p2.confirmation_proposal["id"]
                    assert new_conf != old_conf

                    with _admin_conn() as admin:
                        m_old_try = _insert_user_msg(admin, conv1a, "Confirm old")
                    ex_old, _ = await _run_graph_turn(
                        graph=graph, pool=pool, cust=cust1, conv=conv1a, msg_id=m_old_try,
                        question="Confirm old", provider=_CountingProvider(plan_valid),
                        confirmation_action=ConfirmationActionIn(confirmation_id=old_conf, decision="confirm"),
                    )
                    assert ex_old.response.outcome == "superseded"

                    # Insert an already-expired pending confirmation as admin after cancelling new_conf
                    with _admin_conn() as admin:
                        admin.execute("update public.pending_confirmations set status = 'cancelled' where id = %s", (new_conf,))
                        exp_conf = uuid.uuid4()
                        past = datetime.now(timezone.utc) - timedelta(minutes=1)
                        canonical_exp = confirmations_service.canonicalize_parameters(
                            "create_ticket",
                            {"subject": "Wrong product", "body": "Received wrong item", "order_id": None},
                        )
                        admin.execute(
                            "insert into public.pending_confirmations "
                            "(id, customer_id, conversation_id, user_message_id, operation_type, target_resource_id, "
                            "parameters_json, parameters_hash, expected_state_version, created_at, expires_at, client_request_id) "
                            "values (%s, %s, %s, %s, 'create_ticket', null, %s::jsonb, %s, null, %s, %s, %s)",
                            (
                                exp_conf, cust1, conv1a, m_p2,
                                canonical_exp.parameters_json, canonical_exp.parameters_hash,
                                past - timedelta(minutes=10), past, uuid.uuid4(),
                            ),
                        )
                        m_exp = _insert_user_msg(admin, conv1a, "Yes")
                    ex_exp, _ = await _run_graph_turn(
                        graph=graph, pool=pool, cust=cust1, conv=conv1a, msg_id=m_exp,
                        question="Yes", provider=_CountingProvider(plan_valid),
                        confirmation_action=ConfirmationActionIn(confirmation_id=exp_conf, decision="confirm"),
                    )
                    assert ex_exp.response.outcome == "expired"

                    with _admin_conn() as admin:
                        cnt = admin.execute(
                            "select count(*) from public.tickets where customer_id = %s",
                            (cust1,),
                        ).fetchone()[0]
                        assert cnt == 0
            finally:
                observability._REQUEST_ID.reset(token)

        asyncio.run(_run())
    finally:
        _cleanup_test_data(created_users, created_products)


def test_concurrent_duplicate_ticket_creation_prevented_under_lock():
    created_users: list[uuid.UUID] = []
    created_products: list[uuid.UUID] = []
    try:
        with _admin_conn() as admin:
            cust = _create_user(admin)
            created_users.append(cust)
            conv1 = _create_conversation(admin, cust)
            conv2 = _create_conversation(admin, cust)
            prod = _create_product(admin)
            created_products.append(prod)

        async def _run():
            token = observability._REQUEST_ID.set("test-t26-5-conc")
            try:
                async with (
                    AsyncConnectionPool(DATABASE_URL, min_size=2, max_size=6) as pool,
                    create_checkpoint_pool(DATABASE_URL) as checkpoint_pool,
                ):
                    order_id = await _create_order_via_service(pool, cust, prod)
                    graph = chat_graph.ChatGraph(checkpoint_pool)
                    plan_json = json.dumps({
                        "intent": "ticket",
                        "operation": "create_ticket",
                        "entity": {"type": "order", "selector": "id", "id": str(order_id)},
                        "parameters": {
                            "subject": "Order arrived damaged",
                            "description": "Damaged item on arrival",
                        },
                    })
                    with _admin_conn() as admin:
                        m1 = _insert_user_msg(admin, conv1, f"Order {order_id} arrived damaged")
                        m2 = _insert_user_msg(admin, conv2, f"Order {order_id} arrived damaged")

                    ex1, _ = await _run_graph_turn(
                        graph=graph, pool=pool, cust=cust, conv=conv1, msg_id=m1,
                        question=f"Order {order_id} arrived damaged", provider=_CountingProvider(plan_json),
                    )
                    ex2, _ = await _run_graph_turn(
                        graph=graph, pool=pool, cust=cust, conv=conv2, msg_id=m2,
                        question=f"Order {order_id} arrived damaged", provider=_CountingProvider(plan_json),
                    )
                    c1 = ex1.confirmation_proposal["id"]
                    c2 = ex2.confirmation_proposal["id"]

                    with _admin_conn() as admin:
                        mc1 = _insert_user_msg(admin, conv1, "Yes")
                        mc2 = _insert_user_msg(admin, conv2, "Yes")

                    res1, res2 = await asyncio.gather(
                        _run_graph_turn(
                            graph=graph, pool=pool, cust=cust, conv=conv1, msg_id=mc1,
                            question="Yes", provider=_CountingProvider(plan_json),
                            confirmation_action=ConfirmationActionIn(confirmation_id=c1, decision="confirm"),
                        ),
                        _run_graph_turn(
                            graph=graph, pool=pool, cust=cust, conv=conv2, msg_id=mc2,
                            question="Yes", provider=_CountingProvider(plan_json),
                            confirmation_action=ConfirmationActionIn(confirmation_id=c2, decision="confirm"),
                        ),
                    )
                    outcomes = sorted([res1[0].response.outcome, res2[0].response.outcome])
                    assert outcomes == ["duplicate_ticket", "executed"]

                    with _admin_conn() as admin:
                        cnt = admin.execute(
                            "select count(*) from public.tickets where customer_id = %s and order_id = %s",
                            (cust, order_id),
                        ).fetchone()[0]
                        assert cnt == 1
            finally:
                observability._REQUEST_ID.reset(token)

        asyncio.run(_run())
    finally:
        _cleanup_test_data(created_users, created_products)
