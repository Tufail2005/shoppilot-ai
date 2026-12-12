"""Phase 9 memory, real JWT isolation, authorization locks and saver storage."""

import asyncio
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Event

import psycopg
import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg import sql
from psycopg.rows import dict_row

from app.core.checkpoint_pool import checkpoint_connections
from app.core.config import get_settings
from app.core.provider_concurrency import ProviderLimiters
from app.db import create_pool
from app.main import app
from app.repositories import checkpoints, messages
from app.services import rag
from app.services.chat_graph import ChatGraph, ChatSaver, CheckpointUnavailable
from app.services.conversation_memory import MemoryWork, _TopicSelection, _snippet
from app.services.generation import GenerationError
from app.services.rag_prompt import INSUFFICIENT_EVIDENCE_MESSAGE
from tests.conftest import ADMIN_DATABASE_URL, API_DATABASE_URL
from tests.security_support import create_user, delete_user, user_headers
from tests.test_phase_7_chat_integration import _parse_sse


pytestmark = pytest.mark.isolated_rag_corpus
VECTOR = [1.0] + [0.0] * 767


@pytest.fixture
def customers():
    owner = create_user()
    try:
        other = create_user()
        try:
            yield owner, other
        finally:
            delete_user(other)
    finally:
        delete_user(owner)


def database():
    return psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5)


@pytest.fixture
def policy(clean_rag_corpus):
    with database() as conn:
        document = conn.execute(
            "INSERT INTO public.documents(title, storage_path, visibility, status) "
            "VALUES ('Synthetic return policy', 'phase9/synthetic.pdf', 'public', 'ready') RETURNING id"
        ).fetchone()[0]
        chunk = conn.execute(
            "INSERT INTO public.document_chunks(document_id, chunk_index, content, embedding) "
            "VALUES (%s, 0, 'The return policy requires customers to request a return within 30 days.', "
            "%s::extensions.vector) RETURNING id",
            (document, "[" + ",".join(map(str, VECTOR)) + "]"),
        ).fetchone()[0]
    try:
        yield document, chunk
    finally:
        with database() as conn:
            conn.execute("DELETE FROM public.documents WHERE id = %s", (document,))


@pytest.fixture
def title_topic_policy(clean_rag_corpus):
    """A relevant title with supporting body that omits the exact topic phrase."""
    with database() as conn:
        document = conn.execute(
            "INSERT INTO public.documents(title, storage_path, visibility, status) "
            "VALUES ('Synthetic_Public_Returns_Policy_Test', 'phase9/title.pdf', 'public', 'ready') "
            "RETURNING id"
        ).fetchone()[0]
        chunk = conn.execute(
            "INSERT INTO public.document_chunks(document_id, chunk_index, content, embedding) "
            "VALUES (%s, 0, 'Customers may request a return within 30 calendar days after delivery.', "
            "%s::extensions.vector) RETURNING id",
            (document, "[" + ",".join(map(str, VECTOR)) + "]"),
        ).fetchone()[0]
    try:
        yield document, chunk
    finally:
        with database() as conn:
            conn.execute("DELETE FROM public.documents WHERE id = %s", (document,))


class Providers:
    def __init__(self):
        self.embedded = []
        self.classified = []
        self.memory = []
        self.prompts = []
        self.before_answer = lambda: None
        self.quote = "within 30 days"

    def classify_intent(self, _instruction, question, history, *_args, **_kwargs):
        self.classified.append((question, json.loads(history)))
        return '{"intent":"knowledge"}'

    def plan_request(self, _instruction, payload, *_args, **_kwargs):
        data = json.loads(payload)
        self.classified.append((data["question"], data["context"]))
        return '{"intent":"knowledge","operation":"rag_query","entity":{"type":"none","selector":"none"},"parameters":{}}'

    def embed_query(self, texts, **_):
        self.embedded.extend(texts)
        return [VECTOR]

    def generate_memory(self, _instruction, payload, _schema, _tokens, operation, **_):
        data = json.loads(payload)
        self.memory.append((operation, data))
        if operation == "memory_summary":
            return '{"topics":["return policy"]}'
        for index, text in enumerate(data["candidates"]):
            if "return policy" in text.casefold():
                return json.dumps({"candidate_index": index, "topic": "return policy"})
        return '{"candidate_index":null,"topic":null}'

    def generate(self, prompt, **_):
        self.prompts.append(prompt)
        self.before_answer()
        return json.dumps({"outcome": "answer", "claims": [{
            "text": "The return window is 30 days.",
            "support": [{"source_number": 1, "quote": self.quote}],
        }]})


@pytest.fixture
def fake_providers(monkeypatch):
    fake = Providers()
    monkeypatch.setitem(app.dependency_overrides, rag.get_query_embedding_provider, lambda: fake)
    monkeypatch.setitem(app.dependency_overrides, rag.get_generation_provider, lambda: fake)
    return fake


def send(client, user, conversation, question, *, key=None):
    return client.post(
        f"/conversations/{conversation}/messages",
        headers=user_headers(user.access_token),
        json={"client_message_id": str(key or uuid.uuid4()), "message": question},
    )


def success(response):
    assert response.status_code == 200
    events = dict(_parse_sse(response.text))
    assert "done" in events, events.get("error")
    return events


def seed_pairs(conn, owner, conversation, count):
    conn.execute("INSERT INTO public.conversations(id, user_id, title) VALUES (%s,%s,'Synthetic')",
                 (conversation, owner))
    replies = []
    for index in range(count):
        question = "What is the return policy?" if index == 0 else f"Standalone delivery question {index}"
        user = conn.execute(
            "INSERT INTO public.messages(conversation_id, role, content, client_message_id) "
            "VALUES (%s,'user',%s,gen_random_uuid()) RETURNING id",
            (conversation, question),
        ).fetchone()[0]
        answer = conn.execute(
            "INSERT INTO public.messages(conversation_id, role, content, reply_to_message_id) "
            "VALUES (%s,'assistant','HISTORICAL FALSE ANSWER: 99 YEARS',%s) RETURNING id",
            (conversation, user),
        ).fetchone()[0]
        replies.append(answer)
    return replies


def test_real_jwt_follow_up_restart_replay_and_isolation(client, customers, policy, fake_providers):
    owner, other = customers
    conversation, replay_key = uuid.uuid4(), uuid.uuid4()
    original = "What is the return policy? Request-specific private sentinel"
    first = success(send(client, owner, conversation, original, key=replay_key))
    assert fake_providers.memory == []
    # A new saver/graph instance must still load the same PostgreSQL-backed thread.
    previous = app.state.chat_graph
    app.state.chat_graph = client.portal.call(ChatGraph, previous.pool)
    try:
        second = success(send(client, owner, conversation, "What if it has been 35 days?"))
        assert second["assistant_message"]["citations"][0]["document_id"] == str(policy[0])
        assert fake_providers.embedded[-1].endswith("Referenced topic: return policy")
        assert fake_providers.prompts[-1].question == "What if it has been 35 days?"
        assert fake_providers.prompts[-1].topic_hint
        assert "private sentinel" not in fake_providers.prompts[-1].sources_text
        assert send(client, other, conversation, original, key=replay_key).status_code == 404
        missing = send(client, owner, uuid.uuid4(), "What if it has been 35 days?")
        assert success(missing)["assistant_message"]["content"] == INSUFFICIENT_EVIDENCE_MESSAGE
        counts = len(fake_providers.embedded), len(fake_providers.memory)
        replay = success(send(client, owner, conversation, original, key=replay_key))
        assert replay["assistant_message"] == first["assistant_message"]
        assert (len(fake_providers.embedded), len(fake_providers.memory)) == counts
        assert send(client, owner, conversation, "Changed payload", key=replay_key).status_code == 409
    finally:
        app.state.chat_graph = previous

    with database() as conn:
        thread = conn.execute(
            "SELECT thread_id FROM shoppilot_checkpoint.threads WHERE conversation_id=%s", (conversation,),
        ).fetchone()[0]
        rows = conn.execute(
            "SELECT checkpoint, metadata FROM shoppilot_checkpoint.checkpoints WHERE thread_id=%s", (thread,),
        ).fetchall()
        assert rows and all(row[0]["v"] == 4 for row in rows)
        assert len(rows) <= 9
        assert {row[0]["channel_values"]["stage"] for row in rows
                if "stage" in row[0]["channel_values"]} >= {"validated"}
        serialized = repr(rows).encode()
        for table in ("checkpoint_writes", "checkpoint_blobs"):
            serialized += b"".join(row[0] or b"" for row in conn.execute(
                sql.SQL("SELECT blob FROM shoppilot_checkpoint.{} WHERE thread_id=%s").format(sql.Identifier(table)),
                (thread,),
            ))
        for sensitive in (original, "What if it has been 35 days?",
                          "The return window", "The return window is 30 days.",
                          owner.access_token):
            assert sensitive.encode() not in serialized


def test_summary_coverage_and_previous_answer_not_forwarded(client, customers, policy, fake_providers):
    owner, _ = customers
    conversation = uuid.uuid4()
    with database() as conn:
        replies = seed_pairs(conn, owner.id, conversation, 11)
    events = success(send(client, owner, conversation, "What if it has been 35 days?"))
    assert events["assistant_message"]["citations"]
    assert [entry[0] for entry in fake_providers.memory] == ["memory_summary", "memory_rewrite"]
    assert len(fake_providers.memory[0][1]["questions"]) == 6
    assert all("99 YEARS" not in repr(payload) for _, payload in fake_providers.memory)
    with database() as conn:
        assert conn.execute(
            "SELECT summary, summary_through_message_id FROM public.conversations WHERE id=%s",
            (conversation,),
        ).fetchone() == ('{"topics":["return policy"]}', replies[5])
    success(send(client, owner, conversation, "What if it has been 40 days?"))
    with database() as conn:
        assert conn.execute(
            "SELECT summary_through_message_id FROM public.conversations WHERE id=%s", (conversation,),
        ).fetchone() == (replies[6],)
        assert conn.execute(
            "SELECT count(*) FROM public.messages WHERE conversation_id=%s", (conversation,),
        ).fetchone() == (26,)


def test_recent_context_topic_corroborated_by_title_without_exact_phrase(
    client, customers, title_topic_policy, fake_providers,
):
    owner, _ = customers
    conversation = uuid.uuid4()
    fake_providers.quote = "30 calendar days"
    success(send(client, owner, conversation, "What is the return policy?"))
    follow = success(send(client, owner, conversation, "What if it has been 35 days?"))
    assert fake_providers.prompts[-1].question == "What if it has been 35 days?"
    assert fake_providers.prompts[-1].topic_hint
    assert follow["assistant_message"]["citations"][0]["document_id"] == str(title_topic_policy[0])


def test_summary_assisted_topic_corroborated_by_title_without_exact_phrase(
    client, customers, title_topic_policy, fake_providers,
):
    owner, _ = customers
    conversation = uuid.uuid4()
    fake_providers.quote = "30 calendar days"
    with database() as conn:
        seed_pairs(conn, owner.id, conversation, 11)
    events = success(send(client, owner, conversation, "What if it has been 35 days?"))
    assert fake_providers.prompts[-1].topic_hint
    assert events["assistant_message"]["citations"][0]["document_id"] == str(title_topic_policy[0])


@pytest.mark.parametrize("mutation", ["internal", "deleted", "role"])
def test_final_authorization_after_generation(client, customers, policy, fake_providers, mutation):
    owner, _ = customers
    conversation = uuid.uuid4()
    document, _ = policy

    def revoke():
        with database() as conn:
            if mutation == "internal":
                conn.execute("UPDATE public.documents SET visibility='internal' WHERE id=%s", (document,))
            elif mutation == "deleted":
                conn.execute("DELETE FROM public.documents WHERE id=%s", (document,))
            else:
                conn.execute("UPDATE public.profiles SET role='admin' WHERE id=%s", (owner.id,))

    fake_providers.before_answer = revoke
    response = send(client, owner, conversation, "What is the return policy?")
    if mutation == "role":
        assert "assistant_message" not in dict(_parse_sse(response.text))
    else:
        assistant = success(response)["assistant_message"]
        assert assistant["content"] == INSUFFICIENT_EVIDENCE_MESSAGE and assistant["citations"] == []


def test_final_authorization_locks_live_until_commit(customers, policy):
    owner, _ = customers
    conversation, (document, chunk) = uuid.uuid4(), policy
    with database() as conn:
        seed_pairs(conn, owner.id, conversation, 0)
    with psycopg.connect(API_DATABASE_URL) as writer, database() as competing:
        scope = (owner.id, conversation, [chunk], [document])
        assert writer.execute(
            "SELECT shoppilot_checkpoint.lock_chat_authorization(%s,%s,%s,%s)", scope,
        ).fetchone() == ("allowed",)
        for statement, identity in (
            ("UPDATE public.profiles SET role='admin' WHERE id=%s", owner.id),
            ("UPDATE public.documents SET visibility='internal' WHERE id=%s", document),
            ("DELETE FROM public.document_chunks WHERE id=%s", chunk),
        ):
            with pytest.raises(psycopg.errors.LockNotAvailable), competing.transaction():
                competing.execute("SET LOCAL lock_timeout='100ms'")
                competing.execute(statement, (identity,))
        writer.commit()
        competing.execute("UPDATE public.documents SET visibility='internal' WHERE id=%s", (document,))
        competing.commit()
        assert writer.execute(
            "SELECT shoppilot_checkpoint.lock_chat_authorization(%s,%s,%s,%s)", scope,
        ).fetchone() == ("evidence_denied",)


def test_checkpoint_write_failure_does_not_publish_or_poison_retry(client, customers, fake_providers, monkeypatch):
    owner, _ = customers
    conversation, key = uuid.uuid4(), uuid.uuid4()
    put = ChatSaver.aput

    async def ambiguous_write(self, config, checkpoint, metadata, new_versions):
        result = await put(self, config, checkpoint, metadata, new_versions)
        if checkpoint["channel_values"].get("stage") == "validated":
            raise CheckpointUnavailable("Injected failure after committing terminal checkpoint")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(ChatSaver, "aput", ambiguous_write)
        # Recompile so the run captures the injected saver method.
        previous = app.state.chat_graph
        app.state.chat_graph = client.portal.call(ChatGraph, previous.pool)
        try:
            result = send(client, owner, conversation, "What is the return policy?", key=key)
            events = dict(_parse_sse(result.text))
            assert events["error"]["code"] == "database_unavailable"
            assert "assistant_message" not in events
        finally:
            app.state.chat_graph = previous
    from app.services import embeddings as _embeddings, retrieval as _retrieval
    _embeddings.clear_query_embedding_cache()
    _retrieval.invalidate_public_rag_cache()
    result = success(send(client, owner, conversation, "What is the return policy?", key=key))
    assert result["assistant_message"]["reply_to_message_id"] == events["user_message"]["id"]
    assert len(fake_providers.embedded) == 2


def test_compaction_preserves_readability_and_cascades(client, customers, fake_providers):
    owner, other = customers
    conversation, unrelated = uuid.uuid4(), uuid.uuid4()
    for _ in range(4):
        success(send(client, owner, conversation, "A standalone question"))
    success(send(client, other, unrelated, "An unrelated question"))

    async def exercise():
        pool = create_pool()
        await pool.open()
        try:
            async with checkpoint_connections(API_DATABASE_URL) as checkpoint_pool:
                async with pool.connection() as conn, conn.cursor() as cursor:
                    assert await checkpoints.owned_thread(
                        cursor, conversation_id=conversation, customer_id=other.id,
                    ) is None
                async with checkpoint_pool.connection() as conn:
                    cursor = await conn.execute(
                        "SELECT thread_id FROM shoppilot_checkpoint.threads WHERE conversation_id=%s",
                        (conversation,),
                    )
                    thread = (await cursor.fetchone())["thread_id"]
                saver = ChatSaver(checkpoint_pool)
                config = {"configurable": {"thread_id": thread, "checkpoint_ns": ""}}
                before = await saver.aget_tuple(config)
                assert before.checkpoint["channel_values"]["stage"] == "validated"
                state = before.checkpoint.copy()
                state["id"] = str(uuid.UUID("ffffffff-ffff-ffff-ffff-ffffffffffff"))
                state["channel_values"] = state["channel_values"] | {"test_blob": ["retained", 7]}
                state["channel_versions"] = state["channel_versions"] | {"test_blob": "1"}
                head_config = await saver.aput(before.config, state, before.metadata, {"test_blob": "1"})
                await saver.aput_writes(head_config, [("test_write", ("retained pending", 8))], str(uuid.uuid4()))
                async with checkpoint_pool.connection() as conn:
                    await conn.execute(
                        "INSERT INTO checkpoint_writes(thread_id, checkpoint_id, task_id, idx, channel, blob) "
                        "VALUES (%s,'orphan','fixture',0,'fixture',%s)", (thread, b"orphan"),
                    )
                    await conn.execute(
                        "INSERT INTO checkpoint_blobs(thread_id,channel,version,type,blob) "
                        "VALUES (%s,'orphan','1','bytes',%s)", (thread, b"orphan"),
                    )
                retained = await saver.aget_tuple(config)
                assert retained.checkpoint["channel_values"]["test_blob"] == ["retained", 7]
                assert retained.pending_writes and retained.parent_config
                with database() as lock:
                    lock.execute(
                        "SELECT 1 FROM shoppilot_checkpoint.checkpoints "
                        "WHERE thread_id=%s AND checkpoint_id=%s FOR UPDATE",
                        (thread, retained.parent_config["configurable"]["checkpoint_id"]),
                    )
                    with pytest.raises(psycopg.errors.LockNotAvailable):
                        await checkpoints.compact(checkpoint_pool, thread, schema_version=checkpoints.GRAPH_VERSION)
                    assert lock.execute(
                        "SELECT count(*) FROM shoppilot_checkpoint.checkpoint_blobs "
                        "WHERE thread_id=%s AND channel='orphan'", (thread,),
                    ).fetchone() == (1,), "Compaction must roll back its earlier deletes"
                assert not await checkpoints.compact(checkpoint_pool, thread, schema_version=checkpoints.GRAPH_VERSION)
                compacted = await saver.aget_tuple(config)
                assert compacted.checkpoint == retained.checkpoint
                assert compacted.metadata == retained.metadata
                assert compacted.pending_writes == retained.pending_writes
                assert compacted.parent_config is None
                with database() as conn:
                    assert conn.execute(
                        "SELECT count(*) FROM shoppilot_checkpoint.checkpoints WHERE thread_id=%s", (thread,),
                    ).fetchone() == (1,)
                    assert conn.execute(
                        "SELECT count(*) FROM shoppilot_checkpoint.checkpoint_writes WHERE thread_id=%s AND checkpoint_id='orphan'",
                        (thread,),
                    ).fetchone() == (0,)
                    assert conn.execute(
                        "SELECT count(*) FROM shoppilot_checkpoint.checkpoint_blobs WHERE thread_id=%s AND channel='orphan'",
                        (thread,),
                    ).fetchone() == (0,)
                    assert conn.execute(
                        "SELECT count(*) FROM shoppilot_checkpoint.threads WHERE conversation_id=%s", (unrelated,),
                    ).fetchone() == (1,)
                    conn.execute("DELETE FROM public.conversations WHERE id=%s", (conversation,))
                assert await saver.aget_tuple(config) is None
                with pytest.raises(CheckpointUnavailable):
                    await saver.aput(head_config, state, {}, {"test_blob": "1"})
                return thread
        finally:
            await pool.close()

    deleted_thread = client.portal.call(exercise)
    success(send(client, owner, conversation, "New conversation reusing the public UUID"))
    with database() as conn:
        (new_thread,) = conn.execute(
            "SELECT thread_id FROM shoppilot_checkpoint.threads WHERE conversation_id=%s", (conversation,),
        ).fetchone()
        assert new_thread != deleted_thread


def test_private_schema_matches_stock_setup_and_has_exact_acl():
    schema = "phase9_stock_" + uuid.uuid4().hex

    async def stock():
        async with await psycopg.AsyncConnection.connect(
            ADMIN_DATABASE_URL, autocommit=True, row_factory=dict_row, prepare_threshold=None,
        ) as conn:
            await conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            try:
                await conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
                await AsyncPostgresSaver(conn).setup()
                assert await (await conn.execute("SELECT v FROM checkpoint_migrations ORDER BY v")).fetchall() == [
                    {"v": index} for index in range(10)
                ]
                await conn.execute("SET search_path TO pg_catalog")
                query = """
                    SELECT table_name, column_name, data_type, is_nullable, column_default, ordinal_position
                    FROM information_schema.columns WHERE table_schema = %s AND table_name LIKE 'checkpoint%%'
                    ORDER BY table_name, ordinal_position
                """
                assert await (await conn.execute(query, (schema,))).fetchall() == await (
                    await conn.execute(query, ("shoppilot_checkpoint",))
                ).fetchall()
                query = """
                    SELECT tablename, indexname, replace(indexdef, %s, '<schema>') AS definition
                    FROM pg_indexes WHERE schemaname = %s AND tablename LIKE 'checkpoint%%'
                    ORDER BY tablename, indexname
                """
                assert await (await conn.execute(query, (schema, schema))).fetchall() == await (
                    await conn.execute(query, ("shoppilot_checkpoint", "shoppilot_checkpoint"))
                ).fetchall()
            finally:
                await conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))

    asyncio.run(stock(), loop_factory=asyncio.SelectorEventLoop)
    with database() as conn:
        assert conn.execute(
            """
            SELECT c.relname, c.relrowsecurity
            FROM pg_class c WHERE c.relnamespace='shoppilot_checkpoint'::regnamespace AND c.relkind='r'
            ORDER BY c.relname
            """
        ).fetchall() == [(name, True) for name in (
            "checkpoint_blobs", "checkpoint_migrations", "checkpoint_writes", "checkpoints", "threads",
        )]
        for role in ("anon", "authenticated", "service_role"):
            assert conn.execute(
                "SELECT has_schema_privilege(%s, 'shoppilot_checkpoint', 'USAGE')", (role,),
            ).fetchone() == (False,)
        grants = conn.execute(
            "SELECT table_name, privilege_type FROM information_schema.table_privileges "
            "WHERE table_schema='shoppilot_checkpoint' AND grantee='shoppilot_api'"
        ).fetchall()
        assert set(grants) == {
            (table, privilege)
            for table in ("checkpoint_blobs", "checkpoint_writes", "checkpoints")
            for privilege in ("SELECT", "INSERT", "DELETE")
        } | {("checkpoint_migrations", "SELECT"), ("threads", "SELECT")}
        assert set(conn.execute(
            "SELECT table_name, column_name FROM information_schema.column_privileges "
            "WHERE table_schema='shoppilot_checkpoint' AND grantee='shoppilot_api' AND privilege_type='UPDATE'"
        ).fetchall()) == {
            ("checkpoints", "checkpoint"), ("checkpoints", "metadata"), ("checkpoints", "parent_checkpoint_id"),
            ("checkpoint_writes", "channel"), ("checkpoint_writes", "type"), ("checkpoint_writes", "blob"),
        }
        assert conn.execute("""
            SELECT has_schema_privilege('shoppilot_api', 'shoppilot_checkpoint', 'CREATE'),
                   has_database_privilege('shoppilot_api', current_database(), 'TEMP'),
                   has_sequence_privilege('shoppilot_api','shoppilot_checkpoint.message_memory_position','USAGE'),
                   has_sequence_privilege('authenticated','shoppilot_checkpoint.message_memory_position','USAGE'),
                   has_table_privilege('shoppilot_api','public.messages','UPDATE,DELETE')
        """).fetchone() == (False, True, True, False, False)


def test_old_unanswered_retry_excludes_late_reply_and_future_turns(client, customers, fake_providers):
    owner, _ = customers
    conversation = uuid.uuid4()
    old_key = uuid.uuid4()
    with database() as conn:
        seed_pairs(conn, owner.id, conversation, 1)

        def insert_question(content, key):
            return conn.execute(
                "INSERT INTO public.messages(conversation_id,role,content,client_message_id) "
                "VALUES (%s,'user',%s,%s) RETURNING id",
                (conversation, content, key),
            ).fetchone()[0]

        unanswered = insert_question("Unanswered special topic", uuid.uuid4())
        insert_question("What if it has been 35 days?", old_key)
        future = insert_question("Future special topic", uuid.uuid4())
        for reply_to in (unanswered, future):
            conn.execute(
                "INSERT INTO public.messages(conversation_id,role,content,reply_to_message_id) "
                "VALUES (%s,'assistant','Late or future answer',%s)",
                (conversation, reply_to),
            )
    success(send(client, owner, conversation, "What if it has been 35 days?", key=old_key))
    operation, payload = fake_providers.memory[0]
    assert operation == "memory_rewrite"
    assert payload["candidates"] == ["What is the return policy?"]
    assert payload["question"] not in payload["candidates"]
    assert fake_providers.classified == [(payload["question"], {
        "recent_questions": ["What is the return policy?"],
        "stored_topics": [],
        "older_questions": [],
    })]
    assert len(_snippet("\N{MUSICAL SYMBOL G CLEF}" * 500).encode()) == 768


def test_ambiguous_and_unrelated_references_abstain(client, customers, policy, fake_providers):
    owner, _ = customers
    conversation = uuid.uuid4()
    with database() as conn:
        seed_pairs(conn, owner.id, conversation, 2)
    unclear = success(send(client, owner, conversation, "What about it?"))
    assert unclear["assistant_message"]["content"] == INSUFFICIENT_EVIDENCE_MESSAGE
    assert fake_providers.memory == []
    fake_providers.generate_memory = lambda *_args, **_kwargs: '{"candidate_index":1,"topic":"delivery"}'
    unrelated = success(send(client, owner, conversation, "What if it arrived late?"))
    assert unrelated["assistant_message"]["content"] == INSUFFICIENT_EVIDENCE_MESSAGE
    assert fake_providers.embedded == ["What about it?", "What if it arrived late?\nReferenced topic: delivery"]
    assert not fake_providers.prompts


def test_same_timestamp_legacy_link_survives_uuid_order(client, customers, fake_providers):
    owner, _ = customers
    conversation = uuid.uuid4()
    user_id = uuid.UUID("ffffffff-ffff-ffff-ffff-fffffffffff1")
    assistant_id = uuid.UUID("00000000-0000-0000-0000-000000000091")
    with database() as conn:
        seed_pairs(conn, owner.id, conversation, 0)
        conn.execute(
            """
            INSERT INTO public.messages(id,conversation_id,role,content,client_message_id,created_at,memory_position)
            VALUES (%s,%s,'user','What is the return policy?',gen_random_uuid(),now(),NULL)
            """, (user_id, conversation),
        )
        conn.execute(
            """
            INSERT INTO public.messages(id,conversation_id,role,content,reply_to_message_id,created_at,memory_position)
            VALUES (%s,%s,'assistant','Legacy answer',%s,now(),NULL)
            """, (assistant_id, conversation, user_id),
        )
    success(send(client, owner, conversation, "What if it has been 35 days?"))
    assert fake_providers.memory[0][1]["candidates"] == ["What is the return policy?"]


def test_summary_below_threshold_and_failed_summary_preserve_watermark(client, customers, fake_providers):
    owner, _ = customers
    conversation = uuid.uuid4()
    with database() as conn:
        replies = seed_pairs(conn, owner.id, conversation, 10)
    success(send(client, owner, conversation, "What about it?"))
    assert not fake_providers.memory
    original = fake_providers.generate_memory
    attempted = []

    def invalid_summary(*args, **kwargs):
        attempted.append(args[4])
        return '{"topics":["not found in any customer text"]}'

    fake_providers.generate_memory = invalid_summary
    success(send(client, owner, conversation, "What about it?"))
    assert attempted == ["memory_summary"]
    with database() as conn:
        assert conn.execute(
            "SELECT summary,summary_through_message_id FROM public.conversations WHERE id=%s", (conversation,),
        ).fetchone() == (None, None)
    fake_providers.generate_memory = original
    success(send(client, owner, conversation, "What about it?"))
    with database() as conn:
        assert conn.execute(
            "SELECT summary_through_message_id FROM public.conversations WHERE id=%s", (conversation,),
        ).fetchone() == (replies[6],)


def test_summary_retains_prior_topics_for_older_references(client, customers, policy, fake_providers):
    owner, _ = customers
    conversation = uuid.uuid4()
    with database() as conn:
        seed_pairs(conn, owner.id, conversation, 11)
    success(send(client, owner, conversation, "What if it has been two weeks?"))
    with database() as conn:
        assert json.loads(conn.execute(
            "SELECT summary FROM public.conversations WHERE id=%s", (conversation,),
        ).fetchone()[0]) == {"topics": ["return policy"]}

    def memory(_instruction, payload, *_args, **_kwargs):
        data = json.loads(payload)
        if "questions" in data:
            # A later summary that names only the recent topic must not erase
            # the earlier one: the watermark already skipped those messages.
            return '{"topics":["delivery"]}'
        for index, text in enumerate(data["candidates"]):
            if "return policy" in text.casefold():
                return json.dumps({"candidate_index": index, "topic": "return policy"})
        return '{"candidate_index":null,"topic":null}'

    fake_providers.generate_memory = memory
    success(send(client, owner, conversation, "What if it has been three weeks?"))
    with database() as conn:
        topics = json.loads(conn.execute(
            "SELECT summary FROM public.conversations WHERE id=%s", (conversation,),
        ).fetchone()[0])["topics"]
    assert topics == ["return policy", "delivery"]
    events = success(send(client, owner, conversation, "What if it has been 35 days?"))
    assert events["assistant_message"]["citations"]


def test_empty_summary_does_not_advance_the_watermark(client, customers, fake_providers):
    owner, _ = customers
    conversation = uuid.uuid4()
    with database() as conn:
        seed_pairs(conn, owner.id, conversation, 11)
    attempted = []

    def empty_summary(*args, **kwargs):
        attempted.append(args[4])
        return '{"topics":[]}'

    fake_providers.generate_memory = empty_summary
    success(send(client, owner, conversation, "What about it?"))
    assert attempted == ["memory_summary"]
    with database() as conn:
        assert conn.execute(
            "SELECT summary, summary_through_message_id FROM public.conversations WHERE id=%s",
            (conversation,),
        ).fetchone() == (None, None)


def test_legacy_pairs_are_summarizable_on_a_new_send(client, customers, policy, fake_providers):
    owner, _ = customers
    conversation = uuid.uuid4()
    with database() as conn:
        conn.execute(
            "INSERT INTO public.conversations(id, user_id, title) VALUES (%s, %s, 'Legacy')",
            (conversation, owner.id),
        )
        replies = []
        for index in range(11):
            question = "What is the return policy?" if index == 0 else f"Legacy delivery question {index}"
            user = conn.execute(
                "INSERT INTO public.messages(conversation_id,role,content,client_message_id,"
                "created_at,memory_position) VALUES (%s,'user',%s,gen_random_uuid(),"
                "now() - make_interval(secs => %s),NULL) RETURNING id",
                (conversation, question, 200 - 2 * index),
            ).fetchone()[0]
            replies.append(conn.execute(
                "INSERT INTO public.messages(conversation_id,role,content,reply_to_message_id,"
                "created_at,memory_position) VALUES (%s,'assistant','Legacy answer',%s,"
                "now() - make_interval(secs => %s),NULL) RETURNING id",
                (conversation, user, 199 - 2 * index),
            ).fetchone()[0])
    events = success(send(client, owner, conversation, "What if it has been 35 days?"))
    assert events["assistant_message"]["citations"]
    questions = fake_providers.memory[0][1]["questions"]
    assert len(questions) == 6 and questions[0] == "What is the return policy?"
    with database() as conn:
        assert conn.execute(
            "SELECT summary_through_message_id FROM public.conversations WHERE id=%s", (conversation,),
        ).fetchone() == (replies[5],)
        assert conn.execute(
            "SELECT count(*) FROM public.messages WHERE conversation_id=%s AND memory_position IS NULL",
            (conversation,),
        ).fetchone() == (22,)


def test_assistant_persistence_failure_retries_and_pending_errors_are_sanitized(
    client, customers, policy, fake_providers, monkeypatch,
):
    owner, _ = customers
    conversation, key = uuid.uuid4(), uuid.uuid4()

    async def fail_insert(*_args, **_kwargs):
        raise psycopg.OperationalError("sensitive database fixture error")

    question = "What is the return policy?"
    with monkeypatch.context() as patch:
        patch.setattr(messages, "insert_assistant_message", fail_insert)
        events = dict(_parse_sse(send(client, owner, conversation, question, key=key).text))
    assert events["error"]["code"] == "persistence_failed"
    assert "assistant_message" not in events
    from app.services import embeddings as _embeddings, retrieval as _retrieval
    _embeddings.clear_query_embedding_cache()
    _retrieval.invalidate_public_rag_cache()
    assistant = success(send(client, owner, conversation, question, key=key))["assistant_message"]
    assert assistant["reply_to_message_id"] == events["user_message"]["id"]
    assert len(fake_providers.embedded) == 2
    # Inject a generation error while a fresh checkpoint is active.
    def fail_generation(*_args, **_kwargs):
        raise RuntimeError("private upstream payload fixture")

    fake_providers.generate = fail_generation
    failed = dict(_parse_sse(send(client, owner, conversation, question).text))
    assert "error" in failed and "private upstream payload" not in repr(failed)
    with database() as conn:
        pending = conn.execute(
            """
            SELECT w.blob FROM shoppilot_checkpoint.checkpoint_writes w
            JOIN shoppilot_checkpoint.threads t USING (thread_id)
            WHERE t.conversation_id=%s AND w.channel='__error__'
            """, (conversation,),
        ).fetchall()
        assert pending, "Exercise the actual LangGraph error serialization path"
        assert all(b"private upstream payload" not in row[0] for row in pending)


def test_concurrent_conversations_keep_independent_runtime_contexts(client, customers, policy, fake_providers):
    owner, other = customers
    first, second = uuid.uuid4(), uuid.uuid4()
    success(send(client, owner, first, "What is the return policy?"))
    success(send(client, other, second, "How long is delivery?"))
    with ThreadPoolExecutor(max_workers=2) as threads:
        owned = threads.submit(send, client, owner, first, "What if it has been 35 days?")
        unrelated = threads.submit(send, client, other, second, "What if it has been 45 days?")
        assert success(owned.result(timeout=15))["assistant_message"]["citations"]
        assert success(unrelated.result(timeout=15))["assistant_message"]["content"] == INSUFFICIENT_EVIDENCE_MESSAGE
    observed = {payload["question"]: payload["candidates"] for _, payload in fake_providers.memory}
    assert observed == {
        "What if it has been 35 days?": ["What is the return policy?"],
        "What if it has been 45 days?": ["How long is delivery?"],
    }


def test_delivery_cancellation_keeps_the_shielded_commit(monkeypatch):
    async def exercise():
        import anyio
        from contextlib import asynccontextmanager

        from app.services import chat as chat_service
        from app.services.generation import RagAnswer

        persisted = []
        outer = anyio.CancelScope()
        now = datetime.now(UTC)
        conversation = {"id": uuid.uuid4(), "title": "Synthetic", "created_at": now, "updated_at": now}
        user_message = {"id": uuid.uuid4(), "role": "user", "content": "Synthetic question",
                        "citations": None, "created_at": now, "memory_position": 1}
        assistant_row = {"id": uuid.uuid4(), "role": "assistant", "content": "Synthetic answer",
                         "citations": [], "created_at": now}

        class Lease:
            released = False

            async def release(self):
                self.released = True

        class Observation:
            finished = False

            def finish(self, outcome):
                self.finished = True

        class Graph:
            async def run(self, execution):
                return RagAnswer(answer="Synthetic answer", citations=())

        lease, observation = Lease(), Observation()
        prepared = chat_service.PreparedChat(
            conversation=conversation, user_message=user_message, existing_reply=None,
            is_new_user_message=True, context=None, lease=lease,
        )

        class Connection:
            @asynccontextmanager
            async def cursor(self):
                yield self

            async def execute(self, *_args):
                pass

            async def commit(self):
                outer.cancel()  # Disconnect during the actual shielded boundary.
                await anyio.sleep(0.05)
                persisted.append(True)

        class Pool:
            @asynccontextmanager
            async def connection(self):
                yield Connection()

        async def allow(*_args, **_kwargs):
            return "allowed"

        async def insert(*_args, **_kwargs):
            return assistant_row

        monkeypatch.setattr(chat_service.conversation_memory, "lock_authorization", allow)
        monkeypatch.setattr(chat_service.messages_repository, "insert_assistant_message", insert)
        monkeypatch.setattr(chat_service.conversations_repository, "touch", allow)
        delivered = []

        async def consume():
            with outer:
                async for event in chat_service.stream_chat(
                    Pool(), None, None, None, user_id=uuid.uuid4(), prepared=prepared,
                    observation=observation, graph=Graph(),
                    deadline_at=asyncio.get_running_loop().time() + 30,
                ):
                    delivered.append(event)

        async with anyio.create_task_group() as group:
            group.start_soon(consume)
        assert persisted == [True]
        assert all(b"event: assistant_message" not in event for event in delivered)
        assert lease.released and observation.finished

    asyncio.run(exercise(), loop_factory=asyncio.SelectorEventLoop)


def test_checkpoint_storage_stays_bounded_across_sends(client, customers, fake_providers):
    owner, _ = customers
    conversation = uuid.uuid4()
    measurements = []
    for index in range(6):
        success(send(client, owner, conversation, f"Standalone storage question {index}"))
        with database() as conn:
            (thread,) = conn.execute(
                "SELECT thread_id FROM shoppilot_checkpoint.threads WHERE conversation_id=%s",
                (conversation,),
            ).fetchone()
            measurements.append(conn.execute(
                """
                SELECT (SELECT count(*) FROM shoppilot_checkpoint.checkpoints WHERE thread_id=%s),
                       (SELECT count(*) FROM shoppilot_checkpoint.checkpoint_blobs WHERE thread_id=%s),
                       (SELECT count(*) FROM shoppilot_checkpoint.checkpoint_writes WHERE thread_id=%s),
                       (SELECT coalesce(sum(octet_length(blob)),0)
                          FROM shoppilot_checkpoint.checkpoint_blobs WHERE thread_id=%s)
                     + (SELECT coalesce(sum(octet_length(blob)),0)
                          FROM shoppilot_checkpoint.checkpoint_writes WHERE thread_id=%s)
                """,
                (thread,) * 5,
            ).fetchone())
    print(f"Chat v2 checkpoint growth checkpoints/blobs/writes/bytes: {measurements}")
    # Synthesis adds one stage and two bookkeeping writes to the fixed graph.
    # Require a steady footprint after the initial compaction.
    assert all(checkpoints <= 9 and blobs <= 8 and writes <= 20
               for checkpoints, blobs, writes, _ in measurements)
    assert measurements[1:] == [measurements[1]] * 5
    assert max(size for *_, size in measurements) <= 16 * 1024
    assert measurements[-1][3] <= max(size for *_, size in measurements[:2])


@pytest.mark.parametrize("failure", ["timeout", "rate_limited"])
def test_optional_failure_uses_one_budget_and_skips_next_optional_call(failure):
    started, release = Event(), Event()
    calls = []

    class OptionalProvider:
        def generate_memory(self, *_args, **_kwargs):
            calls.append("started")
            started.set()
            if failure == "rate_limited":
                raise GenerationError("Synthetic provider limit", stage="rate_limited")
            release.wait(timeout=5)
            return '{"candidate_index":null,"topic":null}'

    async def exercise():
        loop = asyncio.get_running_loop()
        limiters = ProviderLimiters.from_settings(get_settings())
        work = MemoryWork(
            (1, datetime.now(UTC), uuid.uuid4()), "Question", loop.time() + 4,
            limiters, OptionalProvider(),
        )
        try:
            call = asyncio.create_task(work.optional(
                "summary_generate", instruction="Synthetic", payload="{}",
                schema=_TopicSelection, tokens=192, budget=0.4,
            ))
            assert await asyncio.to_thread(started.wait, 3)
            assert await call is None
            assert await work.optional(
                "rewrite", instruction="Synthetic", payload="{}",
                schema=_TopicSelection, tokens=192, budget=0.4,
            ) is None
            assert calls == ["started"]
        finally:
            release.set()
            await limiters.aclose()

    asyncio.run(exercise(), loop_factory=asyncio.SelectorEventLoop)
