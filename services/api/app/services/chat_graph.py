"""Chat execution; checkpoints never contain authorization or model data."""

import asyncio
import json
import logging
import re
import unicodedata
import uuid
from dataclasses import dataclass
from enum import Enum
from functools import wraps
from typing import Literal, TypedDict

from fastapi import HTTPException
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langsmith import tracing_context
from psycopg import Error
from psycopg_pool import PoolClosed, PoolTimeout, TooManyRequests

from app.core.observability import provider_metrics
from app.repositories import checkpoints, conversation_memory, messages, products
from app.schemas.rag import validate_rag_query
from app.services import (
    chat_selection, chat_synthesis, chat_tools, ownership, plan_resolver, rag, rag_policy, structured_planner, tickets,
)
from app.services.ai_context import (
    AICapability, AIContext, AIContextError, ConversationScopeDenied, build_customer_request_context,
)
from app.services.chat_intent import social_reply
from app.services.conversation_memory import (
    MemoryWork, classification_history, is_referential, normalized_policy_followup, observe,
    reformulate, stored_topics, summarize,
)
from app.services.generation import RagAnswer
from app.services.rag_prompt import INSUFFICIENT_EVIDENCE_MESSAGE


logger = logging.getLogger(__name__)

_DB_ERRORS = (Error, PoolClosed, PoolTimeout, TooManyRequests)
_CHAT_ERRORS = frozenset({
    "Conversation not found", "Insufficient permissions",
    rag.DETAIL_KB_UNAVAILABLE, rag.DETAIL_KB_NOT_CONFIGURED,
    rag.DETAIL_GENERATION_UNAVAILABLE, rag.DETAIL_GENERATION_NOT_CONFIGURED,
    rag.DETAIL_REQUEST_TIMEOUT, rag.DETAIL_CAPACITY,
})


class CheckpointUnavailable(Exception):
    """An owned checkpoint operation did not complete."""


MAX_RECENT_ENTITIES = 5
MAX_ACTIVE_TOPIC_BYTES = 96
MAX_SUMMARY_TOPICS = 12


class RecentEntity(TypedDict):
    type: Literal["order", "product", "ticket"]
    id: str


class AgentState(TypedDict):
    schema_version: Literal[3]
    user_message_id: str
    attempt_id: str
    stage: Literal["start", "loaded", "prepared", "classified", "handled", "synthesized", "validated"]
    active_topic: str | None
    active_order_id: str | None
    active_product_id: str | None
    active_ticket_id: str | None
    recent_entities: list[RecentEntity]
    conversation_summary: list[str]
    context_message_id: str
    ordered_reference: tuple[str, tuple[str | None, ...]] | None


_ACTIVE_FIELDS = {"order": "active_order_id", "product": "active_product_id", "ticket": "active_ticket_id"}


class ReplyTemplate(Enum):
    PRODUCT = "I couldn’t identify a supported catalog lookup. See Products (/products)."
    ORDER = "I can’t perform that order request in chat. See Orders (/orders) for your order details."
    TICKET = (
        "I can’t perform that ticket request in chat. See My Tickets (/tickets) for status, "
        "or use Create ticket to review and submit a support request yourself."
    )
    REFUND = (
        "I can’t approve or process a refund or start a return in chat. "
        "See Orders (/orders) for order details or use the support form (/tickets/new)."
    )
    GREETING = "Hello! How can I help with ShopPilot?"
    THANKS = "You’re welcome!"
    CHITCHAT = "I’m here to help with ShopPilot. What can I help you with?"
    CLARIFY = "Could you clarify the one ShopPilot question or request you’d like help with?"
    PRODUCT_TARGET = chat_selection.PRODUCT_CLARIFICATION
    RECORD = "Which record do you mean? Specify its identifier or position in the previous result."
    REFUND_STATUS = "I don’t have access to refund status. See Orders (/orders) or contact support (/tickets/new)."
    PURCHASE = (
        "I can’t place orders or perform checkout in chat. "
        "You can purchase products through the product catalogue (/products) and shopping cart (/cart)."
    )
    UNSUPPORTED = chat_tools._FAILURE_TEXT["unsupported"]


@dataclass(frozen=True, slots=True)
class Grounded:
    answer: RagAnswer


@dataclass(frozen=True, slots=True)
class Abstention:
    pass


@dataclass(frozen=True, slots=True)
class ResolutionNotice:
    text: str
    outcome: str


type HandlerResponse = Grounded | Abstention | ReplyTemplate | ResolutionNotice | chat_tools.BusinessResponse
type Route = Literal[
    "knowledge", "product", "order", "ticket", "refund", "purchase",
    "chitchat", "clarify", "unsupported", "resolution_failure",
]

_TEMPLATES = {
    "product": {ReplyTemplate.PRODUCT, ReplyTemplate.PRODUCT_TARGET},
    "order": {ReplyTemplate.ORDER, ReplyTemplate.CLARIFY, ReplyTemplate.RECORD},
    "ticket": {ReplyTemplate.TICKET, ReplyTemplate.CLARIFY, ReplyTemplate.RECORD},
    "refund": {ReplyTemplate.REFUND, ReplyTemplate.REFUND_STATUS, ReplyTemplate.CLARIFY, ReplyTemplate.RECORD},
    "purchase": {ReplyTemplate.PURCHASE},
    "chitchat": {ReplyTemplate.GREETING, ReplyTemplate.THANKS, ReplyTemplate.CHITCHAT},
    "clarify": {ReplyTemplate.CLARIFY, ReplyTemplate.PRODUCT_TARGET, ReplyTemplate.RECORD},
    "unsupported": {ReplyTemplate.UNSUPPORTED},
}

_GENERATED_LINK_OR_MARKUP = re.compile(
    r"\b(?:[a-z][a-z0-9+.-]*://|mailto:|tel:|javascript:|data:)"
    r"|\b(?:[a-z0-9][a-z0-9-]*\.)+[a-z]{2,63}\b"
    r"|(?<!\S)//?[a-z0-9]|\[[^\]\n]+\]\s*\(|<[!/?a-z]",
    re.IGNORECASE,
)


@dataclass(slots=True)
class Execution:
    pool: object
    embedding_provider: object
    scope: dict
    message_id: uuid.UUID
    work: MemoryWork
    answer: RagAnswer | None = None
    authorization: AIContext | None = None
    fast_social: Literal["greeting", "thanks"] | None = None
    classifier_history: str = ""
    reference_kind: str | None = None
    previous_reference: tuple[str, tuple[uuid.UUID | None, ...]] | None = None
    stale_active_types: frozenset[str] = frozenset()
    active_topic: str | None = None
    planner_result: structured_planner.PlannerResult | None = None
    resolution: plan_resolver.PlanResolutionResult | None = None
    route: Route | None = None
    response: HandlerResponse | None = None
    synthesized_text: str | None = None
    business_evidence: chat_tools.Evidence | None = None
    business_reference_kind: str | None = None
    business_reference_ids: tuple[uuid.UUID, ...] = ()
    attempt_id: uuid.UUID | None = None
    selected_product_id: uuid.UUID | None = None
    selected_product: dict[str, str] | None = None


def _observe_checkpoint(stage):
    def decorate(function):
        @wraps(function)
        async def observed(*args, **kwargs):
            try:
                result = await function(*args, **kwargs)
            except asyncio.CancelledError:
                observe(stage, "cancelled")
                raise
            except Exception:
                observe(stage, "failed")
                raise CheckpointUnavailable("Checkpoint operation failed") from None
            observe(stage, "ok")
            return result
        return observed
    return decorate


class ChatSaver(AsyncPostgresSaver):
    aget_tuple = _observe_checkpoint("checkpoint_read")(AsyncPostgresSaver.aget_tuple)
    aput_writes = _observe_checkpoint("checkpoint_write")(AsyncPostgresSaver.aput_writes)

    @_observe_checkpoint("checkpoint_write")
    async def aput(self, config, checkpoint, metadata, new_versions):
        return await super().aput(
            config, checkpoint, metadata | {checkpoints.GRAPH_VERSION_KEY: checkpoints.GRAPH_VERSION},
            new_versions,
        )


def _safe_node(function):
    @wraps(function)
    async def run(state: AgentState, runtime: Runtime[Execution]):
        # LangGraph may serialize a pending __error__ write. Keep exceptions
        # that cross the graph boundary free of provider/SQL payloads and causes.
        try:
            return await function(state, runtime)
        except HTTPException as exc:
            if isinstance(exc.detail, str) and exc.detail in _CHAT_ERRORS:
                raise HTTPException(exc.status_code, exc.detail) from None
            raise RuntimeError("Chat graph node failed") from None
        except asyncio.CancelledError:
            raise
        except CheckpointUnavailable:
            raise
        except _DB_ERRORS:
            raise CheckpointUnavailable("Chat database unavailable") from None
        except Exception:
            raise RuntimeError("Chat graph node failed") from None
    return run


async def _read_memory(execution: Execution, *, include_older: bool) -> None:
    work = execution.work
    try:
        async with asyncio.timeout(2):
            async with execution.pool.connection() as conn, conn.cursor() as cursor:
                await cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                work.summary, work.recent, work.older = await conversation_memory.load(
                    cursor, execution.scope, work.cutoff, include_older=include_older,
                )
    except (TimeoutError, *_DB_ERRORS):
        observe("memory_load", "fallback")
    except asyncio.CancelledError:
        observe("memory_load", "cancelled")
        raise
    else:
        observe("memory_load", "ok")


def _parse_uuid(value: object) -> uuid.UUID | None:
    if not isinstance(value, str):
        return None
    try:
        return uuid.UUID(value.strip())
    except ValueError:
        return None


def _normalize_uuid_str(value: object) -> str | None:
    parsed = _parse_uuid(value)
    return str(parsed) if parsed is not None else None


def _normalize_topic(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split())
    if not cleaned or any(unicodedata.category(ch).startswith("C") for ch in cleaned):
        return None
    if len(cleaned.encode("utf-8")) > MAX_ACTIVE_TOPIC_BYTES:
        return None
    return cleaned


def _normalize_recent_entities(value: object) -> list[RecentEntity]:
    if not isinstance(value, list):
        return []
    normalized: list[RecentEntity] = []
    seen: set[tuple[str, str]] = set()
    for item in value:
        if not isinstance(item, dict):
            continue
        entity_type = item.get("type")
        entity_id = _normalize_uuid_str(item.get("id"))
        if not isinstance(entity_type, str) or entity_type not in _ACTIVE_FIELDS or entity_id is None:
            continue
        key = (entity_type, entity_id)
        if key in seen:
            continue
        seen.add(key)
        normalized.append({"type": entity_type, "id": entity_id})
        if len(normalized) >= MAX_RECENT_ENTITIES:
            break
    return normalized


def _normalize_summary(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    topics: list[str] = []
    seen: set[str] = set()
    for item in value:
        topic = _normalize_topic(item)
        if topic is None:
            continue
        key = topic.casefold()
        if key in seen:
            continue
        seen.add(key)
        topics.append(topic)
        if len(topics) >= MAX_SUMMARY_TOPICS:
            break
    return topics


async def _verify_persisted_entity(
    cursor, auth: AIContext, entity_type: Literal["order", "product", "ticket"], entity_id: uuid.UUID,
) -> bool:
    capability = {
        "order": AICapability.READ_ORDER,
        "product": AICapability.SEARCH_PRODUCTS,
        "ticket": AICapability.READ_TICKET,
    }[entity_type]
    if not auth.has_capability(capability):
        return False
    try:
        if entity_type == "product":
            return await products.get_product_by_id(cursor, product_id=entity_id) is not None
        if entity_type == "order":
            await ownership.assert_can_access_order(
                cursor, user_id=auth.customer_id, order_id=entity_id, customer_view=True,
            )
            return True
        await tickets.get_ticket(
            cursor, user_id=auth.customer_id, ticket_id=entity_id, customer_view=True, summary_only=True,
        )
        return True
    except HTTPException:
        return False
    except (TimeoutError, *_DB_ERRORS):
        raise CheckpointUnavailable("Chat database unavailable") from None


@_safe_node
async def load_and_authorize(state: AgentState, runtime: Runtime[Execution]):
    execution = runtime.context
    work = execution.work
    if state["user_message_id"] != str(execution.message_id):
        raise RuntimeError("Graph input did not match the committed message")

    active_topic = _normalize_topic(state.get("active_topic"))
    raw_order_id = _normalize_uuid_str(state.get("active_order_id"))
    raw_product_id = _normalize_uuid_str(state.get("active_product_id"))
    raw_ticket_id = _normalize_uuid_str(state.get("active_ticket_id"))
    raw_recent = _normalize_recent_entities(state.get("recent_entities"))
    conversation_summary = _normalize_summary(state.get("conversation_summary"))

    async with execution.pool.connection() as conn, conn.cursor() as cursor:
        if execution.authorization is None:
            try:
                execution.authorization = await build_customer_request_context(
                    cursor, user_id=execution.scope["customer"],
                    conversation_id=execution.scope["conversation"],
                )
            except ConversationScopeDenied:
                raise HTTPException(404, "Conversation not found") from None
            except AIContextError:
                raise HTTPException(403, "Insufficient permissions") from None
        elif (
            not isinstance(execution.authorization, AIContext)
            or execution.authorization.customer_id != execution.scope["customer"]
            or execution.authorization.conversation_id != execution.scope["conversation"]
        ):
            raise HTTPException(403, "Insufficient permissions")

        row = await messages.get_owned_message(
            cursor, conversation_id=execution.scope["conversation"],
            user_id=execution.scope["customer"], message_id=execution.message_id,
        )
        if row is None or row["role"] != "user" or row["content"] != work.question:
            raise HTTPException(404, "Conversation not found")
        work.cutoff = conversation_memory.message_key(row)
        if "context_message_id" in state:
            source_id = _parse_uuid(state["context_message_id"])
            source = await messages.get_owned_reply(
                cursor, conversation_id=execution.scope["conversation"],
                user_id=execution.scope["customer"], reply_to_message_id=source_id,
            ) if source_id else None
            if source is None or conversation_memory.message_key(source) >= work.cutoff:
                active_topic, conversation_summary, raw_recent = None, [], []
                raw_order_id = raw_product_id = raw_ticket_id = None
                state = {}

        verified_cache: dict[tuple[str, str], bool] = {}

        async def _is_valid(entity_type: Literal["order", "product", "ticket"], entity_id_str: str | None) -> str | None:
            if entity_id_str is None:
                return None
            key = (entity_type, entity_id_str)
            if key not in verified_cache:
                verified_cache[key] = await _verify_persisted_entity(
                    cursor, execution.authorization, entity_type, uuid.UUID(entity_id_str),
                )
            return entity_id_str if verified_cache[key] else None

        active_order_id = await _is_valid("order", raw_order_id)
        active_product_id = await _is_valid("product", raw_product_id)
        active_ticket_id = await _is_valid("ticket", raw_ticket_id)
        execution.stale_active_types = frozenset(
            kind for kind, original, verified in (
                ("order", raw_order_id, active_order_id), ("product", raw_product_id, active_product_id),
                ("ticket", raw_ticket_id, active_ticket_id),
            ) if original is not None and verified is None
        )
        recent_entities: list[RecentEntity] = []
        for entry in raw_recent:
            if await _is_valid(entry["type"], entry["id"]) is not None:
                recent_entities.append(entry)

        if execution.work.product_id is not None:
            try:
                async with asyncio.timeout(.75):
                    product_row = await products.get_product_by_id(
                        cursor, product_id=execution.work.product_id,
                    )
            except (TimeoutError, *_DB_ERRORS):
                observe("memory_load", "fallback")
            else:
                if product_row is not None:
                    execution.selected_product_id = product_row["id"]
                    execution.selected_product = {
                        "sku": product_row["sku"],
                        "name": product_row["name"],
                    }

        execution.fast_social = social_reply(work.question)
        if execution.fast_social is None:
            ref_row = state.get("ordered_reference")
            if "ordered_reference" not in state:
                ref_row = await conversation_memory.previous_business_reference(cursor, execution.scope, work.cutoff)
            if (
                isinstance(ref_row, (list, tuple)) and len(ref_row) == 2
                and isinstance(ref_row[0], str) and ref_row[0] in plan_resolver.REFERENCE_TYPES
                and isinstance(ref_row[1], (list, tuple)) and ref_row[1]
            ):
                kind = ref_row[0]
                entity_type = plan_resolver.REFERENCE_TYPES[kind]
                verified = []
                for raw in ref_row[1][:10]:
                    value = _normalize_uuid_str(str(raw))
                    valid = await _is_valid(entity_type, value)
                    # Keep unavailable slots so later positions do not move.
                    verified.append(_parse_uuid(valid))
                execution.previous_reference = (kind, tuple(verified))
                if any(verified):
                    execution.reference_kind = kind

    execution.active_topic = active_topic
    if execution.fast_social is None:
        await _read_memory(execution, include_older=is_referential(work.question))
        memory_topics = stored_topics(execution.work)
        if memory_topics:
            conversation_summary = _normalize_summary(memory_topics + conversation_summary)
        execution.classifier_history = classification_history(execution.work)
        if execution.reference_kind:
            history = json.loads(execution.classifier_history)
            history["verified_reference_kind"] = execution.reference_kind
            execution.classifier_history = json.dumps(history, ensure_ascii=False, separators=(",", ":"))
        if execution.selected_product is not None:
            history = json.loads(execution.classifier_history)
            history["selected_product"] = execution.selected_product
            execution.classifier_history = json.dumps(history, ensure_ascii=False, separators=(",", ":"))
    return {
        "stage": "prepared",
        "active_topic": active_topic,
        "active_order_id": active_order_id,
        "active_product_id": active_product_id,
        "active_ticket_id": active_ticket_id,
        "recent_entities": recent_entities,
        "conversation_summary": conversation_summary,
        **({"ordered_reference": (
            execution.previous_reference[0], tuple(str(uid) if uid else None for uid in execution.previous_reference[1]),
        )} if execution.previous_reference is not None else {}),
    }


def _route_for_resolution(
    plan_intent: str,
    resolution: plan_resolver.PlanResolutionResult,
) -> Route:
    if resolution.status == "resolved":
        res_exec = resolution.execution
        if isinstance(res_exec, plan_resolver.ResolvedChitchatExecution):
            return "chitchat"
        if isinstance(res_exec, plan_resolver.ResolvedRagExecution):
            return "product" if plan_intent == "product" else "knowledge"
        if isinstance(res_exec, plan_resolver.ResolvedToolExecution):
            if plan_intent in {"product", "order", "ticket", "refund"}:
                return plan_intent
    if resolution.status == "clarify":
        return "clarify"
    if resolution.status == "unsupported":
        if plan_intent in {"order", "ticket", "refund", "purchase", "product"}:
            return plan_intent
        if plan_intent == "payment":
            return "purchase"
        return "unsupported"
    return "resolution_failure"


@_safe_node
async def plan_and_resolve(state: AgentState, runtime: Runtime[Execution]):
    execution = runtime.context
    if execution.authorization is None:
        raise RuntimeError("Chat authorization not initialized")
    work = execution.work
    active_order_id = _parse_uuid(state.get("active_order_id"))
    active_product_id = _parse_uuid(state.get("active_product_id"))
    active_ticket_id = _parse_uuid(state.get("active_ticket_id"))
    recent = _normalize_recent_entities(state.get("recent_entities"))
    verified_orders = {uuid.UUID(e["id"]) for e in recent if e["type"] == "order"}
    verified_products = {uuid.UUID(e["id"]) for e in recent if e["type"] == "product"}
    verified_tickets = {uuid.UUID(e["id"]) for e in recent if e["type"] == "ticket"}
    if active_order_id is not None:
        verified_orders.add(active_order_id)
    if active_product_id is not None:
        verified_products.add(active_product_id)
    if active_ticket_id is not None:
        verified_tickets.add(active_ticket_id)

    res_ctx = plan_resolver.PlanResolutionContext(
        question=work.question,
        cutoff=work.cutoff,
        selected_product_id=execution.selected_product_id,
        active_product_id=active_product_id,
        active_order_id=active_order_id,
        active_ticket_id=active_ticket_id,
        previous_reference=execution.previous_reference,
        verified_product_ids=frozenset(verified_products),
        verified_order_ids=frozenset(verified_orders),
        verified_ticket_ids=frozenset(verified_tickets),
        active_topic=execution.active_topic,
        stale_active_types=execution.stale_active_types,
        prior_reference_loaded=True,
        selected_product_unavailable=work.product_id is not None and execution.selected_product_id is None,
    )
    planner_result = await structured_planner.plan_request(
        work.provider,
        work.limiters,
        question=work.question,
        history=execution.classifier_history,
        selected_product_id=execution.selected_product_id,
        selected_product=execution.selected_product,
        verified_reference_kind=execution.reference_kind,
        verified_context={
            "active_topic": res_ctx.active_topic,
            "active_entities": {kind: state[field] for kind, field in _ACTIVE_FIELDS.items() if state.get(field)},
            "recent_entities": recent,
            "previous_results": ({
                "kind": execution.previous_reference[0], "ids": execution.previous_reference[1],
            } if execution.previous_reference else None),
            "selected_product_unavailable": res_ctx.selected_product_unavailable,
            "conversation_summary": state.get("conversation_summary", []),
        },
        deadline_at=work.deadline_at,
    )
    execution.planner_result = planner_result
    if execution.pool is not None:
        async with execution.pool.connection() as conn, conn.cursor() as cursor:
            await cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            resolution = await plan_resolver.validate_and_resolve(
                cursor,
                plan=planner_result.plan,
                context=execution.authorization,
                resolution_context=res_ctx,
            )
    else:
        resolution = await plan_resolver.validate_and_resolve(
            None,
            plan=planner_result.plan,
            context=execution.authorization,
            resolution_context=res_ctx,
        )
    execution.resolution = resolution
    execution.route = _route_for_resolution(planner_result.plan.intent, resolution)
    return {"stage": "classified"}


def _require(execution: Execution, capability: AICapability) -> AIContext:
    if execution.authorization is None:
        raise RuntimeError("Chat authorization not initialized")
    try:
        execution.authorization.require_capability(capability)
    except AIContextError:
        raise HTTPException(403, "Insufficient permissions") from None
    return execution.authorization


async def _answer_with_secured_rag(execution: Execution) -> Grounded | Abstention:
    authorization = _require(execution, AICapability.READ_PUBLIC_KNOWLEDGE)
    work = execution.work
    query = work.question
    plan = execution.planner_result.plan if execution.planner_result else None
    elapsed = normalized_policy_followup(query)
    if (
        execution.active_topic == "return policy" and plan is not None and plan.follow_up_to_previous
        and plan.intent == "knowledge" and elapsed is not None
    ):
        query = elapsed
        work.topic_hint = "return policy"
        work.retrieval_query = validate_rag_query(f"{query}\nReferenced topic: return policy")
        work.require_topic = True
    elif is_referential(work.question):
        await summarize(work)
        await reformulate(work)
    answer = await rag.answer_query(
        execution.pool, execution.embedding_provider, work.provider,
        query=query, user_role=authorization.actor_type, limiters=work.limiters,
        deadline_at=work.deadline_at, retrieval_query=work.retrieval_query,
        topic_hint=work.topic_hint, require_topic=work.require_topic, chat_scope=True,
    )
    if answer == RagAnswer(INSUFFICIENT_EVIDENCE_MESSAGE, ()):
        return Abstention()
    return Grounded(answer)


def _observe_handler(route: Route | None, outcome: str) -> None:
    try:
        provider_metrics.record_counter("chat_agent_handler_total", {"route": route, "outcome": outcome})
    except Exception:
        pass


def _handler(function):
    async def run(state: AgentState, runtime: Runtime[Execution]):
        execution = runtime.context
        try:
            execution.response = await function(execution)
        except asyncio.CancelledError:
            _observe_handler(execution.route, "cancelled")
            raise
        except Exception:
            _observe_handler(execution.route, "failed")
            raise
        return {"stage": "handled"}
    run.__name__ = function.__name__
    return _safe_node(run)


def _resolved_execution(execution: Execution) -> plan_resolver.ResolvedExecution | None:
    resolution = execution.resolution
    if resolution is None or resolution.status != "resolved":
        return None
    return resolution.execution


@_handler
async def handle_knowledge(execution: Execution):
    if not isinstance(_resolved_execution(execution), plan_resolver.ResolvedRagExecution):
        raise RuntimeError("Invalid knowledge handler state")
    return await _answer_with_secured_rag(execution)


async def _execute_resolved_tool(
    execution: Execution,
    res_exec: plan_resolver.ResolvedToolExecution,
):
    if execution.attempt_id is None:
        raise RuntimeError("Chat attempt not initialized")
    return await chat_tools.execute_read(
        execution.pool,
        tool=res_exec.tool,
        args=res_exec.arguments,
        intent=execution.route,
        scope=execution.scope,
        message_id=execution.message_id,
        attempt_id=execution.attempt_id,
        cutoff=execution.work.cutoff,
        question=execution.work.question,
        deadline_at=execution.work.deadline_at,
        selected_product_id=res_exec.resolved_entity_id if res_exec.tool is chat_tools.Tool.SEARCH_PRODUCTS else getattr(execution, "selected_product_id", None),
        context=execution.authorization,
        pre_resolved=True,
        search_flags=res_exec.search_flags,
    )


@_handler
async def handle_product(execution: Execution):
    res_exec = _resolved_execution(execution)
    if isinstance(res_exec, plan_resolver.ResolvedRagExecution):
        return await _answer_with_secured_rag(execution)
    if isinstance(res_exec, plan_resolver.ResolvedToolExecution):
        return await _execute_resolved_tool(execution, res_exec)
    if execution.resolution is not None and execution.resolution.status == "unsupported":
        return ReplyTemplate.PRODUCT
    return ReplyTemplate.PRODUCT_TARGET


@_handler
async def handle_order(execution: Execution):
    res_exec = _resolved_execution(execution)
    if isinstance(res_exec, plan_resolver.ResolvedToolExecution):
        return await _execute_resolved_tool(execution, res_exec)
    return ReplyTemplate.ORDER


@_handler
async def handle_ticket(execution: Execution):
    res_exec = _resolved_execution(execution)
    if isinstance(res_exec, plan_resolver.ResolvedToolExecution):
        return await _execute_resolved_tool(execution, res_exec)
    return ReplyTemplate.TICKET


@_handler
async def handle_refund(execution: Execution):
    res_exec = _resolved_execution(execution)
    if isinstance(res_exec, plan_resolver.ResolvedToolExecution):
        return await _execute_resolved_tool(execution, res_exec)
    if execution.resolution is not None and execution.resolution.operation == "get_refund_status":
        return ReplyTemplate.REFUND_STATUS
    return ReplyTemplate.REFUND


@_handler
async def handle_purchase(execution: Execution):
    return ReplyTemplate.PURCHASE


@_handler
async def handle_unsupported(execution: Execution):
    return ReplyTemplate.UNSUPPORTED


@_handler
async def handle_chitchat(execution: Execution):
    res_exec = _resolved_execution(execution)
    if isinstance(res_exec, plan_resolver.ResolvedChitchatExecution):
        if res_exec.reply_kind == "greeting":
            return ReplyTemplate.GREETING
        if res_exec.reply_kind == "thanks":
            return ReplyTemplate.THANKS
        return ReplyTemplate.CHITCHAT
    if execution.fast_social == "greeting":
        return ReplyTemplate.GREETING
    if execution.fast_social == "thanks":
        return ReplyTemplate.THANKS
    return ReplyTemplate.CHITCHAT


@_handler
async def handle_clarification(execution: Execution):
    _require(execution, AICapability.REQUEST_CLARIFICATION)
    resolution = execution.resolution
    if resolution is not None and resolution.message:
        if resolution.message == ReplyTemplate.PRODUCT_TARGET.value:
            return ReplyTemplate.PRODUCT_TARGET
        if resolution.message == ReplyTemplate.RECORD.value:
            return ReplyTemplate.RECORD
    return ReplyTemplate.CLARIFY


@_handler
async def handle_resolution_failure(execution: Execution):
    resolution = execution.resolution
    if resolution is None:
        raise RuntimeError("Missing resolution failure state")
    outcome = {
        "resource_unavailable": "business_unavailable",
        "denied": "denied",
        "invalid_parameters": "invalid_parameters",
        "unavailable": "unavailable",
    }.get(resolution.status, "business_unavailable")
    return ResolutionNotice(
        text=resolution.message or chat_tools.RESOURCE_UNAVAILABLE,
        outcome=outcome,
    )


_HANDLERS = {
    "knowledge": handle_knowledge,
    "product": handle_product,
    "order": handle_order,
    "ticket": handle_ticket,
    "refund": handle_refund,
    "purchase": handle_purchase,
    "chitchat": handle_chitchat,
    "clarify": handle_clarification,
    "unsupported": handle_unsupported,
    "resolution_failure": handle_resolution_failure,
}


def select_handler(state: AgentState, runtime: Runtime[Execution]) -> Route:
    route = runtime.context.route
    if route not in _HANDLERS:
        raise RuntimeError("Invalid chat route")
    return route


@_safe_node
async def synthesize_response(state: AgentState, runtime: Runtime[Execution]):
    execution = runtime.context
    if isinstance(execution.response, chat_tools.BusinessResponse):
        work = execution.work
        unavailable_facts = (
            execution.response.tool is chat_tools.Tool.GET_ORDER
            and execution.response.result.outcome == "ok"
            and chat_selection.unavailable_order_facts(chat_selection.normalized_request(work.question))
        )
        context_data = {}
        if execution.classifier_history:
            try:
                context_data = json.loads(execution.classifier_history)
            except ValueError:
                context_data = {}
        execution.synthesized_text = await chat_synthesis.synthesize_business_response(
            work.provider,
            work.limiters,
            question=work.question,
            conversation_context=context_data,
            route=execution.route,
            response=execution.response,
            deadline_at=work.deadline_at,
            unavailable_order_facts=unavailable_facts,
        )
    return {"stage": "synthesized"}


@_safe_node
async def validate_response(state: AgentState, runtime: Runtime[Execution]):
    execution = runtime.context
    response, route = execution.response, execution.route
    rag_route = isinstance(_resolved_execution(execution), plan_resolver.ResolvedRagExecution)
    transition = {}
    if rag_route and isinstance(response, Grounded) and response.answer.answer.strip() and response.answer.citations:
        if _GENERATED_LINK_OR_MARKUP.search(unicodedata.normalize("NFKC", response.answer.answer)):
            execution.answer = RagAnswer(INSUFFICIENT_EVIDENCE_MESSAGE, ())
            outcome = "abstained"
        else:
            execution.answer = response.answer
            outcome = "grounded"
            question = execution.work.question
            topic = "return policy" if (
                rag_policy.is_general_return_question(question) or execution.work.topic_hint == "return policy"
            ) else "knowledge"
            transition["active_topic"] = topic
            if state.get("ordered_reference"):
                transition["ordered_reference"] = None
    elif rag_route and isinstance(response, Abstention):
        if chat_selection.is_cancellation_info_question(chat_selection.normalized_request(execution.work.question)):
            execution.answer = RagAnswer(
                "I don't have enough information about order cancellation in the available ShopPilot documents, "
                "and order cancellation is not currently supported in chat.",
                (),
            )
        else:
            execution.answer = RagAnswer(INSUFFICIENT_EVIDENCE_MESSAGE, ())
        outcome = "abstained"
    elif isinstance(response, chat_tools.BusinessResponse):
        _, kind, ids = chat_tools.render(response, route)
        unavailable_facts = (
            response.tool is chat_tools.Tool.GET_ORDER
            and response.result.outcome == "ok"
            and chat_selection.unavailable_order_facts(chat_selection.normalized_request(execution.work.question))
        )
        text = execution.synthesized_text or chat_synthesis.deterministic_fallback(
            response, execution.work.question, unavailable_order_facts=unavailable_facts,
        )
        execution.answer = RagAnswer(text, ())
        execution.business_evidence = response.evidence if ids else None
        execution.business_reference_kind = kind
        execution.business_reference_ids = ids
        counted_records = response.tool in {chat_tools.Tool.LIST_ORDERS, chat_tools.Tool.LIST_TICKETS} and (
            chat_synthesis._COUNT_Q.search(execution.work.question) is not None
        )
        if response.result.outcome == "ok" and not counted_records:
            if response.tool is chat_tools.Tool.SEARCH_PRODUCTS:
                kind = "product_list"
                ids = tuple(row.id for row in response.result.payload.rows)
            if kind and ids:
                entity_type = plan_resolver.REFERENCE_TYPES[kind]
                refs = [{"type": entity_type, "id": str(value)} for value in ids]
                single = len(refs) == 1 and not response.truncated
                transition.update({
                    "active_topic": entity_type,
                    _ACTIVE_FIELDS[entity_type]: refs[0]["id"] if single else None,
                    "recent_entities": _normalize_recent_entities(refs + state.get("recent_entities", [])),
                    "ordered_reference": (kind, tuple(ref["id"] for ref in refs)),
                })
        outcome = {"ok": "business", "incomplete": "business_incomplete"}.get(
            response.result.outcome, "business_unavailable",
        )
    elif isinstance(response, ReplyTemplate) and response in _TEMPLATES.get(route, ()):
        execution.answer = RagAnswer(response.value, ())
        outcome = {"chitchat": "chitchat", "clarify": "clarified"}.get(route, "limited")
        if route == "chitchat" and state.get("ordered_reference"):
            transition["ordered_reference"] = None
    elif isinstance(response, ResolutionNotice) and route == "resolution_failure":
        execution.answer = RagAnswer(response.text, ())
        outcome = response.outcome
    else:
        _observe_handler(route, "failed")
        raise RuntimeError("Invalid chat handler response")
    _observe_handler(route, outcome)
    if "active_topic" in transition:
        transition["conversation_summary"] = _normalize_summary(
            [transition["active_topic"], *state.get("conversation_summary", [])],
        )
    if transition or state.get("context_message_id") or state.get("ordered_reference"):
        transition["context_message_id"] = str(execution.message_id)
    return {"stage": "validated", **transition}


class ChatGraph:
    def __init__(self, checkpoint_pool):
        self.pool = checkpoint_pool
        builder = StateGraph(AgentState, context_schema=Execution)
        previous = START
        for node in (load_and_authorize, plan_and_resolve):
            builder.add_node(node.__name__, node)
            builder.add_edge(previous, node.__name__)
            previous = node.__name__
        builder.add_node("synthesize_response", synthesize_response)
        builder.add_node("validate_response", validate_response)
        for handler in _HANDLERS.values():
            builder.add_node(handler.__name__, handler)
            builder.add_edge(handler.__name__, "synthesize_response")
        builder.add_conditional_edges(
            previous, select_handler, {route: handler.__name__ for route, handler in _HANDLERS.items()},
        )
        builder.add_edge("synthesize_response", "validate_response")
        builder.add_edge("validate_response", END)
        self.graph = builder.compile(
            checkpointer=ChatSaver(
                checkpoint_pool, serde=JsonPlusSerializer(
                    pickle_fallback=False, allowed_json_modules=None, allowed_msgpack_modules=None,
                )
            ),
            debug=False,
        )

    async def run(self, execution: Execution) -> RagAnswer:
        scope = execution.scope
        async with execution.pool.connection() as conn, conn.cursor() as cursor:
            thread_id = await checkpoints.owned_thread(
                cursor, conversation_id=scope["conversation"], customer_id=scope["customer"],
            )
        if thread_id is None:
            raise HTTPException(404, "Conversation not found")

        try:
            reset = await checkpoints.compact(self.pool, thread_id, schema_version=checkpoints.GRAPH_VERSION)
        except asyncio.CancelledError:
            observe("checkpoint_compact", "cancelled")
            raise
        except _DB_ERRORS:
            observe("checkpoint_compact", "failed")
            raise CheckpointUnavailable("Checkpoint compaction failed") from None
        observe("checkpoint_compact", "reset" if reset else "ok")

        execution.attempt_id = uuid.uuid4()
        initial: AgentState = {
            "schema_version": checkpoints.GRAPH_VERSION,
            "user_message_id": str(execution.message_id),
            "attempt_id": str(execution.attempt_id),
            "stage": "start",
        }
        try:
            with tracing_context(enabled=False):
                result = await self.graph.ainvoke(
                    initial,
                    {"configurable": {"thread_id": thread_id}, "recursion_limit": 8,
                     "metadata": {"context_pending": True}},
                    context=execution, durability="sync",
                )
            if (
                not isinstance(result, dict)
                or result.get("schema_version") != checkpoints.GRAPH_VERSION
                or result.get("user_message_id") != str(execution.message_id)
                or result.get("attempt_id") != str(execution.attempt_id)
                or result.get("stage") != "validated"
                or execution.answer is None
            ):
                raise RuntimeError("Graph output did not match the current attempt")
        except asyncio.CancelledError:
            observe("graph", "cancelled")
            raise
        except Exception:
            observe("graph", "failed")
            raise
        observe("graph", "ok")
        return execution.answer
