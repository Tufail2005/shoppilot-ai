"""T-21.4 ChatGraph integration tests: Stage 0 paraphrases, safe dispatch, and call counts."""

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from langgraph.checkpoint.memory import InMemorySaver

from app.core.provider_concurrency import ProviderLimiters
from app.schemas import chat_tools as schema
from app.services import ai_context, chat_graph, chat_tools, plan_resolver, structured_planner
from app.services.ai_context import AICapability, AIContext, AIExecutionMode
from app.services.conversation_memory import MemoryWork
from app.services.generation import GenerationError, RagAnswer


# Exact 12 Stage 0 order paraphrases from stage0_repro.py (9 previously vetoed with CLARIFY_VETO).
STAGE_0_PARAPHRASES: tuple[tuple[str, bool], ...] = (
    ("Show my latest order.", False),
    ("What did I buy most recently?", True),
    ("What was the total of my last purchase?", True),
    ("How much did my previous order cost?", True),
    ("Tell me the amount I paid for my latest order.", True),
    ("When was my last order placed?", True),
    ("How many items are in my most recent order?", True),
    ("What is my latest order?", False),
    ("How much did my last order cost?", True),
    ("What is the total of my latest order?", True),
    ("What is the status of my latest order?", False),
    ("When was my latest order placed?", True),
)


class _DummyPool:
    @asynccontextmanager
    async def connection(self, *, timeout=None):
        yield self

    @asynccontextmanager
    async def cursor(self):
        yield self

    async def execute(self, *args):
        return None


class _CountingStructuredProvider:
    def __init__(self, plan_json: str):
        self.plan_json = plan_json
        self.plan_calls = 0
        self.legacy_classify_calls = 0
        self.legacy_select_calls = 0
        self.synthesis_calls = 0

    def plan_request(self, _instruction, payload, _format, tokens, **_kwargs):
        assert tokens == 512
        self.plan_calls += 1
        return self.plan_json

    def classify_intent(self, *_args, **_kwargs):
        self.legacy_classify_calls += 1
        raise AssertionError("Legacy classify_intent must not be called")

    def generate_memory(self, _instruction, _payload, _format, _tokens, operation="memory", **_kwargs):
        if operation == "business_selection":
            self.legacy_select_calls += 1
            raise AssertionError("Legacy select_operation must not be called")
        return '{"candidate_index":null,"topic":null}'

    def synthesize_response(self, *_args, **_kwargs):
        self.synthesis_calls += 1
        raise AssertionError("Phase 20 deterministic single-reply bypass must not call synthesize_response")


def _build_compiled_graph(monkeypatch, *, customer_id: uuid.UUID, conversation_id: uuid.UUID):
    saver = InMemorySaver()
    monkeypatch.setattr(chat_graph, "ChatSaver", lambda *args, **kwargs: saver)
    graph = chat_graph.ChatGraph(None)

    async def authorize(*args, **kwargs):
        return AIContext(
            mode=AIExecutionMode.CUSTOMER_REQUEST,
            customer_id=customer_id,
            ticket_id=None,
            conversation_id=conversation_id,
            capabilities=ai_context._MODE_CAPABILITIES[AIExecutionMode.CUSTOMER_REQUEST],
            correlation_id="t21-4-test",
        )

    async def owned_thread(*args, **kwargs):
        return "t21-4-thread"

    async def compact(*args, **kwargs):
        return False

    async def read_memory(cursor, scope, cutoff, *, include_older):
        return chat_graph.conversation_memory.SummaryRow(None, None, None), [], []

    monkeypatch.setattr(chat_graph, "build_customer_request_context", authorize)
    monkeypatch.setattr(chat_graph.checkpoints, "owned_thread", owned_thread)
    monkeypatch.setattr(chat_graph.checkpoints, "compact", compact)
    monkeypatch.setattr(chat_graph.conversation_memory, "load", read_memory)
    monkeypatch.setattr(chat_graph.conversation_memory, "previous_business_reference", AsyncMock(return_value=None))
    monkeypatch.setattr(chat_tools, "observe_run", AsyncMock())
    monkeypatch.setattr(chat_tools.payments_repository, "list_order_payments", AsyncMock(return_value=[]))
    return graph


@pytest.mark.parametrize(("question", "was_previously_vetoed"), STAGE_0_PARAPHRASES)
@pytest.mark.parametrize("currency", ["INR", "USD"])
def test_stage0_paraphrases_execute_without_clarify_veto(
    monkeypatch, question, was_previously_vetoed, currency,
):
    assert hasattr(chat_graph, "_corroborated_business") is False
    assert hasattr(chat_graph, "_business_or_template") is False

    customer_id = uuid.uuid4()
    conversation_id = uuid.uuid4()
    order_id = uuid.uuid4()
    item_id = uuid.uuid4()
    product_id = uuid.uuid4()
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    total = Decimal("2370.00") if currency == "INR" else Decimal("79.96")
    unit_price = Decimal("1185.00") if currency == "INR" else Decimal("39.98")
    expected_money = "₹2,370" if currency == "INR" else "USD 79.96"

    graph = _build_compiled_graph(monkeypatch, customer_id=customer_id, conversation_id=conversation_id)
    monkeypatch.setattr(plan_resolver.ownership, "commerce_owner", AsyncMock(return_value=None))
    monkeypatch.setattr(plan_resolver.order_rows, "list_customer_page", AsyncMock(return_value=[{"id": order_id}]))
    monkeypatch.setattr(
        chat_tools.orders,
        "get_order",
        AsyncMock(return_value={
            "id": order_id,
            "status": "delivered",
            "total": total,
            "currency": currency,
            "created_at": now,
            "items": [{
                "id": item_id,
                "product_id": product_id,
                "product_name": "Classic Black T-Shirt",
                "product_sku": "SHP-BLK-001",
                "price": unit_price,
                "quantity": 2,
                "line_total": total,
            }],
        }),
    )

    plan_json = json.dumps({
        "intent": "order",
        "operation": "get_order",
        "entity": {"type": "order", "selector": "latest"},
        "requested_fields": ["status", "total", "created_at", "items"],
        "parameters": {},
    })
    provider = _CountingStructuredProvider(plan_json)
    message_id = uuid.uuid4()

    async def owned_message(*args, **kwargs):
        return {"id": message_id, "role": "user", "content": question, "created_at": now}

    monkeypatch.setattr(chat_graph.messages, "get_owned_message", owned_message)

    limiters = ProviderLimiters(
        embedding_limit=1, generation_limit=1, rag_wait_seconds=2.0, ingestion_wait_seconds=2.0,
    )
    work = MemoryWork(
        cutoff=(0, now, message_id),
        question=question,
        deadline_at=asyncio.get_event_loop().time() + 20 if False else 9999999999.0,
        limiters=limiters,
        provider=provider,
    )
    execution = chat_graph.Execution(
        _DummyPool(),
        None,
        {"customer": customer_id, "conversation": conversation_id},
        message_id,
        work,
    )

    answer = asyncio.run(graph.run(execution))
    assert execution.route == "order"
    assert execution.resolution is not None
    assert execution.resolution.status == "resolved"
    assert isinstance(execution.resolution.execution, plan_resolver.ResolvedToolExecution)
    assert execution.resolution.execution.tool is chat_tools.Tool.GET_ORDER
    assert execution.resolution.execution.resolved_entity_id == order_id
    assert execution.response.tool is chat_tools.Tool.GET_ORDER
    assert execution.response.result.outcome == "ok"
    assert expected_money in answer.answer
    assert "delivered" in answer.answer
    assert "2026-12-01" in answer.answer
    assert answer.answer != chat_graph.ReplyTemplate.CLARIFY.value
    expected_calls = 0 if structured_planner.try_fast_path(question) is not None else 1
    assert provider.plan_calls == expected_calls
    assert provider.legacy_classify_calls == 0
    assert provider.legacy_select_calls == 0
    assert provider.synthesis_calls == 0
    assert execution.planner_result is not None
    assert execution.planner_result.logical_calls == expected_calls
    assert execution.business_reference_kind == "order"
    assert execution.business_reference_ids == (order_id,)


def test_all_plan_resolution_outcomes_dispatch_safely(monkeypatch):
    customer_id = uuid.uuid4()
    conversation_id = uuid.uuid4()
    graph = _build_compiled_graph(monkeypatch, customer_id=customer_id, conversation_id=conversation_id)
    now = datetime.now(UTC)

    dispatched_tools = []

    async def forbid_execute(*args, **kwargs):
        dispatched_tools.append(kwargs.get("tool"))
        raise AssertionError("Non-resolved outcomes must never dispatch tools")

    monkeypatch.setattr(chat_tools, "execute_read", forbid_execute)

    cases = [
        (
            "clarify",
            "Which order?",
            plan_resolver.PlanResolutionResult(
                status="clarify",
                operation="clarify",
                clarification_reason="unclear_reference",
                missing_fields=("order_id",),
            ),
            "clarify",
            chat_graph.ReplyTemplate.CLARIFY.value,
        ),
        (
            "unsupported",
            "Cancel my latest order",
            plan_resolver.PlanResolutionResult(
                status="unsupported",
                operation="cancel_order",
                unsupported_reason="mutation_not_enabled",
            ),
            "order",
            chat_graph.ReplyTemplate.ORDER.value,
        ),
        (
            "resource_unavailable",
            f"Show order {uuid.uuid4()}",
            plan_resolver.PlanResolutionResult(
                status="resource_unavailable",
                operation="get_order",
                message=chat_tools.RESOURCE_UNAVAILABLE,
            ),
            "resolution_failure",
            chat_tools.RESOURCE_UNAVAILABLE,
        ),
        (
            "invalid_parameters",
            "Show me my orders",
            plan_resolver.PlanResolutionResult(
                status="invalid_parameters",
                operation="list_orders",
                message=chat_tools._FAILURE_TEXT["invalid_input"],
            ),
            "resolution_failure",
            chat_tools._FAILURE_TEXT["invalid_input"],
        ),
        (
            "denied",
            "Show me my orders",
            plan_resolver.PlanResolutionResult(
                status="denied",
                operation="list_orders",
                message=chat_tools.RESOURCE_UNAVAILABLE,
            ),
            "resolution_failure",
            chat_tools.RESOURCE_UNAVAILABLE,
        ),
        (
            "unavailable",
            "Show me my orders",
            plan_resolver.PlanResolutionResult(
                status="unavailable",
                operation="list_orders",
                message=chat_tools._FAILURE_TEXT["unavailable"],
            ),
            "resolution_failure",
            chat_tools._FAILURE_TEXT["unavailable"],
        ),
    ]

    for label, question, resolution, expected_route, expected_text in cases:
        message_id = uuid.uuid4()

        async def owned_message(*args, _msg_id=message_id, _q=question, **kwargs):
            return {"id": _msg_id, "role": "user", "content": _q, "created_at": now}

        monkeypatch.setattr(chat_graph.messages, "get_owned_message", owned_message)
        monkeypatch.setattr(
            plan_resolver,
            "validate_and_resolve",
            AsyncMock(return_value=resolution),
        )
        plan_json = json.dumps({
            "intent": "order" if label == "unsupported" else "clarify",
            "operation": "cancel_order" if label == "unsupported" else "clarify",
            "entity": {"type": "order", "selector": "latest"} if label == "unsupported" else {"type": "none", "selector": "none"},
            "parameters": {},
            **({} if label == "unsupported" else {"ambiguity_reason": "unclear_intent"}),
        })
        provider = _CountingStructuredProvider(plan_json)
        limiters = ProviderLimiters(
            embedding_limit=1, generation_limit=1, rag_wait_seconds=2.0, ingestion_wait_seconds=2.0,
        )
        work = MemoryWork(
            cutoff=(0, now, message_id),
            question=question,
            deadline_at=9999999999.0,
            limiters=limiters,
            provider=provider,
        )
        execution = chat_graph.Execution(
            _DummyPool(),
            None,
            {"customer": customer_id, "conversation": conversation_id},
            message_id,
            work,
        )
        answer = asyncio.run(graph.run(execution))
        assert execution.route == expected_route, label
        assert answer == RagAnswer(expected_text, ()), label
        assert execution.business_evidence is None, label
        assert execution.business_reference_kind is None, label
        assert execution.business_reference_ids == (), label
        assert dispatched_tools == [], label


def test_fast_paths_perform_zero_provider_calls_and_provider_failures_surface_api_errors(monkeypatch):
    customer_id = uuid.uuid4()
    conversation_id = uuid.uuid4()
    order_id = uuid.uuid4()
    graph = _build_compiled_graph(monkeypatch, customer_id=customer_id, conversation_id=conversation_id)
    now = datetime.now(UTC)

    class _ForbidProvider:
        def plan_request(self, *_args, **_kwargs):
            raise AssertionError("Fast path must not call plan_request")

        def classify_intent(self, *_args, **_kwargs):
            raise AssertionError("Legacy classify_intent must not be called")

    monkeypatch.setattr(plan_resolver.ownership, "assert_can_access_order", AsyncMock(return_value=None))
    monkeypatch.setattr(
        chat_tools.orders,
        "get_order",
        AsyncMock(return_value={
            "id": order_id,
            "status": "shipped",
            "total": Decimal("499.00"),
            "currency": "INR",
            "created_at": now,
            "items": [],
        }),
    )

    for question in ("Hello!", f"Show order {order_id}"):
        message_id = uuid.uuid4()

        async def owned_message(*args, _msg_id=message_id, _q=question, **kwargs):
            return {"id": _msg_id, "role": "user", "content": _q, "created_at": now}

        monkeypatch.setattr(chat_graph.messages, "get_owned_message", owned_message)
        limiters = ProviderLimiters(
            embedding_limit=1, generation_limit=1, rag_wait_seconds=2.0, ingestion_wait_seconds=2.0,
        )
        work = MemoryWork(
            cutoff=(0, now, message_id),
            question=question,
            deadline_at=9999999999.0,
            limiters=limiters,
            provider=_ForbidProvider(),
        )
        execution = chat_graph.Execution(
            _DummyPool(),
            None,
            {"customer": customer_id, "conversation": conversation_id},
            message_id,
            work,
        )
        answer = asyncio.run(graph.run(execution))
        assert execution.planner_result is not None
        assert execution.planner_result.source == "fast_path"
        assert execution.planner_result.logical_calls == 0
        assert answer.answer

    # Provider timeout preserves 504 without fabricated business answers or legacy fallback.
    class _TimeoutProvider:
        def plan_request(self, *_args, **_kwargs):
            raise GenerationError("timed out", stage="generation_timeout")

    message_id = uuid.uuid4()

    async def owned_timeout_message(*args, **kwargs):
        return {"id": message_id, "role": "user", "content": "What was the total of my last purchase?", "created_at": now}

    monkeypatch.setattr(chat_graph.messages, "get_owned_message", owned_timeout_message)
    monkeypatch.setattr(chat_graph.messages, "get_owned_reply", AsyncMock(return_value=None))
    limiters = ProviderLimiters(
        embedding_limit=1, generation_limit=1, rag_wait_seconds=2.0, ingestion_wait_seconds=2.0,
    )
    work = MemoryWork(
        cutoff=(0, now, message_id),
        question="What was the total of my last purchase?",
        deadline_at=9999999999.0,
        limiters=limiters,
        provider=_TimeoutProvider(),
    )
    execution = chat_graph.Execution(
        _DummyPool(),
        None,
        {"customer": customer_id, "conversation": conversation_id},
        message_id,
        work,
    )
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(graph.run(execution))
    assert exc_info.value.status_code == 504
