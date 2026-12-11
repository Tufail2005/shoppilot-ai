"""Phase 23 (T-23.4) PostgreSQL acceptance tests for public.pending_confirmations."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import uuid
from datetime import datetime, timedelta, timezone

import psycopg
from psycopg.errors import (
    CheckViolation,
    ForeignKeyViolation,
    InsufficientPrivilege,
    UniqueViolation,
)
import pytest

ADMIN_DATABASE_URL = os.environ["ADMIN_DATABASE_URL"]
DATABASE_URL = os.environ["DATABASE_URL"]

HASH_A = hashlib.sha256(b'{"order_id":"a"}').digest()
HASH_B = hashlib.sha256(b'{"order_id":"b"}').digest()
HASH_SHORT = b"\xaa" * 31
HASH_LONG = b"\xaa" * 33


def _admin_conn():
    return psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5)


def _api_conn():
    return psycopg.connect(DATABASE_URL, connect_timeout=5)


def _create_user(cur, role: str = "customer", *, banned: bool = False, deleted: bool = False) -> uuid.UUID:
    uid = uuid.uuid4()
    cur.execute(
        "insert into auth.users (id, email, raw_user_meta_data, banned_until, deleted_at) "
        "values (%s, %s, '{}'::jsonb, %s, %s)",
        (
            uid,
            f"t23_4_{uid}@example.com",
            datetime.now(timezone.utc) + timedelta(days=1) if banned else None,
            datetime.now(timezone.utc) if deleted else None,
        ),
    )
    if role != "customer":
        cur.execute("update public.profiles set role = %s where id = %s", (role, uid))
    return uid


def _create_conversation(cur, user_id: uuid.UUID, title: str = "T-23.4 chat") -> uuid.UUID:
    return cur.execute(
        "insert into public.conversations (user_id, title) values (%s, %s) returning id",
        (user_id, title),
    ).fetchone()[0]


def _create_user_message(cur, conversation_id: uuid.UUID, content: str = "Cancel my order") -> uuid.UUID:
    return cur.execute(
        "insert into public.messages (conversation_id, role, content, client_message_id) "
        "values (%s, 'user', %s, %s) returning id",
        (conversation_id, content, uuid.uuid4()),
    ).fetchone()[0]


def _create_assistant_message(
    cur, conversation_id: uuid.UUID, reply_to_message_id: uuid.UUID, content: str = "Please confirm."
) -> uuid.UUID:
    return cur.execute(
        "insert into public.messages (conversation_id, role, content, reply_to_message_id) "
        "values (%s, 'assistant', %s, %s) returning id",
        (conversation_id, content, reply_to_message_id),
    ).fetchone()[0]


def _insert_confirmation(
    cur,
    *,
    customer_id: uuid.UUID,
    conversation_id: uuid.UUID,
    user_message_id: uuid.UUID,
    operation_type: str = "cancel_order",
    target_resource_id: uuid.UUID | None = None,
    parameters_json: dict | None = None,
    parameters_hash: bytes = HASH_A,
    expected_state_version: str | None = "confirmed:v1",
    client_request_id: uuid.UUID | None = None,
    created_at: datetime | None = None,
    expires_at: datetime | None = None,
) -> uuid.UUID:
    if target_resource_id is None and operation_type in ("cancel_order", "initiate_return", "simulate_payment"):
        target_resource_id = uuid.uuid4()
    if client_request_id is None:
        client_request_id = uuid.uuid4()
    if parameters_json is None:
        parameters_json = {"order_id": str(target_resource_id)} if target_resource_id else {}

    if created_at is not None and expires_at is not None:
        return cur.execute(
            "insert into public.pending_confirmations "
            "(customer_id, conversation_id, user_message_id, operation_type, target_resource_id, "
            "parameters_json, parameters_hash, expected_state_version, client_request_id, created_at, expires_at) "
            "values (%s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s) returning id",
            (
                customer_id,
                conversation_id,
                user_message_id,
                operation_type,
                target_resource_id,
                json.dumps(parameters_json),
                parameters_hash,
                expected_state_version,
                client_request_id,
                created_at,
                expires_at,
            ),
        ).fetchone()[0]

    return cur.execute(
        "insert into public.pending_confirmations "
        "(customer_id, conversation_id, user_message_id, operation_type, target_resource_id, "
        "parameters_json, parameters_hash, expected_state_version, client_request_id) "
        "values (%s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s) returning id",
        (
            customer_id,
            conversation_id,
            user_message_id,
            operation_type,
            target_resource_id,
            json.dumps(parameters_json),
            parameters_hash,
            expected_state_version,
            client_request_id,
        ),
    ).fetchone()[0]


def test_schema_columns_constraints_and_indexes():
    with _admin_conn() as conn:
        cols = dict(
            conn.execute(
                "select column_name, data_type from information_schema.columns "
                "where table_schema = 'public' and table_name = 'pending_confirmations'"
            ).fetchall()
        )
        assert cols == {
            "id": "uuid",
            "customer_id": "uuid",
            "conversation_id": "uuid",
            "user_message_id": "uuid",
            "response_message_id": "uuid",
            "operation_type": "text",
            "target_resource_id": "uuid",
            "parameters_json": "jsonb",
            "parameters_hash": "bytea",
            "expected_state_version": "text",
            "status": "text",
            "expires_at": "timestamp with time zone",
            "consumed_at": "timestamp with time zone",
            "client_request_id": "uuid",
            "created_at": "timestamp with time zone",
        }

        indexes = {
            row[0]
            for row in conn.execute(
                "select indexname from pg_indexes "
                "where schemaname = 'public' and tablename = 'pending_confirmations'"
            ).fetchall()
        }
        assert {
            "pending_confirmations_pkey",
            "pending_confirmations_one_pending_per_conversation",
            "pending_confirmations_customer_request_unique",
            "pending_confirmations_customer_created_idx",
            "pending_confirmations_conversation_created_idx",
        }.issubset(indexes)


def test_ownership_message_and_parameter_integrity_constraints():
    with _admin_conn() as conn:
        with conn.transaction(force_rollback=True):
            cust_a = _create_user(conn)
            cust_b = _create_user(conn)
            conv_a = _create_conversation(conn, cust_a)
            conv_b = _create_conversation(conn, cust_b)
            msg_a = _create_user_message(conn, conv_a)
            asst_a = _create_assistant_message(conn, conv_a, msg_a)
            msg_b = _create_user_message(conn, conv_b)

            # Cross-customer conversation FK rejection
            with pytest.raises(ForeignKeyViolation):
                with conn.transaction():
                    _insert_confirmation(
                        conn, customer_id=cust_b, conversation_id=conv_a, user_message_id=msg_a
                    )

            # Cross-conversation user_message_id rejected (trigger / FK)
            with pytest.raises((ForeignKeyViolation, CheckViolation)):
                with conn.transaction():
                    _insert_confirmation(
                        conn, customer_id=cust_a, conversation_id=conv_a, user_message_id=msg_b
                    )

            # Assistant message cannot be originating user_message_id
            with pytest.raises(CheckViolation):
                with conn.transaction():
                    _insert_confirmation(
                        conn, customer_id=cust_a, conversation_id=conv_a, user_message_id=asst_a
                    )

            # Invalid operation_type
            with pytest.raises(CheckViolation):
                with conn.transaction():
                    _insert_confirmation(
                        conn,
                        customer_id=cust_a,
                        conversation_id=conv_a,
                        user_message_id=msg_a,
                        operation_type="delete_everything",
                    )

            # Resource-targeting operation requires target_resource_id
            with pytest.raises(CheckViolation):
                with conn.transaction():
                    conn.execute(
                        "insert into public.pending_confirmations "
                        "(customer_id, conversation_id, user_message_id, operation_type, target_resource_id, "
                        "parameters_json, parameters_hash, expected_state_version, client_request_id) "
                        "values (%s, %s, %s, 'cancel_order', null, '{}'::jsonb, %s, 'confirmed', %s)",
                        (cust_a, conv_a, msg_a, HASH_A, uuid.uuid4()),
                    )

            # Resource-targeting operation requires expected_state_version
            with pytest.raises(CheckViolation):
                with conn.transaction():
                    _insert_confirmation(
                        conn,
                        customer_id=cust_a,
                        conversation_id=conv_a,
                        user_message_id=msg_a,
                        operation_type="cancel_order",
                        expected_state_version=None,
                    )

            # Non-object parameters_json rejected
            with pytest.raises(CheckViolation):
                with conn.transaction():
                    conn.execute(
                        "insert into public.pending_confirmations "
                        "(customer_id, conversation_id, user_message_id, operation_type, target_resource_id, "
                        "parameters_json, parameters_hash, expected_state_version, client_request_id) "
                        "values (%s, %s, %s, 'create_ticket', null, '[]'::jsonb, %s, null, %s)",
                        (cust_a, conv_a, msg_a, HASH_A, uuid.uuid4()),
                    )

            # Oversized parameters_json (> 8192 bytes) rejected
            with pytest.raises(CheckViolation):
                with conn.transaction():
                    _insert_confirmation(
                        conn,
                        customer_id=cust_a,
                        conversation_id=conv_a,
                        user_message_id=msg_a,
                        operation_type="create_ticket",
                        expected_state_version=None,
                        parameters_json={"blob": "x" * 9000},
                    )

            # Invalid parameters_hash lengths (31 and 33 bytes) rejected
            for bad_hash in (HASH_SHORT, HASH_LONG):
                with pytest.raises(CheckViolation):
                    with conn.transaction():
                        _insert_confirmation(
                            conn,
                            customer_id=cust_a,
                            conversation_id=conv_a,
                            user_message_id=msg_a,
                            parameters_hash=bad_hash,
                        )

            # Invalid expiry window (not exactly 10 minutes) rejected
            now = datetime.now(timezone.utc)
            with pytest.raises(CheckViolation):
                with conn.transaction():
                    _insert_confirmation(
                        conn,
                        customer_id=cust_a,
                        conversation_id=conv_a,
                        user_message_id=msg_a,
                        created_at=now,
                        expires_at=now + timedelta(minutes=30),
                    )


def test_one_pending_per_conversation_idempotency_and_separate_conversations():
    with _admin_conn() as conn:
        with conn.transaction(force_rollback=True):
            cust = _create_user(conn)
            conv_1 = _create_conversation(conn, cust, "Conv 1")
            conv_2 = _create_conversation(conn, cust, "Conv 2")
            msg_1 = _create_user_message(conn, conv_1)
            msg_2 = _create_user_message(conn, conv_2)
            req_id = uuid.uuid4()

            conf_1 = _insert_confirmation(
                conn,
                customer_id=cust,
                conversation_id=conv_1,
                user_message_id=msg_1,
                client_request_id=req_id,
            )
            created_at, expires_at = conn.execute(
                "select created_at, expires_at from public.pending_confirmations where id = %s",
                (conf_1,),
            ).fetchone()
            assert expires_at - created_at == timedelta(minutes=10)

            # Second pending confirmation in same conversation rejected
            with pytest.raises(UniqueViolation):
                with conn.transaction():
                    _insert_confirmation(
                        conn, customer_id=cust, conversation_id=conv_1, user_message_id=msg_1
                    )

            # Duplicate client_request_id for same customer rejected even in another conversation
            with pytest.raises(UniqueViolation):
                with conn.transaction():
                    _insert_confirmation(
                        conn,
                        customer_id=cust,
                        conversation_id=conv_2,
                        user_message_id=msg_2,
                        client_request_id=req_id,
                    )

            # Separate conversation for same customer can have its own pending confirmation
            conf_2 = _insert_confirmation(
                conn, customer_id=cust, conversation_id=conv_2, user_message_id=msg_2
            )
            assert conf_2 != conf_1


def test_consume_cancel_supersede_isolation_expiry_and_rollback():
    created_users: list[uuid.UUID] = []
    try:
      with _admin_conn() as admin, _api_conn() as api:
        admin.autocommit = True
        cust_a = _create_user(admin)
        cust_b = _create_user(admin)
        admin_user = _create_user(admin, role="admin")
        banned_cust = _create_user(admin, banned=True)
        deleted_cust = _create_user(admin, deleted=True)
        created_users.extend([cust_a, cust_b, admin_user, banned_cust, deleted_cust])

        conv_a1 = _create_conversation(admin, cust_a, "A1")
        conv_a2 = _create_conversation(admin, cust_a, "A2")
        msg_a1 = _create_user_message(admin, conv_a1)
        msg_a2 = _create_user_message(admin, conv_a2)
        target_id = uuid.uuid4()

        conf_id = _insert_confirmation(
            admin,
            customer_id=cust_a,
            conversation_id=conv_a1,
            user_message_id=msg_a1,
            operation_type="cancel_order",
            target_resource_id=target_id,
            parameters_hash=HASH_A,
            expected_state_version="confirmed:v1",
        )

        # Cross-customer consume rejected
        with pytest.raises(InsufficientPrivilege):
            api.execute(
                "select * from public.consume_pending_confirmation(%s, %s, %s, 'cancel_order', %s, %s, 'confirmed:v1')",
                (cust_b, conf_id, conv_a1, target_id, HASH_A),
            )
        api.rollback()

        # Same-customer cross-conversation consume rejected (Journey 11 isolation)
        with pytest.raises(InsufficientPrivilege):
            api.execute(
                "select * from public.consume_pending_confirmation(%s, %s, %s, 'cancel_order', %s, %s, 'confirmed:v1')",
                (cust_a, conf_id, conv_a2, target_id, HASH_A),
            )
        api.rollback()

        # Non-customer / banned / deleted actors rejected
        for bad_actor in (admin_user, banned_cust, deleted_cust):
            with pytest.raises(InsufficientPrivilege):
                api.execute(
                    "select * from public.consume_pending_confirmation(%s, %s, %s, 'cancel_order', %s, %s, 'confirmed:v1')",
                    (bad_actor, conf_id, conv_a1, target_id, HASH_A),
                )
            api.rollback()

        # Hash mismatch, state version mismatch, operation mismatch, target mismatch rejected
        for bad_op, bad_target, bad_hash, bad_ver in (
            ("initiate_return", target_id, HASH_A, "confirmed:v1"),
            ("cancel_order", uuid.uuid4(), HASH_A, "confirmed:v1"),
            ("cancel_order", target_id, HASH_B, "confirmed:v1"),
            ("cancel_order", target_id, HASH_A, "shipped:v2"),
        ):
            with pytest.raises(CheckViolation):
                api.execute(
                    "select * from public.consume_pending_confirmation(%s, %s, %s, %s, %s, %s, %s)",
                    (cust_a, conf_id, conv_a1, bad_op, bad_target, bad_hash, bad_ver),
                )
            api.rollback()

        # Transaction rollback leaves confirmation pending and unconsumed
        with api.transaction():
            row = api.execute(
                "select status, consumed_at from public.consume_pending_confirmation(%s, %s, %s, 'cancel_order', %s, %s, 'confirmed:v1')",
                (cust_a, conf_id, conv_a1, target_id, HASH_A),
            ).fetchone()
            assert row[0] == "confirmed" and row[1] is not None
            raise psycopg.Rollback()

        assert admin.execute(
            "select status, consumed_at from public.pending_confirmations where id = %s",
            (conf_id,),
        ).fetchone() == ("pending", None)

        # Successful consumption
        with api.transaction():
            row = api.execute(
                "select status, consumed_at from public.consume_pending_confirmation(%s, %s, %s, 'cancel_order', %s, %s, 'confirmed:v1')",
                (cust_a, conf_id, conv_a1, target_id, HASH_A),
            ).fetchone()
            assert row[0] == "confirmed" and row[1] is not None

        # Replay of consumed confirmation rejected
        with pytest.raises(CheckViolation):
            api.execute(
                "select * from public.consume_pending_confirmation(%s, %s, %s, 'cancel_order', %s, %s, 'confirmed:v1')",
                (cust_a, conf_id, conv_a1, target_id, HASH_A),
            )
        api.rollback()

        # Cancel flow
        conf_cancel = _insert_confirmation(
            admin,
            customer_id=cust_a,
            conversation_id=conv_a1,
            user_message_id=msg_a1,
            operation_type="cancel_order",
            target_resource_id=target_id,
            parameters_hash=HASH_A,
            expected_state_version="confirmed:v1",
        )
        with pytest.raises(InsufficientPrivilege):
            api.execute(
                "select * from public.cancel_pending_confirmation(%s, %s, %s)",
                (cust_a, conf_cancel, conv_a2),
            )
        api.rollback()

        with api.transaction():
            cancelled = api.execute(
                "select status, consumed_at from public.cancel_pending_confirmation(%s, %s, %s)",
                (cust_a, conf_cancel, conv_a1),
            ).fetchone()
            assert cancelled == ("cancelled", None)

        with pytest.raises(CheckViolation):
            api.execute(
                "select * from public.consume_pending_confirmation(%s, %s, %s, 'cancel_order', %s, %s, 'confirmed:v1')",
                (cust_a, conf_cancel, conv_a1, target_id, HASH_A),
            )
        api.rollback()

        # Supersede unexpired confirmation and preserve historical row
        conf_old = _insert_confirmation(
            admin,
            customer_id=cust_a,
            conversation_id=conv_a1,
            user_message_id=msg_a1,
            operation_type="cancel_order",
            target_resource_id=target_id,
            parameters_hash=HASH_A,
            expected_state_version="confirmed:v1",
        )
        with api.transaction():
            superseded = api.execute(
                "select id, status from public.supersede_pending_confirmation(%s, %s)",
                (cust_a, conv_a1),
            ).fetchone()
            assert superseded == (conf_old, "superseded")

        # Expired confirmation (> 10 minutes) rejected on consume/cancel,
        # and supersede marks it 'expired' so a new confirmation can be created.
        expired_created = datetime.now(timezone.utc) - timedelta(minutes=10, seconds=1)
        conf_exp = _insert_confirmation(
            admin,
            customer_id=cust_a,
            conversation_id=conv_a1,
            user_message_id=msg_a1,
            operation_type="cancel_order",
            target_resource_id=target_id,
            parameters_hash=HASH_A,
            expected_state_version="confirmed:v1",
            created_at=expired_created,
            expires_at=expired_created + timedelta(minutes=10),
        )
        with pytest.raises(CheckViolation):
            api.execute(
                "select * from public.consume_pending_confirmation(%s, %s, %s, 'cancel_order', %s, %s, 'confirmed:v1')",
                (cust_a, conf_exp, conv_a1, target_id, HASH_A),
            )
        api.rollback()
        with pytest.raises(CheckViolation):
            api.execute(
                "select * from public.cancel_pending_confirmation(%s, %s, %s)",
                (cust_a, conf_exp, conv_a1),
            )
        api.rollback()

        with api.transaction():
            expired_row = api.execute(
                "select id, status from public.supersede_pending_confirmation(%s, %s)",
                (cust_a, conv_a1),
            ).fetchone()
            assert expired_row == (conf_exp, "expired")

        # Historical rows remain preserved
        history_count = admin.execute(
            "select count(*) from public.pending_confirmations where conversation_id = %s",
            (conv_a1,),
        ).fetchone()[0]
        assert history_count == 4
    finally:
        if created_users:
            with _admin_conn() as cleanup:
                with cleanup.transaction():
                    cleanup.execute("delete from public.audit_logs where actor_id = any(%s)", (created_users,))
                    cleanup.execute("delete from auth.users where id = any(%s)", (created_users,))


def test_concurrent_creation_and_consumption():
    created_users: list[uuid.UUID] = []
    try:
        with _admin_conn() as admin:
            admin.autocommit = True
            cust = _create_user(admin)
            created_users.append(cust)
            conv = _create_conversation(admin, cust, "Concurrent")
            msg = _create_user_message(admin, conv)
            target_id = uuid.uuid4()

        # 1. Concurrent creation in the same conversation allows at most one winner
        create_barrier = threading.Barrier(2)
        create_results: list[str] = []

        def _create_worker():
            with _api_conn() as conn:
                create_barrier.wait()
                try:
                    with conn.transaction():
                        conn.execute(
                            "insert into public.pending_confirmations "
                            "(customer_id, conversation_id, user_message_id, operation_type, target_resource_id, "
                            "parameters_json, parameters_hash, expected_state_version, client_request_id) "
                            "values (%s, %s, %s, 'cancel_order', %s, '{}'::jsonb, %s, 'confirmed:v1', %s)",
                            (cust, conv, msg, target_id, HASH_A, uuid.uuid4()),
                        )
                    create_results.append("ok")
                except UniqueViolation:
                    create_results.append("unique_violation")

        threads = [threading.Thread(target=_create_worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        assert sorted(create_results) == ["ok", "unique_violation"]

        with _admin_conn() as admin:
            conf_id = admin.execute(
                "select id from public.pending_confirmations where conversation_id = %s and status = 'pending'",
                (conv,),
            ).fetchone()[0]

        # 2. Concurrent consumption permits at most one winner
        consume_barrier = threading.Barrier(2)
        consume_results: list[str] = []

        def _consume_worker():
            with _api_conn() as conn:
                consume_barrier.wait()
                try:
                    with conn.transaction():
                        conn.execute(
                            "select * from public.consume_pending_confirmation(%s, %s, %s, 'cancel_order', %s, %s, 'confirmed:v1')",
                            (cust, conf_id, conv, target_id, HASH_A),
                        )
                    consume_results.append("ok")
                except CheckViolation:
                    consume_results.append("rejected")

        threads = [threading.Thread(target=_consume_worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        assert sorted(consume_results) == ["ok", "rejected"]
    finally:
        if created_users:
            with _admin_conn() as cleanup:
                with cleanup.transaction():
                    cleanup.execute("delete from public.audit_logs where actor_id = any(%s)", (created_users,))
                    cleanup.execute("delete from auth.users where id = any(%s)", (created_users,))


def test_rls_and_effective_privileges():
    created_users: list[uuid.UUID] = []
    try:
      with _admin_conn() as admin, _api_conn() as api:
        admin.autocommit = True
        cust_a = _create_user(admin)
        cust_b = _create_user(admin)
        created_users.extend([cust_a, cust_b])
        conv_a = _create_conversation(admin, cust_a)
        conv_b = _create_conversation(admin, cust_b)
        msg_a = _create_user_message(admin, conv_a)
        msg_b = _create_user_message(admin, conv_b)
        conf_a = _insert_confirmation(admin, customer_id=cust_a, conversation_id=conv_a, user_message_id=msg_a)
        conf_b = _insert_confirmation(admin, customer_id=cust_b, conversation_id=conv_b, user_message_id=msg_b)

        # RLS enabled + forced
        rls = admin.execute(
            "select relrowsecurity, relforcerowsecurity from pg_class "
            "where oid = 'public.pending_confirmations'::regclass"
        ).fetchone()
        assert rls == (True, True)

        # Direct anon and authenticated access (SELECT/INSERT/UPDATE/DELETE) is denied.
        for role in ("anon", "authenticated"):
            with admin.transaction():
                admin.execute(f"set local role {role}")
                if role == "authenticated":
                    admin.execute(
                        "select set_config('request.jwt.claims', %s, true)",
                        (json.dumps({"sub": str(cust_a), "role": "authenticated"}),),
                    )
                with pytest.raises(InsufficientPrivilege):
                    with admin.transaction():
                        admin.execute("select id from public.pending_confirmations")
                with pytest.raises(InsufficientPrivilege):
                    with admin.transaction():
                        admin.execute(
                            "update public.pending_confirmations set status = 'cancelled' where id = %s",
                            (conf_a,),
                        )

        # Temporary SELECT grant to authenticated proves RLS filters to own rows only.
        with admin.transaction():
            admin.execute("grant select on public.pending_confirmations to authenticated")
            admin.execute("set local role authenticated")
            admin.execute(
                "select set_config('request.jwt.claims', %s, true)",
                (json.dumps({"sub": str(cust_a), "role": "authenticated"}),),
            )
            visible = [
                row[0]
                for row in admin.execute("select id from public.pending_confirmations order by id").fetchall()
            ]
            assert visible == [conf_a]
            with pytest.raises(InsufficientPrivilege):
                with admin.transaction():
                    admin.execute(
                        "update public.pending_confirmations set status = 'cancelled' where id = %s",
                        (conf_a,),
                    )
            raise psycopg.Rollback()

        # shoppilot_api has no direct UPDATE or DELETE on public.pending_confirmations
        with pytest.raises(InsufficientPrivilege):
            api.execute(
                "update public.pending_confirmations set status = 'cancelled' where id = %s",
                (conf_a,),
            )
        api.rollback()
        with pytest.raises(InsufficientPrivilege):
            api.execute("delete from public.pending_confirmations where id = %s", (conf_a,))
        api.rollback()

        # Scoped functions have SECURITY DEFINER, empty search_path, and API-only EXECUTE
        for fn in (
            "public.consume_pending_confirmation(uuid,uuid,uuid,text,uuid,bytea,text,uuid)",
            "public.cancel_pending_confirmation(uuid,uuid,uuid)",
            "public.supersede_pending_confirmation(uuid,uuid,uuid)",
        ):
            meta = admin.execute(
                "select prosecdef, proconfig, pg_get_userbyid(proowner) "
                "from pg_proc where oid = %s::regprocedure",
                (fn,),
            ).fetchone()
            assert meta == (True, ['search_path=""'], "postgres")
            exec_roles = admin.execute(
                "select array_agg(rolname order by rolname) from pg_roles "
                "where not rolsuper and rolname <> 'postgres' "
                "and has_function_privilege(oid, %s, 'EXECUTE')",
                (fn,),
            ).fetchone()[0]
            assert exec_roles == ["shoppilot_api"]

        # Effective role execution check: authenticated cannot execute scoped functions
        with admin.transaction():
            admin.execute("set local role authenticated")
            with pytest.raises(InsufficientPrivilege):
                admin.execute(
                    "select * from public.cancel_pending_confirmation(%s, %s, %s)",
                    (cust_b, conf_b, conv_b),
                )
    finally:
        if created_users:
            with _admin_conn() as cleanup:
                with cleanup.transaction():
                    cleanup.execute("delete from public.audit_logs where actor_id = any(%s)", (created_users,))
                    cleanup.execute("delete from auth.users where id = any(%s)", (created_users,))
