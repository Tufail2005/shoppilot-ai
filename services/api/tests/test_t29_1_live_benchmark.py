"""T-29.1 live Gemini stage-level latency and concurrency benchmark.

Gated on ``T29_LIVE_BENCHMARK=1`` so standard offline pytest runs skip it.
Executed on a disposable local Supabase stack with synthetic seed data.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import statistics
import threading
import time
import uuid

from google.genai.models import Models
from google.genai._gaos.google_genai import GeminiNextGenInteractions
import psycopg
from psycopg_pool import AsyncConnectionPool
import pytest

from app.core.config import get_settings
from app.core.observability import provider_metrics
from app.repositories.ticket_jobs import WorkerDatabase
from app.services import embeddings, generation
from app.ticket_worker import TicketWorker


pytestmark = pytest.mark.skipif(
    os.environ.get("T29_LIVE_BENCHMARK") != "1",
    reason="T-29.1 live benchmark requires explicit T29_LIVE_BENCHMARK=1",
)

POLICY_DOCS = (
    (
        "Return & Refund Policy",
        "Customers may return eligible items within 30 days of delivery for a full refund.",
    ),
    (
        "Electronics Return Policy",
        "Electronics must be unopened and returned within 14 days of delivery.",
    ),
    (
        "Shipping & Order Cancellation Policy",
        "Orders in pending or confirmed status may be cancelled before shipment. "
        "Standard shipping takes 3 to 5 business days.",
    ),
)


class _CallBudgetExceeded(RuntimeError):
    pass


class _LiveCallTracker:
    def __init__(self, max_calls: int) -> None:
        self.max_calls = max_calls
        self._lock = threading.Lock()
        self.calls: list[dict] = []

    def count(self) -> int:
        with self._lock:
            return len(self.calls)

    def _reserve(self, kind: str) -> int:
        with self._lock:
            if len(self.calls) >= self.max_calls:
                raise _CallBudgetExceeded(
                    f"Physical Gemini call budget exceeded ({len(self.calls)}/{self.max_calls})"
                )
            idx = len(self.calls)
            self.calls.append({"idx": idx, "kind": kind, "done": False})
            return idx

    def _finish(self, idx: int, *, duration_s: float, ok: bool, error: str | None) -> None:
        with self._lock:
            self.calls[idx].update(
                {"duration_s": round(duration_s, 4), "ok": ok, "error": error, "done": True}
            )

    @contextmanager
    def patch_sdk(self):
        orig_gen = Models.generate_content
        orig_emb = Models.embed_content
        orig_inter = GeminiNextGenInteractions.create
        tracker = self

        def wrapped_inter(self_inter, *args, **kwargs):
            idx = tracker._reserve("generate")
            t0 = time.perf_counter()
            try:
                res = orig_inter(self_inter, *args, **kwargs)
                tracker._finish(idx, duration_s=time.perf_counter() - t0, ok=True, error=None)
                return res
            except Exception as exc:
                tracker._finish(
                    idx, duration_s=time.perf_counter() - t0, ok=False, error=type(exc).__name__
                )
                raise

        def wrapped_gen(self_models, *args, **kwargs):
            idx = tracker._reserve("generate")
            t0 = time.perf_counter()
            try:
                res = orig_gen(self_models, *args, **kwargs)
                tracker._finish(idx, duration_s=time.perf_counter() - t0, ok=True, error=None)
                return res
            except Exception as exc:
                tracker._finish(
                    idx, duration_s=time.perf_counter() - t0, ok=False, error=type(exc).__name__
                )
                raise

        def wrapped_emb(self_models, *args, **kwargs):
            idx = tracker._reserve("embed")
            t0 = time.perf_counter()
            try:
                res = orig_emb(self_models, *args, **kwargs)
                tracker._finish(idx, duration_s=time.perf_counter() - t0, ok=True, error=None)
                return res
            except Exception as exc:
                tracker._finish(
                    idx, duration_s=time.perf_counter() - t0, ok=False, error=type(exc).__name__
                )
                raise

        Models.generate_content = wrapped_gen
        Models.embed_content = wrapped_emb
        GeminiNextGenInteractions.create = wrapped_inter
        try:
            yield self
        finally:
            Models.generate_content = orig_gen
            Models.embed_content = orig_emb
            GeminiNextGenInteractions.create = orig_inter


def _parse_sse_stream(
    response,
    *,
    t_start: float | None = None,
) -> tuple[list[tuple[str, dict]], float, float]:
    """Read SSE response and return (events, ttf_sse_s, first_meaningful_s)."""
    origin = time.perf_counter() if t_start is None else t_start
    ttf_sse: float | None = None
    first_meaningful: float | None = None
    events: list[tuple[str, dict]] = []
    event_name = "message"
    data_lines: list[str] = []

    for line in response.iter_lines():
        now = time.perf_counter() - origin
        if ttf_sse is None and line:
            ttf_sse = now
        if line == "":
            if data_lines:
                raw = "\n".join(data_lines)
                try:
                    payload = json.loads(raw)
                except json.JSONDecodeError:
                    payload = {"raw": raw}
                events.append((event_name, payload))
                has_meaningful_content = (
                    (event_name == "token" and bool(str(payload.get("text") or payload.get("delta") or "").strip()))
                    or (
                        event_name in {"answer", "assistant_message"}
                        and bool(str(payload.get("answer") or payload.get("content") or "").strip())
                    )
                    or (event_name == "confirmation" and bool(payload.get("confirmation_id") or payload.get("id")))
                    or (event_name == "receipt" and bool(payload))
                )
                if first_meaningful is None and has_meaningful_content:
                    first_meaningful = now
            event_name = "message"
            data_lines = []
        elif line.startswith("event:"):
            event_name = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].strip())

    return events, round(ttf_sse or 0.0, 4), round(first_meaningful or 0.0, 4)


def _stats(values: list[float]) -> dict:
    if not values:
        return {"n": 0}
    s = sorted(values)
    n = len(s)
    return {
        "n": n,
        "min": round(s[0], 4),
        "p50": round(statistics.median(s), 4),
        "p95": round(s[math.ceil(0.95 * n) - 1], 4),
        "mean": round(statistics.fmean(s), 4),
        "max": round(s[-1], 4),
    }


def _seed_public_policy_docs(dsn: str) -> None:
    provider = embeddings.create_gemini_provider()
    vectors = provider.embed_documents([text for _, text in POLICY_DOCS])
    with psycopg.connect(dsn) as conn:
        with conn.transaction():
            for (title, text), vec in zip(POLICY_DOCS, vectors):
                doc_id = uuid.uuid4()
                conn.execute(
                    """
                    INSERT INTO public.documents (id, title, storage_path, visibility, status)
                    VALUES (%s, %s, %s, 'public', 'ready')
                    """,
                    (doc_id, title, f"bench/{doc_id}.txt"),
                )
                conn.execute(
                    """
                    INSERT INTO public.document_chunks (document_id, content, chunk_index, embedding)
                    VALUES (%s, %s, 0, %s::vector)
                    """,
                    (doc_id, text, json.dumps(vec)),
                )


def _create_conversation(_client) -> str:
    return str(uuid.uuid4())


def _send_turn(client, conversation_id: str, *, message: str | None = None, confirmation: dict | None = None) -> dict:
    payload: dict = {"client_message_id": str(uuid.uuid4())}
    if message is not None:
        payload["message"] = message
    if confirmation is not None:
        payload["confirmation"] = confirmation
    t0 = time.perf_counter()
    with client.stream("POST", f"/conversations/{conversation_id}/messages", json=payload) as resp:
        status_code = resp.status_code
        events, ttf_sse, first_meaningful = _parse_sse_stream(resp, t_start=t0)
    e2e = round(time.perf_counter() - t0, 4)

    tokens: list[str] = []
    answer_text = ""
    confirmation_id = None
    error_detail = None
    for ev, data in events:
        if ev == "token":
            tokens.append(str(data.get("text") or data.get("delta") or ""))
        elif ev in ("answer", "assistant_message"):
            answer_text = str(data.get("answer") or data.get("content") or "")
        elif ev == "done" and not answer_text:
            answer_text = str(data.get("answer") or data.get("content") or "")
        elif ev == "confirmation":
            confirmation_id = data.get("confirmation_id") or data.get("id")
        elif ev == "error":
            error_detail = data

    if not answer_text and tokens:
        answer_text = "".join(tokens)

    return {
        "status_code": status_code,
        "http_ok": status_code == 200 and error_detail is None,
        "semantic_answer_ok": status_code == 200 and error_detail is None and (
            bool(answer_text.strip()) or confirmation_id is not None
        ),
        "e2e_s": e2e,
        "ttf_sse_s": ttf_sse,
        "first_meaningful_s": first_meaningful,
        "events": [ev for ev, _ in events],
        "answer_preview": answer_text[:200],
        "confirmation_id": confirmation_id,
        "error": error_detail,
    }


def _snapshot_metrics() -> dict:
    snap = provider_metrics.snapshot()
    return {
        "counters": snap.counters,
        "durations": {
            name: [
                {
                    "labels": d.labels,
                    "count": d.count,
                    "sum_s": round(d.sum_seconds, 4),
                    "min_s": round(d.min_seconds, 4) if d.min_seconds is not None else None,
                    "max_s": round(d.max_seconds, 4) if d.max_seconds is not None else None,
                }
                for d in series
            ]
            for name, series in snap.durations.items()
        },
        "recording_failures": snap.recording_failures,
    }


def test_t29_1_live_benchmark(customer_client):
    settings = get_settings()
    assert settings.gemini_api_key is not None, "GEMINI_API_KEY must be configured"
    max_calls = int(os.environ.get("T29_MAX_CALLS", "85"))
    dsn = os.environ["TEST_DATABASE_URL"]
    admin_dsn = os.environ.get("TEST_ADMIN_DATABASE_URL", dsn)
    tracker = _LiveCallTracker(max_calls=max_calls)
    created_cids: list[str] = []
    created_ticket_ids: list[str] = []
    with psycopg.connect(admin_dsn) as conn:
        initial_audit_ids = [
            r[0] for r in conn.execute("SELECT id FROM public.audit_logs").fetchall()
        ]

    try:
        with tracker.patch_sdk():
            _seed_public_policy_docs(admin_dsn)

            # ------------------------------------------------------------------
            # 1. Sequential baseline (conc = 1)
            # ------------------------------------------------------------------
            seq_results = []
            problematic_queries = [
                ("Q1_last_order_cost", "How much did my last order cost?", lambda r: r["status_code"] == 200 and bool(r["answer_preview"])),
                ("Q2_show_orders", "Show me my orders.", lambda r: r["status_code"] == 200 and bool(r["answer_preview"])),
                ("Q3_return_policy", "What is the return policy?", lambda r: r["status_code"] == 200 and ("30" in r["answer_preview"] or "14" in r["answer_preview"] or "return" in r["answer_preview"].lower())),
                ("Q4_products_in_stock", "How many products are in stock?", lambda r: r["status_code"] == 200 and bool(r["answer_preview"])),
                ("Q5_price_ambiguous", "What is the price of this product?", lambda r: r["status_code"] == 200 and bool(r["answer_preview"])),
                ("Q6_payment_status", "What is the payment status of my latest order?", lambda r: r["status_code"] == 200 and bool(r["answer_preview"])),
            ]
            for name, query, check in problematic_queries:
                cid = _create_conversation(customer_client)
                created_cids.append(cid)
                c0 = tracker.count()
                res = _send_turn(customer_client, cid, message=query)
                res["name"] = name
                res["calls"] = tracker.count() - c0
                res["semantic_ok"] = check(res)
                seq_results.append(res)

            # Contextual follow-up (2 turns)
            ctx_cid = _create_conversation(customer_client)
            created_cids.append(ctx_cid)
            c0 = tracker.count()
            t1 = _send_turn(customer_client, ctx_cid, message="What is the return policy?")
            t1.update({"name": "CTX_T1_policy", "calls": tracker.count() - c0, "semantic_ok": t1["status_code"] == 200 and bool(t1["answer_preview"])})
            seq_results.append(t1)

            c0 = tracker.count()
            t2 = _send_turn(customer_client, ctx_cid, message="How many days do I have for electronics?")
            t2.update({"name": "CTX_T2_electronics", "calls": tracker.count() - c0, "semantic_ok": t2["status_code"] == 200 and "14" in t2["answer_preview"]})
            seq_results.append(t2)

            # AI mutation preparation + deterministic confirmation execution
            mut_cid = _create_conversation(customer_client)
            created_cids.append(mut_cid)
            c0 = tracker.count()
            mut_prep = _send_turn(customer_client, mut_cid, message="Create a support ticket because my latest order is delayed")
            mut_prep.update({"name": "MUT_prep_ticket", "calls": tracker.count() - c0, "semantic_ok": mut_prep["status_code"] == 200 and mut_prep["confirmation_id"] is not None})
            seq_results.append(mut_prep)
            if mut_prep["confirmation_id"]:
                c0 = tracker.count()
                mut_exec = _send_turn(
                    customer_client,
                    mut_cid,
                    message="Confirm",
                    confirmation={"confirmation_id": mut_prep["confirmation_id"], "decision": "confirm"},
                )
                mut_exec.update({"name": "MUT_confirm_ticket", "calls": tracker.count() - c0, "semantic_ok": mut_exec["status_code"] == 200 and mut_exec["error"] is None})
                seq_results.append(mut_exec)

            # TicketGraph investigation via TicketWorker.once
            t_resp = customer_client.post(
                "/tickets",
                json={
                    "subject": "Return policy question",
                    "description": "How many days do I have to return unopened electronics?",
                },
            )
            assert t_resp.status_code in (200, 201), t_resp.text
            created_ticket_ids.append(str(t_resp.json()["id"]))

            async def _run_worker_once() -> bool:
                async with AsyncConnectionPool(admin_dsn, min_size=1, max_size=2, open=False) as pool:
                    worker = TicketWorker(
                        WorkerDatabase(pool),
                        generation.create_gemini_generation_provider(),
                        embeddings.create_gemini_provider(),
                    )
                    try:
                        return await worker.once()
                    finally:
                        await worker.limiters.aclose()

            c0 = tracker.count()
            tw0 = time.perf_counter()
            worker_ran = asyncio.run(_run_worker_once())
            tw_elapsed = round(time.perf_counter() - tw0, 4)
            ticket_result = {
                "name": "TICKET_worker_once",
                "ran": worker_ran,
                "e2e_s": tw_elapsed,
                "calls": tracker.count() - c0,
            }

            # ------------------------------------------------------------------
            # 2. Concurrency = 2 (6 RAG policy queries)
            # ------------------------------------------------------------------
            if os.environ.get("T29_CLOSEOUT_ONLY") == "1":
                conc2_results, conc2_wall, conc2_calls = [], 0.0, 0
                conc4_results, conc4_wall, conc4_calls = [], 0.0, 0
            else:
                conc2_prompts = [
                    "What is the return policy?",
                    "What is the shipping policy?",
                    "How many days do I have to return electronics?",
                    "Can I cancel an order in pending status?",
                    "What is the return policy for eligible items?",
                    "How long does standard shipping take?",
                ]
                conc2_cids = [_create_conversation(customer_client) for _ in conc2_prompts]
                created_cids.extend(conc2_cids)
                c0 = tracker.count()
                t_c2 = time.perf_counter()
                with ThreadPoolExecutor(max_workers=2) as pool:
                    conc2_results = list(
                        pool.map(lambda p: _send_turn(customer_client, p[0], message=p[1]), zip(conc2_cids, conc2_prompts))
                    )
                conc2_wall = round(time.perf_counter() - t_c2, 4)
                conc2_calls = tracker.count() - c0

                # ------------------------------------------------------------------
                # 3. Concurrency = 4 (8 mixed queries: 6 RAG + 2 Path A reads)
                # ------------------------------------------------------------------
                conc4_prompts = [
                    "What is the return policy?",
                    "What is the shipping policy?",
                    "Show me my orders.",
                    "How many days do I have to return electronics?",
                    "Can I cancel a processing order?",
                    "How much did my last order cost?",
                    "What is the return policy for eligible items?",
                    "How long does standard shipping take?",
                ]
                conc4_cids = [_create_conversation(customer_client) for _ in conc4_prompts]
                created_cids.extend(conc4_cids)
                c0 = tracker.count()
                t_c4 = time.perf_counter()
                with ThreadPoolExecutor(max_workers=4) as pool:
                    conc4_results = list(
                        pool.map(lambda p: _send_turn(customer_client, p[0], message=p[1]), zip(conc4_cids, conc4_prompts))
                    )
                conc4_wall = round(time.perf_counter() - t_c4, 4)
                conc4_calls = tracker.count() - c0

        def _group_summary(results: list[dict], *, wall_s: float | None = None, calls: int | None = None, mix: str) -> dict:
            ok_results = [r for r in results if r["status_code"] == 200 and r["error"] is None]
            semantic_ok_results = [r for r in results if r.get("semantic_answer_ok")]
            fail_results = [r for r in results if r["status_code"] != 200 or r["error"] is not None]
            summary = {
                "sample_size": len(results),
                "request_mix": mix,
                "success_count": len(ok_results),
                "semantic_answer_count": len(semantic_ok_results),
                "failure_count": len(fail_results),
                "e2e_stats_success": _stats([r["e2e_s"] for r in ok_results]),
                "e2e_stats_failure": _stats([r["e2e_s"] for r in fail_results]),
                "ttf_sse_stats_success": _stats([r["ttf_sse_s"] for r in ok_results]),
                "first_meaningful_stats_success": _stats([r["first_meaningful_s"] for r in ok_results]),
                "statuses": [r["status_code"] for r in results],
                "errors": [r["error"] for r in results if r["error"] is not None],
            }
            if wall_s is not None:
                summary["wall_s"] = wall_s
            if calls is not None:
                summary["physical_calls"] = calls
            return summary

        report = {
            "config": {
                "gemini_generation_model": settings.gemini_generation_model,
                "embedding_model": embeddings.EMBEDDING_MODEL,
                "gemini_generation_max_concurrency": settings.gemini_generation_max_concurrency,
                "gemini_embedding_max_concurrency": settings.gemini_embedding_max_concurrency,
                "gemini_generation_timeout_seconds": settings.gemini_generation_timeout_seconds,
                "gemini_embedding_timeout_seconds": settings.gemini_embedding_timeout_seconds,
                "rag_provider_concurrency_wait_seconds": settings.rag_provider_concurrency_wait_seconds,
                "gemini_shared_budget": settings.gemini_shared_budget,
            },
            "physical_calls_total": tracker.count(),
            "physical_calls_by_kind": {
                "embed": sum(1 for c in tracker.calls if c["kind"] == "embed"),
                "generate": sum(1 for c in tracker.calls if c["kind"] == "generate"),
                "failed": sum(1 for c in tracker.calls if not c.get("ok")),
            },
            "sdk_call_stats": {
                "embed": _stats([c["duration_s"] for c in tracker.calls if c["kind"] == "embed" and c.get("ok")]),
                "generate": _stats([c["duration_s"] for c in tracker.calls if c["kind"] == "generate" and c.get("ok")]),
            },
            "sequential": {
                **_group_summary(seq_results, mix="6 problematic + 2 ctx + 2 mutation"),
                "results": seq_results,
                "ticket_worker": ticket_result,
            },
            "concurrency_2": _group_summary(
                conc2_results,
                wall_s=conc2_wall,
                calls=conc2_calls,
                mix="6 RAG policy queries",
            ),
            "concurrency_4": _group_summary(
                conc4_results,
                wall_s=conc4_wall,
                calls=conc4_calls,
                mix="6 RAG policy queries + 2 Path A reads",
            ),
            "metrics_snapshot": _snapshot_metrics(),
        }

        out_path = os.environ.get("T29_REPORT_PATH")
        if out_path:
            Path(out_path).parent.mkdir(parents=True, exist_ok=True)
            Path(out_path).write_text(json.dumps(report, indent=2), encoding="utf-8")

        print("\n=== T-29.1 LIVE BENCHMARK REPORT ===")
        print(json.dumps(report, indent=2))
        assert tracker.count() <= max_calls
        assert any(r["status_code"] == 200 for r in seq_results)
    finally:
        with psycopg.connect(admin_dsn) as conn:
            with conn.transaction():
                if created_cids:
                    conn.execute(
                        "DELETE FROM public.conversations WHERE id = ANY(%s::uuid[])",
                        (created_cids,),
                    )
                conn.execute("DELETE FROM public.documents WHERE storage_path LIKE 'bench/%'")
                if initial_audit_ids:
                    conn.execute(
                        "DELETE FROM public.audit_logs WHERE id <> ALL(%s::uuid[])",
                        (initial_audit_ids,),
                    )
                else:
                    conn.execute("DELETE FROM public.audit_logs")
