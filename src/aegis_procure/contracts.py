"""Frozen shared contracts for AEGIS-PROCURE MCP.

Every contract inherits :class:`FrozenModel` (frozen, extra="forbid", strict).
"""

from __future__ import annotations

import math
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Verdict(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    ALERT = "ALERT"
    MANUAL_CHECK = "MANUAL_CHECK"
    NA = "NA"


class AegisMode(StrEnum):
    AIRGAPPED = "airgapped"
    CLOUD = "cloud"
    HYBRID_PARETO = "hybrid_pareto"


class FrozenModel(BaseModel):
    """Base for all shared contracts: immutable, no unknown fields, strict types."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class ProvenanceCitation(FrozenModel):
    """Source reference for an extracted or computed fact.

    Identifier rule: at least one of ``doc_id``, ``ifc_guid``, ``cwicr_id`` or
    ``oem_sku`` must be a non-blank string. ``doc_id`` is itself required and
    non-blank, so in practice this guarantees a usable identifier; the check is
    kept explicit so it stays valid if ``doc_id`` is ever relaxed.
    """

    source_type: Literal[
        "pdf_text",
        "pdf_table",
        "ifc_bim",
        "cwicr_db",
        "oem_catalog",
        "prequal_registry",
    ]
    doc_id: str
    page_no: int | None = None
    section: str | None = None
    row_idx: int | None = None
    bbox: tuple[float, float, float, float] | None = None
    ifc_guid: str | None = None
    cwicr_id: str | None = None
    oem_sku: str | None = None
    quote: str

    @field_validator("doc_id", "quote")
    @classmethod
    def _non_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("must be a non-empty string")
        return v

    @field_validator("page_no", "row_idx")
    @classmethod
    def _non_negative(cls, v: int | None) -> int | None:
        if v is not None and v < 0:
            raise ValueError("must be non-negative")
        return v

    @field_validator("bbox")
    @classmethod
    def _valid_bbox(
        cls, v: tuple[float, float, float, float] | None
    ) -> tuple[float, float, float, float] | None:
        if v is None:
            return v
        x0, y0, x1, y1 = v
        if not all(math.isfinite(c) for c in v):
            raise ValueError("bbox coordinates must be finite")
        if x0 > x1 or y0 > y1:
            raise ValueError("bbox must satisfy x0 <= x1 and y0 <= y1")
        return v

    @model_validator(mode="after")
    def _at_least_one_identifier(self) -> ProvenanceCitation:
        ids = (self.doc_id, self.ifc_guid, self.cwicr_id, self.oem_sku)
        if not any(i is not None and i.strip() for i in ids):
            raise ValueError(
                "at least one of doc_id, ifc_guid, cwicr_id, oem_sku must be populated"
            )
        return self


class TelemetryRecord(FrozenModel):
    mode: AegisMode
    airgap_enforced: bool
    models_used: list[str] = Field(default_factory=list)
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    latency_ms: float = Field(ge=0)
    cost_usd: float = Field(ge=0)


class ContextTuple(FrozenModel):
    instruction: str
    curated_context: dict[str, Any] = Field(default_factory=dict)
    allowed_tools: list[str] = Field(default_factory=list)
    model_tier: Literal["fast_extract", "deep_reason", "deterministic"]


# --- BIM and compliance contracts -------------------------------------------


def _require_utc_aware(v: datetime | None) -> datetime | None:
    """Reject naive datetimes; aware values must carry a UTC offset of zero."""
    if v is None:
        return v
    offset = v.utcoffset()
    if offset is None:
        raise ValueError("datetime must be timezone-aware (UTC)")
    if offset.total_seconds() != 0:
        raise ValueError("datetime must be in UTC")
    return v


class BimPropertyValue(FrozenModel):
    name: str
    value: str | float | int | bool | None
    unit: str | None = None


class BimElementSnapshot(FrozenModel):
    ifc_guid: str
    ifc_class: str
    name: str | None = None
    storey: str | None = None
    container: str | None = None
    room: str | None = None
    property_sets: dict[str, list[BimPropertyValue]] = Field(default_factory=dict)
    quantities: dict[str, float] = Field(default_factory=dict)
    revision_id: str


class BimChangeType(StrEnum):
    ADDED = "ADDED"
    DELETED = "DELETED"
    PROPERTY_MODIFIED = "PROPERTY_MODIFIED"
    QUANTITY_MODIFIED = "QUANTITY_MODIFIED"
    TYPE_CHANGED = "TYPE_CHANGED"
    CONTAINER_CHANGED = "CONTAINER_CHANGED"


class BimDiffDelta(FrozenModel):
    """Per-GUID diff. Property and quantity changes are kept in separate dicts
    so both can be reported independently for the same element."""

    ifc_guid: str
    change_types: list[BimChangeType]
    property_changes: dict[str, tuple[Any, Any]] = Field(default_factory=dict)
    quantity_changes: dict[str, tuple[float, float]] = Field(default_factory=dict)
    old_ifc_class: str | None = None
    new_ifc_class: str | None = None
    old_container: str | None = None
    new_container: str | None = None
    revision_from: str
    revision_to: str


class SpecRequirement(FrozenModel):
    requirement_id: str
    authority: Literal["RFI", "ADDENDUM", "BIM_REV_B", "BASE_SPEC"]
    parameter: str
    operator: Literal[">=", "<=", "==", "range", "flag", "enum_in"]
    required_value: str | float | bool | list[str]
    unit: str | None = None
    timestamp: datetime | None = None
    citation: ProvenanceCitation

    @field_validator("timestamp")
    @classmethod
    def _timestamp_utc(cls, v: datetime | None) -> datetime | None:
        return _require_utc_aware(v)


class SubmittalClaim(FrozenModel):
    requirement_id: str
    claimed_value: str | float | bool | None
    unit: str | None = None
    citation: ProvenanceCitation


class ClauseAuditResult(FrozenModel):
    requirement_id: str
    verdict: Verdict
    required_value: str | float | bool | list[str]
    claimed_value: str | float | bool | None
    unit_normalized: bool
    citations: list[ProvenanceCitation]
    rationale: str


class ComplianceReport(FrozenModel):
    report_id: str
    package_id: str
    results: list[ClauseAuditResult]
    generated_at: datetime

    @field_validator("generated_at")
    @classmethod
    def _generated_at_utc(cls, v: datetime) -> datetime:
        result = _require_utc_aware(v)
        assert result is not None
        return result


# --- Bid leveling and CNP contracts -----------------------------------------


class QuoteLineItem(FrozenModel):
    """One vendor quote line.

    ``raw_quantity``/``raw_unit`` are the permanent record of what the vendor
    literally quoted. Normalization writes only the separate
    ``normalized_quantity``/``normalized_unit`` pair; since the model is frozen,
    producing a normalized line requires a new instance and the raw pair is
    carried over unchanged.
    """

    vendor_id: str
    line_id: str
    description: str
    raw_quantity: float
    raw_unit: str
    normalized_quantity: float | None = None
    normalized_unit: str | None = None
    unit_price: float | None = None
    extended_amount: float | None = None
    price_status: Literal[
        "PRICED",
        "INCLUDED_ZERO",
        "BLANK_MISSING",
        "FOOTNOTE_EXCLUDED",
        "AMBIGUOUS_TBD",
    ]
    footnote_text: str | None = None
    cwicr_id: str | None = None
    citation: ProvenanceCitation


class PlugCostAdjustment(FrozenModel):
    line_id: str
    reason: Literal["FOOTNOTE_EXCLUDED", "BLANK_MISSING", "AMBIGUOUS_TBD"]
    plug_amount_usd: float
    cwicr_id: str | None = None
    citation: ProvenanceCitation


class CnpMessage(FrozenModel):
    round_no: int = Field(ge=1, le=2)
    message_type: Literal["cfp", "propose", "refine", "refuse", "accept"]
    vendor_id: str
    line_id: str
    payload: dict[str, Any] = Field(default_factory=dict)
    timestamp: datetime

    @field_validator("timestamp")
    @classmethod
    def _timestamp_utc(cls, v: datetime) -> datetime:
        result = _require_utc_aware(v)
        assert result is not None
        return result


class CnpClarificationTrace(FrozenModel):
    line_id: str
    vendor_id: str
    messages: list[CnpMessage] = Field(default_factory=list)
    terminated: bool
    termination_reason: Literal["ACCEPTED", "ROUND_LIMIT_REACHED", "VENDOR_REFUSED"]


class VendorLeveledBid(FrozenModel):
    vendor_id: str
    line_items: list[QuoteLineItem] = Field(default_factory=list)
    plug_adjustments: list[PlugCostAdjustment] = Field(default_factory=list)
    clarification_traces: list[CnpClarificationTrace] = Field(default_factory=list)
    base_quoted_total_usd: float
    plug_cost_total_usd: float
    revision_adjustment_total_usd: float
    true_landed_cost_usd: float


class BidLevelingReport(FrozenModel):
    report_id: str
    package_id: str
    vendor_bids: list[VendorLeveledBid] = Field(default_factory=list)
    generated_at: datetime

    @field_validator("generated_at")
    @classmethod
    def _generated_at_utc(cls, v: datetime) -> datetime:
        result = _require_utc_aware(v)
        assert result is not None
        return result


class BomScheduleNode(FrozenModel):
    node_id: str
    description: str
    depends_on: list[str] = Field(default_factory=list)
    is_critical_path: bool
    supplier_lead_time_weeks_p50: float = Field(ge=0)


class LeadTimeForecast(FrozenModel):
    node_id: str
    p50_weeks: float = Field(ge=0)
    p80_weeks: float = Field(ge=0)
    p95_weeks: float = Field(ge=0)
    slip_probability: float = Field(ge=0, le=1)
    # Intentionally unconstrained: negative means ahead-of-schedule. The solver
    # clamps with max(0, ...) when computing LD exposure.
    expected_slip_days_p80: float
    ld_exposure_usd: float = Field(ge=0)
    risk_drivers: list[str] = Field(default_factory=list)


class OemEquivalentMatch(FrozenModel):
    original_requirement_id: str
    candidate_oem_sku: str
    candidate_description: str
    match_confidence: float = Field(ge=0, le=1)
    citation: ProvenanceCitation


class ScheduleRiskReport(FrozenModel):
    report_id: str
    package_id: str
    nodes: list[BomScheduleNode] = Field(default_factory=list)
    forecasts: list[LeadTimeForecast] = Field(default_factory=list)
    equivalents: list[OemEquivalentMatch] = Field(default_factory=list)
    generated_at: datetime

    @field_validator("generated_at")
    @classmethod
    def _generated_at_utc(cls, v: datetime) -> datetime:
        result = _require_utc_aware(v)
        assert result is not None
        return result


class VendorPrequalScorecard(FrozenModel):
    vendor_id: str
    license_valid: bool | None
    osha_evidence_present: bool | None
    emr: float | None = Field(default=None, ge=0)
    bonding_capacity_usd: float | None = Field(default=None, ge=0)
    bid_value_usd: float
    historical_schedule_variance_days: float | None = None
    risk_triggers: list[str] = Field(default_factory=list)
    numeric_score: float
    citations: list[ProvenanceCitation] = Field(default_factory=list)
    verdict: Verdict


class PrequalificationReport(FrozenModel):
    report_id: str
    package_id: str
    scorecards: list[VendorPrequalScorecard] = Field(default_factory=list)
    generated_at: datetime

    @field_validator("generated_at")
    @classmethod
    def _generated_at_utc(cls, v: datetime) -> datetime:
        result = _require_utc_aware(v)
        assert result is not None
        return result


# --- Governance and pipeline contracts ---------------------------------------


class HcailGateDecision(FrozenModel):
    decision: Literal["RECOMMEND_AWARD", "HOLD_FOR_CLARIFICATION", "ESCALATE_MANUAL_CHECK"]
    rationale: str
    requires_human_approval: bool
    triggering_verdicts: list[Verdict] = Field(default_factory=list)
    decided_at: datetime

    @field_validator("decided_at")
    @classmethod
    def _decided_at_utc(cls, v: datetime) -> datetime:
        result = _require_utc_aware(v)
        assert result is not None
        return result


class AuditValidationReport(FrozenModel):
    report_id: str
    checks_performed: list[str] = Field(default_factory=list)
    inconsistencies_found: list[str] = Field(default_factory=list)
    is_valid: bool
    generated_at: datetime

    @field_validator("generated_at")
    @classmethod
    def _generated_at_utc(cls, v: datetime) -> datetime:
        result = _require_utc_aware(v)
        assert result is not None
        return result


class ProcurementPipelineResult(FrozenModel):
    pipeline_id: str
    package_id: str
    compliance_report: ComplianceReport
    bid_leveling_report: BidLevelingReport
    schedule_risk_report: ScheduleRiskReport
    prequalification_report: PrequalificationReport
    validation_report: AuditValidationReport
    gate_decision: HcailGateDecision
    provenance: list[ProvenanceCitation] = Field(default_factory=list)
    telemetry: list[TelemetryRecord] = Field(default_factory=list)
    completed_at: datetime

    @field_validator("completed_at")
    @classmethod
    def _completed_at_utc(cls, v: datetime) -> datetime:
        result = _require_utc_aware(v)
        assert result is not None
        return result


class ArcherBenchmarkMetrics(FrozenModel):
    union_accuracy: float = Field(ge=0, le=1)
    hallucination_rate: float = Field(ge=0, le=1)
    avg_latency_ms: float = Field(ge=0)
    avg_cost_usd: float = Field(ge=0)
