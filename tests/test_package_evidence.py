"""Smoke tests for the shared specialist evidence layer (specialists/package_evidence.py)."""

from __future__ import annotations

from pathlib import Path

import pytest

from aegis_procure.contracts import BimElementSnapshot, BimPropertyValue, ProvenanceCitation
from aegis_procure.specialists.package_evidence import (
    BID_FORM_HEADER,
    REQUIREMENT_SCHEDULE_HEADER,
    AmbiguousElementParameterError,
    PackageManifest,
    TableKind,
    discover_package,
    element_parameter_value,
    extract_tables,
    ifc_element_citation,
    load_bim_revision,
    parse_footnotes,
    parse_header_fields,
)

DATA = Path(__file__).resolve().parents[1] / "data"
PKG_A = DATA / "package_a_switchgear"
PKG_B = DATA / "package_b_chiller_ood"


@pytest.fixture(scope="module")
def manifest_a() -> PackageManifest:
    return discover_package(PKG_A, airgap_strict=True)


@pytest.fixture(scope="module")
def manifest_b() -> PackageManifest:
    return discover_package(PKG_B, airgap_strict=True)


# --- Discovery on the generated packages -------------------------------------


def test_discovery_classifies_documents_by_header(manifest_a: PackageManifest) -> None:
    authorities = {d.doc_id: d.authority for d in manifest_a.requirement_documents}
    assert authorities == {"Spec_Div26_262413": "BASE_SPEC", "RFI_104_Addendum": "RFI"}
    rfi = next(d for d in manifest_a.requirement_documents if d.authority == "RFI")
    assert rfi.issued is not None and rfi.issued.isoformat() == "2026-03-02T00:00:00+00:00"
    assert {q.vendor_id for q in manifest_a.vendor_quotes} == {
        "VEND-APEX-001",
        "VEND-VOLTCORE-002",
        "VEND-MERIDIAN-003",
        "VEND-NEXUS-004",
    }
    assert manifest_a.unclassified_doc_ids == ()
    assert manifest_a.unreadable_documents == ()
    assert [r.revision_id for r in manifest_a.ifc_revisions] == ["hyperion_revA", "hyperion_revB"]
    assert manifest_a.latest_ifc_revision is not None
    assert manifest_a.latest_ifc_revision.revision_id == "hyperion_revB"
    assert manifest_a.schedule_path == PKG_A / "schedule_cpm.json"


def test_requirement_schedule_and_bid_form_rows(manifest_a: PackageManifest) -> None:
    spec = manifest_a.rows("Spec_Div26_262413", TableKind.REQUIREMENT_SCHEDULE)
    rfi = manifest_a.rows("RFI_104_Addendum", TableKind.REQUIREMENT_SCHEDULE)
    assert [r.text("Clause ID") for r in spec] == [
        "26-2413-2.2.A",
        "26-2413-2.2.B",
        "26-2413-2.3.A",
    ]
    assert [r.text("Clause ID") for r in rfi] == ["RFI-104-R1", "RFI-104-R2"]
    r1 = rfi[0]
    assert (r1.text("Parameter"), r1.text("Operator"), r1.text("Required Value")) == (
        "sccr",
        ">=",
        "100",
    )
    cit = r1.citation("Clause ID")
    assert cit is not None and (cit.doc_id, cit.page_no, cit.row_idx) == ("RFI_104_Addendum", 2, 1)

    bid_spec = manifest_a.rows("Spec_Div26_262413", TableKind.BID_FORM)
    bid_rfi = manifest_a.rows("RFI_104_Addendum", TableKind.BID_FORM)
    assert [r.text("Item Code") for r in bid_spec] == [f"A-0{i}" for i in range(1, 8)]
    assert [r.text("Item Code") for r in bid_rfi] == ["A-08"]


def test_voltcore_quote_cells_and_footnote(manifest_a: PackageManifest) -> None:
    quote = manifest_a.quote_for_vendor("VEND-VOLTCORE-002")
    assert quote is not None and quote.doc_id == "VoltCore_Industrial"
    assert quote.header_fields["Lead Time"] == "30-36 weeks ARO (most likely 33)"
    rows = {r.text("Item Code"): r for r in manifest_a.rows(quote.doc_id, TableKind.ITEMIZED_QUOTE)}
    assert rows["A-03"].text("Unit Price") == "$0.00 (Included)"
    assert rows["A-04"].text("Unit Price") is None
    assert rows["A-04"].citation("Unit Price") is None
    assert rows["A-05"].text("Note") == "7"
    decl = manifest_a.rows(quote.doc_id, TableKind.TECHNICAL_DECLARATION)
    assert {r.text("Parameter"): r.text("Declared Value") for r in decl}["sccr"] == "65"

    notes = parse_footnotes(manifest_a.citations(quote.doc_id))
    assert set(notes) == {7}
    assert notes[7].text.startswith("Items A-05, A-06 and A-07")
    assert notes[7].citation.page_no == 4 and notes[7].citation.quote == notes[7].line


def test_package_b_missing_capacity_and_unit_lookup(manifest_b: PackageManifest) -> None:
    assert manifest_b.latest_ifc_revision is not None
    bim = load_bim_revision(manifest_b.latest_ifc_revision)
    chillers = bim.elements_of_class("IfcChiller")
    assert len(chillers) == 3
    ch3 = bim.by_guid("1U71FRTAPHGPV0j8ZbysPy")
    ch2 = bim.by_guid("24iNCLh2XRoOLnCl_iRd1x")
    assert ch3 is not None and ch2 is not None
    assert element_parameter_value(ch3, "cooling_capacity") is None
    cap = element_parameter_value(ch2, "cooling_capacity")
    assert cap is not None
    assert (cap.value, cap.unit, cap.section) == (
        3516.8,
        "kW_th",
        "Pset_AegisChillerCapacity.cooling_capacity",
    )
    cit = ifc_element_citation(bim.revision_id, ch2, parameter_value=cap)
    assert (cit.source_type, cit.doc_id, cit.ifc_guid, cit.section) == (
        "ifc_bim",
        "titan_revB",
        "24iNCLh2XRoOLnCl_iRd1x",
        "Pset_AegisChillerCapacity.cooling_capacity",
    )


# --- Synthetic unit checks ----------------------------------------------------


def _cell(page: int, row: int, x0: float, x1: float, text: str) -> ProvenanceCitation:
    top = 60.0 + 18.0 * row
    return ProvenanceCitation(
        source_type="pdf_table",
        doc_id="DOC",
        page_no=page,
        row_idx=row,
        bbox=(x0, top, x1, top + 18.0),
        quote=text,
    )


def _bid_form_page(page: int, rows: list[list[str | None]]) -> list[ProvenanceCitation]:
    edges = [42.0, 112.0, 412.0, 472.0, 632.0, 762.0]
    out = [_cell(page, 0, edges[i], edges[i + 1], name) for i, name in enumerate(BID_FORM_HEADER)]
    for r, values in enumerate(rows, start=1):
        out += [
            _cell(page, r, edges[i], edges[i + 1], v) for i, v in enumerate(values) if v is not None
        ]
    return out


def test_extract_tables_columns_blanks_and_continuation() -> None:
    cits = _bid_form_page(1, [["X-01", "Thing", "EA", "1", None]])
    cits += _bid_form_page(2, [["X-02", "Other", "LS", "LS", "REF-1"]])
    tables = extract_tables(cits, "DOC")
    assert len(tables) == 1
    table = tables[0]
    assert (table.kind, table.pages, table.header) == (TableKind.BID_FORM, (1, 2), BID_FORM_HEADER)
    first, second = table.rows
    assert first.texts() == {
        "Item Code": "X-01",
        "Description": "Thing",
        "Unit": "EA",
        "Quantity Basis": "1",
        "CWICR Ref": None,
    }
    assert first.citation("CWICR Ref") is None
    assert (second.page_no, second.row_idx, second.text("CWICR Ref")) == (2, 1, "REF-1")
    assert second.row_ref == "DOC:p2:r1"


def test_extract_tables_unknown_header_and_other_doc_ignored() -> None:
    cits = [_cell(1, 0, 42, 100, "Foo"), _cell(1, 0, 100, 200, "Bar"), _cell(1, 1, 100, 200, "v")]
    tables = extract_tables(cits, "DOC")
    assert len(tables) == 1 and tables[0].kind == TableKind.UNKNOWN
    assert tables[0].rows[0].texts() == {"Foo": None, "Bar": "v"}
    assert extract_tables(cits, "OTHER") == []
    assert REQUIREMENT_SCHEDULE_HEADER[0] == "Clause ID"


def test_parse_header_fields_stops_at_narrative() -> None:
    text = "Document ID: X\nAuthority: RFI\nIssued: 2026-01-01T00:00:00Z\nTitle line\nNote 1: late"
    assert parse_header_fields(text) == {
        "Document ID": "X",
        "Authority": "RFI",
        "Issued": "2026-01-01T00:00:00Z",
    }


def test_element_parameter_value_ambiguous_raises() -> None:
    snap = BimElementSnapshot(
        ifc_guid="G",
        ifc_class="IfcChiller",
        property_sets={
            "Pset_A": [BimPropertyValue(name="p", value=1.0)],
            "Pset_B": [BimPropertyValue(name="p", value=2.0)],
        },
        revision_id="r",
    )
    with pytest.raises(AmbiguousElementParameterError):
        element_parameter_value(snap, "p")
