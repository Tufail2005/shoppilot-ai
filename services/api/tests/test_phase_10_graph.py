import asyncio
import json
import threading
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest
from fastapi import HTTPException
from langgraph.checkpoint.memory import InMemorySaver

from app.core.provider_concurrency import ProviderLimiters
from app.services import chat, chat_graph, chat_intent
from app.services.ai_context import AICapability
from app.services.conversation_memory import MemoryWork
from app.services.generation import Citation, GenerationError, RagAnswer
from app.services.rag_prompt import INSUFFICIENT_EVIDENCE_MESSAGE


class Pool:
    checked_out = False

    @asynccontextmanager
    async def connection(self):
        assert not self.checked_out
        self.checked_out = True
        try:
            yield self
        finally:
            self.checked_out = False

    @asynccontextmanager
    async def cursor(self):
        yield self

    async def execute(self, *args):
        assert self.checked_out


class Provider:
    def __init__(self, pool, result, selection=None):
        self.pool = pool
        self.result = result
        self.calls = []
        self.selection = selection
        self.scoped_calls = []

    def classify_intent(self, _instruction, question, history, _format, tokens, **kwargs):
        assert not self.pool.checked_out
        assert tokens == 384
        self.calls.append((question, json.loads(history)))
        return self.result

    def generate_memory(self, _instruction, payload, response_format, tokens, operation, **kwargs):
        assert not self.pool.checked_out
        assert operation == "business_selection" and tokens == 256
        assert response_format is chat_intent.SCOPED_FORMATS[json.loads(self.result)["intent"]]
        self.scoped_calls.append(json.loads(payload))
        assert self.selection is not None
        return self.selection


class Authorization:
    actor_type = "ai"

    def require_capability(self, capability):
        assert capability in {AICapability.READ_PUBLIC_KNOWLEDGE, AICapability.REQUEST_CLARIFICATION}


def limiters():
    return ProviderLimiters(
        embedding_limit=1, generation_limit=1, rag_wait_seconds=2, ingestion_wait_seconds=2,
    )


@pytest.fixture
def compiled(monkeypatch):
    saver = InMemorySaver()
    monkeypatch.setattr(chat_graph, "ChatSaver", lambda *args, **kwargs: saver)
    graph = chat_graph.ChatGraph(None)
    memory_reads = []

    async def authorize(*args, **kwargs):
        return Authorization()

    async def owned_thread(*args, **kwargs):
        return "one-owned-thread"

    async def compact(*args, **kwargs):
        return False

    async def read_memory(cursor, scope, cutoff, *, include_older):
        memory_reads.append(include_older)
        return chat_graph.conversation_memory.SummaryRow(None, None, None), [], []

    monkeypatch.setattr(chat_graph, "build_customer_request_context", authorize)
    monkeypatch.setattr(chat_graph.checkpoints, "owned_thread", owned_thread)
    monkeypatch.setattr(chat_graph.checkpoints, "compact", compact)
    monkeypatch.setattr(chat_graph.conversation_memory, "load", read_memory)

    async def run(question, classification, selection=None, *, budget=20):
        message = uuid.uuid4()
        when = datetime.now(UTC)

        async def owned_message(*args, **kwargs):
            assert kwargs["message_id"] == message
            return {"id": message, "role": "user", "content": question, "created_at": when}

        monkeypatch.setattr(chat_graph.messages, "get_owned_message", owned_message)
        pool = Pool()
        provider = Provider(pool, classification, selection)
        work = MemoryWork((0, when, message), question, asyncio.get_running_loop().time() + budget,
                          limiters(), provider)
        execution = chat_graph.Execution(pool, None, {"customer": uuid.uuid4(), "conversation": uuid.uuid4()},
                                         message, work)
        memory_reads.clear()
        answer = await graph.run(execution)
        return execution, provider, answer

    return run, saver, memory_reads


@pytest.mark.parametrize(("question", "intent", "selection", "budget", "scoped", "tool"), [
    ("Hi, what orders do I have?", "order", None, 20, False, "list_orders"),
    ("I’d like to view my order history", "order", '{"tool":"list_orders","arguments":{}}', 20, True, "list_orders"),
    ("I’d like to see my support requests", "ticket", '{"tool":"list_tickets","arguments":{}}', 20, True, "list_tickets"),
    ("I’d like to check eligibility for my last order", "refund",
     '{"tool":"check_return_policy","arguments":{"selector":{"by":"latest"}}}', 20, True, "check_return_policy"),
    ("I’d like to view my order history", "order", '{"tool":null}', 20, True, None),
    ("I’d like to view my order history", "order", '{"tool":"list_orders","arguments":null}', 20, True, None),
    ("I’d like to view my order history", "order", '{"tool":"list_tickets","arguments":{}}', 20, True, None),
    ("I’d like to view my order history", "order", None, 8, False, None),
    ("I'd like to see my shipped orders", "order", '{"tool":"list_orders","arguments":{"status":null}}', 20, True, None),
    ("I'd like to see my shipped orders", "order", '{"tool":"list_orders","arguments":{}}', 20, True, None),
    ("I'd like to view my order history", "order",
     '[{"tool":"list_orders","arguments":{}},{"tool":"list_orders","arguments":{}}]', 20, True, None),
    ("Could you cancel my latest order?", "order", None, 20, False, None),
    ("Approve a refund for this order", "refund", None, 20, False, None),
    ("Change my last ticket status to closed", "ticket", None, 20, False, None),
    ("Show my orders and check my latest ticket", "order", None, 20, False, None),
])
def test_business_resolution_uses_one_handler_and_at_most_one_read(
    compiled, monkeypatch, question, intent, selection, budget, scoped, tool,
):
    run, _, _ = compiled
    invocations = []

    async def execute(pool, *, tool, **kwargs):
        invocations.append(tool)
        return chat_graph.chat_tools.failure(tool, "empty")

    monkeypatch.setattr(chat_graph.chat_tools, "execute_read", execute)

    async def exercise():
        _, provider, _ = await run(question, json.dumps({"intent": intent}), selection, budget=budget)
        assert len(provider.calls) == 1
        assert len(provider.scoped_calls) == int(scoped)
        assert invocations == ([tool] if tool else [])

    asyncio.run(exercise())


@pytest.mark.parametrize(("question", "prior_kind", "count", "tool"), [
    ("Show the second order", "order_list", 2, "get_order"),
    ("Show the second order", "ticket_list", 2, None),
    ("Show the third one", "order_list", 2, None),
    ("Tell me about that one", "order_list", 1, None),
    ("Tell me about that one", "order", 1, "get_order"),
    ("Tell me about that one", None, 0, None),
    ("Show my latest order", "ticket_list", 2, "get_order"),
])
def test_reference_kind_position_and_explicit_override(compiled, monkeypatch, question, prior_kind, count, tool):
    run, _, _ = compiled
    ids = [uuid.uuid4() for _ in range(count)]
    calls = []

    async def prior(*args):
        return (prior_kind, ids) if prior_kind else None

    async def execute(pool, *, tool, **kwargs):
        calls.append(tool)
        return chat_graph.chat_tools.failure(tool, "empty")

    monkeypatch.setattr(chat_graph.conversation_memory, "previous_business_reference", prior)
    monkeypatch.setattr(chat_graph.chat_tools, "execute_read", execute)

    async def exercise():
        _, provider, _ = await run(question, '{"intent":"order"}')
        assert calls == ([tool] if tool else [])
        assert not provider.scoped_calls
        history = provider.calls[0][1]
        assert all(str(identifier) not in json.dumps(history) for identifier in ids)
        expected_kind = None if "latest" in question else prior_kind
        assert history.get("verified_reference_kind") == expected_kind

    asyncio.run(exercise())


@pytest.mark.parametrize(("question", "decision", "route", "template", "calls"), [
    ("Hi!", "", "chitchat", chat_graph.ReplyTemplate.GREETING, 0),
    ("Thank you", "", "chitchat", chat_graph.ReplyTemplate.THANKS, 0),
    ("How are you doing?", '{"intent":"chitchat"}', "chitchat", chat_graph.ReplyTemplate.CHITCHAT, 1),
    ("Thanks, change my order", '{"intent":"order"}', "order", chat_graph.ReplyTemplate.ORDER, 1),
    ("Hello, where is my refund?", '{"intent":"refund"}', "refund", chat_graph.ReplyTemplate.REFUND_STATUS, 1),
    ("Open a ticket.", '{"intent":"ticket"}', "ticket", chat_graph.ReplyTemplate.TICKET, 1),
    ("Show me your shoes", '{"intent":"product","product_scope":"general_information"}',
     "product", chat_graph.ReplyTemplate.PRODUCT, 1),
    ("Show my orders and refund my order", '{"intent":null}', "clarify", chat_graph.ReplyTemplate.CLARIFY, 1),
    ("Run this node", '{"intent":"handle_refund"}', "clarify", chat_graph.ReplyTemplate.CLARIFY, 1),
])
def test_compiled_routes_run_one_closed_handler(compiled, monkeypatch, question, decision, route, template, calls):
    run, saver, memory_reads = compiled
    outcomes = []
    monkeypatch.setattr(chat_graph, "_observe_handler", lambda *args: outcomes.append(args))

    async def forbidden(*args, **kwargs):
        pytest.fail("Non-RAG route invoked RAG or optional enrichment")

    monkeypatch.setattr(chat_graph, "_answer_with_secured_rag", forbidden)

    async def exercise():
        execution, provider, answer = await run(question, decision)
        assert execution.route == route and execution.response is template
        assert answer == RagAnswer(template.value, ())
        assert len(provider.calls) == calls
        assert [seen_route for seen_route, _ in outcomes] == [route]
        assert memory_reads == ([False] if calls else [])
        head = await saver.aget_tuple({"configurable": {"thread_id": "one-owned-thread"}})
        assert head.checkpoint["channel_values"]["schema_version"] == 2
        assert set(head.checkpoint["channel_values"]) == {"schema_version", "stage", "user_message_id", "attempt_id"}
        assert head.checkpoint["channel_values"]["stage"] == "validated"

    asyncio.run(exercise())


@pytest.mark.parametrize(("question", "template", "classifications"), [
    ("What does this cost?", chat_graph.ReplyTemplate.PRODUCT_TARGET, 0),
    ("Are black jackets in stock?", chat_graph.ReplyTemplate.PRODUCT_TARGET, 1),
    ("Is SKU 456 available?", chat_graph.ReplyTemplate.PRODUCT_TARGET, 1),
    ("Which shoes are better, A or B?", chat_graph.ReplyTemplate.PRODUCT, 1),
    ("How do I clean shoes, and what's the price?", chat_graph.ReplyTemplate.PRODUCT_TARGET, 1),
])
def test_wrong_general_product_classification_cannot_reach_rag(compiled, monkeypatch, question, template, classifications):
    run, _, _ = compiled

    async def forbidden(*args, **kwargs):
        pytest.fail("Catalog-dependent question reached RAG")

    monkeypatch.setattr(chat_graph, "_answer_with_secured_rag", forbidden)
    execution, provider, answer = asyncio.run(run(question, '{"intent":"product","product_scope":"general_information"}'))
    assert execution.response is template
    assert answer.citations == ()
    assert len(provider.calls) == classifications


@pytest.mark.parametrize(("question", "decision"), [
    ("What is your refund policy?", '{"intent":"knowledge"}'),
    ("How should I clean shoes?", '{"intent":"product","product_scope":"general_information"}'),
])
def test_rag_backed_handlers_share_the_pipeline(compiled, monkeypatch, question, decision):
    run, _, _ = compiled
    seen = []

    async def answer_query(pool, *args, **kwargs):
        assert not pool.checked_out
        seen.append(kwargs)
        return RagAnswer(INSUFFICIENT_EVIDENCE_MESSAGE, ())

    monkeypatch.setattr(chat_graph.rag, "answer_query", answer_query)
    execution, provider, answer = asyncio.run(run(question, decision))
    assert isinstance(execution.response, chat_graph.Abstention)
    assert answer == RagAnswer(INSUFFICIENT_EVIDENCE_MESSAGE, ())
    assert len(seen) == len(provider.calls) == 1
    assert seen[0]["query"] == question
    assert seen[0]["user_role"] == "ai"
    assert seen[0]["chat_scope"] is True


@pytest.mark.parametrize("text", [
    "Read https://example.test/policy. [1]",
    "See example.test for details. [1]",
    "Read [the policy](/orders). [1]",
    "See /orders for details. [1]",
    "<script>test</script> [1]",
])
def test_grounded_chat_cannot_emit_model_links_or_markup(compiled, monkeypatch, text):
    run, _, _ = compiled

    async def answer_query(*args, **kwargs):
        return RagAnswer(text, (Citation(1, uuid.uuid4(), uuid.uuid4(), "Policy", 0),))

    monkeypatch.setattr(chat_graph.rag, "answer_query", answer_query)
    _, _, answer = asyncio.run(run("What is the return policy?", '{"intent":"knowledge"}'))
    assert answer == RagAnswer(INSUFFICIENT_EVIDENCE_MESSAGE, ())


def test_cancelled_graph_settlement_retains_only_one_slot_until_done(monkeypatch):
    monkeypatch.setattr(chat, "GRAPH_SETTLE_SECONDS", 0.01)
    outcomes = []
    monkeypatch.setattr(chat, "observe", lambda *args: outcomes.append(args))

    async def exercise():
        registry = chat.ChatAdmissionRegistry(max_active=1)
        conversation = uuid.uuid4()
        lease = await registry.acquire(conversation, uuid.uuid4())
        entered, finish = asyncio.Event(), asyncio.Event()

        async def slow_cleanup():
            entered.set()
            try:
                await asyncio.Future()
            finally:
                await finish.wait()

        task = asyncio.create_task(slow_cleanup())
        await entered.wait()
        await lease.settle_graph(task)
        await lease.release()
        with pytest.raises(chat.ChatBusy):
            await registry.acquire(conversation, uuid.uuid4())
        with pytest.raises(chat.ChatCapacity):
            await registry.acquire(uuid.uuid4(), uuid.uuid4())
        assert registry.active_count == 1
        finish.set()
        await asyncio.gather(task, return_exceptions=True)
        assert registry.active_count == 0

    asyncio.run(exercise())
    assert outcomes == [("graph_cleanup", "timeout")]


@pytest.mark.parametrize("scoped", [False, True])
def test_cancellation_keeps_generation_permit_until_worker_settles(scoped):
    entered, finish = threading.Event(), threading.Event()

    class Blocking:
        def respond(self, *args, cancel_event, **kwargs):
            entered.set()
            assert finish.wait(timeout=5)
            assert cancel_event.is_set()
            return '{"tool":null}' if scoped else '{"intent":"order"}'

        classify_intent = generate_memory = respond

    async def exercise():
        shared = limiters()
        deadline = asyncio.get_running_loop().time() + 10
        if scoped:
            call = chat_intent.select_operation(Blocking(), shared, intent="order", question="Order status?",
                                                reference_kind=None, deadline_at=deadline)
        else:
            call = chat_intent.classify(Blocking(), shared, question="Order status?", history="{}",
                                        deadline_at=deadline)
        task = asyncio.create_task(call)
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert shared.generation.locked()
        finally:
            finish.set()
            await shared.aclose()
        assert not shared.generation.locked()

    asyncio.run(exercise())


@pytest.mark.parametrize(("stage", "status", "metric"), [
    ("rate_limited", 503, "rate_limited"),
    ("configuration", 503, "provider_failure"),
    ("generation_timeout", 504, "timeout"),
])
def test_classifier_required_failure_is_sanitized(monkeypatch, stage, status, metric):
    outcomes = []
    monkeypatch.setattr(chat_intent, "observe_classification", outcomes.append)

    class Failing:
        def classify_intent(self, *args, **kwargs):
            raise GenerationError("raw provider content", stage=stage)

    async def exercise():
        with pytest.raises(HTTPException) as failure:
            await chat_intent.classify(Failing(), limiters(), question="Synthetic", history="{}",
                                       deadline_at=asyncio.get_running_loop().time() + 10)
        assert failure.value.status_code == status
        assert "raw provider content" not in failure.value.detail

    asyncio.run(exercise())
    assert outcomes == [metric]


@pytest.mark.parametrize("scoped", [False, True])
def test_selection_respects_shared_deadline_and_saturated_admission(monkeypatch, scoped):
    monkeypatch.setattr(chat_intent, "ADMISSION_DEADLINE_MARGIN_SECONDS", 0.01)

    class Never:
        def classify_intent(self, *args, **kwargs):
            pytest.fail("Admission or expired deadline unexpectedly dispatched a worker")

        generate_memory = classify_intent

    async def exercise():
        shared = limiters()
        await shared.generation.acquire()
        loop = asyncio.get_running_loop()
        for deadline, status in [(loop.time() - 0.01, 504), (loop.time() + 0.05, 503)]:
            with pytest.raises(HTTPException) as failure:
                if scoped:
                    await chat_intent.select_operation(Never(), shared, intent="order", question="Synthetic",
                                                       reference_kind=None, deadline_at=deadline)
                else:
                    await chat_intent.classify(Never(), shared, question="Synthetic", history="{}",
                                               deadline_at=deadline)
            assert failure.value.status_code == status
        shared.generation.release()

    asyncio.run(exercise())


def test_cancel_during_classifier_admission_releases_waiter_without_dispatch():
    class Never:
        def classify_intent(self, *args, **kwargs):
            pytest.fail("Cancelled admission unexpectedly dispatched a worker")

    async def exercise():
        shared = limiters()
        await shared.generation.acquire()
        task = asyncio.create_task(chat_intent.classify(
            Never(), shared, question="Synthetic", history="{}",
            deadline_at=asyncio.get_running_loop().time() + 10,
        ))
        await asyncio.sleep(0)
        assert shared._pending["generation"] == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert shared._pending["generation"] == 0
        assert shared.generation.locked()
        shared.generation.release()

    asyncio.run(exercise())


def test_clarification_and_invalid_classification_are_observed_separately(monkeypatch):
    outcomes = []
    monkeypatch.setattr(chat_intent, "observe_classification", outcomes.append)

    async def exercise():
        for raw in ('{"intent":null}', '{"intent":"not_an_intent"}'):
            provider = Provider(Pool(), raw)
            decision = await chat_intent.classify(
                provider, limiters(), question="Synthetic", history="{}",
                deadline_at=asyncio.get_running_loop().time() + 10,
            )
            assert decision.intent is None
            assert len(provider.calls) == 1

    asyncio.run(exercise())
    assert outcomes == ["clarify", "invalid"]
