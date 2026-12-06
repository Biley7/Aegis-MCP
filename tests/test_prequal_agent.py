"""Tests for the Vendor Prequalification Agent (specialists/prequal_agent.py).

Runs on the committed ``data/`` packages with strict air-gap settings, the
``deterministic_test`` backend and a fixed ``now``. Covers Apex's clean PASS,
Nexus's unresolved OSHA conflict, Spec 1 scorer reuse, y_gold parity for both
packages and the registry / bid-value integrity guards (Requirements 12.1-12.8).
"""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from aegis_procure.config import AegisSettings, ModelRouter
from aegis_procure.contracts import ProvenanceCitation, VendorPrequalScorecard
from aegis_procure.solvers.prequal_scorer import VendorEvidenceInput, score_vendor
from aegis_procure.specialists import prequal_agent
from aegis_procure.specialists.llm_adapter import InferenceBackend, call_structured
from aegis_procure.specialists.package_evidence import PackageManifest, discover_package
from aegis_procure.specialists.prequal_agent import (
    ISSUE_MISSING_BID_VALUE,
    PREQUAL_TOOL_NAME,
    EvidenceConflict,
    PrequalAgentInput,
    PrequalAgentResult,
    VendorPrequalRecord,
    _evidence_check,
    _EvidenceDraft,
    build_evidence_context,
    evidence_draft_fixture,
    run_prequalification,
)

DATA = Path(__file__).resolve().parents[1] / "data"
PKG_A = DATA / "package_a_switchgear"
PKG_B = DATA / "package_b_chiller_ood"
REGISTRY_PATH = DATA / "vendor_prequal_registry.json"
NOW = datetime(2026, 3, 15, 12, 0, tzinfo=UTC)

APEX = "VEND-APEX-001"
NEXUS = "VEND-NEXUS-004"
BOREAL = "VEND-BOREAL-102"
CASCADE = "VEND-CASCADE-103"
GLACIER = "VEND-GLACIER-101"
OSHA = "osha_evidence_present"

# Registry evidence fields in the order the agent cites them (contract J9).
FIELDS = (
    "license_valid",
    "osha_evidence_present",
    "emr",
    "bonding_limit_usd",
    "historical_schedule_variance_days",
)


def _settings() -> AegisSettings:
    return AegisSettings(_env_file=None, aegis_mode="airgapped", aegis_airgap_strict=True)


def _gold(package_dir: Path) -> dict[str, Any]:
    return json.loads((package_dir / "y_gold.json").read_text(encoding="utf-8"))


def _raw_registry() -> dict[str, Any]:
    return json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))


def _gold_bid_values(package_dir: Path) -> dict[str, float]:
    # The pipeline passes the bid leveling values (true landed cost per vendor) to
    # the prequal agent; y_gold landed_cost holds exactly those values.
    return {
        row["vendor_id"]: row["true_landed_cost_usd"] for row in _gold(package_dir)["landed_cost"]
    }


def _run(
    package_id: str,
    manifest: PackageManifest,
    *,
    bid_values_usd: dict[str, float] | None,
    registry_path: Path | None = None,
) -> PrequalAgentResult:
    settings = _settings()
    inp = PrequalAgentInput(
        package_id=package_id,
        settings=settings,
        router=ModelRouter(settings),
        manifest=manifest,
        registry_path=registry_path,
        bid_values_usd=bid_values_usd,
        backend=InferenceBackend.DETERMINISTIC_TEST,
    )
    return asyncio.run(run_prequalification(inp, now=NOW))


def _vendor(result: PrequalAgentResult, vendor_id: str) -> VendorPrequalRecord:
    return next(v for v in result.vendors if v.vendor_id == vendor_id)


def _scorecard(result: PrequalAgentResult, vendor_id: str) -> VendorPrequalScorecard:
    card = _vendor(result, vendor_id).scorecard
    assert card is not None
    return card


def _write_registry(tmp_path: Path, data: dict[str, Any]) -> Path:
    # Keep the file stem: it is the citation doc_id the source_refs must match.
    path = tmp_path / "vendor_prequal_registry.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


# --- Module fixtures ---------------------------------------------------------


@pytest.fixture(scope="module")
def manifest_a() -> PackageManifest:
    return discover_package(PKG_A, airgap_strict=True, package_id=PKG_A.name)


@pytest.fixture(scope="module")
def manifest_b() -> PackageManifest:
    return discover_package(PKG_B, airgap_strict=True, package_id=PKG_B.name)


@pytest.fixture(scope="module")
def result_a(manifest_a: PackageManifest) -> PrequalAgentResult:
    return _run(PKG_A.name, manifest_a, bid_values_usd=_gold_bid_values(PKG_A))


@pytest.fixture(scope="module")
def result_b(manifest_b: PackageManifest) -> PrequalAgentResult:
    return _run(PKG_B.name, manifest_b, bid_values_usd=_gold_bid_values(PKG_B))


# --- Apex: clean PASS ----------------------------------------------------------


def test_apex_clean_pass(result_a: PrequalAgentResult) -> None:
    vendor = _vendor(result_a, APEX)
    card = _scorecard(result_a, APEX)
    assert card.verdict == "PASS"
    assert card.numeric_score == 1.0
    assert card.risk_triggers == []
    assert vendor.emr_band == "PASS_BAND"
    assert vendor.conflicts == ()
    assert vendor.extraction == "succeeded"
    assert vendor.bid_value.source == "bid_values_usd"
    assert all(c.source_type == "prequal_registry" for c in card.citations)
    assert all(c.doc_id == "vendor_prequal_registry" for c in card.citations)
    assert [c.section for c in card.citations] == [f"{APEX}/{f}" for f in FIELDS]


def test_report_shape(result_a: PrequalAgentResult) -> None:
    report = result_a.report
    assert PREQUAL_TOOL_NAME == "vet_vendor_prequalification"
    assert report.package_id == PKG_A.name
    assert report.generated_at == NOW
    assert [s.vendor_id for s in report.scorecards] == sorted(
        ["VEND-APEX-001", "VEND-VOLTCORE-002", "VEND-MERIDIAN-003", "VEND-NEXUS-004"]
    )
    assert result_a.unscored_vendors == ()
    assert result_a.registry_only_vendor_ids == ()
    assert result_a.registry.load_error is None


# --- Nexus: unresolved OSHA conflict ------------------------------------------


def test_nexus_conflict_surfaced_not_resolved(result_a: PrequalAgentResult) -> None:
    vendor = _vendor(result_a, NEXUS)
    card = _scorecard(result_a, NEXUS)
    assert card.verdict == "ALERT"
    assert card.osha_evidence_present is None
    assert vendor.evidence_input is not None
    assert vendor.evidence_input.osha_evidence_present is None
    assert card.risk_triggers == [
        "MISSING:osha_evidence_present",
        "SCHEDULE_VARIANCE_RISK",
        "CONFLICTING_EVIDENCE:osha_evidence_present",
    ]

    assert len(vendor.conflicts) == 1
    conflict = vendor.conflicts[0]
    assert isinstance(conflict, EvidenceConflict)
    assert conflict.field == OSHA
    assert conflict.reported_values == (True, False)
    assert conflict.registry_value is None
    assert conflict.flagged_by_registry is True

    # Both sides of the conflict stay visible as registry citations.
    sections = [c.section for c in card.citations]
    assert f"{NEXUS}/{OSHA}/safety_program_attestation" in sections
    assert f"{NEXUS}/{OSHA}/registry_audit_note" in sections
    assert len(conflict.citations) == 2
    assert all(c in card.citations for c in conflict.citations)
    assert all(c.source_type == "prequal_registry" for c in card.citations)


# --- Scorer reuse (Requirement 12.2 / 12.7) ------------------------------------


def _direct_scorecard(raw: dict[str, Any], bid_value_usd: float) -> VendorPrequalScorecard:
    """Spec 1 ``score_vendor`` called straight from the raw registry record, with
    the conflicted fields passed as None."""
    conflicted = {d["field"] for d in raw.get("conflict_detail") or []}
    values = {
        "license_valid": raw["license"]["license_valid"],
        "osha_evidence_present": raw["osha_evidence_present"],
        "emr": raw["emr"],
        "bonding_limit_usd": raw["bonding_limit_usd"],
        "historical_schedule_variance_days": raw["historical_schedule_variance_days"],
    }
    values = {k: None if k in conflicted else v for k, v in values.items()}
    refs = raw["source_refs"]
    return score_vendor(
        VendorEvidenceInput(
            vendor_id=raw["vendor_id"],
            license_valid=values["license_valid"],
            osha_evidence_present=values["osha_evidence_present"],
            emr=values["emr"],
            bonding_capacity_usd=values["bonding_limit_usd"],
            bid_value_usd=bid_value_usd,
            historical_schedule_variance_days=values["historical_schedule_variance_days"],
            citations=[
                ProvenanceCitation(
                    source_type="prequal_registry",
                    doc_id=refs[f]["doc_id"],
                    section=refs[f]["section"],
                    quote=refs[f]["quote"],
                )
                for f in FIELDS
            ],
        )
    )


@pytest.mark.parametrize(("result_name", "package_dir"), [("result_a", PKG_A), ("result_b", PKG_B)])
def test_scores_match_direct_spec1_call(
    request: pytest.FixtureRequest, result_name: str, package_dir: Path
) -> None:
    result: PrequalAgentResult = request.getfixturevalue(result_name)
    bids = _gold_bid_values(package_dir)
    raw_by_vendor = {
        r["vendor_id"]: r for r in _raw_registry()["vendors"] if r["package_id"] == package_dir.name
    }
    assert {v.vendor_id for v in result.vendors} == set(raw_by_vendor)
    for vendor_id, raw in raw_by_vendor.items():
        agent = _scorecard(result, vendor_id)
        direct = _direct_scorecard(raw, bids[vendor_id])
        diff = {"risk_triggers", "citations"}
        assert agent.model_dump(exclude=diff) == direct.model_dump(exclude=diff)
        assert agent.numeric_score == direct.numeric_score
        assert agent.verdict == direct.verdict
        # Spec 1 triggers / citations come first, unchanged; the agent only appends.
        n_trig, n_cit = len(direct.risk_triggers), len(direct.citations)
        assert agent.risk_triggers[:n_trig] == direct.risk_triggers
        assert all(t.startswith("CONFLICTING_EVIDENCE:") for t in agent.risk_triggers[n_trig:])
        assert agent.citations[:n_cit] == direct.citations
        conflict_sections = {d["section"] for d in raw.get("conflict_detail") or []}
        assert {c.section for c in agent.citations[n_cit:]} <= conflict_sections


# --- Package B and y_gold parity -------------------------------------------------


def test_package_b_verdicts_and_band_separation(result_b: PrequalAgentResult) -> None:
    boreal = _vendor(result_b, BOREAL)
    assert boreal.scorecard is not None
    assert boreal.scorecard.emr == 1.12
    assert boreal.emr_band == "FLAG_BAND"  # Spec 1 scoring band ...
    assert boreal.scorecard.verdict == "MANUAL_CHECK"  # ... distinct from the five-state verdict
    assert boreal.scorecard.risk_triggers == ["EMR_FLAG_BAND"]

    cascade = _scorecard(result_b, CASCADE)
    assert cascade.verdict == "FAIL"
    assert "LICENSE_INVALID" in cascade.risk_triggers

    glacier = _vendor(result_b, GLACIER)
    assert glacier.scorecard is not None
    assert glacier.scorecard.verdict == "PASS"
    assert glacier.emr_band == "PASS_BAND"


@pytest.mark.parametrize(("result_name", "package_dir"), [("result_a", PKG_A), ("result_b", PKG_B)])
def test_y_gold_prequal_parity(
    request: pytest.FixtureRequest, result_name: str, package_dir: Path
) -> None:
    result: PrequalAgentResult = request.getfixturevalue(result_name)
    gold = _gold(package_dir)["prequal"]
    assert sorted(s.vendor_id for s in result.report.scorecards) == sorted(
        g["vendor_id"] for g in gold
    )
    for row in gold:
        vendor = _vendor(result, row["vendor_id"])
        card = _scorecard(result, row["vendor_id"])
        assert card.verdict == row["expected_verdict"], row["vendor_id"]
        assert card.risk_triggers == row["expected_risk_triggers"], row["vendor_id"]
        assert bool(vendor.conflicts) is row["conflicting_evidence"]
        assert [c.field for c in vendor.conflicts] == row["conflict_fields"]
        assert card.bid_value_usd == row["bid_value_usd"]
        assert row["citation_doc_id"] in {c.doc_id for c in card.citations}


def test_bid_value_falls_back_to_printed_quote_total(manifest_a: PackageManifest) -> None:
    result = _run(PKG_A.name, manifest_a, bid_values_usd=None)
    printed = {r["vendor_id"]: r["base_quoted_total_usd"] for r in _gold(PKG_A)["landed_cost"]}
    assert result.unscored_vendors == ()
    for vendor in result.vendors:
        bid = vendor.bid_value
        assert bid.source == "quote_total"
        assert bid.value == printed[vendor.vendor_id]
        assert bid.citation is not None
        assert bid.citation.source_type == "pdf_text"
        assert bid.citation.doc_id == vendor.quote_doc_id
        assert bid.citation.quote.startswith("Quote Total:")
        assert vendor.scorecard is not None
        assert vendor.scorecard.bid_value_usd == bid.value
        assert bid.citation in vendor.scorecard.citations


# --- Integrity guards ------------------------------------------------------------


def test_flagged_conflict_with_resolved_value_is_not_used(
    manifest_a: PackageManifest, tmp_path: Path
) -> None:
    data = _raw_registry()
    nexus = next(r for r in data["vendors"] if r["vendor_id"] == NEXUS)
    nexus[OSHA] = True  # silent resolution of a flagged conflict
    result = _run(
        PKG_A.name,
        manifest_a,
        bid_values_usd=_gold_bid_values(PKG_A),
        registry_path=_write_registry(tmp_path, data),
    )
    vendor = _vendor(result, NEXUS)
    assert vendor.scorecard is not None
    assert vendor.scorecard.verdict == "ALERT"
    assert vendor.scorecard.osha_evidence_present is None
    assert vendor.evidence_input is not None
    assert vendor.evidence_input.osha_evidence_present is None
    assert vendor.conflicts[0].registry_value is True
    assert any("recorded despite the conflict" in i for i in vendor.issues)
    assert "CONFLICTING_EVIDENCE:osha_evidence_present" in vendor.scorecard.risk_triggers


def test_missing_registry_record_gives_alert(manifest_a: PackageManifest, tmp_path: Path) -> None:
    data = _raw_registry()
    data["vendors"] = [r for r in data["vendors"] if r["vendor_id"] != APEX]
    result = _run(
        PKG_A.name,
        manifest_a,
        bid_values_usd=_gold_bid_values(PKG_A),
        registry_path=_write_registry(tmp_path, data),
    )
    vendor = _vendor(result, APEX)
    assert vendor.registry_record is None
    assert vendor.scorecard is not None
    assert vendor.scorecard.verdict == "ALERT"
    assert f"no registry record for {APEX}" in vendor.issues
    # The only citation is the real quote header (no fabricated registry evidence).
    quote = manifest_a.quote_for_vendor(APEX)
    assert quote is not None
    assert vendor.scorecard.citations == [quote.header_citation]
    assert _scorecard(result, NEXUS).verdict == "ALERT"
    assert _scorecard(result, "VEND-MERIDIAN-003").verdict == "PASS"


def test_missing_registry_file_gives_all_alert(manifest_a: PackageManifest, tmp_path: Path) -> None:
    result = _run(
        PKG_A.name,
        manifest_a,
        bid_values_usd=_gold_bid_values(PKG_A),
        registry_path=tmp_path / "vendor_prequal_registry.json",
    )
    assert result.registry.load_error is not None
    assert len(result.report.scorecards) == 4
    assert all(s.verdict == "ALERT" for s in result.report.scorecards)
    assert all(result.registry.load_error in v.issues for v in result.vendors)


def test_no_bid_value_leaves_vendor_unscored(manifest_a: PackageManifest) -> None:
    # Damage Apex's quote: drop its printed Quote Total line from the parsed text.
    quote = manifest_a.quote_for_vendor(APEX)
    assert quote is not None
    damaged = {
        doc_id: tuple(
            c.model_copy(
                update={
                    "quote": "\n".join(
                        line
                        for line in c.quote.splitlines()
                        if not line.strip().startswith("Quote Total:")
                    )
                }
            )
            if doc_id == quote.doc_id
            else c
            for c in cits
        )
        for doc_id, cits in manifest_a.citations_by_doc.items()
    }
    manifest = dataclasses.replace(manifest_a, citations_by_doc=damaged)
    result = _run(PKG_A.name, manifest, bid_values_usd={})

    assert [v.vendor_id for v in result.unscored_vendors] == [APEX]
    apex = result.unscored_vendors[0]
    assert apex.scorecard is None
    assert apex.bid_value.value is None
    assert apex.bid_value.source == "missing"
    assert ISSUE_MISSING_BID_VALUE in apex.issues
    assert APEX not in {s.vendor_id for s in result.report.scorecards}
    assert len(result.report.scorecards) == 3


# --- ContextTuple curation --------------------------------------------------------


def test_per_vendor_context_is_curated(result_a: PrequalAgentResult) -> None:
    all_ids = {r["vendor_id"] for r in _raw_registry()["vendors"]}
    assert len(result_a.llm_calls) == len(result_a.vendors)
    for call in result_a.llm_calls:
        ctx = call.context
        vendor_id = ctx.curated_context["vendor_id"]
        assert call.label == f"prequal_evidence:{vendor_id}"
        assert ctx.allowed_tools == []
        assert ctx.model_tier == "fast_extract"
        text = json.dumps(ctx.curated_context)
        assert vendor_id in text
        assert not any(other in text for other in all_ids - {vendor_id})
        assert call.result.parsed is not None


def test_evidence_check_rejects_altered_emr(result_a: PrequalAgentResult) -> None:
    record = _vendor(result_a, APEX).registry_record
    assert record is not None
    context = build_evidence_context(record)

    def altered(ctx: Any) -> dict[str, Any]:
        draft = evidence_draft_fixture(ctx)
        draft["emr"] = 0.5
        return draft

    settings = _settings()
    result = asyncio.run(
        call_structured(
            settings,
            ModelRouter(settings),
            context,
            _EvidenceDraft,
            altered,
            evidence_check=_evidence_check(record),
            backend=InferenceBackend.DETERMINISTIC_TEST,
        )
    )
    assert result.parsed is None
    assert any("emr differs" in e for e in result.validation_errors)


# --- No package / vendor branching -------------------------------------------------


def test_no_package_or_vendor_specific_strings() -> None:
    source = Path(prequal_agent.__file__).read_text(encoding="utf-8")
    banned = (
        "VEND-",
        "apex",
        "voltcore",
        "meridian",
        "nexus",
        "boreal",
        "cascade",
        "glacier",
        "switchgear",
        "chiller",
        "package_a",
        "package_b",
        "hyperion",
        "titan",
    )
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            lowered = node.value.lower()
            assert not any(b.lower() in lowered for b in banned), node.value
