"""Single controlled LLM boundary for AEGIS-PROCURE specialists.

This module is the ONLY place in the codebase allowed to perform LLM inference
(Ollama or Gemini). Specialists build an explicit ``ContextTuple`` and call this
adapter; they never import an HTTP client or LLM SDK for inference themselves.

Backend selection
-----------------
``AEGIS_LLM_BACKEND`` chooses between:

* ``deterministic_test`` (default): no Ollama/Gemini call and no network access.
  Results come from a specialist-supplied, parser-backed deterministic fixture.
* ``live``: dispatch to the backend/model chosen by Spec 1's ``ModelRouter``.

The variable is read directly from the environment here rather than through
``AegisSettings``. ``AegisSettings`` is a frozen Spec 1 file and uses
``extra="ignore"``, so it silently drops unknown variables; adding a field there
is out of scope for Spec 2. If ``AegisSettings`` gains this field later, it can
be adopted without changing this module's public call signatures.

Logging
-------
This module may run inside the MCP stdio server, where stdout carries JSON-RPC.
It must never ``print``; diagnostics go to the module logger only.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
import weakref
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, TypeVar
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ValidationError
from pydantic_core import to_jsonable_python

from aegis_procure.config import (
    AegisSettings,
    AirGapViolationError,
    ModelRouter,
    ModelTierSelection,
    enforce_airgap_guard,
    is_allowed_destination,
)
from aegis_procure.contracts import ContextTuple

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Backend selection (Task 9.1)
# ---------------------------------------------------------------------------

LLM_BACKEND_ENV_VAR = "AEGIS_LLM_BACKEND"

# Upper bound on structured-output repair passes (Requirement 7.10).
MAX_REPAIR_PASSES = 2


class InferenceBackend(StrEnum):
    """Configured inference backend (value of ``AEGIS_LLM_BACKEND``)."""

    DETERMINISTIC_TEST = "deterministic_test"
    LIVE = "live"


class InferenceSource(StrEnum):
    """Where a result's content actually came from.

    Kept separate from :class:`InferenceBackend` because a ``live`` backend can
    still produce a fixture result when the router selects the ``deterministic``
    tier. Only ``OLLAMA`` and ``GEMINI`` count as genuine LLM output
    (Requirement 7.4).
    """

    DETERMINISTIC_FIXTURE = "deterministic_fixture"
    OLLAMA = "ollama"
    GEMINI = "gemini"


_LLM_SOURCES = frozenset({InferenceSource.OLLAMA, InferenceSource.GEMINI})


def get_configured_backend(environ: Mapping[str, str] | None = None) -> InferenceBackend:
    """Return the backend named by ``AEGIS_LLM_BACKEND``.

    The value is stripped and lower-cased. A missing or blank value yields
    ``DETERMINISTIC_TEST`` (safe default, Requirement 7.13). Any other unknown
    value raises ``ValueError``; it never silently falls back to ``live``.
    """
    env = os.environ if environ is None else environ
    raw = env.get(LLM_BACKEND_ENV_VAR)
    if raw is None or not raw.strip():
        return InferenceBackend.DETERMINISTIC_TEST
    value = raw.strip().lower()
    try:
        return InferenceBackend(value)
    except ValueError:
        allowed = ", ".join(b.value for b in InferenceBackend)
        raise ValueError(
            f"Invalid {LLM_BACKEND_ENV_VAR}={raw!r}; expected one of: {allowed}"
        ) from None


# ---------------------------------------------------------------------------
# Result type (Task 9.1)
# ---------------------------------------------------------------------------

# A specialist-supplied pure function that derives a contract-shaped dict from
# the curated context (regex/table parsing over citations), never from
# hardcoded expected test values.
DeterministicFixture = Callable[[ContextTuple], Mapping[str, Any]]


@dataclass(frozen=True)
class LlmCallResult:
    """Outcome of one adapter call, tagged with its true origin.

    Token counts: ``None`` means "not measured" (e.g. a live backend that did
    not report usage); counts are never invented. Fixture results report ``0``
    for both, because no model was invoked.

    ``parsed is None`` means validation still failed after the bounded repair
    passes; the caller must emit ``MANUAL_CHECK``/``ALERT`` rather than a value.
    """

    backend: InferenceBackend
    source: InferenceSource
    model_name: str | None
    raw_text: str
    parsed: BaseModel | None
    validation_errors: tuple[str, ...]
    repair_attempts: int
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: float
    airgap_enforced: bool

    def __post_init__(self) -> None:
        if not 0 <= self.repair_attempts <= MAX_REPAIR_PASSES:
            raise ValueError(
                f"repair_attempts must be in 0..{MAX_REPAIR_PASSES}, got {self.repair_attempts}"
            )
        for name in ("input_tokens", "output_tokens"):
            tokens = getattr(self, name)
            if tokens is not None and tokens < 0:
                raise ValueError(f"{name} must be >= 0 or None, got {tokens}")
        if not math.isfinite(self.latency_ms) or self.latency_ms < 0:
            raise ValueError(f"latency_ms must be finite and >= 0, got {self.latency_ms}")

        if self.source is InferenceSource.DETERMINISTIC_FIXTURE:
            if self.model_name is not None:
                raise ValueError("fixture results must not carry a model_name")
            if self.input_tokens != 0 or self.output_tokens != 0:
                raise ValueError("fixture results must report 0 input/output tokens")
        else:
            if self.backend is InferenceBackend.DETERMINISTIC_TEST:
                raise ValueError(
                    f"deterministic_test backend cannot produce {self.source.value} output"
                )
            if not self.model_name or not self.model_name.strip():
                raise ValueError("LLM results must name the model that produced them")

    @property
    def is_llm_output(self) -> bool:
        """True only when an actual Ollama/Gemini model produced the content."""
        return self.source in _LLM_SOURCES

    @property
    def succeeded(self) -> bool:
        """True when the response validated against the target contract."""
        return self.parsed is not None


# ---------------------------------------------------------------------------
# Live backends (Task 9.2)
# ---------------------------------------------------------------------------
# Error policy (Requirement 7.9): every failure of a live call (timeout,
# transport error, non-2xx, malformed envelope, missing content) raises
# ``InferenceBackendError``. Neither backend ever falls back to the other.
# ``AirGapViolationError`` is never caught here; it always propagates.

OLLAMA_TIMEOUT_S = 120.0
GEMINI_TIMEOUT_S = 60.0
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"


class InferenceBackendError(RuntimeError):
    """A live Ollama/Gemini call failed. Never triggers a fallback backend."""

    def __init__(self, backend: str, reason: str) -> None:
        self.backend = backend
        self.reason = reason
        super().__init__(f"{backend} inference failed: {reason}")


@dataclass(frozen=True)
class RawInference:
    """Unvalidated text returned by one live backend call.

    Token counts come only from the backend's reported usage; ``None`` when the
    backend did not report them. ``latency_ms`` is wall time (``perf_counter``)
    of the whole backend interaction, including any model unload request.
    """

    text: str
    model_name: str
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: float
    source: InferenceSource

    def __post_init__(self) -> None:
        if self.source not in _LLM_SOURCES:
            raise ValueError(f"RawInference source must be an LLM source, got {self.source}")
        if not self.model_name.strip():
            raise ValueError("RawInference must name the model that produced it")
        for name in ("input_tokens", "output_tokens"):
            tokens = getattr(self, name)
            if tokens is not None and tokens < 0:
                raise ValueError(f"{name} must be >= 0 or None, got {tokens}")
        if not math.isfinite(self.latency_ms) or self.latency_ms < 0:
            raise ValueError(f"latency_ms must be finite and >= 0, got {self.latency_ms}")


def build_messages(
    context: ContextTuple, response_schema: Mapping[str, Any]
) -> list[dict[str, str]]:
    """Build the chat messages for one call from an explicit ``ContextTuple``.

    The system message is ``context.instruction``. The user message carries the
    curated context and the target JSON schema, both as ``sort_keys`` JSON so
    the prompt is byte-stable for identical inputs. ``allowed_tools`` are listed
    as text only; the adapter never executes tools.
    """
    curated = json.dumps(
        to_jsonable_python(context.curated_context), sort_keys=True, ensure_ascii=False
    )
    schema = json.dumps(to_jsonable_python(dict(response_schema)), sort_keys=True)
    tools = ", ".join(context.allowed_tools) if context.allowed_tools else "none"
    user = (
        f"Curated context (JSON):\n{curated}\n\n"
        f"Allowed tools (listed for reference only; no tool execution is available): {tools}\n\n"
        "Respond with a single JSON object that conforms to this JSON schema. "
        f"Do not add commentary.\n{schema}"
    )
    return [
        {"role": "system", "content": context.instruction},
        {"role": "user", "content": user},
    ]


def _reported_tokens(value: Any) -> int | None:
    """Accept only a non-negative int reported by the backend; else ``None``."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _ollama_base_url(settings: AegisSettings) -> str:
    """Return the Ollama base URL, or raise if it is not a literal loopback host.

    Applied regardless of strict mode: Ollama must always be localhost-only
    (Requirement 7.7). No DNS resolution is performed.
    """
    raw = settings.ollama_host.strip()
    try:
        url = httpx.URL(raw)
    except Exception:
        raise AirGapViolationError(raw, "ollama_host is not a valid URL") from None
    if url.scheme not in ("http", "https") or not url.host:
        raise AirGapViolationError(raw, "ollama_host must be an http(s) URL with a host")
    if not is_allowed_destination(url.host):
        raise AirGapViolationError(url.host, "ollama_host must be a localhost endpoint")
    return raw.rstrip("/")


# One lock per event loop serializes all Ollama interactions (unload, load,
# chat), so two models are never loaded or switched concurrently (Req 7.8).
_ollama_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


def _ollama_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _ollama_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _ollama_locks[loop] = lock
    return lock


async def _ollama_post(
    client: httpx.AsyncClient, url: str, payload: Mapping[str, Any], what: str
) -> dict[str, Any]:
    try:
        response = await client.post(url, json=payload)
    except httpx.TimeoutException as exc:
        raise InferenceBackendError("ollama", f"{what} timed out") from exc
    except httpx.HTTPError as exc:
        raise InferenceBackendError("ollama", f"{what} transport error: {exc}") from exc
    if not response.is_success:
        raise InferenceBackendError("ollama", f"{what} returned HTTP {response.status_code}")
    try:
        body = response.json()
    except ValueError:
        raise InferenceBackendError("ollama", f"{what} returned a non-JSON body") from None
    if not isinstance(body, dict):
        raise InferenceBackendError("ollama", f"{what} returned a non-object JSON body")
    return body


async def _call_ollama(
    settings: AegisSettings,
    router: ModelRouter,
    selection: ModelTierSelection,
    context: ContextTuple,
    response_schema: Mapping[str, Any],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout_s: float = OLLAMA_TIMEOUT_S,
) -> RawInference:
    """Run one non-streaming structured chat call against the local Ollama.

    Sequence, all under one lock and inside ``enforce_airgap_guard``:
    1. if a different model is recorded as loaded, unload it via
       ``POST /api/generate {"model": <previous>, "keep_alive": 0}``;
    2. ``router.load(selection)`` (Spec 1 bookkeeping);
    3. ``POST /api/chat`` with ``format`` set to the JSON schema.
    If the unload fails, the new model is not loaded and the error propagates.
    """
    if selection.backend != "ollama":
        raise ValueError(f"_call_ollama requires an ollama selection, got {selection.backend!r}")
    model = selection.model_name
    if not model or not model.strip():
        raise ValueError("ollama selection must name a model")
    base = _ollama_base_url(settings)

    chat_payload: dict[str, Any] = {
        "model": model,
        "messages": build_messages(context, response_schema),
        "stream": False,
        "format": dict(response_schema),
        "options": {"temperature": 0},
    }
    if selection.keep_alive is not None:
        chat_payload["keep_alive"] = selection.keep_alive

    start = time.perf_counter()
    async with _ollama_lock():
        with enforce_airgap_guard(settings):
            async with httpx.AsyncClient(transport=transport, timeout=timeout_s) as client:
                previous = router.currently_loaded_ollama_model
                if previous is not None and previous != model:
                    logger.debug("Unloading Ollama model %s before loading %s", previous, model)
                    await _ollama_post(
                        client,
                        f"{base}/api/generate",
                        {"model": previous, "keep_alive": 0},
                        "model unload",
                    )
                router.load(selection)
                body = await _ollama_post(client, f"{base}/api/chat", chat_payload, "chat")
    latency_ms = (time.perf_counter() - start) * 1000.0

    message = body.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or not content.strip():
        raise InferenceBackendError("ollama", "chat response is missing message.content")
    return RawInference(
        text=content,
        model_name=model,
        input_tokens=_reported_tokens(body.get("prompt_eval_count")),
        output_tokens=_reported_tokens(body.get("eval_count")),
        latency_ms=latency_ms,
        source=InferenceSource.OLLAMA,
    )


# Gemini ``responseSchema`` accepts an OpenAPI-style subset, not full JSON
# Schema: it rejects ``$defs``/``$ref``, ``additionalProperties``, ``title``,
# ``default`` and similar. Design choice: sanitize the Pydantic schema by
# inlining non-recursive ``$ref``s, folding ``Optional`` (``anyOf`` with
# ``null``) into ``nullable``, turning ``const`` into a one-value ``enum`` and
# dropping every other keyword. If the schema cannot be expressed (recursive or
# unresolvable ``$ref``), ``responseSchema`` is omitted. In every case the
# schema is still in the prompt text and the caller validates the output
# against the Pydantic contract, so sanitizing only loosens decoding, never
# acceptance.
_GEMINI_SCHEMA_KEYS = frozenset(
    {
        "type",
        "format",
        "description",
        "nullable",
        "enum",
        "properties",
        "required",
        "items",
        "minItems",
        "maxItems",
        "minimum",
        "maximum",
        "anyOf",
    }
)


class _UnsupportedSchemaError(ValueError):
    pass


def gemini_response_schema(schema: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return a Gemini-compatible copy of ``schema``, or ``None`` if not expressible."""
    defs = schema.get("$defs", {})

    def resolve(ref: str) -> Mapping[str, Any]:
        prefix = "#/$defs/"
        if not ref.startswith(prefix) or ref[len(prefix) :] not in defs:
            raise _UnsupportedSchemaError(f"unresolvable $ref {ref!r}")
        return defs[ref[len(prefix) :]]

    def convert(node: Mapping[str, Any], seen: frozenset[str]) -> dict[str, Any]:
        if "$ref" in node:
            ref = node["$ref"]
            if ref in seen:
                raise _UnsupportedSchemaError(f"recursive $ref {ref!r}")
            merged = {**resolve(ref), **{k: v for k, v in node.items() if k != "$ref"}}
            return convert(merged, seen | {ref})
        options = node.get("anyOf")
        if isinstance(options, list):
            non_null = [o for o in options if o.get("type") != "null"]
            if len(non_null) < len(options) and len(non_null) == 1:
                rest = {k: v for k, v in node.items() if k != "anyOf"}
                out = convert({**non_null[0], **rest}, seen)
                out["nullable"] = True
                return out
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key == "const":
                out["enum"] = [value]
            elif key not in _GEMINI_SCHEMA_KEYS:
                continue
            elif key == "properties":
                out[key] = {name: convert(sub, seen) for name, sub in value.items()}
            elif key == "items" and isinstance(value, Mapping):
                out[key] = convert(value, seen)
            elif key == "anyOf":
                out[key] = [convert(sub, seen) for sub in value]
            else:
                out[key] = value
        if "enum" in out and "type" not in out:
            out["type"] = "string"
        return out

    try:
        return convert(schema, frozenset())
    except (_UnsupportedSchemaError, AttributeError, TypeError) as exc:
        logger.debug("Omitting Gemini responseSchema: %s", exc)
        return None


_REDACTED_SECRET = "***redacted***"


def _redact(text: str, secret: str) -> str:
    return text.replace(secret, _REDACTED_SECRET) if secret else text


async def _call_gemini(
    settings: AegisSettings,
    selection: ModelTierSelection,
    context: ContextTuple,
    response_schema: Mapping[str, Any],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout_s: float = GEMINI_TIMEOUT_S,
) -> RawInference:
    """Run one ``generateContent`` call against the Gemini API.

    Hard-blocked under strict air-gap mode before any network activity,
    independent of what the router returned (Requirement 7.6). The API key is
    read from settings (env), sent only in the ``x-goog-api-key`` header, and
    never logged or included in exception messages.
    """
    if selection.backend != "gemini":
        raise ValueError(f"_call_gemini requires a gemini selection, got {selection.backend!r}")
    if settings.aegis_airgap_strict:
        raise AirGapViolationError("gemini", reason="Gemini call blocked under strict air-gap mode")
    api_key = settings.gemini_api_key
    if not api_key or not api_key.strip():
        raise InferenceBackendError("gemini", "GEMINI_API_KEY is not configured")
    model = selection.model_name
    if not model or not model.strip():
        raise ValueError("gemini selection must name a model")

    system, user = build_messages(context, response_schema)
    generation_config: dict[str, Any] = {
        "temperature": 0,
        "responseMimeType": "application/json",
    }
    sanitized = gemini_response_schema(response_schema)
    if sanitized is not None:
        generation_config["responseSchema"] = sanitized
    payload = {
        "systemInstruction": {"parts": [{"text": system["content"]}]},
        "contents": [{"role": "user", "parts": [{"text": user["content"]}]}],
        "generationConfig": generation_config,
    }
    url = f"{GEMINI_API_BASE}/models/{quote(model, safe='-._~')}:generateContent"

    start = time.perf_counter()
    with enforce_airgap_guard(settings):
        async with httpx.AsyncClient(transport=transport, timeout=timeout_s) as client:
            try:
                response = await client.post(url, json=payload, headers={"x-goog-api-key": api_key})
            except httpx.TimeoutException:
                raise InferenceBackendError("gemini", "generateContent timed out") from None
            except httpx.HTTPError as exc:
                reason = _redact(f"transport error: {type(exc).__name__}: {exc}", api_key)
                raise InferenceBackendError("gemini", reason) from None
    latency_ms = (time.perf_counter() - start) * 1000.0

    if not response.is_success:
        raise InferenceBackendError(
            "gemini", f"generateContent returned HTTP {response.status_code}"
        )
    try:
        body = response.json()
    except ValueError:
        raise InferenceBackendError("gemini", "generateContent returned a non-JSON body") from None
    candidates = body.get("candidates") if isinstance(body, dict) else None
    if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
        raise InferenceBackendError("gemini", "response has no candidates")
    content = candidates[0].get("content")
    parts = content.get("parts") if isinstance(content, dict) else None
    texts = (
        [p["text"] for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str)]
        if isinstance(parts, list)
        else []
    )
    text = "".join(texts)
    if not text.strip():
        raise InferenceBackendError("gemini", "response candidate has no text parts")
    usage = body.get("usageMetadata")
    usage = usage if isinstance(usage, dict) else {}
    return RawInference(
        text=text,
        model_name=model,
        input_tokens=_reported_tokens(usage.get("promptTokenCount")),
        output_tokens=_reported_tokens(usage.get("candidatesTokenCount")),
        latency_ms=latency_ms,
        source=InferenceSource.GEMINI,
    )


# ---------------------------------------------------------------------------
# Structured call with bounded repair (Task 9.3)
# ---------------------------------------------------------------------------
# Repair safety (Requirements 7.10, 7.12): a repair call sees only the
# validation errors, the (truncated) previous output, a fixed instruction and
# the target schema. It never receives the original curated evidence or solver
# outputs, and every repaired output is re-validated, including the caller's
# ``evidence_check``, so a repair cannot introduce values the evidence does not
# support. Deterministic fixture results are never repaired.

M = TypeVar("M", bound=BaseModel)

# Caps that keep repair prompts small and error tuples concise.
MAX_REPAIR_PREVIOUS_OUTPUT_CHARS = 4000
MAX_REPORTED_ERRORS = 20
MAX_ERROR_CHARS = 300

REPAIR_INSTRUCTION = (
    "Return corrected JSON only. Your previous output failed validation. Fix only the "
    "listed validation errors so the output conforms to the JSON schema. Do not add "
    "fields, commentary, or values that were not in the previous output."
)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _format_validation_error(exc: ValidationError) -> list[str]:
    """Render ``loc: msg`` strings without echoing input values."""
    out = []
    for err in exc.errors(include_url=False, include_input=False, include_context=False):
        loc = ".".join(str(p) for p in err.get("loc", ())) or "<root>"
        out.append(f"{loc}: {err.get('msg', 'invalid')}")
    return out


def _validate(
    text: str,
    response_model: type[M],
    evidence_check: Callable[[M], Sequence[str]] | None,
) -> tuple[M | None, tuple[str, ...]]:
    """Validate JSON ``text`` against the contract, then the evidence check.

    ``model_validate_json`` is used for both live and fixture outputs so both
    go through one validation path (Requirement 7.3), and so strict contracts
    accept JSON-native forms (lists for tuples, strings for enums).
    """
    try:
        parsed = response_model.model_validate_json(text)
    except ValidationError as exc:
        errors = _format_validation_error(exc)
    else:
        problems = list(evidence_check(parsed)) if evidence_check is not None else []
        if not problems:
            return parsed, ()
        errors = [f"evidence: {p}" for p in problems]
    if len(errors) > MAX_REPORTED_ERRORS:
        dropped = len(errors) - MAX_REPORTED_ERRORS
        errors = [*errors[:MAX_REPORTED_ERRORS], f"... {dropped} more error(s) omitted"]
    return None, tuple(_clip(e, MAX_ERROR_CHARS) for e in errors)


def _repair_context(
    original: ContextTuple, errors: Sequence[str], previous_output: str
) -> ContextTuple:
    """Minimum context for one repair pass; excludes the original evidence."""
    return ContextTuple(
        instruction=REPAIR_INSTRUCTION,
        curated_context={
            "validation_errors": list(errors),
            "previous_output": _clip(previous_output, MAX_REPAIR_PREVIOUS_OUTPUT_CHARS),
        },
        allowed_tools=[],
        model_tier=original.model_tier,
    )


def _run_fixture(
    settings: AegisSettings,
    backend: InferenceBackend,
    context: ContextTuple,
    response_model: type[M],
    deterministic_fixture: DeterministicFixture,
    evidence_check: Callable[[M], Sequence[str]] | None,
) -> LlmCallResult:
    start = time.perf_counter()
    output = deterministic_fixture(context)
    parsed: M | None = None
    if isinstance(output, Mapping):
        try:
            raw_text = json.dumps(to_jsonable_python(dict(output)), sort_keys=True)
        except (TypeError, ValueError) as exc:
            raw_text = ""
            errors: tuple[str, ...] = (f"fixture output is not JSON-serializable: {exc}",)
        else:
            parsed, errors = _validate(raw_text, response_model, evidence_check)
    else:
        raw_text = ""
        errors = (f"fixture returned {type(output).__name__}, expected a mapping",)
    latency_ms = (time.perf_counter() - start) * 1000.0
    if parsed is None:
        # A fixture is parser-backed code, so an invalid result is a programming
        # error. It is reported, never repaired.
        logger.warning(
            "Deterministic fixture output failed %s validation (%d error(s))",
            response_model.__name__,
            len(errors),
        )
    return LlmCallResult(
        backend=backend,
        source=InferenceSource.DETERMINISTIC_FIXTURE,
        model_name=None,
        raw_text=raw_text,
        parsed=parsed,
        validation_errors=errors,
        repair_attempts=0,
        input_tokens=0,
        output_tokens=0,
        latency_ms=latency_ms,
        airgap_enforced=settings.aegis_airgap_strict,
    )


def _sum_tokens(values: Sequence[int | None]) -> int | None:
    if any(v is None for v in values):
        return None
    return sum(v for v in values if v is not None)


async def call_structured(
    settings: AegisSettings,
    router: ModelRouter,
    context: ContextTuple,
    response_model: type[M],
    deterministic_fixture: DeterministicFixture,
    *,
    evidence_check: Callable[[M], Sequence[str]] | None = None,
    backend: InferenceBackend | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> LlmCallResult:
    """Produce a validated ``response_model`` instance for ``context``.

    Dispatch: the ``deterministic`` tier or the ``deterministic_test`` backend
    uses ``deterministic_fixture`` with no routing and no network. Otherwise
    the backend/model come from ``router.route`` and the call goes to Ollama or
    Gemini, followed by at most ``MAX_REPAIR_PASSES`` repair passes.

    ``evidence_check`` returns problems with a parsed result (for example a
    cited value absent from the curated evidence); any problem counts as a
    validation failure.

    Never raises for validation failures or ``InferenceBackendError``: those
    yield ``parsed=None`` with ``validation_errors`` so the specialist emits
    ``MANUAL_CHECK``/``ALERT``. No other backend is tried. ``AirGapViolationError``
    always propagates.
    """
    chosen = get_configured_backend() if backend is None else backend
    if chosen is InferenceBackend.DETERMINISTIC_TEST or context.model_tier == "deterministic":
        return _run_fixture(
            settings, chosen, context, response_model, deterministic_fixture, evidence_check
        )

    selection = router.route(context)  # AirGapViolationError propagates.
    if selection.backend == "deterministic":
        return _run_fixture(
            settings, chosen, context, response_model, deterministic_fixture, evidence_check
        )
    source = InferenceSource.OLLAMA if selection.backend == "ollama" else InferenceSource.GEMINI
    schema = response_model.model_json_schema()

    async def infer(ctx: ContextTuple) -> RawInference:
        if selection.backend == "ollama":
            return await _call_ollama(settings, router, selection, ctx, schema, transport=transport)
        return await _call_gemini(settings, selection, ctx, schema, transport=transport)

    input_tokens: list[int | None] = []
    output_tokens: list[int | None] = []
    latency_ms = 0.0
    raw_text = ""
    parsed: M | None = None
    errors: tuple[str, ...] = ()
    repairs = 0
    call_context = context

    while True:
        start = time.perf_counter()
        try:
            raw = await infer(call_context)
        except InferenceBackendError as exc:
            latency_ms += (time.perf_counter() - start) * 1000.0
            input_tokens.append(None)
            output_tokens.append(None)
            logger.warning("Structured %s call failed: %s", response_model.__name__, exc)
            errors = (*errors, _clip(f"inference backend error: {exc}", MAX_ERROR_CHARS))
            parsed = None
            break
        latency_ms += (time.perf_counter() - start) * 1000.0
        input_tokens.append(raw.input_tokens)
        output_tokens.append(raw.output_tokens)
        raw_text = raw.text
        parsed, errors = _validate(raw_text, response_model, evidence_check)
        if parsed is not None or repairs >= MAX_REPAIR_PASSES:
            break
        repairs += 1
        logger.info(
            "Repair pass %d/%d for %s (%d error(s))",
            repairs,
            MAX_REPAIR_PASSES,
            response_model.__name__,
            len(errors),
        )
        call_context = _repair_context(context, errors, raw_text)

    if parsed is None:
        logger.warning(
            "Structured %s output unresolved after %d repair pass(es)",
            response_model.__name__,
            repairs,
        )
    return LlmCallResult(
        backend=chosen,
        source=source,
        model_name=selection.model_name,
        raw_text=raw_text,
        parsed=parsed,
        validation_errors=() if parsed is not None else errors,
        repair_attempts=repairs,
        input_tokens=_sum_tokens(input_tokens),
        output_tokens=_sum_tokens(output_tokens),
        latency_ms=latency_ms,
        airgap_enforced=settings.aegis_airgap_strict,
    )
