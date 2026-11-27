import asyncio
import logging
import threading
from typing import Annotated

import httpx
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg_pool import AsyncConnectionPool
from pydantic import ValidationError
from supabase import Client, ClientOptions, create_client
from supabase_auth.errors import (
    AuthApiError,
    AuthError,
    AuthInvalidJwtError,
    AuthRetryableError,
)
from supabase_auth.helpers import decode_jwt

from app.core.bounded_executor import (
    BoundedExecutor,
    BoundedExecutorBusy,
    BoundedExecutorClosed,
)
from app.core.config import settings
from app.core.observability import log_dependency_failure
from app.db import get_db
from app.services import auth as auth_service


logger = logging.getLogger(__name__)

security = HTTPBearer(auto_error=False)


def get_supabase_client() -> Client:
    """Supabase client for non-auth facades (Storage).

    Deliberately separate from :func:`get_auth_client`: the Auth
    transport timeout must not shorten Storage's own download timeout.
    """
    return create_client(
        str(settings.supabase_url),
        settings.supabase_service_role_key.get_secret_value(),
    )


# ---------------------------------------------------------------------------
# Shared verification client (Phase 6.11)
#
# The client is process-wide so the Supabase JWKS cache stays warm: a
# per-request client forced a JWKS network fetch on every authenticated
# request. The client holds no request state — ``get_claims`` receives
# the token explicitly and session persistence is disabled — so sharing
# it across worker threads cannot leak identities between requests.
# ---------------------------------------------------------------------------

_auth_client_lock = threading.Lock()
_auth_client: Client | None = None


def _build_auth_client(url: str, key: str, transport_timeout: float) -> Client:
    transport = httpx.Client(timeout=httpx.Timeout(transport_timeout))
    try:
        return create_client(
            url,
            key,
            options=ClientOptions(
                httpx_client=transport,
                auto_refresh_token=False,
                persist_session=False,
            ),
        )
    except BaseException:
        transport.close()
        raise


def get_auth_client() -> Client:
    """Return the process-wide Supabase Auth client."""
    global _auth_client

    with _auth_client_lock:
        if _auth_client is None:
            _auth_client = _build_auth_client(
                str(settings.supabase_url),
                settings.supabase_service_role_key.get_secret_value(),
                settings.auth_transport_timeout_seconds,
            )

        return _auth_client


def close_auth_client() -> None:
    """Close the shared client's HTTP transport (shutdown only)."""
    global _auth_client

    with _auth_client_lock:
        client, _auth_client = _auth_client, None

    if client is not None:
        client.auth.close()


# ---------------------------------------------------------------------------
# Bounded verification execution (Phase 6.11)
# ---------------------------------------------------------------------------

_auth_executor_lock = threading.Lock()
_auth_executor: BoundedExecutor | None = None


def get_auth_executor() -> BoundedExecutor:
    """Return the process-wide bounded executor for token verification."""
    global _auth_executor

    if _auth_executor is None:
        with _auth_executor_lock:
            if _auth_executor is None:
                _auth_executor = BoundedExecutor(
                    name="auth",
                    max_workers=settings.auth_verification_max_concurrency,
                    max_waiting=settings.auth_max_waiting,
                    admission_timeout_seconds=(
                        settings.auth_admission_wait_seconds
                    ),
                )

    return _auth_executor


def start_auth_executor() -> None:
    global _auth_executor
    if _auth_executor is not None and _auth_executor.closed:
        if _auth_executor.active:
            raise RuntimeError("Previous authentication executor is still draining")
        _auth_executor = None
    get_auth_executor()


async def close_auth_executor() -> None:
    """Drain and close the verification executor (shutdown only).

    The closed instance is kept so a request that still reaches this
    module during teardown is refused with ``BoundedExecutorClosed``
    (503) instead of lazily starting a new pool.
    """
    await get_auth_executor().aclose(
        timeout=settings.auth_verification_timeout_seconds,
        on_drained=close_auth_client,
    )


def _verify_token(token: str):
    if not token:
        raise AuthInvalidJwtError("Missing token")
    client = get_auth_client().auth
    try:
        return client.get_claims(token)
    except (ValidationError, KeyError):
        # The SDK can raise these for malformed JWTs or for upstream data.
        # Confirm the failure is in the credential before returning 401.
        try:
            decoded = decode_jwt(token)
        except ValidationError:
            raise AuthInvalidJwtError("Malformed token") from None
        if "exp" not in decoded["payload"]:
            raise AuthInvalidJwtError("Missing token expiration") from None
        raise
    except AuthRetryableError as exc:
        if exc.status == 0 and isinstance(exc.__context__, RuntimeError):
            raise RuntimeError("Auth transport failed internally") from None
        raise


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


def _auth_unavailable() -> HTTPException:
    log_dependency_failure(logger, "auth_unavailable")
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Authentication service unavailable",
        headers={"Retry-After": "1"},
    )


async def get_current_user(
    credentials: Annotated[
        HTTPAuthorizationCredentials | None,
        Depends(security),
    ],
):
    if credentials is None:
        raise _unauthorized("Missing Authorization header")

    if credentials.scheme.lower() != "bearer":
        raise _unauthorized("Invalid authentication scheme")

    # Extract JWT from:
    # Authorization: Bearer <token>
    token = credentials.credentials

    try:
        # The coroutine deadline covers admission plus the HTTP transport
        # timeout; the transport itself is also bounded (Phase 6.11).
        async with asyncio.timeout(
            settings.auth_verification_timeout_seconds
        ):
            response = await get_auth_executor().run(_verify_token, token)
    except TimeoutError:
        logger.warning("JWT verification timed out")
        raise _auth_unavailable() from None
    except BoundedExecutorBusy:
        logger.warning("JWT verification refused: auth capacity exhausted")
        raise _auth_unavailable() from None
    except BoundedExecutorClosed:
        logger.warning("JWT verification refused: shutdown in progress")
        raise _auth_unavailable() from None
    except AuthInvalidJwtError as exc:
        # Malformed, unsigned, or expired token: invalid credentials.
        raise _unauthorized("Invalid or expired token") from exc
    except AuthRetryableError as exc:
        logger.warning(
            "JWT verification unavailable: %s", type(exc).__name__
        )
        raise _auth_unavailable() from exc
    except AuthApiError as exc:
        if exc.status in (400, 401, 403, 404, 422):
            raise _unauthorized("Invalid or expired token") from exc

        logger.warning(
            "JWT verification unavailable: %s (status %s)",
            type(exc).__name__,
            exc.status,
        )
        raise _auth_unavailable() from exc
    except AuthError as exc:
        logger.warning(
            "JWT verification unavailable: %s", type(exc).__name__
        )
        raise _auth_unavailable() from exc
    except httpx.HTTPError as exc:
        logger.warning(
            "JWT verification transport failure: %s", type(exc).__name__
        )
        raise _auth_unavailable() from exc
    except Exception as exc:
        # A programming error must not be disguised as a credential
        # failure (D1); log the type only, never the token or message.
        logger.error(
            "Unexpected JWT verification failure: %s", type(exc).__name__
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Authentication failed",
        ) from exc

    if response is None or "claims" not in response:
        raise _unauthorized("Invalid or expired token")

    claims = response["claims"]

    user_id = claims.get("sub")

    if not user_id:
        raise _unauthorized("Token missing user identity")

    return {
        "id": user_id,
        "email": claims.get("email"),
        "claims": claims,
    }


def require_role(*roles: str):

    async def role_dependency(
        current_user=Depends(get_current_user),
        pool: AsyncConnectionPool = Depends(get_db),
    ):
        async with pool.connection() as conn:
            async with conn.cursor() as cursor:
                user_role = await auth_service.get_user_role(
                    cursor,
                    user_id=current_user["id"],
                )

        if user_role is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="User profile not found",
            )

        if user_role not in roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Insufficient permissions",
            )

        return {
            **current_user,
            "role": user_role,
        }

    return role_dependency
