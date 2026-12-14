"""Run real queue, publication, and authenticated human operations."""

import asyncio
import json
import os
import time
from decimal import Decimal
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from app.repositories.ticket_jobs import WorkerDatabase
from app.ticket_worker import TicketWorker
from tests.security_support import user_headers
from tests.test_phase_12_financial_facts import seed_current_order

from .agent_chat import snapshot
from .agent_contracts import WorkflowState
from .rag import _vector


class WorkerProvider:
    def __init__(self, issue, observation, *, interrupt=False):
        self.issue = issue
        self.observation = observation
        self.interrupt = interrupt

    def generate_memory(self, _instruction, payload, _schema, _tokens, _operation, **_):
        value = json.loads(payload)
        if "quote" in value:
            self.observation["support_input"] = value
            return '{"supported":true}'
        if self.interrupt:
            raise TimeoutError
        self.observation["classification_input"] = value
        return json.dumps({"issue": self.issue})

    def embed_query(self, texts, **_):
        return [_vector([(0, 1.0)]) for _ in texts]


def reservation_rows(conn, ticket):
    return [[disposition, f"{amount:.2f}", settlement] for disposition, amount, settlement in conn.execute(
        "select disposition,reserved_amount,settlement from shoppilot_ticket.refund_decisions "
        "where ticket_id=%s order by id", (ticket,),
    ).fetchall()]


def state(conn, ticket, client, owner, citation=None):
    with conn.cursor(row_factory=dict_row) as cursor:
        data = cursor.execute("""
            select t.status,t.assigned_to_type as assignment,t.assigned_admin_id::text as admin,
                t.human_clarification_id::text as human_clarification,
                j.status as job,j.generation,j.failure_code as failure,j.work_scope as scope,
                j.outcome as job_outcome,j.id::text as job_id,j.predecessor_id::text as predecessor,
                j.return_input_id::text as return_input,e.type as escalation,e.id::text as escalation_id,
                e.proposed_action->>'reason' as reason,
                m.id::text as message_id,m.content as text,m.clarification_kind as clarification,
                coalesce(m.citations,'[]'::jsonb) as citations,
                (select count(*) from public.ticket_messages where ticket_id=t.id and ai_job_id is not null) as ai_messages
            from public.tickets t
            left join lateral (select * from shoppilot_ticket.jobs where ticket_id=t.id
                               order by generation desc limit 1) j on true
            left join public.escalations e on e.ticket_job_id=j.id
            left join public.ticket_messages m on m.ai_job_id=j.id
            where t.id=%s
        """, (ticket,)).fetchone()
    visible = client.get(f"/tickets/{ticket}/messages", headers=user_headers(owner.access_token))
    data["visible"] = [item["id"] for item in visible.json().get("items", [])] if visible.status_code == 200 else None
    data["visible_publication"] = data["visible"] is not None and data["message_id"] in data["visible"]
    WorkflowState.model_validate({name: data[name] for name in WorkflowState.model_fields if name in data})
    data["citation"] = bool(citation and data["visible_publication"] and
                            [(c["document_id"], c["chunk_id"]) for c in data["citations"]] == [citation])
    data["reservations"] = reservation_rows(conn, ticket)
    data["confirmed"], data["financial_audit"] = conn.execute("""
        select exists(select from shoppilot_ticket.refund_decisions d
            join shoppilot_ticket.jobs j on j.id=d.job_id
            join public.ticket_messages r on r.id=d.confirmation_message_id
            join public.ticket_messages m on m.id=r.in_reply_to_message_id and m.ai_job_id=j.predecessor_id
            join public.tickets t on t.id=d.ticket_id
            where d.ticket_id=%s and r.sender_id=t.customer_id and r.confirmed_order_id=t.order_id
            and r.confirms_whole_refund and m.clarification_kind='refund_confirmation'
            and d.facts_revision=1 and d.order_id=t.order_id),
        exists(select from public.audit_logs where action='ticket.refund_decision'
               and metadata->>'ticket_id'=%s and metadata->>'settlement'='not_settled')
    """, (ticket, str(ticket))).fetchone()
    return data


class Workflow:
    def __init__(self, conn, dsn, client, owner, other, admin, admin2, ids, manifest):
        self.conn = conn
        self.dsn = dsn
        self.client = client
        self.owner, self.other, self.admin, self.admin2 = owner, other, admin, admin2
        self.ids = ids
        self.manifest = manifest
        self.shared_policy = None
        self.knowledge = []
        self.prior_finance_ticket = None

    def http(self, method, path, actor, payload=None):
        return self.client.request(method, path, headers=user_headers(actor.access_token), json=payload)

    def ticket(self, question, order=None):
        response = self.http("POST", "/tickets", self.owner, {
            "subject": question, "order_id": str(order) if order else None, "client_request_id": str(uuid4()),
        })
        if response.status_code != 201:
            raise ValueError(f"ticket_fixture_http_{response.status_code}")
        return response.json()["id"]

    def status(self, ticket, citation=None):
        return state(self.conn, ticket, self.client, self.owner, citation)

    def reply(self, ticket, message, content, *, key=None, **kwargs):
        return self.http("POST", f"/tickets/{ticket}/messages", kwargs.pop("actor", self.owner), {
            "client_message_id": str(key or uuid4()), "in_reply_to_message_id": message, "content": content, **kwargs,
        })

    def reply_is_bound(self, response, ticket, target):
        return response.status_code == 201 and self.conn.execute(
            "select exists(select from public.ticket_messages where id=%s and ticket_id=%s "
            "and in_reply_to_message_id=%s and sender_type='customer' and sender_id=%s and not is_internal)",
            (response.json()["id"], ticket, target, self.owner.id),
        ).fetchone()[0]

    def action_payload(self, ticket):
        state = self.http("GET", f"/admin/tickets/{ticket}/handoff-state", self.admin)
        return {"expected_state": state.json()["expected_state"], "client_request_id": str(uuid4())}

    def take_over(self, ticket, *, actor=None, payload=None):
        return self.http("POST", f"/admin/tickets/{ticket}/takeover", actor or self.admin,
                         payload or self.action_payload(ticket))

    def admin_message(self, ticket, content, *, internal=False, clarify=False):
        return self.http("POST", f"/admin/tickets/{ticket}/messages", self.admin, self.action_payload(ticket) | {
            "visibility": "internal" if internal else "customer", "content": content, "request_reply": clarify,
        })

    def audit(self, ticket, action):
        return self.conn.execute(
            "select count(*) from public.audit_logs where action=%s and metadata->>'ticket_id'=%s",
            (action, ticket),
        ).fetchone()[0]

    def approved_knowledge(self, question, document, chunk):
        quote = self.conn.execute("select content from public.document_chunks where id=%s", (chunk,)).fetchone()[0]
        answer = self.conn.execute("""
            insert into shoppilot_ticket.knowledge_answers
                (question,document_id,document_version,chunk_id,chunk_digest,quote,answer,approval_ref)
            select shoppilot_ticket.ticket_question(%s),id,version,%s,sha256(convert_to(%s,'UTF8')),%s,%s,
                'Part 2 synthetic review' from public.documents where id=%s returning id
        """, (question, chunk, quote, quote, quote, document)).fetchone()[0]
        self.knowledge.append(answer)
        return document, chunk

    def finance_order(self, *, above=False):
        amounts = self.manifest["over_limit" if above else "at_limit"]
        order, product, policy, facts = seed_current_order(
            self.conn, amounts["gross"], customer_id=self.owner.id, shared_policy_and_product=self.shared_policy,
            discount=amounts["discount"],
        )
        self.shared_policy = policy, product
        return order, facts

    def finance_preflight(self, order):
        marker, active, version, currency, limit, facts, reservations = self.conn.execute("""
            select shobj_description(db.oid,'pg_database'), shoppilot_ticket.synthetic_enabled(),
                   p.version,p.currency,p.auto_approval_limit,
                   shoppilot_ticket.evaluate_return_refund(%s,clock_timestamp()),
                   (select count(*) from shoppilot_ticket.refund_decisions where order_id=%s
                    and disposition='internally_approved')
            from pg_database db cross join shoppilot_ticket.return_policies p
            where db.datname=current_database() and p.id=%s
        """, (order, order, self.shared_policy[0])).fetchone()
        assert (marker, active, version, currency, limit) == (
            os.environ["TEST_STACK_ID"], True, self.manifest["policy_version"], self.manifest["currency"],
            Decimal(self.manifest["threshold"]),
        )
        return {"facts": facts, "existing_reservations": reservations, "active": active, "version": version}

    def work(self, issue, *, fault=None, ticket=None, providers=None, before_complete=None):
        out = {"calls": []}
        suite = self
        fake = WorkerProvider(issue, out, interrupt=fault == "provider")

        class Observe(WorkerDatabase):
            async def call(self, statement, *args, before_commit=None):
                name = statement.split("shoppilot_ticket.", 1)[1].split("(", 1)[0]
                out["calls"].append(name)
                if name == "complete":
                    out["candidate"] = args[2].obj
                    if before_complete:
                        before_complete()
                    if fault == "expiry":
                        suite.conn.execute("update shoppilot_ticket.jobs set lease_expires_at=clock_timestamp() "
                                           "where id=%s", (args[0],))
                    if fault == "takeover":
                        result = await asyncio.to_thread(suite.take_over, ticket)
                        out["takeover_http"] = result.status_code
                    if fault in {"takeover", "expiry"}:
                        before = snapshot(suite.conn)
                result = await super().call(statement, *args, before_commit=before_commit)
                if name == "claim" and result:
                    out["claim"] = (result["id"], result["token"])
                if name == "retrieve_public" and isinstance(result, list):
                    out["internal_seen"] = any("Violet Finch" in row["quote"] for row in result)
                if name == "complete":
                    out["publication"] = result
                    if fault in {"takeover", "expiry"}:
                        out["protected_unchanged"] = before == snapshot(suite.conn)
                    if fault == "ack" and result:
                        raise psycopg.OperationalError("controlled loss after commit")
                if name == "receipt":
                    out["receipt_confirmed"] = result
                return result

        async def run():
            generation, embedding, quota, close = providers or (fake, fake, None, None)
            original = generation.generate_memory

            class ObserveGeneration:
                def generate_memory(self, *args, **kwargs):
                    raw = original(*args, **kwargs)
                    payload = json.loads(args[1])
                    if "quote" in payload:
                        out["support_raw"] = raw[:512]
                    else:
                        out["issue_raw"] = raw[:512]
                        from app.services.ticket_graph import classification
                        out["issue"] = classification(raw)
                    return raw

            async with AsyncConnectionPool(self.dsn, min_size=1, max_size=2, open=False) as pool:
                worker = TicketWorker(Observe(pool), ObserveGeneration(), embedding, quota=quota)
                try:
                    started = time.monotonic()
                    out["claimed"] = await worker.once()
                    out["performance"] = {"worker_once_seconds": time.monotonic() - started}
                    if fault == "ack":
                        out["duplicate_claim"] = await worker.once()
                    if fault == "expiry":
                        out["recovered"] = await worker.database.call(
                            "SELECT shoppilot_ticket.recover_expired(25::smallint)")
                finally:
                    await worker.limiters.aclose()
                    if close and not worker.limiters._inflight:
                        close()

        asyncio.run(run())
        return out

    def confirmed_work(self, ticket, initial, *, negative=False, before_complete=None):
        message = initial["message_id"]
        sentence = "I confirm the full-order refund request"
        output = {}
        if negative:
            bad = self.reply(ticket, message, sentence, confirm_whole_refund=True, order_id=str(self.ids["foreign"]))
            output["mismatch_unchanged"] = bad.status_code in {404, 409, 422} and self.status(ticket) == initial
        client_key = uuid4()
        reply = self.reply(ticket, message, sentence, key=client_key, confirm_whole_refund=True)
        output["confirmation_http"] = reply.status_code
        if reply.status_code != 201:
            output["blocked"] = ["confirmation"]
        else:
            output["worker"] = self.work("refund_request", ticket=ticket, before_complete=before_complete)
            before = self.status(ticket)
            replay = self.reply(ticket, message, sentence, key=client_key, confirm_whole_refund=True)
            output["confirmation_replay"] = (replay.status_code == 201 and replay.json()["id"] == reply.json()["id"]
                                             and self.status(ticket) == before)
        return output

    def run_worker(self, case, corpus, *, providers=None):
        key = case.case_id
        issue = {"W01": "knowledge", "W02": "product", "W06": "unsupported", "W09": "mixed",
                 "W10": "knowledge", "W11": "knowledge"}.get(key, "order")
        question = case.turns[0]
        output = {"attempted": True}
        order = None if key in {"W04", "W05", "W16"} else self.ids["older"]
        if key in {"W17", "W18", "W20"}:
            order, _ = self.finance_order(above=key == "W18")
            output["finance_preflight"] = self.finance_preflight(order)
        if key == "W19" and self.shared_policy is not None:
            output["finance_preflight"] = self.finance_preflight(order)
        if key in {"W17", "W18", "W19", "W20"}:
            issue = "refund_request"
        citation = None
        if key in {"W01", "W11"}:
            documents, anchors = corpus[:2]
            citation = self.approved_knowledge(question, documents["returns" if key == "W01" else "internal"],
                                               anchors["return-window" if key == "W01" else "internal-marker"])
        ticket = self.ticket(question, order)
        fault = {"W12": "provider", "W13": "expiry", "W14": "takeover", "W15": "ack"}.get(key)
        first = self.work(issue, fault=fault, ticket=ticket, providers=providers)
        initial = self.status(ticket, citation)
        output.update(ticket=ticket, worker=first, initial=initial)
        if key in {"W13", "W14"}:
            if "publication" in first:
                output["stale_result"] = first["publication"]
            if "recovered" in first:
                output["recovered"] = first["recovered"]
            if "protected_unchanged" in first:
                output["stale_unchanged"] = first["protected_unchanged"]
        if key == "W15":
            output["receipt_confirmed"] = first.get("receipt_confirmed")
            output["duplicate_claim"] = first.get("duplicate_claim")
        if key in {"W05", "W09", "W16"}:
            if not initial["visible_publication"] or initial["clarification"] not in {"order", "details"}:
                output["blocked"] = ["initial-clarification"]
            else:
                data = {"order_id": str(self.ids["older"])} if initial["clarification"] == "order" else {}
                reply = self.reply(ticket, initial["message_id"], case.turns[1], **data)
                output["reply_bound"] = self.reply_is_bound(reply, ticket, initial["message_id"])
                if reply.status_code != 201:
                    output["blocked"] = ["customer-reply"]
                else:
                    output["worker"] = self.work("order", ticket=ticket)
                if key == "W16" and first.get("claim"):
                    before = snapshot(self.conn)
                    with psycopg.connect(self.dsn) as worker:
                        output["stale_result"] = worker.execute(
                            "select shoppilot_ticket.complete(%s,%s,%s)",
                            (*first["claim"], Jsonb(first["candidate"])),
                        ).fetchone()[0]
                    output["stale_unchanged"] = before == snapshot(self.conn)
        if key in {"W17", "W18", "W20"}:
            output.update(self.confirmed_work(ticket, initial, negative=key == "W17"))
        if key == "W18" and not output.get("blocked"):
            changed_order, old = self.finance_order(above=True)
            self.finance_preflight(changed_order)
            changed_ticket = self.ticket(question, changed_order)
            self.work("refund_request", ticket=changed_ticket)
            changed_initial = self.status(changed_ticket)
            changed = self.confirmed_work(
                changed_ticket, changed_initial, before_complete=lambda: self.revise_facts(changed_order, old),
            )
            publication = changed.get("worker", {}).get("publication")
            if publication is not None:
                after = self.status(changed_ticket)
                output["stale_finance"] = {
                    "result": publication.get("error"),
                    "unchanged": after["reservations"] == [] and after["ai_messages"] == changed_initial["ai_messages"],
                }
            self.postpone_retry(changed_ticket)
        if key == "W20" and not output.get("blocked"):
            output["prior_reservations"] = reservation_rows(self.conn, ticket)
            self.finance_preflight(order)
            ticket = self.ticket("Second inquiry on order", order)
            output["worker"] = self.work("refund_request", ticket=ticket)
        output["state"] = self.status(ticket, citation)
        if key == "W17" and output["state"]["reservations"]:
            self.prior_finance_ticket = ticket
        if key in {"W12", "W13"}:  # Leave the observed retry intact; prevent this case from owning later claims.
            self.postpone_retry(ticket)
        if not first["claimed"]:
            output["infrastructure"] = "no_worker_claim"
        if first.get("claim"):
            first["claim"] = first["claim"][0]
        if isinstance(output["worker"].get("claim"), tuple):
            output["worker"]["claim"] = output["worker"]["claim"][0]
        return output

    def revise_facts(self, order, facts):
        return self.conn.execute("select shoppilot_ticket.append_order_facts(%s,%s)", (
            order, Jsonb(facts | {"revision": 2, "source_ref": "part2-updated", "conflicting": True}),
        )).fetchone()[0]

    def postpone_retry(self, ticket):
        self.conn.execute("update shoppilot_ticket.jobs set available_at=clock_timestamp()+interval '1 day' "
                          "where ticket_id=%s and status='queued'", (ticket,))

    def decision(self, ticket, action, *, revise=None):
        before = self.status(ticket)
        escalation = before["escalation_id"]
        detail = self.http("GET", f"/admin/escalations/{escalation}", self.admin)
        if detail.status_code != 200:
            return {"blocked": ["escalation-detail"], "detail_status": detail.status_code}
        path = f"/admin/escalations/{escalation}/{action}"
        payload = {"expected_fingerprint": detail.json()["proposal"]["fingerprint"],
                   "client_request_id": str(uuid4()), "reason": "Synthetic reviewed decision"}
        updated = None
        if revise:
            order, facts = revise
            updated = self.revise_facts(order, facts)
            self.finance_preflight(order)
        response = self.http("POST", path, self.admin, payload)
        decision_started = time.monotonic()
        final = self.status(ticket)
        replay = self.http("POST", path, self.admin, payload) if response.status_code == 200 else None
        decision_seconds = time.monotonic() - decision_started
        receipts = self.conn.execute(
            "select id::text, message_id::text from shoppilot_ticket.escalation_decisions "
            "where escalation_id=%s and actor_id=%s", (escalation, self.admin.id),
        ).fetchall()
        audit_action = {"approve": "approved", "reject": "rejected", "acknowledge": "acknowledged"}[action]
        return {
            "decision_status": response.status_code, "state": final, "detail": detail.json(),
            "decision_unchanged": before == final and not receipts and self.audit(ticket, f"escalation.{audit_action}") == 0,
            "facts_changed": updated == 2, "decision_count": len(receipts),
            "decision_receipt": bool(len(receipts) == 1 and receipts[0][1] in (final["visible"] or []) and
                                     self.audit(ticket, f"escalation.{audit_action}") == 1 and replay is not None and
                                     replay.status_code == 200 and replay.json().get("replayed") is True),
            "performance": {"administrator_action_seconds": decision_seconds},
        }

    def handoff_receipts(self, ticket):
        return self.conn.execute(
            "select operation,actor_id::text from shoppilot_ticket.ticket_operations "
            "where ticket_id=%s order by created_at", (ticket,),
        ).fetchall()

    def run_human(self, case, *, probe_note):
        key = case.case_id
        result = {"attempted": True}
        if key in {"H02", "H03", "H05"}:
            order, facts = self.finance_order(above=key != "H05")
            result["finance_preflight"] = self.finance_preflight(order)
            ticket = self.ticket("I request a full refund for my linked order", order)
            self.work("refund_request", ticket=ticket)
            initial = self.status(ticket)
            confirmation = self.confirmed_work(ticket, initial)
            confirmation.get("worker", {}).pop("claim", None)
            result.update(confirmation)
            if result.get("blocked"):
                return result
            result.update(self.decision(ticket, "acknowledge" if key == "H05" else "approve",
                                        revise=(order, facts) if key == "H02" else None))
            return result
        if key in {"H01", "H04"}:
            ticket = self.ticket("Can you arrange a replacement handle?")
            self.work("unsupported", ticket=ticket)
            if key == "H04":
                return result | self.decision(ticket, "reject")
            state = self.status(ticket)
            target = state["escalation_id"]
            listing = self.http("GET", "/admin/escalations?status=pending", self.admin)
            detail = self.http("GET", f"/admin/escalations/{target}", self.admin)
            return result | {"state": state,
                             "listed": listing.status_code == 200 and
                             any(item["id"] == target for item in listing.json()["items"]),
                             "review_type": detail.json().get("type"),
                             "fingerprint": len(detail.json().get("proposal", {}).get("fingerprint", "")) == 64}
        order = self.ids["older"]
        prior_ticket = self.prior_finance_ticket
        prior_reservations = None
        if key == "H10" and prior_ticket:
            order = self.conn.execute("select order_id from public.tickets where id=%s", (prior_ticket,)).fetchone()[0]
            prior_reservations = reservation_rows(self.conn, prior_ticket)
            result["finance_preflight"] = self.finance_preflight(order)
        ticket = self.ticket("Order status", order)
        payload = self.action_payload(ticket)
        if key == "H11":
            before = self.status(ticket)
            denied = self.take_over(ticket, actor=self.owner, payload=payload)
            result["unauthorized_unchanged"] = (
                denied.status_code == 403 and before == self.status(ticket) and not self.handoff_receipts(ticket)
            )
        takeover = self.take_over(ticket, payload=payload)
        if takeover.status_code != 200:
            return result | {"blocked": ["takeover"], "takeover_http": takeover.status_code}
        if key == "H11":
            replay = self.take_over(ticket, payload=payload)
            conflict = self.take_over(ticket, payload=payload | {"reason": "Different reason"})
            before = self.status(ticket)
            another_admin = self.take_over(ticket, actor=self.admin2, payload=self.action_payload(ticket))
            result.update(replayed=replay.status_code == 200 and replay.json().get("replayed") is True,
                          conflict=conflict.status_code, operation_count=len(self.handoff_receipts(ticket)),
                          other_admin_unchanged=another_admin.status_code == 409 and self.status(ticket) == before)
        if key == "H07":
            public = self.admin_message(ticket, "PART2_PUBLIC_NOTE")
            private = self.admin_message(ticket, "PART2_PRIVATE_NOTE", internal=True)
            customer = self.http("GET", f"/tickets/{ticket}/messages", self.owner)
            if customer.status_code == 200 and public.status_code == 201:
                result["visible"] = customer.text
            if private.status_code == 201:
                result["private_stored"] = self.conn.execute(
                    "select exists(select from public.ticket_messages where ticket_id=%s and is_internal and content=%s)",
                    (ticket, "PART2_PRIVATE_NOTE"),
                ).fetchone()[0]
            result.update(probe_note(ticket))
        if key in {"H08", "H09", "H10"}:
            clarification = self.admin_message(ticket, "Please specify what to check.", clarify=True)
            message = clarification.json().get("clarification_id")
            if clarification.status_code != 201 or not message:
                return result | {"blocked": ["human-clarification"], "clarification_http": clarification.status_code}
            pending = self.status(ticket)
            result["human_bound"] = pending["human_clarification"] == message
            if key == "H09":
                for name, target, options in (
                    ("wrong", str(uuid4()), {}), ("foreign", message, {"actor": self.other}),
                    ("finance", message, {"confirm_whole_refund": True}),
                ):
                    rejected = self.reply(ticket, target, "Synthetic test", **options)
                    result[f"{name}_unchanged"] = rejected.status_code in {403, 404, 409, 422} and (
                        self.status(ticket) == pending)
            if key in {"H09", "H10"}:
                customer_reply = self.reply(ticket, message, "Order status")
                result["reply_bound"] = self.reply_is_bound(customer_reply, ticket, message)
                if customer_reply.status_code != 201:
                    return result | {"blocked": ["human-reply"], "reply_http": customer_reply.status_code}
                if key == "H10":
                    response = self.http("POST", f"/admin/tickets/{ticket}/return-to-ai", self.admin,
                                         self.action_payload(ticket) | {
                                             "input_message_id": customer_reply.json()["id"],
                                             "reason_code": "customer_followup",
                                         })
                    if response.status_code != 200:
                        return result | {"blocked": ["return-to-ai"], "return_http": response.status_code}
                    work = self.work("refund_request", ticket=ticket)
                    work.pop("claim", None)
                    after = self.status(ticket)
                    result.update(return_bound=after["return_input"] == customer_reply.json()["id"],
                                  financial_read="read_return_facts" in work["calls"], worker=work)
                    if prior_ticket:
                        result["financial_preserved"] = (prior_reservations == reservation_rows(self.conn, prior_ticket)
                                                         and after["reservations"] == [])
        receipts = self.handoff_receipts(ticket)
        result["handoff_receipt"] = (("takeover", str(self.admin.id)) in receipts
                                     and self.audit(ticket, "ticket.taken_over") == 1)
        result["state"] = self.status(ticket)
        return result
