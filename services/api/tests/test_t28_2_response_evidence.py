"""Unit tests for T-28.2 ResponseEvidence contract and semantic outcome guard."""

import asyncio
import json
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.provider_concurrency import ProviderDeadlineExceeded
from app.schemas import chat_tools as schema
from app.services import capabilities, chat_synthesis, chat_tools


def _order_detail(*, status="confirmed", payment_status="pending", currency="INR", total="1200.00"):
    return schema.OrderDetail(
        id=uuid4(),
        status=status,
        payment_status=payment_status,
        total=Decimal(total),
        currency=currency,
        created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        items=(),
        has_more_items=False,
    )


def test_response_evidence_rejects_cross_customer_facts():
    c1, c2 = str(uuid4()), str(uuid4())
    with pytest.raises(ValueError, match="different customers"):
        chat_synthesis.ResponseEvidence(
            source="mixed",
            customer_id=c1,
            facts=(
                chat_synthesis.EvidenceFact(
                    source_type="db_read",
                    resource_type="order",
                    resource_id=str(uuid4()),
                    field="status",
                    value="confirmed",
                    customer_id=c1,
                ),
                chat_synthesis.EvidenceFact(
                    source_type="db_read",
                    resource_type="order",
                    resource_id=str(uuid4()),
                    field="status",
                    value="delivered",
                    customer_id=c2,
                ),
            ),
        )


def test_build_response_evidence_preserves_inr_usd_and_provenance():
    detail = _order_detail(status="confirmed", payment_status="succeeded", currency="INR", total="1500.00")
    resp = chat_tools.BusinessResponse(
        tool=chat_tools.Tool.GET_ORDER,
        result=schema.Success[schema.OrderDetail](outcome="ok", payload=detail),
    )
    ev = chat_synthesis.build_response_evidence(resp, customer_id="cust-1", unavailable_order_facts=True)
    assert ev.source == "db_read"
    assert ev.currencies == ("INR",)
    assert "₹1,500" in ev.monetary_values
    assert ev.action_outcome == "none"
    assert ev.unavailable_fields == ("tracking", "delivery_timestamps", "arrival_estimates")
    assert ev.execution_provenance == "get_order"

    ticket_receipt = chat_tools.BusinessResponse(
        tool=chat_tools.Tool.CREATE_TICKET,
        result=schema.Success[schema.TicketCreated](
            outcome="ok",
            payload=schema.TicketCreated(
                id=uuid4(),
                status="open",
                disposition="created",
                created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
            ),
        ),
    )
    ev_receipt = chat_synthesis.build_response_evidence(ticket_receipt)
    assert ev_receipt.source == "business_receipt"
    assert ev_receipt.action_outcome == "executed"
    assert ev_receipt.execution_provenance == "confirmed_execution:create_ticket"


@pytest.mark.parametrize(
    "bad_answer",
    [
        f"Your order {uuid4()} is ready.",
        "Your order total is ₹999.00.",
        "Your order total is $1,500.00.",
        "Your order has been cancelled.",
        "Your payment succeeded and the order is paid.",
        "Your refund is settled now.",
        "Your ticket is resolved.",
        "I have placed your order now.",
        "I can track your package live and it is arriving tomorrow.",
        "I can process your payment directly in chat.",
    ],
)
def test_outcome_guard_rejects_fabricated_ids_amounts_currencies_and_outcomes(bad_answer):
    detail = _order_detail(status="confirmed", payment_status="pending", currency="INR", total="1500.00")
    resp = chat_tools.BusinessResponse(
        tool=chat_tools.Tool.GET_ORDER,
        result=schema.Success[schema.OrderDetail](outcome="ok", payload=detail),
    )
    ev = chat_synthesis.build_response_evidence(resp)
    with pytest.raises(ValueError):
        chat_synthesis.validate_outcome_guard(bad_answer, ev)


def test_outcome_guard_rejects_approval_reported_as_settled_and_pending_inspection_as_restocked():
    refund_status = schema.RefundStatus(
        order_id=uuid4(),
        order_status="cancelled",
        has_refund_decision=True,
        refund_amount=Decimal("600.00"),
        currency="INR",
        disposition="internally_approved",
        settlement="not_settled",
        escalation_status="approved",
        source_type="order_return",
        return_status="completed",
        inventory_disposition="pending_inspection",
    )
    resp = chat_tools.BusinessResponse(
        tool=chat_tools.Tool.GET_REFUND_STATUS,
        result=schema.Success[schema.RefundStatus](outcome="ok", payload=refund_status),
    )
    ev = chat_synthesis.build_response_evidence(resp)

    with pytest.raises(ValueError, match="settled"):
        chat_synthesis.validate_outcome_guard("Your refund of ₹600 is settled.", ev)
    with pytest.raises(ValueError, match="restock"):
        chat_synthesis.validate_outcome_guard("Your returned items have been restocked.", ev)


def test_malformed_or_failed_synthesis_returns_deterministic_fallback_without_repair_call():
    product = schema.Product(
        id=uuid4(),
        sku="SKU-1",
        name="Steel Kettle",
        category="Kitchen",
        price=Decimal("1250.00"),
        currency="INR",
        stock=4,
    )
    resp = chat_tools.BusinessResponse(
        tool=chat_tools.Tool.SEARCH_PRODUCTS,
        result=schema.Success[schema.Records[schema.Product]](
            outcome="ok",
            payload=schema.Records[schema.Product](rows=(product,), limit=5, offset=0, has_more=False),
        ),
    )
    calls = []

    class BadProvider:
        def synthesize_response(self, *args, **kwargs):
            calls.append(1)
            return json.dumps({"answer": "I have placed your order for $12.00."})

    out = asyncio.run(
        chat_synthesis.synthesize_business_response(
            BadProvider(),
            None,
            question="What is its price?",
            conversation_context={},
            route="product",
            response=resp,
            deadline_at=9999999999.0,
        )
    )
    assert out == "Steel Kettle is priced at ₹1,250."
    assert len(calls) == 1  # No repair LLM call!

    class TimeoutProvider:
        def synthesize_response(self, *args, **kwargs):
            calls.append(2)
            raise ProviderDeadlineExceeded()

    out_timeout = asyncio.run(
        chat_synthesis.synthesize_business_response(
            TimeoutProvider(),
            None,
            question="What is its price?",
            conversation_context={},
            route="product",
            response=resp,
            deadline_at=9999999999.0,
        )
    )
    assert out_timeout == "Steel Kettle is priced at ₹1,250."
    assert len(calls) == 2  # Exactly one attempt per call, no retry/repair loop
