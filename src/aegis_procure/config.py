"""Runtime configuration for AEGIS-PROCURE.

Settings are read from environment variables (case-insensitive field names)
and an optional ``.env`` file. Tests can avoid the real environment with
``AegisSettings(_env_file=None, **overrides)``.

Limitation of ``enforce_airgap_guard``: it is a process-level, Python-API guard
covering ``socket.socket.connect`` and the default httpx sync/async transports.
It is not an OS-level firewall or network namespace. It cannot stop non-Python
subprocesses, compiled extensions that bypass ``socket``/``httpx``, or raw
file-descriptor tricks.
"""

from __future__ import annotations

import socket
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Literal

import httpx
from pydantic_settings import BaseSettings, SettingsConfigDict

from aegis_procure.contracts import AegisMode, ContextTuple, FrozenModel

_REDACTED = "***redacted***"


class AegisSettings(BaseSettings):
    """Typed settings. Env var names are the upper-cased field names."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_prefix="")

    # AEGIS_MODE: airgapped | cloud | hybrid_pareto
    aegis_mode: AegisMode = AegisMode.AIRGAPPED
    # AEGIS_AIRGAP_STRICT: accepts 1/0/true/false (case-insensitive)
    aegis_airgap_strict: bool = True

    # Local Ollama endpoint and models.
    ollama_host: str = "http://127.0.0.1:11434"
    ollama_fast_model: str = "gemma4:e4b"
    ollama_reason_model: str = "qwen3.5"
    ollama_keep_alive: str = "2m"

    # Cloud (Gemini). The API key is never included in repr/str output.
    gemini_api_key: str | None = None
    gemini_fast_model: str = "gemini-2.5-flash"
    gemini_reason_model: str = "gemini-2.5-pro"

    def __repr__(self) -> str:
        parts = []
        for name in type(self).model_fields:
            value = getattr(self, name)
            if name == "gemini_api_key" and value:
                value = _REDACTED
            parts.append(f"{name}={value!r}")
        return f"{type(self).__name__}({', '.join(parts)})"

    def __str__(self) -> str:
        return self.__repr__()


class AirGapViolationError(RuntimeError):
    """Raised when an outbound connection to a non-localhost destination is blocked."""

    def __init__(
        self,
        destination: str,
        reason: str = "non-localhost destination blocked",
    ) -> None:
        self.destination = destination
        self.reason = reason
        super().__init__(f"Air-gap violation: blocked connection to '{destination}' ({reason})")


_ALLOWED_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def is_allowed_destination(host: str) -> bool:
    """Return True only for the literal loopback destinations permitted in air-gap mode.

    Security decision: deliberately conservative. Only ``127.0.0.1``, ``::1`` and
    the name ``localhost`` (case-insensitive) are allowed. The rest of the
    127.0.0.0/8 block (e.g. ``127.0.0.2``) and other loopback forms such as
    IPv4-mapped IPv6 are rejected, matching the explicit requirement wording.

    Normalization: surrounding whitespace is stripped, one pair of IPv6 brackets
    (``[::1]``) is removed, and a trailing dot on ``localhost.`` is NOT accepted.
    If the value parses as an IP address it must equal 127.0.0.1 or ::1 exactly
    (by parsed value); otherwise it must be ``localhost`` ignoring case.

    No DNS resolution is performed; callers resolve names and pass the
    resulting literal through this function.
    """
    import ipaddress

    candidate = host.strip()
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    try:
        addr = ipaddress.ip_address(candidate)
    except ValueError:
        return candidate.lower() == "localhost"
    return str(addr) in _ALLOWED_HOSTS and "%" not in candidate


def _resolve_and_check(host: str) -> None:
    """Raise AirGapViolationError unless ``host`` is, or resolves to, an allowed address.

    A literal allowed host passes without DNS. Otherwise the host is resolved
    with ``socket.getaddrinfo`` and passes if at least one resolved address is
    allowed. Resolution failure is treated as blocked.
    """
    if is_allowed_destination(host):
        return
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:  # any resolution failure means blocked
        raise AirGapViolationError(host, "resolution failed; blocked defensively") from None
    for info in infos:
        resolved = str(info[4][0])
        if is_allowed_destination(resolved):
            return
    raise AirGapViolationError(host)


@contextmanager
def enforce_airgap_guard(settings: AegisSettings) -> Iterator[None]:
    """Block non-localhost outbound connections for the duration of the context.

    Patches ``socket.socket.connect``, ``httpx.HTTPTransport.handle_request`` and
    ``httpx.AsyncHTTPTransport.handle_async_request``. No-op when
    ``settings.aegis_airgap_strict`` is False. Originals are restored on exit,
    including when the body raises. See the module docstring for limitations.
    """
    if not settings.aegis_airgap_strict:
        yield
        return

    orig_connect = socket.socket.connect
    orig_handle = httpx.HTTPTransport.handle_request
    orig_ahandle = httpx.AsyncHTTPTransport.handle_async_request

    def guarded_connect(self: socket.socket, address: Any) -> Any:
        # AF_INET/AF_INET6 addresses are tuples; AF_UNIX paths (str/bytes) are local.
        if isinstance(address, tuple) and address:
            host = address[0]
            if isinstance(host, bytes):
                host = host.decode("utf-8", "replace")
            _resolve_and_check(str(host))
        return orig_connect(self, address)

    def guarded_handle(self: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        _resolve_and_check(request.url.host)
        return orig_handle(self, request)

    async def guarded_ahandle(
        self: httpx.AsyncHTTPTransport, request: httpx.Request
    ) -> httpx.Response:
        _resolve_and_check(request.url.host)
        return await orig_ahandle(self, request)

    try:
        socket.socket.connect = guarded_connect  # type: ignore[method-assign]
        httpx.HTTPTransport.handle_request = guarded_handle  # type: ignore[method-assign]
        httpx.AsyncHTTPTransport.handle_async_request = guarded_ahandle  # type: ignore[method-assign]
        yield
    finally:
        socket.socket.connect = orig_connect  # type: ignore[method-assign]
        httpx.HTTPTransport.handle_request = orig_handle  # type: ignore[method-assign]
        httpx.AsyncHTTPTransport.handle_async_request = orig_ahandle  # type: ignore[method-assign]


class ModelTierSelection(FrozenModel):
    """Result of routing: which backend and model serve a given context."""

    backend: Literal["ollama", "gemini", "deterministic"]
    model_name: str | None
    keep_alive: str | None


class ModelRouter:
    """Maps a ``ContextTuple``'s model tier to a backend and model name.

    Strict air-gap mode always wins: a cloud backend is never selected while
    ``aegis_airgap_strict`` is True. Loading is bookkeeping only in Spec 1
    (no Ollama HTTP calls); real load/unload is deferred to Spec 2.
    """

    def __init__(self, settings: AegisSettings) -> None:
        self.settings = settings
        self._loaded_ollama_model: str | None = None

    def _ollama_selection(self, context: ContextTuple) -> ModelTierSelection:
        s = self.settings
        fast = context.model_tier == "fast_extract"
        name = s.ollama_fast_model if fast else s.ollama_reason_model
        return ModelTierSelection(backend="ollama", model_name=name, keep_alive=s.ollama_keep_alive)

    def route(self, context: ContextTuple) -> ModelTierSelection:
        if context.model_tier == "deterministic":
            return ModelTierSelection(backend="deterministic", model_name=None, keep_alive=None)

        s = self.settings
        mode = s.aegis_mode
        if mode == AegisMode.CLOUD:
            if s.aegis_airgap_strict:
                raise AirGapViolationError(
                    "gemini", reason="cloud model selection blocked under strict air-gap mode"
                )
            name = (
                s.gemini_fast_model
                if context.model_tier == "fast_extract"
                else s.gemini_reason_model
            )
            return ModelTierSelection(backend="gemini", model_name=name, keep_alive=None)

        # AIRGAPPED, and HYBRID_PARETO. Placeholder: hybrid_pareto routes to
        # ollama in both strict and non-strict cases until Spec 2 defines the
        # real Pareto policy. Strict mode never selects cloud.
        return self._ollama_selection(context)

    def load(self, selection: ModelTierSelection) -> None:
        """Track the single loaded Ollama model; a new model replaces the old one."""
        if selection.backend != "ollama":
            return
        if self._loaded_ollama_model == selection.model_name:
            return
        # Unload previous (bookkeeping only), then record the new one.
        self._loaded_ollama_model = None
        self._loaded_ollama_model = selection.model_name

    @property
    def currently_loaded_ollama_model(self) -> str | None:
        return self._loaded_ollama_model
