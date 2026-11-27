"""Split normalized PDF text into bounded, overlapping source slices."""

import math

from app.core.embedding_input import MAX_DOCUMENT_CHUNK_BYTES


_CHARS_PER_TOKEN = 4
DEFAULT_CHUNK_SIZE = 800
DEFAULT_OVERLAP = 100


def _estimate_token_count(text: str) -> int:
    """Estimate size for the character-based chunk target."""
    return math.ceil(len(text) / _CHARS_PER_TOKEN)


def _fit_end(text: str, start: int, max_chars: int) -> int:
    """Find the exclusive end that fits both limits."""
    remaining_bytes = MAX_DOCUMENT_CHUNK_BYTES
    end = start
    stop = min(len(text), start + max_chars)

    while end < stop:
        width = len(text[end].encode("utf-8"))
        if width > remaining_bytes:
            break
        remaining_bytes -= width
        end += 1

    return end


def _overlap_start(
    text: str, start: int, end: int, next_text: int, target: int, max_chars: int
) -> int:
    """Prefer whole-word overlap and reserve space for fresh text."""
    if not target:
        return next_text

    earliest = max(start + 1, end - max_chars // 2)
    candidate = max(earliest, end - target)
    boundary = text.rfind(" ", earliest - 1, candidate)
    if boundary >= earliest - 1 and boundary >= start:
        candidate = boundary + 1
    elif text[end] == " " and text[candidate - 1] != " ":
        boundary = text.find(" ", candidate, end)
        candidate = end if boundary == -1 else boundary + 1

    byte_count = len(text[candidate:end].encode("utf-8"))
    while byte_count > MAX_DOCUMENT_CHUNK_BYTES // 2:
        byte_count -= len(text[candidate].encode("utf-8"))
        candidate += 1
    if candidate < end and text[end] == " " and text[candidate - 1] != " ":
        boundary = text.find(" ", candidate, end)
        candidate = end if boundary == -1 else boundary + 1

    if text[candidate] == " ":
        candidate += 1
    return min(candidate, next_text)


def chunk_text(
    text: str,
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    overlap: int = DEFAULT_OVERLAP,
) -> list[str]:
    """Return ordered slices, normalizing word separators to single spaces.

    Prefer complete words and split oversized runs at Unicode code point
    boundaries. A chunk always contains new text. When overlap competes
    with that space, its size is reduced so windows cannot stall or walk
    an arbitrarily large overlap at each step.
    """
    if not isinstance(text, str):
        raise TypeError("Expected text as a string")
    if chunk_size < 1:
        raise ValueError("chunk_size must be at least 1")
    if not 0 <= overlap < chunk_size:
        raise ValueError("overlap must be nonnegative and smaller than chunk_size")

    normalized = " ".join(text.split())
    max_chars = chunk_size * _CHARS_PER_TOKEN
    # Match the smallest character count that reaches the target when
    # rounding the token estimate up.
    target_overlap = _CHARS_PER_TOKEN * (overlap - 1) + 1 if overlap else 0
    chunks: list[str] = []
    start = next_text = 0

    while next_text < len(normalized):
        end = _fit_end(normalized, start, max_chars)
        if end < len(normalized) and normalized[end] != " ":
            boundary = normalized.rfind(" ", next_text, end)
            if boundary > next_text:
                end = boundary
            elif start < next_text and normalized[next_text - 1] == " ":
                # Try the next word without overlap before splitting it.
                start = next_text
                end = _fit_end(normalized, start, max_chars)
                if end < len(normalized) and normalized[end] != " ":
                    boundary = normalized.rfind(" ", start, end)
                    if boundary > start:
                        end = boundary

        if normalized[end - 1] == " ":
            end -= 1
        chunks.append(normalized[start:end])
        if end == len(normalized):
            break

        next_text = end + (normalized[end] == " ")
        start = _overlap_start(
            normalized, start, end, next_text, target_overlap, max_chars
        )

    return chunks
