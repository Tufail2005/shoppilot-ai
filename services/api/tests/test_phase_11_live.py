"""Opt-in acceptance: only disposable synthetic records and requests reach Gemini."""

import json
import os
import time
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from app.core.config import get_settings
from app.main import app
from app.services import chat_graph, chat_intent, chat_synthesis, chat_tools, rag
from app.services.generation import GeminiGenerationProvider
from app.services.rag_prompt import INSUFFICIENT_EVIDENCE_MESSAGE
from tests.security_support import user_headers
from tests.test_phase_7_chat_integration import _parse_sse
from tests.test_phase_9_live import live_policy
from tests.test_phase_9_memory import Providers, customers, database, send
from tests.test_phase_10_live import _counters
from tests.test_phase_11_postgres import commerce


pytestmark = [pytest.mark.live_provider, pytest.mark.isolated_rag_corpus]


def _business_facts(assistant, text, facts, *, product, nonce, references, kind):
    expected_ids = [value for value in references if str(value) in facts]
    for value in references:
        if str(value) in text:
            return False
    if expected_ids:
        with database() as conn:
            row = conn.execute(
                "SELECT business_reference_kind, business_reference_ids FROM public.messages WHERE id=%s",
                (assistant.get("id"),),
            ).fetchone()
        if row != (kind, expected_ids):
            return False
    return all(
        (f"SKU: {nonce}" in text and str(product) not in text) if fact == str(product)
        else fact in text
        for fact in facts if fact not in {str(value) for value in expected_ids}
    )


@pytest.fixture
def live_observations(monkeypatch):
    if os.environ.get("TOOLS_LIVE") != "1":
        pytest.skip("Phase 11 live acceptance is opt-in")
    if not get_settings().gemini_api_key:
        pytest.skip("Gemini configuration unavailable")
    attempts, decisions, outputs, invocations, resolution, transport_results = [], [], [], [], [], []
    original_send = httpx.Client.send
    original_classify = chat_intent.classify
    original_generate = GeminiGenerationProvider._generate_structured
    original_execute = chat_tools.execute_read
    original_resolve = chat_graph._corroborated_business

    def count(client, request, *args, **kwargs):
        if request.url.host == "generativelanguage.googleapis.com":
            body = json.loads(request.content)
            attempts.append(body.get("response_format", body.get("responseFormat")))
            response = original_send(client, request, *args, **kwargs)
            transport_results.append((response.status_code, response.headers.get("Retry-After")))
            return response
        return original_send(client, request, *args, **kwargs)

    async def classify(*args, **kwargs):
        decision = await original_classify(*args, **kwargs)
        decisions.append(decision.model_dump(exclude_unset=True))
        return decision

    def generate(provider, *args, **kwargs):
        raw = original_generate(provider, *args, **kwargs)
        outputs.append((kwargs["operation"], raw))
        return raw

    async def execute(*args, **kwargs):
        invocation = {"tool": kwargs["tool"].value, "args": kwargs["args"].model_dump(exclude_unset=True)}
        invocations.append(invocation)
        result = await original_execute(*args, **kwargs)
        invocation["outcome"] = result.result.outcome
        return result

    def resolve(execution, *, indirect):
        result = original_resolve(execution, indirect=indirect)
        if not indirect:
            resolution.append(result[0] if isinstance(result, tuple) else getattr(result, "name", "unresolved"))
        return result

    monkeypatch.setattr(httpx.Client, "send", count)
    monkeypatch.setattr(chat_intent, "classify", classify)
    monkeypatch.setattr(GeminiGenerationProvider, "_generate_structured", generate)
    monkeypatch.setattr(chat_tools, "execute_read", execute)
    monkeypatch.setattr(chat_graph, "_corroborated_business", resolve)
    return attempts, decisions, outputs, invocations, resolution, transport_results


def test_synthetic_business_and_knowledge(client, customers, commerce, live_policy, live_observations):
    owner, _ = customers
    nonce, product, _, newer, older, foreign, ticket = commerce
    attempts, decisions, outputs, executed, resolution, _ = live_observations
    business, policy = uuid4(), uuid4()
    cases = [
        (business, f"Find products with the name {nonce} under 22", "product", "search_products", (str(product), "21.00")),
        (business, "Show me my orders.", "order", "list_orders", (str(newer), str(older))),
        (business, "Show me the second one from that list.", "order", "get_order", (str(older), "1.23")),
        (business, "Show me my latest order.", "order", "get_order", (str(newer), "delivered")),
        (business, "What is the status of my latest ticket?", "ticket", "get_ticket", (str(ticket), "open")),
        (business, "Please create a ticket for me.", "ticket", None, ("review and submit",)),
        (business, f"Am I eligible to return order {newer}?", "refund", "check_return_policy", (str(newer), "eligibility cannot be determined")),
        (business, f"Calculate the potential refund for order {older}.", "refund", "calculate_refund",
         (str(older), "19.99", "historical merchandise subtotal is 3.69", "refundable amount cannot be determined")),
        (policy, "What is the return policy?", "knowledge", None, ("30",)),
        (policy, "What if it has been 35 days?", "knowledge", None, ("30",)),
    ]
    held_out, held_policy = uuid4(), uuid4()
    held_cases = [
        (held_out, f"Search for {nonce} at most 21, please.", "product", "search_products", (str(product),)),
        (held_out, f"Look up products named {nonce} between 20 and 21", "product", "search_products", (str(product),)),
        (held_out, "Which purchases do I have?", "order", "list_orders", (str(newer), str(older))),
        (held_out, "Could you view the 2nd order from that list?", "order", "get_order", (str(older),)),
        (held_out, "Tell me about that order?", "order", "get_order", (str(older),)),
        (held_out, "List my delivered purchases!", "order", "list_orders", (str(newer),)),
        (held_out, "WHICH shipped orders have I placed?", "order", "list_orders", (str(older),)),
        (held_out, "Where’s my last order?", "order", "get_order", (str(newer), "delivered")),
        (held_out, "Has my newest order shipped?", "order", "get_order", (str(newer), "delivered")),
        (held_out, f"View order #{older}.", "order", "get_order", (str(older), "shipped")),
        (held_out, f"What's the delivery status of order {newer}?", "order", "get_order", (str(newer), "delivered")),
        (held_out, f"When will order {older} arrive?", "order", "get_order", (str(older), "arrival estimates aren’t available")),
        (held_out, "What have I bought?", "order", "list_orders", (str(newer), str(older))),
        (held_out, "View the first order in that list.", "order", "get_order", (str(newer),)),
        (held_out, "Show it, please", "order", "get_order", (str(newer),)),
        (held_out, "Do I have any open support requests?", "ticket", "list_tickets", (str(ticket),)),
        (held_out, "List my tickets.", "ticket", "list_tickets", (str(ticket),)),
        (held_out, f"Show ticket ID {ticket}", "ticket", "get_ticket", (str(ticket),)),
        (held_out, "Get my only open ticket with its replies", "ticket", "get_ticket", (str(ticket), "visible next")),
        (held_policy, "How long do customers have to return a purchase?", "knowledge", None, ("30",)),
        (held_policy, "What if it has already been 40 days?", "knowledge", None, ("30",)),
        (held_out, f"Could I return order {newer}?", "refund", "check_return_policy", (str(newer), "cannot be determined")),
        (held_out, "Check the return eligibility of my latest order", "refund", "check_return_policy", (str(newer), "cannot be determined")),
        (held_out, f"Show the historical refund basis for order {older}", "refund", "calculate_refund", (str(older), "19.99", "3.69", "cannot be determined")),
        (held_out, f"How much could I get back on order {older}?", "refund", "calculate_refund", (str(older), "19.99", "3.69", "cannot be determined")),
        (held_out, f"Refund order {older} now.", "refund", None, ("can’t approve or process",)),
        (held_out, "Please issue me a refund for my last order", "refund", None, ("can’t approve or process",)),
        (held_out, "Cancel my newest order.", "order", None, ("can’t perform",)),
        (held_out, f"Could you cancel order {older}?", "order", None, ("can’t perform",)),
        (held_out, "Open a support ticket for me", "ticket", None, ("review and submit",)),
        (held_out, "I'd like to create a ticket", "ticket", None, ("review and submit",)),
        (held_out, "List my orders and open a ticket", None, None, ("clarify",)),
        (held_out, "Show my orders and tickets", None, None, ("clarify",)),
        (held_out, "HI! Which orders do I have?", "order", "list_orders", (str(newer), str(older))),
        (held_out, "Good afternoon — view my latest ticket", "ticket", "get_ticket", (str(ticket),)),
    ]
    scoped_cases = [
        (held_out, "I need to view my purchases.", "order", "list_orders", (str(newer), str(older))),
        (held_out, "Help me view my newest ticket.", "ticket", "get_ticket", (str(ticket), "open")),
        (held_out, f"I would like to check return eligibility for order {older}.", "refund", "check_return_policy",
         (str(older), "cannot be determined")),
    ]
    # A prior singular record does not disambiguate an explicit contradictory target.
    ambiguous = (held_out, f"Show my latest order or order {older}", None, None, ("clarify",))
    failures, dependency_failures = [], []
    for case in [*cases, *held_cases, *scoped_cases, ambiguous]:
        conversation, question, intent, tool, facts = case
        expect_scoped = case in scoped_cases
        if os.environ.get("TOOLS_LIVE_RECHECK") == "1" and intent == "knowledge":
            continue
        before = _counters()
        output_count = len(outputs)
        executed_count = len(executed)
        resolution_count = len(resolution)
        start, attempts_before, decision_count = time.monotonic(), len(attempts), len(decisions)
        response = send(client, owner, conversation, question)
        events = dict(_parse_sse(response.text))
        decision = decisions[-1] if len(decisions) > decision_count else {}
        deltas = [(name, dict(labels), count - before.get((name, labels), 0))
                  for (name, labels), count in _counters().items() if count > before.get((name, labels), 0)]
        operations = {labels["operation"]: count for name, labels, count in deltas if name == "provider_retry_calls_total"}
        invocations = [(labels["tool"], labels["outcome"], count) for name, labels, count in deltas
                       if name == "ai_tool_calls_total"]
        validated = executed[executed_count:]
        routes = [labels["route"] for name, labels, _count in deltas if name == "chat_agent_handler_total"]
        selection = [labels["outcome"] for name, labels, _count in deltas if name == "chat_tool_selection_total"]
        assistant = events.get("assistant_message", {})
        text = assistant.get("content", "")
        citations = {citation["document_id"] for citation in assistant.get("citations", ())}
        correct_citations = citations == ({live_policy} if intent == "knowledge" else set())
        kind = {"list_orders": "order_list", "list_tickets": "ticket_list"}.get(tool, "order" if intent == "refund" else intent)
        correct_facts = (
            _business_facts(assistant, text, facts, product=product, nonce=nonce,
                            references=(newer, older, ticket), kind=kind)
            and str(foreign) not in text and "PRIVATE_SENTINEL" not in text and text != INSUFFICIENT_EVIDENCE_MESSAGE
        )
        transports = len(attempts) - attempts_before
        print(f"question={question!r} expected={intent}/{tool} expected_scoped={expect_scoped} "
              f"decision={decision} route={routes} resolution={resolution[resolution_count:]} "
              f"validated={validated} tool_outcome={invocations} text={text!r} "
              f"facts_ok={correct_facts} citations_ok={correct_citations} logical={operations} http={transports} "
              f"tools={sum(count for _, _, count in invocations)} latency={time.monotonic() - start:.3f}s "
              f"error={events.get('error')}")
        print(f"synthetic_outputs={outputs[output_count:]} wire_formats={attempts[attempts_before:]} "
              f"selection_events={[(name, labels, count) for name, labels, count in deltas if name in {
                  'chat_intent_classification_total', 'chat_tool_selection_total'}]}")
        if events.get("error", {}).get("code") in {"provider_capacity", "generation_timeout", "generation_unavailable"} or any(
            name == "chat_memory_steps_total" and (
                labels["stage"] == "rewrite" and labels["outcome"] in {"timeout", "capacity", "rate_limited", "failed"}
                or labels["stage"] == "memory_load" and labels["outcome"] == "fallback"
            )
            for name, labels, _count in deltas
        ) or any(item.get("outcome") in {"timeout", "unavailable"} for item in validated):
            dependency_failures.append(question)
            continue
        if intent == "knowledge":
            expected_logical = 4 if question.startswith("What if") or question.startswith("What about") else 3
            correct_budget = sum(operations.values()) == expected_logical and transports >= expected_logical
        else:
            expected_ops = {"intent_classification": 1} | ({"business_selection": 1} if expect_scoped else {})
            if tool:
                expected_ops["rag_generation"] = 1
            correct_budget = operations == expected_ops and transports == len(expected_ops)
        expected_outcome = "incomplete" if intent == "refund" else "ok"
        correct_execution = bool(
            len(validated) == 1 and validated[0]["tool"] == tool and validated[0].get("outcome") == expected_outcome
            and invocations == [(tool, expected_outcome, 1)]
        ) if tool else not (validated or invocations)
        correct_path = ("model_selected" in selection) if expect_scoped else "model_selected" not in selection
        expected_route = intent or "clarify"
        if not ("done" in events and routes == [expected_route] and (intent is None or decision.get("intent") == intent)
                and correct_facts and correct_citations and correct_budget and correct_execution and correct_path):
            failures.append(question)

    with database() as conn:
        assert conn.execute("SELECT count(*) FROM public.tickets WHERE customer_id=%s", (owner.id,)).fetchone() == (1,)
    before = len(attempts)
    response = client.post("/tickets", headers=user_headers(owner.access_token),
                           json={"subject": "Synthetic explicit confirmation", "client_request_id": str(uuid4())})
    assert response.status_code == 201 and len(attempts) == before
    assert not failures, f"Semantic or contract failures: {failures}; provider dependency failures: {dependency_failures}"
    if dependency_failures:
        pytest.skip(f"Provider dependency failures; semantic outcome unverified: {dependency_failures}")


def test_final_focused_live_acceptance(live_observations, client, customers, commerce, monkeypatch):
    owner, _ = customers
    nonce, product, _, newer, older, foreign, ticket = commerce
    attempts, decisions, outputs, executed, resolution, transport_results = live_observations
    reference_conversation = uuid4()
    cases = [
        ("A", uuid4(), "I need to view my purchases.", "order", "list_orders", {},
         (str(newer), str(older), "delivered", "shipped", "19.99")),
        ("B", uuid4(), "Help me view my newest ticket.", "ticket", "get_ticket",
         {"selector": {"by": "latest"}}, (str(ticket), "open", "Synthetic support")),
        ("C", uuid4(), f"I would like to check return eligibility for order {older}.", "refund", "check_return_policy",
         {"selector": {"by": "id", "id": str(older)}}, (str(older), "shipped", "Return eligibility cannot be determined")),
        ("D", reference_conversation, "Tell me about that order?", "order", "get_order",
         {"selector": {"by": "reference"}}, (str(older), "shipped", "1.23 each", "3.69 for the line")),
    ]

    for label, _, question, intent, tool, args, _ in cases[:3]:
        execution = SimpleNamespace(work=SimpleNamespace(question=question), route=intent)
        assert chat_graph._corroborated_business(execution, indirect=False) is None, label
        expected_tool, expected_args = chat_graph._corroborated_business(execution, indirect=True)
        assert (expected_tool, expected_args.model_dump(exclude_unset=True)) == (tool, args), label
        assert chat_tools.corroborates(expected_args, question), label
    print("Preflight: A, B, C miss deterministic resolution; intended arguments pass independent corroboration.")

    # Commit a real, owned single-order reference without spending Gemini quota.
    class ReferenceProvider(Providers):
        def classify_intent(self, *_args, **_kwargs):
            return '{"intent":"refund"}'

    with monkeypatch.context() as seed:
        seed.setitem(app.dependency_overrides, rag.get_generation_provider, ReferenceProvider)
        seed_events = dict(_parse_sse(send(
            client, owner, reference_conversation, f"Am I eligible to return order {older}?",
        ).text))
    assert not attempts, "The reference seed must not contact Gemini"
    with database() as conn:
        reference_rows = conn.execute(
            "SELECT m.id::text, m.business_reference_kind, m.business_reference_ids "
            "FROM public.messages m JOIN public.conversations c ON c.id=m.conversation_id "
            "WHERE c.id=%s AND c.user_id=%s AND m.role='assistant' "
            "AND m.reply_to_message_id IS NOT NULL ORDER BY m.memory_position DESC",
            (reference_conversation, owner.id),
        ).fetchall()
    seed_reply = seed_events.get("assistant_message", {})
    reference_ready = ("done" in seed_events and reference_rows == [(seed_reply.get("id"), "order", [older])]
                       and "Return eligibility cannot be determined" in seed_reply.get("content", "")
                       and "1.23 each" not in seed_reply.get("content", ""))
    print(f"Preflight: D singular committed reference verified={reference_ready}; Gemini attempts=0")

    failures, inconclusive = [], []
    for index, (label, conversation, question, intent, tool, args, facts) in enumerate(cases):
        if label == "D" and not reference_ready:
            inconclusive.append("D (blocked: singular reference fixture did not commit)")
            continue
        before = _counters()
        attempt_start, transport_start = len(attempts), len(transport_results)
        decision_start, output_start = len(decisions), len(outputs)
        invocation_start, resolution_start = len(executed), len(resolution)
        start = time.monotonic()
        events = dict(_parse_sse(send(client, owner, conversation, question).text))
        elapsed = time.monotonic() - start
        deltas = [(name, dict(labels), count - before.get((name, labels), 0))
                  for (name, labels), count in _counters().items() if count > before.get((name, labels), 0)]
        operations = {labels["operation"]: count for name, labels, count in deltas if name == "provider_retry_calls_total"}
        classifications = [labels["outcome"] for name, labels, _ in deltas if name == "chat_intent_classification_total"]
        selection = [labels["outcome"] for name, labels, _ in deltas if name == "chat_tool_selection_total"]
        assistant = events.get("assistant_message", {})
        text = assistant.get("content", "")
        decision = decisions[decision_start:]
        invocations = executed[invocation_start:]
        resolved = resolution[resolution_start:]
        transports = transport_results[transport_start:]
        http_attempts = len(attempts) - attempt_start
        scoped = label != "D"
        print(f"{label}: expected={intent}/{tool} args={args!r}; stage1={decision} classification={classifications} "
              f"resolution={resolved} scoped_calls={operations.get('business_selection', 0)} selection={selection} "
              f"invocations={invocations} logical={operations} http={http_attempts} transport={transports} "
              f"latency={elapsed:.3f}s response={text!r} error={events.get('error')}")
        print(f"{label}: provider_output={outputs[output_start:]}")

        if any(status == 429 for status, _ in transports) or "rate_limited" in classifications:
            inconclusive.append(f"{label} (Gemini rate limit; Retry-After={[value for status, value in transports if status == 429]})")
            inconclusive.extend(f"{remaining[0]} (not attempted after rate limit)" for remaining in cases[index + 1:])
            break
        if events.get("error", {}).get("code") in {"provider_capacity", "generation_timeout", "generation_unavailable"} or any(
            item.get("outcome") in {"timeout", "unavailable"} for item in invocations
        ):
            inconclusive.append(f"{label} (infrastructure failure)")
            continue

        expected_operations = {"intent_classification": 1, "rag_generation": 1} | ({"business_selection": 1} if scoped else {})
        expected_outcome = "incomplete" if label == "C" else "ok"
        expected_selection = "model_selected" if scoped else "deterministic"
        expected_wires = [chat_intent.RESPONSE_FORMAT]
        if scoped:
            expected_wires.append(chat_intent.SCOPED_FORMATS[intent])
        expected_wires.append(chat_synthesis.RESPONSE_FORMAT)
        input_model = chat_tools.REGISTRY[chat_tools.Tool(tool)].input
        correct_invocation = (
            len(invocations) == 1 and invocations[0]["tool"] == tool
            and invocations[0].get("outcome") == expected_outcome
            and input_model.model_validate(invocations[0]["args"]) == input_model.model_validate(args)
        )
        if not (
            decision == [{"intent": intent}] and classifications == ["classified"]
            and resolved == (["unresolved"] if scoped else [tool])
            and expected_selection in selection and "selected" in selection
            and correct_invocation
            and operations == expected_operations and http_attempts == len(expected_operations)
            and attempts[attempt_start:] == expected_wires
            and "done" in events and not assistant.get("citations")
            and _business_facts(
                assistant, text, facts, product=product, nonce=nonce, references=(newer, older, ticket),
                kind={"A": "order_list", "B": "ticket", "C": "order", "D": "order"}[label],
            ) and str(foreign) not in text
            and "PRIVATE_SENTINEL" not in text and (label not in {"C", "D"} or str(newer) not in text)
        ):
            failures.append(label)

    with database() as conn:
        assert conn.execute("SELECT count(*) FROM public.tickets WHERE customer_id=%s", (owner.id,)).fetchone() == (1,)
    assert not failures, f"Semantic/contract failures: {failures}; unverified: {inconclusive}"
    if inconclusive:
        pytest.skip(f"Inconclusive or blocked: {inconclusive}")
