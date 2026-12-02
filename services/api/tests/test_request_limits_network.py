"""Phase 14.2: the byte ceiling over a real TCP connection.

``TestClient`` always sends a truthful ``Content-Length``. Forged, absent
and chunked framing therefore has to be exercised against a real uvicorn
server on a raw socket.
"""

import socket
import threading
import time

import pytest
import uvicorn
from fastapi import FastAPI
from pydantic import BaseModel

from app.core.request_limits import RequestLimitMiddleware

LIMIT = 1024


class _Body(BaseModel):
    a: str | None = None


def _app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(
        RequestLimitMiddleware, json_limit=LIMIT, multipart_limit=LIMIT
    )

    @app.post("/echo")
    async def echo(body: _Body):
        return body.model_dump()

    return app


@pytest.fixture(scope="module")
def port():
    server = uvicorn.Server(
        uvicorn.Config(
            _app(),
            host="127.0.0.1",
            port=0,
            log_level="critical",
            lifespan="off",
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.02)

    if not server.started:
        pytest.fail("uvicorn did not start")

    bound = server.servers[0].sockets[0].getsockname()[1]

    yield bound

    server.should_exit = True
    thread.join(timeout=10)


def _exchange(port: int, head: bytes, body: bytes = b"") -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.sendall(head + body)
        sock.shutdown(socket.SHUT_WR)
        received = []

        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            received.append(chunk)

        return b"".join(received)


def _status(response: bytes) -> int:
    return int(response.split(b" ", 2)[1])


def _head(*, length: int | None, chunked: bool = False) -> bytes:
    lines = [
        b"POST /echo HTTP/1.1",
        b"Host: test",
        b"Content-Type: application/json",
        b"Connection: close",
    ]

    if chunked:
        lines.append(b"Transfer-Encoding: chunked")
    elif length is not None:
        lines.append(b"Content-Length: " + str(length).encode())

    return b"\r\n".join(lines) + b"\r\n\r\n"


def _chunked(payload: bytes, size: int = 256) -> bytes:
    frames = [
        b"%x\r\n" % len(part) + part + b"\r\n"
        for part in (payload[i : i + size] for i in range(0, len(payload), size))
    ]
    return b"".join(frames) + b"0\r\n\r\n"


def test_chunked_body_over_the_limit_is_rejected(port):
    payload = b"x" * (LIMIT * 2)
    response = _exchange(port, _head(length=None, chunked=True), _chunked(payload))

    assert _status(response) == 413
    assert b"Request body is too large" in response


def test_chunked_body_within_the_limit_keeps_working(port):
    payload = b'{"a":"ok"}'
    response = _exchange(port, _head(length=None, chunked=True), _chunked(payload))

    assert _status(response) == 200
    assert b'"a"' in response


def test_declared_length_over_the_limit_is_rejected_without_reading(port):
    response = _exchange(port, _head(length=999_999))

    assert _status(response) == 413

# A *smaller* forged Content-Length is framed by the server: uvicorn only
# delivers the declared bytes, so the middleware counts exactly those. It
# never trusts the header for the ceiling, and never sees the surplus.
