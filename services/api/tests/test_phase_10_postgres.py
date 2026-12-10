"""Phase 10 cases that require real PostgreSQL and JWT identities."""

import json
import uuid
from contextlib import asynccontextmanager
from functools import partial

import psycopg
import pytest
from fastapi import HTTPException
from psycopg.types.json import Jsonb

from app.core.rollback_chat_checkpoints import purge
from app.db import create_pool
from app.repositories import checkpoints
from app.services import chat
from app.services.chat_graph import ChatGraph, ReplyTemplate
from tests.conftest import API_DATABASE_URL
from tests.test_phase_9_memory import (
    customers, database, fake_providers, seed_pairs, send, success, title_topic_policy,
)


pytestmark = pytest.mark.isolated_rag_corpus


def test_standalone_knowledge_skips_optional_operations_when_summary_is_due(
    client, customers, title_topic_policy, fake_providers,
):
    owner, _ = customers
    conversation = uuid.uuid4()
    with database() as conn:
        seed_pairs(conn, owner.id, conversation, 11)
    fake_providers.quote = "30 calendar days"
    result = success(send(client, owner, conversation, "What is the return policy?"))
    assert result["assistant_message"]["citations"]
    assert len(fake_providers.classified) == len(fake_providers.embedded) == len(fake_providers.prompts) == 1
    assert fake_providers.memory == []
    with database() as conn:
        assert conn.execute(
            "SELECT summary,summary_through_message_id FROM public.conversations WHERE id=%s", (conversation,),
        ).fetchone() == (None, None)


def test_same_send_summary_and_explicit_intent_change(
    client, customers, title_topic_policy, fake_providers, monkeypatch,
):
    owner, _ = customers
    conversation = uuid.uuid4()
    with database() as conn:
        seed_pairs(conn, owner.id, conversation, 11)
    calls = []

    def plan_request(_instruction, payload, *_args, **_kwargs):
        data = json.loads(payload)
        question, history = data["question"], data["context"]
        assert "99 YEARS" not in payload
        calls.append((question, history))
        if question == "Show me my orders.":
            assert history["stored_topics"] == ["return policy"]
            return '{"intent":"order","operation":"list_orders","entity":{"type":"order","selector":"none"},"parameters":{}}'
        if len(calls) == 1:
            assert "What is the return policy?" in history["older_questions"]
        else:
            assert "Show me my orders." in history["recent_questions"]
            assert history["stored_topics"] == ["return policy"]
        return '{"intent":"knowledge","operation":"rag_query","entity":{"type":"none","selector":"none"},"parameters":{}}'

    fake_providers.quote = "30 calendar days"
    monkeypatch.setattr(fake_providers, "plan_request", plan_request)
    first = success(send(client, owner, conversation, "What if it has been 35 days?"))
    assert first["assistant_message"]["citations"][0]["document_id"] == str(title_topic_policy[0])
    assert [operation for operation, _ in fake_providers.memory] == ["memory_summary", "memory_rewrite"]
    order = success(send(client, owner, conversation, "Show me my orders."))
    assert order["assistant_message"]["content"] == "You don't have any matching orders."
    assert order["assistant_message"]["citations"] == []
    assert len(fake_providers.embedded) == len(fake_providers.prompts) == 1
    assert len(fake_providers.memory) == 2
    third = success(send(client, owner, conversation, "What if it has been 40 days?"))
    assert third["assistant_message"]["citations"][0]["document_id"] == str(title_topic_policy[0])
    assert "Show me my orders." in calls[-1][1]["recent_questions"]
    assert len(calls) == 3


@pytest.mark.parametrize(("version", "stage", "marked"), [
    (1, "validated", False), (1, "loaded", False), (None, None, True),
    (2, "handled", True), (7, "start", False),
])
def test_incompatible_head_starts_fresh_and_preserves_history(
    client, customers, fake_providers, monkeypatch, version, stage, marked,
):
    owner, _ = customers
    conversation = uuid.uuid4()
    nonce = f"Synthetic customer text {uuid.uuid4()}"
    with database() as conn:
        seed_pairs(conn, owner.id, conversation, 1)
        thread = conn.execute(
            "INSERT INTO shoppilot_checkpoint.threads(conversation_id) VALUES (%s) RETURNING thread_id",
            (conversation,),
        ).fetchone()[0]
        old_channels = {"schema_version": version, "stage": stage} if version else {}
        metadata = {checkpoints.GRAPH_VERSION_KEY: 2} if marked else {}
        conn.execute(
            "INSERT INTO shoppilot_checkpoint.checkpoints(thread_id,checkpoint_id,checkpoint,metadata) "
            "VALUES (%s,'old',%s,%s)",
            (thread, Jsonb({"v": 4, "channel_values": old_channels, "channel_versions": {}}), Jsonb(metadata)),
        )
        conn.execute(
            "INSERT INTO shoppilot_checkpoint.checkpoint_writes(thread_id,checkpoint_id,task_id,idx,channel,blob) "
            "VALUES (%s,'old','fixture',0,'old_pending',%s)", (thread, b"old write"),
        )
        conn.execute(
            "INSERT INTO shoppilot_checkpoint.checkpoint_blobs(thread_id,channel,version,type,blob) "
            "VALUES (%s,'old_pending','1','bytes',%s)", (thread, b"old blob"),
        )

    key = uuid.uuid4()
    result = success(send(client, owner, conversation, nonce, key=key))
    counts = (len(fake_providers.classified), len(fake_providers.embedded))
    assert counts == (1, 1)
    with database() as conn:
        snapshots = conn.execute(
            "SELECT checkpoint_id, checkpoint, metadata FROM shoppilot_checkpoint.checkpoints "
            "WHERE thread_id=%s ORDER BY checkpoint_id", (thread,),
        ).fetchall()
        assert len(snapshots) > 1 and all(item[0] != "old" for item in snapshots)
        assert all(meta[checkpoints.GRAPH_VERSION_KEY] == checkpoints.GRAPH_VERSION for _, _, meta in snapshots)
        assert "schema_version" not in snapshots[0][1]["channel_values"]
        assert snapshots[-1][1]["channel_values"]["stage"] == "validated"
        assert snapshots[-1][1]["channel_values"]["user_message_id"] == result["user_message"]["id"]
        assert nonce not in str(snapshots)
        for table in ("checkpoint_writes", "checkpoint_blobs"):
            rows = conn.execute(
                f"SELECT channel, blob FROM shoppilot_checkpoint.{table} WHERE thread_id=%s", (thread,),
            ).fetchall()
            assert all(channel != "old_pending" and nonce.encode() not in bytes(blob or b"")
                       for channel, blob in rows)
        assert conn.execute("SELECT count(*) FROM public.messages WHERE conversation_id=%s", (conversation,)).fetchone() == (4,)

    async def unexpected_graph(*args, **kwargs):
        pytest.fail("Committed replay executed the graph")

    monkeypatch.setattr(ChatGraph, "run", unexpected_graph)
    replay = success(send(client, owner, conversation, nonce, key=key))
    assert replay["assistant_message"] == result["assistant_message"]
    assert (len(fake_providers.classified), len(fake_providers.embedded)) == counts


@pytest.mark.parametrize(("change", "expected_status"), [
    ("none", None), ("role", 403), ("immutable_owner", None), ("deleted", 404),
])
@pytest.mark.parametrize("grounded", [False, True])
def test_ambiguous_commit_reconciliation_reauthorizes(
    client, customers, title_topic_policy, change, expected_status, grounded,
):
    owner, other = customers
    conversation = uuid.uuid4()
    with database() as conn:
        seed_pairs(conn, owner.id, conversation, 1)
        message = conn.execute(
            "INSERT INTO public.messages(conversation_id,role,content,client_message_id) "
            "VALUES (%s,'user','Synthetic question',gen_random_uuid()) RETURNING id", (conversation,),
        ).fetchone()[0]
    citations = [{
        "document_id": str(title_topic_policy[0]), "chunk_id": str(title_topic_policy[1]),
        "number": 1, "document_title": "Synthetic policy", "chunk_index": 0,
    }] if grounded else []
    content = "The policy allows 30 days. [1]" if grounded else ReplyTemplate.ORDER.value

    async def exercise():
        pool = create_pool()
        await pool.open()
        accesses = 0

        class LostCommitAcknowledgement:
            @asynccontextmanager
            async def connection(self):
                nonlocal accesses
                accesses += 1
                attempt = accesses
                async with pool.connection() as conn:
                    yield conn
                if attempt == 1:
                    with database() as db:
                        if change == "role":
                            db.execute("UPDATE public.profiles SET role='admin' WHERE id=%s", (owner.id,))
                        elif change == "immutable_owner":
                            with pytest.raises(psycopg.errors.CheckViolation, match="ownership is immutable"), db.transaction():
                                db.execute("UPDATE public.conversations SET user_id=%s WHERE id=%s", (other.id, conversation))
                            assert db.execute("SELECT user_id FROM public.conversations WHERE id=%s", (conversation,)).fetchone() == (uuid.UUID(owner.id),)
                        elif change == "deleted":
                            db.execute("DELETE FROM public.conversations WHERE id=%s", (conversation,))
                    raise psycopg.OperationalError("simulated lost commit acknowledgement")

        try:
            operation = partial(
                chat.persist_assistant, LostCommitAcknowledgement(), user_id=owner.id,
                conversation_id=conversation, user_message_id=message, content=content, citations=citations,
            )
            if expected_status:
                with pytest.raises(HTTPException) as denied:
                    await operation()
                assert denied.value.status_code == expected_status
            else:
                reconciled = await operation()
                assert reconciled["reply_to_message_id"] == message
                assert reconciled["content"] == content and reconciled["citations"] == citations
            assert accesses == 2
        finally:
            await pool.close()

    client.portal.call(exercise)
    with database() as conn:
        result = conn.execute("SELECT content FROM public.messages WHERE reply_to_message_id=%s", (message,)).fetchone()
        assert result == (None if change == "deleted" else (content,))
        if change == "role":
            conn.execute("UPDATE public.profiles SET role='customer' WHERE id=%s", (owner.id,))


def test_rollback_purge_keeps_v1_and_authoritative_rows(client, customers, fake_providers):
    owner, _ = customers
    conversation, v1 = uuid.uuid4(), uuid.uuid4()
    with database() as conn:
        replies = seed_pairs(conn, owner.id, conversation, 11)
        seed_pairs(conn, owner.id, v1, 1)
        conn.execute(
            "UPDATE public.conversations SET summary=%s,summary_through_message_id=%s WHERE id=%s",
            ('{"topics":["return policy"]}', replies[0], conversation),
        )
        thread = conn.execute(
            "INSERT INTO shoppilot_checkpoint.threads(conversation_id) VALUES (%s) RETURNING thread_id",
            (v1,),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO shoppilot_checkpoint.checkpoints(thread_id,checkpoint_id,checkpoint) VALUES (%s,'v1','{}')",
            (thread,),
        )
    event = success(send(client, owner, conversation, "Thank you"))
    response = event["assistant_message"]
    assert client.post(f"/messages/{response['id']}/feedback", json={"rating": 1},
                       headers={"Authorization": f"Bearer {owner.access_token}"}).status_code == 200
    assert client.portal.call(purge, API_DATABASE_URL) >= 1
    with database() as conn:
        assert conn.execute(
            "SELECT summary, summary_through_message_id FROM public.conversations WHERE id=%s", (conversation,),
        ).fetchone() == ('{"topics":["return policy"]}', replies[0])
        assert conn.execute("SELECT rating FROM public.feedback WHERE message_id=%s", (response["id"],)).fetchone() == (1,)
        assert conn.execute("SELECT count(*) FROM public.messages WHERE conversation_id=%s", (conversation,)).fetchone() == (24,)
        assert conn.execute("SELECT checkpoint_id FROM shoppilot_checkpoint.checkpoints WHERE thread_id=%s", (thread,)).fetchone() == ("v1",)
        for table in ("checkpoints", "checkpoint_writes", "checkpoint_blobs"):
            assert conn.execute(
                f"SELECT count(*) FROM shoppilot_checkpoint.{table} p "
                "JOIN shoppilot_checkpoint.threads t USING (thread_id) WHERE t.conversation_id=%s",
                (conversation,),
            ).fetchone() == (0,)
