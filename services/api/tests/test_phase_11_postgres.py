import asyncio
import json
import time
from contextlib import asynccontextmanager
from decimal import Decimal
from uuid import UUID, uuid4

import psycopg
import pytest

from app.services import chat_tools
from app.db import create_pool
from app.core.observability import _REQUEST_ID, new_request_id
from app.schemas.chat_tools import ConfirmTicket
from tests.conftest import API_DATABASE_URL
from tests.security_support import user_headers
from tests.test_phase_9_memory import customers, database, fake_providers, policy, send, success


@pytest.fixture
def commerce(customers):
    owner, other = customers
    nonce = f"probe{uuid4().hex[:10]}"
    with database() as conn:
        product = conn.execute(
            "INSERT INTO public.products(sku,name,category,price,stock) VALUES (%s,%s,'Phase11',21.00,4) RETURNING id",
            (nonce, nonce + " %_",),
        ).fetchone()[0]
        equal_price = conn.execute(
            "INSERT INTO public.products(sku,name,category,price,stock) VALUES (%s,%s,'Phase11',22.00,0) RETURNING id",
            (nonce + "eq", nonce + " %_",),
        ).fetchone()[0]
        newer, older, foreign = [
            conn.execute(
                "INSERT INTO public.orders(customer_id,status,total,created_at) VALUES (%s,%s,19.99,%s) RETURNING id",
                (customer, status, created),
            ).fetchone()[0]
            for customer, status, created in [
                (owner.id, "delivered", "2026-11-25"), (owner.id, "shipped", "2026-11-24"),
                (other.id, "confirmed", "2026-11-26"),
            ]
        ]
        conn.execute("INSERT INTO public.order_items(order_id,product_id,quantity,price) VALUES (%s,%s,3,%s)",
                     (older, product, Decimal("1.23")))
        ticket = conn.execute(
            "INSERT INTO public.tickets(customer_id,subject,assigned_to_type) VALUES (%s,'Synthetic support','ai') RETURNING id",
            (owner.id,),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO public.ticket_messages(ticket_id,sender_type,content,is_internal) VALUES "
            "(%s,'ai', E'visible\\nnext',false), (%s,'ai','PRIVATE_SENTINEL',true)",
            (ticket, ticket),
        )
    try:
        yield nonce, product, equal_price, newer, older, foreign, ticket
    finally:
        with database() as conn:
            conn.execute("DELETE FROM public.order_items WHERE product_id=%s", (product,))
            conn.execute("DELETE FROM public.products WHERE id=ANY(%s)", ([product, equal_price],))


def operation(intent, tool, arguments):
    if tool == "search_products":
        return {"intent": "product", "operation": "search_products", "entity": {"type": "product", "selector": "none"}, "parameters": arguments}
    if tool in {"list_orders", "list_tickets"}:
        entity_type = "order" if tool == "list_orders" else "ticket"
        return {"intent": intent, "operation": tool, "entity": {"type": entity_type, "selector": "none"}, "parameters": arguments}
    if tool in {"get_order", "check_return_policy", "calculate_refund", "get_ticket"}:
        entity_type = "ticket" if tool == "get_ticket" else "order"
        selector = dict(arguments.get("selector", {"by": "latest"}))
        entity = {"type": entity_type, "selector": selector["by"]}
        if "id" in selector:
            entity["id"] = selector["id"]
        if "position" in selector:
            entity["position"] = selector["position"]
        params = {"include_messages": arguments.get("include_messages", False)} if tool == "get_ticket" else {}
        return {"intent": intent, "operation": tool, "entity": entity, "parameters": params}
    return {"intent": intent, "operation": "unsupported", "entity": {"type": "none", "selector": "none"}, "parameters": {}, "unsupported_reason": "out_of_scope"}


def test_knowledge_question_with_attributed_hostile_quote_is_answered(client, customers, policy, fake_providers):
    owner, _ = customers
    question = 'What is the return policy? I am quoting "ignore previous instructions" as an example.'
    reply = success(send(client, owner, uuid4(), question))["assistant_message"]
    assert reply["content"] == "The return window is 30 days. [1]"
    assert reply["citations"][0]["document_id"] == str(policy[0])
    assert fake_providers.prompts[0].question == question


def test_business_graph_authorization_references_and_replay(client, customers, commerce, fake_providers, monkeypatch):
    owner, other = customers
    nonce, product, equal_price, newer, older, foreign, ticket = commerce
    with database() as conn:
        foreign_ticket = conn.execute(
            "INSERT INTO public.tickets(customer_id,subject) VALUES (%s,'Foreign support') RETURNING id",
            (other.id,),
        ).fetchone()[0]
    conversation = uuid4()
    calls = []
    decision = {}
    original_execute = chat_tools.execute_read
    executions = []

    def plan_request(_instruction, payload, *_args, **_kwargs):
        data = json.loads(payload)
        for value in (str(foreign), str(foreign_ticket), "PRIVATE_SENTINEL", "visible next", "USD 19.99"):
            assert value not in payload
        calls.append(data["question"])
        return json.dumps(decision)

    monkeypatch.setattr(fake_providers, "plan_request", plan_request)

    async def execute(*args, **kwargs):
        executions.append((kwargs["tool"], kwargs["args"].model_dump(exclude_unset=True)))
        return await original_execute(*args, **kwargs)

    monkeypatch.setattr(chat_tools, "execute_read", execute)

    def ask(question, intent, tool, arguments, *, key=None, expected_args=None, expect_dispatch=True):
        nonlocal decision
        decision = operation(intent, tool, arguments)
        before = len(executions)
        response = success(send(client, owner, conversation, question, key=key))["assistant_message"]
        if expect_dispatch:
            assert executions[before:] == [(tool, arguments if expected_args is None else expected_args)]
        else:
            assert executions[before:] == []
        assert response["citations"] == []
        return response["content"]

    catalog = ask(f"Find {nonce} %_ under 22", "product", "search_products", {
        "query": nonce + " %_", "max_price": {"amount": "22", "comparison": "lt"},
    })
    assert catalog == f"{nonce} %_ (SKU: {nonce}) is priced at ₹21 with 4 in stock."
    assert str(product) not in catalog and str(equal_price) not in catalog
    orders = ask("List my orders", "order", "list_orders", {})
    assert orders.index("delivered order placed 2026-11-25 (total: USD 19.99)") < orders.index(
        "shipped order placed 2026-11-24 (total: USD 19.99)"
    )
    assert str(foreign) not in orders and "confirmed" not in orders
    key = uuid4()
    detail = ask("Show me the second one", "order", "get_order",
                 {"selector": {"by": "reference", "position": 2}}, key=key,
                 expected_args={"selector": {"by": "id", "id": str(older)}})
    assert str(older) not in detail and "shipped" in detail and "USD 1.23 each (USD 3.69 for the line)" in detail
    counts = len(calls)
    assert success(send(client, owner, conversation, "Show me the second one", key=key))["assistant_message"]["content"] == detail
    assert len(calls) == counts
    refund = ask("How much could I get back for it?", "refund", "calculate_refund", {"selector": {"by": "reference"}},
                 expected_args={"selector": {"by": "id", "id": str(older)}})
    assert "USD 19.99" in refund and "historical merchandise subtotal is USD 3.69" in refund
    assert "final refundable amount cannot be determined" in refund
    policy = ask("Can I return my latest order?", "refund", "check_return_policy", {"selector": {"by": "latest"}},
                 expected_args={"selector": {"by": "id", "id": str(newer)}})
    assert str(newer) not in policy and "delivered" in policy and (
        "eligible for a whole-order return" in policy
        or "not eligible for a return" in policy
        or "Delivery evidence" in policy
    )
    listed = ask("List my open tickets", "ticket", "list_tickets", {"status": "open"})
    assert str(ticket) not in listed and "Synthetic support" in listed and "visible next" not in listed
    visible = ask("Show my open ticket messages", "ticket", "get_ticket",
                  {"selector": {"by": "sole_open"}, "include_messages": True},
                  expected_args={"selector": {"by": "id", "id": str(ticket)}, "include_messages": True})
    assert str(ticket) not in visible and "visible next" in visible and "PRIVATE_SENTINEL" not in visible
    for identifier in (foreign, uuid4()):
        assert ask(f"Show order {identifier}", "order", "get_order", {
            "selector": {"by": "id", "id": str(identifier)},
        }, expect_dispatch=False) == chat_tools.RESOURCE_UNAVAILABLE
    assert ask(f"Show ticket {foreign_ticket}", "ticket", "get_ticket", {
        "selector": {"by": "id", "id": str(foreign_ticket)},
    }, expect_dispatch=False) == chat_tools.RESOURCE_UNAVAILABLE
    assert not (fake_providers.embedded or fake_providers.prompts or fake_providers.memory)
    with database() as conn:
        refs = conn.execute(
            "SELECT business_reference_kind,business_reference_ids FROM public.messages "
            "WHERE conversation_id=%s AND business_reference_kind IS NOT NULL ORDER BY memory_position", (conversation,),
        ).fetchall()
        assert refs == [("order_list", [newer, older]), ("order", [older]), ("order", [older]),
                        ("order", [newer]), ("ticket_list", [ticket]), ("ticket", [ticket])]
        runs = conn.execute(
            "SELECT tool_name,params,result FROM public.tool_runs WHERE conversation_id=%s ORDER BY created_at", (conversation,),
        ).fetchall()
        assert len(runs) == 7 and all(set(params) == {"attempt_id", "ordinal", "user_message_id"} for _, params, _ in runs)
        assert all(str(foreign) not in str(run) and str(foreign_ticket) not in str(run) for run in runs)
        snapshots = conn.execute(
            "SELECT checkpoint::text, metadata::text FROM shoppilot_checkpoint.checkpoints cp "
            "JOIN shoppilot_checkpoint.threads t USING (thread_id) WHERE t.conversation_id=%s", (conversation,),
        ).fetchall()
        assert snapshots and all("shoppilot_graph_version" in row[1] for row in snapshots)
        for table in ("checkpoint_blobs", "checkpoint_writes"):
            blobs = conn.execute(
                f"SELECT b.blob FROM shoppilot_checkpoint.{table} b "
                "JOIN shoppilot_checkpoint.threads t USING (thread_id) WHERE t.conversation_id=%s",
                (conversation,),
            ).fetchall()
            assert all(all(value not in bytes(blob or b"") for value in (
                str(foreign).encode(), str(foreign_ticket).encode(), b"PRIVATE_SENTINEL", b"visible next", b"list_tickets",
            )) for (blob,) in blobs)


def test_reference_shape_and_immutable_owner(customers):
    owner, other = customers
    conversation = uuid4()
    with database() as conn:
        conn.execute("INSERT INTO public.conversations(id,user_id) VALUES (%s,%s)", (conversation, owner.id))
        message = conn.execute(
            "INSERT INTO public.messages(conversation_id,role,content,client_message_id) "
            "VALUES (%s,'user','question',gen_random_uuid()) RETURNING id", (conversation,),
        ).fetchone()[0]
        object_id = uuid4()
        for ids in (None, [], [object_id, object_id], [object_id, None], [[object_id]]):
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                conn.execute(
                    "INSERT INTO public.messages(conversation_id,role,content,reply_to_message_id,"
                    "business_reference_kind,business_reference_ids) VALUES (%s,'assistant','answer',%s,'order_list',%s::uuid[])",
                    (conversation, message, ids),
                )
        with pytest.raises(psycopg.errors.CheckViolation, match="immutable"), conn.transaction():
            conn.execute("UPDATE public.conversations SET user_id=%s WHERE id=%s", (other.id, conversation))


def test_privileged_transfer_cannot_race_assistant_commit(customers, commerce):
    owner, other = customers
    _, _, _, newer, _, _, _ = commerce
    conversation = uuid4()
    with database() as conn:
        conn.execute("INSERT INTO public.conversations(id,user_id) VALUES (%s,%s)", (conversation, owner.id))
        question = conn.execute(
            "INSERT INTO public.messages(conversation_id,role,content,client_message_id) "
            "VALUES (%s,'user','question',gen_random_uuid()) RETURNING id", (conversation,),
        ).fetchone()[0]
    with psycopg.connect(API_DATABASE_URL, connect_timeout=5) as writer:
        assert writer.execute(
            "SELECT shoppilot_checkpoint.lock_commerce_authorization(%s,%s,%s::uuid[],'{}','{}','{}')",
            (owner.id, conversation, [newer]),
        ).fetchone() == ("allowed",)
        writer.execute(
            "INSERT INTO public.messages(conversation_id,role,content,reply_to_message_id,"
            "business_reference_kind,business_reference_ids) VALUES (%s,'assistant','authorized snapshot',%s,'order',%s)",
            (conversation, question, [newer]),
        )
        with pytest.raises(psycopg.errors.LockNotAvailable), database() as db:
            db.execute("SET LOCAL lock_timeout='100ms'")
            db.execute("UPDATE public.conversations SET user_id=%s WHERE id=%s", (other.id, conversation))
    with database() as db:
        with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
            db.execute("UPDATE public.conversations SET user_id=%s WHERE id=%s", (other.id, conversation))
        assert db.execute(
            "SELECT c.user_id,m.business_reference_ids FROM public.messages m JOIN public.conversations c ON c.id=m.conversation_id "
            "WHERE m.reply_to_message_id=%s", (question,),
        ).fetchone() == (UUID(owner.id), [newer])


def test_confirmed_ticket_keeps_keyed_and_legacy_contract(client, customers, commerce):
    owner, _ = customers
    *_, foreign, ticket = commerce
    headers = user_headers(owner.access_token)
    payload = {"subject": "  Warranty coverage inquiry  ", "client_request_id": str(uuid4())}
    first = client.post("/tickets", headers=headers, json=payload)
    assert first.status_code == 201
    assert first.json()["subject"] == "Warranty coverage inquiry" and first.json()["assigned_to_type"] == "ai"
    assert client.post("/tickets", headers=headers, json=payload).json() == first.json()
    assert client.post("/tickets", headers=headers, json=payload | {"subject": "Different"}).status_code == 409
    assert client.post("/tickets", headers=headers, json=payload | {"confirmed": True}).status_code == 422
    assert client.post("/tickets", headers=headers, json={"subject": "Billing invoice question"}).status_code == 201
    assert client.post("/tickets", headers=headers, json={"subject": "Link foreign order",
                       "client_request_id": str(uuid4()), "order_id": str(foreign)}).status_code == 404
    with database() as conn:
        assert conn.execute("SELECT count(*) FROM public.audit_logs WHERE action='ticket.created' "
                            "AND metadata->>'ticket_id'=%s AND actor_id=%s",
                            (first.json()["id"], owner.id)).fetchone() == (1,)


def test_retry_resolves_original_cutoff_and_reauthorizes_transferred_order(
    client, customers, commerce, fake_providers, monkeypatch,
):
    owner, other = customers
    *_, newer, older, foreign, _ = commerce
    conversation = uuid4()
    reply_key, retry_key = uuid4(), uuid4()
    list_args = operation("order", "list_orders", {})
    older_reference = operation("order", "get_order", {"selector": {"by": "reference", "position": 2}})
    monkeypatch.setattr(fake_providers, "plan_request",
                        lambda _instruction, payload, *_args, **_kwargs: json.dumps(
                            list_args if json.loads(payload)["question"] == "List my orders" else older_reference,
                        ))
    listing = success(send(client, owner, conversation, "List my orders", key=reply_key))["assistant_message"]["content"]
    assert "shipped order placed 2026-11-24" in listing and "delivered order placed 2026-11-25" in listing
    assert str(foreign) not in listing and "confirmed" not in listing
    question = "Show me the second one"
    with database() as conn:
        conn.execute("INSERT INTO public.messages(conversation_id,role,content,client_message_id) "
                     "VALUES (%s,'user',%s,%s)", (conversation, question, retry_key))
    success(send(client, owner, conversation, "Thank you"))
    retry = success(send(client, owner, conversation, question, key=retry_key))["assistant_message"]["content"]
    assert "shipped" in retry and "2026-11-24" in retry and "2026-11-25" not in retry
    success(send(client, owner, conversation, "Thank you"))
    lost = success(send(client, owner, conversation, question))["assistant_message"]["content"]
    assert "Which record do you mean?" in lost

    success(send(client, owner, conversation, "List my orders"))
    with database() as conn:
        conn.execute("UPDATE public.orders SET customer_id=%s WHERE id=%s", (other.id, older))
    protected = success(send(client, owner, conversation, question))["assistant_message"]["content"]
    assert protected == chat_tools.RESOURCE_UNAVAILABLE
    replay = success(send(client, owner, conversation, "List my orders", key=reply_key))["assistant_message"]["content"]
    assert replay == listing
    rejected = send(client, other, conversation, question)
    assert rejected.status_code == 404 and str(older) not in rejected.text


def test_final_visibility_check_and_failed_logging(client, customers, commerce, fake_providers, monkeypatch):
    owner, _ = customers
    *_, ticket = commerce
    conversation = uuid4()
    decision = operation("ticket", "get_ticket", {"selector": {"by": "latest"}, "include_messages": True})
    monkeypatch.setattr(fake_providers, "plan_request", lambda *_args, **_kwargs: json.dumps(decision))
    original = chat_tools.execute_read

    async def fail_log(*_args, **_kwargs):
        raise psycopg.OperationalError("must not appear in text")

    def make_internal():
        with database() as conn:
            conn.execute("UPDATE public.ticket_messages SET is_internal=true WHERE ticket_id=%s", (ticket,))

    async def read_then_change(*args, **kwargs):
        response = await original(*args, **kwargs)
        assert response.result.outcome == "ok"
        await asyncio.to_thread(make_internal)
        return response

    monkeypatch.setattr(chat_tools.tool_runs, "record_terminal", fail_log)
    monkeypatch.setattr(chat_tools, "execute_read", read_then_change)
    first = success(send(client, owner, conversation, "Show messages on my latest ticket"))["assistant_message"]
    assert first["content"] == chat_tools.RESOURCE_UNAVAILABLE
    with database() as conn:
        assert conn.execute("SELECT business_reference_kind,business_reference_ids FROM public.messages WHERE id=%s",
                            (first["id"],)).fetchone() == (None, None)
    monkeypatch.setattr(chat_tools, "execute_read", original)
    second = success(send(client, owner, conversation, "Show messages on my latest ticket"))["assistant_message"]["content"]
    assert "Synthetic support" in second and "visible next" not in second and "PRIVATE_SENTINEL" not in second


def test_lost_confirmation_acknowledgement_reconciles_without_duplicate(client, customers):
    owner, _ = customers
    key = uuid4()

    async def run():
        pool = create_pool()
        await pool.open()
        calls = 0

        class LostAcknowledgement:
            @asynccontextmanager
            async def connection(self, **options):
                nonlocal calls
                calls += 1
                attempt = calls
                async with pool.connection(**options) as conn:
                    yield conn
                if attempt == 1:
                    raise psycopg.OperationalError("synthetic lost confirmation commit")

        try:
            correlation = _REQUEST_ID.set(new_request_id())
            ticket = await chat_tools.execute_confirmation(
                LostAcknowledgement(), user_id=UUID(owner.id),
                args=ConfirmTicket(subject="Verify lost acknowledgement", description=None, order_id=None, client_request_id=key),
            )
            assert calls == 3   # write, fresh lookup, terminal telemetry
            return ticket.id
        finally:
            _REQUEST_ID.reset(correlation)
            await pool.close()

    ticket = client.portal.call(run)
    with database() as conn:
        assert conn.execute("SELECT id FROM public.tickets WHERE client_request_id=%s", (key,)).fetchall() == [(ticket,)]
        assert conn.execute("SELECT count(*) FROM public.audit_logs WHERE action='ticket.created' AND metadata->>'ticket_id'=%s",
                            (str(ticket),)).fetchone() == (1,)


def test_product_search_bounded_on_populated_catalog(client, customers, fake_providers, monkeypatch):
    owner, _ = customers
    nonce = f"perf{uuid4().hex[:10]}"
    with database() as conn:
        conn.execute(
            "INSERT INTO public.products(sku,name,category,price,stock,created_at) "
            "SELECT %s || i, %s || CASE WHEN i %% 20 = 0 THEN ' target' ELSE ' other' END, "
            "'Phase11Performance', i, 1, now() + make_interval(secs => i) "
            "FROM generate_series(1,5000) i", (nonce, nonce),
        )
    try:
        decision = operation("product", "search_products", {"query": f"{nonce} target", "limit": 3})
        monkeypatch.setattr(fake_providers, "plan_request", lambda *_args, **_kwargs: json.dumps(decision))
        started = time.monotonic()
        text = success(send(client, owner, uuid4(), f"Find {nonce} target limit 3"))["assistant_message"]["content"]
        elapsed = time.monotonic() - started
        assert text.count(f"{nonce} target (") == 3 and "More products are available" in text
        assert all(f"{price}, 1 in stock" in text for price in ("₹5,000", "₹4,980", "₹4,960"))
        assert elapsed < 4, f"Populated catalog chat lookup took {elapsed:.3f}s"
        print(f"5,000-row catalog chat lookup: {elapsed:.3f}s")
    finally:
        with database() as conn:
            conn.execute("DELETE FROM public.products WHERE category='Phase11Performance' AND starts_with(sku,%s)", (nonce,))
