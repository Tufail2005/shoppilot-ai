"""One PostgreSQL permit per synchronous Gemini transport attempt."""

import math
import time

import psycopg
from psycopg.conninfo import make_conninfo

from app.core.observability import record_guardrail_outcome
from app.core.provider_retry import (
    KIND_RATE_LIMITED,
    KIND_TIMEOUT,
    KIND_TRANSIENT,
    ProviderCallAborted,
    ProviderCallError,
    classify_provider_error,
    retry_after_seconds,
)


class SharedProviderBudget:
    def __init__(self, dsn: str, group: str, model: str):
        self._dsn = make_conninfo(
            dsn, connect_timeout=2, options="-c statement_timeout=800ms -c lock_timeout=500ms",
        )
        self._group = group
        self._model = model

    def _sql(self, statement, params):
        with psycopg.connect(self._dsn, autocommit=True) as conn:
            return conn.execute(statement, params).fetchone()[0]

    def ensure_ready(self) -> None:
        if not self._sql(
            "SELECT shoppilot_guardrail.provider_ready(%s,%s)", (self._group, self._model),
        ):
            raise RuntimeError("Shared Gemini quota is not configured for the provider model")

    def call(self, attempt, *, input_bytes: int, deadline_at, cancel_event):
        if deadline_at is not None and deadline_at - time.monotonic() < 3:
            raise ProviderCallError(KIND_TIMEOUT, attempts=0)
        try:
            result = self._sql(
                "SELECT shoppilot_guardrail.acquire_provider(%s,%s,%s)",
                (self._group, self._model, input_bytes + 512),
            )
        except psycopg.Error:
            record_guardrail_outcome("provider_budget_unavailable")
            raise ProviderCallError(KIND_TRANSIENT, attempts=0, retry_after_seconds=2) from None
        if result is None:
            record_guardrail_outcome("provider_budget_unavailable")
            raise ProviderCallError(KIND_TRANSIENT, attempts=0, retry_after_seconds=2)
        if "permit" not in result:
            record_guardrail_outcome("provider_budget")
            raise ProviderCallError(KIND_RATE_LIMITED, attempts=0, retry_after_seconds=result["retry_after"])

        cooldown = 0
        actual = None
        try:
            if cancel_event is not None and cancel_event.is_set():
                raise ProviderCallAborted("provider call was cancelled before transport")
            if deadline_at is not None and time.monotonic() >= deadline_at:
                raise ProviderCallError(KIND_TIMEOUT, attempts=0)
            response = attempt()
            reported = getattr(getattr(response, "usage", None), "total_input_tokens", None)
            if type(reported) is int and 0 < reported <= 1_000_000:
                actual = reported
            return response
        except Exception as exc:
            if classify_provider_error(exc) == KIND_RATE_LIMITED:
                record_guardrail_outcome("provider_cooldown")
                cooldown = min(900, math.ceil(max(2, retry_after_seconds(exc) or 10)))
            raise
        finally:
            # This runs in the provider thread, including after caller cancellation.
            try:
                self._sql(
                    "SELECT shoppilot_guardrail.settle_provider(%s,%s,%s,%s)",
                    (self._group, result["permit"], actual, cooldown),
                )
            except psycopg.Error:
                pass  # Retain the debit and let the bounded permit expire.
