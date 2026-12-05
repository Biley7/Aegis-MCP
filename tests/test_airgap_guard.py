"""Tests for AegisSettings and the air-gap guard.

Section 1 (below): AegisSettings construction tests (task 6.2).
Section 2: enforce_airgap_guard tests (task 7.3), fully mocked (no real network).
Section 3: ModelRouter routing and load bookkeeping tests (task 8.2).
"""

from __future__ import annotations

import socket
from typing import Any

import httpx
import pytest

from aegis_procure.config import (
    AegisSettings,
    AirGapViolationError,
    ModelRouter,
    ModelTierSelection,
    enforce_airgap_guard,
)
from aegis_procure.contracts import AegisMode, ContextTuple

_SETTINGS_ENV_VARS = (
    "AEGIS_MODE",
    "AEGIS_AIRGAP_STRICT",
    "OLLAMA_HOST",
    "OLLAMA_FAST_MODEL",
    "OLLAMA_REASON_MODEL",
    "OLLAMA_KEEP_ALIVE",
    "GEMINI_API_KEY",
    "GEMINI_FAST_MODEL",
    "GEMINI_REASON_MODEL",
)


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """Remove settings-related env vars for this test only (auto-restored)."""
    for name in _SETTINGS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


# ---------------------------------------------------------------------------
# Section 1: AegisSettings construction
# ---------------------------------------------------------------------------


class TestAegisSettings:
    def test_defaults(self, clean_env: pytest.MonkeyPatch) -> None:
        s = AegisSettings(_env_file=None)
        assert s.aegis_mode == AegisMode.AIRGAPPED
        assert s.aegis_airgap_strict is True
        assert s.ollama_host == "http://127.0.0.1:11434"
        assert s.ollama_fast_model == "gemma4:e4b"
        assert s.ollama_reason_model == "qwen3.5"
        assert s.ollama_keep_alive == "2m"
        assert s.gemini_api_key is None
        assert s.gemini_fast_model == "gemini-2.5-flash"
        assert s.gemini_reason_model == "gemini-2.5-pro"

    def test_explicit_overrides(self, clean_env: pytest.MonkeyPatch) -> None:
        s = AegisSettings(_env_file=None, aegis_mode="cloud", aegis_airgap_strict=False)
        assert s.aegis_mode == AegisMode.CLOUD
        assert s.aegis_airgap_strict is False
        assert s.ollama_host == "http://127.0.0.1:11434"
        assert s.ollama_fast_model == "gemma4:e4b"
        assert s.gemini_api_key is None
        assert s.gemini_reason_model == "gemini-2.5-pro"

    def test_env_vars_are_read(self, clean_env: pytest.MonkeyPatch) -> None:
        clean_env.setenv("AEGIS_MODE", "cloud")
        clean_env.setenv("AEGIS_AIRGAP_STRICT", "0")
        s = AegisSettings(_env_file=None)
        assert s.aegis_mode == AegisMode.CLOUD
        assert s.aegis_airgap_strict is False

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("1", True),
            ("0", False),
            ("true", True),
            ("false", False),
            ("True", True),
            ("False", False),
        ],
    )
    def test_airgap_strict_bool_parsing(
        self, clean_env: pytest.MonkeyPatch, raw: str, expected: bool
    ) -> None:
        clean_env.setenv("AEGIS_AIRGAP_STRICT", raw)
        assert AegisSettings(_env_file=None).aegis_airgap_strict is expected

    def test_env_does_not_leak_after_monkeypatch(self, clean_env: pytest.MonkeyPatch) -> None:
        # Runs after the env-setting tests; monkeypatch teardown must have
        # restored the environment, so defaults apply again.
        s = AegisSettings(_env_file=None)
        assert s.aegis_mode == AegisMode.AIRGAPPED
        assert s.aegis_airgap_strict is True

    def test_secret_not_in_repr_or_str(self, clean_env: pytest.MonkeyPatch) -> None:
        secret = "sk-test-secret-value-12345"
        s = AegisSettings(_env_file=None, gemini_api_key=secret)
        assert s.gemini_api_key == secret
        assert secret not in repr(s)
        assert secret not in str(s)


# ---------------------------------------------------------------------------
# Section 2: enforce_airgap_guard (all network behavior is mocked)
# ---------------------------------------------------------------------------

_EXTERNAL_IP = "93.184.216.34"


class _Spy:
    """Callable standing in for an original network function; records calls."""

    def __init__(self, exc: Exception | None = None) -> None:
        self.calls: list[Any] = []
        self.exc = exc

    def _run(self, args: tuple[Any, ...]) -> Any:
        self.calls.append(args)
        if self.exc is not None:
            raise self.exc
        return None


def _strict() -> AegisSettings:
    return AegisSettings(_env_file=None, aegis_airgap_strict=True)


@pytest.fixture
def fake_dns(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Resolve every hostname to an external IP; returns the list of looked-up hosts."""
    looked_up: list[str] = []

    def fake_getaddrinfo(host: str, *args: Any, **kwargs: Any) -> list[Any]:
        looked_up.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (_EXTERNAL_IP, 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    return looked_up


@pytest.fixture
def spies(monkeypatch: pytest.MonkeyPatch) -> dict[str, _Spy]:
    """Install spies as the 'original' functions, before the guard wraps them."""
    connect, sync, asyn = _Spy(), _Spy(), _Spy()

    def connect_fn(self: Any, address: Any) -> Any:
        return connect._run((address,))

    def sync_fn(self: Any, request: httpx.Request) -> Any:
        return sync._run((request,))

    async def async_fn(self: Any, request: httpx.Request) -> Any:
        return asyn._run((request,))

    monkeypatch.setattr(socket.socket, "connect", connect_fn)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", sync_fn)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", async_fn)
    return {"connect": connect, "sync": sync, "async": asyn}


class TestEnforceAirgapGuard:
    def test_sync_socket_blocked(self, fake_dns: list[str], spies: dict[str, _Spy]) -> None:
        with enforce_airgap_guard(_strict()):
            s = socket.socket()
            try:
                with pytest.raises(AirGapViolationError):
                    s.connect(("evil.example.com", 80))
            finally:
                s.close()
        assert "evil.example.com" in fake_dns
        assert spies["connect"].calls == []

    def test_sync_socket_allowed(self, fake_dns: list[str], spies: dict[str, _Spy]) -> None:
        with enforce_airgap_guard(_strict()):
            s = socket.socket()
            try:
                s.connect(("127.0.0.1", 1))
            finally:
                s.close()
        assert spies["connect"].calls == [(("127.0.0.1", 1),)]
        assert fake_dns == []  # literal loopback needs no DNS

    def test_httpx_sync_blocked(self, fake_dns: list[str], spies: dict[str, _Spy]) -> None:
        with (
            enforce_airgap_guard(_strict()),
            httpx.Client() as client,
            pytest.raises(AirGapViolationError),
        ):
            client.get("http://evil.example.com/")
        assert "evil.example.com" in fake_dns
        assert spies["sync"].calls == []

    def test_httpx_sync_allowed(self, spies: dict[str, _Spy]) -> None:
        spies["sync"].exc = httpx.ConnectError("refused")
        with (
            enforce_airgap_guard(_strict()),
            httpx.Client() as client,
            pytest.raises(httpx.ConnectError),
        ):
            client.get("http://127.0.0.1:1/")
        assert len(spies["sync"].calls) == 1

    async def test_httpx_async_blocked(self, fake_dns: list[str], spies: dict[str, _Spy]) -> None:
        with enforce_airgap_guard(_strict()):
            async with httpx.AsyncClient() as client:
                with pytest.raises(AirGapViolationError):
                    await client.get("http://evil.example.com/")
        assert "evil.example.com" in fake_dns
        assert spies["async"].calls == []

    async def test_httpx_async_allowed(self, spies: dict[str, _Spy]) -> None:
        spies["async"].exc = httpx.ConnectError("refused")
        with enforce_airgap_guard(_strict()):
            async with httpx.AsyncClient() as client:
                with pytest.raises(httpx.ConnectError):
                    await client.get("http://127.0.0.1:1/")
        assert len(spies["async"].calls) == 1

    def test_restored_after_normal_and_exception_exit(self) -> None:
        before = (
            socket.socket.connect,
            httpx.HTTPTransport.handle_request,
            httpx.AsyncHTTPTransport.handle_async_request,
        )

        def current() -> tuple[Any, ...]:
            return (
                socket.socket.connect,
                httpx.HTTPTransport.handle_request,
                httpx.AsyncHTTPTransport.handle_async_request,
            )

        with enforce_airgap_guard(_strict()):
            inside = current()
            assert all(a is not b for a, b in zip(inside, before, strict=True))
        assert all(a is b for a, b in zip(current(), before, strict=True))

        with pytest.raises(ValueError, match="boom"), enforce_airgap_guard(_strict()):
            raise ValueError("boom")
        assert all(a is b for a, b in zip(current(), before, strict=True))

    def test_strict_disabled_is_passthrough(
        self, fake_dns: list[str], spies: dict[str, _Spy]
    ) -> None:
        before = (
            socket.socket.connect,
            httpx.HTTPTransport.handle_request,
            httpx.AsyncHTTPTransport.handle_async_request,
        )
        settings = AegisSettings(_env_file=None, aegis_airgap_strict=False)
        with enforce_airgap_guard(settings):
            assert socket.socket.connect is before[0]
            assert httpx.HTTPTransport.handle_request is before[1]
            assert httpx.AsyncHTTPTransport.handle_async_request is before[2]
            s = socket.socket()
            try:
                s.connect(("evil.example.com", 80))  # reaches the spy, no violation
            finally:
                s.close()
        assert spies["connect"].calls == [(("evil.example.com", 80),)]
        assert fake_dns == []


# ---------------------------------------------------------------------------
# Section 3: ModelRouter (task 8.2)
# ---------------------------------------------------------------------------


def _ctx(tier: str) -> ContextTuple:
    return ContextTuple(instruction="x", curated_context={}, allowed_tools=[], model_tier=tier)


def _settings(mode: str, strict: bool) -> AegisSettings:
    return AegisSettings(_env_file=None, aegis_mode=mode, aegis_airgap_strict=strict)


class TestModelRouter:
    def test_airgapped_fast_extract(self, clean_env: pytest.MonkeyPatch) -> None:
        s = AegisSettings(_env_file=None)
        sel = ModelRouter(s).route(_ctx("fast_extract"))
        assert sel.backend == "ollama"
        assert sel.model_name == s.ollama_fast_model
        assert sel.keep_alive == s.ollama_keep_alive

    def test_airgapped_deep_reason(self, clean_env: pytest.MonkeyPatch) -> None:
        s = AegisSettings(_env_file=None)
        sel = ModelRouter(s).route(_ctx("deep_reason"))
        assert sel.backend == "ollama"
        assert sel.model_name == s.ollama_reason_model
        assert sel.keep_alive == s.ollama_keep_alive

    @pytest.mark.parametrize(
        ("mode", "strict"),
        [
            ("airgapped", True),
            ("cloud", True),
            ("cloud", False),
            ("hybrid_pareto", True),
            ("hybrid_pareto", False),
        ],
    )
    def test_deterministic_bypasses_backend_selection(
        self, clean_env: pytest.MonkeyPatch, mode: str, strict: bool
    ) -> None:
        sel = ModelRouter(_settings(mode, strict)).route(_ctx("deterministic"))
        assert sel.backend == "deterministic"
        assert sel.model_name is None
        assert sel.keep_alive is None

    @pytest.mark.parametrize("tier", ["fast_extract", "deep_reason"])
    def test_cloud_blocked_under_strict(self, clean_env: pytest.MonkeyPatch, tier: str) -> None:
        router = ModelRouter(_settings("cloud", True))
        with pytest.raises(AirGapViolationError):
            router.route(_ctx(tier))

    def test_cloud_allowed_when_not_strict(self, clean_env: pytest.MonkeyPatch) -> None:
        s = _settings("cloud", False)
        router = ModelRouter(s)
        fast = router.route(_ctx("fast_extract"))
        assert (fast.backend, fast.model_name, fast.keep_alive) == (
            "gemini",
            s.gemini_fast_model,
            None,
        )
        deep = router.route(_ctx("deep_reason"))
        assert (deep.backend, deep.model_name, deep.keep_alive) == (
            "gemini",
            s.gemini_reason_model,
            None,
        )

    @pytest.mark.parametrize("tier", ["fast_extract", "deep_reason"])
    def test_hybrid_pareto_strict_never_selects_cloud(
        self, clean_env: pytest.MonkeyPatch, tier: str
    ) -> None:
        sel = ModelRouter(_settings("hybrid_pareto", True)).route(_ctx(tier))
        assert sel.backend != "gemini"
        assert sel.backend == "ollama"

    def test_sequential_load_bookkeeping(self, clean_env: pytest.MonkeyPatch) -> None:
        s = AegisSettings(_env_file=None)
        router = ModelRouter(s)
        assert router.currently_loaded_ollama_model is None

        fast = router.route(_ctx("fast_extract"))
        router.load(fast)
        assert router.currently_loaded_ollama_model == s.ollama_fast_model

        deep = router.route(_ctx("deep_reason"))
        router.load(deep)
        assert router.currently_loaded_ollama_model == s.ollama_reason_model

        # Idempotent reload of the current selection.
        router.load(deep)
        assert router.currently_loaded_ollama_model == s.ollama_reason_model

        # Non-ollama selections are no-ops.
        router.load(ModelTierSelection(backend="deterministic", model_name=None, keep_alive=None))
        assert router.currently_loaded_ollama_model == s.ollama_reason_model
        router.load(
            ModelTierSelection(backend="gemini", model_name="gemini-2.5-pro", keep_alive=None)
        )
        assert router.currently_loaded_ollama_model == s.ollama_reason_model
