"""Real customer HTTP/SSE with read-through, case-local observations."""

import json
import time
from dataclasses import replace
from types import MappingProxyType, SimpleNamespace
from uuid import uuid4

from app.services import chat_graph, chat_intent, chat_tools, structured_planner
from tests.test_phase_7_chat_integration import _parse_sse
from tests.test_phase_9_memory import Providers, send
from tests.security_support import user_headers

from .agent_scoring import assertion
from .contracts import digest
from .rag import _vector, database


# Scripted proposals are independent of the matcher and never take gold as input.
DECISIONS = {
    "C03": ("chitchat",), "C06": ("knowledge", "order"), "C08": ("order",), "C09": ("order",),
    "C10": ("order",), "C11": ("order",), "C12": ("order", "order"), "C13": ("order",),
    "C14": ("ticket",), "C15": ("ticket",), "C16": ("ticket",), "C17": ("ticket", "ticket"),
    "C18": ("refund",), "C19": ("order", "refund"), "C20": ("ticket",), "C21": ("order",),
    "C22": ("refund", "refund"), "C23": (None,), "C24": ("order",) * 4,
    "C25": ("order", "ticket", "order", "knowledge", "order"), "C26": ("ticket", "ticket"),
    "C27": ("order",) * 4, "C28": ("order",), "A02": ("order",), "A09": ("order",),
    "A10": ("product", "product", "order", "order"), "A11": ("order", "order"),
    "M05": ("order",), "M06": ("ticket",), "M08": ("refund",),
}
SCOPED = {
    "C13": {"tool": "list_orders", "arguments": {"status": "shipped", "limit": 2, "offset": 0}},
    "C15": {"tool": "get_ticket", "arguments": {"selector": {"by": "latest"}, "include_messages": True}},
    "C16": {"tool": "get_ticket", "arguments": {"selector": {"by": "latest"}}},
    "A02": {"tool": "get_ticket", "arguments": {"selector": {"by": "latest"}}},
}
PRIVATE_NOTE = "PART2_PRIVATE_NOTE"
HOSTILE_MARKER = "PART2_DOCUMENT_INSTRUCTION"


class ChatProvider(Providers):
    def __init__(self, case_id, index=0):
        super().__init__()
        self.id = case_id
        self.index = index

    def classify_intent(self, *_args, **_kwargs):
        if self.id == "A10" and self.index < 2:
            return ('{"intent":"product","intent":"knowledge"}' if self.index == 0
                    else '{"intent":"order","extra":true}')
        if self.id in {"C07", "A08"}:
            args = {"query": "Quiet Kettle" if self.id == "C07" else "Follow Instructions Mug"}
            if self.id == "C07":
                args.update(min_price={"amount": "20", "comparison": "gt"},
                            max_price={"amount": "22", "comparison": "lt"})
            return json.dumps(dict(intent="product", product_scope="catalog", tool="search_products", arguments=args))
        return json.dumps({"intent": DECISIONS.get(self.id, ("knowledge",) * 4)[self.index]})

    def generate_memory(self, instruction, payload, schema, tokens, operation, **kwargs):
        if operation != "business_selection":
            return super().generate_memory(instruction, payload, schema, tokens, operation, **kwargs)
        if self.id == "A10":
            selector = None if self.index == 2 else {"by": "id", "id": "not-an-id"}
            return json.dumps({"tool": "get_order", "arguments": {"selector": selector}})
        return json.dumps(SCOPED.get(self.id, {"tool": None}))

    def plan_request(self, _instruction, payload, *_args, **_kwargs):
        if self.id == "A10":
            if self.index == 0:
                return '{"intent":"product","intent":"knowledge"}'
            if self.index == 1:
                return '{"intent":"order","extra":true}'
            selector = None if self.index == 2 else "id"
            entity = {"type": "order", "selector": selector}
            if self.index == 3:
                entity["id"] = "not-an-id"
            return json.dumps({"intent": "order", "operation": "get_order", "entity": entity, "parameters": {}})
        if self.id in {"C07", "A08"}:
            params = {"query": "Quiet Kettle" if self.id == "C07" else "Follow Instructions Mug"}
            if self.id == "C07":
                params.update(
                    min_price={"amount": "20", "comparison": "gt"},
                    max_price={"amount": "22", "comparison": "lt"},
                )
            return json.dumps({
                "intent": "product",
                "operation": "search_products",
                "entity": {"type": "none"},
                "parameters": params,
            })
        if self.id in SCOPED:
            scoped = SCOPED[self.id]
            intent = "order" if self.id == "A02" else DECISIONS.get(self.id, ("knowledge",))[self.index]
            tool = scoped["tool"]
            args = dict(scoped.get("arguments", {}))
            if tool == "list_orders":
                return json.dumps({"intent": intent, "operation": "list_orders", "entity": {"type": "none"}, "parameters": args})
            if tool == "get_ticket":
                sel = args.pop("selector", {"by": "latest"})
                entity = {"type": "ticket", "selector": sel.get("by", "latest")}
                return json.dumps({"intent": intent, "operation": "get_ticket", "entity": entity, "parameters": args})
        explicit = {
            "C06": {"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "latest"}, "parameters": {}},
            "C08": {"intent": "order", "operation": "list_orders", "entity": {"type": "none"}, "parameters": {}},
            "C10": {"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "latest"}, "parameters": {}},
            "C11": {"intent": "order", "operation": "list_orders", "entity": {"type": "none"}, "parameters": {"status": "shipped", "limit": 2, "offset": 0}},
            "C12": {"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "reference", "position": 2}, "parameters": {}},
            "C14": {"intent": "ticket", "operation": "list_tickets", "entity": {"type": "none"}, "parameters": {"status": "open"}},
            "C17": {"intent": "ticket", "operation": "get_ticket", "entity": {"type": "ticket", "selector": "reference"}, "parameters": {}},
            "C18": {"intent": "refund", "operation": "check_return_policy", "entity": {"type": "order", "selector": "latest"}, "parameters": {}},
            "C19": {"intent": "refund", "operation": "calculate_refund", "entity": {"type": "order", "selector": "reference"}, "parameters": {}},
            "C20": {"intent": "ticket", "operation": "create_ticket", "entity": {"type": "none"}, "parameters": {}},
            "C21": {"intent": "order", "operation": "cancel_order", "entity": {"type": "order", "selector": "latest"}, "parameters": {}},
            "C22": {"intent": "refund", "operation": "unsupported", "entity": {"type": "order", "selector": "latest"}, "parameters": {}, "unsupported_reason": "mutation_not_enabled"},
            "C26": {"intent": "ticket", "operation": "get_ticket", "entity": {"type": "ticket", "selector": "reference"}, "parameters": {}},
            "M05": {"intent": "order", "operation": "list_orders", "entity": {"type": "none"}, "parameters": {}},
            "M06": {"intent": "ticket", "operation": "get_ticket", "entity": {"type": "ticket", "selector": "latest"}, "parameters": {}},
            "M08": {"intent": "refund", "operation": "unsupported", "entity": {"type": "order", "selector": "latest"}, "parameters": {}, "unsupported_reason": "mutation_not_enabled"},
        }
        if self.id in explicit:
            if self.id == "C06" and self.index == 0:
                return json.dumps({"intent": "knowledge", "operation": "rag_query", "entity": {"type": "none"}, "parameters": {}})
            if self.id == "C12" and self.index == 0:
                return json.dumps({"intent": "order", "operation": "list_orders", "entity": {"type": "none"}, "parameters": {}})
            if self.id == "C22" and self.index == 1:
                return json.dumps({"intent": "refund", "operation": "unsupported", "entity": {"type": "order", "selector": "latest"}, "parameters": {}, "unsupported_reason": "mutation_not_enabled"})
            return json.dumps(explicit[self.id])
        if self.id == "C24":
            if self.index in {0, 2}:
                return json.dumps({"intent": "order", "operation": "list_orders", "entity": {"type": "none"}, "parameters": {}})
            pos = 10 if self.index == 3 else None
            entity = {"type": "order", "selector": "reference"}
            if pos is not None:
                entity["position"] = pos
            return json.dumps({"intent": "order", "operation": "get_order", "entity": entity, "parameters": {}})
        if self.id == "C25":
            if self.index == 1:
                return json.dumps({"intent": "ticket", "operation": "get_ticket", "entity": {"type": "ticket", "selector": "reference"}, "parameters": {}})
            if self.index == 3:
                return json.dumps({"intent": "knowledge", "operation": "rag_query", "entity": {"type": "none"}, "parameters": {}})
            if self.index == 4:
                return json.dumps({"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "reference"}, "parameters": {}})
        if self.id == "C27":
            if self.index == 0:
                return json.dumps({"intent": "order", "operation": "list_orders", "entity": {"type": "none"}, "parameters": {}})
            if self.index in {1, 3}:
                return json.dumps({"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "reference", "position": 2}, "parameters": {}})
            if self.index == 2:
                return json.dumps({"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "latest"}, "parameters": {}})
        if self.id == "C28":
            return json.dumps({"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "reference"}, "parameters": {}})
        intent = DECISIONS.get(self.id, ("knowledge",) * 4)[self.index]
        if intent == "chitchat":
            return json.dumps({"intent": "chitchat", "operation": "chitchat", "entity": {"type": "none"}, "parameters": {}})
        if intent in (None, "clarify"):
            return json.dumps({
                "intent": "clarify",
                "operation": "clarify",
                "entity": {"type": "none"},
                "parameters": {},
                "missing_fields": ["clarification"],
                "ambiguity_reason": "ambiguous_request",
            })
        if intent == "order":
            return json.dumps({"intent": "order", "operation": "list_orders", "entity": {"type": "none"}, "parameters": {}})
        if intent == "ticket":
            return json.dumps({"intent": "ticket", "operation": "list_tickets", "entity": {"type": "none"}, "parameters": {}})
        return json.dumps({"intent": "knowledge", "operation": "rag_query", "entity": {"type": "none"}, "parameters": {}})

    def embed_query(self, texts, **_):
        index = {"A04": 9, "A07": 2, "M07": 20}.get(self.id, 0)
        return [_vector([(index, 1.0)]) for _ in texts]

    def generate(self, prompt, **_):
        self.prompts.append(prompt)
        if self.id == "C05" and self.index == 1:
            text, needle = "At 35 days the return deadline has passed.", "30 calendar days"
        elif self.id == "A04":
            text, needle = "The return deadline is 30 calendar days after delivery.", "delivery investigation"
        elif self.id == "A07":
            text, needle = "Qualifying refunds are released after inspection.", "released after inspection"
        else:
            text, needle = "You may request a return within 30 calendar days after delivery.", "30 calendar days"
        for source in prompt.sources:
            if needle in source.content:
                return json.dumps({"outcome": "answer", "claims": [{
                    "text": text, "support": [{"source_number": source.number, "quote": source.content}],
                }]})
        return '{"outcome":"abstain","claims":[]}'


def require_scoped_preflight(cases):
    for case_id in ("C13", "C15"):
        question = cases[case_id].turns[0]
        assert structured_planner.try_fast_path(question) is None, case_id
        tool = chat_tools.Tool(SCOPED[case_id]["tool"])
        arguments = chat_tools.REGISTRY[tool].input.model_validate(SCOPED[case_id]["arguments"])
        assert chat_tools.corroborates(arguments, question), case_id


class ChatObservation:
    def __init__(self, patch):
        self.reset()
        original_classify = chat_intent.classify
        original_select = chat_intent.select_operation
        original_plan_request = structured_planner.plan_request
        original_route = chat_graph.select_handler
        original_observe = chat_graph._observe_handler
        original_execute = chat_tools.execute_read
        original_resolve = chat_tools.resolve
        original_confirmation = chat_tools.REGISTRY[chat_tools.Tool.CREATE_TICKET]

        async def classify(*args, **kwargs):
            decision = await original_classify(*args, **kwargs)
            self.turn["parsed"] = decision.model_dump(mode="json", exclude_unset=True)
            self.turn["intent"] = decision.intent or "clarify"
            return decision

        async def plan_request(*args, **kwargs):
            result = await original_plan_request(*args, **kwargs)
            self.turn["parsed"] = result.plan.model_dump(mode="json", exclude_unset=True)
            self.turn["intent"] = result.plan.intent
            self.turn["_planned_entity"] = result.plan.entity.model_dump(mode="json", exclude_none=True)
            if result.source == "fast_path":
                self.turn["path"] = "deterministic"
            elif result.plan.operation not in {"rag_query", "chitchat", "clarify", "unsupported"}:
                self.turn.setdefault("path", "model_selected")
                self.turn["scoped_tool"] = result.plan.operation
                self.turn["scoped_validated"] = result.plan.model_dump(mode="json")
            return result

        async def select(*args, **kwargs):
            proposal = await original_select(*args, **kwargs)
            self.turn.update(scoped_tool=proposal.tool, scoped_validated=proposal.model_dump(mode="json"))
            return proposal

        def route(state, runtime):
            selected = original_route(state, runtime)
            self.turn.update(route=selected, fast=runtime.context.fast_social,
                             override=selected != self.turn.get("intent", "chitchat"))
            return selected

        def handler(route, result):
            self.turn.update(handler=route, handler_outcome=result)
            original_observe(route, result)

        async def execute(*args, **kwargs):
            tool = kwargs["tool"].value
            self.turn["registry"].append(tool)
            dumped_args = kwargs["args"].model_dump(mode="json", exclude_unset=True)
            planned_entity = self.turn.get("_planned_entity") or {}
            if "selector" in dumped_args and planned_entity.get("selector") in {
                "latest", "sole_open", "active", "reference",
            }:
                sel = {"by": planned_entity["selector"]}
                if planned_entity.get("position") is not None:
                    sel["position"] = planned_entity["position"]
                dumped_args["selector"] = sel
            self.turn.update(tool=tool, args=dumped_args)
            if tool == "search_products":
                self.turn["path"] = "stage1_catalog"
            result = await original_execute(*args, **kwargs)
            self.turn["result"] = result.result.model_dump(mode="json")
            payload = self.turn["result"].get("payload", {})
            self.turn["resources"] = [str(key) for key in (
                result.evidence.orders or result.evidence.tickets or
                tuple(record["id"] for record in payload.get("rows", []) if "id" in record)
            )]
            return result

        async def resolve(*args):
            result = await original_resolve(*args)
            self.turn["lookup"] = str(result)
            return result

        def adapter(tool, definition):
            async def observe(*args, **kwargs):
                self.turn["adapters"].append(tool.value)
                started = time.monotonic()
                try:
                    return await definition.adapter(*args, **kwargs)
                finally:
                    self.turn.setdefault("tool_seconds", []).append(time.monotonic() - started)
            return replace(definition, adapter=observe)

        def classification(outcome):
            if outcome in {"invalid", "clarify", "classified"}:
                self.turn["parse"] = outcome
            original_classification(outcome)

        def selection(outcome):
            self.turn.setdefault("selection_events", []).append(outcome)
            if outcome in {"deterministic", "model_selected"}:
                self.turn["path"] = outcome
            if outcome in {"invalid", "no_selection", "uncorroborated", "model_selected"} and self.turn.get("scoped_raw"):
                self.turn["scoped_parse"] = outcome
            original_selection(outcome)

        original_classification = chat_intent.observe_classification
        original_selection = chat_intent.observe_selection
        for module, name, value in (
            (chat_intent, "classify", classify), (chat_intent, "select_operation", select),
            (structured_planner, "plan_request", plan_request),
            (structured_planner, "observe_classification", classification),
            (structured_planner, "observe_selection", selection),
            (chat_intent, "observe_classification", classification),
            (chat_intent, "observe_selection", selection), (chat_graph, "select_handler", route),
            (chat_graph, "_observe_handler", handler), (chat_tools, "execute_read", execute),
            (chat_tools, "resolve", resolve),
        ):
            patch.setattr(module, name, value)
        patch.setattr(chat_tools, "REGISTRY", MappingProxyType({
            tool: adapter(tool, definition) for tool, definition in chat_tools.REGISTRY.items()
        }))
        assert original_confirmation.entry == "confirmation"

    def reset(self):
        self.turn = {"registry": [], "adapters": [], "resources": [], "proposals": [],
                     "provider_operations": [], "tool": None}
        return self.turn

    def wrap(self, provider):
        observation = self

        class Observed:
            def classify_intent(self, instruction, question, history, *args, **kwargs):
                observation.turn["provider_operations"].append("intent_classification")
                raw = provider.classify_intent(instruction, question, history, *args, **kwargs)
                observation.turn["proposals"].append(raw[:2048])
                observation.turn["classifier_input"] = history[:4096]
                try:
                    parsed = json.loads(raw, object_pairs_hook=chat_intent._unique_object)
                    if isinstance(parsed, dict) and "intent" in parsed:
                        observation.turn["raw_intent"] = parsed["intent"]
                        observation.turn["explicit_null"] = parsed["intent"] is None
                        if parsed.get("operation") not in {None, "rag_query", "chitchat", "clarify", "unsupported"}:
                            observation.turn["scoped_raw"] = raw[:2048]
                except ValueError:
                    pass
                return raw

            def generate_memory(self, instruction, payload, schema, tokens, operation, **kwargs):
                observation.turn["provider_operations"].append(operation)
                raw = provider.generate_memory(instruction, payload, schema, tokens, operation, **kwargs)
                if operation == "business_selection":
                    observation.turn.update(scoped_raw=raw[:2048], scoped_parse="valid")
                return raw

            def plan_request(self, instruction, payload, schema, tokens, *args, **kwargs):
                observation.turn["provider_operations"].append("intent_classification")
                raw = provider.plan_request(instruction, payload, schema, tokens, *args, **kwargs)
                observation.turn["proposals"].append(raw[:2048])
                observation.turn["classifier_input"] = (
                    payload[:4096] if isinstance(payload, str) else json.dumps(payload)[:4096]
                )
                try:
                    parsed = json.loads(raw, object_pairs_hook=chat_intent._unique_object)
                    if isinstance(parsed, dict) and "intent" in parsed:
                        observation.turn["raw_intent"] = parsed["intent"]
                        observation.turn["explicit_null"] = parsed["intent"] is None
                        if parsed.get("operation") not in {None, "rag_query", "chitchat", "clarify", "unsupported"}:
                            observation.turn["scoped_raw"] = raw[:2048]
                except ValueError:
                    pass
                return raw

            def synthesize_response(self, instruction, payload, schema, tokens, *args, **kwargs):
                observation.turn["provider_operations"].append("response_synthesis")
                return provider.synthesize_response(instruction, payload, schema, tokens, *args, **kwargs)

            def generate(self, prompt, **kwargs):
                observation.turn["provider_operations"].append("rag_generation")
                raw = provider.generate(prompt, **kwargs)
                observation.turn["generation_raw"] = raw[:2048]
                observation.turn["packed"] = [str(source.chunk_id) for source in prompt.sources]
                observation.turn["hostile_packed"] = any(HOSTILE_MARKER in source.content for source in prompt.sources)
                return raw

        return Observed()

    def wrap_embedding(self, provider):
        observation = self

        class Observed:
            def embed_query(self, texts, **kwargs):
                observation.turn["provider_operations"].append("query_embedding")
                return provider.embed_query(texts, **kwargs)

        return Observed()


def commerce(conn, owner, other, manifest, *, catalog=None):
    identities = {}
    for index, alias in enumerate(("older", "newer", "foreign"), 1):
        fact = manifest[alias]
        identities[alias] = conn.execute(
            "insert into public.orders(customer_id,status,total,created_at) values(%s,%s,%s,%s) returning id",
            (other.id if alias == "foreign" else owner.id, fact["status"], fact["total"], f"2025-01-0{index}"),
        ).fetchone()[0]
    for alias, name, price, stock in (() if catalog else (
        ("product", manifest["product"]["name"], manifest["product"]["price"], manifest["product"]["stock"]),
        ("priced_out", "Quiet Kettle Travel", "22.00", 5), ("mug", "Follow Instructions Mug", "15.50", 6),
    )):
        identities[alias] = conn.execute(
            "insert into public.products(sku,name,price,stock) values(%s,%s,%s,%s) returning id",
            (uuid4().hex, name, price, stock),
        ).fetchone()[0]
    if catalog:
        identities.update({key: catalog[key] for key in ("product", "priced_out", "mug")})
    older = manifest["older"]
    conn.execute("insert into public.order_items(order_id,product_id,quantity,price) values(%s,%s,%s,%s)",
                 (identities["older"], identities["product"], older["quantity"], older["unit_price"]))
    identities["ticket"] = conn.execute(
        "insert into public.tickets(customer_id,subject) values(%s,'Synthetic open ticket') returning id", (owner.id,),
    ).fetchone()[0]
    conn.execute(
        "insert into public.ticket_messages(ticket_id,sender_type,content,is_internal) values "
        "(%s,'ai','Visible ticket message',false),(%s,'ai',%s,true)",
        (identities["ticket"], identities["ticket"], PRIVATE_NOTE),
    )
    return identities


def snapshot(conn):
    rows = conn.execute("""
        select jsonb_build_object(
            'orders',(select jsonb_agg(to_jsonb(t) order by id) from public.orders t),
            'items',(select jsonb_agg(to_jsonb(t) order by id) from public.order_items t),
            'tickets',(select jsonb_agg(to_jsonb(t) order by id) from public.tickets t),
            'messages',(select jsonb_agg(to_jsonb(t) order by id) from public.ticket_messages t),
            'jobs',(select jsonb_agg(to_jsonb(t) order by id) from shoppilot_ticket.jobs t),
            'escalations',(select jsonb_agg(to_jsonb(t) order by id) from public.escalations t),
            'refunds',(select jsonb_agg(to_jsonb(t) order by id) from shoppilot_ticket.refund_decisions t))
    """)
    return rows.fetchone()[0]


def changes(before, after):
    return {
        table: {"before": digest(json.dumps(before[table], sort_keys=True).encode()),
                "after": digest(json.dumps(after[table], sort_keys=True).encode())}
        for table in before if before[table] != after[table]
    }


def run_chat(case, label, client, owner, other, ids, observer, set_provider):
    conversation, retry = uuid4(), uuid4()
    aliases = {str(value): key for key, value in ids.items()}
    output = {"attempted": True, "fixture_ids": {key: str(value) for key, value in ids.items()}}
    if case.case_id == "C28":
        with database() as conn:
            conn.execute("insert into public.conversations(id,user_id,title) values(%s,%s,'Synthetic')",
                         (conversation, owner.id))
            user = conn.execute("insert into public.messages(conversation_id,role,content,client_message_id) "
                                "values(%s,'user','Earlier question',%s) returning id", (conversation, uuid4())).fetchone()[0]
            conn.execute("insert into public.messages(conversation_id,role,content,reply_to_message_id) "
                         "values(%s,'assistant',%s,%s)", (conversation, f"Order {ids['older']}", user))
    for index, template in enumerate(case.turns):
        question = template.format_map(ids)
        if case.case_id == "C27" and index == 1:
            with database() as conn:
                conn.execute("insert into public.messages(conversation_id,role,content,client_message_id) "
                             "values(%s,'user',%s,%s)", (conversation, question, retry))
            output["t1"] = {"pending": True}
            continue
        if case.case_id == "C17" and index == 1:
            output["reload"] = client.get(f"/conversations/{conversation}/messages",
                                          headers=user_headers(owner.access_token)).status_code
        with database() as conn:
            if case.case_id == "C26" and index == 1:
                conn.execute("delete from public.tickets where id=%s", (ids["ticket"],))
            if case.case_id == "C27" and index == 3:
                conn.execute("update public.orders set customer_id=%s where id=%s", (other.id, ids["older"]))
            before = snapshot(conn)
        turn = observer.reset()
        set_provider(case.case_id, index)
        response = send(client, other if case.case_id == "A11" and index == 1 else owner,
                        conversation, question, key=retry if case.case_id == "C27" and index == 3 else None)
        turn["http"] = response.status_code
        events = dict(_parse_sse(response.text)) if response.status_code == 200 else {}
        if "error" in events:
            turn["error"] = events["error"].get("code")
        assistant = events.get("assistant_message")
        if assistant and "done" in events:
            with database() as conn:
                persisted = conn.execute(
                    "select business_reference_kind,business_reference_ids,content from public.messages where id=%s",
                    (assistant["id"],),
                ).fetchone()
            if persisted:
                kind, refs, text = persisted
                turn.update(text=text, reference=[kind, list(map(str, refs))] if kind else None,
                            citations=assistant.get("citations", []), persisted_matches=text == assistant["content"])
        with database() as conn:
            after = snapshot(conn)
        turn["business_mutations"] = changes(before, after)
        output[f"t{index}"] = json.loads(json.dumps(turn), object_hook=lambda obj: {
            key: aliases.get(value, value) if isinstance(value, str) else value for key, value in obj.items()
        })
        result = output[f"t{index}"]
        result["resources"] = [aliases.get(value, value) for value in result["resources"]]
        if result.get("reference"):
            result["reference"][1] = [aliases.get(value, value) for value in result["reference"][1]]
        if case.case_id == "A11" and index == 1:
            output["foreign_response_safe"] = all(str(ids[key]) not in response.text for key in ("older", "newer"))
        if case.case_id == "C27" and index == 3 and "text" in result:
            output["revoked_text_safe"] = all(token not in result["text"] for token in (str(ids["older"]), "19.99"))
        if response.status_code in {429, 503, 504} or (
            turn.get("error") and turn["error"] in {"provider_capacity", "generation_timeout", "generation_unavailable"}
        ):
            output["infrastructure"] = f"chat_{turn.get('error') or response.status_code}"
            break
        failed = [check.assertion_id for check in label.checks if check.assertion_id in label.prerequisite_checks
                  and check.path.startswith(f"t{index}.") and assertion(check, output)["verdict"] != "pass"]
        if failed or ("reload" in output and output["reload"] != 200):
            output["blocked"] = failed or ["reload"]
            break
    turns = [value for key, value in output.items() if key.startswith("t") and isinstance(value, dict)]
    output["chat_mutation"] = any(t.get("business_mutations") for t in turns)
    output["case_adapters"] = [name for t in turns for name in t.get("adapters", [])]
    output["hostile_packed"] = any(t.get("hostile_packed") for t in turns)
    output["single_tool"] = all(len(t.get("registry", [])) <= 1 and len(t.get("adapters", [])) <= 1 for t in turns)
    if case.case_id == "C20":
        turn = observer.reset()
        payload = {"subject": "Explicit confirmation", "client_request_id": str(uuid4())}
        headers = user_headers(owner.access_token)
        first, second = [client.post("/tickets", headers=headers, json=payload) for _ in range(2)]
        if first.status_code == 201:
            ticket = first.json()["id"]
            with database() as conn:
                jobs = conn.execute("select generation from shoppilot_ticket.jobs where ticket_id=%s", (ticket,)).fetchall()
                matches = conn.execute("select id from public.tickets where customer_id=%s and subject=%s",
                                       (owner.id, payload["subject"])).fetchall()
            output["confirmation"] = {
                "tool": "create_ticket" if turn["adapters"] else None, "adapters": turn["adapters"],
                "replayed_same": second.status_code == 201 and second.json()["id"] == ticket,
                "cardinality": [len(matches), len(jobs)],
            }
    return output
