"""Phase 6.9.2a FastAPI authorization tests with real JWTs.

These tests deliberately do NOT override ``get_current_user``: every
request carries a real GoTrue access token that the app verifies
against the local Auth service, exactly like production. The app's
settings are pinned to the local stack for the duration of the module.
"""

import psycopg
import pytest
from pydantic import SecretStr

from app.core import config
from tests.conftest import ADMIN_DATABASE_URL
from tests.security_support import (
    LOCAL_SERVICE_ROLE_KEY,
    LOCAL_SUPABASE_URL,
    create_order,
    create_user,
    delete_user,
    require_stack,
    rest_client,
    service_headers,
    user_headers,
)

# Seeded rows owned by Carol (a different customer).
CAROL_ORDER_ID = "20000000-0000-0000-0000-000000000004"
CAROL_TICKET_ID = "30000000-0000-0000-0000-000000000003"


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
    order_id = create_order(user)
    yield user, order_id
    delete_user(user)


@pytest.fixture(scope="module")
def admin_user():
    user = create_user(role="admin")
    yield user
    delete_user(user)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_customer_teardown_removes_admin_audit_for_fixture_ticket(client, admin_user):
    user = create_user(role="customer")
    ticket_id = None
    try:
        created = client.post(
            "/tickets", headers=_auth(user.access_token), json={"subject": "Audit cleanup probe"}
        )
        assert created.status_code == 201
        ticket_id = created.json()["id"]
        updated = client.patch(
            f"/tickets/{ticket_id}",
            headers=_auth(admin_user.access_token),
            json={"status": "in_progress"},
        )
        assert updated.status_code == 200
    finally:
        delete_user(user)

    with psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5) as connection:
        # This also removes any fixture residue if the assertion regresses.
        remaining = connection.execute(
            "DELETE FROM public.audit_logs WHERE metadata->>'ticket_id' = %s RETURNING id",
            (ticket_id,),
        ).fetchall()
    assert remaining == []


# ---------------------------------------------------------------------------
# Token validation
# ---------------------------------------------------------------------------


def test_missing_token_is_401(client):
    assert client.get("/orders").status_code == 401


def test_garbage_token_is_401(client):
    assert client.get("/orders", headers=_auth("not-a-jwt")).status_code == 401


def test_non_bearer_scheme_is_401(client):
    response = client.get("/orders", headers={"Authorization": "Basic abc"})
    assert response.status_code == 401


# ---------------------------------------------------------------------------
# Ownership with a real JWT
# ---------------------------------------------------------------------------


def test_customer_reads_own_order_only(client, customer):
    user, order_id = customer

    own = client.get(f"/orders/{order_id}", headers=_auth(user.access_token))
    assert own.status_code == 200, own.text

    other = client.get(
        f"/orders/{CAROL_ORDER_ID}", headers=_auth(user.access_token)
    )
    assert other.status_code == 404


def test_customer_ticket_list_is_scoped(client, customer):
    user, _ = customer

    created = client.post(
        "/tickets",
        json={"subject": "JWT security probe"},
        headers=_auth(user.access_token),
    )
    assert created.status_code == 201, created.text
    ticket_id = created.json()["id"]

    own = client.get(f"/tickets/{ticket_id}", headers=_auth(user.access_token))
    assert own.status_code == 200, own.text

    other = client.get(
        f"/tickets/{CAROL_TICKET_ID}", headers=_auth(user.access_token)
    )
    assert other.status_code == 404

    listing = client.get("/tickets", headers=_auth(user.access_token))
    assert listing.status_code == 200
    assert all(
        item["customer_id"] == user.id for item in listing.json()["items"]
    )


def test_customer_cannot_patch_ticket(client, customer):
    user, _ = customer

    created = client.post(
        "/tickets",
        json={"subject": "Unable to update profile address"},
        headers=_auth(user.access_token),
    )
    assert created.status_code == 201, created.text

    response = client.patch(
        f"/tickets/{created.json()['id']}",
        json={"status": "closed"},
        headers=_auth(user.access_token),
    )
    assert response.status_code == 403


# ---------------------------------------------------------------------------
# Staff-only endpoints
# ---------------------------------------------------------------------------


def test_customer_cannot_access_admin_endpoints(client, customer):
    user, _ = customer

    metrics = client.get("/admin/metrics", headers=_auth(user.access_token))
    assert metrics.status_code == 403

    upload = client.post(
        "/admin/documents",
        headers=_auth(user.access_token),
        files={"file": ("probe.pdf", b"%PDF-1.4\n", "application/pdf")},
        data={"visibility": "public"},
    )
    assert upload.status_code == 403


def test_admin_can_access_admin_metrics(client, admin_user):
    response = client.get(
        "/admin/metrics", headers=_auth(admin_user.access_token)
    )
    assert response.status_code == 200, response.text


# ---------------------------------------------------------------------------
# Valid token without a profile
# ---------------------------------------------------------------------------


def test_valid_jwt_without_profile_is_403(client):
    user = create_user(role="customer")
    try:
        with rest_client() as http:
            deleted = http.delete(
                "/rest/v1/profiles",
                params={"id": f"eq.{user.id}"},
                headers=service_headers(),
            )
            deleted.raise_for_status()

        response = client.get("/orders", headers=_auth(user.access_token))
        assert response.status_code == 403
        assert response.json()["detail"] == "User profile not found"
    finally:
        delete_user(user)


# ---------------------------------------------------------------------------
# Escalation attempt end-to-end
# ---------------------------------------------------------------------------


def test_postgrest_escalation_does_not_grant_admin(client, customer):
    user, _ = customer

    with rest_client() as http:
        escalation = http.patch(
            "/rest/v1/profiles",
            params={"id": f"eq.{user.id}"},
            json={"role": "admin"},
            headers=user_headers(user.access_token),
        )
    assert escalation.status_code in (401, 403)

    metrics = client.get("/admin/metrics", headers=_auth(user.access_token))
    assert metrics.status_code == 403

