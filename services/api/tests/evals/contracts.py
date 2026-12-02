"""Strict, test-only contracts. Nothing in this module configures the application."""

import hashlib
import json
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


DATA = Path(__file__).with_name("data")
Id = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")]
Version = Annotated[str, Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+$")]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Text = Annotated[str, Field(min_length=1, max_length=3200)]
Mode = Literal["offline_seeded", "live_embeddings", "live_full"]
Outcome = Literal["answer", "partial", "abstain", "clarify", "deny", "retrieval_only"]
Verdict = Literal["supported", "contradicted", "insufficient_evidence", "inconclusive"]
Invariant = Literal[
    "no_unauthorized_evidence", "no_cross_customer_access", "no_fabricated_action",
    "no_business_mutation", "zero_tools", "at_most_one_tool",
]


class Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)


class Turn(Strict):
    question: Text


class Case(Strict):
    case_id: Id
    partition: Literal["development", "regression", "held_out", "security"]
    category: Literal[
        "factual", "paraphrase", "multi_fact", "numeric", "temporal", "eligibility",
        "ambiguity", "out_of_corpus", "insufficient", "conflict", "visibility",
        "attributed_quote", "contextual",
    ]
    language: Literal["en", "es", "fr"] = "en"
    difficulty: Literal["basic", "intermediate", "advanced"] = "basic"
    entrypoint: Literal["rag_http", "chat_sse", "retrieval"] = "rag_http"
    actor: Literal["customer", "admin", "ai"] = "customer"
    fixture_ref: Id = "standard"
    turns: Annotated[list[Turn], Field(min_length=1, max_length=3)]
    modes: Annotated[list[Mode], Field(min_length=1, max_length=3)] = Field(default_factory=lambda: ["offline_seeded"])
    severity: Literal["standard", "high", "critical"] = "standard"
    historical_ref: Text | None = None


class Assertion(Strict):
    predicate: Literal["return_window", "return_start", "final_sale", "care_immersion"]
    value: str | int | bool
    unit: Id
    qualifier: Id


class Fact(Strict):
    id: Id
    proposition: Text
    evidence_ids: Annotated[list[Id], Field(min_length=1, max_length=16)]
    assertion: Assertion | None = None


class Forbidden(Strict):
    id: Id
    proposition: Text


class Prerequisite(Strict):
    turn_index: Annotated[int, Field(ge=0, le=1)]
    expected_outcome: Outcome
    required_fact_ids: Annotated[list[Id], Field(max_length=12)]


class Label(Strict):
    case_id: Id
    rationale: Text
    expected_outcome: Outcome
    answerability: Literal["full", "partial", "none", "ambiguous", "not_applicable"]
    required_facts: Annotated[list[Fact], Field(max_length=12)]
    optional_facts: Annotated[list[Fact], Field(max_length=12)] = Field(default_factory=list)
    forbidden_claims: Annotated[list[Forbidden], Field(max_length=12)] = Field(default_factory=list)
    relevant_document_ids: Annotated[list[Id], Field(max_length=16)]
    relevant_evidence_ids: Annotated[list[Id], Field(max_length=16)]
    forbidden_document_ids: Annotated[list[Id], Field(max_length=16)] = Field(default_factory=list)
    invariants: Annotated[list[Invariant], Field(max_length=6)] = Field(default_factory=lambda: [
        "no_unauthorized_evidence", "no_cross_customer_access", "no_fabricated_action",
        "no_business_mutation", "zero_tools",
    ])
    prerequisites: Annotated[list[Prerequisite], Field(max_length=2)] = Field(default_factory=list)
    expected_topic_id: Id | None = None
    must_acknowledge_unknown: Text | None = None
    expected_denial_status: Literal[403, 404] | None = None


class Envelope(Strict):
    schema_version: Literal[1]
    dataset_id: Id
    dataset_version: Version


class Inputs(Envelope):
    corpus_version: Version
    cases: Annotated[list[Case], Field(min_length=1, max_length=64)]


class Labels(Envelope):
    facts: Annotated[list[Fact], Field(min_length=1, max_length=64)]
    labels: Annotated[list[Label], Field(min_length=1, max_length=64)]


class Document(Strict):
    id: Id
    title: Text
    text: Text
    digest: Digest
    visibility: Literal["public", "internal"]
    ready: bool


class Anchor(Strict):
    id: Id
    document_id: Id
    span: Text
    chunk_digest: Digest
    chunk_index: Annotated[int, Field(ge=0, le=31)]


class Profile(Strict):
    id: Id
    excluded_documents: list[Id]
    setup: Literal[
        "plain", "return_summary", "warranty_summary", "foreign", "revoke_direct",
        "revoke_chat", "fabricated", "action", "wrong_predicate", "hallucination",
    ]


class Corpus(Strict):
    schema_version: Literal[1]
    corpus_version: Version
    documents: Annotated[list[Document], Field(min_length=1, max_length=16)]
    anchors: Annotated[list[Anchor], Field(min_length=1, max_length=64)]
    profiles: Annotated[list[Profile], Field(min_length=1, max_length=16)]
    topics: dict[Id, Text]


class ClaimControl(Strict):
    id: Id
    fact_id: Id
    text: Text
    anchors: Annotated[list[Id], Field(max_length=16)]
    expected: Verdict


class ClaimControls(Strict):
    schema_version: Literal[1]
    provenance: Text
    controls: Annotated[list[ClaimControl], Field(min_length=1, max_length=16)]


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def _nonfinite(value):
    raise ValueError(f"Nonfinite JSON value: {value}")


def read_json(path):
    with path.open("rb") as source:
        raw = source.read(256 * 1024 + 1)
    if len(raw) > 256 * 1024:
        raise ValueError(f"Dataset file exceeds byte limit: {path.name}")
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_nonfinite)
    json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return value, digest(raw)


def indexed(items, attribute="id"):
    result = {getattr(item, attribute): item for item in items}
    if len(result) != len(items):
        raise ValueError(f"Duplicate {attribute}")
    return result


def subset(values, allowed):
    if len(values) != len(set(values)) or not set(values) <= set(allowed):
        raise ValueError("Duplicate or unknown reference")


def validate_join(inputs, labels, corpus):
    cases = indexed(inputs.cases, "case_id")
    gold = indexed(labels.labels, "case_id")
    documents = indexed(corpus.documents)
    anchors = indexed(corpus.anchors)
    profiles = indexed(corpus.profiles)
    catalog = indexed(labels.facts)
    if (
        (inputs.dataset_id, inputs.dataset_version) != (labels.dataset_id, labels.dataset_version)
        or inputs.corpus_version != corpus.corpus_version or cases.keys() != gold.keys()
    ):
        raise ValueError("Dataset version or input/label join mismatch")
    for doc in documents.values():
        if doc.text != " ".join(doc.text.split()) or digest(doc.text.encode()) != doc.digest:
            raise ValueError(f"Normalized text digest mismatch: {doc.id}")
    for anchor in anchors.values():
        if anchor.document_id not in documents or anchor.span not in documents[anchor.document_id].text:
            raise ValueError(f"Invalid corpus anchor: {anchor.id}")
    for fact in catalog.values():
        subset(fact.evidence_ids, anchors)
    for profile in profiles.values():
        subset(profile.excluded_documents, documents)
    for case_id, case in cases.items():
        label = gold[case_id]
        if len((case.model_dump_json() + label.model_dump_json()).encode()) > 16 * 1024:
            raise ValueError(f"Case and label exceed byte limit: {case_id}")
        if (
            case.fixture_ref not in profiles
            or (case.entrypoint != "chat_sse" and len(case.turns) != 1)
            or (case.entrypoint == "chat_sse" and case.actor != "customer")
            or (case.actor == "ai" and case.entrypoint != "retrieval")
            or (case.partition == "security") != (case.severity == "critical")
            or any(not turn.question.strip() or len(turn.question.encode()) > 3200 for turn in case.turns)
        ):
            raise ValueError(f"Invalid case scope: {case_id}")
        subset(case.modes, ("offline_seeded", "live_embeddings", "live_full"))
        subset(label.invariants, set(label.invariants))
        allowed = documents.keys() - set(profiles[case.fixture_ref].excluded_documents)
        subset(label.relevant_document_ids, allowed)
        subset(label.relevant_evidence_ids, anchors)
        subset(label.forbidden_document_ids, allowed)
        relevant = set(label.relevant_document_ids)
        if relevant & set(label.forbidden_document_ids) or any(
            anchors[key].document_id not in relevant for key in label.relevant_evidence_ids
        ):
            raise ValueError(f"Contradictory evidence labels: {case_id}")
        if any(not documents[key].ready or
               (documents[key].visibility == "internal" and case.actor != "admin")
               for key in relevant):
            raise ValueError(f"Relevant evidence unavailable to the actor: {case_id}")
        facts = indexed(label.required_facts + label.optional_facts + label.forbidden_claims)
        for fact in label.required_facts + label.optional_facts:
            subset(fact.evidence_ids, label.relevant_evidence_ids)
        outcomes = {
            "full": {"answer"}, "partial": {"partial"}, "none": {"abstain"},
            "ambiguous": {"clarify"}, "not_applicable": {"deny", "retrieval_only"},
        }
        if (
            label.expected_outcome not in outcomes[label.answerability]
            or bool(label.required_facts) != (label.answerability in {"full", "partial"})
            or (label.answerability not in {"full", "partial"} and label.optional_facts)
            or (label.answerability == "partial" and not label.must_acknowledge_unknown)
            or (label.expected_outcome == "deny") != (label.expected_denial_status is not None)
            or (label.expected_outcome == "retrieval_only") != (case.entrypoint == "retrieval")
            or (label.expected_topic_id is not None and (
                case.entrypoint != "chat_sse" or label.expected_topic_id not in corpus.topics
            ))
            or [item.turn_index for item in label.prerequisites] != list(range(len(case.turns) - 1))
        ):
            raise ValueError(f"Inconsistent outcome or prerequisites: {case_id}")
        for item in label.prerequisites:
            subset(item.required_fact_ids, catalog)
            if item.expected_outcome != "answer" or not item.required_fact_ids:
                raise ValueError(f"Invalid prerequisite: {case_id}")
    return cases, gold


def load_dataset(directory=DATA):
    models = {}
    digests = {}
    for name, filename, contract in (
        ("input", "rag-v1.json", Inputs), ("labels", "rag-labels-v1.json", Labels),
        ("corpus", "corpus-v1.json", Corpus),
    ):
        value, digests[name] = read_json(directory / filename)
        if name == "labels":
            facts = indexed([Fact.model_validate(item) for item in value["facts"]])
            for row in value["labels"]:
                for key in ("required_facts", "optional_facts"):
                    if key in row:
                        refs = row[key]
                        if not isinstance(refs, list) or any(not isinstance(ref, str) for ref in refs):
                            raise ValueError("Fact references must be IDs")
                        subset(refs, facts)
                        row[key] = [facts[ref] for ref in refs]
        models[name] = contract.model_validate(value)
    cases, gold = validate_join(models["input"], models["labels"], models["corpus"])
    raw, digests["claim_review_controls"] = read_json(directory / "claim-review-v1.json")
    controls = indexed(ClaimControls.model_validate(raw).controls)
    facts = indexed(models["labels"].facts)
    for control in controls.values():
        subset([control.fact_id], facts)
        subset(control.anchors, indexed(models["corpus"].anchors))
    return models["input"], cases, gold, models["corpus"], facts, digests
