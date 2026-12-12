import hashlib
import json
import re
import uuid

from app.core.admission import admit

from fastapi import HTTPException, status
from psycopg import AsyncCursor, errors
from psycopg_pool import PoolTimeout

from app.repositories import audit as audit_repository
from app.repositories import ticket_jobs
from app.repositories import ticket_handoff as ticket_handoff_repository
from app.repositories import ticket_messages as ticket_messages_repository
from app.repositories import tickets as tickets_repository

from app.services import auth as auth_service, ownership


class DuplicateOpenTicketError(Exception):
    """Raised when an open ticket already exists for the same order and issue."""

    def __init__(self, ticket: dict) -> None:
        self.ticket = ticket
        super().__init__(f"Open ticket {ticket['id']} already exists for this issue")


_ISSUE_STOPWORDS = frozenset({
    "the", "a", "an", "my", "our", "your", "this", "that", "it", "is", "was", "are", "were",
    "be", "been", "being", "have", "has", "had", "do", "does", "did", "i", "me", "we", "you",
    "to", "of", "in", "on", "at", "for", "with", "about", "from", "by", "as", "and", "or",
    "please", "help", "need", "want", "would", "like", "can", "could", "open", "create",
    "file", "submit", "raise", "support", "ticket", "issue", "problem", "order", "item",
    "product", "parcel", "package", "box", "received", "got",
})

_ISSUE_CATEGORIES: tuple[tuple[str, frozenset[str]], ...] = (
    ("damaged", frozenset({"damaged", "damage", "broken", "broke", "cracked", "defective", "dented", "torn", "wet", "shattered", "scratched"})),
    ("wrong_item", frozenset({"wrong", "incorrect", "different", "mistake", "switched", "mismatched"})),
    ("payment", frozenset({"payment", "paid", "pay", "charge", "charged", "billing", "card", "transaction", "double", "duplicate", "declined", "failed"})),
    ("missing", frozenset({"missing", "never", "lost", "undelivered", "incomplete", "absent"})),
    ("refund", frozenset({"refund", "refunded", "reimbursement", "money"})),
    ("delivery", frozenset({"delivery", "shipping", "late", "delayed", "delay", "stuck"})),
)

TICKET_CATEGORIES = frozenset({
    "cancellation",
    "return_refund",
    "damaged_item",
    "order_inquiry",
    "policy_question",
    "general",
})
TICKET_PRIORITIES = frozenset({"low", "medium", "high", "urgent"})


def categorize_and_prioritize_ticket(subject: str, description: str | None) -> tuple[str, str]:
    """Deterministically classify issue category and priority from ticket text."""
    tokens = _issue_tokens(f"{subject} {description or ''}")
    if tokens & {"damaged", "damage", "broken", "broke", "cracked", "defective", "dented", "torn", "wet", "shattered", "scratched", "missing", "wrong", "incorrect"}:
        category = "damaged_item"
    elif tokens & {"policy", "policies", "window", "days", "rule", "rules", "warranty", "terms"}:
        category = "policy_question"
    elif tokens & {"cancel", "cancelled", "cancellation"}:
        category = "cancellation"
    elif tokens & {"return", "refund", "refunded", "reimbursement", "money", "chargeback", "charge", "charged", "billing"}:
        category = "return_refund"
    elif tokens & {"eligible", "eligibility"}:
        category = "policy_question"
    elif tokens & {"status", "delivery", "shipping", "shipped", "delivered", "tracking", "where", "late", "delayed", "delay", "stock", "price"}:
        category = "order_inquiry"
    else:
        category = "general"

    if (tokens & {"urgent", "emergency", "immediately", "asap", "fraud", "unauthorized"}) or (
        (tokens & {"double", "duplicate"}) and (tokens & {"charge", "charged", "payment", "billing"})
    ):
        priority = "urgent"
    elif category == "damaged_item" or bool(tokens & {"damaged", "broken", "defective", "missing", "lost", "charged"}):
        priority = "high"
    elif category in ("policy_question", "order_inquiry") and not (tokens & {"late", "delayed", "delay", "stuck"}):
        priority = "low"
    else:
        priority = "medium"

    return category, priority


def _normalize_issue_text(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", text.lower())).strip()


def _issue_tokens(text: str | None) -> set[str]:
    norm = _normalize_issue_text(text)
    if not norm:
        return set()
    return {tok for tok in norm.split(" ") if len(tok) >= 2 and tok not in _ISSUE_STOPWORDS}


def _issue_categories(tokens: set[str]) -> set[str]:
    return {name for name, keywords in _ISSUE_CATEGORIES if tokens & keywords}


def _issues_match(
    existing_subject: str,
    existing_description: str | None,
    new_subject: str,
    new_body: str | None,
) -> bool:
    if _normalize_issue_text(existing_subject) == _normalize_issue_text(new_subject):
        return True
    existing_tokens = _issue_tokens(f"{existing_subject} {existing_description or ''}")
    new_tokens = _issue_tokens(f"{new_subject} {new_body or ''}")
    if not existing_tokens or not new_tokens:
        return False
    shared = existing_tokens & new_tokens
    min_len = min(len(existing_tokens), len(new_tokens))
    if shared and (len(shared) / min_len) >= 0.5:
        return True
    existing_cats = _issue_categories(existing_tokens)
    new_cats = _issue_categories(new_tokens)
    if existing_cats and new_cats and (existing_cats & new_cats):
        return True
    return False


async def find_matching_open_ticket(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    order_id: uuid.UUID | None,
    subject: str,
    body: str | None,
    lock: bool = False,
) -> dict | None:
    """Find an open ticket for the same customer, order (or unlinked), and issue."""
    if lock:
        await cursor.execute(
            "SELECT pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtext(%s), pg_catalog.hashtext(%s))",
            (str(customer_id), str(order_id) if order_id is not None else "no-order"),
        )
    candidates = await tickets_repository.list_open_tickets_for_duplicate_check(
        cursor,
        customer_id=customer_id,
        order_id=order_id,
        lock=lock,
    )
    for row in candidates:
        if _issues_match(row["subject"], row.get("description"), subject, body):
            return row
    return None


def _checked_processing(result: dict) -> dict:
    error = result.get("error")
    if error is not None:
        code, detail = {
            "forbidden": (403, "Only customers can access ticket processing"),
            "not_found": (404, "Ticket or order not found"),
            "conflict": (409, "This reply conflicts with a previous submission or clarification"),
            "invalid": (422, "Provide valid clarification details"),
        }[error]
        raise HTTPException(code, detail)
    return result


async def processing_status(cursor, *, user_id, ticket_id):
    if await _get_role(cursor, user_id=user_id) != "customer":
        raise HTTPException(403, "Only customers can access ticket processing")
    return _checked_processing(await ticket_jobs.processing_status(cursor, user_id, ticket_id))


async def reply(cursor, *, user_id, ticket_id, payload):
    if await _get_role(cursor, user_id=user_id) != "customer":
        raise HTTPException(403, "Only customers can access ticket processing")
    return _checked_processing(await ticket_jobs.submit_reply(cursor, user_id, ticket_id, payload))


async def _get_role(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
) -> str:
    role = await auth_service.get_user_role(
        cursor,
        user_id=str(user_id),
    )

    if role is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User profile not found",
        )

    if role not in ("customer", "admin"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions",
        )

    return role


async def list_tickets(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    limit: int,
    offset: int,
    customer_view: bool = False,
    status: str | None = None,
    priority: str | None = None,
    order_id: uuid.UUID | None = None,
    include_customer_label: bool = False,
) -> tuple[list[dict], int]:
    customer_id = await ownership.commerce_owner(
        cursor, user_id=user_id, customer_view=customer_view, include_customer_label=include_customer_label
    )

    items, total = await tickets_repository.list_tickets(
        cursor,
        limit=limit,
        offset=offset,
        customer_id=customer_id,
        status=status,
        priority=priority,
        order_id=order_id,
    )
    if include_customer_label:
        await ownership.attach_commerce_customer_labels(cursor, user_id=user_id, resource="ticket", rows=items)
    return items, total


async def get_ticket(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    ticket_id: uuid.UUID,
    customer_view: bool = False,
    summary_only: bool = False,
    include_customer_label: bool = False,
) -> dict:
    customer_id = await ownership.commerce_owner(
        cursor, user_id=user_id, customer_view=customer_view, include_customer_label=include_customer_label
    )

    options = {"summary_only": True} if summary_only else {}
    ticket = await tickets_repository.get_ticket(
        cursor,
        ticket_id=ticket_id,
        customer_id=customer_id,
        **options,
    )

    if ticket is None:
        # Do not reveal whether another customer's ticket exists.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Ticket not found",
        )

    if include_customer_label:
        await ownership.attach_commerce_customer_labels(cursor, user_id=user_id, resource="ticket", rows=[ticket])
    return ticket


async def create_ticket(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    subject: str,
    description: str | None,
    order_id: uuid.UUID | None,
    client_request_id: uuid.UUID | None = None,
    confirmation: bool = False,
) -> dict:
    role = await _get_role(cursor, user_id=user_id)

    if role != "customer":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only customers can create tickets",
        )
    if (confirmation and client_request_id is None) or (
        await ticket_jobs.authorize_creation(cursor, user_id, None) != "allowed"
    ):
        raise HTTPException(403, "Only customers can create tickets")

    fingerprint = None
    if client_request_id is not None:
        fingerprint = creation_fingerprint(subject, description, order_id)
        existing = await tickets_repository.get_creation_attempt(
            cursor, customer_id=user_id, client_request_id=client_request_id
        )
        if existing is not None:
            replay = _replay_creation(existing, fingerprint)
            return replay | {"disposition": "replayed"} if confirmation else replay

    # A fresh link always uses the authenticated customer's owner predicate.
    if order_id is not None:
        if await ticket_jobs.authorize_creation(cursor, user_id, order_id) != "allowed":
            raise HTTPException(404, "Order not found")
        await ownership.require_order(
            cursor,
            customer_id=user_id,
            order_id=order_id,
        )

    # The authenticated user determines customer_id.
    # Never accept customer_id from the request body.
    duplicate = await find_matching_open_ticket(
        cursor,
        customer_id=user_id,
        order_id=order_id,
        subject=subject,
        body=description,
        lock=True,
    )
    if duplicate is not None:
        if client_request_id is not None:
            existing = await tickets_repository.get_creation_attempt(
                cursor, customer_id=user_id, client_request_id=client_request_id
            )
            if existing is not None:
                replay = _replay_creation(existing, fingerprint)
                return replay | {"disposition": "replayed"} if confirmation else replay
        raise DuplicateOpenTicketError(duplicate)

    category, priority = categorize_and_prioritize_ticket(subject, description)
    ticket = await tickets_repository.create_ticket(
        cursor,
        customer_id=user_id,
        order_id=order_id,
        subject=subject,
        description=description,
        client_request_id=client_request_id,
        creation_fingerprint=fingerprint,
        priority=priority,
        category=category,
    )

    if ticket is None:
        if client_request_id is not None:
            # A concurrent insert won. READ COMMITTED gives this statement
            # a fresh snapshot after ON CONFLICT has waited for that writer.
            existing = await tickets_repository.get_creation_attempt(
                cursor, customer_id=user_id, client_request_id=client_request_id
            )
            if existing is not None:
                replay = _replay_creation(existing, fingerprint)
                return replay | {"disposition": "replayed"} if confirmation else replay
        raise RuntimeError("Ticket creation returned no row")

    await admit(cursor, "ticket_create", user_id)
    scheduling_audit = {}
    if ticket["assigned_to_type"] == "ai":
        job_id = await ticket_jobs.enqueue_initial(cursor, user_id, ticket["id"])
        scheduling_audit = {"job_id": str(job_id), "job_status": "queued"}

    # Same transaction as the insert: a scheduling or audit failure rolls the ticket
    # back. Only identifiers and lifecycle values are recorded; subject,
    # description and any other customer content stay out of audit.
    await audit_repository.insert_audit_log(
        cursor,
        actor_id=user_id,
        actor_type=role,
        action="ticket.created",
        resource="public.tickets",
        metadata={
            "ticket_id": str(ticket["id"]),
            "status": ticket["status"],
            "priority": ticket["priority"],
            "category": category,
            "assigned_to_type": ticket["assigned_to_type"],
            **scheduling_audit,
        },
    )

    return ticket | {"disposition": "created"} if confirmation else ticket


def creation_fingerprint(subject, description, order_id) -> bytes:
    # Compact ASCII JSON array: ordered fields, explicit nulls and canonical UUID.
    canonical = json.dumps(
        [subject, description, str(order_id) if order_id else None],
        ensure_ascii=True, separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("ascii")).digest()


async def reconcile_creation(cursor, *, user_id, subject, description, order_id, client_request_id):
    if await ticket_jobs.authorize_creation(cursor, user_id, None) != "allowed":
        raise HTTPException(403, "Only customers can create tickets")
    existing = await tickets_repository.get_creation_attempt(
        cursor, customer_id=user_id, client_request_id=client_request_id,
    )
    if existing is None:
        return None
    replay = _replay_creation(existing, creation_fingerprint(subject, description, order_id))
    if not await ticket_jobs.creation_scheduled(cursor, user_id, replay["id"]):
        raise PoolTimeout("Ticket scheduling could not be confirmed")
    return replay


def _replay_creation(ticket: dict, fingerprint: bytes | None) -> dict:
    if ticket.pop("creation_fingerprint") != fingerprint:
        raise HTTPException(409, "This ticket request was already used with different details")
    return ticket


async def update_ticket(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    ticket_id: uuid.UUID,
    updates: dict,
) -> dict:
    role = await _get_role(cursor, user_id=user_id)

    if role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only admins can update tickets",
        )
    await admit(cursor, "admin_write", user_id)

    # Refuse an empty PATCH request.
    if not updates:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least one update field is required",
        )

    # Do not permit null status or priority values.
    for field in ("status", "priority"):
        if field in updates and updates[field] is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"{field} cannot be null",
            )

    # Row lock: concurrent mutations serialize, and the comparison below
    # always sees the committed state.
    ticket = await tickets_repository.get_ticket_for_update(
        cursor,
        ticket_id=ticket_id,
    )

    if ticket is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Ticket not found",
        )

    # Part 4: a human-owned ticket is mutable only by its assigned
    # administrator. The check runs under the row lock, never before it.
    if (
        ticket["assigned_to_type"] == "admin"
        and ticket["assigned_admin_id"] != user_id
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This ticket is assigned to another administrator",
        )

    # Unchanged fields are dropped, so a status sent alongside a valid
    # priority change cannot trip the transition trigger.
    changed = {
        field: value
        for field, value in updates.items()
        if ticket[field] != value
    }

    if not changed:
        # No-op PATCH: no write, no updated_at change, no audit record.
        return ticket

    # Part 4: PATCH never stands in for a dedicated handoff operation. AI
    # escalation, clarification requests and resolution are owned by the
    # job, message and resolution rules, not by an unrestricted status edit.
    target_status = changed.get("status")
    if target_status is not None:
        if target_status in ("escalated", "waiting_customer"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Invalid ticket status transition",
            )
        if ticket["status"] == "escalated":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Invalid ticket status transition",
            )
        if target_status == "resolved":
            block = await ticket_handoff_repository.resolution_block(
                cursor, ticket_id,
            )
            if block is not None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Ticket cannot be resolved: {block}",
                )
            if ticket["assigned_to_type"] == "ai":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Invalid ticket status transition",
                )

    try:
        updated_ticket = await tickets_repository.update_ticket(
            cursor,
            ticket_id=ticket_id,
            updates=changed,
        )
    except errors.CheckViolation as exc:
        if exc.diag.constraint_name == "tickets_status_transition":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Invalid ticket status transition",
            ) from None
        raise

    if updated_ticket is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Ticket not found",
        )

    metadata: dict = {
        "ticket_id": str(ticket_id),
        "changed_fields": sorted(changed),
    }

    for field in ("status", "priority"):
        if field in changed:
            metadata[f"previous_{field}"] = ticket[field]
            metadata[f"new_{field}"] = changed[field]

    # Same transaction as the update: an audit failure rolls the ticket
    # change back.
    await audit_repository.insert_audit_log(
        cursor,
        actor_id=user_id,
        actor_type=role,
        action="ticket.updated",
        resource="public.tickets",
        metadata=metadata,
    )

    return updated_ticket


async def list_ticket_messages(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    ticket_id: uuid.UUID,
    limit: int,
    offset: int,
    customer_view: bool = False,
) -> tuple[list[dict], int]:
    # Resource ownership is enforced before any message is read. A
    # customer can only resolve a ticket they own; admins resolve all.
    customer_id = await ownership.commerce_owner(
        cursor, user_id=user_id, customer_view=customer_view
    )

    ticket = await tickets_repository.get_ticket(
        cursor,
        ticket_id=ticket_id,
        customer_id=customer_id,
    )

    if ticket is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Ticket not found",
        )

    # Internal messages are administrator-only, derived from the trusted
    # server-side role. There is no client parameter for this.
    return await ticket_messages_repository.list_messages(
        cursor,
        ticket_id=ticket_id,
        include_internal=customer_id is None,
        limit=limit,
        offset=offset,
    )
