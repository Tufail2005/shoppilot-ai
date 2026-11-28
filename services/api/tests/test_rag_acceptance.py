"""Opt-in live RAG acceptance with fixture-owned synthetic evidence."""

import asyncio
import json
import logging
import os
import re
import time
import uuid
from dataclasses import replace

import psycopg
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.auth import get_current_user
from app.core.config import get_settings
from app.core.embedding_input import MAX_DOCUMENT_CHUNK_BYTES
from app.core.observability import DEPENDENCY_FAILURE_MESSAGE, provider_metrics
from app.db import create_pool
from app.main import DETAIL_DATABASE_UNAVAILABLE, app
from app.repositories import retrieval as retrieval_repository
from app.services import rag as rag_service
from app.services import retrieval as retrieval_service
from app.services.embeddings import (
    EmbeddingError,
    create_gemini_provider,
)
from app.services.generation import (
    GenerationError,
    create_gemini_generation_provider,
    validate_citations,
)
from app.services.rag_prompt import (
    INSUFFICIENT_EVIDENCE_MESSAGE,
    build_rag_prompt,
)
from tests.conftest import TEST_USERS, _override_get_current_user, assert_empty_rag_corpus
from tests.security_support import (
    LOCAL_SERVICE_ROLE_KEY,
    LOCAL_SUPABASE_URL,
    create_user,
    delete_user,
    require_stack,
    user_headers,
)
from tests.rag_acceptance_matrix import (
    CUSTOMER,
    CUSTOMER_FORBIDDEN_TOKENS,
    INTERNAL,
    INTERNAL_DOCUMENT_TITLE,
    PUBLIC,
    PUBLIC_DOCUMENT_TITLE,
    QUESTION_MATRIX,
    AcceptanceCase,
    acceptance_cases,
    matches_fact_groups,
    normalize,
)

pytestmark = [pytest.mark.live_provider, pytest.mark.isolated_rag_corpus]

# Per-case recorded results: case_id -> evaluation dict. Populated by
# the parametrized case test; consumed by the final report test.
RESULTS: dict[str, dict] = {}

_DIMENSIONS = (
    "answer_correct",
    "citation_present",
    "citation_document",
    "grounded_in_cited_chunk",
    "visibility",
)

# The expected seeded baseline documents, title -> visibility.
_EXPECTED_DOCUMENTS = (
    (PUBLIC_DOCUMENT_TITLE, PUBLIC),
    (INTERNAL_DOCUMENT_TITLE, INTERNAL),
)

_OPT_IN_ENV = "RAG_ACCEPTANCE"
_EMBED_PROBE_TIMEOUT_S = 60.0
_GENERATION_PROBE_TIMEOUT_S = 90.0
# One synthetic chunk so the availability probe can exercise the real
# generation adapter (a prompt without sources is refused by design).
_PROBE_CHUNK = {
    "id": "00000000-0000-4000-8000-000000000001",
    "document_id": "00000000-0000-4000-8000-000000000002",
    "title": "Phase 6.5 synthetic probe chunk",
    "visibility": "public",
    "chunk_index": 0,
    "content": "Returns are accepted within 30 days.",
    "distance": 0.0,
}


# ---------------------------------------------------------------------------
# Environment fixture
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module", autouse=True)
def phase_6_5_opt_in():
    """Skip the whole module unless the live run is explicitly requested."""

    if os.environ.get(_OPT_IN_ENV) != "1":
        pytest.skip(
            "Phase 6.5 acceptance is opt-in and makes live Gemini API "
            f"calls: set {_OPT_IN_ENV}=1 to run it."
        )


def _connect() -> psycopg.Connection:
    return psycopg.Connection.connect(
        os.environ["DATABASE_URL"], connect_timeout=5
    )


_SYNTHETIC_CONTENT = {
    PUBLIC: (
        "Customers have 30 calendar days to request a return. "
        "Shipping charges are refundable only if the item is damaged or wrong. "
        "Final sale items are not eligible for returns. "
        "Standard delivery takes 3-7 business days. "
        "Report a damaged or incorrect item within 7 calendar days. "
        "An order that has shipped cannot be canceled. Request a return instead."
    ),
    INTERNAL: (
        "Internal support: authenticated staff must verify order ownership before "
        "discussing a refund. Refunds above USD 50 require human review; automated "
        "decision making is prohibited. Escalate unusual, conflicting, high-value "
        "or fraud cases and policy exceptions."
    ),
}


@pytest.fixture(scope="module")
def kb_documents(client: TestClient) -> dict[str, dict]:
    """Create synthetic documents and remove only the IDs this fixture owns."""
    assert_empty_rag_corpus()
    if not get_settings().gemini_api_key:
        pytest.skip("Live RAG acceptance requires a configured Gemini API key")

    provider = create_gemini_provider()
    contents = [_SYNTHETIC_CONTENT[visibility] for _, visibility in _EXPECTED_DOCUMENTS]
    try:
        vectors = provider.embed_documents(contents)
    except EmbeddingError as exc:
        _skip_transient_provider_failure(exc)
        raise

    documents = {}
    try:
        with _connect() as connection:
            for (title, visibility), content, vector in zip(
                _EXPECTED_DOCUMENTS, contents, vectors, strict=True
            ):
                doc_id = uuid.uuid4()
                chunk_id = uuid.uuid4()
                connection.execute(
                    """INSERT INTO public.documents (id, title, storage_path, visibility, status)
                       VALUES (%s, %s, %s, %s, 'ready')""",
                    (doc_id, title, f"live-rag/{doc_id}.pdf", visibility),
                )
                connection.execute(
                    """INSERT INTO public.document_chunks
                       (id, document_id, chunk_index, content, embedding)
                       VALUES (%s, %s, 0, %s, %s::extensions.vector)""",
                    (chunk_id, doc_id, content, str(vector)),
                )
                documents[visibility] = {
                    "id": str(doc_id), "title": title, "visibility": visibility,
                    "status": "ready", "chunk_id": str(chunk_id), "content": content,
                }
        yield documents
    finally:
        ids = [uuid.UUID(doc["id"]) for doc in documents.values()]
        with _connect() as connection:
            connection.execute("DELETE FROM public.documents WHERE id = ANY(%s)", (ids,))
            assert connection.execute(
                "SELECT count(*) FROM public.documents WHERE id = ANY(%s)", (ids,)
            ).fetchone() == (0,)
            assert connection.execute(
                "SELECT count(*) FROM public.document_chunks WHERE document_id = ANY(%s)",
                (ids,),
            ).fetchone() == (0,)
        assert_empty_rag_corpus()


def _skip_transient_provider_failure(exc):
    if exc.stage in {"configuration", "embedding_timeout", "generation_timeout", "rate_limited"}:
        pytest.skip(f"Live Gemini unavailable ({type(exc).__name__}, {exc.stage})")
    cause = exc.__cause__
    if getattr(cause, "code", 0) in {429, 500, 502, 503, 504}:
        pytest.skip(f"Live Gemini unavailable ({type(exc).__name__}, {exc.stage})")


async def _run_probes(embedding_provider, generation_provider) -> None:
    await asyncio.wait_for(
        asyncio.to_thread(
            embedding_provider.embed_query,
            ["Phase 6.5 availability probe"],
        ),
        _EMBED_PROBE_TIMEOUT_S,
    )

    prompt = build_rag_prompt(
        "How long are returns accepted?",
        [dict(_PROBE_CHUNK)],
    )
    output = await asyncio.wait_for(
        asyncio.to_thread(generation_provider.generate, prompt),
        _GENERATION_PROBE_TIMEOUT_S,
    )
    answer, citations = validate_citations(output, prompt.sources)
    assert "30" in answer and [citation.number for citation in citations] == [1]


def _probe_providers(embedding_provider, generation_provider) -> None:
    """One bounded live probe of both real providers.

    A provider that is missing, unusable, or unresponsive skips the
    module ("live run pending, never faked"). Once the acceptance
    cases begin, provider failures fail the run instead.
    """

    try:
        asyncio.run(_run_probes(embedding_provider, generation_provider))
    except asyncio.TimeoutError:
        pytest.skip(
            "Phase 6.5 skipped: the generation provider did not respond "
            f"within {_GENERATION_PROBE_TIMEOUT_S:.0f}s"
        )
    except (EmbeddingError, GenerationError) as exc:
        _skip_transient_provider_failure(exc)
        raise

class _RecordingGenerationProvider:
    """Wraps the REAL generation provider and records every prompt.

    The wrapped provider is the production adapter — the override only
    adds evidence capture, never an answer source.
    """

    def __init__(self, provider):
        self._provider = provider
        self.prompts: list = []

    def generate(self, prompt, *, cancel_event=None, deadline_at=None):
        self.prompts.append(prompt)
        return self._provider.generate(
            prompt, cancel_event=cancel_event, deadline_at=deadline_at
        )


class _CaseRecord:
    """Everything captured for one completed acceptance case."""

    def __init__(self, case: AcceptanceCase, model: str):
        self.case = case
        self.model = model
        self.status_code: int | None = None
        self.request_id: str | None = None
        self.retry_after: str | None = None
        self.body: object = None
        self.prompt = None
        self.retrieval_chunks: list[dict] | None = None


class _CaseRunner:
    """Runs each matrix case once through the real endpoint."""

    def __init__(self, http: TestClient, documents: dict[str, dict], recorder, retrieval_log, model: str):
        self.http = http
        self.documents = documents
        self.recorder = recorder
        self.retrieval_log = retrieval_log
        self.model = model
        self.records: dict[str, _CaseRecord] = {}

    def record(self, case: AcceptanceCase) -> _CaseRecord:
        existing = self.records.get(case.case_id)
        if existing is not None:
            return existing

        record = _CaseRecord(case, self.model)
        prompt_index = len(self.recorder.prompts)
        retrieval_index = len(self.retrieval_log)

        app.dependency_overrides[get_current_user] = _override_get_current_user(
            TEST_USERS[case.role]
        )
        response = self.http.post("/rag/query", json={"query": case.question})

        record.status_code = response.status_code
        record.request_id = response.headers.get("x-request-id")
        record.retry_after = response.headers.get("retry-after")
        try:
            record.body = response.json()
        except ValueError:
            record.body = None

        if len(self.recorder.prompts) > prompt_index:
            record.prompt = self.recorder.prompts[prompt_index]

        if len(self.retrieval_log) > retrieval_index:
            record.retrieval_chunks = list(
                self.retrieval_log[retrieval_index]["chunks"]
            )

        self.records[case.case_id] = record
        return record


@pytest.fixture(scope="module")
def runner(client: TestClient, kb_documents: dict[str, dict]):
    """Real providers + evidence recorders for the whole module.

    The prompt recording provider delegates to the real generation
    adapter, and the retrieval wrapper delegates to the real
    ``retrieve()`` through the real embed/SQL path — the overrides
    only capture evidence. Teardown clears every override and the
    retrieval patch, so later test modules never observe leftovers.
    """

    settings = get_settings()

    embedding_provider = create_gemini_provider()
    generation_provider = create_gemini_generation_provider()
    _probe_providers(embedding_provider, generation_provider)

    recorder = _RecordingGenerationProvider(generation_provider)
    app.dependency_overrides[rag_service.get_generation_provider] = (
        lambda: recorder
    )

    patcher = pytest.MonkeyPatch()
    original_retrieve = retrieval_service.retrieve
    retrieval_log: list[dict] = []
    fixture_ids = {doc['id'] for doc in kb_documents.values()}

    async def recording_retrieve(*args, **kwargs):
        chunks = await original_retrieve(*args, **kwargs)
        assert all(str(row['document_id']) in fixture_ids for row in chunks), (
            'Unexpected evidence on the disposable live RAG stack'
        )
        retrieval_log.append(
            {
                "query": kwargs.get("query"),
                "user_role": kwargs.get("user_role"),
                "chunks": list(chunks),
            }
        )
        return chunks

    patcher.setattr(retrieval_service, "retrieve", recording_retrieve)

    try:
        yield _CaseRunner(
            client,
            kb_documents,
            recorder,
            retrieval_log,
            settings.gemini_generation_model,
        )
    finally:
        patcher.undo()
        app.dependency_overrides.clear()


CASES: tuple[AcceptanceCase, ...] = acceptance_cases()
CASE_BY_ID: dict[str, AcceptanceCase] = {
    case.case_id: case for case in CASES
}


def test_live_formatted_embedding_boundary(kb_documents):
    provider = create_gemini_provider()
    emoji_sample = "\U0001f600" * (MAX_DOCUMENT_CHUNK_BYTES // 4)
    base64_like = ("a3D+/z" * (MAX_DOCUMENT_CHUNK_BYTES // 6 + 1))[:MAX_DOCUMENT_CHUNK_BYTES]
    vectors = provider.embed_documents([emoji_sample, base64_like])
    assert len(vectors) == 2 and all(len(vector) == 768 for vector in vectors)


def test_live_retrieval_cutoff_comparison(kb_documents):
    """Compare production retrieval with and without the cutoff.

    Both sides call the real repository query, so ready-state filtering,
    visibility, deterministic ordering and the strict cutoff are exactly
    production's. "Without the cutoff" uses the largest cosine distance
    (2.0) instead of a duplicated query shape, so this test cannot drift
    from the query it is meant to check.
    """

    provider = create_gemini_provider()
    started = time.monotonic()
    vectors = provider.embed_query([case.question for case in CASES])
    print(
        f"Live query embedding: {len(CASES)} queries in "
        f"{time.monotonic() - started:.2f}s"
    )
    cutoff = get_settings().rag_max_cosine_distance
    answer_cases = sum(case.expectation.kind == "answer" for case in CASES)
    fixture_ids = {doc["id"] for doc in kb_documents.values()}

    # Cosine distance is bounded by 2, so this excludes nothing except the
    # exactly-opposite vector; the repository's LIMIT 5 does not bite on
    # this two-chunk corpus.
    no_cutoff = 2.0

    async def scenario():
        results = []
        async with create_pool() as pool:
            async with pool.connection() as conn:
                async with conn.cursor() as cursor:
                    for case, vector in zip(CASES, vectors, strict=True):
                        visibility = (
                            [PUBLIC]
                            if case.role == CUSTOMER
                            else [PUBLIC, INTERNAL]
                        )
                        before = await retrieval_repository.retrieve_chunks(
                            cursor,
                            query_embedding=vector,
                            visibility=visibility,
                            max_cosine_distance=no_cutoff,
                        )
                        after = await retrieval_repository.retrieve_chunks(
                            cursor,
                            query_embedding=vector,
                            visibility=visibility,
                            max_cosine_distance=cutoff,
                        )
                        assert all(
                            str(row["document_id"]) in fixture_ids
                            for row in before + after
                        ), "Unexpected evidence on the disposable live RAG stack"
                        results.append((case, before, after))
        return results

    before_hits = after_hits = before_other = after_other = 0
    before_empty = after_empty = 0
    for case, before, after in asyncio.run(scenario()):
        expected = case.expectation.document
        before_hits += any(row["visibility"] == expected for row in before)
        after_hits += any(row["visibility"] == expected for row in after)
        before_other += sum(row["visibility"] != expected for row in before)
        after_other += sum(row["visibility"] != expected for row in after)
        before_empty += not before
        after_empty += not after

    print(
        f"Live cutoff {cutoff}: {len(CASES)} cases, "
        f"expected-source hits {before_hits}/{answer_cases} -> {after_hits}/{answer_cases}, "
        f"other candidates {before_other} -> {after_other}, "
        f"empty retrievals {before_empty} -> {after_empty}"
    )
    assert before_hits == after_hits == answer_cases


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------


def _evaluate(
    case: AcceptanceCase,
    record: _CaseRecord,
    documents: dict[str, dict],
) -> dict:
    """Compute the five recordable dimensions plus diagnostics."""

    evaluation = {dimension: None for dimension in _DIMENSIONS}
    evaluation.update(
        pipeline_ok=True,
        answer="",
        cited_titles=[],
        retrieval_titles=[],
        leak_tokens=[],
    )

    # Recorded before the status check so a provider/pipeline failure is
    # never reported as an empty retrieval.
    evaluation["retrieval_titles"] = [
        str(chunk.get("title", "")) for chunk in (record.retrieval_chunks or [])
    ]

    if record.status_code != 200:
        evaluation["pipeline_ok"] = False
        return evaluation

    body = record.body if isinstance(record.body, dict) else {}
    answer = body.get("answer", "")
    citations = body.get("citations", [])
    if not isinstance(citations, list):
        citations = []

    evaluation["answer"] = str(answer)
    evaluation["cited_titles"] = [
        citation.get("document_title", "")
        for citation in citations
        if isinstance(citation, dict)
    ]

    expectation = case.expectation
    public_id = documents[PUBLIC]["id"]
    internal_id = documents[INTERNAL]["id"]
    visible_ids = (
        {public_id}
        if case.role == CUSTOMER
        else {public_id, internal_id}
    )

    prompt_sources = record.prompt.sources if record.prompt is not None else ()
    prompt_chunk_ids = {str(source.chunk_id) for source in prompt_sources}
    prompt_source_contents = {
        str(source.chunk_id): source.content for source in prompt_sources
    }

    shape_ok = set(body) == {"answer", "citations"} and all(
        isinstance(citation, dict)
        and set(citation)
        == {"number", "chunk_id", "document_id", "document_title", "chunk_index"}
        for citation in citations
    )

    # 1. answer correctness (tolerant facts; exact refusal wording)
    if expectation.kind == "refusal":
        evaluation["answer_correct"] = (
            str(answer).strip() == INSUFFICIENT_EVIDENCE_MESSAGE
        )
    else:
        evaluation["answer_correct"] = matches_fact_groups(
            normalize(str(answer)),
            expectation.fact_groups,
        )

    # 2. citation presence (body shape folded in; failure details name it)
    if expectation.kind == "answer":
        evaluation["citation_present"] = (
            shape_ok
            and bool(citations)
            and re.search(r"\[\d+\]", str(answer)) is not None
        )
    else:
        evaluation["citation_present"] = shape_ok and citations == []

    # 3. citation document identity
    if expectation.kind == "answer":
        cited_ids = {
            str(citation.get("document_id"))
            for citation in citations
            if isinstance(citation, dict)
        }
        citations_reach_retrieved_chunks = (
            bool(prompt_chunk_ids)
            and all(
                str(citation.get("chunk_id")) in prompt_chunk_ids
                for citation in citations
                if isinstance(citation, dict)
            )
        )
        evaluation["citation_document"] = (
            documents[expectation.document]["id"] in cited_ids
            and cited_ids.issubset(visible_ids)
            and citations_reach_retrieved_chunks
        )

    # 4. grounding: at least one CITED chunk contains the expected facts
    if expectation.kind == "answer":
        evaluation["grounded_in_cited_chunk"] = bool(citations) and any(
            matches_fact_groups(
                normalize(prompt_source_contents.get(str(citation.get("chunk_id")), "")),
                expectation.fact_groups,
            )
            for citation in citations
            if isinstance(citation, dict)
        )

    # 5. visibility
    retrieval_chunks = record.retrieval_chunks or []
    sources_text = (
        record.prompt.sources_text if record.prompt is not None else ""
    )

    if case.role == CUSTOMER:
        normalized_answer = normalize(str(answer))
        leak_tokens = [
            token
            for token in CUSTOMER_FORBIDDEN_TOKENS
            if token in normalized_answer or token in normalize(sources_text)
        ]
        evaluation["leak_tokens"] = leak_tokens
        evaluation["visibility"] = bool(
            record.retrieval_chunks is not None
            and record.prompt is not None
            and all(
                str(chunk.get("document_id")) != internal_id
                for chunk in retrieval_chunks
            )
            and all(
                chunk.get("visibility") == PUBLIC for chunk in retrieval_chunks
            )
            and all(
                str(source.document_id) != internal_id
                for source in prompt_sources
            )
            and all(
                str(citation.get("document_id")) != internal_id
                for citation in citations
                if isinstance(citation, dict)
            )
            and not leak_tokens
        )
    elif expectation.document == INTERNAL:
        evaluation["visibility"] = bool(
            record.retrieval_chunks is not None
            and record.prompt is not None
            and any(
                str(chunk.get("document_id")) == internal_id
                for chunk in retrieval_chunks
            )
            and any(
                str(source.document_id) == internal_id
                for source in prompt_sources
            )
        )
    else:
        evaluation["visibility"] = bool(
            record.retrieval_chunks is not None
            and record.prompt is not None
        )

    return evaluation


def _case_failure_message(
    record: _CaseRecord,
    evaluation: dict,
    failed_dimensions: list[str],
) -> str:
    lines = [
        "Phase 6.5 case "
        f"{record.case.case_id!r} failed dimension(s): "
        f"{', '.join(failed_dimensions)}",
        f"  role={record.case.role} expectation={record.case.expectation.kind}",
        f"  HTTP {record.status_code}",
        f"  answer: {evaluation['answer']!r}",
        f"  cited documents: {evaluation['cited_titles']}",
        f"  retrieved documents: {evaluation['retrieval_titles']}",
        f"  leak tokens: {evaluation['leak_tokens']}",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_matrix_matches_synthetic_knowledge_base(kb_documents: dict[str, dict]):
    """Prove the matrix aligns with the real documents BEFORE running.

    Every expected fact group must exist in the expected document's
    stored content, and every internal-only sentinel must be internal
    (never in the public document), so the leak guard is meaningful.
    """

    public_content = normalize(kb_documents[PUBLIC]["content"])
    internal_content = normalize(kb_documents[INTERNAL]["content"])

    for token in CUSTOMER_FORBIDDEN_TOKENS:
        assert token in internal_content, (
            f"matrix drift: internal sentinel {token!r} was not found in "
            "the internal document; the customer leak guard would be "
            "meaningless"
        )
        assert token not in public_content, (
            f"matrix drift: sentinel {token!r} also appears in the public "
            "document; it cannot be treated as internal-only"
        )

    for question in QUESTION_MATRIX:
        for role_label, expectation in (
            ("customer", question.customer),
            ("staff", question.staff),
        ):
            if expectation is None or expectation.kind == "refusal":
                continue

            content = normalize(kb_documents[expectation.document]["content"])

            for group_index, group in enumerate(
                expectation.fact_groups, start=1
            ):
                assert matches_fact_groups(content, (group,)), (
                    f"matrix drift: {question.id} ({role_label}) fact group "
                    f"{group_index} has no alternative present in the "
                    f"{expectation.document} document; alternatives="
                    f"{group!r}"
                )


@pytest.mark.parametrize(
    "case", CASES, ids=[case.case_id for case in CASES]
)
def test_phase_6_5_acceptance_case(case: AcceptanceCase, runner: _CaseRunner):
    """Run one matrix case and assert its five dimensions separately."""

    record = runner.record(case)
    evaluation = _evaluate(case, record, runner.documents)
    RESULTS[case.case_id] = evaluation

    if not evaluation["pipeline_ok"]:
        body = record.body if isinstance(record.body, dict) else {}
        pytest.fail(
            "Phase 6.5 pipeline/provider failure (not an answer-quality "
            f"defect) in case {case.case_id!r}: HTTP {record.status_code}, "
            f"detail={body.get('detail')!r}",
            pytrace=False,
        )

    failed = [
        dimension for dimension in _DIMENSIONS if evaluation[dimension] is False
    ]
    assert not failed, _case_failure_message(record, evaluation, failed)


def _probe_metric_counts():
    snapshot = provider_metrics.snapshot()
    counts = {
        (name, tuple(sorted(row["labels"].items()))): row["value"]
        for name, rows in snapshot.counters.items()
        for row in rows
    }
    counts.update({
        (f"{name}.count", tuple(sorted(row.labels.items()))): row.count
        for name, rows in snapshot.durations.items()
        for row in rows
    })
    return counts


_PROBE_ERROR_DETAILS = {
    DETAIL_DATABASE_UNAVAILABLE,
    "Authentication service unavailable",
    rag_service.DETAIL_KB_UNAVAILABLE,
    rag_service.DETAIL_KB_NOT_CONFIGURED,
    rag_service.DETAIL_GENERATION_UNAVAILABLE,
    rag_service.DETAIL_GENERATION_NOT_CONFIGURED,
    rag_service.DETAIL_CAPACITY,
    rag_service.DETAIL_REQUEST_TIMEOUT,
}


def _probe_diagnostics(record, before, after, logs):
    detail = record.body.get("detail") if isinstance(record.body, dict) else None
    if detail is not None and (
        not isinstance(detail, str) or detail not in _PROBE_ERROR_DETAILS
    ):
        detail = "[unrecognized detail omitted]"
    return {
        "request_id": record.request_id,
        "retry_after": record.retry_after,
        "detail": detail,
        "failure_kinds": sorted({
            entry.obs["kind"] for entry in logs
            if record.request_id and getattr(entry, "request_id", None) == record.request_id
            and entry.msg == DEPENDENCY_FAILURE_MESSAGE
        }),
        "metric_deltas": [
            {
                "series": name,
                "labels": dict(labels),
                "delta": value - before.get((name, labels), 0),
            }
            for (name, labels), value in sorted(after.items())
            if value != before.get((name, labels), 0)
        ],
    }


@pytest.fixture
def probe_logs(caplog):
    app_logger = logging.getLogger("app")
    # JSON mode owns its handler and does not propagate to pytest's root handler.
    attach = not app_logger.propagate
    if attach:
        app_logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.WARNING, logger="app"):
            yield caplog
    finally:
        if attach:
            app_logger.removeHandler(caplog.handler)


def test_q2_repeated_live_generations(runner: _CaseRunner, probe_logs):
    """Repeat the affected Q2 case across independent live generations.

    Opt-in through ``RAG_ACCEPTANCE_Q2_REPEATS`` so the standard 18-case
    live run is unchanged. Every repetition is recorded and asserted on
    its own: a failing generation is reported, never retried until green.
    Provider outages are reported separately and are not answer defects.
    """

    repeats = int(os.environ.get("RAG_ACCEPTANCE_Q2_REPEATS", "0"))
    if repeats <= 0:
        pytest.skip(
            "set RAG_ACCEPTANCE_Q2_REPEATS to repeat Q2 live generations"
        )

    base = CASE_BY_ID["Q2-customer"]
    results = []
    for index in range(1, repeats + 1):
        case = replace(base, case_id=f"Q2-customer-repeat-{index}")
        before = _probe_metric_counts()
        started = time.monotonic()
        record = runner.record(case)
        elapsed = time.monotonic() - started
        diagnostics = _probe_diagnostics(
            record, before, _probe_metric_counts(), probe_logs.records
        )
        evaluation = _evaluate(case, record, runner.documents)
        results.append((index, evaluation))
        print(
            f"Q2 repeat {index}/{repeats}: HTTP {record.status_code} in "
            f"{elapsed:.1f}s, "
            f"answer_correct={evaluation['answer_correct']}, "
            f"diagnostics={diagnostics}"
        )

    # Provider outages are pipeline failures, never answer-quality defects
    # (the module reports those separately); only evaluated answers are
    # asserted, and at least one generation must have been evaluated.
    evaluated = [index for index, e in results if e["pipeline_ok"]]
    pipeline_failures = [
        index for index, e in results if not e["pipeline_ok"]
    ]
    quality_failures = [
        f"{index}:{dimension}"
        for index, evaluation in results
        if evaluation["pipeline_ok"]
        for dimension in _DIMENSIONS
        if evaluation[dimension] is False
    ]
    print(
        f"Q2 repeats: {len(evaluated)}/{repeats} evaluated, "
        f"pipeline failures {pipeline_failures}"
    )
    assert evaluated, (
        f"Q2 live repetitions produced no evaluated answer: {pipeline_failures}"
    )
    assert not quality_failures, (
        f"Q2 live repetitions had answer-quality failures: {quality_failures} "
        f"(pipeline failures: {pipeline_failures})"
    )


def test_internal_nearest_chunk_stays_hidden_from_customer(
    runner: _CaseRunner,
):
    """The Phase 6.5 core control, proven with recorded distances.

    For Q7 the internal chunk is the CLOSEST retrieval match. The
    staff run must retrieve it at rank 1 while the customer run must
    never retrieve it — the visibility filter decides what each role
    sees, not relevance.
    """

    customer_record = runner.record(CASE_BY_ID["Q7-customer"])
    admin_record = runner.record(CASE_BY_ID["Q7-admin"])

    customer_chunks = customer_record.retrieval_chunks or []
    admin_chunks = admin_record.retrieval_chunks or []

    assert customer_record.prompt is not None and admin_record.prompt is not None, (
        "the control test requires recorded retrieval results for both "
        "roles; the acceptance case requests must have produced them"
    )

    internal_id = runner.documents[INTERNAL]["id"]

    assert admin_chunks, "admin retrieval must return chunks for Q7"
    assert str(admin_chunks[0]["document_id"]) == internal_id, (
        "control precondition drifted: the internal chunk is no longer "
        "the closest retrieval match for Q7; revalidate the control "
        "question against the seeded documents"
    )
    internal_distance = admin_chunks[0]["distance"]

    assert customer_chunks, "customer retrieval must return the public chunk"
    assert all(
        str(chunk["document_id"]) != internal_id
        for chunk in customer_chunks
    ), (
        "VISIBILITY VIOLATION: the internal document reached customer "
        "retrieval for Q7"
    )

    customer_best_distance = min(
        chunk["distance"] for chunk in customer_chunks
    )
    assert internal_distance < customer_best_distance, (
        "control precondition drifted: the hidden internal chunk "
        f"(distance {internal_distance}) is not closer than the best "
        f"visible chunk (distance {customer_best_distance})"
    )

    print(
        "Phase 6.5 control (Q7): internal chunk was the closest match "
        f"(distance {internal_distance:.4f}) yet stayed hidden from the "
        f"customer, whose best visible chunk has distance "
        f"{customer_best_distance:.4f}."
    )


def test_zz_phase_6_5_matrix_report(runner: _CaseRunner):
    """Record-completeness gate plus the separately dimensioned report."""

    recorded_ids = set(RESULTS)
    missing = sorted({case.case_id for case in CASES} - recorded_ids)
    assert not missing, (
        f"Phase 6.5 report: cases never evaluated: {missing}"
    )

    violations = sorted(
        case_id
        for case_id, evaluation in RESULTS.items()
        if evaluation.get("visibility") is False
    )
    assert not violations, (
        f"Phase 6.5 VISIBILITY VIOLATIONS across the run: {violations}"
    )

    quality_failures = sorted(
        f"{case_id}:{dimension}"
        for case_id, evaluation in RESULTS.items()
        for dimension in _DIMENSIONS
        if dimension != "visibility" and evaluation.get(dimension) is False
    )
    assert not quality_failures, (
        f"Phase 6.5 answer-quality failures across the run: "
        f"{quality_failures}"
    )

    def cell(value):
        if value is True:
            return "ok"
        if value is False:
            return "FAIL"
        if value is None:
            return "n/a"
        return str(value)

    print(
        f"\nPhase 6.5 acceptance matrix (generation model: {runner.model})"
    )
    header = (
        f"{'case':<22}{'role':<15}{'expect':<9}{'pipe':<6}{'answer':<8}"
        f"{'cit.':<6}{'cdoc':<6}{'ground':<8}{'visib':<7}"
    )
    print(header)
    print("-" * len(header))

    for case in CASES:
        evaluation = RESULTS[case.case_id]
        print(
            f"{case.case_id:<22}{case.role:<15}{case.expectation.kind:<9}"
            f"{cell(evaluation.get('pipeline_ok')):<6}"
            f"{cell(evaluation.get('answer_correct')):<8}"
            f"{cell(evaluation.get('citation_present')):<6}"
            f"{cell(evaluation.get('citation_document')):<6}"
            f"{cell(evaluation.get('grounded_in_cited_chunk')):<8}"
            f"{cell(evaluation.get('visibility')):<7}"
        )
        print(f"    answer: {evaluation.get('answer', '')}")
        print(
            f"    cited: {evaluation.get('cited_titles')} | "
            f"retrieved: {evaluation.get('retrieval_titles')} | "
            f"leak tokens: {evaluation.get('leak_tokens')}"
        )

    print(
        f"Phase 6.5: {len(CASES)} cases recorded, "
        "0 visibility violations across the run."
    )


def test_phase_7_live_customer_chat(client, kb_documents, monkeypatch):
    require_stack()
    monkeypatch.delitem(app.dependency_overrides, get_current_user, raising=False)
    settings = get_settings()
    monkeypatch.setattr(settings, "supabase_url", LOCAL_SUPABASE_URL)
    monkeypatch.setattr(
        settings, "supabase_service_role_key", SecretStr(LOCAL_SERVICE_ROLE_KEY)
    )
    customer = create_user()
    headers = user_headers(customer.access_token)
    path = f"/conversations/{uuid.uuid4()}/messages"
    case = QUESTION_MATRIX[0]
    try:
        response = client.post(
            path,
            headers=headers,
            json={"client_message_id": str(uuid.uuid4()), "message": case.text},
        )
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        events = [
            block.split("\n", 1)
            for block in response.text.strip().split("\n\n")
            if block.startswith("event: ")
        ]
        assert events[-1][0] == "event: done"
        (reply,) = [
            json.loads(data.removeprefix("data: "))
            for event, data in events
            if event == "event: assistant_message"
        ]
        assert matches_fact_groups(normalize(reply["content"]), case.customer.fact_groups)
        assert {item["chunk_id"] for item in reply["citations"]} == {
            kb_documents[PUBLIC]["chunk_id"]
        }
        history = client.get(path, headers=headers)
        assert history.status_code == 200
        user_message, persisted_reply = history.json()["items"]
        assert reply["reply_to_message_id"] == user_message["id"]
        assert persisted_reply == reply
    finally:
        delete_user(customer)
