"""Phase 7 identity endpoint: authenticated ``GET /me``.

Real GoTrue access tokens are verified by the app; only the profile
lookup and the JWT signature are exercised against the local stack.
"""

import time

import jwt
import psycopg
import pytest
from pydantic import SecretStr

from app.core import config
from tests.conftest import ADMIN_DATABASE_URL
from tests.security_support import (
    LOCAL_JWT_SECRET,
    LOCAL_SERVICE_ROLE_KEY,
    LOCAL_SUPABASE_URL,
    create_user,
    delete_user,
    require_stack,
)


@pytest.fixture(scope="module", autouse=True)
def _stack():
    require_stack()


@pytest.fixture(autouse=True)
def _real_local_auth(monkeypatch):
    monkeypatch.setattr(config.settings, "supabase_url", LOCAL_SUPABASE_URL)
    monkeypatch.setattr(
        config.settings,
        "supabase_service_role_key",
        SecretStr(LOCAL_SERVICE_ROLE_KEY),
    )


@pytest.fixture(scope="module")
def customer():
    user = create_user(role="customer")
    yield user
    delete_user(user)


@pytest.fixture(scope="module")
def admin_user():
    user = create_user(role="admin")
    yield user
    delete_user(user)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_me_rejects_missing_token(client):
    response = client.get("/me")

    assert response.status_code == 401
    assert response.headers.get("www-authenticate") == "Bearer"


def test_me_rejects_invalid_token(client):
    response = client.get("/me", headers=_auth("not-a-jwt"))

    assert response.status_code == 401


def test_me_rejects_expired_token(client, customer):
    now = int(time.time())
    token = jwt.encode(
        {
            "sub": customer.id,
            "aud": "authenticated",
            "role": "authenticated",
            "iat": now - 7200,
            "exp": now - 3600,
        },
        LOCAL_JWT_SECRET,
        algorithm="HS256",
    )

    response = client.get("/me", headers=_auth(token))

    assert response.status_code == 401


def test_me_returns_verified_customer_role(client, customer):
    response = client.get("/me", headers=_auth(customer.access_token))

    assert response.status_code == 200
    assert response.json() == {"id": customer.id, "role": "customer"}
    assert response.headers["cache-control"] == "no-store"
    assert "access_token" not in response.text
    assert "email" not in response.text


def test_me_returns_verified_admin_role(client, admin_user):
    response = client.get("/me", headers=_auth(admin_user.access_token))

    assert response.status_code == 200
    assert response.json() == {"id": admin_user.id, "role": "admin"}
    assert response.headers["cache-control"] == "no-store"


def test_me_rejects_verified_identity_without_profile(client):
    user = create_user(role="customer")

    try:
        with psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5) as conn:
            conn.execute(
                "DELETE FROM public.profiles WHERE id = %s",
                (user.id,),
            )
            conn.commit()

        response = client.get("/me", headers=_auth(user.access_token))

        assert response.status_code == 403
        assert response.json()["detail"] == "User profile not found"
    finally:
        delete_user(user)
