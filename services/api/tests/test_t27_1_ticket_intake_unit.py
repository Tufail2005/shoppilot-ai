"""Unit tests for T-27.1 ticket categorization, priority, and duplicate prevention."""

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.services import tickets as tickets_service


def test_categorize_and_prioritize_ticket_variants():
    assert tickets_service.categorize_and_prioritize_ticket(
        "Cancel my order", "Please cancel this pending order"
    ) == ("cancellation", "medium")
    assert tickets_service.categorize_and_prioritize_ticket(
        "Damaged parcel", "The headphones arrived broken and cracked"
    ) == ("damaged_item", "high")
    assert tickets_service.categorize_and_prioritize_ticket(
        "Urgent double charge", "I was charged twice for my order, urgent!"
    ) == ("return_refund", "urgent")
    assert tickets_service.categorize_and_prioritize_ticket(
        "Return policy", "What is the return window days?"
    ) == ("policy_question", "low")
    assert tickets_service.categorize_and_prioritize_ticket(
        "Where is my order", "Checking shipping status"
    ) == ("order_inquiry", "low")
    assert tickets_service.categorize_and_prioritize_ticket(
        "Account question", "Need help with my profile"
    ) == ("general", "medium")


@pytest.mark.anyio
async def test_create_ticket_blocks_duplicate_open_issue_on_manual_entry(monkeypatch):
    customer_id = uuid4()
    order_id = uuid4()
    existing_id = uuid4()
    cursor = AsyncMock()

    monkeypatch.setattr(tickets_service.auth_service, "get_user_role", AsyncMock(return_value="customer"))
    monkeypatch.setattr(tickets_service.ticket_jobs, "authorize_creation", AsyncMock(return_value="allowed"))
    monkeypatch.setattr(tickets_service.ownership, "require_order", AsyncMock(return_value={"id": order_id}))
    monkeypatch.setattr(
        tickets_service.tickets_repository,
        "list_open_tickets_for_duplicate_check",
        AsyncMock(
            return_value=[
                {
                    "id": existing_id,
                    "customer_id": customer_id,
                    "order_id": order_id,
                    "subject": "My parcel arrived damaged",
                    "description": "Box was crushed",
                    "status": "open",
                }
            ]
        ),
    )

    with pytest.raises(tickets_service.DuplicateOpenTicketError) as exc:
        await tickets_service.create_ticket(
            cursor,
            user_id=customer_id,
            subject="Damaged parcel on arrival",
            description="Item is broken",
            order_id=order_id,
        )
    assert exc.value.ticket["id"] == existing_id


@pytest.mark.anyio
async def test_create_ticket_allows_unrelated_issue_and_persists_category_priority(monkeypatch):
    customer_id = uuid4()
    order_id = uuid4()
    new_ticket_id = uuid4()
    job_id = uuid4()
    now = datetime.now(timezone.utc)
    cursor = AsyncMock()

    monkeypatch.setattr(tickets_service.auth_service, "get_user_role", AsyncMock(return_value="customer"))
    monkeypatch.setattr(tickets_service.ticket_jobs, "authorize_creation", AsyncMock(return_value="allowed"))
    monkeypatch.setattr(tickets_service.ownership, "require_order", AsyncMock(return_value={"id": order_id}))
    monkeypatch.setattr(
        tickets_service.tickets_repository,
        "list_open_tickets_for_duplicate_check",
        AsyncMock(
            return_value=[
                {
                    "id": uuid4(),
                    "customer_id": customer_id,
                    "order_id": order_id,
                    "subject": "Late delivery",
                    "description": "Courier is delayed",
                    "status": "open",
                }
            ]
        ),
    )
    create_mock = AsyncMock(
        return_value={
            "id": new_ticket_id,
            "customer_id": customer_id,
            "order_id": order_id,
            "subject": "Damaged headphones",
            "description": "Screen is cracked",
            "status": "open",
            "priority": "high",
            "assigned_to_type": "ai",
            "assigned_admin_id": None,
            "created_at": now,
            "updated_at": now,
        }
    )
    monkeypatch.setattr(tickets_service.tickets_repository, "create_ticket", create_mock)
    monkeypatch.setattr(tickets_service, "admit", AsyncMock())
    monkeypatch.setattr(tickets_service.ticket_jobs, "enqueue_initial", AsyncMock(return_value=job_id))
    audit_mock = AsyncMock()
    monkeypatch.setattr(tickets_service.audit_repository, "insert_audit_log", audit_mock)

    result = await tickets_service.create_ticket(
        cursor,
        user_id=customer_id,
        subject="Damaged headphones",
        description="Screen is cracked",
        order_id=order_id,
    )

    assert result["id"] == new_ticket_id
    assert create_mock.await_args.kwargs["category"] == "damaged_item"
    assert create_mock.await_args.kwargs["priority"] == "high"
    assert audit_mock.await_args.kwargs["metadata"]["category"] == "damaged_item"
    assert audit_mock.await_args.kwargs["metadata"]["job_id"] == str(job_id)


@pytest.mark.anyio
async def test_create_ticket_rejects_foreign_order(monkeypatch):
    customer_id = uuid4()
    foreign_order_id = uuid4()
    cursor = AsyncMock()

    monkeypatch.setattr(tickets_service.auth_service, "get_user_role", AsyncMock(return_value="customer"))
    monkeypatch.setattr(
        tickets_service.ticket_jobs,
        "authorize_creation",
        AsyncMock(side_effect=["allowed", "resource_denied"]),
    )

    with pytest.raises(HTTPException) as exc:
        await tickets_service.create_ticket(
            cursor,
            user_id=customer_id,
            subject="Cancel order",
            description="Please cancel",
            order_id=foreign_order_id,
        )
    assert exc.value.status_code == 404
