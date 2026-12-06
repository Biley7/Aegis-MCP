"""Compliance Agent tests (task 11.4) on the committed generated datasets under ``data/``.

Requirements 6.3, 6.4, 8, 9.6, 9.8. The packages are read, never regenerated.
"""

from __future__ import annotations

import ast
import asyncio
import io
import json
import tokenize
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from aegis_procure.config import AegisSettings, ModelRouter
from aegis_procure.contracts import ClauseAuditResult, ContextTuple, Verdict
from aegis_procure.specialists import compliance_agent as ca
from aegis_procure.specialists import package_evidence
from aegis_procure.specialists.compliance_agent import (
    ComplianceAgentInput,
    ComplianceAgentResult,
    _check_drafts,
    _RequirementDrafts,
    build_requirement_context,
    requirement_drafts_fixture,
    requirement_schedule_rows,
    run_compliance_audit,
)
from aegis_procure.specialists.llm_adapter import InferenceBackend
from aegis_procure.specialists.package_evidence import REQUIREMENT_SCHEDULE_HEADER, PackageManifest

DATA = Path(__file__).resolve().parents[1] / "data"
PACKAGES = {
    "package_a_switchgear": DATA / "package_a_switchgear",
    "package_b_chiller_ood": DATA / "package_b_chiller_ood",
}
FIXED_NOW = datetime(2026, 4, 1, 12, 0, tzinfo=UTC)
CH3_GUID = "1U71FRTAPHGPV0j8ZbysPy"
MAX_CURATED_TEXT = 300


def _settings() -> AegisSettings:
    return AegisSettings(_env_file=None, aegis_mode="airgapped", aegis_airgap_strict=True)


def _input(package_id: str, *, manifest: PackageManifest | None = None) -> ComplianceAgentInput:
    settings = _settings()
    return ComplianceAgentInput(
        package_id=package_id,
        settings=settings,
        router=ModelRouter(settings),
        package_dir=None if manifest is not None else PACKAGES[package_id],
        manifest=manifest,
        backend=InferenceBackend.DETERMINISTIC_TEST,
    )


@pytest.fixture(scope="module")
def audits() -> dict[str, ComplianceAgentResult]:
    """One deterministic audit per committed package."""
    return {
        pid: asyncio.run(run_compliance_audit(_input(pid), now=lambda: FIXED_NOW))
        for pid in PACKAGES
    }


@pytest.fixture(scope="module")
def gold() -> dict[str, dict[str, Any]]:
    return {pid: json.loads((d / "y_gold.json").read_text()) for pid, d in PACKAGES.items()}


def _by_id(result: ComplianceAgentResult) -> dict[str, ClauseAuditResult]:
    return {r.requirement_id: r for r in result.report.results}


def _real_doc_ids(package_dir: Path) -> set[str]:
    """Doc IDs are file stems (contract J11) of the package's PDFs and IFC files."""
    return {p.stem for p in package_dir.rglob("*") if p.suffix in {".pdf", ".ifc"}}


# --- Package A ---------------------------------------------------------------


def test_package_a_apex_all_pass(audits: dict[str, ComplianceAgentResult]) -> None:
    apex = [
        r
        for r in audits["package_a_switchgear"].report.results
        if r.requirement_id.startswith("VEND-APEX-001::")
    ]
    assert len(apex) == 4
    assert {r.verdict for r in apex} == {Verdict.PASS}


def test_package_a_voltcore_sccr_and_busbar_fail(
    audits: dict[str, ComplianceAgentResult],
) -> None:
    results = _by_id(audits["package_a_switchgear"])
    sccr = results["VEND-VOLTCORE-002::RFI-104-R1"]
    assert sccr.verdict == Verdict.FAIL
    assert sccr.claimed_value == 65.0
    assert sccr.required_value == 100.0
    busbar = results["VEND-VOLTCORE-002::26-2413-2.3.A"]
    assert busbar.verdict == Verdict.FAIL
    assert busbar.claimed_value == "Aluminum"
    assert busbar.required_value == ["Copper"]


def test_package_a_superseded_sccr_clause_produces_no_results(
    audits: dict[str, ComplianceAgentResult],
) -> None:
    result = audits["package_a_switchgear"]
    assert not [r for r in result.report.results if r.requirement_id.endswith("::26-2413-2.2.B")]
    sccr = result.governing["sccr"]
    assert sccr.winning_requirement.requirement_id == "RFI-104-R1"
    assert [s.requirement_id for s in sccr.superseded_requirements] == ["26-2413-2.2.B"]


def test_package_a_quantity_change(audits: dict[str, ComplianceAgentResult]) -> None:
    assert audits["package_a_switchgear"].quantity_changes_by_class() == {
        "IfcElectricDistributionBoard": (2, 3)
    }


@pytest.mark.parametrize("package_id", list(PACKAGES))
def test_requirement_ids_and_citations(
    audits: dict[str, ComplianceAgentResult], package_id: str
) -> None:
    result = audits[package_id]
    vendor_ids = {q.vendor_id for q in result.evidence.manifest.vendor_quotes}
    comparison = result.bim_comparison
    assert comparison is not None and comparison.latest_snapshots is not None
    guids = {s.ifc_guid for s in comparison.latest_snapshots}
    clauses = {g.winning_requirement.requirement_id for g in result.governing.values()}
    real = _real_doc_ids(PACKAGES[package_id])
    assert result.report.results
    for r in result.report.results:
        subject, sep, clause = r.requirement_id.partition("::")
        assert sep and "::" not in clause
        assert subject in vendor_ids | guids
        assert clause in clauses
        assert r.citations, r.requirement_id
        assert {c.doc_id for c in r.citations} <= real, r.requirement_id


# --- Package B ---------------------------------------------------------------


def test_package_b_ch3_missing_capacity_alert_keeps_guid(
    audits: dict[str, ComplianceAgentResult],
) -> None:
    alert = _by_id(audits["package_b_chiller_ood"])[f"{CH3_GUID}::23-6416-2.2.A"]
    assert alert.verdict == Verdict.ALERT
    assert alert.claimed_value is None  # never 0
    assert any(c.ifc_guid == CH3_GUID and c.source_type == "ifc_bim" for c in alert.citations)


def test_package_b_boreal_kw_th_converted_and_original_preserved(
    audits: dict[str, ComplianceAgentResult],
) -> None:
    boreal = _by_id(audits["package_b_chiller_ood"])["VEND-BOREAL-102::23-6416-2.2.A"]
    assert boreal.verdict == Verdict.PASS
    assert boreal.unit_normalized is True
    assert boreal.claimed_value == pytest.approx(1000.0)
    assert "3516.8 kW_th" in boreal.rationale


def test_package_b_cascade_flow_fails_under_rfi(audits: dict[str, ComplianceAgentResult]) -> None:
    result = audits["package_b_chiller_ood"]
    flow = result.governing["chilled_water_flow"]
    assert flow.winning_requirement.requirement_id == "RFI-209-R1"
    cascade = _by_id(result)["VEND-CASCADE-103::RFI-209-R1"]
    assert cascade.verdict == Verdict.FAIL
    assert cascade.claimed_value == 2300.0
    assert "governing clause RFI-209-R1" in cascade.rationale
    assert not [r for r in result.report.results if r.requirement_id.endswith("::23-6416-2.2.B")]


# --- y_gold parity -----------------------------------------------------------


@pytest.mark.parametrize("package_id", list(PACKAGES))
def test_compliance_matches_y_gold(
    audits: dict[str, ComplianceAgentResult],
    gold: dict[str, dict[str, Any]],
    package_id: str,
) -> None:
    actual = {
        r.requirement_id: r.model_dump(mode="json") for r in audits[package_id].report.results
    }
    expected = {g["requirement_id"]: g for g in gold[package_id]["compliance"]}
    assert set(actual) == set(expected)  # no missing and no extra results
    for rid, g in expected.items():
        a = actual[rid]
        assert a["verdict"] == g["expected_verdict"], rid
        assert a["claimed_value"] == g["claimed_value"], rid
        assert a["unit_normalized"] == g["unit_normalized"], rid
        assert a["required_value"] == g["required_value"], rid
        # citation_doc_ids is the minimum provenance set (DATASET_CONTRACT.md section J).
        assert set(g["citation_doc_ids"]) <= {c["doc_id"] for c in a["citations"]}, rid


@pytest.mark.parametrize("package_id", list(PACKAGES))
def test_bim_deltas_match_y_gold(
    audits: dict[str, ComplianceAgentResult],
    gold: dict[str, dict[str, Any]],
    package_id: str,
) -> None:
    result = audits[package_id]
    actual = {d.ifc_guid: d.model_dump(mode="json") for d in result.bim_deltas}
    expected = {g["ifc_guid"]: g for g in gold[package_id]["bim_diffs"]}
    assert set(actual) == set(expected)
    assert result.bim_comparison is not None
    for guid, g in expected.items():
        a = actual[guid]
        assert a["change_types"] == g["change_types"], guid
        assert a["property_changes"] == g["property_changes"], guid
        assert a["revision_from"] == result.bim_comparison.previous_revision_id
        assert a["revision_to"] == result.bim_comparison.latest_revision_id


# --- Epistemic firewall / curated ContextTuple (Requirement 8) ---------------


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _strings(k)
            yield from _strings(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _strings(v)


@pytest.mark.parametrize("package_id", list(PACKAGES))
def test_requirement_context_is_curated(
    audits: dict[str, ComplianceAgentResult], package_id: str
) -> None:
    result = audits[package_id]
    manifest = result.evidence.manifest
    call = next(c for c in result.llm_calls if c.label == "requirements")
    context = call.context
    assert context == build_requirement_context(manifest)
    assert context.allowed_tools == []
    assert context.model_tier == "fast_extract"
    curated = context.curated_context
    assert set(curated) == {"task", "package_id", "columns", "documents", "rows"}
    req_doc_ids = {d.doc_id for d in manifest.requirement_documents}
    assert {d["doc_id"] for d in curated["documents"]} == req_doc_ids
    assert len(curated["rows"]) == len(requirement_schedule_rows(manifest))
    for row in curated["rows"]:
        assert set(row) == {"row_ref", "doc_id", "page_no", "row_idx", "cells"}
        assert row["doc_id"] in req_doc_ids
        assert list(row["cells"]) == list(REQUIREMENT_SCHEDULE_HEADER)
    for text in _strings(curated):
        assert len(text) <= MAX_CURATED_TEXT, text[:80]
        assert "\n" not in text  # no page-text quotes


def test_check_drafts_rejects_invented_row_and_altered_value(
    audits: dict[str, ComplianceAgentResult],
) -> None:
    manifest = audits["package_a_switchgear"].evidence.manifest
    rows = {r.row_ref: r for r in requirement_schedule_rows(manifest)}
    drafts = _RequirementDrafts.model_validate(
        requirement_drafts_fixture(build_requirement_context(manifest))
    ).requirements

    def check(items: list[Any]) -> list[str]:
        return _check_drafts(items, rows, ca._REQUIREMENT_FIELDS, "requirements", check_doc_id=True)

    assert check(drafts) == []
    invented = drafts[0].model_copy(update={"row_ref": "RFI_104_Addendum:p9:r99"})
    assert check([invented, *drafts[1:]]) == [
        "requirements[0].row_ref is not a row of the curated context"
    ]
    altered = drafts[0].model_copy(update={"required_value_text": "65"})
    problems = check([altered, *drafts[1:]])
    assert problems == [
        "requirements[0].required_value_text differs from the row's 'Required Value' cell"
    ]


# --- Extraction-failure path: MANUAL_CHECK, never a guess --------------------


def _patched_fixture(
    real: Callable[[ContextTuple], dict[str, Any]],
    edit: Callable[[ContextTuple, dict[str, Any]], None],
) -> Callable[[ContextTuple], dict[str, Any]]:
    def fixture(context: ContextTuple) -> dict[str, Any]:
        out = real(context)
        edit(context, out)
        return out

    return fixture


async def test_altered_vendor_declaration_gives_manual_check(
    audits: dict[str, ComplianceAgentResult], monkeypatch: pytest.MonkeyPatch
) -> None:
    baseline = audits["package_a_switchgear"]

    def alter(context: ContextTuple, out: dict[str, Any]) -> None:
        if context.curated_context["vendor_id"] == "VEND-APEX-001":
            out["declarations"][0]["declared_value_text"] = "999"  # rejected by evidence check

    monkeypatch.setattr(
        ca, "declaration_drafts_fixture", _patched_fixture(ca.declaration_drafts_fixture, alter)
    )
    result = await run_compliance_audit(
        _input("package_a_switchgear", manifest=baseline.evidence.manifest), now=lambda: FIXED_NOW
    )
    before, after = _by_id(baseline), _by_id(result)
    assert set(after) == set(before)
    apex = {rid: r for rid, r in after.items() if rid.startswith("VEND-APEX-001::")}
    assert len(apex) == 4
    for r in apex.values():
        assert r.verdict == Verdict.MANUAL_CHECK
        assert r.claimed_value is None
        assert r.citations
    for rid, r in after.items():
        if rid not in apex:
            assert r.verdict == before[rid].verdict, rid


async def test_untranscribed_requirement_row_gives_manual_check(
    audits: dict[str, ComplianceAgentResult], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dropping the governing RFI SCCR row must not let the superseded 65 kA clause
    produce PASS / FAIL verdicts: the sccr parameter becomes MANUAL_CHECK."""
    baseline = audits["package_a_switchgear"]

    def drop(context: ContextTuple, out: dict[str, Any]) -> None:
        out["requirements"] = [d for d in out["requirements"] if d["clause_id"] != "RFI-104-R1"]

    monkeypatch.setattr(
        ca, "requirement_drafts_fixture", _patched_fixture(ca.requirement_drafts_fixture, drop)
    )
    result = await run_compliance_audit(
        _input("package_a_switchgear", manifest=baseline.evidence.manifest), now=lambda: FIXED_NOW
    )
    assert "sccr" in result.untrusted_parameters
    sccr = [r for r in result.report.results if r.requirement_id.endswith("::26-2413-2.2.B")]
    assert sccr
    assert {r.verdict for r in sccr} == {Verdict.MANUAL_CHECK}
    assert not [r for r in result.report.results if r.requirement_id.endswith("::RFI-104-R1")]
    before = _by_id(baseline)
    for r in result.report.results:
        if r not in sccr:
            assert r.verdict == before[r.requirement_id].verdict, r.requirement_id


# --- Generic OOD: no package-specific literals in the agent code -------------

PACKAGE_LITERALS = (
    "hyperion",
    "titan",
    "vend-",
    "apex",
    "voltcore",
    "meridian",
    "nexus",
    "glacier",
    "boreal",
    "cascade",
)


# Exact tokens allowed per module. ``VENDOR_ID_PREFIX = "VEND-"`` is the vendor-ID format
# shared by every package (quote classification), not a package- or vendor-specific branch.
ALLOWED_TOKENS: dict[str, frozenset[str]] = {
    package_evidence.__name__: frozenset({'"VEND-"'}),
}


def _docstring_starts(tree: ast.Module) -> set[tuple[int, int]]:
    starts: set[tuple[int, int]] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                starts.add((body[0].lineno, body[0].col_offset))
    return starts


def _code_tokens(source: str) -> Iterator[tokenize.TokenInfo]:
    """NAME / string tokens outside comments and docstrings."""
    docstrings = _docstring_starts(ast.parse(source))
    kinds = {tokenize.NAME, tokenize.STRING}
    for name in ("FSTRING_MIDDLE", "TSTRING_MIDDLE"):
        if hasattr(tokenize, name):
            kinds.add(getattr(tokenize, name))
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type == tokenize.STRING and tok.start in docstrings:
            continue
        if tok.type in kinds:
            yield tok


@pytest.mark.parametrize("module", [ca, package_evidence], ids=lambda m: m.__name__)
def test_agent_code_has_no_package_specific_literals(module: Any) -> None:
    source = Path(module.__file__).read_text()
    allowed = ALLOWED_TOKENS.get(module.__name__, frozenset())
    hits = [
        (tok.start[0], tok.string)
        for tok in _code_tokens(source)
        if tok.string not in allowed
        and any(word in tok.string.lower() for word in PACKAGE_LITERALS)
    ]
    assert hits == []
