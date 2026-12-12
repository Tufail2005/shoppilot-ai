"""Text embedding generation for the knowledge-base ingestion pipeline.

Phase 5.5 of the roadmap: a provider-neutral embedding interface with
Gemini as its only implementation, so Phase 5.6 ingestion (and later
Phase 6 retrieval) can generate embeddings through a single tested
service instead of calling the SDK directly.

Model and dimensions contract
-----------------------------

The provider uses ``gemini-embedding-2`` and requests exactly
``EMBEDDING_DIMENSIONS`` (768) output dimensions, matching the
``document_chunks.embedding vector(768)`` column from the Phase 2
migrations. Vectors are never truncated or padded to "fix" a response
shape: a successful result is one 768-finite-float vector per input, in
input order, or nothing (an ``EmbeddingError``).

Retrieval formatting conventions
--------------------------------

``gemini-embedding-2`` does not support a ``task_type`` parameter;
instead, the documented approach is to put the task instruction in the
prompt itself, with different prefixes for the asymmetric retrieval use
case (document embedding vs. query embedding):

- documents (``embed_documents``): ``title: none | text: {content}``
- queries (``embed_query``):      ``task: search result | query: {content}``

The formatting lives inside this Gemini adapter. The neutral
``EmbeddingProvider`` interface carries the distinction as two methods
so ingestion and retrieval share the same formats; Phase 6 must embed
queries through ``embed_query`` to stay compatible with vectors
produced by ``embed_documents``.

``gemini-embedding-2`` input structure and batching
----------------------------------------------------

Unlike ``gemini-embedding-001``, this model aggregates multiple raw
inputs passed directly in ``contents`` into ONE combined embedding.
Therefore every input is wrapped in its own independent
``types.Content`` object, which the API documents as producing one
separate embedding per input. The response count is validated against
the input count so an accidental aggregated single-embedding response
can never be returned as success.

The provider currently issues ONE API call per supplied batch of
texts and performs no automatic sub-batching. Gemini embedding
requests are limited to 8,192 input tokens per text (chunks of ~800
estimated tokens fit comfortably), but the total batch size is not
capped here. Production batch sizing belongs to the Phase 5.6
ingestion pipeline; Phase 6.7 adds the bounded retry/backoff policy
*inside* this adapter (provider timeouts are never retried) so one
logical embedding call has one predictable outcome.

Other conventions
-----------------

- Synchronous, like the other Phase 5 services (``extract_text``,
  ``chunk_text``); no database, Storage, router, or ingestion logic.
- The Gemini client is constructed lazily by ``create_gemini_provider``
  and is injectable, so unit tests run offline with a fake client.
  Importing this module never creates a client or requires
  credentials; a missing ``GEMINI_API_KEY`` only fails when the
  provider factory is asked for a usable provider.
- Input validation is explicit: empty input returns ``[]`` without an
  API call, non-string items raise ``TypeError``, and empty or
  whitespace-only texts raise ``ValueError`` (meaningless inputs are
  never sent to the API).
- This module never logs the API key, input document text, query
  text, or embedding values.
"""

import logging
import math
import time
from collections.abc import Sequence
from typing import Protocol

from fastapi import HTTPException, status
from google.genai import types

from app.core.embedding_input import (
    DOCUMENT_EMBEDDING_PREFIX,
    MAX_FORMATTED_EMBEDDING_BYTES,
    QUERY_EMBEDDING_PREFIX,
)
from app.core.config import get_settings
from app.core.provider_budget import SharedProviderBudget
from app.core.provider_retry import (
    KIND_RATE_LIMITED,
    KIND_TIMEOUT,
    KIND_TRANSIENT,
    SDK_RETRY_ATTEMPTS_DISABLED,
    ProviderCallAborted,
    ProviderCallError,
    RetryPolicy,
    call_with_retries,
)
from app.core.provider_timeouts import (
    timeout_milliseconds,
    validate_timeout_seconds,
)


from app.core.ttl_cache import BoundedTTLCache, normalize_query_key

logger = logging.getLogger(__name__)

_QUERY_EMBEDDING_CACHE: BoundedTTLCache[tuple[str, int, str, str], tuple[float, ...]] = BoundedTTLCache(
    maxsize=256, ttl_seconds=300.0
)


def clear_query_embedding_cache() -> None:
    """Clear the bounded in-memory query-embedding cache."""
    _QUERY_EMBEDDING_CACHE.clear()


EMBEDDING_MODEL = "gemini-embedding-2"

# Matches the document_chunks.embedding vector(768) column.
EMBEDDING_DIMENSIONS = 768

# The vector values the API returns are floats; ints are accepted if a
# (fake) response contains them, but bools are rejected explicitly
# because bool is a subclass of int in Python.
_ALLOWED_VECTOR_VALUE_TYPES = (int, float)


class EmbeddingError(Exception):
    """Raised when embedding generation cannot produce usable vectors.

    Covers: missing Gemini credentials, failures of the underlying
    embedding API call (the original exception is preserved through
    exception chaining), and invalid API responses (missing embeddings,
    wrong response counts, wrong dimensionality, non-numeric or
    non-finite values, accidental aggregated responses).

    ``stage`` is a controlled slug for the sanitized HTTP mapping: the
    response-validation failures keep the historical
    ``provider_request`` stage, while Phase 6.7 adds ``embedding_timeout``,
    ``rate_limited``, and ``provider_unavailable``. ``retry_after_seconds``
    carries the provider's advisory hint (never provider message text).
    """

    def __init__(
        self,
        message: str,
        *,
        stage: str = "provider_request",
        retry_after_seconds: float | None = None,
    ):
        super().__init__(message)
        self.stage = stage
        self.retry_after_seconds = retry_after_seconds


class EmbeddingProvider(Protocol):
    """Intent-agnostic embedding interface.

    The task distinction lives in the two methods rather than in a
    task parameter: document text and retrieval queries receive
    different treatment downstream (prompt formatting, retrieval
    asymmetry), and every implementation needs both sides to stay
    compatible with each other.

    Both methods accept a sequence of strings and return exactly one
    768-dimensional vector per input, preserving input order.

    ``cancel_event`` is optional and keyword-only: the Phase 6.7
    admission layer passes a ``threading.Event`` that is set at shutdown
    so a worker observes cancellation before issuing a new provider
    request. ``None`` keeps plain direct-provider behavior.

    ``deadline_at`` (Phase 6.11) is the absolute monotonic whole-request
    deadline. Adapters cap each attempt's transport timeout at the
    remaining budget and never start an attempt after it expires.
    """

    def embed_documents(
        self,
        texts: Sequence[str],
        *,
        cancel_event=None,
        deadline_at: float | None = None,
    ) -> list[list[float]]:
        """Embed document texts for retrieval (asymmetric "document" side)."""
        ...

    def embed_query(
        self,
        texts: Sequence[str],
        *,
        cancel_event=None,
        deadline_at: float | None = None,
    ) -> list[list[float]]:
        """Embed retrieval query texts (asymmetric "query" side)."""
        ...


def _format_document_text(content: str) -> str:
    """Format a document text with the documented retrieval prefix.

    Chunks have no standalone title, so the title field is ``none``
    per the documented document structure.
    """
    return DOCUMENT_EMBEDDING_PREFIX + content


def _format_query_text(content: str) -> str:
    """Format a retrieval query with the documented task prefix."""
    return QUERY_EMBEDDING_PREFIX + content


def _validated_texts(texts: Sequence[str], *, method: str) -> list[str]:
    """Validate the input contract shared by both provider methods.

    Returns the inputs as a plain list of strings. Raises
    ``TypeError`` when ``texts`` is not a sequence of strings (a bare
    string is rejected to avoid silently iterating its characters) and
    ``ValueError`` for empty or whitespace-only individual texts.
    Validation never calls the embedding API, so callers can rely on
    input errors being raised without any request being made.
    """
    if isinstance(texts, (str, bytes)) or not isinstance(texts, Sequence):
        raise TypeError(
            f"embed_{method} expects a sequence of strings, "
            f"got {type(texts).__name__}"
        )

    validated: list[str] = []

    for index, text in enumerate(texts):
        if not isinstance(text, str):
            raise TypeError(
                f"embed_{method} input item at index {index} is not a "
                f"string, got {type(text).__name__}"
            )

        if not text.strip():
            raise ValueError(
                f"embed_{method} input item at index {index} is empty "
                "or whitespace-only; empty texts are not embedded"
            )

        validated.append(text)

    return validated


class GeminiEmbeddingProvider:
    """Gemini implementation of :class:`EmbeddingProvider`.

    The SDK client is supplied by the caller (or created by the
    module-level factory) and only needs to expose
    ``models.embed_content(...)``, so unit tests can substitute a fake
    client without any network access or credentials.
    """

    def __init__(
        self,
        client,
        *,
        model: str = EMBEDDING_MODEL,
        dimensions: int = EMBEDDING_DIMENSIONS,
        timeout_seconds: float | None = None,
        retry_policy: RetryPolicy | None = None,
        shared_budget: SharedProviderBudget | None = None,
    ):
        self._client = client
        self._model = model
        self._shared_budget = shared_budget
        self._dimensions = dimensions
        # Phase 6.6: the per-request SDK HTTP timeout, stored in the
        # milliseconds unit HttpOptions expects. ``None`` keeps the SDK
        # default (no http_options are added to the request config), so a
        # directly constructed provider behaves exactly as before.
        self._timeout_ms = (
            None
            if timeout_seconds is None
            else timeout_milliseconds(
                timeout_seconds, name="gemini_embedding_timeout_seconds"
            )
        )
        # Phase 6.7: a directly constructed provider makes exactly one
        # attempt unless a policy is injected, preserving the previous
        # behavior; the production factory always passes the configured
        # policy.
        self._retry_policy = (
            RetryPolicy(max_attempts=1) if retry_policy is None else retry_policy
        )

    def embed_documents(
        self,
        texts: Sequence[str],
        *,
        cancel_event=None,
        deadline_at: float | None = None,
    ) -> list[list[float]]:
        """Embed document texts with the document-side prompt format."""
        formatted = (
            _format_document_text(text)
            for text in _validated_texts(texts, method="documents")
        )
        return self._embed(
            formatted,
            cancel_event=cancel_event,
            deadline_at=deadline_at,
            operation="ingestion_embedding",
        )

    def embed_query(
        self,
        texts: Sequence[str],
        *,
        cancel_event=None,
        deadline_at: float | None = None,
    ) -> list[list[float]]:
        """Embed query texts with the query-side prompt format."""
        validated = _validated_texts(texts, method="query")
        cache_key: tuple[str, int, str, str] | None = None
        if len(validated) == 1:
            cache_key = (
                self._model,
                EMBEDDING_DIMENSIONS,
                QUERY_EMBEDDING_PREFIX,
                normalize_query_key(validated[0]),
            )
            cached = _QUERY_EMBEDDING_CACHE.get(cache_key)
            if cached is not None:
                return [list(cached)]
        formatted = (_format_query_text(text) for text in validated)
        result = self._embed(
            formatted,
            cancel_event=cancel_event,
            deadline_at=deadline_at,
            operation="query_embedding",
        )
        if cache_key is not None and len(result) == 1:
            _QUERY_EMBEDDING_CACHE.set(cache_key, tuple(result[0]))
        return result

    def _embed(
        self,
        formatted_texts,
        *,
        cancel_event=None,
        deadline_at: float | None = None,
        operation: str,
    ) -> list[list[float]]:
        """Embed one batch; ``operation`` labels the retry metrics.

        The intent distinction is propagated explicitly by the two
        public methods (never inferred inside this shared body), so one
        code path records two distinct operations.
        """
        formatted = list(formatted_texts)

        # An empty batch must never reach the API.
        if not formatted:
            return []

        for text in formatted:
            if (
                len(text) > MAX_FORMATTED_EMBEDDING_BYTES
                or len(text.encode("utf-8")) > MAX_FORMATTED_EMBEDDING_BYTES
            ):
                raise ValueError("Formatted embedding text exceeds the UTF-8 byte limit")

        # One independent Content object per input: passing raw strings
        # or multiple bare parts would make gemini-embedding-2 return a
        # single aggregated embedding for the whole batch.
        contents = [
            types.Content(parts=[types.Part.from_text(text=text)])
            for text in formatted
        ]

        def transport():
            return self._client.models.embed_content(
                model=self._model, contents=contents,
                config=self._build_config(self._attempt_timeout_ms(deadline_at)),
            )

        attempt = transport
        if self._shared_budget is not None:
            input_bytes = sum(len(text.encode()) for text in formatted)

            def attempt():
                return self._shared_budget.call(
                    transport, input_bytes=input_bytes, deadline_at=deadline_at, cancel_event=cancel_event,
                )

        try:
            response = call_with_retries(
                attempt,
                policy=self._retry_policy,
                cancel_event=cancel_event,
                deadline_at=deadline_at,
                operation=operation,
            )
        except ProviderCallAborted:
            # Must reach the admission layer unwrapped so it maps to a
            # sanitized shutdown 503 instead of an unknown 500.
            raise
        except ProviderCallError as exc:
            # Log the exception type only: SDK messages can quote URLs or
            # request details, which must never be logged.
            logger.error(
                "Gemini embedding request failed: %s (%s after %d attempt(s))",
                type(exc.__cause__).__name__,
                exc.kind,
                exc.attempts,
            )
            raise self._translate_failure(
                exc, count=len(contents)
            ) from self._original_cause(exc)
        except Exception as exc:  # pragma: no cover - retry helper is total
            logger.error(
                "Gemini embedding request failed: %s",
                type(exc).__name__,
            )
            raise EmbeddingError(
                f"Gemini embedding request failed for {len(contents)} text(s)"
            ) from exc

        return self._extract_vectors(response, expected_count=len(contents))

    @staticmethod
    def _original_cause(exc: ProviderCallError) -> BaseException:
        """The provider exception the retry helper chained, if any."""
        return exc.__cause__ if exc.__cause__ is not None else exc

    @staticmethod
    def _translate_failure(
        exc: ProviderCallError,
        *,
        count: int,
    ) -> EmbeddingError:
        """Map a classified provider failure to a sanitized error.

        Timeouts, rate limiting, and temporary upstream failures get
        distinct stages so the Phase 6.7 HTTP mapping can answer 504,
        503 (rate limit), and 503 (unavailable) without quoting provider
        message text.
        """
        if exc.kind == KIND_TIMEOUT:
            return EmbeddingError(
                f"Gemini embedding request timed out for {count} text(s)",
                stage="embedding_timeout",
                retry_after_seconds=exc.retry_after_seconds,
            )

        if exc.kind == KIND_RATE_LIMITED:
            return EmbeddingError(
                f"Gemini embedding request was rate limited for {count} text(s)",
                stage="rate_limited",
                retry_after_seconds=exc.retry_after_seconds,
            )

        if exc.kind == KIND_TRANSIENT:
            return EmbeddingError(
                f"Gemini embedding request failed for {count} text(s)",
                stage="provider_unavailable",
            )

        return EmbeddingError(
            f"Gemini embedding request failed for {count} text(s)",
            stage="provider_request",
        )

    def _attempt_timeout_ms(self, deadline_at: float | None) -> int | None:
        """Cap the per-attempt HTTP timeout at the remaining budget.

        Recalculated immediately before each attempt, so a retry can
        never start with more time than the request has left.
        """
        if deadline_at is None:
            return self._timeout_ms

        remaining_ms = math.floor((deadline_at - time.monotonic()) * 1000)

        if remaining_ms < 1:
            raise ProviderCallError(KIND_TIMEOUT, attempts=0)

        return remaining_ms if self._timeout_ms is None else min(
            self._timeout_ms, remaining_ms
        )

    def _build_config(self, timeout_ms: int | None) -> types.EmbedContentConfig:
        """Build the per-request embedding config.

        Phase 6.6: a configured HTTP timeout is applied PER REQUEST via
        ``EmbedContentConfig.http_options`` — the SDK merges it with the
        client options and expects milliseconds. No client-level timeout
        is set. When no timeout is configured the field is omitted
        entirely, leaving the SDK default untouched.

        Phase 6.11: the timeout is passed in per attempt so it can be
        capped at the remaining whole-request budget.
        """
        if timeout_ms is None:
            return types.EmbedContentConfig(
                output_dimensionality=self._dimensions
            )

        return types.EmbedContentConfig(
            output_dimensionality=self._dimensions,
            http_options=types.HttpOptions(timeout=timeout_ms),
        )

    def _extract_vectors(self, response, *, expected_count: int) -> list[list[float]]:
        """Validate the API response shape and return plain float vectors.

        The whole response is treated as untrusted: any structural
        problem (no embeddings, a different number of embeddings than
        inputs, wrong vector length, or values that are not finite
        numbers) fails the entire batch with ``EmbeddingError`` instead
        of returning partial, truncated, or padded results.
        """
        if response is None:
            raise EmbeddingError(
                "Gemini embedding response is empty; "
                f"expected {expected_count} embedding(s)"
            )

        embeddings = getattr(response, "embeddings", None)

        if embeddings is None:
            raise EmbeddingError(
                "Gemini embedding response contains no embeddings; "
                f"expected {expected_count} embedding(s)"
            )

        try:
            actual_count = len(embeddings)
        except TypeError as exc:
            raise EmbeddingError(
                "Gemini embedding response is not a list of embeddings"
            ) from exc

        if actual_count != expected_count:
            raise EmbeddingError(
                "Gemini embedding response count does not match the "
                f"input count: expected {expected_count}, got {actual_count} "
                "(this also guards against the model returning one "
                "aggregated embedding for the whole batch)"
            )

        vectors: list[list[float]] = []

        for index, embedding in enumerate(embeddings):
            vectors.append(
                self._validated_vector_values(embedding, index)
            )

        return vectors

    def _validated_vector_values(self, embedding, index: int) -> list[float]:
        """Validate one embedding as exactly N finite numbers.

        Booleans are rejected even though Python treats ``bool`` as a
        subclass of ``int``: embedding components are floats, and
        silently accepting ``True``/``False`` would hide a malformed
        response.
        """
        values = getattr(embedding, "values", None)

        if values is None:
            raise EmbeddingError(
                f"Gemini embedding {index} contains no values"
            )

        try:
            actual_length = len(values)
        except TypeError as exc:
            raise EmbeddingError(
                f"Gemini embedding {index} values are not a vector"
            ) from exc

        if actual_length != self._dimensions:
            raise EmbeddingError(
                f"Gemini embedding {index} has {actual_length} dimensions, "
                f"expected {self._dimensions}"
            )

        validated: list[float] = []

        for position, value in enumerate(values):
            if isinstance(value, bool) or not isinstance(
                value, _ALLOWED_VECTOR_VALUE_TYPES
            ):
                raise EmbeddingError(
                    f"Gemini embedding {index} contains a non-numeric "
                    f"value at position {position}"
                )

            numeric = float(value)

            if not math.isfinite(numeric):
                raise EmbeddingError(
                    f"Gemini embedding {index} contains a non-finite "
                    f"value at position {position}"
                )

            validated.append(numeric)

        return validated


def get_embedding_provider() -> EmbeddingProvider:
    """FastAPI dependency resolving the embedding provider per request.

    Configuration is resolved and validated here — before any PDF is
    uploaded or document row is created — so a missing ``GEMINI_API_KEY``
    can never leave an orphaned Storage object or a doomed ``processing``
    document row. Calling the factory only now (never at import time)
    matches the established conventions: importing this module creates
    no client and requires no credentials.

    A missing or unusable configuration surfaces as
    :class:`EmbeddingError`, which is reported to the client as a
    sanitized 503 — the error's own message could quote configuration
    details and is never forwarded.
    """
    try:
        return create_gemini_provider()
    except EmbeddingError as exc:
        logger.error(
            "Embedding provider configuration is unusable: %s",
            type(exc).__name__,
        )

        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Document ingestion is not configured",
        ) from exc


def create_gemini_provider() -> GeminiEmbeddingProvider:
    """Create a :class:`GeminiEmbeddingProvider` using configured credentials.

    The API key comes from ``Settings.gemini_api_key`` (the
    ``GEMINI_API_KEY`` environment variable or ``services/api/.env``).
    The key is never hardcoded here and never logged.

    Both the client import and the credential check happen inside this
    factory, so importing the module never requires credentials and
    never creates a live client. Calling this without a configured
    ``GEMINI_API_KEY`` raises :class:`EmbeddingError` with a clear
    message instead of a cryptic SDK authentication error later.
    """
    settings = get_settings()
    api_key = settings.gemini_api_key
    key = api_key.get_secret_value() if api_key is not None else ""

    if not key:
        raise EmbeddingError(
            "GEMINI_API_KEY is not configured; set it in the environment "
            "or services/api/.env before embedding text"
        )

    # Phase 6.6: the per-call HTTP timeout comes from configuration and
    # is injected here (the production path). It is validated explicitly
    # because pydantic's ``Field(gt=0)`` cannot reject ``inf``.
    timeout_seconds = validate_timeout_seconds(
        settings.gemini_embedding_timeout_seconds,
        name="gemini_embedding_timeout_seconds",
    )

    # Deferred import: constructing the client is the only thing that
    # requires the key to be usable.
    from google import genai

    try:
        client = genai.Client(
            api_key=key,
            http_options=types.HttpOptions(
                # Phase 6.11: the application retry policy is the only
                # retry authority. See SDK_RETRY_ATTEMPTS_DISABLED: a
                # negative value is the only one that yields exactly one
                # attempt on both SDK retry layers.
                retry_options=types.HttpRetryOptions(
                    attempts=SDK_RETRY_ATTEMPTS_DISABLED
                ),
            ),
        )
    except Exception as exc:
        raise EmbeddingError(
            "Gemini client could not be created with the configured "
            "credentials"
        ) from exc

    return GeminiEmbeddingProvider(
        client,
        timeout_seconds=timeout_seconds,
        retry_policy=RetryPolicy.from_settings(settings),
        shared_budget=SharedProviderBudget(str(settings.database_url), "embedding", EMBEDDING_MODEL)
        if settings.gemini_shared_budget else None,
    )
