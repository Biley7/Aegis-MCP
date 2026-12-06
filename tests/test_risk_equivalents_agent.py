"""Tests for the Schedule Risk and OEM Equivalents Agent (task 13.3).

Runs ``run_schedule_and_equivalents`` on the committed Package A / B datasets in
strict air-gap mode with the ``deterministic_test`` backend, and checks the
Monte Carlo wiring (Req 11.2-11.4), grounded OEM equivalents (Req 11.5-11.7,
11.9) and the curated lead-time context. Req 11.8 (MCP tool exposure) is
covered by the tool name constant here and by the server tests in task 17.
"""

from __future__ import annotations

import ast
import asyncio
import json
import re
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from aegis_procure.config import AegisMode, AegisSettings, ModelRouter
from aegis_procure.contracts import BomScheduleNode, LeadTimeForecast, OemEquivalentMatch
from aegis_procure.solvers.schedule_mc import RiskDistribution, simulate
from aegis_procure.specialists import risk_equivalents_agent as agent_module
from aegis_procure.specialists.llm_adapter import InferenceBackend
from aegis_procure.specialists.package_evidence import PackageManifest, discover_package
from aegis_procure.specialists.risk_equivalents_agent import (
    OEM_MANUAL_CHECK_PREFIX,
    RISK_TOOL_NAME,
    CriterionOutcome,
    LdClass,
    OemMatchType,
    RiskAgentInput,
    RiskAgentResult,
    ScheduleDataError,
    VendorScheduleRisk,
    load_schedule,
    run_schedule_and_equivalents,
)

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
PKG_A = DATA / "package_a_switchgear"
PKG_B = DATA / "package_b_chiller_ood"
CATALOG_PATH = DATA / "oem_equivalents.json"
AGENT_SOURCE = ROOT / "src" / "aegis_procure" / "specialists" / "risk_equivalents_agent.py"

NOW = datetime(2026, 4, 1, 12, 0, tzinfo=UTC)
TWO_MILLION = 2_000_000.0

APEX = "VEND-APEX-001"
VOLTCORE = "VEND-VOLTCORE-002"
MERIDIAN = "VEND-MERIDIAN-003"
NEXUS = "VEND-NEXUS-004"
GLACIER = "VEND-GLACIER-101"
BOREAL = "VEND-BOREAL-102"
CASCADE = "VEND-CASCADE-103"

# Test-side parse of the contract C cover line (independent of the agent's regex).
COVER_LEAD_TIME_RE = re.compile(
    r"^Lead Time: (\d+(?:\.\d+)?)-(\d+(?:\.\d+)?) weeks ARO \(most likely (\d+(?:\.\d+)?)\)$"
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _settings() -> AegisSettings:
    return AegisSettings(_env_file=None, aegis_mode=AegisMode.AIRGAPPED, aegis_airgap_strict=True)


def _input(manifest: PackageManifest, **overrides: Any) -> RiskAgentInput:
    settings = _settings()
    return RiskAgentInput(
        package_id=manifest.package_id,
        settings=settings,
        router=ModelRouter(settings),
        manifest=manifest,
        backend=InferenceBackend.DETERMINISTIC_TEST,
        **overrides,
    )


async def _run(manifest: PackageManifest, **overrides: Any) -> RiskAgentResult:
    return await run_schedule_and_equivalents(_input(manifest, **overrides), now=NOW)


@pytest.fixture(scope="module")
def manifest_a() -> PackageManifest:
    return discover_package(PKG_A, airgap_strict=True)


@pytest.fixture(scope="module")
def manifest_b() -> PackageManifest:
    return discover_package(PKG_B, airgap_strict=True)


@pytest.fixture(scope="module")
def result_a(manifest_a: PackageManifest) -> RiskAgentResult:
    return asyncio.run(_run(manifest_a))


@pytest.fixture(scope="module")
def result_b(manifest_b: PackageManifest) -> RiskAgentResult:
    return asyncio.run(_run(manifest_b))


@pytest.fixture(scope="module")
def catalog() -> dict[str, Any]:
    return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))


def _families(catalog: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {f["oem_sku"]: f for f in catalog["families"]}


def _gold(package_dir: Path) -> dict[str, Any]:
    return json.loads((package_dir / "y_gold.json").read_text(encoding="utf-8"))


def _forecast(result: RiskAgentResult, key: str) -> LeadTimeForecast:
    matches = [f for f in result.report.forecasts if f.node_id == key]
    assert len(matches) == 1, key
    return matches[0]


def _vendor(result: RiskAgentResult, vendor_id: str) -> VendorScheduleRisk:
    return next(v for v in result.vendor_risks if v.vendor_id == vendor_id)


def _match(result: RiskAgentResult, vendor_id: str, sku: str) -> OemEquivalentMatch:
    matches = [
        c.match
        for c in result.equivalent_candidates
        if c.vendor_id == vendor_id and c.match.candidate_oem_sku == sku
    ]
    assert len(matches) == 1, (vendor_id, sku)
    return matches[0]


def _catalog_value_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict)) else str(value)


# ---------------------------------------------------------------------------
# Schedule risk: Package A
# ---------------------------------------------------------------------------


def test_report_identity_and_fixed_timestamp(result_a: RiskAgentResult) -> None:
    report = result_a.report
    assert RISK_TOOL_NAME == "forecast_disruption_and_equivalents"
    assert report.package_id == "package_a_switchgear"
    assert report.report_id == "package_a_switchgear::schedule_risk"
    assert report.generated_at == NOW
    node_ids = {n.node_id for n in report.nodes}
    assert {f.node_id for f in report.forecasts} <= node_ids


def test_meridian_contractual_ld_exposure_exceeds_two_million(result_a: RiskAgentResult) -> None:
    forecast = _forecast(result_a, f"{MERIDIAN}::M-14")
    assert forecast.ld_exposure_usd > TWO_MILLION
    meridian = _vendor(result_a, MERIDIAN)
    assert meridian.ld_class is LdClass.LD_EXPOSURE
    assert meridian.milestone_forecast == forecast
    assert meridian.contractual_ld_exposure_usd == forecast.ld_exposure_usd
    assert meridian.lead_time.source_line == "Lead Time: 48-56 weeks ARO (most likely 52)"
    assert meridian.lead_time_citation.doc_id == "Meridian_Electrical"
    assert meridian.lead_time_citation.page_no == 1


def test_percentiles_are_ordered(result_a: RiskAgentResult, result_b: RiskAgentResult) -> None:
    for result in (result_a, result_b):
        assert result.report.forecasts
        for f in result.report.forecasts:
            assert f.p50_weeks <= f.p80_weeks <= f.p95_weeks, f.node_id


def test_other_package_a_vendors_have_no_ld_exposure(result_a: RiskAgentResult) -> None:
    for vendor_id in (APEX, VOLTCORE, NEXUS):
        assert _vendor(result_a, vendor_id).ld_class is LdClass.NO_LD_EXPOSURE
        assert _forecast(result_a, f"{vendor_id}::M-14").ld_exposure_usd == 0
    assert {c.vendor_id for c in result_a.equivalent_candidates} == {MERIDIAN}
    assert {m.original_requirement_id for m in result_a.report.equivalents} == {
        f"{MERIDIAN}::SWGR-DELIVERY"
    }


@pytest.mark.parametrize("package", ["a", "b"])
def test_forecasts_equal_direct_spec1_simulate(
    package: str,
    manifest_a: PackageManifest,
    manifest_b: PackageManifest,
    result_a: RiskAgentResult,
    result_b: RiskAgentResult,
) -> None:
    """Req 11.4: the agent only re-keys ``node_id``; every solver value is untouched."""
    manifest, result = (manifest_a, result_a) if package == "a" else (manifest_b, result_b)
    raw = json.loads(manifest.schedule_path.read_text(encoding="utf-8"))  # type: ignore[union-attr]
    nodes = [BomScheduleNode.model_validate(n) for n in raw["nodes"]]
    dists = [RiskDistribution.model_validate(d) for d in raw["distributions"]]
    assert {v.vendor_id for v in result.vendor_risks} == {
        q.vendor_id for q in manifest.vendor_quotes
    }
    for quote in manifest.vendor_quotes:
        cover = [
            line
            for line in quote.header_citation.quote.splitlines()
            if line.startswith("Lead Time:")
        ]
        assert len(cover) == 1
        parsed = COVER_LEAD_TIME_RE.match(cover[0])
        assert parsed is not None
        low, high, mode = (float(x) for x in parsed.groups())
        vendor_dist = RiskDistribution(
            node_id=raw["vendor_lead_time_node_id"],
            kind=raw["vendor_lead_time_distribution_kind"],
            low_weeks=low,
            mode_weeks=mode,
            high_weeks=high,
            risk_driver=raw["vendor_lead_time_risk_driver"],
        )
        direct = simulate(nodes, [*dists, vendor_dist], raw["ld_per_day_usd"])
        expected = [
            f.model_copy(update={"node_id": f"{quote.vendor_id}::{f.node_id}"}) for f in direct
        ]
        vendor = _vendor(result, quote.vendor_id)
        assert list(vendor.forecasts) == expected
        assert vendor.distribution == vendor_dist
        for f in expected:
            assert _forecast(result, f.node_id) == f


def test_delay_propagates_only_through_affected_nodes(result_a: RiskAgentResult) -> None:
    """Req 11.3: M-16 (and OFCI nodes) do not depend on the vendor node."""
    schedule = result_a.schedule
    unaffected = [
        n.node_id for n in schedule.nodes if n.node_id not in schedule.vendor_affected_node_ids
    ]
    assert "M-16" in unaffected
    assert "M-14" in schedule.vendor_affected_node_ids
    vendor_ids = [v.vendor_id for v in result_a.vendor_risks]
    assert len(vendor_ids) == 4
    for node_id in unaffected:
        stripped = [
            _forecast(result_a, f"{vid}::{node_id}").model_copy(update={"node_id": node_id})
            for vid in vendor_ids
        ]
        assert all(f == stripped[0] for f in stripped), node_id
    # The affected milestone does differ between vendors.
    assert len({_forecast(result_a, f"{vid}::M-14").p80_weeks for vid in vendor_ids}) > 1


# ---------------------------------------------------------------------------
# OEM equivalents: Package A
# ---------------------------------------------------------------------------


def test_meridian_equivalents_eaton_acceptable_abb_manual_check(result_a: RiskAgentResult) -> None:
    eaton = _match(result_a, MERIDIAN, "EATON-MAGNUM-PXR")
    assert eaton.match_confidence == 0.8
    assert not eaton.candidate_description.startswith("MANUAL_CHECK")
    abb = _match(result_a, MERIDIAN, "ABB-RELIAGEAR-SG")
    assert abb.match_confidence == 0.0
    assert abb.candidate_description.startswith("MANUAL_CHECK:")
    assert OEM_MANUAL_CHECK_PREFIX.startswith("MANUAL_CHECK:")
    types = {c.match.candidate_oem_sku: c.match_type for c in result_a.equivalent_candidates}
    assert types == {
        "EATON-MAGNUM-PXR": OemMatchType.ACCEPTABLE_EQUIVALENT,
        "ABB-RELIAGEAR-SG": OemMatchType.MANUAL_CHECK,
    }
    for m in result_a.report.equivalents:
        assert m.original_requirement_id == f"{MERIDIAN}::SWGR-DELIVERY"


def test_equivalent_citations_are_grounded_in_catalog(
    result_a: RiskAgentResult, result_b: RiskAgentResult, catalog: dict[str, Any]
) -> None:
    """Req 11.6 / 11.9: every match cites the catalog, and its quote states only
    verified catalog values, exactly as the catalog records them."""
    families = _families(catalog)
    for result in (result_a, result_b):
        assert result.report.equivalents
        for candidate in result.equivalent_candidates:
            match = candidate.match
            assert "EXACT_MATCH" not in candidate.match_type.value
            cit = match.citation
            assert cit.source_type == "oem_catalog"
            assert cit.doc_id == "oem_equivalents"
            assert cit.oem_sku == match.candidate_oem_sku
            assert match.candidate_oem_sku in families
            family = families[match.candidate_oem_sku]
            assert family["category"] == result.schedule.vendor_lead_time_equipment_category
            assert cit.section == family["public_reference"]["url"]
            assert family["manufacturer"] in match.candidate_description
            assert family["product_family"] in match.candidate_description

            parts = cit.quote.split(" | ")
            assert parts[0] == family["public_reference"]["title"]
            verified_part = next(p for p in parts if p.startswith("verified: "))
            pairs = verified_part.removeprefix("verified: ").split("; ")
            assert pairs
            for pair in pairs:
                attr, _, value = pair.partition("=")
                assert attr in family["verified_attributes"], (match.candidate_oem_sku, attr)
                assert attr not in family["unverified_attributes"]
                assert value == _catalog_value_text(family["attributes"][attr])
            for part in parts:
                if part.startswith("unverified: "):
                    for attr in part.removeprefix("unverified: ").split(", "):
                        assert attr in family["unverified_attributes"]
                        assert f"{attr}=" not in cit.quote
    all_types = {c.match_type for r in (result_a, result_b) for c in r.equivalent_candidates}
    assert all_types <= {OemMatchType.ACCEPTABLE_EQUIVALENT, OemMatchType.MANUAL_CHECK}


# ---------------------------------------------------------------------------
# Package B and y_gold parity
# ---------------------------------------------------------------------------


def test_cascade_ld_exposure_and_chiller_equivalents(result_b: RiskAgentResult) -> None:
    assert _forecast(result_b, f"{CASCADE}::M-22").ld_exposure_usd > TWO_MILLION
    assert _vendor(result_b, CASCADE).ld_class is LdClass.LD_EXPOSURE
    for vendor_id in (GLACIER, BOREAL):
        assert _vendor(result_b, vendor_id).ld_class is LdClass.NO_LD_EXPOSURE
    for sku in ("TRANE-CENTRAVAC", "YORK-YK"):
        m = _match(result_b, CASCADE, sku)
        assert m.match_confidence == 0.8
        assert m.original_requirement_id == f"{CASCADE}::CH-DELIVERY"
    assert {c.vendor_id for c in result_b.equivalent_candidates} == {CASCADE}


@pytest.mark.parametrize("package", ["a", "b"])
def test_y_gold_schedule_and_equivalents_parity(
    package: str, result_a: RiskAgentResult, result_b: RiskAgentResult
) -> None:
    package_dir, result = (PKG_A, result_a) if package == "a" else (PKG_B, result_b)
    gold = _gold(package_dir)

    assert len(gold["schedule"]) == len(result.vendor_risks)
    for row in gold["schedule"]:
        forecast = _forecast(result, row["forecast_node_id"])
        vendor = _vendor(result, row["vendor_id"])
        assert vendor.milestone_forecast == forecast
        assert vendor.ld_class.value == row["ld_class"]
        assert (forecast.ld_exposure_usd > TWO_MILLION) is row["exceeds_2m"]
        assert forecast.ld_exposure_usd >= row["ld_exposure_lower_bound_usd"]

    actual = {
        (c.match.original_requirement_id, c.match.candidate_oem_sku): c
        for c in result.equivalent_candidates
    }
    assert len(actual) == len(result.equivalent_candidates)
    expected = {
        (g["original_requirement_id"], g["candidate_oem_sku"]): g for g in gold["equivalents"]
    }
    assert set(actual) == set(expected)
    for key, g in expected.items():
        c = actual[key]
        assert c.vendor_id == g["vendor_id"]
        assert c.equipment_category == g["equipment_category"]
        assert c.match_type.value == g["expected_match_type"]
        assert c.match.match_confidence == g["match_confidence"]
        assert c.match.citation.doc_id == g["citation_doc_id"]
        if g["description_prefix"] is None:
            assert not c.match.candidate_description.startswith("MANUAL_CHECK")
        else:
            assert c.match.candidate_description.startswith(g["description_prefix"])
        assert [
            (e.attribute, e.requirement_parameter, e.governing_clause_id, e.outcome.value)
            for e in c.evaluation.criteria
        ] == [
            (e["attribute"], e["requirement_parameter"], e["governing_clause_id"], e["outcome"])
            for e in g["evaluated_criteria"]
        ]


# ---------------------------------------------------------------------------
# Negative and grounding cases
# ---------------------------------------------------------------------------


async def test_higher_sccr_requirement_excludes_eaton(
    manifest_a: PackageManifest, result_a: RiskAgentResult
) -> None:
    governing = dict(result_a.governing_requirements)
    governing["sccr"] = governing["sccr"].model_copy(update={"required_value": 200.0})
    result = await _run(manifest_a, governing_requirements=governing)
    skus = {m.candidate_oem_sku for m in result.report.equivalents}
    assert "EATON-MAGNUM-PXR" not in skus
    assert "ABB-RELIAGEAR-SG" in skus
    excluded = {e.family.oem_sku: e for e in result.excluded_families}
    assert set(excluded) == {"EATON-MAGNUM-PXR"}
    eaton = excluded["EATON-MAGNUM-PXR"]
    assert eaton.match_type is None
    sccr = next(e for e in eaton.criteria if e.attribute == "max_short_circuit_rating_ka")
    assert sccr.outcome is CriterionOutcome.FAIL


async def test_untrusted_parameter_gives_manual_check(
    manifest_a: PackageManifest, result_a: RiskAgentResult
) -> None:
    result = await _run(
        manifest_a,
        governing_requirements=dict(result_a.governing_requirements),
        untrusted_requirement_parameters={"sccr": "precedence could not be resolved (test)"},
    )
    candidate = next(
        c for c in result.equivalent_candidates if c.match.candidate_oem_sku == "EATON-MAGNUM-PXR"
    )
    assert candidate.match_type is OemMatchType.MANUAL_CHECK
    assert candidate.match.match_confidence == 0.0
    assert candidate.match.candidate_description.startswith("MANUAL_CHECK:")
    sccr = next(e for e in candidate.evaluation.criteria if e.requirement_parameter == "sccr_ka")
    assert sccr.outcome is CriterionOutcome.NOT_EVALUABLE
    assert all(
        c.match_type is not OemMatchType.ACCEPTABLE_EQUIVALENT for c in result.equivalent_candidates
    )


async def test_unverified_catalog_attribute_never_acceptable(
    manifest_a: PackageManifest, result_a: RiskAgentResult, catalog: dict[str, Any], tmp_path: Path
) -> None:
    """Req 11.7: the value stays in ``attributes`` but is listed as unverified."""
    edited = json.loads(json.dumps(catalog))
    eaton = next(f for f in edited["families"] if f["oem_sku"] == "EATON-MAGNUM-PXR")
    eaton["verified_attributes"].remove("max_short_circuit_rating_ka")
    eaton["unverified_attributes"].append("max_short_circuit_rating_ka")
    catalog_path = tmp_path / "oem_equivalents.json"
    catalog_path.write_text(json.dumps(edited), encoding="utf-8")

    result = await _run(
        manifest_a,
        oem_catalog_path=catalog_path,
        governing_requirements=dict(result_a.governing_requirements),
    )
    candidate = next(
        c for c in result.equivalent_candidates if c.match.candidate_oem_sku == "EATON-MAGNUM-PXR"
    )
    assert candidate.match_type is OemMatchType.MANUAL_CHECK
    assert candidate.match.match_confidence == 0.0
    assert candidate.match.candidate_description.startswith("MANUAL_CHECK:")
    sccr = next(
        e for e in candidate.evaluation.criteria if e.attribute == "max_short_circuit_rating_ka"
    )
    assert sccr.outcome is CriterionOutcome.UNVERIFIED
    assert sccr.attribute_value is None
    assert "max_short_circuit_rating_ka=" not in candidate.match.citation.quote
    assert all(
        c.match_type is not OemMatchType.ACCEPTABLE_EQUIVALENT for c in result.equivalent_candidates
    )


async def test_malformed_schedule_raises(manifest_a: PackageManifest, tmp_path: Path) -> None:
    assert manifest_a.schedule_path is not None
    raw = json.loads(manifest_a.schedule_path.read_text(encoding="utf-8"))
    del raw["ld_milestone_node_id"]
    broken = tmp_path / "schedule_cpm.json"
    broken.write_text(json.dumps(raw), encoding="utf-8")

    with pytest.raises(ScheduleDataError, match="ld_milestone_node_id"):
        load_schedule(broken, package_id=manifest_a.package_id)
    with pytest.raises(ScheduleDataError):
        await _run(replace(manifest_a, schedule_path=broken))


async def test_missing_cover_lead_time_leaves_vendor_unresolved(
    manifest_a: PackageManifest,
) -> None:
    def strip_lead_time(quote: Any) -> Any:
        if quote.vendor_id != MERIDIAN:
            return quote
        text = "\n".join(
            line
            for line in quote.header_citation.quote.splitlines()
            if not line.startswith("Lead Time:")
        )
        fields = {k: v for k, v in quote.header_fields.items() if k != "Lead Time"}
        return replace(
            quote,
            header_fields=fields,
            header_citation=quote.header_citation.model_copy(update={"quote": text}),
        )

    manifest = replace(
        manifest_a, vendor_quotes=tuple(strip_lead_time(q) for q in manifest_a.vendor_quotes)
    )
    result = await _run(manifest)

    unresolved = {u.vendor_id: u for u in result.unresolved_vendors}
    assert set(unresolved) == {MERIDIAN}
    assert "Lead Time" in unresolved[MERIDIAN].reason
    assert unresolved[MERIDIAN].citation.doc_id == "Meridian_Electrical"
    assert MERIDIAN not in {v.vendor_id for v in result.vendor_risks}
    assert not any(f.node_id.startswith(f"{MERIDIAN}::") for f in result.report.forecasts)
    assert not any(n.node_id.startswith(f"{MERIDIAN}::") for n in result.report.nodes)
    assert {v.vendor_id for v in result.vendor_risks} == {APEX, VOLTCORE, NEXUS}
    # No LD-exposed vendor remains, so no equivalents search runs.
    assert result.report.equivalents == []


# ---------------------------------------------------------------------------
# Curated context and static checks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("package", ["a", "b"])
def test_lead_time_context_is_curated(
    package: str,
    manifest_a: PackageManifest,
    manifest_b: PackageManifest,
    result_a: RiskAgentResult,
    result_b: RiskAgentResult,
) -> None:
    manifest, result = (manifest_a, result_a) if package == "a" else (manifest_b, result_b)
    quotes = {q.vendor_id: q for q in manifest.vendor_quotes}
    calls = [c for c in result.llm_calls if c.label.startswith("lead_time:")]
    assert sorted(c.label for c in calls) == sorted(f"lead_time:{v}" for v in quotes)
    for call in calls:
        vendor_id = call.label.removeprefix("lead_time:")
        quote = quotes[vendor_id]
        ctx = call.context
        assert ctx.allowed_tools == []
        assert ctx.model_tier == "fast_extract"
        assert ctx.curated_context["vendor_id"] == vendor_id
        assert ctx.curated_context["doc_id"] == quote.doc_id
        assert ctx.curated_context["page_no"] == 1
        lines = ctx.curated_context["header_lines"]
        page_lines = [line.strip() for line in quote.header_citation.quote.splitlines()]
        assert lines == page_lines[: len(lines)]
        assert all(re.match(r"^[A-Za-z][A-Za-z ]*?:", line) for line in lines)
        assert sum(line.startswith("Lead Time:") for line in lines) == 1
        assert len(lines) < len(page_lines)  # body text after the header is excluded
        dumped = json.dumps(ctx.curated_context)
        for other in quotes:
            if other != vendor_id:
                assert other not in dumped
        assert call.result.parsed is not None


def test_agent_source_has_no_package_or_vendor_string_constants(
    manifest_a: PackageManifest, manifest_b: PackageManifest
) -> None:
    forbidden = {"vend-", "package_a", "package_b", "hyperion", "titan"}
    for manifest in (manifest_a, manifest_b):
        for q in manifest.vendor_quotes:
            forbidden.add(q.vendor_id.lower())
            forbidden.add(q.doc_id.lower())
            forbidden.add(q.doc_id.split("_")[0].lower())
    tree = ast.parse(AGENT_SOURCE.read_text(encoding="utf-8"))
    constants = [
        n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ]
    assert constants
    offending = [(word, c) for c in constants for word in forbidden if word in c.lower()]
    assert offending == []
    assert agent_module.__file__ is not None
    assert Path(agent_module.__file__).resolve() == AGENT_SOURCE.resolve()
