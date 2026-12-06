"""ARCHER benchmark tests (task 8.5; Requirements 2 to 7 and 1.8).

Scoring, calibration and Pareto logic use hand-built fixtures. Dimension scoring and the
harness use real deterministic pipeline runs, produced once per package (module scope) and
reused. Package, vendor and document identifiers are read from discovery and the gold files,
never typed here. Everything runs with the strict air-gap environment and the deterministic
backend; no Ollama and no network are used, and every output goes to ``tmp_path``.
"""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import functools
import itertools
import json
import shutil
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from benchmarks import baselines, calibration, dimensions, eval_archer, profiles
from benchmarks.pareto import Point, dominates, pareto_frontier
from benchmarks.scoring import (
    ScoringConfig,
    aggregate_scores,
    union_accuracy,
    within_abs,
)

from aegis_procure.config import AegisSettings
from aegis_procure.contracts import ArcherBenchmarkMetrics
from aegis_procure.pipeline import PackageInputs, PipelineRun, run_procurement_pipeline
from aegis_procure.server import discover_package_names
from aegis_procure.services.hcail_gate import (
    AuthorizationState,
    HcailAuditTrail,
    record_human_approval,
)
from aegis_procure.services.validator_service import (
    build_evidence_index,
    validate_pipeline_evidence,
)
from aegis_procure.specialists.llm_adapter import InferenceBackend

REPO = Path(__file__).resolve().parents[1]
DATA = REPO / "data"
BENCH = REPO / "benchmarks"
PACKAGES = discover_package_names(DATA)
NOW = datetime(2026, 4, 1, 12, 0, tzinfo=UTC)
STAMP = "2026-04-01T12:00:00Z"
SETTINGS = AegisSettings(_env_file=None, aegis_mode="airgapped", aegis_airgap_strict=True)
CFG = ScoringConfig()
DET = "deterministic_test"
EXECUTED_PROFILES = (
    profiles.AIRGAPPED_PROFILE_ID,
    profiles.CLOUD_PROFILE_ID,
    profiles.HYBRID_PROFILE_ID,
)


@pytest.fixture(scope="module", autouse=True)
def _strict_env() -> Iterator[None]:
    mp = pytest.MonkeyPatch()
    mp.setenv("AEGIS_MODE", "airgapped")
    mp.setenv("AEGIS_AIRGAP_STRICT", "1")
    mp.setenv("HF_HUB_OFFLINE", "1")
    mp.setenv("AEGIS_LLM_BACKEND", "deterministic_test")
    mp.delenv("GEMINI_API_KEY", raising=False)
    mp.delenv("AEGIS_DATA_DIR", raising=False)
    yield
    mp.undo()


# ---------------------------------------------------------------------------
# Real deterministic runs (one per package, reused)
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class RealRun:
    run: PipelineRun
    trail: HcailAuditTrail
    package_dir: Path


def _clock() -> Callable[[], float]:
    return functools.partial(next, itertools.count(0.0, 1.0))


@pytest.fixture(scope="module")
def real_runs(_strict_env: None) -> dict[str, RealRun]:
    out: dict[str, RealRun] = {}
    for name in PACKAGES:
        trail = HcailAuditTrail()
        run = asyncio.run(
            run_procurement_pipeline(
                PackageInputs.from_directory(DATA / name),
                SETTINGS,
                backend=InferenceBackend.DETERMINISTIC_TEST,
                audit_trail=trail,
                now=lambda: NOW,
                monotonic=_clock(),
            )
        )
        out[name] = RealRun(run, trail, DATA / name)
    return out


def _cached_runner(real_runs: dict[str, RealRun]) -> Callable[..., Any]:
    """Aegis runner that reuses the real runs above and adds the profile's modeled cost."""

    async def runner(
        profile_id: str, package_dir: Path, backend: InferenceBackend, **kwargs: Any
    ) -> profiles.ProfileRunOutcome:
        spec = profiles.get_profile(profile_id)
        run = real_runs[Path(package_dir).name].run
        settings = profiles.build_settings(spec, backend, kwargs.get("environ"))
        return profiles.ProfileRunOutcome(
            profile_id=spec.profile_id,
            package_id=run.result.package_id,
            backend=backend,
            mode=settings.aegis_mode,
            airgap_strict=settings.aegis_airgap_strict,
            models=profiles.profile_models(spec, backend, settings),
            run=run,
            wall_ms=0.0,
            cost_latency=profiles.modeled_cost_and_latency(spec, run, kwargs["assumptions"]),
        )

    return runner


@pytest.fixture(scope="module")
def bench(real_runs: dict[str, RealRun]) -> dict[str, Any]:
    return eval_archer.run_benchmark(
        DET, "all", "all", generated_at=STAMP, aegis_runner=_cached_runner(real_runs)
    )


@pytest.fixture(scope="module")
def bench_again(real_runs: dict[str, RealRun]) -> dict[str, Any]:
    return eval_archer.run_benchmark(
        DET,
        "all",
        "all",
        generated_at="2030-01-01T00:00:00Z",
        aegis_runner=_cached_runner(real_runs),
    )


def _profile(result: dict[str, Any], profile_id: str) -> dict[str, Any]:
    (entry,) = (p for p in result["profiles"] if p["profile_id"] == profile_id)
    return entry


# ---------------------------------------------------------------------------
# Union Accuracy arithmetic (Req 2)
# ---------------------------------------------------------------------------

GOLD4 = {"a": 1, "b": 2, "c": 3, "d": 4}


def test_exact_match_scores_one() -> None:
    score = union_accuracy(dict(GOLD4), GOLD4)
    assert (score.numerator, score.denominator, score.accuracy) == (4, 4, 1.0)
    assert not score.vacuous
    assert score.missing == score.spurious == score.mismatched == ()


def test_omission_lowers_score_by_exact_fraction() -> None:
    score = union_accuracy({"a": 1, "b": 2, "c": 3}, GOLD4)
    assert (score.numerator, score.denominator) == (3, 4)
    assert score.accuracy == 0.75
    assert score.missing == ("d",)


def test_spurious_element_lowers_score_by_exact_fraction() -> None:
    score = union_accuracy({**GOLD4, "e": 5}, GOLD4)
    assert (score.numerator, score.denominator) == (4, 5)
    assert score.accuracy == 0.8
    assert score.spurious == ("e",)


def test_wrong_value_lowers_score_by_exact_fraction() -> None:
    score = union_accuracy({**GOLD4, "b": 99}, GOLD4)
    assert (score.numerator, score.denominator) == (3, 4)
    assert score.mismatched == ("b",)


def test_omission_spurious_and_wrong_value_combine() -> None:
    score = union_accuracy({"a": 1, "b": 99, "e": 5}, GOLD4)
    assert (score.numerator, score.denominator) == (1, 5)
    assert score.accuracy == pytest.approx(0.2)
    assert (score.missing, score.spurious, score.mismatched) == (("c", "d"), ("e",), ("b",))


def test_numeric_tolerance_matcher_inside_and_outside() -> None:
    matcher = within_abs(0.5)
    assert union_accuracy({"k": 10.4}, {"k": 10.0}, matcher=matcher).accuracy == 1.0
    assert union_accuracy({"k": 10.6}, {"k": 10.0}, matcher=matcher).accuracy == 0.0


def test_empty_dimension_is_vacuous_and_excluded_from_micro() -> None:
    empty = union_accuracy({}, {})
    assert empty.vacuous and empty.accuracy == 1.0
    assert (empty.numerator, empty.denominator) == (0, 0)

    scores = {
        "x": union_accuracy({"a": 1, "b": 2, "c": 3}, GOLD4),  # 3 / 4
        "y": empty,
        "z": union_accuracy({"q": 1}, {"q": 1}),  # 1 / 1
    }
    overall = aggregate_scores(scores)
    assert (overall.numerator, overall.denominator) == (4, 5)
    assert overall.micro_accuracy == pytest.approx(0.8)
    assert overall.macro_accuracy == pytest.approx((0.75 + 1.0) / 2)
    assert not overall.vacuous
    # A vacuous dimension next to a wrong one must not lift the micro score.
    assert (
        aggregate_scores({"x": union_accuracy({"a": 2}, {"a": 1}), "y": empty}).micro_accuracy
        == 0.0
    )


def test_all_dimensions_empty_is_vacuous_one() -> None:
    overall = aggregate_scores({name: union_accuracy({}, {}) for name in dimensions.DIMENSIONS})
    assert overall.vacuous is True
    assert overall.micro_accuracy == overall.macro_accuracy == 1.0
    assert (overall.numerator, overall.denominator) == (0, 0)


def test_scoring_config_records_tolerances() -> None:
    doc = CFG.to_dict()
    assert doc["tolerances"]["usd_abs"] == 0.01
    assert doc["tolerances"]["compliance_value_abs"] == 1e-6
    assert doc["empty_set_policy"]


# ---------------------------------------------------------------------------
# Dimension matching rules on hand-built values (Req 3)
# ---------------------------------------------------------------------------


def _clause(doc_ids: set[str], verdict: str = "PASS") -> dict[str, Any]:
    return {
        "verdict": verdict,
        "claimed_value": 100.0,
        "required_value": 65.0,
        "unit_normalized": True,
        "doc_ids": frozenset(doc_ids),
    }


def test_citation_subset_semantics_compliance() -> None:
    matcher = dimensions._compliance_matcher(CFG)
    gold = {"v::c1": _clause({"doc1"})}
    assert (
        union_accuracy({"v::c1": _clause({"doc1", "extra"})}, gold, matcher=matcher).accuracy == 1.0
    )
    assert union_accuracy({"v::c1": _clause({"doc1"})}, gold, matcher=matcher).accuracy == 1.0
    missing = union_accuracy({"v::c1": _clause({"extra"})}, gold, matcher=matcher)
    assert missing.accuracy == 0.0 and missing.mismatched == ("v::c1",)
    two_docs = {"v::c1": _clause({"doc1", "doc2"})}
    assert union_accuracy({"v::c1": _clause({"doc1"})}, two_docs, matcher=matcher).accuracy == 0.0


def test_citation_subset_semantics_prequal() -> None:
    matcher = dimensions._prequal_matcher(CFG)

    def card(docs: set[str]) -> dict[str, Any]:
        return {
            "verdict": "PASS",
            "risk_triggers": frozenset(),
            "bid_value_usd": 10.0,
            "doc_ids": frozenset(docs),
        }

    gold = {"v": card({"d1"})}
    assert union_accuracy({"v": card({"d1", "d2"})}, gold, matcher=matcher).accuracy == 1.0
    assert union_accuracy({"v": card({"d2"})}, gold, matcher=matcher).accuracy == 0.0


def test_compliance_wrong_verdict_or_value_is_incorrect() -> None:
    matcher = dimensions._compliance_matcher(CFG)
    gold = {"k": _clause({"d"})}
    assert union_accuracy({"k": _clause({"d"}, "FAIL")}, gold, matcher=matcher).accuracy == 0.0
    off = {"k": {**_clause({"d"}), "claimed_value": 100.5}}
    assert union_accuracy(off, gold, matcher=matcher).accuracy == 0.0


def test_included_zero_and_blank_missing_are_different_statuses() -> None:
    matcher = dimensions._bid_matcher(CFG)
    key = "line::vendor::item"
    zero_vs_blank = union_accuracy({key: "INCLUDED_ZERO"}, {key: "BLANK_MISSING"}, matcher=matcher)
    assert zero_vs_blank.accuracy == 0.0 and zero_vs_blank.mismatched == (key,)
    blank_vs_zero = union_accuracy({key: "BLANK_MISSING"}, {key: "INCLUDED_ZERO"}, matcher=matcher)
    assert blank_vs_zero.accuracy == 0.0
    same = union_accuracy({key: "INCLUDED_ZERO"}, {key: "INCLUDED_ZERO"}, matcher=matcher)
    assert same.accuracy == 1.0


def _landed(total: float, plug: float = 0.0) -> dict[str, Any]:
    return {
        "base_quoted_total_usd": 1000.0,
        "plug_cost_total_usd": plug,
        "revision_adjustment_total_usd": 0.0,
        "true_landed_cost_usd": total,
        "landed_cost_complete": True,
        "unresolved_line_ids": frozenset(),
    }


@pytest.mark.parametrize(
    ("predicted", "expected"),
    [(0.0, True), (0.005, True), (0.01, True), (0.011, False), (0.02, False), (-0.01, True)],
)
def test_landed_cost_tolerance_edges(predicted: float, expected: bool) -> None:
    matcher = dimensions._bid_matcher(CFG)
    score = union_accuracy(
        {"landed::v": _landed(predicted)}, {"landed::v": _landed(0.0)}, matcher=matcher
    )
    assert (score.accuracy == 1.0) is expected


def test_landed_cost_incomplete_flag_and_unresolved_lines_are_compared() -> None:
    matcher = dimensions._bid_matcher(CFG)
    gold = {"landed::v": _landed(5.0)}
    flag = {"landed::v": {**_landed(5.0), "landed_cost_complete": False}}
    lines = {"landed::v": {**_landed(5.0), "unresolved_line_ids": frozenset({"L1"})}}
    assert union_accuracy(flag, gold, matcher=matcher).accuracy == 0.0
    assert union_accuracy(lines, gold, matcher=matcher).accuracy == 0.0


def test_plug_amount_tolerance_and_cwicr_id() -> None:
    matcher = dimensions._bid_matcher(CFG)
    gold = {"plug::v::l": {"cwicr_id": "X-1", "plug_amount_usd": 10.0}}
    near = {"plug::v::l": {"cwicr_id": "X-1", "plug_amount_usd": 10.005}}
    far = {"plug::v::l": {"cwicr_id": "X-1", "plug_amount_usd": 10.5}}
    other = {"plug::v::l": {"cwicr_id": "X-2", "plug_amount_usd": 10.0}}
    assert union_accuracy(near, gold, matcher=matcher).accuracy == 1.0
    assert union_accuracy(far, gold, matcher=matcher).accuracy == 0.0
    assert union_accuracy(other, gold, matcher=matcher).accuracy == 0.0


# ---------------------------------------------------------------------------
# Calibration arithmetic (Req 4)
# ---------------------------------------------------------------------------


def test_calibration_arithmetic_with_null_reason() -> None:
    pred = {"a": "FAIL", "b": "FAIL", "c": "PASS", "d": "MANUAL_CHECK", "e": "ALERT"}
    gold = {"a": "FAIL", "b": "PASS", "c": "PASS", "d": "FAIL", "f": "ALERT"}
    cal = calibration.verdict_calibration(pred, gold)
    fail = cal["per_verdict"]["FAIL"]
    assert (fail["tp"], fail["fp"], fail["fn"]) == (1, 1, 1)
    assert fail["precision"] == 0.5 and fail["recall"] == 0.5
    alert = cal["per_verdict"]["ALERT"]
    assert (alert["tp"], alert["fp"], alert["fn"]) == (0, 1, 1)
    assert alert["precision"] == 0.0 and alert["recall"] == 0.0  # zero, not null
    manual = cal["per_verdict"]["MANUAL_CHECK"]
    assert manual["precision"] == 0.0
    assert manual["recall"] is None and manual["recall_reason"]
    assert manual["precision_reason"] is None
    assert cal["verdict_distribution"] == {
        "PASS": 1,
        "FAIL": 2,
        "ALERT": 1,
        "MANUAL_CHECK": 1,
        "NA": 0,
    }
    assert cal["total_predicted"] == 5 and cal["total_gold"] == 5


def test_calibration_null_precision_when_nothing_predicted() -> None:
    cal = calibration.verdict_calibration({}, {"x": "FAIL"})
    fail = cal["per_verdict"]["FAIL"]
    assert fail["precision"] is None and "FAIL" in fail["precision_reason"]
    assert fail["recall"] == 0.0 and fail["recall_reason"] is None
    assert set(cal["verdict_distribution"]) == set(calibration.ALL_VERDICTS)
    assert all(count == 0 for count in cal["verdict_distribution"].values())


def test_hallucination_zero_citations_reports_zero_rate_with_basis() -> None:
    outcome = SimpleNamespace(
        citation_results=[],
        invalid_results=[],
        report=SimpleNamespace(inconsistencies_found=[]),
    )
    metrics = calibration.hallucination_metrics(outcome)  # type: ignore[arg-type]
    assert metrics["hallucination_rate"] == 0.0
    assert metrics["total_citations_checked"] == 0
    assert metrics["hallucination_rate_basis"] == calibration.NO_CITATIONS_BASIS


def test_hallucination_counts_come_from_real_validator(real_runs: dict[str, RealRun]) -> None:
    name = PACKAGES[0]
    run = real_runs[name].run
    base = calibration.hallucination_metrics(run.validation)
    assert base["hallucination_count"] == 0
    assert base["total_citations_checked"] > 0
    assert base["hallucination_rate"] == 0.0
    assert base["verified_citation_count"] == base["total_citations_checked"]

    result = run.result
    compliance = result.compliance_report
    r_idx, c_idx = next(
        (i, j)
        for i, res in enumerate(compliance.results)
        for j, cit in enumerate(res.citations)
        if cit.source_type in ("pdf_text", "pdf_table")
    )
    target = compliance.results[r_idx]
    fake = target.citations[c_idx].model_copy(update={"doc_id": "NoSuchDocument_FAKE"})
    citations = list(target.citations)
    citations[c_idx] = fake
    results = list(compliance.results)
    results[r_idx] = target.model_copy(update={"citations": citations})
    tampered = compliance.model_copy(update={"results": results})

    outcome = validate_pipeline_evidence(
        name,
        build_evidence_index(DATA / name, airgap_strict=True),
        compliance=tampered,
        bid_leveling=result.bid_leveling_report,
        schedule_risk=result.schedule_risk_report,
        prequalification=result.prequalification_report,
        now=NOW,
    )
    hit = calibration.hallucination_metrics(outcome)
    assert hit["hallucination_count"] == len(outcome.invalid_results) == 1
    assert hit["total_citations_checked"] == len(outcome.citation_results)
    assert hit["total_citations_checked"] == base["total_citations_checked"]
    assert hit["verified_citation_count"] == hit["total_citations_checked"] - 1
    assert hit["hallucination_rate"] == pytest.approx(1 / hit["total_citations_checked"])
    assert hit["inconsistency_count"] >= 1


# ---------------------------------------------------------------------------
# Real-run dimension scoring (Req 2, 3)
# ---------------------------------------------------------------------------


def test_packages_discovered() -> None:
    assert len(PACKAGES) >= 2


@pytest.mark.parametrize("index", range(len(PACKAGES)))
def test_real_run_scores_every_dimension_one(real_runs: dict[str, RealRun], index: int) -> None:
    real = real_runs[PACKAGES[index]]
    scores = dimensions.score_run(real.run, real.package_dir, CFG)
    assert set(scores) == set(dimensions.DIMENSIONS)
    for name, score in scores.items():
        assert score.accuracy == 1.0, (name, score.missing, score.spurious, score.mismatched)
        assert not score.vacuous
    assert aggregate_scores(scores).micro_accuracy == 1.0


def _schedule_score(real: RealRun, run: PipelineRun) -> Any:
    return dimensions.score_run(run, real.package_dir, CFG)["schedule"]


def _with_forecasts(run: PipelineRun, forecasts: list[Any]) -> PipelineRun:
    report = run.result.schedule_risk_report.model_copy(update={"forecasts": forecasts})
    return dataclasses.replace(
        run, result=run.result.model_copy(update={"schedule_risk_report": report})
    )


@pytest.mark.parametrize("index", range(len(PACKAGES)))
def test_contractual_ld_reads_only_the_milestone_key(
    real_runs: dict[str, RealRun], index: int
) -> None:
    real = real_runs[PACKAGES[index]]
    milestone = dimensions.load_ld_milestone_id(real.package_dir)
    suffix = f"::{milestone}"
    forecasts = list(real.run.result.schedule_risk_report.forecasts)
    other = [f for f in forecasts if not f.node_id.endswith(suffix)]
    assert other, "fixture needs non-milestone forecasts to prove they are ignored"
    baseline = _schedule_score(real, real.run)
    assert baseline.accuracy == 1.0

    for exposure in (9.9e12, 0.0):
        changed = [
            f.model_copy(update={"ld_exposure_usd": exposure}) if f in other else f
            for f in forecasts
        ]
        score = _schedule_score(real, _with_forecasts(real.run, changed))
        assert (score.numerator, score.denominator) == (baseline.numerator, baseline.denominator)
        assert score.matched == baseline.matched


@pytest.mark.parametrize("index", range(len(PACKAGES)))
def test_wrong_milestone_forecast_is_penalized(real_runs: dict[str, RealRun], index: int) -> None:
    real = real_runs[PACKAGES[index]]
    milestone = dimensions.load_ld_milestone_id(real.package_dir)
    gold_rows = dimensions.load_gold(real.package_dir)["schedule"]
    forecasts = list(real.run.result.schedule_risk_report.forecasts)
    by_id = {f.node_id: f for f in forecasts}
    exposed = next((g for g in gold_rows if g["ld_exposure_lower_bound_usd"] > 0), None)
    clean = next((g for g in gold_rows if g["ld_class"] == dimensions.NO_LD_CLASS), None)

    checked = 0
    for row, wrong in ((exposed, 0.0), (clean, 9.9e12)):
        if row is None:
            continue
        key = f"{row['vendor_id']}::{milestone}"
        changed = [
            f.model_copy(update={"ld_exposure_usd": wrong}) if f.node_id == key else f
            for f in forecasts
        ]
        assert by_id[key].ld_exposure_usd != wrong
        score = _schedule_score(real, _with_forecasts(real.run, changed))
        assert key in score.mismatched
        assert score.accuracy < 1.0
        checked += 1
    assert checked >= 1


@pytest.mark.parametrize("index", range(len(PACKAGES)))
def test_governance_ignores_recorded_human_decision(
    real_runs: dict[str, RealRun], index: int
) -> None:
    real = real_runs[PACKAGES[index]]
    before = dimensions.score_run(real.run, real.package_dir, CFG)["governance"]
    approved = record_human_approval(
        real.trail,
        real.run.gate,
        approver_id="reviewer-benchmark-test",
        approved=True,
        note="approved after machine recommendation",
        now=lambda: NOW,
    )
    assert approved.authorization_state is AuthorizationState.HUMAN_APPROVED
    after_run = dataclasses.replace(real.run, gate=approved)
    after = dimensions.score_run(after_run, real.package_dir, CFG)["governance"]
    assert (after.numerator, after.denominator, after.accuracy) == (
        before.numerator,
        before.denominator,
        before.accuracy,
    )
    assert after.matched == before.matched
    # The scorer's governance prediction is built from the gate decision, never from the trail.
    before_pred = dimensions.predictions_from_run(real.run, real.package_dir).get("governance")
    after_pred = dimensions.predictions_from_run(after_run, real.package_dir).get("governance")
    assert dict(after_pred) == dict(before_pred)


# ---------------------------------------------------------------------------
# Pareto (Req 6)
# ---------------------------------------------------------------------------


def _pt(acc: float | None, cost: float | None, lat: float | None, backend: str = DET) -> Point:
    return Point(acc, cost, lat, status="executed", execution_backend=backend)


def test_strict_domination_and_dominator_listing() -> None:
    result = pareto_frontier(
        {"good": _pt(0.9, 1, 10), "bad": _pt(0.8, 2, 20), "worse": _pt(0.7, 3, 30)}
    )
    assert result.optimal == ("good",)
    assert result.dominated == {"bad": ["good"], "worse": ["bad", "good"]}
    assert result.excluded == {}


def test_domination_needs_one_strictly_better_metric() -> None:
    assert dominates(_pt(0.9, 1, 10), _pt(0.9, 1, 11))
    assert not dominates(_pt(0.9, 1, 10), _pt(0.9, 1, 10))


def test_ties_do_not_dominate_each_other() -> None:
    result = pareto_frontier({"p": _pt(0.9, 1, 10), "q": _pt(0.9, 1, 10)})
    assert result.optimal == ("p", "q") and result.dominated == {}


def test_incomparable_profiles_are_all_optimal() -> None:
    result = pareto_frontier(
        {"accurate": _pt(0.95, 5, 50), "cheap": _pt(0.6, 0, 50), "fast": _pt(0.6, 5, 1)}
    )
    assert set(result.optimal) == {"accurate", "cheap", "fast"}


def test_skipped_missing_and_nan_are_excluded_with_reasons() -> None:
    result = pareto_frontier(
        {
            "ok": _pt(0.9, 1, 10),
            "skipped": Point(
                None, None, None, status="skipped", execution_backend=DET, exclusion_reason="no key"
            ),
            "missing": _pt(0.99, None, 1),
            "nan": _pt(float("nan"), 0, 0),
            "inf": _pt(0.99, 0, float("inf")),
            "absent": None,
        }
    )
    assert result.optimal == ("ok",) and result.dominated == {}
    assert set(result.excluded) == {"skipped", "missing", "nan", "inf", "absent"}
    assert result.excluded["skipped"] == "no key"
    assert "cost_usd" in result.excluded["missing"]
    assert "accuracy" in result.excluded["nan"]
    assert all(reason for reason in result.excluded.values())


def test_mixed_backends_are_never_compared() -> None:
    result = pareto_frontier(
        {
            "a": _pt(0.5, 1, 10, DET),
            "b": _pt(0.4, 2, 20, DET),
            "live": _pt(0.99, 0, 1, "live"),
        }
    )
    assert result.optimal == ("a",) and result.dominated == {"b": ["a"]}
    assert "mixed execution_backend" in result.excluded["live"]


def test_pareto_per_package_and_aggregate_via_run_benchmark(bench: dict[str, Any]) -> None:
    names = set(profiles.PROFILE_IDS)
    scopes = {"aggregate": bench["pareto_frontier"]["aggregate"]} | {
        f"package:{p}": bench["pareto_frontier"]["per_package"][p] for p in PACKAGES
    }
    assert set(bench["pareto_frontier"]["per_package"]) == set(PACKAGES)
    for label, scope in scopes.items():
        classified = set(scope["optimal"]) | set(scope["dominated"]) | set(scope["excluded"])
        assert classified == names, label
        assert scope["optimal"], label
        for dominated, dominators in scope["dominated"].items():
            assert dominators and dominated not in scope["optimal"], label


# ---------------------------------------------------------------------------
# Deterministic run_benchmark (Req 5, 7)
# ---------------------------------------------------------------------------


def test_benchmark_has_four_profiles_on_all_packages(bench: dict[str, Any]) -> None:
    assert bench["execution_backend"] == DET
    assert bench["packages"] == list(PACKAGES)
    assert [p["profile_id"] for p in bench["profiles"]] == list(profiles.PROFILE_IDS)
    for entry in bench["profiles"]:
        assert entry["status"] == "executed" and entry["skipped_reason"] is None
        assert entry["execution_backend"] == DET
        assert set(entry["per_package"]) == set(PACKAGES)
        assert set(entry["aggregate"]["per_dimension_breakdown"]["per_dimension"]) == set(
            dimensions.DIMENSIONS
        )
        assert set(entry["aggregate"]["verdict_calibration"]["verdict_distribution"]) == set(
            calibration.ALL_VERDICTS
        )


def test_results_digest_identical_across_two_runs(
    bench: dict[str, Any], bench_again: dict[str, Any]
) -> None:
    assert bench["generated_at"] != bench_again["generated_at"]
    assert bench["results_digest"] == bench_again["results_digest"]
    assert bench["results_digest"] == eval_archer.results_digest(bench)
    changed = json.loads(json.dumps(bench))
    changed["profiles"][0]["aggregate"]["metrics"]["union_accuracy"] = 0.123
    assert eval_archer.results_digest(changed) != bench["results_digest"]


def test_digest_matches_independent_uncached_pipeline_run(
    bench: dict[str, Any], real_runs: dict[str, RealRun]
) -> None:
    kwargs: dict[str, Any] = {
        "packages": [PACKAGES[0]],
        "profile_ids": [profiles.AIRGAPPED_PROFILE_ID],
        "generated_at": STAMP,
    }
    fresh = eval_archer.run_benchmark(DET, **kwargs)
    reused = eval_archer.run_benchmark(DET, aegis_runner=_cached_runner(real_runs), **kwargs)
    assert fresh["results_digest"] == reused["results_digest"]
    assert (
        _profile(fresh, profiles.AIRGAPPED_PROFILE_ID)["per_package"][PACKAGES[0]]["metrics"]
        == (_profile(bench, profiles.AIRGAPPED_PROFILE_ID)["per_package"][PACKAGES[0]]["metrics"])
    )


def test_every_metrics_record_validates(bench: dict[str, Any]) -> None:
    assert len(bench["metrics"]) == len(profiles.PROFILE_IDS) * (len(PACKAGES) + 1)
    for record in bench["metrics"]:
        assert set(record) == {"profile_id", "package_id", "metrics"}
        assert record["package_id"] in {"aggregate", *PACKAGES}
        model = ArcherBenchmarkMetrics.model_validate(record["metrics"])
        assert model.model_dump(mode="json") == record["metrics"]
        assert "profile_id" not in record["metrics"]


def test_full_pipeline_profiles_beat_naive_on_every_package(bench: dict[str, Any]) -> None:
    naive = _profile(bench, profiles.NAIVE_PROFILE_ID)
    for profile_id in EXECUTED_PROFILES:
        entry = _profile(bench, profile_id)
        for package in PACKAGES:
            full = entry["per_package"][package]["metrics"]["union_accuracy"]
            base = naive["per_package"][package]["metrics"]["union_accuracy"]
            assert full > base, (profile_id, package, full, base)
        assert (
            entry["aggregate"]["metrics"]["union_accuracy"]
            > naive["aggregate"]["metrics"]["union_accuracy"]
        )
    assert (
        _profile(bench, profiles.AIRGAPPED_PROFILE_ID)["aggregate"]["metrics"]["union_accuracy"]
        == 1.0
    )


@pytest.mark.parametrize("package", PACKAGES)
def test_naive_deterministic_baseline_omits_advanced_dimensions(
    bench: dict[str, Any], package: str
) -> None:
    preds = baselines.deterministic_naive(DATA / package)
    for name in ("schedule", "prequal", "governance"):
        assert not preds.get(name), name
    bid_keys = set(preds.get("bid"))
    assert not any(k.startswith(("plug::", "qty::")) for k in bid_keys)
    breakdown = _profile(bench, profiles.NAIVE_PROFILE_ID)["per_package"][package][
        "per_dimension_breakdown"
    ]["per_dimension"]
    for name in ("schedule", "prequal", "governance"):
        assert breakdown[name]["numerator"] == 0 and breakdown[name]["denominator"] > 0
        assert breakdown[name]["accuracy"] == 0.0
    # Raw totals only: the printed quote total is the landed cost, no plug or revision.
    for key, value in preds.get("bid").items():
        if key.startswith("landed::"):
            assert value["plug_cost_total_usd"] == 0.0
            assert value["revision_adjustment_total_usd"] == 0.0
            assert value["true_landed_cost_usd"] == value["base_quoted_total_usd"]


def test_backend_tags_and_hallucination_provenance(bench: dict[str, Any]) -> None:
    naive = _profile(bench, profiles.NAIVE_PROFILE_ID)
    assert naive["execution_backend"] == DET
    assert naive["models"] == {"inference": "deterministic_fixture"}
    assert (
        naive["aggregate"]["hallucination"]["measurement"]
        == eval_archer.NAIVE_DETERMINISTIC_HALLUCINATION
    )
    for profile_id in EXECUTED_PROFILES:
        entry = _profile(bench, profile_id)
        assert entry["models"]["inference"] == "deterministic_fixture"
        assert (
            entry["aggregate"]["hallucination"]["measurement"] == eval_archer.PIPELINE_HALLUCINATION
        )
        assert entry["aggregate"]["hallucination"]["rate"] == 0.0


def test_modeled_cost_and_latency_are_labeled_modeled(bench: dict[str, Any]) -> None:
    for entry in bench["profiles"]:
        assert entry["cost_basis"] == "modeled" and entry["latency_basis"] == "modeled"
    assert _profile(bench, profiles.CLOUD_PROFILE_ID)["aggregate"]["metrics"]["avg_cost_usd"] > 0
    assert _profile(bench, profiles.CLOUD_PROFILE_ID)["cost_status"] == "computed"
    assert (
        _profile(bench, profiles.AIRGAPPED_PROFILE_ID)["aggregate"]["metrics"]["avg_cost_usd"] == 0
    )
    assert "not real-world measurements" in bench["benchmark_notice"]
    assert "not a Gemini API charge" in bench["benchmark_notice"]
    assumptions = profiles.load_assumptions()
    assert assumptions["notice"] == profiles.MODELED_NOTICE
    text = json.dumps(bench)
    assert "billing" not in text.lower() or "not billing" in text.lower()


def test_hardware_info_has_no_hostname_or_username(bench: dict[str, Any]) -> None:
    import getpass
    import socket

    info = bench["hardware_info"]
    assert not {"hostname", "node", "user", "username"} & set(info)
    blob = json.dumps(info)
    assert socket.gethostname() not in blob
    assert getpass.getuser() not in blob


def test_report_renders_from_result(bench: dict[str, Any]) -> None:
    from benchmarks.report import render_report

    text = render_report(bench)
    for package in PACKAGES:
        assert package in text
    assert "Pareto" in text and DET in text


# ---------------------------------------------------------------------------
# Live backend without a key (Req 5.9, 5.10)
# ---------------------------------------------------------------------------


def _failing_probe(host: str) -> list[str]:
    raise ConnectionError("injected: no Ollama")


async def _forbidden_runner(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("a skipped profile must not run")


def _forbidden_naive(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("a skipped profile must not run")


def test_live_without_key_skips_all_profiles_without_substitution() -> None:
    result = eval_archer.run_benchmark(
        "live",
        "all",
        "all",
        generated_at=STAMP,
        environ={},
        ollama_probe=_failing_probe,
        aegis_runner=_forbidden_runner,
        live_naive_runner=_forbidden_naive,
    )
    assert result["execution_backend"] == "live"
    assert [p["profile_id"] for p in result["profiles"]] == list(profiles.PROFILE_IDS)
    for entry in result["profiles"]:
        assert entry["status"] == "skipped"
        assert entry["aggregate"] is None and entry["per_package"] == {}
    for profile_id in (profiles.CLOUD_PROFILE_ID, profiles.HYBRID_PROFILE_ID):
        assert _profile(result, profile_id)["skipped_reason"] == "GEMINI_API_KEY not configured"
    for profile_id in (profiles.NAIVE_PROFILE_ID, profiles.AIRGAPPED_PROFILE_ID):
        assert "Ollama unavailable" in _profile(result, profile_id)["skipped_reason"]
    assert result["metrics"] == []
    assert result["pareto_frontier"]["aggregate"]["optimal"] == []
    assert set(result["pareto_frontier"]["aggregate"]["excluded"]) == set(profiles.PROFILE_IDS)
    assert result["results_digest"] == eval_archer.results_digest(result)


def test_live_availability_reasons_directly() -> None:
    ok, reason = profiles.availability(profiles.CLOUD_PROFILE_ID, "live", {}, _failing_probe)
    assert (ok, reason) == (False, "GEMINI_API_KEY not configured")
    ok, reason = profiles.availability(profiles.CLOUD_PROFILE_ID, "live", {"GEMINI_API_KEY": "  "})
    assert (ok, reason) == (False, "GEMINI_API_KEY not configured")
    ok, reason = profiles.availability(
        profiles.AIRGAPPED_PROFILE_ID, "live", {}, lambda h: ["other:1b"]
    )
    assert ok is False and "not installed" in str(reason)


# ---------------------------------------------------------------------------
# Command line (Req 7.7, 7.8)
# ---------------------------------------------------------------------------


def test_cli_exit_2_for_invalid_profile_names_the_argument(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out, report = tmp_path / "r.json", tmp_path / "r.md"
    code = eval_archer.main(
        ["--profiles", "not_a_profile", "--output", str(out), "--report", str(report)]
    )
    assert code == eval_archer.EXIT_INVALID_ARGUMENT == 2
    assert "--profiles" in capsys.readouterr().err
    assert not out.exists() and not report.exists()


def test_cli_exit_2_for_invalid_backend_and_repetitions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert eval_archer.main(["--backend", "bogus", "--output", str(tmp_path / "x.json")]) == 2
    assert "--backend" in capsys.readouterr().err
    assert eval_archer.main(["--repetitions", "0", "--output", str(tmp_path / "x.json")]) == 2
    assert "--repetitions" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


def test_cli_exit_3_for_unknown_package(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "r.json"
    code = eval_archer.main(
        ["--packages", "no_such_package", "--output", str(out), "--report", str(tmp_path / "r.md")]
    )
    assert code == eval_archer.EXIT_DATASET_INVALID == 3
    assert "no_such_package" in capsys.readouterr().err
    assert not out.exists()


def test_cli_exit_3_names_missing_gold_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data = tmp_path / "data"
    shutil.copytree(DATA / PACKAGES[0], data / PACKAGES[0])
    (data / PACKAGES[0] / dimensions.GOLD_FILE).unlink()
    monkeypatch.setenv("AEGIS_DATA_DIR", str(data))
    out = tmp_path / "r.json"
    code = eval_archer.main(["--output", str(out), "--report", str(tmp_path / "r.md")])
    assert code == 3
    assert dimensions.GOLD_FILE in capsys.readouterr().err
    assert not out.exists()


def test_write_outputs_to_tmp_path_round_trips(bench: dict[str, Any], tmp_path: Path) -> None:
    out, report = tmp_path / "sub" / "results.json", tmp_path / "sub" / "report.md"
    eval_archer.write_outputs(bench, out, report)
    assert json.loads(out.read_text(encoding="utf-8")) == json.loads(json.dumps(bench))
    assert out.read_text(encoding="utf-8").endswith("\n")
    assert report.read_text(encoding="utf-8").startswith("# ARCHER Benchmark Report")


# ---------------------------------------------------------------------------
# Static checks (Req 1.8, 3.7, 3.11, 4.7)
# ---------------------------------------------------------------------------


def _bench_sources() -> dict[str, str]:
    return {p.name: p.read_text(encoding="utf-8") for p in sorted(BENCH.glob("*.py"))}


def _discovered_identifiers() -> set[str]:
    ids: set[str] = set(PACKAGES)
    for name in PACKAGES:
        gold = dimensions.load_gold(DATA / name)
        ids.update(pdf.stem for pdf in (DATA / name).rglob("*.pdf"))
        ids.update(g["vendor_id"] for g in gold["bid_lines"])
        ids.update(g["vendor_id"] for g in gold["prequal"])
        for g in gold["compliance"]:
            ids.update(g["citation_doc_ids"])
        ids.update(g["citation_doc_id"] for g in gold["equivalents"])
        ids.update(g["citation_doc_id"] for g in gold["prequal"])
    return {i for i in ids if i and len(i) >= 4}


def test_no_package_vendor_or_document_literals_in_benchmarks() -> None:
    identifiers = _discovered_identifiers()
    assert len(identifiers) >= 10
    sources = _bench_sources()
    assert {"scoring.py", "dimensions.py", "eval_archer.py"} <= set(sources)
    hits = [(f, i) for f, text in sources.items() for i in sorted(identifiers) if i in text]
    assert hits == []


def _sum_calls(source: str) -> list[str]:
    tree = ast.parse(source)
    return [
        ast.get_source_segment(source, node) or ""
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "sum"
    ]


@pytest.mark.parametrize("filename", ["scoring.py", "dimensions.py"])
def test_no_sum_over_forecast_exposure(filename: str) -> None:
    for call in _sum_calls((BENCH / filename).read_text(encoding="utf-8")):
        lowered = call.lower()
        assert "exposure" not in lowered and "forecast" not in lowered, call


def test_benchmarks_do_not_import_run_store_or_llm_sdks() -> None:
    for filename, source in _bench_sources().items():
        for node in ast.walk(ast.parse(source)):
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                modules = [node.module or ""] + [f"{node.module}.{a.name}" for a in node.names]
            for module in modules:
                assert "run_store" not in module, (filename, module)
                assert module.split(".")[0] not in {"ollama", "openai", "google", "anthropic"}, (
                    filename,
                    module,
                )


def test_benchmarks_have_no_citation_validation_of_their_own() -> None:
    text = (BENCH / "calibration.py").read_text(encoding="utf-8")
    assert "validate_pipeline_evidence" not in text and "build_evidence_index" not in text
