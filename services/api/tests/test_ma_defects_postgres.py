"""Isolated PostgreSQL regression tests for MA-01 through MA-05."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
import json
from types import SimpleNamespace
from uuid import UUID, uuid4

from app.core.provider_concurrency import ProviderLimiters
from app.db import create_pool
from app.repositories import orders as orders_repo
from app.schemas import chat_tools as schema
from app.schemas.request_plan import RequestPlan
from app.services import chat_graph, chat_tools, plan_resolver
from app.services.ai_context import build_customer_request_context
from tests.test_phase_11_postgres import commerce
from tests.test_phase_9_memory import customers, database


def test_ma01_to_ma05_isolated_postgres(customers, commerce):
    owner, other = customers
    owner_id, other_id = UUID(str(owner.id)), UUID(str(other.id))
    _nonce, _product, _equal_price, newer, older, foreign, _ticket = commerce
    newer_id, older_id, foreign_id = UUID(str(newer)), UUID(str(older)), UUID(str(foreign))

    async def exercise():
        pool = create_pool()
        await pool.open()
        try:
            async with pool.connection() as conn, conn.cursor() as cursor:
                # Seed two distinct-date delivered/pending orders for owner (rolled back or isolated to this test DB)
                dec14_delivered = uuid4()
                oct17_delivered = uuid4()
                dec14_pending = uuid4()
                await cursor.execute(
                    """
                    INSERT INTO public.orders (id, customer_id, status, total, currency, created_at)
                    VALUES
                        (%s, %s, 'delivered', 99.90, 'INR', '2026-12-14T10:00:00Z'),
                        (%s, %s, 'delivered', 99.90, 'INR', '2026-10-17T10:00:00Z'),
                        (%s, %s, 'pending', 199.90, 'INR', '2026-12-14T11:00:00Z')
                    """,
                    (dec14_delivered, owner_id, oct17_delivered, owner_id, dec14_pending, owner_id),
                )

                ctx = await build_customer_request_context(
                    cursor, user_id=owner_id, correlation_id="test-ma-pg",
                )

                # MA-01: Selected order (older_id) different from latest (dec14_pending / newer_id)
                sel_res = await plan_resolver.validate_and_resolve(
                    cursor,
                    plan=RequestPlan.model_validate(
                        {"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "active"}}
                    ),
                    context=ctx,
                    resolution_context=plan_resolver.PlanResolutionContext(
                        question="What did I pay for this order?",
                        selected_order_id=older_id,
                    ),
                )
                assert sel_res.status == "resolved"
                assert sel_res.execution.resolved_entity_id == older_id

                # MA-01: Foreign selected order rejected (never substitutes latest)
                foreign_res = await plan_resolver.validate_and_resolve(
                    cursor,
                    plan=RequestPlan.model_validate(
                        {"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "latest"}}
                    ),
                    context=ctx,
                    resolution_context=plan_resolver.PlanResolutionContext(
                        question="What is its status?",
                        selected_order_unavailable=True,
                    ),
                )
                assert foreign_res.status == "resource_unavailable"

                # MA-02: Status + exact UTC date filtering (2026-12-14 delivered excludes 2026-10-17 & pending)
                filtered_rows = await orders_repo.list_customer_page(
                    cursor,
                    customer_id=owner_id,
                    status="delivered",
                    limit=10,
                    offset=0,
                    date_from="2026-12-14",
                    date_to="2026-12-14",
                )
                filtered_ids = {row["id"] for row in filtered_rows}
                assert dec14_delivered in filtered_ids
                assert oct17_delivered not in filtered_ids
                assert dec14_pending not in filtered_ids

                # MA-03: Filtered numbered list reference ("cancel the order 1." -> dec14_pending)
                ref_res = await plan_resolver.validate_and_resolve(
                    cursor,
                    plan=RequestPlan.model_validate(
                        {
                            "intent": "order",
                            "operation": "cancel_order",
                            "entity": {"type": "order", "selector": "reference", "position": 1},
                            "parameters": {},
                        }
                    ),
                    context=ctx,
                    resolution_context=plan_resolver.PlanResolutionContext(
                        question="cancel the order 1.",
                        previous_reference=("order_list", (dec14_pending, dec14_delivered)),
                        prior_reference_loaded=True,
                    ),
                    enabled_confirmation_operations=frozenset({"cancel_order"}),
                )
                assert ref_res.status == "prepare_confirmation"
                assert ref_res.execution.target_resource_id == dec14_pending

                # MA-03: "that delivered order" resolves uniquely from the filtered list
                deliv_ref = await plan_resolver.validate_and_resolve(
                    cursor,
                    plan=RequestPlan.model_validate(
                        {"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "reference"}}
                    ),
                    context=ctx,
                    resolution_context=plan_resolver.PlanResolutionContext(
                        question="check that delivered order",
                        previous_reference=("order_list", (dec14_pending, dec14_delivered)),
                        prior_reference_loaded=True,
                        active_topic="order",
                    ),
                )
                assert deliv_ref.status == "resolved"
                assert deliv_ref.execution.resolved_entity_id == dec14_delivered

                # MA-04: Descriptive attribute resolution for delivered order (2026-12-14, delivered, 99.90 INR)
                attr_res = await plan_resolver.validate_and_resolve(
                    cursor,
                    plan=RequestPlan.model_validate(
                        {
                            "intent": "order",
                            "operation": "cancel_order",
                            "entity": {
                                "type": "order",
                                "selector": "filter",
                                "order_date": "2026-12-14",
                                "order_status": "delivered",
                                "order_total": "99.90",
                                "order_currency": "INR",
                            },
                            "parameters": {},
                        }
                    ),
                    context=ctx,
                    resolution_context=plan_resolver.PlanResolutionContext(
                        question="i want to cancel the order that is placed on 2026-12-14, is delivered and totals ₹99.90.",
                    ),
                    enabled_confirmation_operations=frozenset({"cancel_order"}),
                )
                assert attr_res.status == "resource_unavailable"
                assert "cannot be cancelled" in (attr_res.message or "").lower()
                assert "return" in (attr_res.message or "").lower()

                # MA-04: Multiple matching orders -> specific clarification
                multi_res = await plan_resolver.validate_and_resolve(
                    cursor,
                    plan=RequestPlan.model_validate(
                        {
                            "intent": "order",
                            "operation": "get_order",
                            "entity": {
                                "type": "order",
                                "selector": "filter",
                                "order_status": "delivered",
                                "order_total": "99.90",
                                "order_currency": "INR",
                            },
                        }
                    ),
                    context=ctx,
                    resolution_context=plan_resolver.PlanResolutionContext(
                        question="show my delivered order totaling ₹99.90",
                    ),
                )
                assert multi_res.status == "clarify"
                assert multi_res.clarification_reason == "multiple_orders"

                # MA-05: Policy & eligibility questions never create pending_confirmations
                await cursor.execute("SELECT count(*) FROM public.pending_confirmations WHERE customer_id = %s", (owner_id,))
                before_count = (await cursor.fetchone())[0]
                for q in ("What is the cancellation policy?", "Can I cancel my order?", "Don't cancel my order."):
                    r = await plan_resolver.validate_and_resolve(
                        cursor,
                        plan=RequestPlan.model_validate(
                            {"intent": "order", "operation": "cancel_order", "entity": {"type": "order", "selector": "latest"}, "parameters": {}}
                        ),
                        context=ctx,
                        resolution_context=plan_resolver.PlanResolutionContext(question=q),
                        enabled_confirmation_operations=frozenset({"cancel_order"}),
                    )
                    assert r.status != "prepare_confirmation"
                await cursor.execute("SELECT count(*) FROM public.pending_confirmations WHERE customer_id = %s", (owner_id,))
                after_count = (await cursor.fetchone())[0]
                assert after_count == before_count

                # Verify foreign_id is still unreachable for owner
                other_ctx = await build_customer_request_context(
                    cursor, user_id=other_id, correlation_id="test-ma-pg-other",
                )
                assert other_ctx.customer_id == other_id
                foreign_lookup = await plan_resolver.validate_and_resolve(
                    cursor,
                    plan=RequestPlan.model_validate(
                        {"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "id", "id": str(foreign_id)}}
                    ),
                    context=ctx,
                    resolution_context=plan_resolver.PlanResolutionContext(question=f"Show order {foreign_id}"),
                )
                assert foreign_lookup.status == "resource_unavailable"

                # Verify deterministic DB-backed return eligibility & order payment/status on owned delivered order
                ret_payload, _, _ = await chat_tools.check_return_policy(
                    cursor,
                    owner_id,
                    schema.OrderLookup(selector=schema.ByID(by="id", id=str(dec14_delivered))),
                    {},
                    None,
                )
                assert ret_payload.order_id == dec14_delivered
                assert ret_payload.order_status == "delivered"
                assert ret_payload.eligibility in ("eligible", "ineligible")

                order_detail, _, _ = await chat_tools.get_order(
                    cursor,
                    owner_id,
                    schema.OrderLookup(selector=schema.ByID(by="id", id=str(dec14_delivered))),
                    {},
                    None,
                )
                assert order_detail.id == dec14_delivered
                assert order_detail.total == Decimal("99.90")

                refund_status, _, _ = await chat_tools.get_refund_status(
                    cursor,
                    owner_id,
                    schema.OrderLookup(selector=schema.ByID(by="id", id=str(dec14_delivered))),
                    {},
                    None,
                )
                assert refund_status.order_id == dec14_delivered
                assert refund_status.has_refund_decision is False

                await conn.rollback()
        finally:
            await pool.close()

    asyncio.run(exercise())
