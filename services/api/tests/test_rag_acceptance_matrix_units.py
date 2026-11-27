"""Deterministic regression tests for the acceptance fact matcher.

The live Phase 6.5 run is opt-in and makes real Gemini calls, so the
evaluator it depends on needs its own offline tests. These cover the
Q2 wording defect from the Phase 6.10 live run: a correct paraphrase
("only refundable if") was rejected while a contradictory answer
("not refundable if damaged") was accepted. No database, network, or
credentials are used.
"""

import pytest
from types import SimpleNamespace

from tests.rag_acceptance_matrix import (
    QUESTION_MATRIX,
    matches_fact_groups,
    normalize,
)

_Q2 = next(question for question in QUESTION_MATRIX if question.id == "Q2")

# The exact synthetic public policy sentence the live fixture stores.
_POLICY = "Shipping charges are refundable only if the item is damaged or wrong."


def _matches(text: str) -> bool:
    return matches_fact_groups(normalize(text), _Q2.customer.fact_groups)


def test_probe_omits_unrecognized_error_detail():
    from tests.test_rag_acceptance import _probe_diagnostics

    record = SimpleNamespace(
        body={"detail": {"error": "private upstream detail"}},
        request_id="request-id",
        retry_after=None,
    )
    assert _probe_diagnostics(record, {}, {}, []) == {
        "request_id": "request-id",
        "retry_after": None,
        "detail": "[unrecognized detail omitted]",
        "failure_kinds": [],
        "metric_deltas": [],
    }


def test_q2_expectation_matches_the_synthetic_policy():
    """The matrix must agree with the document the live fixture stores."""

    assert _matches(_POLICY)


@pytest.mark.parametrize(
    "answer",
    (
        # The answer from the failing live run.
        "Shipping charges are only refundable if the received item is "
        "damaged or incorrect. [1]",
        "Shipping charges are refundable only when the item is damaged.",
        "Shipping charges are non-refundable unless the item is damaged or wrong.",
        "Shipping charges are not refundable unless the item is damaged.",
        "Shipping charges can only be refunded if the item is damaged.",
        "Shipping charges are refundable only for damaged items.",
        "Shipping charges are only refundable in the case of damage.",
        "Only if the item is damaged are shipping charges refundable.",
        "Shipping charges are only refunded when the item arrives damaged.",
    ),
)
def test_q2_accepts_correct_paraphrases(answer):
    assert _matches(answer)


@pytest.mark.parametrize(
    "answer",
    (
        # Incomplete: no restriction stated.
        "Shipping charges are refundable.",
        "Shipping charges are refundable if the item is damaged or wrong.",
        # Contradictory: refunds denied precisely in the covered case.
        "Shipping charges are not refundable.",
        "Shipping charges are not refundable if the item is damaged.",
        "Shipping charges are non-refundable even for damaged items.",
        # Contradictory: refunds promised unconditionally.
        "Shipping charges are always refundable.",
        "Shipping charges are refundable for all orders, even if the item is damaged.",
        # Wrong condition.
        "Shipping charges are refundable only if the item is unused.",
    ),
)
def test_q2_rejects_incomplete_contradictory_and_wrong_answers(answer):
    assert not _matches(answer)
