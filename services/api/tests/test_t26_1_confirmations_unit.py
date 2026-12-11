"""Phase 26 (T-26.1) offline unit tests for durable confirmation service and routing guard."""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from types import SimpleNamespace

import pytest

from app.services import chat_graph, confirmations


def test_canonical_parameter_hash_is_deterministic_and_order_independent():
    order_id = uuid.uuid4()
    c1 = confirmations.canonicalize_parameters(
        "cancel_order",
        {"reason": "  Changed my mind  ", "order_id": str(order_id)},
        target_resource_id=order_id,
    )
    c2 = confirmations.canonicalize_parameters(
        "cancel_order",
        {"order_id": str(order_id), "reason": "Changed my mind"},
        target_resource_id=order_id,
    )
    assert c1.parameters_json == c2.parameters_json
    assert c1.parameters_hash == c2.parameters_hash
    assert len(c1.parameters_hash) == 32
    expected_json = json.dumps(
        {"order_id": str(order_id), "reason": "Changed my mind"},
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    assert c1.parameters_json == expected_json
    assert c1.parameters_hash == hashlib.sha256(expected_json.encode("ascii")).digest()


def test_create_order_canonicalization_sorts_items_and_rejects_duplicates():
    p1 = uuid.UUID("00000000-0000-0000-0000-000000000002")
    p2 = uuid.UUID("00000000-0000-0000-0000-000000000001")
    c1 = confirmations.canonicalize_parameters(
        "create_order",
        {"items": [{"product_id": str(p1), "quantity": 2}, {"product_id": str(p2), "quantity": 1}]},
    )
    c2 = confirmations.canonicalize_parameters(
        "create_order",
        {"items": [{"product_id": str(p2), "quantity": 1}, {"product_id": str(p1), "quantity": 2}]},
    )
    assert c1.parameters_hash == c2.parameters_hash
    assert c1.parameters_dict["items"][0]["product_id"] == str(p2)

    with pytest.raises(confirmations.ConfirmationValidationError):
        confirmations.canonicalize_parameters(
            "create_order",
            {"items": [{"product_id": str(p1), "quantity": 1}, {"product_id": str(p1), "quantity": 2}]},
        )


def test_capability_registry_blocks_simulate_payment_and_unknown_ops():
    order_id = uuid.uuid4()
    with pytest.raises(confirmations.ConfirmationCapabilityDeniedError):
        confirmations.canonicalize_parameters(
            "simulate_payment",
            {"order_id": str(order_id), "outcome": "succeeded"},
            target_resource_id=order_id,
        )
    with pytest.raises(confirmations.ConfirmationCapabilityDeniedError):
        confirmations.canonicalize_parameters("approve_escalation", {})


def test_canonicalization_rejects_target_and_parameter_mismatches():
    order_id = uuid.uuid4()
    other_id = uuid.uuid4()
    with pytest.raises(confirmations.ConfirmationValidationError):
        confirmations.canonicalize_parameters(
            "cancel_order",
            {"order_id": str(order_id)},
            target_resource_id=other_id,
        )
    with pytest.raises(confirmations.ConfirmationValidationError):
        confirmations.canonicalize_parameters(
            "create_ticket",
            {"subject": "Help", "body": "Damaged"},
            target_resource_id=order_id,
        )
    with pytest.raises(confirmations.ConfirmationValidationError):
        confirmations.canonicalize_parameters(
            "cancel_order",
            {"order_id": str(order_id), "unexpected": "flag"},
            target_resource_id=order_id,
        )


def test_generic_affirmative_without_pending_confirmation_routes_to_clarify(monkeypatch):
    async def _fail_planner(*args, **kwargs):
        raise AssertionError("LLM planner must not be called for bare affirmative without confirmation")

    monkeypatch.setattr(chat_graph.structured_planner, "plan_request", _fail_planner)

    for phrase in ("yes", "Yes!", "yes please", "ok", "Confirm", "go ahead", "do it"):
        assert chat_graph.is_generic_affirmative(phrase)
        execution = chat_graph.Execution(
            pool=None,
            embedding_provider=None,
            scope={"customer": uuid.uuid4(), "conversation": uuid.uuid4()},
            message_id=uuid.uuid4(),
            work=SimpleNamespace(question=phrase, cutoff=None, product_id=None, provider=None, limiters=None, deadline_at=None),
            authorization=SimpleNamespace(),
            active_confirmation=None,
        )
        runtime = SimpleNamespace(context=execution)
        state = {
            "schema_version": 3,
            "user_message_id": str(execution.message_id),
            "attempt_id": str(uuid.uuid4()),
            "stage": "prepared",
            "active_topic": None,
            "active_order_id": None,
            "active_product_id": None,
            "active_ticket_id": None,
            "recent_entities": [],
            "conversation_summary": [],
            "context_message_id": str(uuid.uuid4()),
            "ordered_reference": None,
        }
        result = asyncio.run(chat_graph.plan_and_resolve(state, runtime))
        assert result == {"stage": "classified"}
        assert execution.route == "clarify"
