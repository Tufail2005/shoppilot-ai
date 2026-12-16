"""Deterministic plan validation and parameter/entity grounding (T-21.3).

Converts an untrusted, schema-validated ``RequestPlan`` into a typed
execution-ready result or an explicit non-execution outcome (clarification,
unsupported operation, resource unavailable, invalid/ungrounded parameters,
denied, or unavailable) using authoritative server context and database checks.

Never calls an LLM provider, never executes business mutations, and never
trusts planner-supplied identity, role, prices, or approvals.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import re
from typing import Any, Literal
from uuid import UUID

from fastapi import HTTPException
from psycopg import AsyncCursor, Error
from psycopg_pool import PoolClosed, PoolTimeout, TooManyRequests

from app.repositories import (
    confirmations as confirmations_repository,
    conversation_memory,
    products,
    returns as returns_repository,
)
from app.repositories import orders as order_rows
from app.repositories import tickets as ticket_rows
from app.schemas import chat_tools as schema
from app.schemas.rag import validate_rag_query
from app.schemas.request_plan import (
    AmbiguityReason,
    EXECUTABLE_CHAT_OPERATIONS,
    EntityType,
    MissingField,
    OPERATION_CONTRACTS,
    PlanOperation,
    RequestPlan,
    RequestedField,
    TicketLookupParams,
    UnsupportedReason,
)
from app.services import chat_selection, chat_tools, confirmations as confirmations_service, ownership, tickets
from app.services.ai_context import AICapability, AIContext, AIExecutionMode
from app.services.chat_intent import social_reply
from app.services.conversation_memory import MemoryKey


type ResolutionStatus = Literal[
    "resolved",
    "prepare_confirmation",
    "clarify",
    "unsupported",
    "resource_unavailable",
    "invalid_parameters",
    "denied",
    "unavailable",
]

type ToolArguments = (
    schema.ProductSearch
    | schema.OrderList
    | schema.OrderLookup
    | schema.TicketList
    | schema.TicketLookup
)

_DB_ERRORS = (Error, PoolClosed, PoolTimeout, TooManyRequests, TimeoutError)
_CURRENCY_PREFIX = r"(?:[₹$€£¥]\s*|rs\.?\s*|inr\s+|usd\s+|eur\s+|gbp\s+)"
_CURRENCY_SUFFIX = r"(?:\s*(?:rs\.?|inr|usd|eur|gbp|rupees?|dollars?|euros?|pounds?))"
_AMOUNT_BODY = r"([0-9]{1,3}(?:,[0-9]{2,3})+|[0-9]{1,10})(?:\.([0-9]{1,2}))?"
_PRICE_VALUE = rf"(?:{_CURRENCY_PREFIX}?{_AMOUNT_BODY}{_CURRENCY_SUFFIX}?)"
_CURRENCY_ATTACHED_NUMBER = re.compile(
    rf"(?:{_CURRENCY_PREFIX}{_AMOUNT_BODY})|(?:(?<!\w){_AMOUNT_BODY}{_CURRENCY_SUFFIX})"
)
_NEGATED_PRICE_CUE = re.compile(
    r"\b(?:not|n't|never|no|without|except|excluding|exclude)\s+"
    r"(?:under|below|less th[ae]n|lower th[ae]n|at most|up to|upto|over|above|more th[ae]n|greater th[ae]n|at least|between)\b"
)
_AMBIGUOUS_PRICE_CUE = re.compile(
    rf"(?<!\w)(?:around|about|approx(?:imately)?|roughly|nearly|near|close to)\s+{_CURRENCY_PREFIX}?{_AMOUNT_BODY}"
    rf"|(?<!\w)(?:price|priced|cost)\s+(?:around|about|near)\s+{_AMOUNT_BODY}"
)
_PRICE_RANGE_PATTERNS = (
    re.compile(rf"\bbetween\s+{_PRICE_VALUE}\s+and\s+{_PRICE_VALUE}"),
    re.compile(rf"\bfrom\s+{_PRICE_VALUE}\s+to\s+{_PRICE_VALUE}"),
    re.compile(rf"(?<!\w){_CURRENCY_PREFIX}{_AMOUNT_BODY}{_CURRENCY_SUFFIX}?\s*(?:-|–|—|to)\s*{_PRICE_VALUE}"),
    re.compile(rf"(?<!\w){_AMOUNT_BODY}{_CURRENCY_SUFFIX}\s*(?:-|–|—|to)\s*{_PRICE_VALUE}"),
)
_LOWER_PRICE_STRICT = (
    re.compile(
        rf"(?<!\w)(?:over|more th[ae]n|greater th[ae]n|above|higher th[ae]n|>)\s*{_PRICE_VALUE}"
    ),
)
_LOWER_PRICE_INCLUSIVE = (
    re.compile(
        rf"(?<!\w)(?:at least|minimum|min|starting (?:at|from)|>=)\s*{_PRICE_VALUE}"
    ),
    re.compile(rf"(?<!\w)from\s+{_CURRENCY_PREFIX}{_AMOUNT_BODY}{_CURRENCY_SUFFIX}?"),
    re.compile(rf"(?<!\w){_CURRENCY_PREFIX}{_AMOUNT_BODY}{_CURRENCY_SUFFIX}?\s*(?:\+|and above|or more|and up|or higher)\b"),
)
_LOWER_PRICE_PATTERNS = _LOWER_PRICE_STRICT + _LOWER_PRICE_INCLUSIVE
_UPPER_PRICE_STRICT = (
    re.compile(
        rf"(?<!\w)(?:under|less th[ae]n|lower th[ae]n|below|cheaper th[ae]n|<)\s*{_PRICE_VALUE}"
    ),
)
_UPPER_PRICE_INCLUSIVE = (
    re.compile(
        rf"(?<!\w)(?:at most|maximum|max|up to|upto|within|<=)\s*{_PRICE_VALUE}"
    ),
    re.compile(rf"(?<!\w){_CURRENCY_PREFIX}{_AMOUNT_BODY}{_CURRENCY_SUFFIX}?\s*(?:or less|and below|or under|or lower)\b"),
)
_UPPER_PRICE_PATTERNS = _UPPER_PRICE_STRICT + _UPPER_PRICE_INCLUSIVE
_INR_CURRENCY_CUE = re.compile(r"(?:₹|\binr\b|\brs\.?\b|\brupees?\b)")
_NON_INR_CURRENCY_CUE = re.compile(r"(?:[$€£¥]|\busd\b|\beur\b|\bgbp\b|\bdollars?\b|\beuros?\b|\bpounds?\b)")
_STATUS_NEGATION_PREFIX = re.compile(
    r"(?:(?:\bnot|\b[a-z]+n't|\bnever|\bno|\bnon|\bwithout|\bexcept|\bexcluding|\bexclude|\bother than|\bapart from)"
    r"(?:\s+(?:the|a|an|in|with|status|been|are|is|were|to|be))*|non-)\s*$"
)
_WORD_NUMBERS: dict[str, int] = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
}
_STATUS_ALIASES: dict[str, tuple[str, ...]] = {
    "cancelled": ("cancelled", "canceled"),
    "in_progress": ("in progress", "in_progress", "ongoing"),
    "waiting_customer": ("waiting customer", "waiting_customer", "awaiting customer", "waiting for customer"),
}
_MESSAGE_REQUEST_CUES = (
    "message",
    "messages",
    "reply",
    "replies",
    "conversation",
    "thread",
    "comment",
    "comments",
)
_CATEGORY_STOPWORDS = frozenset({"the", "and", "for", "with", "category", "items", "products"})
REFERENCE_TYPES = {
    "product": "product", "product_list": "product",
    "order": "order", "order_list": "order",
    "ticket": "ticket", "ticket_list": "ticket",
}
_EXPLICIT_TYPES = {
    "order": re.compile(r"\b(?:my|the|this|that) (?:\w+ )?order\b|\border (?:status|total|details?)\b"),
    "ticket": re.compile(r"\b(?:my|the|this|that) (?:\w+ )?(?:ticket|support request)\b|\bticket (?:status|details?)\b"),
    "product": re.compile(r"\b(?:this|that|selected) (?:product|item)\b|\bproduct (?:price|stock|availability)\b"),
}
_EXPLICIT_ID_TYPE = re.compile(
    rf"\b(?P<kind>order|ticket|product|support request)\s+(?:id\s*:?\s*|#\s*)?{schema.UUID_PATTERN}\b"
)
_LABELED_ID = re.compile(r"\b(?:order|ticket|product|support request)\s+id(?:\s*:\s*|\s+)[\w-]+")


@dataclass(frozen=True, slots=True)
class ProductSearchFlags:
    """Authoritative search hints derived from grounded context, never raw planner claims."""

    product_id: UUID | None = None
    exact_sku: bool = False
    prefer_sku: bool = False


@dataclass(frozen=True, slots=True)
class ResolvedToolExecution:
    """Execution-ready, strictly typed arguments for ``chat_tools``."""

    tool: chat_tools.Tool
    arguments: ToolArguments
    capability: AICapability
    resolved_entity_id: UUID | None = None
    search_flags: ProductSearchFlags | None = None
    requested_fields: tuple[RequestedField, ...] = ()
    kind: Literal["tool"] = "tool"


@dataclass(frozen=True, slots=True)
class ResolvedRagExecution:
    """Execution-ready parameters for public knowledge / product RAG."""

    query: str
    capability: AICapability = AICapability.READ_PUBLIC_KNOWLEDGE
    product_id: UUID | None = None
    requested_fields: tuple[RequestedField, ...] = ()
    kind: Literal["rag"] = "rag"


@dataclass(frozen=True, slots=True)
class ResolvedChitchatExecution:
    """Execution-ready social reply disposition."""

    reply_kind: Literal["greeting", "thanks", "chitchat"]
    kind: Literal["chitchat"] = "chitchat"


@dataclass(frozen=True, slots=True)
class ResolvedConfirmationProposal:
    """Execution-ready confirmation proposal for ``prepare_confirmation``."""

    operation_type: str
    target_resource_id: UUID | None
    parameters: dict[str, Any]
    summary: str
    display_details: dict[str, Any] | None = None
    kind: Literal["confirmation_proposal"] = "confirmation_proposal"


type ResolvedExecution = (
    ResolvedToolExecution
    | ResolvedRagExecution
    | ResolvedChitchatExecution
    | ResolvedConfirmationProposal
)


@dataclass(frozen=True, slots=True)
class PlanResolutionContext:
    """Authoritative, server-side context supplied alongside ``AIContext``."""

    question: str
    cutoff: MemoryKey | None = None
    selected_product_id: UUID | None = None
    selected_order_id: UUID | None = None
    active_product_id: UUID | None = None
    active_order_id: UUID | None = None
    active_ticket_id: UUID | None = None
    previous_reference: tuple[str, tuple[UUID | None, ...]] | None = None
    verified_product_ids: frozenset[UUID] = frozenset()
    verified_order_ids: frozenset[UUID] = frozenset()
    verified_ticket_ids: frozenset[UUID] = frozenset()
    active_topic: str | None = None
    stale_active_types: frozenset[str] = frozenset()
    prior_reference_loaded: bool = False
    selected_product_unavailable: bool = False
    selected_order_unavailable: bool = False


@dataclass(frozen=True, slots=True)
class PlanResolutionResult:
    """Typed outcome of deterministic plan validation and resolution."""

    status: ResolutionStatus
    operation: PlanOperation
    execution: ResolvedExecution | None = None
    clarification_reason: AmbiguityReason | None = None
    missing_fields: tuple[MissingField, ...] = ()
    unsupported_reason: UnsupportedReason | None = None
    message: str | None = None

    def __post_init__(self) -> None:
        if self.status in ("resolved", "prepare_confirmation") and self.execution is None:
            raise ValueError("Resolved outcome requires execution payload")
        if self.status not in ("resolved", "prepare_confirmation") and self.execution is not None:
            raise ValueError("Non-resolved outcome cannot carry execution payload")


def _missing_field_for(entity_type: EntityType) -> MissingField:
    return {
        "product": "product_target",
        "order": "order_id",
        "ticket": "ticket_id",
    }.get(entity_type, "order_id")


def _ambiguity_for(entity_type: EntityType) -> AmbiguityReason:
    return {
        "product": "multiple_products",
        "order": "multiple_orders",
        "ticket": "multiple_tickets",
    }.get(entity_type, "unclear_reference")


def _clarify(
    operation: PlanOperation,
    *,
    reason: AmbiguityReason | None = None,
    missing: tuple[MissingField, ...] = (),
    message: str | None = None,
) -> PlanResolutionResult:
    return PlanResolutionResult(
        status="clarify",
        operation=operation,
        clarification_reason=reason,
        missing_fields=missing,
        message=message,
    )


def _unsupported(
    operation: PlanOperation,
    *,
    reason: UnsupportedReason = "mutation_not_enabled",
    message: str | None = None,
) -> PlanResolutionResult:
    return PlanResolutionResult(
        status="unsupported",
        operation=operation,
        unsupported_reason=reason,
        message=message or chat_tools._FAILURE_TEXT["unsupported"],
    )


def _invalid(operation: PlanOperation, message: str | None = None) -> PlanResolutionResult:
    return PlanResolutionResult(
        status="invalid_parameters",
        operation=operation,
        message=message or chat_tools._FAILURE_TEXT["invalid_input"],
    )


def _unavailable_resource(operation: PlanOperation, message: str | None = None) -> PlanResolutionResult:
    return PlanResolutionResult(
        status="resource_unavailable",
        operation=operation,
        message=message or chat_tools.RESOURCE_UNAVAILABLE,
    )


def _denied(operation: PlanOperation) -> PlanResolutionResult:
    return PlanResolutionResult(
        status="denied",
        operation=operation,
        message=chat_tools.RESOURCE_UNAVAILABLE,
    )


def _parse_decimal(whole: str | None, frac: str | None) -> Decimal | None:
    if not whole:
        return None
    text = f"{whole.replace(',', '')}.{frac}" if frac is not None else whole.replace(",", "")
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _extract_price_bounds_with_ops(
    text_norm: str,
) -> tuple[dict[Decimal, Literal["gt", "gte"]], dict[Decimal, Literal["lt", "lte"]], bool, str]:
    if _NEGATED_PRICE_CUE.search(text_norm) or _AMBIGUOUS_PRICE_CUE.search(text_norm):
        return {}, {}, True, text_norm
    if _INR_CURRENCY_CUE.search(text_norm) and _NON_INR_CURRENCY_CUE.search(text_norm):
        return {}, {}, True, text_norm

    lower_bounds: dict[Decimal, Literal["gt", "gte"]] = {}
    upper_bounds: dict[Decimal, Literal["lt", "lte"]] = {}
    unrepresentable = False
    remaining = text_norm

    def _blank(text: str, spans: list[tuple[int, int]]) -> str:
        for start, end in reversed(spans):
            text = text[:start] + (" " * (end - start)) + text[end:]
        return text

    for pattern in _PRICE_RANGE_PATTERNS:
        spans: list[tuple[int, int]] = []
        for match in pattern.finditer(remaining):
            low = _parse_decimal(match.group(1), match.group(2))
            high = _parse_decimal(match.group(3), match.group(4))
            if low is not None and high is not None:
                if low > high:
                    unrepresentable = True
                else:
                    lower_bounds[low] = "gte"
                    upper_bounds[high] = "lte"
                spans.append(match.span())
        remaining = _blank(remaining, spans)

    for op, patterns in (("gt", _LOWER_PRICE_STRICT), ("gte", _LOWER_PRICE_INCLUSIVE)):
        for pattern in patterns:
            spans = []
            for match in pattern.finditer(remaining):
                val = _parse_decimal(match.group(1), match.group(2))
                if val is not None:
                    lower_bounds[val] = op
                    spans.append(match.span())
            remaining = _blank(remaining, spans)

    for op, patterns in (("lt", _UPPER_PRICE_STRICT), ("lte", _UPPER_PRICE_INCLUSIVE)):
        for pattern in patterns:
            spans = []
            for match in pattern.finditer(remaining):
                val = _parse_decimal(match.group(1), match.group(2))
                if val is not None:
                    upper_bounds[val] = op
                    spans.append(match.span())
            remaining = _blank(remaining, spans)

    if lower_bounds and upper_bounds and max(lower_bounds) > min(upper_bounds):
        unrepresentable = True

    return lower_bounds, upper_bounds, unrepresentable, remaining


def _extract_price_bounds(text_norm: str) -> tuple[set[Decimal], set[Decimal], bool]:
    lower_bounds, upper_bounds, unrepresentable, _ = _extract_price_bounds_with_ops(text_norm)
    return set(lower_bounds), set(upper_bounds), unrepresentable


def _has_integer_cue(text_norm: str, value: int) -> bool:
    non_currency = _CURRENCY_ATTACHED_NUMBER.sub(" ", text_norm)
    if re.search(rf"(?<!\w){value}(?!\w)", non_currency):
        return True
    return any(word == name and num == value for name, num in _WORD_NUMBERS.items() for word in non_currency.split())


def _token_grounded(token: str, text_norm: str) -> bool:
    clean = token.casefold().strip(".,;:!?\"'()[]{}")
    if not clean:
        return True
    if clean in text_norm:
        return True
    # Allow simple singular/plural or hyphen/space normalization.
    variants = {clean.replace("-", " "), clean.replace("-", "")}
    if clean.endswith("s") and len(clean) > 3:
        variants.add(clean[:-1])
    else:
        variants.add(f"{clean}s")
    if clean.endswith("es") and len(clean) > 4:
        variants.add(clean[:-2])
    return any(v in text_norm or v in text_norm.replace("-", " ") for v in variants)


def _validate_page_grounding(params: schema.Page, text_norm: str, *, allow_single_target_limit: bool) -> bool:
    defaults = schema.Page()
    if "limit" in params.model_fields_set and params.limit != defaults.limit:
        if not (allow_single_target_limit and params.limit == 1) and not _has_integer_cue(text_norm, params.limit):
            return False
    if "offset" in params.model_fields_set and params.offset != defaults.offset:
        if not _has_integer_cue(text_norm, params.offset):
            return False
    return True


def _status_mentions(text_norm: str, statuses: tuple[str, ...]) -> tuple[set[str], set[str]]:
    positive: set[str] = set()
    negated: set[str] = set()
    for status in statuses:
        candidates = _STATUS_ALIASES.get(status, (status.replace("_", " "), status))
        for candidate in candidates:
            for match in re.finditer(rf"(?<!\w){re.escape(candidate)}(?!\w)", text_norm):
                prefix = text_norm[max(0, match.start() - 40):match.start()]
                if _STATUS_NEGATION_PREFIX.search(prefix):
                    negated.add(status)
                else:
                    positive.add(status)
    return positive, negated


def _validate_status_grounding(
    status: str | None,
    text_norm: str,
    *,
    allowed_statuses: tuple[str, ...],
) -> bool:
    positive, negated = _status_mentions(text_norm, allowed_statuses)
    if negated:
        return False
    if status is None:
        return len(positive) <= 1
    return status in positive


_MONTH_NAMES: dict[int, tuple[str, ...]] = {
    1: ("january", "jan"), 2: ("february", "feb"), 3: ("march", "mar"), 4: ("april", "apr"),
    5: ("may",), 6: ("june", "jun"), 7: ("july", "jul"), 8: ("august", "aug"),
    9: ("september", "sep", "sept"), 10: ("october", "oct"), 11: ("november", "nov"), 12: ("december", "dec"),
}


def _validate_date_grounding(iso_date: str, text_norm: str) -> bool:
    try:
        parsed = date.fromisoformat(iso_date)
    except ValueError:
        return False
    if iso_date in text_norm or iso_date.replace("-", "/") in text_norm:
        return True
    months = "|".join(_MONTH_NAMES[parsed.month])
    day = parsed.day
    year = parsed.year
    if re.search(rf"\b(?:{months})\s+0?{day}(?:st|nd|rd|th)?,?\s+{year}\b", text_norm):
        return True
    if re.search(rf"\b0?{day}(?:st|nd|rd|th)?\s+(?:{months}),?\s+{year}\b", text_norm):
        return True
    today_utc = datetime.now(timezone.utc).date()
    if parsed == today_utc and re.search(r"\btoday\b", text_norm):
        return True
    if parsed == today_utc - timedelta(days=1) and re.search(r"\byesterday\b", text_norm):
        return True
    return False


def _validate_date_range_grounding(date_from: str | None, date_to: str | None, text_norm: str) -> bool:
    if date_from is not None and not _validate_date_grounding(date_from, text_norm):
        return False
    if date_to is not None and not _validate_date_grounding(date_to, text_norm):
        return False
    return True


def _validate_amount_grounding(amount: str, text_norm: str) -> bool:
    try:
        target = Decimal(amount).quantize(Decimal("0.01"))
    except InvalidOperation:
        return False
    for match in re.finditer(_AMOUNT_BODY, text_norm):
        raw_num = match.group(1).replace(",", "")
        if match.group(2):
            raw_num = f"{raw_num}.{match.group(2)}"
        try:
            if Decimal(raw_num).quantize(Decimal("0.01")) == target:
                return True
        except InvalidOperation:
            continue
    return False


def _validate_currency_grounding(currency: str | None, text_norm: str) -> bool:
    if currency is None:
        return True
    if currency == "INR":
        return bool(re.search(r"(?:₹|\binr\b|\brs\.?\b|\brupees?\b)", text_norm))
    if currency == "USD":
        return bool(re.search(r"(?:\$|\busd\b|\bdollars?\b)", text_norm))
    return False


def _validate_product_search_grounding(
    params: schema.ProductSearch,
    *,
    question: str,
    text_norm: str,
    targeted_product: bool,
) -> tuple[bool, ProductSearchFlags]:
    if not _validate_page_grounding(params, text_norm, allow_single_target_limit=targeted_product):
        return False, ProductSearchFlags()

    lower_bounds, upper_bounds, unrepresentable = _extract_price_bounds(text_norm)
    if unrepresentable:
        return False, ProductSearchFlags()
    if params.min_price is not None:
        if Decimal(params.min_price.amount) not in lower_bounds:
            return False, ProductSearchFlags()
    if params.max_price is not None:
        if Decimal(params.max_price.amount) not in upper_bounds:
            return False, ProductSearchFlags()

    if params.category is not None:
        cat_tokens = [t for t in re.split(r"[\s/_-]+", params.category.casefold()) if t and t not in _CATEGORY_STOPWORDS]
        if not cat_tokens or not any(_token_grounded(tok, text_norm) for tok in cat_tokens):
            return False, ProductSearchFlags()

    explicit_sku = chat_selection.explicit_product_sku(text_norm)
    exact_sku = False
    if params.query is not None:
        if explicit_sku is not None and params.query.casefold() == explicit_sku:
            exact_sku = True
        else:
            query_tokens = [t for t in params.query.split() if len(t) >= 2]
            if not query_tokens or not all(_token_grounded(tok, text_norm) for tok in query_tokens):
                return False, ProductSearchFlags()

    prefer_sku = bool(
        chat_selection.PRODUCT_ATTRIBUTE.search(text_norm)
        and not chat_selection.PRODUCT_POLICY_SUBJECT.search(text_norm)
    )
    return True, ProductSearchFlags(exact_sku=exact_sku, prefer_sku=prefer_sku)


async def _load_previous_reference(
    cursor: AsyncCursor | None,
    context: AIContext,
    res_ctx: PlanResolutionContext,
) -> tuple[str, tuple[UUID | None, ...]] | None:
    if res_ctx.previous_reference is not None:
        kind, ids = res_ctx.previous_reference
        return kind, tuple(ids)
    if res_ctx.prior_reference_loaded or cursor is None or context.conversation_id is None or res_ctx.cutoff is None:
        return None
    scope = {"customer": context.customer_id, "conversation": context.conversation_id}
    row = await conversation_memory.previous_business_reference(cursor, scope, res_ctx.cutoff)
    if row is None or not row[0] or not row[1]:
        return None
    return row[0], tuple(row[1])


def _is_id_grounded(
    entity_type: EntityType,
    entity_id: UUID,
    res_ctx: PlanResolutionContext,
    prev_ref: tuple[str, tuple[UUID | None, ...]] | None,
) -> bool:
    if schema.contains_uuid(res_ctx.question, str(entity_id)):
        return True
    if entity_type == "product":
        if entity_id in (res_ctx.selected_product_id, res_ctx.active_product_id) or entity_id in res_ctx.verified_product_ids:
            return True
        return prev_ref is not None and prev_ref[0] in ("product", "product_list") and entity_id in prev_ref[1]
    if entity_type == "order":
        if entity_id in (res_ctx.selected_order_id, res_ctx.active_order_id) or entity_id in res_ctx.verified_order_ids:
            return True
        return prev_ref is not None and prev_ref[0] in ("order", "order_list") and entity_id in prev_ref[1]
    if entity_type == "ticket":
        if entity_id == res_ctx.active_ticket_id or entity_id in res_ctx.verified_ticket_ids:
            return True
        return prev_ref is not None and prev_ref[0] in ("ticket", "ticket_list") and entity_id in prev_ref[1]
    return False


async def _verify_entity_access(
    cursor: AsyncCursor,
    *,
    context: AIContext,
    entity_type: EntityType,
    entity_id: UUID,
    operation: PlanOperation,
) -> PlanResolutionResult | None:
    """Re-verify DB existence and customer ownership; returns failure result or None on success."""
    if entity_type == "product":
        row = await products.get_product_by_id(cursor, product_id=entity_id)
        return None if row is not None else _unavailable_resource(operation)
    if entity_type == "order":
        await ownership.assert_can_access_order(
            cursor, user_id=context.customer_id, order_id=entity_id, customer_view=True,
        )
        return None
    if entity_type == "ticket":
        await tickets.get_ticket(
            cursor, user_id=context.customer_id, ticket_id=entity_id, customer_view=True, summary_only=True,
        )
        return None
    return _invalid(operation)


async def _resolve_entity_target(
    cursor: AsyncCursor,
    *,
    context: AIContext,
    plan: RequestPlan,
    res_ctx: PlanResolutionContext,
    prev_ref: tuple[str, tuple[UUID | None, ...]] | None,
) -> tuple[UUID | None, PlanResolutionResult | None]:
    """Resolve non-'none' entity selector into a verified, owned UUID or failure result."""
    entity = plan.entity
    op = plan.operation
    entity_type = "product" if op == "search_products" else entity.type
    text = chat_selection.normalized_request(res_ctx.question)
    explicit_ids = re.findall(rf"(?<![\w-]){schema.UUID_PATTERN}(?![\w-])", res_ctx.question)
    explicit_types = {kind for kind, pattern in _EXPLICIT_TYPES.items() if pattern.search(text)}
    if match := _EXPLICIT_ID_TYPE.search(text):
        explicit_types.add("ticket" if match["kind"] == "support request" else match["kind"])
    if explicit_ids:
        if explicit_types and explicit_types != {entity_type}:
            return None, _clarify(op, reason="unclear_reference")
        target = UUID(explicit_ids[0])
        err = await _verify_entity_access(
            cursor, context=context, entity_type=entity_type, entity_id=target, operation=op,
        )
        return (None, err) if err is not None else (target, None)
    if _LABELED_ID.search(text):
        return None, _invalid(op)
    if explicit_types and explicit_types != {entity_type}:
        return None, _clarify(op, reason="unclear_reference")

    if entity_type == "order" and res_ctx.selected_order_unavailable and not explicit_ids:
        return None, _unavailable_resource(op)

    if entity.selector == "filter":
        if entity.type != "order":
            return None, _invalid(op)
        if entity.order_date is not None and not _validate_date_grounding(entity.order_date, text):
            return None, _invalid(op)
        if entity.order_status is not None and not _validate_status_grounding(
            entity.order_status, text, allowed_statuses=schema.OrderStatus.__args__,
        ):
            return None, _invalid(op)
        if entity.order_total is not None and not _validate_amount_grounding(entity.order_total, text):
            return None, _invalid(op)
        if not _validate_currency_grounding(entity.order_currency, text):
            return None, _invalid(op)
        await ownership.commerce_owner(cursor, user_id=context.customer_id, customer_view=True)
        use_list_scope = (
            prev_ref is not None
            and prev_ref[0] in ("order", "order_list")
            and re.search(r"\b(?:from|in|on)\s+(?:this|the|that)\s+list\b|\bthese\s+orders\b", text) is not None
        )
        candidate_ids = tuple(uid for uid in prev_ref[1] if uid is not None) if use_list_scope and prev_ref else None
        matches = await order_rows.find_orders_by_attributes(
            cursor,
            customer_id=context.customer_id,
            status=entity.order_status,
            order_date=entity.order_date,
            total=entity.order_total,
            currency=entity.order_currency,
            candidate_ids=candidate_ids,
            limit=5,
        )
        if not matches:
            return None, PlanResolutionResult(
                status="resource_unavailable",
                operation=op,
                message="No matching order was found for those details.",
            )
        if len(matches) > 1:
            summary = "; ".join(
                f"{idx}. {m['status'].replace('_', ' ')} order placed {m['created_at'].date().isoformat()} "
                f"(total: {chat_tools.money(Decimal(m['total']), str(m.get('currency') or 'INR'))})"
                for idx, m in enumerate(matches[:3], 1)
            )
            return None, _clarify(
                op,
                reason="multiple_orders",
                missing=("order_id",),
                message=f"Multiple orders match those details: {summary}. Please specify which order you mean.",
            )
        return matches[0]["id"], None

    position = chat_selection.result_position(text)
    if entity.position is not None and entity.position != position:
        return None, _clarify(op, reason="unclear_reference", missing=(_missing_field_for(entity.type),))

    if entity.selector == "id" and not res_ctx.prior_reference_loaded and position is None:
        assert entity.id is not None
        entity_uuid = UUID(entity.id)
        if not _is_id_grounded(entity.type, entity_uuid, res_ctx, prev_ref):
            return None, _invalid(op)
        err = await _verify_entity_access(
            cursor, context=context, entity_type=entity.type, entity_id=entity_uuid, operation=op,
        )
        return (None, err) if err is not None else (entity_uuid, None)

    if entity.selector == "latest" and position is None:
        await ownership.commerce_owner(cursor, user_id=context.customer_id, customer_view=True)
        if entity.type == "order":
            rows = await order_rows.list_customer_page(
                cursor, customer_id=context.customer_id, status=None, limit=1, offset=0,
            )
        elif entity.type == "ticket":
            rows = await ticket_rows.list_customer_page(
                cursor, customer_id=context.customer_id, status=None, limit=1, offset=0,
            )
        else:
            return None, _invalid(op)
        if not rows:
            return None, _unavailable_resource(op, chat_tools._FAILURE_TEXT["empty"])
        return rows[0]["id"], None

    if entity.selector == "sole_open" and position is None:
        await ownership.commerce_owner(cursor, user_id=context.customer_id, customer_view=True)
        rows = await ticket_rows.list_customer_page(
            cursor, customer_id=context.customer_id, status="open", limit=2, offset=0,
        )
        if not rows:
            return None, _unavailable_resource(op, chat_tools._FAILURE_TEXT["empty"])
        if len(rows) > 1:
            return None, _clarify(
                op,
                reason="multiple_tickets",
                missing=("ticket_id",),
                message=chat_tools._FAILURE_TEXT["ambiguous"],
            )
        return rows[0]["id"], None

    if position is not None or entity.selector in {"active", "reference", "id"}:
        if entity.selector == "id" and not _is_id_grounded(entity.type, UUID(entity.id), res_ctx, prev_ref):
            return None, _invalid(op)
        target_id, err = _contextual_target(entity_type, op, text, res_ctx, prev_ref)
        if err is not None:
            if (
                entity_type == "order"
                and err.status == "clarify"
                and err.clarification_reason == "multiple_orders"
                and prev_ref is not None
                and prev_ref[0] in ("order", "order_list")
                and len(prev_ref[1]) > 1
                and position is None
            ):
                positive_statuses, negated_statuses = _status_mentions(text, schema.OrderStatus.__args__)
                if len(positive_statuses) == 1 and not negated_statuses:
                    mentioned_status = next(iter(positive_statuses))
                    candidate_ids = tuple(uid for uid in prev_ref[1] if uid is not None)
                    if candidate_ids:
                        await ownership.commerce_owner(cursor, user_id=context.customer_id, customer_view=True)
                        matches = await order_rows.find_orders_by_attributes(
                            cursor,
                            customer_id=context.customer_id,
                            status=mentioned_status,
                            candidate_ids=candidate_ids,
                            limit=3,
                        )
                        if len(matches) == 1:
                            target_id, err = matches[0]["id"], None
                        elif len(matches) > 1:
                            return None, _clarify(
                                op,
                                reason="multiple_orders",
                                missing=("order_id",),
                                message=(
                                    f"Multiple orders in the list have status '{mentioned_status.replace('_', ' ')}'. "
                                    "Please specify which one (for example, Order 1 or Order 2)."
                                ),
                            )
                        else:
                            return None, PlanResolutionResult(
                                status="resource_unavailable",
                                operation=op,
                                message=f"None of the displayed orders have status '{mentioned_status.replace('_', ' ')}'.",
                            )
            if err is not None:
                return None, err
        assert target_id is not None
        if entity.selector == "id" and UUID(entity.id) != target_id:
            return None, _clarify(op, reason="unclear_reference")
        err = await _verify_entity_access(
            cursor, context=context, entity_type=entity_type, entity_id=target_id, operation=op,
        )
        return (None, err) if err is not None else (target_id, None)

    return None, _invalid(op)


def _contextual_target(entity_type, op, text, context, previous):
    missing = (_missing_field_for(entity_type),)

    def clarify(reason="unclear_reference"):
        return None, _clarify(op, reason=reason, missing=missing, message=(
            chat_selection.PRODUCT_CLARIFICATION if entity_type == "product" else chat_tools._FAILURE_TEXT["ambiguous"]
        ))

    previous_type = REFERENCE_TYPES.get(previous[0]) if previous else None
    position = chat_selection.result_position(text)
    explicit_types = {kind for kind, pattern in _EXPLICIT_TYPES.items() if pattern.search(text)}
    if explicit_types and explicit_types != {entity_type}:
        return clarify()
    if position is not None:
        if previous_type != entity_type or not 1 <= position <= len(previous[1]):
            return clarify()
        target = previous[1][position - 1]
        return (target, None) if target else (None, _unavailable_resource(op))
    if chat_selection.is_last_in_list(text) and previous_type == entity_type and previous and previous[1]:
        target = previous[1][-1]
        return (target, None) if target else (None, _unavailable_resource(op))

    if entity_type == "product" and context.selected_product_id is not None:
        return context.selected_product_id, None
    if entity_type == "product" and context.selected_product_unavailable:
        return None, _unavailable_resource(op)
    if entity_type == "order" and context.selected_order_id is not None:
        return context.selected_order_id, None
    if entity_type == "order" and context.selected_order_unavailable:
        return None, _unavailable_resource(op)
    if not explicit_types:
        # A UI selection is the current referent for an unqualified request;
        # otherwise an established topic constrains the proposed entity type.
        topic = (
            "product" if context.selected_product_id is not None
            else "order" if context.selected_order_id is not None
            else context.active_topic
        )
        if topic is not None and topic != entity_type:
            return clarify()

    active = {
        "product": context.active_product_id, "order": context.active_order_id, "ticket": context.active_ticket_id,
    }
    recent = {
        "product": context.verified_product_ids, "order": context.verified_order_ids, "ticket": context.verified_ticket_ids,
    }
    if not explicit_types and context.active_topic is None and previous_type is None:
        candidates = {kind for kind, target in active.items() if target or recent[kind]}
        if candidates - {entity_type}:
            return clarify()
    if entity_type in context.stale_active_types:
        return None, _unavailable_resource(op)
    if active[entity_type] is not None:
        return active[entity_type], None
    if previous_type == entity_type:
        if len(previous[1]) != 1 or (previous[0].endswith("_list") and context.active_topic == entity_type):
            return clarify(_ambiguity_for(entity_type))
        target = previous[1][0]
        return (target, None) if target else (None, _unavailable_resource(op))
    if previous_type is not None:
        return clarify()
    if len(recent[entity_type]) == 1:
        return next(iter(recent[entity_type])), None
    return clarify(_ambiguity_for(entity_type) if recent[entity_type] else "unclear_reference")


async def _resolve_confirmation_proposal(
    cursor: AsyncCursor,
    *,
    op: PlanOperation,
    plan: RequestPlan,
    context: AIContext,
    resolution_context: PlanResolutionContext,
) -> PlanResolutionResult:
    """Resolve and validate a confirmation-gated mutation proposal without executing it."""
    confirmation_op = "create_order" if op == "prepare_order" else op
    required_cap = {
        "cancel_order": AICapability.READ_ORDER,
        "initiate_return": AICapability.READ_ORDER,
        "create_ticket": AICapability.CREATE_TICKET,
        "create_order": AICapability.SEARCH_PRODUCTS,
    }.get(confirmation_op)
    if required_cap is None or not context.has_capability(required_cap):
        return _denied(op)

    try:
        resolved_id: UUID | None = None
        target_resource_id: UUID | None = None
        display_details: dict[str, Any] | None = None

        if confirmation_op in ("cancel_order", "initiate_return"):
            prev_ref = await _load_previous_reference(cursor, context, resolution_context)
            resolved_id, err = await _resolve_entity_target(
                cursor, context=context, plan=plan, res_ctx=resolution_context, prev_ref=prev_ref,
            )
            if err is not None:
                return err
            if resolved_id is None:
                return _clarify(op, reason="unclear_reference", missing=("order_id",))
            target_resource_id = resolved_id
            if confirmation_op == "cancel_order":
                order_state = await confirmations_repository.get_authoritative_order_state(
                    cursor,
                    actor_id=context.customer_id,
                    order_id=resolved_id,
                    for_update=False,
                )
                if order_state is None:
                    return _unavailable_resource(op)
                order_status = str(order_state["status"])
                if order_status not in ("pending", "confirmed"):
                    extra = (
                        " Since this order has been delivered, you may request a return instead if it is eligible under the return policy."
                        if order_status == "delivered"
                        else ""
                    )
                    return PlanResolutionResult(
                        status="resource_unavailable",
                        operation=op,
                        message=f"Order {resolved_id} cannot be cancelled because its status is '{order_status}'.{extra}",
                    )
                if order_status == "pending" and order_state.get("latest_payment_status") == "succeeded":
                    return PlanResolutionResult(
                        status="resource_unavailable",
                        operation=op,
                        message=f"Order {resolved_id} has conflicting payment state and cannot be cancelled automatically.",
                    )
                reason = getattr(plan.parameters, "reason", None)
                total = Decimal(order_state["total"]).quantize(Decimal("0.01"))
                currency = str(order_state.get("currency") or "INR")
                auto_limit = Decimal("500.00") if currency == "INR" else Decimal("50.00")
                is_paid = order_status == "confirmed"
                requires_admin_approval = is_paid and (total > auto_limit)
                raw_params: dict[str, Any] = {"order_id": str(resolved_id), "reason": reason}
                display_details = {
                    "order_id": str(resolved_id),
                    "order_status": order_status,
                    "total": str(total),
                    "currency": currency,
                    "is_paid": is_paid,
                    "auto_approval_limit": str(auto_limit),
                    "requires_admin_approval": requires_admin_approval,
                    "reason": reason,
                }
            else:
                reason = getattr(plan.parameters, "reason", None)
                if not isinstance(reason, str) or not reason.strip():
                    return _clarify(
                        op,
                        reason="unclear_intent",
                        missing=("return_reason",),
                        message="Please tell me the reason for your return.",
                    )
                elig = await returns_repository.preview_order_return_eligibility(
                    cursor,
                    actor_id=context.customer_id,
                    order_id=resolved_id,
                )
                if not elig["eligible"]:
                    code = elig["reason_code"]
                    if code == "ineligible_status":
                        msg = f"Order {resolved_id} cannot be returned because its status is '{elig['order_status']}'."
                    elif code == "active_return_exists":
                        msg = f"A return request already exists for order {resolved_id}."
                    elif code == "refund_decision_exists":
                        msg = f"A refund decision already exists for order {resolved_id}."
                    elif code == "return_window_expired":
                        msg = f"The {elig['window_days']}-day return window for order {resolved_id} has expired."
                    elif code == "missing_delivery_evidence":
                        msg = f"Delivery evidence for order {resolved_id} could not be verified."
                    elif code == "final_sale":
                        msg = f"Order {resolved_id} contains final sale items that cannot be returned."
                    else:
                        msg = f"Order {resolved_id} is not eligible for a return."
                    return PlanResolutionResult(
                        status="resource_unavailable",
                        operation=op,
                        message=msg,
                    )
                total = Decimal(elig["total"]).quantize(Decimal("0.01"))
                currency = str(elig.get("currency") or "INR")
                auto_limit = (
                    Decimal(elig["auto_approval_limit"]).quantize(Decimal("0.01"))
                    if elig.get("auto_approval_limit") is not None
                    else None
                )
                raw_params = {"order_id": str(resolved_id), "reason": reason.strip()}
                display_details = {
                    "order_id": str(resolved_id),
                    "order_status": str(elig["order_status"]),
                    "total": str(total),
                    "currency": currency,
                    "window_days": elig.get("window_days"),
                    "return_deadline_date": str(elig["return_deadline_date"]) if elig.get("return_deadline_date") else None,
                    "auto_approval_limit": str(auto_limit) if auto_limit is not None else None,
                    "requires_admin_approval": bool(elig.get("requires_admin_approval")),
                    "reason": reason.strip(),
                }
        elif confirmation_op == "create_ticket":
            order_id: UUID | None = None
            if plan.entity.type == "order" and plan.entity.selector != "none":
                prev_ref = await _load_previous_reference(cursor, context, resolution_context)
                resolved_id, err = await _resolve_entity_target(
                    cursor, context=context, plan=plan, res_ctx=resolution_context, prev_ref=prev_ref,
                )
                if err is not None:
                    return err
                if resolved_id is None:
                    return _clarify(op, reason="unclear_reference", missing=("order_id",))
                order_id = resolved_id
            subject = getattr(plan.parameters, "subject", None)
            description = getattr(plan.parameters, "description", None)
            if not isinstance(subject, str) or len(subject.strip()) < 3:
                return _clarify(
                    op,
                    reason="unclear_intent",
                    missing=("ticket_subject",),
                    message="Please describe the issue you'd like me to open a support ticket for.",
                )
            clean_subject = subject.strip()
            clean_body = description.strip() if isinstance(description, str) and description.strip() else clean_subject
            raw_params = {
                "subject": clean_subject,
                "body": clean_body,
                "order_id": str(order_id) if order_id is not None else None,
            }
            existing_ticket = await tickets.find_matching_open_ticket(
                cursor,
                customer_id=context.customer_id,
                order_id=order_id,
                subject=clean_subject,
                body=clean_body,
                lock=False,
            )
            if existing_ticket is not None:
                order_note = f" for order {existing_ticket['order_id']}" if existing_ticket.get("order_id") else ""
                return PlanResolutionResult(
                    status="resource_unavailable",
                    operation=op,
                    message=(
                        f"An open support ticket already exists{order_note} for this issue "
                        f"(Ticket ID: {existing_ticket['id']}, subject: {existing_ticket['subject']}, "
                        f"status: {existing_ticket['status']}). View it at /tickets/{existing_ticket['id']}."
                    ),
                )
            display_details = {
                "subject": clean_subject,
                "description": clean_body,
                "order_id": str(order_id) if order_id is not None else None,
                "priority": "medium",
                "assigned_to_type": "ai",
            }
        elif confirmation_op == "create_order":
            prev_ref = await _load_previous_reference(cursor, context, resolution_context)
            resolved_id, err = await _resolve_entity_target(
                cursor, context=context, plan=plan, res_ctx=resolution_context, prev_ref=prev_ref,
            )
            if err is not None:
                return err
            if resolved_id is None:
                return _clarify(
                    op,
                    reason="unclear_reference",
                    missing=("product_target",),
                    message=chat_selection.PRODUCT_CLARIFICATION,
                )
            quantity = int(getattr(plan.parameters, "quantity", 1))
            if quantity < 1 or quantity > 100:
                return _invalid(op)
            product = await products.get_product_by_id(cursor, product_id=resolved_id)
            if product is None:
                return _unavailable_resource(op)
            stock = int(product["stock"])
            if stock <= 0:
                return PlanResolutionResult(
                    status="resource_unavailable",
                    operation=op,
                    message=f"{product['name']} is currently out of stock.",
                )
            if stock < quantity:
                return PlanResolutionResult(
                    status="resource_unavailable",
                    operation=op,
                    message=f"Insufficient stock for {product['name']}. Available: {stock}.",
                )
            unit_price = Decimal(product["price"]).quantize(Decimal("0.01"))
            currency = str(product.get("currency") or "INR")
            total = (unit_price * quantity).quantize(Decimal("0.01"))
            raw_params = {"items": [{"product_id": str(resolved_id), "quantity": quantity}]}
            display_details = {
                "product_id": str(product["id"]),
                "product_name": str(product["name"]),
                "product_sku": str(product["sku"]),
                "quantity": quantity,
                "unit_price": str(unit_price),
                "currency": currency,
                "total": str(total),
                "available_stock": stock,
            }
        else:
            return _unsupported(op, reason="mutation_not_enabled")

        canonical = confirmations_service.canonicalize_parameters(
            confirmation_op,
            raw_params,
            target_resource_id=target_resource_id,
        )
    except confirmations_service.ConfirmationCapabilityDeniedError:
        return _unsupported(op, reason="mutation_not_enabled")
    except confirmations_service.ConfirmationValidationError:
        return _invalid(op)
    except HTTPException as exc:
        if exc.status_code == 403:
            return _denied(op)
        if exc.status_code == 404:
            return _unavailable_resource(op)
        if exc.status_code == 409:
            return _clarify(op, reason="unclear_reference", message=chat_tools._FAILURE_TEXT["ambiguous"])
        return PlanResolutionResult(status="unavailable", operation=op, message=chat_tools._FAILURE_TEXT["unavailable"])
    except _DB_ERRORS:
        return PlanResolutionResult(status="unavailable", operation=op, message=chat_tools._FAILURE_TEXT["unavailable"])

    if confirmation_op == "create_order" and display_details is not None:
        summary = (
            f"create order for {display_details['quantity']} x {display_details['product_name']} "
            f"({display_details['currency']} {display_details['total']})"
        )
    else:
        target_label = f"order {target_resource_id}" if target_resource_id is not None else confirmation_op.replace("_", " ")
        summary = f"{confirmation_op.replace('_', ' ')} for {target_label}"
    return PlanResolutionResult(
        status="prepare_confirmation",
        operation=op,
        execution=ResolvedConfirmationProposal(
            operation_type=confirmation_op,
            target_resource_id=target_resource_id,
            parameters=canonical.parameters_dict,
            summary=summary,
            display_details=display_details,
        ),
    )


_NEGATED_MUTATION_CUE = re.compile(
    r"\b(?:don't|do not|never|not|stop|avoid|without)\s+(?:want\s+to\s+|trying\s+to\s+|looking\s+to\s+)?(?:cancel|return)\b"
)
_QUOTED_MUTATION_CUE = re.compile(r'["“][^"”]*\b(?:cancel|return)\b[^"”]*["”]', re.IGNORECASE)
_HYPOTHETICAL_MUTATION_CUE = re.compile(
    r"\b(?:what if|suppose|if i were to|if someone|hypothetically|in case i)\b"
)
_POLICY_QUESTION_CUE = re.compile(
    r"\b(?:what is|what's|explain|tell me about)\s+(?:the\s+)?(?:cancellation|return|refund)\s+policy\b"
    r"|\bhow\s+(?:do|can)\s+i\s+(?:cancel|return)\b"
    r"|\bwhat\s+happens\s+if\s+i\s+(?:cancel|return)\b"
)
_ELIGIBILITY_QUESTION_CUE = re.compile(
    r"\b(?:can i|could i|am i able to|is it possible to|am i eligible(?:\s+to|\s+for)?|"
    r"is\s+(?:this|that|my)\s+order\s+eligible)\b"
)


async def _guard_non_execution_mutation_plan(
    cursor: AsyncCursor,
    *,
    op: PlanOperation,
    plan: RequestPlan,
    context: AIContext,
    resolution_context: PlanResolutionContext,
) -> PlanResolutionResult | None:
    """Prevent policy, eligibility, negated, quoted, or hypothetical messages from creating confirmations."""
    if op not in ("cancel_order", "initiate_return"):
        return None
    q_raw = resolution_context.question
    text_norm = chat_selection.normalized_request(q_raw)
    if _NEGATED_MUTATION_CUE.search(text_norm):
        return _clarify(
            "clarify",
            reason="unclear_intent",
            message="No cancellation or return was started. Let me know if you'd like to check an order or ask about store policy.",
        )
    if chat_selection._ATTRIBUTED_QUOTE.search(text_norm) or _QUOTED_MUTATION_CUE.search(q_raw):
        return _clarify(
            "clarify",
            reason="unclear_intent",
            message="It looks like you're quoting a message. Let me know if you want to check or update an order.",
        )
    if _HYPOTHETICAL_MUTATION_CUE.search(text_norm) or _POLICY_QUESTION_CUE.search(text_norm):
        if not context.has_capability(AICapability.READ_PUBLIC_KNOWLEDGE):
            return _denied("rag_query")
        return PlanResolutionResult(
            status="resolved",
            operation="rag_query",
            execution=ResolvedRagExecution(
                query=validate_rag_query(q_raw),
                requested_fields=tuple(plan.requested_fields),
            ),
        )
    if _ELIGIBILITY_QUESTION_CUE.search(text_norm):
        if not context.has_capability(AICapability.READ_ORDER):
            return _denied(op)
        prev_ref = await _load_previous_reference(cursor, context, resolution_context)
        resolved_id, err = await _resolve_entity_target(
            cursor, context=context, plan=plan, res_ctx=resolution_context, prev_ref=prev_ref,
        )
        if err is not None:
            return err
        assert resolved_id is not None
        target_tool = chat_tools.Tool.GET_ORDER if op == "cancel_order" else chat_tools.Tool.CHECK_RETURN_POLICY
        target_op: PlanOperation = "get_order" if op == "cancel_order" else "check_return_policy"
        return PlanResolutionResult(
            status="resolved",
            operation=target_op,
            execution=ResolvedToolExecution(
                tool=target_tool,
                arguments=schema.OrderLookup(selector=schema.ByID(by="id", id=str(resolved_id))),
                capability=AICapability.READ_ORDER,
                resolved_entity_id=resolved_id,
                requested_fields=("eligibility", "status") if op == "cancel_order" else ("eligibility",),
            ),
        )
    return None


async def validate_and_resolve(
    cursor: AsyncCursor,
    *,
    plan: RequestPlan,
    context: AIContext,
    resolution_context: PlanResolutionContext,
    enabled_confirmation_operations: frozenset[str] = frozenset(),
) -> PlanResolutionResult:
    """Deterministically validate ``plan`` against capabilities, grounding, and DB ownership."""
    if type(plan) is not RequestPlan:
        raise TypeError("Expected RequestPlan")
    if type(context) is not AIContext or context.mode is not AIExecutionMode.CUSTOMER_REQUEST:
        return _denied(plan.operation)

    op = plan.operation
    if op == "clarify":
        return _clarify(
            op,
            reason=plan.ambiguity_reason,
            missing=tuple(plan.missing_fields),
            message=chat_selection.PRODUCT_CLARIFICATION if "product_target" in plan.missing_fields else None,
        )
    if op == "unsupported":
        return _unsupported(op, reason=plan.unsupported_reason or "out_of_scope")
    if op not in EXECUTABLE_CHAT_OPERATIONS:
        if op in enabled_confirmation_operations and (
            op in confirmations_service.ALLOWED_AI_OPERATIONS or op == "prepare_order"
        ):
            guarded = await _guard_non_execution_mutation_plan(
                cursor,
                op=op,
                plan=plan,
                context=context,
                resolution_context=resolution_context,
            )
            if guarded is not None:
                return guarded
            return await _resolve_confirmation_proposal(
                cursor,
                op=op,
                plan=plan,
                context=context,
                resolution_context=resolution_context,
            )
        return _unsupported(op, reason="mutation_not_enabled")

    contract = OPERATION_CONTRACTS[op]
    if type(plan.parameters) is not contract.parameter_model:
        return _invalid(op)

    text_norm = chat_selection.normalized_request(resolution_context.question)
    if chat_selection.conflicting_request(text_norm, plan.intent):
        return _clarify(op, reason="multiple_requests")

    # Non-tool operations
    if op == "chitchat":
        social = social_reply(resolution_context.question)
        return PlanResolutionResult(
            status="resolved",
            operation=op,
            execution=ResolvedChitchatExecution(reply_kind=social or "chitchat"),
        )

    if op == "rag_query":
        if not context.has_capability(AICapability.READ_PUBLIC_KNOWLEDGE):
            return _denied(op)
        if (
            chat_selection.PRODUCT_ATTRIBUTE.search(text_norm)
            and not chat_selection.PRODUCT_POLICY_SUBJECT.search(text_norm)
            and resolution_context.selected_product_id is None
            and plan.entity.selector == "none"
        ):
            return _clarify(
                "clarify",
                reason="unclear_reference",
                missing=("product_target",),
                message=chat_selection.PRODUCT_CLARIFICATION,
            )
        try:
            validated_query = validate_rag_query(resolution_context.question)
        except (TypeError, ValueError):
            return _invalid(op)
        try:
            product_id: UUID | None = None
            if plan.entity.type == "product" and plan.entity.selector != "none":
                prev_ref = await _load_previous_reference(cursor, context, resolution_context)
                product_id, err = await _resolve_entity_target(
                    cursor, context=context, plan=plan, res_ctx=resolution_context, prev_ref=prev_ref,
                )
                if err is not None:
                    return err
            return PlanResolutionResult(
                status="resolved",
                operation=op,
                execution=ResolvedRagExecution(
                    query=validated_query,
                    product_id=product_id,
                    requested_fields=tuple(plan.requested_fields),
                ),
            )
        except HTTPException as exc:
            if exc.status_code == 403:
                return _denied(op)
            if exc.status_code == 404:
                return _unavailable_resource(op)
            return _clarify(op, reason="unclear_reference")
        except _DB_ERRORS:
            return PlanResolutionResult(
                status="unavailable",
                operation=op,
                message=chat_tools._FAILURE_TEXT["unavailable"],
            )

    # Tool operations from chat_tools.REGISTRY
    tool = chat_tools.Tool(op)
    definition = chat_tools.REGISTRY[tool]
    if definition.entry != "chat" or definition.intent != plan.intent:
        return _invalid(op)
    if not context.has_capability(definition.capability):
        return _denied(op)

    try:
        prev_ref = await _load_previous_reference(cursor, context, resolution_context)
        resolved_id: UUID | None = None
        product_params = plan.parameters if tool is chat_tools.Tool.SEARCH_PRODUCTS else None
        catalogue_count = product_params is not None and chat_selection.catalogue_count(text_norm)
        explicit_uuid = re.search(rf"(?<![\w-]){schema.UUID_PATTERN}(?![\w-])", resolution_context.question)
        product_position = product_params is not None and chat_selection.result_position(text_norm) is not None
        if product_params is not None and not catalogue_count:
            named = chat_selection.explicit_product_sku(text_norm) or chat_selection.explicit_product_name(text_norm)
            if named is not None and explicit_uuid is None:
                product_params = schema.ProductSearch(query=named)
            elif (explicit_uuid or product_position) and product_params.query is not None:
                product_params = schema.ProductSearch(**product_params.model_dump(exclude_unset=True, exclude={"query"}))
            if explicit_uuid is None and not named and chat_selection.generic_product_question(text_norm):
                if product_params.query is not None or plan.entity.selector == "none":
                    return _clarify(op, reason="unclear_reference", missing=("product_target",))
        named_search = product_params is not None and product_params.query is not None and explicit_uuid is None
        if not catalogue_count and not named_search and (
            plan.entity.selector != "none" or (product_params is not None and (explicit_uuid or product_position))
        ):
            resolved_id, err = await _resolve_entity_target(
                cursor, context=context, plan=plan, res_ctx=resolution_context, prev_ref=prev_ref,
            )
            if err is not None:
                return err

        if tool is chat_tools.Tool.SEARCH_PRODUCTS:
            assert isinstance(product_params, schema.ProductSearch)
            targeted = resolved_id is not None
            ok, flags = _validate_product_search_grounding(
                product_params,
                question=resolution_context.question,
                text_norm=text_norm,
                targeted_product=targeted,
            )
            if not ok:
                return _invalid(op)
            search_flags = ProductSearchFlags(
                product_id=resolved_id,
                exact_sku=flags.exact_sku,
                prefer_sku=flags.prefer_sku,
            )
            return PlanResolutionResult(
                status="resolved",
                operation=op,
                execution=ResolvedToolExecution(
                    tool=tool,
                    arguments=product_params,
                    capability=definition.capability,
                    resolved_entity_id=resolved_id,
                    search_flags=search_flags,
                    requested_fields=tuple(plan.requested_fields),
                ),
            )

        if tool is chat_tools.Tool.LIST_ORDERS:
            assert isinstance(plan.parameters, schema.OrderList)
            await ownership.commerce_owner(cursor, user_id=context.customer_id, customer_view=True)
            if not _validate_page_grounding(plan.parameters, text_norm, allow_single_target_limit=False):
                return _invalid(op)
            if not _validate_status_grounding(
                plan.parameters.status, text_norm, allowed_statuses=schema.OrderStatus.__args__,
            ):
                return _invalid(op)
            if not _validate_date_range_grounding(
                plan.parameters.date_from, plan.parameters.date_to, text_norm,
            ):
                return _invalid(op)
            return PlanResolutionResult(
                status="resolved",
                operation=op,
                execution=ResolvedToolExecution(
                    tool=tool,
                    arguments=plan.parameters,
                    capability=definition.capability,
                    requested_fields=tuple(plan.requested_fields),
                ),
            )

        if tool is chat_tools.Tool.LIST_TICKETS:
            assert isinstance(plan.parameters, schema.TicketList)
            await ownership.commerce_owner(cursor, user_id=context.customer_id, customer_view=True)
            if not _validate_page_grounding(plan.parameters, text_norm, allow_single_target_limit=False):
                return _invalid(op)
            if not _validate_status_grounding(
                plan.parameters.status, text_norm, allowed_statuses=schema.TicketStatus.__args__,
            ):
                return _invalid(op)
            return PlanResolutionResult(
                status="resolved",
                operation=op,
                execution=ResolvedToolExecution(
                    tool=tool,
                    arguments=plan.parameters,
                    capability=definition.capability,
                    requested_fields=tuple(plan.requested_fields),
                ),
            )

        if tool in (
            chat_tools.Tool.GET_ORDER,
            chat_tools.Tool.CHECK_RETURN_POLICY,
            chat_tools.Tool.CALCULATE_REFUND,
            chat_tools.Tool.GET_REFUND_STATUS,
        ):
            assert resolved_id is not None
            args = schema.OrderLookup(selector=schema.ByID(by="id", id=str(resolved_id)))
            return PlanResolutionResult(
                status="resolved",
                operation=op,
                execution=ResolvedToolExecution(
                    tool=tool,
                    arguments=args,
                    capability=definition.capability,
                    resolved_entity_id=resolved_id,
                    requested_fields=tuple(plan.requested_fields),
                ),
            )

        if tool is chat_tools.Tool.GET_TICKET:
            assert resolved_id is not None
            assert isinstance(plan.parameters, TicketLookupParams)
            if plan.parameters.include_messages and not any(
                re.search(rf"\b{re.escape(cue)}\b", text_norm) for cue in _MESSAGE_REQUEST_CUES
            ):
                return _invalid(op)
            args = schema.TicketLookup(
                selector=schema.ByID(by="id", id=str(resolved_id)),
                include_messages=plan.parameters.include_messages,
            )
            return PlanResolutionResult(
                status="resolved",
                operation=op,
                execution=ResolvedToolExecution(
                    tool=tool,
                    arguments=args,
                    capability=definition.capability,
                    resolved_entity_id=resolved_id,
                    requested_fields=tuple(plan.requested_fields),
                ),
            )

    except HTTPException as exc:
        if exc.status_code == 403:
            return _denied(op)
        if exc.status_code == 404:
            return _unavailable_resource(op)
        if exc.status_code == 409:
            return _clarify(op, reason="unclear_reference", message=chat_tools._FAILURE_TEXT["ambiguous"])
        return PlanResolutionResult(status="unavailable", operation=op, message=chat_tools._FAILURE_TEXT["unavailable"])
    except _DB_ERRORS:
        return PlanResolutionResult(status="unavailable", operation=op, message=chat_tools._FAILURE_TEXT["unavailable"])

    return _invalid(op)
