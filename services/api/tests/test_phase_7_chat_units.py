"""Phase 7 offline unit tests: contracts, SSE framing, admission.

No database and no network. The orchestration itself is covered by the
disposable-stack integration tests.
"""

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.testclient import TestClient
from psycopg import OperationalError
from pydantic import ValidationError
from starlette.requests import ClientDisconnect

from app.core.observability import DURATION_BUCKET_BOUNDARIES
from app.routers.chat import ChatRoute, ChatStreamResponse
from app.schemas.chat import (
    ChatIn,
    ChatMessageIn,
    FeedbackIn,
    MessageOut,
    parse_citations,
)
from app.services import chat as chat_service


def _uuid() -> str:
    return str(uuid.uuid4())


class TestChatMessageContract:
    def test_accepts_valid_uuids(self):
        payload = ChatMessageIn(
            client_message_id=_uuid(), message="How long do returns take?"
        )

        assert isinstance(payload.client_message_id, uuid.UUID)

    def test_rejects_invalid_uuid(self):
        with pytest.raises(ValidationError):
            ChatMessageIn(client_message_id="not-a-uuid", message="hello")

    @pytest.mark.parametrize(
        "extra",
        [
            {"conversation_id": _uuid()},
            {"user_id": _uuid()},
            {"role": "assistant"},
            {"citations": []},
            {"content": "forged"},
        ],
    )
    def test_rejects_unknown_or_authorization_fields(self, extra):
        with pytest.raises(ValidationError):
            ChatMessageIn(
                client_message_id=_uuid(), message="hello", **extra
            )

    @pytest.mark.parametrize("message", ["", "   ", "\n\t "])
    def test_rejects_blank_messages(self, message):
        with pytest.raises(ValidationError):
            ChatMessageIn(client_message_id=_uuid(), message=message)

    def test_rejects_more_than_3200_utf8_bytes(self):
        with pytest.raises(ValidationError):
            ChatMessageIn(
                client_message_id=_uuid(), message="a" * 3201
            )

    def test_rejects_multibyte_content_over_the_byte_limit(self):
        # 1601 characters, 3202 UTF-8 bytes.
        with pytest.raises(ValidationError):
            ChatMessageIn(client_message_id=_uuid(), message="é" * 1601)

    def test_accepts_exactly_3200_utf8_bytes(self):
        payload = ChatMessageIn(
            client_message_id=_uuid(), message="a" * 3200
        )

        assert len(payload.message.encode("utf-8")) == 3200

    @pytest.mark.parametrize("char", ["\x00", "\x07", "\x1b", "\x7f", "\ud800"])
    def test_rejects_control_and_surrogate_characters(self, char):
        with pytest.raises(ValidationError):
            ChatMessageIn(
                client_message_id=_uuid(), message=f"before{char}after"
            )

    def test_tab_newline_and_text_are_kept_verbatim(self):
        # Phase 14.2 rejects; it never rewrites stored customer text.
        message = "  ¿Dónde está mi pedido?\nLine two\tEnd 😀  "

        payload = ChatMessageIn(client_message_id=_uuid(), message=message)

        assert payload.message == message


class TestFeedbackContract:
    @pytest.mark.parametrize("rating", [-1, 1])
    def test_accepts_the_two_documented_ratings(self, rating):
        assert FeedbackIn(rating=rating).rating == rating

    @pytest.mark.parametrize("rating", [0, 2, -2, True, False, "1", 1.0, None])
    def test_rejects_everything_else(self, rating):
        with pytest.raises(ValidationError):
            FeedbackIn(rating=rating)

    def test_rejects_extra_fields(self):
        with pytest.raises(ValidationError):
            FeedbackIn(rating=1, message_id=_uuid())


class TestCitationSnapshot:
    def test_none_and_empty_are_empty(self):
        assert parse_citations(None) == []
        assert parse_citations([]) == []

    def test_valid_snapshot_is_validated(self):
        document_id = uuid.uuid4()
        chunk_id = uuid.uuid4()

        parsed = parse_citations(
            [
                {
                    "number": 1,
                    "chunk_id": str(chunk_id),
                    "document_id": str(document_id),
                    "document_title": "Returns",
                    "chunk_index": 0,
                }
            ]
        )

        assert len(parsed) == 1
        assert parsed[0].chunk_id == chunk_id
        assert parsed[0].document_id == document_id

    @pytest.mark.parametrize(
        "value",
        [
            "{not json",
            "null",
            [{"number": 1}],
            [{"number": "one", "chunk_id": "x"}],
            {"number": 1},
            42,
        ],
    )
    def test_corrupt_metadata_never_fabricates_a_citation(self, value):
        assert parse_citations(value) == []


class TestMessagePayload:
    def test_serializes_a_stored_message(self):
        message_id = uuid.uuid4()
        conversation_id = uuid.uuid4()
        user_message_id = uuid.uuid4()
        created_at = datetime(2026, 11, 28, tzinfo=timezone.utc)

        payload = chat_service.message_payload(
            {
                "id": message_id,
                "conversation_id": conversation_id,
                "role": "assistant",
                "content": "Returns take 30 days. [1]",
                "citations": [
                    {
                        "number": 1,
                        "chunk_id": str(uuid.uuid4()),
                        "document_id": str(uuid.uuid4()),
                        "document_title": "Returns",
                        "chunk_index": 2,
                    }
                ],
                "created_at": created_at,
                "feedback_rating": -1,
                "client_message_id": None,
                "reply_to_message_id": user_message_id,
            }
        )

        assert payload["id"] == str(message_id)
        assert payload["role"] == "assistant"
        assert payload["feedback_rating"] == -1
        assert payload["reply_to_message_id"] == str(user_message_id)
        assert payload["client_message_id"] is None
        assert payload["created_at"].startswith("2026-11-28")
        assert len(payload["citations"]) == 1

    def test_rejects_an_unknown_role_instead_of_serializing_it(self):
        with pytest.raises(ValidationError):
            MessageOut(
                id=uuid.uuid4(),
                role="system",
                content="x",
                citations=[],
                created_at=datetime.now(timezone.utc),
                feedback_rating=None,
                client_message_id=None,
                reply_to_message_id=None,
            )


class TestSseFraming:
    def test_event_framing_is_utf8_and_double_newline_terminated(self):
        frame = chat_service.sse_event(
            "assistant_message", {"content": "héllo"}
        )

        assert isinstance(frame, bytes)
        text = frame.decode("utf-8")
        assert text == 'event: assistant_message\ndata: {"content":"héllo"}\n\n'

    def test_payload_is_compact_json(self):
        frame = chat_service.sse_event("status", {"stage": "generating"})
        data = frame.decode("utf-8").split("data: ", 1)[1].rstrip("\n")

        assert json.loads(data) == {"stage": "generating"}
        assert ", " not in data


class TestDeriveTitle:
    def test_normalizes_whitespace(self):
        assert chat_service.derive_title("  How   long\ndo returns take? ") == (
            "How long do returns take?"
        )

    def test_truncates_without_exceeding_the_limit(self):
        title = chat_service.derive_title("a" * 100)

        assert len(title) == chat_service.TITLE_MAX_LENGTH
        assert title.endswith("...")


class _Recorder:
    def __init__(self):
        self.counters = []
        self.durations = []

    def record_counter(self, series, labels, delta=1):
        self.counters.append((series, dict(labels), delta))

    def record_duration(self, series, labels, seconds):
        self.durations.append((series, dict(labels), seconds))


class TestChatObservation:
    def test_unexpected_pre_stream_failure_is_sanitized(self, caplog):
        router = APIRouter(route_class=ChatRoute)

        @router.post("/messages")
        async def send():
            raise ValueError("private fixture text")

        app = FastAPI()
        app.include_router(router)
        with TestClient(app) as client:
            response = client.post("/messages")

        assert response.status_code == 500
        assert response.json() == {"detail": "An internal error occurred."}
        assert "chat_pre_stream" in caplog.text
        assert "private fixture text" not in caplog.text

    @pytest.mark.parametrize("failure", ["http.response.start", "http.response.body"])
    def test_asgi_delivery_failure_closes_stream_and_releases_admission(
        self, failure, monkeypatch
    ):
        recorder = _Recorder()
        monkeypatch.setattr(chat_service, "_metrics", recorder)

        async def scenario():
            registry = chat_service.ChatAdmissionRegistry()
            lease = await registry.acquire(uuid.uuid4(), uuid.uuid4())
            closed = False

            async def stream():
                nonlocal closed
                try:
                    yield b"event: status\n\n"
                finally:
                    closed = True

            async def receive():
                raise AssertionError("ASGI 2.4 detects delivery failure on send")

            async def send(message):
                if message["type"] == failure:
                    raise OSError()

            response = ChatStreamResponse(stream(), lease, chat_service.ChatObservation())
            with pytest.raises(ClientDisconnect):
                await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
            assert closed is (failure == "http.response.body")
            assert registry.active_count == 0

        asyncio.run(scenario())
        assert recorder.counters == [
            ("chat_requests_total", {"outcome": "delivery_failed"}, 1)
        ]

    def test_exactly_one_terminal_observation(self, monkeypatch):
        recorder = _Recorder()
        monkeypatch.setattr(chat_service, "_metrics", recorder)

        observation = chat_service.ChatObservation()
        observation.finish("succeeded")
        observation.finish("failed")

        assert [entry[0] for entry in recorder.counters] == [
            "chat_requests_total"
        ]
        assert recorder.counters[0][1] == {"outcome": "succeeded"}
        assert [entry[0] for entry in recorder.durations] == [
            "chat_request_seconds"
        ]

    def test_metric_failures_never_escape(self, monkeypatch):
        class Broken:
            def record_counter(self, *args, **kwargs):
                raise RuntimeError("boom")

            def record_duration(self, *args, **kwargs):
                raise RuntimeError("boom")

        monkeypatch.setattr(chat_service, "_metrics", Broken())

        chat_service.ChatObservation().finish("succeeded")


class TestAdmissionRegistry:
    @pytest.mark.parametrize("reconcile", [True, False])
    def test_connection_failure_keeps_admission_during_reconciliation(
        self, reconcile, monkeypatch
    ):
        async def scenario():
            registry = chat_service.ChatAdmissionRegistry()
            payload = ChatIn(
                conversation_id=uuid.uuid4(), client_message_id=uuid.uuid4(), message="Hello"
            )
            user_id = uuid.uuid4()
            conversation = {"id": payload.conversation_id}
            message = {"id": _uuid(), "content": payload.message}

            @asynccontextmanager
            async def transaction():
                yield
                raise OperationalError("ambiguous commit")

            @asynccontextmanager
            async def cursor():
                yield object()

            @asynccontextmanager
            async def connection():
                yield SimpleNamespace(transaction=transaction, cursor=cursor)

            async def recover(*args, **kwargs):
                with pytest.raises(chat_service.ChatBusy):
                    await registry.acquire(payload.conversation_id, uuid.uuid4())
                return (conversation, message, None, None) if reconcile else None

            conversations = chat_service.conversations_repository
            messages = chat_service.messages_repository
            monkeypatch.setattr(conversations, "create_if_absent", AsyncMock())
            monkeypatch.setattr(conversations, "get_conversation", AsyncMock(return_value=conversation))
            monkeypatch.setattr(chat_service, "build_customer_request_context", AsyncMock())
            monkeypatch.setattr(chat_service.durable_admission, "admit", AsyncMock())
            monkeypatch.setattr(chat_service.durable_admission, "acquire", AsyncMock(return_value=_uuid()))
            monkeypatch.setattr(chat_service.durable_admission, "release", AsyncMock())
            monkeypatch.setattr(messages, "get_by_client_message_id", AsyncMock(return_value=None))
            monkeypatch.setattr(messages, "insert_user_message", AsyncMock(return_value=message))
            monkeypatch.setattr(conversations, "touch", AsyncMock(return_value=1))
            monkeypatch.setattr(chat_service, "_reconcile_user_message", recover)
            prepare = chat_service.prepare_chat(
                SimpleNamespace(connection=connection),
                user_id=user_id,
                payload=payload,
                admission=registry,
                observation=chat_service.ChatObservation(),
            )
            if reconcile:
                prepared = await prepare
                assert prepared.user_message == message
                await prepared.lease.release()
            else:
                with pytest.raises(HTTPException) as error:
                    await prepare
                assert error.value.status_code == 503
            assert registry.active_count == 0

        asyncio.run(scenario())

    def test_one_active_send_per_conversation(self):
        async def scenario():
            registry = chat_service.ChatAdmissionRegistry()
            conversation_id = uuid.uuid4()
            first = uuid.uuid4()

            lease = await registry.acquire(conversation_id, first)
            assert registry.active_count == 1

            with pytest.raises(chat_service.ChatBusy):
                await registry.acquire(conversation_id, uuid.uuid4())

            await lease.release()
            assert registry.active_count == 0

            second = await registry.acquire(conversation_id, uuid.uuid4())
            await second.release()

        asyncio.run(scenario())

    def test_release_is_idempotent_and_never_clears_a_newer_lease(self):
        async def scenario():
            registry = chat_service.ChatAdmissionRegistry()
            conversation_id = uuid.uuid4()
            first = uuid.uuid4()

            lease = await registry.acquire(conversation_id, first)
            await lease.release()
            await lease.release()

            newer = uuid.uuid4()
            newer_lease = await registry.acquire(conversation_id, newer)

            # A stale release for the previous request must not drop the
            # newer owner's slot.
            await registry.release(conversation_id, first)
            assert registry.active_count == 1

            await newer_lease.release()

        asyncio.run(scenario())

    def test_capacity_is_bounded(self):
        async def scenario():
            registry = chat_service.ChatAdmissionRegistry(max_active=1)
            first = await registry.acquire(uuid.uuid4(), uuid.uuid4())

            with pytest.raises(chat_service.ChatCapacity):
                await registry.acquire(uuid.uuid4(), uuid.uuid4())

            await first.release()

        asyncio.run(scenario())

    def test_different_conversations_are_independent(self):
        async def scenario():
            registry = chat_service.ChatAdmissionRegistry()
            one = await registry.acquire(uuid.uuid4(), uuid.uuid4())
            two = await registry.acquire(uuid.uuid4(), uuid.uuid4())

            assert registry.active_count == 2

            await one.release()
            await two.release()

        asyncio.run(scenario())


def test_duration_boundaries_are_finite_and_sorted():
    # The chat duration series reuses the registry's boundaries; this
    # guards against a future edit that makes the shared list invalid.
    assert list(DURATION_BUCKET_BOUNDARIES) == sorted(
        DURATION_BUCKET_BOUNDARIES
    )
    assert all(
        boundary > 0 and boundary < float("inf")
        for boundary in DURATION_BUCKET_BOUNDARIES
    )
