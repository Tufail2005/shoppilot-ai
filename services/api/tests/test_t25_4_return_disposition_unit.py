"""Offline unit tests for Phase 25 (T-25.4) admin return inspection and inventory disposition."""

from __future__ import annotations

import asyncio
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from psycopg import errors
from pydantic import ValidationError

from app.schemas.orders import AdminReturnDispositionIn
from app.services import chat_tools
from app.services import returns as returns_service


def test_admin_return_disposition_schema_strictness():
    for valid_val in ("restocked", "damaged_discarded"):
        parsed = AdminReturnDispositionIn.model_validate({"disposition": valid_val})
        assert parsed.disposition == valid_val

    for invalid_val in ("pending_inspection", "approved", "rejected", "", "RESTOCKED", None):
        with pytest.raises(ValidationError):
            AdminReturnDispositionIn.model_validate({"disposition": invalid_val})

    for injected_field, val in (
        ("quantity", 5),
        ("quantities", {"p1": 2}),
        ("product_id", str(uuid.uuid4())),
        ("product_ids", [str(uuid.uuid4())]),
        ("customer_id", str(uuid.uuid4())),
        ("admin_id", str(uuid.uuid4())),
        ("user_id", str(uuid.uuid4())),
        ("role", "admin"),
        ("refund_amount", "100.00"),
        ("settlement", "settled"),
        ("restocked_at", "2026-12-10T00:00:00Z"),
        ("status", "completed"),
        ("inventory_disposition", "restocked"),
        ("client_request_id", str(uuid.uuid4())),
    ):
        with pytest.raises(ValidationError):
            AdminReturnDispositionIn.model_validate(
                {"disposition": "restocked", injected_field: val}
            )


def test_dispose_return_rejects_non_admin_roles():
    cursor = AsyncMock()
    for role in ("customer", "staff", None):
        with patch("app.services.returns.auth_service.get_user_role", AsyncMock(return_value=role)):
            with pytest.raises(HTTPException) as exc_info:
                asyncio.run(
                    returns_service.dispose_return(
                        cursor,
                        admin_id=uuid.uuid4(),
                        return_id=uuid.uuid4(),
                        disposition="restocked",
                    )
                )
        assert exc_info.value.status_code == 403


def test_dispose_return_rejects_invalid_disposition_value():
    cursor = AsyncMock()
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            returns_service.dispose_return(
                cursor,
                admin_id=uuid.uuid4(),
                return_id=uuid.uuid4(),
                disposition="pending_inspection",
            )
        )
    assert exc_info.value.status_code == 422


def test_dispose_return_maps_postgres_errors():
    cursor = AsyncMock()
    cases = [
        (errors.InsufficientPrivilege("Admin role required"), 403),
        (errors.NoDataFound("Return not found"), 404),
        (errors.CheckViolation("Return inventory disposition already finalized: restocked"), 409),
        (errors.CheckViolation("Return cannot be disposed from status: rejected"), 409),
        (errors.InvalidParameterValue("Unsupported inventory disposition"), 422),
    ]
    for pg_exc, expected_status in cases:
        with (
            patch("app.services.returns.auth_service.get_user_role", AsyncMock(return_value="admin")),
            patch("app.services.returns.returns_repository.dispose_order_return", AsyncMock(side_effect=pg_exc)),
        ):
            with pytest.raises(HTTPException) as exc_info:
                asyncio.run(
                    returns_service.dispose_return(
                        cursor,
                        admin_id=uuid.uuid4(),
                        return_id=uuid.uuid4(),
                        disposition="restocked",
                    )
                )
        assert exc_info.value.status_code == expected_status


def test_no_ai_inventory_disposition_tool_exposed():
    forbidden = ("dispose_return", "return_disposition", "restock", "damaged_discarded")
    tool_names = [t.value for t in chat_tools.Tool]
    for name in forbidden:
        assert name not in chat_tools.REGISTRY
        assert all(name not in t for t in tool_names)
