"""Phase 6.11 authentication reliability unit tests (offline).

The real Supabase Auth service is never contacted. These tests pin the
client-reuse, transport-timeout, bounded-admission, cancellation, and
error-classification contracts added in Phase 6.11.
"""

import asyncio
import json
import logging
import socket
import threading
import time
from types import SimpleNamespace

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.security import HTTPAuthorizationCredentials
from supabase import ClientOptions, create_client
from supabase_auth.errors import (
    AuthApiError,
    AuthInvalidJwtError,
    AuthRetryableError,
)

from app import auth as app_auth
from app.core.bounded_executor import BoundedExecutor


def _credentials(token: str) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="bearer", credentials=token)


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _reset_auth_state():
    prev_executor = app_auth._auth_executor
    prev_client = app_auth._auth_client
    app_auth._auth_executor = None
    app_auth._auth_client = None
    try:
        yield
    finally:
        executor = app_auth._auth_executor
        app_auth._auth_executor = prev_executor
        if executor is not None and executor is not prev_executor:
            try:
                asyncio.run(executor.aclose(timeout=1))
            except Exception:
                pass

        client = app_auth._auth_client
        if client is not None and client is not prev_client:
            try:
                app_auth.close_auth_client()
            except Exception:
                pass
        app_auth._auth_client = prev_client


class _FakeAuth:
    def __init__(self, *, delay=0.0, error=None):
        self.delay = delay
        self.error = error
        self.calls: list[str] = []
        self._lock = threading.Lock()

    def get_claims(self, token):
        with self._lock:
            self.calls.append(token)

        if self.delay:
            time.sleep(self.delay)

        if self.error is not None:
            raise self.error

        user = token.removeprefix("token-")

        return {
            "claims": {
                "sub": f"user-{user}",
                "email": f"user-{user}@example.com",
            }
        }


def _fake_client(fake_auth: _FakeAuth):
    return SimpleNamespace(auth=fake_auth)


class TestClientReuse:
    def test_real_auth_http_read_timeout(self):
        token = jwt.encode(
            {"sub": "test-user", "exp": int(time.time()) + 60},
            "test-secret-with-at-least-32-bytes",
            algorithm="HS256",
        )
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(2)
            received = threading.Event()
            release = threading.Event()

            def stall():
                connection, _ = listener.accept()
                with connection:
                    connection.settimeout(2)
                    if connection.recv(4096):
                        received.set()
                    release.wait(2)

            server = threading.Thread(target=stall)
            server.start()
            client = app_auth._build_auth_client(
                f"http://127.0.0.1:{listener.getsockname()[1]}", "test-key", 0.2
            )
            try:
                with pytest.raises(httpx.ReadTimeout):
                    client.auth.get_claims(token)
                assert received.is_set()
            finally:
                release.set()
                client.auth.close()
                server.join(2)

    def test_real_claims_keep_concurrent_identities_and_reuse_jwks(self, monkeypatch):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
        jwk["kid"] = "test-signing-key"
        paths = []

        def handler(request):
            paths.append(request.url.path)
            assert request.extensions["timeout"]["read"] == 2.5
            return httpx.Response(200, json={"keys": [jwk]})

        with httpx.Client(transport=httpx.MockTransport(handler), timeout=2.5) as transport:
            client = create_client(
                "http://localhost:54321",
                "test-key",
                options=ClientOptions(
                    httpx_client=transport, persist_session=False, auto_refresh_token=False
                ),
            )
            monkeypatch.setattr(app_auth, "get_auth_client", lambda: client)
            tokens = [
                jwt.encode(
                    {"sub": f"user-{index}", "exp": int(time.time()) + 60, "email": "private@example.test"},
                    key,
                    algorithm="RS256",
                    headers={"kid": jwk["kid"]},
                )
                for index in range(9)
            ]

            async def scenario():
                assert await app_auth.get_current_user(_credentials(tokens[0])) == {"id": "user-0"}
                results = await asyncio.gather(
                    *(app_auth.get_current_user(_credentials(token)) for token in tokens[1:])
                )
                assert [result["id"] for result in results] == [
                    f"user-{index}" for index in range(1, 9)
                ]
                malformed = jwt.encode({"sub": "no-expiration"}, key, algorithm="RS256")
                with pytest.raises(app_auth.HTTPException) as caught:
                    await app_auth.get_current_user(_credentials(malformed))
                assert caught.value.status_code == 401

            _run(scenario())

        assert paths == ["/auth/v1/.well-known/jwks.json"]

    def test_client_is_reused_across_calls(self):
        first = app_auth.get_auth_client()
        second = app_auth.get_auth_client()

        assert first is second

    def test_transport_timeout_is_configured_on_the_http_client(self):
        client = app_auth._build_auth_client(
            "http://127.0.0.1:54321", "test-key", 2.5
        )

        timeout = client.auth._http_client.timeout

        assert isinstance(timeout, httpx.Timeout)
        assert timeout.connect == 2.5
        assert timeout.read == 2.5
        assert timeout.write == 2.5
        assert timeout.pool == 2.5

        client.auth.close()

    def test_client_close_resets_the_cache(self):
        first = app_auth.get_auth_client()
        app_auth.close_auth_client()

        assert app_auth._auth_client is None
        assert first is not app_auth.get_auth_client()


class TestBoundedVerification:
    def test_concurrent_tokens_keep_their_own_identity(self, monkeypatch):
        fake = _FakeAuth(delay=0.02)
        monkeypatch.setattr(app_auth, "get_auth_client", lambda: _fake_client(fake))

        tokens = [f"token-{index}" for index in range(8)]

        async def scenario():
            return await asyncio.gather(
                *(
                    app_auth.get_current_user(_credentials(token))
                    for token in tokens
                )
            )

        results = _run(scenario())

        assert [result["id"] for result in results] == [
            f"user-{index}" for index in range(8)
        ]
        assert sorted(fake.calls) == sorted(tokens)

    def test_verification_runs_off_the_loop_thread(self, monkeypatch):
        seen: list[int] = []

        class ThreadRecordingAuth:
            def get_claims(self, token):
                seen.append(threading.get_ident())
                return {"claims": {"sub": "user-1"}}

        monkeypatch.setattr(
            app_auth,
            "get_auth_client",
            lambda: SimpleNamespace(auth=ThreadRecordingAuth()),
        )

        async def scenario():
            loop_thread = threading.get_ident()
            await app_auth.get_current_user(_credentials("token-1"))
            return loop_thread

        loop_thread = _run(scenario())

        assert seen and seen[0] != loop_thread

    def test_verification_timeout_returns_503(self, monkeypatch):
        monkeypatch.setattr(
            app_auth.settings, "auth_verification_timeout_seconds", 0.05
        )
        monkeypatch.setattr(
            app_auth, "get_auth_client", lambda: _fake_client(_FakeAuth(delay=0.3))
        )

        with pytest.raises(app_auth.HTTPException) as caught:
            _run(app_auth.get_current_user(_credentials("token-1")))

        assert caught.value.status_code == 503
        assert caught.value.detail == "Authentication service unavailable"
        assert caught.value.headers == {"Retry-After": "1"}

    def test_capacity_exhaustion_returns_503(self, monkeypatch):
        started = threading.Event()
        release = threading.Event()

        class BlockingAuth:
            def get_claims(self, token):
                started.set()
                release.wait(2)
                return {"claims": {"sub": "user-1"}}

        monkeypatch.setattr(
            app_auth,
            "get_auth_client",
            lambda: SimpleNamespace(auth=BlockingAuth()),
        )

        executor = BoundedExecutor(
            name="auth-test",
            max_workers=1,
            max_waiting=0,
            admission_timeout_seconds=0.05,
        )
        monkeypatch.setattr(app_auth, "get_auth_executor", lambda: executor)

        async def scenario():
            first = asyncio.create_task(
                app_auth.get_current_user(_credentials("token-1"))
            )
            assert await asyncio.to_thread(started.wait, 1)

            try:
                with pytest.raises(app_auth.HTTPException) as caught:
                    await app_auth.get_current_user(_credentials("token-2"))

                assert caught.value.status_code == 503
            finally:
                release.set()
                await first
                await executor.aclose()

        _run(scenario())

    def test_closed_executor_returns_503(self, monkeypatch):
        executor = BoundedExecutor(
            name="auth-test",
            max_workers=1,
            max_waiting=1,
            admission_timeout_seconds=0.05,
        )
        _run(executor.aclose())
        monkeypatch.setattr(app_auth, "get_auth_executor", lambda: executor)

        with pytest.raises(app_auth.HTTPException) as caught:
            _run(app_auth.get_current_user(_credentials("token-1")))

        assert caught.value.status_code == 503


class TestErrorClassification:
    @pytest.mark.parametrize(
        "error",
        [
            AuthInvalidJwtError("bad signature"),
            AuthApiError("invalid jwt", 401, "bad_jwt"),
            AuthApiError("user not found", 404, "user_not_found"),
        ],
    )
    def test_invalid_credentials_return_401(self, monkeypatch, error):
        monkeypatch.setattr(
            app_auth,
            "get_auth_client",
            lambda: _fake_client(_FakeAuth(error=error)),
        )

        with pytest.raises(app_auth.HTTPException) as caught:
            _run(app_auth.get_current_user(_credentials("token-1")))

        assert caught.value.status_code == 401
        assert caught.value.detail == "Invalid or expired token"
        assert caught.value.headers == {"WWW-Authenticate": "Bearer"}

    @pytest.mark.parametrize(
        "error",
        [
            AuthRetryableError("upstream", 503),
            AuthApiError("server error", 500, None),
            httpx.ConnectError("dns failure"),
        ],
    )
    def test_service_failures_return_503(self, monkeypatch, error):
        monkeypatch.setattr(
            app_auth,
            "get_auth_client",
            lambda: _fake_client(_FakeAuth(error=error)),
        )

        with pytest.raises(app_auth.HTTPException) as caught:
            _run(app_auth.get_current_user(_credentials("token-1")))

        assert caught.value.status_code == 503
        assert caught.value.detail == "Authentication service unavailable"

    def test_unexpected_error_returns_sanitized_500(self, monkeypatch, caplog):
        monkeypatch.setattr(
            app_auth,
            "get_auth_client",
            lambda: _fake_client(
                _FakeAuth(error=RuntimeError("secret-token-value"))
            ),
        )

        with caplog.at_level(logging.WARNING, logger="app.auth"):
            with pytest.raises(app_auth.HTTPException) as caught:
                _run(app_auth.get_current_user(_credentials("token-secret")))

        assert caught.value.status_code == 500
        assert caught.value.detail == "Authentication failed"
        assert "secret-token-value" not in caplog.text
        assert "token-secret" not in caplog.text

    def test_missing_subject_returns_401(self, monkeypatch):
        class NoSubjectAuth:
            def get_claims(self, token):
                return {"claims": {"email": "nobody@example.com"}}

        monkeypatch.setattr(
            app_auth,
            "get_auth_client",
            lambda: SimpleNamespace(auth=NoSubjectAuth()),
        )

        with pytest.raises(app_auth.HTTPException) as caught:
            _run(app_auth.get_current_user(_credentials("token-1")))

        assert caught.value.status_code == 401
        assert caught.value.detail == "Token missing user identity"


class TestShutdown:
    def test_active_verification_defers_client_close_past_grace(self, monkeypatch):
        started = threading.Event()
        release = threading.Event()
        closed = threading.Event()

        def get_claims(token):
            started.set()
            assert release.wait(2)
            assert not closed.is_set()
            return {"claims": {"sub": "user"}}

        monkeypatch.setattr(
            app_auth, "get_auth_client",
            lambda: SimpleNamespace(auth=SimpleNamespace(get_claims=get_claims)),
        )
        monkeypatch.setattr(app_auth, "close_auth_client", closed.set)
        monkeypatch.setattr(app_auth.settings, "auth_verification_timeout_seconds", 0.1)

        async def scenario():
            caller = asyncio.create_task(app_auth.get_current_user(_credentials("token")))
            try:
                assert await asyncio.to_thread(started.wait, 1)
                caller.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await caller
                await asyncio.wait_for(app_auth.close_auth_executor(), 0.5)
                assert not closed.is_set()
                assert app_auth.get_auth_executor().active == 1
            finally:
                release.set()
            assert await asyncio.to_thread(closed.wait, 1)

        _run(scenario())

    def test_closed_executor_refuses_new_verification(self, monkeypatch):
        monkeypatch.setattr(
            app_auth,
            "get_auth_client",
            lambda: _fake_client(_FakeAuth()),
        )

        async def scenario():
            await app_auth.get_current_user(_credentials("token-1"))
            await app_auth.close_auth_executor()

            with pytest.raises(app_auth.HTTPException) as caught:
                await app_auth.get_current_user(_credentials("token-2"))

            return caught.value

        error = _run(scenario())

        assert error.status_code == 503
        assert error.detail == "Authentication service unavailable"
