from functools import lru_cache
import math
from typing import Literal
from urllib.parse import parse_qs, unquote, urlsplit

from pydantic import (
    AnyHttpUrl,
    Field,
    PostgresDsn,
    SecretStr,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict


_MAX_PROVIDER_CONCURRENCY = 64


def _coerce_int(
    value: object,
    *,
    name: str,
    minimum: int,
    maximum: int | None = None,
) -> int:
    """Coerce a settings value to a bounded integer.

    Environment variables arrive as strings, so numeric strings are
    coerced. Booleans, fractions, NaN, infinity, non-numeric strings, and
    out-of-range values are rejected with a message naming the setting.
    """
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer, got a boolean")

    if isinstance(value, int):
        numeric = value
    elif isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError(f"{name} must be a whole number")
        numeric = int(value)
    elif isinstance(value, str):
        text = value.strip()

        try:
            numeric = int(text)
        except ValueError:
            raise ValueError(
                f"{name} must be an integer, got {text!r}"
            ) from None
    else:
        raise ValueError(f"{name} must be an integer, got {value!r}")

    if numeric < minimum:
        raise ValueError(f"{name} must be at least {minimum}")

    if maximum is not None and numeric > maximum:
        raise ValueError(f"{name} must be at most {maximum}")

    return numeric


class Settings(BaseSettings):
    app_name: str = "ShopPilot AI API"
    environment: str = "development"

    # Phase 6.8: "text" keeps pre-6.8 logging byte-identical; "json"
    # renders one JSON object per record (see app.core.observability).
    log_format: Literal["text", "json"] = "text"

    database_url: PostgresDsn

    supabase_url: AnyHttpUrl
    supabase_service_role_key: SecretStr

    gemini_api_key: SecretStr | None = None
    gemini_shared_budget: bool = False

    # Phase 18C: CORS, reverse-proxy, and optional worker status contract.
    cors_allowed_origins: str = "http://localhost:3000"
    proxy_headers_enabled: bool = False
    forwarded_allow_ips: str = "127.0.0.1"
    ticket_worker_enabled: bool = False
    ticket_worker_health_path: str = "/tmp/shoppilot-ticket-worker-health"


    # Default: Gemini 3.5 Flash Lite.
    # Can be overridden using GEMINI_GENERATION_MODEL.
    gemini_generation_model: str = "gemini-3.5-flash-lite"

    # Provider timeouts and the overall RAG pipeline deadline, in seconds.
    # The deadline should exceed the combined provider timeouts.
    gemini_embedding_timeout_seconds: float = 10.0
    gemini_generation_timeout_seconds: float = 20.0
    rag_request_deadline_seconds: float = 60.0
    rag_max_cosine_distance: float = Field(default=1.0, gt=0, le=2, allow_inf_nan=False)

    # Provider concurrency limits, wait times, and retry settings.
    # Embedding calls share one concurrency limit across queries and ingestion.
    # Retry windows limit when another attempt may start; timeouts are not retried.
    gemini_embedding_max_concurrency: int = 4
    gemini_generation_max_concurrency: int = 2
    rag_provider_concurrency_wait_seconds: float = 4.0
    ingestion_provider_concurrency_wait_seconds: float = 20.0
    gemini_retry_max_attempts: int = 2
    gemini_retry_initial_delay_seconds: float = 0.25
    gemini_retry_window_seconds: float = 10.0

    # Phase 6.11: database pool reliability. Every value is per process.
    # The statement timeout is a user-settable GUC; the least-privilege
    # `shoppilot_api` role needs no extra grant to set it.
    db_pool_min_size: int = 1
    db_pool_max_size: int = 10
    db_pool_timeout_seconds: float = 5.0
    db_pool_max_waiting: int = 32
    db_connect_timeout_seconds: int = 5
    db_statement_timeout_ms: int = 10_000
    db_pool_max_lifetime_seconds: float = 1_800.0
    db_pool_max_idle_seconds: float = 300.0
    db_pool_open_timeout_seconds: float = 10.0

    # Phase 6.11: bounded authentication execution. The transport timeout
    # is applied to the Supabase Auth httpx client itself, not only to the
    # coroutine awaiting it.
    auth_verification_timeout_seconds: float = 8.0
    auth_transport_timeout_seconds: float = 5.0
    auth_verification_max_concurrency: int = 4
    auth_admission_wait_seconds: float = 2.0
    auth_max_waiting: int = 16

    # Phase 6.11: bounded PDF extraction/chunking CPU work. Admission is
    # bounded like the provider limits: workers, waiters, and wait time.
    ingestion_cpu_max_concurrency: int = 2
    ingestion_cpu_admission_wait_seconds: float = 30.0
    ingestion_cpu_max_waiting: int = 16

    # Phase 6.12: document ingestion claims and stale recovery.
    #
    # The lease is the durable "this attempt still owns the row" signal,
    # written and judged on the database clock. A live ingestion renews
    # it; nothing else can. It is a bounded ownership declaration, NOT a
    # perfect crashed-vs-active detector: a database outage longer than
    # the lease can let recovery fail a genuinely active attempt.
    ingestion_claim_lease_seconds: float = 120.0
    ingestion_lease_renewal_interval_seconds: float = 40.0
    # Periodic recovery is a maintenance task, not a job queue: it only
    # marks abandoned attempts failed. `skip` never touches claim-less
    # (pre-6.12) `processing` rows, which is the explicit legacy switch.
    ingestion_recovery_enabled: bool = True
    ingestion_recovery_interval_seconds: float = 60.0
    ingestion_recovery_batch_size: int = 100
    ingestion_recovery_max_ticks_per_run: int = 5
    ingestion_legacy_processing_policy: Literal["recover", "skip"] = "recover"
    ingestion_legacy_processing_grace_seconds: float = Field(360.0, ge=0, le=86_400)

    # Phase 24 (T-24.3, PD-02): bounded periodic pending-order expiry sweep.
    order_expiry_sweep_enabled: bool = True
    order_expiry_sweep_interval_seconds: float = 60.0
    order_expiry_batch_size: int = 100
    order_expiry_max_ticks_per_run: int = 5

    # Phase 6.12: bounded Storage I/O admission for uploads and downloads.
    storage_io_max_concurrency: int = 2
    storage_io_max_waiting: int = 8
    storage_io_admission_wait_seconds: float = 10.0

    # Phase 6.12: bounded, deduplicated Storage cleanup ownership.
    document_cleanup_max_concurrency: int = 2
    document_cleanup_max_outstanding: int = 16
    document_cleanup_shutdown_grace_seconds: float = 5.0

    # Phase 14.2: bounded request bodies, counted from bytes actually
    # received (never only from Content-Length). The multipart ceiling must
    # exceed max_document_size to leave room for the multipart envelope and
    # form fields; keep the two in step.
    max_document_size: int = 20 * 1024 * 1024
    max_json_body_bytes: int = 64 * 1024
    max_multipart_body_bytes: int = 21 * 1024 * 1024

    @field_validator(
        "gemini_embedding_timeout_seconds",
        "gemini_generation_timeout_seconds",
        "rag_request_deadline_seconds",
        mode="before",
    )
    @classmethod
    def _validate_timeout_field(cls, value: object, info) -> float:
        # Validate before Pydantic can coerce booleans or invalid values.
        from app.core.provider_timeouts import coerce_timeout_seconds

        return coerce_timeout_seconds(value, name=info.field_name)

    @field_validator(
        "gemini_embedding_max_concurrency",
        "gemini_generation_max_concurrency",
        mode="before",
    )
    @classmethod
    def _validate_concurrency_limit(cls, value: object, info) -> int:
        return _coerce_int(
            value,
            name=info.field_name,
            minimum=1,
            maximum=_MAX_PROVIDER_CONCURRENCY,
        )

    @field_validator("gemini_retry_max_attempts", mode="before")
    @classmethod
    def _validate_retry_attempts(cls, value: object, info) -> int:
        # Keep the configured limit within RetryPolicy's maximum.
        return _coerce_int(value, name=info.field_name, minimum=1, maximum=5)

    @field_validator(
        "rag_provider_concurrency_wait_seconds",
        "ingestion_provider_concurrency_wait_seconds",
        "gemini_retry_initial_delay_seconds",
        "gemini_retry_window_seconds",
        mode="before",
    )
    @classmethod
    def _validate_positive_seconds_field(cls, value: object, info) -> float:
        from app.core.provider_timeouts import coerce_timeout_seconds

        return coerce_timeout_seconds(value, name=info.field_name)

    @field_validator(
        "db_pool_min_size",
        "db_pool_max_size",
        "db_connect_timeout_seconds",
        "auth_verification_max_concurrency",
        "ingestion_cpu_max_concurrency",
        mode="before",
    )
    @classmethod
    def _validate_db_positive_int(cls, value: object, info) -> int:
        maximum = {
            "db_pool_min_size": 64,
            "db_pool_max_size": 64,
            "db_connect_timeout_seconds": 60,
            "auth_verification_max_concurrency": 32,
            "ingestion_cpu_max_concurrency": 8,
        }[info.field_name]

        return _coerce_int(
            value,
            name=info.field_name,
            minimum=1,
            maximum=maximum,
        )

    @field_validator("db_pool_max_waiting", "auth_max_waiting", "ingestion_cpu_max_waiting", mode="before")
    @classmethod
    def _validate_max_waiting(cls, value: object, info) -> int:
        # For psycopg 0 means unbounded; for BoundedExecutor it means no
        # waiting. Both are valid rollback switches.
        return _coerce_int(
            value,
            name=info.field_name,
            minimum=0,
            maximum=1024,
        )

    @field_validator("db_statement_timeout_ms", mode="before")
    @classmethod
    def _validate_db_statement_timeout(cls, value: object, info) -> int:
        # 0 disables the statement timeout (documented rollback switch).
        return _coerce_int(
            value,
            name=info.field_name,
            minimum=0,
            maximum=300_000,
        )

    @field_validator(
        "max_document_size",
        "max_json_body_bytes",
        "max_multipart_body_bytes",
        mode="before",
    )
    @classmethod
    def _validate_body_limits(cls, value: object, info) -> int:
        # Bounds keep a typo from disabling the Phase 14.2 ceiling or
        # exceeding the 20 MiB Supabase Storage bucket limit.
        minimum, maximum = {
            "max_document_size": (1024 * 1024, 20 * 1024 * 1024),
            "max_json_body_bytes": (8 * 1024, 1024 * 1024),
            "max_multipart_body_bytes": (1024 * 1024, 128 * 1024 * 1024),
        }[info.field_name]

        return _coerce_int(
            value,
            name=info.field_name,
            minimum=minimum,
            maximum=maximum,
        )

    @field_validator(
        "db_pool_timeout_seconds",
        "db_pool_max_lifetime_seconds",
        "db_pool_max_idle_seconds",
        "db_pool_open_timeout_seconds",
        "auth_verification_timeout_seconds",
        "auth_transport_timeout_seconds",
        "auth_admission_wait_seconds",
        "ingestion_cpu_admission_wait_seconds",
        mode="before",
    )
    @classmethod
    def _validate_db_seconds_field(cls, value: object, info) -> float:
        from app.core.provider_timeouts import coerce_timeout_seconds

        numeric = coerce_timeout_seconds(value, name=info.field_name)

        minimum, maximum = {
            "db_pool_timeout_seconds": (0.1, 60.0),
            "db_pool_max_lifetime_seconds": (60.0, 86_400.0),
            "db_pool_max_idle_seconds": (30.0, 86_400.0),
            "db_pool_open_timeout_seconds": (0.1, 120.0),
            "auth_verification_timeout_seconds": (0.1, 30.0),
            "auth_transport_timeout_seconds": (0.1, 30.0),
            "auth_admission_wait_seconds": (0.1, 30.0),
            "ingestion_cpu_admission_wait_seconds": (0.1, 120.0),
        }[info.field_name]

        if numeric < minimum:
            raise ValueError(
                f"{info.field_name} must be at least {minimum} seconds"
            )

        if numeric > maximum:
            raise ValueError(
                f"{info.field_name} must be at most {maximum} seconds"
            )

        return numeric

    @field_validator(
        "ingestion_claim_lease_seconds",
        "ingestion_lease_renewal_interval_seconds",
        "ingestion_recovery_interval_seconds",
        "order_expiry_sweep_interval_seconds",
        "storage_io_admission_wait_seconds",
        "document_cleanup_shutdown_grace_seconds",
        mode="before",
    )
    @classmethod
    def _validate_phase_6_12_seconds(cls, value: object, info) -> float:
        from app.core.provider_timeouts import coerce_timeout_seconds

        numeric = coerce_timeout_seconds(value, name=info.field_name)

        minimum, maximum = {
            "ingestion_claim_lease_seconds": (30.0, 3_600.0),
            "ingestion_lease_renewal_interval_seconds": (5.0, 1_200.0),
            "ingestion_recovery_interval_seconds": (10.0, 3_600.0),
            "order_expiry_sweep_interval_seconds": (10.0, 3_600.0),
            "storage_io_admission_wait_seconds": (0.1, 120.0),
            "document_cleanup_shutdown_grace_seconds": (1.0, 60.0),
        }[info.field_name]

        if numeric < minimum:
            raise ValueError(
                f"{info.field_name} must be at least {minimum} seconds"
            )

        if numeric > maximum:
            raise ValueError(
                f"{info.field_name} must be at most {maximum} seconds"
            )

        return numeric

    @field_validator("ingestion_legacy_processing_grace_seconds", mode="before")
    @classmethod
    def _validate_legacy_grace(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("Legacy processing grace must be a number of seconds")
        return value

    @field_validator(
        "ingestion_recovery_batch_size",
        "ingestion_recovery_max_ticks_per_run",
        "order_expiry_batch_size",
        "order_expiry_max_ticks_per_run",
        "storage_io_max_concurrency",
        "document_cleanup_max_concurrency",
        mode="before",
    )
    @classmethod
    def _validate_phase_6_12_positive_int(cls, value: object, info) -> int:
        maximum = {
            "ingestion_recovery_batch_size": 1_000,
            "ingestion_recovery_max_ticks_per_run": 50,
            "order_expiry_batch_size": 1_000,
            "order_expiry_max_ticks_per_run": 50,
            "storage_io_max_concurrency": 8,
            "document_cleanup_max_concurrency": 8,
        }[info.field_name]

        return _coerce_int(
            value,
            name=info.field_name,
            minimum=1,
            maximum=maximum,
        )

    @field_validator(
        "storage_io_max_waiting",
        "document_cleanup_max_outstanding",
        mode="before",
    )
    @classmethod
    def _validate_phase_6_12_waiting(cls, value: object, info) -> int:
        maximum = {
            "storage_io_max_waiting": 64,
            "document_cleanup_max_outstanding": 256,
        }[info.field_name]

        return _coerce_int(
            value,
            name=info.field_name,
            minimum=0,
            maximum=maximum,
        )

    @model_validator(mode="after")
    def _validate_pool_size_relationship(self) -> "Settings":
        if self.db_pool_min_size > self.db_pool_max_size:
            raise ValueError(
                "db_pool_min_size must be at most db_pool_max_size"
            )

        # The coroutine deadline must cover admission plus the transport
        # timeout; otherwise the transport bound would be unreachable.
        if (
            self.auth_verification_timeout_seconds
            < self.auth_admission_wait_seconds + self.auth_transport_timeout_seconds
        ):
            raise ValueError(
                "auth_verification_timeout_seconds must be at least "
                "auth_admission_wait_seconds + auth_transport_timeout_seconds"
            )

        # Phase 6.12: at least two renewal opportunities must fit inside
        # one lease, otherwise a healthy ingestion can expire between
        # renewals.
        if (
            self.ingestion_lease_renewal_interval_seconds * 2
            > self.ingestion_claim_lease_seconds
        ):
            raise ValueError(
                "ingestion_lease_renewal_interval_seconds must be at most "
                "half of ingestion_claim_lease_seconds"
            )

        if self.max_multipart_body_bytes <= self.max_document_size:
            raise ValueError(
                "max_multipart_body_bytes must be greater than max_document_size"
            )

        return self

    # Authentication uses Supabase claims; no local JWKS URL is needed.

    @property
    def parsed_cors_origins(self) -> list[str]:
        return _parse_cors_origins(self.cors_allowed_origins)

    @field_validator("cors_allowed_origins")
    @classmethod
    def _validate_cors_allowed_origins(cls, value: str) -> str:
        _parse_cors_origins(value)
        return value

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()


def validate_provider_budget(settings: Settings) -> None:
    """Validate the configured provider budget at application startup.

    This is configuration validation, not a runtime deadline guarantee:
    the RAG pipeline and the provider adapters enforce the absolute
    deadline independently. The formula is deliberately conservative and
    counts one retry window per provider plus both admission waits.
    """
    provider_budget = (
        settings.gemini_embedding_timeout_seconds
        + settings.gemini_generation_timeout_seconds
        + 2 * settings.gemini_retry_window_seconds
        + 2 * settings.rag_provider_concurrency_wait_seconds
    )
    if settings.rag_request_deadline_seconds > 240:
        raise ValueError("rag_request_deadline_seconds must be at most 240 seconds for request leases")

    if provider_budget >= settings.rag_request_deadline_seconds:
        raise ValueError(
            "The configured provider budget must be less than "
            "rag_request_deadline_seconds: "
            "gemini_embedding_timeout_seconds + "
            "gemini_generation_timeout_seconds + "
            "2 * gemini_retry_window_seconds + "
            "2 * rag_provider_concurrency_wait_seconds"
        )


_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "host.docker.internal"})
_DISALLOWED_PROD_DB_ROLES = frozenset({"postgres", "supabase_admin", "service_role"})
_TLS_SSLMODES = frozenset({"require", "verify-ca", "verify-full"})


def _parse_cors_origins(raw: str) -> list[str]:
    origins: list[str] = []
    for item in raw.split(","):
        origin = item.strip()
        if not origin:
            continue
        if origin == "*":
            raise ValueError("cors_allowed_origins must not contain wildcard '*'")
        parsed = urlsplit(origin)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.netloc
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(f"Invalid CORS origin: {origin!r}")
        normalized = f"{parsed.scheme}://{parsed.netloc}"
        if normalized not in origins:
            origins.append(normalized)
    if not origins:
        raise ValueError("cors_allowed_origins must contain at least one valid origin")
    return origins


def validate_production_settings(settings: Settings) -> None:
    """Fail closed when required production credentials or security settings are missing."""
    if settings.environment.casefold() != "production":
        return

    if not settings.supabase_service_role_key.get_secret_value().strip():
        raise ValueError("SUPABASE_SERVICE_ROLE_KEY is required in production")

    if settings.gemini_api_key is None or not settings.gemini_api_key.get_secret_value().strip():
        raise ValueError("GEMINI_API_KEY is required in production")

    if not settings.gemini_shared_budget:
        raise ValueError("GEMINI_SHARED_BUDGET=true is required in production")

    _parse_cors_origins(settings.cors_allowed_origins)

    if settings.proxy_headers_enabled:
        tokens = [part.strip() for part in settings.forwarded_allow_ips.split(",") if part.strip()]
        if not tokens or "*" in tokens:
            raise ValueError("FORWARDED_ALLOW_IPS must list explicit proxy IPs/CIDRs, never '*'")

    db_parts = urlsplit(str(settings.database_url))
    db_user = unquote(db_parts.username or "")
    if db_user in _DISALLOWED_PROD_DB_ROLES:
        raise ValueError("Production DATABASE_URL must use a least-privilege role, not postgres or service_role")

    db_host = (db_parts.hostname or "").casefold()
    if db_host not in _LOCAL_HOSTS:
        sslmode = (parse_qs(db_parts.query).get("sslmode") or [""])[0].casefold()
        if sslmode not in _TLS_SSLMODES:
            raise ValueError("Production DATABASE_URL must enforce TLS (sslmode=require or stronger)")

    supa_parts = urlsplit(str(settings.supabase_url))
    supa_host = (supa_parts.hostname or "").casefold()
    if supa_host not in _LOCAL_HOSTS and supa_parts.scheme != "https":
        raise ValueError("Production SUPABASE_URL must use https://")


settings = get_settings()
