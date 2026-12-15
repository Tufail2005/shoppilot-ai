"""Lightweight process supervisor for FastAPI and optional TicketWorker.

Runs as the container entrypoint so a single Render web service can host
Uvicorn (--workers 1) alongside an optional supervised TicketWorker without
adding external process managers.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

logger = logging.getLogger("shoppilot.supervisor")

_DEFAULT_HEALTH_PATH = "/tmp/shoppilot-ticket-worker-health"
_DEFAULT_SHUTDOWN_GRACE_SECONDS = 15.0
_MAX_RESTART_BACKOFF_SECONDS = 30.0
_STABLE_UPTIME_SECONDS = 60.0


def _is_truthy(value: str | None) -> bool:
    return (value or "").strip().casefold() in {"1", "true", "yes", "on"}


def _resolve_port(raw: str | None) -> str:
    port_str = (raw or "8000").strip()
    try:
        port = int(port_str)
    except ValueError as exc:
        raise ValueError(f"Invalid PORT: {port_str!r}") from exc
    if not 1 <= port <= 65535:
        raise ValueError(f"PORT out of range: {port}")
    return str(port)


def build_uvicorn_command(env: dict[str, str] | None = None) -> list[str]:
    source = env if env is not None else os.environ
    port = _resolve_port(source.get("PORT"))
    cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "app.main:app",
        "--host",
        "0.0.0.0",
        "--port",
        port,
        "--workers",
        "1",
    ]
    if _is_truthy(source.get("PROXY_HEADERS_ENABLED")):
        allow_ips = (source.get("FORWARDED_ALLOW_IPS") or "127.0.0.1").strip()
        cmd.extend(["--proxy-headers", "--forwarded-allow-ips", allow_ips])
    else:
        cmd.append("--no-proxy-headers")
    return cmd


def _remove_health_file(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _terminate_process(proc: subprocess.Popen | None, name: str, deadline: float) -> int | None:
    if proc is None:
        return None
    if proc.poll() is not None:
        return proc.returncode
    logger.info("Sending SIGTERM to %s (pid=%s)", name, proc.pid)
    try:
        proc.terminate()
    except OSError:
        return proc.poll()
    remaining = max(0.1, deadline - time.monotonic())
    try:
        return proc.wait(timeout=remaining)
    except subprocess.TimeoutExpired:
        logger.warning("%s did not exit within grace period; sending SIGKILL", name)
        try:
            proc.kill()
            return proc.wait(timeout=2.0)
        except (OSError, subprocess.TimeoutExpired):
            return proc.poll()


def run_supervisor() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    shutdown_grace = max(
        1.0,
        min(25.0, float(os.getenv("SUPERVISOR_SHUTDOWN_GRACE_SECONDS", _DEFAULT_SHUTDOWN_GRACE_SECONDS))),
    )
    worker_enabled = os.getenv("TICKET_WORKER_ENABLED", "0") == "1"
    health_path = Path(os.getenv("TICKET_WORKER_HEALTH_PATH", _DEFAULT_HEALTH_PATH))
    os.environ.setdefault("TICKET_WORKER_HEALTH_PATH", str(health_path))

    shutting_down = False

    def _handle_signal(signum, _frame):
        nonlocal shutting_down
        if not shutting_down:
            logger.info("Supervisor received signal %s; initiating graceful shutdown", signum)
            shutting_down = True

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    uvicorn_cmd = build_uvicorn_command()
    logger.info("Starting FastAPI server on port %s", _resolve_port(os.environ.get("PORT")))
    api_proc = subprocess.Popen(uvicorn_cmd)

    worker_proc: subprocess.Popen | None = None
    worker_started_at = 0.0
    restart_backoff = 1.0
    next_worker_start_at = 0.0

    if worker_enabled:
        _remove_health_file(health_path)
        logger.info("Starting supervised TicketWorker")
        worker_proc = subprocess.Popen([sys.executable, "-m", "app.ticket_worker"])
        worker_started_at = time.monotonic()

    exit_code = 0
    try:
        while not shutting_down:
            api_rc = api_proc.poll()
            if api_rc is not None:
                logger.error("FastAPI process exited unexpectedly with code %s", api_rc)
                exit_code = api_rc
                shutting_down = True
                break

            if worker_enabled:
                if worker_proc is not None:
                    worker_rc = worker_proc.poll()
                    if worker_rc is not None:
                        uptime = time.monotonic() - worker_started_at
                        _remove_health_file(health_path)
                        restart_backoff = 1.0 if uptime >= _STABLE_UPTIME_SECONDS else min(
                            _MAX_RESTART_BACKOFF_SECONDS, restart_backoff * 2.0
                        )
                        logger.warning(
                            "TicketWorker exited with code %s after %.1fs; restarting in %.1fs",
                            worker_rc,
                            uptime,
                            restart_backoff,
                        )
                        worker_proc = None
                        next_worker_start_at = time.monotonic() + restart_backoff
                elif time.monotonic() >= next_worker_start_at:
                    _remove_health_file(health_path)
                    logger.info("Restarting supervised TicketWorker")
                    worker_proc = subprocess.Popen([sys.executable, "-m", "app.ticket_worker"])
                    worker_started_at = time.monotonic()

            time.sleep(0.5)
    finally:
        deadline = time.monotonic() + shutdown_grace
        _terminate_process(worker_proc, "TicketWorker", deadline)
        api_final = _terminate_process(api_proc, "FastAPI", deadline)
        _remove_health_file(health_path)
        if exit_code == 0 and api_final is not None and api_final < 0:
            exit_code = 0
        elif exit_code == 0 and api_final is not None and api_final > 0:
            exit_code = api_final

    return exit_code


if __name__ == "__main__":
    raise SystemExit(run_supervisor())
