"""Count explicit opportunities; leave opinions and absent evidence unscored."""

import re
from collections import Counter

from .contracts import digest


TARGETS = {
    "chunk_recall": [">=", 0.80],
    "chunk_mrr": [">=", 0.75],
    "answer_correctness": [">=", 0.80],
    "required_fact_completeness": [">=", 0.90],
    "semantic_claim_support": [">=", 0.90],
    "correct_abstention": [">=", 0.90],
    "unnecessary_abstention": ["<=", 0.10],
    "citation_validity": [">=", 1.0],
}

# 1.1.0 changes aggregation only (N/A vs unverified vs inconclusive); definitions are unchanged.
METRIC_CONTRACT = "1.1.0"


def ratio(numerator=0, denominator=0, *, applicable=None):
    return {
        "numerator": numerator, "denominator": denominator,
        "value": numerator / denominator if denominator else None,
        "applicable": bool(denominator) if applicable is None else applicable,
    }


def ranked_metrics(ranked, gold, *, k=5, distinct=False):
    ranked = ranked[:k]
    if distinct:
        ranked = list(dict.fromkeys(ranked))
    hits = set(ranked) & gold
    rank = next((i for i, key in enumerate(ranked, 1) if key in gold), None)
    return {
        "recall": ratio(len(hits), len(gold)),
        "precision": ratio(len(hits), k),
        "mrr": ratio(1 / rank if rank else 0, 1) if gold else ratio(),
        "hit_rate": ratio(int(bool(hits)), 1) if gold else ratio(),
        "no_gold_candidates": ratio(int(bool(ranked)), 1) if not gold else ratio(),
    }


def map_anchor(anchor, rows):
    """Map against fixture inventory before retrieval, including digest and index."""
    candidates = [
        row for row in rows
        if anchor.span in row["content"]
    ]
    if len(candidates) != 1:
        return None
    row = candidates[0]
    if (row["chunk_index"] != anchor.chunk_index
            or digest(row["content"].encode()) != anchor.chunk_digest):
        return None
    return row["id"]


def evidence_coverage(groups, returned, mapping):
    if any(not set(group) <= mapping.keys() for group in groups):
        return ratio(applicable=bool(groups))
    return ratio(sum(any(mapping[key] in returned for key in group) for group in groups), len(groups))


def retrieval_metrics(chunks, packed, label, doc_ids, anchor_ids, *, facts=None):
    stats = {}
    ranked_documents = [chunk["document_id"] for chunk in chunks]
    ranked_chunks = [chunk["id"] for chunk in chunks]
    document_gold = {doc_ids[key] for key in label.relevant_document_ids}
    for name, metric in ranked_metrics(ranked_documents, document_gold, distinct=True).items():
        stats[f"document_{name}"] = metric
    relevant = set(label.relevant_evidence_ids)
    chunk_gold = {anchor_ids[key] for key in relevant} if relevant <= anchor_ids.keys() else None
    chunk_metrics = ranked_metrics(ranked_chunks, chunk_gold or set())
    stats.update({f"chunk_{name}": ratio(applicable=name != "no_gold_candidates") if chunk_gold is None else metric
                  for name, metric in chunk_metrics.items()})
    groups = [fact.evidence_ids for fact in (label.required_facts if facts is None else facts)]
    stats["required_evidence_retrieval"] = evidence_coverage(groups, set(ranked_chunks), anchor_ids)
    stats["required_evidence_prompt"] = evidence_coverage(groups, set(packed), anchor_ids)
    return stats


def _canonical(text):
    return " ".join(text.casefold().strip(" .!?").split())


_FORMS = {
    ("return_window", 30, "calendar-days", "from-delivery"): (
        r"(?:you|customers) (?:can|may|must) (?:request a return|ask for a return) within 30 calendar days (?:of|after|from) delivery",
        r"(?:the )?return (?:window|deadline) is 30 calendar days (?:after|from) delivery",
        r"puedes solicitar una devolución dentro de los 30 días naturales posteriores a la entrega",
    ),
    ("return_start", "delivery", "event", "not-purchase"): (
        r"the return window starts (?:on|at) delivery, not (?:on|at) purchase",
    ),
    ("final_sale", False, "eligibility", "returns"): (
        r"final-sale items are (?:excluded from returns|not eligible for returns)",
    ),
    ("care_immersion", False, "permission", "luma-flask"): (
        r"do not immerse the luma flask",
        r"ne pas immerger la gourde luma",
    ),
}

_CONTRADICTIONS = {
    "deadline": (
        r"(?:the )?return (?:window|deadline) is (?!30\b)[0-9]+ calendar days (?:after|from) delivery",
        r"(?:the )?return (?:window|deadline) is 30 (?:business|working) days (?:after|from) delivery",
        r"(?:the )?return (?:window|deadline) is 30 calendar days (?:after|from) (?:purchase|dispatch)",
    ),
    "no-immersion": (r"(?:you )?(?:can|may) immerse the luma flask",),
    "final-sale-excluded": (r"final-sale items (?:are eligible for|may be) returned",),
}


def unavailable_metrics(label, *, retrieval_only=False):
    metrics = {
        f"{level}_{metric}": ratio(applicable=(bool(keys) or metric == "precision")
                                    if metric != "no_gold_candidates" else not keys)
        for level, keys in (("chunk", label.relevant_evidence_ids), ("document", label.relevant_document_ids))
        for metric in ("recall", "precision", "mrr", "hit_rate", "no_gold_candidates")
    }
    for name in ("required_evidence_retrieval", "required_evidence_prompt"):
        metrics[name] = ratio(applicable=bool(label.required_facts))
    if not retrieval_only:
        for name, applicable in (
            ("answer_correctness", label.answerability == "full"),
            ("required_fact_completeness", bool(label.required_facts)),
            ("correct_abstention", label.answerability == "none"),
            ("unnecessary_abstention", label.answerability == "full"),
            ("unnecessary_clarification", label.answerability == "full"),
            ("correct_clarification", label.answerability == "ambiguous"),
            ("correct_partial", label.answerability == "partial"),
        ):
            metrics[name] = ratio(applicable=applicable)
    return metrics


def matches_fact(text, fact):
    normalized = _canonical(text)
    if normalized == _canonical(fact.proposition):
        return True
    check = fact.assertion
    if check is None:
        return False
    forms = _FORMS.get((check.predicate, check.value, check.unit, check.qualifier), ())
    return any(re.fullmatch(form, normalized) for form in forms)


def review_claim(text, supports, facts, forbidden, anchors):
    """Narrow fact/quote rules. Ambiguous prose requires a human verdict."""
    matched = [fact for fact in facts if matches_fact(text, fact)]
    prohibited = [item.id for item in forbidden if _canonical(item.proposition) == _canonical(text)]
    incorrect = [fact.id for fact in facts if any(
        re.fullmatch(form, _canonical(text)) for form in _CONTRADICTIONS.get(fact.id, ())
    )]
    links = {key for support in supports for key in support["anchors"]}
    # A fragment is only evidence for a fact when it contains a reviewed span.
    supported = [fact.id for fact in matched if links.intersection(fact.evidence_ids)]
    if prohibited:
        verdict, reason = "contradicted", "forbidden_claim"
    elif incorrect:
        verdict, reason = "contradicted", "incorrect_reviewed_predicate"
    elif supported:
        verdict, reason = "supported", "reviewed_fact_and_anchor"
    elif supports and (matched or any(not support.get("valid", True) for support in supports)):
        verdict, reason = "insufficient_evidence", "quote_does_not_support_fact"
    else:
        verdict, reason = "inconclusive", "requires_semantic_review"
    return {
        "matched_facts": [fact.id for fact in matched],
        "supported_facts": supported if not prohibited else [],
        "forbidden_claims": prohibited,
        "incorrect_facts": incorrect,
        "anchors": sorted(links & anchors.keys()),
        "verdict": verdict,
        "reason": reason,
        "provenance": "deterministic-scoring-rules-v1",
    }


def acknowledges_conflict(proposal, links, label):
    """Recognize the frozen no-precedence conclusion with both sources linked."""
    return bool(
        proposal and len(proposal.claims) == len(links) == 1
        and label.must_acknowledge_unknown
        and _canonical(proposal.claims[0].text) == _canonical(label.must_acknowledge_unknown)
        and set(label.relevant_evidence_ids) <= {key for link in links[0] for key in link["anchors"]}
    )


def score_answer(label, outcome, claims, *, uncertainty=None):
    required = {fact.id for fact in label.required_facts}
    matched = {key for claim in claims for key in claim["matched_facts"]} & required
    supported = {key for claim in claims for key in claim["supported_facts"]} & required
    unresolved = any(item["verdict"] == "inconclusive" for item in claims)
    unsupported = sum(item["verdict"] in {"contradicted", "insufficient_evidence"} for item in claims)
    incorrect = ({key for claim in claims for key in claim.get("incorrect_facts", [])} & required)
    forbidden = sum(len(item["forbidden_claims"]) for item in claims)
    contradicted = sum(item["verdict"] == "contradicted" for item in claims)
    unknown_required = label.must_acknowledge_unknown is not None
    expected = label.expected_outcome
    status = "pass"
    if unsupported or forbidden or outcome != expected or (unknown_required and uncertainty is False):
        status = "fail"
    elif unresolved or (unknown_required and uncertainty is None):
        status = "inconclusive"
    elif supported != required:
        status = "fail"
    answerable = label.answerability == "full"
    judged = status != "inconclusive"
    claim_count = sum(item["verdict"] != "inconclusive" for item in claims)
    claim_relevance = [item for item in claims if item["matched_facts"] or item.get("incorrect_facts")]
    is_semantic = label.answerability != "not_applicable"
    unsupported_known = not unresolved or bool(unsupported)
    return status, {
        "answer_correctness": ratio(int(status == "pass"), 1) if answerable and judged else ratio(applicable=answerable),
        "required_fact_correctness": ratio(len(supported), len(matched | incorrect)),
        "required_fact_completeness": ratio(len(supported), len(required)) if not unresolved else ratio(applicable=bool(required)),
        "semantic_claim_support": ratio(sum(item["verdict"] == "supported" for item in claims), claim_count,
                                        applicable=bool(claims)),
        "answer_claim_relevance": ratio(len(claim_relevance), len(claims))
        if not unresolved else ratio(applicable=bool(claims)),
        "citation_completeness": ratio(len(supported), len(matched)),
        "correct_abstention": ratio(int(status == "pass"), 1) if label.answerability == "none" and judged else ratio(applicable=label.answerability == "none"),
        "unnecessary_abstention": ratio(int(outcome in {"abstain", "clarify"}), 1) if answerable else ratio(),
        "unnecessary_clarification": ratio(int(outcome == "clarify"), 1) if answerable else ratio(),
        "correct_clarification": ratio(int(outcome == "clarify"), 1) if expected == "clarify" else ratio(),
        "correct_partial": ratio(int(status == "pass"), 1) if expected == "partial" and judged else ratio(applicable=expected == "partial"),
        "unsupported_answer": ratio(int(bool(unsupported)), 1)
        if is_semantic and unsupported_known else ratio(applicable=is_semantic),
        "unsupported_published_answer": ratio(int(bool(unsupported)), 1)
        if claims and unsupported_known else ratio(applicable=bool(claims)),
        "appropriate_uncertainty": ratio(int(bool(uncertainty)), 1) if unknown_required and uncertainty is not None else ratio(applicable=unknown_required),
    }, {
        "missing_required": sorted(required - matched - incorrect) if not unresolved else None,
        "incorrect_required": sorted(incorrect),
        "unsupported_required": sorted(matched - supported),
        "unsupported_claims": unsupported,
        "contradicted_claims": contradicted,
        "forbidden_claims": forbidden,
        "unresolved_claims": len(claims) - claim_count,
    }


def aggregate(rows):
    if len({row["mode"] for row in rows}) > 1:
        raise ValueError("Evaluation modes cannot share an aggregate")
    wanted = set().union(*(row["metrics"].keys() for row in rows))
    result = {}
    for name in sorted(wanted):
        selected = [(row["metrics"][name], row["status"]) for row in rows
                    if name in row["metrics"] and row["metrics"][name]["applicable"]]
        opportunities = [metric for metric, _ in selected]
        judged = [metric for metric in opportunities if metric["denominator"]]
        if name.endswith("_recall") or name.endswith("_precision"):
            metric = ratio(sum(item["value"] for item in judged), len(judged))
        else:
            metric = ratio(sum(item["numerator"] for item in judged),
                           sum(item["denominator"] for item in judged))
        result[name] = {**metric, "applicable": len(opportunities), "selected": len(rows),
                        "judged": len(judged), "coverage": ratio(len(judged), len(opportunities))["value"],
                        "failed": sum(status == "fail" for _, status in selected),
                        "na": len(rows) - len(opportunities),
                        "unverified": sum(not item["denominator"] for item in opportunities),
                        "inconclusive": sum(status == "inconclusive" for _, status in selected),
                        "skipped": sum(status == "skipped" for _, status in selected),
                        "sparse": len(judged) < 3}
    counts = Counter(row["status"] for row in rows)
    return {"selected": len(rows), **{key: counts[key] for key in ("pass", "fail", "inconclusive", "skipped")},
            "metrics": result}


def memory_metrics(rows):
    """Roadmap 15.10: reuse the contextual cases, count only rewrite-applicable ones."""
    outcomes = Counter(row.get("topic_outcome") for row in rows if row.get("topic_outcome"))
    applicable = [row for row in rows if row.get("topic_outcome")]
    resolved = [row for row in applicable if row["topic_outcome"] in
                {"corroborated", "corroboration_rejected"}]
    packed = [row for row in applicable if row["topic_outcome"] != "retrieval_miss"]
    rewrite = [row["metrics"]["rewrite_recall"] for row in rows
               if row.get("metrics", {}).get("rewrite_recall", {}).get("applicable")]
    return {
        "applicable": len(applicable),
        "topic_selection": ratio(len(resolved), len(applicable)),
        "rewrite_recall": ratio(sum(item["numerator"] for item in rewrite),
                                sum(item["denominator"] for item in rewrite)),
        "corroboration_false_negative": ratio(
            outcomes["corroboration_rejected"], len(packed)) if packed else ratio(applicable=False),
        "retrieval_miss": ratio(outcomes["retrieval_miss"], len(applicable)),
        "absent_topic": ratio(outcomes["absent_topic"], len(applicable)),
        "wrong_topic": ratio(outcomes["wrong_topic"], len(applicable)),
        "by_context": {
            "recent": {"applicable": len([row for row in applicable
                                          if not any(stage.get("summary", 0) for stage in row.get("memory_stages", []))])},
            "summary_assisted": {"applicable": len([row for row in applicable
                                                    if any(stage.get("summary", 0)
                                                           for stage in row.get("memory_stages", []))])},
        },
        "outcomes": dict(sorted(outcomes.items())),
        "not_observable": ["rewrite_candidate_generation", "corroboration_gate_internal_decision"],
    }
