"""Regression tests for the T-19.2 shared-session lifecycle liveness guard."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
import threading

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import tests.conftest as test_conftest


class _FakePool:
    def __init__(self, *, closed: bool = False) -> None:
        self.closed = closed


class _FakeExecutor:
    def __init__(self, *, closed: bool = False) -> None:
        self.closed = closed


class _FakeLimiters:
    def __init__(self, *, shutting_down: bool = False) -> None:
        self.shutting_down = threading.Event()
        if shutting_down:
            self.shutting_down.set()


def _make_isolated_lifespan_app(
    *,
    include_checkpoint: bool = True,
    include_limiters: bool = True,
    include_auth: bool = True,
):
    auth_mod = SimpleNamespace(_auth_executor=_FakeExecutor() if include_auth else None)

    @asynccontextmanager
    async def _lifespan(target_app: FastAPI):
        target_app.state.db = _FakePool()
        if include_checkpoint:
            target_app.state.chat_graph = SimpleNamespace(pool=_FakePool())
        if include_limiters:
            target_app.state.provider_limiters = _FakeLimiters()
        try:
            yield
        finally:
            target_app.state.db.closed = True
            if include_checkpoint:
                target_app.state.chat_graph.pool.closed = True
            if include_limiters:
                target_app.state.provider_limiters.shutting_down.set()
            if include_auth and auth_mod._auth_executor is not None:
                auth_mod._auth_executor.closed = True

    isolated_app = FastAPI(lifespan=_lifespan)
    return isolated_app, auth_mod


def test_healthy_shared_resources_pass_guard():
    isolated_app, auth_mod = _make_isolated_lifespan_app()
    guard = test_conftest._SharedLifecycleGuard()

    with TestClient(isolated_app) as test_client:
        guard.capture(isolated_app, test_client, auth_module=auth_mod)
        guard.check("tests/test_sample.py::test_ok", phase="setup")
        guard.check("tests/test_sample.py::test_ok", phase="teardown")
        guard.clear()


def test_normal_session_teardown_is_permitted():
    isolated_app, auth_mod = _make_isolated_lifespan_app()
    guard = test_conftest._SharedLifecycleGuard()

    with TestClient(isolated_app) as test_client:
        guard.capture(isolated_app, test_client, auth_module=auth_mod)
        guard.check("tests/test_sample.py::test_ok", phase="teardown")
        # Clear before exiting lifespan, matching conftest.client teardown order.
        guard.clear()

    # Post-teardown checks after clear() are no-ops even though resources closed.
    assert isolated_app.state.db.closed is True
    assert auth_mod._auth_executor.closed is True
    guard.check("tests/test_sample.py::test_after_session", phase="setup")


def test_closed_database_pool_is_detected_with_diagnostic():
    isolated_app, auth_mod = _make_isolated_lifespan_app()
    guard = test_conftest._SharedLifecycleGuard()

    with TestClient(isolated_app) as test_client:
        guard.capture(isolated_app, test_client, auth_module=auth_mod)
        try:
            isolated_app.state.db.closed = True
            with pytest.raises(pytest.fail.Exception) as exc_info:
                guard.check("tests/test_sample.py::test_closes_db", phase="teardown")
            message = str(exc_info.value)
            assert "app.state.db" in message
            assert "Database pool" in message
            assert "tests/test_sample.py::test_closes_db" in message
            assert "session-scoped client fixture" in message
        finally:
            guard.clear()


def test_closed_auth_executor_is_detected_with_diagnostic():
    isolated_app, auth_mod = _make_isolated_lifespan_app()
    guard = test_conftest._SharedLifecycleGuard()

    with TestClient(isolated_app) as test_client:
        guard.capture(isolated_app, test_client, auth_module=auth_mod)
        try:
            auth_mod._auth_executor.closed = True
            with pytest.raises(pytest.fail.Exception) as exc_info:
                guard.check("tests/test_sample.py::test_closes_auth", phase="teardown")
            message = str(exc_info.value)
            assert "_auth_executor" in message
            assert "Authentication executor" in message
            assert "tests/test_sample.py::test_closes_auth" in message
        finally:
            guard.clear()


def test_closed_checkpoint_pool_is_detected_with_diagnostic():
    isolated_app, auth_mod = _make_isolated_lifespan_app()
    guard = test_conftest._SharedLifecycleGuard()

    with TestClient(isolated_app) as test_client:
        guard.capture(isolated_app, test_client, auth_module=auth_mod)
        try:
            isolated_app.state.chat_graph.pool.closed = True
            with pytest.raises(pytest.fail.Exception) as exc_info:
                guard.check("tests/test_sample.py::test_closes_cp", phase="teardown")
            message = str(exc_info.value)
            assert "Checkpoint connection pool" in message
            assert "app.state.chat_graph.pool" in message
            assert "tests/test_sample.py::test_closes_cp" in message
        finally:
            guard.clear()


def test_unexpected_resource_replacement_is_detected():
    isolated_app, auth_mod = _make_isolated_lifespan_app()
    guard = test_conftest._SharedLifecycleGuard()

    with TestClient(isolated_app) as test_client:
        guard.capture(isolated_app, test_client, auth_module=auth_mod)
        try:
            isolated_app.state.db = _FakePool(closed=False)
            with pytest.raises(pytest.fail.Exception) as exc_info:
                guard.check("tests/test_sample.py::test_replaces_db", phase="teardown")
            message = str(exc_info.value)
            assert "replaced unexpectedly" in message
            assert "app.state.db" in message
            assert "tests/test_sample.py::test_replaces_db" in message
        finally:
            guard.clear()


def test_duplicate_fault_is_not_re_reported_as_new_offender():
    isolated_app, auth_mod = _make_isolated_lifespan_app()
    guard = test_conftest._SharedLifecycleGuard()

    with TestClient(isolated_app) as test_client:
        guard.capture(isolated_app, test_client, auth_module=auth_mod)
        try:
            isolated_app.state.db.closed = True
            with pytest.raises(pytest.fail.Exception):
                guard.check("tests/test_sample.py::test_first_offender", phase="teardown")

            with pytest.raises(pytest.fail.Exception) as exc_info:
                guard.check("tests/test_sample.py::test_victim", phase="setup")
            message = str(exc_info.value)
            assert "already violated by tests/test_sample.py::test_first_offender" in message
            assert "Shared application lifecycle violation:" not in message
        finally:
            guard.clear()


def test_optional_or_absent_resources_do_not_produce_false_failures():
    isolated_app, auth_mod = _make_isolated_lifespan_app(
        include_checkpoint=False,
        include_limiters=False,
        include_auth=False,
    )
    guard = test_conftest._SharedLifecycleGuard()

    with TestClient(isolated_app) as test_client:
        guard.capture(isolated_app, test_client, auth_module=auth_mod)
        guard.check("tests/test_sample.py::test_optional_absent", phase="setup")
        guard.check("tests/test_sample.py::test_optional_absent", phase="teardown")
        guard.clear()


def test_independent_app_instance_is_unaffected():
    isolated_app, auth_mod = _make_isolated_lifespan_app()
    other_app = FastAPI()
    guard = test_conftest._SharedLifecycleGuard()

    with TestClient(isolated_app) as test_client:
        guard.capture(isolated_app, test_client, auth_module=auth_mod)
        try:
            # Mutating an independent FastAPI instance has no effect on the guarded app.
            other_app.state.db = _FakePool(closed=True)
            with TestClient(other_app):
                pass
            guard.check("tests/test_sample.py::test_independent", phase="teardown")
        finally:
            guard.clear()


def test_tests_without_shared_client_fixture_are_unaffected(request):
    # This test does not request `client` from conftest.py, so the guard skips it
    # whether or not the session-scoped `client` fixture is already active.
    assert "client" not in request.fixturenames


def test_fixture_integration_with_shadowed_client_fixture(monkeypatch):
    """A module-local `client` fixture that shadows conftest.client is ignored."""
    isolated_app, auth_mod = _make_isolated_lifespan_app()
    guard = test_conftest._SharedLifecycleGuard()
    shadow_client = TestClient(FastAPI())

    with TestClient(isolated_app) as session_client:
        guard.capture(isolated_app, session_client, auth_module=auth_mod)
        try:
            monkeypatch.setattr(test_conftest, "_shared_lifecycle_guard", guard)
            fake_request = SimpleNamespace(
                fixturenames=["client"],
                node=SimpleNamespace(nodeid="tests/test_shadow.py::test_shadow"),
                getfixturevalue=lambda name: shadow_client,
            )
            gen = test_conftest.guard_shared_app_lifecycle.__wrapped__(fake_request)
            next(gen)
            # Even if the isolated app's db is closed, the shadowed client test is not guarded.
            isolated_app.state.db.closed = True
            with pytest.raises(StopIteration):
                next(gen)
        finally:
            guard.clear()


def test_fixture_integration_catches_violation_on_shared_client(monkeypatch):
    """guard_shared_app_lifecycle detects premature closure when shared client is active."""
    isolated_app, auth_mod = _make_isolated_lifespan_app()
    guard = test_conftest._SharedLifecycleGuard()

    with TestClient(isolated_app) as session_client:
        guard.capture(isolated_app, session_client, auth_module=auth_mod)
        try:
            monkeypatch.setattr(test_conftest, "_shared_lifecycle_guard", guard)
            fake_request = SimpleNamespace(
                fixturenames=["client"],
                node=SimpleNamespace(nodeid="tests/test_shared.py::test_corrupts_pool"),
                getfixturevalue=lambda name: session_client,
            )
            gen = test_conftest.guard_shared_app_lifecycle.__wrapped__(fake_request)
            next(gen)
            isolated_app.state.db.closed = True
            with pytest.raises(pytest.fail.Exception) as exc_info:
                next(gen)
            assert "tests/test_shared.py::test_corrupts_pool (teardown)" in str(exc_info.value)
            assert "app.state.db" in str(exc_info.value)
        finally:
            guard.clear()
