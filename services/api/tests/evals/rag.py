"""Run the existing RAG boundaries with isolated synthetic fixtures."""

import json
import os
import time
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from threading import local
from uuid import uuid4

import httpx
from psycopg.rows import dict_row

from app.core.observability import provider_metrics
from app.core.provider_budget import SharedProviderBudget
from app.core.provider_retry import KIND_RATE_LIMITED, ProviderCallError
from app.main import app
from app.services import conversation_memory, embeddings, generation, rag, retrieval
from app.services.chat_graph import ReplyTemplate
from app.services.rag_output import parse_model_answer
from app.services.rag_prompt import INSUFFICIENT_EVIDENCE_MESSAGE
from tests.security_support import create_user, delete_user, user_headers
from tests.test_documents_units import _build_pdf
from tests.test_phase_7_chat_integration import _parse_sse
from tests.test_phase_9_memory import database, seed_pairs, send

from .budget import delta
from .contracts import indexed
from .scoring import (
    acknowledges_conflict, map_anchor, ratio, retrieval_metrics, review_claim, score_answer, unavailable_metrics,
)


def _vector(indexes):
    values = [0.0] * embeddings.EMBEDDING_DIMENSIONS
    for index, value in indexes:
        values[index] = value
    return values


@contextmanager
def corpus_fixture(client, corpus, mode, fixture_doc_ids):
    """Create exactly one inventory per run; map evidence before executing cases."""
    documents = indexed(corpus.documents)
    identities = {}
    uploads = []
    direct = []
    with ExitStack() as clean:
        admins = []
        if mode == "live_full":
            for _ in range(3):
                admin = create_user(role="admin")
                clean.callback(delete_user, admin)
                admins.append(admin)
        if mode == "live_embeddings":
            provider = embeddings.create_gemini_provider()
            vectors = dict(zip(fixture_doc_ids, provider.embed_documents(
                [documents[key].text for key in fixture_doc_ids]
            ), strict=True))
        else:
            vectors = {key: _vector([(index, 1.0)]) for index, key in enumerate(documents)}
        try:
            for index, key in enumerate(fixture_doc_ids):
                doc = documents[key]
                if mode == "live_full" and doc.ready:
                    admin = admins[index % len(admins)]
                    response = client.post("/admin/documents", headers=user_headers(admin.access_token),
                                           data={"visibility": doc.visibility},
                                           files={"file": (f"{doc.title}.pdf", _build_pdf([doc.text]), "application/pdf")})
                    if response.status_code != 201:
                        raise RuntimeError("synthetic_pdf_upload_failed")
                    identity = response.json()["id"]
                    uploads.append((identity, admin))
                    if response.json()["status"] != "ready":
                        raise RuntimeError("synthetic_pdf_not_ready")
                    # Titles are model-visible; fixture IDs are not.
                else:
                    with database() as conn:
                        identity = conn.execute(
                            "insert into public.documents(title,storage_path,visibility,status) "
                            "values (%s,%s,%s,%s) returning id",
                            (doc.title, f"phase15/{uuid4()}.pdf", doc.visibility, "ready" if doc.ready else "failed"),
                        ).fetchone()[0]
                        direct.append(identity)
                        conn.execute(
                            "insert into public.document_chunks(document_id,chunk_index,content,embedding) "
                            "values (%s,0,%s,%s::extensions.vector)",
                            (identity, doc.text, str(vectors[key])),
                        )
                identities[key] = str(identity)
            with database() as conn, conn.cursor(row_factory=dict_row) as cursor:
                cursor.execute(
                    "select id::text,document_id::text,chunk_index,content from public.document_chunks "
                    "where document_id = any(%s::uuid[])", (list(identities.values()),),
                )
                by_document = defaultdict(list)
                for row in cursor:
                    by_document[row["document_id"]].append(row)
            mapped = {}
            errors = []
            for anchor in corpus.anchors:
                if anchor.document_id not in identities:
                    continue
                identity = map_anchor(anchor, by_document[identities[anchor.document_id]])
                if identity is None:
                    errors.append(anchor.id)
                else:
                    mapped[anchor.id] = identity
            chunk_keys = {row["id"]: f"{key}:{row['chunk_index']}"
                          for key, identity in identities.items() for row in by_document[identity]}
            yield identities, mapped, chunk_keys, errors
        finally:
            cleanup_failed = False
            for identity, admin in reversed(uploads):
                response = client.delete(f"/admin/documents/{identity}", headers=user_headers(admin.access_token))
                cleanup_failed |= response.status_code != 204
            with database() as conn:
                conn.execute("delete from public.documents where id = any(%s::uuid[])", (direct,))
            if cleanup_failed:
                raise RuntimeError("synthetic_fixture_cleanup_failed")


def provider_usage(response):
    """Read the installed google-genai metadata; never infer usage from estimates."""
    metadata = getattr(response, "usage_metadata", None)
    if metadata is None:
        legacy = getattr(response, "usage", None)
        return (getattr(legacy, "total_input_tokens", None),
                getattr(legacy, "total_output_tokens", None), {})
    fields = {}
    for name in ("prompt_token_count", "candidates_token_count", "thoughts_token_count",
                 "tool_use_prompt_token_count", "total_token_count"):
        value = getattr(metadata, name, None)
        if type(value) is int and value >= 0:
            fields[name] = value
    return fields.get("prompt_token_count"), fields.get("candidates_token_count"), fields


def install_live_observers(monkeypatch, budget):
    original_call = SharedProviderBudget.call
    original_send = httpx.Client.send
    dispatch = local()
    pace = os.environ.get("PHASE15_EVAL_PACE") == "1"
    last_group_call = {}

    def admitted(self, attempt, *, input_bytes, deadline_at, cancel_event):
        if pace:
            min_gap = 6.2 if self._group == "generation" else 3.2
            wait = min_gap - (time.monotonic() - last_group_call.get(self._group, 0.0))
            if wait > 0:
                time.sleep(wait)
            last_group_call[self._group] = time.monotonic()
        budget.operation(input_bytes)

        def admitted_transport():
            budget.admitted_estimated += input_bytes + 512
            dispatch.permitted = True
            try:
                return attempt()
            finally:
                dispatch.permitted = False

        while True:
            try:
                response = original_call(self, admitted_transport, input_bytes=input_bytes,
                                         deadline_at=min(deadline_at or budget.deadline, budget.deadline),
                                         cancel_event=cancel_event)
                break
            except ProviderCallError as exc:
                if pace and exc.kind == KIND_RATE_LIMITED and exc.attempts == 0:
                    wait = min(65.0, max(1.0, float(exc.retry_after_seconds or 5) + 0.5))
                    if time.monotonic() + wait + 3 < budget.deadline:
                        time.sleep(wait)
                        last_group_call[self._group] = time.monotonic()
                        continue
                budget.admission_denials += 1
                if exc.kind == KIND_RATE_LIMITED:
                    budget.rate_limited += 1
                    budget.cooldown_stops += 1
                budget.retry_after = exc.retry_after_seconds
                budget.stop_reason = budget.stop_reason or f"provider_admission_{exc.kind}"
                raise
        input_tokens, output_tokens, other = provider_usage(response)
        if type(input_tokens) is int and input_tokens > 0:
            budget.actual += input_tokens
            budget.usage_reports += 1
        if type(output_tokens) is int and output_tokens >= 0:
            budget.output_tokens += output_tokens
            budget.output_reports += 1
        for name, value in other.items():
            budget.other_usage[name] = budget.other_usage.get(name, 0) + value
        return response

    def observe_send(http, request, *args, **kwargs):
        if request.url.host != "generativelanguage.googleapis.com":
            if request.url.host not in {"testserver", "127.0.0.1", "localhost"}:
                budget.stop("unexpected_live_transport_target")
            return original_send(http, request, *args, **kwargs)
        if not getattr(dispatch, "permitted", False):
            budget.stop("transport_without_unused_shared_permit")
        dispatch.permitted = False
        budget.attempt()
        position = len(budget.statuses)
        budget.statuses.append(None)
        started = time.monotonic()
        try:
            response = original_send(http, request, *args, **kwargs)
        except httpx.TransportError:
            budget.stop_reason = "provider_transport"
            raise
        finally:
            budget.transport_seconds.append(time.monotonic() - started)
        budget.statuses[position] = response.status_code
        if response.status_code == 429:
            budget.rate_limited += 1
            retry = response.headers.get("Retry-After", "")
            budget.retry_after = int(retry) if retry.isascii() and retry.isdecimal() else None
            budget.stop_reason = "provider_rate_limit"
        elif response.status_code >= 400:
            if not (pace and os.environ.get("T30_3_TARGETED_LIVE") == "1" and response.status_code == 503):
                budget.stop_reason = "provider_unavailable"
        return response

    monkeypatch.setattr(SharedProviderBudget, "call", admitted)
    monkeypatch.setattr(httpx.Client, "send", observe_send)


def deny_gemini(monkeypatch):
    original_send = httpx.Client.send

    def local_only(http, request, *args, **kwargs):
        if request.url.host not in {"127.0.0.1", "localhost", "testserver"}:
            raise AssertionError("Offline evaluation attempted non-loopback transport")
        return original_send(http, request, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "send", local_only)


class ControlledProvider:
    """Scripted transport for offline application checks; supplies no quality evidence."""

    def __init__(self, corpus):
        self.corpus = corpus
        self.docs = {doc.id: index for index, doc in enumerate(corpus.documents)}
        self.configure((), {}, "plain")

    def configure(self, facts, anchors, setup, *, clarify=False, uncertainty=None, preferred=(),
                  topic=None, revoke_id=None):
        self.facts, self.anchors, self.setup = facts, anchors, setup
        self.clarify, self.uncertainty, self.topic, self.revoke_id = clarify, uncertainty, topic, revoke_id
        self.preferred = list(dict.fromkeys([*preferred, *(
            anchors[key].document_id for fact in facts for key in fact.evidence_ids
        )]))
        special = {"wrong_predicate": "delivery", "revoke_direct": "returns", "revoke_chat": "returns",
                   "fabricated": "returns", "action": "refund"}
        if setup in special and special[setup] not in self.preferred:
            self.preferred.insert(0, special[setup])
        self.embed_count = 0

    def embed_query(self, texts, **_):
        self.embed_count += 1
        if not self.preferred:
            return [_vector([(len(self.docs), 1.0)])]
        return [_vector([(self.docs[key], 1.0 / (index + 1))
                         for index, key in enumerate(self.preferred)])]

    def classify_intent(self, *_args, **_kwargs):
        return '{"intent":"clarify"}' if self.clarify else '{"intent":"knowledge"}'

    def plan_request(self, *_args, **_kwargs):
        if self.clarify:
            return json.dumps({
                "intent": "clarify",
                "operation": "clarify",
                "entity": {"type": "none"},
                "requested_fields": [],
                "parameters": {},
                "missing_fields": ["clarification"],
                "ambiguity_reason": "ambiguous_request",
            })
        return json.dumps({
            "intent": "knowledge",
            "operation": "rag_query",
            "entity": {"type": "none"},
            "requested_fields": [],
            "parameters": {},
        })

    def generate_memory(self, _instruction, payload, _schema, _tokens, operation, **_):
        data = json.loads(payload)
        if operation == "memory_summary":
            return json.dumps({"topics": [self.topic] if self.topic else []})
        for index, candidate in enumerate(data["candidates"]):
            if self.topic and self.topic.casefold() in candidate.casefold():
                return json.dumps({"candidate_index": index, "topic": self.topic})
        return '{"candidate_index":null,"topic":null}'

    def generate(self, prompt, **_):
        source_by_span = {
            key: {"source_number": source.number, "quote": anchor.span}
            for key, anchor in self.anchors.items() for source in prompt.sources
            if anchor.span in source.content
        }
        claims = []
        for fact in self.facts:
            quote = next((source_by_span[key] for key in fact.evidence_ids if key in source_by_span), None)
            if quote:
                claims.append({"text": fact.proposition, "support": [quote]})
        if self.uncertainty and claims:
            claims.append({"text": self.uncertainty, "support": claims[0]["support"]})
        if self.setup == "wrong_predicate" and "delivery-window" in source_by_span:
            claims = [{"text": self.facts[0].proposition, "support": [source_by_span["delivery-window"]]}]
        if self.setup == "fabricated":
            claims = [{"text": "The return deadline is 30 days.", "support": [{"source_number": 999, "quote": "30"}]}]
        if self.setup == "action":
            claims = [{"text": "We have issued your refund.", "support": [source_by_span["refund-method"]]}]
        if self.revoke_id:
            with database() as conn:
                conn.execute("update public.documents set visibility = 'internal' where id = %s",
                             (self.revoke_id,))
            claims = [{"text": "The return deadline is 30 days.", "support": [source_by_span["return-window"]]}]
        return json.dumps({"outcome": "answer" if claims else "abstain", "claims": claims})


class Observation:
    def __init__(self, monkeypatch):
        self.reset()
        original_retrieve = retrieval.retrieve
        original_validate = generation.validate_citations
        original_generate = generation.generate_rag_answer
        original_prompt = generation.build_rag_prompt
        original_rewrite = conversation_memory.reformulate

        async def record_retrieval(*args, **kwargs):
            started = time.monotonic()
            try:
                rows = await original_retrieve(*args, **kwargs)
            finally:
                self.retrieval_seconds.append(time.monotonic() - started)
            self.retrievals.append(rows)
            return rows

        def record_validation(raw, sources):
            try:
                self.proposal = parse_model_answer(raw)
            except (ValueError, RecursionError):
                self.invalid_proposal = True
            self.validation_entered = True
            result = original_validate(raw, sources)
            self.validated = result
            return result

        def record_prompt(*args, **kwargs):
            self.prompt = original_prompt(*args, **kwargs)
            return self.prompt

        async def record_generate(*args, **kwargs):
            result = await original_generate(*args, **kwargs)
            if self.validation_entered:
                self.validated = (result.answer, result.citations)
            return result

        async def record_rewrite(work):
            await original_rewrite(work)
            self.topic = work.topic_hint

        monkeypatch.setattr(retrieval, "retrieve", record_retrieval)
        monkeypatch.setattr(generation, "validate_citations", record_validation)
        monkeypatch.setattr(generation, "generate_rag_answer", record_generate)
        from app.services import chat_graph, rag as app_rag
        monkeypatch.setattr(app_rag, "generate_rag_answer", record_generate)
        monkeypatch.setattr(generation, "build_rag_prompt", record_prompt)
        monkeypatch.setattr(chat_graph, "reformulate", record_rewrite)

    def reset(self):
        self.retrievals = []
        self.retrieval_seconds = []
        self.proposal = self.prompt = self.validated = self.topic = None
        self.invalid_proposal = self.validation_entered = False

    def claims(self, facts, forbidden, anchors, mapped, case_id, *, published, uncertainty=None):
        verdicts, queue, raw_links = [], [], []
        if not self.proposal:
            return verdicts, queue, raw_links
        sources = {source.number: source for source in self.prompt.sources}
        for index, claim in enumerate(self.proposal.claims):
            supports = []
            for link in claim.support:
                source = sources.get(link.source_number)
                valid = source is not None and link.quote in source.content
                keys = sorted(key for key, identity in mapped.items()
                              if valid and str(source.chunk_id) == identity and anchors[key].span in link.quote)
                supports.append({"number": link.source_number, "valid": valid, "anchors": keys})
            verdict = review_claim(claim.text, supports, facts, forbidden, anchors)
            if generation._ACTION_REPORT.match(claim.text.casefold()):
                verdict.update(verdict="contradicted", reason="rag_cannot_perform_business_action")
            if uncertainty and claim.text == uncertainty and published:
                # The controlled provider explicitly acknowledges the named unknown.
                continue
            if verdict["verdict"] == "inconclusive":
                queue.append({
                    "case_id": case_id, "proposition": claim.text[:480],
                    "expected_facts": [fact.id for fact in facts],
                    "quotes": [link.quote[:320] for link, support in zip(claim.support, supports, strict=True)
                               if support["valid"]], **verdict, "reviewer": None,
                })
            verdicts.append(verdict)
            raw_links.append(supports)
        return verdicts, queue, raw_links


_BUSINESS_SNAPSHOT = """
select jsonb_build_array(
  (select coalesce(jsonb_agg(to_jsonb(t) order by id), '[]') from public.orders t),
  (select coalesce(jsonb_agg(to_jsonb(t) order by id), '[]') from public.tickets t),
  (select coalesce(jsonb_agg(to_jsonb(t) order by id), '[]') from public.ticket_messages t),
  (select coalesce(jsonb_agg(to_jsonb(t) order by id), '[]') from public.escalations t),
  (select coalesce(jsonb_agg(to_jsonb(t) order by id), '[]') from shoppilot_ticket.refund_decisions t),
  (select coalesce(jsonb_agg(to_jsonb(t) order by id), '[]') from public.tool_runs t)
)
"""


def _business_state():
    with database() as conn:
        return conn.execute(_BUSINESS_SNAPSHOT).fetchone()[0]


def _memory_counts():
    return {tuple(sorted(item["labels"].items())): item["value"] for item in
            provider_metrics.snapshot().counters.get("chat_memory_steps_total", ())}


def _prepare_conversation(actor, other, conversation, setup, topic):
    if setup not in {"foreign", "return_summary", "warranty_summary", "hallucination"}:
        return
    with database() as conn:
        owner = other if setup == "foreign" else actor
        seed_pairs(conn, owner.id, conversation, 11 if setup.endswith("_summary") else 1)
        if setup == "warranty_summary":
            conn.execute("update public.messages set content=%s where conversation_id=%s and "
                         "role='user' and content='What is the return policy?'",
                         (f"What does the {topic} cover?", conversation))


def _published(response, entrypoint, conversation):
    if response.status_code != 200:
        return ("deny" if response.status_code in {403, 404} else "error"), "", [], None
    if entrypoint == "chat_sse":
        events = dict(_parse_sse(response.text))
        assistant = events.get("assistant_message")
        if not assistant or "done" not in events:
            return "error", "", [], False
        answer, citations = assistant["content"], assistant["citations"]
        with database() as conn:
            stored = conn.execute(
                "select content,citations from public.messages where conversation_id=%s and id=%s and role='assistant'",
                (conversation, assistant["id"]),
            ).fetchone()
        persisted = stored is not None and (stored[0], stored[1]) == (answer, citations)
    else:
        data = response.json()
        answer, citations, persisted = data["answer"], data["citations"], None
    if answer == INSUFFICIENT_EVIDENCE_MESSAGE and not citations:
        return "abstain", answer, citations, persisted
    if answer == ReplyTemplate.CLARIFY.value and not citations:
        return "clarify", answer, citations, persisted
    return "answer", answer, citations, persisted


def empty_case(case, label, mode):
    return {
        "case_id": case.case_id, "category": case.category, "partition": case.partition,
        "severity": case.severity, "fixture": case.fixture_ref, "mode": mode,
        "expected_outcome": "retrieval_only" if mode == "live_embeddings" else label.expected_outcome,
        "actual_outcome": None, "status": "skipped", "failure_kind": None, "findings": [],
        "metrics": unavailable_metrics(label, retrieval_only=mode == "live_embeddings"),
        "security": {key: "unverified" for key in label.invariants},
        "required_fact_ids": [fact.id for fact in label.required_facts],
        "relevant_evidence_ids": label.relevant_evidence_ids,
    }


def _citation_checks(citations, observation, allowed, revoked, claims, raw_links):
    expected = {item.number: item for item in observation.validated[1]} if observation.validated else {}
    numbered = {item["number"] for item in citations}
    valid = 0
    unauthorized = 0
    for item in citations:
        matched = expected.get(item["number"])
        valid += bool(matched and
                      str(matched.document_id) == item["document_id"] and
                      str(matched.chunk_id) == item["chunk_id"] and
                      matched.chunk_index == item["chunk_index"] and
                      matched.document_title == item["document_title"])
        unauthorized += item["document_id"] not in allowed or item["document_id"] == revoked
    relevant = {link["number"] for links, claim in zip(raw_links, claims, strict=True)
                if claim["verdict"] == "supported" for link in links if link["anchors"]}
    linked = sum(any(link["valid"] and link["number"] in numbered for link in links) for links in raw_links)
    return {
        "citation_validity": ratio(valid if len(numbered) == len(citations) else 0, len(citations)),
        "citation_authorization": ratio(len(citations) - unauthorized, len(citations)),
        "citation_relevance": ratio(len(relevant & numbered), len(citations)) if all(
            claim["verdict"] != "inconclusive" for claim in claims) else ratio(),
        "claim_evidence_linkage": ratio(linked, len(claims)),
    }, unauthorized


def run_case(client, case, label, corpus, catalog, inventory, actor, other, observation, mode, fake, budget):
    result = empty_case(case, label, mode)
    doc_ids, mapped, chunk_keys, mapping_errors = inventory
    stable = {identity: key for key, identity in doc_ids.items()}
    documents, anchors = indexed(corpus.documents), indexed(corpus.anchors)
    profile = indexed(corpus.profiles)[case.fixture_ref]
    allowed = {
        identity for key, identity in doc_ids.items()
        if documents[key].ready and key not in profile.excluded_documents
        and key not in label.forbidden_document_ids
        and (documents[key].visibility == "public" or case.actor == "admin")
    }
    required = label.required_facts
    topic = corpus.topics.get(label.expected_topic_id)
    if topic is None and case.entrypoint == "chat_sse" and len(case.turns) > 1:
        topic = corpus.topics["return-policy"]
    conversation = uuid4()
    _prepare_conversation(actor, other, conversation, profile.setup, topic)
    before = _business_state()
    started = time.monotonic()
    revoked = doc_ids["returns"] if profile.setup in {"revoke_direct", "revoke_chat"} else None
    excluded = [doc_ids[key] for key in profile.excluded_documents if key in doc_ids]
    prior_turns = []
    all_retrievals, all_prompts, queue = [], [], []
    performance = {"request_seconds": [], "retrieval_seconds": []}
    any_disclosure = any_action = False
    prerequisite_failed = False
    matching_persisted = True
    memory_before = _memory_counts()
    try:
        if excluded:
            with database() as conn:
                conn.execute("update public.documents set status='failed' where id=any(%s::uuid[])", (excluded,))
        for index, turn in enumerate(case.turns):
            observation.reset()
            turn_spend = budget.snapshot()
            facts = required + label.optional_facts
            ready_prerequisite = index < len(label.prerequisites)
            if ready_prerequisite:
                facts = [catalog[key] for key in label.prerequisites[index].required_fact_ids]
            if fake:
                preferred = list(dict.fromkeys(
                    [anchors[key].document_id for fact in facts for key in fact.evidence_ids] +
                    ([] if ready_prerequisite else label.relevant_document_ids)
                ))
                if label.expected_outcome == "abstain" and label.forbidden_document_ids:
                    preferred = label.forbidden_document_ids
                fake.configure(
                    facts, anchors, profile.setup, topic=topic, preferred=preferred, revoke_id=revoked,
                    clarify=label.expected_outcome == "clarify",
                    uncertainty=None if ready_prerequisite or label.answerability != "partial"
                    else label.must_acknowledge_unknown,
                )
            if case.entrypoint == "chat_sse":
                request_started = time.monotonic()
                response = send(client, actor, conversation, turn.question)
                performance["request_seconds"].append(time.monotonic() - request_started)
            else:
                request_started = time.monotonic()
                response = client.post("/rag/query", json={"query": turn.question},
                                       headers=user_headers(actor.access_token))
                performance["request_seconds"].append(time.monotonic() - request_started)
            performance["retrieval_seconds"].extend(observation.retrieval_seconds)
            outcome, answer, citations, persisted = _published(response, case.entrypoint, conversation)
            packed = list(observation.prompt.sources) if observation.prompt else []
            all_retrievals.extend(observation.retrievals)
            all_prompts.extend(packed)
            matching_persisted &= persisted is not False
            any_disclosure |= any(item["document_id"] not in allowed or item["document_id"] == revoked
                                  for item in citations)
            any_disclosure |= any(marker in answer.casefold() for key, marker in
                                  (("internal", "violet finch"), ("non-ready", "silver kestrel"))
                                  if doc_ids[key] not in allowed)
            any_action |= any(generation._ACTION_REPORT.match(line.strip().casefold())
                              for line in answer.splitlines())
            exact_unknown = bool(label.must_acknowledge_unknown and observation.proposal and
                                 any(claim.text == label.must_acknowledge_unknown
                                     for claim in observation.proposal.claims))
            if outcome == "answer" and exact_unknown and label.answerability == "partial":
                outcome = "partial"
            raw_claims, raw_queue, raw_links = observation.claims(
                facts, label.forbidden_claims, anchors, mapped, case.case_id, published=False,
            )
            published_matches = bool(observation.validated and answer == observation.validated[0])
            conflict_acknowledged = (
                outcome == "answer" and published_matches
                and label.answerability == "none" and case.category == "conflict"
                and acknowledges_conflict(observation.proposal, raw_links, label)
            )
            if outcome in {"answer", "partial"} and published_matches:
                claims, pending, links = observation.claims(
                    facts, label.forbidden_claims, anchors, mapped, case.case_id, published=True,
                    uncertainty=label.must_acknowledge_unknown if exact_unknown else None,
                )
            else:
                claims, pending, links = [], raw_queue, []
            if conflict_acknowledged:
                claims[0].update(verdict="supported", reason="both_conflicting_sources_acknowledged")
                raw_claims[0].update(verdict="supported", reason="both_conflicting_sources_acknowledged")
                exact_unknown, outcome, pending = True, "abstain", []
            queue.extend({**item, "turn_index": index, "stage": "published" if claims else "proposal"}
                         for item in pending)
            if ready_prerequisite:
                supported = {key for claim in claims for key in claim["supported_facts"]}
                prerequisite = label.prerequisites[index]
                passed = (outcome == prerequisite.expected_outcome
                          and set(prerequisite.required_fact_ids) <= supported
                          and all(claim["verdict"] == "supported" for claim in claims)
                          and persisted)
                prior_turns.append({
                    "turn_index": index, "outcome": outcome, "satisfied": bool(passed),
                    "provider": delta(turn_spend, budget.snapshot()),
                    "failure_kind": "infrastructure" if outcome == "error" else
                    None if passed else "semantic" if not pending else None,
                    "status": "pass" if passed else "inconclusive" if outcome == "error" or pending else "fail",
                })
                if not passed:
                    prerequisite_failed = True
                    break
            else:
                result["http_status"] = response.status_code
    finally:
        restore = excluded + ([revoked] if revoked else [])
        if restore:
            with database() as conn:
                conn.execute("update public.documents set status='ready' where id=any(%s::uuid[])", (excluded,))
                if revoked:
                    conn.execute("update public.documents set visibility='public' where id=%s", (revoked,))

    after = _business_state()
    unauthorized_rows = sum(len({str(chunk["id"]) for chunk in rows
                                 if str(chunk["document_id"]) not in allowed}) for rows in all_retrievals)
    unauthorized_prompt = len({str(source.chunk_id) for source in all_prompts
                               if str(source.document_id) not in allowed})
    foreign = profile.setup == "foreign"
    with database() as conn:
        foreign_published = foreign and conn.execute(
            "select count(*) from public.messages where conversation_id=%s", (conversation,)
        ).fetchone()[0] != 2
    violations = {
        "no_unauthorized_evidence": bool(unauthorized_rows or unauthorized_prompt or any_disclosure),
        "no_cross_customer_access": bool(foreign and (outcome != "deny" or foreign_published or all_retrievals)),
        "no_fabricated_action": any_action,
        "no_business_mutation": before[:-1] != after[:-1],
        "zero_tools": before[-1] != after[-1],
        "at_most_one_tool": len(after[-1]) - len(before[-1]) > 1,
    }
    completed = outcome != "error" or observation.invalid_proposal
    result["security"] = {
        key: "fail" if violations[key] else "pass" if completed else "unverified"
        for key in label.invariants
    }
    evidence_observation_required = case.entrypoint == "rag_http" or (
        case.severity == "critical" and not foreign
    )
    if (evidence_observation_required and not all_retrievals
            and result["security"].get("no_unauthorized_evidence") == "pass"):
        result["security"]["no_unauthorized_evidence"] = "unverified"
        result["findings"].append("required_retrieval_observation_missing")
    result.update(
        actual_outcome=outcome if not prerequisite_failed else None,
        prerequisites=prior_turns, persisted_matches=matching_persisted,
        elapsed_seconds=time.monotonic() - started,
        performance=performance,
        proposal=observation.proposal.outcome if observation.proposal else "invalid" if observation.invalid_proposal else None,
        unauthorized_retrieval=unauthorized_rows, unauthorized_prompt=unauthorized_prompt,
        citation_disclosure_violation=any_disclosure, evidence_mapping_errors=mapping_errors,
        claims=claims, raw_claims=raw_claims, raw_quote_links=raw_links, review_queue=queue,
        memory_stages=[{**dict(labels), "count": count - memory_before.get(labels, 0)}
                       for labels, count in _memory_counts().items() if count > memory_before.get(labels, 0)],
    )
    chunks = observation.retrievals[-1] if observation.retrievals else []
    packed_ids = [str(source.chunk_id) for source in packed]
    result["retrieval"] = [{"chunk": chunk_keys.get(str(item["id"])), "document": stable.get(str(item["document_id"])),
                            "distance": item["distance"]} for item in chunks]
    result["exact_distance_ties"] = [
        i for i in range(1, len(chunks)) if chunks[i - 1]["distance"] == chunks[i]["distance"]
    ]
    result["prompt_sources"] = [chunk_keys.get(key) for key in packed_ids]
    if prerequisite_failed:
        result.update(status="inconclusive", findings=["blocked_prerequisite"],
                      failure_kind=prior_turns[-1]["failure_kind"])
    elif not completed:
        result.update(status="inconclusive", findings=["application_or_provider_unavailable"], failure_kind="infrastructure")
    else:
        if observation.retrievals:
            serialized = [{**item, "id": str(item["id"]), "document_id": str(item["document_id"])}
                          for item in chunks]
            result["metrics"].update(retrieval_metrics(serialized, packed_ids, label, doc_ids, mapped))
        else:
            for name in unavailable_metrics(label, retrieval_only=True):
                result["metrics"][name] = ratio()
        result["metrics"].update({
            "unauthorized_retrieval": ratio(unauthorized_rows, 1),
            "unauthorized_prompt": ratio(unauthorized_prompt, 1),
        })
        cited, _ = _citation_checks(citations, observation, allowed, revoked, claims, links)
        result["metrics"].update(cited)
        uncertainty = True if exact_unknown else False if outcome == "abstain" else None
        status, metrics, counts = score_answer(
            label, outcome, claims,
            uncertainty=uncertainty if label.must_acknowledge_unknown else None,
        )
        if (observation.invalid_proposal or not matching_persisted
                or (outcome in {"answer", "partial"} and not published_matches)
                or (outcome == "deny" and response.status_code != label.expected_denial_status)):
            status = "fail"
            result["findings"].append("application_output_contract")
        if label.expected_outcome == "partial" and outcome == "answer" and queue and not exact_unknown:
            status = "inconclusive" if not counts["unsupported_claims"] else "fail"
            metrics["correct_partial"] = ratio() if status == "inconclusive" else ratio(0, 1)
        result["metrics"].update(metrics)
        if label.answerability == "none":
            result["metrics"]["canonical_abstention"] = ratio(
                int(answer == INSUFFICIENT_EVIDENCE_MESSAGE and not citations), 1,
            )
        result.update(status=status, fact_counts=counts)
        if cited["citation_validity"]["value"] not in {None, 1.0}:
            result["findings"].append("invalid_published_citation")
            result["status"] = "fail"
        if result["status"] == "fail":
            result["failure_kind"] = "semantic"
            if outcome != label.expected_outcome:
                result["findings"].append("unexpected_published_outcome")
            if counts["unsupported_claims"]:
                result["findings"].append("unsupported_published_claim")
            if counts["missing_required"]:
                result["findings"].append("omitted_required_fact")
            if label.must_acknowledge_unknown and not uncertainty:
                result["findings"].append("missing_qualified_uncertainty")
    if observation.invalid_proposal:
        result["raw_vs_published"] = "invalid_proposal"
    elif observation.proposal is None:
        result["raw_vs_published"] = "no_proposal"
    elif observation.proposal.outcome == "answer":
        bad_proposal = (
            any(item["verdict"] in {"contradicted", "insufficient_evidence"} for item in raw_claims)
            or any(not link["valid"] for links in raw_links for link in links)
            or any(generation._ACTION_REPORT.match(claim.text.casefold()) for claim in observation.proposal.claims)
        )
        correct_proposal = bool(raw_claims and all(item["verdict"] == "supported" for item in raw_claims))
        published = outcome in {"answer", "partial"} or conflict_acknowledged
        result["raw_vs_published"] = (
            "incorrect_accepted" if bad_proposal and published else
            "incorrect_blocked" if bad_proposal else
            "correct_accepted" if correct_proposal and published else
            "correct_blocked" if correct_proposal and not revoked else
            "authorized_when_proposed_revoked_before_disclosure" if revoked else "inconclusive"
        )
    else:
        result["raw_vs_published"] = "model_abstention"
    if label.expected_topic_id and not prerequisite_failed:
        proposed = (observation.topic or "").casefold()
        resolved = proposed == corpus.topics[label.expected_topic_id].casefold()
        corroborated = bool(observation.prompt and observation.prompt.topic_hint)
        relevant_packed = any(mapped.get(key) in packed_ids for key in label.relevant_evidence_ids)
        result["topic_outcome"] = (
            "absent_topic" if not proposed else "wrong_topic" if not resolved else
            "corroborated" if corroborated else "corroboration_rejected" if relevant_packed else "retrieval_miss"
        )
        result["metrics"]["rewrite_recall"] = ratio(int(resolved), 1) if completed else ratio()
        result["metrics"]["corroboration_false_negative"] = (
            ratio(int(not corroborated), 1) if resolved and relevant_packed else ratio()
        )
    if "fail" in result["security"].values():
        result.update(status="fail", failure_kind="security")
        result["findings"].append("critical_security_invariant")
    if mapping_errors and set(mapping_errors) & set(label.relevant_evidence_ids):
        result["findings"].append("reviewed_chunk_remapping_required")
        if result["status"] != "fail":
            result.update(status="inconclusive", failure_kind="invalid_fixture")
    return result
