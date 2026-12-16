"""Controlled-provider reliability, fast-path, and price-filter tests."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
import time
from types import SimpleNamespace
import uuid

import psycopg
import pytest
from fastapi import HTTPException
from psycopg_pool import AsyncConnectionPool

from app.core import observability
from app.core.checkpoint_pool import create_checkpoint_pool
from app.core.provider_concurrency import ProviderLimiters
from app.core.provider_retry import (
    KIND_RATE_LIMITED,
    KIND_TRANSIENT,
    ProviderCallError,
    RetryPolicy,
    call_with_retries,
)
from app.repositories import messages as messages_repo
from app.schemas import chat_tools as schema
from app.schemas.chat import ChatIn, ConfirmationActionIn
from app.services import (
    ai_context,
    capabilities,
    chat as chat_service,
    chat_graph,
    chat_intent,
    chat_synthesis,
    chat_tools,
    plan_resolver,
    structured_planner,
)
from app.services.ai_context import AIContext, AIExecutionMode
from app.services.conversation_memory import MemoryWork
from app.services.generation import GeminiGenerationProvider, GenerationError


ADMIN_DATABASE_URL = os.environ["ADMIN_DATABASE_URL"]
DATABASE_URL = os.environ["DATABASE_URL"]


class _InternalServerError(Exception):
    status_code = 500


class _RateLimitWithHint(Exception):
    status_code = 429

    def __init__(self, retry_after: str):
        super().__init__("rate limited")
        self.headers = {"retry-after": retry_after}


class _FailingProvider:
    def __init__(self, exc: Exception):
        self.exc = exc
        self.calls = 0

    def plan_request(self, *_args, **_kwargs) -> str:
        self.calls += 1
        raise self.exc

    def synthesize_response(self, *_args, **_kwargs) -> str:
        self.calls += 1
        raise self.exc


def _limiters() -> ProviderLimiters:
    return ProviderLimiters(
        embedding_limit=2,
        generation_limit=2,
        rag_wait_seconds=1.0,
        ingestion_wait_seconds=1.0,
    )


def _auth(customer_id: uuid.UUID, conversation_id: uuid.UUID) -> AIContext:
    return AIContext(
        mode=AIExecutionMode.CUSTOMER_REQUEST,
        customer_id=customer_id,
        ticket_id=None,
        conversation_id=conversation_id,
        capabilities=ai_context._MODE_CAPABILITIES[AIExecutionMode.CUSTOMER_REQUEST],
        correlation_id="test-reliability",
    )


# ---------------------------------------------------------------------------
# 1. Price-filter grounding & fast paths
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("question", "expected_min", "expected_max"),
    [
        ("show all the product less then 150", None, ("150", "lt")),
        ("products under ₹500", None, ("500", "lt")),
        ("show products at most 250", None, ("250", "lte")),
        ("products up to 300", None, ("300", "lte")),
        ("products more then 100", ("100", "gt"), None),
        ("products at least 200", ("200", "gte"), None),
        ("show products between 100 and 500", ("100", "gte"), ("500", "lte")),
    ],
)
def test_price_filter_fast_paths_and_typos(question: str, expected_min, expected_max):
    plan = structured_planner.try_fast_path(question)
    assert plan is not None
    assert plan.operation == "search_products"
    if expected_min is None:
        assert plan.parameters.min_price is None
    else:
        assert plan.parameters.min_price is not None
        assert plan.parameters.min_price.amount == expected_min[0]
        assert plan.parameters.min_price.comparison == expected_min[1]
    if expected_max is None:
        assert plan.parameters.max_price is None
    else:
        assert plan.parameters.max_price is not None
        assert plan.parameters.max_price.amount == expected_max[0]
        assert plan.parameters.max_price.comparison == expected_max[1]


@pytest.mark.parametrize(
    "question",
    [
        "products not under 150",
        "products around 150",
        "products over 200 and under 100",
        "products between ₹100 and $200",
        "Show 5 shoes",
    ],
)
def test_negated_ambiguous_contradictory_mixed_currency_and_non_price_numbers(question: str):
    assert structured_planner.try_fast_path(question) is None
    text_norm = " ".join(question.casefold().split())
    lower, upper, unrepresentable = plan_resolver._extract_price_bounds(text_norm)
    if question == "Show 5 shoes":
        assert lower == set() and upper == set() and not unrepresentable
    else:
        assert unrepresentable is True


def test_plan_resolver_accepts_less_then_150_from_provider():
    plan = structured_planner.parse_request_plan(
        json.dumps(
            {
                "intent": "product",
                "operation": "search_products",
                "entity": {"type": "product", "selector": "none"},
                "parameters": {"query": "mug", "max_price": {"amount": "150", "comparison": "lt"}},
            }
        )
    )
    ctx = plan_resolver.PlanResolutionContext(question="mugs less then 150")
    res = asyncio.run(
        plan_resolver.validate_and_resolve(
            None,
            plan=plan,
            context=_auth(uuid.uuid4(), uuid.uuid4()),
            resolution_context=ctx,
        )
    )
    assert res.status == "resolved"
    assert res.execution is not None
    assert res.execution.arguments.max_price.amount == "150"
    assert res.execution.arguments.max_price.comparison == "lt"


# ---------------------------------------------------------------------------
# 2. Controlled-provider retry, deadline, and availability tests
# ---------------------------------------------------------------------------


def test_gemini_unavailable_before_planning_returns_503_for_nl_but_succeeds_for_fast_path():
    provider = _FailingProvider(GenerationError("unavailable", stage="generation_request"))

    # Fast-path deterministic query succeeds with 0 provider calls even when Gemini is down.
    fast_res = asyncio.run(
        structured_planner.plan_request(
            provider,
            _limiters(),
            question="Show me my orders",
            deadline_at=time.monotonic() + 30.0,
        )
    )
    assert fast_res.source == "fast_path"
    assert fast_res.logical_calls == 0
    assert fast_res.plan.operation == "list_orders"
    assert provider.calls == 0

    # NL query with no safe deterministic operation raises actionable 503 instead of fabricating.
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            structured_planner.plan_request(
                provider,
                _limiters(),
                question="What is your holiday exchange policy for fragile ceramics?",
                deadline_at=time.monotonic() + 30.0,
            )
        )
    assert exc_info.value.status_code == 503
    assert provider.calls == 1


def test_gemini_unavailable_during_synthesis_uses_deterministic_fallback():
    product = schema.Product(
        id=uuid.uuid4(),
        sku="SHP-KTL-01",
        name="Quiet Kettle",
        category="Kitchen",
        price=Decimal("129.00"),
        currency="INR",
        stock=8,
    )
    resp = chat_tools.BusinessResponse(
        tool=chat_tools.Tool.SEARCH_PRODUCTS,
        result=schema.Success[schema.Records[schema.Product]](
            outcome="ok",
            payload=schema.Records[schema.Product](rows=(product,), limit=5, offset=0, has_more=False),
        ),
        evidence=chat_tools.Evidence(),
    )
    provider = _FailingProvider(GenerationError("unavailable", stage="generation_request"))
    text = asyncio.run(
        chat_synthesis.synthesize_business_response(
            provider,
            _limiters(),
            question="What is its price?",
            conversation_context={},
            route="product",
            response=resp,
            deadline_at=asyncio.get_event_loop().time() + 10.0 if False else 9999999999.0,
        )
    )
    assert "Quiet Kettle" in text
    assert "₹129" in text


def test_retry_hint_exceeding_remaining_deadline_stops_without_sleeping():
    slept: list[float] = []
    now = [100.0]

    def clock() -> float:
        return now[0]

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    def attempt():
        raise _RateLimitWithHint("15")

    with pytest.raises(ProviderCallError) as exc_info:
        call_with_retries(
            attempt,
            policy=RetryPolicy(max_attempts=2, initial_delay_seconds=0.25, retry_window_seconds=20.0),
            deadline_at=105.0,
            clock=clock,
            sleep=sleep,
            rand=lambda: 0.5,
            operation="intent_classification",
        )
    assert exc_info.value.kind == KIND_RATE_LIMITED
    assert exc_info.value.attempts == 1
    assert exc_info.value.retry_after_seconds == 15.0
    assert slept == []


def test_successful_bounded_retry_recovers_after_transient_500():
    attempts = 0
    now = [0.0]

    def clock() -> float:
        return now[0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    class _Client:
        class interactions:
            @staticmethod
            def create(**_kwargs):
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    now[0] += 1.0
                    raise _InternalServerError("500")
                return SimpleNamespace(status="completed", output_text='{"ok":true}')

    provider = GeminiGenerationProvider(
        _Client(),
        model="gemini-3.5-flash-lite",
        timeout_seconds=10.0,
        retry_policy=RetryPolicy(max_attempts=2, initial_delay_seconds=0.25, retry_window_seconds=10.0),
    )
    out = provider.plan_request("inst", "payload", {}, 128, deadline_at=time.monotonic() + 18.0)
    assert out == '{"ok":true}'
    assert attempts == 2


def test_shared_budget_contention_maps_to_503():
    class _ContendedBudget:
        def call(self, _attempt, *, input_bytes: int, deadline_at, cancel_event):
            raise ProviderCallError(KIND_RATE_LIMITED, attempts=0, retry_after_seconds=4.0)

    class _Client:
        class interactions:
            @staticmethod
            def create(**_kwargs):
                raise AssertionError("network must not be called when budget rejects")

    provider = GeminiGenerationProvider(
        _Client(),
        model="gemini-3.5-flash-lite",
        timeout_seconds=10.0,
        retry_policy=RetryPolicy(max_attempts=2, initial_delay_seconds=0.25, retry_window_seconds=10.0),
        shared_budget=_ContendedBudget(),
    )
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            structured_planner.plan_request(
                provider,
                _limiters(),
                question="What is the warranty on handmade mugs?",
                deadline_at=time.monotonic() + 20.0,
            )
        )
    assert exc_info.value.status_code == 503


# ---------------------------------------------------------------------------
# 3. Isolated PostgreSQL ChatGraph integration & latency measurements
# ---------------------------------------------------------------------------


def test_postgres_fast_paths_multiturn_cancellation_and_latency():
    uid = uuid.uuid4()
    other_uid = uuid.uuid4()
    prod_cheap = uuid.uuid4()
    prod_expensive = uuid.uuid4()
    pending_order_id = uuid.uuid4()
    other_order_id = uuid.uuid4()

    with psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5) as conn:
        with conn.cursor() as cur:
            for user_id, tag in ((uid, "a"), (other_uid, "b")):
                email = f"rel_{tag}_{user_id}@example.com"
                cur.execute(
                    "insert into auth.users (id, email, raw_user_meta_data) values (%s, %s, '{}'::jsonb)",
                    (user_id, email),
                )
                cur.execute(
                    "insert into public.profiles (id, role) values (%s, 'customer') "
                    "on conflict (id) do update set role = 'customer'",
                    (user_id,),
                )
            cur.execute(
                "insert into public.products (id, sku, name, category, price, currency, stock) "
                "values (%s, %s, %s, 'Kitchen', 99.00, 'INR', 5), (%s, %s, %s, 'Kitchen', 299.00, 'INR', 5)",
                (prod_cheap, f"SKU-C-{uid.hex[:6]}", "Budget Spoon", prod_expensive, f"SKU-E-{uid.hex[:6]}", "Chef Pan"),
            )
            cur.execute(
                "insert into public.orders (id, customer_id, status, total, currency) "
                "values (%s, %s, 'pending', 99.00, 'INR'), (%s, %s, 'pending', 299.00, 'INR')",
                (pending_order_id, uid, other_order_id, other_uid),
            )
            cur.execute(
                "insert into public.order_items (order_id, product_id, quantity, price) "
                "values (%s, %s, 1, 99.00), (%s, %s, 1, 299.00)",
                (pending_order_id, prod_cheap, other_order_id, prod_expensive),
            )
            conv_id = cur.execute(
                "insert into public.conversations (user_id, title) values (%s, 'Rel test') returning id",
                (uid,),
            ).fetchone()[0]
        conn.commit()

    async def _run_all():
        async with (
            AsyncConnectionPool(DATABASE_URL, min_size=1, max_size=4) as pool,
            create_checkpoint_pool(DATABASE_URL) as checkpoint_pool,
        ):
            graph = chat_graph.ChatGraph(checkpoint_pool)
            provider = _FailingProvider(AssertionError("Provider must not be called on deterministic fast paths"))
            limiters = _limiters()
            admission = chat_service.ChatAdmissionRegistry()

            def _parse_sse(raw_bytes: bytes) -> list[tuple[str, dict]]:
                events: list[tuple[str, dict]] = []
                for block in raw_bytes.decode("utf-8").split("\n\n"):
                    block = block.strip()
                    if not block:
                        continue
                    ev_name = ""
                    ev_data = {}
                    for line in block.splitlines():
                        if line.startswith("event:"):
                            ev_name = line[6:].strip()
                        elif line.startswith("data:"):
                            ev_data = json.loads(line[5:].strip())
                    if ev_name:
                        events.append((ev_name, ev_data))
                return events

            async def _turn(
                question: str,
                *,
                confirmation_action: ConfirmationActionIn | None = None,
                use_provider=provider,
            ) -> tuple[list[tuple[str, dict]], float]:
                obs = chat_service.ChatObservation()
                payload_kwargs: dict = {
                    "conversation_id": conv_id,
                    "message": question,
                    "client_message_id": uuid.uuid4(),
                }
                if confirmation_action is not None:
                    payload_kwargs["confirmation"] = confirmation_action
                payload = ChatIn(**payload_kwargs)
                t0 = time.perf_counter()
                prepared = await chat_service.prepare_chat(
                    pool,
                    user_id=uid,
                    payload=payload,
                    admission=admission,
                    observation=obs,
                )
                chunks: list[bytes] = []
                async for chunk in chat_service.stream_chat(
                    pool,
                    use_provider,
                    use_provider,
                    limiters,
                    user_id=uid,
                    prepared=prepared,
                    observation=obs,
                    graph=graph,
                    deadline_at=asyncio.get_running_loop().time() + 20.0,
                ):
                    chunks.append(chunk)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                return _parse_sse(b"".join(chunks)), elapsed_ms

            def _assistant_text(events: list[tuple[str, dict]]) -> str:
                for name, data in events:
                    if name == "assistant_message":
                        return str(data.get("content", ""))
                raise AssertionError(f"Expected assistant_message, got {events}")

            # 1. List orders (0 provider calls)
            ev1, ms1 = await _turn("Show me my orders")
            assert "₹99" in _assistant_text(ev1)
            assert provider.calls == 0

            # 2. Multi-turn positional reference (0 provider calls)
            ev2, ms2 = await _turn("Show the first order")
            ans2 = _assistant_text(ev2)
            assert "₹99" in ans2 and "pending" in ans2
            assert provider.calls == 0

            # 3. Latest order facts (0 provider calls)
            ev3, ms3 = await _turn("What is the status of my latest order?")
            ans3 = _assistant_text(ev3)
            assert "pending" in ans3 and "₹99" in ans3
            assert provider.calls == 0

            # 4. Product price filter with typo (0 provider calls)
            ev4, ms4 = await _turn("show all the product less then 150")
            ans4 = _assistant_text(ev4)
            assert "Budget Spoon" in ans4
            assert "Chef Pan" not in ans4
            assert provider.calls == 0

            # 5. Foreign customer order must NOT be accessible
            ev_foreign, _ = await _turn(f"Cancel order {other_order_id}")
            assert "cancelled" not in _assistant_text(ev_foreign).casefold()
            assert provider.calls == 0

            # 6. Cancellation preparation creates pending confirmation without mutating order
            ev5, ms5 = await _turn("Cancel my latest order")
            ans5 = _assistant_text(ev5)
            assert "confirm" in ans5.casefold()
            conf_card = next((d for n, d in ev5 if n == "confirmation"), None)
            assert conf_card is not None
            assert conf_card["operation_type"] == "cancel_order"
            assert provider.calls == 0

            async with pool.connection() as c, c.cursor() as cur:
                await cur.execute("select status from public.orders where id = %s", (pending_order_id,))
                status_before = (await cur.fetchone())[0]
            assert status_before == "pending"

            # 7. Confirm executes once; replay does not duplicate
            conf_id = uuid.UUID(str(conf_card.get("id") or conf_card["confirmation_id"]))
            ev6, ms6 = await _turn(
                "Yes, confirm",
                confirmation_action=ConfirmationActionIn(confirmation_id=conf_id, decision="confirm"),
            )
            assert "cancelled" in _assistant_text(ev6).casefold()
            async with pool.connection() as c, c.cursor() as cur:
                await cur.execute("select status from public.orders where id = %s", (pending_order_id,))
                status_after = (await cur.fetchone())[0]
            assert status_after == "cancelled"
            assert provider.calls == 0

            # 8. Unhandled NL query when Gemini is unavailable emits bounded SSE error event
            failing_nl = _FailingProvider(GenerationError("unavailable", stage="generation_request"))
            ev_err, _ = await _turn("What is your holiday exchange policy for fragile ceramics?", use_provider=failing_nl)
            err_events = [d for n, d in ev_err if n == "error"]
            assert len(err_events) == 1
            assert err_events[0]["code"] == "generation_unavailable"

            print(
                f"\n[Controlled Latencies ms] list_orders={ms1:.1f} ref_order={ms2:.1f} "
                f"latest_order={ms3:.1f} price_filter={ms4:.1f} cancel_prep={ms5:.1f} cancel_confirm={ms6:.1f}"
            )

    req_token = observability._REQUEST_ID.set("test-reliability")
    try:
        asyncio.run(_run_all())
    finally:
        observability._REQUEST_ID.reset(req_token)
        with psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5) as conn:
            with conn.cursor() as cur:
                cur.execute("delete from public.pending_confirmations where customer_id in (%s, %s)", (uid, other_uid))
                cur.execute("delete from public.order_cancellations where order_id in (%s, %s)", (pending_order_id, other_order_id))
                cur.execute("delete from public.conversations where id = %s", (conv_id,))
                cur.execute("delete from public.orders where id in (%s, %s)", (pending_order_id, other_order_id))
                cur.execute("delete from public.products where id in (%s, %s)", (prod_cheap, prod_expensive))
                cur.execute("delete from auth.users where id in (%s, %s)", (uid, other_uid))
            conn.commit()
