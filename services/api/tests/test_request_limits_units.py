"""Phase 14.2: received-byte, duplicate-key and depth limits at the edge."""

import asyncio
import json
import uuid

import pytest
from fastapi import APIRouter, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.testclient import TestClient

from app.core import request_limits
from app.core.config import settings
from app.core.observability import ProviderMetrics
from app.core.request_limits import MAX_JSON_DEPTH, RequestLimitMiddleware
from app.routers.admin import BoundedFormRoute
from app.schemas.chat import ChatMessageIn
from app.schemas.escalations import EscalationRejectIn
from app.schemas.rag import RagQueryIn
from app.schemas.ticket_handoff import (
    AdminTicketMessageIn,
    ReturnToAiIn,
    TakeoverIn,
)
from app.schemas.tickets import TicketCreateIn, TicketReplyIn

JSON_LIMIT = 1024
MULTIPART_LIMIT = 64 * 1024
JSON_HEADERS = {"content-type": "application/json"}


def _app() -> FastAPI:
    app = FastAPI()
    router = APIRouter(route_class=BoundedFormRoute)
    app.add_middleware(
        RequestLimitMiddleware,
        json_limit=JSON_LIMIT,
        multipart_limit=MULTIPART_LIMIT,
        multipart_paths=("/upload", "/bounded"),
    )

    @router.post("/json")
    async def echo(body: dict):
        return body

    @router.post("/upload")
    async def upload(
        file: UploadFile = File(...),
        visibility: str = Form("public"),
    ):
        return {"size": len(await file.read()), "visibility": visibility}

    @router.post("/bounded")
    async def bounded(request: Request):
        form = await request.form()
        return {"files": len(form.getlist("file")), "fields": len(form)}

    app.include_router(router)
    return app


@pytest.fixture
def registry(monkeypatch):
    fresh = ProviderMetrics()
    monkeypatch.setattr(request_limits, "provider_metrics", fresh)
    return fresh


@pytest.fixture
def client():
    return TestClient(_app())


def _nested(depth: int) -> str:
    value: object = "leaf"

    for _ in range(depth):
        value = {"a": value}

    return json.dumps(value)


def _reasons(registry) -> list[str]:
    entries = registry.snapshot().counters.get("guardrail_request_rejections_total", [])
    return sorted(entry["labels"]["reason"] for entry in entries)


class TestBodyCeiling:
    def test_body_at_the_limit_is_accepted(self, client):
        body = '{"a":"' + "x" * (JSON_LIMIT - 8) + '"}'
        assert len(body.encode()) == JSON_LIMIT

        response = client.post("/json", content=body, headers=JSON_HEADERS)

        assert response.status_code == 200

    def test_one_byte_over_the_limit_is_rejected(self, client, registry):
        body = '{"a":"' + "x" * (JSON_LIMIT - 7) + '"}'
        assert len(body.encode()) == JSON_LIMIT + 1

        response = client.post("/json", content=body, headers=JSON_HEADERS)

        assert response.status_code == 413
        assert response.json() == {"detail": "Request body is too large"}
        assert "x" not in response.text
        assert _reasons(registry) == ["body_too_large"]

    def test_non_json_body_is_bounded_too(self, client, registry):
        response = client.post(
            "/json",
            content=b"x" * (JSON_LIMIT + 1),
            headers={"content-type": "text/plain"},
        )

        assert response.status_code == 413
        assert _reasons(registry) == ["body_too_large"]

    def test_multipart_over_the_limit_is_rejected(self, client, registry):
        response = client.post(
            "/upload",
            files={
                "file": (
                    "x.pdf",
                    b"%PDF-1.4\n" + b"0" * MULTIPART_LIMIT,
                    "application/pdf",
                )
            },
        )

        assert response.status_code == 413
        assert _reasons(registry) == ["body_too_large"]

    def test_multipart_within_the_limit_is_accepted(self, client):
        response = client.post(
            "/upload",
            files={"file": ("x.pdf", b"%PDF-1.4", "application/pdf")},
            data={"visibility": "internal"},
        )

        assert response.status_code == 200
        assert response.json() == {"size": 8, "visibility": "internal"}

    def test_a_non_upload_route_cannot_buy_the_multipart_ceiling(
        self, client, registry
    ):
        payload = (
            b'--b\r\nContent-Disposition: form-data; name="file"; '
            b'filename="x.pdf"\r\nContent-Type: application/pdf\r\n\r\n'
            + b"x" * (JSON_LIMIT + 1)
            + b"\r\n--b--\r\n"
        )

        response = client.post(
            "/json",
            content=payload,
            headers={"content-type": "multipart/form-data; boundary=b"},
        )

        assert response.status_code == 413
        assert _reasons(registry) == ["body_too_large"]


class TestJsonStructure:
    def test_duplicate_top_level_key_is_rejected(self, client, registry):
        response = client.post(
            "/json", content='{"a":"1","a":"2"}', headers=JSON_HEADERS
        )

        assert response.status_code == 400
        assert response.json() == {"detail": "Request body is invalid"}
        assert _reasons(registry) == ["duplicate_key"]

    def test_duplicate_key_inside_a_nested_object_is_rejected(self, client):
        body = '{"a":[{"b":1,"b":2}]}'

        assert (
            client.post("/json", content=body, headers=JSON_HEADERS).status_code
            == 400
        )

    def test_duplicate_key_after_an_escaped_key_is_rejected(self, client):
        body = '{"\\u0061":1,"a":2}'

        assert (
            client.post("/json", content=body, headers=JSON_HEADERS).status_code
            == 400
        )

    def test_the_depth_limit_is_inclusive(self, client):
        body = _nested(MAX_JSON_DEPTH)

        assert (
            client.post("/json", content=body, headers=JSON_HEADERS).status_code
            == 200
        )

    def test_one_level_deeper_is_rejected(self, client, registry):
        body = _nested(MAX_JSON_DEPTH + 1)

        response = client.post("/json", content=body, headers=JSON_HEADERS)

        assert response.status_code == 400
        assert _reasons(registry) == ["excessive_depth"]

    def test_malformed_json_keeps_the_existing_error(self, client, registry):
        response = client.post("/json", content="{", headers=JSON_HEADERS)

        assert response.status_code == 422
        assert _reasons(registry) == []

    def test_nan_and_infinity_are_rejected_as_invalid(self, client, registry):
        for constant in ("NaN", "Infinity", "-Infinity"):
            response = client.post(
                "/json",
                content='{"a":' + constant + "}",
                headers=JSON_HEADERS,
            )

            assert response.status_code == 400
            assert response.json() == {"detail": "Request body is invalid"}

        assert _reasons(registry) == ["invalid_constant"]

    def test_invalid_utf8_keeps_the_sanitized_parse_error(self, client, registry):
        response = client.post(
            "/json", content=b'{"a":"\xff"}', headers=JSON_HEADERS
        )

        assert response.status_code == 400
        assert response.json() == {"detail": "There was an error parsing the body"}
        assert _reasons(registry) == []

    def test_a_json_suffix_media_type_gets_the_same_structure_checks(self, client, registry):
        response = client.post(
            "/json",
            content='{"a":1,"a":2}',
            headers={"content-type": "application/vnd.api+json"},
        )

        assert response.status_code == 400
        assert _reasons(registry) == ["duplicate_key"]

    def test_a_misleading_content_type_stays_bounded_not_parsed(self, client, registry):
        # FastAPI only parses application/*json, so a text/plain body is
        # opaque bytes. It is still subject to the ceiling and is never
        # treated as a form.
        response = client.post(
            "/json",
            content=b"x" * (JSON_LIMIT + 1),
            headers={"content-type": "text/plain"},
        )

        assert response.status_code == 413
        assert _reasons(registry) == ["body_too_large"]

    def test_an_unsupported_content_encoding_is_not_decompressed(self, client, registry):
        response = client.post(
            "/json",
            content=b"\x1f\x8b\x08\x00compressed",
            headers={"content-type": "application/json", "content-encoding": "gzip"},
        )

        # No decompression is attempted, so an encoded body is just an
        # unparseable body. A zip bomb cannot expand here.
        assert response.status_code == 400
        assert _reasons(registry) == []

    def test_list_nesting_is_depth_bounded_too(self, client, registry):
        body = "[" * (MAX_JSON_DEPTH + 1) + "]" * (MAX_JSON_DEPTH + 1)

        response = client.post("/json", content=body, headers=JSON_HEADERS)

        assert response.status_code == 400
        assert _reasons(registry) == ["excessive_depth"]

    def test_nesting_beyond_python_recursion_is_a_structure_rejection(self):
        rejection = request_limits._validate_json(
            b"[" * 2000 + b"]" * 2000
        )

        assert rejection is not None
        assert rejection.reason == "excessive_depth"
        assert rejection.status == 400


class TestMultipartStructure:
    def test_more_than_one_file_is_rejected(self, client):
        response = client.post(
            "/bounded",
            files=[
                ("file", ("a.pdf", b"%PDF-1.4", "application/pdf")),
                ("file", ("b.pdf", b"%PDF-1.4", "application/pdf")),
            ],
        )

        assert response.status_code == 400
        assert response.json() == {"detail": "There was an error parsing the body"}

    def test_one_file_with_form_fields_is_accepted(self, client):
        response = client.post(
            "/bounded",
            files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")},
            data={"visibility": "public"},
        )

        assert response.status_code == 200
        assert response.json() == {"files": 1, "fields": 2}

    def test_more_than_four_form_fields_is_rejected(self, client):
        response = client.post(
            "/bounded",
            files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")},
            data={f"field{index}": "x" for index in range(5)},
        )

        assert response.status_code == 400
        assert response.json() == {"detail": "There was an error parsing the body"}

    def test_an_oversized_non_file_part_is_rejected(self, client):
        response = client.post(
            "/bounded",
            files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")},
            data={"note": "x" * (8 * 1024 + 1)},
        )

        assert response.status_code == 400
        assert response.json() == {"detail": "There was an error parsing the body"}


class TestSpoolingAndCleanup:
    """Chunked multipart spools to disk, and every exit closes it."""

    def _run(self, monkeypatch, frames, downstream, *, limit=MULTIPART_LIMIT):
        created = []
        real = request_limits.SpooledTemporaryFile

        def factory(*args, **kwargs):
            spool = real(*args, **kwargs)
            created.append(spool)
            return spool

        monkeypatch.setattr(request_limits, "SpooledTemporaryFile", factory)
        middleware = RequestLimitMiddleware(
            downstream,
            json_limit=JSON_LIMIT,
            multipart_limit=limit,
            multipart_paths=("/upload",),
        )
        sent = []

        async def send(message):
            sent.append(message)

        iterator = iter(frames)

        async def receive():
            return next(iterator)

        scope = {
            "type": "http",
            "path": "/upload",
            "headers": [(b"content-type", b"multipart/form-data; boundary=b")],
        }

        asyncio.run(middleware(scope, receive, send))
        return created, sent

    def test_the_in_memory_threshold_is_one_mib(self):
        assert request_limits._SPOOL_IN_MEMORY == 1024 * 1024

    def test_a_successful_chunked_upload_closes_its_spool(self, monkeypatch):
        forwarded = []

        async def downstream(scope, receive, send):
            forwarded.append(scope["path"])

            while True:
                message = await receive()
                if not message.get("more_body", False):
                    break

        created, sent = self._run(
            monkeypatch,
            [
                {"type": "http.request", "body": b"x" * 10, "more_body": True},
                {"type": "http.request", "body": b"y" * 10, "more_body": False},
            ],
            downstream,
        )

        assert forwarded == ["/upload"]
        assert sent == []
        assert len(created) == 1
        assert created[0].closed
        assert getattr(created[0]._file, "name", None) is None

    def test_the_spool_rolls_to_disk_above_one_mib(self, monkeypatch):
        async def downstream(scope, receive, send):
            while True:
                message = await receive()
                if not message.get("more_body", False):
                    break

        created, _ = self._run(
            monkeypatch,
            [
                {
                    "type": "http.request",
                    "body": b"x" * (1024 * 1024),
                    "more_body": True,
                },
                {"type": "http.request", "body": b"y" * 10, "more_body": False},
            ],
            downstream,
            limit=2 * 1024 * 1024,
        )

        assert created[0].closed
        assert getattr(created[0]._file, "name", None) is not None

    def test_an_oversized_chunked_upload_closes_its_spool(self, monkeypatch):
        forwarded = []

        async def downstream(scope, receive, send):
            forwarded.append(scope["path"])

        created, sent = self._run(
            monkeypatch,
            [
                {"type": "http.request", "body": b"x" * 5000, "more_body": False},
            ],
            downstream,
            limit=4096,
        )

        assert forwarded == []
        assert sent[0]["status"] == 413
        assert created[0].closed

    def test_a_disconnect_closes_its_spool_and_sends_nothing(self, monkeypatch):
        forwarded = []

        async def downstream(scope, receive, send):
            forwarded.append(scope["path"])

        created, sent = self._run(
            monkeypatch,
            [
                {"type": "http.request", "body": b"x" * 10, "more_body": True},
                {"type": "http.disconnect"},
            ],
            downstream,
        )

        assert forwarded == []
        assert sent == []
        assert created[0].closed

    def test_a_cancelled_read_closes_its_spool(self, monkeypatch):
        created = []
        real = request_limits.SpooledTemporaryFile

        def factory(*args, **kwargs):
            spool = real(*args, **kwargs)
            created.append(spool)
            return spool

        monkeypatch.setattr(request_limits, "SpooledTemporaryFile", factory)

        async def downstream(scope, receive, send):
            raise AssertionError("downstream must not run")

        async def receive():
            raise asyncio.CancelledError

        async def send(message):
            raise AssertionError("no response on cancellation")

        middleware = RequestLimitMiddleware(
            downstream,
            json_limit=JSON_LIMIT,
            multipart_limit=MULTIPART_LIMIT,
            multipart_paths=("/upload",),
        )
        scope = {
            "type": "http",
            "path": "/upload",
            "headers": [(b"content-type", b"multipart/form-data; boundary=b")],
        }

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(middleware(scope, receive, send))

        assert created[0].closed

    def test_a_downstream_parse_failure_closes_its_spool(self, monkeypatch):
        created = []
        real = request_limits.SpooledTemporaryFile

        def factory(*args, **kwargs):
            spool = real(*args, **kwargs)
            created.append(spool)
            return spool

        monkeypatch.setattr(request_limits, "SpooledTemporaryFile", factory)

        async def downstream(scope, receive, send):
            raise HTTPException(status_code=400, detail="parse failure")

        async def receive():
            return {"type": "http.request", "body": b"x" * 10, "more_body": False}

        async def send(message):
            raise AssertionError("no response when the handler rejects")

        middleware = RequestLimitMiddleware(
            downstream,
            json_limit=JSON_LIMIT,
            multipart_limit=MULTIPART_LIMIT,
            multipart_paths=("/upload",),
        )
        scope = {
            "type": "http",
            "path": "/upload",
            "headers": [(b"content-type", b"multipart/form-data; boundary=b")],
        }

        with pytest.raises(HTTPException):
            asyncio.run(middleware(scope, receive, send))

        assert created[0].closed


class TestEndpointSizeCompatibility:
    """Every admitted body's worst-case JSON fits the 64 KiB ceiling.

    ``ensure_ascii=True`` is the most expensive encoding and is what the
    middleware actually validates, so these payloads are upper bounds.
    """

    def test_ticket_creation_worst_case_fits(self):
        payload = {
            "subject": "\U0001f600" * 200,
            "description": "\U0001f600" * 5000,
            "order_id": None,
            "client_request_id": None,
        }
        body = json.dumps(payload, ensure_ascii=True).encode("utf-8")

        assert len(body) <= settings.max_json_body_bytes
        TicketCreateIn.model_validate(payload)

    def test_rag_query_worst_case_fits(self):
        query = "\U0001f600" * 800
        assert len(query.encode("utf-8")) == 3200
        body = json.dumps({"query": query}, ensure_ascii=True).encode("utf-8")

        assert len(body) <= settings.max_json_body_bytes
        RagQueryIn.model_validate({"query": query})

    def test_chat_and_reply_worst_case_fits(self):
        text = "\U0001f600" * 800
        client_id = str(uuid.uuid4())

        chat_payload = {"client_message_id": client_id, "message": text}
        assert (
            len(json.dumps(chat_payload, ensure_ascii=True).encode("utf-8"))
            <= settings.max_json_body_bytes
        )
        ChatMessageIn.model_validate(chat_payload)

        reply_payload = {
            "client_message_id": client_id,
            "in_reply_to_message_id": str(uuid.uuid4()),
            "content": text,
        }
        assert (
            len(json.dumps(reply_payload, ensure_ascii=True).encode("utf-8"))
            <= settings.max_json_body_bytes
        )
        TicketReplyIn.model_validate(reply_payload)

        admin_payload = {
            "expected_state": "a" * 64,
            "client_request_id": client_id,
            "visibility": "customer",
            "content": text,
        }
        assert (
            len(json.dumps(admin_payload, ensure_ascii=True).encode("utf-8"))
            <= settings.max_json_body_bytes
        )
        AdminTicketMessageIn.model_validate(admin_payload)

    def test_handoff_and_decision_worst_case_fits(self):
        client_id = str(uuid.uuid4())
        reason = "\u00e9" * 500

        decision = {
            "expected_fingerprint": "a" * 64,
            "client_request_id": client_id,
            "reason": reason,
        }
        assert (
            len(json.dumps(decision, ensure_ascii=True).encode("utf-8"))
            <= settings.max_json_body_bytes
        )
        EscalationRejectIn.model_validate(decision)

        takeover = {
            "expected_state": "a" * 64,
            "client_request_id": client_id,
            "reason": reason,
        }
        assert (
            len(json.dumps(takeover, ensure_ascii=True).encode("utf-8"))
            <= settings.max_json_body_bytes
        )
        TakeoverIn.model_validate(takeover)

        return_to_ai = {
            "expected_state": "a" * 64,
            "client_request_id": client_id,
            "reason_code": "handoff_complete",
            "note": reason,
            "input_message_id": str(uuid.uuid4()),
        }
        assert (
            len(json.dumps(return_to_ai, ensure_ascii=True).encode("utf-8"))
            <= settings.max_json_body_bytes
        )
        ReturnToAiIn.model_validate(return_to_ai)

    def test_the_multipart_ceiling_leaves_room_for_the_document_cap(self):
        # 20 MiB document + 8 KiB form part + envelope headroom.
        assert (
            20 * 1024 * 1024 + 8 * 1024 + 1024
            <= settings.max_multipart_body_bytes
        )


class TestCancellation:
    def test_disconnect_mid_body_is_not_forwarded(self):
        forwarded = []

        async def app(scope, receive, send):
            forwarded.append(scope)

        middleware = RequestLimitMiddleware(
            app, json_limit=JSON_LIMIT, multipart_limit=MULTIPART_LIMIT
        )
        sent = []

        async def send(message):
            sent.append(message)

        messages = iter(
            [
                {"type": "http.request", "body": b"x" * 10, "more_body": True},
                {"type": "http.disconnect"},
            ]
        )

        async def receive():
            return next(messages)

        scope = {"type": "http", "headers": [(b"content-type", b"application/json")]}

        asyncio.run(middleware(scope, receive, send))

        assert forwarded == []
        assert sent == []

def test_the_document_upload_router_uses_the_bounded_parser():
    from app.routers import admin

    assert admin.router.route_class is BoundedFormRoute
