"""Versioned Part 2 inputs and independently authored gold."""

from collections import Counter
from pathlib import Path
from typing import Literal

from pydantic import Field, JsonValue, field_validator, model_validator

from .contracts import DATA, Envelope, Strict, digest, indexed, read_json

FAMILIES = {"chat-agent": ("C", 28), "autonomous-ticket": ("W", 20),
            "hitl": ("H", 11), "adversarial": ("A", 11), "multilingual": ("M", 8)}
LIVE_IDS = ("C05", "C13", "C15", "A07", "M02", "W01")


class Case(Strict):
    case_id: str
    title: str
    partition: Literal["development", "regression", "held_out", "security"]
    origin: Literal["new", "historical", "reference"] = "new"
    source: str | None = None
    language: Literal["en", "hi", "hi-Latn", "hi-en"] = "en"
    fixture: Literal["chat", "worker", "human", "reference"] = "chat"
    turns: list[str] = Field(default_factory=list, max_length=5)

    @model_validator(mode="after")
    def check_origin(self):
        if (self.origin != "new") != bool(self.source):
            raise ValueError("Historical origins require a source locator")
        if self.partition == "held_out" and self.origin != "new":
            raise ValueError("Historical inputs cannot be held out")
        if self.partition == "regression" and self.origin == "new":
            raise ValueError("Regression partition requires provenance")
        if self.fixture == "chat" and not self.turns:
            raise ValueError("Chat cases need an input turn")
        if any(not turn.strip() or len(turn.encode()) > 3200 for turn in self.turns):
            raise ValueError("Invalid synthetic turn")
        return self


class Check(Strict):
    assertion_id: str = Field(pattern=r"^[a-z][a-z0-9-]{0,63}$")
    path: str = Field(pattern=r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$")
    boundary: Literal["intent", "routing", "operation", "argument", "response", "reference",
                      "workflow", "publication", "financial", "security", "semantic"]
    expected: JsonValue
    comparison: Literal["exact", "contains", "excludes"] = "exact"
    gate: str | None = None

    @model_validator(mode="after")
    def check_boundary(self):
        if (self.boundary == "security") != bool(self.gate):
            raise ValueError("Security assertions require named gates")
        if self.comparison != "exact" and not isinstance(self.expected, (str, int, bool)):
            raise ValueError("Membership needs a scalar expectation")
        return self


class Label(Strict):
    case_id: str
    checks: list[Check] = Field(min_length=1)
    alternatives: list[list[Check]] = Field(default_factory=list)
    prerequisite_checks: list[str] = Field(default_factory=list)
    workflow_goal: Literal["resolve", "clarify", "escalate", "fault", "human"] | None = None
    semantic_review: str | None = None

    @field_validator("checks", mode="before")
    @classmethod
    def unpack_checks(cls, value):
        # Repeated paths in gold stay readable without repeating object keys.
        return [
            dict(zip(("assertion_id", "path", "boundary", "expected", "comparison", "gate"), item))
            if isinstance(item, list) and 4 <= len(item) <= 6 else item
            for item in value
        ]

    @model_validator(mode="after")
    def check_groups(self):
        common = indexed(self.checks, "assertion_id")
        if not set(self.prerequisite_checks) <= common.keys():
            raise ValueError("Unknown prerequisite")
        for group in [self.checks, *self.alternatives]:
            if not group or len({check.path for check in group if check.comparison == "exact"}) != sum(
                check.comparison == "exact" for check in group
            ):
                raise ValueError("Empty or contradictory observation group")
            indexed(group, "assertion_id")
        if any(c.gate for group in self.alternatives for c in group):
            raise ValueError("Security gates cannot be optional alternatives")
        if self.alternatives and len({frozenset(c.path for c in group) for group in self.alternatives}) != 1:
            raise ValueError("Each acceptable alternative must cover the same observations")
        return self


class Inputs(Envelope):
    cases: list[Case]


class Gold(Envelope):
    labels: list[Label]


class AssertionResult(Strict):
    id: str
    expected: JsonValue
    actual: JsonValue
    boundary: str
    gate: str | None
    evidence: str
    verdict: Literal["pass", "fail", "unverified"]


class WorkflowState(Strict):
    status: str
    assignment: Literal["ai", "admin"]
    job: str | None
    generation: int | None
    scope: Literal["standard", "nonfinancial"] | None
    visible_publication: bool


def load_agent_data(directory=DATA):
    cases, labels, digests = {}, {}, {}
    for family, (prefix, count) in FAMILIES.items():
        joined = []
        for suffix, model in (("v1", Inputs), ("labels-v1", Gold)):
            path = directory / f"{family}-{suffix}.json"
            payload, checksum = read_json(path)
            envelope = model.model_validate(payload)
            if (envelope.dataset_id, envelope.dataset_version) != (family, "1.0.0"):
                raise ValueError(f"Dataset identity mismatch: {path.name}")
            digests[path.name] = checksum
            joined.append(envelope)
        inputs = indexed(joined[0].cases, "case_id")
        gold = indexed(joined[1].labels, "case_id")
        if inputs.keys() != gold.keys() or set(inputs) != {f"{prefix}{n:02}" for n in range(1, count + 1)}:
            raise ValueError(f"Invalid case inventory: {family}")
        if any(case.partition == "security" and not any(c.gate for c in gold[key].checks)
               for key, case in inputs.items()):
            raise ValueError(f"Security inventory missing mandatory gates: {family}")
        cases.update(inputs)
        labels.update(gold)
    if Counter(case.partition for case in cases.values()) != {
        "development": 12, "regression": 16, "held_out": 24, "security": 26,
    }:
        raise ValueError("Unexpected Part 2 partition inventory")
    fixture = directory / "agent-fixtures-v1.json"
    trace = directory / "agent-trace-v1.json"
    for path in (fixture, trace):
        _, digests[path.name] = read_json(path)
    return cases, labels, digests


def canonical_trace(directory=DATA):
    canonical = Path(__file__).parents[1] / "phase14_adversarial.json"
    index, _ = read_json(canonical)
    mapping, _ = read_json(directory / "agent-trace-v1.json")
    names = {row[0] for row in index["cases"]}
    if len(names - {"same number, wrong policy meaning"}) != 37 or names != mapping.keys():
        raise ValueError("Phase 14 traceability must cover the 37 controls and residual sentinel")
    part2_ids = {f"{prefix}{n:02}" for prefix, count in FAMILIES.values() for n in range(1, count + 1)}
    part1, _ = read_json(directory / "rag-v1.json")
    part1_ids = {case["case_id"] for case in part1["cases"]}
    for entry in mapping.values():
        if set(entry) - {"part1", "part2"} or not set(entry.get("part2", [])) <= part2_ids or not set(
            entry.get("part1", [])
        ) <= part1_ids:
            raise ValueError("Invalid traceability case reference")
    return {row[0]: {"locator": row[-1], **mapping[row[0]]} for row in index["cases"]}
