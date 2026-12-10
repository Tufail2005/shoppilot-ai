"""Phase 22 T-22.3: Journey 11 conversation isolation, serialization, and checkpoint integrity."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from uuid import uuid4

import pytest

from app.main import app
from app.services import chat, chat_graph, chat_tools
from tests.test_phase_9_memory import (
    _parse_sse,
    customers,
    database,
    fake_providers,
    policy,
    send,
    success,
)
from tests.test_t22_2_postgres import controlled, plan, state


pytestmark = pytest.mark.isolated_rag_corpus


@pytest.fixture
def dual_orders(customers):
    owner, other = customers
    nonce = f"j11_{uuid4().hex[:8]}"
    with database() as conn:
        order_a = conn.execute(
            "INSERT INTO public.orders(customer_id,status,total,currency,created_at) "
            "VALUES (%s,'delivered',19.99,'USD','2026-11-25T10:00:00Z') RETURNING id",
            (owner.id,),
        ).fetchone()[0]
        order_b = conn.execute(
            "INSERT INTO public.orders(customer_id,status,total,currency,created_at) "
            "VALUES (%s,'shipped',1499.00,'INR','2026-12-01T14:30:00Z') RETURNING id",
            (owner.id,),
        ).fetchone()[0]
        foreign_order = conn.execute(
            "INSERT INTO public.orders(customer_id,status,total,currency,created_at) "
            "VALUES (%s,'confirmed',899.00,'INR','2026-12-02T09:00:00Z') RETURNING id",
            (other.id,),
        ).fetchone()[0]
    return nonce, owner, other, order_a, order_b, foreign_order


def _messages(conversation_id):
    with database() as conn:
        return conn.execute(
            "SELECT role, content, business_reference_kind, business_reference_ids "
            "FROM public.messages WHERE conversation_id = %s "
            "ORDER BY created_at ASC, id ASC",
            (conversation_id,),
        ).fetchall()


def _checkpoint_count(conversation_id):
    with database() as conn:
        return conn.execute(
            "SELECT count(*) FROM shoppilot_checkpoint.checkpoints p "
            "JOIN shoppilot_checkpoint.threads t USING (thread_id) "
            "WHERE t.conversation_id = %s",
            (conversation_id,),
        ).fetchone()[0]


def test_journey_11_dual_conversation_isolation_and_thread_switching(
    client, dual_orders, fake_providers, controlled, monkeypatch,
):
    _, owner, other, order_a, order_b, foreign_order = dual_orders
    conv_a, conv_b = uuid4(), uuid4()
    proposals, payloads = controlled

    context_calls = []
    orig_build = chat.build_customer_request_context

    async def count_context(*args, **kwargs):
        context_calls.append(kwargs["conversation_id"])
        return await orig_build(*args, **kwargs)

    monkeypatch.setattr(chat, "build_customer_request_context", count_context)

    tool_calls = []
    orig_execute = chat_tools.execute_read

    async def record_tool(*args, **kwargs):
        tool_calls.append((kwargs["context"].conversation_id, kwargs["tool"], dict(kwargs["args"])))
        return await orig_execute(*args, **kwargs)

    monkeypatch.setattr(chat_tools, "execute_read", record_tool)

    # Establish distinct active orders in conv_a and conv_b.
    q_init_a = f"Show order {order_a}"
    q_init_b = f"Show order {order_b}"
    proposals[q_init_a] = plan("order", "get_order", "id", entity_id=order_a)
    proposals[q_init_b] = plan("order", "get_order", "id", entity_id=order_b)

    ans_a0 = success(send(client, owner, conv_a, q_init_a))["assistant_message"]["content"]
    ans_b0 = success(send(client, owner, conv_b, q_init_b))["assistant_message"]["content"]
    assert "delivered" in ans_a0 and "19.99" in ans_a0
    assert "shipped" in ans_b0 and "1,499" in ans_b0

    # Concurrent + interleaved follow-ups across both conversations.
    followups = [
        ("How much did it cost?", plan("order", "get_order"), "19.99", "1,499"),
        ("When was it placed?", plan("order", "get_order"), "2026-11-25", "2026-12-01"),
        ("Has it shipped?", plan("order", "get_order"), "delivered", "shipped"),
        ("What is its status?", plan("order", "get_order"), "delivered", "shipped"),
        ("Can I return it?", plan("refund", "check_return_policy"), "cannot be determined", "cannot be determined"),
    ]

    for question, proposal, expected_a, expected_b in followups:
        proposals[question] = proposal
        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_a = pool.submit(send, client, owner, conv_a, question)
            fut_b = pool.submit(send, client, owner, conv_b, question)
            reply_a = success(fut_a.result(timeout=15))["assistant_message"]["content"]
            reply_b = success(fut_b.result(timeout=15))["assistant_message"]["content"]

        assert expected_a in reply_a, f"conv_a mismatch for {question!r}: {reply_a}"
        assert expected_b in reply_b, f"conv_b mismatch for {question!r}: {reply_b}"
        assert str(order_b) not in reply_a and "1,499" not in reply_a
        assert str(order_a) not in reply_b and "19.99" not in reply_b

    # Repeated thread switching + restart preservation.
    previous = app.state.chat_graph
    app.state.chat_graph = client.portal.call(chat_graph.ChatGraph, previous.pool)
    try:
        proposals["Check it again"] = plan("order", "get_order")
        switch_a1 = success(send(client, owner, conv_a, "Check it again"))["assistant_message"]["content"]
        switch_b1 = success(send(client, owner, conv_b, "Check it again"))["assistant_message"]["content"]
        switch_a2 = success(send(client, owner, conv_a, "Check it again"))["assistant_message"]["content"]
        assert "19.99" in switch_a1 and "delivered" in switch_a1
        assert "1,499" in switch_b1 and "shipped" in switch_b1
        assert "19.99" in switch_a2 and "delivered" in switch_a2
    finally:
        app.state.chat_graph = previous

    # Verify complete state isolation in shoppilot_checkpoint.
    state_a = state(conv_a)
    state_b = state(conv_b)
    assert state_a["active_order_id"] == str(order_a)
    assert state_b["active_order_id"] == str(order_b)
    assert state_a["active_product_id"] is None and state_b["active_product_id"] is None
    assert state_a["active_ticket_id"] is None and state_b["active_ticket_id"] is None
    assert state_a["active_topic"] == "order" and state_b["active_topic"] == "order"
    assert state_a["recent_entities"] == [{"type": "order", "id": str(order_a)}]
    assert state_b["recent_entities"] == [{"type": "order", "id": str(order_b)}]
    assert state_a["ordered_reference"] == ["order", [str(order_a)]]
    assert state_b["ordered_reference"] == ["order", [str(order_b)]]
    assert "authorization" not in state_a and "authorization" not in state_b

    # Verify planner contexts and resolved tool arguments never leaked across conversations.
    assert any(p["context"].get("active_entities") == {"order": str(order_a)} for p in payloads)
    assert any(p["context"].get("active_entities") == {"order": str(order_b)} for p in payloads)
    assert all(
        str(getattr(args.get("selector"), "id", None)) in ("None", str(order_a))
        for cid, _, args in tool_calls if cid == conv_a
    )
    assert all(
        str(getattr(args.get("selector"), "id", None)) in ("None", str(order_b))
        for cid, _, args in tool_calls if cid == conv_b
    )

    # Verify message & checkpoint separation and zero confirmation state.
    msgs_a = _messages(conv_a)
    msgs_b = _messages(conv_b)
    assert len(msgs_a) == 16  # 8 turns * 2
    assert len(msgs_b) == 14  # 7 turns * 2
    assert all(str(order_b) not in str(row[3]) for row in msgs_a if row[3])
    assert all(str(order_a) not in str(row[3]) for row in msgs_b if row[3])
    assert _checkpoint_count(conv_a) >= 1 and _checkpoint_count(conv_b) >= 1

    with database() as conn:
        pending_count = conn.execute(
            "SELECT count(*) FROM public.pending_confirmations WHERE conversation_id = ANY(%s)",
            ([conv_a, conv_b],),
        ).fetchone()[0]
    assert pending_count == 0  # AI confirmation workflows belong to Phase 26.

    # Performance & provider call invariants.
    assert len(context_calls) == 15  # 1 AIContext per turn (8 in A + 7 in B)
    assert len(payloads) == 13  # 15 turns minus 2 0-LLM UUID fast-path turns
    assert fake_providers.memory == []
    assert fake_providers.embedded == []

    # Cross-customer & explicit same-customer grounding checks.
    proposals[f"Check foreign {foreign_order}"] = plan("order", "get_order", "id", entity_id=foreign_order)
    denied = success(send(client, owner, conv_a, f"Check foreign {foreign_order}"))["assistant_message"]["content"]
    assert denied == chat_tools.RESOURCE_UNAVAILABLE
    assert state(conv_a)["active_order_id"] == str(order_a)
    assert send(client, other, conv_a, "How much did it cost?").status_code == 404

    # Grounded explicit request for own order_b in conv_a succeeds without affecting conv_b.
    proposals[f"Switch to {order_b}"] = plan("order", "get_order", "id", entity_id=order_b)
    switched = success(send(client, owner, conv_a, f"Switch to {order_b}"))["assistant_message"]["content"]
    assert "1,499" in switched and "shipped" in switched
    assert state(conv_a)["active_order_id"] == str(order_b)
    assert state(conv_b)["active_order_id"] == str(order_b)


def test_cross_conversation_ordinal_isolation_and_stale_reference_safety(
    client, dual_orders, controlled,
):
    _, owner, _, order_a, order_b, _ = dual_orders
    conv_a, conv_b = uuid4(), uuid4()
    proposals, _ = controlled

    # Establish an ordered_reference in conv_a only.
    proposals["List my orders"] = plan("order", "list_orders", "none")
    list_ans = success(send(client, owner, conv_a, "List my orders"))["assistant_message"]["content"]
    assert "orders" in list_ans.lower()
    assert state(conv_a)["ordered_reference"][0] == "order_list"

    # conv_b has no ordered_reference; ordinal lookup cannot inherit conv_a's results.
    proposals["Check the first one"] = plan("order", "get_order", "reference", position=1)
    b_ordinal = success(send(client, owner, conv_b, "Check the first one"))["assistant_message"]["content"]
    assert str(order_a) not in b_ordinal and str(order_b) not in b_ordinal
    assert state(conv_b)["active_order_id"] is None

    # Stale/deleted reference in conv_a fails closed without resolving to unrelated order.
    stale_id = uuid4()
    proposals[f"Show order {stale_id}"] = plan("order", "get_order", "id", entity_id=stale_id)
    stale_ans = success(send(client, owner, conv_a, f"Show order {stale_id}"))["assistant_message"]["content"]
    assert stale_ans == chat_tools.RESOURCE_UNAVAILABLE
    assert state(conv_a)["active_order_id"] is None


def test_same_conversation_serialization_replay_and_checkpoint_integrity(
    client, dual_orders, fake_providers, controlled, monkeypatch,
):
    _, owner, _, order_a, order_b, _ = dual_orders
    conv = uuid4()
    proposals, payloads = controlled

    # 1. Seed initial committed context (order_a).
    proposals[f"Show order {order_a}"] = plan("order", "get_order", "id", entity_id=order_a)
    first_reply = success(send(client, owner, conv, f"Show order {order_a}"))["assistant_message"]
    assert state(conv)["active_order_id"] == str(order_a)

    # 2. Simultaneous requests on same conversation: first holds lease, second gets 409 ChatBusy.
    entered, release = Event(), Event()
    orig_execute = chat_tools.execute_read

    async def paused_read(*args, **kwargs):
        entered.set()
        assert await asyncio.to_thread(release.wait, 8)
        return await orig_execute(*args, **kwargs)

    key_in_flight = uuid4()
    proposals[f"Show order {order_b}"] = plan("order", "get_order", "id", entity_id=order_b)
    with monkeypatch.context() as patch:
        patch.setattr(chat_tools, "execute_read", paused_read)
        with ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(send, client, owner, conv, f"Show order {order_b}", key=key_in_flight)
            try:
                assert entered.wait(8)
                busy_resp = send(client, owner, conv, "How much did it cost?")
                assert busy_resp.status_code == 409
            finally:
                release.set()
            in_flight_reply = success(fut.result(timeout=15))["assistant_message"]

    assert "1,499" in in_flight_reply["content"]
    assert state(conv)["active_order_id"] == str(order_b)

    # 3. Replay with same client_message_id + same content: zero planning calls, exact replay.
    calls_before = len(payloads)
    replay_reply = success(send(client, owner, conv, f"Show order {order_b}", key=key_in_flight))["assistant_message"]
    assert replay_reply == in_flight_reply
    assert len(payloads) == calls_before

    # 4. Duplicate client_message_id with different content -> 409 Conflict, lease released.
    conflict_resp = send(client, owner, conv, "Different message text", key=key_in_flight)
    assert conflict_resp.status_code == 409

    # 5. Provider failure does not commit assistant message or promote checkpoint; lease recovers.
    def fail_plan(_instruction, _payload, *_args, **_kwargs):
        raise RuntimeError("simulated planner outage")

    with monkeypatch.context() as patch:
        patch.setattr(fake_providers, "plan_request", fail_plan)
        err_resp = send(client, owner, conv, "Trigger provider failure")
        events = dict(_parse_sse(err_resp.text))
        assert "error" in events and "assistant_message" not in events

    # Subsequent turn on same conversation succeeds with intact order_b context.
    proposals["What is its status?"] = plan("order", "get_order")
    recovered = success(send(client, owner, conv, "What is its status?"))["assistant_message"]["content"]
    assert "shipped" in recovered and state(conv)["active_order_id"] == str(order_b)

    # 6. Persistence failure leaves context unpromoted; newer committed turn wins over stale retry.
    stale_key = uuid4()
    proposals[f"Show order {order_a}"] = plan("order", "get_order", "id", entity_id=order_a)

    async def fail_persist(*_args, **_kwargs):
        raise chat._PersistenceError()

    with monkeypatch.context() as patch:
        patch.setattr(chat, "persist_assistant", fail_persist)
        failed_sse = send(client, owner, conv, f"Show order {order_a}", key=stale_key)
        assert "persistence_failed" in failed_sse.text

    # Published head must still be order_b (unpublished context_pending=true row is ignored).
    with database() as conn:
        published_after_fail = conn.execute(
            "SELECT p.checkpoint->'channel_values'->>'active_order_id', p.metadata->>'context_pending' "
            "FROM shoppilot_checkpoint.checkpoints p "
            "JOIN shoppilot_checkpoint.threads t USING (thread_id) "
            "WHERE t.conversation_id = %s AND p.checkpoint_ns = '' "
            "AND p.metadata->>'context_pending' IS DISTINCT FROM 'true' "
            "ORDER BY p.checkpoint_id DESC LIMIT 1",
            (conv,),
        ).fetchone()
    assert published_after_fail == (str(order_b), None)

    # Commit a newer turn on order_b.
    proposals["Check latest status"] = plan("order", "get_order")
    success(send(client, owner, conv, "Check latest status"))
    assert state(conv)["active_order_id"] == str(order_b)

    # Retry the older unanswered stale_key: returns order_a answer, but cannot rewind active_order_id.
    stale_retry = success(send(client, owner, conv, f"Show order {order_a}", key=stale_key))["assistant_message"]
    assert "19.99" in stale_retry["content"]

    with database() as conn:
        published = conn.execute(
            "SELECT p.checkpoint->'channel_values'->>'active_order_id', p.metadata->>'context_pending' "
            "FROM shoppilot_checkpoint.checkpoints p "
            "JOIN shoppilot_checkpoint.threads t USING (thread_id) "
            "WHERE t.conversation_id = %s AND p.checkpoint_ns = '' "
            "AND p.metadata->>'context_pending' IS DISTINCT FROM 'true' "
            "ORDER BY p.checkpoint_id DESC LIMIT 1",
            (conv,),
        ).fetchone()
    assert published == (str(order_b), None)

    # Next turn compacts away the unpublished stale_retry checkpoint and uses order_b.
    proposals["What is its status now?"] = plan("order", "get_order")
    next_ans = success(send(client, owner, conv, "What is its status now?"))["assistant_message"]["content"]
    assert "shipped" in next_ans
    assert state(conv)["active_order_id"] == str(order_b)
