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
from app.services import chat_selection, chat_synthesis, chat_tools, plan_resolver, rag, structured_planner
from app.services.ai_context import (
    AICapability, AIContext, AIContextError, ConversationScopeDenied, build_customer_request_context,
)
from app.services.chat_intent import social_reply
from app.services.conversation_memory import (
    MemoryWork, classification_history, is_referential, observe, reformulate, summarize,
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


class AgentState(TypedDict):
    schema_version: Literal[2]
    user_message_id: str
    attempt_id: str
    stage: Literal["start", "loaded", "prepared", "classified", "handled", "synthesized", "validated"]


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

_REFERENCE_HINT = re.compile(
    r"\b(?:it|that|this|one|first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth"
    r"|number [0-9]+|[0-9]+(?:st|nd|rd|th))\b|#[0-9]+\b"
)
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
    reference_count: int = 0
    previous_reference: tuple[str, tuple[uuid.UUID, ...]] | None = None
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


@_safe_node
async def load_verified_memory(state: AgentState, runtime: Runtime[Execution]):
    execution = runtime.context
    work = execution.work
    if state["user_message_id"] != str(execution.message_id):
        raise RuntimeError("Graph input did not match the committed message")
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
        row = await messages.get_owned_message(
            cursor, conversation_id=execution.scope["conversation"],
            user_id=execution.scope["customer"], message_id=execution.message_id,
        )
        if row is None or row["role"] != "user" or row["content"] != work.question:
            raise HTTPException(404, "Conversation not found")
        work.cutoff = conversation_memory.message_key(row)

    execution.fast_social = social_reply(work.question)
    if execution.fast_social is None:
        await _read_memory(execution, include_older=is_referential(work.question))
    return {"stage": "loaded"}


@_safe_node
async def prepare_conversational_context(state: AgentState, runtime: Runtime[Execution]):
    execution = runtime.context
    if execution.fast_social is None:
        execution.classifier_history = classification_history(execution.work)
        text = chat_selection.normalized_request(execution.work.question)
        detail = chat_selection.business_detail(text, indirect=True)
        needs_prior_ref = (
            (detail is not None and detail[1].selector["by"] == "reference")
            or is_referential(execution.work.question)
            or bool(_REFERENCE_HINT.search(text))
        )
        if needs_prior_ref:
            try:
                async with asyncio.timeout(.75), execution.pool.connection() as conn, conn.cursor() as cursor:
                    row = await conversation_memory.previous_business_reference(
                        cursor, execution.scope, execution.work.cutoff,
                    )
            except (TimeoutError, *_DB_ERRORS):
                observe("memory_load", "fallback")
            else:
                if row and row[0] in {"order", "order_list", "ticket", "ticket_list"} and row[1]:
                    execution.reference_kind, execution.reference_count = row[0], len(row[1])
                    execution.previous_reference = (row[0], tuple(row[1]))
                    history = json.loads(execution.classifier_history)
                    history["verified_reference_kind"] = execution.reference_kind
                    execution.classifier_history = json.dumps(history, ensure_ascii=False, separators=(",", ":"))
        if execution.work.product_id is not None:
            try:
                async with asyncio.timeout(.75), execution.pool.connection() as conn, conn.cursor() as cursor:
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
                    history = json.loads(execution.classifier_history)
                    history["selected_product"] = execution.selected_product
                    execution.classifier_history = json.dumps(history, ensure_ascii=False, separators=(",", ":"))
    return {"stage": "prepared"}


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
    planner_result = await structured_planner.plan_request(
        work.provider,
        work.limiters,
        question=work.question,
        history=execution.classifier_history,
        selected_product_id=execution.selected_product_id,
        selected_product=execution.selected_product,
        verified_reference_kind=execution.reference_kind,
        deadline_at=work.deadline_at,
    )
    execution.planner_result = planner_result

    res_ctx = plan_resolver.PlanResolutionContext(
        question=work.question,
        cutoff=work.cutoff,
        selected_product_id=execution.selected_product_id,
        active_product_id=execution.selected_product_id,
        previous_reference=execution.previous_reference,
    )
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
    if is_referential(work.question):
        await summarize(work)
        await reformulate(work)
    answer = await rag.answer_query(
        execution.pool, execution.embedding_provider, work.provider,
        query=work.question, user_role=authorization.actor_type, limiters=work.limiters,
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
    if rag_route and isinstance(response, Grounded) and response.answer.answer.strip() and response.answer.citations:
        if _GENERATED_LINK_OR_MARKUP.search(unicodedata.normalize("NFKC", response.answer.answer)):
            execution.answer = RagAnswer(INSUFFICIENT_EVIDENCE_MESSAGE, ())
            outcome = "abstained"
        else:
            execution.answer = response.answer
            outcome = "grounded"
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
        outcome = {"ok": "business", "incomplete": "business_incomplete"}.get(
            response.result.outcome, "business_unavailable",
        )
    elif isinstance(response, ReplyTemplate) and response in _TEMPLATES.get(route, ()):
        execution.answer = RagAnswer(response.value, ())
        outcome = {"chitchat": "chitchat", "clarify": "clarified"}.get(route, "limited")
    elif isinstance(response, ResolutionNotice) and route == "resolution_failure":
        execution.answer = RagAnswer(response.text, ())
        outcome = response.outcome
    else:
        _observe_handler(route, "failed")
        raise RuntimeError("Invalid chat handler response")
    _observe_handler(route, outcome)
    return {"stage": "validated"}


class ChatGraph:
    def __init__(self, checkpoint_pool):
        self.pool = checkpoint_pool
        builder = StateGraph(AgentState, context_schema=Execution)
        previous = START
        for node in (load_verified_memory, prepare_conversational_context, plan_and_resolve):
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
            try:
                execution.authorization = await build_customer_request_context(
                    cursor, user_id=scope["customer"], conversation_id=scope["conversation"],
                )
            except ConversationScopeDenied:
                raise HTTPException(404, "Conversation not found") from None
            except AIContextError:
                raise HTTPException(403, "Insufficient permissions") from None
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
                    {"configurable": {"thread_id": thread_id}, "recursion_limit": 8},
                    context=execution, durability="sync",
                )
            if result != initial | {"stage": "validated"} or execution.answer is None:
                raise RuntimeError("Graph output did not match the current attempt")
        except asyncio.CancelledError:
            observe("graph", "cancelled")
            raise
        except Exception:
            observe("graph", "failed")
            raise
        observe("graph", "ok")
        return execution.answer
