"""Chat execution; checkpoints never contain authorization or model data."""

import asyncio
import json
import re
import unicodedata
import uuid
from dataclasses import dataclass
from enum import Enum
from functools import wraps
from typing import Literal, TypedDict

from fastapi import HTTPException
from pydantic import ValidationError
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langsmith import tracing_context
from psycopg import Error
from psycopg_pool import PoolClosed, PoolTimeout, TooManyRequests

from app.core.observability import provider_metrics
from app.repositories import checkpoints, conversation_memory, messages
from app.schemas import chat_tools as tool_schema
from app.services import chat_intent, chat_selection, chat_tools, rag
from app.services.ai_context import (
    AICapability, AIContext, AIContextError, ConversationScopeDenied, build_customer_request_context,
)
from app.services.conversation_memory import (
    MemoryWork, classification_history, is_referential, observe, reformulate, summarize,
)
from app.services.generation import RagAnswer
from app.services.rag_prompt import INSUFFICIENT_EVIDENCE_MESSAGE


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
    stage: Literal["start", "loaded", "prepared", "classified", "handled", "validated"]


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
    RECORD = "Which record do you mean? Specify its identifier or position in the previous result."
    REFUND_STATUS = "I don’t have access to refund status. See Orders (/orders) or contact support (/tickets/new)."


@dataclass(frozen=True, slots=True)
class Grounded:
    answer: RagAnswer


@dataclass(frozen=True, slots=True)
class Abstention:
    pass


type HandlerResponse = Grounded | Abstention | ReplyTemplate | chat_tools.BusinessResponse
type Route = Literal["knowledge", "product", "order", "ticket", "refund", "chitchat", "clarify"]

_TEMPLATES = {
    "product": {ReplyTemplate.PRODUCT},
    "order": {ReplyTemplate.ORDER, ReplyTemplate.CLARIFY, ReplyTemplate.RECORD},
    "ticket": {ReplyTemplate.TICKET, ReplyTemplate.CLARIFY, ReplyTemplate.RECORD},
    "refund": {ReplyTemplate.REFUND, ReplyTemplate.REFUND_STATUS, ReplyTemplate.CLARIFY, ReplyTemplate.RECORD},
    "chitchat": {ReplyTemplate.GREETING, ReplyTemplate.THANKS, ReplyTemplate.CHITCHAT},
    "clarify": {ReplyTemplate.CLARIFY},
}

# A classifier mistake must not turn a catalog lookup into a RAG answer.
# shortcut: only explicit generic care and sizing questions qualify; expand with a product evaluation set.
_GENERAL_PRODUCT_QUESTION = re.compile(
    r"(?:how (?:do|should|can) (?:i|you) (?:wash|clean|care for|dry|store) "
    r"(?:clothes|clothing|shoes|(?:cotton|wool|linen) (?:clothes|clothing|garments))"
    r"|how (?:do|should|can) i measure (?:myself|my (?:foot|feet|chest|waist|inseam))"
    r"(?: for (?:clothes|clothing|shoes|sizing))?)[?.!]*"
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
    decision: chat_intent.Decision | None = None
    route: Route | None = None
    response: HandlerResponse | None = None
    business_evidence: chat_tools.Evidence | None = None
    business_reference_kind: str | None = None
    business_reference_ids: tuple[uuid.UUID, ...] = ()
    attempt_id: uuid.UUID | None = None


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

    execution.fast_social = chat_intent.social_reply(work.question)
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
        if detail and detail[1].selector["by"] == "reference":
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
                    history = json.loads(execution.classifier_history)
                    history["verified_reference_kind"] = execution.reference_kind
                    execution.classifier_history = json.dumps(history, ensure_ascii=False, separators=(",", ":"))
    return {"stage": "prepared"}


@_safe_node
async def classify_intent(state: AgentState, runtime: Runtime[Execution]):
    execution = runtime.context
    work = execution.work
    if execution.fast_social is not None:
        decision = chat_intent.SupportDecision(intent="chitchat")
        chat_intent.observe_classification("fast_path")
    else:
        decision = await chat_intent.classify(
            work.provider, work.limiters, question=work.question,
            history=execution.classifier_history, deadline_at=work.deadline_at,
        )
    execution.decision = decision
    execution.route = decision.intent if decision.intent is not None else "clarify"
    text = chat_selection.normalized_request(work.question)
    action = chat_selection.unsupported_action(text)
    if chat_selection.conflicting_request(text, action or decision.intent):
        execution.route = "clarify"
    elif action:
        execution.route = action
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


@_handler
async def handle_knowledge(execution: Execution):
    return await _answer_with_secured_rag(execution)


async def _execute_operation(execution: Execution, tool: str, arguments):
    if execution.attempt_id is None:
        raise RuntimeError("Chat attempt not initialized")
    return await chat_tools.execute_read(
        execution.pool, tool=chat_tools.Tool(tool), args=arguments,
        intent=execution.route, scope=execution.scope, message_id=execution.message_id,
        attempt_id=execution.attempt_id, cutoff=execution.work.cutoff,
        question=execution.work.question, deadline_at=execution.work.deadline_at,
    )


def _detail_operation(execution: Execution, detail, expected_tool):
    intent = execution.route
    kind = "order" if intent == "refund" else intent
    if detail.kind not in {None, kind}:
        return ReplyTemplate.RECORD
    selector = detail.selector
    if selector["by"] == "reference":
        position = selector.get("position")
        if execution.reference_kind not in {kind, f"{kind}_list"} or (
            position is None and (execution.reference_kind != kind or execution.reference_count != 1)
        ) or (position is not None and not 1 <= position <= execution.reference_count):
            return ReplyTemplate.RECORD
    tool = expected_tool or ("get_ticket" if kind == "ticket" else "get_order")
    model = chat_tools.REGISTRY[chat_tools.Tool(tool)].input
    arguments = {"selector": selector}
    if detail.include_messages:
        if kind != "ticket":
            return ReplyTemplate.CLARIFY
        arguments["include_messages"] = True
    return tool, model.model_validate(arguments)


def _corroborated_business(execution: Execution, *, indirect: bool):
    text = chat_selection.normalized_request(execution.work.question)
    intent = execution.route
    if intent in {"order", "ticket"}:
        filters = chat_selection.list_request(text, intent, indirect=indirect)
        if filters is not None:
            if intent == "order":
                return "list_orders", tool_schema.OrderList.model_validate(filters)
            return "list_tickets", tool_schema.TicketList.model_validate(filters)
        detail = chat_selection.detail_request(text, indirect=indirect)
        if detail:
            return _detail_operation(execution, detail, None)
    elif candidate := chat_selection.refund_request(text, indirect=indirect):
        return _detail_operation(execution, candidate[1], candidate[0])
    return None


async def _business_or_template(execution: Execution, fallback: ReplyTemplate):
    work = execution.work
    intent = execution.route
    text = chat_selection.normalized_request(work.question)
    if chat_selection.unsupported_action(text):
        chat_intent.observe_selection("unsupported")
        return fallback
    if intent == "refund" and re.search(r"\b(?:refund status|status of (?:my |the )?refund|where is my refund)\b", text):
        chat_intent.observe_selection("unsupported")
        return ReplyTemplate.REFUND_STATUS
    try:
        direct = _corroborated_business(execution, indirect=False)
        expected = direct if direct is not None else _corroborated_business(execution, indirect=True)
    except ValidationError:
        chat_intent.observe_selection("ambiguous")
        return ReplyTemplate.CLARIFY
    if isinstance(expected, ReplyTemplate):
        chat_intent.observe_selection("ambiguous")
        return expected
    if direct is not None:
        tool, arguments = direct
        chat_intent.observe_selection("deterministic")
    else:
        # The graph already excludes the five-second final write reserve.
        # Leave three seconds for the read and one for cleanup and validation.
        selection_deadline = work.deadline_at - 4
        if selection_deadline - asyncio.get_running_loop().time() < 5:
            chat_intent.observe_selection("insufficient_budget")
            return ReplyTemplate.CLARIFY
        proposal = await chat_intent.select_operation(
            work.provider, work.limiters, intent=intent, question=work.question,
            reference_kind=execution.reference_kind, deadline_at=selection_deadline,
        )
        if isinstance(proposal, chat_intent.NoSelection):
            return ReplyTemplate.CLARIFY
        tool, arguments = proposal.tool, proposal.arguments
        if expected != (tool, arguments) or not chat_tools.corroborates(arguments, work.question):
            chat_intent.observe_selection("uncorroborated")
            return ReplyTemplate.CLARIFY
        chat_intent.observe_selection("model_selected")
    return await _execute_operation(execution, tool, arguments)


@_handler
async def handle_product(execution: Execution):
    decision = execution.decision
    question = " ".join(unicodedata.normalize("NFKC", execution.work.question).casefold().split())
    if (
        isinstance(decision, chat_intent.ProductDecision)
        and decision.product_scope == "general_information"
        and _GENERAL_PRODUCT_QUESTION.fullmatch(question)
    ):
        return await _answer_with_secured_rag(execution)
    if isinstance(decision, chat_intent.CatalogOperation):
        return await _execute_operation(execution, decision.tool, decision.arguments)
    return ReplyTemplate.PRODUCT


@_handler
async def handle_order(execution: Execution):
    return await _business_or_template(execution, ReplyTemplate.ORDER)


@_handler
async def handle_ticket(execution: Execution):
    return await _business_or_template(execution, ReplyTemplate.TICKET)


@_handler
async def handle_refund(execution: Execution):
    return await _business_or_template(execution, ReplyTemplate.REFUND)


@_handler
async def handle_chitchat(execution: Execution):
    if execution.fast_social == "greeting":
        return ReplyTemplate.GREETING
    if execution.fast_social == "thanks":
        return ReplyTemplate.THANKS
    return ReplyTemplate.CHITCHAT


@_handler
async def handle_clarification(execution: Execution):
    _require(execution, AICapability.REQUEST_CLARIFICATION)
    return ReplyTemplate.CLARIFY


_HANDLERS = {
    "knowledge": handle_knowledge, "product": handle_product, "order": handle_order,
    "ticket": handle_ticket, "refund": handle_refund, "chitchat": handle_chitchat,
    "clarify": handle_clarification,
}


def select_handler(state: AgentState, runtime: Runtime[Execution]) -> Route:
    route = runtime.context.route
    if route not in _HANDLERS:
        raise RuntimeError("Invalid chat route")
    return route


@_safe_node
async def validate_response(state: AgentState, runtime: Runtime[Execution]):
    execution = runtime.context
    response, route = execution.response, execution.route
    rag_route = route == "knowledge" or (
        route == "product" and isinstance(execution.decision, chat_intent.ProductDecision)
        and execution.decision.product_scope == "general_information"
    )
    if rag_route and isinstance(response, Grounded) and response.answer.answer.strip() and response.answer.citations:
        if _GENERATED_LINK_OR_MARKUP.search(unicodedata.normalize("NFKC", response.answer.answer)):
            execution.answer = RagAnswer(INSUFFICIENT_EVIDENCE_MESSAGE, ())
            outcome = "abstained"
        else:
            execution.answer = response.answer
            outcome = "grounded"
    elif rag_route and isinstance(response, Abstention):
        execution.answer = RagAnswer(INSUFFICIENT_EVIDENCE_MESSAGE, ())
        outcome = "abstained"
    elif isinstance(response, chat_tools.BusinessResponse):
        text, kind, ids = chat_tools.render(response, route)
        if (response.tool is chat_tools.Tool.GET_ORDER and response.result.outcome == "ok"
                and chat_selection.unavailable_order_facts(chat_selection.normalized_request(execution.work.question))):
            note = "Tracking details, delivery timestamps, and arrival estimates aren’t available in chat.\n"
            text = note + text
            if len(text.encode("utf-8")) > 8192:
                text = text.encode("utf-8")[:8100].decode("utf-8", errors="ignore").rsplit("\n", 1)[0]
                text += "\nMore records are available; this result is partial."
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
        for node in (load_verified_memory, prepare_conversational_context, classify_intent):
            builder.add_node(node.__name__, node)
            builder.add_edge(previous, node.__name__)
            previous = node.__name__
        builder.add_node("validate_response", validate_response)
        for handler in _HANDLERS.values():
            builder.add_node(handler.__name__, handler)
            builder.add_edge(handler.__name__, "validate_response")
        builder.add_conditional_edges(
            previous, select_handler, {route: handler.__name__ for route, handler in _HANDLERS.items()},
        )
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
                await build_customer_request_context(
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
