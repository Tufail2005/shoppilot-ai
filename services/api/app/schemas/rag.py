import uuid

from pydantic import BaseModel, ConfigDict, field_validator

from app.core.text_admission import reject_disallowed_control_characters


MAX_QUERY_BYTES = 3200


def validate_rag_query(value: object) -> str:
    """Validate the raw request without altering what is embedded."""
    if not isinstance(value, str):
        raise TypeError("Query must be text")
    if len(value) > MAX_QUERY_BYTES:
        raise ValueError("Query exceeds the byte limit")
    try:
        byte_count = len(value.encode("utf-8"))
    except UnicodeEncodeError:
        raise ValueError("Query must be valid Unicode") from None
    if byte_count > MAX_QUERY_BYTES:
        raise ValueError("Query exceeds the byte limit")
    if not value.strip():
        raise ValueError("Query must contain a non-whitespace character")
    # Phase 14.2: reject control characters rather than rewriting them.
    # The same rule covers chat messages, which reuse this validator.
    return reject_disallowed_control_characters(value)


class RagQueryIn(BaseModel):
    """The caller supplies a question. Authorization stays server-side."""

    model_config = ConfigDict(extra="forbid", strict=True)

    query: str

    @field_validator("query")
    @classmethod
    def validate_query(cls, value: str) -> str:
        return validate_rag_query(value)


class RagCitationOut(BaseModel):
    """One validated numbered citation in the response.

    All values are copied from the Phase 6.3 :class:`~app.services.generation.Citation`,
    so a citation always points at the exact database chunk the
    retrieval returned. Chunk content, embeddings, visibility, and
    distance are deliberately NOT exposed here.
    """

    number: int
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    document_title: str
    chunk_index: int


class RagQueryOut(BaseModel):
    """Phase 6.4 response body: answer plus validated citation metadata."""

    answer: str
    citations: list[RagCitationOut]
