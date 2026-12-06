"""Shared, deterministic package evidence layer for the four specialists.

Every specialist reads a procurement package through this module, so package
discovery, PDF table reconstruction, header/footnote parsing, IFC lookups and
citation construction behave identically everywhere. The rules implemented
here are the ones in ``data/DATASET_CONTRACT.md`` (sections A-D, I, J11).

Properties:

- Pure deterministic Python. No LLM, no HTTP client, no stdout output (logging
  only, which the application routes to stderr).
- Generic. Nothing branches on a package id, vendor name or file name. Documents
  are classified by their page-1 header lines, tables by their exact header row.
- Never fabricates provenance. Table citations are the Spec 1 ``parse_pdf``
  citations, reused as-is. Derived citations only narrow an existing one using
  real data (``section`` from the Section column, ``quote`` from a real text
  line with the page bbox dropped).

Public API
----------
Header constants: ``REQUIREMENT_SCHEDULE_HEADER``, ``BID_FORM_HEADER``,
``ITEMIZED_QUOTE_HEADER``, ``TECHNICAL_DECLARATION_HEADER`` and ``TableKind``.

Discovery: ``discover_package`` -> ``PackageManifest`` (with
``RequirementDocument``, ``VendorQuoteDocument``, ``IfcRevision``,
``UnreadableDocument``).

Tables: ``extract_tables`` -> ``ExtractedTable`` / ``TableRow`` / ``TableCell``.

Text: ``page_text_citation``, ``parse_header_fields``, ``page_header_fields``,
``parse_footnotes`` -> ``Footnote``.

IFC: ``load_bim_revision`` -> ``BimRevisionIndex``, ``element_parameter_value``
-> ``ElementParameterValue``, ``AmbiguousElementParameterError``,
``count_elements``.

Citations: ``table_cell_citation``, ``with_section``, ``ifc_element_citation``.
"""

from __future__ import annotations

import itertools
import logging
import re
import typing
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any

from aegis_procure.contracts import BimElementSnapshot, ProvenanceCitation, SpecRequirement
from aegis_procure.ingestion.docling_parser import parse_pdf
from aegis_procure.ingestion.ifc_bridge import extract_all_snapshots, load_ifc

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Table header constants (duplicated from DATASET_CONTRACT.md sections A-C;
# the data/ generator is deliberately not imported at runtime).
# ---------------------------------------------------------------------------

REQUIREMENT_SCHEDULE_HEADER: tuple[str, ...] = (
    "Clause ID",
    "Parameter",
    "Operator",
    "Required Value",
    "Unit",
    "Applies To",
    "Section",
)
BID_FORM_HEADER: tuple[str, ...] = (
    "Item Code",
    "Description",
    "Unit",
    "Quantity Basis",
    "CWICR Ref",
)
ITEMIZED_QUOTE_HEADER: tuple[str, ...] = (
    "Item Code",
    "Description",
    "Qty",
    "Unit",
    "Unit Price",
    "Extended",
    "Note",
)
TECHNICAL_DECLARATION_HEADER: tuple[str, ...] = ("Parameter", "Declared Value", "Unit")


class TableKind(StrEnum):
    REQUIREMENT_SCHEDULE = "REQUIREMENT_SCHEDULE"
    BID_FORM = "BID_FORM"
    ITEMIZED_QUOTE = "ITEMIZED_QUOTE"
    TECHNICAL_DECLARATION = "TECHNICAL_DECLARATION"
    UNKNOWN = "UNKNOWN"


_HEADER_KINDS: Mapping[tuple[str, ...], TableKind] = MappingProxyType(
    {
        REQUIREMENT_SCHEDULE_HEADER: TableKind.REQUIREMENT_SCHEDULE,
        BID_FORM_HEADER: TableKind.BID_FORM,
        ITEMIZED_QUOTE_HEADER: TableKind.ITEMIZED_QUOTE,
        TECHNICAL_DECLARATION_HEADER: TableKind.TECHNICAL_DECLARATION,
    }
)

# Page-1 header keys (contract sections A and C).
HEADER_DOCUMENT_ID = "Document ID"
HEADER_AUTHORITY = "Authority"
HEADER_ISSUED = "Issued"
HEADER_VENDOR_ID = "Vendor ID"

VENDOR_ID_PREFIX = "VEND-"
SCHEDULE_FILENAME = "schedule_cpm.json"
QUOTES_SUBDIR = "quotes"

# Authority literals accepted by Spec 1 ``SpecRequirement.authority``.
AUTHORITY_LITERALS: frozenset[str] = frozenset(
    typing.get_args(SpecRequirement.model_fields["authority"].annotation)
)

# ---------------------------------------------------------------------------
# Table reconstruction
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TableCell:
    """One reconstructed cell. ``text`` and ``citation`` are ``None`` for a blank cell
    (Spec 1 emits no citation for blank cells)."""

    text: str | None
    citation: ProvenanceCitation | None


_BLANK = TableCell(text=None, citation=None)


@dataclass(frozen=True)
class TableRow:
    """A data row (``row_idx`` >= 1) of a reconstructed table.

    ``cells`` maps every header column name to a ``TableCell``; blank columns
    are present with ``text=None``.
    """

    doc_id: str
    page_no: int
    row_idx: int
    cells: Mapping[str, TableCell]

    @property
    def row_ref(self) -> str:
        """Stable reference ``"<doc_id>:p<page_no>:r<row_idx>"`` for this row."""
        return row_ref(self.doc_id, self.page_no, self.row_idx)

    def text(self, column: str) -> str | None:
        return self.cells.get(column, _BLANK).text

    def citation(self, column: str) -> ProvenanceCitation | None:
        return self.cells.get(column, _BLANK).citation

    def citations(self) -> tuple[ProvenanceCitation, ...]:
        """All non-blank cell citations, in header column order."""
        return tuple(c.citation for c in self.cells.values() if c.citation is not None)

    def texts(self) -> dict[str, str | None]:
        return {name: cell.text for name, cell in self.cells.items()}


@dataclass(frozen=True)
class ExtractedTable:
    """A table identified by its header row, possibly spanning continuation pages."""

    doc_id: str
    kind: TableKind
    header: tuple[str, ...]
    pages: tuple[int, ...]
    rows: tuple[TableRow, ...]
    header_citations: tuple[ProvenanceCitation, ...]


def row_ref(doc_id: str, page_no: int, row_idx: int) -> str:
    return f"{doc_id}:p{page_no}:r{row_idx}"


def _x_center(bbox: tuple[float, float, float, float]) -> float:
    return (bbox[0] + bbox[2]) / 2.0


def _page_table(
    doc_id: str, page_no: int, cells: Sequence[ProvenanceCitation]
) -> tuple[tuple[str, ...], tuple[ProvenanceCitation, ...], list[TableRow]] | None:
    """Rebuild the single table on one page, or ``None`` if it cannot be rebuilt."""
    header_cells = sorted(
        (c for c in cells if c.row_idx == 0),
        key=lambda c: c.bbox[0] if c.bbox is not None else -1.0,
    )
    if not header_cells:
        logger.warning("%s page %d: table cells without a header row; skipped", doc_id, page_no)
        return None
    if any(c.bbox is None for c in header_cells):
        logger.warning("%s page %d: header cell without bbox; skipped", doc_id, page_no)
        return None
    ranges: list[tuple[float, float]] = [
        (c.bbox[0], c.bbox[2])
        for c in header_cells
        if c.bbox is not None  # all set, checked above
    ]
    for (_, prev_x1), (next_x0, _) in itertools.pairwise(ranges):
        if next_x0 < prev_x1:
            logger.warning(
                "%s page %d: overlapping header cells (more than one table?); skipped",
                doc_id,
                page_no,
            )
            return None
    header = tuple(c.quote for c in header_cells)
    if len(set(header)) != len(header):
        logger.warning("%s page %d: duplicate header names %r; skipped", doc_id, page_no, header)
        return None

    by_row: dict[int, list[ProvenanceCitation]] = defaultdict(list)
    for c in cells:
        if c.row_idx is not None and c.row_idx > 0:
            by_row[c.row_idx].append(c)

    rows: list[TableRow] = []
    for idx in sorted(by_row):
        assigned: dict[str, TableCell] = {}
        for c in by_row[idx]:
            column = None
            if c.bbox is not None:
                xc = _x_center(c.bbox)
                for name, (x0, x1) in zip(header, ranges, strict=True):
                    if x0 <= xc <= x1:
                        column = name
                        break
            if column is None:
                logger.warning(
                    "%s page %d row %d: cell %r not inside any header column; ignored",
                    doc_id,
                    page_no,
                    idx,
                    c.quote,
                )
                continue
            if column in assigned:
                logger.warning(
                    "%s page %d row %d: two cells in column %r; ignored %r",
                    doc_id,
                    page_no,
                    idx,
                    column,
                    c.quote,
                )
                continue
            assigned[column] = TableCell(text=c.quote, citation=c)
        rows.append(
            TableRow(
                doc_id=doc_id,
                page_no=page_no,
                row_idx=idx,
                cells=MappingProxyType({name: assigned.get(name, _BLANK) for name in header}),
            )
        )
    return header, tuple(header_cells), rows


def extract_tables(citations: Iterable[ProvenanceCitation], doc_id: str) -> list[ExtractedTable]:
    """Reconstruct the tables of one document from Spec 1 ``pdf_table`` citations.

    Contract section I: at most one table per page; ``row_idx`` 0 is the header
    row on every page holding the table; a cell's column is the header cell whose
    bbox x-range contains the cell's bbox x-center. Consecutive pages with an
    identical header row are merged into one table (continuation pages).
    """
    by_page: dict[int, list[ProvenanceCitation]] = defaultdict(list)
    for c in citations:
        if c.source_type == "pdf_table" and c.doc_id == doc_id and c.page_no is not None:
            by_page[c.page_no].append(c)

    tables: list[ExtractedTable] = []
    for page_no in sorted(by_page):
        rebuilt = _page_table(doc_id, page_no, by_page[page_no])
        if rebuilt is None:
            continue
        header, header_citations, rows = rebuilt
        prev = tables[-1] if tables else None
        if prev is not None and prev.header == header and prev.pages[-1] == page_no - 1:
            tables[-1] = ExtractedTable(
                doc_id=doc_id,
                kind=prev.kind,
                header=header,
                pages=(*prev.pages, page_no),
                rows=(*prev.rows, *rows),
                header_citations=prev.header_citations,
            )
            continue
        tables.append(
            ExtractedTable(
                doc_id=doc_id,
                kind=_HEADER_KINDS.get(header, TableKind.UNKNOWN),
                header=header,
                pages=(page_no,),
                rows=tuple(rows),
                header_citations=header_citations,
            )
        )
    return tables


# ---------------------------------------------------------------------------
# Page text helpers: header lines and footnotes
# ---------------------------------------------------------------------------

_KEY_VALUE_RE = re.compile(r"^([A-Za-z][A-Za-z ]*?):\s*(.*?)\s*$")
_FOOTNOTE_RE = re.compile(r"^Note\s+(\d+):\s*(.+?)\s*$")


def page_text_citation(
    citations: Iterable[ProvenanceCitation], page_no: int
) -> ProvenanceCitation | None:
    """The Spec 1 ``pdf_text`` citation for ``page_no`` (whole page text), if any."""
    for c in citations:
        if c.source_type == "pdf_text" and c.page_no == page_no:
            return c
    return None


def parse_header_fields(text: str) -> dict[str, str]:
    """Parse the leading ``Key: value`` lines of a page's text.

    Parsing stops at the first line that is not ``Key: value``, so narrative
    text later on the page is never read as a header field. A repeated key
    keeps its first value.
    """
    fields: dict[str, str] = {}
    for line in text.splitlines():
        m = _KEY_VALUE_RE.match(line.strip())
        if m is None:
            break
        fields.setdefault(m.group(1).strip(), m.group(2))
    return fields


def page_header_fields(
    citations: Iterable[ProvenanceCitation], page_no: int = 1
) -> tuple[dict[str, str], ProvenanceCitation | None]:
    """Header fields of ``page_no`` plus the page citation they came from."""
    cit = page_text_citation(citations, page_no)
    if cit is None:
        return {}, None
    return parse_header_fields(cit.quote), cit


@dataclass(frozen=True)
class Footnote:
    """One ``Note N: ...`` line. ``line`` is the full line, ``text`` the part after
    the colon. ``citation`` is the page citation narrowed to that line (same
    doc_id/page_no, ``quote`` = the line, page bbox dropped because it is not the
    line's bbox)."""

    number: int
    text: str
    line: str
    citation: ProvenanceCitation


def parse_footnotes(citations: Iterable[ProvenanceCitation]) -> dict[int, Footnote]:
    """Collect ``Note N: <text>`` lines from every ``pdf_text`` citation.

    A note number defined twice with different text is ambiguous and is dropped
    (logged), so a caller sees it as missing rather than guessing.
    """
    found: dict[int, Footnote] = {}
    conflicting: set[int] = set()
    for c in citations:
        if c.source_type != "pdf_text":
            continue
        for raw in c.quote.splitlines():
            line = raw.strip()
            m = _FOOTNOTE_RE.match(line)
            if m is None:
                continue
            number = int(m.group(1))
            note = Footnote(
                number=number,
                text=m.group(2),
                line=line,
                citation=c.model_copy(update={"quote": line, "bbox": None}),
            )
            existing = found.get(number)
            if existing is not None and existing.line != line:
                conflicting.add(number)
            found.setdefault(number, note)
    for number in conflicting:
        logger.warning("Footnote %d defined more than once with different text; dropped", number)
        found.pop(number, None)
    return found


# ---------------------------------------------------------------------------
# Package discovery
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RequirementDocument:
    """A spec / RFI / addendum PDF (page 1 carries ``Authority:``)."""

    doc_id: str
    path: Path
    authority: str
    issued: datetime | None
    header_fields: Mapping[str, str]
    header_citation: ProvenanceCitation


@dataclass(frozen=True)
class VendorQuoteDocument:
    """A vendor quote PDF (page 1 carries ``Vendor ID: VEND-...``)."""

    doc_id: str
    path: Path
    vendor_id: str
    header_fields: Mapping[str, str]
    header_citation: ProvenanceCitation


@dataclass(frozen=True)
class IfcRevision:
    revision_id: str  # IFC file stem, also the citation doc_id (contract J11)
    path: Path


@dataclass(frozen=True)
class UnreadableDocument:
    doc_id: str
    path: Path
    reason: str


@dataclass(frozen=True)
class PackageManifest:
    """Everything discovered in one package directory, parsed once.

    ``citations_by_doc`` and ``tables_by_doc`` cache the Spec 1 ``parse_pdf``
    output and its reconstructed tables for every readable PDF, so specialists
    never re-parse. ``ifc_revisions`` are sorted by file stem; the last one is
    the latest (governing) revision (contract section D).
    """

    package_id: str
    package_dir: Path
    requirement_documents: tuple[RequirementDocument, ...]
    vendor_quotes: tuple[VendorQuoteDocument, ...]
    unclassified_doc_ids: tuple[str, ...]
    unreadable_documents: tuple[UnreadableDocument, ...]
    ifc_revisions: tuple[IfcRevision, ...]
    schedule_path: Path | None
    citations_by_doc: Mapping[str, tuple[ProvenanceCitation, ...]] = field(repr=False)
    tables_by_doc: Mapping[str, tuple[ExtractedTable, ...]] = field(repr=False)

    @property
    def latest_ifc_revision(self) -> IfcRevision | None:
        return self.ifc_revisions[-1] if self.ifc_revisions else None

    @property
    def previous_ifc_revision(self) -> IfcRevision | None:
        return self.ifc_revisions[-2] if len(self.ifc_revisions) >= 2 else None

    def citations(self, doc_id: str) -> tuple[ProvenanceCitation, ...]:
        return self.citations_by_doc.get(doc_id, ())

    def tables(self, doc_id: str, kind: TableKind | None = None) -> tuple[ExtractedTable, ...]:
        tables = self.tables_by_doc.get(doc_id, ())
        return tables if kind is None else tuple(t for t in tables if t.kind == kind)

    def rows(self, doc_id: str, kind: TableKind) -> tuple[TableRow, ...]:
        """All data rows of ``kind`` tables in one document, in table order."""
        return tuple(row for t in self.tables(doc_id, kind) for row in t.rows)

    def quote_for_vendor(self, vendor_id: str) -> VendorQuoteDocument | None:
        for q in self.vendor_quotes:
            if q.vendor_id == vendor_id:
                return q
        return None


def _parse_issued(raw: str | None, doc_id: str) -> datetime | None:
    if raw is None:
        return None
    try:
        value = datetime.fromisoformat(raw.strip())
    except ValueError:
        logger.warning("%s: unparseable Issued value %r; timestamp left empty", doc_id, raw)
        return None
    offset = value.utcoffset()
    if offset is None or offset.total_seconds() != 0:
        logger.warning("%s: Issued value %r is not UTC; timestamp left empty", doc_id, raw)
        return None
    return value


def discover_package(
    package_dir: Path, *, airgap_strict: bool, package_id: str | None = None
) -> PackageManifest:
    """Discover and parse one package directory.

    Every ``*.pdf`` in ``package_dir`` and ``package_dir/quotes`` is parsed once
    with Spec 1 ``parse_pdf(path, airgap_strict=...)`` and classified by its
    page-1 header lines: ``Authority: <SpecRequirement authority literal>`` ->
    requirement document; ``Vendor ID: VEND-...`` -> vendor quote. Anything else
    is kept as an unclassified document (its citations stay cached). IFC
    revisions are ``package_dir/*.ifc`` sorted by stem. ``package_id`` defaults
    to the directory name.

    Raises ``FileNotFoundError`` if ``package_dir`` is not a directory and
    ``ValueError`` if two PDFs share a file stem (doc_ids must be unique).
    """
    package_dir = Path(package_dir)
    if not package_dir.is_dir():
        raise FileNotFoundError(f"package directory not found: {package_dir}")

    pdfs = sorted(package_dir.glob("*.pdf"))
    quotes_dir = package_dir / QUOTES_SUBDIR
    if quotes_dir.is_dir():
        pdfs += sorted(quotes_dir.glob("*.pdf"))

    stems = [p.stem for p in pdfs]
    duplicates = sorted({s for s in stems if stems.count(s) > 1})
    if duplicates:
        raise ValueError(f"duplicate PDF doc_ids in {package_dir}: {duplicates}")

    citations_by_doc: dict[str, tuple[ProvenanceCitation, ...]] = {}
    tables_by_doc: dict[str, tuple[ExtractedTable, ...]] = {}
    requirement_docs: list[RequirementDocument] = []
    vendor_quotes: list[VendorQuoteDocument] = []
    unclassified: list[str] = []
    unreadable: list[UnreadableDocument] = []

    for path in pdfs:
        doc_id = path.stem
        try:
            cits = tuple(parse_pdf(path, airgap_strict=airgap_strict))
        except Exception as exc:  # a corrupt PDF must not stop the package
            logger.warning("%s: PDF could not be parsed (%s)", doc_id, exc)
            unreadable.append(UnreadableDocument(doc_id=doc_id, path=path, reason=repr(exc)))
            continue
        citations_by_doc[doc_id] = cits
        tables_by_doc[doc_id] = tuple(extract_tables(cits, doc_id))

        fields, header_cit = page_header_fields(cits, 1)
        authority = fields.get(HEADER_AUTHORITY)
        vendor_id = fields.get(HEADER_VENDOR_ID)
        is_requirement = authority in AUTHORITY_LITERALS
        is_quote = vendor_id is not None and vendor_id.startswith(VENDOR_ID_PREFIX)
        if header_cit is None or is_requirement == is_quote:
            if is_requirement and is_quote:
                logger.warning("%s: page 1 has both Authority and Vendor ID; unclassified", doc_id)
            elif authority is not None and not is_requirement:
                logger.warning("%s: unknown Authority %r; unclassified", doc_id, authority)
            unclassified.append(doc_id)
            continue
        declared_id = fields.get(HEADER_DOCUMENT_ID)
        if declared_id is not None and declared_id != doc_id:
            logger.warning(
                "%s: page-1 Document ID %r differs from file stem; file stem is the doc_id",
                doc_id,
                declared_id,
            )
        frozen_fields = MappingProxyType(dict(fields))
        if is_requirement:
            assert authority is not None
            requirement_docs.append(
                RequirementDocument(
                    doc_id=doc_id,
                    path=path,
                    authority=authority,
                    issued=_parse_issued(fields.get(HEADER_ISSUED), doc_id),
                    header_fields=frozen_fields,
                    header_citation=header_cit,
                )
            )
        else:
            assert vendor_id is not None
            vendor_quotes.append(
                VendorQuoteDocument(
                    doc_id=doc_id,
                    path=path,
                    vendor_id=vendor_id,
                    header_fields=frozen_fields,
                    header_citation=header_cit,
                )
            )

    vendor_ids = [q.vendor_id for q in vendor_quotes]
    for vid in sorted({v for v in vendor_ids if vendor_ids.count(v) > 1}):
        logger.warning("vendor %s has more than one quote document in %s", vid, package_dir)

    ifc_revisions = tuple(
        IfcRevision(revision_id=p.stem, path=p)
        for p in sorted(package_dir.glob("*.ifc"), key=lambda p: p.stem)
    )
    schedule = package_dir / SCHEDULE_FILENAME

    return PackageManifest(
        package_id=package_id or package_dir.name,
        package_dir=package_dir,
        requirement_documents=tuple(requirement_docs),
        vendor_quotes=tuple(vendor_quotes),
        unclassified_doc_ids=tuple(unclassified),
        unreadable_documents=tuple(unreadable),
        ifc_revisions=ifc_revisions,
        schedule_path=schedule if schedule.is_file() else None,
        citations_by_doc=MappingProxyType(citations_by_doc),
        tables_by_doc=MappingProxyType(tables_by_doc),
    )


# ---------------------------------------------------------------------------
# IFC helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BimRevisionIndex:
    """Snapshots of one IFC revision (Spec 1 ``extract_all_snapshots``)."""

    revision_id: str
    path: Path
    snapshots: tuple[BimElementSnapshot, ...]

    def by_guid(self, ifc_guid: str) -> BimElementSnapshot | None:
        for s in self.snapshots:
            if s.ifc_guid == ifc_guid:
                return s
        return None

    def elements_of_class(self, ifc_class: str) -> tuple[BimElementSnapshot, ...]:
        """Elements whose class is exactly ``ifc_class``, sorted by GUID."""
        return tuple(
            sorted(
                (s for s in self.snapshots if s.ifc_class == ifc_class),
                key=lambda s: s.ifc_guid,
            )
        )


def load_bim_revision(revision: IfcRevision) -> BimRevisionIndex:
    """Load one revision with Spec 1 ``load_ifc`` / ``extract_all_snapshots``.

    ``revision_id`` (the file stem) is used as the snapshot revision id.
    Raises ``FileNotFoundError`` / ``ValueError`` from ``load_ifc``.
    """
    ifc_file = load_ifc(revision.path)
    return BimRevisionIndex(
        revision_id=revision.revision_id,
        path=revision.path,
        snapshots=tuple(extract_all_snapshots(ifc_file, revision.revision_id)),
    )


def count_elements(snapshots: Iterable[BimElementSnapshot], ifc_class: str) -> int:
    """Number of snapshots whose class is exactly ``ifc_class`` (no subclassing)."""
    return sum(1 for s in snapshots if s.ifc_class == ifc_class)


class AmbiguousElementParameterError(ValueError):
    """The parameter appears in more than one property set of one element."""


UNIT_PROPERTY_SUFFIX = "_unit"


@dataclass(frozen=True)
class ElementParameterValue:
    """A requirement-bearing IFC property (contract section D).

    ``value`` is the raw Spec 1 value (may be ``None`` if the IFC property has no
    value). ``unit`` is the sibling ``<parameter>_unit`` string, or ``None``.
    """

    parameter: str
    value: str | float | int | bool | None
    unit: str | None
    pset_name: str

    @property
    def section(self) -> str:
        """``"<PsetName>.<parameter>"``, the Spec 1 diff key and citation section."""
        return f"{self.pset_name}.{self.parameter}"


def element_parameter_value(
    snapshot: BimElementSnapshot, parameter: str
) -> ElementParameterValue | None:
    """Find the property named ``parameter`` in any pset of ``snapshot``.

    Returns ``None`` when no pset holds that property (a missing pset or property
    is missing evidence, never zero). The unit comes from the
    ``<parameter>_unit`` property of the same pset; a non-string unit value is
    ignored. Raises ``AmbiguousElementParameterError`` if more than one pset
    holds the property.
    """
    hits: list[ElementParameterValue] = []
    for pset_name in sorted(snapshot.property_sets):
        props = {p.name: p.value for p in snapshot.property_sets[pset_name]}
        if parameter not in props:
            continue
        unit = props.get(parameter + UNIT_PROPERTY_SUFFIX)
        hits.append(
            ElementParameterValue(
                parameter=parameter,
                value=props[parameter],
                unit=(unit.strip() or None) if isinstance(unit, str) else None,
                pset_name=pset_name,
            )
        )
    if len(hits) > 1:
        raise AmbiguousElementParameterError(
            f"{snapshot.ifc_guid}: {parameter!r} found in psets {[h.pset_name for h in hits]}"
        )
    return hits[0] if hits else None


# ---------------------------------------------------------------------------
# Citation builders
# ---------------------------------------------------------------------------


def table_cell_citation(row: TableRow, column: str) -> ProvenanceCitation | None:
    """The Spec 1 citation of one cell, unchanged; ``None`` for a blank cell."""
    return row.citation(column)


def with_section(citation: ProvenanceCitation, section: str | None) -> ProvenanceCitation:
    """Copy of ``citation`` with ``section`` set from real document text."""
    if section is None or not section.strip():
        return citation
    return citation.model_copy(update={"section": section.strip()})


def _format_value(value: Any) -> str:
    return "<no value>" if value is None else str(value)


def ifc_element_citation(
    revision_id: str,
    snapshot: BimElementSnapshot,
    *,
    parameter_value: ElementParameterValue | None = None,
    missing_parameter: str | None = None,
) -> ProvenanceCitation:
    """``ifc_bim`` citation for one element (contract section D).

    With ``parameter_value`` the citation names the property
    (``section = "<pset>.<parameter>"``) and quotes its value and unit. With
    ``missing_parameter`` the quote states that no pset holds that property.
    Otherwise the quote identifies the element only.
    """
    label = f"{snapshot.ifc_class} {snapshot.name or '<unnamed>'} ({snapshot.ifc_guid})"
    section: str | None = None
    if parameter_value is not None:
        section = parameter_value.section
        unit = f" {parameter_value.unit}" if parameter_value.unit else ""
        quote = f"{label}: {section} = {_format_value(parameter_value.value)}{unit}"
    elif missing_parameter is not None:
        quote = f"{label}: no property set holds property '{missing_parameter}'"
    else:
        quote = label
    return ProvenanceCitation(
        source_type="ifc_bim",
        doc_id=revision_id,
        ifc_guid=snapshot.ifc_guid,
        section=section,
        quote=quote,
    )
