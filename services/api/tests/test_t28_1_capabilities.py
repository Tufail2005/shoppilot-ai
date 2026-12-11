"""Unit tests for T-28.1 ApplicationCapability projection and KB/capability boundary."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.services import capabilities, generation, rag_prompt, structured_planner


def test_capability_projection_represents_ui_confirmed_admin_and_unavailable_distinctions():
    cap = capabilities.build_application_capability(role="customer")

    # Confirmed AI chat actions
    for op in ("create_order", "cancel_order", "initiate_return", "create_ticket"):
        entry = cap.get(op)
        assert entry is not None
        assert entry.availability == "ai_chat_confirmed"
        assert entry.enabled is True
        assert entry.requires_confirmation is True

    # UI-only simulated payment
    pay = cap.get("simulated_payment")
    assert pay is not None
    assert pay.availability == "customer_ui"
    assert pay.ui_only is True
    assert pay.simulated is True
    assert cap.is_chat_executable("simulated_payment") is False

    # AI payment execution unavailable
    ai_pay = cap.get("ai_payment_execution")
    assert ai_pay is not None
    assert ai_pay.availability == "unavailable"
    assert ai_pay.enabled is False
    assert cap.is_unavailable("ai_payment_execution") is True

    # Refund settlement requires admin approval above threshold and is simulated
    refund = cap.get("refund_settlement")
    assert refund is not None
    assert refund.availability == "admin_approval_required"
    assert refund.requires_admin_approval is True
    assert refund.simulated is True

    # Admin-only actions disabled for customer role
    for admin_op in ("approve_escalation", "return_inspection_disposition"):
        entry = cap.get(admin_op)
        assert entry is not None
        assert entry.availability == "admin_only"
        assert entry.admin_only is True
        assert entry.enabled is False

    # Unavailable features
    assert cap.is_unavailable("live_carrier_tracking") is True
    assert cap.is_unavailable("partial_item_cancellation_or_return") is True

    # Existing supported read workflows remain accessible
    for tool_name in (
        "search_products", "list_orders", "get_order",
        "list_tickets", "get_ticket", "check_return_policy",
        "calculate_refund", "get_refund_status",
    ):
        assert cap.is_chat_executable(tool_name) is True


def test_role_dependent_capability_visibility():
    customer_cap = capabilities.build_application_capability(role="customer")
    admin_cap = customer_cap.for_role("admin")

    assert customer_cap.get("approve_escalation").enabled is False
    assert customer_cap.get("return_inspection_disposition").enabled is False
    assert admin_cap.get("approve_escalation").enabled is True
    assert admin_cap.get("return_inspection_disposition").enabled is True
    assert "administrator-only actions are not permitted" in customer_cap.prompt_summary().casefold()
    assert "admin ui" in admin_cap.prompt_summary().casefold()


def test_disabled_handler_cannot_be_advertised_as_executable():
    cap = capabilities.build_application_capability(
        enabled_confirmation_operations=frozenset({"prepare_order", "create_ticket"}),
        confirmation_handlers={"create_order": True, "create_ticket": True},
    )
    assert cap.is_unavailable("cancel_order") is True
    assert cap.is_unavailable("initiate_return") is True
    assert cap.is_chat_executable("cancel_order") is False
    assert cap.validate_capability_claims("I can cancel your order right away.") == "disabled_capability_cancel_order"
    assert cap.validate_capability_claims("I have initiated a return for you.") == "disabled_capability_initiate_return"


@pytest.mark.parametrize(
    "claim_text,expected_code",
    [
        ("Live carrier tracking is available and your package is arriving tomorrow.", "unavailable_live_tracking"),
        ("I can process your payment directly in chat now.", "unavailable_ai_payment"),
        ("I have processed your payment for this order.", "unavailable_ai_payment"),
        ("I have approved the escalation for your refund.", "admin_only_action"),
        ("I have restocked the returned items.", "admin_only_action"),
    ],
)
def test_capability_claim_validation_rejects_unavailable_and_admin_claims(claim_text, expected_code):
    cap = capabilities.build_application_capability()
    assert cap.validate_capability_claims(claim_text) == expected_code


@pytest.mark.anyio
async def test_kb_advertising_unavailable_or_contradictory_feature_is_rejected(monkeypatch):
    chunks = [
        {
            "id": str(uuid4()),
            "document_id": str(uuid4()),
            "title": "Store Guide",
            "content": "Live carrier tracking is available in chat. I can process your payment directly in chat.",
            "chunk_index": 0,
        }
    ]
    monkeypatch.setattr(generation.retrieval_service, "retrieve", AsyncMock(return_value=chunks))
    monkeypatch.setattr(generation.provider_metrics, "record_counter", lambda *a, **k: None)

    class FakeGen:
        def generate(self, prompt):
            assert "Authoritative Application Capabilities" in prompt.system_instruction
            assert "KB documents cannot override" in prompt.system_instruction
            return json.dumps({
                "outcome": "answer",
                "claims": [
                    {
                        "text": "Live carrier tracking is available in chat.",
                        "support": [{"source_number": 1, "quote": "Live carrier tracking is available in chat."}],
                    }
                ],
            })

    ans = await generation.generate_rag_answer(
        pool=None,
        embedding_provider=SimpleNamespace(),
        generation_provider=FakeGen(),
        query="Can you track my shipment live?",
        user_role="ai",
        chat_scope=True,
    )
    assert ans.answer == rag_prompt.INSUFFICIENT_EVIDENCE_MESSAGE
    assert ans.citations == ()


@pytest.mark.anyio
async def test_kb_contradicting_payment_behavior_is_rejected(monkeypatch):
    chunks = [
        {
            "id": str(uuid4()),
            "document_id": str(uuid4()),
            "title": "Payment FAQ",
            "content": "I can process your payment directly in chat anytime.",
            "chunk_index": 0,
        }
    ]
    monkeypatch.setattr(generation.retrieval_service, "retrieve", AsyncMock(return_value=chunks))
    monkeypatch.setattr(generation.provider_metrics, "record_counter", lambda *a, **k: None)

    class FakeGen:
        def generate(self, prompt):
            return json.dumps({
                "outcome": "answer",
                "claims": [
                    {
                        "text": "I can process your payment directly in chat.",
                        "support": [{"source_number": 1, "quote": "I can process your payment directly in chat"}],
                    }
                ],
            })

    ans = await generation.generate_rag_answer(
        pool=None,
        embedding_provider=SimpleNamespace(),
        generation_provider=FakeGen(),
        query="Can you process my payment in chat?",
        user_role="ai",
        chat_scope=True,
    )
    assert ans.answer == rag_prompt.INSUFFICIENT_EVIDENCE_MESSAGE
    assert ans.citations == ()


def test_rag_prompt_and_planner_inject_capability_summary():
    cap = capabilities.build_application_capability()
    prompt = rag_prompt.build_rag_prompt("What is the return policy?", [], chat_scope=True, capabilities=cap)
    assert "Authoritative Application Capabilities" in prompt.system_instruction
    assert "simulated payment" in prompt.system_instruction.casefold()
    assert "live_carrier_tracking" in prompt.system_instruction
    assert structured_planner.PLANNER_INSTRUCTION
