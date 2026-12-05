"""Deterministic vendor prequalification scorer (no LLM, no I/O).

``numeric_score`` and ``verdict`` are computed independently: the score is a
re-normalized weighted average over available evidence, while the verdict is
derived from explicit rules (missing evidence -> ALERT, etc.).
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from aegis_procure.contracts import (
    FrozenModel,
    ProvenanceCitation,
    VendorPrequalScorecard,
    Verdict,
)

_WEIGHTS: dict[str, float] = {
    "license": 0.20,
    "osha": 0.15,
    "emr": 0.25,
    "bonding": 0.15,
    "schedule_variance": 0.25,
}

# Placeholder Spec 1 normalization for schedule variance (days). Spec 2 may
# replace this with a calibrated model.
_SCHEDULE_VARIANCE_NORMALIZER_DAYS = 90.0


class VendorEvidenceInput(FrozenModel):
    """Raw vendor evidence; ``None`` means the evidence is missing."""

    vendor_id: str
    license_valid: bool | None = None
    osha_evidence_present: bool | None = None
    emr: float | None = None
    bonding_capacity_usd: float | None = None
    bid_value_usd: float
    historical_schedule_variance_days: float | None = None
    citations: list[ProvenanceCitation] = Field(default_factory=list)


def classify_emr(
    emr: float | None,
) -> Literal["PASS_BAND", "FLAG_BAND", "FAIL_BAND", "MISSING"]:
    """Classify EMR: <=1.0 PASS, (1.0, 1.25] FLAG, >1.25 FAIL, None MISSING."""
    if emr is None:
        return "MISSING"
    if emr <= 1.0:
        return "PASS_BAND"
    if emr <= 1.25:
        return "FLAG_BAND"
    return "FAIL_BAND"


def _bonding_subscore(capacity: float, bid_value: float) -> float:
    """Bonding sub-score (rule not fixed by the spec; Spec 1 default).

    capacity >= bid_value -> 1.0; otherwise capacity / bid_value clamped to
    [0, 1], so partial bonding is partially risky rather than binary. A
    non-positive bid value is treated as fully covered (1.0).
    """
    if bid_value <= 0 or capacity >= bid_value:
        return 1.0
    return min(1.0, max(0.0, capacity / bid_value))


def _schedule_subscore(variance_days: float) -> float:
    """Schedule-variance sub-score (placeholder Spec 1 default).

    variance <= 0 (on time or early) -> 1.0; otherwise
    max(0, 1 - variance_days / 90). The 90-day normalization is an
    uncalibrated placeholder that Spec 2 may replace.
    """
    if variance_days <= 0:
        return 1.0
    return max(0.0, 1.0 - variance_days / _SCHEDULE_VARIANCE_NORMALIZER_DAYS)


def score_vendor(evidence: VendorEvidenceInput) -> VendorPrequalScorecard:
    """Score a vendor.

    numeric_score: weighted average over PRESENT dimensions only, weights
    re-normalized to sum to 1.0 over those dimensions. If no dimension is
    present the score is 0.0 (and the verdict is ALERT).

    Verdict (independent of numeric_score), first match wins:
      1. Any of license, osha, emr, bonding, schedule variance missing -> ALERT.
      2. EMR FAIL_BAND, license invalid, or OSHA evidence absent -> FAIL.
      3. EMR FLAG_BAND -> MANUAL_CHECK.
      4. Otherwise -> PASS.
    Bonding shortfall and schedule variance lower the score and add risk
    triggers but do not by themselves change the verdict.
    """
    emr_band = classify_emr(evidence.emr)
    sub_scores: dict[str, float] = {}
    triggers: list[str] = []

    if evidence.license_valid is None:
        triggers.append("MISSING:license_valid")
    else:
        sub_scores["license"] = 1.0 if evidence.license_valid else 0.0
        if not evidence.license_valid:
            triggers.append("LICENSE_INVALID")

    if evidence.osha_evidence_present is None:
        triggers.append("MISSING:osha_evidence_present")
    else:
        sub_scores["osha"] = 1.0 if evidence.osha_evidence_present else 0.0
        if not evidence.osha_evidence_present:
            triggers.append("OSHA_EVIDENCE_ABSENT")

    if emr_band == "MISSING":
        triggers.append("MISSING:emr")
    else:
        sub_scores["emr"] = {"PASS_BAND": 1.0, "FLAG_BAND": 0.5, "FAIL_BAND": 0.0}[emr_band]
        if emr_band == "FLAG_BAND":
            triggers.append("EMR_FLAG_BAND")
        elif emr_band == "FAIL_BAND":
            triggers.append("EMR_FAIL_BAND")

    if evidence.bonding_capacity_usd is None:
        triggers.append("MISSING:bonding_capacity_usd")
    else:
        bonding = _bonding_subscore(evidence.bonding_capacity_usd, evidence.bid_value_usd)
        sub_scores["bonding"] = bonding
        if bonding < 1.0:
            triggers.append("INSUFFICIENT_BONDING")

    if evidence.historical_schedule_variance_days is None:
        triggers.append("MISSING:historical_schedule_variance_days")
    else:
        sched = _schedule_subscore(evidence.historical_schedule_variance_days)
        sub_scores["schedule_variance"] = sched
        if sched < 1.0:
            triggers.append("SCHEDULE_VARIANCE_RISK")

    total_weight = sum(_WEIGHTS[k] for k in sub_scores)
    numeric_score = (
        sum(_WEIGHTS[k] * v for k, v in sub_scores.items()) / total_weight
        if total_weight > 0
        else 0.0
    )

    if any(t.startswith("MISSING:") for t in triggers):
        verdict = Verdict.ALERT
    elif (
        emr_band == "FAIL_BAND"
        or evidence.license_valid is False
        or evidence.osha_evidence_present is False
    ):
        verdict = Verdict.FAIL
    elif emr_band == "FLAG_BAND":
        verdict = Verdict.MANUAL_CHECK
    else:
        verdict = Verdict.PASS

    return VendorPrequalScorecard(
        vendor_id=evidence.vendor_id,
        license_valid=evidence.license_valid,
        osha_evidence_present=evidence.osha_evidence_present,
        emr=evidence.emr,
        bonding_capacity_usd=evidence.bonding_capacity_usd,
        bid_value_usd=evidence.bid_value_usd,
        historical_schedule_variance_days=evidence.historical_schedule_variance_days,
        risk_triggers=triggers,
        numeric_score=numeric_score,
        citations=evidence.citations,
        verdict=verdict,
    )
