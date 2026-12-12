"""Phase 6.11: the SDK must not retry behind the application's back.

These tests drive a *real* ``google.genai.Client`` through an injected
``httpx.MockTransport``, so they observe actual HTTP attempts rather than
configuration values or private translator internals. The application
retry policy is configured to one attempt (or two) and the transport
counts requests: any hidden SDK retry would show up as extra requests.
"""

import json
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

from app.core.provider_retry import provider_failure_kind
from app.services.chat_intent import INSTRUCTION, RESPONSE_FORMAT, SCOPED_FORMATS
from app.services import embeddings as embeddings_module
from app.services import generation as generation_module
from app.services.embeddings import EmbeddingError, create_gemini_provider
from app.services.generation import (
    GenerationError,
    create_gemini_generation_provider,
)
from app.services.rag_prompt import build_rag_prompt


def _settings(**overrides):
    values = {
        "gemini_api_key": SecretStr("test-key"),
        "gemini_embedding_timeout_seconds": 5.0,
        "gemini_generation_timeout_seconds": 5.0,
        "gemini_generation_model": "gemini-test",
        "gemini_retry_max_attempts": 1,
        "gemini_shared_budget": False,
        "gemini_retry_initial_delay_seconds": 0.01,
        "gemini_retry_window_seconds": 5.0,
    }
    values.update(overrides)

    return SimpleNamespace(**values)


def _install_mock_transport(monkeypatch, requests, upstream_status=503):
    """Route the real SDK client through a counting failure transport."""
    from google import genai
    from google.genai import types

    real_client = genai.Client
    captured = {}

    def handler(request):
        requests.append(request.url.path)
        captured["body"] = json.loads(request.content)
        if upstream_status is None:
            raise httpx.ConnectError("simulated connection failure", request=request)

        return httpx.Response(
            upstream_status,
            json={
                "error": {
                    "code": upstream_status,
                    "message": "unavailable",
                    "status": "RESOURCE_EXHAUSTED" if upstream_status == 429 else "UNAVAILABLE",
                }
            },
        )

    def factory(*, api_key, http_options=None, **kwargs):
        captured["attempts"] = http_options.retry_options.attempts

        return real_client(
            api_key=api_key,
            http_options=types.HttpOptions(
                base_url="https://generativelanguage.googleapis.com",
                httpx_client=httpx.Client(
                    transport=httpx.MockTransport(handler),
                    timeout=5,
                ),
                retry_options=http_options.retry_options,
            ),
        )

    monkeypatch.setattr(genai, "Client", factory)

    return captured


def _prompt():
    return build_rag_prompt(
        "How do I return an order?",
        [
            {
                "id": "chunk-1",
                "document_id": "doc-1",
                "title": "Return Policy",
                "visibility": "public",
                "chunk_index": 0,
                "content": "Returns are accepted within 30 days.",
                "distance": 0.05,
            }
        ],
    )


@pytest.mark.parametrize(("upstream_status", "kind"), [
    (503, "provider_transient"),
    (429, "provider_rate_limited"),
    (None, "provider_transport"),
])
@pytest.mark.parametrize(("module", "factory", "error_type", "call"), [
    (embeddings_module, create_gemini_provider, EmbeddingError,
     lambda provider: provider.embed_query(["anything"])),
    (generation_module, create_gemini_generation_provider, GenerationError,
     lambda provider: provider.generate(_prompt())),
], ids=["embedding", "generation"])
def test_one_application_attempt_sends_one_sdk_request(
    monkeypatch, upstream_status, kind, module, factory, error_type, call
):
    requests = []
    captured = _install_mock_transport(monkeypatch, requests, upstream_status)
    monkeypatch.setattr(module, "get_settings", _settings)
    with pytest.raises(error_type) as caught:
        call(factory())

    assert captured["attempts"] == -1
    assert len(requests) == 1
    assert provider_failure_kind(caught.value) == kind


def test_classifier_makes_one_http_attempt_even_when_rag_retries_are_enabled(monkeypatch):
    requests = []
    captured = _install_mock_transport(monkeypatch, requests, upstream_status=429)
    monkeypatch.setattr(generation_module, "get_settings", lambda: _settings(gemini_retry_max_attempts=5))
    with pytest.raises(GenerationError) as caught:
        create_gemini_generation_provider().classify_intent(
            INSTRUCTION, "Synthetic policy question", "{}", RESPONSE_FORMAT, 128,
        )
    assert caught.value.stage == "rate_limited"
    assert captured["attempts"] == -1
    assert len(requests) == 5
    assert captured["body"]["response_format"] == RESPONSE_FORMAT


@pytest.mark.parametrize("intent", ["order", "ticket", "refund"])
def test_scoped_selection_sends_exact_closed_schema_with_one_attempt(monkeypatch, intent):
    requests = []
    captured = _install_mock_transport(monkeypatch, requests, upstream_status=429)
    monkeypatch.setattr(generation_module, "get_settings", lambda: _settings(gemini_retry_max_attempts=5))
    with pytest.raises(GenerationError) as caught:
        create_gemini_generation_provider().generate_memory(
            "Synthetic instruction", '{"question":"Synthetic"}', SCOPED_FORMATS[intent], 256, "business_selection",
        )
    assert caught.value.stage == "rate_limited"
    assert captured["attempts"] == -1
    assert len(requests) == 5
    assert captured["body"]["response_format"] == SCOPED_FORMATS[intent]
    assert captured["body"]["store"] is False


class TestEmbeddingSdkRetries:
    def test_application_retries_are_not_multiplied(self, monkeypatch):
        requests = []
        _install_mock_transport(monkeypatch, requests)
        monkeypatch.setattr(
            embeddings_module,
            "get_settings",
            lambda: _settings(gemini_retry_max_attempts=2),
        )

        provider = create_gemini_provider()

        with pytest.raises(EmbeddingError):
            provider.embed_query(["anything"])

        # Two application attempts, one HTTP request each.
        assert len(requests) == 2


class TestGenerationSdkRetries:
    def test_application_retries_are_not_multiplied(self, monkeypatch):
        requests = []
        _install_mock_transport(monkeypatch, requests)
        monkeypatch.setattr(
            generation_module,
            "get_settings",
            lambda: _settings(gemini_retry_max_attempts=2),
        )

        provider = create_gemini_generation_provider()

        with pytest.raises(GenerationError):
            provider.generate(_prompt())

        assert len(requests) == 2
