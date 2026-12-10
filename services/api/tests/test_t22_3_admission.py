"""Offline unit tests for ChatAdmissionRegistry and ChatLease serialization (T-22.3)."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.services import chat
from app.services.ai_context import AIContext, AIExecutionMode


def _ai_context(user_id, conversation_id):
    return AIContext(
        customer_id=user_id,
        ticket_id=None,
        conversation_id=conversation_id,
        mode=AIExecutionMode.CUSTOMER_REQUEST,
        capabilities=frozenset(),
        correlation_id="test-correlation-id",
    )


def test_same_conversation_second_acquire_raises_chat_busy_until_released():
    async def exercise():
        registry = chat.ChatAdmissionRegistry(max_active=4)
        conv_a = uuid4()
        req_1, req_2 = uuid4(), uuid4()

        lease_1 = await registry.acquire(conv_a, req_1)
        assert registry.active_count == 1

        with pytest.raises(chat.ChatBusy):
            await registry.acquire(conv_a, req_2)

        # Idempotent release with wrong request_id does not evict active holder.
        await registry.release(conv_a, req_2)
        assert registry.active_count == 1

        await lease_1.release()
        await lease_1.release()  # idempotent
        assert registry.active_count == 0

        lease_2 = await registry.acquire(conv_a, req_2)
        assert registry.active_count == 1
        await lease_2.release()
        assert registry.active_count == 0

    asyncio.run(exercise())


def test_different_conversations_acquire_independently_and_enforce_capacity():
    async def exercise():
        registry = chat.ChatAdmissionRegistry(max_active=2)
        conv_a, conv_b, conv_c = uuid4(), uuid4(), uuid4()

        lease_a = await registry.acquire(conv_a, uuid4())
        lease_b = await registry.acquire(conv_b, uuid4())
        assert registry.active_count == 2

        with pytest.raises(chat.ChatCapacity):
            await registry.acquire(conv_c, uuid4())

        await lease_a.release()
        assert registry.active_count == 1
        lease_c = await registry.acquire(conv_c, uuid4())
        assert registry.active_count == 2

        await lease_b.release()
        await lease_c.release()
        assert registry.active_count == 0

    asyncio.run(exercise())


def test_lease_release_releases_durable_admission_token_once(monkeypatch):
    released = []

    async def fake_durable_release(pool, token):
        released.append((pool, token))

    monkeypatch.setattr(chat.durable_admission, "release", fake_durable_release)

    async def exercise():
        registry = chat.ChatAdmissionRegistry(max_active=2)
        conv = uuid4()
        lease = await registry.acquire(conv, uuid4())
        fake_pool = object()
        token = uuid4()
        lease.durable = (fake_pool, token)

        await lease.release()
        await lease.release()

        assert released == [(fake_pool, token)]
        assert registry.active_count == 0

    asyncio.run(exercise())


def test_stream_chat_provider_failure_releases_lease_and_emits_error():
    async def exercise():
        registry = chat.ChatAdmissionRegistry(max_active=2)
        user_id, conv_id, msg_id = uuid4(), uuid4(), uuid4()
        lease = await registry.acquire(conv_id, msg_id)
        now = datetime.now(timezone.utc)
        prepared = chat.PreparedChat(
            conversation={"id": conv_id, "title": "Test", "created_at": now, "updated_at": now},
            user_message={
                "id": msg_id,
                "role": "user",
                "content": "Where is my order?",
                "citations": [],
                "created_at": now,
                "client_message_id": msg_id,
            },
            existing_reply=None,
            is_new_user_message=True,
            context=_ai_context(user_id, conv_id),
            lease=lease,
        )

        class FailingGraph:
            async def run(self, _execution):
                raise RuntimeError("simulated provider failure")

        chunks = []
        async for chunk in chat.stream_chat(
            pool=SimpleNamespace(),
            embedding_provider=SimpleNamespace(),
            generation_provider=SimpleNamespace(),
            limiters=None,
            user_id=user_id,
            prepared=prepared,
            observation=chat.ChatObservation(),
            graph=FailingGraph(),
            deadline_at=asyncio.get_running_loop().time() + 15,
        ):
            chunks.append(chunk.decode("utf-8"))

        assert registry.active_count == 0
        assert any("event: error" in c for c in chunks)

    asyncio.run(exercise())


def test_stream_chat_cancellation_settles_graph_and_releases_lease(monkeypatch):
    monkeypatch.setattr(chat, "GRAPH_SETTLE_SECONDS", 0.2)

    async def exercise():
        registry = chat.ChatAdmissionRegistry(max_active=2)
        user_id, conv_id, msg_id = uuid4(), uuid4(), uuid4()
        lease = await registry.acquire(conv_id, msg_id)
        now = datetime.now(timezone.utc)
        prepared = chat.PreparedChat(
            conversation={"id": conv_id, "title": "Test", "created_at": now, "updated_at": now},
            user_message={
                "id": msg_id,
                "role": "user",
                "content": "Where is my order?",
                "citations": [],
                "created_at": now,
                "client_message_id": msg_id,
            },
            existing_reply=None,
            is_new_user_message=True,
            context=_ai_context(user_id, conv_id),
            lease=lease,
        )
        entered = asyncio.Event()
        cleaned = asyncio.Event()

        class SlowGraph:
            async def run(self, _execution):
                entered.set()
                try:
                    await asyncio.Future()
                finally:
                    cleaned.set()

        stream = chat.stream_chat(
            pool=SimpleNamespace(),
            embedding_provider=SimpleNamespace(),
            generation_provider=SimpleNamespace(),
            limiters=None,
            user_id=user_id,
            prepared=prepared,
            observation=chat.ChatObservation(),
            graph=SlowGraph(),
            deadline_at=asyncio.get_running_loop().time() + 15,
        )

        # Advance stream until graph task starts.
        while not entered.is_set():
            await anext(stream)

        await stream.aclose()
        assert cleaned.is_set()
        assert registry.active_count == 0

    asyncio.run(exercise())
