"""Offline unit tests for Phase 24 (T-24.1) payment schemas, fingerprinting, and AI boundary."""

from __future__ import annotations

from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from psycopg_pool import PoolTimeout
from pydantic import ValidationError

from app.auth import get_current_user
from app.db import get_db
from app.main import app
from app.schemas.payments import PaymentSimulateIn
from app.services import chat_tools
from app.services.payments import payment_request_fingerprint


def test_payment_request_schema_rejects_injected_and_invalid_fields():
    req_id = uuid4()

    valid_success = PaymentSimulateIn(outcome="succeeded", client_request_id=req_id)
    assert valid_success.outcome == "succeeded"
    assert valid_success.failure_reason is None

    valid_fail = PaymentSimulateIn(
        outcome="failed",
        client_request_id=req_id,
        failure_reason="  card_declined  ",
    )
    assert valid_fail.failure_reason == "card_declined"

    for extra_field in (
        {"amount": "1.00"},
        {"currency": "USD"},
        {"customer_id": str(uuid4())},
        {"role": "admin"},
        {"order_status": "confirmed"},
        {"status": "succeeded"},
        {"expires_at": "2099-01-01T00:00:00Z"},
        {"payment_success": True},
    ):
        with pytest.raises(ValidationError):
            PaymentSimulateIn(
                outcome="succeeded",
                client_request_id=req_id,
                **extra_field,
            )

    # failure_reason not allowed on succeeded
    with pytest.raises(ValidationError):
        PaymentSimulateIn(
            outcome="succeeded",
            client_request_id=req_id,
            failure_reason="card_declined",
        )

    # blank or >500-byte failure_reason rejected
    with pytest.raises(ValidationError):
        PaymentSimulateIn(
            outcome="failed",
            client_request_id=req_id,
            failure_reason="   ",
        )
    with pytest.raises(ValidationError):
        PaymentSimulateIn(
            outcome="failed",
            client_request_id=req_id,
            failure_reason="é" * 251,  # 502 UTF-8 bytes
        )


def test_payment_fingerprint_is_32_bytes_and_binds_order_and_params():
    order_a = uuid4()
    order_b = uuid4()

    fp_a = payment_request_fingerprint(
        order_id=order_a, outcome="succeeded", failure_reason=None
    )
    fp_a_same = payment_request_fingerprint(
        order_id=order_a, outcome="succeeded", failure_reason=None
    )
    fp_b = payment_request_fingerprint(
        order_id=order_b, outcome="succeeded", failure_reason=None
    )
    fp_fail = payment_request_fingerprint(
        order_id=order_a, outcome="failed", failure_reason="card_declined"
    )
    fp_fail_other = payment_request_fingerprint(
        order_id=order_a, outcome="failed", failure_reason="insufficient_funds"
    )

    assert len(fp_a) == 32
    assert fp_a == fp_a_same
    assert fp_a != fp_b
    assert fp_a != fp_fail
    assert fp_fail != fp_fail_other


def test_no_ai_payment_execution_tool_registered():
    tool_names = {t.value for t in chat_tools.Tool}
    assert not any("pay" in name for name in tool_names)
    assert hasattr(chat_tools, "REGISTRY")
    for definition in chat_tools.REGISTRY.values():
        assert "pay" not in definition.entry.lower()


def test_payment_endpoint_sanitizes_db_unavailable_with_no_store():
    class _FailingPool:
        def connection(self):
            raise PoolTimeout("secret internal dsn=postgres://user:pass@host/db")

    app.dependency_overrides[get_current_user] = lambda: {"id": str(uuid4()), "role": "customer"}
    app.dependency_overrides[get_db] = lambda: _FailingPool()
    try:
        with TestClient(app) as client:
            resp = client.post(
                f"/orders/{uuid4()}/payments",
                json={"outcome": "succeeded", "client_request_id": str(uuid4())},
            )
        assert resp.status_code == 503
        assert resp.json() == {"detail": "Database temporarily unavailable"}
        assert resp.headers.get("retry-after") == "1"
        assert resp.headers.get("cache-control") == "no-store"
        assert "postgres://" not in resp.text
    finally:
        app.dependency_overrides.clear()
