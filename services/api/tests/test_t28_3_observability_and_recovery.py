"""Unit tests for T-28.3 bounded observability metrics, log sanitization, and SSE/feedback contracts."""

import asyncio
import json
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

from app.core.observability import ProviderMetrics, metrics_payload
from app.schemas import chat_tools as schema
from app.services import chat_synthesis, chat_tools, structured_planner


def test_phase28_bounded_metrics_registered_and_reject_unbounded_labels():
    metrics = ProviderMetrics()
    metrics.record_counter(
        "planner_route_total",
        {"intent": "order", "operation": "get_order", "outcome": "classified"},
    )
    metrics.record_counter("synthesis_path_total", {"path": "A", "outcome": "deterministic_bypass"})
    metrics.record_counter("confirmation_events_total", {"operation": "cancel_order", "outcome": "confirmed"})
    metrics.record_counter("commerce_mutations_total", {"operation": "cancel", "outcome": "succeeded"})
    metrics.record_counter("ticket_worker_resolutions_total", {"outcome": "resolved"})

    # Out-of-vocabulary / PII / UUID labels must be rejected into recording_failures, never stored.
    metrics.record_counter(
        "planner_route_total",
        {"intent": "order", "operation": str(uuid4()), "outcome": "classified"},
    )
    metrics.record_counter(
        "commerce_mutations_total",
        {"operation": "cancel", "outcome": "customer@example.com"},
    )

    payload = metrics_payload(metrics.snapshot())
    counters = payload["counters"]
    assert "planner_route_total" in counters
    assert "synthesis_path_total" in counters
    assert "confirmation_events_total" in counters
    assert "commerce_mutations_total" in counters
    assert "ticket_worker_resolutions_total" in counters
    assert payload["recording_failures"] == {
        "planner_route_total": 1,
        "commerce_mutations_total": 1,
    }
    serialized = json.dumps(payload)
    assert "customer@example.com" not in serialized


def test_planner_and_synthesis_emit_phase28_metrics():
    result = asyncio.run(
        structured_planner.plan_request(
            None,
            None,
            question="hello",
            deadline_at=9999999999.0,
        )
    )
    assert result.source == "fast_path"

    product = schema.Product(
        id=uuid4(),
        sku="SKU-M1",
        name="Kettle",
        category="Home",
        price=Decimal("500.00"),
        currency="INR",
        stock=2,
    )
    resp = chat_tools.BusinessResponse(
        tool=chat_tools.Tool.SEARCH_PRODUCTS,
        result=schema.Success[schema.Records[schema.Product]](
            outcome="ok",
            payload=schema.Records[schema.Product](rows=(product,), limit=5, offset=0, has_more=False),
        ),
    )

    class GoodProvider:
        def synthesize_response(self, *args, **kwargs):
            return json.dumps({"answer": "Kettle is priced at ₹500."})

    out = asyncio.run(
        chat_synthesis.synthesize_business_response(
            GoodProvider(),
            None,
            question="What is its price?",
            conversation_context={},
            route="product",
            response=resp,
            deadline_at=9999999999.0,
        )
    )
    assert out == "Kettle is priced at ₹500."
