"""Phase 26 (T-26.2) PostgreSQL integration tests for ChatGraph confirmation integration."""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import psycopg
import pytest
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.core import observability
from app.core.checkpoint_pool import create_checkpoint_pool
from app.core.provider_concurrency import ProviderLimiters
from app.repositories import messages as messages_repo
from app.schemas.chat import ConfirmationActionIn
from app.services import chat as chat_service
from app.services import chat_graph, confirmations
from app.services.conversation_memory import MemoryWork
from tests.test_phase_9_memory import customers, fake_providers, user_headers

ADMIN_DATABASE_URL = os.environ["ADMIN_DATABASE_URL"]
DATABASE_URL = os.environ["DATABASE_URL"]


def _admin_conn():
    return psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5)


def _api_conn():
    return psycopg.connect(DATABASE_URL, connect_timeout=5)


def _create_user(cur) -> uuid.UUID:
    uid = uuid.uuid4()
    cur.execute(
        "insert into auth.users (id, email, raw_user_meta_data) values (%s, %s, '{}'::jsonb)",
        (uid, f"t26_2_{uid}@example.com"),
    )
    return uid


def _create_conversation(cur, user_id: uuid.UUID, title: str = "T-26.2 chat") -> uuid.UUID:
    return cur.execute(
        "insert into public.conversations (user_id, title) values (%s, %s) returning id",
        (user_id, title),
    ).fetchone()[0]


def _create_message(cur, conversation_id: uuid.UUID, role: str = "user", content: str = "Cancel my order") -> uuid.UUID:
    return cur.execute(
        "insert into public.messages (conversation_id, role, content, client_message_id) "
        "values (%s, %s, %s, %s) returning id",
        (conversation_id, role, content, uuid.uuid4() if role == "user" else None),
    ).fetchone()[0]


def _create_order(cur, customer_id: uuid.UUID, *, status: str = "confirmed", total: str = "499.00") -> uuid.UUID:
    return cur.execute(
        "insert into public.orders (customer_id, status, total, currency) values (%s, %s, %s, 'INR') returning id",
        (customer_id, status, total),
    ).fetchone()[0]


class _CountingPlanProvider:
    def __init__(self, plan_json: str):
        self.plan_json = plan_json
        self.planner_calls = 0
        self.synth_calls = 0

    def plan_request(self, *_args, **_kwargs):
        self.planner_calls += 1
        return self.plan_json

    def synthesize_response(self, *_args, **_kwargs):
        self.synth_calls += 1
        raise AssertionError("Deterministic Path A confirmation flow must not call synthesize_response")


def _cleanup_users(users: list[uuid.UUID]) -> None:
    if not users:
        return
    with _admin_conn() as admin:
        admin.autocommit = True
        admin.execute("delete from public.audit_logs where actor_id = any(%s)", (users,))
        admin.execute("delete from public.returns where customer_id = any(%s)", (users,))
        admin.execute("delete from public.payments where customer_id = any(%s)", (users,))
        admin.execute("delete from public.orders where customer_id = any(%s)", (users,))
        admin.execute("delete from auth.users where id = any(%s)", (users,))


def test_scoped_order_lock_state_versions_and_concurrent_changes():
    created_users: list[uuid.UUID] = []
    try:
        with _admin_conn() as admin:
            admin.autocommit = True
            cust = _create_user(admin)
            created_users.append(cust)
            conv = _create_conversation(admin, cust)

            # 1. Verify pending->confirmed, confirmed->processing, return-state, and financial-state mismatches
            for initial_status, mutate_sql_fn in (
                ("pending", lambda cur, oid: cur.execute("update public.orders set status = 'confirmed' where id = %s", (oid,))),
                ("confirmed", lambda cur, oid: cur.execute("update public.orders set status = 'processing' where id = %s", (oid,))),
                (
                    "delivered",
                    lambda cur, oid: cur.execute(
                        "insert into public.returns (order_id, customer_id, reason, status, inventory_disposition, client_request_id, request_fingerprint) "
                        "values (%s, %s, 'Damaged', 'requested', 'pending_inspection', %s, %s)",
                        (oid, cust, uuid.uuid4(), b"\x01" * 32),
                    ),
                ),
                (
                    "pending",
                    lambda cur, oid: cur.execute(
                        "insert into public.payments (order_id, customer_id, amount, currency, status, client_request_id, request_fingerprint) "
                        "values (%s, %s, 499.00, 'INR', 'succeeded', %s, %s)",
                        (oid, cust, uuid.uuid4(), b"\x01" * 32),
                    ),
                ),
            ):
                oid = _create_order(admin, cust, status=initial_status)
                msg = _create_message(admin, conv, "user", f"Cancel order {oid}")

                async def _prepare_and_fail(order_id=oid, user_msg=msg, mutator=mutate_sql_fn):
                    async with await psycopg.AsyncConnection.connect(DATABASE_URL) as conn:
                        async with conn.transaction():
                            async with conn.cursor() as cur:
                                created, _ = await confirmations.create_confirmation(
                                    cur,
                                    customer_id=cust,
                                    conversation_id=conv,
                                    user_message_id=user_msg,
                                    operation_type="cancel_order",
                                    parameters={"order_id": str(order_id), "reason": "Test"},
                                    client_request_id=uuid.uuid4(),
                                    target_resource_id=order_id,
                                )
                    with _admin_conn() as adm2:
                        adm2.autocommit = True
                        with adm2.cursor() as adm_cur:
                            mutator(adm_cur, order_id)
                    async with await psycopg.AsyncConnection.connect(DATABASE_URL) as conn:
                        async with conn.transaction():
                            async with conn.cursor() as cur:
                                with pytest.raises(confirmations.ConfirmationStateMismatchError):
                                    await confirmations.consume_confirmation(
                                        cur,
                                        customer_id=cust,
                                        confirmation_id=created["id"],
                                        conversation_id=conv,
                                        operation_type="cancel_order",
                                        parameters={"order_id": str(order_id), "reason": "Test"},
                                        target_resource_id=order_id,
                                    )

                asyncio.run(_prepare_and_fail())

            # 2. Concurrent resource-state change while confirmation waits on order FOR UPDATE lock
            oid_conc = _create_order(admin, cust, status="confirmed")
            msg_conc = _create_message(admin, conv, "user", f"Cancel order {oid_conc}")

            async def _create_conf():
                async with await psycopg.AsyncConnection.connect(DATABASE_URL) as conn:
                    async with conn.transaction():
                        async with conn.cursor() as cur:
                            row, _ = await confirmations.create_confirmation(
                                cur,
                                customer_id=cust,
                                conversation_id=conv,
                                user_message_id=msg_conc,
                                operation_type="cancel_order",
                                parameters={"order_id": str(oid_conc), "reason": "Concurrent"},
                                client_request_id=uuid.uuid4(),
                                target_resource_id=oid_conc,
                            )
                            return row

            conf_conc = asyncio.run(_create_conf())

            lock_acquired = threading.Event()
            release_lock = threading.Event()
            results: list[object] = []

            def _locker():
                with _admin_conn() as adm:
                    with adm.transaction():
                        adm.execute("select id from public.orders where id = %s for update", (oid_conc,)).fetchone()
                        lock_acquired.set()
                        release_lock.wait(timeout=5)
                        adm.execute("update public.orders set status = 'processing' where id = %s", (oid_conc,))

            def _consumer():
                assert lock_acquired.wait(timeout=5)

                async def _run():
                    async with await psycopg.AsyncConnection.connect(DATABASE_URL) as conn:
                        async with conn.transaction():
                            async with conn.cursor() as cur:
                                try:
                                    await confirmations.consume_confirmation(
                                        cur,
                                        customer_id=cust,
                                        confirmation_id=conf_conc["id"],
                                        conversation_id=conv,
                                        operation_type="cancel_order",
                                        parameters={"order_id": str(oid_conc), "reason": "Concurrent"},
                                        target_resource_id=oid_conc,
                                    )
                                    results.append("ok")
                                except Exception as exc:
                                    results.append(exc)

                asyncio.run(_run())

            t1 = threading.Thread(target=_locker)
            t2 = threading.Thread(target=_consumer)
            t1.start()
            t2.start()
            assert lock_acquired.wait(timeout=5)
            time.sleep(0.15)
            release_lock.set()
            t1.join(timeout=5)
            t2.join(timeout=5)
            assert len(results) == 1
            assert isinstance(results[0], confirmations.ConfirmationStateMismatchError)
    finally:
        _cleanup_users(created_users)


def test_expiry_while_waiting_for_lock_and_concurrent_duplicate_and_rollback():
    created_users: list[uuid.UUID] = []
    try:
        with _admin_conn() as admin:
            admin.autocommit = True
            cust = _create_user(admin)
            created_users.append(cust)
            conv = _create_conversation(admin, cust)
            oid = _create_order(admin, cust, status="confirmed")
            msg = _create_message(admin, conv, "user", "Cancel order")

            async def _make_conf(req_id: uuid.UUID):
                async with await psycopg.AsyncConnection.connect(DATABASE_URL) as conn:
                    async with conn.transaction():
                        async with conn.cursor() as cur:
                            row, _ = await confirmations.create_confirmation(
                                cur,
                                customer_id=cust,
                                conversation_id=conv,
                                user_message_id=msg,
                                operation_type="cancel_order",
                                parameters={"order_id": str(oid), "reason": None},
                                client_request_id=req_id,
                                target_resource_id=oid,
                            )
                            return row

            # 1. Expiry while waiting for lock: seed row as postgres with expires_at = clock_timestamp() + 350ms, hold lock for 0.6s
            conf_id_exp = uuid.uuid4()
            canonical = confirmations.canonicalize_parameters(
                "cancel_order",
                {"order_id": str(oid), "reason": None},
                target_resource_id=oid,
            )
            state_ver = asyncio.run(
                confirmations._resolve_authoritative_state_version(
                    admin,  # type: ignore[arg-type]
                    customer_id=cust,
                    operation_type="cancel_order",
                    target_resource_id=oid,
                    for_update=False,
                )
                if False
                else asyncio.sleep(0, result=None)
            )
            with _api_conn() as api_ro:
                order_row = api_ro.execute(
                    "select id, customer_id, status, total, currency, stock_restored_at, has_active_return, latest_payment_status, refund_state "
                    "from public.get_authoritative_order_state(%s::uuid, %s::uuid, false)",
                    (cust, oid),
                ).fetchone()
                state_ver = confirmations.compute_order_state_version(
                    {
                        "status": order_row[2],
                        "total": order_row[3],
                        "currency": order_row[4],
                        "stock_restored_at": order_row[5],
                        "has_active_return": order_row[6],
                        "latest_payment_status": order_row[7],
                        "refund_state": order_row[8],
                    }
                )
            admin.execute(
                "insert into public.pending_confirmations "
                "(id, customer_id, conversation_id, user_message_id, operation_type, target_resource_id, "
                "parameters_json, parameters_hash, expected_state_version, client_request_id, created_at, expires_at) "
                "select %s, %s, %s, %s, 'cancel_order', %s, %s::jsonb, %s, %s, %s, "
                "t - interval '10 minutes', t "
                "from (select pg_catalog.clock_timestamp() + interval '350 milliseconds' as t) s",
                (
                    conf_id_exp,
                    cust,
                    conv,
                    msg,
                    oid,
                    canonical.parameters_json,
                    canonical.parameters_hash,
                    state_ver,
                    uuid.uuid4(),
                ),
            )
            conf = {"id": conf_id_exp}
            lock_held = threading.Event()
            release = threading.Event()
            expiry_result: list[object] = []

            def _hold_conf_lock():
                with _admin_conn() as adm:
                    with adm.transaction():
                        adm.execute("select id from public.pending_confirmations where id = %s for update", (conf["id"],)).fetchone()
                        lock_held.set()
                        release.wait(timeout=5)

            def _wait_and_consume():
                assert lock_held.wait(timeout=5)

                async def _run():
                    # Transaction starts BEFORE expires_at, then blocks on FOR UPDATE until AFTER expires_at
                    async with await psycopg.AsyncConnection.connect(DATABASE_URL) as conn:
                        async with conn.transaction():
                            async with conn.cursor() as cur:
                                try:
                                    await confirmations.consume_confirmation(
                                        cur,
                                        customer_id=cust,
                                        confirmation_id=conf["id"],
                                        conversation_id=conv,
                                        operation_type="cancel_order",
                                        parameters={"order_id": str(oid), "reason": None},
                                        target_resource_id=oid,
                                    )
                                    expiry_result.append("ok")
                                except Exception as exc:
                                    expiry_result.append(exc)

                asyncio.run(_run())

            th1 = threading.Thread(target=_hold_conf_lock)
            th2 = threading.Thread(target=_wait_and_consume)
            th1.start()
            th2.start()
            assert lock_held.wait(timeout=5)
            time.sleep(0.6)
            release.set()
            th1.join(timeout=5)
            th2.join(timeout=5)
            assert len(expiry_result) == 1
            assert isinstance(expiry_result[0], confirmations.ConfirmationExpiredError)

            # 2. Consume/execute/finalize rollback on handler failure
            conf2 = asyncio.run(_make_conf(uuid.uuid4()))

            async def _rollback_test():
                async with await psycopg.AsyncConnection.connect(DATABASE_URL) as conn:
                    with pytest.raises(RuntimeError, match="boom"):
                        async with conn.transaction():
                            async with conn.cursor() as cur:
                                async def _failing_handler(_consumed):
                                    await cur.execute(
                                        "insert into public.messages (conversation_id, role, content, reply_to_message_id) "
                                        "values (%s, 'assistant', 'should rollback', %s)",
                                        (conv, msg),
                                    )
                                    raise RuntimeError("boom")

                                await confirmations.execute_with_confirmation(
                                    cur,
                                    customer_id=cust,
                                    confirmation_id=conf2["id"],
                                    conversation_id=conv,
                                    operation_type="cancel_order",
                                    parameters={"order_id": str(oid), "reason": None},
                                    handler=_failing_handler,
                                    target_resource_id=oid,
                                )

            asyncio.run(_rollback_test())
            row_after = admin.execute(
                "select status, consumed_at from public.pending_confirmations where id = %s",
                (conf2["id"],),
            ).fetchone()
            assert row_after == ("pending", None)
            rolled_back_msg = admin.execute(
                "select count(*) from public.messages where conversation_id = %s and content = 'should rollback'",
                (conv,),
            ).fetchone()[0]
            assert rolled_back_msg == 0

            # 3. Concurrent duplicate confirmation: at most one succeeds
            barrier = threading.Barrier(2)
            dup_outcomes: list[object] = []
            handler_calls = 0

            def _dup_worker():
                nonlocal handler_calls

                async def _run():
                    nonlocal handler_calls
                    async with await psycopg.AsyncConnection.connect(DATABASE_URL) as conn:
                        try:
                            async with conn.transaction():
                                async with conn.cursor() as cur:
                                    async def _ok_handler(_consumed):
                                        nonlocal handler_calls
                                        handler_calls += 1
                                        return {"ok": True}

                                    finalized, _ = await confirmations.execute_with_confirmation(
                                        cur,
                                        customer_id=cust,
                                        confirmation_id=conf2["id"],
                                        conversation_id=conv,
                                        operation_type="cancel_order",
                                        parameters={"order_id": str(oid), "reason": None},
                                        handler=_ok_handler,
                                        target_resource_id=oid,
                                    )
                                    dup_outcomes.append(("ok", finalized["status"]))
                        except Exception as exc:
                            dup_outcomes.append(exc)

                barrier.wait(timeout=5)
                asyncio.run(_run())

            w1 = threading.Thread(target=_dup_worker)
            w2 = threading.Thread(target=_dup_worker)
            w1.start()
            w2.start()
            w1.join(timeout=5)
            w2.join(timeout=5)
            assert sum(1 for item in dup_outcomes if isinstance(item, tuple)) == 1
            assert sum(1 for item in dup_outcomes if isinstance(item, confirmations.ConfirmationConflictError)) == 1
            assert handler_calls == 1
    finally:
        _cleanup_users(created_users)


def test_chatgraph_multiturn_confirmation_ui_payload_journey10_and_journey11():
    created_users: list[uuid.UUID] = []
    try:
        with _admin_conn() as admin:
            admin.autocommit = True
            cust = _create_user(admin)
            other_cust = _create_user(admin)
            created_users.extend([cust, other_cust])
            conv_a = _create_conversation(admin, cust, "Conv A")
            conv_b = _create_conversation(admin, cust, "Conv B")
            order_a = _create_order(admin, cust, status="confirmed")
            order_b = _create_order(admin, cust, status="confirmed")

        async def _run_all():
            token = observability._REQUEST_ID.set("test-t26-2")
            try:
                async with (
                    AsyncConnectionPool(DATABASE_URL, min_size=1, max_size=4) as pool,
                    create_checkpoint_pool(DATABASE_URL) as checkpoint_pool,
                ):
                    await _run_with_pools(pool, checkpoint_pool)
            finally:
                observability._REQUEST_ID.reset(token)

        async def _run_with_pools(pool, checkpoint_pool):
                graph = chat_graph.ChatGraph(checkpoint_pool)
                limiters = ProviderLimiters(
                    embedding_limit=1, generation_limit=1, rag_wait_seconds=2.0, ingestion_wait_seconds=2.0,
                )

                # Turn 1: Prepare confirmation in Conv A
                m1 = uuid.uuid4()
                with _admin_conn() as admin:
                    admin.autocommit = True
                    admin.execute(
                        "insert into public.messages (id, conversation_id, role, content, client_message_id) values (%s, %s, 'user', %s, %s)",
                        (m1, conv_a, f"Cancel order {order_a}", uuid.uuid4()),
                    )
                plan_json = json.dumps({
                    "intent": "order",
                    "operation": "cancel_order",
                    "entity": {"type": "order", "selector": "id", "id": str(order_a)},
                    "parameters": {"reason": "Changed mind"},
                })
                provider = _CountingPlanProvider(plan_json)
                exec_1 = chat_graph.Execution(
                    pool=pool,
                    embedding_provider=None,
                    scope={"customer": cust, "conversation": conv_a},
                    message_id=m1,
                    work=MemoryWork((0, datetime.now(timezone.utc), m1), f"Cancel order {order_a}", time.monotonic() + 20, limiters, provider),
                    enabled_confirmation_operations=frozenset({"cancel_order"}),
                )
                ans_1 = await graph.run(exec_1)
                assert provider.planner_calls == 1
                assert provider.synth_calls == 0
                assert exec_1.confirmation_proposal is not None
                conf_1_id = exec_1.confirmation_proposal["id"]
                assert str(conf_1_id) in ans_1.answer

                # Turn 2: Supersede with a new proposal in Conv A, then try old UI payload
                m2 = uuid.uuid4()
                with _admin_conn() as admin:
                    admin.autocommit = True
                    admin.execute(
                        "insert into public.messages (id, conversation_id, role, content, client_message_id) values (%s, %s, 'user', %s, %s)",
                        (m2, conv_a, f"Cancel order {order_a}", uuid.uuid4()),
                    )
                exec_2 = chat_graph.Execution(
                    pool=pool,
                    embedding_provider=None,
                    scope={"customer": cust, "conversation": conv_a},
                    message_id=m2,
                    work=MemoryWork((0, datetime.now(timezone.utc), m2), f"Cancel order {order_a}", time.monotonic() + 20, limiters, provider),
                    enabled_confirmation_operations=frozenset({"cancel_order"}),
                )
                await graph.run(exec_2)
                conf_2_id = exec_2.confirmation_proposal["id"]
                assert conf_2_id != conf_1_id

                # Old UI payload against newer confirmation must be rejected as superseded and NOT touch conf_2
                m_old_ui = uuid.uuid4()
                with _admin_conn() as admin:
                    admin.autocommit = True
                    admin.execute(
                        "insert into public.messages (id, conversation_id, role, content, client_message_id) values (%s, %s, 'user', 'Confirm', %s)",
                        (m_old_ui, conv_a, uuid.uuid4()),
                    )
                handler_count = 0

                async def _test_cancel_handler(_cur, consumed):
                    nonlocal handler_count
                    handler_count += 1
                    return {"cancelled_order_id": str(consumed["target_resource_id"])}

                async def _test_receipt_verifier(cur, verified_row):
                    if verified_row["status"] != "executed":
                        return None
                    return {"verified_order_id": str(verified_row["target_resource_id"])}

                exec_old_ui = chat_graph.Execution(
                    pool=pool,
                    embedding_provider=None,
                    scope={"customer": cust, "conversation": conv_a},
                    message_id=m_old_ui,
                    work=MemoryWork((0, datetime.now(timezone.utc), m_old_ui), "Confirm", time.monotonic() + 20, limiters, provider),
                    confirmation_action=ConfirmationActionIn(confirmation_id=conf_1_id, decision="confirm"),
                    confirmation_handlers={"cancel_order": _test_cancel_handler},
                    confirmation_receipt_verifiers={"cancel_order": _test_receipt_verifier},
                )
                ans_old = await graph.run(exec_old_ui)
                assert "superseded" in ans_old.answer.lower()
                assert handler_count == 0
                assert provider.planner_calls == 2  # 0 extra LLM calls

                # Journey 11: Create pending confirmation in Conv B; confirm Conv A via conversational "Yes, cancel it"
                m_b1 = uuid.uuid4()
                with _admin_conn() as admin:
                    admin.autocommit = True
                    admin.execute(
                        "insert into public.messages (id, conversation_id, role, content, client_message_id) values (%s, %s, 'user', %s, %s)",
                        (m_b1, conv_b, f"Cancel order {order_b}", uuid.uuid4()),
                    )
                plan_b = json.dumps({
                    "intent": "order",
                    "operation": "cancel_order",
                    "entity": {"type": "order", "selector": "id", "id": str(order_b)},
                    "parameters": {"reason": "Other conv"},
                })
                exec_b1 = chat_graph.Execution(
                    pool=pool,
                    embedding_provider=None,
                    scope={"customer": cust, "conversation": conv_b},
                    message_id=m_b1,
                    work=MemoryWork((0, datetime.now(timezone.utc), m_b1), f"Cancel order {order_b}", time.monotonic() + 20, limiters, _CountingPlanProvider(plan_b)),
                    enabled_confirmation_operations=frozenset({"cancel_order"}),
                )
                await graph.run(exec_b1)
                conf_b_id = exec_b1.confirmation_proposal["id"]

                # Confirm Conv A conversationally ("Yes, cancel it")
                m_yes = uuid.uuid4()
                with _admin_conn() as admin:
                    admin.autocommit = True
                    admin.execute(
                        "insert into public.messages (id, conversation_id, role, content, client_message_id) values (%s, %s, 'user', 'Yes, cancel it', %s)",
                        (m_yes, conv_a, uuid.uuid4()),
                    )
                exec_yes = chat_graph.Execution(
                    pool=pool,
                    embedding_provider=None,
                    scope={"customer": cust, "conversation": conv_a},
                    message_id=m_yes,
                    work=MemoryWork((0, datetime.now(timezone.utc), m_yes), "Yes, cancel it", time.monotonic() + 20, limiters, provider),
                    confirmation_handlers={"cancel_order": _test_cancel_handler},
                    confirmation_receipt_verifiers={"cancel_order": _test_receipt_verifier},
                )
                ans_yes = await graph.run(exec_yes)
                assert "confirmed and completed" in ans_yes.answer.lower()
                assert str(conf_2_id) in ans_yes.answer
                assert handler_count == 1
                assert provider.planner_calls == 2  # 0 LLM calls for confirmation!

                # Conv B confirmation must still be pending!
                with _admin_conn() as admin:
                    b_status = admin.execute("select status from public.pending_confirmations where id = %s", (conf_b_id,)).fetchone()[0]
                    assert b_status == "pending"

                # Journey 10 reconciliation: simulate assistant persistence failure after m_yes committed,
                # then retry with SAME m_yes (API restart = fresh ChatGraph instance)
                graph_restarted = chat_graph.ChatGraph(checkpoint_pool)
                exec_retry = chat_graph.Execution(
                    pool=pool,
                    embedding_provider=None,
                    scope={"customer": cust, "conversation": conv_a},
                    message_id=m_yes,
                    work=MemoryWork((0, datetime.now(timezone.utc), m_yes), "Yes, cancel it", time.monotonic() + 20, limiters, provider),
                    confirmation_handlers={"cancel_order": _test_cancel_handler},
                    confirmation_receipt_verifiers={"cancel_order": _test_receipt_verifier},
                )
                ans_retry = await graph_restarted.run(exec_retry)
                assert "confirmed and completed" in ans_retry.answer.lower()
                assert str(conf_2_id) in ans_retry.answer
                assert handler_count == 1  # NEVER executed a second time!
                assert provider.planner_calls == 2  # 0 LLM calls!

                # Replay of consumed confirmation on a NEW message must be rejected!
                m_replay = uuid.uuid4()
                with _admin_conn() as admin:
                    admin.autocommit = True
                    admin.execute(
                        "insert into public.messages (id, conversation_id, role, content, client_message_id) values (%s, %s, 'user', 'Confirm', %s)",
                        (m_replay, conv_a, uuid.uuid4()),
                    )
                exec_replay = chat_graph.Execution(
                    pool=pool,
                    embedding_provider=None,
                    scope={"customer": cust, "conversation": conv_a},
                    message_id=m_replay,
                    work=MemoryWork((0, datetime.now(timezone.utc), m_replay), "Confirm", time.monotonic() + 20, limiters, provider),
                    confirmation_action=ConfirmationActionIn(confirmation_id=conf_2_id, decision="confirm"),
                    confirmation_handlers={"cancel_order": _test_cancel_handler},
                )
                ans_replay = await graph_restarted.run(exec_replay)
                assert "already been used" in ans_replay.answer.lower()
                assert handler_count == 1

                # Missing/inconsistent receipt verifier fails closed
                exec_bad_receipt = chat_graph.Execution(
                    pool=pool,
                    embedding_provider=None,
                    scope={"customer": cust, "conversation": conv_a},
                    message_id=m_yes,
                    work=MemoryWork((0, datetime.now(timezone.utc), m_yes), "Yes, cancel it", time.monotonic() + 20, limiters, provider),
                    confirmation_receipt_verifiers={"cancel_order": lambda _c, _r: asyncio.sleep(0, result=None)},
                )
                ans_bad_receipt = await graph_restarted.run(exec_bad_receipt)
                assert "could not verify" in ans_bad_receipt.answer.lower()

                # Explicit rejection ("No") in Conv B cancels only Conv B's confirmation
                m_b_no = uuid.uuid4()
                with _admin_conn() as admin:
                    admin.autocommit = True
                    admin.execute(
                        "insert into public.messages (id, conversation_id, role, content, client_message_id) values (%s, %s, 'user', 'No', %s)",
                        (m_b_no, conv_b, uuid.uuid4()),
                    )
                exec_b_no = chat_graph.Execution(
                    pool=pool,
                    embedding_provider=None,
                    scope={"customer": cust, "conversation": conv_b},
                    message_id=m_b_no,
                    work=MemoryWork((0, datetime.now(timezone.utc), m_b_no), "No", time.monotonic() + 20, limiters, provider),
                )
                ans_b_no = await graph_restarted.run(exec_b_no)
                assert "cancelled" in ans_b_no.answer.lower()
                with _admin_conn() as admin:
                    b_status_after = admin.execute("select status from public.pending_confirmations where id = %s", (conf_b_id,)).fetchone()[0]
                    assert b_status_after == "cancelled"

                # Foreign customer cannot act on Conv A confirmation
                m_foreign = uuid.uuid4()
                exec_foreign = chat_graph.Execution(
                    pool=pool,
                    embedding_provider=None,
                    scope={"customer": other_cust, "conversation": conv_a},
                    message_id=m_foreign,
                    work=MemoryWork((0, datetime.now(timezone.utc), m_foreign), "Confirm", time.monotonic() + 20, limiters, provider),
                    confirmation_action=ConfirmationActionIn(confirmation_id=conf_2_id, decision="confirm"),
                )
                with pytest.raises(Exception):
                    await graph_restarted.run(exec_foreign)

        asyncio.run(_run_all())
    finally:
        _cleanup_users(created_users)


def test_http_sse_explicit_payload_and_replay_recovery(client, customers, fake_providers):
    cust, _ = customers
    conv_id = uuid.uuid4()
    client_msg_id = uuid.uuid4()
    fake_conf_id = uuid.uuid4()

    # Explicit UI payload for a non-existent/unowned confirmation fails closed via SSE without calling LLM
    res = client.post(
        f"/conversations/{conv_id}/messages",
        headers=user_headers(cust.access_token),
        json={
            "client_message_id": str(client_msg_id),
            "message": "Confirm",
            "confirmation": {
                "confirmation_id": str(fake_conf_id),
                "decision": "confirm",
            },
        },
    )
    assert res.status_code == 200
    assert "not found" in res.text.lower() or "unavailable" in res.text.lower() or "could not" in res.text.lower()

    # Duplicate client_message_id replays the committed assistant message without re-running the graph
    replay = client.post(
        f"/conversations/{conv_id}/messages",
        headers=user_headers(cust.access_token),
        json={
            "client_message_id": str(client_msg_id),
            "message": "Confirm",
            "confirmation": {
                "confirmation_id": str(fake_conf_id),
                "decision": "confirm",
            },
        },
    )
    assert replay.status_code == 200
    assert "assistant_message" in replay.text
