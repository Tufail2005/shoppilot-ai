"""Phase 6.9.4 unit tests: the trusted AI execution context.

Pure tests: no database, no providers, no HTTP. They pin the contract
that makes the context safe to hand to future AI tools:

* AI identity is an actor class, not a human role (no profile id, no
  role field, no admin flag).
* Capabilities are enum-only. ``AICapability`` is a ``StrEnum``, so a
  raw string compares equal to a member; every capability check must
  therefore validate the type before comparing.
* Unknown, malformed or over-broad capabilities fail closed.
* The context is immutable.
* Knowledge visibility is public-only.
"""

import asyncio
import dataclasses
import inspect
import uuid

import pytest

from app.services import ai_context
from app.services import retrieval as retrieval_service


MODE = ai_context.AIExecutionMode.CUSTOMER_REQUEST
POLICY = ai_context._MODE_CAPABILITIES[MODE]

GRANTED = {
    ai_context.AICapability.READ_ORDER,
    ai_context.AICapability.SEARCH_PRODUCTS,
    ai_context.AICapability.READ_TICKET,
    ai_context.AICapability.CREATE_TICKET,
    ai_context.AICapability.READ_PUBLIC_KNOWLEDGE,
    ai_context.AICapability.REQUEST_CLARIFICATION,
    ai_context.AICapability.PROPOSE_RESOLUTION,
    ai_context.AICapability.REQUEST_ADMIN_REVIEW,
}


def _context(**overrides) -> ai_context.AIContext:
    values = {
        "customer_id": uuid.uuid4(),
        "ticket_id": None,
        "conversation_id": None,
        "mode": MODE,
        "capabilities": POLICY,
        "correlation_id": "unit-test-correlation",
    }
    values.update(overrides)
    return ai_context.AIContext(**values)


class TestIdentity:
    def test_actor_type_is_ai_and_not_a_human_role(self):
        context = _context()

        assert context.actor_type == "ai"
        assert ai_context.AIContext.actor_type == "ai"

        # No fabricated human identity: no profile id, role or admin flag.
        assert not hasattr(context, "actor_id")
        assert not hasattr(context, "role")
        assert not hasattr(context, "is_admin")

    def test_capability_enum_has_no_human_or_admin_permissions(self):
        values = {capability.value for capability in ai_context.AICapability}

        assert values == {
            "read_order",
            "search_products",
            "read_ticket",
            "create_ticket",
            "read_public_knowledge",
            "request_clarification",
            "propose_resolution",
            "request_admin_review",
            "approve_escalation",
        }

        for forbidden in (
            "change_role",
            "assign_ticket",
            "manage_documents",
            "read_internal_knowledge",
            "impersonate_admin",
        ):
            with pytest.raises(ValueError):
                ai_context.AICapability(forbidden)


class TestCapabilities:
    def test_customer_request_mode_grants_exactly_the_declared_set(self):
        context = _context()

        assert set(context.capabilities) == GRANTED
        assert isinstance(context.capabilities, frozenset)

    def test_approve_escalation_is_declared_but_never_granted(self):
        assert ai_context.AICapability.APPROVE_ESCALATION not in POLICY

        context = _context()

        assert context.has_capability(
            ai_context.AICapability.APPROVE_ESCALATION
        ) is False
        with pytest.raises(ai_context.CapabilityDenied):
            context.require_capability(
                ai_context.AICapability.APPROVE_ESCALATION
            )

    @pytest.mark.parametrize(
        "raw_name",
        [
            "read_order",
            "search_products",
            "read_ticket",
            "create_ticket",
            "read_public_knowledge",
            "request_clarification",
            "propose_resolution",
            "request_admin_review",
            "approve_escalation",
        ],
    )
    def test_raw_string_capability_names_are_denied(self, raw_name):
        # StrEnum members compare equal to their string value, so the
        # check must be type-strict, not equality-based.
        assert ai_context.AICapability(raw_name) == raw_name

        context = _context()

        assert context.has_capability(raw_name) is False
        with pytest.raises(ai_context.CapabilityDenied):
            context.require_capability(raw_name)

    @pytest.mark.parametrize("bad_capability", [None, 7, b"read_order", object()])
    def test_non_capability_values_are_denied(self, bad_capability):
        context = _context()

        assert context.has_capability(bad_capability) is False
        with pytest.raises(ai_context.CapabilityDenied):
            context.require_capability(bad_capability)

    def test_granted_capability_is_allowed(self):
        context = _context()

        assert context.has_capability(ai_context.AICapability.READ_ORDER)
        context.require_capability(ai_context.AICapability.READ_ORDER)

    def test_empty_capability_set_is_valid_and_denies_everything(self):
        context = _context(capabilities=frozenset())

        assert context.capabilities == frozenset()
        for capability in GRANTED:
            assert context.has_capability(capability) is False
            with pytest.raises(ai_context.CapabilityDenied):
                context.require_capability(capability)

    def test_capability_superset_is_rejected(self):
        with pytest.raises(ai_context.AIContextError):
            _context(
                capabilities=POLICY | {ai_context.AICapability.APPROVE_ESCALATION}
            )

    def test_raw_string_capabilities_are_rejected_at_construction(self):
        with pytest.raises(ai_context.AIContextError):
            _context(capabilities=frozenset({"read_order"}))

    def test_mutable_capability_collection_is_rejected(self):
        with pytest.raises(ai_context.AIContextError):
            _context(capabilities={"read_order"})


class TestImmutability:
    def test_context_is_frozen(self):
        context = _context()

        with pytest.raises(dataclasses.FrozenInstanceError):
            context.customer_id = uuid.uuid4()

        with pytest.raises(dataclasses.FrozenInstanceError):
            context.capabilities = frozenset()

    def test_capabilities_cannot_be_mutated_in_place(self):
        context = _context()

        assert not hasattr(context.capabilities, "add")
        assert not hasattr(context.capabilities, "update")


class TestValidation:
    @pytest.mark.parametrize(
        "overrides",
        [
            {"customer_id": "not-a-uuid"},
            {"customer_id": None},
            {"customer_id": True},
            {"ticket_id": "not-a-uuid"},
            {"conversation_id": "not-a-uuid"},
            {"mode": "customer_request"},
            {"mode": "ticket_worker"},
            {"correlation_id": ""},
            {"correlation_id": "   "},
            {"correlation_id": None},
            {"correlation_id": 7},
        ],
    )
    def test_invalid_context_values_fail_closed(self, overrides):
        with pytest.raises(ai_context.AIContextError):
            _context(**overrides)


class TestKnowledgeVisibility:
    def test_ai_knowledge_access_is_public_only(self):
        assert ai_context.AIContext.knowledge_visibility == ("public",)

        assert retrieval_service._visibility_for_role("ai") == ("public",)

    def test_ai_visibility_does_not_widen_staff_or_unknown_roles(self):
        assert set(retrieval_service._visibility_for_role("admin")) == {
            "public",
            "internal",
        }

        for bad_role in ("", "AI", "support_agent", None, 7):
            with pytest.raises(retrieval_service.RetrievalError):
                retrieval_service._visibility_for_role(bad_role)


class TestBuilderSignature:
    def test_builder_accepts_no_identity_or_capability_overrides(self):
        parameters = inspect.signature(
            ai_context.build_customer_request_context
        ).parameters

        assert list(parameters) == [
            "cursor",
            "user_id",
            "ticket_id",
            "conversation_id",
            "correlation_id",
        ]

        assert not any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        )

        for forbidden in (
            "role",
            "customer_id",
            "capabilities",
            "mode",
            "is_admin",
        ):
            assert forbidden not in parameters


class TestBuilderInputValidation:
    @pytest.mark.parametrize(
        "kwargs",
        [
            {"user_id": "not-a-uuid"},
            {"user_id": None},
            {"user_id": 7},
            {"user_id": uuid.uuid4(), "ticket_id": "not-a-uuid"},
            {"user_id": uuid.uuid4(), "conversation_id": "not-a-uuid"},
        ],
    )
    def test_invalid_lookup_inputs_fail_before_any_database_work(self, kwargs):
        # The builder validates shape before touching the cursor, so a
        # None cursor proves no database work happened.
        kwargs.setdefault("user_id", uuid.uuid4())
        kwargs["correlation_id"] = "unit-test-correlation"

        with pytest.raises(ai_context.AIContextError):
            asyncio.run(
                ai_context.build_customer_request_context(None, **kwargs)
            )

