"""End-to-end tests for the deterministic six-stage pipeline (task 19.4; Req 16.1, 16.11, 16.12).

Both committed packages run through ``run_procurement_pipeline`` with strict air-gapped
settings, the ``DETERMINISTIC_TEST`` backend and fixed ``now`` / ``monotonic`` clocks. The
tests check the fixed stage order, that the H-CAIL Gate only ever sees Validator-downgraded
reports, y_gold parity for both packages through one generic code path, determinism,
serialization, partial-failure handling (Req 16.5, 16.6), security propagation, the audit
trail and stdout hygiene.
"""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import functools
import inspect
import itertools
import json
import shutil
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import aegis_procure.pipeline as pipeline
from aegis_procure.config import AegisSettings, AirGapViolationError
from aegis_procure.contracts import ProcurementPipelineResult, ProvenanceCitation, Verdict
from aegis_procure.pipeline import (
    STAGE_ORDER,
    PackageInputs,
    PipelineExecutionStatus,
    PipelineInputError,
    PipelineRun,
    PipelineStageError,
    ProcurementStatus,
    StageName,
    StageStatus,
    citation_key,
    run_procurement_pipeline,
)
from aegis_procure.services import hcail_gate, validator_service
from aegis_procure.services.hcail_gate import (
    AuditEntryKind,
    AuthorizationState,
    HcailAuditTrail,
)
from aegis_procure.specialists import (
    bid_leveling_agent,
    compliance_agent,
    prequal_agent,
    risk_equivalents_agent,
)
from aegis_procure.specialists.llm_adapter import InferenceBackend

DATA = Path(__file__).resolve().parents[1] / "data"
PKG_A = "package_a_switchgear"
PKG_B = "package_b_chiller_ood"
PACKAGES = (PKG_A, PKG_B)
NOW = datetime(2026, 4, 1, 12, 0, tzinfo=UTC)
SETTINGS = AegisSettings(_env_file=None, aegis_mode="airgapped", aegis_airgap_strict=True)
EXPECTED_ORDER = (
    "compliance",
    "bid_leveling",
    "schedule_risk",
    "prequalification",
    "validator",
    "hcail_gate",
)
TWO_MILLION = 2_000_000.0
FAKE_GUID = "0FabricatedGuid0000000"  # 22 chars, in no IFC model of either package
ESCALATE = "ESCALATE_MANUAL_CHECK"
STAGE_ENTRYPOINTS = (
    "run_compliance_audit",
    "run_bid_leveling",
    "run_schedule_and_equivalents",
    "run_prequalification",
    "validate_pipeline_evidence",
    "evaluate_gate",
)


def _now() -> datetime:
    return NOW


def _ticker() -> Callable[[], float]:
    """Fresh fixed monotonic clock: 0, 1, 2, ... seconds per call."""
    return functools.partial(next, itertools.count(0.0, 1.0))


def _gold(package_id: str) -> dict[str, Any]:
    return json.loads((DATA / package_id / "y_gold.json").read_text(encoding="utf-8"))


def _run(
    package_id: str | None = None,
    *,
    inputs: PackageInputs | None = None,
    observer: Callable[[StageName], None] | None = None,
    trail: HcailAuditTrail | None = None,
) -> PipelineRun:
    if inputs is None:
        assert package_id is not None
        inputs = PackageInputs.from_directory(DATA / package_id)
    return asyncio.run(
        run_procurement_pipeline(
            inputs,
            SETTINGS,
            backend=InferenceBackend.DETERMINISTIC_TEST,
            now=_now,
            monotonic=_ticker(),
            audit_trail=trail,
            stage_observer=observer,
        )
    )


@dataclasses.dataclass(frozen=True)
class Observed:
    run: PipelineRun
    order: tuple[StageName, ...]
    trail: HcailAuditTrail
    gold: dict[str, Any]


def _observed_run(package_id: str) -> Observed:
    order: list[StageName] = []
    trail = HcailAuditTrail()
    run = _run(package_id, observer=order.append, trail=trail)
    return Observed(run, tuple(order), trail, _gold(package_id))


@pytest.fixture(scope="module")
def runs() -> dict[str, Observed]:
    return {package_id: _observed_run(package_id) for package_id in PACKAGES}


def _async_raiser(exc: BaseException) -> Callable[..., Any]:
    async def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise exc

    return boom


def _report_citations(result: ProcurementPipelineResult) -> Iterable[ProvenanceCitation]:
    for r in result.compliance_report.results:
        yield from r.citations
    for bid in result.bid_leveling_report.vendor_bids:
        yield from (item.citation for item in bid.line_items)
        yield from (plug.citation for plug in bid.plug_adjustments)
    yield from (m.citation for m in result.schedule_risk_report.equivalents)
    for card in result.prequalification_report.scorecards:
        yield from card.citations


# ---------------------------------------------------------------------------
# Req 16.1: fixed stage order
# ---------------------------------------------------------------------------


def test_stage_order_constant() -> None:
    assert tuple(s.value for s in STAGE_ORDER) == EXPECTED_ORDER
    # STAGE_ORDER is a literal module constant built from StageName members, not data.
    tree = ast.parse(Path(pipeline.__file__).read_text(encoding="utf-8"))
    assigns = [
        n
        for n in tree.body
        if isinstance(n, ast.AnnAssign)
        and isinstance(n.target, ast.Name)
        and n.target.id == "STAGE_ORDER"
    ]
    assert len(assigns) == 1
    value = assigns[0].value
    assert isinstance(value, ast.Tuple)
    assert [
        (e.value.id, e.attr)
        for e in value.elts
        if isinstance(e, ast.Attribute) and isinstance(e.value, ast.Name)
    ] == [("StageName", s.name) for s in STAGE_ORDER]


@pytest.mark.parametrize("package_id", PACKAGES)
def test_stages_run_in_fixed_order(runs: dict[str, Observed], package_id: str) -> None:
    observed = runs[package_id]
    assert observed.order == STAGE_ORDER
    stages = observed.run.stages
    assert len(stages) == 6
    assert [(s.stage, s.sequence_no) for s in stages] == [
        (stage, i) for i, stage in enumerate(STAGE_ORDER, start=1)
    ]
    assert all(s.status is StageStatus.SUCCEEDED for s in stages)
    assert observed.run.execution_status is PipelineExecutionStatus.COMPLETED
    assert observed.run.failed_stages == ()
    assert tuple(observed.run.partial_findings) == STAGE_ORDER
    # Validator strictly before the gate (Req 16.11 a).
    assert observed.order.index(StageName.VALIDATOR) < observed.order.index(StageName.HCAIL_GATE)


# ---------------------------------------------------------------------------
# Req 16.11: the gate only sees Validator-downgraded reports
# ---------------------------------------------------------------------------


def test_gate_receives_downgraded_compliance_report(monkeypatch: pytest.MonkeyPatch) -> None:
    original_audit = pipeline.run_compliance_audit
    original_gate = pipeline.evaluate_gate
    corrupted: dict[str, Any] = {}
    order: list[StageName] = []
    gate_calls: list[tuple[Any, ...]] = []

    async def corrupt_audit(*args: Any, **kwargs: Any) -> Any:
        result = await original_audit(*args, **kwargs)
        results = list(result.report.results)
        idx = next(
            i
            for i, r in enumerate(results)
            if r.verdict is Verdict.PASS and any(c.source_type == "ifc_bim" for c in r.citations)
        )
        target = results[idx]
        citations = [
            c.model_copy(update={"ifc_guid": FAKE_GUID}) if c.source_type == "ifc_bim" else c
            for c in target.citations
        ]
        results[idx] = target.model_copy(update={"citations": citations})
        corrupted.update(requirement_id=target.requirement_id, citations=citations)
        report = result.report.model_copy(update={"results": results})
        return dataclasses.replace(result, report=report)

    def gate_spy(*args: Any, **kwargs: Any) -> Any:
        assert order[-1] is StageName.HCAIL_GATE
        assert StageName.VALIDATOR in order
        gate_calls.append(args)
        return original_gate(*args, **kwargs)

    monkeypatch.setattr(pipeline, "run_compliance_audit", corrupt_audit)
    monkeypatch.setattr(pipeline, "evaluate_gate", gate_spy)
    run = _run(PKG_A, observer=order.append)

    assert len(gate_calls) == 1
    compliance_in, *_, validation_in = gate_calls[0]
    rid = corrupted["requirement_id"]
    received = next(r for r in compliance_in.results if r.requirement_id == rid)
    assert received.verdict is Verdict.ALERT
    assert validation_in.is_valid is False
    assert run.result.validation_report.is_valid is False
    assert run.gate.decision.decision == ESCALATE
    assert run.gate.recommended_vendor_id is None
    final = next(r for r in run.result.compliance_report.results if r.requirement_id == rid)
    assert final.verdict is Verdict.ALERT
    assert final.citations == corrupted["citations"]  # the cited evidence is kept as-is
    assert any(c.ifc_guid == FAKE_GUID for c in final.citations)


def test_validator_failure_never_reaches_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    gate_calls: list[Any] = []
    order: list[StageName] = []

    def validator_boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("injected validator failure")

    monkeypatch.setattr(pipeline, "validate_pipeline_evidence", validator_boom)
    monkeypatch.setattr(pipeline, "evaluate_gate", lambda *a, **k: gate_calls.append(a))
    with pytest.raises(PipelineStageError) as excinfo:
        _run(PKG_A, observer=order.append)

    err = excinfo.value
    assert err.stage is StageName.VALIDATOR
    assert gate_calls == []
    assert StageName.HCAIL_GATE not in order
    statuses = {s.stage: s.status for s in err.stages}
    assert statuses[StageName.VALIDATOR] is StageStatus.EXECUTION_FAILED
    assert statuses[StageName.HCAIL_GATE] is StageStatus.SKIPPED
    assert set(err.partial) == set(STAGE_ORDER[:4])  # specialist findings preserved


# ---------------------------------------------------------------------------
# Req 16.12: both packages, generic inputs, y_gold parity
# ---------------------------------------------------------------------------


def test_package_outcomes(runs: dict[str, Observed]) -> None:
    a, b = runs[PKG_A].run.gate, runs[PKG_B].run.gate
    assert a.decision.decision == "RECOMMEND_AWARD"
    assert a.recommended_vendor_id == "VEND-APEX-001"
    assert b.decision.decision == ESCALATE
    assert b.recommended_vendor_id is None


def _by(rows: Iterable[dict[str, Any]], *keys: str) -> dict[Any, dict[str, Any]]:
    return {tuple(r[k] for k in keys) if len(keys) > 1 else r[keys[0]]: r for r in rows}


@pytest.mark.parametrize("package_id", PACKAGES)
def test_gate_and_validation_match_gold(runs: dict[str, Observed], package_id: str) -> None:
    run, gold = runs[package_id].run, runs[package_id].gold["hcail"]
    gate = run.gate
    assert gate.decision.decision == gold["package_decision"]
    assert gate.recommended_vendor_id == gold["recommended_vendor_id"]
    assert {v: a.decision for v, a in gate.per_vendor.items()} == gold["per_vendor"]
    assert gate.decision.requires_human_approval is True
    assert gate.authorization_state is AuthorizationState.MACHINE_RECOMMENDATION
    assert run.result.gate_decision == gate.decision
    report = run.result.validation_report
    assert report.is_valid is gold["expected_validation_is_valid"] is True
    assert report.inconsistencies_found == []
    assert dict(run.alert_findings) == {}


@pytest.mark.parametrize("package_id", PACKAGES)
def test_reports_match_gold(runs: dict[str, Observed], package_id: str) -> None:
    run, gold = runs[package_id].run, runs[package_id].gold
    result = run.result
    assert result.package_id == package_id

    # Compliance: requirement_id -> verdict / values; citation_doc_ids is a minimum set.
    actual = {r.requirement_id: r for r in result.compliance_report.results}
    expected = _by(gold["compliance"], "requirement_id")
    assert set(actual) == set(expected)
    for rid, g in expected.items():
        a = actual[rid]
        assert (a.verdict, a.claimed_value, a.required_value, a.unit_normalized) == (
            g["expected_verdict"],
            g["claimed_value"],
            g["required_value"],
            g["unit_normalized"],
        ), rid
        assert set(g["citation_doc_ids"]) <= {c.doc_id for c in a.citations}, rid

    # Bid lines: (vendor_id, line_id) -> price status and quantities.
    assert run.bid_leveling is not None
    report_status = {
        (bid.vendor_id, li.line_id): li.price_status
        for bid in result.bid_leveling_report.vendor_bids
        for li in bid.line_items
    }
    quantities = {
        (ev.vendor_id, ln.line_id): (ln.quoted_quantity, ln.required_quantity)
        for ev in run.bid_leveling.vendor_evidence
        for ln in ev.lines
    }
    bid_gold = _by(gold["bid_lines"], "vendor_id", "line_id")
    assert report_status == {k: g["expected_price_status"] for k, g in bid_gold.items()}
    assert quantities == {
        k: (g["quoted_quantity"], g["required_quantity"]) for k, g in bid_gold.items()
    }

    # Landed cost: vendor_id -> accounting totals (CT = CV + CF + P lives in the solver).
    landed = {lc.vendor_id: lc for lc in run.bid_leveling.landed_costs}
    totals = ("base_quoted_total_usd", "plug_cost_total_usd", "revision_adjustment_total_usd")
    got = {
        bid.vendor_id: (
            *(getattr(bid, f) for f in totals),
            bid.true_landed_cost_usd,
            landed[bid.vendor_id].landed_cost_complete,
            list(landed[bid.vendor_id].unresolved_line_ids),
        )
        for bid in result.bid_leveling_report.vendor_bids
    }
    assert got == {
        g["vendor_id"]: (
            *(g[f] for f in totals),
            g["true_landed_cost_usd"],
            g["landed_cost_complete"],
            g["unresolved_line_ids"],
        )
        for g in gold["landed_cost"]
    }

    # Schedule: forecast_node_id = '{vendor_id}::{ld_milestone_node_id}'.
    assert run.schedule_risk is not None
    forecasts = {f.node_id: f for f in result.schedule_risk_report.forecasts}
    ld_class = {vr.vendor_id: vr.ld_class.value for vr in run.schedule_risk.vendor_risks}
    assert set(ld_class) == {g["vendor_id"] for g in gold["schedule"]}
    for g in gold["schedule"]:
        forecast = forecasts[g["forecast_node_id"]]
        assert ld_class[g["vendor_id"]] == g["ld_class"]
        assert (forecast.ld_exposure_usd > TWO_MILLION) is g["exceeds_2m"]
        assert forecast.ld_exposure_usd >= g["ld_exposure_lower_bound_usd"]

    # OEM equivalents: (original_requirement_id, candidate_oem_sku).
    equivalents = {
        (m.original_requirement_id, m.candidate_oem_sku): (m.match_confidence, m.citation.doc_id)
        for m in result.schedule_risk_report.equivalents
    }
    assert equivalents == {
        k: (g["match_confidence"], g["citation_doc_id"])
        for k, g in _by(gold["equivalents"], "original_requirement_id", "candidate_oem_sku").items()
    }

    # Prequalification: vendor_id -> verdict, triggers, bid value, registry citation.
    cards = {c.vendor_id: c for c in result.prequalification_report.scorecards}
    prequal_gold = _by(gold["prequal"], "vendor_id")
    assert set(cards) == set(prequal_gold)
    for vendor_id, g in prequal_gold.items():
        card = cards[vendor_id]
        assert (card.verdict, card.risk_triggers, card.bid_value_usd) == (
            g["expected_verdict"],
            g["expected_risk_triggers"],
            g["bid_value_usd"],
        ), vendor_id
        assert g["citation_doc_id"] in {c.doc_id for c in card.citations}, vendor_id


_PACKAGE_SPECIFIC = (
    "package_a",
    "package_b",
    "switchgear",
    "chiller",
    "hyperion",
    "titan",
    "vend-",
    "apex",
    "meridian",
    "nexus",
    "voltcore",
    "boreal",
    "cascade",
    "glacier",
    "div26",
    "div23",
    "rfi-104",
    "rfi-209",
    "rfi_104",
    "rfi_209",
)


def test_pipeline_source_has_no_package_constants() -> None:
    tree = ast.parse(Path(pipeline.__file__).read_text(encoding="utf-8"))
    strings = [
        n.value.lower()
        for n in ast.walk(tree)
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ]
    offending = sorted({s for s in strings for word in _PACKAGE_SPECIFIC if word in s})
    assert offending == []


def test_both_packages_share_one_code_path(monkeypatch: pytest.MonkeyPatch) -> None:
    homes = {
        "run_compliance_audit": compliance_agent,
        "run_bid_leveling": bid_leveling_agent,
        "run_schedule_and_equivalents": risk_equivalents_agent,
        "run_prequalification": prequal_agent,
        "validate_pipeline_evidence": validator_service,
        "evaluate_gate": hcail_gate,
    }
    calls: list[tuple[str, int, str]] = []

    def package_of(name: str, args: tuple[Any, ...]) -> str:
        first = args[0]
        return first if isinstance(first, str) else first.package_id

    for name, home in homes.items():
        original = getattr(pipeline, name)
        assert original is getattr(home, name)  # the canonical implementation, no override

        if inspect.iscoroutinefunction(original):

            async def wrapper(*args: Any, _n: str = name, _f: Any = original, **kw: Any) -> Any:
                calls.append((_n, id(_f), package_of(_n, args)))
                return await _f(*args, **kw)

        else:

            def wrapper(*args: Any, _n: str = name, _f: Any = original, **kw: Any) -> Any:
                calls.append((_n, id(_f), package_of(_n, args)))
                return _f(*args, **kw)

        monkeypatch.setattr(pipeline, name, wrapper)

    for package_id in PACKAGES:
        _run(package_id)

    per_package = {
        package_id: [(n, f) for n, f, p in calls if p == package_id] for package_id in PACKAGES
    }
    assert [n for n, _ in per_package[PKG_A]] == list(STAGE_ENTRYPOINTS)
    assert per_package[PKG_A] == per_package[PKG_B]  # identical functions, identical order
    assert len(calls) == 2 * len(STAGE_ENTRYPOINTS)


# ---------------------------------------------------------------------------
# Determinism, serialization, provenance, telemetry
# ---------------------------------------------------------------------------


def test_deterministic_with_fixed_clocks() -> None:
    first, second = _run(PKG_A), _run(PKG_A)
    assert first.result.model_dump(mode="json") == second.result.model_dump(mode="json")
    assert first.to_summary() == second.to_summary()
    assert first.stages == second.stages


@pytest.mark.parametrize("package_id", PACKAGES)
def test_result_serialization_provenance_and_telemetry(
    runs: dict[str, Observed], package_id: str
) -> None:
    run = runs[package_id].run
    result = run.result
    restored = ProcurementPipelineResult.model_validate_json(result.model_dump_json())
    assert restored == result
    json.dumps(run.to_summary(), allow_nan=False)

    provenance = {citation_key(c) for c in result.provenance}
    assert len(provenance) == len(result.provenance)
    missing = [c for c in _report_citations(result) if citation_key(c) not in provenance]
    assert missing == []

    assert len(result.telemetry) == 4
    for record in result.telemetry:
        assert record.cost_usd == 0.0
        assert record.models_used == []
        assert record.airgap_enforced is True
    assert [t.specialist for t in run.specialist_telemetry] == list(EXPECTED_ORDER[:4])
    assert run.missing_telemetry == ()
    assert run.tokens_reported is True
    assert run.cost_status == "zero_local"


# ---------------------------------------------------------------------------
# Partial failure (Req 16.5, 16.6)
# ---------------------------------------------------------------------------


def test_bid_leveling_failure_is_partial(
    runs: dict[str, Observed], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        pipeline, "run_bid_leveling", _async_raiser(RuntimeError("injected bid failure"))
    )
    run = _run(PKG_A)
    genuine = runs[PKG_A].run

    assert run.execution_status is PipelineExecutionStatus.PARTIAL
    assert run.failed_stages == (StageName.BID_LEVELING,)
    bid = run.stage(StageName.BID_LEVELING)
    assert bid.status is StageStatus.EXECUTION_FAILED
    assert bid.procurement_status is ProcurementStatus.NOT_EVALUATED
    assert bid.error is not None and "injected bid failure" in bid.error
    for stage in (StageName.COMPLIANCE, StageName.SCHEDULE_RISK, StageName.PREQUALIFICATION):
        assert run.stage(stage).status is StageStatus.SUCCEEDED, stage
    assert run.bid_leveling is None
    assert run.compliance is not None and run.schedule_risk is not None
    assert run.prequalification is not None
    # Earlier and independent findings are preserved unchanged.
    assert genuine.compliance is not None
    assert run.compliance.report == genuine.compliance.report
    assert run.result.schedule_risk_report == genuine.result.schedule_risk_report
    assert run.result.prequalification_report.scorecards
    assert run.result.bid_leveling_report.report_id.endswith("::EXECUTION_FAILED")
    assert run.result.bid_leveling_report.vendor_bids == []
    assert run.gate.decision.decision == ESCALATE
    assert "bid_leveling" in run.gate.decision.rationale
    assert run.missing_telemetry == (StageName.BID_LEVELING,)
    assert len(run.result.telemetry) == 3


def test_compliance_failure_skips_schedule_risk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        pipeline, "run_compliance_audit", _async_raiser(RuntimeError("injected audit failure"))
    )
    order: list[StageName] = []
    run = _run(PKG_A, observer=order.append)

    assert run.execution_status is PipelineExecutionStatus.PARTIAL
    assert run.stage(StageName.COMPLIANCE).status is StageStatus.EXECUTION_FAILED
    schedule = run.stage(StageName.SCHEDULE_RISK)
    assert schedule.status is StageStatus.SKIPPED
    assert schedule.procurement_status is ProcurementStatus.NOT_EVALUATED
    assert schedule.reason is not None and "compliance" in schedule.reason
    assert StageName.SCHEDULE_RISK not in order  # observer is not called for a skipped stage
    assert run.result.schedule_risk_report.report_id.endswith("::SKIPPED")
    assert run.stage(StageName.BID_LEVELING).status is StageStatus.SUCCEEDED
    assert run.stage(StageName.PREQUALIFICATION).status is StageStatus.SUCCEEDED
    assert run.gate.decision.decision == ESCALATE
    assert run.missing_telemetry == (StageName.COMPLIANCE, StageName.SCHEDULE_RISK)


def test_vendor_compliance_fail_is_a_procurement_finding(runs: dict[str, Observed]) -> None:
    run = runs[PKG_A].run
    compliance = run.stage(StageName.COMPLIANCE)
    assert compliance.status is StageStatus.SUCCEEDED
    assert compliance.procurement_status is ProcurementStatus.FINDINGS
    voltcore_fails = [
        r
        for r in run.result.compliance_report.results
        if r.requirement_id.startswith("VEND-VOLTCORE-002::") and r.verdict is Verdict.FAIL
    ]
    assert voltcore_fails
    assert run.gate.per_vendor["VEND-VOLTCORE-002"].decision == "HOLD_FOR_CLARIFICATION"


# ---------------------------------------------------------------------------
# Security and critical inputs (Req 16.10)
# ---------------------------------------------------------------------------


def _wrapped_violation() -> RuntimeError:
    try:
        raise AirGapViolationError("example.com")
    except AirGapViolationError as violation:
        wrapped = RuntimeError("specialist wrapped a network error")
        wrapped.__cause__ = violation
        return wrapped


@pytest.mark.parametrize(
    "exc", [AirGapViolationError("example.com"), _wrapped_violation()], ids=["direct", "wrapped"]
)
def test_airgap_violation_propagates(monkeypatch: pytest.MonkeyPatch, exc: Exception) -> None:
    monkeypatch.setattr(pipeline, "run_prequalification", _async_raiser(exc))
    gate_calls: list[Any] = []
    monkeypatch.setattr(pipeline, "evaluate_gate", lambda *a, **k: gate_calls.append(a))
    with pytest.raises(AirGapViolationError):
        _run(PKG_A)
    assert gate_calls == []


def test_missing_package_dir_is_input_error(tmp_path: Path) -> None:
    missing = tmp_path / "no_such_package"
    with pytest.raises(PipelineInputError):
        PackageInputs.from_directory(missing)
    order: list[StageName] = []
    inputs = PackageInputs(
        package_id="no_such_package", package_dir=missing, knowledge_base_dir=DATA
    )
    with pytest.raises(PipelineInputError):
        _run(inputs=inputs, observer=order.append)
    assert order == []


def test_package_without_quotes_is_input_error(tmp_path: Path) -> None:
    package_dir = tmp_path / PKG_A
    shutil.copytree(DATA / PKG_A, package_dir, ignore=shutil.ignore_patterns("quotes"))
    order: list[StageName] = []
    inputs = PackageInputs.from_directory(package_dir, knowledge_base_dir=DATA)
    with pytest.raises(PipelineInputError, match="vendor quotes"):
        _run(inputs=inputs, observer=order.append)
    assert order == []


# ---------------------------------------------------------------------------
# Audit trail and stdout hygiene
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("package_id", PACKAGES)
def test_one_gate_decision_per_run_in_audit_trail(
    runs: dict[str, Observed], package_id: str
) -> None:
    observed = runs[package_id]
    entries = observed.trail.entries()
    assert len(entries) == 1
    assert entries[0].kind is AuditEntryKind.GATE_DECISION
    assert entries[0].entry_id == observed.run.gate.audit_entry_id
    assert observed.trail.verify_chain() is True


def test_pipeline_writes_nothing_to_stdout(capfd: pytest.CaptureFixture[str]) -> None:
    _run(PKG_B)
    assert capfd.readouterr().out == ""
