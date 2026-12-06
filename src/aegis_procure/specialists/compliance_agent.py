"""Compliance Agent (MCP tool ``audit_bim_and_submittal_compliance``).

Stage 1, evidence extraction (this module, task 11.1):

1. Discover and parse the package once (``package_evidence.discover_package``,
   Spec 1 ``parse_pdf`` under the air-gap guard).
2. Requirement Schedule rows -> curated ``ContextTuple`` -> ``call_structured``
   -> ``_RequirementDrafts`` -> deterministic ``SpecRequirement`` conversion.
   Authority and timestamp come from the document's page-1 header lines via
   the manifest, never from the draft.
3. Per vendor, Technical Compliance Declaration rows -> curated ``ContextTuple``
   -> ``_DeclarationDrafts`` -> ``VendorDeclaration`` -> ``SubmittalClaim`` per
   extracted requirement (``"{vendor_id}::{clause_id}"``).
4. BIM claims, deterministic (no LLM): for every element of a requirement's
   Applies-To class in the latest IFC revision, a ``SubmittalClaim``
   ``"{ifc_guid}::{clause_id}"``; a missing pset/property gives
   ``claimed_value=None`` (never 0).

The LLM (live backend) only transcribes curated table rows into drafts. An
evidence check rejects drafts that cite a row not in the curated context or
whose fields differ from the row's cell text, so the LLM cannot invent
provenance or alter values. The ``deterministic_test`` backend uses the
parser-backed fixtures below, which read the same curated rows.

Claims are built for every extracted requirement, superseded ones included.

Stage 2, verdicts (task 11.2, ``run_compliance_audit``), deterministic only:

5. Group the extracted ``SpecRequirement`` rows by parameter and call Spec 1
   ``resolve_precedence`` per group (contract J1). Superseded clauses produce
   no ``ClauseAuditResult``; they are kept in ``ComplianceAgentResult.governing``.
6. For every claim of each winning clause call Spec 1 ``evaluate_clause``. The
   solver's verdict, values, ``unit_normalized`` flag and citations are kept;
   only ``requirement_id`` is re-keyed to ``"{subject_id}::{clause_id}"``
   (contract E), the claim's evidence citations are added, and rationale text
   is appended. A claim with a ``precheck_verdict`` or a parameter whose
   precedence cannot be trusted gets ``MANUAL_CHECK`` without a solver call.
7. ``ComplianceReport`` with results sorted by ``requirement_id``.

Stage 3, BIM revision diff (task 11.3), deterministic only:

8. In stage 1, Spec 1 ``diff_revisions`` compares the previous and latest IFC
   revisions of the manifest under the air-gap guard (revision ids are the IFC
   file stems, contract J11), giving a ``BimRevisionComparison``. Fewer than two
   revisions is a note, not an error; a failed diff is a ``bim_diff``
   ``ExtractionFailure`` and yields no deltas (never fabricated).
9. ``assemble_compliance_result`` stores the deltas unchanged in
   ``ComplianceAgentResult.bim_deltas`` and folds them into the rationale and
   citations of BIM-element results (``"{ifc_guid}::{clause_id}"``) whose GUID
   has a delta: a text note per delta, plus an ``ifc_bim`` citation of the
   element in the previous revision when it existed there. Verdicts, values and
   ``unit_normalized`` are never changed by this stage.
"""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from aegis_procure.config import (
    AegisSettings,
    AirGapViolationError,
    ModelRouter,
    enforce_airgap_guard,
)
from aegis_procure.contracts import (
    BimChangeType,
    BimDiffDelta,
    BimElementSnapshot,
    ClauseAuditResult,
    ComplianceReport,
    ContextTuple,
    ProvenanceCitation,
    SpecRequirement,
    SubmittalClaim,
    Verdict,
)
from aegis_procure.ingestion.ifc_bridge import diff_revisions
from aegis_procure.solvers.bid_accounting import IncompatibleUnitError, convert_quantity
from aegis_procure.solvers.compliance_z3 import (
    UnsupportedUnitError,
    evaluate_clause,
    normalize,
)
from aegis_procure.solvers.precedence_graph import PrecedenceResolution, resolve_precedence
from aegis_procure.specialists.llm_adapter import (
    InferenceBackend,
    LlmCallResult,
    call_structured,
)
from aegis_procure.specialists.package_evidence import (
    REQUIREMENT_SCHEDULE_HEADER,
    TECHNICAL_DECLARATION_HEADER,
    AmbiguousElementParameterError,
    BimRevisionIndex,
    IfcRevision,
    PackageManifest,
    RequirementDocument,
    TableKind,
    TableRow,
    VendorQuoteDocument,
    discover_package,
    element_parameter_value,
    ifc_element_citation,
    load_bim_revision,
    with_section,
)

logger = logging.getLogger(__name__)

COMPLIANCE_TOOL_NAME = "audit_bim_and_submittal_compliance"

# Requirement Schedule / Declaration column names (contract sections A and C).
COL_CLAUSE_ID, COL_PARAMETER, COL_OPERATOR, COL_REQUIRED_VALUE, COL_UNIT = (
    REQUIREMENT_SCHEDULE_HEADER[:5]
)
COL_APPLIES_TO, COL_SECTION = REQUIREMENT_SCHEDULE_HEADER[5:]
COL_DECL_PARAMETER, COL_DECLARED_VALUE, COL_DECL_UNIT = TECHNICAL_DECLARATION_HEADER

NOT_APPLICABLE_CELL = "-"  # contract: unitless / no IFC class
ENUM_SEPARATOR = ";"
RANGE_SEPARATOR = ".."
NUMERIC_OPERATORS = frozenset({">=", "<=", "=="})
OPERATORS = frozenset({">=", "<=", "==", "range", "flag", "enum_in"})
_PLAIN_NUMBER_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
_FLAG_TEXT = {"true": True, "false": False}

ExtractionStage = Literal["requirements", "vendor_declarations", "bim_claims", "bim_diff"]

# bim_claims failure reasons meaning the latest revision's elements are unknown.
NO_IFC_REVISION_REASON = "package has no IFC revision"
IFC_LOAD_FAILED_REASON = "latest IFC revision could not be loaded"
# bim_diff failure reason prefix (stage 3).
BIM_DIFF_FAILED_REASON = "IFC revision diff failed"
REVISION_ARROW = "→"


# ---------------------------------------------------------------------------
# Input / output records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ComplianceAgentInput:
    """Input for the Compliance Agent.

    Give either ``package_dir`` (discovered here) or an already discovered
    ``manifest`` (shared across specialists). ``backend`` overrides
    ``AEGIS_LLM_BACKEND``; ``transport`` is an optional ``httpx`` async transport
    forwarded to the adapter for tests (typed ``Any`` because specialists may
    not import HTTP clients).
    """

    package_id: str
    settings: AegisSettings
    router: ModelRouter
    package_dir: Path | None = None
    manifest: PackageManifest | None = None
    backend: InferenceBackend | None = None
    transport: Any = None

    def __post_init__(self) -> None:
        if self.package_dir is None and self.manifest is None:
            raise ValueError("ComplianceAgentInput needs package_dir or manifest")


@dataclass(frozen=True)
class ExtractedRequirement:
    """One Requirement Schedule row converted to a Spec 1 ``SpecRequirement``.

    ``requirement.requirement_id`` is the Clause ID. ``requirement.citation`` is
    the Clause ID cell citation from ``parse_pdf`` with ``section`` set from the
    Section column. ``value_issue`` is set when the Required Value text could not
    be typed for its operator; the raw text is then kept as a string, which Spec 1
    ``evaluate_clause`` turns into ``MANUAL_CHECK``.
    """

    requirement: SpecRequirement
    clause_id: str
    parameter: str
    applies_to: str | None
    section: str | None
    doc_id: str
    row_ref: str
    row_citations: tuple[ProvenanceCitation, ...]
    value_issue: str | None = None


@dataclass(frozen=True)
class ExtractionFailure:
    """Evidence that could not be extracted. Stage 2 must emit ``MANUAL_CHECK``
    (never a guessed verdict) for anything it touches."""

    stage: ExtractionStage
    reason: str
    doc_id: str | None = None
    row_ref: str | None = None
    subject_id: str | None = None
    parameter: str | None = None
    clause_id: str | None = None
    citations: tuple[ProvenanceCitation, ...] = ()


@dataclass(frozen=True)
class VendorDeclaration:
    """One Technical Compliance Declaration row, typed deterministically."""

    vendor_id: str
    doc_id: str
    row_ref: str
    parameter: str
    value: str | float | bool | None
    unit: str | None
    value_text: str | None
    unit_text: str | None
    citation: ProvenanceCitation
    row_citations: tuple[ProvenanceCitation, ...]


@dataclass(frozen=True)
class ClaimRecord:
    """A ``SubmittalClaim`` for one subject x one extracted requirement.

    ``claim.requirement_id`` is ``"{subject_id}::{clause_id}"`` (contract E).
    ``original_value`` / ``original_unit`` preserve the evidence before any
    ``convert_quantity`` unit conversion (``conversion_note`` describes it).
    ``precheck_verdict`` is set only when the evidence is unusable for
    ``evaluate_clause`` (extraction failed or conflicting values): stage 2 then
    emits that verdict instead of evaluating.
    """

    subject_type: Literal["vendor", "ifc_element"]
    subject_id: str
    clause_id: str
    parameter: str
    claim: SubmittalClaim
    original_value: str | float | bool | None
    original_unit: str | None
    conversion_note: str | None
    evidence_citations: tuple[ProvenanceCitation, ...]
    precheck_verdict: Verdict | None = None
    issue: str | None = None


@dataclass(frozen=True)
class LabeledLlmCall:
    """One adapter call with the context it was given (for telemetry/audit)."""

    label: str
    context: ContextTuple
    result: LlmCallResult


@dataclass(frozen=True)
class BimRevisionComparison:
    """Previous vs latest IFC revision (Spec 1 ``diff_revisions``), stage 3 input.

    ``deltas`` are the Spec 1 ``BimDiffDelta`` objects, unchanged, sorted by
    ``ifc_guid`` then change types. ``previous_snapshots`` / ``latest_snapshots``
    are ``None`` when that revision was not loaded (absent or failed), so no
    count or citation is ever derived from a revision that was not read.
    ``note`` explains why no diff was run (fewer than two revisions); ``failure``
    is set when the diff or a revision load raised (``deltas`` is then empty).
    """

    previous_revision_id: str | None
    latest_revision_id: str | None
    deltas: tuple[BimDiffDelta, ...] = ()
    previous_snapshots: tuple[BimElementSnapshot, ...] | None = None
    latest_snapshots: tuple[BimElementSnapshot, ...] | None = None
    note: str | None = None
    failure: ExtractionFailure | None = None

    @property
    def compared(self) -> bool:
        """True when both revisions were diffed successfully."""
        return (
            self.failure is None
            and self.previous_snapshots is not None
            and self.latest_snapshots is not None
        )

    def delta_for(self, ifc_guid: str) -> BimDiffDelta | None:
        for delta in self.deltas:
            if delta.ifc_guid == ifc_guid:
                return delta
        return None

    def previous_snapshot(self, ifc_guid: str) -> BimElementSnapshot | None:
        for snap in self.previous_snapshots or ():
            if snap.ifc_guid == ifc_guid:
                return snap
        return None

    def quantity_changes_by_class(self) -> dict[str, tuple[int, int]]:
        """``{ifc_class: (count_previous, count_latest)}`` for every class whose
        element count differs between the two revisions, sorted by class.

        Counted from the two snapshot lists (exact class, no subclassing); empty
        unless both revisions were compared.
        """
        if not self.compared:
            return {}
        assert self.previous_snapshots is not None and self.latest_snapshots is not None
        prev: dict[str, int] = defaultdict(int)
        latest: dict[str, int] = defaultdict(int)
        for snap in self.previous_snapshots:
            prev[snap.ifc_class] += 1
        for snap in self.latest_snapshots:
            latest[snap.ifc_class] += 1
        return {
            cls: (prev[cls], latest[cls])
            for cls in sorted(prev.keys() | latest.keys())
            if prev[cls] != latest[cls]
        }


@dataclass(frozen=True)
class ComplianceEvidence:
    """Output of stage 1, input to stages 2-3.

    ``bim_comparison`` is ``None`` only for evidence built without stage 1's
    revision comparison (stage 3 then adds nothing).
    """

    package_id: str
    manifest: PackageManifest
    latest_revision_id: str | None
    requirements: tuple[ExtractedRequirement, ...]
    vendor_declarations: Mapping[str, tuple[VendorDeclaration, ...]]
    vendor_claims: tuple[ClaimRecord, ...]
    bim_claims: tuple[ClaimRecord, ...]
    extraction_failures: tuple[ExtractionFailure, ...]
    llm_calls: tuple[LabeledLlmCall, ...]
    bim_comparison: BimRevisionComparison | None = None

    @property
    def failed_requirement_parameters(self) -> frozenset[str]:
        """Parameters with a Requirement Schedule row that failed extraction.

        Precedence for these parameters cannot be trusted (the failed row may be
        the governing one), so stage 2 must emit ``MANUAL_CHECK`` for them.
        """
        return frozenset(
            f.parameter
            for f in self.extraction_failures
            if f.stage == "requirements" and f.parameter is not None
        )

    @property
    def has_unattributed_requirement_failures(self) -> bool:
        """A failed requirement row whose Parameter cell could not be read."""
        return any(
            f.stage == "requirements" and f.parameter is None for f in self.extraction_failures
        )

    def claims_for_clause(self, clause_id: str) -> tuple[ClaimRecord, ...]:
        return tuple(c for c in (*self.vendor_claims, *self.bim_claims) if c.clause_id == clause_id)


# ---------------------------------------------------------------------------
# Draft response models (what the LLM / fixture must return)
# ---------------------------------------------------------------------------


class _Draft(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _RequirementDraft(_Draft):
    row_ref: str
    doc_id: str
    clause_id: str | None
    parameter: str | None
    operator: str | None
    required_value_text: str | None
    unit: str | None
    applies_to: str | None
    section: str | None


class _RequirementDrafts(_Draft):
    requirements: list[_RequirementDraft]


class _DeclarationDraft(_Draft):
    row_ref: str
    parameter: str | None
    declared_value_text: str | None
    unit: str | None


class _DeclarationDrafts(_Draft):
    declarations: list[_DeclarationDraft]


_REQUIREMENT_FIELDS: tuple[tuple[str, str], ...] = (
    ("clause_id", COL_CLAUSE_ID),
    ("parameter", COL_PARAMETER),
    ("operator", COL_OPERATOR),
    ("required_value_text", COL_REQUIRED_VALUE),
    ("unit", COL_UNIT),
    ("applies_to", COL_APPLIES_TO),
    ("section", COL_SECTION),
)
_DECLARATION_FIELDS: tuple[tuple[str, str], ...] = (
    ("parameter", COL_DECL_PARAMETER),
    ("declared_value_text", COL_DECLARED_VALUE),
    ("unit", COL_DECL_UNIT),
)

REQUIREMENT_INSTRUCTION = (
    "Transcribe every Requirement Schedule row in curated_context.rows into one entry of "
    "'requirements'. Copy row_ref and doc_id from the row and copy each field verbatim from "
    "the row's cells (clause_id='Clause ID', parameter='Parameter', operator='Operator', "
    "required_value_text='Required Value', unit='Unit', applies_to='Applies To', "
    "section='Section'); use null for a blank cell. Do not compute, convert, interpret, "
    "merge, or add rows."
)
DECLARATION_INSTRUCTION = (
    "Transcribe every Technical Compliance Declaration row in curated_context.rows into one "
    "entry of 'declarations'. Copy row_ref from the row and copy each field verbatim from "
    "the row's cells (parameter='Parameter', declared_value_text='Declared Value', "
    "unit='Unit'); use null for a blank cell. Do not compute, convert, interpret, or add rows."
)


# ---------------------------------------------------------------------------
# Curated contexts (AORCHESTRA 4-tuples)
# ---------------------------------------------------------------------------


def _row_payload(row: TableRow) -> dict[str, Any]:
    return {
        "row_ref": row.row_ref,
        "doc_id": row.doc_id,
        "page_no": row.page_no,
        "row_idx": row.row_idx,
        "cells": row.texts(),
    }


def requirement_schedule_rows(manifest: PackageManifest) -> list[TableRow]:
    """Requirement Schedule rows of every requirement document, in document order."""
    return [
        row
        for doc in manifest.requirement_documents
        for row in manifest.rows(doc.doc_id, TableKind.REQUIREMENT_SCHEDULE)
    ]


def build_requirement_context(manifest: PackageManifest) -> ContextTuple:
    """Curated context: only Requirement Schedule rows plus document metadata."""
    return ContextTuple(
        instruction=REQUIREMENT_INSTRUCTION,
        curated_context={
            "task": "requirement_schedule_transcription",
            "package_id": manifest.package_id,
            "columns": list(REQUIREMENT_SCHEDULE_HEADER),
            "documents": [
                {
                    "doc_id": d.doc_id,
                    "authority": d.authority,
                    "issued": d.issued.isoformat() if d.issued is not None else None,
                }
                for d in manifest.requirement_documents
            ],
            "rows": [_row_payload(r) for r in requirement_schedule_rows(manifest)],
        },
        allowed_tools=[],
        model_tier="fast_extract",
    )


def declaration_rows(manifest: PackageManifest, quote: VendorQuoteDocument) -> list[TableRow]:
    return list(manifest.rows(quote.doc_id, TableKind.TECHNICAL_DECLARATION))


def build_declaration_context(
    manifest: PackageManifest, quote: VendorQuoteDocument
) -> ContextTuple:
    """Curated context: only this vendor's Technical Compliance Declaration rows."""
    return ContextTuple(
        instruction=DECLARATION_INSTRUCTION,
        curated_context={
            "task": "technical_declaration_transcription",
            "vendor_id": quote.vendor_id,
            "doc_id": quote.doc_id,
            "columns": list(TECHNICAL_DECLARATION_HEADER),
            "rows": [_row_payload(r) for r in declaration_rows(manifest, quote)],
        },
        allowed_tools=[],
        model_tier="fast_extract",
    )


# ---------------------------------------------------------------------------
# Deterministic fixtures (parser-backed; read only the curated context)
# ---------------------------------------------------------------------------


def _curated_rows(context: ContextTuple) -> list[Mapping[str, Any]]:
    rows = context.curated_context.get("rows", [])
    return [r for r in rows if isinstance(r, Mapping)]


def requirement_drafts_fixture(context: ContextTuple) -> dict[str, Any]:
    """Transcribe the curated Requirement Schedule rows (deterministic_test)."""
    drafts = []
    for row in _curated_rows(context):
        cells = row.get("cells", {})
        draft: dict[str, Any] = {"row_ref": row.get("row_ref"), "doc_id": row.get("doc_id")}
        draft.update({name: cells.get(col) for name, col in _REQUIREMENT_FIELDS})
        drafts.append(draft)
    return {"requirements": drafts}


def declaration_drafts_fixture(context: ContextTuple) -> dict[str, Any]:
    """Transcribe the curated declaration rows (deterministic_test)."""
    drafts = []
    for row in _curated_rows(context):
        cells = row.get("cells", {})
        draft: dict[str, Any] = {"row_ref": row.get("row_ref")}
        draft.update({name: cells.get(col) for name, col in _DECLARATION_FIELDS})
        drafts.append(draft)
    return {"declarations": drafts}


# ---------------------------------------------------------------------------
# Evidence checks (reject invented rows / altered values)
# ---------------------------------------------------------------------------


def _norm(text: str | None) -> str | None:
    if text is None:
        return None
    collapsed = " ".join(text.split())
    return collapsed or None


def _check_drafts(
    drafts: Sequence[Any],
    rows_by_ref: Mapping[str, TableRow],
    fields: Sequence[tuple[str, str]],
    list_name: str,
    *,
    check_doc_id: bool,
) -> list[str]:
    """Problems (never echoing values) for drafts that cite an unknown row,
    repeat a row, or differ from the cited row's cell text."""
    problems: list[str] = []
    seen: set[str] = set()
    for i, draft in enumerate(drafts):
        ref = draft.row_ref
        row = rows_by_ref.get(ref)
        where = f"{list_name}[{i}]"
        if row is None:
            problems.append(f"{where}.row_ref is not a row of the curated context")
            continue
        if ref in seen:
            problems.append(f"{where}.row_ref duplicates an earlier entry")
        seen.add(ref)
        if check_doc_id and draft.doc_id != row.doc_id:
            problems.append(f"{where}.doc_id does not match the cited row")
        for name, column in fields:
            if _norm(getattr(draft, name)) != _norm(row.text(column)):
                problems.append(f"{where}.{name} differs from the row's {column!r} cell")
    return problems


def _requirement_evidence_check(
    rows_by_ref: Mapping[str, TableRow],
) -> Callable[[_RequirementDrafts], list[str]]:
    def check(parsed: _RequirementDrafts) -> list[str]:
        return _check_drafts(
            parsed.requirements, rows_by_ref, _REQUIREMENT_FIELDS, "requirements", check_doc_id=True
        )

    return check


def _declaration_evidence_check(
    rows_by_ref: Mapping[str, TableRow],
) -> Callable[[_DeclarationDrafts], list[str]]:
    def check(parsed: _DeclarationDrafts) -> list[str]:
        return _check_drafts(
            parsed.declarations,
            rows_by_ref,
            _DECLARATION_FIELDS,
            "declarations",
            check_doc_id=False,
        )

    return check


# ---------------------------------------------------------------------------
# Deterministic typing
# ---------------------------------------------------------------------------


def _cell_or_none(text: str | None) -> str | None:
    """``None`` for a blank or ``-`` cell, else the stripped text."""
    value = _norm(text)
    return None if value is None or value == NOT_APPLICABLE_CELL else value


def parse_plain_number(text: str) -> float | None:
    """Plain decimal number (no unit, no thousands separator), else ``None``."""
    stripped = text.strip()
    return float(stripped) if _PLAIN_NUMBER_RE.match(stripped) else None


def type_required_value(
    operator: str, text: str | None
) -> tuple[str | float | bool | list[str], str | None]:
    """Type a Required Value cell per contract section A.

    Returns ``(value, issue)``. On a typing problem the raw text is returned as a
    string with an issue message (Spec 1 ``evaluate_clause`` then yields
    ``MANUAL_CHECK``). ``range`` bounds are kept as validated numeric strings
    because ``SpecRequirement.required_value`` lists are ``list[str]``.
    """
    raw = (text or "").strip()
    if not raw:
        return "", "Required Value cell is blank"
    if operator in NUMERIC_OPERATORS:
        number = parse_plain_number(raw)
        if number is None:
            return raw, f"Required Value {raw!r} is not a plain number"
        return number, None
    if operator == "range":
        parts = [p.strip() for p in raw.split(RANGE_SEPARATOR)]
        if len(parts) != 2 or any(parse_plain_number(p) is None for p in parts):
            return raw, f"Required Value {raw!r} is not 'low..high'"
        return parts, None
    if operator == "flag":
        if raw in _FLAG_TEXT:
            return _FLAG_TEXT[raw], None
        return raw, f"Required Value {raw!r} is not 'true' or 'false'"
    # enum_in
    allowed = [p.strip() for p in raw.split(ENUM_SEPARATOR) if p.strip()]
    if not allowed:
        return raw, f"Required Value {raw!r} lists no allowed values"
    return allowed, None


def type_declared_value(text: str | None) -> str | float | bool | None:
    """Contract J1: ``true``/``false`` -> bool, plain number -> float, else str;
    a blank cell -> ``None`` (missing declaration value, never 0)."""
    value = _norm(text)
    if value is None:
        return None
    if value in _FLAG_TEXT:
        return _FLAG_TEXT[value]
    number = parse_plain_number(value)
    return number if number is not None else value


def _claim_scalar(value: Any) -> str | float | bool | None:
    """IFC property value as a ``SubmittalClaim`` scalar (ints become floats)."""
    if value is None or isinstance(value, (bool, float, str)):
        return value
    if isinstance(value, int):
        return float(value)
    return str(value)


def align_claim_unit(
    value: str | float | bool | None, unit: str | None, requirement_unit: str | None
) -> tuple[str | float | bool | None, str | None, str | None]:
    """Convert a claim to the requirement unit when Spec 1 ``compliance_z3`` cannot.

    Contract H / J1: a unit unknown to ``compliance_z3.normalize`` (e.g.
    ``kW_th``) is converted with Spec 1 ``bid_accounting.convert_quantity``.
    Units ``normalize`` understands are left for ``evaluate_clause``. Returns
    ``(value, unit, conversion_note)``.
    """
    if not isinstance(value, float) or isinstance(value, bool):
        return value, unit, None
    if unit is None or requirement_unit is None or unit == requirement_unit:
        return value, unit, None
    try:
        normalize(value, unit)
    except UnsupportedUnitError:
        pass
    else:
        return value, unit, None
    try:
        converted = convert_quantity(value, unit, requirement_unit)
    except IncompatibleUnitError:
        return value, unit, f"unit {unit!r} has no conversion to {requirement_unit!r}"
    note = (
        f"converted {value!r} {unit} to {converted!r} {requirement_unit} "
        "with solvers.bid_accounting.convert_quantity"
    )
    return converted, requirement_unit, note


# ---------------------------------------------------------------------------
# Draft -> Spec 1 contract conversion
# ---------------------------------------------------------------------------


def _requirement_failure(
    row: TableRow, reason: str, clause_id: str | None = None, parameter: str | None = None
) -> ExtractionFailure:
    return ExtractionFailure(
        stage="requirements",
        reason=reason,
        doc_id=row.doc_id,
        row_ref=row.row_ref,
        parameter=parameter if parameter is not None else _cell_or_none(row.text(COL_PARAMETER)),
        clause_id=clause_id if clause_id is not None else _cell_or_none(row.text(COL_CLAUSE_ID)),
        citations=row.citations(),
    )


def _convert_requirement(
    draft: _RequirementDraft, row: TableRow, doc: RequirementDocument
) -> ExtractedRequirement | ExtractionFailure:
    clause_id = _norm(draft.clause_id)
    parameter = _norm(draft.parameter)
    operator = _norm(draft.operator)
    if clause_id is None:
        return _requirement_failure(row, "Clause ID cell is blank")
    if parameter is None:
        return _requirement_failure(row, "Parameter cell is blank", clause_id=clause_id)
    if operator not in OPERATORS:
        return _requirement_failure(
            row, f"Operator {operator!r} is not a Spec 1 operator", clause_id, parameter
        )
    anchor = row.citation(COL_CLAUSE_ID)
    if anchor is None:  # cannot happen when clause_id is set, kept for safety
        return _requirement_failure(row, "Clause ID cell has no citation", clause_id, parameter)
    section = _cell_or_none(draft.section)
    value, issue = type_required_value(operator, draft.required_value_text)
    try:
        requirement = SpecRequirement(
            requirement_id=clause_id,
            authority=doc.authority,  # type: ignore[arg-type]  # validated literal
            parameter=parameter,
            operator=operator,  # type: ignore[arg-type]  # checked against OPERATORS
            required_value=value,
            unit=_cell_or_none(draft.unit),
            timestamp=doc.issued,
            citation=with_section(anchor, section),
        )
    except ValidationError as exc:
        return _requirement_failure(
            row, f"SpecRequirement validation failed: {exc.error_count()} error(s)", clause_id
        )
    return ExtractedRequirement(
        requirement=requirement,
        clause_id=clause_id,
        parameter=parameter,
        applies_to=_cell_or_none(draft.applies_to),
        section=section,
        doc_id=row.doc_id,
        row_ref=row.row_ref,
        row_citations=row.citations(),
        value_issue=issue,
    )


def convert_requirement_drafts(
    manifest: PackageManifest, rows: Sequence[TableRow], result: LlmCallResult
) -> tuple[list[ExtractedRequirement], list[ExtractionFailure]]:
    """Deterministically convert validated drafts; every uncovered row fails."""
    docs = {d.doc_id: d for d in manifest.requirement_documents}
    rows_by_ref = {r.row_ref: r for r in rows}
    failures: list[ExtractionFailure] = []
    if not isinstance(result.parsed, _RequirementDrafts):
        reason = "requirement extraction produced no valid result" + (
            f": {'; '.join(result.validation_errors)}" if result.validation_errors else ""
        )
        return [], [_requirement_failure(r, reason) for r in rows]

    extracted: list[ExtractedRequirement] = []
    covered: set[str] = set()
    for draft in result.parsed.requirements:
        row = rows_by_ref[draft.row_ref]  # evidence check guarantees membership
        covered.add(draft.row_ref)
        outcome = _convert_requirement(draft, row, docs[row.doc_id])
        if isinstance(outcome, ExtractedRequirement):
            extracted.append(outcome)
        else:
            failures.append(outcome)
    for ref, row in rows_by_ref.items():
        if ref not in covered:
            failures.append(_requirement_failure(row, "row was not transcribed"))

    # Clause IDs must be unique within a package (contract A): never pick one.
    counts: dict[str, int] = defaultdict(int)
    for req in extracted:
        counts[req.clause_id] += 1
    duplicated = {cid for cid, n in counts.items() if n > 1}
    if duplicated:
        for req in [r for r in extracted if r.clause_id in duplicated]:
            row = rows_by_ref[req.row_ref]
            failures.append(
                _requirement_failure(row, "Clause ID is not unique in the package", req.clause_id)
            )
        extracted = [r for r in extracted if r.clause_id not in duplicated]
    return extracted, failures


@dataclass(frozen=True)
class DeclarationExtraction:
    """Per-vendor declaration extraction outcome. ``succeeded`` is false when the
    adapter returned no valid result (every claim of that vendor is then
    ``MANUAL_CHECK``)."""

    vendor_id: str
    succeeded: bool
    declarations: tuple[VendorDeclaration, ...]
    failures: tuple[ExtractionFailure, ...]


def convert_declaration_drafts(
    quote: VendorQuoteDocument, rows: Sequence[TableRow], result: LlmCallResult
) -> DeclarationExtraction:
    rows_by_ref = {r.row_ref: r for r in rows}

    def failure(row: TableRow, reason: str) -> ExtractionFailure:
        return ExtractionFailure(
            stage="vendor_declarations",
            reason=reason,
            doc_id=quote.doc_id,
            row_ref=row.row_ref,
            subject_id=quote.vendor_id,
            parameter=_cell_or_none(row.text(COL_DECL_PARAMETER)),
            citations=row.citations(),
        )

    if not isinstance(result.parsed, _DeclarationDrafts):
        reason = "declaration extraction produced no valid result" + (
            f": {'; '.join(result.validation_errors)}" if result.validation_errors else ""
        )
        failed = [failure(r, reason) for r in rows] or [
            ExtractionFailure(
                stage="vendor_declarations",
                reason=reason,
                doc_id=quote.doc_id,
                subject_id=quote.vendor_id,
                citations=(quote.header_citation,),
            )
        ]
        return DeclarationExtraction(quote.vendor_id, False, (), tuple(failed))

    declarations: list[VendorDeclaration] = []
    failures: list[ExtractionFailure] = []
    covered: set[str] = set()
    for draft in result.parsed.declarations:
        row = rows_by_ref[draft.row_ref]
        covered.add(draft.row_ref)
        parameter = _norm(draft.parameter)
        anchor = row.citation(COL_DECLARED_VALUE) or row.citation(COL_DECL_PARAMETER)
        if parameter is None or anchor is None:
            failures.append(failure(row, "Parameter cell is blank"))
            continue
        declarations.append(
            VendorDeclaration(
                vendor_id=quote.vendor_id,
                doc_id=quote.doc_id,
                row_ref=row.row_ref,
                parameter=parameter,
                value=type_declared_value(draft.declared_value_text),
                unit=_cell_or_none(draft.unit),
                value_text=_norm(draft.declared_value_text),
                unit_text=_norm(draft.unit),
                citation=anchor,
                row_citations=row.citations(),
            )
        )
    for ref, row in rows_by_ref.items():
        if ref not in covered:
            failures.append(failure(row, "row was not transcribed"))
    return DeclarationExtraction(quote.vendor_id, True, tuple(declarations), tuple(failures))


# ---------------------------------------------------------------------------
# Claim construction
# ---------------------------------------------------------------------------


def claim_requirement_id(subject_id: str, clause_id: str) -> str:
    """Canonical compliance key (contract E)."""
    return f"{subject_id}::{clause_id}"


def _missing_declaration_citation(
    manifest: PackageManifest, quote: VendorQuoteDocument
) -> ProvenanceCitation:
    """Where a missing declaration was looked for: the declaration table header
    cell if the table exists, else the quote's page-1 text."""
    tables = manifest.tables(quote.doc_id, TableKind.TECHNICAL_DECLARATION)
    if tables and tables[0].header_citations:
        return tables[0].header_citations[0]
    return quote.header_citation


def build_vendor_claims(
    manifest: PackageManifest,
    quote: VendorQuoteDocument,
    requirements: Sequence[ExtractedRequirement],
    extraction: DeclarationExtraction,
) -> list[ClaimRecord]:
    """One claim per (vendor, extracted requirement), contract J1(a).

    - extraction failed, or the parameter's row failed -> ``MANUAL_CHECK`` precheck;
    - conflicting declarations for the parameter -> ``MANUAL_CHECK`` precheck;
    - no declaration -> ``claimed_value=None`` (``evaluate_clause`` gives ALERT),
      unless a failed row's Parameter cell was unreadable (then ``MANUAL_CHECK``,
      since that row might be the declaration).
    """
    vendor_failures = extraction.failures
    failed_params = {f.parameter for f in vendor_failures if f.parameter is not None}
    unattributed_failure = any(f.parameter is None for f in vendor_failures)
    by_param: dict[str, list[VendorDeclaration]] = defaultdict(list)
    for d in extraction.declarations:
        by_param[d.parameter].append(d)

    records: list[ClaimRecord] = []
    for req in requirements:
        rid = claim_requirement_id(quote.vendor_id, req.clause_id)
        matches = by_param.get(req.parameter, [])
        precheck: Verdict | None = None
        issue: str | None = None
        original_value: str | float | bool | None = None
        original_unit: str | None = None
        note: str | None = None
        evidence: tuple[ProvenanceCitation, ...]

        if (
            not extraction.succeeded
            or req.parameter in failed_params
            or (unattributed_failure and not matches)
        ):
            precheck = Verdict.MANUAL_CHECK
            issue = "vendor declaration could not be extracted"
            cited = tuple(
                c for f in vendor_failures if f.parameter == req.parameter for c in f.citations
            )
            evidence = cited or (quote.header_citation,)
            claimed, unit = None, None
        elif len({(m.value, m.unit) for m in matches}) > 1:
            precheck = Verdict.MANUAL_CHECK
            issue = "conflicting declarations for the same parameter"
            evidence = tuple(c for m in matches for c in m.row_citations)
            claimed, unit = None, None
        elif matches:
            decl = matches[0]
            original_value, original_unit = decl.value, decl.unit
            claimed, unit, note = align_claim_unit(decl.value, decl.unit, req.requirement.unit)
            evidence = decl.row_citations
            if decl.value is None:
                issue = "declared value cell is blank"
        else:
            claimed, unit = None, None
            issue = "no declaration for this parameter"
            evidence = (_missing_declaration_citation(manifest, quote),)

        records.append(
            ClaimRecord(
                subject_type="vendor",
                subject_id=quote.vendor_id,
                clause_id=req.clause_id,
                parameter=req.parameter,
                claim=SubmittalClaim(
                    requirement_id=rid,
                    claimed_value=claimed,
                    unit=unit,
                    citation=evidence[0],
                ),
                original_value=original_value,
                original_unit=original_unit,
                conversion_note=note,
                evidence_citations=evidence,
                precheck_verdict=precheck,
                issue=issue,
            )
        )
    return records


def build_bim_claims(
    bim: BimRevisionIndex, requirements: Sequence[ExtractedRequirement]
) -> tuple[list[ClaimRecord], list[ExtractionFailure]]:
    """One claim per (element of the Applies-To class in ``bim``, requirement),
    contract J1(b). Deterministic, no LLM."""
    records: list[ClaimRecord] = []
    failures: list[ExtractionFailure] = []
    for req in requirements:
        if req.applies_to is None:
            continue
        elements = bim.elements_of_class(req.applies_to)
        if not elements:
            failures.append(
                ExtractionFailure(
                    stage="bim_claims",
                    reason=f"no {req.applies_to} elements in revision {bim.revision_id}",
                    doc_id=bim.revision_id,
                    parameter=req.parameter,
                    clause_id=req.clause_id,
                    citations=(req.requirement.citation,),
                )
            )
            continue
        for snap in elements:
            precheck: Verdict | None = None
            issue: str | None = None
            note: str | None = None
            original_value: str | float | bool | None = None
            original_unit: str | None = None
            try:
                found = element_parameter_value(snap, req.parameter)
            except AmbiguousElementParameterError as exc:
                found = None
                precheck, issue = Verdict.MANUAL_CHECK, str(exc)
            if found is None:
                claimed, unit = None, None
                citation = ifc_element_citation(
                    bim.revision_id, snap, missing_parameter=req.parameter
                )
                issue = issue or "property is missing from every property set"
            else:
                original_value, original_unit = _claim_scalar(found.value), found.unit
                claimed, unit, note = align_claim_unit(
                    original_value, original_unit, req.requirement.unit
                )
                citation = ifc_element_citation(bim.revision_id, snap, parameter_value=found)
                if found.value is None:
                    issue = "property has no value"
            records.append(
                ClaimRecord(
                    subject_type="ifc_element",
                    subject_id=snap.ifc_guid,
                    clause_id=req.clause_id,
                    parameter=req.parameter,
                    claim=SubmittalClaim(
                        requirement_id=claim_requirement_id(snap.ifc_guid, req.clause_id),
                        claimed_value=claimed,
                        unit=unit,
                        citation=citation,
                    ),
                    original_value=original_value,
                    original_unit=original_unit,
                    conversion_note=note,
                    evidence_citations=(citation,),
                    precheck_verdict=precheck,
                    issue=issue,
                )
            )
    return records, failures


# ---------------------------------------------------------------------------
# Stage 1 entry point
# ---------------------------------------------------------------------------


def resolve_manifest(inp: ComplianceAgentInput) -> PackageManifest:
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


def _delta_sort_key(delta: BimDiffDelta) -> tuple[str, tuple[str, ...]]:
    return delta.ifc_guid, tuple(str(c) for c in delta.change_types)


def compare_bim_revisions(
    manifest: PackageManifest,
    settings: AegisSettings,
    latest_bim: BimRevisionIndex | None = None,
) -> BimRevisionComparison:
    """Spec 1 ``diff_revisions`` on the previous vs latest IFC revision.

    Runs under the air-gap guard. Revision ids are the IFC file stems (contract
    J11). ``latest_bim`` (already loaded by stage 1) is reused for the latest
    snapshots when given. Any exception other than ``AirGapViolationError``
    becomes a ``bim_diff`` ``ExtractionFailure`` with no deltas.
    """
    prev: IfcRevision | None = manifest.previous_ifc_revision
    latest: IfcRevision | None = manifest.latest_ifc_revision
    if prev is None or latest is None:
        return BimRevisionComparison(
            previous_revision_id=None,
            latest_revision_id=latest.revision_id if latest is not None else None,
            latest_snapshots=latest_bim.snapshots if latest_bim is not None else None,
            note=(
                f"package has {len(manifest.ifc_revisions)} IFC revision(s); "
                "no BIM revision diff (needs two)"
            ),
        )
    try:
        with enforce_airgap_guard(settings):
            deltas = diff_revisions(prev.path, latest.path, prev.revision_id, latest.revision_id)
            prev_bim = load_bim_revision(prev)
            if latest_bim is None or latest_bim.revision_id != latest.revision_id:
                latest_bim = load_bim_revision(latest)
    except AirGapViolationError:
        raise  # never swallow an air-gap violation
    except Exception as exc:  # any IFC read/diff error: record it, fabricate nothing
        reason = (
            f"{BIM_DIFF_FAILED_REASON} ({prev.revision_id}{REVISION_ARROW}{latest.revision_id}): "
            f"{type(exc).__name__}: {exc}"
        )
        logger.warning("%s: %s", manifest.package_id, reason)
        return BimRevisionComparison(
            previous_revision_id=prev.revision_id,
            latest_revision_id=latest.revision_id,
            failure=ExtractionFailure(stage="bim_diff", reason=reason),
        )
    return BimRevisionComparison(
        previous_revision_id=prev.revision_id,
        latest_revision_id=latest.revision_id,
        deltas=tuple(sorted(deltas, key=_delta_sort_key)),
        previous_snapshots=prev_bim.snapshots,
        latest_snapshots=latest_bim.snapshots,
    )


async def extract_compliance_evidence(inp: ComplianceAgentInput) -> ComplianceEvidence:
    """Stage 1: ingestion, curated LLM-eligible transcription, deterministic typing."""
    manifest = resolve_manifest(inp)
    llm_calls: list[LabeledLlmCall] = []
    failures: list[ExtractionFailure] = []

    # Requirements (one call over every requirement document's schedule rows).
    req_rows = requirement_schedule_rows(manifest)
    req_context = build_requirement_context(manifest)
    req_result = await call_structured(
        inp.settings,
        inp.router,
        req_context,
        _RequirementDrafts,
        requirement_drafts_fixture,
        evidence_check=_requirement_evidence_check({r.row_ref: r for r in req_rows}),
        backend=inp.backend,
        transport=inp.transport,
    )
    llm_calls.append(LabeledLlmCall("requirements", req_context, req_result))
    requirements, req_failures = convert_requirement_drafts(manifest, req_rows, req_result)
    failures.extend(req_failures)

    # Vendor declarations (one call per quote, only that vendor's rows).
    declarations: dict[str, tuple[VendorDeclaration, ...]] = {}
    vendor_claims: list[ClaimRecord] = []
    for quote in manifest.vendor_quotes:
        rows = declaration_rows(manifest, quote)
        context = build_declaration_context(manifest, quote)
        result = await call_structured(
            inp.settings,
            inp.router,
            context,
            _DeclarationDrafts,
            declaration_drafts_fixture,
            evidence_check=_declaration_evidence_check({r.row_ref: r for r in rows}),
            backend=inp.backend,
            transport=inp.transport,
        )
        llm_calls.append(LabeledLlmCall(f"declarations:{quote.vendor_id}", context, result))
        extraction = convert_declaration_drafts(quote, rows, result)
        failures.extend(extraction.failures)
        declarations[quote.vendor_id] = extraction.declarations
        vendor_claims.extend(build_vendor_claims(manifest, quote, requirements, extraction))

    # BIM element claims on the latest revision (deterministic).
    bim_claims: list[ClaimRecord] = []
    latest_bim: BimRevisionIndex | None = None
    latest = manifest.latest_ifc_revision
    needs_bim = [r for r in requirements if r.applies_to is not None]
    if latest is None:
        if needs_bim:
            failures.extend(
                ExtractionFailure(
                    stage="bim_claims",
                    reason=NO_IFC_REVISION_REASON,
                    parameter=r.parameter,
                    clause_id=r.clause_id,
                    citations=(r.requirement.citation,),
                )
                for r in needs_bim
            )
    else:
        try:
            bim = load_bim_revision(latest)
        except (FileNotFoundError, ValueError) as exc:
            failures.extend(
                ExtractionFailure(
                    stage="bim_claims",
                    reason=f"{IFC_LOAD_FAILED_REASON}: {exc}",
                    doc_id=latest.revision_id,
                    parameter=r.parameter,
                    clause_id=r.clause_id,
                    citations=(r.requirement.citation,),
                )
                for r in needs_bim
            )
        else:
            latest_bim = bim
            bim_claims, bim_failures = build_bim_claims(bim, requirements)
            failures.extend(bim_failures)

    # Previous vs latest IFC revision diff (deterministic, stage 3 input).
    bim_comparison = compare_bim_revisions(manifest, inp.settings, latest_bim)
    if bim_comparison.failure is not None:
        failures.append(bim_comparison.failure)

    logger.info(
        "%s: %d requirements, %d vendor claims, %d BIM claims, %d BIM deltas, "
        "%d extraction failures",
        manifest.package_id,
        len(requirements),
        len(vendor_claims),
        len(bim_claims),
        len(bim_comparison.deltas),
        len(failures),
    )
    return ComplianceEvidence(
        package_id=manifest.package_id,
        manifest=manifest,
        latest_revision_id=latest.revision_id if latest is not None else None,
        requirements=tuple(requirements),
        vendor_declarations=MappingProxyType(declarations),
        vendor_claims=tuple(vendor_claims),
        bim_claims=tuple(bim_claims),
        extraction_failures=tuple(failures),
        llm_calls=tuple(llm_calls),
        bim_comparison=bim_comparison,
    )


# ---------------------------------------------------------------------------
# Stage 2: precedence, clause evaluation, report assembly (deterministic)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ComplianceAgentResult:
    """Output of ``run_compliance_audit``.

    ``governing`` holds the Spec 1 ``PrecedenceResolution`` for every parameter
    with at least one extracted requirement (superseded clauses live only here).
    ``untrusted_parameters`` maps a parameter to the reason its precedence could
    not be trusted; every result for it is ``MANUAL_CHECK``. ``bim_deltas`` is
    the Spec 1 ``diff_revisions`` output (previous -> latest IFC revision),
    unchanged and sorted by ``ifc_guid`` then change types; empty when fewer
    than two revisions exist or the diff failed (see ``bim_comparison``).
    """

    report: ComplianceReport
    governing: Mapping[str, PrecedenceResolution]
    evidence: ComplianceEvidence
    llm_calls: tuple[LabeledLlmCall, ...]
    untrusted_parameters: Mapping[str, str]
    bim_deltas: tuple[BimDiffDelta, ...] = ()
    bim_comparison: BimRevisionComparison | None = None

    def quantity_changes_by_class(self) -> dict[str, tuple[int, int]]:
        """``{ifc_class: (count_previous, count_latest)}`` for classes whose element
        count changed between the two IFC revisions (empty if not compared)."""
        if self.bim_comparison is None:
            return {}
        return self.bim_comparison.quantity_changes_by_class()


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _merge_citations(*groups: Sequence[ProvenanceCitation]) -> list[ProvenanceCitation]:
    """Concatenate citation groups in order, dropping exact duplicates."""
    merged: list[ProvenanceCitation] = []
    for group in groups:
        for citation in group:
            if citation not in merged:
                merged.append(citation)
    return merged


def resolve_governing(
    requirements: Sequence[ExtractedRequirement],
) -> dict[str, PrecedenceResolution]:
    """Spec 1 ``resolve_precedence`` over all extracted rows of each parameter
    (spec and RFI / addendum rows together, contract J1)."""
    by_parameter: dict[str, list[SpecRequirement]] = defaultdict(list)
    for req in requirements:
        by_parameter[req.parameter].append(req.requirement)
    return {p: resolve_precedence(by_parameter[p]) for p in sorted(by_parameter)}


def untrusted_parameter_reasons(evidence: ComplianceEvidence) -> dict[str, str]:
    """Parameters whose governing requirement cannot be trusted, with reasons.

    - a Requirement Schedule row for the parameter failed extraction (the failed
      row may be the governing one);
    - a failed row's Parameter cell was unreadable, or a package document could
      not be parsed at all: any parameter may be affected.
    """
    parameters = {r.parameter for r in evidence.requirements} | set(
        evidence.failed_requirement_parameters
    )
    reasons: dict[str, str] = {}
    for f in evidence.extraction_failures:
        if f.stage == "requirements" and f.parameter is not None:
            reasons.setdefault(
                f.parameter,
                f"Requirement Schedule row {f.row_ref} ({f.doc_id}) failed extraction: {f.reason}",
            )
    global_reasons: list[str] = []
    if evidence.has_unattributed_requirement_failures:
        refs = sorted(
            f.row_ref or "?"
            for f in evidence.extraction_failures
            if f.stage == "requirements" and f.parameter is None
        )
        global_reasons.append(
            "Requirement Schedule row(s) with an unreadable Parameter cell failed extraction: "
            + ", ".join(refs)
        )
    unreadable = evidence.manifest.unreadable_documents
    if unreadable:
        global_reasons.append(
            "package document(s) could not be parsed: "
            + ", ".join(sorted(d.doc_id for d in unreadable))
        )
    if global_reasons:
        joined = "; ".join(global_reasons)
        for parameter in parameters:
            reasons[parameter] = (
                f"{reasons[parameter]}; {joined}" if parameter in reasons else joined
            )
    return reasons


def _governing_note(resolution: PrecedenceResolution) -> str:
    win = resolution.winning_requirement
    note = (
        f"governing clause {win.requirement_id} ({win.authority}, {win.citation.doc_id}) "
        f"for {resolution.parameter}"
    )
    if resolution.superseded_requirements:
        note += "; supersedes " + ", ".join(
            f"{s.requirement_id} ({s.authority}, {s.citation.doc_id})"
            for s in resolution.superseded_requirements
        )
    return note


def _claim_notes(record: ClaimRecord, extracted: ExtractedRequirement | None) -> list[str]:
    """Deterministic rationale fragments (text only; no number is recomputed)."""
    notes: list[str] = []
    if record.conversion_note is not None:
        original_unit = f" {record.original_unit}" if record.original_unit else ""
        notes.append(
            f"unit alignment: {record.conversion_note}; "
            f"original claim {record.original_value!r}{original_unit}"
        )
    if record.issue is not None:
        notes.append(f"evidence issue: {record.issue}")
    if extracted is not None and extracted.value_issue is not None:
        notes.append(f"requirement value issue: {extracted.value_issue}")
    return notes


def _compose_rationale(head: str, *notes: str) -> str:
    return "; ".join([head, *(n for n in notes if n)])


def _non_solver_result(
    requirement_id: str,
    requirement: SpecRequirement,
    claimed_value: str | float | bool | None,
    citations: list[ProvenanceCitation],
    rationale: str,
) -> ClauseAuditResult:
    """``MANUAL_CHECK`` without a solver call (never a guessed PASS / FAIL)."""
    return ClauseAuditResult(
        requirement_id=requirement_id,
        verdict=Verdict.MANUAL_CHECK,
        required_value=requirement.required_value,
        claimed_value=claimed_value,
        unit_normalized=False,
        citations=citations,
        rationale=rationale,
    )


def audit_claim(
    resolution: PrecedenceResolution,
    record: ClaimRecord,
    extracted: ExtractedRequirement | None,
    untrusted_reason: str | None,
) -> ClauseAuditResult:
    """One ``ClauseAuditResult`` for a claim against its governing requirement.

    Verdicts come only from Spec 1 ``evaluate_clause``, except ``MANUAL_CHECK``
    when the precedence is untrusted or the claim has a ``precheck_verdict``
    (the precheck can only lower a result to ``MANUAL_CHECK``, never raise it).
    """
    requirement = resolution.winning_requirement
    rid = record.claim.requirement_id
    governing = _governing_note(resolution)
    notes = _claim_notes(record, extracted)
    if untrusted_reason is not None or record.precheck_verdict is not None:
        reason = (
            f"precedence not trusted: {untrusted_reason}"
            if untrusted_reason is not None
            else f"evidence not usable for evaluation ({record.precheck_verdict})"
        )
        return _non_solver_result(
            rid,
            requirement,
            record.claim.claimed_value,
            _merge_citations([requirement.citation], record.evidence_citations),
            _compose_rationale(f"Manual check required, {reason}", governing, *notes),
        )

    solved = evaluate_clause(requirement, record.claim)
    return solved.model_copy(
        update={
            "requirement_id": rid,
            "citations": _merge_citations(solved.citations, record.evidence_citations),
            "rationale": _compose_rationale(solved.rationale, governing, *notes),
        }
    )


def _bim_revision_unavailable(failure: ExtractionFailure) -> bool:
    return failure.reason == NO_IFC_REVISION_REASON or failure.reason.startswith(
        IFC_LOAD_FAILED_REASON
    )


def _bim_unavailable_results(
    evidence: ComplianceEvidence,
    resolution: PrecedenceResolution,
    untrusted_reason: str | None,
) -> list[ClauseAuditResult]:
    """Results for a governing clause whose BIM subjects could not be read.

    Only when the latest IFC revision is absent or failed to load (the element
    list itself is unknown). The subject is then the revision (or the package),
    and ``evaluate_clause`` on a ``None`` claim gives ``ALERT``. A loaded
    revision with no element of the Applies-To class yields no checks (J1).
    """
    clause_id = resolution.winning_requirement.requirement_id
    results: list[ClauseAuditResult] = []
    for f in evidence.extraction_failures:
        if f.stage != "bim_claims" or f.clause_id != clause_id:
            continue
        if not _bim_revision_unavailable(f):
            continue  # "no <class> elements in revision ...": J1 gives zero checks
        subject = evidence.latest_revision_id or evidence.package_id
        citation = f.citations[0] if f.citations else resolution.winning_requirement.citation
        record = ClaimRecord(
            subject_type="ifc_element",
            subject_id=subject,
            clause_id=clause_id,
            parameter=resolution.parameter,
            claim=SubmittalClaim(
                requirement_id=claim_requirement_id(subject, clause_id),
                claimed_value=None,
                unit=None,
                citation=citation,
            ),
            original_value=None,
            original_unit=None,
            conversion_note=None,
            evidence_citations=f.citations,
            issue=f.reason,
        )
        results.append(audit_claim(resolution, record, None, untrusted_reason))
    return results


def _failed_row_required_text(evidence: ComplianceEvidence, failure: ExtractionFailure) -> str:
    """Raw Required Value cell text of a failed Requirement Schedule row ('' if unknown)."""
    if failure.doc_id is None:
        return ""
    for row in evidence.manifest.rows(failure.doc_id, TableKind.REQUIREMENT_SCHEDULE):
        if row.row_ref == failure.row_ref:
            return _norm(row.text(COL_REQUIRED_VALUE)) or ""
    return ""


def _orphan_requirement_failure_results(
    evidence: ComplianceEvidence, governed: Mapping[str, PrecedenceResolution]
) -> list[ClauseAuditResult]:
    """``MANUAL_CHECK`` for failed requirement rows of a parameter with no
    extracted requirement: their subjects cannot be enumerated, so the check is
    raised at package level (``"{package_id}::{clause_id or row_ref}"``) for
    human review instead of being dropped."""
    results: list[ClauseAuditResult] = []
    for f in evidence.extraction_failures:
        if f.stage != "requirements" or (f.parameter is not None and f.parameter in governed):
            continue
        key = claim_requirement_id(evidence.package_id, f.clause_id or f.row_ref or "?")
        citations = list(f.citations)
        if not citations:
            continue  # no provenance at all: nothing verifiable to report against
        results.append(
            ClauseAuditResult(
                requirement_id=key,
                verdict=Verdict.MANUAL_CHECK,
                required_value=_failed_row_required_text(evidence, f),
                claimed_value=None,
                unit_normalized=False,
                citations=citations,
                rationale=(
                    f"Manual check required, Requirement Schedule row {f.row_ref} "
                    f"({f.doc_id}) failed extraction: {f.reason}; "
                    f"parameter {f.parameter or '(unreadable)'} has no extracted requirement"
                ),
            )
        )
    return results


def _collapse_duplicate_keys(results: Sequence[ClauseAuditResult]) -> list[ClauseAuditResult]:
    """Sort by ``requirement_id``; a key produced more than once (e.g. two quotes
    with the same vendor_id) becomes one ``MANUAL_CHECK`` with all citations,
    since picking one of the conflicting results would be a guess."""
    by_key: dict[str, list[ClauseAuditResult]] = defaultdict(list)
    for r in results:
        by_key[r.requirement_id].append(r)
    collapsed: list[ClauseAuditResult] = []
    for key in sorted(by_key):
        group = by_key[key]
        if len(group) == 1:
            collapsed.append(group[0])
            continue
        first = group[0]
        collapsed.append(
            ClauseAuditResult(
                requirement_id=key,
                verdict=Verdict.MANUAL_CHECK,
                required_value=first.required_value,
                claimed_value=None,
                unit_normalized=False,
                citations=_merge_citations(*(r.citations for r in group)),
                rationale=(
                    f"Manual check required, {len(group)} conflicting results for the same "
                    "subject and clause: "
                    + " | ".join(f"{r.verdict}: {r.rationale}" for r in group)
                ),
            )
        )
    return collapsed


# ---------------------------------------------------------------------------
# Stage 3: fold the BIM revision diff into BIM-element results (text only)
# ---------------------------------------------------------------------------


def _diff_value_text(value: Any) -> str:
    return "<absent>" if value is None else str(value)


def _property_name(diff_key: str) -> str:
    """``"<Pset>.<property>"`` (Spec 1 diff key) -> ``"<property>"``."""
    return diff_key.partition(".")[2] or diff_key


def bim_delta_note(delta: BimDiffDelta, parameter: str) -> str:
    """Deterministic rationale text for one delta, e.g.
    ``"BIM rev hyperion_revA→hyperion_revB: PROPERTY_MODIFIED
    Pset_AegisElectricalRatings.sccr 65.0→100.0"``.

    Property changes of ``parameter`` are given with old and new values; other
    changed properties are listed by key only. Values are copied from the delta.
    """
    arrow = REVISION_ARROW
    parts: list[str] = []
    for change in delta.change_types:
        if change == BimChangeType.PROPERTY_MODIFIED:
            keys = list(delta.property_changes)
            own = [k for k in keys if _property_name(k) == parameter]
            others = [k for k in keys if k not in own]
            text = str(change)
            if own:
                text += " " + ", ".join(
                    f"{k} {_diff_value_text(delta.property_changes[k][0])}{arrow}"
                    f"{_diff_value_text(delta.property_changes[k][1])}"
                    for k in own
                )
            if others:
                text += " (other changed properties: " + ", ".join(others) + ")"
            parts.append(text)
        elif change == BimChangeType.QUANTITY_MODIFIED:
            parts.append(
                f"{change} "
                + ", ".join(
                    f"{k} {old}{arrow}{new}" for k, (old, new) in delta.quantity_changes.items()
                )
            )
        elif change == BimChangeType.TYPE_CHANGED:
            parts.append(f"{change} {delta.old_ifc_class}{arrow}{delta.new_ifc_class}")
        elif change == BimChangeType.CONTAINER_CHANGED:
            parts.append(f"{change} {delta.old_container}{arrow}{delta.new_container}")
        else:  # ADDED / DELETED
            parts.append(str(change))
    return f"BIM rev {delta.revision_from}{arrow}{delta.revision_to}: " + ", ".join(parts)


def previous_revision_citation(
    comparison: BimRevisionComparison, ifc_guid: str, parameter: str
) -> ProvenanceCitation | None:
    """``ifc_bim`` citation of the element in the previous revision (its old
    ``parameter`` value), or ``None`` if the element did not exist there."""
    snap = comparison.previous_snapshot(ifc_guid)
    if snap is None or comparison.previous_revision_id is None:
        return None
    try:
        found = element_parameter_value(snap, parameter)
    except AmbiguousElementParameterError:
        return ifc_element_citation(comparison.previous_revision_id, snap)
    if found is None:
        return ifc_element_citation(
            comparison.previous_revision_id, snap, missing_parameter=parameter
        )
    return ifc_element_citation(comparison.previous_revision_id, snap, parameter_value=found)


def fold_bim_deltas(
    results: Sequence[ClauseAuditResult],
    bim_claims: Sequence[ClaimRecord],
    comparison: BimRevisionComparison | None,
) -> list[ClauseAuditResult]:
    """Append BIM revision diff notes and previous-revision citations to the
    BIM-element results (``"{ifc_guid}::{clause_id}"``) whose GUID has a delta.

    Only ``rationale`` and ``citations`` change. When the diff failed, every
    BIM-element result gets a note saying so (no delta is assumed).
    """
    if comparison is None:
        return list(results)
    subjects = {
        c.claim.requirement_id: (c.subject_id, c.parameter)
        for c in bim_claims
        if c.subject_type == "ifc_element"
    }
    folded: list[ClauseAuditResult] = []
    for result in results:
        subject = subjects.get(result.requirement_id)
        if subject is None:
            folded.append(result)
            continue
        ifc_guid, parameter = subject
        if comparison.failure is not None:
            note = f"BIM revision diff unavailable: {comparison.failure.reason}"
            folded.append(
                result.model_copy(update={"rationale": _compose_rationale(result.rationale, note)})
            )
            continue
        delta = comparison.delta_for(ifc_guid)
        if delta is None:
            folded.append(result)
            continue
        extra = previous_revision_citation(comparison, ifc_guid, parameter)
        folded.append(
            result.model_copy(
                update={
                    "rationale": _compose_rationale(
                        result.rationale, bim_delta_note(delta, parameter)
                    ),
                    "citations": _merge_citations(
                        result.citations, [extra] if extra is not None else []
                    ),
                }
            )
        )
    return folded


def assemble_compliance_result(
    evidence: ComplianceEvidence,
    *,
    now: Callable[[], datetime] | None = None,
) -> ComplianceAgentResult:
    """Stages 2-3: precedence -> clause evaluation -> BIM diff folding ->
    ``ComplianceReport``."""
    governing = resolve_governing(evidence.requirements)
    untrusted = untrusted_parameter_reasons(evidence)
    extracted_by_clause = {r.clause_id: r for r in evidence.requirements}

    results: list[ClauseAuditResult] = []
    for parameter, resolution in governing.items():
        clause_id = resolution.winning_requirement.requirement_id
        reason = untrusted.get(parameter)
        extracted = extracted_by_clause.get(clause_id)
        for record in evidence.claims_for_clause(clause_id):
            results.append(audit_claim(resolution, record, extracted, reason))
        results.extend(_bim_unavailable_results(evidence, resolution, reason))
    results.extend(_orphan_requirement_failure_results(evidence, governing))

    comparison = evidence.bim_comparison
    report = ComplianceReport(
        report_id=f"{evidence.package_id}::compliance",
        package_id=evidence.package_id,
        results=fold_bim_deltas(_collapse_duplicate_keys(results), evidence.bim_claims, comparison),
        generated_at=(now or _utc_now)(),
    )
    bim_deltas = comparison.deltas if comparison is not None else ()
    logger.info(
        "%s: %d governing parameters, %d compliance results, %d untrusted parameters, "
        "%d BIM deltas",
        evidence.package_id,
        len(governing),
        len(results),
        len(untrusted),
        len(bim_deltas),
    )
    return ComplianceAgentResult(
        report=report,
        governing=MappingProxyType(governing),
        evidence=evidence,
        llm_calls=evidence.llm_calls,
        untrusted_parameters=MappingProxyType(untrusted),
        bim_deltas=bim_deltas,
        bim_comparison=comparison,
    )


async def run_compliance_audit(
    inp: ComplianceAgentInput, *, now: Callable[[], datetime] | None = None
) -> ComplianceAgentResult:
    """Compliance Agent entry point: stage 1 extraction, then stage 2 verdicts.

    The LLM (live backend) only transcribes curated rows in stage 1; precedence
    and every verdict come from the Spec 1 solvers.
    """
    evidence = await extract_compliance_evidence(inp)
    return assemble_compliance_result(evidence, now=now)
