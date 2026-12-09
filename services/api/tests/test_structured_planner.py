import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import HTTPException
from google import genai
from google.genai import interactions

from app.core.observability import provider_metrics
from app.core.provider_budget import SharedProviderBudget
from app.core.provider_concurrency import ProviderBusyError, ProviderLimiters, ProviderShutdownError
from app.core.provider_retry import KIND_RATE_LIMITED, ProviderCallError, RetryPolicy
from app.schemas.request_plan import EXECUTABLE_CHAT_OPERATIONS
from app.services.generation import GeminiGenerationProvider, GenerationError
from app.services.structured_planner import (
    MAX_PLAN_BYTES,
    PLANNER_INSTRUCTION,
    PLANNER_RESPONSE_FORMAT,
    PlannerResult,
    build_planner_payload,
    parse_request_plan,
    plan_request,
    try_fast_path,
)


SAMPLE_ORDER_ID = "11111111-2222-3333-4444-555555555555"
SAMPLE_TICKET_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
SAMPLE_PRODUCT_ID = "99999999-8888-7777-6666-555555555555"


class _StubProvider:
    def __init__(self, responses: list[object]):
        self._responses = list(responses)
        self.calls: list[tuple[str, str, dict, int]] = []

    def plan_request(self, instruction: str, payload: str, response_format: dict, max_tokens: int, **_kwargs) -> str:
        self.calls.append((instruction, payload, response_format, max_tokens))
        item = self._responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return str(item)


def _limiters() -> ProviderLimiters:
    return ProviderLimiters(
        embedding_limit=1,
        generation_limit=2,
        rag_wait_seconds=1.0,
        ingestion_wait_seconds=1.0,
    )


def _metric_delta(before, after, name: str) -> list[tuple[dict, float]]:
    before_map = {
        tuple(sorted(entry["labels"].items())): entry["value"]
        for entry in before.counters.get(name, [])
    }
    deltas = []
    for entry in after.counters.get(name, []):
        key = tuple(sorted(entry["labels"].items()))
        diff = entry["value"] - before_map.get(key, 0)
        if diff:
            deltas.append((dict(entry["labels"]), diff))
    return deltas


# ---------------------------------------------------------------------------
# 1. Deterministic fast paths (0 provider calls)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("greeting", ["Hello!", "  Ｈｅｌｌｏ! ", "Thank   you!", "Good morning"])
def test_fast_path_greetings_and_thanks_use_zero_provider_calls(greeting: str):
    provider = _StubProvider([])
    result = asyncio.run(plan_request(provider, _limiters(), question=greeting, deadline_at=1e12))
    assert isinstance(result, PlannerResult)
    assert result.source == "fast_path"
    assert result.logical_calls == 0
    assert result.plan.intent == "chitchat"
    assert result.plan.operation == "chitchat"
    assert provider.calls == []


def test_fast_path_labeled_sku_uses_zero_provider_calls():
    provider = _StubProvider([])
    result = asyncio.run(
        plan_request(provider, _limiters(), question="What is the price of sku: SP-101?", deadline_at=1e12)
    )
    assert result.source == "fast_path"
    assert result.logical_calls == 0
    assert result.plan.intent == "product"
    assert result.plan.operation == "search_products"
    assert result.plan.parameters.query == "sp-101"
    assert provider.calls == []


@pytest.mark.parametrize(
    ("question", "expected_fields"),
    [
        ("How many units are available?", ["stock", "availability"]),
        ("What does this product cost?", ["price"]),
    ],
)
def test_fast_path_selected_product_attribute_reads_use_zero_provider_calls(
    question: str, expected_fields: list[str]
):
    provider = _StubProvider([])
    result = asyncio.run(
        plan_request(
            provider,
            _limiters(),
            question=question,
            selected_product_id=SAMPLE_PRODUCT_ID,
            deadline_at=1e12,
        )
    )
    assert result.source == "fast_path"
    assert result.logical_calls == 0
    assert result.plan.intent == "product"
    assert result.plan.operation == "search_products"
    assert result.plan.entity.selector == "active"
    assert result.plan.requested_fields == expected_fields
    assert result.plan.follow_up_to_previous is True
    assert provider.calls == []


def test_fast_path_generic_product_question_without_selected_product_clarifies():
    provider = _StubProvider([])
    result = asyncio.run(
        plan_request(
            provider,
            _limiters(),
            question="How many units are available?",
            selected_product_id=None,
            deadline_at=1e12,
        )
    )
    assert result.source == "fast_path"
    assert result.logical_calls == 0
    assert result.plan.operation == "clarify"
    assert result.plan.missing_fields == ["product_target"]
    assert provider.calls == []


def test_fast_path_generic_product_question_with_conversation_context_bypasses_clarify():
    expected_json = json.dumps(
        {
            "intent": "product",
            "operation": "search_products",
            "entity": {"type": "product", "selector": "reference"},
            "requested_fields": ["price"],
            "parameters": {"limit": 1},
            "follow_up_to_previous": True,
        }
    )
    provider = _StubProvider([expected_json])
    history = json.dumps({"recent_questions": ["Show me cotton t-shirts"], "stored_topics": [], "older_questions": []})
    result = asyncio.run(
        plan_request(
            provider,
            _limiters(),
            question="How much does it cost?",
            history=history,
            selected_product_id=None,
            deadline_at=1e12,
        )
    )
    assert result.source == "provider"
    assert result.logical_calls == 1
    assert result.plan.operation == "search_products"
    assert result.plan.entity.selector == "reference"
    assert len(provider.calls) == 1


def test_fast_path_exact_uuid_order_and_ticket_lookups():
    provider = _StubProvider([])
    order_res = asyncio.run(
        plan_request(provider, _limiters(), question=f"Show order {SAMPLE_ORDER_ID}", deadline_at=1e12)
    )
    assert order_res.source == "fast_path"
    assert order_res.logical_calls == 0
    assert order_res.plan.operation == "get_order"
    assert order_res.plan.entity.selector == "id"
    assert order_res.plan.entity.id == SAMPLE_ORDER_ID

    ticket_res = asyncio.run(
        plan_request(
            provider,
            _limiters(),
            question=f"Show ticket {SAMPLE_TICKET_ID} with messages",
            deadline_at=1e12,
        )
    )
    assert ticket_res.source == "fast_path"
    assert ticket_res.logical_calls == 0
    assert ticket_res.plan.operation == "get_ticket"
    assert ticket_res.plan.entity.id == SAMPLE_TICKET_ID
    assert ticket_res.plan.parameters.include_messages is True
    assert provider.calls == []


@pytest.mark.parametrize(
    "question",
    [
        "Hello, where is my refund?",
        "Show my orders and tickets",
        "What was the total of my most recent order?",
        "Cancel my latest order.",
        f"Can I return order {SAMPLE_ORDER_ID}?",
        "What is the tracking number for order " + SAMPLE_ORDER_ID + "?",
    ],
)
def test_ambiguous_mixed_or_nl_requests_bypass_fast_path(question: str):
    assert try_fast_path(question, selected_product_id=SAMPLE_PRODUCT_ID) is None


# ---------------------------------------------------------------------------
# 2. Gemini wire-schema & SDK compatibility (offline)
# ---------------------------------------------------------------------------


def test_wire_schema_strips_null_from_page_filters_and_preserves_strict_objects():
    schema = PLANNER_RESPONSE_FORMAT["schema"]
    assert PLANNER_RESPONSE_FORMAT["mime_type"] == "application/json"
    defs = schema["$defs"]
    for name, fields in {
        "ProductSearch": ("query", "category", "min_price", "max_price"),
        "OrderList": ("status",),
        "TicketList": ("status",),
    }.items():
        props = defs[name]["properties"]
        for field in fields:
            assert "anyOf" not in props[field]
            assert props[field].get("type") != "null"
    assert all(
        d["additionalProperties"] is False
        for d in defs.values()
        if isinstance(d, dict) and d.get("type") == "object"
    )


def test_gemini_sdk_offline_request_construction_with_mock_transport():
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json={"id": "inter-1", "status": "completed", "outputs": []})

    client = genai.Client(
        api_key="test-key",
        http_options={"httpx_client": httpx.Client(transport=httpx.MockTransport(_handler))},
    )
    resp = client.interactions.create(
        model="gemini-2.5-flash",
        input=[interactions.TextContent(text=build_planner_payload(question="What was the total of my most recent order?"))],
        system_instruction=PLANNER_INSTRUCTION,
        store=False,
        response_format=PLANNER_RESPONSE_FORMAT,
        generation_config={"max_output_tokens": 512},
    )
    assert resp.status == "completed"
    assert captured["url"].endswith("/interactions")
    assert captured["body"]["response_format"]["schema"]["title"] == "RequestPlan"
    assert captured["body"]["store"] is False

    # Also verify GeminiGenerationProvider.plan_request end-to-end with a stubbed interactions resource.
    expected_json = json.dumps(
        {
            "intent": "order",
            "operation": "get_order",
            "entity": {"type": "order", "selector": "latest"},
            "requested_fields": ["total"],
            "parameters": {},
        }
    )
    provider = GeminiGenerationProvider(
        SimpleNamespace(
            interactions=SimpleNamespace(
                create=lambda **_kw: SimpleNamespace(status="completed", output_text=expected_json)
            )
        ),
        model="gemini-2.5-flash",
        timeout_seconds=10.0,
        retry_policy=RetryPolicy(max_attempts=1),
    )
    raw = provider.plan_request(
        PLANNER_INSTRUCTION,
        build_planner_payload(question="What was the total of my most recent order?"),
        PLANNER_RESPONSE_FORMAT,
        512,
    )
    plan = parse_request_plan(raw)
    assert plan.operation == "get_order"
    assert plan.entity.selector == "latest"
    assert plan.requested_fields == ["total"]


def test_logical_planner_call_vs_physical_retry_attempts():
    attempts = 0

    class _RetryingInteractions:
        def create(self, **_kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise httpx.ConnectError("transient")
            return SimpleNamespace(
                status="completed",
                output_text=json.dumps(
                    {
                        "intent": "order",
                        "operation": "list_orders",
                        "entity": {"type": "order", "selector": "none"},
                        "parameters": {"limit": 5},
                    }
                ),
            )

    provider = GeminiGenerationProvider(
        SimpleNamespace(interactions=_RetryingInteractions()),
        model="gemini-2.5-flash",
        retry_policy=RetryPolicy(max_attempts=2, initial_delay_seconds=0.001),
    )
    result = asyncio.run(
        plan_request(provider, _limiters(), question="Show me my previous orders.", deadline_at=1e12)
    )
    assert result.logical_calls == 1
    assert attempts == 2
    assert result.plan.operation == "list_orders"


# ---------------------------------------------------------------------------
# 3. Representative interpretation scenarios (offline mocked provider)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("question", "raw_plan", "expected_intent", "expected_op", "expected_exec"),
    [
        (
            "What was the total of my most recent order?",
            {
                "intent": "order",
                "operation": "get_order",
                "entity": {"type": "order", "selector": "latest"},
                "requested_fields": ["total"],
                "parameters": {},
            },
            "order",
            "get_order",
            True,
        ),
        (
            "How much did my last order cost?",
            {
                "intent": "order",
                "operation": "get_order",
                "entity": {"type": "order", "selector": "latest"},
                "requested_fields": ["total"],
                "parameters": {},
            },
            "order",
            "get_order",
            True,
        ),
        (
            "When did I place my latest order?",
            {
                "intent": "order",
                "operation": "get_order",
                "entity": {"type": "order", "selector": "latest"},
                "requested_fields": ["created_at"],
                "parameters": {},
            },
            "order",
            "get_order",
            True,
        ),
        (
            "Show me my previous orders.",
            {
                "intent": "order",
                "operation": "list_orders",
                "entity": {"type": "order", "selector": "none"},
                "parameters": {"limit": 5},
            },
            "order",
            "list_orders",
            True,
        ),
        (
            "How many units are still available?",
            {
                "intent": "product",
                "operation": "search_products",
                "entity": {"type": "product", "selector": "active"},
                "requested_fields": ["stock", "availability"],
                "parameters": {"limit": 1},
                "follow_up_to_previous": True,
            },
            "product",
            "search_products",
            True,
        ),
        (
            "How many products do you sell?",
            {
                "intent": "product",
                "operation": "search_products",
                "entity": {"type": "product", "selector": "none"},
                "requested_fields": ["name"],
                "parameters": {"limit": 10},
            },
            "product",
            "search_products",
            True,
        ),
        (
            "What about after ten days?",
            {
                "intent": "knowledge",
                "operation": "rag_query",
                "entity": {"type": "none", "selector": "none"},
                "parameters": {},
                "follow_up_to_previous": True,
            },
            "knowledge",
            "rag_query",
            True,
        ),
        (
            "Create a support ticket for this chat.",
            {
                "intent": "ticket",
                "operation": "create_ticket",
                "entity": {"type": "none", "selector": "none"},
                "parameters": {"subject": "Support request from chat"},
            },
            "ticket",
            "create_ticket",
            False,
        ),
        (
            "Buy three of these.",
            {
                "intent": "purchase",
                "operation": "prepare_order",
                "entity": {"type": "product", "selector": "active"},
                "parameters": {"quantity": 3},
                "follow_up_to_previous": True,
            },
            "purchase",
            "prepare_order",
            False,
        ),
        (
            "Cancel my latest order.",
            {
                "intent": "order",
                "operation": "cancel_order",
                "entity": {"type": "order", "selector": "latest"},
                "parameters": {},
            },
            "order",
            "cancel_order",
            False,
        ),
    ],
)
def test_representative_nl_scenarios_use_single_logical_call(
    question: str,
    raw_plan: dict,
    expected_intent: str,
    expected_op: str,
    expected_exec: bool,
):
    provider = _StubProvider([json.dumps(raw_plan)])
    result = asyncio.run(
        plan_request(
            provider,
            _limiters(),
            question=question,
            history=json.dumps({"recent": ["What is your return policy?"], "topics": ["returns"]}),
            deadline_at=1e12,
        )
    )
    assert result.source == "provider"
    assert result.logical_calls == 1
    assert len(provider.calls) == 1
    assert result.plan.intent == expected_intent
    assert result.plan.operation == expected_op
    assert (result.plan.operation in EXECUTABLE_CHAT_OPERATIONS) is expected_exec


def test_payload_excludes_sensitive_identity_or_auth_fields():
    payload = json.loads(
        build_planner_payload(
            question="Where is my order?",
            history=json.dumps({"recent": ["Hi"]}),
            selected_product={"sku": "SP-1", "name": "Lamp", "secret": "ignored"},
            verified_reference_kind="order",
        )
    )
    assert payload["question"] == "Where is my order?"
    assert payload["context"]["selected_product"] == {"sku": "SP-1", "name": "Lamp"}
    assert payload["context"]["verified_reference_kind"] == "order"
    assert "customer_id" not in json.dumps(payload)
    assert "role" not in json.dumps(payload)


# ---------------------------------------------------------------------------
# 4. Security & strict validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_payload",
    [
        {"intent": "ticket", "operation": "approve_escalation"},
        {"intent": "order", "operation": "execute_sql"},
        {"intent": "order", "operation": "list_orders", "customer_id": SAMPLE_ORDER_ID},
        {"intent": "order", "operation": "list_orders", "user_id": SAMPLE_ORDER_ID},
        {"intent": "order", "operation": "list_orders", "role": "admin"},
        {"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "latest"}, "total": "0.01"},
        {"intent": "order", "operation": "cancel_order", "entity": {"type": "order", "selector": "latest"}, "approved": True},
        {"intent": "order", "operation": "cancel_order", "entity": {"type": "order", "selector": "latest"}, "confirmed": True},
        {"intent": "product", "operation": "search_products", "parameters": {"query": None}},
        {"intent": "ticket", "operation": "create_ticket", "parameters": {"subject": "ab\x00cd"}},
        {"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "latest"}, "parameters": {"limit": 5}},
        {"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "id", "id": "not-a-uuid"}},
        {"intent": "knowledge", "operation": "get_order", "entity": {"type": "order", "selector": "latest"}},
    ],
)
def test_parse_request_plan_rejects_security_and_contract_violations(bad_payload: dict):
    with pytest.raises(ValueError):
        parse_request_plan(json.dumps(bad_payload))


@pytest.mark.parametrize(
    "raw_text",
    [
        "not json",
        '{"intent":"knowledge","intent":"order"}',
        '{"intent":"knowledge","operation":"rag_query","extra":NaN}',
        "{}",
        "x" * (MAX_PLAN_BYTES + 1),
    ],
)
def test_parse_request_plan_rejects_malformed_and_oversized_json(raw_text: str):
    with pytest.raises(ValueError):
        parse_request_plan(raw_text)


def test_future_mutations_remain_non_executable():
    for op in ("create_ticket", "cancel_order", "initiate_return", "simulate_payment", "prepare_order", "get_refund_status"):
        assert op not in EXECUTABLE_CHAT_OPERATIONS


# ---------------------------------------------------------------------------
# 5. Reliability, failure handling & observability
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_or_exc", "expected_error_kind"),
    [
        ("not-json", "invalid_output"),
        (json.dumps({"intent": "order", "operation": "approve_escalation"}), "invalid_output"),
        (GenerationError("empty", stage="empty_output"), "empty_output"),
    ],
)
def test_invalid_or_empty_output_falls_back_to_clarify_without_second_call(
    raw_or_exc: object, expected_error_kind: str
):
    provider = _StubProvider([raw_or_exc])
    before = provider_metrics.snapshot()
    result = asyncio.run(plan_request(provider, _limiters(), question="Check my order", deadline_at=1e12))
    after = provider_metrics.snapshot()

    assert result.source == "fallback"
    assert result.logical_calls == 1
    assert result.error_kind == expected_error_kind
    assert result.plan.operation == "clarify"
    assert len(provider.calls) == 1
    assert ({"outcome": "invalid"}, 1) in _metric_delta(before, after, "chat_intent_classification_total")


def test_provider_timeout_raises_504_and_records_timeout():
    provider = _StubProvider([GenerationError("timeout", stage="generation_timeout")])
    before = provider_metrics.snapshot()
    with pytest.raises(HTTPException) as exc:
        asyncio.run(plan_request(provider, _limiters(), question="Check my order", deadline_at=1e12))
    after = provider_metrics.snapshot()
    assert exc.value.status_code == 504
    assert ({"outcome": "timeout"}, 1) in _metric_delta(before, after, "chat_intent_classification_total")


def test_expired_deadline_raises_504_without_provider_call():
    provider = _StubProvider([])
    with pytest.raises(HTTPException) as exc:
        asyncio.run(plan_request(provider, _limiters(), question="Check my order", deadline_at=0.0))
    assert exc.value.status_code == 504
    assert provider.calls == []


@pytest.mark.parametrize(
    ("exc", "expected_status", "expected_outcome"),
    [
        (ProviderBusyError("generation"), 503, "capacity"),
        (ProviderShutdownError("generation"), 503, "capacity"),
        (GenerationError("rate", stage="rate_limited"), 503, "rate_limited"),
        (GenerationError("fail", stage="generation_request"), 503, "provider_failure"),
        (RuntimeError("boom"), 503, "provider_failure"),
    ],
)
def test_provider_unavailability_and_admission_rejection_map_cleanly(
    exc: BaseException, expected_status: int, expected_outcome: str
):
    provider = _StubProvider([exc])
    before = provider_metrics.snapshot()
    with patch("app.services.structured_planner.run_bounded", side_effect=exc):
        with pytest.raises(HTTPException) as raised:
            asyncio.run(plan_request(provider, _limiters(), question="Check my order", deadline_at=1e12))
    after = provider_metrics.snapshot()
    assert raised.value.status_code == expected_status
    assert ({"outcome": expected_outcome}, 1) in _metric_delta(before, after, "chat_intent_classification_total")


def test_shared_budget_exhaustion_maps_to_503():
    class _ExhaustedBudget:
        def call(self, *_args, **_kwargs):
            raise ProviderCallError(KIND_RATE_LIMITED, attempts=0)

    provider = GeminiGenerationProvider(
        SimpleNamespace(interactions=SimpleNamespace(create=lambda **_kw: None)),
        model="gemini-2.5-flash",
        shared_budget=_ExhaustedBudget(),
    )
    with pytest.raises(HTTPException) as exc:
        asyncio.run(plan_request(provider, _limiters(), question="Check my order", deadline_at=1e12))
    assert exc.value.status_code == 503


def test_cancellation_propagates_and_records_cancelled():
    provider = _StubProvider([])
    before = provider_metrics.snapshot()
    with patch("app.services.structured_planner.run_bounded", side_effect=asyncio.CancelledError()):
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(plan_request(provider, _limiters(), question="Check my order", deadline_at=1e12))
    after = provider_metrics.snapshot()
    assert ({"outcome": "cancelled"}, 1) in _metric_delta(before, after, "chat_intent_classification_total")


def test_logs_never_emit_customer_message_or_uuids(caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.INFO, logger="app.services.structured_planner")
    secret_question = f"Cancel my order {SAMPLE_ORDER_ID} secret-phrase-xyz"
    provider = _StubProvider(["invalid-json"])
    asyncio.run(plan_request(provider, _limiters(), question=secret_question, deadline_at=1e12))
    combined = "\n".join(record.getMessage() for record in caplog.records)
    assert "secret-phrase-xyz" not in combined
    assert SAMPLE_ORDER_ID not in combined
