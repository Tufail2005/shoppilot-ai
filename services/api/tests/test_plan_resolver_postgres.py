import asyncio
from datetime import datetime, timezone
from uuid import UUID, uuid4

from app.db import create_pool
from app.schemas.request_plan import RequestPlan
from app.services import chat_tools
from app.services.ai_context import build_customer_request_context
from app.services.plan_resolver import PlanResolutionContext, ResolvedToolExecution, validate_and_resolve
from tests.test_phase_11_postgres import commerce
from tests.test_phase_9_memory import customers, database


def test_postgres_ownership_isolation_and_entity_resolution(customers, commerce):
    owner, other = customers
    owner_id, other_id = UUID(str(owner.id)), UUID(str(other.id))
    _nonce, product, _equal_price, newer, older, foreign, ticket = commerce
    product_id = UUID(str(product))
    newer_id, older_id, foreign_id, ticket_id = (
        UUID(str(newer)),
        UUID(str(older)),
        UUID(str(foreign)),
        UUID(str(ticket)),
    )
    missing_id = uuid4()

    async def exercise():
        pool = create_pool()
        await pool.open()
        try:
            async with pool.connection() as conn, conn.cursor() as cursor:
                await cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                ctx = await build_customer_request_context(
                    cursor, user_id=owner_id, correlation_id="req-test-pg-1",
                )
                other_ctx = await build_customer_request_context(
                    cursor, user_id=other_id, correlation_id="req-test-pg-2",
                )

                # 1. Existing foreign order in question -> non-disclosing resource_unavailable
                foreign_res = await validate_and_resolve(
                    cursor,
                    plan=RequestPlan.model_validate(
                        {
                            "intent": "order",
                            "operation": "get_order",
                            "entity": {"type": "order", "selector": "id", "id": str(foreign_id)},
                        }
                    ),
                    context=ctx,
                    resolution_context=PlanResolutionContext(question=f"Show order {foreign_id}"),
                )
                missing_res = await validate_and_resolve(
                    cursor,
                    plan=RequestPlan.model_validate(
                        {
                            "intent": "order",
                            "operation": "get_order",
                            "entity": {"type": "order", "selector": "id", "id": str(missing_id)},
                        }
                    ),
                    context=ctx,
                    resolution_context=PlanResolutionContext(question=f"Show order {missing_id}"),
                )
                assert foreign_res.status == "resource_unavailable"
                assert missing_res.status == "resource_unavailable"
                assert foreign_res.message == missing_res.message == chat_tools.RESOURCE_UNAVAILABLE

                # 2. Existing owned order NOT in question or verified context -> rejected as ungrounded
                ungrounded_res = await validate_and_resolve(
                    cursor,
                    plan=RequestPlan.model_validate(
                        {
                            "intent": "order",
                            "operation": "get_order",
                            "entity": {"type": "order", "selector": "id", "id": str(newer_id)},
                        }
                    ),
                    context=ctx,
                    resolution_context=PlanResolutionContext(question="Show my order"),
                )
                assert ungrounded_res.status == "invalid_parameters"
                assert ungrounded_res.execution is None

                # 3. Latest owned order -> resolves deterministically to newer_id
                latest_res = await validate_and_resolve(
                    cursor,
                    plan=RequestPlan.model_validate(
                        {
                            "intent": "order",
                            "operation": "get_order",
                            "entity": {"type": "order", "selector": "latest"},
                        }
                    ),
                    context=ctx,
                    resolution_context=PlanResolutionContext(question="What is the total of my last order?"),
                )
                assert latest_res.status == "resolved"
                assert isinstance(latest_res.execution, ResolvedToolExecution)
                assert latest_res.execution.resolved_entity_id == newer_id

                # 4. Refund / return policy reads on owned vs foreign order
                refund_own = await validate_and_resolve(
                    cursor,
                    plan=RequestPlan.model_validate(
                        {
                            "intent": "refund",
                            "operation": "calculate_refund",
                            "entity": {"type": "order", "selector": "id", "id": str(older_id)},
                        }
                    ),
                    context=ctx,
                    resolution_context=PlanResolutionContext(question=f"Refund amount for {older_id}"),
                )
                assert refund_own.status == "resolved"
                assert refund_own.execution.resolved_entity_id == older_id

                refund_foreign = await validate_and_resolve(
                    cursor,
                    plan=RequestPlan.model_validate(
                        {
                            "intent": "refund",
                            "operation": "check_return_policy",
                            "entity": {"type": "order", "selector": "id", "id": str(foreign_id)},
                        }
                    ),
                    context=ctx,
                    resolution_context=PlanResolutionContext(question=f"Can I return {foreign_id}?"),
                )
                assert refund_foreign.status == "resource_unavailable"

                # 5. Sole open ticket: owner has 1, other has 0
                sole_own = await validate_and_resolve(
                    cursor,
                    plan=RequestPlan.model_validate(
                        {
                            "intent": "ticket",
                            "operation": "get_ticket",
                            "entity": {"type": "ticket", "selector": "sole_open"},
                            "parameters": {},
                        }
                    ),
                    context=ctx,
                    resolution_context=PlanResolutionContext(question="Check my open ticket"),
                )
                assert sole_own.status == "resolved"
                assert sole_own.execution.resolved_entity_id == ticket_id

                sole_other = await validate_and_resolve(
                    cursor,
                    plan=RequestPlan.model_validate(
                        {
                            "intent": "ticket",
                            "operation": "get_ticket",
                            "entity": {"type": "ticket", "selector": "sole_open"},
                            "parameters": {},
                        }
                    ),
                    context=other_ctx,
                    resolution_context=PlanResolutionContext(question="Check my open ticket"),
                )
                assert sole_other.status == "resource_unavailable"

                # 6. Product active resolution against real DB
                prod_res = await validate_and_resolve(
                    cursor,
                    plan=RequestPlan.model_validate(
                        {
                            "intent": "product",
                            "operation": "search_products",
                            "entity": {"type": "product", "selector": "active"},
                            "parameters": {"limit": 1},
                            "follow_up_to_previous": True,
                        }
                    ),
                    context=ctx,
                    resolution_context=PlanResolutionContext(
                        question="How much does it cost?",
                        selected_product_id=product_id,
                    ),
                )
                assert prod_res.status == "resolved"
                assert prod_res.execution.resolved_entity_id == product_id
        finally:
            await pool.close()

    asyncio.run(exercise())


def test_postgres_previous_reference_and_sole_open_ambiguity(customers, commerce):
    owner, other = customers
    owner_id, other_id = UUID(str(owner.id)), UUID(str(other.id))
    _nonce, product, _equal_price, newer, older, foreign, ticket = commerce
    newer_id, older_id = UUID(str(newer)), UUID(str(older))
    conv_id = uuid4()
    user_msg_id = uuid4()
    asst_msg_id = uuid4()
    cutoff_msg_id = uuid4()
    second_ticket = None
    now = datetime.now(timezone.utc)

    with database() as conn:
        conn.execute(
            "INSERT INTO public.conversations(id, user_id) VALUES (%s, %s)",
            (conv_id, owner.id),
        )
        conn.execute(
            "INSERT INTO public.messages(id, conversation_id, role, content, client_message_id, memory_position, created_at) "
            "VALUES (%s, %s, 'user', 'Show my orders', %s, 1, %s)",
            (user_msg_id, conv_id, uuid4(), now),
        )
        conn.execute(
            "INSERT INTO public.messages(id, conversation_id, role, content, reply_to_message_id, "
            "business_reference_kind, business_reference_ids, memory_position, created_at) "
            "VALUES (%s, %s, 'assistant', 'Here are your orders', %s, 'order_list', %s, 2, %s)",
            (asst_msg_id, conv_id, user_msg_id, [newer, older], now),
        )
        second_ticket = conn.execute(
            "INSERT INTO public.tickets(customer_id, subject, assigned_to_type) VALUES (%s, 'Second open', 'ai') RETURNING id",
            (owner.id,),
        ).fetchone()[0]

    try:
        async def exercise():
            pool = create_pool()
            await pool.open()
            try:
                async with pool.connection() as conn, conn.cursor() as cursor:
                    await cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                    ctx = await build_customer_request_context(
                        cursor, user_id=owner_id, conversation_id=conv_id, correlation_id="req-test-pg-3",
                    )
                    cutoff = (3, now, cutoff_msg_id)

                    # Positional reference resolves from real conversation_memory
                    ref_res = await validate_and_resolve(
                        cursor,
                        plan=RequestPlan.model_validate(
                            {
                                "intent": "order",
                                "operation": "get_order",
                                "entity": {"type": "order", "selector": "reference", "position": 2},
                            }
                        ),
                        context=ctx,
                        resolution_context=PlanResolutionContext(
                            question="Tell me about the second order",
                            cutoff=cutoff,
                        ),
                    )
                    assert ref_res.status == "resolved"
                    assert ref_res.execution.resolved_entity_id == older_id

                    # Product reference against an order_list must clarify, never cross-resolve
                    wrong_ref = await validate_and_resolve(
                        cursor,
                        plan=RequestPlan.model_validate(
                            {
                                "intent": "product",
                                "operation": "search_products",
                                "entity": {"type": "product", "selector": "reference"},
                                "parameters": {"limit": 1},
                            }
                        ),
                        context=ctx,
                        resolution_context=PlanResolutionContext(
                            question="How much is it?",
                            cutoff=cutoff,
                        ),
                    )
                    assert wrong_ref.status == "clarify"
                    assert wrong_ref.clarification_reason == "unclear_reference"

                    # Multiple open tickets -> clarify
                    multi_res = await validate_and_resolve(
                        cursor,
                        plan=RequestPlan.model_validate(
                            {
                                "intent": "ticket",
                                "operation": "get_ticket",
                                "entity": {"type": "ticket", "selector": "sole_open"},
                                "parameters": {},
                            }
                        ),
                        context=ctx,
                        resolution_context=PlanResolutionContext(question="Check my open ticket"),
                    )
                    assert multi_res.status == "clarify"
                    assert multi_res.clarification_reason == "multiple_tickets"

                    # Foreign customer cannot use owner's conversation_id in AIContext
                    try:
                        await build_customer_request_context(
                            cursor, user_id=other_id, conversation_id=conv_id, correlation_id="req-test-pg-4",
                        )
                    except Exception:
                        pass
                    else:
                        raise AssertionError("Foreign customer should not establish AIContext for owner's conversation")
            finally:
                await pool.close()

        asyncio.run(exercise())
    finally:
        with database() as conn:
            if second_ticket is not None:
                conn.execute("DELETE FROM public.tickets WHERE id = %s", (second_ticket,))
            conn.execute("DELETE FROM public.conversations WHERE id = %s", (conv_id,))
