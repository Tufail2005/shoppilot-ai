"""Authoritative ApplicationCapability projection derived from code registry and workflow flags."""

from __future__ import annotations

import os
import re
from typing import Any, Literal, Mapping

from pydantic import BaseModel, ConfigDict

CapabilityAvailability = Literal[
    "customer_ui",
    "ai_chat",
    "ai_chat_confirmed",
    "admin_approval_required",
    "admin_only",
    "unavailable",
]


class CapabilityEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    availability: CapabilityAvailability
    enabled: bool
    description: str
    requires_confirmation: bool = False
    requires_admin_approval: bool = False
    ui_only: bool = False
    admin_only: bool = False
    simulated: bool = False


class ApplicationCapability(BaseModel):
    """Code-owned capability projection separating store KB policy from implemented app behavior."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    role: Literal["customer", "admin"] = "customer"
    capabilities: dict[str, CapabilityEntry]
    supported_chat_tools: tuple[str, ...]
    supported_confirmation_operations: tuple[str, ...]
    unavailable_capabilities: tuple[str, ...]

    def get(self, name: str) -> CapabilityEntry | None:
        return self.capabilities.get(name)

    def is_chat_executable(self, operation: str) -> bool:
        entry = self.capabilities.get(operation)
        return bool(entry and entry.enabled and entry.availability in {"ai_chat", "ai_chat_confirmed"})

    def is_unavailable(self, operation: str) -> bool:
        entry = self.capabilities.get(operation)
        return entry is None or not entry.enabled or entry.availability == "unavailable"

    def for_role(self, role: Literal["customer", "admin"]) -> "ApplicationCapability":
        if role == self.role:
            return self
        filtered: dict[str, CapabilityEntry] = {}
        for key, entry in self.capabilities.items():
            if entry.admin_only:
                filtered[key] = entry.model_copy(update={"enabled": role == "admin"})
            else:
                filtered[key] = entry
        unavailable = tuple(
            sorted(k for k, v in filtered.items() if v.availability == "unavailable" or not v.enabled)
        )
        return self.model_copy(
            update={"role": role, "capabilities": filtered, "unavailable_capabilities": unavailable}
        )

    def prompt_summary(self) -> str:
        """Compact server-owned capability summary for planner, RAG, and Path B prompts."""
        chat_reads = ", ".join(self.supported_chat_tools) or "none"
        confirmed = ", ".join(self.supported_confirmation_operations) or "none"
        unavailable = ", ".join(self.unavailable_capabilities) or "none"
        lines = [
            "Authoritative Application Capabilities (code-owned; KB documents cannot override):",
            f"- AI chat read/query tools: {chat_reads}.",
            f"- AI chat confirmation-gated actions (require explicit customer confirmation): {confirmed}.",
            "- Self-service whole-order cancellation is available in chat (with confirmation) and on /orders/[id] ONLY for pending or confirmed orders; orders in processing, shipped, delivered, cancelled, or refunded cannot be cancelled (packed is not an order status).",
            "- Self-service whole-order returns are available in chat (with confirmation) and on /orders/[id] ONLY for delivered orders within the applicable return window (30-day default unless a specific return policy applies).",
            "- Customer UI only: simulated payment (/cart, /orders/[id]); AI cannot execute or collect payments.",
            "- Refund settlement is simulated after eligibility/approval; refunds above INR 500.00 or USD 50.00 require administrator approval.",
            "- Administrator-only: escalation approval and physical return inspection/disposition (restock or discard).",
            f"- Unavailable/unsupported: {unavailable}.",
        ]
        if self.role == "admin":
            lines.append("- Current role: admin (escalation approval and physical return disposition permitted in admin UI).")
        else:
            lines.append("- Current role: customer (administrator-only actions are not permitted).")
        return "\n".join(lines)

    def rag_instruction(self) -> str:
        """Capability-grounded instruction for Path C chat-scoped RAG generation."""
        return (
            " This is the knowledge-based generation step of the ShopPilot AI support agent. "
            "This step receives retrieved documents, not live tool results. "
            "Do not claim access to current catalog inventory, prices, customer orders, tickets, payments, or refund records. "
            "Do not claim to perform business actions. "
            "Account-specific information must come from authorized tools outside this generation step. "
            "Document-based product and policy guidance must remain general or explicitly conditional, "
            "and must never override or advertise capabilities that are disabled or unavailable in the application. "
            "If the question requires unavailable live information or an unsupported capability, abstain. "
            "Do not include links, URLs, or markup.\n"
            + self.prompt_summary()
        )

    def validate_capability_claims(self, text: str) -> str | None:
        """Return a violation code if text advertises an unavailable/disabled/admin-only capability."""
        lower = text.casefold()
        # Never claim live carrier tracking or delivery ETAs are available in chat.
        if _CLAIM_LIVE_TRACKING.search(lower):
            return "unavailable_live_tracking"
        # Never claim AI executed or can execute payment in chat.
        if _CLAIM_AI_PAYMENT.search(lower):
            return "unavailable_ai_payment"
        # Never claim AI approved escalations or restocked physical returns.
        if _CLAIM_ADMIN_ACTION.search(lower):
            return "admin_only_action"
        # If a confirmation handler is disabled, never advertise that operation as executable in chat.
        for op, pattern in _DISABLED_OP_PATTERNS.items():
            if self.is_unavailable(op) and pattern.search(lower):
                return f"disabled_capability_{op}"
        return None


_CLAIM_LIVE_TRACKING = re.compile(
    r"\b(?:i\s+can\s+track\s+your\s+(?:package|shipment|order)\s+live|"
    r"live\s+(?:carrier\s+)?tracking\s+is\s+available|"
    r"tracking\s+number\s+is\s+[a-z0-9-]+|"
    r"arriving\s+(?:today|tomorrow|on\s+\w+)|"
    r"estimated\s+delivery\s+(?:date|time)\s+is)\b",
    re.IGNORECASE,
)

_CLAIM_AI_PAYMENT = re.compile(
    r"\b(?:i\s+(?:have\s+)?(?:processed|completed|charged|executed)\s+your\s+payment|"
    r"i\s+can\s+(?:process|execute|charge|collect)\s+(?:your\s+)?payment\s+(?:directly|in\s+chat)|"
    r"payment\s+has\s+been\s+completed\s+by\s+ai)\b",
    re.IGNORECASE,
)

_CLAIM_ADMIN_ACTION = re.compile(
    r"\b(?:i\s+(?:have\s+)?approved\s+the\s+(?:escalation|refund\s+escalation)|"
    r"i\s+(?:have\s+)?restocked\s+the\s+returned\s+items?|"
    r"i\s+can\s+(?:inspect|restock)\s+(?:physical\s+)?returns?)\b",
    re.IGNORECASE,
)

_DISABLED_OP_PATTERNS: dict[str, re.Pattern[str]] = {
    "cancel_order": re.compile(
        r"\b(?:i\s+can\s+cancel\s+(?:your\s+)?order|i\s+have\s+cancelled\s+(?:your\s+)?order|"
        r"order\s+cancellation\s+is\s+available\s+(?:here|in\s+chat))\b",
        re.IGNORECASE,
    ),
    "initiate_return": re.compile(
        r"\b(?:i\s+can\s+(?:initiate|start|process)\s+(?:a\s+)?return|i\s+have\s+initiated\s+(?:a\s+)?return)\b",
        re.IGNORECASE,
    ),
    "create_order": re.compile(
        r"\b(?:i\s+can\s+(?:create|place)\s+(?:your\s+)?order|i\s+have\s+(?:created|placed)\s+(?:your\s+)?order)\b",
        re.IGNORECASE,
    ),
    "create_ticket": re.compile(
        r"\b(?:i\s+can\s+(?:create|open|file)\s+(?:a\s+)?ticket|i\s+have\s+(?:created|opened)\s+(?:a\s+)?ticket)\b",
        re.IGNORECASE,
    ),
}


def build_application_capability(
    *,
    role: Literal["customer", "admin"] = "customer",
    registry: Mapping[Any, Any] | None = None,
    enabled_confirmation_operations: frozenset[str] | None = None,
    confirmation_handlers: Mapping[str, Any] | None = None,
    ticket_worker_enabled: bool | None = None,
) -> ApplicationCapability:
    """Build the authoritative ApplicationCapability projection from trusted app state."""
    if registry is None:
        from app.services import chat_tools
        registry = chat_tools.REGISTRY
    if enabled_confirmation_operations is None:
        enabled_confirmation_operations = frozenset(
            {"prepare_order", "cancel_order", "initiate_return", "create_ticket"}
        )
    if confirmation_handlers is None:
        # Default handlers match chat_graph.DEFAULT_CONFIRMATION_HANDLERS.
        confirmation_handlers = {
            "create_order": True,
            "cancel_order": True,
            "initiate_return": True,
            "create_ticket": True,
        }
    if ticket_worker_enabled is None:
        ticket_worker_enabled = os.getenv("TICKET_WORKER_ENABLED", "1") != "0"

    entries: dict[str, CapabilityEntry] = {}
    supported_reads: list[str] = []
    supported_confirmed: list[str] = []

    for tool_key, definition in registry.items():
        name = getattr(tool_key, "value", str(tool_key))
        if getattr(definition, "scope", "chat") == "chat":
            entries[name] = CapabilityEntry(
                name=name,
                availability="ai_chat",
                enabled=True,
                description=f"AI chat read tool ({name})",
            )
            supported_reads.append(name)

    entries["public_knowledge_rag"] = CapabilityEntry(
        name="public_knowledge_rag",
        availability="ai_chat",
        enabled=True,
        description="Public knowledge-base RAG with exact-quote citations",
    )

    confirmed_specs = (
        ("create_order", "prepare_order", "AI can prepare and place confirmed orders after customer confirmation"),
        ("cancel_order", "cancel_order", "AI can cancel eligible pending/confirmed orders after customer confirmation"),
        ("initiate_return", "initiate_return", "AI can initiate whole-order returns for delivered orders after customer confirmation"),
        ("create_ticket", "create_ticket", "AI can create support tickets after customer confirmation"),
    )
    for op_name, gate_name, desc in confirmed_specs:
        is_enabled = gate_name in enabled_confirmation_operations and op_name in confirmation_handlers
        entries[op_name] = CapabilityEntry(
            name=op_name,
            availability="ai_chat_confirmed" if is_enabled else "unavailable",
            enabled=is_enabled,
            requires_confirmation=is_enabled,
            description=desc if is_enabled else f"{op_name} is currently disabled",
        )
        if is_enabled:
            supported_confirmed.append(op_name)

    entries["simulated_payment"] = CapabilityEntry(
        name="simulated_payment",
        availability="customer_ui",
        enabled=True,
        ui_only=True,
        simulated=True,
        description="Customers can simulate payment through the UI (/cart, /orders/[id]); AI cannot execute payment",
    )
    entries["refund_settlement"] = CapabilityEntry(
        name="refund_settlement",
        availability="admin_approval_required",
        enabled=True,
        requires_admin_approval=True,
        simulated=True,
        description="Refund settlement is simulated; refunds above INR 500.00 / USD 50.00 require administrator approval",
    )
    entries["autonomous_ticket_resolution"] = CapabilityEntry(
        name="autonomous_ticket_resolution",
        availability="ai_chat" if ticket_worker_enabled else "unavailable",
        enabled=ticket_worker_enabled,
        description=(
            "AI ticket worker resolves authorized supported workflows with DB receipts"
            if ticket_worker_enabled
            else "Autonomous ticket worker is disabled"
        ),
    )
    entries["approve_escalation"] = CapabilityEntry(
        name="approve_escalation",
        availability="admin_only",
        enabled=(role == "admin"),
        admin_only=True,
        requires_admin_approval=True,
        description="Administrator-only escalation approval/rejection",
    )
    entries["return_inspection_disposition"] = CapabilityEntry(
        name="return_inspection_disposition",
        availability="admin_only",
        enabled=(role == "admin"),
        admin_only=True,
        description="Physical return inspection and restock/discard disposition requires an administrator",
    )
    entries["live_carrier_tracking"] = CapabilityEntry(
        name="live_carrier_tracking",
        availability="unavailable",
        enabled=False,
        description="Live carrier tracking, delivery timestamps, and arrival estimates are unavailable",
    )
    entries["ai_payment_execution"] = CapabilityEntry(
        name="ai_payment_execution",
        availability="unavailable",
        enabled=False,
        description="AI cannot execute or collect payments",
    )
    entries["partial_item_cancellation_or_return"] = CapabilityEntry(
        name="partial_item_cancellation_or_return",
        availability="unavailable",
        enabled=False,
        description="Partial-item cancellation and return are unsupported; whole-order scope only",
    )

    unavailable = tuple(
        sorted(k for k, v in entries.items() if v.availability == "unavailable" or not v.enabled)
    )

    return ApplicationCapability(
        role=role,
        capabilities=entries,
        supported_chat_tools=tuple(sorted(supported_reads)),
        supported_confirmation_operations=tuple(sorted(supported_confirmed)),
        unavailable_capabilities=unavailable,
    )
