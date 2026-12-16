"""Dedicated Phase 12 worker. The default entry point never starts providers."""

import asyncio
import logging
import math
import os
import random
import signal
import sys
import time
from collections import Counter, deque
from pathlib import Path
from uuid import uuid4

import psycopg
from google import genai
from google.genai import types
from pydantic import TypeAdapter
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from app.core.observability import provider_metrics, record_guardrail_outcome
from app.core.provider_budget import SharedProviderBudget
from app.core.provider_concurrency import ProviderBusyError, ProviderLimiters
from app.core.provider_retry import SDK_RETRY_ATTEMPTS_DISABLED, RetryPolicy, provider_failure_kind, retry_after_seconds
from app.repositories.ticket_jobs import WorkerDatabase
from app.services.embeddings import EMBEDDING_MODEL, EmbeddingError, GeminiEmbeddingProvider
from app.services.generation import GenerationError, GeminiGenerationProvider
from app.services.ticket_context import TicketClaim
from app.services.ticket_graph import Investigation, LostClaim, compile_graph

logger = logging.getLogger("shoppilot.ticket_worker")

METRICS_CHECK_INTERVAL_SECONDS = 60.0
DEFAULT_METRICS_HEARTBEAT_SECONDS = 300.0


class WorkerQuota:
    def __init__(self, daily_limit):
        self.daily_limit = daily_limit
        self.recent = {"generation": deque(), "embedding": deque()}
        self.cooldown_until = 0.0

    def permits(self, generation=2, embedding=1):
        now = asyncio.get_running_loop().time()
        for calls in self.recent.values():
            while calls and calls[0] <= now-86400:
                calls.popleft()
        if now < self.cooldown_until or sum(map(len, self.recent.values()))+generation+embedding > self.daily_limit:
            return False
        return all(
            sum(call > now-60 for call in self.recent[resource])+required <= cap
            for resource, required, cap in (("generation", generation, 6), ("embedding", embedding, 3))
        )

    def admit(self, resource):
        if not self.permits(generation=int(resource == "generation"), embedding=int(resource == "embedding")):
            raise ProviderBusyError("worker_quota")
        self.recent[resource].append(asyncio.get_running_loop().time())


class TicketWorker:
    def __init__(
        self,
        database,
        generation,
        embedding,
        quota=None,
        health_path=None,
        metrics_heartbeat_seconds: float | None = DEFAULT_METRICS_HEARTBEAT_SECONDS,
    ):
        self.database = database
        self.generation = generation
        self.embedding = embedding
        self.quota = quota
        self.health_path = health_path
        self.metrics_heartbeat_seconds = (
            metrics_heartbeat_seconds
            if metrics_heartbeat_seconds is not None and metrics_heartbeat_seconds > 0
            else None
        )
        self.counts = Counter()
        self.max_queue_milliseconds = 0
        self._last_logged_counts: dict[str, int] = {}
        self._last_logged_max_queue_ms = 0
        self.instance_id = uuid4()
        self.graph = compile_graph()
        self.limiters = ProviderLimiters(
            embedding_limit=1, generation_limit=1, rag_wait_seconds=1, ingestion_wait_seconds=1,
        )

    async def heartbeat(self, claim, task):
        while not task.done():
            await asyncio.sleep(5)
            try:
                valid = await self.database.call("SELECT shoppilot_ticket.heartbeat(%s,%s)", claim.id, claim.token)
            except (psycopg.Error, PoolTimeout):
                continue
            if not valid:
                task.cancel()
                return

    async def release(self, claim, reason, hint=None):
        delay = None
        if reason != "internal_error":
            base = 10 if claim.attempt == 1 else 20
            delay = math.ceil(max(base * (1+random.random()/4), hint or 0))
            if delay > 900:
                delay = None
        try:
            applied = await self.database.call(
                "SELECT shoppilot_ticket.release_job(%s,%s,%s,%s)", claim.id, claim.token, reason, delay,
            )
            if applied:
                self.counts[reason] += 1
            else:
                self.counts["stale_fence"] += 1
        except (psycopg.Error, PoolTimeout):
            pass  # The durable lease remains recoverable.

    async def investigate(self, claim):
        loop = asyncio.get_running_loop()
        start = loop.time()
        try:
            async with asyncio.timeout_at(start+32):
                valid = await self.database.call("SELECT shoppilot_ticket.start(%s,%s)", claim.id, claim.token)
                if not valid:
                    return
                work = Investigation(self.database, claim, self.generation, self.embedding,
                                     self.limiters, start+32, admit=self.quota.admit if self.quota else None)
                state = await self.graph.ainvoke({}, context=work)
        except LostClaim:
            return
        except TimeoutError:
            await self.release(claim, "deadline_exceeded")
            return
        except ProviderBusyError:
            await self.release(claim, "provider_capacity")
            return
        except (GenerationError, EmbeddingError) as exc:
            kind = provider_failure_kind(exc)
            hint = retry_after_seconds(exc)
            if kind == "rate_limited":
                if self.quota is not None:
                    self.quota.cooldown_until = loop.time()+min(900,max(10,hint or 0))
                await self.release(claim, "provider_rate_limit", hint)
            elif kind in ("provider_transport","transient","timeout"):
                await self.release(claim, "provider_transport", hint)
            else:
                await self.release(claim, "internal_error")
            return
        except (psycopg.Error, PoolTimeout):
            await self.release(claim, "database_unavailable")
            return
        except Exception:
            logger.error("Ticket investigation failed")
            await self.release(claim, "internal_error")
            return

        digest = None

        def capture(result):
            nonlocal digest
            if result and "digest" in result:
                digest = bytes.fromhex(result["digest"])

        try:
            async with asyncio.timeout_at(min(start+36,loop.time()+4)):
                result = await self.database.call(
                    "SELECT shoppilot_ticket.complete(%s,%s,%s)", claim.id, claim.token,
                    Jsonb(state["candidate"].model_dump(mode="json")), before_commit=capture,
                )
        except (TimeoutError, psycopg.Error, PoolTimeout):
            if digest is not None:
                try:
                    async with asyncio.timeout_at(min(start+38,loop.time()+2)):
                        confirmed = await self.database.call(
                            "SELECT shoppilot_ticket.receipt(%s,%s::smallint,%s)", claim.id, claim.attempt, digest,
                        )
                        if confirmed:
                            logger.info("Ticket outcome commit confirmed")
                except (TimeoutError, psycopg.Error, PoolTimeout):
                    logger.info("Ticket outcome acknowledgement uncertain")
            # A lost write acknowledgement never causes an immediate re-write.
            return
        if result and result.get("error") == "evidence_changed":
            await self.release(claim, "evidence_changed")
        elif result and result.get("error"):
            record_guardrail_outcome("invalid_candidate")
            await self.release(claim, "internal_error")
        elif result:
            self.counts["completed"] += 1
            if result["status"] in ("resolved","escalated","waiting_customer"):
                self.counts[result["status"]] += 1
                provider_metrics.record_counter(
                    "ticket_worker_resolutions_total",
                    {"outcome": result["status"]},
                )
            if result["refund_decision_id"] is not None:
                self.counts["refund_decision"] += 1
            logger.info(
                "Ticket outcome committed: status=%s provider_calls=%d stage_timings_ms=%s",
                result["status"],
                work.provider_calls,
                work.stage_timings_ms,
            )
        else:
            record_guardrail_outcome("stale_candidate")

    async def once(self):
        job = await self.database.call("SELECT shoppilot_ticket.claim(%s)", self.instance_id)
        if job is None:
            return False
        claim = TicketClaim.model_validate(job)
        self.counts["claimed"] += 1
        self.max_queue_milliseconds = max(self.max_queue_milliseconds,claim.queue_milliseconds)
        attempt = asyncio.create_task(self.investigate(claim))
        renewal = asyncio.create_task(self.heartbeat(claim, attempt))
        try:
            await attempt
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
        finally:
            renewal.cancel()
            await asyncio.gather(renewal, return_exceptions=True)
        return True

    def _maybe_log_metrics(
        self,
        now: float,
        next_snapshot: float,
        next_heartbeat: float | None,
    ) -> tuple[float, float | None]:
        if now < next_snapshot:
            return next_snapshot, next_heartbeat
        current_counts = dict(self.counts)
        current_max_queue_ms = self.max_queue_milliseconds
        changed = (
            current_counts != self._last_logged_counts
            or current_max_queue_ms != self._last_logged_max_queue_ms
        )
        heartbeat_due = next_heartbeat is not None and now >= next_heartbeat
        if changed or heartbeat_due:
            logger.info(
                "Ticket worker process metrics: counts=%s max_queue_ms=%d",
                current_counts,
                current_max_queue_ms,
            )
            self._last_logged_counts = current_counts
            self._last_logged_max_queue_ms = current_max_queue_ms
            if self.metrics_heartbeat_seconds is not None:
                next_heartbeat = now + self.metrics_heartbeat_seconds
        return now + METRICS_CHECK_INTERVAL_SECONDS, next_heartbeat

    async def serve(self, stop):
        next_sweep = 0.0
        start = asyncio.get_running_loop().time()
        next_snapshot = start + METRICS_CHECK_INTERVAL_SECONDS
        next_heartbeat = (
            start + self.metrics_heartbeat_seconds
            if self.metrics_heartbeat_seconds is not None
            else None
        )
        max_idle_delay = max(1.0, min(30.0, float(os.getenv("TICKET_WORKER_IDLE_MAX_SECONDS", "5.0"))))
        delay = 1.0
        try:
            while not stop.is_set():
                try:
                    now = asyncio.get_running_loop().time()
                    did_work = False
                    if now >= next_sweep:
                        recovered = await self.database.call(
                            "SELECT shoppilot_ticket.recover_expired(25::smallint)"
                        )
                        resumed = await self.database.call(
                            "SELECT shoppilot_ticket.recover_approved_resumptions(10::smallint)"
                        )
                        self.counts["recovered"] += recovered
                        self.counts["resumed_approvals"] += resumed
                        if recovered or resumed:
                            did_work = True
                        next_sweep = now+5
                        if self.health_path is not None:
                            self.health_path.touch()
                    next_snapshot, next_heartbeat = self._maybe_log_metrics(
                        now, next_snapshot, next_heartbeat,
                    )
                    if not stop.is_set() and (self.quota is None or self.quota.permits()) and await self.once():
                        delay = 1.0
                        continue
                    base_delay = 1.0 if did_work else min(max_idle_delay, delay * 1.5)
                    delay = base_delay + random.random() / 4
                except (psycopg.Error, PoolTimeout):
                    delay = min(10,delay*2)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=delay)
                except TimeoutError:
                    pass
        finally:
            await self.limiters.aclose()


async def run():
    if os.getenv("TICKET_WORKER_ENABLED") != "1":
        logger.info("Ticket worker disabled")
        return
    mode = os.getenv("TICKET_WORKER_QUOTA_MODE")
    secret = os.getenv("TICKET_GEMINI_API_KEY")
    dsn = os.getenv("TICKET_WORKER_DATABASE_URL")
    shared_budget_enabled = TypeAdapter(bool).validate_python(os.getenv("GEMINI_SHARED_BUDGET", "false"))
    environment = os.getenv("ENVIRONMENT", "development").casefold()
    if mode not in ("shared", "independent", "disposable") or not secret or not dsn:
        raise RuntimeError("Ticket worker requires a restricted database and approved quota allocation")
    if mode == "shared" and not shared_budget_enabled:
        raise RuntimeError("Ticket worker shared quota mode requires GEMINI_SHARED_BUDGET=true")
    if environment == "production" and (not shared_budget_enabled or mode == "disposable"):
        raise RuntimeError("Production ticket worker requires GEMINI_SHARED_BUDGET=true and non-disposable mode")
    daily = int(os.environ["TICKET_WORKER_DAILY_HTTP_LIMIT"])
    if not 3 <= daily <= 100000:
        raise RuntimeError("Invalid worker HTTP quota")
    async with AsyncConnectionPool(dsn, min_size=1, max_size=2, timeout=.5, max_waiting=4,
                                   kwargs={"connect_timeout": 5}, open=False) as pool:
        await pool.wait(timeout=10)
        db = WorkerDatabase(pool)
        status = await db.call(
            "SELECT jsonb_build_object('role',current_user,'marker',shobj_description(oid,'pg_database'),"
            "'ready',to_regprocedure('shoppilot_ticket.complete(uuid,uuid,jsonb)') IS NOT NULL) "
            "FROM pg_database WHERE datname=current_database()"
        )
        if status["role"] != "shoppilot_ticket_worker" or not status["ready"]:
            raise RuntimeError("Restricted worker database or migration unavailable")
        if mode == "disposable" and not (status["marker"] or "").startswith("shoppilot_phase610_"):
            raise RuntimeError("Disposable provider workload requires a disposable database")
        client = genai.Client(api_key=secret, http_options=types.HttpOptions(
            retry_options=types.HttpRetryOptions(attempts=SDK_RETRY_ATTEMPTS_DISABLED),
        ))
        worker = None
        try:
            policy = RetryPolicy(max_attempts=1)
            model = os.getenv("TICKET_GEMINI_GENERATION_MODEL", "gemini-3.5-flash-lite")
            generation_budget = embedding_budget = None
            if shared_budget_enabled:
                generation_budget = SharedProviderBudget(dsn, "generation", model)
                embedding_budget = SharedProviderBudget(dsn, "embedding", EMBEDDING_MODEL)
                await asyncio.to_thread(generation_budget.ensure_ready)
                await asyncio.to_thread(embedding_budget.ensure_ready)
            generation = GeminiGenerationProvider(client, model=model, timeout_seconds=10, retry_policy=policy,
                                                  shared_budget=generation_budget)
            embedding = GeminiEmbeddingProvider(client, timeout_seconds=6, retry_policy=policy,
                                                shared_budget=embedding_budget)
            health_path = os.getenv("TICKET_WORKER_HEALTH_PATH")
            worker = TicketWorker(db,generation,embedding,WorkerQuota(daily),Path(health_path) if health_path else None)
            stop = asyncio.Event()
            loop = asyncio.get_running_loop()
            for signum in (signal.SIGINT,signal.SIGTERM):
                signal.signal(signum,lambda *_: loop.call_soon_threadsafe(stop.set))
            task = asyncio.create_task(worker.serve(stop))
            stopping = asyncio.create_task(stop.wait())
            try:
                await asyncio.wait((task,stopping),return_when=asyncio.FIRST_COMPLETED)
                try:
                    await asyncio.wait_for(task, timeout=15)
                except TimeoutError:
                    logger.info("Ticket worker shutdown grace elapsed")
            finally:
                stopping.cancel()
                await asyncio.gather(stopping,return_exceptions=True)
        finally:
            if worker is None or not worker.limiters._inflight:
                client.close()


def _sanitize_startup_error(exc: Exception) -> str:
    if isinstance(exc, KeyError):
        return f"missing environment variable {exc.args[0]}" if exc.args else "missing required environment variable"
    if isinstance(exc, RuntimeError):
        return str(exc)
    if isinstance(exc, psycopg.Error):
        sqlstate = getattr(exc, "sqlstate", None)
        return f"database error (sqlstate={sqlstate})" if sqlstate else "database connection or query failed"
    return "invalid configuration or pool timeout"


def main():
    logging.basicConfig(level=logging.INFO)
    if sys.argv[1:] == ["--health-check"]:
        try:
            elapsed = time.time()-Path(os.environ["TICKET_WORKER_HEALTH_PATH"]).stat().st_mtime
        except (KeyError,OSError):
            return 1
        return int(not 0 <= elapsed <= 50)
    try:
        asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop if sys.platform == "win32" else None)
    except (KeyError, ValueError, RuntimeError, psycopg.Error, PoolTimeout) as exc:
        logger.error("Ticket worker could not start (%s): %s", type(exc).__name__, _sanitize_startup_error(exc))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
