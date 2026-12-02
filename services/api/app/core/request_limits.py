"""Phase 14.2: bounded request bodies at the HTTP edge.

The limit is applied to bytes actually received, so a missing, forged or
chunked ``Content-Length`` cannot bypass it. JSON bodies are additionally
rejected for duplicate keys at any depth and for nesting deeper than
``MAX_JSON_DEPTH``. Rejections are sanitized and never echo body content.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from tempfile import SpooledTemporaryFile
from typing import Any

from fastapi.exceptions import RequestValidationError
from starlette.responses import JSONResponse

from app.core.observability import provider_metrics

Message = dict[str, Any]
Scope = dict[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

#: Reject JSON nested deeper than this many containers.
MAX_JSON_DEPTH = 32

_MULTIPART = "multipart/form-data"
_INVALID_DETAIL = "Request body is invalid"
_TOO_LARGE_DETAIL = "Request body is too large"

_REPLAY_CHUNK = 64 * 1024
_SPOOL_IN_MEMORY = 1024 * 1024


async def sanitized_validation_response(request, exc: RequestValidationError):
    errors = [
        {
            "type": error["type"],
            "loc": error["loc"][:1] if error["type"] == "extra_forbidden" else error["loc"],
            "msg": error["msg"],
        }
        for error in exc.errors()[:16]
    ]
    return JSONResponse(status_code=422, content={"detail": errors})


class _Rejection(Exception):
    def __init__(self, reason: str, status: int, detail: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status
        self.detail = detail


class _DuplicateKey(ValueError):
    pass


class _InvalidConstant(ValueError):
    pass


def _reject_constant(value: str) -> Any:
    """Reject ``NaN``, ``Infinity`` and ``-Infinity`` (not valid JSON)."""

    raise _InvalidConstant(value)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject duplicate keys; applied to every object at every depth."""

    result: dict[str, Any] = {}

    for key, value in pairs:
        if key in result:
            raise _DuplicateKey(key)
        result[key] = value

    return result


def _exceeds_depth(value: Any, limit: int) -> bool:
    """True when a container sits deeper than ``limit`` (iterative)."""

    stack = [(value, 1)]

    while stack:
        node, depth = stack.pop()

        if isinstance(node, dict):
            if depth > limit:
                return True
            stack.extend((child, depth + 1) for child in node.values())
        elif isinstance(node, list):
            if depth > limit:
                return True
            stack.extend((child, depth + 1) for child in node)

    return False


def _header(scope: Scope, name: bytes) -> bytes | None:
    for header_name, value in scope.get("headers", ()):
        if header_name == name:
            return value
    return None


def _content_type(scope: Scope) -> str:
    raw = _header(scope, b"content-type")
    if raw is None:
        return ""
    return raw.decode("latin-1").split(";", 1)[0].strip().lower()


def _is_json(scope: Scope) -> bool:
    """Match the media types FastAPI parses as JSON (``application/*json``)."""

    content_type = _content_type(scope)

    if "/" not in content_type:
        return False

    main_type, sub_type = content_type.split("/", 1)

    return main_type == "application" and (
        sub_type == "json" or sub_type.endswith("+json")
    )


def _declared_length(scope: Scope) -> int | None:
    raw = _header(scope, b"content-length")
    if raw is None:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


async def _send_rejection(send: Send, rejection: _Rejection) -> None:
    provider_metrics.record_counter(
        "guardrail_request_rejections_total", {"reason": rejection.reason}
    )
    payload = json.dumps({"detail": rejection.detail}).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": rejection.status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(payload)).encode("latin-1")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": payload})


def _replay_from(body: bytes | SpooledTemporaryFile, receive: Receive) -> Receive:
    """Serve the buffered body once, then delegate to the server."""

    if isinstance(body, bytes):
        delivered = False

        async def replay_bytes() -> Message:
            nonlocal delivered

            if delivered:
                return await receive()

            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}

        return replay_bytes

    body.seek(0)
    exhausted = False

    async def replay_file() -> Message:
        nonlocal exhausted

        if not exhausted:
            chunk = body.read(_REPLAY_CHUNK)

            if chunk:
                return {"type": "http.request", "body": chunk, "more_body": True}

            exhausted = True
            return {"type": "http.request", "body": b"", "more_body": False}

        return await receive()

    return replay_file


class RequestLimitMiddleware:
    """Reject oversized, duplicate-key, or deeply nested request bodies."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        json_limit: int,
        multipart_limit: int,
        multipart_paths: tuple[str, ...] = (),
    ) -> None:
        self.app = app
        self.json_limit = json_limit
        self.multipart_limit = multipart_limit
        # Only routes that actually parse a form may exceed the JSON
        # ceiling. Any other route declaring multipart/form-data must not
        # buy 20 MiB of buffering with a header.
        self.multipart_paths = frozenset(
            path.rstrip("/") for path in multipart_paths
        )

    def _allows_multipart(self, scope: Scope) -> bool:
        if _content_type(scope) != _MULTIPART:
            return False

        return scope.get("path", "").rstrip("/") in self.multipart_paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        multipart = self._allows_multipart(scope)
        limit = self.multipart_limit if multipart else self.json_limit

        # A declared length above the ceiling is rejected without reading.
        # A smaller or absent value is never trusted: every path below
        # counts what the server actually delivers.
        declared = _declared_length(scope)
        if declared is not None and declared > limit:
            await _send_rejection(
                send, _Rejection("body_too_large", 413, _TOO_LARGE_DETAIL)
            )
            return

        if multipart and declared is not None:
            # Content-Length frames the body, so the declared size is the
            # received size; no buffering is needed.
            await self.app(scope, receive, send)
            return

        if multipart:
            await self._streamed(scope, receive, send, limit)
            return

        await self._buffered(scope, receive, send, limit)

    async def _buffered(
        self, scope: Scope, receive: Receive, send: Send, limit: int
    ) -> None:
        body = bytearray()

        while True:
            message = await receive()

            if message["type"] == "http.disconnect":
                return

            body.extend(message.get("body", b""))

            if len(body) > limit:
                await _send_rejection(
                    send, _Rejection("body_too_large", 413, _TOO_LARGE_DETAIL)
                )
                return

            if not message.get("more_body", False):
                break

        if _is_json(scope):
            rejection = _validate_json(bytes(body))
            if rejection is not None:
                await _send_rejection(send, rejection)
                return

        await self.app(scope, _replay_from(bytes(body), receive), send)

    async def _streamed(
        self, scope: Scope, receive: Receive, send: Send, limit: int
    ) -> None:
        """Chunked multipart: spool while counting, then replay.

        Memory stays bounded because the spool rolls to disk; the exact
        received size is known before any endpoint logic runs.
        """

        spool = SpooledTemporaryFile(max_size=_SPOOL_IN_MEMORY)
        total = 0

        try:
            while True:
                message = await receive()

                if message["type"] == "http.disconnect":
                    return

                chunk = message.get("body", b"")
                total += len(chunk)

                if total > limit:
                    await _send_rejection(
                        send, _Rejection("body_too_large", 413, _TOO_LARGE_DETAIL)
                    )
                    return

                spool.write(chunk)

                if not message.get("more_body", False):
                    break

            await self.app(scope, _replay_from(spool, receive), send)
        finally:
            spool.close()


def _validate_json(body: bytes) -> _Rejection | None:
    """Return a rejection for duplicate keys or excessive depth.

    Malformed JSON is left to FastAPI's existing sanitized 400 so the
    pre-Phase-14 error path keeps its exact behaviour.
    """

    try:
        document = json.loads(
            body,
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except _DuplicateKey:
        return _Rejection("duplicate_key", 400, _INVALID_DETAIL)
    except _InvalidConstant:
        return _Rejection("invalid_constant", 400, _INVALID_DETAIL)
    except RecursionError:
        # Deeper than Python can parse at all; still a structural
        # rejection rather than an unhandled 500 downstream.
        return _Rejection("excessive_depth", 400, _INVALID_DETAIL)
    except ValueError:
        # Malformed JSON keeps FastAPI's existing sanitized error path.
        return None

    if _exceeds_depth(document, MAX_JSON_DEPTH):
        return _Rejection("excessive_depth", 400, _INVALID_DETAIL)

    return None
