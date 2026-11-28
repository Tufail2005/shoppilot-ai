"""Opt-in Phase 7 HTTP acceptance against local Uvicorn and Supabase.

Run from services/api with LIVE_API_ACCEPTANCE=1 and pytest on this file.
LIVE_API_BASE_URL defaults to http://127.0.0.1:8000. The local KB must
contain the public returns policy. Only test-created auth users are deleted;
their conversations, messages, and feedback cascade.
"""

import os
import time
import uuid
from urllib.parse import urlsplit

import httpx
import jwt
import pytest

from app.schemas.chat import MessageOut
from tests.rag_acceptance_matrix import QUESTION_MATRIX, matches_fact_groups, normalize
from tests.security_support import LOCAL_JWT_SECRET, create_user, delete_user
from tests.test_phase_7_chat_integration import _parse_sse


if os.environ.get("LIVE_API_ACCEPTANCE") != "1":
    pytest.skip(
        "Separate live HTTP acceptance run: set LIVE_API_ACCEPTANCE=1 against "
        "a running local API with a seeded public returns policy.",
        allow_module_level=True,
    )


@pytest.fixture(scope="module")
def api():
    base_url = os.environ.get("LIVE_API_BASE_URL", "http://127.0.0.1:8000")
    url = urlsplit(base_url)
    if url.scheme != "http" or url.hostname not in {"localhost", "127.0.0.1"}:
        pytest.fail("LIVE_API_BASE_URL must use local loopback HTTP.")
    with httpx.Client(base_url=base_url, timeout=120, trust_env=False) as client:
        assert client.get("/health").json() == {"status": "ok"}
        yield client


@pytest.fixture(scope="module")
def users(api):
    created = []
    try:
        for role in ("customer", "customer", "admin"):
            created.append(create_user(role=role))
        yield created
    finally:
        for user in created:
            delete_user(user)


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _complete(response, *, replay=False):
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache, no-transform"
    assert response.text.endswith("\n\n")
    events = _parse_sse(response.text)
    if events and events[-1][0] == "error":
        pytest.fail(f"Chat stream ended with error code: {events[-1][1].get('code')}")
    expected = ["conversation", "user_message", "assistant_message", "done"]
    if not replay:
        expected.insert(2, "status")
    assert [name for name, _ in events] == expected
    return dict(events)


@pytest.fixture(scope="module")
def exchange(api, users):
    conversation_id = str(uuid.uuid4())
    path = f"/conversations/{conversation_id}"
    headers = _auth(users[0].access_token)
    payload = {
        "client_message_id": str(uuid.uuid4()),
        "message": QUESTION_MATRIX[0].text,
    }
    events = _complete(api.post(f"{path}/messages", json=payload, headers=headers))
    return path, headers, payload, events


def test_verified_identity(api, users):
    customer, other_customer, admin = users
    for user, role in ((customer, "customer"), (other_customer, "customer"), (admin, "admin")):
        response = api.get("/me", headers=_auth(user.access_token))
        assert response.status_code == 200
        assert response.json() == {"id": user.id, "role": role}
        assert response.headers["cache-control"] == "no-store"


def test_invalid_and_expired_authentication(api, users):
    expired = jwt.encode(
        {"sub": users[0].id, "aud": "authenticated", "exp": int(time.time()) - 3600},
        LOCAL_JWT_SECRET,
        algorithm="HS256",
    )
    for path in ("/me", "/conversations"):
        for headers in ({}, _auth("not-a-jwt"), _auth(expired)):
            response = api.get(path, headers=headers)
            assert response.status_code == 401
            assert response.headers["www-authenticate"] == "Bearer"


def test_conversation_message_and_sse_flow(api, exchange):
    path, headers, payload, events = exchange
    conversation = events["conversation"]
    user = events["user_message"]
    assistant = events["assistant_message"]
    assert path == f"/conversations/{conversation['id']}"
    assert user["content"] == payload["message"]
    assert user["client_message_id"] == payload["client_message_id"]
    assert assistant["reply_to_message_id"] == user["id"]
    assert events["done"] == {
        "conversation_id": conversation["id"],
        "user_message_id": user["id"],
        "assistant_message_id": assistant["id"],
    }

    listed = api.get("/conversations", headers=headers)
    assert listed.status_code == 200
    detail = api.get(path, headers=headers)
    assert detail.status_code == 200
    assert detail.json()["id"] == conversation["id"]
    assert detail.json()["title"] == conversation["title"]
    assert detail.json() in listed.json()["items"]
    history = api.get(f"{path}/messages", headers=headers)
    assert history.status_code == 200
    assert history.json()["total"] == 2
    assert [MessageOut.model_validate(item) for item in history.json()["items"]] == [
        MessageOut.model_validate(user),
        MessageOut.model_validate(assistant),
    ]


def test_citation_persistence(api, exchange):
    path, headers, _, events = exchange
    reply = events["assistant_message"]
    assert matches_fact_groups(
        normalize(reply["content"]), QUESTION_MATRIX[0].customer.fact_groups
    )
    streamed = reply["citations"]
    assert {citation["document_title"] for citation in streamed} == {
        "ShopPilot_Public_Returns_Policy_Test"
    }
    response = api.get(f"{path}/messages", headers=headers)
    assert response.status_code == 200
    stored = response.json()["items"][1]
    assert stored["id"] == reply["id"]
    assert stored["citations"] == streamed


def test_feedback_and_idempotency(api, exchange):
    path, headers, payload, events = exchange
    assistant_id = events["assistant_message"]["id"]
    for rating in (1, 1, -1):
        response = api.post(f"/messages/{assistant_id}/feedback", json={"rating": rating}, headers=headers)
        assert response.status_code == 200
        assert response.json() == {"message_id": assistant_id, "rating": rating}

    replay = _complete(api.post(f"{path}/messages", json=payload, headers=headers), replay=True)
    assert replay["done"] == events["done"]
    assert replay["assistant_message"]["feedback_rating"] == -1
    conflict = api.post(f"{path}/messages", json={**payload, "message": "Different content"}, headers=headers)
    assert conflict.status_code == 409
    history = api.get(f"{path}/messages", headers=headers)
    assert history.status_code == 200
    assert history.json()["total"] == 2
    assert history.json()["items"][1]["feedback_rating"] == -1


def test_cross_customer_isolation_and_admin_rejection(api, users, exchange):
    path, _, payload, events = exchange
    assistant_id = events["assistant_message"]["id"]
    other = _auth(users[1].access_token)
    admin = _auth(users[2].access_token)
    listed = api.get("/conversations", headers=other)
    assert listed.status_code == 200
    assert listed.json()["items"] == []
    assert api.get("/conversations", headers=admin).status_code == 403
    for headers, status in ((other, 404), (admin, 403)):
        assert api.get(path, headers=headers).status_code == status
        assert api.get(f"{path}/messages", headers=headers).status_code == status
        assert api.post(f"{path}/messages", json=payload, headers=headers).status_code == status
        feedback = api.post(f"/messages/{assistant_id}/feedback", json={"rating": 1}, headers=headers)
        assert feedback.status_code == status
