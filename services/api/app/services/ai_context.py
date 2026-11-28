"""Phase 6.9.4: the trusted AI support-agent execution context.

The AI support agent is a backend execution component, not a human
role. It has no Supabase Auth user, no JWT and no administrative
identity. Its identity is the actor class ``ai`` — the value already
carried by ``public.actor_type`` since Phase 6.9.3 — and it never
borrows a profile id.

What this module defines
------------------------

* :class:`AICapability` — the explicit, enum-only capability vocabulary.
  Nothing outside the enum can be granted, and a raw string is never
  accepted (``AICapability`` is a ``StrEnum``, so string *equality*
  would otherwise be enough to pass a naive membership test).
* :class:`AIExecutionMode` and ``_MODE_CAPABILITIES`` — the only source
  of capability grants. Widening a grant is a reviewed code change, not
  a runtime value.
* :class:`AIContext` — an immutable, validated value object carrying the
  customer scope, optional ticket scope, execution mode, granted
  capabilities and correlation identifier.
* :func:`build_customer_request_context` — the trusted constructor. It
  derives the scope from server-side records and fails closed on any
  missing or inconsistent ownership.

Trusted construction
--------------------

``user_id`` MUST originate exclusively from verified server-side
authentication — in an HTTP path, the JWT subject resolved by
``app.auth.get_current_user``. A syntactically valid UUID is not proof
of identity, and no request body, query parameter, header or
LLM-generated value may supply it.

``correlation_id`` MUST originate from the server-side observability
context (``app.core.observability.current_request_id``) or an equivalent
trusted backend source. It is never read from customer or model input.

``ticket_id`` is a lookup input, not proof of ownership: the builder
re-reads the ticket through the repository with a ``customer_id``
filter and rejects anything the customer does not own.

The context is deliberately *not* an authorization boundary
----------------------------------------------------------

An immutable context stops accidental mutation; it does not stop a tool
from ignoring it. Every future tool must independently:

* call :meth:`AIContext.require_capability` before acting,
* re-enforce resource ownership against current database records (for
  example ``ownership.assert_can_access_order`` with
  ``user_id=context.customer_id``),
* re-check the relevant current authorization state before sensitive
  operations, because the context is a construction-time snapshot.

No AI tool, LangGraph workflow, ticket worker or audit writer exists in
this phase. The capability vocabulary is a declaration of intent, not a
list of implemented tools.

Audit compatibility
-------------------

A future audit writer records ``actor_type='ai'`` with ``actor_id``
NULL, and carries ``context.customer_id``, ``context.ticket_id`` and
``context.correlation_id`` as resource metadata. No audit privilege is
granted and no row is written in this phase.

Conversation scope
------------------

``conversation_id`` is a lookup input, not proof of ownership. Phase 7
adds a verified source: :func:`build_customer_request_context` re-reads
``public.conversations`` through the conversation repository with a
``user_id`` filter and fails closed when the customer does not own the
conversation. The context itself is still a snapshot, not an
authorization boundary: every later tool must re-check ownership.
"""

import uuid
from dataclasses import dataclass
from enum import StrEnum
from typing import ClassVar

from psycopg import AsyncCursor

from app.core.observability import current_request_id
from app.repositories import conversations as conversations_repository
from app.repositories import profiles as profiles_repository
from app.repositories import tickets as tickets_repository


# The database actor class. Never a profiles.id and never a JWT subject.
AI_ACTOR_TYPE = "ai"


class AICapability(StrEnum):
    """The complete AI capability vocabulary.

    ``APPROVE_ESCALATION`` is declared so the deny-by-default path is
    explicit and testable; it is granted to no execution mode. The AI
    must never approve its own escalation.
    """

    READ_ORDER = "read_order"
    SEARCH_PRODUCTS = "search_products"
    READ_TICKET = "read_ticket"
    CREATE_TICKET = "create_ticket"
    READ_PUBLIC_KNOWLEDGE = "read_public_knowledge"
    REQUEST_CLARIFICATION = "request_clarification"
    PROPOSE_RESOLUTION = "propose_resolution"
    REQUEST_ADMIN_REVIEW = "request_admin_review"

    APPROVE_ESCALATION = "approve_escalation"


class AIExecutionMode(StrEnum):
    """How a context came into existence.

    Only customer-initiated execution exists in Phase 6.9.4. A ticket
    worker mode (durable job record as the trusted source) belongs to a
    later phase and is not defined here.
    """

    CUSTOMER_REQUEST = "customer_request"


# The single source of capability grants. Adding a mode or a grant is a
# reviewed code change; no request value or model output reaches this map.
_MODE_CAPABILITIES: dict[AIExecutionMode, frozenset[AICapability]] = {
    AIExecutionMode.CUSTOMER_REQUEST: frozenset(
        {
            AICapability.READ_ORDER,
            AICapability.SEARCH_PRODUCTS,
            AICapability.READ_TICKET,
            AICapability.CREATE_TICKET,
            AICapability.READ_PUBLIC_KNOWLEDGE,
            AICapability.REQUEST_CLARIFICATION,
            AICapability.PROPOSE_RESOLUTION,
            AICapability.REQUEST_ADMIN_REVIEW,
        }
    ),
}


class AIContextError(Exception):
    """Raised when a trusted AI context cannot be established.

    Messages are static strings: they never echo ids, roles or caller
    values. A future router maps this to a sanitized response; a worker
    treats it as a non-retryable authorization failure.
    """


class ConversationScopeDenied(AIContextError):
    """The requested conversation is unknown or owned by another customer."""


class CapabilityDenied(AIContextError):
    """Raised when a capability is missing, unknown or not enum-typed."""

    def __init__(self, message: str = "AI capability is not permitted"):
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class AIContext:
    """Immutable scope and capability grant for one AI execution.

    Constructed by :func:`build_customer_request_context` (or, in later
    phases, an equivalent builder backed by a durable job record). The
    constructor validates its inputs but proves nothing about identity:
    trust comes from the builder's server-side lookups.
    """

    customer_id: uuid.UUID
    ticket_id: uuid.UUID | None
    conversation_id: uuid.UUID | None
    mode: AIExecutionMode
    capabilities: frozenset[AICapability]
    correlation_id: str

    actor_type: ClassVar[str] = AI_ACTOR_TYPE
    # Customer-facing AI may only read public knowledge. The retrieval
    # service maps the "ai" actor to the same public-only set.
    knowledge_visibility: ClassVar[tuple[str, ...]] = ("public",)

    def __post_init__(self) -> None:
        if not isinstance(self.customer_id, uuid.UUID):
            raise AIContextError("AI context customer identity is invalid")

        if self.ticket_id is not None and not isinstance(
            self.ticket_id, uuid.UUID
        ):
            raise AIContextError("AI context ticket identity is invalid")

        # A conversation scope is only accepted as a UUID here; the
        # builder proves ownership through a server-side lookup.
        if self.conversation_id is not None and not isinstance(
            self.conversation_id, uuid.UUID
        ):
            raise AIContextError("AI context conversation identity is invalid")

        if not isinstance(self.mode, AIExecutionMode):
            raise AIContextError("AI execution mode is invalid")

        if not isinstance(self.capabilities, frozenset):
            raise AIContextError("AI capabilities must be an immutable set")

        for capability in self.capabilities:
            if not isinstance(capability, AICapability):
                raise AIContextError("AI capability is not recognized")

        policy = _MODE_CAPABILITIES.get(self.mode)

        if policy is None:
            raise AIContextError("AI execution mode is not supported")

        if not self.capabilities <= policy:
            raise AIContextError(
                "AI capabilities exceed the execution mode policy"
            )

        if not isinstance(self.correlation_id, str) or not (
            self.correlation_id.strip()
        ):
            raise AIContextError(
                "AI context correlation identifier is invalid"
            )

    def has_capability(self, capability: object) -> bool:
        """Return whether the context grants `capability`.

        Type-strict on purpose: ``AICapability`` is a ``StrEnum``, so
        ``"read_order" == AICapability.READ_ORDER`` is true and a plain
        membership test would accept a raw string.
        """

        if not isinstance(capability, AICapability):
            return False

        return capability in self.capabilities

    def require_capability(self, capability: object) -> None:
        """Raise :class:`CapabilityDenied` unless `capability` is granted."""

        if not self.has_capability(capability):
            raise CapabilityDenied()


async def build_customer_request_context(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    ticket_id: uuid.UUID | None = None,
    conversation_id: uuid.UUID | None = None,
    correlation_id: str | None = None,
) -> AIContext:
    """Build the AI context for a customer-initiated execution.

    `user_id` MUST come exclusively from verified server-side
    authentication (the JWT subject resolved by ``get_current_user``).
    A UUID alone is not proof of identity. The builder re-reads the
    profile role and refuses any identity that is not a current
    ``customer`` — including administrators, so the AI can never act
    with administrative identity.

    `ticket_id` and `conversation_id` are only lookup inputs. Each is
    re-read with a ``user_id`` filter; a resource owned by another
    customer, or one that does not exist, fails closed with the same
    error.

    `correlation_id` defaults to the ambient server-side request id and
    is never read from customer or model input.
    """

    if not isinstance(user_id, uuid.UUID):
        raise AIContextError("The AI execution subject is invalid")

    if ticket_id is not None and not isinstance(ticket_id, uuid.UUID):
        raise AIContextError("The AI execution ticket is invalid")

    if conversation_id is not None and not isinstance(
        conversation_id, uuid.UUID
    ):
        raise AIContextError("The AI execution conversation is invalid")

    role = await profiles_repository.get_profile_role(
        cursor,
        user_id=str(user_id),
    )

    # Fail closed for a missing profile, an admin, or any unknown role.
    if role != "customer":
        raise AIContextError(
            "AI execution is not permitted for this identity"
        )

    if ticket_id is not None:
        # The customer_id filter is the ownership check: the same
        # predicate the human customer path uses.
        ticket = await tickets_repository.get_ticket(
            cursor,
            ticket_id=ticket_id,
            customer_id=user_id,
        )

        if ticket is None:
            raise AIContextError(
                "Ticket is not available to this customer"
            )

    if conversation_id is not None:
        conversation = await conversations_repository.get_conversation(
            cursor,
            conversation_id=conversation_id,
            user_id=user_id,
        )

        if conversation is None:
            raise ConversationScopeDenied(
                "Conversation is not available to this customer"
            )

    if correlation_id is None:
        correlation_id = current_request_id()

    mode = AIExecutionMode.CUSTOMER_REQUEST

    return AIContext(
        customer_id=user_id,
        ticket_id=ticket_id,
        conversation_id=conversation_id,
        mode=mode,
        capabilities=_MODE_CAPABILITIES[mode],
        correlation_id=correlation_id,
    )
