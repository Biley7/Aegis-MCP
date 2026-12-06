"""Deployment artifact tests (Spec 3, Requirements 17-19).

Never contacts a real Ollama: every test sets ``AEGIS_OLLAMA_URL`` / ``OLLAMA_HOST`` to a
fake loopback server or a dead loopback port. No server is started; the script's final
``exec`` is replaced by a stub ``uv`` through ``AEGIS_UV_BIN``.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "run_airgapped.sh"
VERIFY = ROOT / "scripts" / "verify_live_ollama.py"
COMPOSE = ROOT / "docker-compose.yml"
DOCKERFILE = ROOT / "Dockerfile"
DOCKERIGNORE = ROOT / ".dockerignore"
GITIGNORE = ROOT / ".gitignore"
TIMEOUT = 120

PULL_FAST = "ollama pull gemma4:e4b"
PULL_REASON = "ollama pull qwen3.5"


# ----------------------------------------------------------------------------- helpers


def _dead_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextmanager
def fake_ollama(models: list[str]) -> Iterator[str]:
    body = json.dumps({"models": [{"name": m} for m in models]}).encode()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            code = 200 if self.path == "/api/tags" else 404
            payload = body if code == 200 else b"{}"
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args: object) -> None:
            return None

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _stub_uv(tmp_path: Path, env_dump: Path) -> Path:
    """A ``uv`` stand-in.

    The script uses ``$AEGIS_UV_BIN run --no-sync python ...`` for Python and
    ``$AEGIS_UV_BIN run --no-sync aegis-api ...`` for the server. Python calls are forwarded to
    the interpreter running the tests; the ``aegis-api`` call dumps its env and argv and exits.
    """
    stub = tmp_path / "uv-stub"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "$1" = run ] && [ "$2" = --no-sync ] && [ "$3" = python ]; then\n'
        f'  exec "{sys.executable}" "${{@:4}}"\n'
        "fi\n"
        'if [ "$1" = run ] && [ "$2" = --no-sync ] && [ "$3" = aegis-api ]; then\n'
        f'  {{ echo "ARGV: ${{*:4}}"; env; }} > "{env_dump}"\n'
        "  exit 0\n"
        "fi\n"
        'echo "unexpected uv call: $*" >&2\n'
        "exit 99\n"
    )
    stub.chmod(0o755)
    return stub


def _env(tmp_path: Path, ollama_url: str | None, uv: Path | None = None, **extra: str) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AEGIS_", "OLLAMA_"))}
    env["OLLAMA_HOST"] = ollama_url or f"http://127.0.0.1:{_dead_port()}"
    env["AEGIS_OLLAMA_URL"] = env["OLLAMA_HOST"]
    env["AEGIS_UV_BIN"] = str(uv or _stub_uv(tmp_path, tmp_path / "unused_dump.txt"))
    env.update(extra)
    return env


def _run(args: list[str], env: dict) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=TIMEOUT,
        check=False,
    )


# ----------------------------------------------------------------------------- run_airgapped.sh


def test_script_syntax_and_executable_bit() -> None:
    assert subprocess.run(["bash", "-n", str(SCRIPT)], check=False).returncode == 0
    assert SCRIPT.stat().st_mode & stat.S_IXUSR


def test_script_help_and_usage_errors(tmp_path: Path) -> None:
    env = _env(tmp_path, None)
    helped = _run(["--help"], env)
    assert helped.returncode == 0
    for text in ("--backend", "--port", "--skip-benchmark", "live", "deterministic_test"):
        assert text in helped.stdout
    for bad in (["--bogus"], ["--backend", "cloud"], ["--port", "0"], ["--port", "70000"]):
        result = _run(bad, env)
        assert result.returncode == 2, bad
        assert "ERROR" in result.stderr


def test_live_with_dead_ollama_exits_3_with_pull_guidance(tmp_path: Path) -> None:
    result = _run(["--backend", "live"], _env(tmp_path, None, AEGIS_PREFLIGHT_ONLY="1"))
    assert result.returncode == 3
    assert any(line.strip() == PULL_FAST for line in result.stderr.splitlines())
    assert any(line.strip() == PULL_REASON for line in result.stderr.splitlines())
    assert "NOT switched" in result.stderr
    assert "PREFLIGHT OK" not in result.stdout
    assert "Selected backend: live" in result.stdout


def test_live_with_fake_ollama_preflight_ok(tmp_path: Path) -> None:
    with fake_ollama(["gemma4:e4b", "qwen3.5:latest"]) as url:
        result = _run(["--backend", "live"], _env(tmp_path, url, AEGIS_PREFLIGHT_ONLY="1"))
    assert result.returncode == 0, result.stderr
    assert "PREFLIGHT OK" in result.stdout
    assert "Selected backend: live" in result.stdout


def test_live_with_missing_model_exits_4(tmp_path: Path) -> None:
    with fake_ollama(["gemma4:e4b"]) as url:
        result = _run(["--backend", "live"], _env(tmp_path, url, AEGIS_PREFLIGHT_ONLY="1"))
    assert result.returncode == 4
    lines = [line.strip() for line in result.stderr.splitlines()]
    assert PULL_FAST in lines and PULL_REASON in lines
    assert "qwen3.5" in result.stderr
    assert "PREFLIGHT OK" not in result.stdout


def test_deterministic_test_preflight_needs_no_ollama(tmp_path: Path) -> None:
    result = _run([], _env(tmp_path, None, AEGIS_PREFLIGHT_ONLY="1"))
    assert result.returncode == 0, result.stderr
    assert "PREFLIGHT OK" in result.stdout
    assert "Selected backend: deterministic_test" in result.stdout
    assert "Checking Ollama" not in result.stdout


@pytest.mark.parametrize("url", ["http://example.com:11434", "http://10.0.0.5:11434"])
def test_non_loopback_ollama_url_refused(tmp_path: Path, url: str) -> None:
    result = _run(["--backend", "live"], _env(tmp_path, url, AEGIS_PREFLIGHT_ONLY="1"))
    assert result.returncode != 0
    assert "loopback" in result.stderr
    assert "PREFLIGHT OK" not in result.stdout


def test_script_text_exports_strict_env_and_binds_loopback() -> None:
    text = SCRIPT.read_text()
    assert 'export AEGIS_MODE="airgapped"' in text
    assert 'export AEGIS_AIRGAP_STRICT="1"' in text
    assert 'export AEGIS_LLM_BACKEND="$BACKEND"' in text
    assert "unset GEMINI_API_KEY" in text
    assert 'HOST="127.0.0.1"' in text
    assert "0.0.0.0" not in text


def test_full_start_execs_stub_with_strict_env_and_no_gemini_key(tmp_path: Path) -> None:
    dump = tmp_path / "api_env.txt"
    env = _env(
        tmp_path,
        None,
        uv=_stub_uv(tmp_path, dump),
        GEMINI_API_KEY="stub-not-a-real-key",
    )
    result = _run(["--skip-benchmark", "--port", "8123"], env)
    assert result.returncode == 0, result.stderr
    assert "Benchmark skipped" in result.stdout
    assert "http://127.0.0.1:8123/api/health" in result.stdout
    lines = dump.read_text().splitlines()
    assert lines[0] == "ARGV: --host 127.0.0.1 --port 8123"
    seen = dict(line.split("=", 1) for line in lines[1:] if "=" in line)
    assert seen["AEGIS_MODE"] == "airgapped"
    assert seen["AEGIS_AIRGAP_STRICT"] == "1"
    assert seen["AEGIS_LLM_BACKEND"] == "deterministic_test"
    assert seen["HF_HUB_OFFLINE"] == "1"
    assert "GEMINI_API_KEY" not in seen


# ---------------------------------------- verify_live_ollama.py


@pytest.fixture(scope="module")
def verify_module():
    name = "verify_live_ollama_under_test"
    spec = importlib.util.spec_from_file_location(name, VERIFY)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(name, None)


def test_verify_usage_errors_exit_2(verify_module, capsys: pytest.CaptureFixture[str]) -> None:
    assert verify_module.main(["--nope"]) == 2
    assert verify_module.main(["--package", "no_such_package"]) == 2
    assert "unknown package" in capsys.readouterr().err


def test_verify_dead_host_exits_3_with_guidance(
    verify_module, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OLLAMA_HOST", f"http://127.0.0.1:{_dead_port()}")
    assert verify_module.main([]) == 3
    err = capsys.readouterr().err
    assert "ollama serve" in err and "OLLAMA_HOST" in err


def test_verify_missing_model_exits_4_with_pull_lines(
    verify_module, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OLLAMA_HOST", f"http://127.0.0.1:{_dead_port()}")

    async def probe(settings):
        return True, ["gemma4:e4b"], None

    assert verify_module.main([], probe=probe) == 4
    lines = [line.strip() for line in capsys.readouterr().err.splitlines()]
    assert PULL_REASON in lines
    assert PULL_FAST not in lines


def test_verify_injected_transport_is_never_reported_live(
    verify_module, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OLLAMA_HOST", f"http://127.0.0.1:{_dead_port()}")

    async def probe(settings):
        return True, ["gemma4:e4b", "qwen3.5"], None

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "message": {"role": "assistant", "content": "{}"},
                "response": "{}",
                "done": True,
            },
        )

    code = verify_module.main([], probe=probe, transport=httpx.MockTransport(handler))
    out = capsys.readouterr().out
    assert code == 5
    assert "Ollama requests (in order):" in out
    assert "LIVE_EXECUTION_OBSERVED: false" in out
    assert "LIVE_EXECUTION_OBSERVED: true" not in out


# ----------------------------------------------------------------------------- static artifacts


def _compose() -> dict:
    yaml = pytest.importorskip("yaml")
    return yaml.safe_load(COMPOSE.read_text())


def _env_map(service: dict) -> dict[str, str]:
    env = service.get("environment", {})
    if isinstance(env, list):
        return dict(item.split("=", 1) for item in env)
    return {k: str(v) for k, v in env.items()}


def test_no_hardcoded_keys_in_deployment_files() -> None:
    for path in (DOCKERFILE, COMPOSE, DOCKERIGNORE, SCRIPT, VERIFY):
        assert not re.search(r"AIza[0-9A-Za-z_\-]{10,}", path.read_text()), path.name


def test_compose_airgapped_service_is_isolated() -> None:
    data = _compose()
    svc = data["services"]["aegis-airgapped"]
    env = _env_map(svc)
    assert env["AEGIS_MODE"] == "airgapped"
    assert env["AEGIS_AIRGAP_STRICT"] == "1"
    assert "GEMINI_API_KEY" not in env
    assert "ports" not in svc
    assert svc["command"][svc["command"].index("--host") + 1] == "127.0.0.1"
    assert "0.0.0.0" not in json.dumps(svc)
    for net in svc["networks"]:
        assert data["networks"][net]["internal"] is True


def test_compose_cloud_service_key_passthrough_and_loopback_port() -> None:
    svc = _compose()["services"]["aegis-cloud"]
    assert _env_map(svc)["GEMINI_API_KEY"] == "${GEMINI_API_KEY}"
    assert svc["ports"] and all(str(p).startswith("127.0.0.1:") for p in svc["ports"])
    assert _env_map(svc)["AEGIS_MODE"] == "cloud"
    assert _env_map(svc)["AEGIS_AIRGAP_STRICT"] == "0"


def test_ignore_files_and_dockerfile_hygiene() -> None:
    git_lines = [ln.strip() for ln in GITIGNORE.read_text().splitlines()]
    assert ".env" in git_lines
    assert "data/aegis_runs.sqlite*" in git_lines
    docker_lines = [ln.strip() for ln in DOCKERIGNORE.read_text().splitlines()]
    assert ".env" in docker_lines
    dockerfile = DOCKERFILE.read_text()
    code = [ln.strip() for ln in dockerfile.splitlines() if not ln.strip().startswith("#")]
    joined = "\n".join(code)
    assert "HF_HUB_OFFLINE=1" in joined
    users = [ln for ln in code if ln.startswith("USER ")]
    assert users and users[-1].split()[1] not in ("root", "0")
    assert not re.search(r"^COPY\s+.*\.env", joined, re.MULTILINE)
    assert "GEMINI_API_KEY" not in joined


def test_docker_compose_config_validates() -> None:
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("docker not installed; compose config not validated")
    env = {**os.environ, "GEMINI_API_KEY": "stub"}
    try:
        result = subprocess.run(
            [docker, "compose", "--profile", "airgapped", "--profile", "cloud", "config", "-q"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.skip("docker did not respond; compose config not validated")
    assert result.returncode == 0, result.stderr
