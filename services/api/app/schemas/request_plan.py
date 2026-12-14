"""Strict RequestPlan schema and operation contracts for the unified AI planner.

Security & trust-boundary invariants
------------------------------------
A ``RequestPlan`` is an untrusted interpretation of customer input. A
structurally valid plan NEVER establishes:

- authentication, customer identity, role, or permissions;
- resource ownership or existence;
- business eligibility (e.g., cancellation/return/payment eligibility);
- customer confirmation or administrative approval;
- authoritative monetary values (price, order total, currency, refund
  amount, approval threshold), inventory, or execution outcomes.

All authorization, ownership, and deterministic business rules remain
enforced downstream by ``AIContext``, ``ownership.py``, ``chat_tools.REGISTRY``,
and transactional PostgreSQL services.

Schema acceptance vs. runtime reachability
------------------------------------------
Defining an operation in ``PlanOperation`` / ``OPERATION_CONTRACTS`` does
NOT make it executable in customer chat. Only operations with
``executable_in_chat=True`` are currently reachable; future or
confirmation-gated operations (``create_ticket``, ``cancel_order``,
``initiate_return``, ``simulate_payment``, ``prepare_order``,
``get_refund_status``) remain non-executable until their business services,
authorization rules, and ``pending_confirmations`` infrastructure exist.
"""

from dataclasses import dataclass
from typing import Annotated, Any, Literal, Self

from pydantic import AfterValidator, Field, StringConstraints, model_validator

from app.schemas.chat_tools import (
    ByID,
    CanonicalUUID,
    Currency,
    ISODate,
    Latest,
    OrderList,
    OrderLookup,
    OrderStatus,
    Position,
    Price,
    ProductSearch,
    Reference,
    SoleOpen,
    StrictToolModel,
    TicketList,
    TicketLookup,
    search_term,
)
from app.schemas.tickets import validate_ticket_text


type PlanIntent = Literal[
    "knowledge",
    "product",
    "order",
    "ticket",
    "refund",
    "payment",
    "purchase",
    "chitchat",
    "clarify",
    "unsupported",
]

type PlanOperation = Literal[
    # Executable read / calculation operations (chat_tools.Tool)
    "search_products",
    "list_orders",
    "get_order",
    "list_tickets",
    "get_ticket",
    "check_return_policy",
    "calculate_refund",
    # Non-tool conversational / RAG / control operations
    "rag_query",
    "chitchat",
    "clarify",
    "unsupported",
    # Future or confirmation-gated operations (not executable in T-21.1)
    "create_ticket",
    "get_refund_status",
    "cancel_order",
    "initiate_return",
    "simulate_payment",
    "prepare_order",
]

type EntityType = Literal["product", "order", "ticket", "refund", "none"]
type EntitySelector = Literal["id", "latest", "sole_open", "active", "reference", "filter", "none"]

type RequestedField = Literal[
    "name",
    "sku",
    "category",
    "price",
    "currency",
    "stock",
    "availability",
    "status",
    "payment_status",
    "total",
    "created_at",
    "updated_at",
    "items",
    "subject",
    "messages",
    "eligibility",
    "refund_amount",
    "refund_status",
    "return_window",
    "reasons",
    "details",
    "summary",
]

type MissingField = Literal[
    "order_id",
    "ticket_id",
    "product_target",
    "return_reason",
    "ticket_subject",
    "quantity",
    "confirmation",
]

type AmbiguityReason = Literal[
    "multiple_orders",
    "multiple_tickets",
    "multiple_products",
    "multiple_requests",
    "unclear_reference",
    "unclear_intent",
]

type UnsupportedReason = Literal[
    "out_of_scope",
    "unavailable_order_fact",
    "mutation_not_enabled",
    "admin_only_action",
    "policy_restriction",
]


class EmptyParameters(StrictToolModel):
    """Explicit empty parameter object for operations that take no extra args."""


class TicketLookupParams(StrictToolModel):
    include_messages: bool = False


class CreateTicketParams(StrictToolModel):
    subject: Annotated[
        str,
        StringConstraints(min_length=3, max_length=200),
        AfterValidator(validate_ticket_text),
    ] | None = None
    description: Annotated[str, StringConstraints(max_length=5000), AfterValidator(validate_ticket_text)] | None = None


class CancelOrderParams(StrictToolModel):
    reason: Annotated[
        str,
        StringConstraints(min_length=1, max_length=500),
        AfterValidator(lambda v: search_term(v, 500)),
    ] | None = None


class InitiateReturnParams(StrictToolModel):
    reason: Annotated[
        str,
        StringConstraints(min_length=1, max_length=500),
        AfterValidator(lambda v: search_term(v, 500)),
    ]


class PrepareOrderParams(StrictToolModel):
    quantity: Annotated[int, Field(ge=1, le=1000)] = 1


type PlanParameters = (
    ProductSearch
    | OrderList
    | TicketList
    | TicketLookupParams
    | CreateTicketParams
    | CancelOrderParams
    | InitiateReturnParams
    | PrepareOrderParams
    | EmptyParameters
)


@dataclass(frozen=True, slots=True)
class OperationContract:
    """Declarative allowlist entry for one ``PlanOperation``."""

    allowed_intents: frozenset[PlanIntent]
    entity_types: frozenset[EntityType]
    allowed_selectors: frozenset[EntitySelector]
    parameter_model: type[StrictToolModel]
    executable_in_chat: bool
    requires_confirmation: bool = False


_DOMAIN_INTENTS: frozenset[PlanIntent] = frozenset(
    {"knowledge", "product", "order", "ticket", "refund", "payment", "purchase"}
)
_ALL_ENTITY_TYPES: frozenset[EntityType] = frozenset({"product", "order", "ticket", "refund", "none"})
_ALL_SELECTORS: frozenset[EntitySelector] = frozenset({"id", "latest", "sole_open", "active", "reference", "filter", "none"})
_ORDER_SELECTORS: frozenset[EntitySelector] = frozenset({"id", "latest", "active", "reference", "filter"})

OPERATION_CONTRACTS: dict[PlanOperation, OperationContract] = {
    "search_products": OperationContract(
        allowed_intents=frozenset({"product"}),
        entity_types=frozenset({"product", "none"}),
        allowed_selectors=frozenset({"none", "active", "id", "reference"}),
        parameter_model=ProductSearch,
        executable_in_chat=True,
    ),
    "list_orders": OperationContract(
        allowed_intents=frozenset({"order"}),
        entity_types=frozenset({"order", "none"}),
        allowed_selectors=frozenset({"none"}),
        parameter_model=OrderList,
        executable_in_chat=True,
    ),
    "get_order": OperationContract(
        allowed_intents=frozenset({"order"}),
        entity_types=frozenset({"order"}),
        allowed_selectors=_ORDER_SELECTORS,
        parameter_model=EmptyParameters,
        executable_in_chat=True,
    ),
    "list_tickets": OperationContract(
        allowed_intents=frozenset({"ticket"}),
        entity_types=frozenset({"ticket", "none"}),
        allowed_selectors=frozenset({"none"}),
        parameter_model=TicketList,
        executable_in_chat=True,
    ),
    "get_ticket": OperationContract(
        allowed_intents=frozenset({"ticket"}),
        entity_types=frozenset({"ticket"}),
        allowed_selectors=frozenset({"id", "latest", "sole_open", "active", "reference"}),
        parameter_model=TicketLookupParams,
        executable_in_chat=True,
    ),
    "check_return_policy": OperationContract(
        allowed_intents=frozenset({"refund"}),
        entity_types=frozenset({"order"}),
        allowed_selectors=_ORDER_SELECTORS,
        parameter_model=EmptyParameters,
        executable_in_chat=True,
    ),
    "calculate_refund": OperationContract(
        allowed_intents=frozenset({"refund"}),
        entity_types=frozenset({"order"}),
        allowed_selectors=_ORDER_SELECTORS,
        parameter_model=EmptyParameters,
        executable_in_chat=True,
    ),
    "rag_query": OperationContract(
        allowed_intents=frozenset({"knowledge", "product"}),
        entity_types=frozenset({"product", "none"}),
        allowed_selectors=frozenset({"none", "id", "active", "reference"}),
        parameter_model=EmptyParameters,
        executable_in_chat=True,
    ),
    "chitchat": OperationContract(
        allowed_intents=frozenset({"chitchat"}),
        entity_types=frozenset({"none"}),
        allowed_selectors=frozenset({"none"}),
        parameter_model=EmptyParameters,
        executable_in_chat=True,
    ),
    "clarify": OperationContract(
        allowed_intents=_DOMAIN_INTENTS | {"clarify"},
        entity_types=_ALL_ENTITY_TYPES,
        allowed_selectors=_ALL_SELECTORS,
        parameter_model=EmptyParameters,
        executable_in_chat=False,
    ),
    "unsupported": OperationContract(
        allowed_intents=_DOMAIN_INTENTS | {"unsupported"},
        entity_types=_ALL_ENTITY_TYPES,
        allowed_selectors=_ALL_SELECTORS,
        parameter_model=EmptyParameters,
        executable_in_chat=False,
    ),
    # Future or confirmation-gated operations (inactive until Phase 23-26)
    "create_ticket": OperationContract(
        allowed_intents=frozenset({"ticket"}),
        entity_types=frozenset({"order", "none"}),
        allowed_selectors=_ORDER_SELECTORS | {"none"},
        parameter_model=CreateTicketParams,
        executable_in_chat=False,
        requires_confirmation=True,
    ),
    "get_refund_status": OperationContract(
        allowed_intents=frozenset({"refund"}),
        entity_types=frozenset({"order"}),
        allowed_selectors=_ORDER_SELECTORS,
        parameter_model=EmptyParameters,
        executable_in_chat=True,
    ),
    "cancel_order": OperationContract(
        allowed_intents=frozenset({"order"}),
        entity_types=frozenset({"order"}),
        allowed_selectors=_ORDER_SELECTORS,
        parameter_model=CancelOrderParams,
        executable_in_chat=False,
        requires_confirmation=True,
    ),
    "initiate_return": OperationContract(
        allowed_intents=frozenset({"refund"}),
        entity_types=frozenset({"order"}),
        allowed_selectors=_ORDER_SELECTORS,
        parameter_model=InitiateReturnParams,
        executable_in_chat=False,
        requires_confirmation=True,
    ),
    "simulate_payment": OperationContract(
        allowed_intents=frozenset({"payment"}),
        entity_types=frozenset({"order"}),
        allowed_selectors=_ORDER_SELECTORS,
        parameter_model=EmptyParameters,
        executable_in_chat=False,
        requires_confirmation=True,
    ),
    "prepare_order": OperationContract(
        allowed_intents=frozenset({"purchase"}),
        entity_types=frozenset({"product"}),
        allowed_selectors=frozenset({"id", "active", "reference"}),
        parameter_model=PrepareOrderParams,
        executable_in_chat=False,
        requires_confirmation=True,
    ),
}

EXECUTABLE_CHAT_OPERATIONS: frozenset[PlanOperation] = frozenset(
    op for op, contract in OPERATION_CONTRACTS.items() if contract.executable_in_chat
)


class EntityTarget(StrictToolModel):
    """Structured entity selector; mutually exclusive selector fields enforced."""

    type: EntityType = "none"
    selector: EntitySelector = "none"
    id: CanonicalUUID | None = None
    position: Position | None = None
    order_date: ISODate | None = None
    order_status: OrderStatus | None = None
    order_total: Price | None = None
    order_currency: Currency | None = None

    @model_validator(mode="after")
    def validate_selector_consistency(self) -> Self:
        has_filter_fields = any(
            v is not None for v in (self.order_date, self.order_status, self.order_total, self.order_currency)
        )
        if self.selector != "filter" and has_filter_fields:
            raise ValueError("Order filter attributes are only valid with selector 'filter'")
        if self.selector == "id":
            if self.id is None or self.position is not None or self.type == "none":
                raise ValueError("Selector 'id' requires a non-none entity type, a UUID id, and no position")
        elif self.selector == "reference":
            if self.id is not None or self.type == "none":
                raise ValueError("Selector 'reference' requires a non-none entity type and no id")
        elif self.selector == "filter":
            if self.type != "order" or self.id is not None or self.position is not None:
                raise ValueError("Selector 'filter' is only valid for entity type 'order' with no id or position")
            if self.order_date is None and self.order_status is None and self.order_total is None:
                raise ValueError("Selector 'filter' requires at least one of order_date, order_status, or order_total")
        elif self.selector == "sole_open":
            if self.id is not None or self.position is not None or self.type != "ticket":
                raise ValueError("Selector 'sole_open' is only valid for entity type 'ticket' with no id or position")
        elif self.selector in ("latest", "active"):
            if self.id is not None or self.position is not None or self.type == "none":
                raise ValueError(f"Selector '{self.selector}' requires a non-none entity type and no id or position")
        elif self.selector == "none":
            if self.id is not None or self.position is not None:
                raise ValueError("Selector 'none' cannot include id or position")
        return self

    def to_tool_selector(self) -> ByID | Latest | SoleOpen | Reference:
        """Convert to a ``chat_tools`` lookup selector (``id``, ``latest``, ``sole_open``, ``reference``)."""
        if self.selector == "id":
            assert self.id is not None
            return ByID(by="id", id=self.id)
        if self.selector == "latest":
            return Latest(by="latest")
        if self.selector == "sole_open":
            return SoleOpen(by="sole_open")
        if self.selector == "reference":
            return Reference(by="reference", position=self.position) if self.position is not None else Reference(by="reference")
        raise ValueError(f"Selector '{self.selector}' does not map directly to a chat_tools lookup selector")


class RequestPlan(StrictToolModel):
    """Closed, untrusted structured plan proposed by the AI request planner."""

    intent: PlanIntent
    operation: PlanOperation
    entity: EntityTarget = Field(default_factory=EntityTarget)
    requested_fields: list[RequestedField] = Field(default_factory=list, max_length=10)
    parameters: PlanParameters = Field(default_factory=EmptyParameters)
    missing_fields: list[MissingField] = Field(default_factory=list, max_length=5)
    ambiguity_reason: AmbiguityReason | None = None
    unsupported_reason: UnsupportedReason | None = None
    follow_up_to_previous: bool = False

    @model_validator(mode="before")
    @classmethod
    def coerce_operation_parameters(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        operation = data.get("operation")
        contract = OPERATION_CONTRACTS.get(operation)
        if contract is None or "parameters" not in data:
            return data
        raw_params = data["parameters"]
        if isinstance(raw_params, StrictToolModel) and type(raw_params) is not contract.parameter_model:
            raise ValueError(f"Invalid parameters model for operation '{operation}'")
        if isinstance(raw_params, dict):
            validated = contract.parameter_model.model_validate(raw_params)
            return data | {"parameters": validated}
        return data

    @model_validator(mode="after")
    def validate_operation_contract(self) -> Self:
        contract = OPERATION_CONTRACTS[self.operation]

        if self.intent not in contract.allowed_intents:
            raise ValueError(f"Intent '{self.intent}' is not allowed for operation '{self.operation}'")
        if self.entity.type not in contract.entity_types:
            raise ValueError(f"Entity type '{self.entity.type}' is not allowed for operation '{self.operation}'")
        if self.entity.selector not in contract.allowed_selectors:
            raise ValueError(f"Selector '{self.entity.selector}' is not allowed for operation '{self.operation}'")
        if type(self.parameters) is not contract.parameter_model:
            raise ValueError(f"Invalid parameters type for operation '{self.operation}'")

        if self.operation == "clarify":
            if not self.missing_fields and self.ambiguity_reason is None:
                raise ValueError("Operation 'clarify' requires missing_fields or ambiguity_reason")
            if self.unsupported_reason is not None:
                raise ValueError("Operation 'clarify' cannot set unsupported_reason")
        elif self.operation == "unsupported":
            if self.unsupported_reason is None:
                raise ValueError("Operation 'unsupported' requires unsupported_reason")
            if self.missing_fields or self.ambiguity_reason is not None:
                raise ValueError("Operation 'unsupported' cannot set missing_fields or ambiguity_reason")
        else:
            if self.missing_fields or self.ambiguity_reason is not None or self.unsupported_reason is not None:
                raise ValueError(
                    f"Operation '{self.operation}' cannot include clarification or unsupported reasons"
                )

        if self.operation == "rag_query" and self.intent == "knowledge" and self.entity.type != "none":
            raise ValueError("Knowledge rag_query must use entity type 'none'")
        if self.entity.type == "none" and self.entity.selector != "none":
            raise ValueError("Entity type 'none' requires selector 'none'")

        return self

    def to_tool_arguments(self) -> ProductSearch | OrderList | OrderLookup | TicketList | TicketLookup:
        """Build the matching ``chat_tools`` input model for executable tool operations."""
        if self.operation in ("search_products", "list_orders", "list_tickets"):
            return self.parameters  # type: ignore[return-value]
        if self.operation in ("get_order", "check_return_policy", "calculate_refund"):
            return OrderLookup(selector=self.entity.to_tool_selector())  # type: ignore[arg-type]
        if self.operation == "get_ticket":
            assert isinstance(self.parameters, TicketLookupParams)
            return TicketLookup(
                selector=self.entity.to_tool_selector(),  # type: ignore[arg-type]
                include_messages=self.parameters.include_messages,
            )
        raise ValueError(f"Operation '{self.operation}' has no direct chat_tools argument model")
