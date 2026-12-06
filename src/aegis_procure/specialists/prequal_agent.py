"""Vendor Prequalification Agent (MCP tool ``vet_vendor_prequalification``).

Task 14.1: registry loading, ``VendorEvidenceInput`` mapping and Spec 1
``score_vendor`` wiring. Task 14.2: conflicting-evidence surfacing
(``analyze_evidence_conflicts`` / ``surface_evidence_conflicts``).

Flow per package:

1. The package is discovered once (``package_evidence.discover_package``,
   Spec 1 ``parse_pdf`` under the air-gap guard) or an already discovered
   manifest is reused.
2. The vendors to score are the ``Vendor ID:`` values of the package's quote
   documents (contract section G), never a hardcoded list, vendor name or file
   name.
3. ``vendor_prequal_registry.json`` is loaded and each quote vendor is matched to
   exactly one registry record with that ``vendor_id`` **and** this
   ``package_id``. No record, a record of another package, or more than one
   record means the evidence is missing or ambiguous: the vendor is scored from
   an all-``None`` ``VendorEvidenceInput`` (Spec 1 then yields ``ALERT``) and the
   reason is kept in ``VendorPrequalRecord.issues``.
4. Extraction: one ``fast_extract`` ``ContextTuple`` per vendor whose curated
   context holds only that vendor's five evidence values and their source-ref
   quotes. ``call_structured`` returns a ``_EvidenceDraft``; the evidence check
   rejects any value that differs from the record. The values passed to the
   scorer always come from the record. If extraction fails (no valid draft), the
   five evidence fields are passed as ``None`` so ``score_vendor`` yields
   ``ALERT``: a failed cross-check is treated as unverified evidence, never
   guessed around or silently replaced by the record values.
5. ``bid_value_usd``: from ``PrequalAgentInput.bid_values_usd`` (the pipeline
   passes the bid leveling values) when it holds the vendor, else the amount of
   the quote's plain-text ``Quote Total: $X`` line (contract section C), cited
   to that line. If neither gives a value the vendor is **not scored** and has
   no scorecard in the report (see "Missing bid value" below).
6. ``VendorEvidenceInput`` -> Spec 1 ``score_vendor`` (weights, EMR bands and
   verdict rules are not reimplemented). ``numeric_score``, ``risk_triggers``
   and ``verdict`` are kept exactly as returned (Requirement 12.7).
7. Conflicting evidence (contract J9, Requirement 12.4): see below.

Conflicting evidence. ``analyze_evidence_conflicts`` reads the record's
``conflicting_evidence`` flag, ``evidence_status`` and ``conflict_detail``
entries (``field``, ``reported_value``, ``source``, ``section``, ``quote``) for
any vendor; nothing branches on a vendor or package. A field is conflicted when

- the record is flagged (``conflicting_evidence: true`` or ``evidence_status:
  "CONFLICTING"``) and ``conflict_detail`` has an entry for the field, or
- the record is not flagged but the field's entries (plus the record's own
  non-null value) disagree. This is recorded as an issue and still treated as
  a conflict.

A conflicted field is passed to ``score_vendor`` as ``None`` (preserved, not
resolved), so Spec 1 yields ``MISSING:<field>`` and ``ALERT``. If the registry
nevertheless stored a value for it (a silent resolution), that value is not
used and an issue is recorded. If a conflict is flagged or the conflict
structure is malformed but no conflicted field can be identified, every
evidence field is treated as unverified (all ``None``, so ``ALERT``) with the
trigger ``CONFLICTING_EVIDENCE:unidentified_field``.

``surface_evidence_conflicts`` then rebuilds the frozen scorecard with
``model_copy``: the Spec 1 triggers stay first and unchanged, one
``CONFLICTING_EVIDENCE:<field>`` per conflicted field follows (sorted by
field, deduplicated), and one ``prequal_registry`` citation per conflict
source (section and quote of the ``conflict_detail`` entry) is added after the
existing citations, so both sides stay visible. ``numeric_score`` and
``verdict`` are copied unchanged; this step never upgrades or downgrades a
verdict. The structured conflicts are also kept on
``VendorPrequalRecord.conflicts`` for the validator and H-CAIL gate.

Score, band and verdict stay separate (Requirement 12.7): ``numeric_score``
and the five-state ``verdict`` are on the scorecard; the Spec 1 EMR scoring band
(``classify_emr``: ``PASS_BAND`` / ``FLAG_BAND`` / ``FAIL_BAND`` / ``MISSING``)
is on ``VendorPrequalRecord.emr_band``.

Missing bid value: ``VendorPrequalScorecard.bid_value_usd`` is a required
float and Spec 1 computes the bonding sub-score from it, so any placeholder
(``0.0`` is "fully covered" to Spec 1, ``NaN`` is "no bonding") would be a
fabricated input that changes the score and the triggers. The agent therefore
builds no scorecard for such a vendor and records it in
``PrequalAgentResult.unscored_vendors`` with the issue ``MISSING:bid_value_usd``.
The orchestrator must treat an unscored vendor like ``ALERT`` (human review).
In the generated packages every quote prints a total, so this path only
triggers on a damaged or incomplete quote, which bid leveling also flags.

Pure deterministic Python apart from the adapter call: no HTTP client import,
no stdout output, no package- or vendor-specific branching.
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from aegis_procure.config import AegisSettings, ModelRouter, enforce_airgap_guard
from aegis_procure.contracts import (
    ContextTuple,
    PrequalificationReport,
    ProvenanceCitation,
    VendorPrequalScorecard,
)
from aegis_procure.solvers.prequal_scorer import (
    VendorEvidenceInput,
    classify_emr,
    score_vendor,
)
from aegis_procure.specialists.llm_adapter import (
    InferenceBackend,
    LlmCallResult,
    call_structured,
)
from aegis_procure.specialists.package_evidence import (
    PackageManifest,
    VendorQuoteDocument,
    discover_package,
)

logger = logging.getLogger(__name__)

PREQUAL_TOOL_NAME = "vet_vendor_prequalification"
REGISTRY_FILENAME = "vendor_prequal_registry.json"
REGISTRY_SOURCE_TYPE = "prequal_registry"

# Registry evidence fields (registry key names; contract J9 / registry field_semantics).
FIELD_LICENSE_VALID = "license_valid"  # nested: record["license"]["license_valid"]
FIELD_OSHA = "osha_evidence_present"
FIELD_EMR = "emr"
FIELD_BONDING = "bonding_limit_usd"  # -> VendorEvidenceInput.bonding_capacity_usd
FIELD_SCHEDULE_VARIANCE = "historical_schedule_variance_days"
EVIDENCE_FIELDS: tuple[str, ...] = (
    FIELD_LICENSE_VALID,
    FIELD_OSHA,
    FIELD_EMR,
    FIELD_BONDING,
    FIELD_SCHEDULE_VARIANCE,
)
_BOOL_FIELDS = frozenset({FIELD_LICENSE_VALID, FIELD_OSHA})
_NON_NEGATIVE_FIELDS = frozenset({FIELD_EMR, FIELD_BONDING})

ISSUE_MISSING_BID_VALUE = "MISSING:bid_value_usd"

CONFLICT_TRIGGER_PREFIX = "CONFLICTING_EVIDENCE:"
EVIDENCE_STATUS_CONFLICTING = "CONFLICTING"
# Trigger field used when a conflict exists but its field cannot be identified.
UNIDENTIFIED_CONFLICT_FIELD = "unidentified_field"

QUOTE_TOTAL_PREFIX = "Quote Total:"
_QUOTE_TOTAL_RE = re.compile(r"^Quote Total:\s*\$\s*(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?(?:\s+.*)?$")

EvidenceValue = bool | float | None
BidValueSource = Literal["bid_values_usd", "quote_total", "missing"]
ExtractionStatus = Literal["succeeded", "failed", "not_run"]
EmrBand = Literal["PASS_BAND", "FLAG_BAND", "FAIL_BAND", "MISSING"]


# ---------------------------------------------------------------------------
# Input / output records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PrequalAgentInput:
    """Input for the Prequal Agent.

    Give either ``package_dir`` (discovered here) or an already discovered
    ``manifest``. ``registry_path`` defaults to
    ``<package_dir>/../vendor_prequal_registry.json``. ``bid_values_usd`` maps
    ``vendor_id`` to the bid value from bid leveling; vendors absent from it fall
    back to their quote's ``Quote Total`` line. ``backend`` overrides
    ``AEGIS_LLM_BACKEND``; ``transport`` is an optional ``httpx`` async transport
    forwarded to the adapter for tests (typed ``Any`` because specialists may
    not import HTTP clients).
    """

    package_id: str
    settings: AegisSettings
    router: ModelRouter
    package_dir: Path | None = None
    manifest: PackageManifest | None = None
    registry_path: Path | None = None
    bid_values_usd: Mapping[str, float] | None = None
    backend: InferenceBackend | None = None
    transport: Any = None

    def __post_init__(self) -> None:
        if self.package_dir is None and self.manifest is None:
            raise ValueError("PrequalAgentInput needs package_dir or manifest")


@dataclass(frozen=True)
class RegistrySourceRef:
    """``source_refs[field]`` of a registry record."""

    field: str
    doc_id: str
    section: str | None
    quote: str


@dataclass(frozen=True)
class RegistryRecord:
    """One registry vendor record, typed field by field.

    ``evidence`` holds the five evidence values keyed by registry field name;
    ``None`` means the registry value is null (missing / unresolved) or was
    rejected while loading (the reason is in ``issues``). Conflict fields are
    kept as recorded; nothing here resolves a conflict. ``conflict_detail``
    keeps the registry entry order; a non-object entry is kept as an empty
    mapping so entry indices stay aligned. ``conflict_malformed`` is set when
    ``conflicting_evidence`` is not a boolean or ``conflict_detail`` is not a
    list (reasons in ``issues``).
    """

    vendor_id: str
    package_id: str | None
    evidence: Mapping[str, EvidenceValue]
    source_refs: Mapping[str, RegistrySourceRef]
    evidence_status: str | None
    conflicting_evidence: bool
    conflict_detail: tuple[Mapping[str, Any], ...]
    issues: tuple[str, ...]
    registry_doc_id: str
    conflict_malformed: bool = False

    def citations(self) -> tuple[ProvenanceCitation, ...]:
        """One ``prequal_registry`` citation per present source ref, in field order."""
        return tuple(
            ProvenanceCitation(
                source_type=REGISTRY_SOURCE_TYPE,
                doc_id=self.registry_doc_id,
                section=ref.section,
                quote=ref.quote,
            )
            for name in EVIDENCE_FIELDS
            if (ref := self.source_refs.get(name)) is not None
        )


@dataclass(frozen=True)
class PrequalRegistry:
    """Loaded registry. ``load_error`` is set (and ``records`` empty) when the
    file is missing or unreadable; every vendor is then unrecorded (``ALERT``)."""

    path: Path
    doc_id: str
    records: tuple[RegistryRecord, ...]
    skipped_records: tuple[str, ...]
    load_error: str | None = None

    def records_for_vendor(self, vendor_id: str) -> tuple[RegistryRecord, ...]:
        return tuple(r for r in self.records if r.vendor_id == vendor_id)


@dataclass(frozen=True)
class BidValue:
    """Where a vendor's ``bid_value_usd`` came from. ``citation`` is set for
    ``quote_total`` (the ``Quote Total`` line); ``bid_values_usd`` values are
    cited by the bid leveling report that produced them."""

    value: float | None
    source: BidValueSource
    citation: ProvenanceCitation | None = None
    issue: str | None = None


@dataclass(frozen=True)
class LabeledLlmCall:
    """One adapter call with the context it was given (for telemetry/audit)."""

    label: str
    context: ContextTuple
    result: LlmCallResult


@dataclass(frozen=True)
class EvidenceConflict:
    """One unresolved evidence conflict, surfaced for the validator / H-CAIL.

    ``reported_values``, ``sources`` and ``sections`` are aligned, one per
    well-formed ``conflict_detail`` entry for ``field`` in registry order
    (``None`` where the entry gave no usable value / source / section).
    ``citations`` holds one ``prequal_registry`` citation per entry with a
    usable quote. ``registry_value`` is the record's own value for the field
    (``None`` when preserved as unresolved; anything else was not used).
    ``flagged_by_registry`` is false when the agent found the disagreement in an
    unflagged record. For ``field == UNIDENTIFIED_CONFLICT_FIELD`` the
    tuples are empty.
    """

    field: str
    reported_values: tuple[EvidenceValue, ...]
    sources: tuple[str | None, ...]
    sections: tuple[str | None, ...]
    citations: tuple[ProvenanceCitation, ...]
    registry_value: EvidenceValue
    flagged_by_registry: bool

    @property
    def risk_trigger(self) -> str:
        return f"{CONFLICT_TRIGGER_PREFIX}{self.field}"


@dataclass(frozen=True)
class ConflictAnalysis:
    """Conflicts of one registry record (sorted by field) and the issues found."""

    conflicts: tuple[EvidenceConflict, ...]
    issues: tuple[str, ...]

    @property
    def fields(self) -> tuple[str, ...]:
        return tuple(c.field for c in self.conflicts)

    @property
    def unidentified(self) -> bool:
        return UNIDENTIFIED_CONFLICT_FIELD in self.fields

    def scoring_evidence(self, evidence: Mapping[str, EvidenceValue]) -> dict[str, EvidenceValue]:
        """``evidence`` with every conflicted field set to ``None`` (all fields
        when the conflicted field is unidentified)."""
        if self.unidentified:
            return dict.fromkeys(EVIDENCE_FIELDS)
        conflicted = set(self.fields)
        return {
            name: None if name in conflicted else evidence.get(name) for name in EVIDENCE_FIELDS
        }


@dataclass(frozen=True)
class VendorPrequalRecord:
    """Per-vendor audit trail. ``scorecard`` is ``None`` only for an unscored
    vendor (no obtainable bid value). ``conflicts`` lists the unresolved
    evidence conflicts (also surfaced as scorecard triggers / citations).
    ``emr_band`` is the Spec 1 ``classify_emr`` scoring band of the EMR passed to
    the scorer; it is distinct from ``numeric_score`` and the five-state
    ``verdict`` (``None`` for an unscored vendor)."""

    vendor_id: str
    quote_doc_id: str
    registry_record: RegistryRecord | None
    bid_value: BidValue
    extraction: ExtractionStatus
    evidence_input: VendorEvidenceInput | None
    scorecard: VendorPrequalScorecard | None
    issues: tuple[str, ...]
    conflicts: tuple[EvidenceConflict, ...] = ()
    emr_band: EmrBand | None = None


@dataclass(frozen=True)
class PrequalAgentResult:
    report: PrequalificationReport
    vendors: tuple[VendorPrequalRecord, ...]
    llm_calls: tuple[LabeledLlmCall, ...]
    registry: PrequalRegistry
    registry_only_vendor_ids: tuple[str, ...]

    @property
    def unscored_vendors(self) -> tuple[VendorPrequalRecord, ...]:
        """Vendors with no scorecard; the orchestrator must treat them as ``ALERT``."""
        return tuple(v for v in self.vendors if v.scorecard is None)


# ---------------------------------------------------------------------------
# Registry loading
# ---------------------------------------------------------------------------


def _type_evidence_value(name: str, raw: Any) -> tuple[EvidenceValue, str | None]:
    """Type one registry evidence value; a wrongly typed value becomes ``None``
    with an issue (never coerced or defaulted)."""
    if raw is None:
        return None, None
    if name in _BOOL_FIELDS:
        if isinstance(raw, bool):
            return raw, None
        return None, f"{name}: expected true, false or null, got {type(raw).__name__}"
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None, f"{name}: expected a number or null, got {type(raw).__name__}"
    value = float(raw)
    if not math.isfinite(value):
        return None, f"{name}: value is not finite"
    if name in _NON_NEGATIVE_FIELDS and value < 0:
        return None, f"{name}: negative value rejected"
    return value, None


def _parse_source_refs(
    raw: Any, registry_doc_id: str, issues: list[str]
) -> dict[str, RegistrySourceRef]:
    refs: dict[str, RegistrySourceRef] = {}
    if raw is None:
        return refs
    if not isinstance(raw, Mapping):
        issues.append("source_refs is not an object")
        return refs
    for name in EVIDENCE_FIELDS:
        entry = raw.get(name)
        if entry is None:
            continue
        if not isinstance(entry, Mapping):
            issues.append(f"source_refs.{name} is not an object")
            continue
        doc_id, quote, section = entry.get("doc_id"), entry.get("quote"), entry.get("section")
        if doc_id != registry_doc_id:
            issues.append(f"source_refs.{name}.doc_id is not {registry_doc_id!r}; citation dropped")
            continue
        if not isinstance(quote, str) or not quote.strip():
            issues.append(f"source_refs.{name}.quote is blank; citation dropped")
            continue
        refs[name] = RegistrySourceRef(
            field=name,
            doc_id=doc_id,
            section=section.strip() if isinstance(section, str) and section.strip() else None,
            quote=quote,
        )
    return refs


def _parse_record(raw: Mapping[str, Any], registry_doc_id: str) -> RegistryRecord:
    issues: list[str] = []
    license_info = raw.get("license")
    if license_info is None:
        license_raw = None
    elif isinstance(license_info, Mapping):
        license_raw = license_info.get(FIELD_LICENSE_VALID)
    else:
        issues.append("license is not an object")
        license_raw = None
    raw_values = {
        FIELD_LICENSE_VALID: license_raw,
        FIELD_OSHA: raw.get(FIELD_OSHA),
        FIELD_EMR: raw.get(FIELD_EMR),
        FIELD_BONDING: raw.get(FIELD_BONDING),
        FIELD_SCHEDULE_VARIANCE: raw.get(FIELD_SCHEDULE_VARIANCE),
    }
    evidence: dict[str, EvidenceValue] = {}
    for name in EVIDENCE_FIELDS:
        value, issue = _type_evidence_value(name, raw_values[name])
        evidence[name] = value
        if issue is not None:
            issues.append(issue)

    conflict_malformed = False
    conflicting_raw = raw.get("conflicting_evidence")
    if conflicting_raw is not None and not isinstance(conflicting_raw, bool):
        issues.append("conflicting_evidence is not a boolean")
        conflict_malformed = True
    detail_raw = raw.get("conflict_detail")
    if detail_raw is not None and not isinstance(detail_raw, list):
        issues.append("conflict_detail is not a list")
        conflict_malformed = True
    detail = tuple(
        MappingProxyType(dict(d) if isinstance(d, Mapping) else {})
        for d in (detail_raw if isinstance(detail_raw, list) else [])
    )
    package_id = raw.get("package_id")
    status = raw.get("evidence_status")
    return RegistryRecord(
        vendor_id=str(raw["vendor_id"]),
        package_id=package_id if isinstance(package_id, str) else None,
        evidence=MappingProxyType(evidence),
        source_refs=MappingProxyType(
            _parse_source_refs(raw.get("source_refs"), registry_doc_id, issues)
        ),
        evidence_status=status if isinstance(status, str) else None,
        conflicting_evidence=conflicting_raw is True,
        conflict_detail=detail,
        issues=tuple(issues),
        registry_doc_id=registry_doc_id,
        conflict_malformed=conflict_malformed,
    )


def load_prequal_registry(path: Path) -> PrequalRegistry:
    """Load and type ``vendor_prequal_registry.json``.

    The citation ``doc_id`` is the file stem (contract J11). Records without a
    non-blank string ``vendor_id`` are skipped (listed in ``skipped_records``).
    A missing or unparseable file gives ``load_error`` instead of raising, so the
    package still gets ``ALERT`` scorecards rather than no report.
    """
    path = Path(path)
    doc_id = path.stem
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("prequal registry %s could not be read: %s", path, exc)
        return PrequalRegistry(path, doc_id, (), (), load_error=f"registry unreadable: {exc}")
    vendors = data.get("vendors") if isinstance(data, Mapping) else None
    if not isinstance(vendors, list):
        logger.warning("prequal registry %s has no 'vendors' list", path)
        return PrequalRegistry(path, doc_id, (), (), load_error="registry has no 'vendors' list")
    declared = data.get("doc_id")
    if declared is not None and declared != doc_id:
        logger.warning(
            "registry doc_id %r differs from file stem %r; file stem used", declared, doc_id
        )

    records: list[RegistryRecord] = []
    skipped: list[str] = []
    for i, raw in enumerate(vendors):
        vendor_id = raw.get("vendor_id") if isinstance(raw, Mapping) else None
        if not isinstance(vendor_id, str) or not vendor_id.strip():
            skipped.append(f"vendors[{i}]: no vendor_id")
            continue
        records.append(_parse_record(raw, doc_id))
    for note in skipped:
        logger.warning("prequal registry %s: %s; record skipped", path, note)
    return PrequalRegistry(path, doc_id, tuple(records), tuple(skipped))


def select_registry_record(
    registry: PrequalRegistry, vendor_id: str, package_id: str
) -> tuple[RegistryRecord | None, str | None]:
    """The single record for ``(vendor_id, package_id)``, or ``(None, reason)``.

    A record of another package or more than one matching record is never used
    (no guessing which record applies).
    """
    if registry.load_error is not None:
        return None, registry.load_error
    candidates = registry.records_for_vendor(vendor_id)
    matching = [r for r in candidates if r.package_id == package_id]
    if len(matching) == 1:
        return matching[0], None
    if len(matching) > 1:
        return None, f"{len(matching)} registry records for {vendor_id} in {package_id}"
    if candidates:
        others = sorted({str(r.package_id) for r in candidates})
        return None, f"registry records for {vendor_id} belong to other package(s) {others}"
    return None, f"no registry record for {vendor_id}"


# ---------------------------------------------------------------------------
# Bid value
# ---------------------------------------------------------------------------


def parse_quote_total(
    manifest: PackageManifest, quote: VendorQuoteDocument
) -> tuple[float | None, ProvenanceCitation | None, str | None]:
    """Amount of the quote's ``Quote Total: $X`` plain-text line (contract C).

    Returns ``(amount, citation, issue)``. The citation is the Spec 1 page
    citation narrowed to that line (page bbox dropped). No line, an
    unparseable line, or lines with different amounts -> ``(None, None, issue)``.
    """
    amounts: set[float] = set()
    first: ProvenanceCitation | None = None
    for cit in manifest.citations(quote.doc_id):
        if cit.source_type != "pdf_text":
            continue
        for raw in cit.quote.splitlines():
            line = raw.strip()
            if not line.startswith(QUOTE_TOTAL_PREFIX):
                continue
            m = _QUOTE_TOTAL_RE.match(line)
            if m is None:
                return None, None, f"{quote.doc_id}: unparseable Quote Total line"
            amounts.add(float(m.group(1).replace(",", "") + (m.group(2) or "")))
            if first is None:
                first = cit.model_copy(update={"quote": line, "bbox": None})
    if not amounts:
        return None, None, f"{quote.doc_id}: no Quote Total line"
    if len(amounts) > 1:
        return None, None, f"{quote.doc_id}: Quote Total lines disagree"
    return amounts.pop(), first, None


def resolve_bid_value(
    manifest: PackageManifest,
    quote: VendorQuoteDocument,
    bid_values_usd: Mapping[str, float] | None,
) -> BidValue:
    if bid_values_usd is not None and quote.vendor_id in bid_values_usd:
        raw = bid_values_usd[quote.vendor_id]
        if (
            isinstance(raw, (int, float))
            and not isinstance(raw, bool)
            and math.isfinite(raw)
            and raw >= 0
        ):
            return BidValue(float(raw), "bid_values_usd")
        logger.warning("%s: supplied bid value rejected; using Quote Total", quote.vendor_id)
    amount, citation, issue = parse_quote_total(manifest, quote)
    if amount is None:
        return BidValue(None, "missing", issue=issue)
    return BidValue(amount, "quote_total", citation=citation)


# ---------------------------------------------------------------------------
# Extraction (curated context, draft model, fixture, evidence check)
# ---------------------------------------------------------------------------


class _EvidenceDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    vendor_id: str
    license_valid: bool | None
    osha_evidence_present: bool | None
    emr: float | None
    bonding_limit_usd: float | None
    historical_schedule_variance_days: float | None


EVIDENCE_INSTRUCTION = (
    "Transcribe the vendor prequalification evidence in curated_context.evidence into the "
    "response. Copy vendor_id and each field value exactly (license_valid, "
    "osha_evidence_present, emr, bonding_limit_usd, historical_schedule_variance_days); "
    "curated_context.source_refs gives the registry quote for each field. Use null where the "
    "evidence value is null. Do not compute, score, convert, resolve conflicts, or add values."
)


def build_evidence_context(record: RegistryRecord) -> ContextTuple:
    """Curated context: only this vendor's five evidence values and source quotes."""
    return ContextTuple(
        instruction=EVIDENCE_INSTRUCTION,
        curated_context={
            "task": "prequal_evidence_transcription",
            "vendor_id": record.vendor_id,
            "registry_doc_id": record.registry_doc_id,
            "fields": list(EVIDENCE_FIELDS),
            "evidence": {name: record.evidence[name] for name in EVIDENCE_FIELDS},
            "source_refs": {
                name: {"section": ref.section, "quote": ref.quote}
                for name, ref in record.source_refs.items()
            },
        },
        allowed_tools=[],
        model_tier="fast_extract",
    )


def evidence_draft_fixture(context: ContextTuple) -> dict[str, Any]:
    """Transcribe the curated evidence values (deterministic_test backend)."""
    evidence = context.curated_context.get("evidence", {})
    draft: dict[str, Any] = {"vendor_id": context.curated_context.get("vendor_id")}
    draft.update(
        {
            name: evidence.get(name) if isinstance(evidence, Mapping) else None
            for name in EVIDENCE_FIELDS
        }
    )
    return draft


def _same_value(drafted: EvidenceValue, recorded: EvidenceValue) -> bool:
    if drafted is None or recorded is None:
        return drafted is None and recorded is None
    if isinstance(recorded, bool) or isinstance(drafted, bool):
        return type(drafted) is type(recorded) and drafted == recorded
    return float(drafted) == float(recorded)


def _evidence_check(record: RegistryRecord) -> Callable[[_EvidenceDraft], list[str]]:
    def check(parsed: _EvidenceDraft) -> list[str]:
        problems: list[str] = []
        if parsed.vendor_id != record.vendor_id:
            problems.append("vendor_id does not match the curated record")
        for name in EVIDENCE_FIELDS:
            if not _same_value(getattr(parsed, name), record.evidence[name]):
                problems.append(f"{name} differs from the registry record")
        return problems

    return check


# ---------------------------------------------------------------------------
# Mapping and scoring
# ---------------------------------------------------------------------------


def map_vendor_evidence(
    vendor_id: str,
    evidence: Mapping[str, EvidenceValue] | None,
    bid_value_usd: float,
    citations: Sequence[ProvenanceCitation],
) -> VendorEvidenceInput:
    """Direct field mapping onto Spec 1 ``VendorEvidenceInput``; ``None``
    evidence (no record / failed extraction) maps every field to ``None``."""
    values: Mapping[str, EvidenceValue] = evidence or {}

    def get(name: str) -> EvidenceValue:
        return values.get(name)

    license_valid, osha = get(FIELD_LICENSE_VALID), get(FIELD_OSHA)
    emr, bonding, variance = get(FIELD_EMR), get(FIELD_BONDING), get(FIELD_SCHEDULE_VARIANCE)
    return VendorEvidenceInput(
        vendor_id=vendor_id,
        license_valid=license_valid if isinstance(license_valid, bool) else None,
        osha_evidence_present=osha if isinstance(osha, bool) else None,
        emr=None if emr is None or isinstance(emr, bool) else float(emr),
        bonding_capacity_usd=None
        if bonding is None or isinstance(bonding, bool)
        else float(bonding),
        bid_value_usd=bid_value_usd,
        historical_schedule_variance_days=(
            None if variance is None or isinstance(variance, bool) else float(variance)
        ),
        citations=list(citations),
    )


@dataclass(frozen=True)
class _ConflictEntry:
    value: EvidenceValue
    source: str | None
    section: str | None
    citation: ProvenanceCitation | None


def _value_key(value: EvidenceValue) -> tuple[str, EvidenceValue]:
    """Equality key that keeps ``True`` and ``1.0`` (and ``None``) distinct."""
    return type(value).__name__, value


def _optional_text(raw: Any) -> str | None:
    return raw.strip() if isinstance(raw, str) and raw.strip() else None


def _parse_conflict_entry(
    record: RegistryRecord, index: int, entry: Mapping[str, Any], issues: list[str]
) -> tuple[str, _ConflictEntry] | None:
    """Type one ``conflict_detail`` entry; ``None`` when its field is unusable."""
    where = f"conflict_detail[{index}]"
    if not entry:
        issues.append(f"{where}: empty or non-object entry")
        return None
    field = entry.get("field")
    if not isinstance(field, str) or field not in EVIDENCE_FIELDS:
        issues.append(f"{where}: field {field!r} is not a registry evidence field")
        return None
    if "reported_value" in entry:
        value, problem = _type_evidence_value(field, entry["reported_value"])
        if problem is not None:
            issues.append(f"{where}.{problem}")
    else:
        value = None
        issues.append(f"{where}: no reported_value")

    section = _optional_text(entry.get("section"))
    quote = entry.get("quote")
    doc_id = entry.get("doc_id", record.registry_doc_id)
    citation: ProvenanceCitation | None = None
    if doc_id != record.registry_doc_id:
        issues.append(f"{where}.doc_id is not {record.registry_doc_id!r}; citation dropped")
    elif not isinstance(quote, str) or not quote.strip():
        issues.append(f"{where}.quote is blank; citation dropped")
    else:
        citation = ProvenanceCitation(
            source_type=REGISTRY_SOURCE_TYPE,
            doc_id=record.registry_doc_id,
            section=section,
            quote=quote,
        )
    return field, _ConflictEntry(value, _optional_text(entry.get("source")), section, citation)


def analyze_evidence_conflicts(record: RegistryRecord) -> ConflictAnalysis:
    """Identify the record's unresolved evidence conflicts (never resolves one).

    Generic over vendors: driven only by ``conflicting_evidence``,
    ``evidence_status`` and ``conflict_detail``. Rules are in the module
    docstring ("Conflicting evidence").
    """
    issues: list[str] = []
    flag = record.conflicting_evidence
    status_conflicting = record.evidence_status == EVIDENCE_STATUS_CONFLICTING
    if status_conflicting and not flag:
        issues.append(
            f"evidence_status is {EVIDENCE_STATUS_CONFLICTING} but conflicting_evidence is "
            "not true; treated as conflicting"
        )
    elif flag and not status_conflicting:
        issues.append(
            f"conflicting_evidence is true but evidence_status is {record.evidence_status!r}"
        )
    flagged = flag or status_conflicting

    malformed = record.conflict_malformed
    groups: dict[str, list[_ConflictEntry]] = {}
    for index, entry in enumerate(record.conflict_detail):
        parsed = _parse_conflict_entry(record, index, entry, issues)
        if parsed is None:
            malformed = True
            continue
        groups.setdefault(parsed[0], []).append(parsed[1])

    conflicts: list[EvidenceConflict] = []
    for field in sorted(groups):
        entries = groups[field]
        registry_value = record.evidence[field]
        keys = {_value_key(e.value) for e in entries}
        if flagged:
            if len(keys) < 2:
                issues.append(
                    f"{field}: conflict_detail does not hold disagreeing values although the "
                    "record is flagged conflicting; conflict kept unresolved"
                )
        else:
            if registry_value is not None:
                keys.add(_value_key(registry_value))
            if len(keys) < 2:
                issues.append(
                    f"{field}: conflict_detail entries agree with each other and the record and "
                    "conflicting_evidence is false; not treated as a conflict"
                )
                continue
            issues.append(
                f"{field}: conflict_detail entries disagree but conflicting_evidence is false; "
                "treated as a conflict"
            )
        if registry_value is not None:
            issues.append(
                f"{field}: registry value {registry_value!r} recorded despite the conflict; "
                "value not used (conflict not silently resolved)"
            )
        conflicts.append(
            EvidenceConflict(
                field=field,
                reported_values=tuple(e.value for e in entries),
                sources=tuple(e.source for e in entries),
                sections=tuple(e.section for e in entries),
                citations=tuple(e.citation for e in entries if e.citation is not None),
                registry_value=registry_value,
                flagged_by_registry=flagged,
            )
        )

    if not conflicts and (flagged or malformed):
        issues.append(
            "conflicting or malformed conflict evidence without an identifiable field; all "
            "registry evidence treated as unverified"
        )
        conflicts.append(
            EvidenceConflict(
                field=UNIDENTIFIED_CONFLICT_FIELD,
                reported_values=(),
                sources=(),
                sections=(),
                citations=(),
                registry_value=None,
                flagged_by_registry=flagged,
            )
        )
    return ConflictAnalysis(tuple(conflicts), tuple(issues))


def surface_evidence_conflicts(
    record: RegistryRecord | None,
    scorecard: VendorPrequalScorecard,
    analysis: ConflictAnalysis | None = None,
) -> VendorPrequalScorecard:
    """Surface the record's conflicts on a rebuilt (frozen) scorecard.

    Appends ``CONFLICTING_EVIDENCE:<field>`` (sorted by field, deduplicated)
    after the Spec 1 triggers and one ``prequal_registry`` citation per conflict
    source after the existing citations. ``numeric_score``, ``verdict`` and the
    Spec 1 triggers are copied unchanged. Returns ``scorecard`` itself when
    there is no record or no conflict. ``analysis`` defaults to
    ``analyze_evidence_conflicts(record)``.
    """
    if record is None:
        return scorecard
    if scorecard.vendor_id != record.vendor_id:
        raise ValueError(
            f"scorecard vendor {scorecard.vendor_id!r} is not record vendor {record.vendor_id!r}"
        )
    if analysis is None:
        analysis = analyze_evidence_conflicts(record)
    if not analysis.conflicts:
        return scorecard

    triggers = list(scorecard.risk_triggers)
    for conflict in analysis.conflicts:
        if conflict.risk_trigger not in triggers:
            triggers.append(conflict.risk_trigger)
    citations = list(scorecard.citations)
    for conflict in analysis.conflicts:
        for citation in conflict.citations:
            if citation not in citations:
                citations.append(citation)
    return scorecard.model_copy(update={"risk_triggers": triggers, "citations": citations})


def _resolve_manifest(inp: PrequalAgentInput) -> PackageManifest:
    if inp.manifest is not None:
        return inp.manifest
    assert inp.package_dir is not None
    with enforce_airgap_guard(inp.settings):
        return discover_package(
            inp.package_dir,
            airgap_strict=inp.settings.aegis_airgap_strict,
            package_id=inp.package_id,
        )


def _registry_path(inp: PrequalAgentInput, manifest: PackageManifest) -> Path:
    if inp.registry_path is not None:
        return Path(inp.registry_path)
    return Path(manifest.package_dir).parent / REGISTRY_FILENAME


def _now(now: datetime | Callable[[], datetime] | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    return now() if callable(now) else now


async def _score_quote_vendor(
    inp: PrequalAgentInput,
    manifest: PackageManifest,
    registry: PrequalRegistry,
    quote: VendorQuoteDocument,
    llm_calls: list[LabeledLlmCall],
) -> VendorPrequalRecord:
    vendor_id = quote.vendor_id
    issues: list[str] = []
    record, missing_reason = select_registry_record(registry, vendor_id, inp.package_id)
    if missing_reason is not None:
        issues.append(missing_reason)

    bid = resolve_bid_value(manifest, quote, inp.bid_values_usd)
    if bid.issue is not None:
        issues.append(bid.issue)
    bid_citations = (bid.citation,) if bid.citation is not None else ()

    extraction: ExtractionStatus = "not_run"
    evidence: Mapping[str, EvidenceValue] | None = None
    analysis: ConflictAnalysis | None = None
    if record is None:
        # Real source showing the vendor exists; the registry evidence is absent.
        citations: tuple[ProvenanceCitation, ...] = (quote.header_citation, *bid_citations)
    else:
        issues.extend(record.issues)
        analysis = analyze_evidence_conflicts(record)
        issues.extend(analysis.issues)
        if analysis.conflicts:
            logger.info("%s: unresolved evidence conflicts %s", vendor_id, analysis.fields)
        citations = (*record.citations(), *bid_citations)
        context = build_evidence_context(record)
        result = await call_structured(
            inp.settings,
            inp.router,
            context,
            _EvidenceDraft,
            evidence_draft_fixture,
            evidence_check=_evidence_check(record),
            backend=inp.backend,
            transport=inp.transport,
        )
        llm_calls.append(LabeledLlmCall(f"prequal_evidence:{vendor_id}", context, result))
        if isinstance(result.parsed, _EvidenceDraft):
            extraction = "succeeded"
            # Values always from the record; conflicted fields stay None (unresolved).
            evidence = analysis.scoring_evidence(record.evidence)
        else:
            extraction = "failed"
            issues.append(
                "evidence extraction produced no valid result; evidence treated as missing"
                + (f": {'; '.join(result.validation_errors)}" if result.validation_errors else "")
            )

    conflicts = analysis.conflicts if analysis is not None else ()
    if bid.value is None:
        issues.append(ISSUE_MISSING_BID_VALUE)
        logger.warning("%s: no bid value obtainable; vendor not scored", vendor_id)
        return VendorPrequalRecord(
            vendor_id=vendor_id,
            quote_doc_id=quote.doc_id,
            registry_record=record,
            bid_value=bid,
            extraction=extraction,
            evidence_input=None,
            scorecard=None,
            issues=tuple(issues),
            conflicts=conflicts,
        )

    evidence_input = map_vendor_evidence(vendor_id, evidence, bid.value, citations)
    scorecard = surface_evidence_conflicts(record, score_vendor(evidence_input), analysis)
    return VendorPrequalRecord(
        vendor_id=vendor_id,
        quote_doc_id=quote.doc_id,
        registry_record=record,
        bid_value=bid,
        extraction=extraction,
        evidence_input=evidence_input,
        scorecard=scorecard,
        issues=tuple(issues),
        conflicts=conflicts,
        emr_band=classify_emr(evidence_input.emr),
    )


async def run_prequalification(
    inp: PrequalAgentInput, *, now: datetime | Callable[[], datetime] | None = None
) -> PrequalAgentResult:
    """Score every quote vendor of the package with Spec 1 ``score_vendor``.

    ``now`` (a UTC datetime or a zero-argument callable) sets
    ``PrequalificationReport.generated_at``; default ``datetime.now(UTC)``.
    Scorecards are sorted by ``vendor_id``.
    """
    manifest = _resolve_manifest(inp)
    registry = load_prequal_registry(_registry_path(inp, manifest))

    quotes: dict[str, VendorQuoteDocument] = {}
    for quote in manifest.vendor_quotes:
        quotes.setdefault(quote.vendor_id, quote)  # duplicates are logged by discovery

    llm_calls: list[LabeledLlmCall] = []
    vendors = [
        await _score_quote_vendor(inp, manifest, registry, quotes[vid], llm_calls)
        for vid in sorted(quotes)
    ]

    registry_only = tuple(
        sorted(
            {r.vendor_id for r in registry.records if r.package_id == inp.package_id} - set(quotes)
        )
    )
    if registry_only:
        logger.info(
            "%s: registry vendors without a quote (not scored): %s", inp.package_id, registry_only
        )

    scorecards = [v.scorecard for v in vendors if v.scorecard is not None]
    report = PrequalificationReport(
        report_id=f"{inp.package_id}::prequalification",
        package_id=inp.package_id,
        scorecards=sorted(scorecards, key=lambda s: s.vendor_id),
        generated_at=_now(now),
    )
    logger.info(
        "%s: %d scorecards, %d unscored vendors",
        inp.package_id,
        len(scorecards),
        len(vendors) - len(scorecards),
    )
    return PrequalAgentResult(
        report=report,
        vendors=tuple(vendors),
        llm_calls=tuple(llm_calls),
        registry=registry,
        registry_only_vendor_ids=registry_only,
    )
