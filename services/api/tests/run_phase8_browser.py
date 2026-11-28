"""Run Playwright and the web/API servers against the marked disposable stack."""

import argparse
import asyncio
from contextlib import contextmanager
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

import httpx
import uvicorn

from tests.conftest import _require_isolated_stack, assert_empty_rag_corpus
from tests.test_phase_7_chat_integration import _NoGeneration, _StubEmbedding
from app.main import app
from app.services import rag


WEB = Path(__file__).resolve().parents[3] / "apps" / "web"


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@contextmanager
def server(command, *, cwd=None, env=None):
    # Inherit terminal output; do not print environment or credentials.
    process = subprocess.Popen(command, cwd=cwd, env=env)
    try:
        yield process
    finally:
        if process.poll() is None:
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], check=False)
            else:
                process.terminate()
            process.wait(timeout=20)


def wait_for(url, process):
    deadline = time.monotonic() + 90
    while process.poll() is None and time.monotonic() < deadline:
        try:
            response = httpx.get(url, timeout=5, trust_env=False)
            if response.is_success or response.is_redirect:
                return
        except httpx.RequestError:
            pass
        time.sleep(0.2)
    raise RuntimeError(f"Disposable server did not become ready: {url}")


def serve_api(port):
    _require_isolated_stack()
    app.dependency_overrides[rag.get_query_embedding_provider] = _StubEmbedding
    app.dependency_overrides[rag.get_generation_provider] = _NoGeneration
    for middleware in app.user_middleware:
        if "allow_origins" in middleware.kwargs:
            middleware.kwargs["allow_origins"] = [os.environ["E2E_BASE_URL"]]
    # Docker Desktop reaches this disposable API through the host gateway.
    host = "0.0.0.0" if os.environ.get("E2E_DOCKER_WEB") else "127.0.0.1"
    api = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning"))
    asyncio.run(api.serve(), loop_factory=asyncio.SelectorEventLoop)


def run_browser(docker_web):
    _require_isolated_stack()
    assert_empty_rag_corpus()
    env = os.environ.copy()
    web_port, api_port = free_port(), free_port()
    while api_port == web_port:
        api_port = free_port()
    http_port = env["TEST_SUPABASE_HTTP_PORT"]
    web_url, api_url = f"http://localhost:{web_port}", f"http://localhost:{api_port}"
    public_supabase = f"http://127.0.0.1:{http_port}"
    env.update({
        "E2E_BASE_URL": web_url,
        "E2E_PUBLIC_SUPABASE_URL": public_supabase,
        "E2E_SERVICE_ROLE_KEY": env["TEST_SUPABASE_SERVICE_ROLE_KEY"],
        "E2E_DISPOSABLE_STACK": env["TEST_STACK_ID"],
        "NEXT_PUBLIC_SUPABASE_URL": public_supabase,
        "NEXT_PUBLIC_SUPABASE_ANON_KEY": env["E2E_ANON_KEY"],
        "NEXT_PUBLIC_API_URL": api_url,
        "SUPABASE_SERVER_URL": public_supabase,
        "API_URL": api_url,
    })
    if not env["NEXT_PUBLIC_SUPABASE_ANON_KEY"]:
        raise RuntimeError("Disposable Supabase did not return an anon key.")

    with server([sys.executable, "-B", "-m", "tests.run_phase8_browser", "--api", str(api_port)],
                env={**env, **({"E2E_DOCKER_WEB": "1"} if docker_web else {})}) as api:
        wait_for(f"{api_url}/health", api)
        playwright = ["node", "node_modules/@playwright/test/cli.js", "test"]
        if not docker_web:
            web_env = {key: value for key, value in env.items()
                       if not key.startswith(("E2E_", "TEST_", "GEMINI_", "DATABASE_", "ADMIN_DATABASE_"))
                       and key != "SUPABASE_SERVICE_ROLE_KEY"}
            next_cli = ["node", "node_modules/next/dist/bin/next"]
            subprocess.run([*next_cli, "build"], cwd=WEB, env=web_env, check=True)
            with server([*next_cli, "start", "--hostname", "127.0.0.1",
                         "--port", str(web_port)], cwd=WEB, env=web_env) as web:
                wait_for(f"{web_url}/login", web)
                subprocess.run([*playwright, "--output", "test-results/host"], cwd=WEB, env=env, check=True)
            return

        name = f"{env['TEST_STACK_ID']}_web"
        image = f"{name}:verify"
        docker_env = {
            "NEXT_PUBLIC_API_URL": api_url,
            "NEXT_PUBLIC_SUPABASE_URL": public_supabase,
            "NEXT_PUBLIC_SUPABASE_ANON_KEY": env["E2E_ANON_KEY"],
            "API_URL": f"http://host.docker.internal:{api_port}",
            "SUPABASE_SERVER_URL": f"http://host.docker.internal:{http_port}",
        }
        subprocess.run(["docker", "build", "-t", image, str(WEB)], check=True)
        try:
            params = [arg for key in docker_env for arg in ("-e", key)]
            with server(["docker", "run", "--rm", "--name", name,
                         "-p", f"127.0.0.1:{web_port}:3000", "--add-host", "host.docker.internal:host-gateway",
                         *params, image], env={**env, **docker_env}) as web:
                try:
                    wait_for(f"{web_url}/login", web)
                    subprocess.run([*playwright, "--output", "test-results/docker", "auth.spec.ts", "-g",
                                    "survives reload|logout clears|share one auth cookie"], cwd=WEB, env=env, check=True)
                finally:
                    subprocess.run(["docker", "stop", name], check=False)
                    web.wait(timeout=20)
        finally:
            subprocess.run(["docker", "image", "rm", image], check=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--api", type=int)
    parser.add_argument("--docker-web", action="store_true")
    args = parser.parse_args()
    if args.api:
        serve_api(args.api)
    else:
        run_browser(args.docker_web)
