"""Allowlisted customer operations. The registry never accepts identity from arguments."""

import asyncio
from datetime import datetime, timezone
import json
import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal, localcontext
from enum import StrEnum
from types import MappingProxyType
from typing import Callable
from uuid import UUID, uuid4

from anyio import CancelScope
from anyio.lowlevel import checkpoint_if_cancelled
from fastapi import HTTPException
from psycopg import Error, errors
from psycopg_pool import PoolClosed, PoolTimeout, TooManyRequests

from app.core.observability import provider_metrics
from app.db import DATABASE_UNAVAILABLE_ERRORS
from app.repositories import (
    cancellations as cancellations_repository,
    confirmations as confirmations_repository,
    conversation_memory,
    payments as payments_repository,
    products,
    refunds as refunds_repository,
    returns as returns_repository,
    ticket_jobs,
    ticket_messages,
    tool_runs,
)
from app.repositories import orders as order_rows
from app.repositories import tickets as ticket_rows
from app.schemas import chat_tools as schema
from app.schemas.orders import OrderCreateItemIn
from app.schemas.tickets import TicketOut
from app.services import cancellations, orders, ownership, returns, tickets
from app.services.chat_selection import (
    ORDINALS, PRODUCT_ATTRIBUTE, PRODUCT_POLICY_SUBJECT, catalogue_count, conflicting_request, explicit_product_sku,
    explicit_read_variant, generic_product_question, list_request, normalized_request,
    selected_product_detail_question, unsupported_action,
)
from app.services.ai_context import AICapability, AIContext, AIContextError, build_customer_request_context


class Tool(StrEnum):
    SEARCH_PRODUCTS = "search_products"
    LIST_ORDERS = "list_orders"
    GET_ORDER = "get_order"
    LIST_TICKETS = "list_tickets"
    GET_TICKET = "get_ticket"
    CREATE_TICKET = "create_ticket"
    CHECK_RETURN_POLICY = "check_return_policy"
    CALCULATE_REFUND = "calculate_refund"
    GET_REFUND_STATUS = "get_refund_status"


@dataclass(frozen=True, slots=True)
class Evidence:
    orders: tuple[UUID, ...] = ()
    tickets: tuple[UUID, ...] = ()
    items: tuple[UUID, ...] = ()
    messages: tuple[UUID, ...] = ()

    def lock_arguments(self):
        return dict(orders=self.orders, tickets=self.tickets, items=self.items, messages=self.messages)


@dataclass(frozen=True, slots=True)
class BusinessResponse:
    tool: Tool
    result: schema.NoData | schema.Success
    evidence: Evidence = Evidence()
    truncated: bool = False
    total_count: int | None = None


@dataclass(frozen=True, slots=True)
class Definition:
    intent: str
    entry: str
    capability: AICapability
    classification: str
    input: type[schema.StrictToolModel]
    output: type[schema.StrictToolModel]
    adapter: Callable
    seconds: int
    result_bytes: int


def display(value: str, maximum: int) -> str:
    value = "".join(
        " " if char in "\u2028\u2029" or unicodedata.category(char).startswith("C") else char
        for char in value
    )
    encoded = value.encode("utf-8")
    if len(encoded) <= maximum:
        return value
    return encoded[:maximum - 3].decode("utf-8", errors="ignore") + "…"


def page(model, args, rows, *, kind=None):
    shown = tuple(rows[:args.limit])
    more = len(rows) > args.limit
    evidence = Evidence(**{kind: tuple(row.id for row in shown)}) if kind else Evidence()
    return (model(rows=shown, limit=args.limit, offset=args.offset, has_more=more) if shown else None,
            evidence, more)


async def _catalog_rows(cursor, args, *, product_id=None, exact_sku=False, prefer_sku=False, count_only=False):
    lower, upper = args.min_price, args.max_price
    return await products.search_catalog(
        cursor, query=args.query, category=args.category,
        minimum=Decimal(lower.amount) if lower else None,
        maximum=Decimal(upper.amount) if upper else None,
        lower_inclusive=lower is None or lower.comparison == "gte",
        upper_inclusive=upper is None or upper.comparison == "lte",
        limit=args.limit + 1, offset=args.offset,
        product_id=product_id, exact_sku=exact_sku, prefer_sku=prefer_sku, count_only=count_only,
    )


async def search_products(cursor, customer, args, *unused, product_id=None, exact_sku=False, prefer_sku=False):
    rows = await _catalog_rows(
        cursor, args, product_id=product_id, exact_sku=exact_sku, prefer_sku=prefer_sku,
    )
    records = [
        schema.Product(**(row | {
            "name": display(row["name"], 200), "sku": display(row["sku"], 80),
            "category": display(row["category"], 80) if row["category"] is not None else None,
        }))
        for row in rows[:args.limit + 1]
    ]
    return page(schema.Records[schema.Product], args, records)


async def list_orders(cursor, customer, args, *unused):
    rows = await order_rows.list_customer_page(
        cursor,
        customer_id=customer,
        status=args.status,
        limit=args.limit + 1,
        offset=args.offset,
        date_from=args.date_from,
        date_to=args.date_to,
    )
    return page(schema.Records[schema.Order], args, [schema.Order(**row) for row in rows], kind="orders")


def ticket_summary(row):
    return row | {"subject": display(row["subject"], 200)}


async def list_tickets(cursor, customer, args, *unused):
    rows = await ticket_rows.list_customer_page(
        cursor, customer_id=customer, status=args.status, limit=args.limit + 1, offset=args.offset,
    )
    return page(schema.Records[schema.Ticket], args,
                [schema.Ticket(**ticket_summary(row)) for row in rows], kind="tickets")


async def resolve(cursor, customer, selector, scope, cutoff, kind) -> UUID:
    if isinstance(selector, schema.ByID):
        return UUID(selector.id)
    if isinstance(selector, schema.Reference):
        row = await conversation_memory.previous_business_reference(cursor, scope, cutoff)
        if row is None or row[0] not in (kind, f"{kind}_list") or not row[1]:
            raise HTTPException(409)
        ids = row[1]
        position = selector.position or (1 if row[0] == kind and len(ids) == 1 else 0)
        if not 1 <= position <= len(ids):
            raise HTTPException(409)
        return ids[position - 1]

    sole_open = isinstance(selector, schema.SoleOpen)
    repository = order_rows if kind == "order" else ticket_rows
    rows = await repository.list_customer_page(
        cursor, customer_id=customer, status="open" if sole_open else None,
        limit=2 if sole_open else 1, offset=0,
    )
    if not rows:
        raise HTTPException(404)
    if len(rows) > 1:
        raise HTTPException(409)
    return rows[0]["id"]


def order_summary(row):
    return {key: row[key] for key in ("id", "status", "total", "currency", "created_at")}


async def _resolve_order_payment_status(
    cursor,
    *,
    customer_id: UUID,
    order_row: dict,
) -> str | None:
    order_id = order_row["id"]
    latest_payments = await payments_repository.list_order_payments(
        cursor,
        order_id=order_id,
        customer_id=customer_id,
        limit=1,
    )
    order_status = str(order_row["status"])
    expires_at = order_row.get("expires_at")
    is_expired = expires_at is not None and expires_at <= datetime.now(timezone.utc)
    if latest_payments:
        p_status = str(latest_payments[0]["status"])
        if p_status == "pending" and (order_status == "cancelled" or is_expired):
            return "expired"
        if p_status in ("pending", "succeeded", "failed"):
            return p_status
        return None
    if order_status == "pending":
        return "expired" if is_expired else "pending"
    return None


async def get_order(cursor, customer, args, scope, cutoff):
    order_id = await resolve(cursor, customer, args.selector, scope, cutoff, "order")
    row = await orders.get_order(cursor, user_id=customer, order_id=order_id, customer_view=True, item_limit=21)
    payment_status = await _resolve_order_payment_status(cursor, customer_id=customer, order_row=row)
    items = tuple(schema.OrderItem(
        id=item["id"], product_id=item["product_id"], current_name=display(item["product_name"], 200),
        current_sku=display(item["product_sku"], 80), quantity=item["quantity"],
        unit_price_at_purchase=item["price"], line_total=item["line_total"],
    ) for item in row["items"][:20])
    more = len(row["items"]) > 20
    return (schema.OrderDetail(**order_summary(row), items=items, has_more_items=more, payment_status=payment_status),
            Evidence(orders=(order_id,), items=tuple(item["id"] for item in row["items"])), more)


async def get_ticket(cursor, customer, args, scope, cutoff):
    ticket_id = await resolve(cursor, customer, args.selector, scope, cutoff, "ticket")
    row = await tickets.get_ticket(cursor, user_id=customer, ticket_id=ticket_id,
                                   customer_view=True, summary_only=True)
    visible = await ticket_messages.visible_excerpts(cursor, ticket_id=ticket_id, limit=11) if args.include_messages else []
    messages = tuple(schema.TicketMessage(
        sender_type=message["sender_type"], excerpt=display(message["excerpt"], 400), created_at=message["created_at"],
    ) for message in visible[:10])
    more = len(visible) > 10
    return (schema.TicketDetail(**ticket_summary(row), messages=messages if args.include_messages else None,
                                has_more_visible_messages=more),
            Evidence(tickets=(ticket_id,), messages=tuple(message["id"] for message in visible)), more)


async def check_return_policy(cursor, customer, args, scope, cutoff):
    order_id = await resolve(cursor, customer, args.selector, scope, cutoff, "order")
    await ownership.assert_can_access_order(cursor, user_id=customer, order_id=order_id, customer_view=True)
    elig = await returns_repository.preview_order_return_eligibility(
        cursor,
        actor_id=customer,
        order_id=order_id,
    )
    return schema.ReturnPolicy(
        order_id=order_id,
        order_status=elig["order_status"],
        eligibility="eligible" if elig["eligible"] else "ineligible",
        reason_code=elig.get("reason_code"),
        window_days=elig.get("window_days"),
        return_deadline_date=elig.get("return_deadline_date"),
    ), Evidence(orders=(order_id,)), False


def historical_subtotal(items: list[dict]) -> Decimal | None:
    if not 1 <= len(items) <= 20:
        return None
    with localcontext() as context:
        # numeric(12,2) × PostgreSQL integer × at most 20 lines.
        context.prec = 26
        total = Decimal("0.00")
        for item in items:
            price, quantity = item["price"], item["quantity"]
            if not isinstance(price, Decimal) or not price.is_finite() or price < 0:
                return None
            if type(quantity) is not int or quantity <= 0:
                return None
            total += price * quantity
        return total


async def calculate_refund(cursor, customer, args, scope, cutoff):
    order_id = await resolve(cursor, customer, args.selector, scope, cutoff, "order")
    row = await orders.get_order(cursor, user_id=customer, order_id=order_id, customer_view=True, item_limit=21)
    items = row["items"]
    subtotal = historical_subtotal(items)
    reasons = ("missing_financial_data",) if subtotal is not None else (
        "missing_financial_data", "incomplete_merchandise_basis",
    )
    return schema.RefundBasis(
        order_id=order_id, order_status=row["status"], recorded_order_total=row["total"],
        historical_merchandise_subtotal=subtotal, currency=row["currency"], reasons=reasons,
    ), Evidence(orders=(order_id,), items=tuple(item["id"] for item in items)), len(items) > 20


async def get_refund_status(cursor, customer, args, scope, cutoff):
    order_id = await resolve(cursor, customer, args.selector, scope, cutoff, "order")
    row = await orders.get_order(cursor, user_id=customer, order_id=order_id, customer_view=True, item_limit=1)
    payment_status = await _resolve_order_payment_status(cursor, customer_id=customer, order_row=row)
    decisions = await order_rows.list_order_refund_decision_summaries(
        cursor,
        actor_id=customer,
        order_id=order_id,
    )
    if not decisions:
        return schema.RefundStatus(
            order_id=order_id,
            order_status=row["status"],
            payment_status=payment_status,
            has_refund_decision=False,
            currency=row["currency"],
        ), Evidence(orders=(order_id,)), False

    latest = decisions[0]
    disposition = str(latest["disposition"])
    escalation_status = {
        "pending_review": "open",
        "approved": "approved",
        "rejected": "rejected",
    }.get(disposition)
    return_status = None
    inventory_disposition = None
    if latest.get("source_type") == "order_return":
        ret_row = await returns_repository.get_latest_return_for_order(
            cursor,
            order_id=order_id,
            customer_id=customer,
        )
        if ret_row is not None:
            return_status = str(ret_row["status"])
            inventory_disposition = str(ret_row["inventory_disposition"])

    return schema.RefundStatus(
        order_id=order_id,
        order_status=row["status"],
        payment_status=payment_status,
        has_refund_decision=True,
        refund_amount=latest["calculated_amount"],
        currency=latest["currency"],
        disposition=disposition,
        settlement=str(latest["settlement"]),
        settlement_ref=latest.get("settlement_ref"),
        escalation_status=escalation_status,
        source_type=latest.get("source_type"),
        return_status=return_status,
        inventory_disposition=inventory_disposition,
    ), Evidence(orders=(order_id,)), False


def read(intent, capability, input_model, output_model, adapter, size=8192, *, classification="read"):
    return Definition(intent, "chat", capability, classification, input_model, output_model, adapter, 3, size)


REGISTRY = MappingProxyType({
    Tool.SEARCH_PRODUCTS: read("product", AICapability.SEARCH_PRODUCTS, schema.ProductSearch,
                               schema.Records[schema.Product], search_products),
    Tool.LIST_ORDERS: read("order", AICapability.READ_ORDER, schema.OrderList, schema.Records[schema.Order], list_orders),
    Tool.GET_ORDER: read("order", AICapability.READ_ORDER, schema.OrderLookup, schema.OrderDetail, get_order, 12288),
    Tool.LIST_TICKETS: read("ticket", AICapability.READ_TICKET, schema.TicketList,
                            schema.Records[schema.Ticket], list_tickets),
    Tool.GET_TICKET: read("ticket", AICapability.READ_TICKET, schema.TicketLookup, schema.TicketDetail, get_ticket, 12288),
    Tool.CREATE_TICKET: Definition("ticket", "confirmation", AICapability.CREATE_TICKET, "confirmed_write",
                                   schema.ConfirmTicket, schema.TicketCreated, tickets.create_ticket, 5, 2048),
    Tool.CHECK_RETURN_POLICY: read("refund", AICapability.READ_ORDER, schema.OrderLookup,
                                 schema.ReturnPolicy, check_return_policy, 2048),
    Tool.CALCULATE_REFUND: read("refund", AICapability.READ_ORDER, schema.OrderLookup,
                               schema.RefundBasis, calculate_refund, 2048, classification="calculation"),
    Tool.GET_REFUND_STATUS: read("refund", AICapability.READ_ORDER, schema.OrderLookup,
                                 schema.RefundStatus, get_refund_status, 4096),
})


def _metric(name, labels):
    try:
        provider_metrics.record_counter(name, labels)
    except Exception:
        pass


async def observe_run(pool, *, tool, outcome, scope, message_id, attempt_id, started, deadline_at,
                      count=0, truncated=False):
    loop = asyncio.get_running_loop()
    labels = {"tool": tool.value}
    duration = loop.time() - started
    _metric("ai_tool_calls_total", labels | {"outcome": outcome})
    if truncated:
        _metric("ai_tool_result_truncated_total", labels)
    try:
        provider_metrics.record_duration("ai_tool_execution_seconds", labels, duration)
    except Exception:
        pass
    try:
        if outcome == "cancelled" or loop.time() >= deadline_at:
            raise TimeoutError()
        async with asyncio.timeout_at(min(deadline_at, loop.time() + .25)):
            async with pool.connection(timeout=.25) as conn, conn.cursor() as cursor:
                logged = await tool_runs.record_terminal(
                    cursor, customer_id=scope["customer"], conversation_id=scope.get("conversation"),
                    user_message_id=message_id, attempt_id=attempt_id, tool=tool.value, outcome=outcome,
                    elapsed_ms=min(80000, int(duration * 1000)), count=count, truncated=truncated,
                )
                if not logged:
                    raise ValueError("Tool telemetry scope rejected")
    except asyncio.CancelledError:
        _metric("ai_tool_log_failures_total", labels)
        raise
    except Exception:
        _metric("ai_tool_log_failures_total", labels)


def failure(tool, outcome, *, total_count: int | None = None):
    return BusinessResponse(tool, schema.NoData(outcome=outcome), total_count=total_count)


_LOWER = {"over": "gt", "more than": "gt", "above": "gt", "at least": "gte", "minimum": "gte", ">": "gt", ">=": "gte"}
_UPPER = {"under": "lt", "less than": "lt", "below": "lt", "at most": "lte", "maximum": "lte",
          "up to": "lte", "<": "lt", "<=": "lte"}
_PRICE_AMOUNT = r"[0-9]{1,10}(?:\.[0-9]{1,2})?(?![\w.]|\.[0-9])"
_PRICE_PATTERN = re.compile(
    rf"(?<!\w)(?P<op>{'|'.join(re.escape(op) for op in sorted(_LOWER | _UPPER, key=len, reverse=True))})"
    rf"\s*(?P<amount>{_PRICE_AMOUNT})"
)
_BETWEEN = re.compile(rf"\bbetween\s+({_PRICE_AMOUNT})\s+and\s+({_PRICE_AMOUNT})")


def _mentions(text, value):
    return re.search(rf"(?<!\w){re.escape(value)}(?!\w)", text) is not None


def corroborates(args, question: str) -> bool:
    text = normalized_request(question)
    if conflicting_request(text) or unsupported_action(text):
        return False
    if isinstance(args, schema.Page):
        for field in ("limit", "offset"):
            supplied = re.findall(rf"\b{field}\s+(\d+)\b", text)
            if supplied and supplied != [str(getattr(args, field))]:
                return False
            if field in args.model_fields_set and not supplied and getattr(args, field) != getattr(schema.Page(), field):
                return False
    if isinstance(args, (schema.OrderList, schema.TicketList)):
        filters = list_request(text, "order" if isinstance(args, schema.OrderList) else "ticket", indirect=True)
        return filters is not None and (args.status, args.limit, args.offset) == (
            filters.get("status"), filters.get("limit", 5), filters.get("offset", 0),
        )
    if isinstance(args, schema.ProductSearch):
        if sku := explicit_product_sku(text):
            return args.query is not None and args == schema.ProductSearch(query=args.query) and args.query.casefold() == sku
        if re.search(r"[$€£¥]|\b(?:usd|eur|inr|gbp|dollars?|euros?|rupees?)\b", text):
            return False
        prices = [(op, Decimal(amount)) for op, amount in _PRICE_PATTERN.findall(text)]
        lowers = [(_LOWER[op], amount) for op, amount in prices if op in _LOWER]
        uppers = [(_UPPER[op], amount) for op, amount in prices if op in _UPPER]
        ranges = _BETWEEN.findall(text)
        for lower, upper in ranges:
            lowers.append(("gte", Decimal(lower)))
            uppers.append(("lte", Decimal(upper)))
        if lowers != ([(args.min_price.comparison, Decimal(args.min_price.amount))] if args.min_price else []):
            return False
        if uppers != ([(args.max_price.comparison, Decimal(args.max_price.amount))] if args.max_price else []):
            return False
        residual = _BETWEEN.sub("", _PRICE_PATTERN.sub("", text))
        category_pattern = r'\bcategory\s*(?::|=)\s*(?:"([^"]+)"|([^\s,;]+))'
        category = re.search(category_pattern, residual)
        if category:
            original_category = re.search(category_pattern, question.rstrip("?.!"), re.I)
            if original_category is None or args.category != (original_category[1] or original_category[2]):
                return False
            residual = residual[:category.start()] + residual[category.end():]
        elif args.category is not None:
            return False
        if args.query:
            query = " ".join(args.query.casefold().split())
            if not _mentions(residual, query):
                return False
            residual = re.sub(rf"(?<!\w){re.escape(query)}(?!\w)", "", residual, count=1)
        residual = re.sub(r"\b(?:(?:limit|offset)\s+\d+|with the name|named)\b", "", residual)
        return re.fullmatch(
            r"[\s,;:]*(?:(?:please|can|could|you|me|i|show|find|search|look|for|up|list|browse|"
            r"the|a|an|any|some|all|catalog|products?|items?|do|have|with|priced|price|cost|and|in|on|of|for|"
            r"how|many|much|what|is|are|there|left|leftover|stock|available|availability|inventory|units?|thanks)"
            r"\b[\s,;:]*)*",
            residual,
        ) is not None
    selector = args.selector
    if variant := explicit_read_variant(text):
        kind = "ticket" if isinstance(args, schema.TicketLookup) else "order"
        return (
            variant.kind == kind
            and variant.selector == selector.model_dump(mode="json")
            and not getattr(args, "include_messages", False)
            and (not isinstance(selector, schema.ByID) or schema.contains_uuid(question, selector.id))
        )
    if isinstance(args, schema.TicketLookup):
        request_messages = bool(re.search(
            r"\b(?:show|list|see|read|get|include|view|what are)\b.{0,90}\b(?:messages?|replies|conversation)\b",
            text,
        ))
        omit_messages = bool(re.search(r"\b(?:no|without|exclude|omit|hide|do not|don't)\b", text))
        if args.include_messages != (request_messages and not omit_messages):
            return False
    explicit_ids = re.findall(rf"(?<![\w-]){schema.UUID_PATTERN}(?![\w-])", question)
    if isinstance(selector, schema.ByID):
        return len(set(value.casefold() for value in explicit_ids)) == 1 and schema.contains_uuid(question, selector.id)
    if explicit_ids:
        return False
    latest = bool(re.search(r"\b(?:latest|newest|most recent|last (?:order|ticket|support request))\b", text))
    if isinstance(selector, schema.Latest):
        return latest and not re.search(
            r"\b(?:latest|newest|most recent)\s+(?:open|closed|resolved|pending|confirmed|processing|"
            r"shipped|delivered|cancelled|refunded|escalated|in progress|waiting customer)\s+(?:order|ticket)\b",
            text,
        )
    if latest:
        return False
    if isinstance(selector, schema.SoleOpen):
        return bool(re.search(r"\bmy (?:only )?open (?:ticket|support request)\b", text))
    ordinals = [index for index, word in enumerate(ORDINALS, 1) if _mentions(text, word)]
    ordinals += [int(value) for value in re.findall(r"(?:\bnumber\s+|(?<!\w)#\s*)(10|[1-9])\b", text)]
    ordinals += [int(value) for value in re.findall(r"\b(1(?=st)|2(?=nd)|3(?=rd)|(?:[4-9]|10)(?=th))(?:st|nd|rd|th)\b", text)]
    if selector.position is not None:
        return set(ordinals) == {selector.position}
    return not ordinals and bool(re.search(r"\b(?:it|that|this|the one|the order|the ticket|the support request)\b", text))


RESOURCE_UNAVAILABLE = "That resource is unavailable. Check its identifier or choose another."
_FAILURE_TEXT = {
    "empty": "No matching records were found.",
    "invalid_input": "Could you clarify the item, filters, or record you want to look up?",
    "ambiguous": "Which record do you mean? Specify its identifier or position in the previous result.",
    "not_found": RESOURCE_UNAVAILABLE,
    "denied": RESOURCE_UNAVAILABLE,
    "unsupported": "I can’t perform that action in chat.",
    "unavailable": "I couldn’t complete that lookup. Please try again.",
    "timeout": "That lookup timed out. Please try again.",
}


def quoted(value):
    return json.dumps(value, ensure_ascii=False)


def _indian_grouping(digits: str) -> str:
    if len(digits) <= 3:
        return digits
    head, tail = digits[:-3], digits[-3:]
    groups = [head[max(i - 2, 0):i] for i in range(len(head), 0, -2)]
    return ",".join(reversed(groups)) + "," + tail


def money(value: Decimal, currency: str) -> str:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError("Invalid monetary amount")
    quantized = value.quantize(Decimal("0.01"))
    if currency == "INR":
        sign = "-" if quantized < 0 else ""
        abs_text = format(abs(quantized), "f")
        int_part, frac_part = abs_text.split(".")
        grouped = _indian_grouping(int_part)
        if frac_part == "00":
            return f"{sign}₹{grouped}"
        return f"{sign}₹{grouped}.{frac_part}"
    if currency == "USD":
        return f"USD {format(quantized, '.2f')}"
    raise ValueError(f"Unsupported currency: {currency!r}")


def _record_text(record):
    if isinstance(record, schema.Product):
        return (f"Product {record.id} — name: {quoted(record.name)}; SKU: {quoted(record.sku)}; "
                f"category: {quoted(record.category)}; recorded price: {money(record.price, record.currency)}; "
                f"recorded stock: {record.stock}.")
    if isinstance(record, schema.Order):
        return (f"Order {record.id} — {record.status}; recorded total: {money(record.total, record.currency)}; "
                f"placed: {record.created_at.isoformat()}.")
    if isinstance(record, schema.Ticket):
        return (f"Ticket {record.id} — {record.status}; subject: {quoted(record.subject)}; "
                f"created: {record.created_at.isoformat()}; updated: {record.updated_at.isoformat()}.")
    raise ValueError("Unknown record projection")


def render(response: BusinessResponse, intent: str):
    """Validate result shape and derive the reference order from rendered records."""
    definition = REGISTRY[response.tool]
    if definition.entry != "chat" or definition.intent != intent:
        raise ValueError("Unexpected business response")
    result, evidence = response.result, response.evidence
    if isinstance(result, schema.NoData):
        if evidence != Evidence() or result.outcome not in _FAILURE_TEXT:
            raise ValueError("Unexpected failure payload")
        return _FAILURE_TEXT[result.outcome], None, ()

    payload = definition.output.model_validate(result.payload.model_dump())
    if len(result.model_dump_json().encode()) > definition.result_bytes:
        raise ValueError("Oversized business result")
    incomplete = isinstance(payload, schema.RefundBasis) or (
        isinstance(payload, schema.ReturnPolicy) and payload.eligibility == "undetermined"
    )
    if result.outcome != ("incomplete" if incomplete else "ok"):
        raise ValueError("Unexpected business outcome")
    lines = []
    kind, ids = None, ()
    if isinstance(payload, schema.Records):
        if len(payload.rows) > payload.limit:
            raise ValueError("Invalid record page")
        lines = [f"{index}. {_record_text(row)}" for index, row in enumerate(payload.rows, 1)]
        if response.tool == Tool.LIST_ORDERS:
            kind = "order_list"
        elif response.tool == Tool.LIST_TICKETS:
            kind = "ticket_list"
        if kind:
            ids = tuple(row.id for row in payload.rows)
    elif isinstance(payload, schema.OrderDetail):
        kind, ids = "order", (payload.id,)
        lines = [_record_text(payload)]
        lines.extend(
            f"Item {item.id} (product {item.product_id}) — current name: {quoted(item.current_name)}; "
            f"current SKU: {quoted(item.current_sku)}; quantity: {item.quantity}; historical unit price: "
            f"{money(item.unit_price_at_purchase, payload.currency)}; line total: {money(item.line_total, payload.currency)}."
            for item in payload.items
        )
        if tuple(item.id for item in payload.items) != evidence.items[:len(payload.items)] or (
            len(evidence.items) != len(payload.items) + int(payload.has_more_items)
        ):
            raise ValueError("Invalid order item evidence")
    elif isinstance(payload, schema.TicketDetail):
        kind, ids = "ticket", (payload.id,)
        lines = [_record_text(payload)]
        lines.extend(f"Visible {message.sender_type} message at {message.created_at.isoformat()}: {quoted(message.excerpt)}"
                     for message in payload.messages or ())
        if len(evidence.messages) != len(payload.messages or ()) + int(payload.has_more_visible_messages):
            raise ValueError("Invalid visible message evidence")
    elif isinstance(payload, schema.ReturnPolicy):
        kind, ids = "order", (payload.order_id,)
        lines = [f"Order {payload.order_id} — {payload.order_status}. Return eligibility is undetermined.",
                 "The applicable policy, delivery time, item condition, packaging, restrictions, and prior returns could not be verified."]
    elif isinstance(payload, schema.RefundBasis):
        kind, ids = "order", (payload.order_id,)
        lines = [f"Order {payload.order_id} — {payload.order_status}; recorded order total: "
                 f"{money(payload.recorded_order_total, payload.currency)}."]
        subtotal = payload.historical_merchandise_subtotal
        if subtotal is not None:
            lines.append(f"Historical merchandise subtotal: {money(subtotal, payload.currency)}.")
        else:
            lines.append("A complete historical merchandise subtotal is unavailable.")
        lines.append("The refundable amount is undetermined. Payment, currency, adjustments, and prior refunds could not be verified.")
    elif isinstance(payload, schema.RefundStatus):
        kind, ids = "order", (payload.order_id,)
        if not payload.has_refund_decision:
            lines = [f"Order {payload.order_id} — {payload.order_status}. No refund decision exists for this order."]
        else:
            amt = money(payload.refund_amount, payload.currency) if payload.refund_amount is not None else "unknown"
            lines = [
                f"Order {payload.order_id} — {payload.order_status}; refund amount: {amt}; "
                f"disposition: {payload.disposition}; settlement: {payload.settlement}."
            ]
            if payload.settlement_ref:
                lines.append(f"Settlement ref: {payload.settlement_ref}.")
    if (evidence.orders != (ids if kind in {"order", "order_list"} else ())
            or evidence.tickets != (ids if kind in {"ticket", "ticket_list"} else ())
            or len(set(ids)) != len(ids)
            or evidence.items and response.tool not in {Tool.GET_ORDER, Tool.CALCULATE_REFUND}
            or evidence.messages and response.tool != Tool.GET_TICKET):
        raise ValueError("Invalid primary record evidence")
    marker = "More records are available; this result is partial."
    if response.truncated:
        lines.append(marker)
    answer = "\n".join(lines)
    if len(answer.encode()) > 8192:
        # Only detail child lines can reach this limit. The authorized primary record stays rendered.
        while len(("\n".join(lines) + "\n" + marker).encode()) > 8192:
            lines.pop()
        answer = "\n".join(lines + [marker])
    return answer, kind, ids


async def execute_read(pool, *, tool: Tool, args, intent, scope, message_id, attempt_id,
                       cutoff, question, deadline_at, selected_product_id=None,
                       context: AIContext | None = None, pre_resolved: bool = False,
                       search_flags=None) -> BusinessResponse:
    loop = asyncio.get_running_loop()
    started = loop.time()
    if type(tool) is not Tool:
        raise ValueError("Unknown tool")
    definition = REGISTRY[tool]
    if definition.entry != "chat" or definition.intent != intent:
        raise ValueError("Operation is unavailable at this entry point")
    response = failure(tool, "unavailable")
    count = 0
    try:
        if loop.time() >= deadline_at:
            raise TimeoutError()
        text_norm = normalized_request(question)
        selected_product_match = (
            selected_product_id is not None
            and tool is Tool.SEARCH_PRODUCTS
            and args == schema.ProductSearch(limit=1)
            and (generic_product_question(text_norm) or selected_product_detail_question(text_norm))
            and not conflicting_request(text_norm)
            and not unsupported_action(text_norm)
        )
        if type(args) is not definition.input or (
            not pre_resolved and not selected_product_match and not corroborates(args, question)
        ):
            _metric("chat_tool_selection_total", {"outcome": "invalid"})
            response = failure(tool, "invalid_input")
        elif not pre_resolved and intent == "refund" and re.search(
            r"^\s*(?:please\s+)?(?:refund|return)\s+(?:it\b|(?:my|this|that|the)\s+)"
            r"|\b(?:issue|process|approve|initiate|start)\s+(?:a |my |the )?(?:refund|return)\b"
            r"|\b(?:status of (?:my |the )?refund|refund status)\b",
            question, re.I,
        ):
            _metric("chat_tool_selection_total", {"outcome": "unsupported"})
            response = failure(tool, "unsupported")
        else:
            _metric("chat_tool_selection_total", {"outcome": "selected"})
            limit = min(deadline_at, started + definition.seconds)
            total_count = None
            async with asyncio.timeout_at(limit):
                async with pool.connection(timeout=.5) as conn, conn.cursor() as cursor:
                    await cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                    ms = max(1, min(1000, int((limit - loop.time()) * 1000)))
                    await cursor.execute("SELECT set_config('statement_timeout', %s, true)", (f"{ms}ms",))
                    if context is None:
                        async with asyncio.timeout(.5):
                            context = await build_customer_request_context(
                                cursor, user_id=scope["customer"], conversation_id=scope["conversation"],
                            )
                    context.require_capability(definition.capability)
                    arguments = {}
                    if tool is Tool.SEARCH_PRODUCTS:
                        if search_flags is not None:
                            arguments = {
                                "product_id": search_flags.product_id,
                                "exact_sku": search_flags.exact_sku,
                                "prefer_sku": search_flags.prefer_sku,
                            }
                        else:
                            arguments = {
                                "product_id": selected_product_id if selected_product_match else None,
                                "exact_sku": explicit_product_sku(text_norm) is not None,
                                "prefer_sku": bool(
                                    PRODUCT_ATTRIBUTE.search(text_norm) and not PRODUCT_POLICY_SUBJECT.search(text_norm)
                                ),
                            }
                    if tool is Tool.SEARCH_PRODUCTS and catalogue_count(text_norm):
                        counts = await _catalog_rows(cursor, args, count_only=True)
                        value, evidence, truncated = None, Evidence(), False
                        total_count = counts[0]["total"]
                    else:
                        value, evidence, truncated = await definition.adapter(
                            cursor, context.customer_id, args, scope, cutoff, **arguments,
                        )
                    if tool is Tool.LIST_ORDERS:
                        total_count = (
                            len(value.rows)
                            if value is not None and not truncated and args.offset == 0
                            else (0 if value is None and args.offset == 0 else await order_rows.count_customer_orders(
                                cursor, customer_id=context.customer_id, status=args.status,
                            ))
                        )
                    elif tool is Tool.LIST_TICKETS:
                        total_count = (
                            len(value.rows)
                            if value is not None and not truncated and args.offset == 0
                            else (0 if value is None and args.offset == 0 else await ticket_rows.count_customer_tickets(
                                cursor, customer_id=context.customer_id, status=args.status,
                            ))
                        )
            if value is None:
                response = failure(tool, "empty", total_count=total_count)
            else:
                payload = definition.output.model_validate(value.model_dump())
                incomplete = definition.classification == "calculation" or (
                    tool == Tool.CHECK_RETURN_POLICY and getattr(payload, "eligibility", "undetermined") == "undetermined"
                )
                outcome = "incomplete" if incomplete else "ok"
                result = schema.Success[definition.output](outcome=outcome, payload=payload)
                if len(result.model_dump_json().encode("utf-8")) > definition.result_bytes:
                    raise ValueError("Tool result size exceeded")
                count = len(payload.rows) if isinstance(payload, schema.Records) else 1
                response = BusinessResponse(tool, result, evidence, truncated, total_count=total_count)
    except asyncio.CancelledError:
        response = failure(tool, "cancelled")
        raise
    except (TimeoutError, errors.QueryCanceled, PoolTimeout):
        response = failure(tool, "timeout")
    except AIContextError:
        response = failure(tool, "denied")
    except HTTPException as exc:
        response = failure(tool, {403: "denied", 404: "not_found", 409: "ambiguous"}.get(exc.status_code, "unavailable"))
    except (Error, PoolClosed, TooManyRequests, ValueError):
        response = failure(tool, "unavailable")
    finally:
        await observe_run(pool, tool=tool, outcome=response.result.outcome, scope=scope, message_id=message_id,
                          attempt_id=attempt_id, started=started, deadline_at=deadline_at, count=count,
                          truncated=response.truncated)
    return response


async def execute_confirmation(pool, *, user_id: UUID, args: schema.ConfirmTicket) -> TicketOut:
    tool = Tool.CREATE_TICKET
    definition = REGISTRY[tool]
    if definition.entry != "confirmation" or definition.intent != "ticket" or type(args) is not definition.input:
        raise ValueError("Invalid ticket confirmation boundary")
    loop = asyncio.get_running_loop()
    started, attempt = loop.time(), uuid4()
    deadline_at = started + definition.seconds
    outcome = "unavailable"
    committed = False
    try:
        try:
            async with asyncio.timeout_at(started + 3), pool.connection() as conn:
                async with conn.cursor() as cursor:
                    await cursor.execute("SET LOCAL lock_timeout = '1s'")
                    context = await build_customer_request_context(cursor, user_id=user_id)
                    context.require_capability(definition.capability)
                    await checkpoint_if_cancelled()
                    row = await definition.adapter(
                        cursor, user_id=context.customer_id, **args.model_dump(), confirmation=True,
                    )
                    projection = definition.output.model_validate({
                        field: row[field] for field in definition.output.model_fields
                    })
                    if len(projection.model_dump_json().encode()) > definition.result_bytes:
                        raise ValueError("Ticket confirmation projection too large")
                    ticket = TicketOut.model_validate(row)
                await checkpoint_if_cancelled()
                with CancelScope(shield=True):
                    await conn.commit()
                    committed = True
                outcome = projection.disposition
                return ticket
        except (TimeoutError, *DATABASE_UNAVAILABLE_ERRORS):
            # The transaction may have committed. Read the exact key and content again;
            # never retry the insert or consult the linked order on this path.
            async with asyncio.timeout_at(deadline_at), pool.connection() as conn, conn.cursor() as cursor:
                await cursor.execute("SET LOCAL lock_timeout = '1s'")
                row = await tickets.reconcile_creation(cursor, user_id=user_id, **args.model_dump())
                if row is None:
                    raise PoolTimeout() from None
                ticket = TicketOut.model_validate(row)
                outcome = "replayed"
                return ticket
    except asyncio.CancelledError:
        if not committed:
            outcome = "cancelled"
        raise
    except AIContextError:
        outcome = "denied"
        raise HTTPException(403, "Only customers can create tickets") from None
    except HTTPException as exc:
        outcome = {403: "denied", 404: "not_found", 409: "invalid_input"}.get(exc.status_code, "unavailable")
        raise
    except (TimeoutError, PoolTimeout):
        outcome = "timeout"
        raise PoolTimeout() from None
    finally:
        await observe_run(
            pool, tool=tool, outcome=outcome, scope={"customer": user_id}, message_id=None,
            attempt_id=attempt, started=started, deadline_at=deadline_at, count=int(outcome in {"created", "replayed"}),
        )


async def execute_confirmed_create_order(
    cursor,
    consumed: dict,
) -> dict:
    """Execute confirmed ``create_order`` using authoritative DB prices/stock under FOR UPDATE."""
    raw_items = (consumed.get("parameters_json") or {}).get("items") or []
    order_items = [
        OrderCreateItemIn(
            product_id=UUID(str(entry["product_id"])),
            quantity=int(entry["quantity"]),
        )
        for entry in raw_items
    ]
    if not order_items:
        raise ValueError("create_order requires at least one item")
    order, replayed = await orders.create_order(
        cursor,
        user_id=consumed["customer_id"],
        mode="direct",
        items=order_items,
        client_request_id=consumed["client_request_id"],
    )
    return {
        "order_id": str(order["id"]),
        "status": str(order["status"]),
        "total": str(order["total"]),
        "currency": str(order["currency"]),
        "replayed": replayed,
    }


async def verify_created_order_receipt(
    cursor,
    verified_row: dict,
) -> dict | None:
    """Verify the committed ``public.orders`` row created by a confirmed ``create_order``."""
    order = await order_rows.get_order_by_creation_key(
        cursor,
        customer_id=verified_row["customer_id"],
        client_request_id=verified_row["client_request_id"],
    )
    if order is None:
        return None
    return {
        "order_id": str(order["id"]),
        "status": str(order["status"]),
        "total": str(order["total"]),
        "currency": str(order["currency"]),
    }


async def execute_confirmed_cancel_order(
    cursor,
    consumed: dict,
) -> dict:
    """Execute confirmed ``cancel_order`` using the deterministic cancellations service."""
    target_order_id = consumed.get("target_resource_id")
    if target_order_id is None:
        raise ValueError("cancel_order requires target_resource_id")
    params = consumed.get("parameters_json") or {}
    result, replayed = await cancellations.cancel_order(
        cursor,
        user_id=consumed["customer_id"],
        order_id=UUID(str(target_order_id)),
        client_request_id=consumed["client_request_id"],
        reason=params.get("reason"),
        allow_admin=False,
    )
    order = result["order"]
    refund = result.get("refund_decision")
    return {
        "order_id": str(order["id"]),
        "status": str(order["status"]),
        "total": str(order["total"]),
        "currency": str(order["currency"]),
        "stock_restored": bool(result.get("stock_restored")),
        "refund_decision_id": str(refund["id"]) if refund else None,
        "refund_disposition": refund["disposition"] if refund else None,
        "refund_settlement": refund["settlement"] if refund else None,
        "escalation_id": str(refund["escalation_id"]) if refund and refund.get("escalation_id") else None,
        "replayed": replayed,
    }


async def verify_cancelled_order_receipt(
    cursor,
    verified_row: dict,
) -> dict | None:
    """Verify persisted cancellation, order status, stock restoration, and refund/escalation state."""
    customer_id = verified_row["customer_id"]
    order_id = verified_row.get("target_resource_id")
    client_request_id = verified_row["client_request_id"]
    if order_id is None:
        return None

    cancellation = await cancellations_repository.get_cancellation_by_request_key(
        cursor,
        actor_id=customer_id,
        client_request_id=client_request_id,
    )
    if (
        cancellation is None
        or cancellation["order_id"] != order_id
        or cancellation["actor_id"] != customer_id
    ):
        return None

    order_state = await confirmations_repository.get_authoritative_order_state(
        cursor,
        actor_id=customer_id,
        order_id=order_id,
        for_update=False,
    )
    if (
        order_state is None
        or order_state["customer_id"] != customer_id
        or order_state["status"] not in ("cancelled", "refunded")
    ):
        return None

    stock_restored = bool(cancellation["stock_restored"])
    if stock_restored != (order_state["stock_restored_at"] is not None):
        return None

    refund_summary = None
    if cancellation["refund_decision_id"] is not None:
        refund_summary = await refunds_repository.get_refund_decision_summary(
            cursor,
            actor_id=customer_id,
            refund_decision_id=cancellation["refund_decision_id"],
        )
        if refund_summary is None or refund_summary["order_id"] != order_id:
            return None
        if refund_summary["disposition"] == "pending_review":
            if refund_summary.get("escalation_id") is None or refund_summary["settlement"] != "not_settled":
                return None
            if order_state["status"] != "cancelled":
                return None
        elif refund_summary["settlement"] == "settled":
            if order_state["status"] != "refunded":
                return None
    else:
        if order_state["status"] != "cancelled" or order_state["latest_payment_status"] == "succeeded":
            return None

    return {
        "order_id": str(order_state["id"]),
        "status": str(order_state["status"]),
        "total": str(order_state["total"]),
        "currency": str(order_state["currency"]),
        "stock_restored": stock_restored,
        "client_request_id": str(client_request_id),
        "refund_decision_id": str(refund_summary["id"]) if refund_summary else None,
        "refund_amount": str(refund_summary["calculated_amount"]) if refund_summary else None,
        "refund_currency": str(refund_summary["currency"]) if refund_summary else None,
        "refund_disposition": str(refund_summary["disposition"]) if refund_summary else None,
        "refund_settlement": str(refund_summary["settlement"]) if refund_summary else None,
        "settlement_ref": refund_summary.get("settlement_ref") if refund_summary else None,
        "escalation_id": str(refund_summary["escalation_id"]) if refund_summary and refund_summary.get("escalation_id") else None,
    }


async def execute_confirmed_initiate_return(
    cursor,
    consumed: dict,
) -> dict:
    """Execute confirmed ``initiate_return`` using the deterministic returns service."""
    target_order_id = consumed.get("target_resource_id")
    if target_order_id is None:
        raise ValueError("initiate_return requires target_resource_id")
    params = consumed.get("parameters_json") or {}
    reason = params.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("initiate_return requires a return reason")
    result, replayed = await returns.initiate_return(
        cursor,
        user_id=consumed["customer_id"],
        order_id=UUID(str(target_order_id)),
        client_request_id=consumed["client_request_id"],
        reason=reason,
    )
    ret = result["return_request"]
    order = result["order"]
    refund = result["refund_decision"]
    return {
        "return_id": str(ret["id"]),
        "return_status": str(ret["status"]),
        "inventory_disposition": str(ret["inventory_disposition"]),
        "order_id": str(order["id"]),
        "status": str(order["status"]),
        "total": str(order["total"]),
        "currency": str(order["currency"]),
        "refund_decision_id": str(refund["id"]),
        "refund_disposition": str(refund["disposition"]),
        "refund_settlement": str(refund["settlement"]),
        "escalation_id": str(refund["escalation_id"]) if refund.get("escalation_id") else None,
        "replayed": replayed,
    }


async def verify_initiated_return_receipt(
    cursor,
    verified_row: dict,
) -> dict | None:
    """Verify persisted return record, pending_inspection state, order status, and refund/escalation state."""
    customer_id = verified_row["customer_id"]
    order_id = verified_row.get("target_resource_id")
    client_request_id = verified_row["client_request_id"]
    if order_id is None:
        return None

    ret = await returns_repository.get_return_by_request_key(
        cursor,
        customer_id=customer_id,
        client_request_id=client_request_id,
    )
    if (
        ret is None
        or ret["order_id"] != order_id
        or ret["customer_id"] != customer_id
        or ret["inventory_disposition"] not in ("pending_inspection", "restocked", "damaged_discarded")
    ):
        return None

    order_state = await confirmations_repository.get_authoritative_order_state(
        cursor,
        actor_id=customer_id,
        order_id=order_id,
        for_update=False,
    )
    if (
        order_state is None
        or order_state["customer_id"] != customer_id
        or order_state["status"] not in ("delivered", "refunded")
    ):
        return None

    decisions = await order_rows.list_order_refund_decision_summaries(
        cursor,
        actor_id=customer_id,
        order_id=order_id,
    )
    return_decision_row = next((d for d in decisions if d.get("source_type") == "order_return"), None)
    if return_decision_row is None:
        return None
    return_decision = await refunds_repository.get_refund_decision_summary(
        cursor,
        actor_id=customer_id,
        refund_decision_id=return_decision_row["id"],
    )
    if return_decision is None or return_decision["order_id"] != order_id:
        return None
    if return_decision["disposition"] == "pending_review":
        if return_decision.get("escalation_id") is None or return_decision["settlement"] != "not_settled":
            return None
        if order_state["status"] != "delivered":
            return None
    elif return_decision["settlement"] == "settled":
        if order_state["status"] != "refunded":
            return None

    return {
        "return_id": str(ret["id"]),
        "return_status": str(ret["status"]),
        "inventory_disposition": str(ret["inventory_disposition"]),
        "order_id": str(order_state["id"]),
        "status": str(order_state["status"]),
        "total": str(order_state["total"]),
        "currency": str(order_state["currency"]),
        "client_request_id": str(client_request_id),
        "refund_decision_id": str(return_decision["id"]),
        "refund_amount": str(return_decision["calculated_amount"]),
        "refund_currency": str(return_decision["currency"]),
        "refund_disposition": str(return_decision["disposition"]),
        "refund_settlement": str(return_decision["settlement"]),
        "settlement_ref": return_decision.get("settlement_ref"),
        "escalation_id": str(return_decision["escalation_id"]) if return_decision.get("escalation_id") else None,
    }


async def execute_confirmed_create_ticket(
    cursor,
    consumed: dict,
) -> dict:
    """Execute confirmed ``create_ticket`` with transaction-level duplicate prevention and AI assignment."""
    customer_id = consumed["customer_id"]
    client_request_id = consumed["client_request_id"]
    params = consumed.get("parameters_json") or {}
    subject = params.get("subject")
    body = params.get("body")
    raw_order_id = params.get("order_id")
    if not isinstance(subject, str) or not subject.strip() or not isinstance(body, str) or not body.strip():
        raise ValueError("create_ticket requires subject and body")
    order_id = UUID(str(raw_order_id)) if raw_order_id is not None else None

    fingerprint = tickets.creation_fingerprint(subject, body, order_id)
    existing_attempt = await ticket_rows.get_creation_attempt(
        cursor,
        customer_id=customer_id,
        client_request_id=client_request_id,
    )
    if existing_attempt is not None:
        replayed = tickets._replay_creation(existing_attempt, fingerprint)
        return {
            "ticket_id": str(replayed["id"]),
            "order_id": str(replayed["order_id"]) if replayed.get("order_id") else None,
            "subject": str(replayed["subject"]),
            "status": str(replayed["status"]),
            "priority": str(replayed["priority"]),
            "assigned_to_type": str(replayed["assigned_to_type"]),
            "replayed": True,
        }

    duplicate = await tickets.find_matching_open_ticket(
        cursor,
        customer_id=customer_id,
        order_id=order_id,
        subject=subject,
        body=body,
        lock=True,
    )
    if duplicate is not None:
        raise tickets.DuplicateOpenTicketError(duplicate)

    created = await tickets.create_ticket(
        cursor,
        user_id=customer_id,
        subject=subject,
        description=body,
        order_id=order_id,
        client_request_id=client_request_id,
        confirmation=True,
    )
    return {
        "ticket_id": str(created["id"]),
        "order_id": str(created["order_id"]) if created.get("order_id") else None,
        "subject": str(created["subject"]),
        "status": str(created["status"]),
        "priority": str(created["priority"]),
        "assigned_to_type": str(created["assigned_to_type"]),
        "replayed": created.get("disposition") == "replayed",
    }


async def verify_created_ticket_receipt(
    cursor,
    verified_row: dict,
) -> dict | None:
    """Verify persisted ticket ID, ownership, order association, request identity, status, and AI assignment."""
    customer_id = verified_row["customer_id"]
    client_request_id = verified_row["client_request_id"]
    params = verified_row.get("parameters_json") or {}
    raw_order_id = params.get("order_id")
    expected_order_id = UUID(str(raw_order_id)) if raw_order_id is not None else None
    subject = params.get("subject")
    body = params.get("body")
    if not isinstance(subject, str) or not isinstance(body, str):
        return None

    ticket = await ticket_rows.get_creation_attempt(
        cursor,
        customer_id=customer_id,
        client_request_id=client_request_id,
    )
    if ticket is None:
        return None
    expected_fp = tickets.creation_fingerprint(subject, body, expected_order_id)
    actual_fp = ticket.get("creation_fingerprint")
    if actual_fp is None or bytes(actual_fp) != expected_fp:
        return None
    if ticket["customer_id"] != customer_id or ticket.get("order_id") != expected_order_id:
        return None
    if ticket.get("assigned_to_type") not in ("ai", "admin"):
        return None
    if ticket["assigned_to_type"] == "ai":
        scheduled = await ticket_jobs.creation_scheduled(cursor, customer_id, ticket["id"])
        if not scheduled:
            return None

    return {
        "ticket_id": str(ticket["id"]),
        "order_id": str(ticket["order_id"]) if ticket.get("order_id") else None,
        "subject": str(ticket["subject"]),
        "status": str(ticket["status"]),
        "priority": str(ticket["priority"]),
        "assigned_to_type": str(ticket["assigned_to_type"]),
        "client_request_id": str(client_request_id),
    }
