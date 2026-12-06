"""Validator Service: verify pipeline citations against the package's real evidence.

Steering invariant 8 / Requirement 13: a citation is not valid because it is
well-formed. Every identifier it carries (``doc_id``, ``page_no``, ``row_idx``,
``bbox``, ``ifc_guid``, ``cwicr_id``, ``oem_sku``, registry ``section``) must
resolve to evidence that actually exists in the package's artifacts.

This module has two parts:

1. ``build_evidence_index`` (this task) re-reads every artifact of a package
   independently of the specialists (no specialist caches or manifests are
   used) and returns an immutable ``PackageEvidenceIndex`` holding the real
   data each citation field is checked against:

   - PDFs (``<package>/*.pdf`` and ``<package>/quotes/*.pdf``): page count and
     per-page size from pdfplumber metadata; per-page text and per-row table
     cells re-extracted with Spec 1 ``parse_pdf``.
   - IFC models (``<package>/*.ifc``): GlobalIds of every ``IfcProduct`` and
     each element's flattened ``"<Pset>.<property>" -> value`` map, via Spec 1
     ``load_ifc`` / ``extract_all_snapshots``.
   - CWICR database (``cwicr_rates.sqlite``), opened read-only.
   - OEM catalog (``oem_equivalents.json``), keyed by ``oem_sku`` family key.
   - Vendor prequalification registry (``vendor_prequal_registry.json``),
     ``section -> quote`` for every source ref and conflict entry.

   Doc IDs are file stems (dataset contract J11). Unreadable, missing, or
   ambiguous artifacts are recorded in ``load_errors`` instead of raising, so
   validation still runs and flags citations that point at them.

2. ``validate_pipeline_evidence`` checks every citation of the four specialist
   reports against that index and returns a ``ValidationOutcome`` (Spec 1
   ``AuditValidationReport`` plus one ``CitationCheck`` per citation).
   ``apply_validation_downgrades`` turns compliance results with an invalid
   citation into ``ALERT`` without deleting them or altering their citations;
   ``apply_prequal_downgrades`` does the same for prequalification scorecards;
   ``invalid_findings`` lists every invalid finding for the pipeline and the
   H-CAIL gate.

No LLM SDK or HTTP client is imported here, and nothing is written to stdout.
Index building and validation are deterministic: artifacts are processed in
sorted order, and the only clock value is the report's ``generated_at``
(injectable through ``now``).
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Literal

import pdfplumber

from aegis_procure.contracts import (
    AuditValidationReport,
    BidLevelingReport,
    ClauseAuditResult,
    CnpClarificationTrace,
    ComplianceReport,
    PrequalificationReport,
    ProvenanceCitation,
    ScheduleRiskReport,
    Verdict,
)
from aegis_procure.ingestion.docling_parser import parse_pdf
from aegis_procure.ingestion.ifc_bridge import extract_all_snapshots, load_ifc
from aegis_procure.solvers.bid_accounting import CwicrRate

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DocKind = Literal["pdf", "ifc", "cwicr_db", "oem_catalog", "prequal_registry"]

DOC_KIND_PDF: Final = "pdf"
DOC_KIND_IFC: Final = "ifc"
DOC_KIND_CWICR_DB: Final = "cwicr_db"
DOC_KIND_OEM_CATALOG: Final = "oem_catalog"
DOC_KIND_PREQUAL_REGISTRY: Final = "prequal_registry"

#: ``ProvenanceCitation.source_type`` -> the only ``doc_kind`` it may cite.
SOURCE_TYPE_DOC_KINDS: Final[Mapping[str, DocKind]] = MappingProxyType(
    {
        "pdf_text": "pdf",
        "pdf_table": "pdf",
        "ifc_bim": "ifc",
        "cwicr_db": "cwicr_db",
        "oem_catalog": "oem_catalog",
        "prequal_registry": "prequal_registry",
    }
)

QUOTES_SUBDIR: Final = "quotes"
CWICR_DB_FILENAME: Final = "cwicr_rates.sqlite"
OEM_CATALOG_FILENAME: Final = "oem_equivalents.json"
PREQUAL_REGISTRY_FILENAME: Final = "vendor_prequal_registry.json"

BimScalar = str | float | int | bool | None

# ---------------------------------------------------------------------------
# Index records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PdfPage:
    """One PDF page's boundaries (1-indexed ``page_no``, PDF points)."""

    page_no: int
    width: float
    height: float


@dataclass(frozen=True)
class IfcElementEvidence:
    """One ``IfcProduct`` of one IFC model, as re-read by the validator."""

    ifc_guid: str
    ifc_class: str
    name: str | None
    properties: Mapping[str, BimScalar]  # "<Pset>.<property>" -> value


@dataclass(frozen=True)
class OemFamilyEvidence:
    """One OEM catalog family record (``oem_sku`` is a family key, not a part number)."""

    oem_sku: str
    manufacturer: str | None
    product_family: str | None
    category: str | None
    attributes: Mapping[str, Any]
    verified_attributes: frozenset[str]
    unverified_attributes: frozenset[str]
    public_reference: Mapping[str, Any]
    reference_urls: frozenset[str]  # public_reference url + attribute source urls


@dataclass(frozen=True)
class ArtifactLoadError:
    """An artifact (or part of one) the index could not load.

    ``artifact`` is the path relative to its root directory (package or
    knowledge base). ``fatal`` is true when the whole artifact was left out of
    the index, so every citation to ``doc_id`` is unverifiable; false when only
    a part (one row, family, element, or section) was skipped.
    """

    doc_id: str
    kind: DocKind
    artifact: str
    reason: str
    fatal: bool


def _frozen_map(data: Mapping[Any, Any]) -> Mapping[Any, Any]:
    return MappingProxyType(dict(data))


@dataclass(frozen=True)
class PackageEvidenceIndex:
    """Immutable evidence lookups for one package, used by citation validation."""

    package_id: str
    package_dir: str
    knowledge_base_dir: str
    doc_kinds: Mapping[str, DocKind]
    pdf_pages: Mapping[str, tuple[PdfPage, ...]]
    pdf_text: Mapping[tuple[str, int], str]
    pdf_cells: Mapping[tuple[str, int, int], frozenset[str]]
    ifc_elements: Mapping[str, Mapping[str, IfcElementEvidence]]
    ifc_guid_docs: Mapping[str, tuple[str, ...]]
    cwicr_rates: Mapping[str, CwicrRate]
    oem_families: Mapping[str, OemFamilyEvidence]
    registry_quotes: Mapping[str, str]
    load_errors: tuple[ArtifactLoadError, ...] = field(default=())

    # -- documents ---------------------------------------------------------

    def has_doc(self, doc_id: str) -> bool:
        """True if ``doc_id`` names an artifact that was loaded into the index."""
        return doc_id in self.doc_kinds

    def doc_kind(self, doc_id: str) -> DocKind | None:
        return self.doc_kinds.get(doc_id)

    def load_errors_for(self, doc_id: str) -> tuple[ArtifactLoadError, ...]:
        return tuple(e for e in self.load_errors if e.doc_id == doc_id)

    def is_unreadable(self, doc_id: str) -> bool:
        """True if ``doc_id`` names an artifact that exists or was expected but failed to load."""
        return not self.has_doc(doc_id) and any(e.fatal for e in self.load_errors_for(doc_id))

    # -- PDFs --------------------------------------------------------------

    def page_count(self, doc_id: str) -> int | None:
        pages = self.pdf_pages.get(doc_id)
        return None if pages is None else len(pages)

    def page_size(self, doc_id: str, page_no: int) -> tuple[float, float] | None:
        """``(width, height)`` of a 1-indexed page, or ``None`` if out of range."""
        pages = self.pdf_pages.get(doc_id)
        if pages is None or not 1 <= page_no <= len(pages):
            return None
        page = pages[page_no - 1]
        return (page.width, page.height)

    def page_text(self, doc_id: str, page_no: int) -> str | None:
        """Full extracted text of a page (``""`` if the page has none); ``None`` if no page."""
        if self.page_size(doc_id, page_no) is None:
            return None
        return self.pdf_text.get((doc_id, page_no), "")

    def row_cells(self, doc_id: str, page_no: int, row_idx: int) -> frozenset[str] | None:
        """Non-blank cell texts of table row ``row_idx`` on the page, or ``None``.

        Rows are keyed as Spec 1 ``parse_pdf`` keys them; when a page holds
        several tables their same-index rows are merged.
        """
        return self.pdf_cells.get((doc_id, page_no, row_idx))

    # -- IFC ---------------------------------------------------------------

    def ifc_has_guid(self, doc_id: str, ifc_guid: str) -> bool:
        elements = self.ifc_elements.get(doc_id)
        return elements is not None and ifc_guid in elements

    def ifc_guid_anywhere(self, ifc_guid: str) -> tuple[str, ...]:
        """Sorted doc_ids of every IFC model holding ``ifc_guid``."""
        return self.ifc_guid_docs.get(ifc_guid, ())

    def ifc_element(self, doc_id: str, ifc_guid: str) -> IfcElementEvidence | None:
        elements = self.ifc_elements.get(doc_id)
        return None if elements is None else elements.get(ifc_guid)

    def ifc_has_property(self, doc_id: str, ifc_guid: str, key: str) -> bool:
        element = self.ifc_element(doc_id, ifc_guid)
        return element is not None and key in element.properties

    def ifc_property(self, doc_id: str, ifc_guid: str, key: str) -> BimScalar:
        """Value of ``"<Pset>.<property>"``; ``None`` if absent (see ``ifc_has_property``)."""
        element = self.ifc_element(doc_id, ifc_guid)
        return None if element is None else element.properties.get(key)

    # -- knowledge base ----------------------------------------------------

    def cwicr(self, cwicr_id: str) -> CwicrRate | None:
        return self.cwicr_rates.get(cwicr_id)

    def oem(self, oem_sku: str) -> OemFamilyEvidence | None:
        return self.oem_families.get(oem_sku)

    def registry_quote(self, section: str) -> str | None:
        return self.registry_quotes.get(section)


# ---------------------------------------------------------------------------
# Artifact loaders (each raises on failure; build_evidence_index records it)
# ---------------------------------------------------------------------------


class _PartialLoad:
    """Collects non-fatal problems found while loading one artifact."""

    def __init__(self) -> None:
        self.reasons: list[str] = []


@dataclass(frozen=True)
class _Artifact:
    doc_id: str
    kind: DocKind
    path: Path
    rel: str


def _load_pdf(
    path: Path, *, airgap_strict: bool
) -> tuple[
    tuple[PdfPage, ...], dict[int, str], dict[tuple[int, int], frozenset[str]], _PartialLoad
]:
    notes = _PartialLoad()
    with pdfplumber.open(path) as pdf:
        pages = tuple(
            PdfPage(page_no=i + 1, width=float(p.width), height=float(p.height))
            for i, p in enumerate(pdf.pages)
        )
    if not pages:
        raise ValueError("PDF has no pages")

    texts: dict[int, list[str]] = defaultdict(list)
    cells: dict[tuple[int, int], set[str]] = defaultdict(set)
    out_of_range: set[int] = set()
    for citation in parse_pdf(path, airgap_strict=airgap_strict):
        page_no = citation.page_no
        if page_no is None:
            continue
        if not 1 <= page_no <= len(pages):
            out_of_range.add(page_no)
            continue
        if citation.source_type == "pdf_text":
            texts[page_no].append(citation.quote)
        elif citation.source_type == "pdf_table" and citation.row_idx is not None:
            cells[(page_no, citation.row_idx)].add(citation.quote)
    if out_of_range:
        notes.reasons.append(
            f"parser reported pages {sorted(out_of_range)} outside 1..{len(pages)}; ignored"
        )
    return (
        pages,
        {p: "\n".join(t) for p, t in sorted(texts.items())},
        {k: frozenset(v) for k, v in sorted(cells.items())},
        notes,
    )


def _load_ifc(path: Path, doc_id: str) -> tuple[dict[str, IfcElementEvidence], _PartialLoad]:
    notes = _PartialLoad()
    snapshots = extract_all_snapshots(load_ifc(path), revision_id=doc_id)
    counts: dict[str, int] = defaultdict(int)
    for snap in snapshots:
        counts[snap.ifc_guid] += 1
    duplicated = sorted(g for g, n in counts.items() if n > 1)
    if duplicated:
        notes.reasons.append(f"duplicate GlobalIds left out of the index: {duplicated}")
    elements: dict[str, IfcElementEvidence] = {}
    for snap in sorted(snapshots, key=lambda s: s.ifc_guid):
        if counts[snap.ifc_guid] > 1:
            continue
        props = {
            f"{pset}.{prop.name}": prop.value
            for pset in sorted(snap.property_sets)
            for prop in snap.property_sets[pset]
        }
        elements[snap.ifc_guid] = IfcElementEvidence(
            ifc_guid=snap.ifc_guid,
            ifc_class=snap.ifc_class,
            name=snap.name,
            properties=_frozen_map(dict(sorted(props.items()))),
        )
    return elements, notes


def _load_cwicr(path: Path) -> tuple[dict[str, CwicrRate], _PartialLoad]:
    notes = _PartialLoad()
    # mode=ro: never creates or modifies the database (a missing file raises).
    uri = f"{path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        rows = conn.execute(
            "SELECT cwicr_id, description, unit, unit_cost_usd FROM cwicr_rates ORDER BY cwicr_id"
        ).fetchall()
    finally:
        conn.close()
    rates: dict[str, CwicrRate] = {}
    for cwicr_id, description, unit, unit_cost in rows:
        try:
            rates[str(cwicr_id)] = CwicrRate(
                cwicr_id=cwicr_id,
                description=description,
                unit=unit,
                unit_cost_usd=float(unit_cost),
            )
        except (TypeError, ValueError) as exc:
            notes.reasons.append(f"row {cwicr_id!r} skipped: {exc}")
    return rates, notes


def _read_json_object(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("top-level JSON value is not an object")
    return data


def _nonblank(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _load_oem(path: Path) -> tuple[dict[str, OemFamilyEvidence], _PartialLoad]:
    notes = _PartialLoad()
    families = _read_json_object(path).get("families")
    if not isinstance(families, list):
        raise ValueError("'families' is not a list")
    by_sku: dict[str, list[OemFamilyEvidence]] = defaultdict(list)
    for pos, raw in enumerate(families):
        sku = _nonblank(raw.get("oem_sku")) if isinstance(raw, dict) else None
        if sku is None:
            notes.reasons.append(f"families[{pos}] has no oem_sku; skipped")
            continue
        attributes = raw.get("attributes")
        attributes = attributes if isinstance(attributes, dict) else {}
        reference = raw.get("public_reference")
        reference = reference if isinstance(reference, dict) else {}
        urls = {_nonblank(reference.get("url"))}
        sources = raw.get("attribute_sources")
        if isinstance(sources, dict):
            urls.update(_nonblank(s.get("url")) for s in sources.values() if isinstance(s, dict))
        by_sku[sku].append(
            OemFamilyEvidence(
                oem_sku=sku,
                manufacturer=_nonblank(raw.get("manufacturer")),
                product_family=_nonblank(raw.get("product_family")),
                category=_nonblank(raw.get("category")),
                attributes=_frozen_map(dict(sorted(attributes.items()))),
                verified_attributes=frozenset(
                    a for a in raw.get("verified_attributes") or () if isinstance(a, str)
                ),
                unverified_attributes=frozenset(
                    a for a in raw.get("unverified_attributes") or () if isinstance(a, str)
                ),
                public_reference=_frozen_map(dict(sorted(reference.items()))),
                reference_urls=frozenset(u for u in urls if u is not None),
            )
        )
    result: dict[str, OemFamilyEvidence] = {}
    for sku in sorted(by_sku):
        if len(by_sku[sku]) > 1:
            notes.reasons.append(f"oem_sku {sku!r} appears {len(by_sku[sku])} times; left out")
        else:
            result[sku] = by_sku[sku][0]
    return result, notes


def _load_registry(path: Path, doc_id: str) -> tuple[dict[str, str], _PartialLoad]:
    notes = _PartialLoad()
    data = _read_json_object(path)
    declared = data.get("doc_id")
    if declared is not None and declared != doc_id:
        notes.reasons.append(f"declared doc_id {declared!r} differs from file stem {doc_id!r}")
    vendors = data.get("vendors")
    if not isinstance(vendors, list):
        raise ValueError("'vendors' is not a list")

    entries: list[tuple[str, Any]] = []
    for pos, vendor in enumerate(vendors):
        if not isinstance(vendor, dict):
            notes.reasons.append(f"vendors[{pos}] is not an object; skipped")
            continue
        where = f"vendors[{pos}]"
        refs = vendor.get("source_refs")
        if isinstance(refs, dict):
            entries.extend((f"{where}.source_refs.{k}", refs[k]) for k in sorted(refs))
        conflicts = vendor.get("conflict_detail")
        if isinstance(conflicts, list):
            entries.extend((f"{where}.conflict_detail[{i}]", c) for i, c in enumerate(conflicts))

    quotes: dict[str, set[str]] = defaultdict(set)
    for where, entry in entries:
        if not isinstance(entry, dict):
            notes.reasons.append(f"{where} is not an object; skipped")
            continue
        entry_doc = entry.get("doc_id", doc_id)
        section = _nonblank(entry.get("section"))
        quote = _nonblank(entry.get("quote"))
        if entry_doc != doc_id:
            notes.reasons.append(f"{where}.doc_id {entry_doc!r} is not {doc_id!r}; skipped")
        elif section is None or quote is None:
            notes.reasons.append(f"{where} has a blank section or quote; skipped")
        else:
            quotes[section].add(entry.get("quote"))
    result: dict[str, str] = {}
    for section in sorted(quotes):
        if len(quotes[section]) > 1:
            notes.reasons.append(f"section {section!r} has conflicting quotes; left out")
        else:
            (result[section],) = quotes[section]
    return result, notes


# ---------------------------------------------------------------------------
# Index builder
# ---------------------------------------------------------------------------


def _discover(package_dir: Path, knowledge_base_dir: Path) -> list[_Artifact]:
    artifacts: list[_Artifact] = []
    quotes_dir = package_dir / QUOTES_SUBDIR
    pdfs = sorted(package_dir.glob("*.pdf"))
    if quotes_dir.is_dir():
        pdfs += sorted(quotes_dir.glob("*.pdf"))
    for p in pdfs:
        artifacts.append(_Artifact(p.stem, "pdf", p, p.relative_to(package_dir).as_posix()))
    for p in sorted(package_dir.glob("*.ifc")):
        artifacts.append(_Artifact(p.stem, "ifc", p, p.name))
    for name, kind in (
        (CWICR_DB_FILENAME, DOC_KIND_CWICR_DB),
        (OEM_CATALOG_FILENAME, DOC_KIND_OEM_CATALOG),
        (PREQUAL_REGISTRY_FILENAME, DOC_KIND_PREQUAL_REGISTRY),
    ):
        p = knowledge_base_dir / name
        artifacts.append(_Artifact(p.stem, kind, p, name))
    return artifacts


def build_evidence_index(
    package_dir: Path,
    *,
    knowledge_base_dir: Path | None = None,
    airgap_strict: bool = True,
) -> PackageEvidenceIndex:
    """Re-read a package's artifacts into a ``PackageEvidenceIndex``.

    ``knowledge_base_dir`` holds the shared CWICR database, OEM catalog and
    prequalification registry; it defaults to ``package_dir.parent``.
    ``airgap_strict`` is forwarded to Spec 1 ``parse_pdf``.

    Raises ``FileNotFoundError`` only if ``package_dir`` is not a directory.
    Every other problem (missing, unreadable, or ambiguous artifact) is
    recorded in ``load_errors``.
    """
    package_dir = Path(package_dir)
    if not package_dir.is_dir():
        raise FileNotFoundError(f"package directory not found: {package_dir}")
    kb_dir = Path(knowledge_base_dir) if knowledge_base_dir is not None else package_dir.parent

    doc_kinds: dict[str, DocKind] = {}
    pdf_pages: dict[str, tuple[PdfPage, ...]] = {}
    pdf_text: dict[tuple[str, int], str] = {}
    pdf_cells: dict[tuple[str, int, int], frozenset[str]] = {}
    ifc_elements: dict[str, Mapping[str, IfcElementEvidence]] = {}
    cwicr_rates: dict[str, CwicrRate] = {}
    oem_families: dict[str, OemFamilyEvidence] = {}
    registry_quotes: dict[str, str] = {}
    errors: list[ArtifactLoadError] = []

    artifacts = _discover(package_dir, kb_dir)
    by_doc: dict[str, list[_Artifact]] = defaultdict(list)
    for art in artifacts:
        by_doc[art.doc_id].append(art)

    for doc_id in sorted(by_doc):
        group = by_doc[doc_id]
        if len(group) > 1:
            paths = [a.rel for a in group]
            errors.extend(
                ArtifactLoadError(
                    doc_id, a.kind, a.rel, f"doc_id is ambiguous: shared by {paths}", True
                )
                for a in group
            )
            continue
        art = group[0]
        if not art.path.is_file():
            errors.append(ArtifactLoadError(doc_id, art.kind, art.rel, "artifact not found", True))
            continue
        try:
            if art.kind == DOC_KIND_PDF:
                pages, texts, cells, notes = _load_pdf(art.path, airgap_strict=airgap_strict)
                pdf_pages[doc_id] = pages
                pdf_text.update({(doc_id, p): t for p, t in texts.items()})
                pdf_cells.update({(doc_id, p, r): c for (p, r), c in cells.items()})
            elif art.kind == DOC_KIND_IFC:
                elements, notes = _load_ifc(art.path, doc_id)
                ifc_elements[doc_id] = _frozen_map(elements)
            elif art.kind == DOC_KIND_CWICR_DB:
                rates, notes = _load_cwicr(art.path)
                cwicr_rates.update(rates)
            elif art.kind == DOC_KIND_OEM_CATALOG:
                families, notes = _load_oem(art.path)
                oem_families.update(families)
            else:
                sections, notes = _load_registry(art.path, doc_id)
                registry_quotes.update(sections)
        except Exception as exc:  # any artifact failure is recorded, never raised
            errors.append(
                ArtifactLoadError(doc_id, art.kind, art.rel, f"{type(exc).__name__}: {exc}", True)
            )
            continue
        doc_kinds[doc_id] = art.kind
        errors.extend(
            ArtifactLoadError(doc_id, art.kind, art.rel, reason, False) for reason in notes.reasons
        )

    guid_docs: dict[str, list[str]] = defaultdict(list)
    for doc_id in sorted(ifc_elements):
        for guid in ifc_elements[doc_id]:
            guid_docs[guid].append(doc_id)

    return PackageEvidenceIndex(
        package_id=package_dir.name,
        package_dir=str(package_dir),
        knowledge_base_dir=str(kb_dir),
        doc_kinds=_frozen_map(doc_kinds),
        pdf_pages=_frozen_map(pdf_pages),
        pdf_text=_frozen_map(pdf_text),
        pdf_cells=_frozen_map(pdf_cells),
        ifc_elements=_frozen_map(ifc_elements),
        ifc_guid_docs=_frozen_map({g: tuple(d) for g, d in sorted(guid_docs.items())}),
        cwicr_rates=_frozen_map(cwicr_rates),
        oem_families=_frozen_map(oem_families),
        registry_quotes=_frozen_map(registry_quotes),
        load_errors=tuple(errors),
    )


# ---------------------------------------------------------------------------
# Citation validation and verdict downgrades (task 16.2)
# ---------------------------------------------------------------------------
#
# ``validate_pipeline_evidence`` walks every ``ProvenanceCitation`` reachable
# from the four specialist reports, plus the identifier fields that live
# outside citations (``QuoteLineItem.cwicr_id``, ``PlugCostAdjustment.cwicr_id``,
# ``OemEquivalentMatch.candidate_oem_sku``) and the source references carried
# in CNP ``cfp`` payloads. Each identifier is resolved against the
# ``PackageEvidenceIndex``; a well-formed citation that points at nothing real
# is INVALID. Citations are reported, never modified (Req 13.8).
#
# Finding references (``CitationCheck.finding_ref``):
#   compliance:{requirement_id}            ClauseAuditResult.citations[i]
#   bid:{vendor_id}:{line_id}              QuoteLineItem.citation (+ cwicr_id)
#   plug:{vendor_id}:{line_id}             PlugCostAdjustment.citation (+ cwicr_id)
#   equivalent:{requirement_id}:{oem_sku}  OemEquivalentMatch.citation (+ candidate_oem_sku)
#   prequal:{vendor_id}                    VendorPrequalScorecard.citations[i]
#   cnp:{vendor_id}:{line_id}              distinct source refs in the trace's payloads
# A reference that repeats within a report gets a ``#n`` suffix (n >= 2) so
# every finding stays addressable.
#
# Identifier fields outside a citation are checked together with the finding's
# single citation (QuoteLineItem / PlugCostAdjustment / OemEquivalentMatch each
# carry exactly one), so a fabricated ``cwicr_id`` or ``candidate_oem_sku``
# makes that finding's citation check INVALID.

CitationStatus = Literal["VALID", "INVALID"]
CITATION_VALID: Final = "VALID"
CITATION_INVALID: Final = "INVALID"

#: Allowed slack (PDF points) when checking a bbox against the page boundaries.
BBOX_TOLERANCE_PT: Final = 1.0

_PDF_SOURCE_TYPES: Final = frozenset({"pdf_text", "pdf_table"})
_URL_PREFIXES: Final = ("http://", "https://")
_QUOTE_ATTR_RE: Final = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)=([^;|]+)")
_NUMBER_RE: Final = re.compile(r"[-+]?\d[\d,]*(?:\.\d+)?(?:[eE][-+]?\d+)?")
_CWICR_COST_RE: Final = re.compile(r"unit cost USD\s*\$?\s*([-+]?[\d,]+(?:\.\d+)?)", re.I)
_IFC_CLASS_RE: Final = re.compile(r"^\s*(Ifc[A-Za-z0-9]+)\b")
_IFC_NO_PROPERTY_RE: Final = re.compile(r"no property set holds property '([^']+)'")
_ROW_REF_RE: Final = re.compile(r"^(?P<doc>.+):p(?P<page>\d+):r(?P<row>\d+)$")


@dataclass(frozen=True)
class CitationCheck:
    """Validation outcome of one citation (or CNP source reference) of one finding.

    ``citation`` is the original object exactly as the specialist emitted it:
    a ``ProvenanceCitation``, or for ``cnp:`` findings a read-only copy of the
    payload reference mapping. ``citation_index`` is its position in the
    finding's citation list (for ``cnp:`` findings, among the trace's distinct
    references); ``None`` marks a finding-level check with no citation to
    point at (a finding that carries no citation at all). ``checks`` names
    every check run on it, in order; ``reasons`` holds one
    ``"<field>: <reason>"`` entry per failed check (empty when VALID).
    """

    finding_ref: str
    citation_index: int | None
    citation: ProvenanceCitation | Mapping[str, Any] | None
    status: CitationStatus
    checks: tuple[str, ...]
    reasons: tuple[str, ...]

    @property
    def is_valid(self) -> bool:
        return self.status == CITATION_VALID


@dataclass(frozen=True)
class ValidationOutcome:
    """Typed Validator Service result: the Spec 1 report plus per-citation detail."""

    package_id: str
    report: AuditValidationReport
    citation_results: tuple[CitationCheck, ...]

    @property
    def invalid_results(self) -> tuple[CitationCheck, ...]:
        return tuple(c for c in self.citation_results if not c.is_valid)


class _Tally:
    """Counts checks per name and collects inconsistency lines for one run."""

    def __init__(self) -> None:
        self.counts: dict[str, int] = defaultdict(int)
        self.inconsistencies: list[str] = []


class _Run:
    """Checks applied to one citation; failures become ``reasons``."""

    def __init__(self, tally: _Tally) -> None:
        self._tally = tally
        self.checks: list[str] = []
        self.reasons: list[str] = []

    def record(self, name: str, field_name: str, failure: str | None) -> bool:
        """Record check ``name``; ``failure`` is ``None`` on success. Returns success."""
        self.checks.append(name)
        self._tally.counts[name] += 1
        if failure is not None:
            self.reasons.append(f"{field_name}: {failure}")
        return failure is None


class _RefAllocator:
    """Makes finding references unique within one validation run."""

    def __init__(self) -> None:
        self._seen: dict[str, int] = defaultdict(int)

    def __call__(self, base: str) -> str:
        self._seen[base] += 1
        n = self._seen[base]
        return base if n == 1 else f"{base}#{n}"


# -- value comparison helpers --------------------------------------------------


def _norm(text: str) -> str:
    return " ".join(text.split())


def _fold(text: str) -> str:
    return _norm(text).casefold()


def _parse_number(text: str) -> float | None:
    try:
        return float(text.strip().replace(",", ""))
    except ValueError:
        return None


def _numbers_in(text: str) -> list[float]:
    found = (_parse_number(m.group(0)) for m in _NUMBER_RE.finditer(text))
    return [n for n in found if n is not None]


def _same_number(a: float, b: float) -> bool:
    return math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-9)


def _scalar_matches(expected: Any, text: str) -> bool:
    """True if ``text`` (from a quote) states the catalog/model value ``expected``."""
    if isinstance(expected, bool):
        return _fold(text) == str(expected).casefold()
    if isinstance(expected, int | float):
        number = _parse_number(text)
        return number is not None and _same_number(float(expected), number)
    if isinstance(expected, str):
        return _fold(text) == _fold(expected)
    return _fold(text) == _fold(json.dumps(expected, sort_keys=True))


def _value_in_quote(value: BimScalar, quote: str) -> bool:
    """True if a BIM property value appears in a quote (lenient on number formatting)."""
    if value is None:
        return True
    if isinstance(value, bool):
        return str(value).casefold() in _fold(quote)
    if isinstance(value, int | float):
        return any(_same_number(float(value), n) for n in _numbers_in(quote))
    return _fold(str(value)) in _fold(quote)


def _fmt(value: Any) -> str:
    return repr(value)


# -- shared identifier checks ----------------------------------------------------


def _doc_failure(index: PackageEvidenceIndex, doc_id: Any) -> str | None:
    if not isinstance(doc_id, str) or not doc_id.strip():
        return f"doc_id {_fmt(doc_id)} is not a non-blank string"
    if index.has_doc(doc_id):
        return None
    if index.is_unreadable(doc_id):
        detail = "; ".join(e.reason for e in index.load_errors_for(doc_id) if e.fatal)
        return f"document {doc_id!r} could not be loaded ({detail})"
    return f"unknown doc_id {doc_id!r} (no such artifact in package {index.package_id!r})"


def _check_doc(
    index: PackageEvidenceIndex,
    run: _Run,
    doc_id: Any,
    expected_kind: DocKind | None,
    field_name: str = "doc_id",
) -> bool:
    """``doc_id`` resolves (13.2) and, if given, is an artifact of ``expected_kind``."""
    if not run.record("doc_id", field_name, _doc_failure(index, doc_id)):
        return False
    if expected_kind is None:
        return True
    kind = index.doc_kind(doc_id)
    failure = (
        None
        if kind == expected_kind
        else f"doc {doc_id!r} is a {kind} artifact, not {expected_kind}"
    )
    return run.record("doc_kind", field_name, failure)


def _check_page(
    index: PackageEvidenceIndex, run: _Run, doc_id: str, page_no: Any, field_name: str = "page_no"
) -> bool:
    """1 <= page_no <= page_count of the PDF (13.3)."""
    count = index.page_count(doc_id) or 0
    if page_no is None:
        failure: str | None = "missing on a PDF citation"
    elif not isinstance(page_no, int) or isinstance(page_no, bool):
        failure = f"{_fmt(page_no)} is not an integer page number"
    elif not 1 <= page_no <= count:
        failure = f"page {page_no} outside 1..{count} of {doc_id!r}"
    else:
        failure = None
    return run.record("pdf_page_bounds", field_name, failure)


def _check_row(
    index: PackageEvidenceIndex,
    run: _Run,
    doc_id: str,
    page_no: int,
    row_idx: Any,
    field_name: str = "row_idx",
) -> frozenset[str] | None:
    """The table row exists on that page; returns its cells."""
    cells: frozenset[str] | None = None
    if row_idx is None:
        failure: str | None = "missing on a pdf_table citation"
    elif not isinstance(row_idx, int) or isinstance(row_idx, bool):
        failure = f"{_fmt(row_idx)} is not an integer row index"
    else:
        cells = index.row_cells(doc_id, page_no, row_idx)
        failure = (
            None if cells is not None else f"no table row {row_idx} on page {page_no} of {doc_id!r}"
        )
    run.record("pdf_table_row", field_name, failure)
    return cells


def _check_ifc_guid_anywhere(index: PackageEvidenceIndex, run: _Run, ifc_guid: str) -> None:
    docs = index.ifc_guid_anywhere(ifc_guid)
    failure = None if docs else f"unknown ifc_guid {ifc_guid!r} (in no IFC model of the package)"
    run.record("ifc_guid", "ifc_guid", failure)


def _check_cwicr_id(
    index: PackageEvidenceIndex, run: _Run, cwicr_id: str, field_name: str = "cwicr_id"
) -> CwicrRate | None:
    rate = index.cwicr(cwicr_id)
    failure = None if rate is not None else f"unknown cwicr_id {cwicr_id!r} (not in CWICR database)"
    run.record("cwicr_id", field_name, failure)
    return rate


def _check_oem_sku(
    index: PackageEvidenceIndex, run: _Run, oem_sku: str, field_name: str = "oem_sku"
) -> OemFamilyEvidence | None:
    family = index.oem(oem_sku)
    failure = None if family is not None else f"unknown oem_sku {oem_sku!r} (not in OEM catalog)"
    run.record("oem_sku", field_name, failure)
    return family


# -- per source type -------------------------------------------------------------


def _check_pdf(index: PackageEvidenceIndex, run: _Run, cit: ProvenanceCitation) -> None:
    doc_id = cit.doc_id
    if not _check_page(index, run, doc_id, cit.page_no):
        return
    page_no = cit.page_no
    assert page_no is not None
    if cit.bbox is not None:
        size = index.page_size(doc_id, page_no)
        assert size is not None
        width, height = size
        x0, y0, x1, y1 = cit.bbox
        tol = BBOX_TOLERANCE_PT
        inside = x0 >= -tol and y0 >= -tol and x1 <= width + tol and y1 <= height + tol
        failure = (
            None
            if inside
            else f"bbox {cit.bbox} outside page {page_no} bounds (0, 0, {width:g}, {height:g})"
        )
        run.record("pdf_bbox_bounds", "bbox", failure)

    if cit.source_type == "pdf_table" or cit.row_idx is not None:
        cells = _check_row(index, run, doc_id, page_no, cit.row_idx)
        if cit.source_type == "pdf_table" and cells is not None:
            quote = _norm(cit.quote)
            failure = (
                None
                if any(_norm(c) == quote for c in cells)
                else f"quote {cit.quote!r} is not a cell of row {cit.row_idx} on page {page_no}"
            )
            run.record("pdf_table_quote", "quote", failure)
    if cit.source_type == "pdf_text":
        text = index.page_text(doc_id, page_no) or ""
        failure = (
            None
            if _norm(cit.quote) in _norm(text)
            else f"quote not found in the text of page {page_no} of {doc_id!r}"
        )
        run.record("pdf_text_quote", "quote", failure)


def _check_ifc(
    index: PackageEvidenceIndex, run: _Run, cit: ProvenanceCitation, doc_ok: bool
) -> None:
    guid = cit.ifc_guid
    if guid is None or not guid.strip():
        run.record("ifc_guid", "ifc_guid", "missing on an ifc_bim citation")
        return
    if not doc_ok:
        _check_ifc_guid_anywhere(index, run, guid)
        return
    doc_id = cit.doc_id
    element = index.ifc_element(doc_id, guid)
    if element is None:
        others = [d for d in index.ifc_guid_anywhere(guid) if d != doc_id]
        failure = (
            f"ifc_guid {guid!r} not in {doc_id!r} (present only in {others})"
            if others
            else f"unknown ifc_guid {guid!r} (in no IFC model of the package)"
        )
        run.record("ifc_guid", "ifc_guid", failure)
        return
    run.record("ifc_guid", "ifc_guid", None)

    section = cit.section
    if section is not None:
        has_prop = section in element.properties
        failure = (
            None if has_prop else f"element {guid!r} in {doc_id!r} has no property {section!r}"
        )
        run.record("ifc_property", "section", failure)
    else:
        has_prop = False

    # Quote consistency: lenient on formatting, strict on contradictions.
    problems: list[str] = []
    class_match = _IFC_CLASS_RE.match(cit.quote)
    if class_match and class_match.group(1) != element.ifc_class:
        problems.append(f"quote names {class_match.group(1)} but element is {element.ifc_class}")
    if has_prop:
        assert section is not None
        value = element.properties[section]
        marker = f"{section} = "
        stated = cit.quote.split(marker, 1)[1] if marker in cit.quote else cit.quote
        if not _value_in_quote(value, stated):
            problems.append(f"quote does not state the model value {section} = {value!r}")
    absent = _IFC_NO_PROPERTY_RE.search(cit.quote)
    if absent:
        prop = absent.group(1)
        held = sorted(k for k in element.properties if k.split(".", 1)[-1] == prop)
        if held:
            problems.append(f"quote says no property {prop!r} but the element holds {held}")
    run.record("ifc_quote", "quote", "; ".join(problems) if problems else None)


def _check_cwicr(index: PackageEvidenceIndex, run: _Run, cit: ProvenanceCitation) -> None:
    if cit.cwicr_id is None or not cit.cwicr_id.strip():
        run.record("cwicr_id", "cwicr_id", "missing on a cwicr_db citation")
        return
    rate = _check_cwicr_id(index, run, cit.cwicr_id)
    if rate is None:
        return
    problems: list[str] = []
    if _fold(rate.description) not in _fold(cit.quote):
        problems.append(f"quote does not contain the rate description {rate.description!r}")
    cost = _CWICR_COST_RE.search(cit.quote)
    if cost:
        stated = _parse_number(cost.group(1))
        if stated is None or not _same_number(stated, rate.unit_cost_usd):
            problems.append(
                f"quote unit cost {cost.group(1)} != database {rate.unit_cost_usd:,.2f}"
            )
    run.record("cwicr_quote", "quote", "; ".join(problems) if problems else None)


def _oem_attribute_problems(family: OemFamilyEvidence, quote: str) -> list[str]:
    problems: list[str] = []
    for match in _QUOTE_ATTR_RE.finditer(quote):
        attr, text = match.group(1), match.group(2).strip()
        if attr == "category":
            if family.category is None or _fold(text) != _fold(family.category):
                problems.append(f"category={text!r} but catalog category is {family.category!r}")
        elif attr in family.unverified_attributes:
            problems.append(f"value asserted for unverified attribute {attr}={text!r}")
        elif attr not in family.verified_attributes or attr not in family.attributes:
            problems.append(f"{attr} is not a verified catalog attribute of {family.oem_sku!r}")
        elif not _scalar_matches(family.attributes[attr], text):
            problems.append(f"{attr}={text!r} but catalog has {family.attributes[attr]!r}")
    return problems


def _check_oem(index: PackageEvidenceIndex, run: _Run, cit: ProvenanceCitation) -> None:
    if cit.oem_sku is None or not cit.oem_sku.strip():
        run.record("oem_sku", "oem_sku", "missing on an oem_catalog citation")
        return
    family = _check_oem_sku(index, run, cit.oem_sku)
    if family is None:
        return
    problems = _oem_attribute_problems(family, cit.quote)
    run.record("oem_quote_attributes", "quote", "; ".join(problems) if problems else None)
    if cit.section is not None and cit.section.strip().startswith(_URL_PREFIXES):
        failure = (
            None
            if cit.section.strip() in family.reference_urls
            else f"{cit.section!r} is not a reference URL of {family.oem_sku!r}"
        )
        run.record("oem_reference_url", "section", failure)


def _check_prequal(
    index: PackageEvidenceIndex, run: _Run, cit: ProvenanceCitation, vendor_id: str | None
) -> None:
    section = cit.section
    if section is None or not section.strip():
        run.record("prequal_section", "section", "missing on a prequal_registry citation")
        return
    indexed = index.registry_quote(section)
    if not run.record(
        "prequal_section",
        "section",
        None if indexed is not None else f"unknown registry section {section!r}",
    ):
        return
    assert indexed is not None
    failure = (
        None
        if _norm(cit.quote) == _norm(indexed)
        else f"quote differs from registry section {section!r}: {indexed!r}"
    )
    run.record("prequal_quote", "quote", failure)
    if vendor_id is not None and "/" in section:
        owner = section.split("/", 1)[0]
        failure = None if owner == vendor_id else f"section belongs to {owner!r}, not {vendor_id!r}"
        run.record("prequal_vendor", "section", failure)


def _check_citation(
    index: PackageEvidenceIndex,
    run: _Run,
    cit: ProvenanceCitation,
    *,
    vendor_id: str | None = None,
) -> None:
    """Resolve every populated field of one citation against the evidence index."""
    st = cit.source_type
    doc_ok = _check_doc(index, run, cit.doc_id, SOURCE_TYPE_DOC_KINDS[st])

    if st in _PDF_SOURCE_TYPES:
        if doc_ok:
            _check_pdf(index, run, cit)
    else:
        for name in ("page_no", "row_idx", "bbox"):
            if getattr(cit, name) is not None:
                run.record("locator_fields", name, f"set on a {st} citation; it cannot resolve")
        if st == "ifc_bim":
            _check_ifc(index, run, cit, doc_ok)
        elif st == "cwicr_db":
            _check_cwicr(index, run, cit)
        elif st == "oem_catalog":
            _check_oem(index, run, cit)
        else:
            _check_prequal(index, run, cit, vendor_id)

    # Identifiers populated on a citation of another source type must resolve too.
    if st != "ifc_bim" and cit.ifc_guid is not None:
        _check_ifc_guid_anywhere(index, run, cit.ifc_guid)
    if st != "cwicr_db" and cit.cwicr_id is not None:
        _check_cwicr_id(index, run, cit.cwicr_id)
    if st != "oem_catalog" and cit.oem_sku is not None:
        _check_oem_sku(index, run, cit.oem_sku)


def _check_cnp_ref(index: PackageEvidenceIndex, run: _Run, ref: Mapping[str, Any]) -> None:
    """Check one CNP payload reference (``vendor_citation_ref`` or ``governing_scope``)."""
    if "bid_form_doc_id" in ref or "bid_form_row_ref" in ref:
        doc_id = ref.get("bid_form_doc_id")
        if _check_doc(index, run, doc_id, DOC_KIND_PDF, "bid_form_doc_id"):
            row_ref = ref.get("bid_form_row_ref")
            match = _ROW_REF_RE.match(row_ref) if isinstance(row_ref, str) else None
            if match is None or match.group("doc") != doc_id:
                run.record(
                    "pdf_table_row",
                    "bid_form_row_ref",
                    f"{row_ref!r} is not a '<doc_id>:p<page>:r<row>' ref into {doc_id!r}",
                )
            else:
                page_no = int(match.group("page"))
                if _check_page(index, run, doc_id, page_no, "bid_form_row_ref"):
                    _check_row(
                        index, run, doc_id, page_no, int(match.group("row")), "bid_form_row_ref"
                    )
        revision = ref.get("quantity_revision_id")
        if revision is not None:
            _check_doc(index, run, revision, DOC_KIND_IFC, "quantity_revision_id")
        return

    source_type = ref.get("source_type")
    kind = SOURCE_TYPE_DOC_KINDS.get(source_type) if isinstance(source_type, str) else None
    if kind is None:
        run.record("source_type", "source_type", f"unknown source_type {source_type!r}")
    doc_id = ref.get("doc_id")
    doc_ok = _check_doc(index, run, doc_id, kind)
    if doc_ok and kind == DOC_KIND_PDF:
        page_no = ref.get("page_no")
        if _check_page(index, run, doc_id, page_no) and (
            source_type == "pdf_table" or ref.get("row_idx") is not None
        ):
            _check_row(index, run, doc_id, page_no, ref.get("row_idx"))
    for name, check in (
        ("ifc_guid", _check_ifc_guid_anywhere),
        ("cwicr_id", _check_cwicr_id),
        ("oem_sku", _check_oem_sku),
    ):
        value = ref.get(name)
        if value is not None:
            if isinstance(value, str):
                check(index, run, value)
            else:
                run.record(name, name, f"{_fmt(value)} is not a string identifier")


def _cnp_refs(trace: CnpClarificationTrace) -> list[Mapping[str, Any]]:
    """Distinct source references in a trace's message payloads, in first-seen order."""
    refs: list[Mapping[str, Any]] = []
    seen: set[str] = set()
    for message in trace.messages:
        for key in ("vendor_citation_ref", "governing_scope"):
            ref = message.payload.get(key)
            if not isinstance(ref, Mapping):
                continue
            canonical = json.dumps(ref, sort_keys=True, default=repr)
            if canonical not in seen:
                seen.add(canonical)
                refs.append(MappingProxyType(dict(ref)))
    return refs


# -- report walker ---------------------------------------------------------------


def _compliance_refs(report: ComplianceReport) -> list[str]:
    alloc = _RefAllocator()
    return [alloc(f"compliance:{r.requirement_id}") for r in report.results]


def _resolve_now(now: datetime | Callable[[], datetime] | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    return now() if callable(now) else now


def validate_pipeline_evidence(
    package_id: str,
    index: PackageEvidenceIndex,
    *,
    compliance: ComplianceReport,
    bid_leveling: BidLevelingReport,
    schedule_risk: ScheduleRiskReport,
    prequalification: PrequalificationReport,
    now: datetime | Callable[[], datetime] | None = None,
) -> ValidationOutcome:
    """Validate every citation of the four specialist reports against real evidence.

    Returns a ``ValidationOutcome`` whose ``report`` is the Spec 1
    ``AuditValidationReport`` (Req 13.11): ``checks_performed`` lists
    ``"<check>:<count>"`` sorted by check name, ``inconsistencies_found`` holds
    one ``"<finding_ref> citation[<i>] <field>: <reason>"`` line per failed
    check, and ``is_valid`` is true only when there are none.
    ``citation_results`` records the outcome and reasons of every citation
    (Req 13.9) and carries each original citation unchanged (Req 13.8).

    A report whose ``package_id`` differs from ``package_id`` is an
    inconsistency. Raises ``ValueError`` if ``index`` was built for another
    package, since its evidence cannot vouch for these reports.
    """
    if index.package_id != package_id:
        raise ValueError(f"evidence index is for package {index.package_id!r}, not {package_id!r}")
    tally = _Tally()
    results: list[CitationCheck] = []

    for stage, report in (
        ("compliance", compliance),
        ("bid_leveling", bid_leveling),
        ("schedule_risk", schedule_risk),
        ("prequalification", prequalification),
    ):
        tally.counts["report_package_id"] += 1
        if report.package_id != package_id:
            tally.inconsistencies.append(
                f"{stage} report package_id: {report.package_id!r} is not {package_id!r}"
            )

    def add(
        finding_ref: str,
        position: int | None,
        citation: ProvenanceCitation | Mapping[str, Any] | None,
        run: _Run,
    ) -> None:
        label = "finding" if position is None else f"citation[{position}]"
        tally.inconsistencies.extend(f"{finding_ref} {label} {r}" for r in run.reasons)
        results.append(
            CitationCheck(
                finding_ref=finding_ref,
                citation_index=position,
                citation=citation,
                status=CITATION_INVALID if run.reasons else CITATION_VALID,
                checks=tuple(run.checks),
                reasons=tuple(run.reasons),
            )
        )

    def no_citation(finding_ref: str) -> None:
        run = _Run(tally)
        run.record("finding_has_citation", "citations", "finding carries no citation")
        add(finding_ref, None, None, run)

    # Stage 1: compliance verdicts.
    for ref, result in zip(_compliance_refs(compliance), compliance.results, strict=True):
        if not result.citations:
            no_citation(ref)
        for i, cit in enumerate(result.citations):
            run = _Run(tally)
            _check_citation(index, run, cit)
            add(ref, i, cit, run)

    # Stage 2: bid leveling lines, plugs, and CNP clarification references.
    alloc = _RefAllocator()
    for bid in bid_leveling.vendor_bids:
        for item in bid.line_items:
            run = _Run(tally)
            _check_citation(index, run, item.citation)
            if item.cwicr_id is not None:
                _check_cwicr_id(index, run, item.cwicr_id, "line_item.cwicr_id")
            add(alloc(f"bid:{bid.vendor_id}:{item.line_id}"), 0, item.citation, run)
        for plug in bid.plug_adjustments:
            run = _Run(tally)
            _check_citation(index, run, plug.citation)
            if plug.cwicr_id is not None:
                _check_cwicr_id(index, run, plug.cwicr_id, "plug.cwicr_id")
                cited = plug.citation.cwicr_id
                failure = (
                    None
                    if cited is None or cited == plug.cwicr_id
                    else f"{plug.cwicr_id!r} differs from the citation's cwicr_id {cited!r}"
                )
                run.record("plug_cwicr_consistency", "plug.cwicr_id", failure)
            add(alloc(f"plug:{bid.vendor_id}:{plug.line_id}"), 0, plug.citation, run)
        for trace in bid.clarification_traces:
            ref = alloc(f"cnp:{trace.vendor_id}:{trace.line_id}")
            for i, cnp_ref in enumerate(_cnp_refs(trace)):
                run = _Run(tally)
                _check_cnp_ref(index, run, cnp_ref)
                add(ref, i, cnp_ref, run)

    # Stage 3: OEM equivalents (forecasts and nodes carry no citations).
    for match in schedule_risk.equivalents:
        run = _Run(tally)
        _check_citation(index, run, match.citation)
        sku = match.candidate_oem_sku
        _check_oem_sku(index, run, sku, "candidate_oem_sku")
        cited = match.citation.oem_sku
        run.record(
            "equivalent_sku_consistency",
            "candidate_oem_sku",
            None if cited == sku else f"{sku!r} differs from the citation's oem_sku {cited!r}",
        )
        add(alloc(f"equivalent:{match.original_requirement_id}:{sku}"), 0, match.citation, run)

    # Stage 4: prequalification scorecards.
    for card in prequalification.scorecards:
        ref = alloc(f"prequal:{card.vendor_id}")
        if not card.citations:
            no_citation(ref)
        for i, cit in enumerate(card.citations):
            run = _Run(tally)
            _check_citation(index, run, cit, vendor_id=card.vendor_id)
            add(ref, i, cit, run)

    report = AuditValidationReport(
        report_id=f"{package_id}::validation",
        checks_performed=[f"{name}:{tally.counts[name]}" for name in sorted(tally.counts)],
        inconsistencies_found=list(tally.inconsistencies),
        is_valid=not tally.inconsistencies,
        generated_at=_resolve_now(now),
    )
    return ValidationOutcome(package_id=package_id, report=report, citation_results=tuple(results))


# -- downstream use of the outcome -------------------------------------------------


def invalid_findings(outcome: ValidationOutcome) -> dict[str, tuple[str, ...]]:
    """``finding_ref -> reasons`` for every finding with at least one INVALID check.

    Reasons are ``"citation[<i>] <field>: <reason>"`` (``"finding ..."`` for a
    finding without citations). Bid lines, plugs, OEM equivalents and CNP
    traces have no verdict field in their frozen contracts, so the pipeline and
    H-CAIL gate must treat every finding listed here as ``ALERT`` evidence.
    Prequalification scorecards are listed here too; compliance results are
    additionally rewritten by ``apply_validation_downgrades``.
    """
    found: dict[str, list[str]] = {}
    for check in outcome.invalid_results:
        label = "finding" if check.citation_index is None else f"citation[{check.citation_index}]"
        found.setdefault(check.finding_ref, []).extend(f"{label} {r}" for r in check.reasons)
    return {ref: tuple(reasons) for ref, reasons in found.items()}


def apply_validation_downgrades(
    compliance: ComplianceReport, outcome: ValidationOutcome
) -> ComplianceReport:
    """Downgrade compliance results with an INVALID citation to ``ALERT`` (Req 13.10).

    Every result is kept, in order. A result with at least one INVALID check
    becomes a new ``ClauseAuditResult`` (``model_copy``) with verdict
    ``ALERT`` (verdicts only ever move to ``ALERT``) and its rationale extended
    with ``"Validator: citation[<i>] invalid: <reason>"`` per failure; its
    citations, values and requirement id are left unchanged so the original
    claim is preserved (Req 13.8). Results without failures are returned as is.

    Raises ``ValueError`` if ``outcome`` was not produced from this report
    (different package, or citations that do not match the report's).
    """
    if outcome.package_id != compliance.package_id:
        raise ValueError(
            f"validation outcome is for {outcome.package_id!r}, "
            f"not compliance package {compliance.package_id!r}"
        )
    by_ref: dict[str, list[CitationCheck]] = defaultdict(list)
    for check in outcome.citation_results:
        if check.finding_ref.startswith("compliance:"):
            by_ref[check.finding_ref].append(check)
    refs = _compliance_refs(compliance)
    if set(by_ref) - set(refs):
        raise ValueError("validation outcome holds compliance findings not in this report")

    downgraded: list[ClauseAuditResult] = []
    for ref, result in zip(refs, compliance.results, strict=True):
        if ref not in by_ref:
            raise ValueError(f"validation outcome holds no checks for {ref!r}")
        notes: list[str] = []
        for check in by_ref[ref]:
            i = check.citation_index
            if i is not None and (
                i >= len(result.citations) or result.citations[i] != check.citation
            ):
                raise ValueError(f"validation outcome does not match citations of {ref!r}")
            if check.is_valid:
                continue
            label = "finding" if i is None else f"citation[{i}]"
            notes.extend(f"Validator: {label} invalid: {reason}" for reason in check.reasons)
        if not notes:
            downgraded.append(result)
            continue
        rationale = "; ".join([result.rationale, *notes]) if result.rationale else "; ".join(notes)
        downgraded.append(
            result.model_copy(update={"verdict": Verdict.ALERT, "rationale": rationale})
        )
    return compliance.model_copy(update={"results": downgraded})


#: Risk trigger appended to a prequalification scorecard downgraded by the validator.
VALIDATOR_INVALID_CITATION_TRIGGER: Final = "VALIDATOR_INVALID_CITATION"


def apply_prequal_downgrades(
    prequalification: PrequalificationReport, outcome: ValidationOutcome
) -> PrequalificationReport:
    """Downgrade scorecards with an INVALID citation to ``ALERT`` (Req 13.10).

    Mirrors ``apply_validation_downgrades`` for ``prequal:{vendor_id}``
    findings. Every scorecard is kept, in order. A scorecard with at least one
    INVALID check becomes a ``model_copy`` with verdict ``ALERT`` and the risk
    trigger ``VALIDATOR_INVALID_CITATION`` appended (once); its citations,
    numeric score and existing triggers are left unchanged (Req 13.8).
    Scorecards without failures are returned as is.

    Raises ``ValueError`` if ``outcome`` was not produced from this report
    (different package, or citations that do not match the report's).
    """
    if outcome.package_id != prequalification.package_id:
        raise ValueError(
            f"validation outcome is for {outcome.package_id!r}, "
            f"not prequalification package {prequalification.package_id!r}"
        )
    by_ref: dict[str, list[CitationCheck]] = defaultdict(list)
    for check in outcome.citation_results:
        if check.finding_ref.startswith("prequal:"):
            by_ref[check.finding_ref].append(check)
    alloc = _RefAllocator()
    refs = [alloc(f"prequal:{card.vendor_id}") for card in prequalification.scorecards]
    if set(by_ref) - set(refs):
        raise ValueError("validation outcome holds prequal findings not in this report")

    downgraded = []
    for ref, card in zip(refs, prequalification.scorecards, strict=True):
        if ref not in by_ref:
            raise ValueError(f"validation outcome holds no checks for {ref!r}")
        invalid = False
        for check in by_ref[ref]:
            i = check.citation_index
            if i is not None and (i >= len(card.citations) or card.citations[i] != check.citation):
                raise ValueError(f"validation outcome does not match citations of {ref!r}")
            invalid = invalid or not check.is_valid
        if not invalid:
            downgraded.append(card)
            continue
        triggers = list(card.risk_triggers)
        if VALIDATOR_INVALID_CITATION_TRIGGER not in triggers:
            triggers.append(VALIDATOR_INVALID_CITATION_TRIGGER)
        downgraded.append(
            card.model_copy(update={"verdict": Verdict.ALERT, "risk_triggers": triggers})
        )
    return prequalification.model_copy(update={"scorecards": downgraded})
