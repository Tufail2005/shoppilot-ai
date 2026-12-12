"""Phase 7 SSE over a real network socket (Uvicorn, not TestClient).

Proves the delivery contract the in-process TestClient cannot: real SSE
framing over HTTP, and client disconnect cancelling the stream and
releasing the process-local admission slot while the already-committed
user message survives.
"""

import asyncio
import json
import socket
import threading
import time
import uuid

import httpx
import psycopg
import pytest
import uvicorn

from app.auth import get_current_user
from app.core.checkpoint_pool import checkpoint_connections
from app.core.config import settings
from app.core.provider_concurrency import ProviderLimiters, get_provider_limiters
from app.db import create_pool, get_db
from app.main import app
from app.routers.chat import get_chat_graph
from app.services import chat as chat_service
from app.services import rag as rag_service
from app.services.chat_graph import ChatGraph, ChatSaver
from tests.conftest import ADMIN_DATABASE_URL, assert_empty_rag_corpus


pytestmark = pytest.mark.isolated_rag_corpus

CUSTOMER_ID = "a8add1a9-697d-405d-9870-1b7dd5ea4e3b"
_VECTOR = [1.0] + [0.0] * 767


class _SlowEmbedding:
    """Blocks the provider worker until the test releases it."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.entered = threading.Event()

    def embed_documents(self, texts, **kwargs):
        return [list(_VECTOR) for _ in texts]

    def embed_query(self, texts, **kwargs):
        self.entered.set()
        self.release.wait(timeout=15)
        return [list(_VECTOR) for _ in texts]


class _NoGeneration:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.block = False

    def classify_intent(self, *args, **kwargs):
        self.entered.set()
        if self.block:
            self.release.wait(timeout=15)
        return '{"intent":"knowledge"}'

    def plan_request(self, *args, **kwargs):
        self.entered.set()
        if self.block:
            self.release.wait(timeout=15)
        return '{"intent":"knowledge","operation":"rag_query","entity":{"type":"none","selector":"none"},"parameters":{}}'

    def generate(self, *args, **kwargs):  # pragma: no cover - never reached
        raise AssertionError("generation must not run")


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def live_server(monkeypatch):
    assert_empty_rag_corpus()

    embedding = _SlowEmbedding()
    classifier = _NoGeneration()
    saver_entered, saver_release, saver_cancelled = threading.Event(), threading.Event(), threading.Event()
    saver_gate = {"block": False}
    put = ChatSaver.aput

    async def gated_checkpoint(self, config, checkpoint, metadata, new_versions):
        result = await put(self, config, checkpoint, metadata, new_versions)
        if saver_gate["block"]:
            saver_entered.set()
            try:
                await asyncio.to_thread(saver_release.wait, 12)
            except asyncio.CancelledError:
                saver_cancelled.set()
                raise
        return result

    monkeypatch.setattr(ChatSaver, "aput", gated_checkpoint)
    holder: dict = {}

    async def current_user():
        return {
            "id": CUSTOMER_ID,
            "email": None,
            "claims": {"sub": CUSTOMER_ID},
        }

    async def test_db():
        # The pool must open inside the server's event loop; a pool opened
        # in the pytest thread cannot be used by uvicorn's loop.
        pool = holder.get("pool")
        if pool is None:
            pool = create_pool()
            await pool.open()
            await pool.wait(timeout=settings.db_pool_open_timeout_seconds)
            holder["pool"] = pool
            holder["loop"] = asyncio.get_running_loop()
        return pool

    limiters = ProviderLimiters.from_settings(settings)

    app.dependency_overrides[get_current_user] = current_user
    app.dependency_overrides[get_db] = test_db
    app.dependency_overrides[get_provider_limiters] = lambda: limiters
    app.dependency_overrides[rag_service.get_query_embedding_provider] = (
        lambda: embedding
    )
    app.dependency_overrides[rag_service.get_generation_provider] = (
        lambda: classifier
    )

    port = _free_port()
    # The ordinary lifespan starts process-wide executors and the
    # recovery loop; the session TestClient already owns those in this
    # pytest process. The overrides above supply the only request-time
    # state this test needs.
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        lifespan="off",
    )
    server = uvicorn.Server(config)

    def _serve() -> None:
        # uvicorn 0.52's Server.run picks ProactorEventLoop on Windows,
        # which psycopg's async connections cannot use.
        async def serve():
            async with checkpoint_connections(str(settings.database_url)) as checkpoint_pool:
                graph = ChatGraph(checkpoint_pool)
                app.dependency_overrides[get_chat_graph] = lambda: graph
                try:
                    await server.serve()
                finally:
                    app.dependency_overrides.pop(get_chat_graph, None)

        asyncio.run(serve(), loop_factory=asyncio.SelectorEventLoop)

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()

    deadline = time.monotonic() + 15
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)

    try:
        if not server.started:
            pytest.fail("Uvicorn did not start")
        yield f"http://127.0.0.1:{port}", embedding, classifier, (
            saver_gate, saver_entered, saver_release, saver_cancelled,
        )
    finally:
        pool = holder.get("pool")
        loop = holder.get("loop")
        if pool is not None and loop is not None:
            try:
                asyncio.run_coroutine_threadsafe(pool.close(), loop).result(10)
            except Exception:
                pass
        embedding.release.set()
        classifier.release.set()
        saver_release.set()
        server.should_exit = True
        thread.join(timeout=15)
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_provider_limiters, None)
        app.dependency_overrides.pop(
            rag_service.get_query_embedding_provider, None
        )
        app.dependency_overrides.pop(rag_service.get_generation_provider, None)


@pytest.mark.parametrize("during", ["classifier", "knowledge", "saver"])
def test_disconnect_cancels_delivery_and_keeps_committed_history(live_server, during):
    base_url, embedding, classifier, saver = live_server
    saver_gate, saver_entered, saver_release, saver_cancelled = saver
    classifier.block = during == "classifier"
    saver_gate["block"] = during == "saver"
    started = {"classifier": classifier.entered, "knowledge": embedding.entered, "saver": saver_entered}[during]
    conversation_id = uuid.uuid4()
    client_message_id = uuid.uuid4()

    try:
        with httpx.Client(timeout=20) as client:
            with client.stream(
                "POST",
                f"{base_url}/conversations/{conversation_id}/messages",
                json={
                    "client_message_id": str(client_message_id),
                    "message": "How long do returns take?",
                },
            ) as response:
                assert response.status_code == 200
                assert response.headers["content-type"].startswith(
                    "text/event-stream"
                )

                received = []
                lines = response.iter_lines()
                for line in lines:
                    if line.startswith("event: "):
                        received.append(line[len("event: "):])
                    if "status" in received:
                        break
                # Closing the response aborts the request mid-generation.
                assert received[:3] == [
                    "conversation",
                    "user_message",
                    "status",
                ]
                if not started.wait(timeout=8):
                    pytest.fail(f"Did not reach {during}; remaining SSE: {list(lines)}")

            # The admission slot must be released on disconnect.
            deadline = time.monotonic() + 5
            while (
                chat_service.get_chat_admission().active_count != 0
                and time.monotonic() < deadline
            ):
                time.sleep(0.05)

            assert chat_service.get_chat_admission().active_count == 0
            if during == "saver":
                assert saver_cancelled.is_set()

            # The user message was committed before generation; no
            # assistant row was ever written.
            history = client.get(
                f"{base_url}/conversations/{conversation_id}/messages"
            )
            assert history.status_code == 200
            body = history.json()
            assert body["total"] == 1
            assert body["items"][0]["role"] == "user"
            assert body["items"][0]["client_message_id"] == str(
                client_message_id
            )
            assert body["items"][0]["reply_to_message_id"] is None
    finally:
        embedding.release.set()
        classifier.release.set()
        saver_release.set()

        with psycopg.connect(
            ADMIN_DATABASE_URL, connect_timeout=5
        ) as conn:
            conn.execute(
                "DELETE FROM public.conversations WHERE id = %s",
                (conversation_id,),
            )
            conn.commit()


def test_framing_is_valid_over_the_wire(live_server):
    base_url, embedding, _, _ = live_server
    embedding.release.set()

    conversation_id = uuid.uuid4()
    try:
        with httpx.Client(timeout=20) as client:
            response = client.post(
                f"{base_url}/conversations/{conversation_id}/messages",
                json={
                    "client_message_id": str(uuid.uuid4()),
                    "message": "How long do returns take?",
                },
            )

        assert response.status_code == 200
        assert response.text.endswith("\n\n")

        blocks = [
            block
            for block in response.text.split("\n\n")
            if block.strip()
        ]
        names = [
            block.split("\n", 1)[0].removeprefix("event: ")
            for block in blocks
        ]
        assert names == [
            "conversation",
            "user_message",
            "status",
            "assistant_message",
            "done",
        ]
        for block in blocks:
            assert block.startswith("event: ")
            assert "\ndata: " in block
            json.loads(block.split("\ndata: ", 1)[1])
    finally:
        with psycopg.connect(
            ADMIN_DATABASE_URL, connect_timeout=5
        ) as conn:
            conn.execute(
                "DELETE FROM public.conversations WHERE id = %s",
                (conversation_id,),
            )
            conn.commit()
