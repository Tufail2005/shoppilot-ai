"""Bounded, opt-in Gemini workflows plus deterministic restricted-scope acceptance."""

import asyncio
import os
import sys
from decimal import Decimal
from time import perf_counter
from uuid import uuid4

from google import genai
from google.genai import types
import httpx
from psycopg_pool import AsyncConnectionPool
import pytest

from app.core.config import get_settings
from app.core.provider_retry import SDK_RETRY_ATTEMPTS_DISABLED, RetryPolicy
from app.repositories.ticket_jobs import WorkerDatabase
from app.services.embeddings import GeminiEmbeddingProvider
from app.services.generation import GeminiGenerationProvider
from app.services.ticket_graph import classification
from app.ticket_worker import TicketWorker
from tests.test_phase_12_financial_facts import confirm_refund, enqueue_refund_ticket
from tests.test_phase_12_queue import queue_db  # noqa: F401
from tests.test_phase_13_handoff import ADMIN_ID, CUSTOMER_ID, HandoffFixtures
from tests.test_phase_13_human_decisions import Finance


def _marker(db, ticket):
    return db.execute("select shoppilot_ticket.ticket_state_marker(%s)", (ticket,)).fetchone()[0]


def human_followup(db, ticket, actor, owner, content):
    prompt = db.execute(
        "select shoppilot_ticket.admin_ticket_message(%s,%s,%s,%s,'customer',%s,true)",
        (actor, ticket, uuid4(), _marker(db, ticket), "What would you like us to check next?"),
    ).fetchone()[0]
    reply = db.execute(
        "select shoppilot_ticket.submit_reply(%s,%s,%s,%s,%s,null,false)",
        (owner, ticket, uuid4(), prompt["clarification_id"], content),
    ).fetchone()[0]
    assert reply["sender_type"] == "customer"
    return reply["id"]


live = pytest.mark.skipif(os.getenv("PHASE13_LIVE") != "1", reason="opt-in disposable Phase 13 Gemini acceptance")


@pytest.mark.parametrize("scenario", [
    pytest.param("pending-review", marks=live),
    pytest.param("takeover-fence", marks=live),
    pytest.param("human-return", marks=live),
    "restricted-finance",
])
def test_phase13_live_acceptance(queue_db, monkeypatch, scenario):
    db, dsn = queue_db
    fixtures = HandoffFixtures(db)
    finance = None
    client = None
    calls = []
    transports = []
    issues = []
    routes = []
    publications = []
    receipts = []
    restricted = scenario == "restricted-finance"
    takeover = scenario == "takeover-fence"
    pending = scenario == "pending-review"
    provider = None
    embedding = None
    if not restricted:
        settings = get_settings()
        if settings.gemini_api_key is None:
            pytest.skip("Inconclusive: an approved disposable Gemini key is not configured")
        client = genai.Client(
            api_key=settings.gemini_api_key.get_secret_value(),
            http_options=types.HttpOptions(retry_options=types.HttpRetryOptions(attempts=SDK_RETRY_ATTEMPTS_DISABLED)),
        )
        limit = RetryPolicy(max_attempts=1)
        provider = GeminiGenerationProvider(
            client, model=settings.gemini_generation_model, timeout_seconds=10, retry_policy=limit,
        )
        embedding = GeminiEmbeddingProvider(client, timeout_seconds=6, retry_policy=limit)
        original_send = httpx.Client.send

        def send(http, request, *args, **kwargs):
            if request.url.host != "generativelanguage.googleapis.com":
                return original_send(http, request, *args, **kwargs)
            position = len(transports)
            transports.append(None)
            response = original_send(http, request, *args, **kwargs)
            transports[position] = response.status_code
            return response

        monkeypatch.setattr(httpx.Client, "send", send)

    class Generation:
        def generate_memory(self, *args, **kwargs):
            calls.append("generation")
            raw = '{"issue":"refund_request"}' if restricted else provider.generate_memory(*args, **kwargs)
            issues.append(classification(raw))
            return raw

    class Embedding:
        def embed_query(self, *args, **kwargs):
            calls.append("embedding")
            return embedding.embed_query(*args, **kwargs)

    async def exercise(ticket):
        ready, release = asyncio.Event(), asyncio.Event()

        class ObservePublication(WorkerDatabase):
            async def call(self, query, *params, **kwargs):
                if "shoppilot_ticket.complete(" not in query:
                    return await super().call(query, *params, **kwargs)
                routes.append(params[2].obj["route"])
                if takeover:
                    ready.set()
                    await release.wait()
                result = await super().call(query, *params, **kwargs)
                publications.append(result)
                return result

        async with AsyncConnectionPool(dsn, min_size=1, max_size=2, open=False) as pool:
            worker = TicketWorker(ObservePublication(pool), Generation(), Embedding())
            try:
                if not takeover:
                    assert await worker.once()
                    return
                task = asyncio.create_task(worker.once())
                barrier = asyncio.create_task(ready.wait())
                try:
                    await asyncio.wait((task, barrier), timeout=35, return_when=asyncio.FIRST_COMPLETED)
                    if not ready.is_set():
                        await task
                        return
                    result = db.execute(
                        "select shoppilot_ticket.admin_takeover(%s,%s,%s,%s,null)",
                        (ADMIN_ID, ticket, uuid4(), _marker(db, ticket)),
                    ).fetchone()[0]
                    receipts.append(result)
                    release.set()
                    assert await task
                finally:
                    release.set()
                    if not task.done():
                        task.cancel()
                    barrier.cancel()
                    await asyncio.gather(task, barrier, return_exceptions=True)
            finally:
                await worker.limiters.aclose()

    def run(ticket):
        start = perf_counter()
        asyncio.run(exercise(ticket), loop_factory=asyncio.SelectorEventLoop if sys.platform == "win32" else None)
        job = db.execute(
            "select generation,work_scope,status,outcome,failure_code,id,return_input_id from shoppilot_ticket.jobs "
            "where ticket_id=%s order by generation desc limit 1", (ticket,),
        ).fetchone()
        state = db.execute("select status,assigned_to_type from public.tickets where id=%s", (ticket,)).fetchone()
        messages = db.execute("select sender_type,content from public.ticket_messages where ticket_id=%s "
                              "and not is_internal order by created_at,id", (ticket,)).fetchall()
        tools = db.execute("select tool_name from public.tool_runs where ticket_job_id=%s order by job_ordinal",
                           (job[5],)).fetchall()
        financial = db.execute("select disposition,reserved_amount,settlement from shoppilot_ticket.refund_decisions "
                               "where ticket_id=%s", (ticket,)).fetchall()
        reviews = db.execute("select type,status,proposed_action->>'reason' from public.escalations where ticket_id=%s",
                             (ticket,)).fetchall()
        print(f"{scenario}: classifier={issues}; routes={routes}; tools={tools}; logical={calls}; "
              f"http={len(transports)} {transports}; status/assignment={state}; generation/scope/job={job[:5]}; "
              f"messages={messages}; reviews={reviews}; financial={financial}; "
              f"operation_receipts={len(receipts)}; seconds={perf_counter()-start:.3f}")
        if 429 in transports or job[4] == "provider_rate_limit":
            pytest.skip(f"Inconclusive: Gemini rate limited {scenario}")
        return job, state, tools, financial, reviews, messages

    try:
        if pending:
            finance = Finance(db, dsn, "50.01")
            # Use the published whole-order request grammar. The live
            # classifier and its prompt remain unchanged.
            ticket = enqueue_refund_ticket(db, finance.order, "I request a full refund for my linked order")
            finance.tickets.append(ticket)
            _, state, _, financial, _, _ = run(ticket)
            assert state == ("waiting_customer", "ai") and financial == []
            clarification = publications[-1]["message_id"]
            assert confirm_refund(db, ticket, clarification)["sender_type"] == "customer"
            _, state, _, financial, reviews, _ = run(ticket)
            assert state == ("escalated", "ai") and ("refund_decision", "pending") in [row[:2] for row in reviews]
            assert financial == [("pending_review", Decimal("0.00"), "not_settled")]
        elif takeover:
            ticket = fixtures.ticket(status="open")
            db.execute("update public.tickets set subject='An item is missing from my package' where id=%s", (ticket,))
            fixtures.job(ticket, status="queued")
            job, state, _, financial, _, messages = run(ticket)
            assert receipts and receipts[0]["assignment"]["type"] == "admin"
            assert publications == [None] and job[2:5] == ("cancelled", None, "ticket_changed")
            assert state == ("in_progress", "admin") and messages == [] and financial == []
        else:
            order = fixtures.order()
            ticket = fixtures.assigned_ticket(order_id=order)
            fixtures.job(ticket, outcome="escalated")
            content = ("Please refund the entire order." if restricted
                       else "What is the status of my linked order?")
            reply = human_followup(db, ticket, ADMIN_ID, CUSTOMER_ID, content)
            result = db.execute(
                "select shoppilot_ticket.admin_return_to_ai(%s,%s,%s,%s,'customer_followup',null,%s)",
                (ADMIN_ID, ticket, uuid4(), _marker(db, ticket), reply),
            ).fetchone()[0]
            receipts.append(result)
            job, state, tools, financial, reviews, messages = run(ticket)
            assert job[:3] == (2, "nonfinancial", "succeeded") and str(job[6]) == reply
            assert financial == [] and tools == [("get_order",)]
            assert not any(name == "calculate_refund" for name, in tools)
            if restricted:
                assert routes == ["refund_request"] and transports == []
                assert state == ("escalated", "ai") and reviews[0][2] == "nonfinancial_scope"
            else:
                assert state == ("resolved", "ai")
                assert any(sender == "ai" and "delivered" in text for sender, text in messages)
    finally:
        fixtures.cleanup()
        if finance:
            finance.cleanup()
        if client:
            client.close()
