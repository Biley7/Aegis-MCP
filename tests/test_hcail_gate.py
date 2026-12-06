"""Tests for the H-CAIL Risk and Authority Gate (task 17.2; Requirements 14.1-14.10).

Synthetic cases are built from small hand-constructed Spec 1 reports and cover every
branch of the DATASET_CONTRACT §J10 rule. The real-data parity test runs the four
specialists in deterministic mode on the committed packages and compares the gate with
``y_gold.json`` ``hcail``.
"""

from __future__ import annotations

import ast
import asyncio
import json
import pathlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, get_args

import pytest
from pydantic import ValidationError

import aegis_procure.services.hcail_gate as hg
from aegis_procure.config import AegisSettings, ModelRouter
from aegis_procure.contracts import (
    AuditValidationReport,
    BidLevelingReport,
    ClauseAuditResult,
    CnpClarificationTrace,
    ComplianceReport,
    LeadTimeForecast,
    PrequalificationReport,
    ProvenanceCitation,
    QuoteLineItem,
    ScheduleRiskReport,
    VendorLeveledBid,
    VendorPrequalScorecard,
    Verdict,
)
from aegis_procure.services.hcail_gate import (
    ESCALATE_MANUAL_CHECK,
    GATE_ACTOR_ID,
    HOLD_FOR_CLARIFICATION,
    NOT_AN_AWARD_NOTICE,
    RECOMMEND_AWARD,
    AuditEntryKind,
    AuditTrailIntegrityError,
    AuthorizationError,
    AuthorizationState,
    GateContext,
    GateDecisionValue,
    GateInputError,
    GateOutcome,
    HcailAuditTrail,
    evaluate_gate,
    record_final_authorization,
    record_human_approval,
)
from aegis_procure.specialists.bid_leveling_agent import BidLevelingAgentInput, run_bid_leveling
from aegis_procure.specialists.compliance_agent import ComplianceAgentInput, run_compliance_audit
from aegis_procure.specialists.llm_adapter import InferenceBackend
from aegis_procure.specialists.package_evidence import discover_package
from aegis_procure.specialists.prequal_agent import PrequalAgentInput, run_prequalification
from aegis_procure.specialists.risk_equivalents_agent import (
    RiskAgentInput,
    run_schedule_and_equivalents,
)

DATA = Path(__file__).resolve().parents[1] / "data"
GATE_FILE = Path(hg.__file__)
NOW = datetime(2026, 4, 1, 12, 0, tzinfo=UTC)
LATER = NOW + timedelta(hours=2)
PKG = "package_synthetic"
LD_NODE = "M-1"
DECISIONS = frozenset(get_args(GateDecisionValue))


def _now() -> datetime:
    return NOW


def _later() -> datetime:
    return LATER


# ---------------------------------------------------------------------------
# Spec 1 report builders (valid ProvenanceCitations throughout)
# ---------------------------------------------------------------------------


def _cite(doc_id: str, quote: str, *, row_idx: int | None = None) -> ProvenanceCitation:
    return ProvenanceCitation(
        source_type="pdf_table" if row_idx is not None else "pdf_text",
        doc_id=doc_id,
        page_no=1,
        row_idx=row_idx,
        bbox=(10.0, 20.0, 200.0, 32.0),
        quote=quote,
    )


@dataclass(frozen=True)
class V:
    """One synthetic vendor. Defaults describe a clean, eligible vendor."""

    vendor_id: str
    cost: float = 1_000_000.0
    clauses: tuple[tuple[str, Verdict], ...] = (("CL-1", Verdict.PASS),)
    prequal: Verdict | None = Verdict.PASS  # None: no scorecard
    ld_usd: float = 0.0
    line_status: str = "PRICED"
    trace_reason: str | None = None  # CNP termination reason on line L-1
    in_bid_report: bool = True
    has_forecast: bool = True


def _clause(requirement_id: str, verdict: Verdict) -> ClauseAuditResult:
    unparsed = verdict in (Verdict.ALERT, Verdict.MANUAL_CHECK)
    return ClauseAuditResult(
        requirement_id=requirement_id,
        verdict=verdict,
        required_value=100.0,
        claimed_value=None if unparsed else (100.0 if verdict is Verdict.PASS else 65.0),
        unit_normalized=True,
        citations=[_cite("Spec_Synthetic", f"{requirement_id} SCCR >= 100 kA", row_idx=1)],
        rationale=f"synthetic {verdict}",
    )


def _bid(v: V) -> VendorLeveledBid:
    priced = v.line_status == "PRICED"
    line = QuoteLineItem(
        vendor_id=v.vendor_id,
        line_id="L-1",
        description="Switchboard section",
        raw_quantity=1.0,
        raw_unit="EA",
        unit_price=v.cost if priced else None,
        extended_amount=v.cost if priced else None,
        price_status=v.line_status,
        citation=_cite(f"{v.vendor_id}_quote", "L-1 Switchboard section", row_idx=1),
    )
    traces = []
    if v.trace_reason is not None:
        traces.append(
            CnpClarificationTrace(
                line_id="L-1",
                vendor_id=v.vendor_id,
                terminated=True,
                termination_reason=v.trace_reason,
            )
        )
    return VendorLeveledBid(
        vendor_id=v.vendor_id,
        line_items=[line],
        clarification_traces=traces,
        base_quoted_total_usd=v.cost,
        plug_cost_total_usd=0.0,
        revision_adjustment_total_usd=0.0,
        true_landed_cost_usd=v.cost,
    )


def _card(v: V) -> VendorPrequalScorecard:
    assert v.prequal is not None
    return VendorPrequalScorecard(
        vendor_id=v.vendor_id,
        license_valid=True,
        osha_evidence_present=True,
        emr=0.8,
        bonding_capacity_usd=5_000_000.0,
        bid_value_usd=v.cost,
        numeric_score=90.0,
        citations=[
            ProvenanceCitation(
                source_type="prequal_registry",
                doc_id="vendor_prequal_registry",
                section=v.vendor_id,
                quote=f"{v.vendor_id} license active",
            )
        ],
        verdict=v.prequal,
    )


def _forecast(v: V) -> LeadTimeForecast:
    slip = v.ld_usd / 75_000.0
    return LeadTimeForecast(
        node_id=f"{v.vendor_id}::{LD_NODE}",
        p50_weeks=40.0,
        p80_weeks=42.0 + slip / 7.0,
        p95_weeks=44.0 + slip / 7.0,
        slip_probability=0.5 if v.ld_usd > 0 else 0.0,
        expected_slip_days_p80=slip if v.ld_usd > 0 else -7.0,
        ld_exposure_usd=v.ld_usd,
        risk_drivers=["Vendor quoted lead time"],
    )


@dataclass(frozen=True)
class Reports:
    compliance: ComplianceReport
    bid_leveling: BidLevelingReport
    schedule_risk: ScheduleRiskReport
    prequalification: PrequalificationReport
    validation: AuditValidationReport

    def dumps(self) -> list[dict[str, Any]]:
        return [
            r.model_dump(mode="json")
            for r in (
                self.compliance,
                self.bid_leveling,
                self.schedule_risk,
                self.prequalification,
                self.validation,
            )
        ]


def _validation(is_valid: bool = True) -> AuditValidationReport:
    return AuditValidationReport(
        report_id=f"{PKG}::validation",
        checks_performed=["cross_report_consistency"],
        inconsistencies_found=[] if is_valid else ["bid total mismatch for V-A"],
        is_valid=is_valid,
        generated_at=NOW,
    )


def _reports(
    vendors: tuple[V, ...],
    *,
    bim: tuple[tuple[str, Verdict], ...] = (),
    valid: bool = True,
) -> Reports:
    results = [_clause(f"{v.vendor_id}::{cid}", vd) for v in vendors for cid, vd in v.clauses]
    results += [_clause(rid, vd) for rid, vd in bim]
    return Reports(
        compliance=ComplianceReport(
            report_id=f"{PKG}::compliance", package_id=PKG, results=results, generated_at=NOW
        ),
        bid_leveling=BidLevelingReport(
            report_id=f"{PKG}::bid_leveling",
            package_id=PKG,
            vendor_bids=[_bid(v) for v in vendors if v.in_bid_report],
            generated_at=NOW,
        ),
        schedule_risk=ScheduleRiskReport(
            report_id=f"{PKG}::schedule_risk",
            package_id=PKG,
            forecasts=[_forecast(v) for v in vendors if v.has_forecast],
            generated_at=NOW,
        ),
        prequalification=PrequalificationReport(
            report_id=f"{PKG}::prequal",
            package_id=PKG,
            scorecards=[_card(v) for v in vendors if v.prequal is not None],
            generated_at=NOW,
        ),
        validation=_validation(valid),
    )


def _context(vendors: tuple[V, ...], **overrides: Any) -> GateContext:
    kwargs: dict[str, Any] = {
        "vendor_ids": tuple(v.vendor_id for v in vendors),
        "ld_milestone_node_id": LD_NODE,
        "vendor_citations": {
            v.vendor_id: (
                _cite(f"{v.vendor_id}_quote", "Lead Time: 36-44 weeks ARO (most likely 40)"),
            )
            for v in vendors
        },
    }
    kwargs.update(overrides)
    return GateContext(**kwargs)


def _gate(
    reports: Reports,
    context: GateContext,
    *,
    trail: HcailAuditTrail | None = None,
    now: Any = _now,
) -> GateOutcome:
    return evaluate_gate(
        reports.compliance,
        reports.bid_leveling,
        reports.schedule_risk,
        reports.prequalification,
        reports.validation,
        context=context,
        now=now,
        audit_trail=trail,
    )


# ---------------------------------------------------------------------------
# Table-driven branch coverage (Req 14.1-14.5)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Case:
    id: str
    vendors: tuple[V, ...]
    package: str
    per_vendor: Mapping[str, str]
    recommended: str | None = None
    bim: tuple[tuple[str, Verdict], ...] = ()
    valid: bool = True
    ctx: Mapping[str, Any] = field(default_factory=dict)
    vendor_reason: str | None = None  # expected in the first vendor's reasons
    package_finding: str | None = None  # expected prefix of a package finding


A, B = "V-A", "V-B"
GUID = "2O2Fr$t4X7Zf8NOew3FLOH"

CASES = [
    # (a) clean single vendor
    Case("a_clean", (V(A),), RECOMMEND_AWARD, {A: RECOMMEND_AWARD}, recommended=A),
    # (b) vendor FAIL -> HOLD
    Case(
        "b_compliance_fail",
        (V(A, clauses=(("CL-1", Verdict.FAIL),)),),
        HOLD_FOR_CLARIFICATION,
        {A: HOLD_FOR_CLARIFICATION},
        vendor_reason="COMPLIANCE_FAIL:CL-1",
    ),
    Case(
        "b_prequal_fail",
        (V(A, prequal=Verdict.FAIL),),
        HOLD_FOR_CLARIFICATION,
        {A: HOLD_FOR_CLARIFICATION},
        vendor_reason="PREQUAL_FAIL",
    ),
    # (c) LD exposure > 0 -> HOLD
    Case(
        "c_ld_exposure",
        (V(A, ld_usd=150_000.0),),
        HOLD_FOR_CLARIFICATION,
        {A: HOLD_FOR_CLARIFICATION},
        vendor_reason="LD_EXPOSURE",
    ),
    # (d) missing / ambiguous vendor evidence -> ESCALATE
    Case(
        "d_compliance_alert",
        (V(A, clauses=(("CL-1", Verdict.ALERT),)),),
        ESCALATE_MANUAL_CHECK,
        {A: ESCALATE_MANUAL_CHECK},
        vendor_reason="COMPLIANCE_ALERT:CL-1",
    ),
    Case(
        "d_compliance_manual_check",
        (V(A, clauses=(("CL-1", Verdict.MANUAL_CHECK),)),),
        ESCALATE_MANUAL_CHECK,
        {A: ESCALATE_MANUAL_CHECK},
        vendor_reason="COMPLIANCE_MANUAL_CHECK:CL-1",
    ),
    Case(
        "d_prequal_alert",
        (V(A, prequal=Verdict.ALERT),),
        ESCALATE_MANUAL_CHECK,
        {A: ESCALATE_MANUAL_CHECK},
        vendor_reason="PREQUAL_ALERT",
    ),
    Case(
        "d_prequal_manual_check",
        (V(A, prequal=Verdict.MANUAL_CHECK),),
        ESCALATE_MANUAL_CHECK,
        {A: ESCALATE_MANUAL_CHECK},
        vendor_reason="PREQUAL_MANUAL_CHECK",
    ),
    Case(
        "d_unresolved_line_from_context",
        (V(A),),
        ESCALATE_MANUAL_CHECK,
        {A: ESCALATE_MANUAL_CHECK},
        ctx={"unresolved_bid_lines": {A: ("L-1",)}},
        vendor_reason="UNRESOLVED_BID_LINE:L-1",
    ),
    Case(
        "d_unplugged_blank_line",
        (V(A, line_status="BLANK_MISSING"),),
        ESCALATE_MANUAL_CHECK,
        {A: ESCALATE_MANUAL_CHECK},
        vendor_reason="UNRESOLVED_BID_LINE:L-1",
    ),
    Case(
        "d_cnp_round_limit_reached",
        (V(A, trace_reason="ROUND_LIMIT_REACHED"),),
        ESCALATE_MANUAL_CHECK,
        {A: ESCALATE_MANUAL_CHECK},
        vendor_reason="UNRESOLVED_BID_LINE:L-1",
    ),
    Case(
        "d_unscored_prequal",
        (V(A, prequal=None),),
        ESCALATE_MANUAL_CHECK,
        {A: ESCALATE_MANUAL_CHECK},
        ctx={"unscored_prequal_vendor_ids": (A,)},
        vendor_reason="PREQUAL_UNSCORED",
    ),
    Case(
        "d_excluded_bid",
        (V(A, in_bid_report=False),),
        ESCALATE_MANUAL_CHECK,
        {A: ESCALATE_MANUAL_CHECK},
        ctx={"excluded_bid_vendor_ids": (A,)},
        vendor_reason="BID_EXCLUDED",
    ),
    Case(
        "d_unresolved_schedule",
        (V(A, has_forecast=False),),
        ESCALATE_MANUAL_CHECK,
        {A: ESCALATE_MANUAL_CHECK},
        ctx={"unresolved_schedule_vendor_ids": (A,)},
        vendor_reason="SCHEDULE_UNRESOLVED",
    ),
    # (e) BIM-element ALERT / MANUAL_CHECK -> package ESCALATE despite an eligible vendor
    Case(
        "e_bim_alert",
        (V(A),),
        ESCALATE_MANUAL_CHECK,
        {A: RECOMMEND_AWARD},
        bim=((f"{GUID}::CL-9", Verdict.ALERT),),
        package_finding=f"BIM_ALERT:{GUID}::CL-9",
    ),
    Case(
        "e_bim_manual_check",
        (V(A),),
        ESCALATE_MANUAL_CHECK,
        {A: RECOMMEND_AWARD},
        bim=((f"{GUID}::CL-9", Verdict.MANUAL_CHECK),),
        package_finding=f"BIM_MANUAL_CHECK:{GUID}::CL-9",
    ),
    # (f) invalid validation report -> ESCALATE
    Case(
        "f_validation_invalid",
        (V(A),),
        ESCALATE_MANUAL_CHECK,
        {A: RECOMMEND_AWARD},
        valid=False,
        package_finding="VALIDATION_INVALID:",
    ),
    # (g) stage execution failure -> ESCALATE
    Case(
        "g_stage_failure",
        (V(A),),
        ESCALATE_MANUAL_CHECK,
        {A: RECOMMEND_AWARD},
        ctx={"stage_failures": ("bid_leveling: quote parse error",)},
        package_finding="STAGE_FAILURE:bid_leveling",
    ),
    # (h) all vendors HOLD -> package HOLD
    Case(
        "h_all_hold",
        (V(A, clauses=(("CL-1", Verdict.FAIL),)), V(B, ld_usd=75_000.0)),
        HOLD_FOR_CLARIFICATION,
        {A: HOLD_FOR_CLARIFICATION, B: HOLD_FOR_CLARIFICATION},
    ),
    Case(
        "h_hold_and_escalate_no_eligible",
        (V(A, prequal=Verdict.FAIL), V(B, prequal=Verdict.ALERT)),
        HOLD_FOR_CLARIFICATION,
        {A: HOLD_FOR_CLARIFICATION, B: ESCALATE_MANUAL_CHECK},
    ),
    Case(
        "all_escalate",
        (V(A, prequal=Verdict.ALERT), V(B, clauses=(("CL-1", Verdict.MANUAL_CHECK),))),
        ESCALATE_MANUAL_CHECK,
        {A: ESCALATE_MANUAL_CHECK, B: ESCALATE_MANUAL_CHECK},
    ),
]


def _assert_machine_recommendation(outcome: GateOutcome) -> None:
    decision = outcome.decision
    assert decision.requires_human_approval is True
    assert decision.decision in DECISIONS
    assert outcome.authorization_state is AuthorizationState.MACHINE_RECOMMENDATION
    assert outcome.authorization_entry_ids == ()
    assert NOT_AN_AWARD_NOTICE in decision.rationale
    assert "not an award" in decision.rationale
    assert decision.decided_at == NOW
    assert decision.decided_at.utcoffset() == timedelta(0)
    assert all(a.decision in DECISIONS for a in outcome.per_vendor.values())


@pytest.mark.parametrize("case", CASES, ids=[c.id for c in CASES])
def test_gate_branch(case: Case) -> None:
    reports = _reports(case.vendors, bim=case.bim, valid=case.valid)
    outcome = _gate(reports, _context(case.vendors, **case.ctx))

    _assert_machine_recommendation(outcome)
    assert outcome.decision.decision == case.package
    assert {v: a.decision for v, a in outcome.per_vendor.items()} == dict(case.per_vendor)
    assert outcome.recommended_vendor_id == case.recommended
    if case.package != RECOMMEND_AWARD:
        assert outcome.recommended_vendor_id is None
        assert outcome.decision.triggering_verdicts  # never an empty justification
    if case.vendor_reason is not None:
        assert case.vendor_reason in outcome.per_vendor[case.vendors[0].vendor_id].reasons
    if case.package_finding is not None:
        assert any(f.startswith(case.package_finding) for f in outcome.package_findings)
    else:
        assert outcome.package_findings == ()
    # Invariant 8: every per-vendor assessment and the outcome carry real provenance.
    assert outcome.provenance
    assert all(a.citations for a in outcome.per_vendor.values())


def test_critical_failure_never_recommended() -> None:
    """Req 14.2: a vendor with a compliance FAIL is never the recommendation."""
    vendors = (V(A, clauses=(("CL-1", Verdict.FAIL),), cost=1.0), V(B, cost=2_000_000.0))
    outcome = _gate(_reports(vendors), _context(vendors))
    assert outcome.per_vendor[A].decision == HOLD_FOR_CLARIFICATION
    assert outcome.recommended_vendor_id == B


# ---------------------------------------------------------------------------
# Req 14.7: lowest cost alone never selects a vendor
# ---------------------------------------------------------------------------


def test_cheapest_failing_vendor_not_recommended() -> None:
    vendors = (
        V("V-CHEAP", cost=900_000.0, clauses=(("CL-1", Verdict.FAIL),)),
        V("V-MID", cost=1_100_000.0),
        V("V-HIGH", cost=1_200_000.0),
    )
    outcome = _gate(_reports(vendors), _context(vendors))
    assert outcome.decision.decision == RECOMMEND_AWARD
    assert outcome.recommended_vendor_id == "V-MID"
    assert outcome.per_vendor["V-CHEAP"].decision == HOLD_FOR_CLARIFICATION
    assert "lowest cost alone never selects a vendor" in outcome.decision.rationale
    _assert_machine_recommendation(outcome)


def test_cost_tie_breaks_on_smallest_vendor_id() -> None:
    vendors = (V("V-ZULU", cost=1_000_000.0), V("V-ALPHA", cost=1_000_000.0))
    outcome = _gate(_reports(vendors), _context(vendors))
    assert outcome.recommended_vendor_id == "V-ALPHA"


# ---------------------------------------------------------------------------
# Rule precedence (first match per vendor)
# ---------------------------------------------------------------------------


def test_escalation_takes_precedence_over_fail() -> None:
    v = V(A, clauses=(("CL-1", Verdict.FAIL), ("CL-2", Verdict.MANUAL_CHECK)))
    outcome = _gate(_reports((v,)), _context((v,)))
    assessment = outcome.per_vendor[A]
    assert assessment.decision == ESCALATE_MANUAL_CHECK
    assert assessment.reasons == ("COMPLIANCE_FAIL:CL-1", "COMPLIANCE_MANUAL_CHECK:CL-2")
    assert assessment.triggering_verdicts == (Verdict.MANUAL_CHECK,)
    assert assessment.triggering_requirement_ids == (f"{A}::CL-2",)


def test_fail_and_ld_exposure_hold_with_fail_verdicts() -> None:
    v = V(A, clauses=(("CL-1", Verdict.FAIL),), ld_usd=75_000.0)
    outcome = _gate(_reports((v,)), _context((v,)))
    assessment = outcome.per_vendor[A]
    assert assessment.decision == HOLD_FOR_CLARIFICATION
    assert assessment.reasons == ("COMPLIANCE_FAIL:CL-1", "LD_EXPOSURE")
    assert assessment.triggering_verdicts == (Verdict.FAIL,)


# ---------------------------------------------------------------------------
# Determinism and input immutability
# ---------------------------------------------------------------------------


def test_deterministic_and_inputs_unchanged() -> None:
    vendors = (V(A, ld_usd=75_000.0), V(B), V("V-C", prequal=Verdict.MANUAL_CHECK))
    reports = _reports(vendors, bim=((f"{GUID}::CL-9", Verdict.PASS),))
    before = reports.dumps()
    first = _gate(reports, _context(vendors))
    second = _gate(reports, _context(vendors))
    assert first == second
    assert first.decision.model_dump() == second.decision.model_dump()
    assert dict(first.per_vendor) == dict(second.per_vendor)
    assert first.audit_entry_id == second.audit_entry_id  # same chain position, same hash
    assert reports.dumps() == before
    with pytest.raises(ValidationError):
        reports.compliance.results = []  # type: ignore[misc]


def test_decided_at_normalized_to_utc_and_naive_rejected() -> None:
    vendors = (V(A),)
    ist = timezone(timedelta(hours=5, minutes=30))
    outcome = _gate(_reports(vendors), _context(vendors), now=lambda: NOW.astimezone(ist))
    assert outcome.decision.decided_at == NOW
    assert outcome.decision.decided_at.utcoffset() == timedelta(0)
    with pytest.raises(GateInputError):
        _gate(_reports(vendors), _context(vendors), now=lambda: datetime(2026, 4, 1, 12, 0))


# ---------------------------------------------------------------------------
# Append-only, hash-chained audit trail (Req 14.9)
# ---------------------------------------------------------------------------


def test_audit_trail_appends_every_decision_without_mutating_api() -> None:
    trail = HcailAuditTrail()
    vendors = (V(A), V(B, prequal=Verdict.FAIL))
    first = _gate(_reports(vendors), _context(vendors), trail=trail)
    second = _gate(_reports(vendors), _context(vendors), trail=trail)

    entries = trail.entries()
    assert isinstance(entries, tuple)
    assert len(trail) == 2
    assert [e.entry_id for e in entries] == [first.audit_entry_id, second.audit_entry_id]
    assert first.audit_entry_id != second.audit_entry_id
    assert entries[1].previous_hash == entries[0].entry_hash
    for e in entries:
        assert e.kind is AuditEntryKind.GATE_DECISION
        assert e.actor_type == "machine"
        assert e.actor_id == GATE_ACTOR_ID
        assert e.payload["decision"] == first.decision.model_dump(mode="json")
        assert e.payload["recommended_vendor_id"] == A
    assert first.audit_trail is trail
    assert trail.verify_chain() is True

    for name in ("update", "delete", "remove", "pop", "clear", "insert", "__setitem__"):
        assert not hasattr(trail, name), name
    # payload is a copy: altering it does not alter the stored record.
    copied = entries[0].payload
    copied["recommended_vendor_id"] = B
    assert trail.entries()[0].payload["recommended_vendor_id"] == A
    assert trail.verify_chain() is True


def _tamper_decision(line: str) -> str:
    record = json.loads(line)
    record["entry"]["payload"]["decision"]["decision"] = RECOMMEND_AWARD
    record["entry"]["payload"]["recommended_vendor_id"] = B
    return json.dumps(record)


def test_file_trail_append_only_and_tamper_evident(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "hcail_audit.jsonl"
    modes: list[str] = []
    real_open = pathlib.Path.open

    def spy_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if self == path:
            modes.append(mode)
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "open", spy_open)

    vendors = (V(A, prequal=Verdict.FAIL), V(B, ld_usd=75_000.0))
    _gate(_reports(vendors), _context(vendors), trail=HcailAuditTrail(path))
    lines_after_first = path.read_text(encoding="utf-8").splitlines()
    assert len(lines_after_first) == 1

    reopened = HcailAuditTrail(path)  # loads and verifies the existing chain
    assert len(reopened) == 1
    _gate(_reports(vendors), _context(vendors), trail=reopened)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert lines[0] == lines_after_first[0]  # existing line preserved
    assert reopened.verify_chain() is True
    assert HcailAuditTrail(path).verify_chain() is True
    assert {m for m in modes if m != "r"} == {"a"}  # never "w" / truncating

    # Edit one JSON line -> the chain no longer verifies on reload.
    path.write_text("\n".join([_tamper_decision(lines[0]), lines[1]]) + "\n", encoding="utf-8")
    with pytest.raises(AuditTrailIntegrityError):
        HcailAuditTrail(path)
    # Deleting a line breaks the chain too.
    path.write_text(lines[1] + "\n", encoding="utf-8")
    with pytest.raises(AuditTrailIntegrityError):
        HcailAuditTrail(path)


# ---------------------------------------------------------------------------
# Human authority (Req 14.6, 14.10)
# ---------------------------------------------------------------------------


def _recommendation() -> tuple[HcailAuditTrail, GateOutcome]:
    trail = HcailAuditTrail()
    vendors = (V(A), V(B, cost=900_000.0, clauses=(("CL-1", Verdict.FAIL),)))
    outcome = _gate(_reports(vendors), _context(vendors), trail=trail)
    assert outcome.decision.decision == RECOMMEND_AWARD
    assert outcome.recommended_vendor_id == A
    return trail, outcome


def test_final_authorization_requires_prior_human_approval() -> None:
    trail, outcome = _recommendation()
    with pytest.raises(AuthorizationError):
        record_final_authorization(trail, outcome, authorizer_id="cpo.jane", now=_later)
    assert len(trail) == 1


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_human_ids_rejected(blank: str) -> None:
    trail, outcome = _recommendation()
    with pytest.raises(GateInputError):
        record_human_approval(trail, outcome, approver_id=blank, approved=True, now=_later)
    approved = record_human_approval(
        trail, outcome, approver_id="pm.raj", approved=True, now=_later
    )
    with pytest.raises(GateInputError):
        record_final_authorization(trail, approved, authorizer_id=blank, now=_later)


def test_machine_actor_cannot_approve_or_authorize() -> None:
    trail, outcome = _recommendation()
    with pytest.raises(AuthorizationError):
        record_human_approval(trail, outcome, approver_id=GATE_ACTOR_ID, approved=True)
    approved = record_human_approval(trail, outcome, approver_id="pm.raj", approved=True)
    with pytest.raises(AuthorizationError):
        record_final_authorization(trail, approved, authorizer_id=GATE_ACTOR_ID)


def test_approval_then_authorization_yields_new_outcomes() -> None:
    trail, outcome = _recommendation()
    original = outcome.decision.model_dump()

    approved = record_human_approval(
        trail, outcome, approver_id="pm.raj", approved=True, note="checked", now=_later
    )
    assert approved is not outcome
    assert approved.authorization_state is AuthorizationState.HUMAN_APPROVED
    final = record_final_authorization(trail, approved, authorizer_id="cpo.jane", now=_later)
    assert final.authorization_state is AuthorizationState.FINAL_AUTHORIZED
    assert final.recommended_vendor_id == A
    assert len(final.authorization_entry_ids) == 2

    # The machine outcome is unchanged and still a recommendation only.
    assert outcome.authorization_state is AuthorizationState.MACHINE_RECOMMENDATION
    assert outcome.authorization_entry_ids == ()
    assert outcome.decision.model_dump() == original
    assert final.decision == outcome.decision
    assert final.decision.requires_human_approval is True

    kinds = [e.kind for e in trail.entries()]
    assert kinds == [
        AuditEntryKind.GATE_DECISION,
        AuditEntryKind.HUMAN_APPROVAL,
        AuditEntryKind.FINAL_AUTHORIZATION,
    ]
    human = trail.entries()[1:]
    assert [e.actor_id for e in human] == ["pm.raj", "cpo.jane"]
    assert all(e.actor_type == "human" for e in human)
    assert all(e.subject_entry_id == outcome.audit_entry_id for e in human)
    assert trail.verify_chain() is True

    with pytest.raises(AuthorizationError):  # no second authorization
        record_final_authorization(trail, approved, authorizer_id="cpo.jane", now=_later)
    with pytest.raises(AuthorizationError):  # one review per gate decision
        record_human_approval(trail, outcome, approver_id="pm.other", approved=True)


def test_rejection_blocks_authorization() -> None:
    trail, outcome = _recommendation()
    rejected = record_human_approval(
        trail, outcome, approver_id="pm.raj", approved=False, note="needs re-bid", now=_later
    )
    assert rejected.authorization_state is AuthorizationState.HUMAN_REJECTED
    for candidate in (outcome, rejected):
        with pytest.raises(AuthorizationError):
            record_final_authorization(trail, candidate, authorizer_id="cpo.jane", now=_later)
    assert [e.kind for e in trail.entries()][-1] is AuditEntryKind.HUMAN_REJECTION


@pytest.mark.parametrize(
    "vendors",
    [
        (V(A, clauses=(("CL-1", Verdict.FAIL),)),),
        (V(A, prequal=Verdict.ALERT),),
    ],
    ids=["hold", "escalate"],
)
def test_only_recommend_award_can_be_authorized(vendors: tuple[V, ...]) -> None:
    trail = HcailAuditTrail()
    outcome = _gate(_reports(vendors), _context(vendors), trail=trail)
    assert outcome.decision.decision != RECOMMEND_AWARD
    approved = record_human_approval(trail, outcome, approver_id="pm.raj", approved=True)
    with pytest.raises(AuthorizationError):
        record_final_authorization(trail, approved, authorizer_id="cpo.jane")


def test_outcome_from_another_trail_cannot_be_authorized() -> None:
    _, outcome = _recommendation()
    with pytest.raises(AuthorizationError):
        record_human_approval(HcailAuditTrail(), outcome, approver_id="pm.raj", approved=True)


# ---------------------------------------------------------------------------
# Real-data parity with y_gold hcail (deterministic specialists)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PackageRun:
    package_id: str
    outcome: GateOutcome
    gold: Mapping[str, Any]


def _run_package(package_id: str) -> PackageRun:
    settings = AegisSettings(_env_file=None, aegis_mode="airgapped", aegis_airgap_strict=True)
    router = ModelRouter(settings)
    backend = InferenceBackend.DETERMINISTIC_TEST
    manifest = discover_package(DATA / package_id, airgap_strict=True, package_id=package_id)
    common: dict[str, Any] = {
        "package_id": package_id,
        "settings": settings,
        "router": router,
        "manifest": manifest,
        "backend": backend,
    }
    compliance = asyncio.run(run_compliance_audit(ComplianceAgentInput(**common), now=lambda: NOW))
    bids = asyncio.run(run_bid_leveling(BidLevelingAgentInput(**common), now=lambda: NOW))
    risk = asyncio.run(
        run_schedule_and_equivalents(
            RiskAgentInput(
                **common,
                governing_requirements={
                    p: g.winning_requirement for p, g in compliance.governing.items()
                },
                untrusted_requirement_parameters=dict(compliance.untrusted_parameters),
            ),
            now=NOW,
        )
    )
    prequal = asyncio.run(
        run_prequalification(
            PrequalAgentInput(
                **common,
                bid_values_usd={
                    b.vendor_id: b.true_landed_cost_usd for b in bids.report.vendor_bids
                },
            ),
            now=NOW,
        )
    )
    context = GateContext(
        vendor_ids=tuple(q.vendor_id for q in manifest.vendor_quotes),
        ld_milestone_node_id=risk.schedule.ld_milestone_node_id,
        unresolved_bid_lines={
            lc.vendor_id: lc.unresolved_line_ids
            for lc in bids.landed_costs
            if lc.unresolved_line_ids
        },
        excluded_bid_vendor_ids=bids.excluded_vendor_ids,
        unscored_prequal_vendor_ids=tuple(v.vendor_id for v in prequal.unscored_vendors),
        unresolved_schedule_vendor_ids=tuple(u.vendor_id for u in risk.unresolved_vendors),
        vendor_citations={vr.vendor_id: (vr.lead_time.citation,) for vr in risk.vendor_risks},
    )
    validation = AuditValidationReport(
        report_id=f"{package_id}::validation",
        checks_performed=["cross_report_consistency"],
        is_valid=True,
        generated_at=NOW,
    )
    outcome = evaluate_gate(
        compliance.report,
        bids.report,
        risk.report,
        prequal.report,
        validation,
        context=context,
        now=_now,
    )
    gold = json.loads((DATA / package_id / "y_gold.json").read_text(encoding="utf-8"))["hcail"]
    return PackageRun(package_id, outcome, gold)


@pytest.fixture(scope="module")
def run_a() -> PackageRun:
    return _run_package("package_a_switchgear")


@pytest.fixture(scope="module")
def run_b() -> PackageRun:
    return _run_package("package_b_chiller_ood")


@pytest.mark.parametrize("run_name", ["run_a", "run_b"])
def test_real_data_parity_with_gold(run_name: str, request: pytest.FixtureRequest) -> None:
    run: PackageRun = request.getfixturevalue(run_name)
    outcome, gold = run.outcome, run.gold

    _assert_machine_recommendation(outcome)
    assert gold["expected_validation_is_valid"] is True
    assert gold["requires_human_approval"] is True
    assert {v: a.decision for v, a in outcome.per_vendor.items()} == gold["per_vendor"]
    assert {v: list(a.reasons) for v, a in outcome.per_vendor.items()} == gold["per_vendor_reasons"]
    assert outcome.decision.decision == gold["package_decision"]
    assert outcome.recommended_vendor_id == gold["recommended_vendor_id"]
    bim_findings = [f.split(":", 1)[1] for f in outcome.package_findings if f.startswith("BIM_")]
    assert bim_findings == gold["escalating_bim_findings"]
    assert all(a.citations for a in outcome.per_vendor.values())
    assert outcome.provenance


# ---------------------------------------------------------------------------
# Static: MAS layer separation and epistemic firewall (Req 14.10, invariant 7)
# ---------------------------------------------------------------------------

_FORBIDDEN_IMPORT_ROOTS = frozenset(
    {
        "httpx",
        "requests",
        "aiohttp",
        "urllib3",
        "ollama",
        "openai",
        "anthropic",
        "google",
        "litellm",
        "langchain",
    }
)


def test_gate_imports_no_specialist_http_or_llm_sdk() -> None:
    tree = ast.parse(GATE_FILE.read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    assert not any(m.startswith("aegis_procure.specialists") for m in modules), modules
    assert not any(m.split(".")[0] in _FORBIDDEN_IMPORT_ROOTS for m in modules), modules
    assert "urllib.request" not in modules
    assert {m for m in modules if m.startswith("aegis_procure")} == {"aegis_procure.contracts"}
