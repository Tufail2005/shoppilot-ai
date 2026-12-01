"""Opt-in Gemini acceptance on a disposable stack, without a competing API workload."""

import asyncio
import os
import sys
from datetime import timedelta
from decimal import Decimal
from time import perf_counter
from uuid import uuid4

from google import genai
from google.genai import types
import httpx
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
import pytest

from app.core.config import get_settings
from app.core.provider_retry import SDK_RETRY_ATTEMPTS_DISABLED, RetryPolicy, provider_failure_kind
from app.repositories.documents import _vector_literal
from app.repositories.ticket_jobs import WorkerDatabase
from app.services.embeddings import GeminiEmbeddingProvider
from app.services.generation import GeminiGenerationProvider
from app.services.ticket_graph import classification
from app.ticket_worker import TicketWorker
from tests.test_phase_12_queue import CUSTOMER_ID, queue_db

pytestmark = pytest.mark.skipif(os.getenv("TICKET_LIVE") != "1", reason="opt-in disposable Gemini acceptance")


def test_independent_ticket_workflows(queue_db, monkeypatch):
    conn, dsn = queue_db
    settings = get_settings()
    assert settings.gemini_api_key is not None
    topic = "What does the store return policy say about the time limit?"
    quote = "The synthetic policy allows complete eligible orders to be returned within 30 calendar days of delivery."
    now = conn.execute("select clock_timestamp()").fetchone()[0]
    conn.execute("select shoppilot_ticket.enable_synthetic(%s,'Phase 12 controlled acceptance')",
                 (os.environ["TEST_STACK_ID"],))
    policy = conn.execute("select shoppilot_ticket.publish_policy(%s)",(Jsonb({
        "origin":"synthetic","version":1,"currency":"USD","timezone_name":"UTC",
        "effective_from":(now-timedelta(days=30)).isoformat(),
        "effective_until":(now+timedelta(days=30)).isoformat(),
        "window_days":30,"eligible_status":"delivered","scope":"whole_order",
        "exclude_final_sale":True,"require_condition":True,"require_packaging":True,
        "include_tax":True,"include_shipping":False,"auto_approval_limit":"50.00",
        "approval_ref":"phase-12-live-approved-demo","approval_digest":"\\x"+"ab"*32,
    }),)).fetchone()[0]
    product = conn.execute(
        "insert into public.products(sku,name,price) values('LIVE-P12','Synthetic item',50) returning id",
    ).fetchone()[0]

    def order(status, evidence=False):
        target = conn.execute(
            "insert into public.orders(customer_id,status) values(%s,%s::public.order_status) returning id",
            (CUSTOMER_ID,status),
        ).fetchone()[0]
        if evidence:
            conn.execute("insert into public.order_items(order_id,product_id,quantity,price) values(%s,%s,1,50)",
                         (target,product))
            identity = conn.execute("select shoppilot_ticket.order_items_identity(%s)",(target,)).fetchone()[0]
            conn.execute("select shoppilot_ticket.append_order_facts(%s,%s)",(target,Jsonb({
                "origin":"synthetic","revision":1,"source_ref":"fixture","policy_id":str(policy),
                "purchased_at":(now-timedelta(days=3)).isoformat(),"delivered_at":(now-timedelta(days=1)).isoformat(),
                "delivery_source":"synthetic","delivery_event_ref":"carrier","item_count":1,
                "item_digest":"\\x"+identity["digest"],"any_final_sale":False,"condition_ok":True,
                "packaging_ok":True,"inspection_ref":"inspection","prior_return_count":0,
                "return_history_ref":"returns","currency":"USD","payment_state":"settled","payment_ref":"test",
                "settled_amount":"50.00","gross_merchandise":"50.00","discount":"0","tax":"0","shipping":"0",
                "completed_external_refunds":"0","external_reservations":"0",
                "ledger_complete_at":now.isoformat(),"ledger_ref":"complete",
            })))
        return target

    def ticket(subject, linked=None):
        target = conn.execute(
            "insert into public.tickets(customer_id,subject,order_id) values(%s,%s,%s) returning id",
            (CUSTOMER_ID,subject,linked),
        ).fetchone()[0]
        assert conn.execute("select shoppilot_ticket.schedule_existing(%s,'historical',null,false)",
                            (target,)).fetchone()[0] == "scheduled"
        return target

    fixtures = [
        (ticket(topic),"knowledge","resolved"),
        (ticket("What is the status of my linked order?",order("shipped")),"order","resolved"),
        (ticket("Can I return my whole order?",order("delivered",True)),"return_inquiry","resolved"),
        (ticket("Order status"),"order","waiting_customer"),
        (ticket("I request a full refund for my linked order",order("delivered",True)),"refund_request","waiting_customer"),
    ]
    document = conn.execute(
        "insert into public.documents(title,storage_path,status) values('Synthetic returns','live-p12','ready') returning id",
    ).fetchone()[0]
    client = genai.Client(api_key=settings.gemini_api_key.get_secret_value(),http_options=types.HttpOptions(
        retry_options=types.HttpRetryOptions(attempts=SDK_RETRY_ATTEMPTS_DISABLED),
    ))
    policy_one_attempt = RetryPolicy(max_attempts=1)
    generation = GeminiGenerationProvider(
        client,model=settings.gemini_generation_model,timeout_seconds=10,retry_policy=policy_one_attempt,
    )
    embedding = GeminiEmbeddingProvider(client,timeout_seconds=6,retry_policy=policy_one_attempt)
    transports = []
    original_send = httpx.Client.send

    def send(http_client, request, *args, **kwargs):
        if request.url.host != "generativelanguage.googleapis.com":
            return original_send(http_client,request,*args,**kwargs)
        position = len(transports)
        transports.append((None,None))
        response = original_send(http_client,request,*args,**kwargs)
        transports[position] = (response.status_code,response.headers.get("Retry-After"))
        return response

    monkeypatch.setattr(httpx.Client,"send",send)
    try:
        vector = embedding.embed_query([quote])[0]
    except Exception as exc:
        client.close()
        if provider_failure_kind(exc) == "rate_limited":
            pytest.skip("Inconclusive: Gemini rate limited synthetic fixture embedding; remaining cases not run")
        pytest.fail(f"Gemini fixture embedding unavailable: {provider_failure_kind(exc)}",pytrace=False)
    chunk = conn.execute(
        "insert into public.document_chunks(document_id,content,embedding,chunk_index) "
        "values(%s,%s,%s::extensions.vector,0) returning id",(document,quote,_vector_literal(vector)),
    ).fetchone()[0]
    conn.execute("insert into shoppilot_ticket.knowledge_answers"
                 "(question,document_id,document_version,chunk_id,chunk_digest,quote,answer,approval_ref) "
                 "values(%s,%s,1,%s,sha256(convert_to(%s,'UTF8')),%s,%s,'phase-12-live-approved-demo')",
                 (topic.lower().rstrip("?"),document,chunk,quote,quote,quote))
    provider_calls = []
    classifications = []
    failures = []

    class ObservedGeneration:
        def generate_memory(self,*args,**kwargs):
            provider_calls.append("generation")
            raw = generation.generate_memory(*args,**kwargs)
            if not classifications:
                classifications.append(classification(raw))
            return raw

    class ObservedEmbedding:
        def embed_query(self,*args,**kwargs):
            provider_calls.append("embedding")
            return embedding.embed_query(*args,**kwargs)

    async def execute():
        async with AsyncConnectionPool(dsn,min_size=1,max_size=2,open=False) as pool:
            worker = TicketWorker(WorkerDatabase(pool),ObservedGeneration(),ObservedEmbedding())
            try:
                if os.getenv("TICKET_LIVE_KNOWLEDGE_ONLY")=="1":
                    await run_case(worker,*fixtures[0])
                    return
                successful = True
                for target, expected_issue, expected_status in fixtures:
                    successful = await run_case(worker,target,expected_issue,expected_status)
                if not successful:
                    return
                target = fixtures[-1][0]
                prompt = conn.execute(
                    "select id from public.ticket_messages where ticket_id=%s and clarification_kind='refund_confirmation'",
                    (target,),
                ).fetchone()[0]
                conn.execute("select shoppilot_ticket.submit_reply(%s,%s,%s,%s,%s,null,true)",(
                    CUSTOMER_ID,target,uuid4(),prompt,"I confirm the full-order refund request",
                ))
                if await run_case(worker,target,"refund_request","escalated"):
                    assert conn.execute("select disposition,reserved_amount,settlement from shoppilot_ticket.refund_decisions "
                                        "where ticket_id=%s",(target,)).fetchone() == (
                        "internally_approved",Decimal("50.00"),"not_settled",
                    )
            finally:
                await worker.limiters.aclose()

    async def run_case(worker,target,expected_issue,expected_status):
        start = perf_counter()
        provider_calls.clear()
        classifications.clear()
        transports.clear()
        assert await worker.once()
        job = conn.execute("select status,failure_code,id from shoppilot_ticket.jobs where ticket_id=%s "
                           "order by generation desc limit 1",(target,)).fetchone()
        if job[1]=="provider_rate_limit" or any(code==429 for code,_ in transports):
            pytest.skip(f"Inconclusive: Gemini rate limited {expected_issue}; transport={transports}; remaining cases not run")
        actual = conn.execute("select status::text from public.tickets where id=%s",(target,)).fetchone()[0]
        tools = conn.execute("select tool_name from public.tool_runs where ticket_job_id=%s order by job_ordinal",
                             (job[2],)).fetchall()
        messages = conn.execute("select content from public.ticket_messages where ai_job_id=%s",(job[2],)).fetchall()
        audits = conn.execute("select action from public.audit_logs where metadata->>'job_id'=%s order by created_at",
                              (str(job[2]),)).fetchall()
        print(f"Expected {expected_issue}/{expected_status}; classifier={classifications}; "
              f"tools={tools}; ticket={actual}; job={job[:2]}; messages={messages}; audits={audits}; "
              f"logical={provider_calls}; http={len(transports)} {transports}; "
              f"seconds={perf_counter()-start:.3f}")
        classification_ok = classifications==[expected_issue] or (
            expected_issue=="knowledge" and classifications in (["return_inquiry"],["ambiguous"])
            and tools==[("retrieve_public",)]
        )
        grounded = expected_issue!="knowledge" or (messages==[(quote,)] and conn.execute(
            "select citations->0->>'chunk_id' from public.ticket_messages where ai_job_id=%s",(job[2],),
        ).fetchone()[0]==str(chunk))
        passed = (classification_ok and actual==expected_status and job[0]=="succeeded" and grounded
                  and len(transports)==len(provider_calls))
        if not passed:
            failures.append((expected_issue,job[1] or "semantic_assertion"))
        return passed

    try:
        asyncio.run(execute(),loop_factory=asyncio.SelectorEventLoop if sys.platform=="win32" else None)
        assert not failures, failures
    finally:
        client.close()
