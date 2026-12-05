"""Ingestion tests.

Sections are delimited by banner comments so they can be appended independently.
"""

# ===========================================================================
# SECTION: IFC fixtures (task 9.3)
# ===========================================================================
from __future__ import annotations

import uuid
from pathlib import Path

import ifcopenshell
import ifcopenshell.api
import ifcopenshell.guid
import pytest

from aegis_procure.ingestion.ifc_bridge import extract_all_snapshots, load_ifc

_GUID_NAMESPACE = uuid.UUID("6f1d2c1e-0000-4000-8000-a3615000a3d1")


def _stable_guid(key: str) -> str:
    """Deterministic IFC GlobalId derived from a key, identical across builds."""
    return ifcopenshell.guid.compress(uuid.uuid5(_GUID_NAMESPACE, key).hex)


def _build_switchgear_ifc(
    path: Path,
    *,
    assembly_count: int,
    sccr_ka: float,
    revision_id: str,
    sccr_overrides: dict[str, float] | None = None,
) -> dict[str, str]:
    """Write a minimal IFC4 model with ``assembly_count`` switchgear boards.

    Every entity gets a GlobalId derived deterministically from its name
    (``_stable_guid``), so the project/site/building/storey and boards named
    ``SWGR-1``..``SWGR-n`` keep the same GUIDs in every build. A board that
    exists in both revisions therefore shares its GUID; a board with a new
    name (e.g. ``SWGR-3``) gets a new GUID. ``sccr_overrides`` maps board name
    to SCCR for per-board values. Returns ``{name: GlobalId}`` for the boards.
    """
    overrides = sccr_overrides or {}
    model = ifcopenshell.api.run("project.create_file", version="IFC4")
    project = ifcopenshell.api.run(
        "root.create_entity", model, ifc_class="IfcProject", name=f"Project {revision_id}"
    )
    ifcopenshell.api.run("unit.assign_unit", model)
    site = ifcopenshell.api.run("root.create_entity", model, ifc_class="IfcSite", name="Site")
    building = ifcopenshell.api.run(
        "root.create_entity", model, ifc_class="IfcBuilding", name="Building"
    )
    storey = ifcopenshell.api.run(
        "root.create_entity", model, ifc_class="IfcBuildingStorey", name="Level 1"
    )
    ifcopenshell.api.run("aggregate.assign_object", model, products=[site], relating_object=project)
    ifcopenshell.api.run(
        "aggregate.assign_object", model, products=[building], relating_object=site
    )
    ifcopenshell.api.run(
        "aggregate.assign_object", model, products=[storey], relating_object=building
    )
    project.Name = "Project"  # revision-independent so it never shows up in a diff
    for entity in (project, site, building, storey):
        entity.GlobalId = _stable_guid(f"{entity.is_a()}:{entity.Name}")

    guids: dict[str, str] = {}
    for i in range(1, assembly_count + 1):
        name = f"SWGR-{i}"
        board = ifcopenshell.api.run(
            "root.create_entity",
            model,
            ifc_class="IfcElectricDistributionBoard",
            name=name,
        )
        board.GlobalId = _stable_guid(f"IfcElectricDistributionBoard:{name}")
        ifcopenshell.api.run(
            "spatial.assign_container", model, products=[board], relating_structure=storey
        )
        pset = ifcopenshell.api.run("pset.add_pset", model, product=board, name="Pset_Switchgear")
        ifcopenshell.api.run(
            "pset.edit_pset",
            model,
            pset=pset,
            properties={"SCCR_kA": float(overrides.get(name, sccr_ka))},
        )
        guids[name] = board.GlobalId

    model.write(str(path))
    return guids


@pytest.fixture
def revision_a_path(tmp_path: Path) -> Path:
    """Revision A: 2 switchgear assemblies (SWGR-1, SWGR-2) at 65 kA SCCR."""
    path = tmp_path / "revision_a.ifc"
    _build_switchgear_ifc(path, assembly_count=2, sccr_ka=65.0, revision_id="A")
    return path


@pytest.fixture
def revision_b_path(tmp_path: Path) -> Path:
    """Revision B: 3 assemblies at 100 kA. SWGR-1/2 reuse Revision A GUIDs
    (SCCR 65 -> 100); SWGR-3 is new."""
    path = tmp_path / "revision_b.ifc"
    _build_switchgear_ifc(path, assembly_count=3, sccr_ka=100.0, revision_id="B")
    return path


def test_fixtures_produce_valid_ifc_files(revision_a_path: Path, revision_b_path: Path):
    for path, count, sccr in ((revision_a_path, 2, 65.0), (revision_b_path, 3, 100.0)):
        assert path.is_file() and path.stat().st_size > 0
        model = load_ifc(path)
        boards = model.by_type("IfcElectricDistributionBoard")
        assert len(boards) == count
        snaps = [
            s
            for s in extract_all_snapshots(model, "X")
            if s.ifc_class == "IfcElectricDistributionBoard"
        ]
        assert len(snaps) == count
        for snap in snaps:
            assert snap.storey == "Level 1"
            props = {p.name: p.value for p in snap.property_sets["Pset_Switchgear"]}
            assert props["SCCR_kA"] == sccr

    guids_a = {
        e.GlobalId for e in load_ifc(revision_a_path).by_type("IfcElectricDistributionBoard")
    }
    guids_b = {
        e.GlobalId for e in load_ifc(revision_b_path).by_type("IfcElectricDistributionBoard")
    }
    assert guids_a < guids_b and len(guids_b - guids_a) == 1


# ---------------------------------------------------------------------------
# IFC ingestion tests (task 9.4)
# ---------------------------------------------------------------------------
_BOARD_CLASS = "IfcElectricDistributionBoard"
_SCCR_KEY = "Pset_Switchgear.SCCR_kA"


def _board_guid(name: str) -> str:
    return _stable_guid(f"{_BOARD_CLASS}:{name}")


def test_guid_extraction_from_revision_a(revision_a_path: Path):
    snaps = extract_all_snapshots(load_ifc(revision_a_path), "rev_a")
    boards = [s for s in snaps if s.ifc_class == _BOARD_CLASS]
    assert sorted(b.name for b in boards) == ["SWGR-1", "SWGR-2"]
    assert all(b.ifc_guid for b in boards)
    assert len({b.ifc_guid for b in boards}) == 2
    assert {b.name: b.ifc_guid for b in boards} == {
        "SWGR-1": _board_guid("SWGR-1"),
        "SWGR-2": _board_guid("SWGR-2"),
    }
    assert all(b.revision_id == "rev_a" for b in boards)


def test_diff_added_element(revision_a_path: Path, revision_b_path: Path):
    from aegis_procure.contracts import BimChangeType

    deltas = _diff(revision_a_path, revision_b_path)
    added = [d for d in deltas if BimChangeType.ADDED in d.change_types]
    assert len(added) == 1
    assert added[0].ifc_guid == _board_guid("SWGR-3")
    assert added[0].new_ifc_class == _BOARD_CLASS
    assert added[0].revision_from == "rev_a" and added[0].revision_to == "rev_b"


def test_diff_property_set_change_detection(revision_a_path: Path, revision_b_path: Path):
    from aegis_procure.contracts import BimChangeType

    deltas = _diff(revision_a_path, revision_b_path)
    modified = [d for d in deltas if BimChangeType.PROPERTY_MODIFIED in d.change_types]
    assert len(modified) == 2
    for d in modified:
        assert d.property_changes[_SCCR_KEY] == (65.0, 100.0)


def test_diff_exact_guid_provenance(revision_a_path: Path, revision_b_path: Path):
    from aegis_procure.contracts import BimChangeType

    snaps_a = extract_all_snapshots(load_ifc(revision_a_path), "rev_a")
    name_by_guid_a = {s.ifc_guid: s.name for s in snaps_a if s.ifc_class == _BOARD_CLASS}
    expected = {_board_guid("SWGR-1"): "SWGR-1", _board_guid("SWGR-2"): "SWGR-2"}
    assert name_by_guid_a == expected

    deltas = _diff(revision_a_path, revision_b_path)
    modified = {d.ifc_guid: d for d in deltas if BimChangeType.PROPERTY_MODIFIED in d.change_types}
    assert set(modified) == set(expected)

    names_b = {e.GlobalId: e.Name for e in load_ifc(revision_b_path).by_type(_BOARD_CLASS)}
    for guid, name in expected.items():
        assert name_by_guid_a[guid] == name
        assert names_b[guid] == name
        assert modified[guid].ifc_guid == guid


def test_diff_quantity_change_detection(tmp_path: Path):
    from aegis_procure.contracts import BimChangeType
    from aegis_procure.ingestion.ifc_bridge import diff_revisions

    def build(path: Path, capacity: float) -> None:
        _build_switchgear_ifc(path, assembly_count=1, sccr_ka=65.0, revision_id="Q")
        model = ifcopenshell.open(str(path))
        board = model.by_type(_BOARD_CLASS)[0]
        qto = ifcopenshell.api.run("pset.add_qto", model, product=board, name="Qto_Board")
        ifcopenshell.api.run(
            "pset.edit_qto", model, qto=qto, properties={"Capacity": float(capacity)}
        )
        model.write(str(path))

    path_a, path_b = tmp_path / "q_a.ifc", tmp_path / "q_b.ifc"
    build(path_a, 10.0)
    build(path_b, 25.0)

    deltas = diff_revisions(path_a, path_b, "rev_a", "rev_b")
    assert len(deltas) == 1
    assert deltas[0].ifc_guid == _board_guid("SWGR-1")
    assert deltas[0].change_types == [BimChangeType.QUANTITY_MODIFIED]
    assert deltas[0].quantity_changes == {"Capacity": (10.0, 25.0)}


def test_diff_deleted_element(tmp_path: Path):
    from aegis_procure.contracts import BimChangeType
    from aegis_procure.ingestion.ifc_bridge import diff_revisions

    path_1, path_2 = tmp_path / "r1.ifc", tmp_path / "r2.ifc"
    _build_switchgear_ifc(path_1, assembly_count=2, sccr_ka=65.0, revision_id="1")
    _build_switchgear_ifc(path_2, assembly_count=1, sccr_ka=65.0, revision_id="2")

    deltas = diff_revisions(path_1, path_2, "rev_1", "rev_2")
    assert len(deltas) == 1
    assert deltas[0].change_types == [BimChangeType.DELETED]
    assert deltas[0].ifc_guid == _board_guid("SWGR-2")
    assert deltas[0].old_ifc_class == _BOARD_CLASS


def _diff(path_a: Path, path_b: Path):
    from aegis_procure.ingestion.ifc_bridge import diff_revisions

    return diff_revisions(path_a, path_b, "rev_a", "rev_b")


# ---------------------------------------------------------------------------
# IfcDiff degradation test (task 9.5)
#
# `ifcdiff` is imported lazily inside `_attempt_ifcdiff`'s try block, so the
# robust forcing point is `sys.modules`, independent of whether ifcdiff is
# installed: `sys.modules["ifcdiff"] = None` makes `import ifcdiff` raise
# ImportError, and a stub module whose IfcDiff raises exercises the generic
# `except Exception` path. Both go through the real `_attempt_ifcdiff`.
# ---------------------------------------------------------------------------
def _install_unsupported_ifcdiff(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    monkeypatch.setitem(sys.modules, "ifcdiff", None)


def _install_crashing_ifcdiff(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    import types

    class _CrashingIfcDiff:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("simulated IfcDiff failure")

    stub = types.ModuleType("ifcdiff")
    stub.IfcDiff = _CrashingIfcDiff  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ifcdiff", stub)


@pytest.mark.parametrize("install", [_install_unsupported_ifcdiff, _install_crashing_ifcdiff])
def test_diff_independent_of_ifcdiff_failure(
    install, revision_a_path: Path, revision_b_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from aegis_procure.contracts import BimChangeType
    from aegis_procure.ingestion.ifc_bridge import _attempt_ifcdiff, diff_revisions

    install(monkeypatch)

    # The IfcDiff attempt itself must swallow the failure and not raise.
    _attempt_ifcdiff(load_ifc(revision_a_path), load_ifc(revision_b_path))

    # This call must not raise despite the IfcDiff failure.
    deltas = diff_revisions(revision_a_path, revision_b_path, "rev_a", "rev_b")

    added = [d for d in deltas if BimChangeType.ADDED in d.change_types]
    modified = [d for d in deltas if BimChangeType.PROPERTY_MODIFIED in d.change_types]
    assert len(deltas) == 3
    assert len(added) == 1
    assert added[0].ifc_guid == _board_guid("SWGR-3")
    assert len(modified) == 2
    assert {d.ifc_guid for d in modified} == {_board_guid("SWGR-1"), _board_guid("SWGR-2")}
    for d in modified:
        assert d.property_changes[_SCCR_KEY] == (65.0, 100.0)


# ===========================================================================
# END SECTION: IFC fixtures. Append further sections (e.g. PDF) below.
# ===========================================================================


# ===========================================================================
# SECTION: PDF fixtures (task 10.2)
# ===========================================================================
PDF_BODY_TEXT = "Switchgear procurement specification. All assemblies must meet the table below."
PDF_TABLE_ROWS = [
    ["Spec ID", "SCCR"],
    ["REQ-001", "100kA"],
    ["REQ-002", "65kA"],
]


@pytest.fixture
def sample_pdf_path(tmp_path: Path) -> Path:
    """One-page PDF: a body sentence plus a 3x2 bordered table (real tabular structure)."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    path = tmp_path / "sample_spec.pdf"
    table = Table(PDF_TABLE_ROWS, colWidths=[120, 120])
    table.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.75, colors.black)]))
    SimpleDocTemplate(str(path), pagesize=letter).build(
        [Paragraph(PDF_BODY_TEXT, getSampleStyleSheet()["BodyText"]), Spacer(1, 18), table]
    )
    return path


def test_pdf_fixture_is_valid(sample_pdf_path: Path):
    import pdfplumber

    assert sample_pdf_path.is_file() and sample_pdf_path.stat().st_size > 0
    with pdfplumber.open(sample_pdf_path) as pdf:
        assert len(pdf.pages) >= 1
        assert "REQ-001" in (pdf.pages[0].extract_text() or "")


def test_parse_pdf_runs_offline_and_fast(sample_pdf_path: Path, monkeypatch: pytest.MonkeyPatch):
    import time

    from aegis_procure.ingestion import docling_parser

    def _docling_forbidden(*_args, **_kwargs):
        raise AssertionError("_parse_with_docling should not be called")

    monkeypatch.setattr(docling_parser, "_docling_artifacts_cached", lambda: False)
    monkeypatch.setattr(docling_parser, "_parse_with_docling", _docling_forbidden)

    start = time.perf_counter()
    citations = docling_parser.parse_pdf(sample_pdf_path, airgap_strict=True)
    elapsed = time.perf_counter() - start

    assert citations
    assert elapsed < 5.0
    assert any(c.source_type == "pdf_text" for c in citations)
    assert any(c.source_type == "pdf_table" for c in citations)


# ===========================================================================
# END SECTION: PDF fixtures.
# ===========================================================================


# ===========================================================================
# SECTION: PDF ingestion tests (task 10.3)
# ===========================================================================
def _parse_offline(path: Path, monkeypatch: pytest.MonkeyPatch):
    """Strict air-gap parse with Docling forced off (pdfplumber path only)."""
    from aegis_procure.ingestion import docling_parser

    def _docling_forbidden(*_args, **_kwargs):
        raise AssertionError("_parse_with_docling should not be called")

    monkeypatch.setattr(docling_parser, "_docling_artifacts_cached", lambda: False)
    monkeypatch.setattr(docling_parser, "_parse_with_docling", _docling_forbidden)
    return docling_parser.parse_pdf(path, airgap_strict=True)


def test_pdf_doc_id_is_file_stem(sample_pdf_path: Path, monkeypatch: pytest.MonkeyPatch):
    citations = _parse_offline(sample_pdf_path, monkeypatch)
    assert citations
    assert {c.doc_id for c in citations} == {"sample_spec"} == {sample_pdf_path.stem}


def test_pdf_page_no_is_one_indexed(sample_pdf_path: Path, monkeypatch: pytest.MonkeyPatch):
    citations = _parse_offline(sample_pdf_path, monkeypatch)
    # Single-page fixture: the implementation documents page_no as 1-indexed.
    assert {c.page_no for c in citations} == {1}


def test_pdf_table_row_idx_matches_cell_content(
    sample_pdf_path: Path, monkeypatch: pytest.MonkeyPatch
):
    citations = _parse_offline(sample_pdf_path, monkeypatch)
    cells = {(c.row_idx, c.quote) for c in citations if c.source_type == "pdf_table"}
    # row_idx is 0-indexed, header row is row 0.
    expected = {(r, v) for r, row in enumerate(PDF_TABLE_ROWS) for v in row}
    assert cells == expected
    assert len([c for c in citations if c.source_type == "pdf_table"]) == len(expected)
    by_quote = {c.quote: c.row_idx for c in citations if c.source_type == "pdf_table"}
    assert by_quote["Spec ID"] == 0
    assert by_quote["REQ-001"] == 1
    assert by_quote["100kA"] == 1
    assert by_quote["REQ-002"] == 2
    assert by_quote["65kA"] == 2


def test_pdf_table_bbox_extracted_and_valid(sample_pdf_path: Path, monkeypatch: pytest.MonkeyPatch):
    citations = _parse_offline(sample_pdf_path, monkeypatch)
    table_cits = [c for c in citations if c.source_type == "pdf_table"]
    assert table_cits
    for c in table_cits:
        assert c.bbox is not None
        assert len(c.bbox) == 4
        assert all(isinstance(v, float) for v in c.bbox)
        x0, y0, x1, y1 = c.bbox
        assert x0 <= x1 and y0 <= y1
        assert (x1 - x0) > 0 and (y1 - y0) > 0


def test_pdf_bbox_is_never_fabricated(sample_pdf_path: Path, monkeypatch: pytest.MonkeyPatch):
    citations = _parse_offline(sample_pdf_path, monkeypatch)
    for c in citations:
        # Either genuinely absent (None) or a real, non-degenerate box; never zeros.
        if c.bbox is not None:
            assert c.bbox != (0.0, 0.0, 0.0, 0.0)
            assert c.bbox[2] > c.bbox[0] and c.bbox[3] > c.bbox[1]
    # The page-level text citation has words on the page, so its bbox is real.
    text_cits = [c for c in citations if c.source_type == "pdf_text"]
    assert text_cits and all(c.bbox is not None for c in text_cits)


def test_pdf_fallback_when_docling_artifacts_absent(
    sample_pdf_path: Path, monkeypatch: pytest.MonkeyPatch
):
    citations = _parse_offline(sample_pdf_path, monkeypatch)
    assert citations
    assert any(c.source_type == "pdf_text" and "Switchgear" in c.quote for c in citations)


@pytest.mark.parametrize("airgap_strict", [True, False])
def test_pdf_fallback_when_docling_raises(
    sample_pdf_path: Path, monkeypatch: pytest.MonkeyPatch, airgap_strict: bool
):
    from aegis_procure.ingestion import docling_parser

    calls: list[object] = []

    def _docling_fails(*_args, **_kwargs):
        calls.append(1)
        raise docling_parser.DoclingUnavailableError("simulated failure")

    # Artifacts "cached" (or strict mode off) means Docling is attempted first.
    monkeypatch.setattr(docling_parser, "_docling_artifacts_cached", lambda: True)
    monkeypatch.setattr(docling_parser, "_parse_with_docling", _docling_fails)

    citations = docling_parser.parse_pdf(sample_pdf_path, airgap_strict=airgap_strict)

    assert calls == [1]  # Docling was attempted, then pdfplumber took over
    assert any(c.source_type == "pdf_text" for c in citations)
    assert any(c.source_type == "pdf_table" for c in citations)


def test_pdf_strict_mode_makes_no_network_call(
    sample_pdf_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import socket
    import time

    from aegis_procure.ingestion import docling_parser

    # docling_parser imports no networking library itself; the only network path
    # is via the docling package inside _parse_with_docling. Proving that function
    # is never reached (it raises AssertionError if called) proves no network path
    # was reachable. The socket guard below is an additional belt-and-braces check.
    network_attempts: list[object] = []

    def _no_network(*args, **_kwargs):
        network_attempts.append(args)
        raise AssertionError("network call attempted in strict air-gap mode")

    monkeypatch.setattr(socket.socket, "connect", _no_network)
    monkeypatch.setattr(socket, "create_connection", _no_network)
    assert not hasattr(docling_parser, "httpx") and not hasattr(docling_parser, "requests")

    start = time.perf_counter()
    citations = _parse_offline(sample_pdf_path, monkeypatch)
    elapsed = time.perf_counter() - start

    assert citations
    assert network_attempts == []
    # Fast return also shows no Docling model load/download was attempted.
    assert elapsed < 1.0


# ===========================================================================
# END SECTION: PDF ingestion tests (task 10.3).
# ===========================================================================
