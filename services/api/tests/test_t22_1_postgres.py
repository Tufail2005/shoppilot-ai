"""PostgreSQL disposable-stack tests for T-22.1: v2->v3 checkpoints, single context load, revalidation, and isolation."""

import asyncio
import concurrent.futures
import uuid

import pytest
from psycopg.types.json import Jsonb

from app.core.checkpoint_pool import checkpoint_connections
from app.repositories import checkpoints
from app.services import chat, chat_graph, chat_tools, plan_resolver
from tests.conftest import API_DATABASE_URL
from tests.test_phase_11_postgres import commerce
from tests.test_phase_9_memory import customers, database, fake_providers, seed_pairs, send, success


async def _load_checkpoint_values(thread_id: str) -> dict:
    async with checkpoint_connections(API_DATABASE_URL) as pool:
        saver = chat_graph.ChatSaver(pool)
        tup = await saver.aget_tuple({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}})
        assert tup is not None
        return tup.checkpoint["channel_values"]


pytestmark = pytest.mark.isolated_rag_corpus


def test_v2_postgres_checkpoint_resumes_without_reset_and_preserves_history(
    client, customers, fake_providers, monkeypatch,
):
    owner, _ = customers
    conversation = uuid.uuid4()
    v2_cp_id = "00000000-0000-6000-8000-0000000000v2".replace("v", "a")
    with database() as conn:
        seed_pairs(conn, owner.id, conversation, 1)
        thread = conn.execute(
            "INSERT INTO shoppilot_checkpoint.threads(conversation_id) VALUES (%s) RETURNING thread_id",
            (conversation,),
        ).fetchone()[0]
        v2_channels = {
            "schema_version": 2,
            "user_message_id": str(uuid.uuid4()),
            "attempt_id": str(uuid.uuid4()),
            "stage": "validated",
        }
        conn.execute(
            "INSERT INTO shoppilot_checkpoint.checkpoints(thread_id,checkpoint_id,checkpoint,metadata) "
            "VALUES (%s,%s,%s,%s)",
            (
                thread,
                v2_cp_id,
                Jsonb({
                    "v": 4,
                    "id": v2_cp_id,
                    "ts": "2026-12-09T00:00:00+00:00",
                    "channel_values": v2_channels,
                    "channel_versions": {k: "00000000000000000000000000000001.0" for k in v2_channels},
                    "versions_seen": {},
                }),
                Jsonb({checkpoints.GRAPH_VERSION_KEY: 2, "source": "loop", "step": 1, "parents": {}}),
            ),
        )

    key = uuid.uuid4()
    result = success(send(client, owner, conversation, "Hi!", key=key))
    assert result["assistant_message"]["content"] == chat_graph.ReplyTemplate.GREETING.value

    with database() as conn:
        snapshots = conn.execute(
            "SELECT checkpoint_id, checkpoint, metadata FROM shoppilot_checkpoint.checkpoints "
            "WHERE thread_id=%s ORDER BY checkpoint_id",
            (thread,),
        ).fetchall()
        # v2 head was preserved (not reset), and new v3 checkpoints were appended.
        assert snapshots[0][0] == v2_cp_id
        assert snapshots[-1][2][checkpoints.GRAPH_VERSION_KEY] == 3
        assert conn.execute(
            "SELECT count(*) FROM public.messages WHERE conversation_id=%s", (conversation,),
        ).fetchone() == (4,)

    cv = asyncio.run(_load_checkpoint_values(thread))
    assert cv["schema_version"] == 3
    assert cv["stage"] == "validated"
    assert cv["active_topic"] is None
    assert cv["active_order_id"] is None
    assert cv["active_product_id"] is None
    assert cv["active_ticket_id"] is None
    assert cv["recent_entities"] == []
    assert cv["conversation_summary"] == []
    assert "authorization" not in cv

    async def unexpected_graph(*args, **kwargs):
        pytest.fail("Committed replay executed the graph")

    monkeypatch.setattr(chat_graph.ChatGraph, "run", unexpected_graph)
    replay = success(send(client, owner, conversation, "Hi!", key=key))
    assert replay["assistant_message"] == result["assistant_message"]


def test_single_build_customer_request_context_per_http_turn(
    client, customers, commerce, fake_providers, monkeypatch,
):
    owner, _ = customers
    conversation = uuid.uuid4()
    with database() as conn:
        seed_pairs(conn, owner.id, conversation, 1)

    calls = []
    orig_chat_build = chat.build_customer_request_context
    orig_graph_build = chat_graph.build_customer_request_context
    orig_tools_build = chat_tools.build_customer_request_context

    async def tracked_chat(*args, **kwargs):
        calls.append("chat")
        return await orig_chat_build(*args, **kwargs)

    async def tracked_graph(*args, **kwargs):
        calls.append("chat_graph")
        return await orig_graph_build(*args, **kwargs)

    async def tracked_tools(*args, **kwargs):
        calls.append("chat_tools")
        return await orig_tools_build(*args, **kwargs)

    monkeypatch.setattr(chat, "build_customer_request_context", tracked_chat)
    monkeypatch.setattr(chat_graph, "build_customer_request_context", tracked_graph)
    monkeypatch.setattr(chat_tools, "build_customer_request_context", tracked_tools)

    def plan_request(_instruction, payload, *_args, **_kwargs):
        return '{"intent":"order","operation":"list_orders","entity":{"type":"order","selector":"none"},"parameters":{}}'

    monkeypatch.setattr(fake_providers, "plan_request", plan_request)
    res = success(send(client, owner, conversation, "Show me my orders."))
    assert res["assistant_message"]["content"]
    assert calls == ["chat"]


def test_v3_postgres_checkpoint_round_trip_and_revalidation(
    client, customers, commerce, fake_providers, monkeypatch,
):
    owner, _ = customers
    _, _, _, newer, _, foreign, ticket = commerce
    deleted_product = uuid.uuid4()
    conversation = uuid.uuid4()

    with database() as conn:
        seed_pairs(conn, owner.id, conversation, 1)
        thread = conn.execute(
            "INSERT INTO shoppilot_checkpoint.threads(conversation_id) VALUES (%s) RETURNING thread_id",
            (conversation,),
        ).fetchone()[0]
        v3_channels = {
            "schema_version": 3,
            "user_message_id": str(uuid.uuid4()),
            "attempt_id": str(uuid.uuid4()),
            "stage": "validated",
            "active_topic": "orders",
            "active_order_id": str(foreign),
            "active_product_id": str(deleted_product),
            "active_ticket_id": str(ticket),
            "recent_entities": [
                {"type": "order", "id": str(newer)},
                {"type": "order", "id": str(foreign)},
                {"type": "ticket", "id": str(newer)},
            ],
            "conversation_summary": ["orders"],
        }
        conn.execute(
            "INSERT INTO shoppilot_checkpoint.checkpoints(thread_id,checkpoint_id,checkpoint,metadata) "
            "VALUES (%s,'00000000-0000-6000-8000-0000000000a3',%s,%s)",
            (
                thread,
                Jsonb({
                    "v": 4,
                    "id": "00000000-0000-6000-8000-0000000000a3",
                    "ts": "2026-12-09T00:00:00+00:00",
                    "channel_values": v3_channels,
                    "channel_versions": {k: "00000000000000000000000000000001.0" for k in v3_channels},
                    "versions_seen": {},
                }),
                Jsonb({checkpoints.GRAPH_VERSION_KEY: 3, "source": "loop", "step": 1, "parents": {}}),
            ),
        )

    captured_ctx = []
    orig_resolve = plan_resolver.validate_and_resolve

    async def spy_resolve(cursor, *, plan, context, resolution_context):
        captured_ctx.append(resolution_context)
        return await orig_resolve(cursor, plan=plan, context=context, resolution_context=resolution_context)

    monkeypatch.setattr(chat_graph.plan_resolver, "validate_and_resolve", spy_resolve)
    monkeypatch.setattr(
        fake_providers,
        "plan_request",
        lambda *_args, **_kwargs: '{"intent":"chitchat","operation":"chitchat","entity":{"type":"none","selector":"none"},"parameters":{}}',
    )

    res = success(send(client, owner, conversation, "How are you?"))
    assert res["assistant_message"]["content"] == chat_graph.ReplyTemplate.CHITCHAT.value

    assert len(captured_ctx) == 1
    rc = captured_ctx[0]
    assert rc.active_order_id is None
    assert rc.active_product_id is None
    assert rc.active_ticket_id == ticket
    assert rc.verified_order_ids == frozenset({newer})
    assert rc.verified_ticket_ids == frozenset({ticket})
    assert rc.verified_product_ids == frozenset()

    cv = asyncio.run(_load_checkpoint_values(thread))
    assert cv["active_order_id"] is None
    assert cv["active_product_id"] is None
    assert cv["active_ticket_id"] == str(ticket)
    assert cv["recent_entities"] == [{"type": "order", "id": str(newer)}]
    assert "authorization" not in cv


def test_concurrent_conversations_isolated_in_postgres(client, customers, commerce, fake_providers):
    owner, _ = customers
    _, _, _, newer, older, _, _ = commerce
    conv_a, conv_b = uuid.uuid4(), uuid.uuid4()

    with database() as conn:
        for conv, order_id in [(conv_a, newer), (conv_b, older)]:
            seed_pairs(conn, owner.id, conv, 1)
            thread = conn.execute(
                "INSERT INTO shoppilot_checkpoint.threads(conversation_id) VALUES (%s) RETURNING thread_id",
                (conv,),
            ).fetchone()[0]
            channels = {
                "schema_version": 3,
                "user_message_id": str(uuid.uuid4()),
                "attempt_id": str(uuid.uuid4()),
                "stage": "validated",
                "active_topic": None,
                "active_order_id": str(order_id),
                "active_product_id": None,
                "active_ticket_id": None,
                "recent_entities": [{"type": "order", "id": str(order_id)}],
                "conversation_summary": [],
            }
            conn.execute(
                "INSERT INTO shoppilot_checkpoint.checkpoints(thread_id,checkpoint_id,checkpoint,metadata) "
                "VALUES (%s,'00000000-0000-6000-8000-0000000000a3',%s,%s)",
                (
                    thread,
                    Jsonb({
                        "v": 4,
                        "id": "00000000-0000-6000-8000-0000000000a3",
                        "ts": "2026-12-09T00:00:00+00:00",
                        "channel_values": channels,
                        "channel_versions": {k: "00000000000000000000000000000001.0" for k in channels},
                        "versions_seen": {},
                    }),
                    Jsonb({checkpoints.GRAPH_VERSION_KEY: 3, "source": "loop", "step": 1, "parents": {}}),
                ),
            )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        fut_a = pool.submit(send, client, owner, conv_a, "Hi!")
        fut_b = pool.submit(send, client, owner, conv_b, "Thank you")
        success(fut_a.result())
        success(fut_b.result())

    with database() as conn:
        threads = {
            conv: conn.execute(
                "SELECT thread_id FROM shoppilot_checkpoint.threads WHERE conversation_id=%s",
                (conv,),
            ).fetchone()[0]
            for conv in (conv_a, conv_b)
        }
    for conv, expected_order in [(conv_a, newer), (conv_b, older)]:
        cv = asyncio.run(_load_checkpoint_values(threads[conv]))
        assert cv["active_order_id"] == str(expected_order)
        assert cv["recent_entities"] == [{"type": "order", "id": str(expected_order)}]
