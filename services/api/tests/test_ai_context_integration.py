"""Phase 6.9.4 integration tests: trusted AI context construction.

Uses the real local Supabase database through the restricted
``shoppilot_api`` role (the same role the application uses). Fixtures
are created explicitly per module — temporary auth users, their
trigger-created profiles and their tickets — so no test depends on
seeded ticket ids. Everything is removed in teardown.

Read-only with respect to the application: the builder only performs
``SELECT``s, and no AI tool, worker or audit writer exists.
"""

import asyncio
import os
import uuid

import psycopg
import pytest

from app.db import create_pool
from app.services import ai_context
from tests.conftest import ADMIN_DATABASE_URL
from tests.security_support import (
    create_user,
    delete_user,
    require_stack,
)


def _insert_ticket(customer_id: str) -> uuid.UUID:
    with psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=10) as conn:
        row = conn.execute(
            """
            INSERT INTO public.tickets (customer_id, subject)
            VALUES (%s, %s)
            RETURNING id
            """,
            (customer_id, f"AI context IT {uuid.uuid4()}"),
        ).fetchone()

    if row is None:
        raise RuntimeError("ticket fixture insert returned no row")

    return row[0]


@pytest.fixture(scope="module")
def actors():
    require_stack()

    owner = create_user()
    other = create_user()
    admin = create_user(role="admin")

    owner_ticket = _insert_ticket(owner.id)
    other_ticket = _insert_ticket(other.id)

    try:
        yield {
            "owner": owner,
            "other": other,
            "admin": admin,
            "owner_ticket": owner_ticket,
            "other_ticket": other_ticket,
        }
    finally:
        for user in (owner, other, admin):
            delete_user(user)


def _build(
    *,
    user_id: uuid.UUID,
    ticket_id: uuid.UUID | None = None,
    correlation_id: str | None = "it-correlation",
):
    async def scenario():
        pool = create_pool()
        await pool.open()
        await pool.wait()

        try:
            async with pool.connection() as conn:
                async with conn.cursor() as cursor:
                    return await ai_context.build_customer_request_context(
                        cursor,
                        user_id=user_id,
                        ticket_id=ticket_id,
                        correlation_id=correlation_id,
                    )
        finally:
            await pool.close()

    return asyncio.run(scenario())


class TestTrustedConstruction:
    def test_own_ticket_produces_scoped_context(self, actors):
        owner_id = uuid.UUID(actors["owner"].id)

        context = _build(
            user_id=owner_id,
            ticket_id=actors["owner_ticket"],
        )

        assert context.customer_id == owner_id
        assert context.ticket_id == actors["owner_ticket"]
        assert context.conversation_id is None
        assert context.mode is ai_context.AIExecutionMode.CUSTOMER_REQUEST
        assert context.actor_type == "ai"
        assert context.correlation_id == "it-correlation"

        for capability in ai_context._MODE_CAPABILITIES[
            ai_context.AIExecutionMode.CUSTOMER_REQUEST
        ]:
            assert context.has_capability(capability)

        assert not context.has_capability(
            ai_context.AICapability.APPROVE_ESCALATION
        )

    def test_customer_without_ticket_gets_customer_scope(self, actors):
        owner_id = uuid.UUID(actors["owner"].id)

        context = _build(user_id=owner_id)

        assert context.customer_id == owner_id
        assert context.ticket_id is None
        assert context.has_capability(
            ai_context.AICapability.READ_PUBLIC_KNOWLEDGE
        )

    def test_other_customers_ticket_is_denied(self, actors):
        with pytest.raises(ai_context.AIContextError):
            _build(
                user_id=uuid.UUID(actors["owner"].id),
                ticket_id=actors["other_ticket"],
            )

    def test_nonexistent_ticket_is_denied(self, actors):
        with pytest.raises(ai_context.AIContextError):
            _build(
                user_id=uuid.UUID(actors["owner"].id),
                ticket_id=uuid.uuid4(),
            )

    def test_admin_identity_is_denied(self, actors):
        # The AI never acts with administrative identity.
        with pytest.raises(ai_context.AIContextError):
            _build(user_id=uuid.UUID(actors["admin"].id))

    def test_unknown_identity_is_denied(self, actors):
        with pytest.raises(ai_context.AIContextError):
            _build(user_id=uuid.uuid4())

    def test_missing_correlation_identifier_fails_closed(self, actors):
        # No ambient request id outside an HTTP request.
        with pytest.raises(ai_context.AIContextError):
            _build(
                user_id=uuid.UUID(actors["owner"].id),
                correlation_id=None,
            )


class TestDatabaseInvariants:
    def test_backend_uses_the_restricted_role(self):
        with psycopg.connect(
            os.environ["DATABASE_URL"], connect_timeout=10
        ) as conn:
            role = conn.execute("select current_user").fetchone()[0]

        assert role == "shoppilot_api"

    def test_ai_is_not_a_human_role(self):
        with psycopg.connect(
            ADMIN_DATABASE_URL, connect_timeout=10
        ) as conn:
            labels = conn.execute(
                """
                select e.enumlabel
                from pg_enum e
                join pg_type t on t.oid = e.enumtypid
                join pg_namespace n on n.oid = t.typnamespace
                where n.nspname = 'public' and t.typname = 'user_role'
                order by e.enumsortorder
                """
            ).fetchall()

        assert [row[0] for row in labels] == ["customer", "admin"]
        assert "ai" not in {row[0] for row in labels}

    def test_ai_actor_class_exists_without_a_human_profile(self):
        with psycopg.connect(
            ADMIN_DATABASE_URL, connect_timeout=10
        ) as conn:
            labels = conn.execute(
                """
                select e.enumlabel
                from pg_enum e
                join pg_type t on t.oid = e.enumtypid
                join pg_namespace n on n.oid = t.typnamespace
                where n.nspname = 'public' and t.typname = 'actor_type'
                order by e.enumsortorder
                """
            ).fetchall()

            nullable = conn.execute(
                """
                select is_nullable
                from information_schema.columns
                where table_schema = 'public'
                  and table_name = 'audit_logs'
                  and column_name = 'actor_id'
                """
            ).fetchone()

        assert "ai" in {row[0] for row in labels}
        assert nullable == ("YES",)
