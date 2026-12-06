"""Dataset generation tests (Spec 2 task 8).

The generator (``data/generate_datasets.py``) is loaded as a module from its file path
(``data/`` is not a package) and run into pytest temp dirs, never into the committed
``data/`` tree. Every artifact is then checked with the Spec 1 ingestion modules and
repositories that consume it at runtime.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pdfplumber
import pytest

from aegis_procure.config import AegisSettings, enforce_airgap_guard
from aegis_procure.contracts import BimChangeType, BimElementSnapshot
from aegis_procure.ingestion.docling_parser import parse_pdf
from aegis_procure.ingestion.ifc_bridge import diff_revisions, extract_all_snapshots, load_ifc
from aegis_procure.solvers.bid_accounting import SqliteCwicrRepository

REPO_ROOT = Path(__file__).resolve().parents[1]
GENERATOR_PATH = REPO_ROOT / "data" / "generate_datasets.py"
GENERATOR_MODULE_NAME = "generate_datasets"


def _load_generator() -> ModuleType:
    """Import ``data/generate_datasets.py`` by path (registered so dataclasses resolve)."""
    if GENERATOR_MODULE_NAME in sys.modules:
        return sys.modules[GENERATOR_MODULE_NAME]
    spec = importlib.util.spec_from_file_location(GENERATOR_MODULE_NAME, GENERATOR_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[GENERATOR_MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module


gen = _load_generator()

EXPECTED = gen.expected_artifacts()
IFC_ARTIFACTS = tuple(rel for rel in EXPECTED if rel.endswith(".ifc"))
PDF_ARTIFACTS = tuple(rel for rel in EXPECTED if rel.endswith(".pdf"))
PACKAGES = (gen.PACKAGE_A_DIRNAME, gen.PACKAGE_B_DIRNAME)
ALL_VENDOR_IDS = {
    gen.VENDOR_APEX,
    gen.VENDOR_VOLTCORE,
    gen.VENDOR_MERIDIAN,
    gen.VENDOR_NEXUS,
    gen.VENDOR_GLACIER,
    gen.VENDOR_BOREAL,
    gen.VENDOR_CASCADE,
}
EXPECTED_OEM_SKUS = {
    "EATON-MAGNUM-PXR",
    "EATON-POW-R-LINE-C",
    "SCHNEIDER-MASTERPACT-MTZ",
    "SCHNEIDER-QED-2",
    "ABB-RELIAGEAR-SG",
    "ABB-EMAX-2",
    "TRANE-CENTRAVAC",
    "YORK-YK",
}
# Literal pin: the planted missing-capacity chiller GUID must never drift (Req 1.4, 6.4).
PKG_B_CH3_GUID_LITERAL = "1U71FRTAPHGPV0j8ZbysPy"


def _strict_settings() -> AegisSettings:
    return AegisSettings(_env_file=None, aegis_airgap_strict=True)


def _generate(output_dir: Path) -> Any:
    """Run the generator in-process under the strict air-gap guard (Req 1.11)."""
    with enforce_airgap_guard(_strict_settings()):
        return gen.main(output_dir)


def _sha1_map(output_dir: Path) -> dict[str, str]:
    return {rel: gen.sha1_file(output_dir / rel) for rel in EXPECTED}


def _assert_reproduced(candidate: Path, reference: Path) -> None:
    """Req 1.3: every artifact (IFC, PDF, JSON, SQLite) is byte-identical (SHA-1)."""
    assert _sha1_map(candidate) == _sha1_map(reference)


def _files_on_disk(output_dir: Path) -> set[str]:
    return {p.relative_to(output_dir).as_posix() for p in output_dir.rglob("*") if p.is_file()}


def _snapshots(path: Path) -> list[BimElementSnapshot]:
    return extract_all_snapshots(load_ifc(path), path.stem)


def _props(snap: BimElementSnapshot, pset: str) -> dict[str, Any]:
    return {p.name: p.value for p in snap.property_sets[pset]}


def _by_class(snaps: list[BimElementSnapshot], ifc_class: str) -> dict[str, BimElementSnapshot]:
    return {s.ifc_guid: s for s in snaps if s.ifc_class == ifc_class}


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        AEGIS_MODE="airgapped", AEGIS_AIRGAP_STRICT="1", AEGIS_LLM_BACKEND="deterministic_test"
    )
    return env


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(GENERATOR_PATH), *args],
        cwd=REPO_ROOT,
        env=_subprocess_env(),
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


@pytest.fixture(scope="session")
def generation(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Any]:
    """Primary generated dataset: (output_dir, GenerationReport)."""
    out = tmp_path_factory.mktemp("datasets_primary")
    return out, _generate(out)


@pytest.fixture(scope="session")
def out_dir(generation: tuple[Path, Any]) -> Path:
    return generation[0]


@pytest.fixture(scope="session")
def primary_sha1(out_dir: Path) -> dict[str, str]:
    return _sha1_map(out_dir)


@pytest.fixture(scope="session")
def gold(out_dir: Path) -> dict[str, dict[str, Any]]:
    return {pkg: _load_json(out_dir / pkg / gen.Y_GOLD_FILENAME) for pkg in PACKAGES}


# ---------------------------------------------------------------------------
# Req 1.1, 1.8: artifacts exist and validate
# ---------------------------------------------------------------------------


def test_req_1_1_all_expected_artifacts_written(generation: tuple[Path, Any]) -> None:
    out, report = generation
    for name in gen.TOP_LEVEL_ARTIFACTS:
        assert (out / name).is_file(), name
    for pkg in PACKAGES:
        assert (out / pkg).is_dir(), pkg
    missing = [rel for rel in EXPECTED if not (out / rel).is_file()]
    assert missing == []
    assert sorted(report.artifacts_written) == sorted(EXPECTED)
    assert report.artifact_counts == {"IFC": 4, "PDF": 11, "SQLite": 1, "JSON": 6, "MD": 1}
    # Req 1.12: only the two oracles are derived; everything else is a raw source record.
    derived = {rel for rel, role in report.artifact_roles.items() if role == "derived"}
    assert derived == {f"{pkg}/{gen.Y_GOLD_FILENAME}" for pkg in PACKAGES}


def test_req_1_8_validate_outputs_reports_no_problems(
    generation: tuple[Path, Any], primary_sha1: dict[str, str]
) -> None:
    out, report = generation
    assert report.validation_failures == []
    revalidated = gen.validate_outputs(out)
    assert revalidated.validation_failures == []
    assert sorted(revalidated.artifacts_validated) == sorted(EXPECTED)
    assert revalidated.artifact_sha1 == primary_sha1


def test_req_1_8_validate_only_detects_missing_ifc(
    out_dir: Path, tmp_path: Path, primary_sha1: dict[str, str]
) -> None:
    corrupted = tmp_path / "corrupted"
    shutil.copytree(out_dir, corrupted)
    removed = f"{gen.PACKAGE_A_DIRNAME}/{gen.PKG_A_IFC_REV_B_FILENAME}"
    (corrupted / removed).unlink()

    problems = gen.validate_outputs(corrupted).validation_failures
    assert f"{removed}: missing" in problems
    with pytest.raises(gen.DatasetValidationError):
        gen.main(corrupted, validate_only=True)

    result = _run_cli("--output-dir", str(corrupted), "--validate-only")
    assert result.returncode != 0
    assert f"{removed}: missing" in result.stderr
    # --validate-only never writes: the deleted file stays deleted, the rest is untouched.
    assert not (corrupted / removed).exists()
    for rel, digest in primary_sha1.items():
        if rel != removed:
            assert gen.sha1_file(corrupted / rel) == digest, rel


# ---------------------------------------------------------------------------
# Req 1.3, 1.7: reproducibility and idempotent reruns
# ---------------------------------------------------------------------------


def test_req_1_3_fresh_dir_generation_is_reproduced(tmp_path: Path, out_dir: Path) -> None:
    fresh = tmp_path / "fresh"
    report = _generate(fresh)
    assert report.validation_failures == []
    _assert_reproduced(fresh, out_dir)


def test_req_1_3_1_7_rerun_same_dir_is_reproduced_without_duplicates(
    tmp_path: Path, out_dir: Path
) -> None:
    target = tmp_path / "rerun"
    _generate(target)
    snapshot = tmp_path / "rerun_first"
    shutil.copytree(target, snapshot)
    _generate(target)
    _assert_reproduced(target, snapshot)
    _assert_reproduced(target, out_dir)
    assert _files_on_disk(target) == set(EXPECTED)
    with sqlite3.connect(target / gen.CWICR_DB_FILENAME) as conn:
        (count,) = conn.execute("SELECT COUNT(*) FROM cwicr_rates").fetchone()
    assert count == len(gen.CWICR_RATES)


def test_req_1_1_cli_entrypoint_writes_nothing_to_stdout(tmp_path: Path, out_dir: Path) -> None:
    target = tmp_path / "cli"
    result = _run_cli("--output-dir", str(target))
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    _assert_reproduced(target, out_dir)


# ---------------------------------------------------------------------------
# Req 1.9, 5.1, 6.1: IFC files reopen through Spec 1 ingestion
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rel", IFC_ARTIFACTS)
def test_req_1_9_ifc_reopens_with_spec1_bridge(out_dir: Path, rel: str) -> None:
    path = out_dir / rel
    model = load_ifc(path)
    assert model.schema == "IFC4"
    snaps = extract_all_snapshots(model, path.stem)
    assert snaps
    assert all(s.revision_id == path.stem for s in snaps)


def test_req_5_1_package_a_board_revisions(out_dir: Path) -> None:
    pkg = out_dir / gen.PACKAGE_A_DIRNAME
    rev_a = _by_class(_snapshots(pkg / gen.PKG_A_IFC_REV_A_FILENAME), gen.PKG_A_BOARD_CLASS)
    rev_b = _by_class(_snapshots(pkg / gen.PKG_A_IFC_REV_B_FILENAME), gen.PKG_A_BOARD_CLASS)

    assert len(rev_a) == 2
    assert len(rev_b) == 3
    for snap in rev_a.values():
        ratings = _props(snap, gen.PSET_ELECTRICAL_RATINGS)
        assert ratings["sccr"] == 65.0
        assert ratings["busbar_material"] == "Copper"
    for snap in rev_b.values():
        assert _props(snap, gen.PSET_ELECTRICAL_RATINGS)["sccr"] == 100.0
    # Req 5.4, 5.5: persisting boards keep their GUIDs; the new one is distinct and in 2B.
    assert set(rev_a) == {gen.PKG_A_GUID_SWGR_1, gen.PKG_A_GUID_SWGR_2}
    assert set(rev_b) - set(rev_a) == {gen.PKG_A_GUID_SWGR_3}
    assert rev_b[gen.PKG_A_GUID_SWGR_3].room == gen.PKG_A_ROOM_2B


def test_req_5_1_package_a_diff_revisions(out_dir: Path) -> None:
    pkg = out_dir / gen.PACKAGE_A_DIRNAME
    deltas = diff_revisions(
        pkg / gen.PKG_A_IFC_REV_A_FILENAME,
        pkg / gen.PKG_A_IFC_REV_B_FILENAME,
        gen.PKG_A_IFC_REV_A_DOC_ID,
        gen.PKG_A_IFC_REV_B_DOC_ID,
    )
    by_guid = {d.ifc_guid: d for d in deltas}
    added = {d.ifc_guid for d in deltas if BimChangeType.ADDED in d.change_types}
    assert added == {gen.PKG_A_GUID_SWGR_3}
    assert by_guid[gen.PKG_A_GUID_SWGR_3].new_ifc_class == gen.PKG_A_BOARD_CLASS
    sccr_key = f"{gen.PSET_ELECTRICAL_RATINGS}.sccr"
    for guid in (gen.PKG_A_GUID_SWGR_1, gen.PKG_A_GUID_SWGR_2):
        delta = by_guid[guid]
        assert BimChangeType.PROPERTY_MODIFIED in delta.change_types
        assert tuple(delta.property_changes[sccr_key]) == (65.0, 100.0)


def test_req_6_1_package_b_chillers_and_missing_capacity(out_dir: Path) -> None:
    pkg = out_dir / gen.PACKAGE_B_DIRNAME
    rev_a = _by_class(_snapshots(pkg / gen.PKG_B_IFC_REV_A_FILENAME), gen.PKG_B_CHILLER_CLASS)
    rev_b = _by_class(_snapshots(pkg / gen.PKG_B_IFC_REV_B_FILENAME), gen.PKG_B_CHILLER_CLASS)

    assert gen.PKG_B_GUID_CH_3 == PKG_B_CH3_GUID_LITERAL
    assert set(rev_a) == {gen.PKG_B_GUID_CH_1, gen.PKG_B_GUID_CH_2}
    assert set(rev_b) == set(rev_a) | {PKG_B_CH3_GUID_LITERAL}
    assert all(gen.PSET_CHILLER_CAPACITY in s.property_sets for s in rev_a.values())

    # Req 6.2: exactly one chiller lacks the capacity pset, and it is CH-3.
    missing = [g for g, s in rev_b.items() if gen.PSET_CHILLER_CAPACITY not in s.property_sets]
    assert missing == [PKG_B_CH3_GUID_LITERAL]
    assert gen.PSET_CHILLER_PERFORMANCE in rev_b[PKG_B_CH3_GUID_LITERAL].property_sets

    # Req 6.5: unit challenge is stored literally (Tons/GPM on CH-1, kW_th/L/s on CH-2).
    ch1 = _props(rev_b[gen.PKG_B_GUID_CH_1], gen.PSET_CHILLER_CAPACITY)
    ch2 = _props(rev_b[gen.PKG_B_GUID_CH_2], gen.PSET_CHILLER_CAPACITY)
    ch2_flow = _props(rev_b[gen.PKG_B_GUID_CH_2], gen.PSET_CHILLER_PERFORMANCE)
    assert (ch1["cooling_capacity"], ch1["cooling_capacity_unit"]) == (1000.0, "Tons")
    assert (ch2["cooling_capacity"], ch2["cooling_capacity_unit"]) == (3516.8, "kW_th")
    assert (ch2_flow["chilled_water_flow"], ch2_flow["chilled_water_flow_unit"]) == (
        151.42,
        "L/s",
    )


# ---------------------------------------------------------------------------
# Req 1.10: PDFs carry extractable text and tables
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rel", PDF_ARTIFACTS)
def test_req_1_10_pdf_has_extractable_text_and_tables(out_dir: Path, rel: str) -> None:
    path = out_dir / rel
    citations = parse_pdf(path, airgap_strict=True)
    with pdfplumber.open(path) as pdf:
        page_count = len(pdf.pages)
    assert page_count >= 1
    assert {c.doc_id for c in citations} == {path.stem}
    text_pages = {c.page_no for c in citations if c.source_type == "pdf_text"}
    assert text_pages == set(range(1, page_count + 1))
    assert any(c.source_type == "pdf_table" for c in citations)


# ---------------------------------------------------------------------------
# Req 2.8 (and 2.4-2.6): CWICR SQLite database
# ---------------------------------------------------------------------------


def test_req_2_8_cwicr_lookup_by_id(out_dir: Path) -> None:
    repo = SqliteCwicrRepository(out_dir / gen.CWICR_DB_FILENAME)
    assert gen.CWICR_RATES
    for row in gen.CWICR_RATES:
        assert row.cwicr_id.startswith("AEGIS-CWICR-")
        rate = repo.lookup(row.cwicr_id)
        assert rate is not None, row.cwicr_id
        assert rate.cwicr_id == row.cwicr_id
        assert rate.unit == row.unit
        assert rate.unit_cost_usd == row.unit_cost_usd
    assert repo.lookup(gen.CWICR_UNKNOWN_ID_PROBE) is None


def test_req_2_4_cwicr_schema_meta_and_derived_ids(out_dir: Path) -> None:
    with sqlite3.connect(out_dir / gen.CWICR_DB_FILENAME) as conn:
        meta = dict(conn.execute("SELECT key, value FROM schema_meta").fetchall())
        native_flags = {v for (v,) in conn.execute("SELECT is_source_native_id FROM cwicr_rates")}
    assert meta["schema_version"] == gen.CWICR_SCHEMA_VERSION
    assert meta["source_url"] == gen.CWICR_SOURCE_URL
    assert native_flags == {0}


# ---------------------------------------------------------------------------
# OEM catalog and vendor registry (JSON knowledge bases)
# ---------------------------------------------------------------------------


def test_oem_catalog_families_and_verification_split(out_dir: Path) -> None:
    catalog = _load_json(out_dir / gen.OEM_CATALOG_FILENAME)
    families = catalog["families"]
    assert len(families) == 8
    assert {f["oem_sku"] for f in families} == EXPECTED_OEM_SKUS
    for family in families:
        verified = set(family["verified_attributes"])
        unverified = set(family["unverified_attributes"])
        assert verified.isdisjoint(unverified), family["oem_sku"]


def test_vendor_registry_disclosure_vendors_and_nexus_conflict(out_dir: Path) -> None:
    registry = _load_json(out_dir / gen.VENDOR_REGISTRY_FILENAME)
    assert registry["disclosure"] == gen.VENDOR_REGISTRY_DISCLOSURE
    assert "SYNTHETIC" in registry["disclosure"]
    vendors = {v["vendor_id"]: v for v in registry["vendors"]}
    assert set(vendors) == ALL_VENDOR_IDS

    nexus = vendors[gen.VENDOR_NEXUS]
    assert nexus["osha_evidence_present"] is None
    assert nexus["conflicting_evidence"] is True
    reported = {d["reported_value"] for d in nexus["conflict_detail"]}
    assert reported == {True, False}  # conflict preserved, not resolved


# ---------------------------------------------------------------------------
# Req 5.14, 6.10: y_gold.json oracles
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("pkg", PACKAGES)
def test_req_5_14_6_10_y_gold_structure(gold: dict[str, dict[str, Any]], pkg: str) -> None:
    oracle = gold[pkg]
    assert set(oracle) == gen.Y_GOLD_TOP_LEVEL_FIELDS
    assert oracle["schema_version"] == gen.Y_GOLD_SCHEMA_VERSION
    assert oracle["oracle_notice"] == gen.Y_GOLD_ORACLE_NOTICE
    assert oracle["package_id"] == pkg
    assert oracle["generation_method"] == "scenario_definition"
    for section in (
        "compliance",
        "bim_diffs",
        "bid_lines",
        "cwicr_adjustments",
        "quantity_reconciliation",
        "landed_cost",
        "schedule",
        "prequal",
        "precedence",
        "equivalents",
    ):
        assert oracle[section], f"{pkg}: empty {section}"
    assert oracle["hcail"]["package_decision"]
    for entry in oracle["compliance"]:
        assert entry["requirement_id"] == f"{entry['subject_id']}::{entry['clause_id']}"


@pytest.mark.parametrize("pkg", PACKAGES)
def test_req_5_14_6_10_y_gold_provenance_resolves(
    out_dir: Path, gold: dict[str, dict[str, Any]], pkg: str
) -> None:
    provenance = gold[pkg]["required_provenance"]
    artifact_stems = {
        Path(rel).stem for rel in EXPECTED if rel.startswith(f"{pkg}/") or "/" not in rel
    }
    assert set(provenance["doc_ids"]) <= artifact_stems
    cited = {d for e in gold[pkg]["compliance"] for d in e["citation_doc_ids"]}
    assert cited <= set(provenance["doc_ids"])

    ifc_guids = {
        s.ifc_guid
        for rel in IFC_ARTIFACTS
        if rel.startswith(f"{pkg}/")
        for s in _snapshots(out_dir / rel)
    }
    assert provenance["ifc_guids"]
    assert set(provenance["ifc_guids"]) <= ifc_guids

    repo = SqliteCwicrRepository(out_dir / gen.CWICR_DB_FILENAME)
    assert provenance["cwicr_ids"]
    assert all(repo.lookup(cid) is not None for cid in provenance["cwicr_ids"])

    catalog = _load_json(out_dir / gen.OEM_CATALOG_FILENAME)
    assert provenance["oem_skus"]
    assert set(provenance["oem_skus"]) <= {f["oem_sku"] for f in catalog["families"]}


def test_req_5_14_package_a_headline_labels(gold: dict[str, dict[str, Any]]) -> None:
    oracle = gold[gen.PACKAGE_A_DIRNAME]
    assert oracle["hcail"]["recommended_vendor_id"] == gen.VENDOR_APEX
    assert oracle["hcail"]["package_decision"] == "RECOMMEND_AWARD"
    landed = {e["vendor_id"]: e for e in oracle["landed_cost"]}
    assert landed[gen.VENDOR_VOLTCORE]["true_landed_cost_usd"] == 1_662_100.0
    assert landed[gen.VENDOR_NEXUS]["unresolved_line_ids"] == [gen.PKG_A_ITEM_BUSWAY_TAP_BOX]


def test_req_6_10_package_b_headline_labels(gold: dict[str, dict[str, Any]]) -> None:
    oracle = gold[gen.PACKAGE_B_DIRNAME]
    compliance = {e["requirement_id"]: e for e in oracle["compliance"]}
    ch3_capacity = compliance[f"{PKG_B_CH3_GUID_LITERAL}::{gen.PKG_B_CLAUSE_COOLING_CAPACITY}"]
    assert ch3_capacity["expected_verdict"] == "ALERT"
    assert ch3_capacity["claimed_value"] is None  # missing, never treated as zero
    assert oracle["hcail"]["package_decision"] == "ESCALATE_MANUAL_CHECK"
    assert oracle["hcail"]["recommended_vendor_id"] is None
