"""Shared helpers for the Phase 6.9.2a security regression tests.

These helpers talk to the real local Supabase stack only
(127.0.0.1:54321). They never contact a remote project.
"""

import uuid
from dataclasses import dataclass

import httpx
import psycopg
import pytest
from supabase import create_client

from tests.conftest import ADMIN_DATABASE_URL, LOCAL_SUPABASE_URL

# Standard documented Supabase CLI local demo keys (printed by
# `supabase status`). Local stack only.
LOCAL_ANON_KEY = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJpc3MiOiJzdXBhYmFzZS1kZW1vIiwicm9sZSI6ImFub24iLCJleHAiOjE5ODM4MTI5OTZ9."
    "CRXP1A7WOeoJeXxjNni43kdQwgnWNReilDMblYTn_I0"
)
LOCAL_SERVICE_ROLE_KEY = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJpc3MiOiJzdXBhYmFzZS1kZW1vIiwicm9sZSI6InNlcnZpY2Vfcm9sZSIs"
    "ImV4cCI6MTk4MzgxMjk5Nn0."
    "EGIM96RAZx35lJzdJsyH-qQwv8Hdp7fsn3W0YpN81IU"
)

TEMP_PASSWORD = "Sec-Probe-Password-123!"

# Standard local Supabase CLI JWT secret (development stack only).
LOCAL_JWT_SECRET = (
    "super-secret-jwt-token-with-at-least-32-characters-long"
)


@dataclass(frozen=True)
class TempUser:
    id: str
    email: str
    access_token: str


def require_stack() -> None:
    """Fail (never skip) when the local Auth/REST services are down."""

    try:
        rest = httpx.get(
            f"{LOCAL_SUPABASE_URL}/rest/v1/",
            headers={"apikey": LOCAL_ANON_KEY},
            timeout=10,
        )
        auth = httpx.get(f"{LOCAL_SUPABASE_URL}/auth/v1/health", timeout=10)
    except Exception as exc:  # noqa: BLE001 - surfaced as a hard failure
        pytest.fail(
            "Security tests require the local Supabase stack at "
            f"{LOCAL_SUPABASE_URL}: {exc}. Run `supabase start`; "
            "security tests must never skip."
        )

    if rest.status_code >= 500 or auth.status_code >= 500:
        pytest.fail(
            "Local Supabase Auth/REST is unhealthy: "
            f"rest={rest.status_code} auth={auth.status_code}"
        )


def service_headers() -> dict[str, str]:
    return {
        "apikey": LOCAL_SERVICE_ROLE_KEY,
        "Authorization": f"Bearer {LOCAL_SERVICE_ROLE_KEY}",
    }


def user_headers(access_token: str) -> dict[str, str]:
    return {
        "apikey": LOCAL_ANON_KEY,
        "Authorization": f"Bearer {access_token}",
    }


def rest_client() -> httpx.Client:
    return httpx.Client(base_url=LOCAL_SUPABASE_URL, timeout=15)


def _service_client():
    return create_client(LOCAL_SUPABASE_URL, LOCAL_SERVICE_ROLE_KEY)


def create_user(*, role: str = "customer", password: str = TEMP_PASSWORD) -> TempUser:
    admin = _service_client()
    email = f"sec_probe_{uuid.uuid4().hex}@example.com"
    created = admin.auth.admin.create_user(
        {
            "email": email,
            "password": password,
            "email_confirm": True,
        }
    )
    user_id = created.user.id

    if role != "customer":
        with rest_client() as http:
            response = http.patch(
                "/rest/v1/profiles",
                params={"id": f"eq.{user_id}"},
                json={"role": role},
                headers=service_headers(),
            )
            response.raise_for_status()

    anon = create_client(LOCAL_SUPABASE_URL, LOCAL_ANON_KEY)
    session = anon.auth.sign_in_with_password(
        {"email": email, "password": password}
    )
    return TempUser(
        id=user_id,
        email=email,
        access_token=session.session.access_token,
    )


def delete_user(user: TempUser) -> None:
    """Remove a temporary user's fixture records even if another actor updated them."""

    with psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5) as connection:
        connection.execute(
            """
            DELETE FROM public.audit_logs
            WHERE actor_id = %s
               OR (
                   resource = 'public.tickets'
                   AND metadata->>'ticket_id' IN (
                       SELECT id::text FROM public.tickets WHERE customer_id = %s
                   )
               )
            """,
            (user.id, user.id),
        )
        connection.execute("DELETE FROM public.tickets WHERE customer_id = %s", (user.id,))
        connection.execute("DELETE FROM public.orders WHERE customer_id = %s", (user.id,))

    _service_client().auth.admin.delete_user(user.id)


def create_order(user: TempUser, *, total: float = 10.0) -> str:
    with rest_client() as http:
        response = http.post(
            "/rest/v1/orders",
            json={"customer_id": user.id, "status": "pending", "total": total},
            headers={**service_headers(), "Prefer": "return=representation"},
        )
        response.raise_for_status()
        return response.json()[0]["id"]


def create_order_item(
    order_id: str,
    product_id: str,
    *,
    quantity: int = 1,
    price: str | float = "12.34",
) -> str:
    with rest_client() as http:
        response = http.post(
            "/rest/v1/order_items",
            json={
                "order_id": order_id,
                "product_id": product_id,
                "quantity": quantity,
                "price": price,
            },
            headers={**service_headers(), "Prefer": "return=representation"},
        )
        response.raise_for_status()
        return response.json()[0]["id"]


def create_product(*, name: str = "Security Probe") -> str:
    product_id = str(uuid.uuid4())
    with rest_client() as http:
        response = http.post(
            "/rest/v1/products",
            json={
                "id": product_id,
                "sku": f"SEC-{product_id}",
                "name": name,
                "price": 12.34,
                "stock": 7,
            },
            headers={**service_headers(), "Prefer": "return=representation"},
        )
        response.raise_for_status()
        return product_id


def delete_product(product_id: str) -> None:
    with rest_client() as http:
        http.delete(
            "/rest/v1/products",
            params={"id": f"eq.{product_id}"},
            headers=service_headers(),
        )
