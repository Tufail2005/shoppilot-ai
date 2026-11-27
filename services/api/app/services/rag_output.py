"""Bounded, provider-facing RAG response contract."""

import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


# A support answer fits in a few short claims. The byte limit also covers
# JSON punctuation, escapes, and multilingual output before parsing.
MAX_CLAIMS = 4
MAX_SUPPORT_ITEMS = 2
MAX_CLAIM_CHARS = 480
MAX_QUOTE_CHARS = 320
MAX_OUTPUT_TOKENS = 4096
MAX_OUTPUT_BYTES = 16 * 1024


class ClaimSupport(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    source_number: int
    quote: str = Field(min_length=1, max_length=MAX_QUOTE_CHARS)


class SupportedClaim(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    text: str = Field(min_length=1, max_length=MAX_CLAIM_CHARS)
    support: list[ClaimSupport] = Field(min_length=1, max_length=MAX_SUPPORT_ITEMS)


class ModelAnswer(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    outcome: Literal["answer", "abstain"]
    claims: list[SupportedClaim] = Field(max_length=MAX_CLAIMS)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate response key")
        result[key] = value
    return result


def _invalid_json_constant(_: str) -> None:
    raise ValueError("Invalid JSON constant")


def parse_model_answer(raw: object) -> ModelAnswer:
    if not isinstance(raw, str) or len(raw) > MAX_OUTPUT_BYTES:
        raise ValueError("Invalid response size or type")
    if len(raw.encode("utf-8")) > MAX_OUTPUT_BYTES:
        raise ValueError("Invalid response size")

    parsed = ModelAnswer.model_validate(
        json.loads(
            raw,
            object_pairs_hook=_unique_object,
            parse_constant=_invalid_json_constant,
        )
    )
    if bool(parsed.claims) != (parsed.outcome == "answer"):
        raise ValueError("Invalid claims for response outcome")
    for claim in parsed.claims:
        claim.text.encode("utf-8")
        if not claim.text.strip():
            raise ValueError("Blank claim")
        for item in claim.support:
            item.quote.encode("utf-8")
    return parsed


RESPONSE_FORMAT = {
    "type": "text",
    "mime_type": "application/json",
    "schema": ModelAnswer.model_json_schema(),
}
