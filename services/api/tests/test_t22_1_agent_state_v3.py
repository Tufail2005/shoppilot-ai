"""Offline tests for T-22.1: AgentState v3, v2 compatibility, load_and_authorize, and revalidation."""

import asyncio
import uuid
from datetime import UTC, datetime

import pytest
from fastapi import HTTPException
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from psycopg import OperationalError

from app.core.provider_concurrency import ProviderLimiters
from app.repositories import checkpoints
from app.services import ai_context, chat_graph, plan_resolver
from app.services.ai_context import (
    AICapability, AIContext, AIContextError, AIExecutionMode, ConversationScopeDenied,
)
from app.services.conversation_memory import MemoryWork
from tests.test_phase_10_graph import Pool, Provider, limiters


def _make_auth(customer_id: uuid.UUID, conversation_id: uuid.UUID, *, caps=None) -> AIContext:
    return AIContext(
        mode=AIExecutionMode.CUSTOMER_REQUEST,
        customer_id=customer_id,
        ticket_id=None,
        conversation_id=conversation_id,
        capabilities=caps if caps is not None else ai_context._MODE_CAPABILITIES[AIExecutionMode.CUSTOMER_REQUEST],
        correlation_id="test-t22-1",
    )


def _seed_checkpoint(saver: InMemorySaver, thread_id: str, values: dict) -> None:
    config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
    cp = {
        "v": 4,
        "id": "00000000-0000-6000-8000-000000000001",
        "ts": datetime.now(UTC).isoformat(),
        "channel_values": values,
        "channel_versions": {k: "00000000000000000000000000000001.0" for k in values},
        "versions_seen": {},
    }
    asyncio.run(saver.aput(config, cp, {"source": "loop", "step": 1, "parents": {}}, cp["channel_versions"]))


def test_v3_serializer_round_trip_and_no_runtime_secrets():
    serde = JsonPlusSerializer(pickle_fallback=False, allowed_json_modules=None, allowed_msgpack_modules=None)
    state: chat_graph.AgentState = {
        "schema_version": 3,
        "user_message_id": str(uuid.uuid4()),
        "attempt_id": str(uuid.uuid4()),
        "stage": "validated",
        "active_topic": "return policy",
        "active_order_id": str(uuid.uuid4()),
        "active_product_id": str(uuid.uuid4()),
        "active_ticket_id": str(uuid.uuid4()),
        "recent_entities": [
            {"type": "order", "id": str(uuid.uuid4())},
            {"type": "product", "id": str(uuid.uuid4())},
        ],
        "conversation_summary": ["return policy", "shipping"],
    }
    raw = serde.dumps_typed(state)
    restored = serde.loads_typed(raw)
    assert restored == state

    # AIContext must never be deserialized back into an AIContext by the strict serializer.
    ctx = _make_auth(uuid.uuid4(), uuid.uuid4())
    assert not isinstance(serde.loads_typed(serde.dumps_typed({"authorization": ctx})).get("authorization"), AIContext)
    assert "authorization" not in chat_graph.AgentState.__annotations__


def test_normalization_bounds_and_malformed_hints():
    # recent_entities: deduplicated, invalid entries dropped, bounded to 5
    uid1, uid2, uid3, uid4, uid5, uid6 = [str(uuid.uuid4()) for _ in range(6)]
    raw_recent = [
        {"type": "order", "id": uid1.upper()},
        {"type": "order", "id": uid1},  # duplicate
        {"type": "invalid_type", "id": uid2},
        {"type": "product", "id": "not-a-uuid"},
        "bad-entry",
        {"type": "product", "id": uid2},
        {"type": "ticket", "id": uid3},
        {"type": "order", "id": uid4},
        {"type": "product", "id": uid5},
        {"type": "ticket", "id": uid6},  # 6th distinct valid entry -> truncated
    ]
    normalized = chat_graph._normalize_recent_entities(raw_recent)
    assert normalized == [
        {"type": "order", "id": uid1},
        {"type": "product", "id": uid2},
        {"type": "ticket", "id": uid3},
        {"type": "order", "id": uid4},
        {"type": "product", "id": uid5},
    ]
    assert chat_graph._normalize_recent_entities("not-a-list") == []

    # active_topic and UUIDs
    assert chat_graph._normalize_topic("  return   policy ") == "return policy"
    assert chat_graph._normalize_topic("bad\x00topic") is None
    assert chat_graph._normalize_topic("x" * 97) is None
    assert chat_graph._normalize_topic(123) is None
    assert chat_graph._normalize_uuid_str("not-a-uuid") is None
    assert chat_graph._normalize_uuid_str(12345) is None

    # conversation_summary: max 12, deduplicated, invalid dropped
    topics = [f"topic {i}" for i in range(15)] + ["Topic 0", "bad\nline", 42]
    summary = chat_graph._normalize_summary(topics)
    assert len(summary) == 12
    assert summary[0] == "topic 0"


def test_v2_checkpoint_resumes_with_v3_defaults_and_single_context_call(monkeypatch):
    saver = InMemorySaver()
    monkeypatch.setattr(chat_graph, "ChatSaver", lambda *args, **kwargs: saver)
    graph = chat_graph.ChatGraph(None)

    customer_id = uuid.uuid4()
    conversation_id = uuid.uuid4()
    thread_id = "v2-thread-1"
    _seed_checkpoint(
        saver,
        thread_id,
        {
            "schema_version": 2,
            "user_message_id": str(uuid.uuid4()),
            "attempt_id": str(uuid.uuid4()),
            "stage": "validated",
        },
    )

    build_calls = []

    async def fake_build(cursor, *, user_id, conversation_id=None, **kwargs):
        build_calls.append((user_id, conversation_id))
        return _make_auth(user_id, conversation_id)

    async def owned_thread(*args, **kwargs):
        return thread_id

    async def compact(*args, **kwargs):
        return False

    async def read_memory(*args, **kwargs):
        return chat_graph.conversation_memory.SummaryRow(None, None, None), [], []

    async def noop_async(*args, **kwargs):
        return None

    message_id = uuid.uuid4()
    when = datetime.now(UTC)

    async def owned_message(*args, **kwargs):
        return {"id": message_id, "role": "user", "content": "Hi!", "created_at": when}

    monkeypatch.setattr(chat_graph, "build_customer_request_context", fake_build)
    monkeypatch.setattr(chat_graph.checkpoints, "owned_thread", owned_thread)
    monkeypatch.setattr(chat_graph.checkpoints, "compact", compact)
    monkeypatch.setattr(chat_graph.conversation_memory, "load", read_memory)
    monkeypatch.setattr(chat_graph.conversation_memory, "previous_business_reference", noop_async)
    monkeypatch.setattr(chat_graph.messages, "get_owned_message", owned_message)

    async def exercise():
        pool = Pool()
        provider = Provider(pool, "")
        work = MemoryWork((0, when, message_id), "Hi!", asyncio.get_running_loop().time() + 10, limiters(), provider)
        execution = chat_graph.Execution(pool, None, {"customer": customer_id, "conversation": conversation_id}, message_id, work)

        answer = await graph.run(execution)
        assert answer.answer == chat_graph.ReplyTemplate.GREETING.value
        assert build_calls == [(customer_id, conversation_id)]  # Exactly 1 call

        state_snap = await graph.graph.aget_state({"configurable": {"thread_id": thread_id}})
        cv = state_snap.values
        assert cv["schema_version"] == 3
        assert cv["active_topic"] is None
        assert cv["active_order_id"] is None
        assert cv["active_product_id"] is None
        assert cv["active_ticket_id"] is None
        assert cv["recent_entities"] == []
        assert cv["conversation_summary"] == []
        assert "authorization" not in cv

    asyncio.run(exercise())


def test_pre_built_authorization_reused_across_stages(monkeypatch):
    saver = InMemorySaver()
    monkeypatch.setattr(chat_graph, "ChatSaver", lambda *args, **kwargs: saver)
    graph = chat_graph.ChatGraph(None)

    customer_id = uuid.uuid4()
    conversation_id = uuid.uuid4()
    pre_auth = _make_auth(customer_id, conversation_id)

    async def forbidden_build(*args, **kwargs):
        pytest.fail("build_customer_request_context must not be called when authorization is already provided")

    async def owned_thread(*args, **kwargs):
        return "prebuilt-thread"

    async def compact(*args, **kwargs):
        return False

    async def read_memory(*args, **kwargs):
        return chat_graph.conversation_memory.SummaryRow(None, None, None), [], []

    async def noop_async(*args, **kwargs):
        return None

    async def one_row(*args, **kwargs):
        return [{"id": uuid.uuid4()}]

    message_id = uuid.uuid4()
    when = datetime.now(UTC)

    async def owned_message(*args, **kwargs):
        return {"id": message_id, "role": "user", "content": "Show my orders", "created_at": when}

    seen_contexts = []

    async def fake_execute_read(pool, *, context=None, **kwargs):
        seen_contexts.append(context)
        return chat_graph.chat_tools.failure(chat_graph.chat_tools.Tool.LIST_ORDERS, "empty")

    monkeypatch.setattr(chat_graph, "build_customer_request_context", forbidden_build)
    monkeypatch.setattr(chat_graph.checkpoints, "owned_thread", owned_thread)
    monkeypatch.setattr(chat_graph.checkpoints, "compact", compact)
    monkeypatch.setattr(chat_graph.conversation_memory, "load", read_memory)
    monkeypatch.setattr(chat_graph.conversation_memory, "previous_business_reference", noop_async)
    monkeypatch.setattr(chat_graph.messages, "get_owned_message", owned_message)
    monkeypatch.setattr(plan_resolver.ownership, "commerce_owner", noop_async)
    monkeypatch.setattr(plan_resolver.order_rows, "list_customer_page", one_row)
    monkeypatch.setattr(chat_graph.chat_tools, "execute_read", fake_execute_read)

    async def exercise():
        pool = Pool()
        provider = Provider(
            pool,
            '{"intent":"order","operation":"list_orders","entity":{"type":"order","selector":"none"},"parameters":{}}',
        )
        work = MemoryWork((0, when, message_id), "Show my orders", asyncio.get_running_loop().time() + 10, limiters(), provider)
        execution = chat_graph.Execution(
            pool, None, {"customer": customer_id, "conversation": conversation_id}, message_id, work,
            authorization=pre_auth,
        )

        await graph.run(execution)
        assert seen_contexts == [pre_auth]

    asyncio.run(exercise())


def test_persisted_resource_revalidation_clears_foreign_deleted_and_mismatched(monkeypatch):
    saver = InMemorySaver()
    monkeypatch.setattr(chat_graph, "ChatSaver", lambda *args, **kwargs: saver)
    graph = chat_graph.ChatGraph(None)

    customer_id = uuid.uuid4()
    conversation_id = uuid.uuid4()
    thread_id = "reval-thread"

    valid_order = uuid.uuid4()
    foreign_order = uuid.uuid4()
    deleted_product = uuid.uuid4()
    valid_ticket = uuid.uuid4()

    _seed_checkpoint(
        saver,
        thread_id,
        {
            "schema_version": 3,
            "user_message_id": str(uuid.uuid4()),
            "attempt_id": str(uuid.uuid4()),
            "stage": "validated",
            "active_topic": "orders",
            "active_order_id": str(foreign_order),
            "active_product_id": str(deleted_product),
            "active_ticket_id": str(valid_ticket),
            "recent_entities": [
                {"type": "order", "id": str(valid_order)},
                {"type": "order", "id": str(foreign_order)},
                {"type": "product", "id": str(deleted_product)},
                {"type": "ticket", "id": str(valid_order)},  # entity-type mismatch
                {"type": "ticket", "id": "not-a-uuid"},
            ],
            "conversation_summary": ["orders"],
        },
    )

    async def fake_build(cursor, *, user_id, conversation_id=None, **kwargs):
        return _make_auth(user_id, conversation_id)

    async def owned_thread(*args, **kwargs):
        return thread_id

    async def compact(*args, **kwargs):
        return False

    async def read_memory(*args, **kwargs):
        return chat_graph.conversation_memory.SummaryRow(None, None, None), [], []

    async def noop_async(*args, **kwargs):
        return None

    async def check_order(cursor, *, user_id, order_id, customer_view=False):
        if order_id == valid_order:
            return {"id": valid_order}
        raise HTTPException(404, "Order not found")

    async def check_product(cursor, *, product_id):
        return None  # deleted

    async def check_ticket(cursor, *, user_id, ticket_id, customer_view=False, summary_only=False):
        if ticket_id == valid_ticket:
            return {"id": valid_ticket}
        raise HTTPException(404, "Ticket not found")

    captured_res_ctx = []

    async def spy_resolve(cursor, *, plan, context, resolution_context):
        captured_res_ctx.append(resolution_context)
        return plan_resolver.PlanResolutionResult(
            status="resolved",
            operation="chitchat",
            execution=plan_resolver.ResolvedChitchatExecution(reply_kind="chitchat"),
        )

    message_id = uuid.uuid4()
    when = datetime.now(UTC)

    async def owned_message(*args, **kwargs):
        return {"id": message_id, "role": "user", "content": "Hello there", "created_at": when}

    monkeypatch.setattr(chat_graph, "build_customer_request_context", fake_build)
    monkeypatch.setattr(chat_graph.checkpoints, "owned_thread", owned_thread)
    monkeypatch.setattr(chat_graph.checkpoints, "compact", compact)
    monkeypatch.setattr(chat_graph.conversation_memory, "load", read_memory)
    monkeypatch.setattr(chat_graph.conversation_memory, "previous_business_reference", noop_async)
    monkeypatch.setattr(chat_graph.messages, "get_owned_message", owned_message)
    monkeypatch.setattr(chat_graph.ownership, "assert_can_access_order", check_order)
    monkeypatch.setattr(chat_graph.products, "get_product_by_id", check_product)
    monkeypatch.setattr(chat_graph.tickets, "get_ticket", check_ticket)
    monkeypatch.setattr(chat_graph.plan_resolver, "validate_and_resolve", spy_resolve)

    async def exercise():
        pool = Pool()
        provider = Provider(
            pool,
            '{"intent":"chitchat","operation":"chitchat","entity":{"type":"none","selector":"none"},"parameters":{}}',
        )
        work = MemoryWork((0, when, message_id), "Hello there", asyncio.get_running_loop().time() + 10, limiters(), provider)
        execution = chat_graph.Execution(pool, None, {"customer": customer_id, "conversation": conversation_id}, message_id, work)

        await graph.run(execution)

        state_snap = await graph.graph.aget_state({"configurable": {"thread_id": thread_id}})
        cv = state_snap.values
        assert cv["active_order_id"] is None
        assert cv["active_product_id"] is None
        assert cv["active_ticket_id"] == str(valid_ticket)
        assert cv["recent_entities"] == [{"type": "order", "id": str(valid_order)}]

        assert len(captured_res_ctx) == 1
        res_ctx = captured_res_ctx[0]
        assert res_ctx.active_order_id is None
        assert res_ctx.active_product_id is None
        assert res_ctx.active_ticket_id == valid_ticket
        assert res_ctx.verified_order_ids == frozenset({valid_order})
        assert res_ctx.verified_ticket_ids == frozenset({valid_ticket})
        assert res_ctx.verified_product_ids == frozenset()

    asyncio.run(exercise())


def test_revalidation_db_outage_preserves_checkpoint_unavailable(monkeypatch):
    saver = InMemorySaver()
    monkeypatch.setattr(chat_graph, "ChatSaver", lambda *args, **kwargs: saver)
    graph = chat_graph.ChatGraph(None)

    customer_id = uuid.uuid4()
    conversation_id = uuid.uuid4()
    thread_id = "outage-thread"
    _seed_checkpoint(
        saver,
        thread_id,
        {
            "schema_version": 3,
            "user_message_id": str(uuid.uuid4()),
            "attempt_id": str(uuid.uuid4()),
            "stage": "validated",
            "active_order_id": str(uuid.uuid4()),
        },
    )

    async def fake_build(cursor, *, user_id, conversation_id=None, **kwargs):
        return _make_auth(user_id, conversation_id)

    async def owned_thread(*args, **kwargs):
        return thread_id

    async def compact(*args, **kwargs):
        return False

    async def db_error(*args, **kwargs):
        raise OperationalError("connection lost")

    message_id = uuid.uuid4()
    when = datetime.now(UTC)

    async def owned_message(*args, **kwargs):
        return {"id": message_id, "role": "user", "content": "Hi!", "created_at": when}

    monkeypatch.setattr(chat_graph, "build_customer_request_context", fake_build)
    monkeypatch.setattr(chat_graph.checkpoints, "owned_thread", owned_thread)
    monkeypatch.setattr(chat_graph.checkpoints, "compact", compact)
    monkeypatch.setattr(chat_graph.messages, "get_owned_message", owned_message)
    monkeypatch.setattr(chat_graph.ownership, "assert_can_access_order", db_error)

    async def exercise():
        pool = Pool()
        provider = Provider(pool, "")
        work = MemoryWork((0, when, message_id), "Hi!", asyncio.get_running_loop().time() + 10, limiters(), provider)
        execution = chat_graph.Execution(pool, None, {"customer": customer_id, "conversation": conversation_id}, message_id, work)

        with pytest.raises(chat_graph.CheckpointUnavailable):
            await graph.run(execution)

    asyncio.run(exercise())


def test_unavailable_authorization_fails_closed(monkeypatch):
    saver = InMemorySaver()
    monkeypatch.setattr(chat_graph, "ChatSaver", lambda *args, **kwargs: saver)
    graph = chat_graph.ChatGraph(None)

    async def owned_thread(*args, **kwargs):
        return "auth-fail-thread"

    async def compact(*args, **kwargs):
        return False

    monkeypatch.setattr(chat_graph.checkpoints, "owned_thread", owned_thread)
    monkeypatch.setattr(chat_graph.checkpoints, "compact", compact)

    async def exercise():
        for exc, expected_status in [
            (ConversationScopeDenied("denied"), 404),
            (AIContextError("admin denied"), 403),
        ]:
            async def fail_build(*args, _exc=exc, **kwargs):
                raise _exc

            monkeypatch.setattr(chat_graph, "build_customer_request_context", fail_build)
            message_id = uuid.uuid4()
            when = datetime.now(UTC)
            pool = Pool()
            provider = Provider(pool, "")
            work = MemoryWork((0, when, message_id), "Hi!", asyncio.get_running_loop().time() + 10, limiters(), provider)
            execution = chat_graph.Execution(pool, None, {"customer": uuid.uuid4(), "conversation": uuid.uuid4()}, message_id, work)
            with pytest.raises(HTTPException) as caught:
                await graph.run(execution)
            assert caught.value.status_code == expected_status

    asyncio.run(exercise())
