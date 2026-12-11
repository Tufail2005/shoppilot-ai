"""Phase 26 (T-26.1) PostgreSQL acceptance tests for durable confirmation service."""

from __future__ import annotations

import asyncio
import hashlib
import os
import threading
import uuid
from datetime import datetime, timedelta, timezone

import psycopg
from psycopg.errors import CheckViolation, InsufficientPrivilege
import pytest

from app.services import chat_graph, confirmations
from tests.test_phase_9_memory import customers, fake_providers, send, success

ADMIN_DATABASE_URL = os.environ["ADMIN_DATABASE_URL"]
DATABASE_URL = os.environ["DATABASE_URL"]


def _admin_conn():
    return psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5)


def _api_conn():
    return psycopg.connect(DATABASE_URL, connect_timeout=5)


async def _async_api_conn():
    return await psycopg.AsyncConnection.connect(DATABASE_URL, connect_timeout=5)


def _create_user(cur, role: str = "customer") -> uuid.UUID:
    uid = uuid.uuid4()
    cur.execute(
        "insert into auth.users (id, email, raw_user_meta_data) values (%s, %s, '{}'::jsonb)",
        (uid, f"t26_1_{uid}@example.com"),
    )
    if role != "customer":
        cur.execute("update public.profiles set role = %s where id = %s", (role, uid))
    return uid


def _create_conversation(cur, user_id: uuid.UUID, title: str = "T-26.1 chat") -> uuid.UUID:
    return cur.execute(
        "insert into public.conversations (user_id, title) values (%s, %s) returning id",
        (user_id, title),
    ).fetchone()[0]


def _create_message(
    cur,
    conversation_id: uuid.UUID,
    role: str = "user",
    content: str = "Cancel order",
    *,
    reply_to: uuid.UUID | None = None,
) -> uuid.UUID:
    if role == "user":
        return cur.execute(
            "insert into public.messages (conversation_id, role, content, client_message_id) "
            "values (%s, 'user', %s, %s) returning id",
            (conversation_id, content, uuid.uuid4()),
        ).fetchone()[0]
    return cur.execute(
        "insert into public.messages (conversation_id, role, content, reply_to_message_id) "
        "values (%s, %s, %s, %s) returning id",
        (conversation_id, role, content, reply_to),
    ).fetchone()[0]


def _create_order(cur, customer_id: uuid.UUID, *, status: str = "confirmed", total: str = "499.00", currency: str = "INR") -> uuid.UUID:
    return cur.execute(
        "insert into public.orders (customer_id, status, total, currency) values (%s, %s, %s, %s) returning id",
        (customer_id, status, total, currency),
    ).fetchone()[0]


def test_initial_record_integrity_and_finalization_privileges():
    created_users: list[uuid.UUID] = []
    try:
        with _admin_conn() as admin, _api_conn() as api:
            admin.autocommit = True
            cust = _create_user(admin)
            created_users.append(cust)
            conv = _create_conversation(admin, cust)
            user_msg = _create_message(admin, conv, "user", "Cancel my order")
            asst_msg = _create_message(admin, conv, "assistant", "Are you sure?", reply_to=user_msg)
            digest = hashlib.sha256(b"{}").digest()

            # 1. shoppilot_api cannot insert initial confirmed/executed/failed/cancelled rows
            for bad_status, consumed_at in (
                ("confirmed", datetime.now(timezone.utc)),
                ("executed", datetime.now(timezone.utc)),
                ("failed", datetime.now(timezone.utc)),
                ("cancelled", None),
                ("superseded", None),
            ):
                with pytest.raises(CheckViolation):
                    api.execute(
                        "insert into public.pending_confirmations "
                        "(customer_id, conversation_id, user_message_id, operation_type, target_resource_id, "
                        "parameters_json, parameters_hash, expected_state_version, status, consumed_at, client_request_id) "
                        "values (%s, %s, %s, 'create_ticket', null, '{}'::jsonb, %s, null, %s, %s, %s)",
                        (cust, conv, user_msg, digest, bad_status, consumed_at, uuid.uuid4()),
                    )
                api.rollback()

            # 2. shoppilot_api cannot fabricate consumed_at even on pending
            with pytest.raises(CheckViolation):
                api.execute(
                    "insert into public.pending_confirmations "
                    "(customer_id, conversation_id, user_message_id, operation_type, target_resource_id, "
                    "parameters_json, parameters_hash, expected_state_version, consumed_at, client_request_id) "
                    "values (%s, %s, %s, 'create_ticket', null, '{}'::jsonb, %s, null, %s, %s)",
                    (cust, conv, user_msg, digest, datetime.now(timezone.utc), uuid.uuid4()),
                )
            api.rollback()

            # 3. shoppilot_api cannot fabricate backdated or future-dated created_at/expires_at
            bad_created = datetime.now(timezone.utc) - timedelta(hours=1)
            with pytest.raises(CheckViolation):
                api.execute(
                    "insert into public.pending_confirmations "
                    "(customer_id, conversation_id, user_message_id, operation_type, target_resource_id, "
                    "parameters_json, parameters_hash, expected_state_version, created_at, expires_at, client_request_id) "
                    "values (%s, %s, %s, 'create_ticket', null, '{}'::jsonb, %s, null, %s, %s, %s)",
                    (cust, conv, user_msg, digest, bad_created, bad_created + timedelta(minutes=10), uuid.uuid4()),
                )
            api.rollback()

            # 4. Assistant message cannot be originating user_message_id
            with pytest.raises(CheckViolation):
                api.execute(
                    "insert into public.pending_confirmations "
                    "(customer_id, conversation_id, user_message_id, operation_type, target_resource_id, "
                    "parameters_json, parameters_hash, expected_state_version, client_request_id) "
                    "values (%s, %s, %s, 'create_ticket', null, '{}'::jsonb, %s, null, %s)",
                    (cust, conv, asst_msg, digest, uuid.uuid4()),
                )
            api.rollback()

            # 5. finalize_pending_confirmation has SECURITY DEFINER, empty search_path, API-only EXECUTE
            meta = admin.execute(
                "select prosecdef, proconfig, pg_get_userbyid(proowner) "
                "from pg_proc where oid = 'public.finalize_pending_confirmation(uuid,uuid,uuid,text)'::regprocedure"
            ).fetchone()
            assert meta == (True, ['search_path=""'], "postgres")
            exec_roles = admin.execute(
                "select array_agg(rolname order by rolname) from pg_roles "
                "where not rolsuper and rolname <> 'postgres' "
                "and has_function_privilege(oid, 'public.finalize_pending_confirmation(uuid,uuid,uuid,text)'::regprocedure, 'EXECUTE')"
            ).fetchone()[0]
            assert exec_roles == ["shoppilot_api"]

            # 6. shoppilot_api still has no direct UPDATE/DELETE on public.pending_confirmations
            with pytest.raises(InsufficientPrivilege):
                api.execute("update public.pending_confirmations set status = 'executed'")
            api.rollback()
    finally:
        if created_users:
            with _admin_conn() as cleanup, cleanup.transaction():
                cleanup.execute("delete from public.audit_logs where actor_id = any(%s)", (created_users,))
                cleanup.execute("delete from public.orders where customer_id = any(%s)", (created_users,))
                cleanup.execute("delete from auth.users where id = any(%s)", (created_users,))


def test_confirmation_service_lifecycle_state_version_and_rollback():
    created_users: list[uuid.UUID] = []

    async def _run():
        with _admin_conn() as admin:
            admin.autocommit = True
            cust_a = _create_user(admin)
            cust_b = _create_user(admin)
            created_users.extend([cust_a, cust_b])
            conv_a = _create_conversation(admin, cust_a, "Conv A")
            msg_a = _create_message(admin, conv_a, "user", "Cancel my order")
            order_a = _create_order(admin, cust_a, status="confirmed", total="399.00")

        async with await _async_api_conn() as conn:
            req_id = uuid.uuid4()
            params = {"order_id": str(order_a), "reason": "Ordered by mistake"}

            # Capability restriction: simulate_payment blocked
            async with conn.transaction():
                async with conn.cursor() as cur:
                    with pytest.raises(confirmations.ConfirmationCapabilityDeniedError):
                        await confirmations.create_confirmation(
                            cur,
                            customer_id=cust_a,
                            conversation_id=conv_a,
                            user_message_id=msg_a,
                            operation_type="simulate_payment",
                            parameters={"order_id": str(order_a)},
                            target_resource_id=order_a,
                            client_request_id=uuid.uuid4(),
                        )

            # Create confirmation & verify 10-min TTL + idempotency
            async with conn.transaction():
                async with conn.cursor() as cur:
                    created, is_new = await confirmations.create_confirmation(
                        cur,
                        customer_id=cust_a,
                        conversation_id=conv_a,
                        user_message_id=msg_a,
                        operation_type="cancel_order",
                        parameters=params,
                        target_resource_id=order_a,
                        client_request_id=req_id,
                    )
                    assert is_new is True
                    assert created["status"] == "pending"
                    assert created["expires_at"] - created["created_at"] == timedelta(minutes=10)

                    replayed, is_new_2 = await confirmations.create_confirmation(
                        cur,
                        customer_id=cust_a,
                        conversation_id=conv_a,
                        user_message_id=msg_a,
                        operation_type="cancel_order",
                        parameters=params,
                        target_resource_id=order_a,
                        client_request_id=req_id,
                    )
                    assert is_new_2 is False
                    assert replayed["id"] == created["id"]

                    # Conflicting reuse of client_request_id rejected
                    with pytest.raises(confirmations.ConfirmationConflictError):
                        await confirmations.create_confirmation(
                            cur,
                            customer_id=cust_a,
                            conversation_id=conv_a,
                            user_message_id=msg_a,
                            operation_type="cancel_order",
                            parameters={"order_id": str(order_a), "reason": "Different reason"},
                            target_resource_id=order_a,
                            client_request_id=req_id,
                        )

            conf_id = created["id"]

            # Foreign customer rejected
            async with conn.transaction():
                async with conn.cursor() as cur:
                    with pytest.raises(confirmations.ConfirmationAccessDeniedError):
                        await confirmations.get_active_confirmation(
                            cur, customer_id=cust_b, conversation_id=conv_a
                        )

            # Parameter mismatch rejected
            async with conn.transaction():
                async with conn.cursor() as cur:
                    with pytest.raises(confirmations.ConfirmationParameterMismatchError):
                        await confirmations.consume_confirmation(
                            cur,
                            customer_id=cust_a,
                            confirmation_id=conf_id,
                            conversation_id=conv_a,
                            operation_type="cancel_order",
                            parameters={"order_id": str(order_a), "reason": "Tampered"},
                            target_resource_id=order_a,
                        )

            # Rollback semantics: handler failure rolls back consume_confirmation
            with pytest.raises(RuntimeError, match="boom"):
                async with conn.transaction():
                    async with conn.cursor() as cur:
                        async def _failing_handler(_consumed):
                            raise RuntimeError("boom")

                        await confirmations.execute_with_confirmation(
                            cur,
                            customer_id=cust_a,
                            confirmation_id=conf_id,
                            conversation_id=conv_a,
                            operation_type="cancel_order",
                            parameters=params,
                            target_resource_id=order_a,
                            handler=_failing_handler,
                        )

            async with conn.transaction():
                async with conn.cursor() as cur:
                    still_active = await confirmations.get_active_confirmation(
                        cur, customer_id=cust_a, conversation_id=conv_a
                    )
                    assert still_active is not None and still_active["id"] == conf_id
                    assert still_active["consumed_at"] is None

            # Current state-version mismatch: order transitions confirmed -> processing -> shipped
            with _admin_conn() as admin, admin.transaction():
                admin.execute("update public.orders set status = 'processing' where id = %s", (order_a,))
                admin.execute("update public.orders set status = 'shipped' where id = %s", (order_a,))

            async with conn.transaction():
                async with conn.cursor() as cur:
                    with pytest.raises(confirmations.ConfirmationStateMismatchError):
                        await confirmations.consume_confirmation(
                            cur,
                            customer_id=cust_a,
                            confirmation_id=conf_id,
                            conversation_id=conv_a,
                            operation_type="cancel_order",
                            parameters=params,
                            target_resource_id=order_a,
                        )

            # Supersede with a new create_ticket confirmation and execute atomically
            async with conn.transaction():
                async with conn.cursor() as cur:
                    ticket_conf, is_new_ticket = await confirmations.create_confirmation(
                        cur,
                        customer_id=cust_a,
                        conversation_id=conv_a,
                        user_message_id=msg_a,
                        operation_type="create_ticket",
                        parameters={"subject": "Order shipped", "body": "Please help", "order_id": str(order_a)},
                        client_request_id=uuid.uuid4(),
                    )
                    assert is_new_ticket is True

                    # Old superseded confirmation cannot execute
                    with pytest.raises(confirmations.ConfirmationConflictError):
                        async with conn.transaction():
                            await confirmations.consume_confirmation(
                                cur,
                                customer_id=cust_a,
                                confirmation_id=conf_id,
                                conversation_id=conv_a,
                                operation_type="cancel_order",
                                parameters=params,
                                target_resource_id=order_a,
                            )

                    async def _ok_handler(consumed_row):
                        assert consumed_row["status"] == "confirmed"
                        assert consumed_row["consumed_at"] is not None
                        return {"ticket_id": "synthetic"}

                    finalized, result = await confirmations.execute_with_confirmation(
                        cur,
                        customer_id=cust_a,
                        confirmation_id=ticket_conf["id"],
                        conversation_id=conv_a,
                        operation_type="create_ticket",
                        parameters={"subject": "Order shipped", "body": "Please help", "order_id": str(order_a)},
                        handler=_ok_handler,
                    )
                    assert finalized["status"] == "executed"
                    assert result == {"ticket_id": "synthetic"}

                    # Finalized confirmation cannot be finalized again
                    with pytest.raises(confirmations.ConfirmationConflictError):
                        async with conn.transaction():
                            await confirmations.finalize_confirmation(
                                cur,
                                customer_id=cust_a,
                                confirmation_id=ticket_conf["id"],
                                conversation_id=conv_a,
                                final_status="failed",
                            )

        with _admin_conn() as admin:
            old_status = admin.execute(
                "select status from public.pending_confirmations where id = %s",
                (conf_id,),
            ).fetchone()[0]
            assert old_status == "superseded"

    try:
        asyncio.run(_run())
    finally:
        if created_users:
            with _admin_conn() as cleanup, cleanup.transaction():
                cleanup.execute("delete from public.audit_logs where actor_id = any(%s)", (created_users,))
                cleanup.execute("delete from public.orders where customer_id = any(%s)", (created_users,))
                cleanup.execute("delete from auth.users where id = any(%s)", (created_users,))


def test_expiry_boundary_and_concurrent_supersede_consume_races():
    created_users: list[uuid.UUID] = []
    try:
        with _admin_conn() as admin:
            admin.autocommit = True
            cust = _create_user(admin)
            created_users.append(cust)
            conv = _create_conversation(admin, cust, "Race conv")
            msg = _create_message(admin, conv, "user", "Create ticket")
            expired_created = datetime.now(timezone.utc) - timedelta(minutes=10, seconds=1)
            digest = confirmations.canonicalize_parameters(
                "create_ticket", {"subject": "Expired", "body": "Old"}
            ).parameters_hash
            exp_id = admin.execute(
                "insert into public.pending_confirmations "
                "(customer_id, conversation_id, user_message_id, operation_type, target_resource_id, "
                "parameters_json, parameters_hash, expected_state_version, created_at, expires_at, client_request_id) "
                "values (%s, %s, %s, 'create_ticket', null, '{\"body\":\"Old\",\"order_id\":null,\"subject\":\"Expired\"}'::jsonb, %s, null, %s, %s, %s) returning id",
                (cust, conv, msg, digest, expired_created, expired_created + timedelta(minutes=10), uuid.uuid4()),
            ).fetchone()[0]

        async def _check_expired():
            async with await _async_api_conn() as conn:
                async with conn.transaction():
                    async with conn.cursor() as cur:
                        active = await confirmations.get_active_confirmation(
                            cur, customer_id=cust, conversation_id=conv
                        )
                        assert active is None

        asyncio.run(_check_expired())
        with _admin_conn() as admin:
            assert admin.execute(
                "select status from public.pending_confirmations where id = %s",
                (exp_id,),
            ).fetchone()[0] == "expired"

        # Now create an active confirmation and race consume vs supersede/create
        async def _create_active():
            async with await _async_api_conn() as conn:
                async with conn.transaction():
                    async with conn.cursor() as cur:
                        row, _ = await confirmations.create_confirmation(
                            cur,
                            customer_id=cust,
                            conversation_id=conv,
                            user_message_id=msg,
                            operation_type="create_ticket",
                            parameters={"subject": "Race", "body": "Test"},
                            client_request_id=uuid.uuid4(),
                        )
                        return row["id"]

        active_id = asyncio.run(_create_active())
        barrier = threading.Barrier(2)
        outcomes: list[str] = []

        def _consume_worker():
            async def _go():
                async with await _async_api_conn() as conn:
                    barrier.wait()
                    try:
                        async with conn.transaction():
                            async with conn.cursor() as cur:
                                await confirmations.consume_confirmation(
                                    cur,
                                    customer_id=cust,
                                    confirmation_id=active_id,
                                    conversation_id=conv,
                                    operation_type="create_ticket",
                                    parameters={"subject": "Race", "body": "Test"},
                                )
                        outcomes.append("consumed")
                    except confirmations.ConfirmationConflictError:
                        outcomes.append("conflict")

            asyncio.run(_go())

        def _supersede_create_worker():
            async def _go():
                async with await _async_api_conn() as conn:
                    barrier.wait()
                    try:
                        async with conn.transaction():
                            async with conn.cursor() as cur:
                                await confirmations.create_confirmation(
                                    cur,
                                    customer_id=cust,
                                    conversation_id=conv,
                                    user_message_id=msg,
                                    operation_type="create_ticket",
                                    parameters={"subject": "Newer", "body": "Test 2"},
                                    client_request_id=uuid.uuid4(),
                                )
                        outcomes.append("superseded_and_created")
                    except confirmations.ConfirmationConflictError:
                        outcomes.append("conflict")

            asyncio.run(_go())

        t1 = threading.Thread(target=_consume_worker)
        t2 = threading.Thread(target=_supersede_create_worker)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        assert len(outcomes) == 2
        assert "consumed" in outcomes or "superseded_and_created" in outcomes
    finally:
        if created_users:
            with _admin_conn() as cleanup, cleanup.transaction():
                cleanup.execute("delete from public.audit_logs where actor_id = any(%s)", (created_users,))
                cleanup.execute("delete from public.orders where customer_id = any(%s)", (created_users,))
                cleanup.execute("delete from auth.users where id = any(%s)", (created_users,))


def test_journey_11_durable_confirmation_isolation_and_generic_yes_guard(client, customers, fake_providers):
    owner, _other = customers
    owner_id = uuid.UUID(str(owner.id))
    conv_a, conv_b = uuid.uuid4(), uuid.uuid4()
    try:

        # 1. Generic "yes" without pending confirmation routes to clarify in real ChatGraph
        res_no_conf = success(send(client, owner, conv_a, "yes"))
        assert res_no_conf["assistant_message"]["content"] == chat_graph.ReplyTemplate.CLARIFY.value

        with _admin_conn() as admin, admin.transaction():
            order_a = _create_order(admin, owner_id, status="confirmed", total="299.00")
            order_b = _create_order(admin, owner_id, status="delivered", total="799.00")
            msg_a = admin.execute(
                "select id from public.messages where conversation_id = %s and role = 'user' order by created_at asc limit 1",
                (conv_a,),
            ).fetchone()[0]
            # Ensure conv_b exists via an initial user turn
        res_b_init = success(send(client, owner, conv_b, "hello"))
        assert res_b_init["assistant_message"]["content"] == chat_graph.ReplyTemplate.GREETING.value

        with _admin_conn() as admin:
            msg_b = admin.execute(
                "select id from public.messages where conversation_id = %s and role = 'user' order by created_at asc limit 1",
                (conv_b,),
            ).fetchone()[0]

        # 2. Establish distinct pending confirmations in conv_a (cancel_order) and conv_b (initiate_return)
        async def _setup_dual_confirmations():
            async with await _async_api_conn() as conn:
                async with conn.transaction():
                    async with conn.cursor() as cur:
                        ca, _ = await confirmations.create_confirmation(
                            cur,
                            customer_id=owner_id,
                            conversation_id=conv_a,
                            user_message_id=msg_a,
                            operation_type="cancel_order",
                            parameters={"order_id": str(order_a), "reason": "Duplicate"},
                            target_resource_id=order_a,
                            client_request_id=uuid.uuid4(),
                        )
                        cb, _ = await confirmations.create_confirmation(
                            cur,
                            customer_id=owner_id,
                            conversation_id=conv_b,
                            user_message_id=msg_b,
                            operation_type="initiate_return",
                            parameters={"order_id": str(order_b), "reason": "Damaged"},
                            target_resource_id=order_b,
                            client_request_id=uuid.uuid4(),
                        )
                        return ca, cb

        conf_a, conf_b = asyncio.run(_setup_dual_confirmations())

        # 3. Simulate restart recovery (fresh connection) + thread switching + cross-conversation isolation
        async def _verify_isolation_and_recovery():
            async with await _async_api_conn() as conn_fresh:
                async with conn_fresh.transaction():
                    async with conn_fresh.cursor() as cur:
                        loaded_a = await confirmations.get_active_confirmation(
                            cur, customer_id=owner_id, conversation_id=conv_a
                        )
                        loaded_b = await confirmations.get_active_confirmation(
                            cur, customer_id=owner_id, conversation_id=conv_b
                        )
                        assert loaded_a["id"] == conf_a["id"]
                        assert loaded_a["operation_type"] == "cancel_order"
                        assert loaded_a["target_resource_id"] == order_a
                        assert loaded_b["id"] == conf_b["id"]
                        assert loaded_b["operation_type"] == "initiate_return"
                        assert loaded_b["target_resource_id"] == order_b

                        # Cross-conversation consumption must fail closed
                        with pytest.raises(confirmations.ConfirmationAccessDeniedError):
                            async with conn_fresh.transaction():
                                await confirmations.consume_confirmation(
                                    cur,
                                    customer_id=owner_id,
                                    confirmation_id=conf_a["id"],
                                    conversation_id=conv_b,
                                    operation_type="cancel_order",
                                    parameters={"order_id": str(order_a), "reason": "Duplicate"},
                                    target_resource_id=order_a,
                                )

                        # Consuming conf_a in conv_a leaves conf_b untouched in conv_b
                        consumed_a = await confirmations.consume_confirmation(
                            cur,
                            customer_id=owner_id,
                            confirmation_id=conf_a["id"],
                            conversation_id=conv_a,
                            operation_type="cancel_order",
                            parameters={"order_id": str(order_a), "reason": "Duplicate"},
                            target_resource_id=order_a,
                        )
                        assert consumed_a["status"] == "confirmed"
                        still_b = await confirmations.get_active_confirmation(
                            cur, customer_id=owner_id, conversation_id=conv_b
                        )
                        assert still_b["id"] == conf_b["id"]

        asyncio.run(_verify_isolation_and_recovery())

        # 4. Generic "yes" after expiry routes to clarify
        with _admin_conn() as admin, admin.transaction():
            old_ts = datetime.now(timezone.utc) - timedelta(minutes=11)
            admin.execute("delete from public.pending_confirmations where id = %s", (conf_b["id"],))
            admin.execute(
                "insert into public.pending_confirmations "
                "(id, customer_id, conversation_id, user_message_id, operation_type, target_resource_id, "
                "parameters_json, parameters_hash, expected_state_version, created_at, expires_at, client_request_id) "
                "values (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s)",
                (
                    conf_b["id"],
                    owner_id,
                    conv_b,
                    msg_b,
                    conf_b["operation_type"],
                    conf_b["target_resource_id"],
                    '{"order_id":"' + str(order_b) + '","reason":"Damaged"}',
                    bytes(conf_b["parameters_hash"]),
                    conf_b["expected_state_version"],
                    old_ts,
                    old_ts + timedelta(minutes=10),
                    uuid.uuid4(),
                ),
            )

        res_expired_yes = success(send(client, owner, conv_b, "yes"))
        assert res_expired_yes["assistant_message"]["content"] == chat_graph.ReplyTemplate.CLARIFY.value
        with _admin_conn() as admin:
            assert admin.execute(
                "select status from public.pending_confirmations where id = %s",
                (conf_b["id"],),
            ).fetchone()[0] == "expired"
    finally:
        with _admin_conn() as cleanup, cleanup.transaction():
            cleanup.execute("delete from public.audit_logs where actor_id = %s", (owner_id,))
            cleanup.execute("delete from public.pending_confirmations where customer_id = %s", (owner_id,))
            cleanup.execute("delete from public.orders where customer_id = %s", (owner_id,))
