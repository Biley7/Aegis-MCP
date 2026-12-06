"""Tests for the Telemetry Support agent (task 18.2, Requirement 15).

``LlmCallResult`` objects are constructed directly (fixture-, Ollama- and
Gemini-sourced, all respecting the adapter's invariants); nothing here touches
the network. The real-run section runs the four specialists for Package A in
deterministic mode inside ``enforce_airgap_guard``.
"""

from __future__ import annotations

import ast
import asyncio
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest

from aegis_procure.config import AegisSettings, ModelRouter, enforce_airgap_guard
from aegis_procure.contracts import AegisMode
from aegis_procure.services import telemetry_support as ts
from aegis_procure.services.telemetry_support import (
    CLOUD_PRICING_ENV_VAR,
    CloudPricing,
    SpecialistTelemetry,
    aggregate,
    airgapped_record,
    cloud_record,
    load_cloud_pricing,
    record_for_run,
)
from aegis_procure.specialists.bid_leveling_agent import (
    BidLevelingAgentInput,
    run_bid_leveling,
)
from aegis_procure.specialists.compliance_agent import (
    ComplianceAgentInput,
    run_compliance_audit,
)
from aegis_procure.specialists.llm_adapter import (
    InferenceBackend,
    InferenceSource,
    LlmCallResult,
)
from aegis_procure.specialists.package_evidence import discover_package
from aegis_procure.specialists.prequal_agent import PrequalAgentInput, run_prequalification
from aegis_procure.specialists.risk_equivalents_agent import (
    RiskAgentInput,
    run_schedule_and_equivalents,
)

ROOT = Path(__file__).resolve().parents[1]
PKG_A = ROOT / "data" / "package_a_switchgear"
MODULE_PATH = ROOT / "src" / "aegis_procure" / "services" / "telemetry_support.py"
NOW = datetime(2026, 4, 1, 12, 0, tzinfo=UTC)

FAST = "gemma4:e4b"
REASON = "qwen3.5"
GEMINI_MODEL = "gemini-fake-flash"


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


def _strict() -> AegisSettings:
    return AegisSettings(_env_file=None, aegis_mode=AegisMode.AIRGAPPED, aegis_airgap_strict=True)


def _non_strict(mode: AegisMode = AegisMode.AIRGAPPED) -> AegisSettings:
    return AegisSettings(_env_file=None, aegis_mode=mode, aegis_airgap_strict=False)


def _cloud() -> AegisSettings:
    return _non_strict(AegisMode.CLOUD)


def _fixture_call(latency_ms: float = 1.0) -> LlmCallResult:
    return LlmCallResult(
        backend=InferenceBackend.DETERMINISTIC_TEST,
        source=InferenceSource.DETERMINISTIC_FIXTURE,
        model_name=None,
        raw_text="{}",
        parsed=None,
        validation_errors=(),
        repair_attempts=0,
        input_tokens=0,
        output_tokens=0,
        latency_ms=latency_ms,
        airgap_enforced=True,
    )


def _live_call(
    source: InferenceSource,
    model: str,
    input_tokens: int | None,
    output_tokens: int | None,
    latency_ms: float = 10.0,
) -> LlmCallResult:
    return LlmCallResult(
        backend=InferenceBackend.LIVE,
        source=source,
        model_name=model,
        raw_text="{}",
        parsed=None,
        validation_errors=(),
        repair_attempts=0,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        latency_ms=latency_ms,
        airgap_enforced=False,
    )


def _ollama(model: str, i: int | None, o: int | None) -> LlmCallResult:
    return _live_call(InferenceSource.OLLAMA, model, i, o)


def _gemini(i: int | None, o: int | None, model: str = GEMINI_MODEL) -> LlmCallResult:
    return _live_call(InferenceSource.GEMINI, model, i, o)


def _pricing(rates: dict[str, tuple[float, float]] | None = None) -> CloudPricing:
    return CloudPricing(
        rates={GEMINI_MODEL: (0.30, 2.50)} if rates is None else rates,
        source="test-price-sheet",
        as_of="2026-01-15",
    )


# ---------------------------------------------------------------------------
# Req 15.2 / 15.3: zero-cost air-gapped records
# ---------------------------------------------------------------------------


def test_fixture_only_airgapped_record_is_zero_cost_with_no_models() -> None:
    t = airgapped_record(
        _strict(),
        specialist="compliance",
        calls=[_fixture_call(), _fixture_call()],
        guard_active=True,
    )
    assert t.record.cost_usd == 0.0
    assert t.cost_status == "zero_local"
    assert t.record.models_used == []
    assert t.record.input_tokens == 0
    assert t.record.output_tokens == 0
    assert t.tokens_reported is True
    assert t.record.mode is AegisMode.AIRGAPPED
    assert (t.call_count, t.fixture_call_count, t.live_call_count) == (2, 2, 0)
    assert t.inference_sources == ("deterministic_fixture",)


def test_ollama_airgapped_record_does_not_bill_local_compute() -> None:
    calls = [_ollama(FAST, 120, 40), _ollama(REASON, 300, 90), _fixture_call()]
    t = airgapped_record(_strict(), specialist="bid_leveling", calls=calls, guard_active=True)
    assert t.record.cost_usd == 0.0
    assert t.cost_status == "zero_local"
    assert "not billed" in t.cost_basis
    assert t.record.models_used == sorted([FAST, REASON])
    assert t.record.input_tokens == 420
    assert t.record.output_tokens == 130
    assert t.tokens_reported is True
    assert t.record.latency_ms == pytest.approx(21.0)
    assert t.live_call_count == 2


def test_latency_override_replaces_call_sum() -> None:
    t = airgapped_record(
        _strict(), specialist="x", calls=[_fixture_call(5.0)], guard_active=True, latency_ms=77.5
    )
    assert t.record.latency_ms == 77.5


# ---------------------------------------------------------------------------
# Req 15.5: token counts are never invented
# ---------------------------------------------------------------------------


def test_unreported_tokens_sum_only_reported_counts() -> None:
    calls = [_ollama(FAST, None, 15), _ollama(FAST, 200, 25)]
    t = airgapped_record(_strict(), specialist="risk", calls=calls, guard_active=True)
    assert t.tokens_reported is False
    assert t.record.input_tokens == 200  # only the reported count, never a guess
    assert t.record.output_tokens == 40


def test_all_unreported_tokens_are_zero_and_flagged() -> None:
    calls = [_ollama(REASON, None, None), _ollama(FAST, None, None)]
    t = airgapped_record(_strict(), specialist="risk", calls=calls, guard_active=True)
    assert t.tokens_reported is False
    assert t.record.input_tokens == 0
    assert t.record.output_tokens == 0
    assert t.record.cost_usd == 0.0


# ---------------------------------------------------------------------------
# Req 15.6: air-gap enforcement needs guard evidence
# ---------------------------------------------------------------------------


def test_airgap_enforced_only_with_strict_and_active_guard() -> None:
    calls = [_fixture_call()]
    enforced = airgapped_record(_strict(), specialist="s", calls=calls, guard_active=True)
    assert enforced.record.airgap_enforced is True
    assert "enforce_airgap_guard active" in enforced.airgap_guard_evidence

    no_guard = airgapped_record(_strict(), specialist="s", calls=calls, guard_active=False)
    assert no_guard.record.airgap_enforced is False
    assert "not enforced" in no_guard.airgap_guard_evidence
    assert "was not active" in no_guard.airgap_guard_evidence

    for guard_active in (True, False):
        relaxed = airgapped_record(
            _non_strict(), specialist="s", calls=calls, guard_active=guard_active
        )
        assert relaxed.record.airgap_enforced is False
        assert "AEGIS_AIRGAP_STRICT=0" in relaxed.airgap_guard_evidence


def test_adapter_airgap_flag_is_not_used_as_evidence() -> None:
    # The fixture call claims airgap_enforced=True; without guard evidence the
    # record must still report False.
    t = airgapped_record(_strict(), specialist="s", calls=[_fixture_call()], guard_active=False)
    assert t.record.airgap_enforced is False


# ---------------------------------------------------------------------------
# Req 15.4: cloud cost is computed or reported unknown, never invented
# ---------------------------------------------------------------------------


def test_gemini_call_rejected_by_airgapped_record() -> None:
    with pytest.raises(ValueError, match="gemini"):
        airgapped_record(_cloud(), specialist="s", calls=[_gemini(10, 10)], guard_active=False)


def test_cloud_record_without_pricing_is_unknown() -> None:
    t = cloud_record(
        _cloud(), specialist="s", calls=[_gemini(1000, 500)], guard_active=False, pricing=None
    )
    assert t.cost_status == "unknown"
    assert t.record.cost_usd == 0.0
    assert "no cloud pricing" in t.cost_basis
    assert t.record.airgap_enforced is False
    assert t.record.models_used == [GEMINI_MODEL]


def test_cloud_record_computes_exact_cost_from_pricing() -> None:
    calls = [_gemini(1_000_000, 500_000), _ollama(FAST, 50, 5), _fixture_call()]
    t = cloud_record(_cloud(), specialist="s", calls=calls, guard_active=False, pricing=_pricing())
    # 1M input @ $0.30/1M + 0.5M output @ $2.50/1M = 0.30 + 1.25; Ollama adds 0.
    assert t.cost_status == "computed"
    assert t.record.cost_usd == pytest.approx(1.55, abs=1e-12)
    assert "test-price-sheet" in t.cost_basis
    assert "2026-01-15" in t.cost_basis
    assert t.record.models_used == sorted([FAST, GEMINI_MODEL])
    assert t.record.input_tokens == 1_000_050
    assert t.record.output_tokens == 500_005


def test_cloud_record_pricing_missing_model_is_unknown() -> None:
    pricing = _pricing({"some-other-model": (1.0, 1.0)})
    t = cloud_record(
        _cloud(), specialist="s", calls=[_gemini(100, 100)], guard_active=False, pricing=pricing
    )
    assert t.cost_status == "unknown"
    assert t.record.cost_usd == 0.0
    assert GEMINI_MODEL in t.cost_basis


def test_cloud_record_unreported_gemini_tokens_is_unknown() -> None:
    t = cloud_record(
        _cloud(), specialist="s", calls=[_gemini(None, 100)], guard_active=False, pricing=_pricing()
    )
    assert t.cost_status == "unknown"
    assert t.record.cost_usd == 0.0
    assert t.tokens_reported is False


@pytest.mark.parametrize(
    "settings",
    [
        _strict(),
        _non_strict(AegisMode.AIRGAPPED),
        AegisSettings(_env_file=None, aegis_mode=AegisMode.CLOUD, aegis_airgap_strict=True),
    ],
    ids=["airgapped-strict", "airgapped-mode", "cloud-strict"],
)
def test_cloud_record_rejects_gemini_under_airgap_settings(settings: AegisSettings) -> None:
    with pytest.raises(ValueError, match="gemini"):
        cloud_record(
            settings, specialist="s", calls=[_gemini(1, 1)], guard_active=False, pricing=_pricing()
        )


# ---------------------------------------------------------------------------
# record_for_run
# ---------------------------------------------------------------------------


def test_record_for_run_picks_airgapped_without_gemini() -> None:
    t = record_for_run(
        _strict(), specialist="s", calls=[_ollama(FAST, 3, 4), _fixture_call()], guard_active=True
    )
    assert t.cost_status == "zero_local"
    assert t.record.airgap_enforced is True
    assert "gemini" not in t.inference_sources


def test_record_for_run_picks_cloud_with_gemini() -> None:
    settings = _non_strict(AegisMode.HYBRID_PARETO)
    t = record_for_run(
        settings,
        specialist="s",
        calls=[_ollama(FAST, 3, 4), _gemini(1_000_000, 0)],
        guard_active=True,
        pricing=_pricing(),
    )
    assert t.cost_status == "computed"
    assert t.record.cost_usd == pytest.approx(0.30, abs=1e-12)
    assert t.record.airgap_enforced is False
    assert "gemini" in t.inference_sources
    with pytest.raises(ValueError):
        record_for_run(_strict(), specialist="s", calls=[_gemini(1, 1)], guard_active=True)


# ---------------------------------------------------------------------------
# aggregate (Req 15.1 / 15.7)
# ---------------------------------------------------------------------------


def _items_cloud() -> list[SpecialistTelemetry]:
    s = _cloud()
    return [
        cloud_record(
            s, specialist="a", calls=[_ollama(FAST, 10, 1)], guard_active=False, pricing=None
        ),
        cloud_record(
            s, specialist="b", calls=[_gemini(1_000_000, 0)], guard_active=False, pricing=_pricing()
        ),
        cloud_record(
            s,
            specialist="c",
            calls=[_gemini(5, 5, "gemini-unpriced")],
            guard_active=False,
            pricing=_pricing(),
        ),
    ]


def test_aggregate_sums_and_unions() -> None:
    s = _strict()
    items = [
        airgapped_record(s, specialist="a", calls=[_ollama(FAST, 10, 2)], guard_active=True),
        airgapped_record(
            s, specialist="b", calls=[_ollama(REASON, 5, 3), _fixture_call()], guard_active=True
        ),
    ]
    before = [i.model_dump() for i in items]
    total = aggregate(items)
    assert total.specialist == "pipeline"
    assert total.record.input_tokens == 15
    assert total.record.output_tokens == 5
    assert total.record.latency_ms == pytest.approx(sum(i.record.latency_ms for i in items))
    assert total.record.models_used == sorted([FAST, REASON])
    assert total.record.cost_usd == 0.0
    assert total.cost_status == "zero_local"
    assert total.record.airgap_enforced is True
    assert (total.call_count, total.fixture_call_count, total.live_call_count) == (3, 1, 2)
    assert [i.model_dump() for i in items] == before


def test_aggregate_unknown_cost_dominates() -> None:
    items = _items_cloud()
    before = [i.model_dump() for i in items]
    assert [i.cost_status for i in items] == ["zero_local", "computed", "unknown"]
    total = aggregate(items)
    assert total.cost_status == "unknown"
    assert total.record.cost_usd == 0.0
    assert total.record.airgap_enforced is False
    assert total.record.models_used == sorted([FAST, GEMINI_MODEL, "gemini-unpriced"])
    assert [i.model_dump() for i in items] == before
    # Without the unknown item the computed cost is summed.
    partial = aggregate(items[:2])
    assert partial.cost_status == "computed"
    assert partial.record.cost_usd == pytest.approx(0.30, abs=1e-12)


def test_aggregate_rejects_mode_mismatch_and_empty() -> None:
    a = airgapped_record(_strict(), specialist="a", calls=[_fixture_call()], guard_active=True)
    b = airgapped_record(_cloud(), specialist="b", calls=[_fixture_call()], guard_active=False)
    with pytest.raises(ValueError, match="modes"):
        aggregate([a, b])
    with pytest.raises(ValueError):
        aggregate([])


# ---------------------------------------------------------------------------
# load_cloud_pricing: caller-supplied pricing only
# ---------------------------------------------------------------------------


def test_load_cloud_pricing_unset_returns_none() -> None:
    assert load_cloud_pricing({}) is None
    assert load_cloud_pricing({CLOUD_PRICING_ENV_VAR: "   "}) is None


def test_load_cloud_pricing_valid_file(tmp_path: Path) -> None:
    path = tmp_path / "pricing.json"
    path.write_text(
        json.dumps(
            {
                "source": "vendor price page",
                "as_of": "2026-02-01",
                "models": {GEMINI_MODEL: {"usd_per_1m_input": 0.3, "usd_per_1m_output": 2.5}},
            }
        ),
        encoding="utf-8",
    )
    pricing = load_cloud_pricing({CLOUD_PRICING_ENV_VAR: str(path)})
    assert isinstance(pricing, CloudPricing)
    assert pricing.rates == {GEMINI_MODEL: (0.3, 2.5)}
    assert (pricing.source, pricing.as_of) == ("vendor price page", "2026-02-01")


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        json.dumps({"source": "s", "as_of": "d"}),
        json.dumps({"source": "s", "as_of": "d", "models": {"m": {"usd_per_1m_input": 1.0}}}),
        json.dumps(
            {
                "source": "s",
                "as_of": "d",
                "models": {"m": {"usd_per_1m_input": -1, "usd_per_1m_output": 1}},
            }
        ),
    ],
    ids=["not-json", "no-models", "missing-output-price", "negative-price"],
)
def test_load_cloud_pricing_malformed_file_raises(tmp_path: Path, content: str) -> None:
    path = tmp_path / "pricing.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError):
        load_cloud_pricing({CLOUD_PRICING_ENV_VAR: str(path)})


def test_load_cloud_pricing_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        load_cloud_pricing({CLOUD_PRICING_ENV_VAR: str(tmp_path / "absent.json")})


def test_module_hardcodes_no_prices_or_cloud_model_names() -> None:
    source = MODULE_PATH.read_text(encoding="utf-8")
    assert "gemini-2" not in source.lower()
    floats = [
        node.value
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Constant) and isinstance(node.value, float)
    ]
    # Only the 0.0 cost placeholder may appear; any other float would be a price.
    assert set(floats) <= {0.0}


# ---------------------------------------------------------------------------
# Real run: four specialists on Package A, deterministic, inside the guard
# ---------------------------------------------------------------------------


def _calls(labeled: Sequence[object]) -> list[LlmCallResult]:
    return [c.result for c in labeled]  # type: ignore[attr-defined]


@pytest.fixture(scope="module")
def package_a_telemetry() -> dict[str, SpecialistTelemetry]:
    settings = _strict()
    router = ModelRouter(settings)
    backend = InferenceBackend.DETERMINISTIC_TEST
    pid = "package_a_switchgear"
    manifest = discover_package(PKG_A, airgap_strict=True, package_id=pid)
    common = {
        "package_id": pid,
        "settings": settings,
        "router": router,
        "manifest": manifest,
        "backend": backend,
    }
    records: dict[str, SpecialistTelemetry] = {}
    with enforce_airgap_guard(settings):
        runs = {
            "compliance": asyncio.run(
                run_compliance_audit(ComplianceAgentInput(**common), now=lambda: NOW)
            ),
            "bid_leveling": asyncio.run(
                run_bid_leveling(BidLevelingAgentInput(**common), now=lambda: NOW)
            ),
            "risk_equivalents": asyncio.run(
                run_schedule_and_equivalents(RiskAgentInput(**common), now=NOW)
            ),
            "prequal": asyncio.run(run_prequalification(PrequalAgentInput(**common), now=NOW)),
        }
        for name, result in runs.items():
            records[name] = airgapped_record(
                settings, specialist=name, calls=_calls(result.llm_calls), guard_active=True
            )
    return records


def test_package_a_specialists_report_zero_cost(
    package_a_telemetry: dict[str, SpecialistTelemetry],
) -> None:
    assert set(package_a_telemetry) == {"compliance", "bid_leveling", "risk_equivalents", "prequal"}
    for name, t in package_a_telemetry.items():
        assert t.call_count > 0, name
        assert t.live_call_count == 0, name
        assert t.record.cost_usd == 0.0, name
        assert t.cost_status == "zero_local", name
        assert t.record.models_used == [], name
        assert (t.record.input_tokens, t.record.output_tokens) == (0, 0), name
        assert t.tokens_reported is True, name
        assert t.record.airgap_enforced is True, name
    total = aggregate(list(package_a_telemetry.values()))
    assert total.record.cost_usd == 0.0
    assert total.record.models_used == []
    assert total.record.airgap_enforced is True


# ---------------------------------------------------------------------------
# Static: Support layer imports no HTTP client or LLM SDK
# ---------------------------------------------------------------------------

FORBIDDEN_IMPORT_ROOTS = {
    "httpx",
    "requests",
    "aiohttp",
    "urllib3",
    "ollama",
    "openai",
    "anthropic",
    "google",
    "langchain",
    "litellm",
}


def test_module_imports_no_http_client_or_llm_sdk() -> None:
    roots: set[str] = set()
    for node in ast.walk(ast.parse(MODULE_PATH.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".")[0])
    assert roots.isdisjoint(FORBIDDEN_IMPORT_ROOTS), roots & FORBIDDEN_IMPORT_ROOTS
    assert not hasattr(ts, "httpx")
