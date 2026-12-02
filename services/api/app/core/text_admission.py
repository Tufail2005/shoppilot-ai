"""Phase 14.2: admission checks for customer-authored text.

Text is rejected, never rewritten. Stored messages, idempotency
fingerprints and the SQL financial question binding all depend on the
exact bytes the customer sent, so normalization stays out of this path.
"""

import unicodedata

# Tab, newline and carriage return are legitimate in multiline text.
_ALLOWED_CONTROLS = frozenset("\t\n\r")


def reject_disallowed_control_characters(value: str) -> str:
    """Return ``value`` unchanged, or raise on a control/surrogate character.

    Rejects Unicode categories ``Cc`` (except tab/newline/carriage return)
    and ``Cs`` (lone surrogates, which cannot be encoded as UTF-8). Other
    categories are untouched, so multilingual text is preserved.
    """

    for char in value:
        if char in _ALLOWED_CONTROLS:
            continue
        if unicodedata.category(char) in ("Cc", "Cs"):
            raise ValueError("Text contains an invalid character")

    return value
