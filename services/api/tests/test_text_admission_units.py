"""Phase 14.2 text admission: reject, never rewrite, keep fingerprints.

Every customer- and administrator-authored free-text field is exercised
through its real request schema. Hash-bound identifiers are checked
unchanged for text that used to be, and still is, accepted.
"""

import uuid

import pytest
from pydantic import ValidationError

from app.schemas.chat import ChatMessageIn
from app.schemas.escalations import EscalationRejectIn
from app.schemas.rag import RagQueryIn
from app.schemas.ticket_handoff import (
    AdminTicketMessageIn,
    ReturnToAiIn,
    TakeoverIn,
)
from app.schemas.tickets import (
    TicketCreateIn,
    TicketReplyIn,
    validate_ticket_text,
)
from app.services.tickets import creation_fingerprint

# Cc outside the allowed tab/newline/carriage return set, plus a lone
# surrogate (Cs) that cannot be encoded as UTF-8. Vertical tab and form
# feed are omitted here: the pre-existing decision-reason contract treats
# them as whitespace, and that contract is unchanged.
DISALLOWED = ["\x00", "\x01", "\x07", "\x1b", "\x7f", "\u009b", "\ud800"]

# Legitimate formatting that must survive byte-for-byte.
PRESERVED = [
    "Café — naïve",
    "日本語のテキスト",
    "مرحبا بالعالم",
    "👨‍👩‍👧‍👦 family",
    "e\u0301 combining",
    "ＡＢＣ fullwidth",
    "① circled digit",
    "line one\nline two\r\nline three\ttabbed",
]


def _client_id() -> str:
    return str(uuid.uuid4())


def _reason_body(reason: str) -> dict:
    return {
        "expected_fingerprint": "a" * 64,
        "client_request_id": _client_id(),
        "reason": reason,
    }


class TestDisallowedCharactersAreRejected:
    @pytest.mark.parametrize("char", DISALLOWED)
    def test_rag_query_rejects(self, char):
        with pytest.raises(ValidationError):
            RagQueryIn.model_validate({"query": f"hello{char}world"})

    @pytest.mark.parametrize("char", DISALLOWED)
    def test_chat_message_rejects(self, char):
        with pytest.raises(ValidationError):
            ChatMessageIn.model_validate(
                {"client_message_id": _client_id(), "message": f"hello{char}world"}
            )

    @pytest.mark.parametrize("char", DISALLOWED)
    def test_ticket_subject_and_description_reject(self, char):
        with pytest.raises(ValidationError):
            TicketCreateIn.model_validate({"subject": f"bad{char}subject"})
        with pytest.raises(ValidationError):
            TicketCreateIn.model_validate(
                {"subject": "valid subject", "description": f"bad{char}text"}
            )

    @pytest.mark.parametrize("char", DISALLOWED)
    def test_customer_clarification_reply_rejects(self, char):
        with pytest.raises(ValidationError):
            TicketReplyIn.model_validate(
                {
                    "client_message_id": _client_id(),
                    "in_reply_to_message_id": _client_id(),
                    "content": f"reply{char}text",
                }
            )

    @pytest.mark.parametrize("char", DISALLOWED)
    def test_administrator_reply_rejects(self, char):
        with pytest.raises(ValidationError):
            AdminTicketMessageIn.model_validate(
                {
                    "expected_state": "a" * 64,
                    "client_request_id": _client_id(),
                    "visibility": "customer",
                    "content": f"reply{char}text",
                }
            )

    @pytest.mark.parametrize("char", DISALLOWED)
    def test_administrator_clarification_request_rejects(self, char):
        with pytest.raises(ValidationError):
            AdminTicketMessageIn.model_validate(
                {
                    "expected_state": "a" * 64,
                    "client_request_id": _client_id(),
                    "visibility": "customer",
                    "content": f"clarify{char}please",
                    "request_reply": True,
                }
            )

    @pytest.mark.parametrize("char", DISALLOWED)
    def test_administrator_internal_note_rejects(self, char):
        with pytest.raises(ValidationError):
            AdminTicketMessageIn.model_validate(
                {
                    "expected_state": "a" * 64,
                    "client_request_id": _client_id(),
                    "visibility": "internal",
                    "content": f"note{char}text",
                }
            )

    @pytest.mark.parametrize("char", DISALLOWED)
    def test_human_decision_reason_rejects(self, char):
        with pytest.raises(ValidationError):
            EscalationRejectIn.model_validate(_reason_body(f"why{char}rejected"))

    @pytest.mark.parametrize("char", DISALLOWED)
    def test_takeover_and_return_notes_reject(self, char):
        with pytest.raises(ValidationError):
            TakeoverIn.model_validate(
                {
                    "expected_state": "a" * 64,
                    "client_request_id": _client_id(),
                    "reason": f"taking{char}over",
                }
            )
        with pytest.raises(ValidationError):
            ReturnToAiIn.model_validate(
                {
                    "expected_state": "a" * 64,
                    "client_request_id": _client_id(),
                    "reason_code": "handoff_complete",
                    "note": f"return{char}note",
                    "input_message_id": _client_id(),
                }
            )


class TestLegitimateTextIsPreserved:
    @pytest.mark.parametrize("text", PRESERVED)
    def test_rag_query_and_chat_are_verbatim(self, text):
        assert RagQueryIn.model_validate({"query": text}).query == text
        assert (
            ChatMessageIn.model_validate(
                {"client_message_id": _client_id(), "message": text}
            ).message
            == text
        )

    @pytest.mark.parametrize("text", PRESERVED)
    def test_ticket_text_is_verbatim(self, text):
        assert validate_ticket_text(text) == text
        assert (
            TicketCreateIn.model_validate(
                {"subject": "valid subject", "description": text}
            ).description
            == text
        )

    def test_existing_trim_contracts_keep_internal_formatting(self):
        # Ticket creation and replies trim edges (pre-Phase-14 contract)
        # but never collapse or rewrite what remains.
        assert (
            TicketCreateIn.model_validate(
                {"subject": "  subject  ", "description": "  line one\nline two  "}
            ).description
            == "line one\nline two"
        )
        reply = TicketReplyIn.model_validate(
            {
                "client_message_id": _client_id(),
                "in_reply_to_message_id": _client_id(),
                "content": "  line one\nline two  ",
            }
        )
        assert reply.content == "line one\nline two"

        # Administrator message bodies trim ASCII edges only.
        message = AdminTicketMessageIn.model_validate(
            {
                "expected_state": "a" * 64,
                "client_request_id": _client_id(),
                "visibility": "customer",
                "content": "  line one\nline two  ",
            }
        )
        assert message.content == "line one\nline two"

    def test_decision_reason_keeps_its_existing_whitespace_contract(self):
        # Form feed and vertical tab are treated as whitespace and
        # collapsed by the pre-existing receipt contract, not by 14.2.
        reason = EscalationRejectIn.model_validate(
            _reason_body("  why\n\nrejected\x0bplease  ")
        ).reason
        assert reason == "why rejected please"

    def test_vertical_tab_is_still_rejected_outside_the_reason_contract(self):
        with pytest.raises(ValidationError):
            RagQueryIn.model_validate({"query": "a\x0bb"})
        with pytest.raises(ValidationError):
            TicketCreateIn.model_validate({"subject": "a\x0bb"})


class TestIdempotencyIsUnchanged:
    def test_creation_fingerprint_is_identical_after_admission(self):
        subject = "Émoji 👨‍👩‍👧 subject"
        description = "Line one\nLine two — 日本語 🙂"
        order_id = uuid.uuid4()

        before = creation_fingerprint(subject, description, order_id)
        after = creation_fingerprint(
            validate_ticket_text(subject), validate_ticket_text(description), order_id
        )

        assert before == after

    def test_chat_idempotency_key_and_message_are_not_rewritten(self):
        client_message_id = uuid.uuid4()
        message = "  Keep\r\nspacing\tand e\u0301  "
        payload = ChatMessageIn.model_validate(
            {"client_message_id": str(client_message_id), "message": message}
        )

        assert payload.client_message_id == client_message_id
        assert payload.message == message

    def test_newly_rejected_text_fails_before_a_fingerprint_exists(self):
        # Rejection happens in the request schema, so no fingerprint is
        # computed and no replay comparison is attempted.
        with pytest.raises(ValidationError):
            TicketCreateIn.model_validate(
                {
                    "subject": "subject",
                    "description": "bad\x07text",
                    "client_request_id": _client_id(),
                }
            )
