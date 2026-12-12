"""Offline unit tests for T-29.2 tuning, T-29.3 bounded caches, and LazyGenerationProvider.plan_request."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.core.config import get_settings
from app.core.ttl_cache import BoundedTTLCache, normalize_query_key
from app.services import embeddings, rag, retrieval


def test_bounded_ttl_cache_lru_and_ttl(monkeypatch):
    now = [100.0]
    monkeypatch.setattr("app.core.ttl_cache.time.monotonic", lambda: now[0])

    cache: BoundedTTLCache[str, int] = BoundedTTLCache(maxsize=2, ttl_seconds=10.0)
    cache.set("a", 1)
    cache.set("b", 2)
    assert cache.get("a") == 1  # promotes "a"
    cache.set("c", 3)  # evicts LRU "b"
    assert cache.get("b") is None
    assert cache.get("a") == 1
    assert cache.get("c") == 3

    now[0] += 10.1
    assert cache.get("a") is None
    assert cache.get("c") is None


def test_normalize_query_key():
    assert normalize_query_key("  What   is the RETURN policy? ") == "what is the return policy?"


def test_query_embedding_cache_hit_and_clear():
    embeddings.clear_query_embedding_cache()
    calls = 0

    class FakeModels:
        def embed_content(self, *, model, contents, config):
            nonlocal calls
            calls += 1
            return SimpleNamespace(
                embeddings=[SimpleNamespace(values=[0.1] * embeddings.EMBEDDING_DIMENSIONS)]
            )

    provider = embeddings.GeminiEmbeddingProvider(
        SimpleNamespace(models=FakeModels()),
        timeout_seconds=5.0,
    )
    v1 = provider.embed_query(["What is the return policy?"])
    v2 = provider.embed_query(["  what   is the RETURN policy? "])
    assert calls == 1
    assert v1 == v2
    v1[0][0] = 999.0
    assert provider.embed_query(["What is the return policy?"])[0][0] == pytest.approx(0.1)

    embeddings.clear_query_embedding_cache()
    provider.embed_query(["What is the return policy?"])
    assert calls == 2


def test_public_rag_cache_isolates_admin_and_invalidates(monkeypatch):
    retrieval.invalidate_public_rag_cache()
    embed_calls = 0
    sql_calls = 0

    class FakeEmbeddingProvider:
        def embed_query(self, texts):
            nonlocal embed_calls
            embed_calls += 1
            return [[0.1] * embeddings.EMBEDDING_DIMENSIONS]

    async def fake_retrieve_chunks(cursor, *, query_embedding, visibility, max_cosine_distance):
        nonlocal sql_calls
        sql_calls += 1
        return [
            {
                "id": "c1",
                "document_id": "d1",
                "title": "Policy",
                "visibility": "public" if visibility == ["public"] else "internal",
                "chunk_index": 0,
                "content": "Return within 30 days.",
                "distance": 0.1,
            }
        ]

    class FakeCursor:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakePool:
        def connection(self):
            return FakeConn()

    monkeypatch.setattr(retrieval.retrieval_repository, "retrieve_chunks", fake_retrieve_chunks)

    async def _run():
        pool = FakePool()
        emb = FakeEmbeddingProvider()

        # First customer query: miss -> 1 embed + 1 SQL
        r1 = await retrieval.retrieve(pool, emb, query="What is the return policy?", user_role="customer")
        assert len(r1) == 1
        assert embed_calls == 1
        assert sql_calls == 1

        # Second normalized customer/ai query: cache hit -> 0 embed + 0 SQL
        r2 = await retrieval.retrieve(pool, emb, query="  what is the   RETURN policy? ", user_role="ai")
        assert r2 == r1
        assert embed_calls == 1
        assert sql_calls == 1

        # Admin query: NEVER uses public cache (visibility includes internal)
        r_admin = await retrieval.retrieve(pool, emb, query="What is the return policy?", user_role="admin")
        assert r_admin[0]["visibility"] == "internal"
        assert embed_calls == 2
        assert sql_calls == 2

        # Invalidation clears public cache immediately
        retrieval.invalidate_public_rag_cache()
        await retrieval.retrieve(pool, emb, query="What is the return policy?", user_role="customer")
        assert embed_calls == 3
        assert sql_calls == 3

    asyncio.run(_run())


def test_lazy_generation_provider_forwards_plan_request(monkeypatch):
    fake_provider = MagicMock()
    fake_provider.plan_request.return_value = '{"intent":"knowledge"}'
    monkeypatch.setattr(rag, "create_gemini_generation_provider", lambda: fake_provider)

    lazy = rag.LazyGenerationProvider()
    assert lazy.plan_request("inst", "payload") == '{"intent":"knowledge"}'
    fake_provider.plan_request.assert_called_once_with("inst", "payload")


def test_t29_2_config_defaults():
    get_settings.cache_clear()
    settings = get_settings()
    assert settings.gemini_generation_max_concurrency == 2
    assert settings.gemini_generation_timeout_seconds == 20.0
    assert settings.rag_provider_concurrency_wait_seconds == 4.0
    assert settings.gemini_retry_window_seconds == 10.0


def test_query_embedding_cache_key_isolation_and_no_error_caching(monkeypatch):
    embeddings.clear_query_embedding_cache()
    calls = 0

    class FakeModels:
        def embed_content(self, *, model, contents, config):
            nonlocal calls
            calls += 1
            if calls == 1:
                return SimpleNamespace(
                    embeddings=[SimpleNamespace(values=[0.2] * embeddings.EMBEDDING_DIMENSIONS)]
                )
            if calls == 2:
                return SimpleNamespace(
                    embeddings=[SimpleNamespace(values=[0.3] * embeddings.EMBEDDING_DIMENSIONS)]
                )
            raise RuntimeError("transient provider failure")

    p1 = embeddings.GeminiEmbeddingProvider(
        SimpleNamespace(models=FakeModels()),
        model="gemini-embedding-2",
        timeout_seconds=5.0,
    )
    p2 = embeddings.GeminiEmbeddingProvider(
        SimpleNamespace(models=FakeModels()),
        model="gemini-embedding-alt",
        timeout_seconds=5.0,
    )

    assert p1.embed_query(["return policy"])[0][0] == pytest.approx(0.2)
    assert p2.embed_query(["return policy"])[0][0] == pytest.approx(0.3)
    assert calls == 2

    # Different dimensions or prefix must miss cache
    monkeypatch.setattr(embeddings, "QUERY_EMBEDDING_PREFIX", "task: other | query: ")
    with pytest.raises(embeddings.EmbeddingError):
        p1.embed_query(["return policy"])
    assert calls == 3

    # Provider failure must never be cached
    monkeypatch.setattr(embeddings, "QUERY_EMBEDDING_PREFIX", "task: search result | query: ")
    assert p1.embed_query(["return policy"])[0][0] == pytest.approx(0.2)


def test_public_rag_cache_cross_process_and_concurrent_invalidation(monkeypatch):
    retrieval.invalidate_public_rag_cache()
    fp_value = ["1:2026-12-12:100"]
    sql_calls = 0
    mutate_during_fetch = [False]

    class FakeEmbeddingProvider:
        model = "gemini-embedding-2"

        def embed_query(self, texts):
            return [[0.1] * embeddings.EMBEDDING_DIMENSIONS]

    class FakeCursor:
        async def execute(self, *args, **kwargs):
            return None

        async def fetchone(self):
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakePool:
        def connection(self):
            return FakeConn()

    async def fake_fp(_cursor):
        return fp_value[0]

    async def fake_retrieve_chunks(_cursor, *, query_embedding, visibility, max_cosine_distance):
        nonlocal sql_calls
        sql_calls += 1
        if mutate_during_fetch[0]:
            # Simulate concurrent public->internal transition in another process mid-flight
            fp_value[0] = "0:epoch:0"
        return [
            {
                "id": "c1",
                "document_id": "d1",
                "title": "Policy",
                "visibility": "public",
                "chunk_index": 0,
                "content": f"dist={max_cosine_distance}",
                "distance": 0.1,
            }
        ]

    monkeypatch.setattr(retrieval.retrieval_repository, "get_public_kb_fingerprint", fake_fp)
    monkeypatch.setattr(retrieval.retrieval_repository, "retrieve_chunks", fake_retrieve_chunks)

    async def _run():
        pool = FakePool()
        emb = FakeEmbeddingProvider()

        # 1. Concurrent mutation during retrieval must NOT populate cache
        mutate_during_fetch[0] = True
        await retrieval.retrieve(pool, emb, query="return policy", user_role="customer")
        assert sql_calls == 1

        mutate_during_fetch[0] = False
        await retrieval.retrieve(pool, emb, query="return policy", user_role="customer")
        assert sql_calls == 2  # missed because first run did not cache stale result

        # 2. Same fingerprint hits cache
        await retrieval.retrieve(pool, emb, query="return policy", user_role="customer")
        assert sql_calls == 2

        # 3. Cross-process DB fingerprint change invalidates without local invalidate_public_rag_cache()
        fp_value[0] = "2:2026-12-12:200"
        await retrieval.retrieve(pool, emb, query="return policy", user_role="customer")
        assert sql_calls == 3

        # 4. Retrieval config change (rag_max_cosine_distance) misses cache
        monkeypatch.setattr(retrieval, "get_settings", lambda: SimpleNamespace(rag_max_cosine_distance=0.5))
        r_cfg = await retrieval.retrieve(pool, emb, query="return policy", user_role="customer")
        assert r_cfg[0]["content"] == "dist=0.5"
        assert sql_calls == 4

    asyncio.run(_run())


def test_benchmark_first_meaningful_s_excludes_metadata_and_heartbeat():
    import time
    from tests.test_t29_1_live_benchmark import _parse_sse_stream

    lines = [
        "event: conversation",
        'data: {"id": "c1"}',
        "",
        "event: user_message",
        'data: {"id": "m1"}',
        "",
        "event: status",
        'data: {"stage": "generating"}',
        "",
        ": keep-alive",
        "",
        "event: assistant_message",
        'data: {"content": "Your return window is 30 days."}',
        "",
        "event: done",
        'data: {"conversation_id": "c1"}',
        "",
    ]

    class FakeResp:
        def iter_lines(self):
            for idx, ln in enumerate(lines):
                if idx == 9:
                    time.sleep(0.05)
                yield ln

    t0 = time.perf_counter()
    events, ttf_sse, first_meaningful = _parse_sse_stream(FakeResp(), t_start=t0)
    assert len(events) == 5
    assert first_meaningful >= 0.045
    assert first_meaningful > ttf_sse
