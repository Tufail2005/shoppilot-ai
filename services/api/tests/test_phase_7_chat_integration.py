"""Phase 7 chat HTTP integration on the disposable stack.

Auth role lookup, the restricted pool, PostgreSQL and pgvector are real.
The query embedding is deterministic and the corpus is empty, so the
canonical insufficient-evidence answer is produced without a model call.
"""

import asyncio
import json
import os
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.auth import get_current_user
from app.main import app
from app.services import chat as chat_service
from app.services import rag as rag_service
from app.services.generation import INSUFFICIENT_EVIDENCE_MESSAGE
from tests.conftest import (
    ADMIN_DATABASE_URL,
    TEST_USERS,
    _override_get_current_user,
    assert_empty_rag_corpus,
)


pytestmark = pytest.mark.isolated_rag_corpus

ADMIN_DATABASE_URL = os.environ["ADMIN_DATABASE_URL"]

_VECTOR = [1.0] + [0.0] * 767

_CREATED: list[uuid.UUID] = []


class _StubEmbedding:
    def embed_documents(self, texts, **kwargs):
        return [list(_VECTOR) for _ in texts]

    def embed_query(self, texts, **kwargs):
        return [list(_VECTOR) for _ in texts]


class _NoGeneration:
    def classify_intent(self, *args, **kwargs):
        return '{"intent":"knowledge"}'

    def plan_request(self, *args, **kwargs):
        return '{"intent":"knowledge","operation":"rag_query","entity":{"type":"none","selector":"none"},"parameters":{}}'

    def generate(self, *args, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("generation must not be called on an empty corpus")


@pytest.fixture(autouse=True)
def chat_environment():
    # The deterministic query vector matches every stored chunk, so this
    # module needs the empty-corpus precondition to reach the canonical
    # insufficient-evidence answer without a generation call.
    assert_empty_rag_corpus()

    app.dependency_overrides[rag_service.get_query_embedding_provider] = (
        lambda: _StubEmbedding()
    )
    app.dependency_overrides[rag_service.get_generation_provider] = (
        lambda: _NoGeneration()
    )

    yield

    app.dependency_overrides.pop(
        rag_service.get_query_embedding_provider, None
    )
    app.dependency_overrides.pop(rag_service.get_generation_provider, None)

    if _CREATED:
        with psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5) as conn:
            conn.execute(
                "DELETE FROM public.conversations WHERE id = ANY(%s::uuid[])",
                (list(_CREATED),),
            )
            conn.commit()
        _CREATED.clear()


def _parse_sse(text: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []

    for block in text.split("\n\n"):
        if not block.strip():
            continue

        name = None
        data_lines: list[str] = []

        for line in block.split("\n"):
            if line.startswith("event: "):
                name = line[len("event: "):]
            elif line.startswith("data: "):
                data_lines.append(line[len("data: "):])

        if name is not None:
            events.append((name, json.loads("\n".join(data_lines))))

    return events


def _send(
    client: TestClient,
    conversation_id: uuid.UUID,
    *,
    client_message_id: uuid.UUID | None = None,
    message: str = "How long do returns take?",
):
    return client.post(
        f"/conversations/{conversation_id}/messages",
        json={
            "client_message_id": str(client_message_id or uuid.uuid4()),
            "message": message,
        },
    )


def _create_exchange(
    client: TestClient,
    *,
    message: str = "How long do returns take?",
) -> tuple[uuid.UUID, dict, dict]:
    conversation_id = uuid.uuid4()
    _CREATED.append(conversation_id)

    response = _send(client, conversation_id, message=message)
    assert response.status_code == 200, response.text

    events = _parse_sse(response.text)
    payloads = dict(events)
    return conversation_id, payloads["user_message"], payloads["assistant_message"]


def test_first_send_creates_conversation_and_committed_history(customer_client):
    conversation_id = uuid.uuid4()
    _CREATED.append(conversation_id)

    response = _send(
        customer_client,
        conversation_id,
        client_message_id=uuid.uuid4(),
        message="Where is my order?",
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache, no-transform"

    events = _parse_sse(response.text)
    assert [name for name, _ in events] == [
        "conversation",
        "user_message",
        "status",
        "assistant_message",
        "done",
    ]

    payloads = dict(events)
    conversation = payloads["conversation"]
    user_message = payloads["user_message"]
    assistant_message = payloads["assistant_message"]
    assert conversation["id"] == str(conversation_id)
    assert conversation["title"] == "Where is my order?"

    assert user_message["role"] == "user"
    assert user_message["reply_to_message_id"] is None
    assert user_message["citations"] == []

    assert assistant_message["role"] == "assistant"
    assert assistant_message["content"] == INSUFFICIENT_EVIDENCE_MESSAGE
    assert assistant_message["citations"] == []
    assert assistant_message["reply_to_message_id"] == user_message["id"]
    assert assistant_message["feedback_rating"] is None

    done = dict(events)["done"]
    assert done["conversation_id"] == str(conversation_id)
    assert done["user_message_id"] == user_message["id"]
    assert done["assistant_message_id"] == assistant_message["id"]

    history = customer_client.get(
        f"/conversations/{conversation_id}/messages"
    )
    assert history.status_code == 200
    body = history.json()
    assert body["total"] == 2
    assert body["offset"] == 0
    assert [item["role"] for item in body["items"]] == ["user", "assistant"]
    assert body["items"][1]["reply_to_message_id"] == user_message["id"]

    single = customer_client.get(f"/conversations/{conversation_id}")
    assert single.status_code == 200
    assert single.json()["id"] == str(conversation_id)

    listed = customer_client.get("/conversations")
    assert listed.status_code == 200
    assert str(conversation_id) in {
        item["id"] for item in listed.json()["items"]
    }


def test_pre_stream_denials_record_one_outcome(client, customer_client, monkeypatch):
    outcomes = []

    def record_counter(series, labels):
        if series == "chat_requests_total":
            outcomes.append(labels["outcome"])

    monkeypatch.setattr(chat_service._metrics, "record_counter", record_counter)
    response = customer_client.post(f"/conversations/{uuid.uuid4()}/messages", json={})
    assert response.status_code == 422
    monkeypatch.delitem(app.dependency_overrides, get_current_user)
    assert _send(client, uuid.uuid4()).status_code == 401
    assert outcomes == ["failed", "failed"]


def test_replay_reuses_committed_messages_and_preserves_feedback(customer_client):
    conversation_id = uuid.uuid4()
    _CREATED.append(conversation_id)
    client_message_id = uuid.uuid4()

    first = _send(
        customer_client,
        conversation_id,
        client_message_id=client_message_id,
        message="How long do returns take?",
    )
    assert first.status_code == 200
    first_events = dict(_parse_sse(first.text))

    rated = customer_client.post(
        f"/messages/{first_events['assistant_message']['id']}/feedback",
        json={"rating": -1},
    )
    assert rated.status_code == 200

    replay = _send(
        customer_client,
        conversation_id,
        client_message_id=client_message_id,
        message="How long do returns take?",
    )
    assert replay.status_code == 200

    events = _parse_sse(replay.text)
    assert [name for name, _ in events] == [
        "conversation",
        "user_message",
        "assistant_message",
        "done",
    ]
    payloads = dict(events)
    assert payloads["user_message"]["id"] == first_events["user_message"]["id"]
    assert (
        payloads["assistant_message"]["id"]
        == first_events["assistant_message"]["id"]
    )
    # Replay must report the real stored rating, never a hardcoded null.
    assert payloads["assistant_message"]["feedback_rating"] == -1

    history = customer_client.get(
        f"/conversations/{conversation_id}/messages"
    ).json()
    assert history["total"] == 2


def test_same_key_with_different_content_is_a_sanitized_conflict(customer_client):
    conversation_id = uuid.uuid4()
    _CREATED.append(conversation_id)
    client_message_id = uuid.uuid4()

    first = _send(
        customer_client,
        conversation_id,
        client_message_id=client_message_id,
        message="first content",
    )
    assert first.status_code == 200

    conflict = _send(
        customer_client,
        conversation_id,
        client_message_id=client_message_id,
        message="different secret content",
    )
    assert conflict.status_code == 409
    assert conflict.json()["detail"] == chat_service.DETAIL_MESSAGE_CONFLICT
    assert "different secret content" not in conflict.text

    history = customer_client.get(
        f"/conversations/{conversation_id}/messages"
    ).json()
    assert history["total"] == 2


def test_in_flight_duplicate_is_rejected_and_released(customer_client):
    conversation_id = uuid.uuid4()
    _CREATED.append(conversation_id)
    holder = uuid.uuid4()

    async def acquire():
        return await chat_service.get_chat_admission().acquire(
            conversation_id, holder
        )

    lease = asyncio.run(acquire())

    try:
        busy = _send(customer_client, conversation_id)
        assert busy.status_code == 409
        assert busy.json()["detail"] == chat_service.DETAIL_CHAT_BUSY
    finally:
        asyncio.run(lease.release())

    # The rejected request left no conversation behind, and the slot is
    # usable again.
    assert customer_client.get(f"/conversations/{conversation_id}").status_code == 404

    accepted = _send(customer_client, conversation_id)
    assert accepted.status_code == 200


def test_ownership_and_role_are_enforced(customer_client):
    conversation_id, _, assistant_message = _create_exchange(customer_client)

    def as_user(key: str) -> TestClient:
        # The role fixtures share one client and one dependency override,
        # so a multi-identity test switches identity per request.
        app.dependency_overrides[get_current_user] = _override_get_current_user(
            TEST_USERS[key]
        )
        return customer_client

    carol = as_user("carol")
    assert carol.get(f"/conversations/{conversation_id}").status_code == 404
    assert (
        carol.get(f"/conversations/{conversation_id}/messages").status_code
        == 404
    )
    assert _send(carol, conversation_id).status_code == 404
    assert (
        carol.post(
            f"/messages/{assistant_message['id']}/feedback",
            json={"rating": 1},
        ).status_code
        == 404
    )

    # No administrator chat access.
    admin = as_user("admin")
    assert admin.get(f"/conversations/{conversation_id}").status_code == 403
    assert _send(admin, conversation_id).status_code == 403

    unknown = as_user("unknown")
    assert (
        unknown.get(f"/conversations/{conversation_id}").status_code
        == 403
    )

    # Carol's list never includes the customer's conversation.
    listed = as_user("carol").get("/conversations")
    assert listed.status_code == 200
    assert str(conversation_id) not in {
        item["id"] for item in listed.json()["items"]
    }


def test_feedback_rules(customer_client):
    conversation_id, user_message, assistant_message = _create_exchange(
        customer_client
    )

    assistant_id = assistant_message["id"]

    assert customer_client.post(
        f"/messages/{assistant_id}/feedback", json={"rating": 1}
    ).json() == {"message_id": assistant_id, "rating": 1}

    # Identical repeat is idempotent.
    assert customer_client.post(
        f"/messages/{assistant_id}/feedback", json={"rating": 1}
    ).json() == {"message_id": assistant_id, "rating": 1}

    # A changed rating updates the single effective row.
    assert customer_client.post(
        f"/messages/{assistant_id}/feedback", json={"rating": -1}
    ).json() == {"message_id": assistant_id, "rating": -1}

    history = customer_client.get(
        f"/conversations/{conversation_id}/messages"
    ).json()
    assert history["items"][1]["feedback_rating"] == -1

    # User messages cannot be rated.
    assert customer_client.post(
        f"/messages/{user_message['id']}/feedback", json={"rating": 1}
    ).status_code == 422

    # Unknown and cross-customer messages are indistinguishable.
    assert customer_client.post(
        f"/messages/{uuid.uuid4()}/feedback", json={"rating": 1}
    ).status_code == 404

    for payload in (
        {"rating": 0},
        {"rating": 2},
        {"rating": True},
        {"rating": "1"},
        {"rating": 1.0},
        {"rating": 1, "message_id": assistant_id},
    ):
        response = customer_client.post(
            f"/messages/{assistant_id}/feedback", json=payload
        )
        assert response.status_code == 422
        assert "invalid_chat_request" in response.text


def test_history_pagination_is_deterministic(customer_client):
    conversation_id = uuid.uuid4()
    _CREATED.append(conversation_id)

    for index in range(2):
        response = _send(
            customer_client,
            conversation_id,
            message=f"question {index}",
        )
        assert response.status_code == 200

    all_items = customer_client.get(
        f"/conversations/{conversation_id}/messages", params={"limit": 100}
    ).json()
    assert all_items["total"] == 4
    assert [item["role"] for item in all_items["items"]] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]

    newest = customer_client.get(
        f"/conversations/{conversation_id}/messages",
        params={"limit": 2, "offset": 0},
    ).json()
    older = customer_client.get(
        f"/conversations/{conversation_id}/messages",
        params={"limit": 2, "offset": 2},
    ).json()

    assert newest["total"] == older["total"] == 4
    newest_ids = [item["id"] for item in newest["items"]]
    older_ids = [item["id"] for item in older["items"]]
    assert newest_ids == [
        item["id"] for item in all_items["items"][2:]
    ]
    assert older_ids == [
        item["id"] for item in all_items["items"][:2]
    ]
    assert not set(newest_ids) & set(older_ids)


def test_validation_is_sanitized(customer_client):
    conversation_id = uuid.uuid4()
    _CREATED.append(conversation_id)

    def assert_sanitized(response, secret: str):
        assert response.status_code == 422
        assert "invalid_chat_request" in response.text
        assert secret not in response.text

    assert_sanitized(
        customer_client.post(
            "/conversations/not-a-uuid/messages",
            json={"client_message_id": str(uuid.uuid4()), "message": "x"},
        ),
        "not-a-uuid",
    )

    assert_sanitized(
        _send(customer_client, conversation_id, message="   "),
        "   ",
    )

    assert_sanitized(
        _send(customer_client, conversation_id, message="a" * 3201),
        "a" * 100,
    )

    assert_sanitized(
        customer_client.post(
            f"/conversations/{conversation_id}/messages",
            json={
                "client_message_id": str(uuid.uuid4()),
                "message": "hello",
                "user_id": str(uuid.uuid4()),
            },
        ),
        "user_id",
    )

    assert_sanitized(
        customer_client.post(
            f"/conversations/{conversation_id}/messages",
            json={"client_message_id": "bad", "message": "hello"},
        ),
        "bad",
    )

    assert_sanitized(
        customer_client.get("/conversations/not-a-uuid/messages"),
        "not-a-uuid",
    )
