"""Tests for the LLM adapter boundary (specialists/llm_adapter.py)."""

from __future__ import annotations

import ast
import json
import socket
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

import aegis_procure.ingestion
import aegis_procure.specialists
from aegis_procure.config import (
    AegisSettings,
    AirGapViolationError,
    ModelRouter,
    ModelTierSelection,
    enforce_airgap_guard,
)
from aegis_procure.contracts import AegisMode, ContextTuple, FrozenModel
from aegis_procure.specialists.llm_adapter import (
    LLM_BACKEND_ENV_VAR,
    MAX_REPAIR_PASSES,
    REPAIR_INSTRUCTION,
    InferenceBackend,
    InferenceBackendError,
    InferenceSource,
    LlmCallResult,
    _call_gemini,
    _call_ollama,
    build_messages,
    call_structured,
    gemini_response_schema,
    get_configured_backend,
)


def _fixture_result(**overrides: Any) -> LlmCallResult:
    kwargs: dict[str, Any] = {
        "backend": InferenceBackend.DETERMINISTIC_TEST,
        "source": InferenceSource.DETERMINISTIC_FIXTURE,
        "model_name": None,
        "raw_text": "{}",
        "parsed": None,
        "validation_errors": (),
        "repair_attempts": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "latency_ms": 0.0,
        "airgap_enforced": True,
    }
    kwargs.update(overrides)
    return LlmCallResult(**kwargs)


# --- get_configured_backend --------------------------------------------------


@pytest.mark.parametrize("env", [{}, {LLM_BACKEND_ENV_VAR: ""}, {LLM_BACKEND_ENV_VAR: "   "}])
def test_backend_defaults_to_deterministic_when_unset_or_blank(env: dict[str, str]) -> None:
    assert get_configured_backend(env) is InferenceBackend.DETERMINISTIC_TEST


def test_backend_reads_process_environment_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(LLM_BACKEND_ENV_VAR, raising=False)
    assert get_configured_backend() is InferenceBackend.DETERMINISTIC_TEST
    monkeypatch.setenv(LLM_BACKEND_ENV_VAR, "live")
    assert get_configured_backend() is InferenceBackend.LIVE


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("live", InferenceBackend.LIVE),
        (" LIVE ", InferenceBackend.LIVE),
        ("deterministic_test", InferenceBackend.DETERMINISTIC_TEST),
        ("Deterministic_Test", InferenceBackend.DETERMINISTIC_TEST),
    ],
)
def test_backend_explicit_values_case_insensitive(raw: str, expected: InferenceBackend) -> None:
    assert get_configured_backend({LLM_BACKEND_ENV_VAR: raw}) is expected


@pytest.mark.parametrize("raw", ["ollama", "gemini", "prod", "deterministic"])
def test_backend_unknown_value_raises(raw: str) -> None:
    with pytest.raises(ValueError, match=LLM_BACKEND_ENV_VAR):
        get_configured_backend({LLM_BACKEND_ENV_VAR: raw})


# --- LlmCallResult invariants -----------------------------------------------


def test_fixture_result_is_not_llm_output() -> None:
    result = _fixture_result()
    assert result.is_llm_output is False
    assert result.model_name is None
    assert result.succeeded is False


def test_fixture_result_rejects_model_name() -> None:
    with pytest.raises(ValueError, match="model_name"):
        _fixture_result(model_name="gemma4:e4b")


def test_fixture_result_rejects_nonzero_tokens() -> None:
    with pytest.raises(ValueError, match="tokens"):
        _fixture_result(input_tokens=12)


def test_deterministic_backend_cannot_claim_llm_source() -> None:
    with pytest.raises(ValueError, match="deterministic_test"):
        _fixture_result(source=InferenceSource.OLLAMA, model_name="gemma4:e4b")


def test_live_ollama_result_is_llm_output_with_unknown_tokens() -> None:
    result = _fixture_result(
        backend=InferenceBackend.LIVE,
        source=InferenceSource.OLLAMA,
        model_name="gemma4:e4b",
        input_tokens=None,
        output_tokens=None,
    )
    assert result.is_llm_output is True


def test_llm_result_requires_model_name() -> None:
    with pytest.raises(ValueError, match="model"):
        _fixture_result(backend=InferenceBackend.LIVE, source=InferenceSource.GEMINI)


@pytest.mark.parametrize("attempts", [-1, MAX_REPAIR_PASSES + 1])
def test_repair_attempts_out_of_bounds_rejected(attempts: int) -> None:
    with pytest.raises(ValueError, match="repair_attempts"):
        _fixture_result(repair_attempts=attempts)


def test_negative_tokens_and_latency_rejected() -> None:
    live = {"backend": InferenceBackend.LIVE, "source": InferenceSource.OLLAMA, "model_name": "m"}
    with pytest.raises(ValueError, match="output_tokens"):
        _fixture_result(**live, output_tokens=-1)
    with pytest.raises(ValueError, match="latency_ms"):
        _fixture_result(latency_ms=-0.5)


# --- Live backends (Task 9.2), all offline via httpx.MockTransport ----------

_SCHEMA: dict[str, Any] = {
    "type": "object",
    "title": "Answer",
    "properties": {"value": {"type": "string", "title": "Value"}},
    "required": ["value"],
    "additionalProperties": False,
}
_API_KEY = "test-secret-key-123"


def _ctx(tier: str = "fast_extract") -> ContextTuple:
    return ContextTuple(
        instruction="Extract the rated current.",
        curated_context={"quote": "Rated current 4000 A", "doc_id": "SPEC-01"},
        allowed_tools=["lookup_oem_sku"],
        model_tier=tier,  # type: ignore[arg-type]
    )


def _recording(
    respond: Callable[[httpx.Request], httpx.Response],
) -> tuple[httpx.MockTransport, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return respond(request)

    return httpx.MockTransport(handler), seen


def _ollama_ok(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/api/generate":
        return httpx.Response(200, json={"done": True})
    return httpx.Response(
        200,
        json={
            "model": json.loads(request.content)["model"],
            "message": {"role": "assistant", "content": '{"value": "4000 A"}'},
            "prompt_eval_count": 42,
            "eval_count": 7,
        },
    )


def _ollama_selection(router: ModelRouter, tier: str = "fast_extract") -> ModelTierSelection:
    return router.route(_ctx(tier))


def test_build_messages_shape_is_stable() -> None:
    msgs = build_messages(_ctx(), _SCHEMA)
    assert [m["role"] for m in msgs] == ["system", "user"]
    assert msgs[0]["content"] == "Extract the rated current."
    user = msgs[1]["content"]
    assert json.dumps(_ctx().curated_context, sort_keys=True) in user
    assert json.dumps(_SCHEMA, sort_keys=True) in user
    assert "lookup_oem_sku" in user
    assert build_messages(_ctx(), _SCHEMA) == msgs


async def test_ollama_happy_path_parses_content_and_tokens() -> None:
    settings = AegisSettings(_env_file=None)
    router = ModelRouter(settings)
    transport, seen = _recording(_ollama_ok)
    selection = _ollama_selection(router)

    raw = await _call_ollama(settings, router, selection, _ctx(), _SCHEMA, transport=transport)

    assert raw.text == '{"value": "4000 A"}'
    assert raw.source is InferenceSource.OLLAMA
    assert raw.model_name == settings.ollama_fast_model
    assert (raw.input_tokens, raw.output_tokens) == (42, 7)
    assert raw.latency_ms >= 0
    assert [r.url.path for r in seen] == ["/api/chat"]
    body = json.loads(seen[0].content)
    assert body["stream"] is False
    assert body["format"] == _SCHEMA
    assert body["options"] == {"temperature": 0}
    assert body["keep_alive"] == settings.ollama_keep_alive
    assert seen[0].url.host == "127.0.0.1"
    assert router.currently_loaded_ollama_model == settings.ollama_fast_model


async def test_ollama_tokens_none_when_not_reported() -> None:
    settings = AegisSettings(_env_file=None)
    router = ModelRouter(settings)
    transport, _ = _recording(lambda _r: httpx.Response(200, json={"message": {"content": "{}"}}))
    raw = await _call_ollama(
        settings, router, _ollama_selection(router), _ctx(), _SCHEMA, transport=transport
    )
    assert raw.input_tokens is None
    assert raw.output_tokens is None


async def test_ollama_unloads_previous_model_before_switching() -> None:
    settings = AegisSettings(_env_file=None)
    router = ModelRouter(settings)
    transport, seen = _recording(_ollama_ok)

    await _call_ollama(
        settings, router, _ollama_selection(router), _ctx(), _SCHEMA, transport=transport
    )
    # Same model again: no unload.
    await _call_ollama(
        settings, router, _ollama_selection(router), _ctx(), _SCHEMA, transport=transport
    )
    assert [r.url.path for r in seen] == ["/api/chat", "/api/chat"]

    seen.clear()
    deep = _ollama_selection(router, "deep_reason")
    await _call_ollama(settings, router, deep, _ctx("deep_reason"), _SCHEMA, transport=transport)

    assert [r.url.path for r in seen] == ["/api/generate", "/api/chat"]
    assert json.loads(seen[0].content) == {"model": settings.ollama_fast_model, "keep_alive": 0}
    assert json.loads(seen[1].content)["model"] == settings.ollama_reason_model
    assert router.currently_loaded_ollama_model == settings.ollama_reason_model


async def test_ollama_failed_unload_does_not_load_new_model() -> None:
    settings = AegisSettings(_env_file=None)
    router = ModelRouter(settings)
    ok, _ = _recording(_ollama_ok)
    await _call_ollama(settings, router, _ollama_selection(router), _ctx(), _SCHEMA, transport=ok)

    failing, seen = _recording(lambda _r: httpx.Response(500, json={"error": "boom"}))
    deep = _ollama_selection(router, "deep_reason")
    with pytest.raises(InferenceBackendError, match="unload"):
        await _call_ollama(settings, router, deep, _ctx(), _SCHEMA, transport=failing)
    assert [r.url.path for r in seen] == ["/api/generate"]
    assert router.currently_loaded_ollama_model == settings.ollama_fast_model


@pytest.mark.parametrize(
    "host", ["http://10.0.0.5:11434", "http://ollama.example.com", "http://127.0.0.2:11434"]
)
async def test_ollama_non_localhost_host_rejected_without_request(host: str) -> None:
    settings = AegisSettings(_env_file=None, ollama_host=host, aegis_airgap_strict=False)
    router = ModelRouter(settings)
    transport, seen = _recording(_ollama_ok)
    with pytest.raises(AirGapViolationError):
        await _call_ollama(
            settings, router, _ollama_selection(router), _ctx(), _SCHEMA, transport=transport
        )
    assert seen == []
    assert router.currently_loaded_ollama_model is None


def _raise_timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("slow", request=request)


@pytest.mark.parametrize(
    ("respond", "reason"),
    [
        (_raise_timeout, "timed out"),
        (lambda _r: httpx.Response(500, text="oops"), "HTTP 500"),
        (lambda _r: httpx.Response(200, text="not json"), "non-JSON"),
        (lambda _r: httpx.Response(200, json={"done": True}), "message.content"),
    ],
)
async def test_ollama_failures_raise_without_fallback(
    respond: Callable[[httpx.Request], httpx.Response], reason: str
) -> None:
    # Non-strict cloud-capable settings: a fallback to Gemini would be possible
    # if the adapter tried one, so the absence of any non-Ollama request matters.
    settings = AegisSettings(_env_file=None, aegis_airgap_strict=False, gemini_api_key=_API_KEY)
    router = ModelRouter(settings)
    transport, seen = _recording(respond)
    with pytest.raises(InferenceBackendError, match=reason):
        await _call_ollama(
            settings, router, _ollama_selection(router), _ctx(), _SCHEMA, transport=transport
        )
    assert seen and all(r.url.host == "127.0.0.1" for r in seen)


def _gemini_ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "candidates": [{"content": {"parts": [{"text": '{"value": '}, {"text": '"4000 A"}'}]}}],
            "usageMetadata": {"promptTokenCount": 30, "candidatesTokenCount": 5},
        },
    )


def _gemini_selection() -> ModelTierSelection:
    return ModelTierSelection(backend="gemini", model_name="gemini-2.5-flash", keep_alive=None)


async def test_gemini_blocked_under_strict_mode_with_zero_requests() -> None:
    settings = AegisSettings(
        _env_file=None,
        aegis_mode=AegisMode.CLOUD,
        aegis_airgap_strict=True,
        gemini_api_key=_API_KEY,
    )
    transport, seen = _recording(_gemini_ok)
    with pytest.raises(AirGapViolationError, match="gemini"):
        await _call_gemini(settings, _gemini_selection(), _ctx(), _SCHEMA, transport=transport)
    assert seen == []


async def test_gemini_missing_key_raises() -> None:
    settings = AegisSettings(_env_file=None, aegis_airgap_strict=False, gemini_api_key=None)
    transport, seen = _recording(_gemini_ok)
    with pytest.raises(InferenceBackendError, match="GEMINI_API_KEY"):
        await _call_gemini(settings, _gemini_selection(), _ctx(), _SCHEMA, transport=transport)
    assert seen == []


async def test_gemini_happy_path_key_only_in_header() -> None:
    settings = AegisSettings(
        _env_file=None,
        aegis_mode=AegisMode.CLOUD,
        aegis_airgap_strict=False,
        gemini_api_key=_API_KEY,
    )
    transport, seen = _recording(_gemini_ok)
    raw = await _call_gemini(settings, _gemini_selection(), _ctx(), _SCHEMA, transport=transport)

    assert raw.text == '{"value": "4000 A"}'
    assert raw.source is InferenceSource.GEMINI
    assert (raw.input_tokens, raw.output_tokens) == (30, 5)
    (req,) = seen
    assert req.url.path == "/v1beta/models/gemini-2.5-flash:generateContent"
    assert req.headers["x-goog-api-key"] == _API_KEY
    assert _API_KEY not in str(req.url)
    body = json.loads(req.content)
    assert _API_KEY not in req.content.decode()
    config = body["generationConfig"]
    assert config["temperature"] == 0
    assert config["responseMimeType"] == "application/json"
    assert "additionalProperties" not in config["responseSchema"]
    assert "title" not in json.dumps(config["responseSchema"])


async def test_gemini_tokens_none_when_usage_absent() -> None:
    settings = AegisSettings(_env_file=None, aegis_airgap_strict=False, gemini_api_key=_API_KEY)
    transport, _ = _recording(
        lambda _r: httpx.Response(
            200, json={"candidates": [{"content": {"parts": [{"text": "{}"}]}}]}
        )
    )
    raw = await _call_gemini(settings, _gemini_selection(), _ctx(), _SCHEMA, transport=transport)
    assert raw.input_tokens is None
    assert raw.output_tokens is None


def _gemini_transport_error(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError(f"failed with key {_API_KEY}", request=request)


@pytest.mark.parametrize(
    ("respond", "reason"),
    [
        (_raise_timeout, "timed out"),
        (_gemini_transport_error, "transport error"),
        (lambda _r: httpx.Response(403, json={"error": {"message": _API_KEY}}), "HTTP 403"),
        (lambda _r: httpx.Response(200, text="<html>"), "non-JSON"),
        (lambda _r: httpx.Response(200, json={"promptFeedback": {}}), "no candidates"),
    ],
)
async def test_gemini_failures_raise_without_fallback_or_key_leak(
    respond: Callable[[httpx.Request], httpx.Response], reason: str
) -> None:
    settings = AegisSettings(_env_file=None, aegis_airgap_strict=False, gemini_api_key=_API_KEY)
    transport, seen = _recording(respond)
    with pytest.raises(InferenceBackendError, match=reason) as excinfo:
        await _call_gemini(settings, _gemini_selection(), _ctx(), _SCHEMA, transport=transport)
    assert _API_KEY not in str(excinfo.value)
    assert _API_KEY not in repr(excinfo.value)
    assert excinfo.value.__cause__ is None
    assert len(seen) == 1
    assert seen[0].url.host == "generativelanguage.googleapis.com"


def test_gemini_schema_sanitizer_inlines_refs_and_optionals() -> None:
    schema = {
        "type": "object",
        "$defs": {"Unit": {"type": "string", "enum": ["A", "kA"], "title": "Unit"}},
        "properties": {
            "unit": {"$ref": "#/$defs/Unit"},
            "note": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
            "kind": {"const": "rating"},
        },
        "required": ["unit"],
        "additionalProperties": False,
    }
    out = gemini_response_schema(schema)
    assert out == {
        "type": "object",
        "properties": {
            "unit": {"type": "string", "enum": ["A", "kA"]},
            "note": {"type": "string", "nullable": True},
            "kind": {"enum": ["rating"], "type": "string"},
        },
        "required": ["unit"],
    }


def test_gemini_schema_sanitizer_omits_recursive_schema() -> None:
    schema = {
        "$defs": {"Node": {"type": "object", "properties": {"child": {"$ref": "#/$defs/Node"}}}},
        "$ref": "#/$defs/Node",
    }
    assert gemini_response_schema(schema) is None


# --- call_structured (Task 9.3) ---------------------------------------------


class _Rating(FrozenModel):
    value: str
    doc_id: str


def _rating_fixture(ctx: ContextTuple) -> dict[str, Any]:
    """Parser-backed fixture: extracts the rating from the curated quote."""
    import re

    match = re.search(r"\d+ A\b", ctx.curated_context["quote"])
    assert match is not None
    return {"value": match.group(0), "doc_id": ctx.curated_context["doc_id"]}


def _value_in_evidence(parsed: _Rating) -> list[str]:
    quote = _ctx().curated_context["quote"]
    return [] if parsed.value in quote else [f"value {parsed.value!r} not in cited evidence"]


def _chat_replies(*contents: str) -> Callable[[httpx.Request], httpx.Response]:
    """Ollama handler answering successive /api/chat calls with ``contents``."""
    queue = list(contents)

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/generate":
            return httpx.Response(200, json={"done": True})
        content = queue.pop(0) if len(queue) > 1 else queue[0]
        return httpx.Response(
            200,
            json={"message": {"content": content}, "prompt_eval_count": 10, "eval_count": 3},
        )

    return respond


_VALID = '{"value": "4000 A", "doc_id": "SPEC-01"}'
_INVALID = '{"value": 4000}'


def _chat_bodies(seen: list[httpx.Request]) -> list[dict[str, Any]]:
    return [json.loads(r.content) for r in seen if r.url.path == "/api/chat"]


@pytest.mark.parametrize("tier", ["fast_extract", "deterministic"])
async def test_call_structured_deterministic_backend_uses_fixture_without_http(tier: str) -> None:
    settings = AegisSettings(_env_file=None)
    router = ModelRouter(settings)
    transport, seen = _recording(_ollama_ok)

    result = await call_structured(
        settings,
        router,
        _ctx(tier),
        _Rating,
        _rating_fixture,
        backend=InferenceBackend.DETERMINISTIC_TEST,
        transport=transport,
    )

    assert seen == []
    assert router.currently_loaded_ollama_model is None
    assert result.parsed == _Rating(value="4000 A", doc_id="SPEC-01")
    assert result.source is InferenceSource.DETERMINISTIC_FIXTURE
    assert result.is_llm_output is False
    assert result.model_name is None
    assert (result.input_tokens, result.output_tokens, result.repair_attempts) == (0, 0, 0)


async def test_call_structured_deterministic_tier_with_live_backend_uses_fixture() -> None:
    settings = AegisSettings(_env_file=None, aegis_mode=AegisMode.CLOUD, aegis_airgap_strict=True)
    transport, seen = _recording(_ollama_ok)
    result = await call_structured(
        settings,
        ModelRouter(settings),
        _ctx("deterministic"),
        _Rating,
        _rating_fixture,
        backend=InferenceBackend.LIVE,
        transport=transport,
    )
    assert seen == []
    assert result.backend is InferenceBackend.LIVE
    assert result.source is InferenceSource.DETERMINISTIC_FIXTURE
    assert result.succeeded


async def test_call_structured_invalid_fixture_is_reported_not_repaired() -> None:
    settings = AegisSettings(_env_file=None)
    result = await call_structured(
        settings,
        ModelRouter(settings),
        _ctx(),
        _Rating,
        lambda _ctx: {"value": "4000 A"},
        backend=InferenceBackend.DETERMINISTIC_TEST,
    )
    assert result.parsed is None
    assert result.repair_attempts == 0
    assert any("doc_id" in e for e in result.validation_errors)


async def test_call_structured_live_valid_first_try() -> None:
    settings = AegisSettings(_env_file=None)
    transport, seen = _recording(_chat_replies(_VALID))
    result = await call_structured(
        settings,
        ModelRouter(settings),
        _ctx(),
        _Rating,
        _rating_fixture,
        backend=InferenceBackend.LIVE,
        transport=transport,
    )
    assert result.parsed == _Rating(value="4000 A", doc_id="SPEC-01")
    assert result.source is InferenceSource.OLLAMA
    assert result.model_name == settings.ollama_fast_model
    assert result.repair_attempts == 0
    assert (result.input_tokens, result.output_tokens) == (10, 3)
    assert result.airgap_enforced is True
    assert len(_chat_bodies(seen)) == 1


async def test_call_structured_repair_carries_errors_but_not_evidence() -> None:
    settings = AegisSettings(_env_file=None)
    transport, seen = _recording(_chat_replies(_INVALID, _VALID))
    result = await call_structured(
        settings,
        ModelRouter(settings),
        _ctx(),
        _Rating,
        _rating_fixture,
        backend=InferenceBackend.LIVE,
        transport=transport,
    )
    assert result.succeeded
    assert result.repair_attempts == 1
    assert (result.input_tokens, result.output_tokens) == (20, 6)
    assert result.validation_errors == ()

    first, repair = _chat_bodies(seen)
    assert "Rated current 4000 A" in first["messages"][1]["content"]
    system, user = repair["messages"]
    assert system["content"] == REPAIR_INSTRUCTION
    assert "validation_errors" in user["content"]
    assert "doc_id: Field required" in user["content"]
    assert "Rated current 4000 A" not in user["content"]
    assert "SPEC-01" not in user["content"]
    assert "lookup_oem_sku" not in user["content"]


async def test_call_structured_gives_up_after_two_repairs() -> None:
    settings = AegisSettings(_env_file=None)
    transport, seen = _recording(_chat_replies("not json at all"))
    result = await call_structured(
        settings,
        ModelRouter(settings),
        _ctx(),
        _Rating,
        _rating_fixture,
        backend=InferenceBackend.LIVE,
        transport=transport,
    )
    assert MAX_REPAIR_PASSES == 2  # Requirement 7.10: "at most two" repair passes.
    bodies = _chat_bodies(seen)
    assert len(bodies) == 1 + MAX_REPAIR_PASSES
    repair_calls = [b for b in bodies if b["messages"][0]["content"] == REPAIR_INSTRUCTION]
    assert len(repair_calls) == MAX_REPAIR_PASSES
    assert result.parsed is None
    assert result.repair_attempts == MAX_REPAIR_PASSES
    assert result.validation_errors
    assert result.is_llm_output is True


async def test_call_structured_evidence_check_failure_is_repaired_then_fails() -> None:
    settings = AegisSettings(_env_file=None)
    invented = '{"value": "5000 A", "doc_id": "SPEC-01"}'
    transport, seen = _recording(_chat_replies(invented))
    result = await call_structured(
        settings,
        ModelRouter(settings),
        _ctx(),
        _Rating,
        _rating_fixture,
        evidence_check=_value_in_evidence,
        backend=InferenceBackend.LIVE,
        transport=transport,
    )
    assert len(_chat_bodies(seen)) == 3
    assert result.parsed is None
    assert result.repair_attempts == 2
    assert any(e.startswith("evidence:") for e in result.validation_errors)


@pytest.mark.parametrize(
    ("respond", "reason"),
    [
        (lambda _r: httpx.Response(500, text="oops"), "HTTP 500"),
        (_raise_timeout, "timed out"),
        (lambda _r: httpx.Response(200, text="not json"), "non-JSON"),
    ],
)
async def test_call_structured_backend_error_returns_failure_without_fallback(
    respond: Callable[[httpx.Request], httpx.Response], reason: str
) -> None:
    # Requirement 7.9: hybrid_pareto, non-strict, Gemini key set: Gemini is
    # reachable in principle, so a single Ollama-only request proves no fallback.
    settings = AegisSettings(
        _env_file=None,
        aegis_mode=AegisMode.HYBRID_PARETO,
        aegis_airgap_strict=False,
        gemini_api_key=_API_KEY,
    )
    transport, seen = _recording(respond)
    result = await call_structured(
        settings,
        ModelRouter(settings),
        _ctx(),
        _Rating,
        _rating_fixture,
        backend=InferenceBackend.LIVE,
        transport=transport,
    )
    assert result.parsed is None
    assert result.repair_attempts == 0
    assert result.input_tokens is None
    assert result.source is InferenceSource.OLLAMA
    assert any(reason in e for e in result.validation_errors)
    assert len(seen) == 1
    assert seen[0].url.host == "127.0.0.1"


async def test_call_structured_gemini_timeout_returns_failure_without_ollama_fallback() -> None:
    settings = AegisSettings(
        _env_file=None,
        aegis_mode=AegisMode.CLOUD,
        aegis_airgap_strict=False,
        gemini_api_key=_API_KEY,
    )
    router = ModelRouter(settings)
    transport, seen = _recording(_raise_timeout)
    result = await call_structured(
        settings,
        router,
        _ctx(),
        _Rating,
        _rating_fixture,
        backend=InferenceBackend.LIVE,
        transport=transport,
    )
    assert result.parsed is None
    assert result.source is InferenceSource.GEMINI
    assert result.repair_attempts == 0
    assert any("timed out" in e for e in result.validation_errors)
    assert len(seen) == 1
    assert seen[0].url.host == "generativelanguage.googleapis.com"
    assert router.currently_loaded_ollama_model is None


async def test_call_structured_cloud_strict_raises_airgap_violation() -> None:
    settings = AegisSettings(
        _env_file=None,
        aegis_mode=AegisMode.CLOUD,
        aegis_airgap_strict=True,
        gemini_api_key=_API_KEY,
    )
    transport, seen = _recording(_gemini_ok)
    with pytest.raises(AirGapViolationError):
        await call_structured(
            settings,
            ModelRouter(settings),
            _ctx(),
            _Rating,
            _rating_fixture,
            backend=InferenceBackend.LIVE,
            transport=transport,
        )
    assert seen == []


async def test_call_structured_live_gemini_dispatch() -> None:
    settings = AegisSettings(
        _env_file=None,
        aegis_mode=AegisMode.CLOUD,
        aegis_airgap_strict=False,
        gemini_api_key=_API_KEY,
    )
    body = {"candidates": [{"content": {"parts": [{"text": _VALID}]}}]}
    transport, seen = _recording(lambda _r: httpx.Response(200, json=body))
    result = await call_structured(
        settings,
        ModelRouter(settings),
        _ctx(),
        _Rating,
        _rating_fixture,
        backend=InferenceBackend.LIVE,
        transport=transport,
    )
    assert result.succeeded
    assert result.source is InferenceSource.GEMINI
    assert result.model_name == settings.gemini_fast_model
    assert result.input_tokens is None
    assert result.airgap_enforced is False
    assert len(seen) == 1


async def test_call_structured_hybrid_pareto_strict_routes_to_ollama_never_gemini() -> None:
    # Requirement 7.6: a Gemini key is configured, yet strict mode keeps the
    # hybrid router on the local Ollama endpoint.
    settings = AegisSettings(
        _env_file=None,
        aegis_mode=AegisMode.HYBRID_PARETO,
        aegis_airgap_strict=True,
        gemini_api_key=_API_KEY,
    )
    transport, seen = _recording(_chat_replies(_VALID))
    result = await call_structured(
        settings,
        ModelRouter(settings),
        _ctx(),
        _Rating,
        _rating_fixture,
        backend=InferenceBackend.LIVE,
        transport=transport,
    )
    assert result.succeeded
    assert result.source is InferenceSource.OLLAMA
    assert result.model_name == settings.ollama_fast_model
    assert result.airgap_enforced is True
    assert seen and all(r.url.host == "127.0.0.1" for r in seen)
    assert all("x-goog-api-key" not in r.headers for r in seen)


# --- Deterministic backend needs no network at all (Requirement 7.2) --------


@pytest.mark.parametrize("mode", list(AegisMode))
async def test_deterministic_env_backend_makes_no_socket_activity_under_strict_guard(
    mode: AegisMode, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Backend comes from AEGIS_LLM_BACKEND via get_configured_backend() (the
    # ``backend`` argument is omitted). The raw socket layer is replaced with
    # sentinels before the Spec 1 guard wraps it, so any connect or DNS lookup,
    # local or not, through httpx or anything else, is recorded and fails.
    monkeypatch.setenv(LLM_BACKEND_ENV_VAR, "deterministic_test")
    attempts: list[str] = []

    def no_connect(self: socket.socket, address: Any) -> None:
        attempts.append(f"connect {address!r}")
        raise AssertionError(f"unexpected socket.connect to {address!r}")

    def no_getaddrinfo(*args: Any, **kwargs: Any) -> None:
        attempts.append(f"getaddrinfo {args!r}")
        raise AssertionError("unexpected DNS lookup")

    monkeypatch.setattr(socket.socket, "connect", no_connect)
    monkeypatch.setattr(socket, "getaddrinfo", no_getaddrinfo)

    settings = AegisSettings(
        _env_file=None, aegis_mode=mode, aegis_airgap_strict=True, gemini_api_key=_API_KEY
    )
    router = ModelRouter(settings)
    with enforce_airgap_guard(settings):
        result = await call_structured(settings, router, _ctx(), _Rating, _rating_fixture)

    assert attempts == []
    assert router.currently_loaded_ollama_model is None
    assert result.backend is InferenceBackend.DETERMINISTIC_TEST
    assert result.source is InferenceSource.DETERMINISTIC_FIXTURE
    assert result.parsed == _Rating(value="4000 A", doc_id="SPEC-01")
    assert result.is_llm_output is False


# --- Static LLM firewall for specialists and ingestion ----------------------
# Local copy of the LLM SDK denylist idea from tests/test_solvers.py (that file
# is frozen and not imported here). Specialists must reach inference only via
# llm_adapter.py; ingestion must never import an LLM SDK.

_LLM_SDKS = frozenset(
    {
        "openai",
        "anthropic",
        "google.generativeai",
        "google.genai",
        "ollama",
        "langchain",
        "langchain_core",
        "langchain_community",
        "langgraph",
        "llama_index",
        "llama_cpp",
        "transformers",
        "litellm",
        "cohere",
        "huggingface_hub",
        "mistralai",
        "groq",
        "vllm",
        "boto3",
    }
)
_HTTP_CLIENTS = frozenset({"httpx", "requests", "aiohttp", "urllib3", "http.client"})
_ADAPTER_FILE = "llm_adapter.py"


def _denied_imports(file: Path, denylist: frozenset[str]) -> list[str]:
    """Return ``file: module`` for every absolute import matching ``denylist``."""
    tree = ast.parse(file.read_text(encoding="utf-8"), filename=str(file))
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            modules.append(node.module)
    return [
        f"{file.name}: {m}"
        for m in modules
        if any(m == banned or m.startswith(banned + ".") for banned in denylist)
    ]


def _package_files(package: Any) -> list[Path]:
    root = Path(package.__file__).parent
    files = sorted(root.rglob("*.py"))
    assert files, f"no Python files found under {root}"
    return files


def test_only_llm_adapter_in_specialists_imports_http_or_llm_sdks() -> None:
    files = _package_files(aegis_procure.specialists)
    adapter = [f for f in files if f.name == _ADAPTER_FILE]
    assert len(adapter) == 1
    # Self-check: the scanner does detect the adapter's own httpx import.
    assert _denied_imports(adapter[0], _HTTP_CLIENTS)
    # The adapter itself talks HTTP directly and never through an LLM SDK.
    assert _denied_imports(adapter[0], _LLM_SDKS) == []

    others = [f for f in files if f.name != _ADAPTER_FILE]
    violations = [v for f in others for v in _denied_imports(f, _HTTP_CLIENTS | _LLM_SDKS)]
    assert violations == []


def test_ingestion_imports_no_llm_sdk() -> None:
    files = _package_files(aegis_procure.ingestion)
    violations = [v for f in files for v in _denied_imports(f, _LLM_SDKS)]
    assert violations == []
