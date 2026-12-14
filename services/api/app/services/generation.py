"""Gemini generation with bounded structured output and validated RAG citations."""

import asyncio
import logging
import re
import time
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from app.services import retrieval as retrieval_service
from app.services.capabilities import ApplicationCapability, build_application_capability
from app.services.embeddings import EmbeddingProvider
from app.services.rag_output import MAX_OUTPUT_TOKENS, RESPONSE_FORMAT, parse_model_answer
from app.services.rag_policy import (
    elapsed_comparator,
    elapsed_return_policy,
    extract_return_window,
    format_elapsed_return_answer,
    has_topic_mismatch,
    needs_elapsed_answer,
    return_time_claim,
    supports_return_time,
)
from app.services.rag_prompt import (
    INSUFFICIENT_EVIDENCE_MESSAGE,
    RagPrompt,
    SourceReference,
    build_rag_prompt,
)
from app.core.config import get_settings
from app.core.observability import log_stage_event, provider_metrics
from app.core.provider_concurrency import (
    ADMISSION_DEADLINE_MARGIN_SECONDS,
    ProviderLimiters,
    run_bounded,
)
from app.core.observability import record_guardrail_outcome
from app.core.provider_budget import SharedProviderBudget
from app.core.provider_retry import (
    KIND_RATE_LIMITED,
    KIND_TIMEOUT,
    SDK_RETRY_ATTEMPTS_DISABLED,
    ProviderCallAborted,
    ProviderCallError,
    RetryPolicy,
    call_with_retries,
    provider_outcome_of,
)
from app.core.provider_timeouts import validate_timeout_seconds
from google.genai.interactions import TextContent
from psycopg_pool import AsyncConnectionPool


logger = logging.getLogger(__name__)


class GenerationError(Exception):
    """Raised when RAG answer generation cannot produce a usable result.

    Covers: missing Gemini credentials or unusable configuration,
    failures of the underlying generation call (the original exception
    is preserved through chaining), non-completed interaction statuses,
    and missing or empty output text. ``stage`` identifies the failing
    step, room for Phase 6.4's sanitized HTTP mapping; the message is
    always a static string and never contains the query, source text,
    generated text, or key material.
    """

    def __init__(
        self,
        message: str,
        *,
        stage: str,
        retry_after_seconds: float | None = None,
    ):
        super().__init__(message)
        self.stage = stage
        # Phase 6.7: the provider's advisory ``Retry-After`` hint for a
        # rate-limited call (never provider message text).
        self.retry_after_seconds = retry_after_seconds


class GenerationProvider(Protocol):
    """Provider-neutral generation interface for the RAG pipeline.

    Receives the fully built Phase 6.2 :class:`RagPrompt` (the adapter
    never constructs or mutates prompt text) and returns the generated
    answer text. Implementations are synchronous, like the phase 5.5
    embedding provider; async callers offload them to a worker thread.

    ``cancel_event`` is optional and keyword-only: the Phase 6.7
    admission layer passes a ``threading.Event`` that is set at shutdown
    so a worker observes cancellation before issuing a new provider
    request. ``None`` keeps plain direct-provider behavior.

    ``deadline_at`` (Phase 6.11) is the absolute monotonic whole-request
    deadline. Adapters cap each attempt's transport timeout at the
    remaining budget and never start an attempt after it expires.
    """

    def generate(
        self,
        prompt: RagPrompt,
        *,
        cancel_event=None,
        deadline_at: float | None = None,
    ) -> str:
        """Generate the answer text for one fully built prompt."""
        ...


class GeminiGenerationProvider:
    """Gemini implementation of :class:`GenerationProvider`.

    The SDK client is supplied by the caller (or created by
    ``create_gemini_generation_provider``) and only needs to expose
    ``interactions.create(...)``, so unit tests can substitute a fake
    client without any network access or credentials.
    """

    def __init__(
        self,
        client,
        *,
        model: str,
        timeout_seconds: float | None = None,
        retry_policy: RetryPolicy | None = None,
        shared_budget: SharedProviderBudget | None = None,
    ):
        self._client = client
        self._model = model
        self._shared_budget = shared_budget
        # Phase 6.6: the per-request SDK HTTP timeout, in seconds (the
        # unit ``interactions.create(timeout=...)`` expects). ``None``
        # omits the keyword entirely, so a directly constructed provider
        # keeps whatever the client was configured with.
        self._timeout_seconds = (
            None
            if timeout_seconds is None
            else validate_timeout_seconds(
                timeout_seconds, name="gemini_generation_timeout_seconds"
            )
        )
        # Phase 6.7: one attempt by default for a directly constructed
        # provider; the production factory injects the configured policy.
        self._retry_policy = (
            RetryPolicy(max_attempts=1) if retry_policy is None else retry_policy
        )

    def _attempt_timeout(self, deadline_at: float | None) -> float | None:
        """Cap the per-attempt transport timeout at the remaining budget."""
        if deadline_at is None:
            return self._timeout_seconds

        remaining = deadline_at - time.monotonic()

        if remaining <= 0:
            raise ProviderCallError(KIND_TIMEOUT, attempts=0)

        return remaining if self._timeout_seconds is None else min(
            self._timeout_seconds, remaining
        )

    def generate(
        self,
        prompt: RagPrompt,
        *,
        cancel_event=None,
        deadline_at: float | None = None,
    ) -> str:
        """Generate one answer from the Phase 6.2 prompt, statelessly."""
        if not isinstance(prompt, RagPrompt):
            raise TypeError(
                "generate expects a RagPrompt built by build_rag_prompt"
            )

        # A prompt without sources must never reach the API: empty
        # retrieval has its own deterministic answer, decided by
        # generate_rag_answer before this point.
        if not prompt.sources:
            raise GenerationError(
                "The RAG prompt carries no retrieved sources; empty "
                "retrieval must be answered without a generation call",
                stage="no_sources",
            )

        contents = [
            TextContent(text=prompt.question),
            TextContent(text=prompt.sources_text),
        ]
        if prompt.topic_hint is not None:
            contents.append(TextContent(text=prompt.topic_hint))

        return self._generate_structured(
            contents, prompt.system_instruction, RESPONSE_FORMAT, MAX_OUTPUT_TOKENS,
            operation="rag_generation", policy=self._retry_policy,
            cancel_event=cancel_event, deadline_at=deadline_at,
        )

    def generate_memory(
        self, instruction: str, payload: str, response_format: dict, max_tokens: int,
        operation: str, *, cancel_event=None, deadline_at: float | None = None,
    ) -> str:
        return self._generate_structured(
            [TextContent(text=payload)], instruction, response_format, max_tokens,
            operation=operation, policy=self._retry_policy,
            cancel_event=cancel_event, deadline_at=deadline_at,
        )

    def classify_intent(
        self, instruction: str, question: str, history: str, response_format: dict,
        max_tokens: int, *, cancel_event=None, deadline_at=None,
    ) -> str:
        return self._generate_structured(
            [TextContent(text=question), TextContent(text=history)],
            instruction, response_format, max_tokens,
            operation="intent_classification", policy=self._retry_policy,
            cancel_event=cancel_event, deadline_at=deadline_at,
        )

    def plan_request(
        self, instruction: str, payload: str, response_format: dict,
        max_tokens: int, *, cancel_event=None, deadline_at: float | None = None,
    ) -> str:
        return self._generate_structured(
            [TextContent(text=payload)],
            instruction, response_format, max_tokens,
            operation="intent_classification", policy=self._retry_policy,
            cancel_event=cancel_event, deadline_at=deadline_at,
        )

    def synthesize_response(
        self, instruction: str, payload: str, response_format: dict,
        max_tokens: int, *, cancel_event=None, deadline_at: float | None = None,
    ) -> str:
        return self._generate_structured(
            [TextContent(text=payload)],
            instruction, response_format, max_tokens,
            operation="response_synthesis", policy=self._retry_policy,
            cancel_event=cancel_event, deadline_at=deadline_at,
        )

    def _generate_structured(
        self, contents, instruction, response_format, max_tokens, *,
        operation, policy, cancel_event, deadline_at,
    ) -> str:
        request_kwargs = {
            "model": self._model,
            "input": contents,
            "system_instruction": instruction,
            "store": False,
            "response_format": response_format,
            "generation_config": {"max_output_tokens": max_tokens},
        }

        def _attempt():
            # Phase 6.11: recompute the remaining budget immediately
            # before each attempt so a retry can never exceed it.
            kwargs = dict(request_kwargs)
            timeout = self._attempt_timeout(deadline_at)

            if timeout is not None:
                kwargs["timeout"] = timeout

            return self._client.interactions.create(**kwargs)

        attempt = _attempt
        if self._shared_budget is not None:
            input_bytes = len(instruction.encode()) + sum(len(item.text.encode()) for item in contents)
            input_bytes += len(str(response_format).encode())

            def attempt():
                return self._shared_budget.call(
                    _attempt, input_bytes=input_bytes, deadline_at=deadline_at, cancel_event=cancel_event,
                )

        started_at = time.monotonic()
        try:
            response = call_with_retries(
                attempt,
                policy=policy,
                cancel_event=cancel_event,
                deadline_at=deadline_at,
                operation=operation,
            )
        except ProviderCallAborted:
            # Must reach the admission layer unwrapped so it maps to a
            # sanitized shutdown 503 instead of an unknown 500.
            log_stage_event(
                logger,
                stage="provider_call",
                operation=operation,
                outcome="cancelled",
                duration_seconds=time.monotonic() - started_at,
                level=logging.WARNING,
            )
            raise
        except ProviderCallError as exc:
            logger.error(
                "Gemini generation request failed: %s (%s after %d attempt(s))",
                type(exc.__cause__).__name__,
                exc.kind,
                exc.attempts,
            )
            log_stage_event(
                logger,
                stage="provider_call",
                operation=operation,
                outcome="failed",
                kind=exc.kind,
                attempts=exc.attempts,
                duration_seconds=time.monotonic() - started_at,
                error_type=type(exc.__cause__).__name__ if exc.__cause__ is not None else type(exc).__name__,
                level=logging.ERROR,
            )

            if exc.kind == KIND_TIMEOUT:
                raise GenerationError(
                    "The RAG answer could not be generated",
                    stage="generation_timeout",
                    retry_after_seconds=exc.retry_after_seconds,
                ) from self._original_cause(exc)

            if exc.kind == KIND_RATE_LIMITED:
                raise GenerationError(
                    "The RAG answer could not be generated",
                    stage="rate_limited",
                    retry_after_seconds=exc.retry_after_seconds,
                ) from self._original_cause(exc)

            # Temporary and fatal failures keep the historical
            # ``generation_request`` stage.
            raise GenerationError(
                "The RAG answer could not be generated",
                stage="generation_request",
                retry_after_seconds=exc.retry_after_seconds,
            ) from self._original_cause(exc)
        except Exception as exc:  # pragma: no cover - retry helper is total
            logger.error(
                "Gemini generation request failed: %s",
                type(exc).__name__,
            )
            raise GenerationError(
                "The RAG answer could not be generated",
                stage="generation_request",
            ) from exc

        text = self._extract_answer_text(response)
        log_stage_event(
            logger,
            stage="provider_call",
            operation=operation,
            outcome="succeeded",
            duration_seconds=time.monotonic() - started_at,
        )
        return text

    @staticmethod
    def _original_cause(exc: ProviderCallError) -> BaseException:
        """The provider exception the retry helper chained, if any."""
        return exc.__cause__ if exc.__cause__ is not None else exc

    def _extract_answer_text(self, response) -> str:
        """Validate the Interactions response and extract the answer text.

        The response is untrusted: a missing response, a non-
        ``completed`` status, or a missing/empty ``output_text`` fails
        the generation with :class:`GenerationError` instead of
        returning partial or fabricated output.
        """
        if response is None:
            raise GenerationError(
                "The generation response is empty",
                stage="empty_response",
            )

        status = getattr(response, "status", None)

        if status != "completed":
            raise GenerationError(
                "The generation interaction did not complete successfully",
                stage="unsuccessful_response",
            )

        text = getattr(response, "output_text", None)

        if not isinstance(text, str) or not text.strip():
            raise GenerationError(
                "The generation response contains no usable output text",
                stage="empty_output",
            )

        return text


@dataclass(frozen=True)
class Citation:
    """One validated numbered reference to a retrieved source.

    All values are copied unchanged from the matching
    :class:`~app.services.rag_prompt.SourceReference`, so a citation
    always points at the exact database chunk the retrieval returned.
    """

    number: int
    chunk_id: object
    document_id: object
    document_title: str
    chunk_index: object

    @classmethod
    def from_source(cls, source: SourceReference) -> "Citation":
        return cls(source.number, source.chunk_id, source.document_id, source.document_title, source.chunk_index)


# Normalize width variants before detecting numeric or explicitly named
# citation markup. The renderer alone supplies numbered markers.
_CITATION_MARKUP = re.compile(
    r"\[\s*(?:\^|(?:source|citation)\s*[:#-]?\s*)?\d"
    r"|\[[^\[\]\n]*\d[^\[\]\n]*\]|<\s*/?\s*(?:cite|source)\b",
    re.IGNORECASE,
)

# Compare literal values, not their meanings, units or relationships.
_CLAIM_VALUE = re.compile(
    r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b"
    r"|(?<!\w)\d+(?:[.,]\d+)*(?!\w)", re.IGNORECASE,
)
# shortcut: explicit English action reports only; evaluate broader semantic coverage in Phase 15.
_ACTION_REPORT = re.compile(
    r"^(?:"
    r"(?:we|i)(?: have|'ve)? (?:already |just )?(?:issued|processed|approved|completed|settled|sent) your (?:refund|payment)\b"
    r"|(?:we|i)(?: have|'ve)? (?:already |just )?(?:cancelled|canceled|replaced|closed|resolved) your (?:order|item|ticket)\b"
    r"|your (?:refund|payment|order|replacement|ticket) (?:was|is|has been) (?:already |just )?"
    r"(?:issued|processed|approved|completed|settled|cancelled|canceled|sent|shipped|closed|resolved)\b"
    r"|(?:the |your )?(?:funds|money) (?:are|is) (?:now |already )?back in your account\b"
    r")", re.IGNORECASE,
)


def _claim_values(text: str) -> set[str]:
    return set(_CLAIM_VALUE.findall(unicodedata.normalize("NFKC", text).casefold()))


_STALE_CANCEL_CLAIM = re.compile(
    r"\b(?:choose|select|click)\s+cancel\s+order\b"
    r"|\bopen\s+my\s+orders\b.{0,80}\bcancel\s+order\b"
    r"|\b(?:can|may|eligible\s+to)\s+be\s+cancell?ed\b.{0,60}\b(?:processing|packed)\b"
    r"|\b(?:processing|packed)\b.{0,40}\b(?:can|may)\s+be\s+cancell?ed\b"
    r"|\bpacked\b",
    re.IGNORECASE,
)
_CANCEL_CAPABILITY_NOTE = (
    "Self-service whole-order cancellation is available for eligible pending or confirmed orders "
    "in chat (with confirmation) or on your order details page. "
    "Orders that are already processing, shipped, or delivered cannot be cancelled."
)
_CANCEL_UNAVAILABLE_NOTE = (
    "Self-service order cancellation is currently unavailable in chat. "
    "If you need help cancelling an order, please contact support using Create ticket or the support form."
)


def _apply_cancellation_capability_boundary(
    question: str,
    answer_text: str,
    citations: tuple[Citation, ...],
    *,
    capabilities: ApplicationCapability | None = None,
) -> tuple[str, tuple[Citation, ...]]:
    """Prevent stale KB prose from overriding authoritative cancellation rules or capabilities."""
    if not re.search(r"\b(?:cancel|cancelling|canceled|cancelled|cancellation)\b", question, re.IGNORECASE):
        return answer_text, citations
    if not citations or not _STALE_CANCEL_CLAIM.search(answer_text):
        return answer_text, citations

    kept_lines: list[str] = []
    kept_numbers: set[int] = set()
    for line in answer_text.splitlines():
        if _STALE_CANCEL_CLAIM.search(line):
            continue
        kept_lines.append(line)
        for group in re.findall(r"\[([0-9,\s]+)\]\s*$", line):
            for num in group.split(","):
                num = num.strip()
                if num.isdigit():
                    kept_numbers.add(int(num))

    note = (
        _CANCEL_UNAVAILABLE_NOTE
        if capabilities is not None and capabilities.is_unavailable("cancel_order")
        else _CANCEL_CAPABILITY_NOTE
    )
    filtered_citations = tuple(c for c in citations if c.number in kept_numbers)
    if kept_lines:
        return "\n".join(kept_lines) + "\n" + note, filtered_citations
    return note, ()


def validate_citations(
    output_text: str,
    sources: Sequence[SourceReference],
) -> tuple[str, tuple[Citation, ...]]:
    """Validate each quote and render citations from the request-local allowlist."""
    try:
        model_answer = parse_model_answer(output_text)
    except (ValueError, RecursionError):
        record_guardrail_outcome("unsupported_output")
        raise GenerationError(
            "The generation response does not match the RAG response schema",
            stage="invalid_output",
        ) from None

    if model_answer.outcome == "abstain":
        return INSUFFICIENT_EVIDENCE_MESSAGE, ()

    allowed = {source.number: source for source in sources}
    citations: dict[int, Citation] = {}
    lines = []
    for claim in model_answer.claims:
        normalized = unicodedata.normalize("NFKC", claim.text)
        if _CITATION_MARKUP.search(normalized) or _ACTION_REPORT.match(
            " ".join(normalized.replace("’", "'").split())
        ):
            record_guardrail_outcome("unsupported_output")
            return INSUFFICIENT_EVIDENCE_MESSAGE, ()

        claim_numbers: dict[int, None] = {}
        supported_values: set[str] = set()
        unsupported_windows = set(return_time_claim(claim.text))
        for item in claim.support:
            source = allowed.get(item.source_number)
            quote = item.quote.strip()
            if (
                source is None
                or sum(char.isalnum() for char in quote) < 3
                or quote.casefold() in {"none", "unknown", "placeholder"}
                or item.quote not in source.content
            ):
                record_guardrail_outcome("unsupported_output")
                return INSUFFICIENT_EVIDENCE_MESSAGE, ()

            claim_numbers[source.number] = None
            supported_values.update(_claim_values(item.quote))
            unsupported_windows = {
                window for window in unsupported_windows
                if not supports_return_time(window, item.quote, source.content)
            }
            if source.number not in citations:
                citations[source.number] = Citation.from_source(source)

        if unsupported_windows or not _claim_values(claim.text) <= supported_values:
            record_guardrail_outcome("unsupported_output")
            return INSUFFICIENT_EVIDENCE_MESSAGE, ()
        markers = ", ".join(str(number) for number in claim_numbers)
        lines.append(f"{claim.text.strip()} [{markers}]")

    return "\n".join(lines), tuple(citations.values())


@dataclass(frozen=True)
class RagAnswer:
    """A complete Phase 6.3 RAG answer.

    ``answer`` is the generated text (or the exact insufficient-
    evidence wording when retrieval found nothing); ``citations`` are
    the validated numbered references into the retrieved sources.
    """

    answer: str
    citations: tuple[Citation, ...]


async def generate_rag_answer(
    pool: AsyncConnectionPool,
    embedding_provider: EmbeddingProvider,
    generation_provider: GenerationProvider,
    *,
    query: str,
    user_role: object,
    limiters: ProviderLimiters | None = None,
    deadline_at: float | None = None,
    retrieval_query: str | None = None,
    topic_hint: str | None = None,
    require_topic: bool = False,
    chat_scope: bool = False,
    capabilities: ApplicationCapability | None = None,
) -> RagAnswer:
    """Retrieve authorized evidence, then generate and validate one answer."""
    chunks = await retrieval_service.retrieve(
        pool,
        embedding_provider,
        query=retrieval_query if retrieval_query is not None else query,
        user_role=user_role,
        limiters=limiters,
        deadline_at=deadline_at,
    )

    cap = capabilities if capabilities is not None else build_application_capability()
    if chat_scope:
        prompt = build_rag_prompt(
            query, chunks, topic_hint=topic_hint, chat_scope=True, capabilities=cap
        )
    else:
        prompt = build_rag_prompt(query, chunks, topic_hint=topic_hint, capabilities=cap)

    if require_topic:
        provider_metrics.record_counter("chat_memory_steps_total", {
            "stage": "topic_corroborate",
            "outcome": "ok" if prompt.topic_hint is not None else (
                "absent" if topic_hint is None else "missing"),
        })

    if not prompt.sources or (require_topic and prompt.topic_hint is None):
        logger.info(
            "RAG context has no usable evidence; generation skipped."
        )

        return RagAnswer(
            answer=INSUFFICIENT_EVIDENCE_MESSAGE,
            citations=(),
        )

    # The provider is synchronous and makes a network call: offload to
    # a worker thread exactly like the Phase 5.6/6.1 embedding calls.
    try:
        if limiters is None:
            answer_text = await asyncio.to_thread(generation_provider.generate, prompt)
        else:
            answer_text = await run_bounded(
                "generation",
                limiters,
                generation_provider.generate,
                prompt,
                deadline_at=deadline_at,
                margin=ADMISSION_DEADLINE_MARGIN_SECONDS,
                operation="rag_generation",
            )
    except GenerationError as exc:
        kind = provider_outcome_of(exc)
        if not chat_scope or kind not in {"timeout", "transient", "rate_limited"}:
            raise
        if scenario := elapsed_return_policy(prompt, topic_hint):
            elapsed, fact, source, standalone = scenario
            log_stage_event(
                logger, stage="rag_generation", operation="rag_generation",
                outcome="extractive_fallback", kind=kind, level=logging.WARNING,
            )
            return RagAnswer(
                format_elapsed_return_answer(
                    elapsed, fact, source, standalone=standalone,
                    comp=elapsed_comparator(prompt.question),
                ),
                (Citation.from_source(source),),
            )
        excerpt = extract_return_window(prompt)
        if excerpt is None:
            raise
        text, source = excerpt
        log_stage_event(
            logger, stage="rag_generation", operation="rag_generation",
            outcome="extractive_fallback", kind=kind, level=logging.WARNING,
        )
        return RagAnswer(
            f"Return window (excerpt): {text} [{source.number}]",
            (Citation.from_source(source),),
        )

    raw = answer_text
    answer_text, citations = validate_citations(raw, prompt.sources)

    if citations:
        proposal = parse_model_answer(raw)
        by_number = {item.number: item for item in prompt.sources}
        cited_sources = [by_number[c.number] for c in citations if c.number in by_number]
        if has_topic_mismatch(
            prompt.question,
            [c.text for c in proposal.claims],
            cited_sources,
            chat_scope=chat_scope,
            has_topic_hint=prompt.topic_hint is not None,
        ) or cap.validate_capability_claims(answer_text) is not None:
            record_guardrail_outcome("unsupported_output")
            answer_text, citations = INSUFFICIENT_EVIDENCE_MESSAGE, ()

    if scenario := elapsed_return_policy(prompt, topic_hint):
        elapsed, fact, source, standalone = scenario
        proposal = parse_model_answer(raw)
        by_number = {item.number: item for item in prompt.sources}
        if proposal.outcome == "abstain" or (
            bool(proposal.claims)
            and not any(
                _ACTION_REPORT.match(
                    " ".join(unicodedata.normalize("NFKC", claim.text).replace("’", "'").split())
                )
                for claim in proposal.claims
            )
            and any(
                (
                    needs_elapsed_answer(claim.text, elapsed, fact)
                    or (not citations and bool(return_time_claim(claim.text)))
                )
                and all(
                    (quoted := by_number.get(item.source_number)) is not None
                    and item.quote in quoted.content and supports_return_time(fact, item.quote, quoted.content)
                    for item in claim.support
                )
                for claim in proposal.claims
            )
        ):
            answer_text = format_elapsed_return_answer(
                elapsed, fact, source, standalone=standalone,
                comp=elapsed_comparator(prompt.question),
            )
            citations = (Citation.from_source(source),)

    if chat_scope:
        answer_text, citations = _apply_cancellation_capability_boundary(
            prompt.question, answer_text, citations, capabilities=cap,
        )

    logger.info(
        "RAG generation produced %d citation(s).",
        len(citations),
    )

    return RagAnswer(answer=answer_text, citations=citations)


def create_gemini_generation_provider() -> GeminiGenerationProvider:
    """Create a :class:`GeminiGenerationProvider` from configuration.

    The API key comes from ``Settings.gemini_api_key`` (the
    ``GEMINI_API_KEY`` environment variable or ``services/api/.env``)
    and the model from ``Settings.gemini_generation_model``. The key
    and model are never hardcoded here and never logged.

    Both the client import and the credential check happen inside this
    factory, so importing this module never requires credentials and
    never creates a live client. Calling this without a configured
    ``GEMINI_API_KEY`` raises :class:`GenerationError` with a clear
    message instead of a cryptic SDK authentication error later.
    """
    settings = get_settings()
    api_key = settings.gemini_api_key
    key = api_key.get_secret_value() if api_key is not None else ""

    if not key:
        raise GenerationError(
            "GEMINI_API_KEY is not configured; set it in the environment "
            "or services/api/.env before generating answers",
            stage="configuration",
        )

    model = settings.gemini_generation_model

    if not isinstance(model, str) or not model.strip():
        raise GenerationError(
            "The configured generation model is unusable",
            stage="configuration",
        )

    # Phase 6.6: the per-call HTTP timeout comes from configuration and
    # is injected here (the production path), validated explicitly
    # because ``Field(gt=0)`` cannot reject ``inf``.
    timeout_seconds = validate_timeout_seconds(
        settings.gemini_generation_timeout_seconds,
        name="gemini_generation_timeout_seconds",
    )

    # Deferred import: constructing the client is the only thing that
    # requires the key to be usable.
    from google import genai
    from google.genai import types

    try:
        client = genai.Client(
            api_key=key,
            http_options=types.HttpOptions(
                # Phase 6.11: disable the SDK's own retries. See
                # SDK_RETRY_ATTEMPTS_DISABLED: a negative value is the
                # only one that yields exactly one attempt on both SDK
                # retry layers, so the application retry policy is the
                # single retry authority.
                retry_options=types.HttpRetryOptions(
                    attempts=SDK_RETRY_ATTEMPTS_DISABLED
                ),
            ),
        )
    except Exception as exc:
        raise GenerationError(
            "Gemini client could not be created with the configured "
            "credentials",
            stage="configuration",
        ) from exc

    return GeminiGenerationProvider(
        client,
        model=model,
        timeout_seconds=timeout_seconds,
        retry_policy=RetryPolicy.from_settings(settings),
        shared_budget=SharedProviderBudget(str(settings.database_url), "generation", model)
        if settings.gemini_shared_budget else None,
    )
