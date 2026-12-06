"""Specialist 2: Bid Leveling and CNP Agent (Requirement 10).

Pipeline stage 1 (task 12.1), implemented here:

1. Package discovery (shared ``package_evidence`` layer) under the air-gap guard.
2. Bid Form = union of every requirement document's Bid Form rows (contract
   section B), identified by header row, never by document name. Required
   quantity per contract J3 from the latest IFC revision's class counts.
3. Per vendor quote (vendor_id from the quote's page-1 ``Vendor ID:`` header):
   an explicit ``ContextTuple`` holding only that vendor's Itemized Quote rows
   and footnote lines -> ``call_structured`` transcription draft, checked
   against the curated cells (LLM-eligible work is transcription only).
4. Deterministic mapping of the Unit Price cell to Spec 1 ``RawVendorCell``
   (contract section C) -> Spec 1 ``classify_price_status`` (contract J2).
5. Quote Total from the ``Quote Total:`` text line (never summed here).
6. CWICR plugs (contract J4) from the CWICR database through Spec 1
   ``SqliteCwicrRepository``; plug arithmetic only through Spec 1
   ``reconcile_revision_quantity``.

Pipeline stage 2 (task 12.2, contract J5):

7. ``PRICED`` / ``INCLUDED_ZERO`` lines quoted below the J3 required quantity
   (latest IFC revision) -> Spec 1 ``reconcile_revision_quantity``; plugged
   lines are never reconciled. Each adjustment keeps the IFC revision doc_id
   and counted element GUIDs (``RevisionQuantityBasis``).
8. True landed cost -> Spec 1 ``compute_true_landed_cost(Quote Total, plugs,
   revisions)``; ``VendorLandedCost`` carries ``landed_cost_complete`` and
   ``unresolved_line_ids``.

Pipeline stage 3 (task 12.3, contract J6): bounded two-round CNP clarification.

9. Only CNP-eligible lines are clarified: unresolved ``AMBIGUOUS_TBD``, or
   ``BLANK_MISSING`` / ``FOOTNOTE_EXCLUDED`` without a CWICR plug. Plugged
   lines, quantity-unresolved valued lines and unquoted/untranscribed lines
   are not (the last two are evidence problems, not vendor ambiguity).
10. Round 1 ``cfp`` (disclosure level 1: the Bid Form row and the vendor's own
    cell) -> ``propose`` / ``refuse``. Round 2 only if round 1 fails
    deterministic validation: ``cfp`` (level 2 adds the governing scope
    references) -> ``refine`` / ``refuse``. Hard cap of two rounds.
11. Deterministic validation of a response: explicitly labeled as an actual
    vendor response, strict non-negative money Unit Price and Extended, and
    Extended equal (to the cent) to Spec 1
    ``reconcile_revision_quantity(line, 0, required_qty, unit_price)``. A
    valid response gets an agent ``accept`` message (ACCEPTED); a refusal ends
    with VENDOR_REFUSED; otherwise ROUND_LIMIT_REACHED.
12. The default responder (``SimulatedNoPricingResponder``) is a labeled
    deterministic fixture that never returns a price: no real vendor channel
    exists in this system, so every clarified line ends ROUND_LIMIT_REACHED
    and stays unresolved (``MANUAL_CHECK``).
13. Conservative acceptance (Req 10.10): even an ACCEPTED price is never merged
    into the leveled bid or landed cost. It is recorded in
    ``BidLevelingAgentResult.clarified_prices`` for H-CAIL human sign-off; the
    line stays unresolved and ``landed_cost_complete`` stays false.

The LLM's only CNP role is drafting the ``cfp`` clarification wording
(``deep_reason`` tier, no tools, curated to one line). It never produces a
vendor response, a price or an amount; drafts mentioning money are rejected
and replaced by the deterministic template text.

No arithmetic is delegated to an LLM, no price is ever invented: a missing,
blank, excluded, ambiguous or unextractable line stays unresolved unless a
grounded CWICR plug applies. No stdout output, no HTTP client import, and no
branching on package, vendor or file names.
"""

from __future__ import annotations

import copy
import logging
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict

from aegis_procure.config import AegisSettings, ModelRouter, enforce_airgap_guard
from aegis_procure.contracts import (
    BidLevelingReport,
    CnpClarificationTrace,
    CnpMessage,
    ContextTuple,
    PlugCostAdjustment,
    ProvenanceCitation,
    QuoteLineItem,
    VendorLeveledBid,
    Verdict,
)
from aegis_procure.solvers.bid_accounting import (
    CwicrRate,
    LandedCostBreakdown,
    PriceStatus,
    RawVendorCell,
    RevisionAdjustment,
    SqliteCwicrRepository,
    classify_price_status,
    compute_true_landed_cost,
    reconcile_revision_quantity,
)
from aegis_procure.specialists.llm_adapter import (
    InferenceBackend,
    LlmCallResult,
    call_structured,
)
from aegis_procure.specialists.package_evidence import (
    ITEMIZED_QUOTE_HEADER,
    Footnote,
    PackageManifest,
    TableKind,
    TableRow,
    VendorQuoteDocument,
    discover_package,
    ifc_element_citation,
    load_bim_revision,
    parse_footnotes,
    table_cell_citation,
)

logger = logging.getLogger(__name__)

BID_LEVELING_TOOL_NAME = "level_bids_and_clarify"
CWICR_DB_FILENAME = "cwicr_rates.sqlite"

# Bid Form columns (contract section B).
COL_ITEM_CODE = "Item Code"
COL_DESCRIPTION = "Description"
COL_UNIT = "Unit"
COL_QUANTITY_BASIS = "Quantity Basis"
COL_CWICR_REF = "CWICR Ref"
# Itemized Quote columns (contract section C).
COL_QTY = "Qty"
COL_UNIT_PRICE = "Unit Price"
COL_EXTENDED = "Extended"
COL_NOTE = "Note"

NOT_APPLICABLE_CELL = "-"
LUMP_SUM = "LS"  # Quantity Basis literal and CWICR lump-sum rate unit
QUOTE_TOTAL_PREFIX = "Quote Total:"

# Statuses that get a CWICR plug when the Bid Form names a CWICR Ref (contract J4).
PLUG_STATUSES: frozenset[str] = frozenset({"BLANK_MISSING", "FOOTNOTE_EXCLUDED", "AMBIGUOUS_TBD"})
# Statuses whose printed Unit Price is a valid number.
VALUED_STATUSES: frozenset[str] = frozenset({"PRICED", "INCLUDED_ZERO"})

_IFC_CLASS_RE = re.compile(r"^Ifc[A-Za-z0-9]+$")
_PLAIN_NUMBER_RE = re.compile(r"^\d+(?:\.\d+)?$")
_MONEY_RE = re.compile(r"^\$?\s*(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?$")
_INCLUDED_ZERO_RE = re.compile(r"^\$?\s*0(?:\.0{1,2})?\s*\(\s*included\s*\)$", re.IGNORECASE)
_EXCLUDED_RE = re.compile(r"^excluded\b", re.IGNORECASE)
_NOTE_NUMBER_RE = re.compile(r"\bnote\s+(\d+)\b", re.IGNORECASE)
_QUOTE_TOTAL_RE = re.compile(r"^Quote Total:\s*(\$?\s*[\d,]+(?:\.\d+)?)")

INCLUDED_ZERO_VALUE_TEXT = "0.00"  # contract section C mapping


# ---------------------------------------------------------------------------
# Strict local parsers (deterministic; no LLM)
# ---------------------------------------------------------------------------


def _norm(text: str | None) -> str | None:
    if text is None:
        return None
    collapsed = " ".join(text.split())
    return collapsed or None


def parse_money(text: str | None) -> float | None:
    """Strict ``$1,234.56`` / ``1234.56`` parser; ``None`` for anything else.

    Accepts the ``$0.00 (Included)`` literal as ``0.0``. Rejects signs,
    exponents, NaN/inf, malformed grouping and trailing text.
    """
    value = _norm(text)
    if value is None:
        return None
    if _INCLUDED_ZERO_RE.match(value):
        return 0.0
    m = _MONEY_RE.match(value)
    if m is None:
        return None
    whole = m.group(1).replace(",", "")
    frac = m.group(2) or "0"
    return float(f"{whole}.{frac}")


def parse_quantity(text: str | None) -> float | None:
    """Plain non-negative number (``3``, ``1.5``) or ``None``."""
    value = _norm(text)
    if value is None or not _PLAIN_NUMBER_RE.match(value):
        return None
    return float(value)


def _cell_or_none(text: str | None) -> str | None:
    """``None`` for a blank or ``-`` cell, else the normalized text."""
    value = _norm(text)
    if value is None or value == NOT_APPLICABLE_CELL:
        return None
    return value


# ---------------------------------------------------------------------------
# Input / output records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BidLevelingAgentInput:
    """Input for the Bid Leveling Agent.

    Give either ``package_dir`` (discovered here) or an already discovered
    ``manifest``. ``cwicr_db_path`` defaults to ``<package_dir>/../cwicr_rates.sqlite``
    (the shared ``data/`` artifact). ``backend`` overrides ``AEGIS_LLM_BACKEND``;
    ``transport`` is an optional ``httpx`` async transport forwarded to the
    adapter for tests (typed ``Any`` because specialists may not import HTTP
    clients).

    ``responder`` answers CNP calls for proposals; ``None`` means
    ``SimulatedNoPricingResponder`` (no real vendor channel exists here).
    ``cnp_requirement_refs`` optionally maps a Bid Form line id to governing
    Requirement Schedule references (clause ids / sections) disclosed in the
    round-2 ``cfp``; without it round 2 discloses the Bid Form source reference.
    """

    package_id: str
    settings: AegisSettings
    router: ModelRouter
    package_dir: Path | None = None
    manifest: PackageManifest | None = None
    cwicr_db_path: Path | None = None
    backend: InferenceBackend | None = None
    transport: Any = None
    responder: VendorResponder | None = None
    cnp_requirement_refs: Mapping[str, Sequence[str]] | None = None

    def __post_init__(self) -> None:
        if self.package_dir is None and self.manifest is None:
            raise ValueError("BidLevelingAgentInput needs package_dir or manifest")

    def resolved_cwicr_db_path(self, manifest: PackageManifest) -> Path:
        if self.cwicr_db_path is not None:
            return Path(self.cwicr_db_path)
        base = Path(self.package_dir) if self.package_dir is not None else manifest.package_dir
        return base.parent / CWICR_DB_FILENAME


@dataclass(frozen=True)
class LabeledLlmCall:
    """One adapter call with the context it was given (for telemetry/audit)."""

    label: str
    context: ContextTuple
    result: LlmCallResult


@dataclass(frozen=True)
class BidFormItem:
    """One owner Bid Form row (contract section B) with its J3 required quantity.

    ``required_quantity`` is ``None`` (with ``quantity_issue``) when the
    Quantity Basis cannot be resolved; it is never guessed.
    """

    line_id: str
    description: str | None
    unit: str | None
    quantity_basis: str | None
    cwicr_id: str | None
    required_quantity: float | None
    quantity_issue: str | None
    doc_id: str
    row_ref: str
    citation: ProvenanceCitation
    quantity_citation: ProvenanceCitation | None
    # IFC-class bases only: the latest revision counted and one ``ifc_bim``
    # citation per counted element (sorted by GUID), so the count is re-checkable.
    quantity_revision_id: str | None = None
    quantity_element_citations: tuple[ProvenanceCitation, ...] = ()


@dataclass(frozen=True)
class BidForm:
    items: tuple[BidFormItem, ...]
    latest_revision_id: str | None
    issues: tuple[str, ...]

    def item(self, line_id: str) -> BidFormItem | None:
        for it in self.items:
            if it.line_id == line_id:
                return it
        return None


@dataclass(frozen=True)
class BidLineEvidence:
    """One Bid Form line as quoted by one vendor.

    ``line_item`` is ``None`` when no usable quote row exists (extraction failed,
    the row is missing, or its quantity is unreadable). ``resolved`` is true for
    ``PRICED`` / ``INCLUDED_ZERO`` lines with a parsed unit price and for lines
    covered by a CWICR plug; everything else is unresolved (CNP candidate).
    """

    line_id: str
    line_item: QuoteLineItem | None
    raw_cell: RawVendorCell | None
    quoted_quantity: float | None
    required_quantity: float | None
    plug: PlugCostAdjustment | None
    resolved: bool
    issue: str | None = None


@dataclass(frozen=True)
class VendorBidEvidence:
    """Stage-1 evidence for one vendor; input to reconciliation (12.2) and CNP (12.3)."""

    vendor_id: str
    doc_id: str
    lines: tuple[BidLineEvidence, ...]
    base_quoted_total_usd: float | None
    base_total_citation: ProvenanceCitation | None
    extraction_succeeded: bool
    issues: tuple[str, ...]

    @property
    def line_items(self) -> tuple[QuoteLineItem, ...]:
        return tuple(ln.line_item for ln in self.lines if ln.line_item is not None)

    @property
    def plug_adjustments(self) -> tuple[PlugCostAdjustment, ...]:
        return tuple(ln.plug for ln in self.lines if ln.plug is not None)

    @property
    def unresolved_line_ids(self) -> tuple[str, ...]:
        return tuple(ln.line_id for ln in self.lines if not ln.resolved)

    def line(self, line_id: str) -> BidLineEvidence | None:
        for ln in self.lines:
            if ln.line_id == line_id:
                return ln
        return None


@dataclass(frozen=True)
class RevisionQuantityBasis:
    """Source of a J3 required quantity, kept so the validator can re-check it.

    For an IFC-class Quantity Basis, ``revision_doc_id`` is the latest IFC
    revision's doc_id and ``element_guids`` are the counted elements (one
    ``ifc_bim`` citation each in ``element_citations``). For a numeric or ``LS``
    basis those are empty and the Bid Form cell is the only source.
    """

    quantity_basis: str | None
    required_quantity: float
    revision_doc_id: str | None
    ifc_class: str | None
    element_guids: tuple[str, ...]
    bid_form_citation: ProvenanceCitation | None
    element_citations: tuple[ProvenanceCitation, ...]

    @property
    def citations(self) -> tuple[ProvenanceCitation, ...]:
        head = (self.bid_form_citation,) if self.bid_form_citation is not None else ()
        return (*head, *self.element_citations)


@dataclass(frozen=True)
class RevisionAdjustmentEvidence:
    """One Spec 1 ``RevisionAdjustment`` with its quote-line and BIM provenance."""

    vendor_id: str
    adjustment: RevisionAdjustment
    price_status: PriceStatus
    quote_citation: ProvenanceCitation
    quantity_basis: RevisionQuantityBasis

    @property
    def line_id(self) -> str:
        return self.adjustment.line_id

    @property
    def citations(self) -> tuple[ProvenanceCitation, ...]:
        return (self.quote_citation, *self.quantity_basis.citations)


@dataclass(frozen=True)
class VendorRevisionReconciliation:
    """Contract J5 revision-quantity reconciliation for one vendor.

    ``quantity_unresolved_line_ids`` are valued lines whose required quantity is
    unknown: they are not reconciled (never guessed) and are unresolved for H-CAIL.
    """

    vendor_id: str
    evidence: tuple[RevisionAdjustmentEvidence, ...]
    quantity_unresolved_line_ids: tuple[str, ...]
    issues: tuple[str, ...]

    @property
    def adjustments(self) -> tuple[RevisionAdjustment, ...]:
        return tuple(e.adjustment for e in self.evidence)


@dataclass(frozen=True)
class VendorLandedCost:
    """Per-vendor true landed cost (contract J5).

    ``breakdown`` is the Spec 1 ``LandedCostBreakdown`` (``None`` when the
    Quote Total is unreadable; the vendor is then never complete).
    ``unresolved_line_ids`` (Bid Form order) are the stage-1 unresolved lines
    plus lines whose required quantity is unknown; ``landed_cost_complete`` is
    true only with a breakdown and no unresolved line.
    """

    vendor_id: str
    reconciliation: VendorRevisionReconciliation
    breakdown: LandedCostBreakdown | None
    unresolved_line_ids: tuple[str, ...]
    landed_cost_complete: bool

    @property
    def revision_adjustments(self) -> list[RevisionAdjustment]:
        return list(self.reconciliation.adjustments)

    @property
    def revision_evidence(self) -> tuple[RevisionAdjustmentEvidence, ...]:
        return self.reconciliation.evidence


@dataclass(frozen=True)
class BidLevelingAgentResult:
    """Leveled bids with reconciliation, landed cost and CNP outcomes (12.1-12.3).

    ``excluded_vendor_ids`` lists vendors without a parseable Quote Total; they
    are left out of ``report.vendor_bids`` rather than given an invented base
    total, and remain visible in ``vendor_evidence`` and ``landed_costs``.

    ``cnp_outcomes`` holds one entry per clarified line (traces are also on
    ``report.vendor_bids[*].clarification_traces``). ``clarified_prices`` are
    ACCEPTED vendor prices awaiting H-CAIL human sign-off; they are not merged
    into any total and their lines stay in ``unresolved_line_ids``.
    """

    report: BidLevelingReport
    bid_form: BidForm
    vendor_evidence: tuple[VendorBidEvidence, ...]
    landed_costs: tuple[VendorLandedCost, ...]
    llm_calls: tuple[LabeledLlmCall, ...]
    excluded_vendor_ids: tuple[str, ...]
    issues: tuple[str, ...]
    cnp_outcomes: tuple[CnpLineOutcome, ...] = ()

    @property
    def clarified_prices(self) -> tuple[ClarifiedPrice, ...]:
        return tuple(o.clarified_price for o in self.cnp_outcomes if o.clarified_price is not None)

    def landed_cost(self, vendor_id: str) -> VendorLandedCost | None:
        for lc in self.landed_costs:
            if lc.vendor_id == vendor_id:
                return lc
        return None

    def cnp_traces(self, vendor_id: str) -> tuple[CnpClarificationTrace, ...]:
        return tuple(o.trace for o in self.cnp_outcomes if o.vendor_id == vendor_id)


# ---------------------------------------------------------------------------
# Bid Form (contract B union rule, J3 required quantity)
# ---------------------------------------------------------------------------


def bid_form_rows(manifest: PackageManifest) -> list[TableRow]:
    """Bid Form rows of every requirement document.

    Documents are ordered by their page-1 ``Issued`` timestamp (undated last,
    ties by doc_id), so base-spec rows precede later additions.
    """
    docs = sorted(
        manifest.requirement_documents,
        key=lambda d: (d.issued is None, d.issued or datetime.min.replace(tzinfo=UTC), d.doc_id),
    )
    return [row for doc in docs for row in manifest.rows(doc.doc_id, TableKind.BID_FORM)]


def _resolve_required_quantity(
    basis: str | None, class_counts: Mapping[str, int] | None, latest_revision_id: str | None
) -> tuple[float | None, str | None]:
    """Contract J3: IFC class -> latest-revision count; number -> number; LS -> 1."""
    if basis is None:
        return None, "blank Quantity Basis"
    if basis == LUMP_SUM:
        return 1.0, None
    number = parse_quantity(basis)
    if number is not None:
        return number, None
    if _IFC_CLASS_RE.match(basis):
        if class_counts is None or latest_revision_id is None:
            return None, f"Quantity Basis {basis} needs a loadable IFC revision"
        count = class_counts.get(basis, 0)
        if count == 0:
            return None, f"no {basis} elements in {latest_revision_id}"
        return float(count), None
    return None, "unrecognized Quantity Basis"


def build_bid_form(
    manifest: PackageManifest, *, airgap_settings: AegisSettings | None = None
) -> BidForm:
    """Union of every document's Bid Form rows with resolved required quantities.

    An Item Code appearing twice (contract: never happens) keeps the first row
    and records an issue; a row without an Item Code is skipped with an issue.
    """
    rows = bid_form_rows(manifest)
    issues: list[str] = []
    bases = {_norm(r.text(COL_QUANTITY_BASIS)) for r in rows}
    needs_bim = any(b is not None and _IFC_CLASS_RE.match(b) for b in bases)

    latest = manifest.latest_ifc_revision
    class_counts: dict[str, int] | None = None
    class_elements: dict[str, tuple[ProvenanceCitation, ...]] = {}
    if needs_bim and latest is not None:
        try:
            if airgap_settings is not None:
                with enforce_airgap_guard(airgap_settings):
                    bim = load_bim_revision(latest)
            else:
                bim = load_bim_revision(latest)
        except (FileNotFoundError, ValueError) as exc:
            issues.append(f"latest IFC revision {latest.revision_id} could not be loaded: {exc}")
        else:
            class_elements = {
                b: tuple(ifc_element_citation(bim.revision_id, s) for s in bim.elements_of_class(b))
                for b in bases
                if b is not None and _IFC_CLASS_RE.match(b)
            }
            class_counts = {b: len(cits) for b, cits in class_elements.items()}
    elif needs_bim:
        issues.append("Bid Form needs IFC class counts but the package has no IFC revision")

    items: list[BidFormItem] = []
    seen: set[str] = set()
    for row in rows:
        code = _norm(row.text(COL_ITEM_CODE))
        code_cit = table_cell_citation(row, COL_ITEM_CODE)
        if code is None or code_cit is None:
            issues.append(f"{row.row_ref}: Bid Form row without an Item Code; skipped")
            continue
        if code in seen:
            issues.append(f"{row.row_ref}: duplicate Bid Form Item Code {code}; first row kept")
            logger.warning("%s: duplicate Bid Form Item Code %s", row.row_ref, code)
            continue
        seen.add(code)
        basis = _norm(row.text(COL_QUANTITY_BASIS))
        qty, qty_issue = _resolve_required_quantity(
            basis, class_counts, latest.revision_id if latest is not None else None
        )
        if qty_issue is not None:
            issues.append(f"{code}: {qty_issue}")
        counted = class_elements.get(basis, ()) if basis is not None and qty is not None else ()
        items.append(
            BidFormItem(
                line_id=code,
                description=_norm(row.text(COL_DESCRIPTION)),
                unit=_norm(row.text(COL_UNIT)),
                quantity_basis=basis,
                cwicr_id=_cell_or_none(row.text(COL_CWICR_REF)),
                required_quantity=qty,
                quantity_issue=qty_issue,
                doc_id=row.doc_id,
                row_ref=row.row_ref,
                citation=code_cit,
                quantity_citation=table_cell_citation(row, COL_QUANTITY_BASIS),
                quantity_revision_id=(
                    latest.revision_id if counted and latest is not None else None
                ),
                quantity_element_citations=counted,
            )
        )
    return BidForm(
        items=tuple(items),
        latest_revision_id=latest.revision_id if latest is not None else None,
        issues=tuple(issues),
    )


# ---------------------------------------------------------------------------
# Draft response models (what the LLM / fixture must return)
# ---------------------------------------------------------------------------


class _Draft(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _QuoteLineDraft(_Draft):
    row_ref: str
    line_id: str | None
    description: str | None
    qty_text: str | None
    unit: str | None
    unit_price_text: str | None
    extended_text: str | None
    note_ref: str | None


class _QuoteLineDrafts(_Draft):
    lines: list[_QuoteLineDraft]


_QUOTE_FIELDS: tuple[tuple[str, str], ...] = (
    ("line_id", COL_ITEM_CODE),
    ("description", COL_DESCRIPTION),
    ("qty_text", COL_QTY),
    ("unit", COL_UNIT),
    ("unit_price_text", COL_UNIT_PRICE),
    ("extended_text", COL_EXTENDED),
    ("note_ref", COL_NOTE),
)

QUOTE_LINE_INSTRUCTION = (
    "Transcribe every Itemized Quote row in curated_context.rows into one entry of 'lines'. "
    "Copy row_ref from the row and copy each field verbatim from the row's cells "
    "(line_id='Item Code', description='Description', qty_text='Qty', unit='Unit', "
    "unit_price_text='Unit Price', extended_text='Extended', note_ref='Note'); use null for a "
    "blank cell. Do not compute, total, convert, interpret prices, or add rows. "
    "curated_context.footnotes is reference text only."
)


# ---------------------------------------------------------------------------
# Curated context (AORCHESTRA 4-tuple), fixture, evidence check
# ---------------------------------------------------------------------------


def quote_rows(manifest: PackageManifest, quote: VendorQuoteDocument) -> list[TableRow]:
    return list(manifest.rows(quote.doc_id, TableKind.ITEMIZED_QUOTE))


def quote_footnotes(manifest: PackageManifest, quote: VendorQuoteDocument) -> dict[int, Footnote]:
    """``Note N:`` lines of this vendor's quote only."""
    return parse_footnotes(manifest.citations(quote.doc_id))


def build_quote_context(manifest: PackageManifest, quote: VendorQuoteDocument) -> ContextTuple:
    """Curated context: only this vendor's Itemized Quote rows and footnote lines."""
    notes = quote_footnotes(manifest, quote)
    return ContextTuple(
        instruction=QUOTE_LINE_INSTRUCTION,
        curated_context={
            "task": "itemized_quote_transcription",
            "vendor_id": quote.vendor_id,
            "doc_id": quote.doc_id,
            "columns": list(ITEMIZED_QUOTE_HEADER),
            "rows": [
                {"row_ref": r.row_ref, "cells": r.texts()} for r in quote_rows(manifest, quote)
            ],
            "footnotes": [notes[n].line for n in sorted(notes)],
        },
        allowed_tools=[],
        model_tier="fast_extract",
    )


def quote_lines_fixture(context: ContextTuple) -> dict[str, Any]:
    """Transcribe the curated Itemized Quote rows (deterministic_test)."""
    drafts = []
    for row in context.curated_context.get("rows", []):
        if not isinstance(row, Mapping):
            continue
        cells = row.get("cells", {})
        draft: dict[str, Any] = {"row_ref": row.get("row_ref")}
        draft.update({name: cells.get(col) for name, col in _QUOTE_FIELDS})
        drafts.append(draft)
    return {"lines": drafts}


def _quote_evidence_check(
    rows_by_ref: Mapping[str, TableRow],
) -> Callable[[_QuoteLineDrafts], list[str]]:
    """Reject drafts that cite unknown rows, repeat or omit a row, or alter a cell."""

    def check(parsed: _QuoteLineDrafts) -> list[str]:
        problems: list[str] = []
        seen: set[str] = set()
        for i, draft in enumerate(parsed.lines):
            where = f"lines[{i}]"
            row = rows_by_ref.get(draft.row_ref)
            if row is None:
                problems.append(f"{where}.row_ref is not a row of the curated context")
                continue
            if draft.row_ref in seen:
                problems.append(f"{where}.row_ref duplicates an earlier entry")
            seen.add(draft.row_ref)
            for name, column in _QUOTE_FIELDS:
                if _norm(getattr(draft, name)) != _norm(row.text(column)):
                    problems.append(f"{where}.{name} differs from the row's {column!r} cell")
        missing = len(set(rows_by_ref) - seen)
        if missing:
            problems.append(f"{missing} curated row(s) not transcribed")
        return problems

    return check


# ---------------------------------------------------------------------------
# Deterministic mapping (contract C) and classification (contract J2)
# ---------------------------------------------------------------------------


def to_raw_vendor_cell(
    unit_price_text: str | None, note_ref: str | None, footnotes: Mapping[int, Footnote]
) -> RawVendorCell:
    """Map a printed Unit Price cell to Spec 1 ``RawVendorCell`` (contract section C).

    - blank -> ``value_text=None``
    - ``$0.00 (Included)`` -> ``value_text="0.00", explicit_zero_included=True``
    - ``Excluded - see Note N`` -> ``footnote_text`` = text of the ``Note N:`` line
      (number from the cell, else from the Note column); a missing note leaves
      ``footnote_text=None`` so the cell classifies as ``AMBIGUOUS_TBD``
    - anything else passes through unchanged
    """
    value = _norm(unit_price_text)
    if value is None:
        return RawVendorCell(value_text=None)
    if _INCLUDED_ZERO_RE.match(value):
        return RawVendorCell(value_text=INCLUDED_ZERO_VALUE_TEXT, explicit_zero_included=True)
    if _EXCLUDED_RE.match(value):
        m = _NOTE_NUMBER_RE.search(value)
        number_text = m.group(1) if m is not None else _norm(note_ref)
        note = None
        if number_text is not None and number_text.isdigit():
            note = footnotes.get(int(number_text))
        return RawVendorCell(
            value_text=value, footnote_text=note.text if note is not None else None
        )
    return RawVendorCell(value_text=value)


def _line_citation(row: TableRow) -> ProvenanceCitation | None:
    """Unit Price cell citation; the Item Code cell when the price is blank."""
    for column in (COL_UNIT_PRICE, COL_ITEM_CODE):
        cit = table_cell_citation(row, column)
        if cit is not None:
            return cit
    cits = row.citations()
    return cits[0] if cits else None


def quote_total(
    manifest: PackageManifest, quote: VendorQuoteDocument
) -> tuple[float | None, ProvenanceCitation | None, str | None]:
    """Parse the ``Quote Total:`` text line (amount after the prefix; suffix ignored).

    Returns ``(amount, citation, issue)``. Missing, unparseable or conflicting
    totals return ``None`` with an issue; the amount is never computed.
    """
    found: list[tuple[float | None, ProvenanceCitation]] = []
    for c in manifest.citations(quote.doc_id):
        if c.source_type != "pdf_text":
            continue
        for raw in c.quote.splitlines():
            line = raw.strip()
            if not line.startswith(QUOTE_TOTAL_PREFIX):
                continue
            m = _QUOTE_TOTAL_RE.match(line)
            amount = parse_money(m.group(1)) if m is not None else None
            found.append((amount, c.model_copy(update={"quote": line, "bbox": None})))
    if not found:
        return None, None, "no 'Quote Total:' line"
    amounts = {a for a, _ in found}
    if len(amounts) > 1:
        return None, found[0][1], "conflicting 'Quote Total:' lines"
    amount, cit = found[0]
    if amount is None:
        return None, cit, "unparseable 'Quote Total:' amount"
    return amount, cit, None


# ---------------------------------------------------------------------------
# CWICR plugs (contract J4)
# ---------------------------------------------------------------------------


def _cwicr_citation(rate: CwicrRate, doc_id: str) -> ProvenanceCitation:
    return ProvenanceCitation(
        source_type="cwicr_db",
        doc_id=doc_id,
        cwicr_id=rate.cwicr_id,
        quote=(
            f"{rate.cwicr_id}: {rate.description}; unit {rate.unit}; "
            f"unit cost USD {rate.unit_cost_usd:,.2f}"
        ),
    )


def plug_for_line(
    item: BidFormItem,
    status: PriceStatus,
    repo: SqliteCwicrRepository | None,
    cwicr_doc_id: str,
) -> tuple[PlugCostAdjustment | None, str | None]:
    """CWICR plug for one line, or ``(None, issue)`` when it cannot be grounded.

    Quantity rule (contract J4): a lump-sum rate (CWICR unit ``LS``) is plugged
    once (quantity 1). A per-unit rate is multiplied by the J3 required
    quantity, and only when its unit equals the Bid Form unit (otherwise the
    rate does not price this line's unit and no plug is applied). Arithmetic is
    Spec 1 ``reconcile_revision_quantity(line_id, 0, qty, unit_cost)``.
    """
    if status not in PLUG_STATUSES:
        return None, None
    if item.cwicr_id is None:
        return None, "no CWICR Ref on the Bid Form"
    if repo is None:
        return None, "CWICR database unavailable"
    rate = repo.lookup(item.cwicr_id)
    if rate is None:
        return None, f"CWICR id {item.cwicr_id} not in the CWICR database"
    if rate.unit == LUMP_SUM:
        quantity = 1.0
    elif item.required_quantity is None:
        return None, f"required quantity unresolved ({item.quantity_issue})"
    elif rate.unit != item.unit:
        return None, f"CWICR unit {rate.unit} does not match Bid Form unit {item.unit}"
    else:
        quantity = item.required_quantity
    amount = reconcile_revision_quantity(
        item.line_id, 0.0, quantity, rate.unit_cost_usd
    ).additional_cost_usd
    reason = status
    assert reason in ("FOOTNOTE_EXCLUDED", "BLANK_MISSING", "AMBIGUOUS_TBD")
    return (
        PlugCostAdjustment(
            line_id=item.line_id,
            reason=reason,
            plug_amount_usd=amount,
            cwicr_id=rate.cwicr_id,
            citation=_cwicr_citation(rate, cwicr_doc_id),
        ),
        None,
    )


# ---------------------------------------------------------------------------
# Per-vendor evidence
# ---------------------------------------------------------------------------


def _unresolved(item: BidFormItem, issue: str) -> BidLineEvidence:
    return BidLineEvidence(
        line_id=item.line_id,
        line_item=None,
        raw_cell=None,
        quoted_quantity=None,
        required_quantity=item.required_quantity,
        plug=None,
        resolved=False,
        issue=issue,
    )


def _line_evidence(
    vendor_id: str,
    item: BidFormItem,
    draft: _QuoteLineDraft,
    row: TableRow,
    footnotes: Mapping[int, Footnote],
    repo: SqliteCwicrRepository | None,
    cwicr_doc_id: str,
) -> BidLineEvidence:
    quoted = parse_quantity(draft.qty_text)
    citation = _line_citation(row)
    if quoted is None or citation is None:
        return _unresolved(item, "quote row has no readable Qty")
    cell = to_raw_vendor_cell(draft.unit_price_text, draft.note_ref, footnotes)
    status = classify_price_status(cell)
    unit_price = parse_money(cell.value_text) if status in VALUED_STATUSES else None
    issues: list[str] = []
    if status in VALUED_STATUSES and unit_price is None:
        issues.append("Unit Price classified as valued but not a strict money amount")
    if _norm(draft.unit) is None:
        issues.append("quote row has a blank Unit")
    line_item = QuoteLineItem(
        vendor_id=vendor_id,
        line_id=item.line_id,
        description=_norm(draft.description) or item.description or item.line_id,
        raw_quantity=quoted,
        raw_unit=_norm(draft.unit) or "",
        unit_price=unit_price,
        extended_amount=parse_money(draft.extended_text),
        price_status=status,
        footnote_text=cell.footnote_text,
        cwicr_id=item.cwicr_id,
        citation=citation,
    )
    plug, plug_issue = plug_for_line(item, status, repo, cwicr_doc_id)
    if plug_issue is not None:
        issues.append(plug_issue)
    resolved = plug is not None or (status in VALUED_STATUSES and unit_price is not None)
    return BidLineEvidence(
        line_id=item.line_id,
        line_item=line_item,
        raw_cell=cell,
        quoted_quantity=quoted,
        required_quantity=item.required_quantity,
        plug=plug,
        resolved=resolved,
        issue="; ".join(issues) or None,
    )


def build_vendor_evidence(
    manifest: PackageManifest,
    quote: VendorQuoteDocument,
    bid_form: BidForm,
    result: LlmCallResult,
    repo: SqliteCwicrRepository | None,
    cwicr_doc_id: str,
) -> VendorBidEvidence:
    """Deterministic stage over a validated transcription (or its failure)."""
    issues: list[str] = []
    total, total_cit, total_issue = quote_total(manifest, quote)
    if total_issue is not None:
        issues.append(total_issue)

    parsed = result.parsed
    if not isinstance(parsed, _QuoteLineDrafts):
        issues.append("itemized quote transcription failed validation; every line unresolved")
        lines = tuple(_unresolved(it, "quote transcription unavailable") for it in bid_form.items)
        return VendorBidEvidence(
            vendor_id=quote.vendor_id,
            doc_id=quote.doc_id,
            lines=lines,
            base_quoted_total_usd=total,
            base_total_citation=total_cit,
            extraction_succeeded=False,
            issues=tuple(issues),
        )

    rows_by_ref = {r.row_ref: r for r in quote_rows(manifest, quote)}
    footnotes = quote_footnotes(manifest, quote)
    drafts_by_code: dict[str, _QuoteLineDraft] = {}
    duplicate_codes: set[str] = set()
    for d in parsed.lines:
        code = _norm(d.line_id)
        if code is None:
            issues.append(f"{d.row_ref}: quote row without an Item Code")
            continue
        if bid_form.item(code) is None:
            issues.append(f"{d.row_ref}: Item Code {code} is not on the Bid Form")
            continue
        if code in drafts_by_code:
            duplicate_codes.add(code)
        drafts_by_code.setdefault(code, d)

    lines: list[BidLineEvidence] = []
    for item in bid_form.items:
        draft = drafts_by_code.get(item.line_id)
        if item.line_id in duplicate_codes:
            lines.append(_unresolved(item, "Item Code quoted on more than one row"))
        elif draft is None:
            lines.append(_unresolved(item, "Item Code not quoted"))
        else:
            lines.append(
                _line_evidence(
                    quote.vendor_id,
                    item,
                    draft,
                    rows_by_ref[draft.row_ref],
                    footnotes,
                    repo,
                    cwicr_doc_id,
                )
            )
    return VendorBidEvidence(
        vendor_id=quote.vendor_id,
        doc_id=quote.doc_id,
        lines=tuple(lines),
        base_quoted_total_usd=total,
        base_total_citation=total_cit,
        extraction_succeeded=True,
        issues=tuple(issues),
    )


# ---------------------------------------------------------------------------
# Revision-quantity reconciliation and landed cost (contract J5)
# ---------------------------------------------------------------------------


def quantity_basis_for(item: BidFormItem) -> RevisionQuantityBasis | None:
    """Provenance of ``item.required_quantity``; ``None`` when it is unresolved."""
    if item.required_quantity is None:
        return None
    is_ifc = item.quantity_basis is not None and _IFC_CLASS_RE.match(item.quantity_basis)
    elements = item.quantity_element_citations if is_ifc else ()
    return RevisionQuantityBasis(
        quantity_basis=item.quantity_basis,
        required_quantity=item.required_quantity,
        revision_doc_id=item.quantity_revision_id if is_ifc else None,
        ifc_class=item.quantity_basis if is_ifc else None,
        element_guids=tuple(c.ifc_guid for c in elements if c.ifc_guid is not None),
        bid_form_citation=item.quantity_citation,
        element_citations=elements,
    )


def reconcile_vendor_quantities(
    ev: VendorBidEvidence, bid_form: BidForm
) -> VendorRevisionReconciliation:
    """Reconcile ``PRICED`` / ``INCLUDED_ZERO`` lines quoted below the required quantity.

    Contract J5 via Spec 1 ``reconcile_revision_quantity(line_id, quoted,
    required, unit_price)``; ``INCLUDED_ZERO`` lines use unit price ``0``.
    Skipped: plugged lines (no double counting), lines without a usable
    printed unit price (already unresolved), and lines quoted at or above the
    required quantity. A valued line whose required quantity is unknown is not
    reconciled; it is recorded as quantity-unresolved with an issue.
    """
    adjustments: list[RevisionAdjustmentEvidence] = []
    quantity_unresolved: list[str] = []
    issues: list[str] = []
    for ln in ev.lines:
        li = ln.line_item
        if li is None or ln.plug is not None or li.price_status not in VALUED_STATUSES:
            continue
        if li.unit_price is None or ln.quoted_quantity is None:
            continue
        item = bid_form.item(ln.line_id)
        basis = quantity_basis_for(item) if item is not None else None
        if basis is None:
            reason = item.quantity_issue if item is not None else "line not on the Bid Form"
            quantity_unresolved.append(ln.line_id)
            issues.append(
                f"{ln.line_id}: required quantity unknown ({reason}); "
                "revision reconciliation not performed, line unresolved for H-CAIL"
            )
            continue
        if ln.quoted_quantity >= basis.required_quantity:
            continue
        unit_price = 0.0 if li.price_status == "INCLUDED_ZERO" else li.unit_price
        adjustment = reconcile_revision_quantity(
            ln.line_id, ln.quoted_quantity, basis.required_quantity, unit_price
        )
        adjustments.append(
            RevisionAdjustmentEvidence(
                vendor_id=ev.vendor_id,
                adjustment=adjustment,
                price_status=li.price_status,
                quote_citation=li.citation,
                quantity_basis=basis,
            )
        )
    return VendorRevisionReconciliation(
        vendor_id=ev.vendor_id,
        evidence=tuple(adjustments),
        quantity_unresolved_line_ids=tuple(quantity_unresolved),
        issues=tuple(issues),
    )


def landed_cost_breakdown(
    ev: VendorBidEvidence, revisions: Sequence[RevisionAdjustment]
) -> LandedCostBreakdown | None:
    """Spec 1 ``compute_true_landed_cost(Quote Total, plugs, revisions)``; ``None``
    when the printed Quote Total is unavailable (never computed or invented)."""
    if ev.base_quoted_total_usd is None:
        return None
    return compute_true_landed_cost(
        ev.base_quoted_total_usd, list(ev.plug_adjustments), list(revisions)
    )


def vendor_landed_cost(
    ev: VendorBidEvidence, reconciliation: VendorRevisionReconciliation
) -> VendorLandedCost:
    quantity_unresolved = set(reconciliation.quantity_unresolved_line_ids)
    unresolved = tuple(
        ln.line_id for ln in ev.lines if not ln.resolved or ln.line_id in quantity_unresolved
    )
    breakdown = landed_cost_breakdown(ev, reconciliation.adjustments)
    return VendorLandedCost(
        vendor_id=ev.vendor_id,
        reconciliation=reconciliation,
        breakdown=breakdown,
        unresolved_line_ids=unresolved,
        landed_cost_complete=breakdown is not None and not unresolved,
    )


def compute_landed_costs(
    evidence: Sequence[VendorBidEvidence], bid_form: BidForm
) -> tuple[VendorLandedCost, ...]:
    return tuple(
        vendor_landed_cost(ev, reconcile_vendor_quantities(ev, bid_form)) for ev in evidence
    )


# ---------------------------------------------------------------------------
# CNP clarification loop (contract J6, Requirements 10.7-10.11)
# ---------------------------------------------------------------------------

CNP_MAX_ROUNDS = 2
CNP_REQUEST_TEXT = "provide a firm unit price and extended amount"
# Statuses that are vendor ambiguity / incompleteness (clarified when unplugged).
CNP_STATUSES: frozenset[str] = frozenset({"AMBIGUOUS_TBD", "BLANK_MISSING", "FOOTNOTE_EXCLUDED"})
SIMULATED_RESPONDER_SOURCE = "deterministic_test_fixture"
SIMULATED_RESPONDER_NOTE = (
    "Simulated responder: no vendor pricing available; requires human follow-up"
)
# Extended-amount check tolerance: half a cent, i.e. equality at cent precision.
CENT_TOLERANCE_USD = 0.005
MAX_CLARIFICATION_CHARS = 1200
TEMPLATE_FALLBACK_SOURCE = "template_fallback"

CnpResponseType = Literal["propose", "refine", "refuse"]
CnpTerminationReason = Literal["ACCEPTED", "ROUND_LIMIT_REACHED", "VENDOR_REFUSED"]
_RESPONSE_TYPES: frozenset[str] = frozenset({"propose", "refine", "refuse"})
# Agent-owned payload keys; a responder cannot override them.
_AGENT_PAYLOAD_KEYS = ("message_id", "in_reply_to", "actual_vendor_response")

_MONEY_MENTION_RE = re.compile(r"\$|\bUSD\b|\b\d[\d,]*\.\d{2}\b", re.IGNORECASE)


def expected_response_type(round_no: int) -> Literal["propose", "refine"]:
    """``propose`` answers the round-1 ``cfp``; ``refine`` answers round 2."""
    assert 1 <= round_no <= CNP_MAX_ROUNDS, f"CNP round {round_no} exceeds the 2-round cap"
    return "propose" if round_no == 1 else "refine"


def cnp_message_id(vendor_id: str, line_id: str, round_no: int, seq: int, message_type: str) -> str:
    """Stable message id stored in ``CnpMessage.payload['message_id']``.

    ``seq`` is the 1-based position of the message in its trace.
    """
    return f"{vendor_id}::{line_id}::r{round_no}::{seq}::{message_type}"


@dataclass(frozen=True)
class CnpResponderContext:
    """What a responder may know besides the ``cfp`` itself."""

    vendor_id: str
    line_id: str
    round_no: int
    disclosure_level: int
    max_rounds: int
    expected_response_type: Literal["propose", "refine"]
    prior_messages: tuple[CnpMessage, ...]


@dataclass(frozen=True)
class VendorResponse:
    """A responder's answer to one ``cfp``.

    ``payload`` keys read by validation: ``price_text`` (Unit Price) and
    ``extended_text`` (Extended), both strict money strings, plus
    ``simulated``. ``is_actual_vendor_response`` must be set explicitly by a
    channel that relays a real vendor; anything else is never accepted.
    """

    message_type: CnpResponseType
    payload: Mapping[str, Any] = field(default_factory=dict)
    is_actual_vendor_response: bool = False

    def __post_init__(self) -> None:
        if self.message_type not in _RESPONSE_TYPES:
            raise ValueError(
                f"vendor response type must be propose|refine|refuse, got {self.message_type!r}"
            )


class VendorResponder(Protocol):
    """Channel that answers a ``cfp`` on a vendor's behalf."""

    async def respond(self, cfp: CnpMessage, context: CnpResponderContext) -> VendorResponse: ...


def simulated_no_pricing_payload() -> dict[str, Any]:
    return {
        "simulated": True,
        "source": SIMULATED_RESPONDER_SOURCE,
        "price_text": None,
        "note": SIMULATED_RESPONDER_NOTE,
    }


class SimulatedNoPricingResponder:
    """Default responder: a labeled deterministic fixture, never a price (Req 10.11).

    Answers ``propose`` in round 1 and ``refine`` in round 2 with
    :func:`simulated_no_pricing_payload`, so every clarification ends
    ``ROUND_LIMIT_REACHED`` and the line stays unresolved.
    """

    async def respond(self, cfp: CnpMessage, context: CnpResponderContext) -> VendorResponse:
        return VendorResponse(
            message_type=expected_response_type(cfp.round_no),
            payload=simulated_no_pricing_payload(),
            is_actual_vendor_response=False,
        )


@dataclass(frozen=True)
class CnpResponseValidation:
    accepted: bool
    unit_price_usd: float | None
    extended_amount_usd: float | None
    problems: tuple[str, ...]


def validate_vendor_response(
    item: BidFormItem, response: VendorResponse, expected_type: str
) -> CnpResponseValidation:
    """Deterministic post-validation of a ``propose`` / ``refine`` response.

    Accepted only when the response is in sequence, explicitly labeled as an
    actual (non-simulated) vendor response, has strict non-negative money
    ``price_text`` and ``extended_text``, the required quantity is known, and
    Extended equals Spec 1 ``reconcile_revision_quantity(line, 0, qty,
    unit_price).additional_cost_usd`` to the cent. No arithmetic happens here.
    """
    problems: list[str] = []
    payload = response.payload
    if response.message_type != expected_type:
        problems.append(f"expected a '{expected_type}' response, got '{response.message_type}'")
    if not response.is_actual_vendor_response:
        problems.append("response is not labeled as an actual vendor response")
    if payload.get("simulated") is True:
        problems.append("simulated response carries no vendor pricing")
    price_raw = payload.get("price_text")
    unit_price = parse_money(price_raw) if isinstance(price_raw, str) else None
    if unit_price is None:
        problems.append("price_text is not a strict non-negative money amount")
    extended_raw = payload.get("extended_text")
    extended = parse_money(extended_raw) if isinstance(extended_raw, str) else None
    if extended is None:
        problems.append("extended_text is not a strict non-negative money amount")
    if item.required_quantity is None:
        problems.append(
            f"required quantity unresolved ({item.quantity_issue}); Extended unverifiable"
        )
    elif unit_price is not None and extended is not None:
        expected = reconcile_revision_quantity(
            item.line_id, 0.0, item.required_quantity, unit_price
        ).additional_cost_usd
        if not math.isclose(expected, extended, rel_tol=0.0, abs_tol=CENT_TOLERANCE_USD):
            problems.append(
                f"Extended {extended:,.2f} does not equal required quantity "
                f"{item.required_quantity:g} at unit price {unit_price:,.2f} ({expected:,.2f})"
            )
    accepted = not problems
    return CnpResponseValidation(
        accepted=accepted,
        unit_price_usd=unit_price if accepted else None,
        extended_amount_usd=extended if accepted else None,
        problems=tuple(problems),
    )


@dataclass(frozen=True)
class ClarifiedPrice:
    """An ACCEPTED vendor clarification awaiting H-CAIL human sign-off.

    Never merged into the leveled bid or landed cost (Req 10.10): the line
    stays unresolved until a human approves the price.
    """

    vendor_id: str
    line_id: str
    unit_price_usd: float
    extended_amount_usd: float
    required_quantity: float
    round_no: int
    response_message_id: str
    accept_message_id: str
    quote_citation: ProvenanceCitation | None
    responder_source: str | None
    requires_human_signoff: bool = True
    merged_into_landed_cost: bool = False


@dataclass(frozen=True)
class CnpLineOutcome:
    """Result of clarifying one line: the immutable trace plus validation notes."""

    vendor_id: str
    line_id: str
    price_status: PriceStatus
    trace: CnpClarificationTrace
    clarified_price: ClarifiedPrice | None
    round_problems: tuple[str, ...]

    @property
    def termination_reason(self) -> str:
        return self.trace.termination_reason

    @property
    def verdict(self) -> Verdict:
        """Always ``MANUAL_CHECK`` (Req 10.9): an unresolved line needs a human, and
        an ACCEPTED clarification still needs human sign-off before it counts."""
        return Verdict.MANUAL_CHECK


def cnp_eligible(line: BidLineEvidence) -> bool:
    """Unresolved, unplugged ``AMBIGUOUS_TBD`` / ``BLANK_MISSING`` / ``FOOTNOTE_EXCLUDED``."""
    li = line.line_item
    return (
        not line.resolved
        and line.plug is None
        and li is not None
        and li.price_status in CNP_STATUSES
    )


def _citation_ref(citation: ProvenanceCitation | None) -> dict[str, Any] | None:
    if citation is None:
        return None
    dumped = citation.model_dump(include={"source_type", "doc_id", "page_no", "row_idx", "section"})
    return {k: v for k, v in dumped.items() if v is not None}


def cfp_disclosure(
    item: BidFormItem, line: BidLineEvidence, round_no: int, requirement_refs: Sequence[str]
) -> dict[str, Any]:
    """Progressive specification disclosure for the ``cfp`` of ``round_no``.

    Level 1: the Bid Form row and the vendor's own cell (and footnote). Level 2
    adds the governing scope: Bid Form source document and row, quantity basis
    and counted IFC revision, and any Requirement Schedule references given.
    """
    level = round_no
    li = line.line_item
    disclosure: dict[str, Any] = {
        "line_id": item.line_id,
        "disclosure_level": level,
        "bid_form_row": {
            "item_code": item.line_id,
            "description": item.description,
            "unit": item.unit,
            "required_quantity": item.required_quantity,
        },
        "vendor_cell_text": line.raw_cell.value_text if line.raw_cell is not None else None,
        "vendor_footnote_text": li.footnote_text if li is not None else None,
        "vendor_citation_ref": _citation_ref(li.citation if li is not None else None),
    }
    if level >= 2:
        disclosure["governing_scope"] = {
            "bid_form_doc_id": item.doc_id,
            "bid_form_row_ref": item.row_ref,
            "quantity_basis": item.quantity_basis,
            "quantity_revision_id": item.quantity_revision_id,
            "requirement_refs": list(requirement_refs),
        }
    return disclosure


class _ClarificationDraft(_Draft):
    clarification_text: str


CLARIFICATION_INSTRUCTION = (
    "Draft 'clarification_text': a short, professional request asking the vendor to "
    "provide a firm unit price and extended amount for the single Bid Form item in "
    "curated_context.bid_form_row, quoting the vendor's own cell text "
    "(curated_context.vendor_cell_text) and, if present, the governing scope references. "
    "Do not suggest, estimate, compute or mention any price, amount or currency figure."
)


def build_clarification_context(vendor_id: str, disclosure: Mapping[str, Any]) -> ContextTuple:
    """Curated context: one Bid Form row, the vendor's cell text, the disclosure level."""
    curated: dict[str, Any] = {
        "task": "cnp_clarification_drafting",
        "vendor_id": vendor_id,
        "line_id": disclosure["line_id"],
        "disclosure_level": disclosure["disclosure_level"],
        "bid_form_row": disclosure["bid_form_row"],
        "vendor_cell_text": disclosure["vendor_cell_text"],
    }
    if "governing_scope" in disclosure:
        curated["governing_scope"] = disclosure["governing_scope"]
    return ContextTuple(
        instruction=CLARIFICATION_INSTRUCTION,
        curated_context=curated,
        allowed_tools=[],
        model_tier="deep_reason",
    )


def clarification_template(curated: Mapping[str, Any]) -> str:
    """Deterministic clarification wording (fixture and fallback text)."""
    row = curated.get("bid_form_row") or {}
    code = row.get("item_code") or curated.get("line_id")
    qty = row.get("required_quantity")
    qty_text = f"{qty:g}" if isinstance(qty, int | float) else "the Bid Form quantity of"
    unit = row.get("unit") or ""
    cell = curated.get("vendor_cell_text")
    shown = f"'{cell}'" if cell else "a blank Unit Price"
    text = (
        f"Clarification request (round {curated.get('disclosure_level')}) for Bid Form item "
        f"{code} ({row.get('description')}; {qty_text} {unit}). Your quote shows {shown} for "
        f"this item. Please {CNP_REQUEST_TEXT}."
    )
    scope = curated.get("governing_scope")
    if isinstance(scope, Mapping):
        refs = [str(r) for r in scope.get("requirement_refs") or []]
        source = f"{scope.get('bid_form_doc_id')} {scope.get('bid_form_row_ref')}"
        text += f" Governing scope: Bid Form {source}"
        text += f"; requirements {', '.join(refs)}." if refs else "."
    return " ".join(text.split())


def clarification_fixture(context: ContextTuple) -> dict[str, Any]:
    return {"clarification_text": clarification_template(context.curated_context)}


def _clarification_check(
    vendor_cell_text: str | None,
) -> Callable[[_ClarificationDraft], list[str]]:
    """Reject blank, overlong, or money-mentioning drafts (the vendor's own cell
    text is ignored for the money check because it is quoted verbatim)."""

    def check(parsed: _ClarificationDraft) -> list[str]:
        text = parsed.clarification_text.strip()
        if not text:
            return ["clarification_text is blank"]
        problems: list[str] = []
        if len(text) > MAX_CLARIFICATION_CHARS:
            problems.append(f"clarification_text exceeds {MAX_CLARIFICATION_CHARS} characters")
        scanned = text.replace(vendor_cell_text, " ") if vendor_cell_text else text
        if _MONEY_MENTION_RE.search(scanned):
            problems.append("clarification_text mentions a price or currency amount")
        return problems

    return check


@dataclass(frozen=True)
class _CnpRuntime:
    settings: AegisSettings
    router: ModelRouter
    backend: InferenceBackend | None
    transport: Any
    responder: VendorResponder
    clock: Callable[[], datetime]


async def clarify_line(
    rt: _CnpRuntime,
    vendor_id: str,
    item: BidFormItem,
    line: BidLineEvidence,
    requirement_refs: Sequence[str] = (),
) -> tuple[CnpLineOutcome, tuple[LabeledLlmCall, ...]]:
    """Run the bounded two-round CNP loop for one eligible line."""
    assert line.line_item is not None and cnp_eligible(line)
    messages: list[CnpMessage] = []
    calls: list[LabeledLlmCall] = []

    def record(round_no: int, message_type: str, body: Mapping[str, Any]) -> CnpMessage:
        mid = cnp_message_id(vendor_id, item.line_id, round_no, len(messages) + 1, message_type)
        payload = {"message_id": mid, **{k: v for k, v in body.items() if k != "message_id"}}
        msg = CnpMessage(
            round_no=round_no,
            message_type=message_type,  # type: ignore[arg-type]
            vendor_id=vendor_id,
            line_id=item.line_id,
            payload=payload,
            timestamp=rt.clock(),
        )
        messages.append(msg)
        return msg

    reason: CnpTerminationReason = "ROUND_LIMIT_REACHED"
    clarified: ClarifiedPrice | None = None
    round_problems: list[str] = []
    previous_problems: tuple[str, ...] = ()
    for round_no in range(1, CNP_MAX_ROUNDS + 1):
        assert round_no <= CNP_MAX_ROUNDS, "CNP loop exceeded the 2-round cap"
        disclosure = cfp_disclosure(item, line, round_no, requirement_refs)
        context = build_clarification_context(vendor_id, disclosure)
        result = await call_structured(
            rt.settings,
            rt.router,
            context,
            _ClarificationDraft,
            clarification_fixture,
            evidence_check=_clarification_check(disclosure["vendor_cell_text"]),
            backend=rt.backend,
            transport=rt.transport,
        )
        calls.append(
            LabeledLlmCall(f"cnp_cfp:{vendor_id}:{item.line_id}:r{round_no}", context, result)
        )
        if isinstance(result.parsed, _ClarificationDraft):
            text, text_source = result.parsed.clarification_text.strip(), result.source.value
        else:
            text = clarification_template(context.curated_context)
            text_source = TEMPLATE_FALLBACK_SOURCE
        cfp_body: dict[str, Any] = {
            **disclosure,
            "request": CNP_REQUEST_TEXT,
            "clarification_text": text,
            "clarification_text_source": text_source,
        }
        if previous_problems:
            cfp_body["previous_response_issues"] = list(previous_problems)
        cfp = record(round_no, "cfp", cfp_body)

        expected = expected_response_type(round_no)
        response = await rt.responder.respond(
            cfp,
            CnpResponderContext(
                vendor_id=vendor_id,
                line_id=item.line_id,
                round_no=round_no,
                disclosure_level=disclosure["disclosure_level"],
                max_rounds=CNP_MAX_ROUNDS,
                expected_response_type=expected,
                prior_messages=tuple(messages),
            ),
        )
        response_body = {
            **copy.deepcopy(dict(response.payload)),
            "in_reply_to": cfp.payload["message_id"],
            "actual_vendor_response": response.is_actual_vendor_response,
        }
        reply = record(round_no, response.message_type, response_body)
        if response.message_type == "refuse":
            reason = "VENDOR_REFUSED"
            break
        check = validate_vendor_response(item, response, expected)
        if check.accepted:
            assert check.unit_price_usd is not None and check.extended_amount_usd is not None
            assert item.required_quantity is not None
            accept = record(
                round_no,
                "accept",
                {
                    "in_reply_to": reply.payload["message_id"],
                    "unit_price_usd": check.unit_price_usd,
                    "extended_amount_usd": check.extended_amount_usd,
                    "required_quantity": item.required_quantity,
                    "requires_human_signoff": True,
                    "merged_into_landed_cost": False,
                },
            )
            source = response.payload.get("source")
            clarified = ClarifiedPrice(
                vendor_id=vendor_id,
                line_id=item.line_id,
                unit_price_usd=check.unit_price_usd,
                extended_amount_usd=check.extended_amount_usd,
                required_quantity=item.required_quantity,
                round_no=round_no,
                response_message_id=reply.payload["message_id"],
                accept_message_id=accept.payload["message_id"],
                quote_citation=line.line_item.citation,
                responder_source=source if isinstance(source, str) else None,
            )
            reason = "ACCEPTED"
            break
        previous_problems = check.problems
        round_problems.extend(f"round {round_no}: {p}" for p in check.problems)

    assert all(m.round_no <= CNP_MAX_ROUNDS for m in messages)
    trace = CnpClarificationTrace(
        line_id=item.line_id,
        vendor_id=vendor_id,
        messages=messages,
        terminated=True,
        termination_reason=reason,
    )
    outcome = CnpLineOutcome(
        vendor_id=vendor_id,
        line_id=item.line_id,
        price_status=line.line_item.price_status,
        trace=trace,
        clarified_price=clarified,
        round_problems=tuple(round_problems),
    )
    return outcome, tuple(calls)


async def run_cnp_clarifications(
    inp: BidLevelingAgentInput,
    bid_form: BidForm,
    evidence: Sequence[VendorBidEvidence],
    *,
    clock: Callable[[], datetime],
) -> tuple[tuple[CnpLineOutcome, ...], tuple[LabeledLlmCall, ...]]:
    """Clarify every CNP-eligible line, vendors and lines in evidence order."""
    rt = _CnpRuntime(
        settings=inp.settings,
        router=inp.router,
        backend=inp.backend,
        transport=inp.transport,
        responder=inp.responder if inp.responder is not None else SimulatedNoPricingResponder(),
        clock=clock,
    )
    refs = inp.cnp_requirement_refs or {}
    outcomes: list[CnpLineOutcome] = []
    calls: list[LabeledLlmCall] = []
    for ev in evidence:
        for ln in ev.lines:
            item = bid_form.item(ln.line_id)
            if item is None or not cnp_eligible(ln):
                continue
            outcome, line_calls = await clarify_line(
                rt, ev.vendor_id, item, ln, tuple(refs.get(ln.line_id, ()))
            )
            outcomes.append(outcome)
            calls.extend(line_calls)
    return tuple(outcomes), tuple(calls)


def cnp_traces_by_vendor(
    outcomes: Sequence[CnpLineOutcome],
) -> dict[str, list[CnpClarificationTrace]]:
    traces: dict[str, list[CnpClarificationTrace]] = {}
    for o in outcomes:
        traces.setdefault(o.vendor_id, []).append(o.trace)
    return traces


# ---------------------------------------------------------------------------
# Report assembly
# ---------------------------------------------------------------------------


def report_id_for(package_id: str) -> str:
    return f"{package_id}::bid_leveling"


def build_bid_leveling_report(
    package_id: str,
    evidence: Sequence[VendorBidEvidence],
    *,
    generated_at: datetime,
    revision_adjustments: Mapping[str, Sequence[RevisionAdjustment]] | None = None,
    clarification_traces: Mapping[str, Sequence[CnpClarificationTrace]] | None = None,
) -> tuple[BidLevelingReport, tuple[str, ...]]:
    """Assemble ``VendorLeveledBid`` per vendor via Spec 1 ``compute_true_landed_cost``.

    Returns the report and the vendor ids left out because their Quote Total
    could not be read (a base total is never invented).
    """
    revisions = revision_adjustments or {}
    traces = clarification_traces or {}
    bids: list[VendorLeveledBid] = []
    excluded: list[str] = []
    for ev in evidence:
        breakdown = landed_cost_breakdown(ev, revisions.get(ev.vendor_id, ()))
        if breakdown is None:
            excluded.append(ev.vendor_id)
            continue
        bids.append(
            VendorLeveledBid(
                vendor_id=ev.vendor_id,
                line_items=list(ev.line_items),
                plug_adjustments=list(breakdown.plug_adjustments),
                clarification_traces=list(traces.get(ev.vendor_id, ())),
                base_quoted_total_usd=breakdown.base_quoted_total_usd,
                plug_cost_total_usd=breakdown.plug_cost_total_usd,
                revision_adjustment_total_usd=breakdown.revision_adjustment_total_usd,
                true_landed_cost_usd=breakdown.true_landed_cost_usd,
            )
        )
    report = BidLevelingReport(
        report_id=report_id_for(package_id),
        package_id=package_id,
        vendor_bids=bids,
        generated_at=generated_at,
    )
    return report, tuple(excluded)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def resolve_manifest(inp: BidLevelingAgentInput) -> PackageManifest:
    """Use the given manifest, or discover ``package_dir`` under the air-gap guard."""
    if inp.manifest is not None:
        return inp.manifest
    assert inp.package_dir is not None
    with enforce_airgap_guard(inp.settings):
        return discover_package(
            inp.package_dir,
            airgap_strict=inp.settings.aegis_airgap_strict,
            package_id=inp.package_id,
        )


def open_cwicr_repository(path: Path) -> SqliteCwicrRepository | None:
    """Repository for an existing DB file; ``None`` if absent (sqlite would create it)."""
    return SqliteCwicrRepository(path) if path.is_file() else None


async def extract_bid_evidence(
    inp: BidLevelingAgentInput,
) -> tuple[PackageManifest, BidForm, tuple[VendorBidEvidence, ...], tuple[LabeledLlmCall, ...]]:
    """Stage 1: Bid Form, per-vendor transcription, classification and CWICR plugs."""
    manifest = resolve_manifest(inp)
    bid_form = build_bid_form(manifest, airgap_settings=inp.settings)
    cwicr_path = inp.resolved_cwicr_db_path(manifest)
    repo = open_cwicr_repository(cwicr_path)
    if repo is None:
        logger.warning("CWICR database not found at %s; no plugs can be grounded", cwicr_path)

    evidence: list[VendorBidEvidence] = []
    calls: list[LabeledLlmCall] = []
    seen_vendors: set[str] = set()
    for quote in manifest.vendor_quotes:
        if quote.vendor_id in seen_vendors:
            logger.warning("%s: second quote for %s ignored", quote.doc_id, quote.vendor_id)
            continue
        seen_vendors.add(quote.vendor_id)
        rows = quote_rows(manifest, quote)
        context = build_quote_context(manifest, quote)
        result = await call_structured(
            inp.settings,
            inp.router,
            context,
            _QuoteLineDrafts,
            quote_lines_fixture,
            evidence_check=_quote_evidence_check({r.row_ref: r for r in rows}),
            backend=inp.backend,
            transport=inp.transport,
        )
        calls.append(LabeledLlmCall(f"quote_lines:{quote.vendor_id}", context, result))
        evidence.append(
            build_vendor_evidence(manifest, quote, bid_form, result, repo, cwicr_path.stem)
        )
    return manifest, bid_form, tuple(evidence), tuple(calls)


async def run_bid_leveling(
    inp: BidLevelingAgentInput, *, now: Callable[[], datetime] | None = None
) -> BidLevelingAgentResult:
    """Run the Bid Leveling Agent (stages 1-3).

    ``now`` is the single injectable UTC clock for CNP message timestamps and
    ``report.generated_at`` (deterministic in tests).
    """
    clock: Callable[[], datetime] = now if now is not None else (lambda: datetime.now(UTC))
    manifest, bid_form, evidence, calls = await extract_bid_evidence(inp)
    landed_costs = compute_landed_costs(evidence, bid_form)
    outcomes, cnp_calls = await run_cnp_clarifications(inp, bid_form, evidence, clock=clock)
    generated_at = clock()
    report, excluded = build_bid_leveling_report(
        inp.package_id,
        evidence,
        generated_at=generated_at,
        revision_adjustments={lc.vendor_id: lc.revision_adjustments for lc in landed_costs},
        clarification_traces=cnp_traces_by_vendor(outcomes),
    )
    issues = [*bid_form.issues]
    for ev, lc in zip(evidence, landed_costs, strict=True):
        issues.extend(f"{ev.vendor_id}: {i}" for i in ev.issues)
        issues.extend(
            f"{ev.vendor_id} {ln.line_id}: {ln.issue}" for ln in ev.lines if ln.issue is not None
        )
        issues.extend(f"{ev.vendor_id} {i}" for i in lc.reconciliation.issues)
    for o in outcomes:
        rounds = max(m.round_no for m in o.trace.messages)
        if o.clarified_price is not None:
            issues.append(
                f"{o.vendor_id} {o.line_id}: CNP ACCEPTED in round {rounds}; price recorded for "
                "H-CAIL sign-off, not merged into landed cost; line stays unresolved (MANUAL_CHECK)"
            )
        else:
            issues.append(
                f"{o.vendor_id} {o.line_id}: CNP {o.termination_reason} after {rounds} round(s); "
                "line stays unresolved (MANUAL_CHECK)"
            )
    logger.info(
        "%s: %d Bid Form items, %d vendors, %d revision adjustments, %d unresolved lines, "
        "%d CNP traces",
        manifest.package_id,
        len(bid_form.items),
        len(evidence),
        sum(len(lc.revision_adjustments) for lc in landed_costs),
        sum(len(lc.unresolved_line_ids) for lc in landed_costs),
        len(outcomes),
    )
    return BidLevelingAgentResult(
        report=report,
        bid_form=bid_form,
        vendor_evidence=evidence,
        landed_costs=landed_costs,
        llm_calls=(*calls, *cnp_calls),
        excluded_vendor_ids=excluded,
        issues=tuple(issues),
        cnp_outcomes=outcomes,
    )
