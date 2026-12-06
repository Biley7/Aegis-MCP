"""Validator Service tests (task 16.3, Requirement 13).

Runs the four specialists in deterministic mode on both committed packages,
then checks that genuine evidence validates cleanly and that each fabricated
or altered citation, injected one at a time, is flagged INVALID with a reason
naming the offending field, preserved verbatim, and downgraded to ``ALERT``
(compliance results and prequalification scorecards) without any finding
being deleted.
"""

from __future__ import annotations

import ast
import asyncio
import shutil
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, get_args

import pytest

import aegis_procure.services.validator_service as vs
from aegis_procure.config import AegisSettings, ModelRouter
from aegis_procure.contracts import (
    AuditValidationReport,
    BidLevelingReport,
    ClauseAuditResult,
    ComplianceReport,
    PrequalificationReport,
    ProvenanceCitation,
    ScheduleRiskReport,
    Verdict,
)
from aegis_procure.services.validator_service import (
    SOURCE_TYPE_DOC_KINDS,
    VALIDATOR_INVALID_CITATION_TRIGGER,
    CitationCheck,
    PackageEvidenceIndex,
    ValidationOutcome,
    apply_prequal_downgrades,
    apply_validation_downgrades,
    build_evidence_index,
    invalid_findings,
    validate_pipeline_evidence,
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
VALIDATOR_FILE = Path(vs.__file__)
NOW = datetime(2026, 4, 1, 12, 0, tzinfo=UTC)
PACKAGES = ("package_a_switchgear", "package_b_chiller_ood")
RUN_FIXTURES = ("run_a", "run_b")

FAKE_OEM_SKU = "FAKE-OEM-SKU-0000"
FAKE_IFC_GUID = "3ZZZZZZZZZZZZZZZZZZZZZ"  # 22 chars: well-formed, nonexistent
FAKE_CWICR_ID = "AEGIS-CWICR-DIV99-999"
FAKE_DOC_ID = "Spec_Div99_FAKE"
FAKE_PAGE_NO = 99


# ---------------------------------------------------------------------------
# Fixtures: deterministic specialist runs + evidence index from committed data/
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Reports:
    compliance: ComplianceReport
    bid_leveling: BidLevelingReport
    schedule_risk: ScheduleRiskReport
    prequalification: PrequalificationReport


@dataclass(frozen=True)
class PackageRun:
    package_id: str
    index: PackageEvidenceIndex
    reports: Reports
    outcome: ValidationOutcome


def _validate_reports(
    package_id: str, index: PackageEvidenceIndex, reports: Reports
) -> ValidationOutcome:
    return validate_pipeline_evidence(
        package_id,
        index,
        compliance=reports.compliance,
        bid_leveling=reports.bid_leveling,
        schedule_risk=reports.schedule_risk,
        prequalification=reports.prequalification,
        now=NOW,
    )


def _validate(run: PackageRun, reports: Reports) -> ValidationOutcome:
    return _validate_reports(run.package_id, run.index, reports)


def _run_package(package_id: str) -> PackageRun:
    settings = AegisSettings(_env_file=None, aegis_mode="airgapped", aegis_airgap_strict=True)
    manifest = discover_package(DATA / package_id, airgap_strict=True, package_id=package_id)
    common: dict[str, Any] = {
        "package_id": package_id,
        "settings": settings,
        "router": ModelRouter(settings),
        "manifest": manifest,
        "backend": InferenceBackend.DETERMINISTIC_TEST,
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
    reports = Reports(compliance.report, bids.report, risk.report, prequal.report)
    index = build_evidence_index(DATA / package_id, airgap_strict=True)
    return PackageRun(package_id, index, reports, _validate_reports(package_id, index, reports))


@pytest.fixture(scope="module")
def run_a() -> PackageRun:
    return _run_package("package_a_switchgear")


@pytest.fixture(scope="module")
def run_b() -> PackageRun:
    return _run_package("package_b_chiller_ood")


# ---------------------------------------------------------------------------
# Injection helpers (contracts are frozen: rebuild via model_copy)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Injection:
    reports: Reports
    finding_ref: str
    citation: ProvenanceCitation
    compliance_index: int | None = None
    prequal_index: int | None = None


def _recite(citation: ProvenanceCitation, **changes: Any) -> ProvenanceCitation:
    """A re-validated (syntactically valid) copy of ``citation`` with ``changes``."""
    return ProvenanceCitation.model_validate({**citation.model_dump(), **changes})


def _inject_clause(run: PackageRun, r_idx: int, c_idx: int, **changes: Any) -> Injection:
    comp = run.reports.compliance
    result = comp.results[r_idx]
    citation = _recite(result.citations[c_idx], **changes)
    citations = list(result.citations)
    citations[c_idx] = citation
    results = list(comp.results)
    results[r_idx] = result.model_copy(update={"citations": citations})
    reports = replace(run.reports, compliance=comp.model_copy(update={"results": results}))
    return Injection(
        reports, f"compliance:{result.requirement_id}", citation, compliance_index=r_idx
    )


def _inject_line(run: PackageRun, b_idx: int, l_idx: int, **changes: Any) -> Injection:
    report = run.reports.bid_leveling
    bid = report.vendor_bids[b_idx]
    item = bid.line_items[l_idx]
    citation = _recite(item.citation, **changes)
    items = list(bid.line_items)
    items[l_idx] = item.model_copy(update={"citation": citation})
    bids = list(report.vendor_bids)
    bids[b_idx] = bid.model_copy(update={"line_items": items})
    reports = replace(run.reports, bid_leveling=report.model_copy(update={"vendor_bids": bids}))
    return Injection(reports, f"bid:{bid.vendor_id}:{item.line_id}", citation)


def _inject_plug(
    run: PackageRun, b_idx: int, p_idx: int, plug_changes: dict[str, Any], **changes: Any
) -> Injection:
    report = run.reports.bid_leveling
    bid = report.vendor_bids[b_idx]
    plug = bid.plug_adjustments[p_idx]
    citation = _recite(plug.citation, **changes)
    plugs = list(bid.plug_adjustments)
    plugs[p_idx] = plug.model_copy(update={**plug_changes, "citation": citation})
    bids = list(report.vendor_bids)
    bids[b_idx] = bid.model_copy(update={"plug_adjustments": plugs})
    reports = replace(run.reports, bid_leveling=report.model_copy(update={"vendor_bids": bids}))
    return Injection(reports, f"plug:{bid.vendor_id}:{plug.line_id}", citation)


def _inject_equivalent(
    run: PackageRun, e_idx: int, match_changes: dict[str, Any], **changes: Any
) -> Injection:
    report = run.reports.schedule_risk
    match = report.equivalents[e_idx]
    citation = _recite(match.citation, **changes)
    new_match = match.model_copy(update={**match_changes, "citation": citation})
    matches = list(report.equivalents)
    matches[e_idx] = new_match
    reports = replace(run.reports, schedule_risk=report.model_copy(update={"equivalents": matches}))
    ref = f"equivalent:{new_match.original_requirement_id}:{new_match.candidate_oem_sku}"
    return Injection(reports, ref, citation)


def _inject_prequal(run: PackageRun, s_idx: int, c_idx: int, **changes: Any) -> Injection:
    report = run.reports.prequalification
    card = report.scorecards[s_idx]
    citation = _recite(card.citations[c_idx], **changes)
    citations = list(card.citations)
    citations[c_idx] = citation
    cards = list(report.scorecards)
    cards[s_idx] = card.model_copy(update={"citations": citations})
    reports = replace(run.reports, prequalification=report.model_copy(update={"scorecards": cards}))
    return Injection(reports, f"prequal:{card.vendor_id}", citation, prequal_index=s_idx)


# -- locating genuine findings to tamper with (search, not hard-coded indices) --


def _pass_clause_citation(
    run: PackageRun, pred: Callable[[ProvenanceCitation], bool]
) -> tuple[int, int]:
    for i, result in enumerate(run.reports.compliance.results):
        if result.verdict != Verdict.PASS:
            continue
        for j, cit in enumerate(result.citations):
            if pred(cit):
                return i, j
    raise AssertionError(f"{run.package_id}: no PASS clause with a matching citation")


def _is_pdf(cit: ProvenanceCitation) -> bool:
    return cit.source_type in ("pdf_text", "pdf_table") and cit.page_no is not None


def _is_bim(cit: ProvenanceCitation) -> bool:
    return cit.source_type == "ifc_bim" and cit.section is not None


def _first_plug(run: PackageRun) -> tuple[int, int]:
    for b, bid in enumerate(run.reports.bid_leveling.vendor_bids):
        for p, plug in enumerate(bid.plug_adjustments):
            if plug.cwicr_id is not None:
                return b, p
    raise AssertionError(f"{run.package_id}: no CWICR-backed plug")


def _first_table_line(run: PackageRun) -> tuple[int, int]:
    for b, bid in enumerate(run.reports.bid_leveling.vendor_bids):
        for i, item in enumerate(bid.line_items):
            if item.citation.source_type == "pdf_table" and item.citation.bbox is not None:
                return b, i
    raise AssertionError(f"{run.package_id}: no pdf_table bid line with a bbox")


def _pass_scorecard(run: PackageRun) -> int:
    for s, card in enumerate(run.reports.prequalification.scorecards):
        if card.verdict == Verdict.PASS and card.citations:
            return s
    raise AssertionError(f"{run.package_id}: no PASS scorecard")


# ---------------------------------------------------------------------------
# Shared assertions
# ---------------------------------------------------------------------------


def _counts(r: Reports) -> tuple[int, ...]:
    bids = r.bid_leveling.vendor_bids
    return (
        len(r.compliance.results),
        sum(len(res.citations) for res in r.compliance.results),
        len(bids),
        sum(len(b.line_items) for b in bids),
        sum(len(b.plug_adjustments) for b in bids),
        sum(len(b.clarification_traces) for b in bids),
        len(r.schedule_risk.equivalents),
        len(r.prequalification.scorecards),
        sum(len(c.citations) for c in r.prequalification.scorecards),
    )


def _assert_flagged(
    run: PackageRun, inj: Injection, fields: tuple[str, ...], needle: str
) -> ValidationOutcome:
    """The injected citation, and only it, is INVALID; nothing is deleted or rewritten."""
    assert _counts(inj.reports) == _counts(run.reports)
    outcome = _validate(run, inj.reports)

    assert isinstance(outcome.report, AuditValidationReport)
    assert outcome.report.is_valid is False
    assert set(invalid_findings(outcome)) == {inj.finding_ref}
    assert len(outcome.citation_results) == len(run.outcome.citation_results)

    (check,) = outcome.invalid_results
    assert isinstance(check, CitationCheck)
    assert check.finding_ref == inj.finding_ref
    assert check.status == "INVALID"
    # Req 13.8: the original claim is carried verbatim, not repaired.
    assert check.citation == inj.citation
    assert isinstance(check.citation, ProvenanceCitation)
    assert check.citation.model_dump() == inj.citation.model_dump()
    # Req 13.9: one "<field>: <reason>" per failed check.
    for name in fields:
        assert any(r.startswith(f"{name}: ") and needle in r for r in check.reasons), (
            name,
            check.reasons,
        )
    assert outcome.report.inconsistencies_found
    assert all(
        line.startswith(f"{inj.finding_ref} ") for line in outcome.report.inconsistencies_found
    )

    _assert_compliance_downgrade(inj, outcome)
    _assert_prequal_downgrade(inj, outcome)
    return outcome


def _assert_compliance_downgrade(inj: Injection, outcome: ValidationOutcome) -> None:
    before = inj.reports.compliance
    after = apply_validation_downgrades(before, outcome)
    assert len(after.results) == len(before.results)  # Req 13.10: never deleted
    for k, (old, new) in enumerate(zip(before.results, after.results, strict=True)):
        if k != inj.compliance_index:
            assert new == old
            continue
        assert new.verdict == Verdict.ALERT
        assert old.verdict != Verdict.ALERT
        assert new.citations == old.citations
        assert inj.citation in new.citations
        assert new.requirement_id == old.requirement_id
        assert new.required_value == old.required_value
        assert new.claimed_value == old.claimed_value
        assert "Validator:" in new.rationale


def _assert_prequal_downgrade(inj: Injection, outcome: ValidationOutcome) -> None:
    before = inj.reports.prequalification
    after = apply_prequal_downgrades(before, outcome)
    assert len(after.scorecards) == len(before.scorecards)
    for k, (old, new) in enumerate(zip(before.scorecards, after.scorecards, strict=True)):
        if k != inj.prequal_index:
            assert new == old
            continue
        assert new.verdict == Verdict.ALERT
        assert new.citations == old.citations
        assert new.numeric_score == old.numeric_score
        assert new.risk_triggers == [*old.risk_triggers, VALIDATOR_INVALID_CITATION_TRIGGER]


# ---------------------------------------------------------------------------
# Genuine evidence
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("run_name", RUN_FIXTURES)
def test_genuine_evidence_is_valid(run_name: str, request: pytest.FixtureRequest) -> None:
    run: PackageRun = request.getfixturevalue(run_name)
    report = run.outcome.report

    assert run.index.load_errors == ()
    assert isinstance(report, AuditValidationReport)  # Req 13.11
    assert report.generated_at == NOW
    assert report.is_valid is True
    assert report.inconsistencies_found == []
    assert run.outcome.citation_results
    assert all(c.is_valid and c.reasons == () for c in run.outcome.citation_results)
    assert invalid_findings(run.outcome) == {}

    counts = dict(entry.split(":", 1) for entry in report.checks_performed)
    for name in ("doc_id", "pdf_page_bounds", "ifc_guid", "cwicr_id", "oem_sku", "prequal_section"):
        assert int(counts.get(name, "0")) > 0, (name, report.checks_performed)
    assert run.reports.schedule_risk.equivalents  # both packages carry OEM matches

    # Genuine outcome leaves every verdict as is.
    assert (
        apply_validation_downgrades(run.reports.compliance, run.outcome) == run.reports.compliance
    )
    assert (
        apply_prequal_downgrades(run.reports.prequalification, run.outcome)
        == run.reports.prequalification
    )


def test_validation_is_deterministic(run_a: PackageRun) -> None:
    again = _validate(run_a, run_a.reports)
    assert again.report == run_a.outcome.report
    assert again.citation_results == run_a.outcome.citation_results


# ---------------------------------------------------------------------------
# The five mandatory negatives (Req 13.2-13.7, 13.10)
# ---------------------------------------------------------------------------


def _fake_oem_sku(run: PackageRun) -> Injection:
    return _inject_equivalent(run, 0, {"candidate_oem_sku": FAKE_OEM_SKU}, oem_sku=FAKE_OEM_SKU)


def _fake_ifc_guid(run: PackageRun) -> Injection:
    r, c = _pass_clause_citation(run, _is_bim)
    return _inject_clause(run, r, c, ifc_guid=FAKE_IFC_GUID)


def _fake_cwicr_id(run: PackageRun) -> Injection:
    b, p = _first_plug(run)
    return _inject_plug(run, b, p, {"cwicr_id": FAKE_CWICR_ID}, cwicr_id=FAKE_CWICR_ID)


def _invalid_page(run: PackageRun) -> Injection:
    r, c = _pass_clause_citation(run, _is_pdf)
    return _inject_clause(run, r, c, page_no=FAKE_PAGE_NO)


def _unknown_doc(run: PackageRun) -> Injection:
    r, c = _pass_clause_citation(run, _is_pdf)
    return _inject_clause(run, r, c, doc_id=FAKE_DOC_ID)


@pytest.mark.parametrize("run_name", RUN_FIXTURES)
def test_fake_oem_sku_rejected(run_name: str, request: pytest.FixtureRequest) -> None:
    """Req 13.6/13.7: an OEM match naming a SKU absent from the catalog."""
    run: PackageRun = request.getfixturevalue(run_name)
    inj = _fake_oem_sku(run)
    outcome = _assert_flagged(run, inj, ("oem_sku", "candidate_oem_sku"), FAKE_OEM_SKU)
    assert inj.finding_ref in invalid_findings(outcome)
    assert "not in OEM catalog" in " ".join(invalid_findings(outcome)[inj.finding_ref])


@pytest.mark.parametrize("run_name", RUN_FIXTURES)
def test_fake_ifc_guid_rejected_and_alerted(run_name: str, request: pytest.FixtureRequest) -> None:
    """Req 13.4/13.7/13.10: a compliance BIM citation to a GUID in no IFC model."""
    run: PackageRun = request.getfixturevalue(run_name)
    inj = _fake_ifc_guid(run)
    assert inj.compliance_index is not None
    _assert_flagged(run, inj, ("ifc_guid",), f"unknown ifc_guid {FAKE_IFC_GUID!r}")


@pytest.mark.parametrize("run_name", RUN_FIXTURES)
def test_fake_cwicr_id_rejected(run_name: str, request: pytest.FixtureRequest) -> None:
    """Req 13.5/13.7: a plug cost backed by a CWICR id absent from the database."""
    run: PackageRun = request.getfixturevalue(run_name)
    inj = _fake_cwicr_id(run)
    outcome = _assert_flagged(run, inj, ("cwicr_id", "plug.cwicr_id"), FAKE_CWICR_ID)
    assert inj.finding_ref in invalid_findings(outcome)


@pytest.mark.parametrize("run_name", RUN_FIXTURES)
def test_invalid_page_number_rejected_and_alerted(
    run_name: str, request: pytest.FixtureRequest
) -> None:
    """Req 13.3/13.7/13.10: a compliance PDF citation past the document's last page."""
    run: PackageRun = request.getfixturevalue(run_name)
    inj = _invalid_page(run)
    outcome = _assert_flagged(run, inj, ("page_no",), f"page {FAKE_PAGE_NO} outside 1..")
    (check,) = outcome.invalid_results
    assert "pdf_page_bounds" in check.checks


@pytest.mark.parametrize("run_name", RUN_FIXTURES)
def test_unknown_doc_id_rejected_and_alerted(run_name: str, request: pytest.FixtureRequest) -> None:
    """Req 13.2/13.7/13.10: a compliance citation to a document not in the package."""
    run: PackageRun = request.getfixturevalue(run_name)
    inj = _unknown_doc(run)
    assert not run.index.has_doc(FAKE_DOC_ID)
    _assert_flagged(run, inj, ("doc_id",), f"unknown doc_id {FAKE_DOC_ID!r}")


# ---------------------------------------------------------------------------
# Additional grounding negatives (well-formed but not what the evidence says)
# ---------------------------------------------------------------------------


def _altered_table_quote(run: PackageRun) -> Injection:
    b, i = _first_table_line(run)
    return _inject_line(run, b, i, quote="$999,999.00")


def _bbox_outside_page(run: PackageRun) -> Injection:
    b, i = _first_table_line(run)
    bbox = run.reports.bid_leveling.vendor_bids[b].line_items[i].citation.bbox
    assert bbox is not None
    x0, y0, _, y1 = bbox
    return _inject_line(run, b, i, bbox=(x0, y0, 5000.0, y1))


def _guid_from_other_revision(run: PackageRun) -> Injection:
    ifc_docs = set(run.index.ifc_elements)

    def only_here(cit: ProvenanceCitation) -> bool:
        return _is_bim(cit) and run.index.ifc_guid_anywhere(cit.ifc_guid or "") == (cit.doc_id,)

    r, c = _pass_clause_citation(run, only_here)
    cit = run.reports.compliance.results[r].citations[c]
    (other,) = sorted(ifc_docs - {cit.doc_id})
    return _inject_clause(run, r, c, doc_id=other)


def _oem_unverified_attribute(run: PackageRun) -> Injection:
    for e, match in enumerate(run.reports.schedule_risk.equivalents):
        family = run.index.oem(match.candidate_oem_sku)
        assert family is not None
        if family.unverified_attributes:
            attr = sorted(family.unverified_attributes)[0]
            return _inject_equivalent(run, e, {}, quote=f"{match.citation.quote} | {attr}=100")
    raise AssertionError("no OEM match whose family has unverified attributes")


def _prequal_quote_altered(run: PackageRun) -> Injection:
    s = _pass_scorecard(run)
    cit = run.reports.prequalification.scorecards[s].citations[0]
    return _inject_prequal(run, s, 0, quote=f"{cit.quote} (amended)")


def _source_type_doc_kind_mismatch(run: PackageRun) -> Injection:
    r, c = _pass_clause_citation(run, _is_bim)
    pdf_doc = next(d for d, kind in sorted(run.index.doc_kinds.items()) if kind == "pdf")
    return _inject_clause(run, r, c, doc_id=pdf_doc)


@dataclass(frozen=True)
class Case:
    id: str
    inject: Callable[[PackageRun], Injection]
    fields: tuple[str, ...]
    needle: str


GROUNDING_CASES = [
    Case("altered_table_quote", _altered_table_quote, ("quote",), "is not a cell of row"),
    Case("bbox_outside_page", _bbox_outside_page, ("bbox",), "outside page"),
    Case(
        "guid_only_in_other_revision", _guid_from_other_revision, ("ifc_guid",), "present only in"
    ),
    Case(
        "oem_unverified_attribute",
        _oem_unverified_attribute,
        ("quote",),
        "value asserted for unverified attribute",
    ),
    Case("prequal_quote_altered", _prequal_quote_altered, ("quote",), "differs from registry"),
    Case("source_type_doc_kind_mismatch", _source_type_doc_kind_mismatch, ("doc_id",), "not ifc"),
]


@pytest.mark.parametrize("case", GROUNDING_CASES, ids=[c.id for c in GROUNDING_CASES])
def test_grounding_negative(case: Case, run_a: PackageRun) -> None:
    _assert_flagged(run_a, case.inject(run_a), case.fields, case.needle)


def test_guid_from_other_revision_names_the_revision(run_a: PackageRun) -> None:
    inj = _guid_from_other_revision(run_a)
    (check,) = _validate(run_a, inj.reports).invalid_results
    holder = run_a.index.ifc_guid_anywhere(inj.citation.ifc_guid or "")
    assert holder and inj.citation.doc_id not in holder
    assert any(holder[0] in r for r in check.reasons), check.reasons


def test_source_type_doc_kinds_cover_every_citation_source_type() -> None:
    source_types = set(get_args(ProvenanceCitation.model_fields["source_type"].annotation))
    assert set(SOURCE_TYPE_DOC_KINDS) == source_types


# ---------------------------------------------------------------------------
# apply_prequal_downgrades
# ---------------------------------------------------------------------------


def test_prequal_downgrade_alerts_only_the_tampered_scorecard(run_a: PackageRun) -> None:
    inj = _prequal_quote_altered(run_a)
    outcome = _validate(run_a, inj.reports)
    before = inj.reports.prequalification
    after = apply_prequal_downgrades(before, outcome)

    assert inj.prequal_index is not None
    old, new = before.scorecards[inj.prequal_index], after.scorecards[inj.prequal_index]
    assert old.verdict == Verdict.PASS
    assert new.verdict == Verdict.ALERT
    assert new.numeric_score == old.numeric_score
    assert new.citations == old.citations
    assert new.risk_triggers == [*old.risk_triggers, VALIDATOR_INVALID_CITATION_TRIGGER]
    assert [c for k, c in enumerate(after.scorecards) if k != inj.prequal_index] == [
        c for k, c in enumerate(before.scorecards) if k != inj.prequal_index
    ]
    # Inputs are frozen and untouched; reapplying adds the trigger only once.
    assert before.scorecards[inj.prequal_index] == old
    again = apply_prequal_downgrades(after, outcome)
    assert again.scorecards[inj.prequal_index].risk_triggers == new.risk_triggers


def test_prequal_downgrade_rejects_mismatched_outcome(run_a: PackageRun, run_b: PackageRun) -> None:
    with pytest.raises(ValueError, match="validation outcome is for"):
        apply_prequal_downgrades(run_b.reports.prequalification, run_a.outcome)
    inj = _prequal_quote_altered(run_a)
    with pytest.raises(ValueError, match="does not match citations"):
        apply_prequal_downgrades(inj.reports.prequalification, run_a.outcome)


# ---------------------------------------------------------------------------
# No silent deletion across every injected case (Req 13.8, 13.10)
# ---------------------------------------------------------------------------

ALL_INJECTORS: list[Callable[[PackageRun], Injection]] = [
    _fake_oem_sku,
    _fake_ifc_guid,
    _fake_cwicr_id,
    _invalid_page,
    _unknown_doc,
    *(c.inject for c in GROUNDING_CASES),
]


def test_no_silent_deletion_across_all_injections(run_a: PackageRun) -> None:
    baseline = _counts(run_a.reports)
    for inject in ALL_INJECTORS:
        inj = inject(run_a)
        outcome = _validate(run_a, inj.reports)
        downgraded = replace(
            inj.reports,
            compliance=apply_validation_downgrades(inj.reports.compliance, outcome),
            prequalification=apply_prequal_downgrades(inj.reports.prequalification, outcome),
        )
        assert _counts(inj.reports) == baseline, inject.__name__
        assert _counts(downgraded) == baseline, inject.__name__
        assert len(outcome.citation_results) == len(run_a.outcome.citation_results)
        assert any(c.citation == inj.citation for c in outcome.invalid_results), inject.__name__


# ---------------------------------------------------------------------------
# build_evidence_index robustness
# ---------------------------------------------------------------------------


def test_corrupt_pdf_recorded_and_citations_to_it_invalid(
    tmp_path: Path, run_a: PackageRun
) -> None:
    pkg = tmp_path / "package_tmp"
    pkg.mkdir()
    (pkg / "Broken_Quote.pdf").write_bytes(b"%PDF-1.7\nthis is not a real pdf\n")
    shutil.copy(DATA / "package_a_switchgear" / "RFI_104_Addendum.pdf", pkg)
    kb = tmp_path / "kb"
    kb.mkdir()
    pkg_files_before = sorted(p.name for p in pkg.iterdir())

    index = build_evidence_index(pkg, knowledge_base_dir=kb, airgap_strict=True)

    fatal = {e.doc_id: e for e in index.load_errors if e.fatal}
    assert "Broken_Quote" in fatal
    assert index.is_unreadable("Broken_Quote")
    assert not index.has_doc("Broken_Quote")
    assert index.has_doc("RFI_104_Addendum")
    assert fatal["cwicr_rates"].reason == "artifact not found"
    # The index never writes: no sqlite file (or anything else) is created.
    assert list(kb.iterdir()) == []
    assert sorted(p.name for p in pkg.iterdir()) == pkg_files_before

    good = next(
        c
        for r in run_a.reports.compliance.results
        for c in r.citations
        if c.doc_id == "RFI_104_Addendum" and c.source_type == "pdf_table"
    )
    broken = ProvenanceCitation(
        source_type="pdf_table", doc_id="Broken_Quote", page_no=1, row_idx=1, quote="$1.00"
    )
    clause = ClauseAuditResult(
        requirement_id="CL-TMP",
        verdict=Verdict.PASS,
        required_value=1.0,
        claimed_value=1.0,
        unit_normalized=True,
        citations=[good, broken],
        rationale="synthetic",
    )
    pid = index.package_id
    compliance = ComplianceReport(
        report_id=f"{pid}::compliance", package_id=pid, results=[clause], generated_at=NOW
    )
    outcome = validate_pipeline_evidence(
        pid,
        index,
        compliance=compliance,
        bid_leveling=BidLevelingReport(report_id="b", package_id=pid, generated_at=NOW),
        schedule_risk=ScheduleRiskReport(report_id="s", package_id=pid, generated_at=NOW),
        prequalification=PrequalificationReport(report_id="p", package_id=pid, generated_at=NOW),
        now=NOW,
    )
    first, second = outcome.citation_results
    assert first.is_valid
    assert not second.is_valid
    assert second.citation == broken
    assert any(r.startswith("doc_id: ") and "could not be loaded" in r for r in second.reasons)
    assert outcome.report.is_valid is False

    (alerted,) = apply_validation_downgrades(compliance, outcome).results
    assert alerted.verdict == Verdict.ALERT
    assert alerted.citations == [good, broken]


def test_index_rejects_other_package(run_a: PackageRun, run_b: PackageRun) -> None:
    with pytest.raises(ValueError, match="evidence index is for package"):
        validate_pipeline_evidence(
            run_b.package_id,
            run_a.index,
            compliance=run_b.reports.compliance,
            bid_leveling=run_b.reports.bid_leveling,
            schedule_risk=run_b.reports.schedule_risk,
            prequalification=run_b.reports.prequalification,
            now=NOW,
        )


# ---------------------------------------------------------------------------
# Static: MAS layer separation and epistemic firewall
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


def test_validator_imports_no_specialist_http_or_llm_sdk() -> None:
    tree = ast.parse(VALIDATOR_FILE.read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    assert not any(m.startswith("aegis_procure.specialists") for m in modules), modules
    assert not any(m.split(".")[0] in _FORBIDDEN_IMPORT_ROOTS for m in modules), modules
    assert "urllib.request" not in modules
