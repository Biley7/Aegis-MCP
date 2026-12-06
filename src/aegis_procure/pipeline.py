"""Deterministic six-stage procurement pipeline (Invariant 1, ARCHER H5; Req 16).

The stage order is the module constant :data:`STAGE_ORDER`, executed by plain Python
control flow in :func:`run_procurement_pipeline`. No LLM selects, reorders or skips a
stage (Req 16.1, 16.2); the only model calls happen inside the specialists through
``specialists/llm_adapter.py``. This module imports no LLM SDK or HTTP client and never
writes to stdout (it runs inside the MCP stdio server); diagnostics go to ``logging``.

Hand-offs between stages are typed Spec 1 contracts or small curated mappings derived
from them (Req 16.3, 16.4):

1. ``compliance``: ``run_compliance_audit`` on the shared ``PackageManifest``.
2. ``bid_leveling``: ``run_bid_leveling`` on the same manifest. No compliance report is
   handed over: the agent reads its own Bid Form rows and IFC quantities. Optional
   ``cnp_requirement_refs`` are not passed, so round-2 CNP disclosure cites the Bid Form
   source reference (the agent's documented default).
3. ``schedule_risk``: ``run_schedule_and_equivalents`` with only the governing
   ``SpecRequirement`` per parameter and the untrusted-parameter reasons from stage 1.
4. ``prequalification``: ``run_prequalification`` with only ``vendor_id -> true landed
   cost`` from stage 2 (vendors with a ``LandedCostBreakdown``).
5. ``validator``: ``build_evidence_index`` + ``validate_pipeline_evidence`` over the four
   reports, then ``apply_validation_downgrades`` (compliance) and
   ``apply_prequal_downgrades`` (prequalification). Only the downgraded reports go on.
6. ``hcail_gate``: ``evaluate_gate`` on the validated reports with a ``GateContext``
   derived deterministically from stage outputs (Req 16.11: the gate never runs before,
   or around, the validator).

Invalid citations on findings that have no verdict field (bid lines, plugs, OEM
equivalents, CNP traces) are not re-labelled here. They make
``AuditValidationReport.is_valid`` false, which ``evaluate_gate`` turns into a
package-level ``VALIDATION_INVALID`` ``ALERT`` and ``ESCALATE_MANUAL_CHECK``. They are
also exposed per finding as :attr:`PipelineRun.alert_findings`.

Critical inputs are checked before any stage runs; a missing one raises
:class:`PipelineInputError` instead of producing a placeholder result (Req 16.10).

Each stage reports two separate things (Req 16.6): its execution ``status``
(``SUCCEEDED`` / ``EXECUTION_FAILED`` / ``SKIPPED``) and its ``procurement_status``
(``CLEAN`` / ``FINDINGS`` / ``NOT_EVALUATED``). A vendor failing compliance is a
``SUCCEEDED`` stage with ``FINDINGS``. A specialist stage that raises does not discard the
other stages' findings: the run completes as ``PARTIAL`` and the gate is forced to
``ESCALATE_MANUAL_CHECK``. A Validator or Gate failure raises :class:`PipelineStageError`,
and an ``AirGapViolationError`` always propagates. The full policy is documented on
:func:`run_procurement_pipeline` (Req 16.5).

Result assembly (Req 16.8, 16.9): ``ProcurementPipelineResult`` holds the four reports
(compliance and prequalification as downgraded by the Validator), the validation report and
the gate decision. ``provenance`` is the union of every citation in the four reports (stage
order, then first occurrence) followed by the gate's supporting provenance, deduplicated by
canonical JSON (:func:`citation_key`); it is checked to cover every finding's citations.
``telemetry`` holds one record per specialist that ran; the run-level roll-up and honesty
flags live on :class:`PipelineRun`, and :meth:`PipelineRun.to_summary` gives the compact
summary the MCP layer returns next to ``result.model_dump(mode="json")``.

Determinism: one ``now`` clock is passed to every agent and service, and stage timings
use one injectable ``monotonic`` clock. Per-specialist telemetry latency is the stage's
measured wall time on that clock (``record_for_run(latency_ms=...)``), so with fixed
``now`` and ``monotonic`` two runs give identical ``result.model_dump(mode="json")``.
"""

from __future__ import annotations

import json
import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, cast

from aegis_procure.config import (
    AegisSettings,
    AirGapViolationError,
    ModelRouter,
    enforce_airgap_guard,
)
from aegis_procure.contracts import (
    AegisMode,
    BidLevelingReport,
    ComplianceReport,
    PrequalificationReport,
    ProcurementPipelineResult,
    ProvenanceCitation,
    ScheduleRiskReport,
    Verdict,
)
from aegis_procure.services.hcail_gate import (
    GateContext,
    GateOutcome,
    HcailAuditTrail,
    evaluate_gate,
)
from aegis_procure.services.telemetry_support import (
    CostStatus,
    SpecialistTelemetry,
    aggregate,
    load_cloud_pricing,
    record_for_run,
)
from aegis_procure.services.validator_service import (
    ValidationOutcome,
    apply_prequal_downgrades,
    apply_validation_downgrades,
    build_evidence_index,
    invalid_findings,
    validate_pipeline_evidence,
)
from aegis_procure.specialists.bid_leveling_agent import (
    CWICR_DB_FILENAME,
    BidLevelingAgentInput,
    BidLevelingAgentResult,
    run_bid_leveling,
)
from aegis_procure.specialists.compliance_agent import (
    ComplianceAgentInput,
    ComplianceAgentResult,
    run_compliance_audit,
)
from aegis_procure.specialists.package_evidence import PackageManifest, discover_package
from aegis_procure.specialists.prequal_agent import (
    REGISTRY_FILENAME,
    PrequalAgentInput,
    PrequalAgentResult,
    run_prequalification,
)
from aegis_procure.specialists.risk_equivalents_agent import (
    OEM_CATALOG_FILENAME,
    RiskAgentInput,
    RiskAgentResult,
    load_schedule,
    run_schedule_and_equivalents,
)

if TYPE_CHECKING:
    from aegis_procure.specialists.llm_adapter import InferenceBackend, LlmCallResult

logger = logging.getLogger(__name__)

__all__ = [
    "KNOWLEDGE_BASE_FILENAMES",
    "SPECIALIST_STAGES",
    "STAGE_ORDER",
    "PackageInputs",
    "PipelineExecutionStatus",
    "PipelineInputError",
    "PipelineRun",
    "PipelineStageError",
    "ProcurementStatus",
    "StageExecutionStatus",
    "StageName",
    "StageStatus",
    "citation_key",
    "collect_provenance",
    "run_procurement_pipeline",
]


# ---------------------------------------------------------------------------
# Stage vocabulary (fixed order, Req 16.1)
# ---------------------------------------------------------------------------


class StageName(StrEnum):
    COMPLIANCE = "compliance"
    BID_LEVELING = "bid_leveling"
    SCHEDULE_RISK = "schedule_risk"
    PREQUALIFICATION = "prequalification"
    VALIDATOR = "validator"
    HCAIL_GATE = "hcail_gate"


STAGE_ORDER: tuple[StageName, ...] = (
    StageName.COMPLIANCE,
    StageName.BID_LEVELING,
    StageName.SCHEDULE_RISK,
    StageName.PREQUALIFICATION,
    StageName.VALIDATOR,
    StageName.HCAIL_GATE,
)
SPECIALIST_STAGES: tuple[StageName, ...] = STAGE_ORDER[:4]

# Shared knowledge-base artifacts every package run needs (Req 16.10).
KNOWLEDGE_BASE_FILENAMES: tuple[str, ...] = (
    CWICR_DB_FILENAME,
    OEM_CATALOG_FILENAME,
    REGISTRY_FILENAME,
)

_MAX_ERROR_CHARS = 500
_REDACTED = "[REDACTED]"


class StageStatus(StrEnum):
    """Execution status of one stage. A procurement failure (a ``FAIL`` verdict, a HOLD or
    ESCALATE decision) is a *successful* execution; it is reported in
    :attr:`StageExecutionStatus.procurement_status` / ``procurement_outcome``, never here."""

    SUCCEEDED = "SUCCEEDED"
    EXECUTION_FAILED = "EXECUTION_FAILED"
    SKIPPED = "SKIPPED"


class ProcurementStatus(StrEnum):
    """Procurement-level reading of one stage's output, separate from execution (Req 16.6).

    - ``CLEAN``: the stage produced output with nothing blocking in it.
    - ``FINDINGS``: the output holds a ``FAIL`` / ``ALERT`` / ``MANUAL_CHECK`` verdict or an
      unresolved item (excluded vendor, unresolved bid line or lead time, unscored vendor,
      untrusted precedence, invalid evidence, a gate decision other than RECOMMEND_AWARD).
    - ``NOT_EVALUATED``: the stage produced no output (``EXECUTION_FAILED`` or ``SKIPPED``).
    """

    CLEAN = "CLEAN"
    FINDINGS = "FINDINGS"
    NOT_EVALUATED = "NOT_EVALUATED"


class PipelineExecutionStatus(StrEnum):
    """Execution status of a whole run. ``PARTIAL`` means at least one specialist stage did
    not produce output; the Validator and the H-CAIL Gate still ran (they always do, or the
    run raises :class:`PipelineStageError`). The procurement outcome is the gate decision."""

    COMPLETED = "COMPLETED"
    PARTIAL = "PARTIAL"


# ---------------------------------------------------------------------------
# Inputs and errors
# ---------------------------------------------------------------------------


class PipelineInputError(RuntimeError):
    """A critical pipeline input is missing or unusable; raised before any stage runs."""


@dataclass(frozen=True)
class PackageInputs:
    """Generic package selection: the same shape for every package (Req 16.12).

    ``knowledge_base_dir`` holds the shared CWICR database, OEM catalog and prequalification
    registry; it defaults to ``package_dir.parent``. Artifacts inside ``package_dir`` are
    discovered once by :func:`discover_package`, never named here.
    """

    package_id: str
    package_dir: Path
    knowledge_base_dir: Path | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.package_id, str) or not self.package_id.strip():
            raise PipelineInputError("package_id must be a non-empty string")
        package_dir = Path(self.package_dir)
        object.__setattr__(self, "package_dir", package_dir)
        kb = (
            package_dir.parent if self.knowledge_base_dir is None else Path(self.knowledge_base_dir)
        )
        object.__setattr__(self, "knowledge_base_dir", kb)

    @classmethod
    def from_directory(
        cls, package_dir: Path | str, *, knowledge_base_dir: Path | str | None = None
    ) -> PackageInputs:
        """Inputs for ``package_dir``; ``package_id`` is the directory name."""
        path = Path(package_dir)
        if not path.is_dir():
            raise PipelineInputError(f"package directory not found: {path}")
        return cls(
            package_id=path.name,
            package_dir=path,
            knowledge_base_dir=None if knowledge_base_dir is None else Path(knowledge_base_dir),
        )

    @property
    def kb_dir(self) -> Path:
        assert self.knowledge_base_dir is not None  # set in __post_init__
        return self.knowledge_base_dir

    def knowledge_base_path(self, filename: str) -> Path:
        return self.kb_dir / filename


# ---------------------------------------------------------------------------
# Stage status and run result
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StageExecutionStatus:
    """Deterministic status of one stage (Req 16.7).

    ``sequence_no`` is the 1-based position in :data:`STAGE_ORDER`. ``started_offset_ms`` is
    measured from the pipeline start and ``duration_ms`` is the stage wall time, both on the
    run's ``monotonic`` clock. ``error`` is a clipped, secret-redacted exception summary for
    ``EXECUTION_FAILED`` and ``None`` otherwise. ``procurement_status`` and
    ``procurement_outcome`` (counts, decision) describe what a succeeded stage found, so a
    procurement failure (``SUCCEEDED`` + ``FINDINGS``) stays distinguishable from an
    execution failure (``EXECUTION_FAILED`` + ``NOT_EVALUATED``). ``reason`` is set for a
    ``SKIPPED`` stage (why it did not run) and for a stage that ran on degraded input
    (e.g. prequalification without bid leveling values); ``None`` otherwise.
    """

    stage: StageName
    sequence_no: int
    status: StageStatus
    started_offset_ms: float | None = None
    duration_ms: float | None = None
    error: str | None = None
    procurement_outcome: Mapping[str, int | str | bool] = field(
        default_factory=lambda: MappingProxyType({})
    )
    procurement_status: ProcurementStatus = ProcurementStatus.NOT_EVALUATED
    reason: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.status is StageStatus.SUCCEEDED


@dataclass(frozen=True)
class PipelineRun:
    """Everything one pipeline run produced.

    ``result`` is the Spec 1 ``ProcurementPipelineResult`` (downgraded compliance and
    prequalification reports, the validation report and the gate decision). The richer
    service and agent results are kept alongside it for audit, the MCP layer and the UI.
    ``alert_findings`` are the validator's INVALID findings that have no verdict field to
    downgrade (``bid:``, ``plug:``, ``cnp:``, ``equivalent:`` refs).

    On a partial run (see :func:`run_procurement_pipeline`) the agent result of a specialist
    stage that did not produce output is ``None``, and its slot in ``result`` holds an empty
    report whose ``report_id`` ends in ``::EXECUTION_FAILED`` or ``::SKIPPED``.

    Telemetry (Req 15, 16.9): ``specialist_telemetry`` holds one entry per specialist stage
    that succeeded, in :data:`STAGE_ORDER`, each labelled by ``specialist`` (the stage
    name); ``result.telemetry`` is exactly their ``record`` fields in the same order. A
    failed or skipped specialist has no entry (see :attr:`missing_telemetry`).
    ``pipeline_telemetry`` is ``telemetry_support.aggregate`` over those entries
    (``specialist="pipeline"``), or ``None`` when no specialist ran. It is deliberately NOT
    appended to ``result.telemetry``: that list is per-specialist, and a roll-up in it would
    double-count tokens, latency and cost for any consumer summing the list.
    ``tokens_reported`` and ``cost_status`` are the run-level honesty flags the frozen
    ``TelemetryRecord`` cannot carry (see :func:`_run_telemetry_flags`).
    """

    result: ProcurementPipelineResult
    stages: tuple[StageExecutionStatus, ...]
    gate: GateOutcome
    validation: ValidationOutcome
    specialist_telemetry: tuple[SpecialistTelemetry, ...]
    compliance: ComplianceAgentResult | None
    bid_leveling: BidLevelingAgentResult | None
    schedule_risk: RiskAgentResult | None
    prequalification: PrequalAgentResult | None
    pipeline_telemetry: SpecialistTelemetry | None
    tokens_reported: bool
    cost_status: CostStatus
    alert_findings: Mapping[str, tuple[str, ...]] = field(
        default_factory=lambda: MappingProxyType({})
    )

    @property
    def missing_telemetry(self) -> tuple[StageName, ...]:
        """Specialist stages without a telemetry entry (they did not produce output)."""
        labelled = {t.specialist for t in self.specialist_telemetry}
        return tuple(s for s in SPECIALIST_STAGES if s.value not in labelled)

    def to_summary(self) -> dict[str, Any]:
        """Compact, JSON-serializable human summary of the run (for the MCP layer and logs).

        Holds only statuses, decisions, ids, counts and flags already present in the run;
        no report bodies, no free-text rationale and no settings, so no secret can appear
        (stage errors are already redacted and clipped by the orchestrator).
        """
        gate = self.gate
        report = self.result.validation_report

        def telemetry_entry(t: SpecialistTelemetry) -> dict[str, Any]:
            return {
                "specialist": t.specialist,
                "mode": t.record.mode.value,
                "airgap_enforced": t.record.airgap_enforced,
                "models_used": list(t.record.models_used),
                "input_tokens": t.record.input_tokens,
                "output_tokens": t.record.output_tokens,
                "cost_usd": t.record.cost_usd,
                "tokens_reported": t.tokens_reported,
                "cost_status": t.cost_status,
                "call_count": t.call_count,
                "live_call_count": t.live_call_count,
                "inference_sources": list(t.inference_sources),
            }

        return {
            "pipeline_id": self.result.pipeline_id,
            "package_id": self.result.package_id,
            "completed_at": self.result.completed_at.isoformat(),
            "execution_status": self.execution_status.value,
            "failed_stages": [s.value for s in self.failed_stages],
            "stages": [
                {
                    "stage": s.stage.value,
                    "sequence_no": s.sequence_no,
                    "status": s.status.value,
                    "procurement_status": s.procurement_status.value,
                    "reason": s.reason,
                    "error": s.error,
                }
                for s in self.stages
            ],
            "gate": {
                "decision": gate.decision.decision,
                "recommended_vendor_id": gate.recommended_vendor_id,
                "requires_human_approval": gate.decision.requires_human_approval,
                "authorization_state": gate.authorization_state.value,
                "triggering_verdicts": [v.value for v in gate.decision.triggering_verdicts],
                "package_findings": list(gate.package_findings),
                "per_vendor": {
                    vendor_id: {"decision": a.decision, "reasons": list(a.reasons)}
                    for vendor_id, a in gate.per_vendor.items()
                },
            },
            "validation": {
                "is_valid": report.is_valid,
                "inconsistency_count": len(report.inconsistencies_found),
                "alert_finding_count": len(self.alert_findings),
            },
            "provenance_count": len(self.result.provenance),
            "telemetry": {
                "tokens_reported": self.tokens_reported,
                "cost_status": self.cost_status,
                "missing_specialists": [s.value for s in self.missing_telemetry],
                "pipeline": (
                    None
                    if self.pipeline_telemetry is None
                    else telemetry_entry(self.pipeline_telemetry)
                ),
                "specialists": [telemetry_entry(t) for t in self.specialist_telemetry],
            },
        }

    def stage(self, name: StageName) -> StageExecutionStatus:
        for s in self.stages:
            if s.stage == name:
                return s
        raise KeyError(name)

    @property
    def execution_status(self) -> PipelineExecutionStatus:
        """``COMPLETED`` when all six stages succeeded, else ``PARTIAL``. The procurement
        outcome is ``gate.decision``, not this."""
        if all(s.succeeded for s in self.stages):
            return PipelineExecutionStatus.COMPLETED
        return PipelineExecutionStatus.PARTIAL

    @property
    def failed_stages(self) -> tuple[StageName, ...]:
        """Stages that did not produce output (``EXECUTION_FAILED`` or ``SKIPPED``)."""
        return tuple(s.stage for s in self.stages if not s.succeeded)

    @property
    def partial_findings(self) -> Mapping[StageName, ProcurementStatus]:
        """``stage -> procurement_status`` for every stage that produced output, in
        :data:`STAGE_ORDER`. Details are in ``stage(name).procurement_outcome``."""
        return MappingProxyType({s.stage: s.procurement_status for s in self.stages if s.succeeded})


class PipelineStageError(RuntimeError):
    """A non-recoverable stage (the Validator Service or the H-CAIL Gate) raised. No
    ``ProcurementPipelineResult`` is produced, because a result that bypassed the safety
    boundary must never be emitted (Req 16.11). ``stages`` holds the status of all six
    stages (the failed one ``EXECUTION_FAILED``, later ones ``SKIPPED``); ``partial`` holds
    the outputs already produced, keyed by stage name (the specialist agent results, and
    the validator output when the gate failed), so earlier findings are not lost."""

    def __init__(
        self,
        stage: StageName,
        stages: tuple[StageExecutionStatus, ...],
        partial: Mapping[StageName, Any],
        error: str,
    ) -> None:
        self.stage = stage
        self.stages = stages
        self.partial = MappingProxyType(dict(partial))
        self.error = error
        super().__init__(f"pipeline stage {stage.value!r} failed: {error}")


# ---------------------------------------------------------------------------
# Preflight (Req 16.10)
# ---------------------------------------------------------------------------


def _check_knowledge_base(inputs: PackageInputs) -> None:
    if not inputs.kb_dir.is_dir():
        raise PipelineInputError(f"knowledge base directory not found: {inputs.kb_dir}")
    missing = [n for n in KNOWLEDGE_BASE_FILENAMES if not inputs.knowledge_base_path(n).is_file()]
    if missing:
        raise PipelineInputError(
            f"knowledge base {inputs.kb_dir} is missing required file(s): {', '.join(missing)}"
        )


def _check_manifest(manifest: PackageManifest) -> None:
    problems: list[str] = []
    if not manifest.requirement_documents:
        problems.append("no requirement documents (no PDF with an 'Authority:' header)")
    if not manifest.vendor_quotes:
        problems.append("no vendor quotes (no PDF with a 'Vendor ID:' header)")
    if not manifest.ifc_revisions:
        problems.append("no IFC revision (*.ifc)")
    if manifest.schedule_path is None:
        problems.append("no schedule_cpm.json")
    if problems:
        raise PipelineInputError(
            f"package {manifest.package_id!r} is missing critical input(s): {'; '.join(problems)}"
        )


def prepare_manifest(inputs: PackageInputs, settings: AegisSettings) -> PackageManifest:
    """Check critical inputs and discover the package once (shared by every specialist)."""
    if not inputs.package_dir.is_dir():
        raise PipelineInputError(f"package directory not found: {inputs.package_dir}")
    _check_knowledge_base(inputs)
    try:
        with enforce_airgap_guard(settings):
            manifest = discover_package(
                inputs.package_dir,
                airgap_strict=settings.aegis_airgap_strict,
                package_id=inputs.package_id,
            )
    except (FileNotFoundError, ValueError) as exc:
        raise PipelineInputError(f"package discovery failed: {exc}") from exc
    _check_manifest(manifest)
    return manifest


# ---------------------------------------------------------------------------
# Curated hand-offs and summaries (pure functions of typed stage outputs)
# ---------------------------------------------------------------------------


def _call_results(agent_result: Any) -> list[LlmCallResult]:
    return [c.result for c in agent_result.llm_calls]


def bid_values_from(bids: BidLevelingAgentResult) -> dict[str, float]:
    """``vendor_id -> true landed cost`` for vendors with a landed-cost breakdown."""
    return {
        lc.vendor_id: lc.breakdown.true_landed_cost_usd
        for lc in bids.landed_costs
        if lc.breakdown is not None
    }


def _merge_vendor_citations(
    groups: Iterable[tuple[str, ProvenanceCitation]],
) -> dict[str, tuple[ProvenanceCitation, ...]]:
    merged: dict[str, list[ProvenanceCitation]] = {}
    for vendor_id, citation in groups:
        bucket = merged.setdefault(vendor_id, [])
        if citation not in bucket:
            bucket.append(citation)
    return {v: tuple(c) for v, c in merged.items()}


def build_gate_context(
    manifest: PackageManifest,
    bids: BidLevelingAgentResult | None,
    risk: RiskAgentResult | None,
    prequal: PrequalAgentResult | None,
    *,
    stage_failures: tuple[str, ...] = (),
) -> GateContext:
    """Derive the ``GateContext`` from deterministic stage outputs (never from an LLM).

    ``vendor_citations`` carry real parsed citations for facts the frozen reports hold
    without provenance: the quote cover lead-time line (or the line that failed to give a
    usable lead time), and the quote header of vendors excluded from bid leveling or left
    unscored by prequalification.

    A ``None`` stage result (the stage did not produce output) contributes no facts; the
    caller must then name that stage in ``stage_failures`` so the gate escalates. Without a
    schedule-risk result the LD milestone id is read from the package's
    ``schedule_cpm.json`` (a deterministic file read, no simulation).
    """
    unscored = tuple(v.vendor_id for v in prequal.unscored_vendors) if prequal else ()
    excluded = bids.excluded_vendor_ids if bids else ()
    header_vendors = list(dict.fromkeys((*excluded, *unscored)))
    citation_pairs: list[tuple[str, ProvenanceCitation]] = []
    if risk is not None:
        citation_pairs.extend((vr.vendor_id, vr.lead_time_citation) for vr in risk.vendor_risks)
        citation_pairs.extend((u.vendor_id, u.citation) for u in risk.unresolved_vendors)
        ld_milestone_node_id = risk.schedule.ld_milestone_node_id
    else:
        ld_milestone_node_id = load_schedule(
            manifest.schedule_path, package_id=manifest.package_id
        ).ld_milestone_node_id
    for vendor_id in header_vendors:
        quote = manifest.quote_for_vendor(vendor_id)
        if quote is not None:
            citation_pairs.append((vendor_id, quote.header_citation))
    return GateContext(
        vendor_ids=tuple(q.vendor_id for q in manifest.vendor_quotes),
        ld_milestone_node_id=ld_milestone_node_id,
        unresolved_bid_lines=(
            {
                lc.vendor_id: lc.unresolved_line_ids
                for lc in bids.landed_costs
                if lc.unresolved_line_ids
            }
            if bids
            else {}
        ),
        excluded_bid_vendor_ids=excluded,
        unscored_prequal_vendor_ids=unscored,
        unresolved_schedule_vendor_ids=(
            tuple(u.vendor_id for u in risk.unresolved_vendors) if risk else ()
        ),
        stage_failures=stage_failures,
        vendor_citations=_merge_vendor_citations(citation_pairs),
    )


# ---------------------------------------------------------------------------
# Partial-failure placeholders (Req 16.5, 16.10)
# ---------------------------------------------------------------------------


def placeholder_report_id(package_id: str, stage: StageName, status: StageStatus) -> str:
    """Report id of the empty report that fills a specialist slot with no output, e.g.
    ``PKG::bid_leveling::EXECUTION_FAILED``. The suffix keeps it from being read as clean."""
    return f"{package_id}::{stage.value}::{status.value}"


def placeholder_report(
    stage: StageName, package_id: str, status: StageStatus, generated_at: datetime
) -> ComplianceReport | BidLevelingReport | ScheduleRiskReport | PrequalificationReport:
    """Empty, typed report for a specialist stage that did not produce output.

    It carries no findings (nothing is fabricated) and is only ever paired with a
    ``GateContext.stage_failures`` entry naming the stage, which forces the gate to
    ``ESCALATE_MANUAL_CHECK``; its id ends in ``::EXECUTION_FAILED`` or ``::SKIPPED``.
    """
    if status is StageStatus.SUCCEEDED:
        raise ValueError("a succeeded stage has a real report, not a placeholder")
    common: dict[str, Any] = {
        "report_id": placeholder_report_id(package_id, stage, status),
        "package_id": package_id,
        "generated_at": generated_at,
    }
    if stage is StageName.COMPLIANCE:
        return ComplianceReport(results=[], **common)
    if stage is StageName.BID_LEVELING:
        return BidLevelingReport(vendor_bids=[], **common)
    if stage is StageName.SCHEDULE_RISK:
        return ScheduleRiskReport(nodes=[], forecasts=[], equivalents=[], **common)
    if stage is StageName.PREQUALIFICATION:
        return PrequalificationReport(scorecards=[], **common)
    raise ValueError(f"{stage} is not a specialist stage")


_VERDICT_FREE_PREFIXES = ("bid:", "plug:", "cnp:", "equivalent:")


def verdict_free_alerts(validation: ValidationOutcome) -> dict[str, tuple[str, ...]]:
    """INVALID findings whose contracts carry no verdict to downgrade (treated as ALERT)."""
    return {
        ref: reasons
        for ref, reasons in invalid_findings(validation).items()
        if ref.startswith(_VERDICT_FREE_PREFIXES)
    }


def _verdict_counts(verdicts: Iterable[Any]) -> dict[str, int]:
    counts = Counter(str(v) for v in verdicts)
    return {f"verdict:{k}": counts[k] for k in sorted(counts)}


def _summarise(stage: StageName, output: Any) -> dict[str, int | str | bool]:
    """Procurement-level summary of a succeeded stage (counts only, no free text)."""
    if stage is StageName.COMPLIANCE:
        return {
            "results": len(output.report.results),
            **_verdict_counts(r.verdict for r in output.report.results),
        }
    if stage is StageName.BID_LEVELING:
        return {
            "vendor_bids": len(output.report.vendor_bids),
            "excluded_vendors": len(output.excluded_vendor_ids),
            "unresolved_lines": sum(len(lc.unresolved_line_ids) for lc in output.landed_costs),
            "cnp_clarifications": len(output.cnp_outcomes),
        }
    if stage is StageName.SCHEDULE_RISK:
        return {
            "forecasts": len(output.report.forecasts),
            "equivalents": len(output.report.equivalents),
            "unresolved_vendors": len(output.unresolved_vendors),
        }
    if stage is StageName.PREQUALIFICATION:
        return {
            "scorecards": len(output.report.scorecards),
            "unscored_vendors": len(output.unscored_vendors),
            **_verdict_counts(c.verdict for c in output.report.scorecards),
        }
    if stage is StageName.VALIDATOR:
        validation, compliance, prequal = output
        return {
            "is_valid": validation.report.is_valid,
            "inconsistencies": len(validation.report.inconsistencies_found),
            "citations_checked": len(validation.citation_results),
            "compliance_alert_verdicts": sum(
                1 for r in compliance.results if r.verdict is Verdict.ALERT
            ),
            "prequal_alert_verdicts": sum(
                1 for c in prequal.scorecards if c.verdict is Verdict.ALERT
            ),
        }
    gate: GateOutcome = output
    summary: dict[str, int | str | bool] = {
        "decision": gate.decision.decision,
        "requires_human_approval": gate.decision.requires_human_approval,
        "package_findings": len(gate.package_findings),
    }
    if gate.recommended_vendor_id is not None:
        summary["recommended_vendor_id"] = gate.recommended_vendor_id
    return summary


_BLOCKING_VERDICTS = frozenset({Verdict.FAIL, Verdict.ALERT, Verdict.MANUAL_CHECK})


def _has_findings(stage: StageName, output: Any) -> bool:
    """True when a succeeded stage's output holds a blocking verdict or unresolved item."""
    if stage is StageName.COMPLIANCE:
        return bool(output.untrusted_parameters) or any(
            r.verdict in _BLOCKING_VERDICTS for r in output.report.results
        )
    if stage is StageName.BID_LEVELING:
        return bool(output.excluded_vendor_ids) or any(
            lc.unresolved_line_ids for lc in output.landed_costs
        )
    if stage is StageName.SCHEDULE_RISK:
        return bool(output.unresolved_vendors)
    if stage is StageName.PREQUALIFICATION:
        return bool(output.unscored_vendors) or any(
            c.verdict in _BLOCKING_VERDICTS for c in output.report.scorecards
        )
    if stage is StageName.VALIDATOR:
        validation = output[0]
        return (
            not validation.report.is_valid
            or bool(validation.report.inconsistencies_found)
            or bool(invalid_findings(validation))
        )
    gate: GateOutcome = output
    return gate.decision.decision != "RECOMMEND_AWARD" or bool(gate.decision.triggering_verdicts)


def procurement_status_of(stage: StageName, output: Any) -> ProcurementStatus:
    """``CLEAN`` or ``FINDINGS`` for a succeeded stage's output (Req 16.6)."""
    return ProcurementStatus.FINDINGS if _has_findings(stage, output) else ProcurementStatus.CLEAN


def citation_key(citation: ProvenanceCitation) -> str:
    """Canonical JSON of a citation: the dedupe key for :func:`collect_provenance`.

    Two citations share a key only when every field serializes identically, so a distinct
    citation is never dropped."""
    return json.dumps(
        citation.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def collect_provenance(*groups: Iterable[ProvenanceCitation]) -> list[ProvenanceCitation]:
    """Deduplicate citations across groups by :func:`citation_key`, keeping first-seen
    order (groups in the order given, then position within a group). Citations are passed
    through unchanged; none is created here."""
    seen: set[str] = set()
    out: list[ProvenanceCitation] = []
    for group in groups:
        for citation in group:
            key = citation_key(citation)
            if key not in seen:
                seen.add(key)
                out.append(citation)
    return out


def _report_citations(
    compliance: ComplianceReport,
    bid_leveling: BidLevelingReport,
    schedule_risk: ScheduleRiskReport,
    prequalification: PrequalificationReport,
) -> Iterable[ProvenanceCitation]:
    """Every ``ProvenanceCitation`` the four reports hold, in stage order then report order.

    These are all the citation-bearing fields of the frozen report contracts: clause
    results, quote lines, plug adjustments, OEM equivalents and prequal scorecards."""
    for r in compliance.results:
        yield from r.citations
    for bid in bid_leveling.vendor_bids:
        for item in bid.line_items:
            yield item.citation
        for plug in bid.plug_adjustments:
            yield plug.citation
    for match in schedule_risk.equivalents:
        yield match.citation
    for card in prequalification.scorecards:
        yield from card.citations


def _check_result_integrity(result: ProcurementPipelineResult, gate: GateOutcome) -> None:
    """Assembly invariants (Req 16.8, 16.9); a violation is an orchestrator bug.

    Every report, and the gate outcome, belongs to ``result.package_id``; ``provenance``
    has no duplicate key and covers every citation of every finding: the four reports,
    the gate's supporting provenance and its per-vendor assessments."""
    package_id = result.package_id
    owners = {
        "compliance_report": result.compliance_report.package_id,
        "bid_leveling_report": result.bid_leveling_report.package_id,
        "schedule_risk_report": result.schedule_risk_report.package_id,
        "prequalification_report": result.prequalification_report.package_id,
        "gate": gate.package_id,
    }
    mismatched = sorted(name for name, owner in owners.items() if owner != package_id)
    if mismatched:
        raise AssertionError(f"package_id mismatch with {package_id!r}: {', '.join(mismatched)}")
    keys = [citation_key(c) for c in result.provenance]
    covered = set(keys)
    if len(covered) != len(keys):
        raise AssertionError("result.provenance contains duplicate citations")
    finding_citations = (
        *_report_citations(
            result.compliance_report,
            result.bid_leveling_report,
            result.schedule_risk_report,
            result.prequalification_report,
        ),
        *gate.provenance,
        *(c for a in gate.per_vendor.values() for c in a.citations),
    )
    uncovered = sum(1 for c in finding_citations if citation_key(c) not in covered)
    if uncovered:
        raise AssertionError(f"{uncovered} finding citation(s) missing from result.provenance")


def _run_telemetry_flags(
    telemetry: Iterable[SpecialistTelemetry], mode: AegisMode
) -> tuple[SpecialistTelemetry | None, bool, CostStatus]:
    """``(pipeline aggregate, tokens_reported, cost_status)`` for a run.

    The aggregate covers only the specialists that produced telemetry. When a specialist
    has none (it failed or was skipped), its model calls are unknown: ``tokens_reported``
    is then False, and ``cost_status`` is ``"unknown"`` unless ``AEGIS_MODE=airgapped``,
    where the router serves only local models, so no paid call was possible.
    """
    items = tuple(telemetry)
    rollup = aggregate(items) if items else None
    complete = len(items) == len(SPECIALIST_STAGES)
    tokens_reported = rollup is not None and rollup.tokens_reported and complete
    cost_status: CostStatus
    if complete and rollup is not None:
        cost_status = rollup.cost_status
    elif mode is AegisMode.AIRGAPPED and (rollup is None or rollup.cost_status == "zero_local"):
        cost_status = "zero_local"
    else:
        cost_status = "unknown"
    return rollup, tokens_reported, cost_status


def _safe_error(exc: BaseException, settings: AegisSettings) -> str:
    text = f"{type(exc).__name__}: {exc}"
    secret = settings.gemini_api_key
    if secret:
        text = text.replace(secret, _REDACTED)
    if len(text) > _MAX_ERROR_CHARS:
        text = text[: _MAX_ERROR_CHARS - 3] + "..."
    return text


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


def _airgap_violation_in(exc: BaseException) -> AirGapViolationError | None:
    """The ``AirGapViolationError`` in ``exc``'s cause/context chain, if any (a specialist
    that wraps a violation must not turn a security event into a stage failure)."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, AirGapViolationError):
            return current
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return None


async def run_procurement_pipeline(
    inputs: PackageInputs,
    settings: AegisSettings,
    *,
    router: ModelRouter | None = None,
    backend: InferenceBackend | None = None,
    now: Callable[[], datetime] | None = None,
    audit_trail: HcailAuditTrail | None = None,
    transport: Any = None,
    stage_observer: Callable[[StageName], None] | None = None,
    monotonic: Callable[[], float] | None = None,
    stage_completed_observer: Callable[[StageExecutionStatus], None] | None = None,
) -> PipelineRun:
    """Run the six stages in :data:`STAGE_ORDER` for one package.

    ``now`` (UTC-aware) is the single clock handed to every agent and service; ``monotonic``
    (seconds, default ``time.perf_counter``) times the stages. ``stage_observer`` is called
    with each stage name immediately before that stage runs (not for a ``SKIPPED`` stage).
    ``stage_completed_observer`` (optional, default ``None`` = no change in behavior) is
    called with each :class:`StageExecutionStatus` right after it is recorded, once per
    stage in :data:`STAGE_ORDER`: after a stage succeeds, after a recoverable failure, for a
    ``SKIPPED`` stage, and for each later stage skipped when a non-recoverable stage fails
    (the failed stage first, then the halted ones). It is not called when an
    ``AirGapViolationError`` or ``PipelineInputError`` propagates. An exception raised by
    the observer propagates like any other error from the orchestrator.
    ``backend`` overrides ``AEGIS_LLM_BACKEND`` and ``transport`` is forwarded to the
    specialists' adapter (tests). ``stages`` always holds six entries in
    :data:`STAGE_ORDER` with ``sequence_no`` 1..6 (Req 16.7).

    Failure policy (Req 16.5, 16.6, 16.10, 16.11):

    - ``AirGapViolationError`` (raised by a stage, or found in the cause/context chain of
      what a stage raised) propagates at once: it is a security violation, not a stage
      failure, so no status, partial result or gate decision is produced.
      :class:`PipelineInputError` also propagates unchanged; before any stage it is raised
      by the preflight when a critical input is missing.
    - A specialist stage (1-4) raising any other ``Exception`` is recorded as
      ``EXECUTION_FAILED`` with a redacted, clipped error, and the outputs of the other
      stages are kept. A stage whose curated input comes from the failed stage is
      ``SKIPPED`` with a reason: ``schedule_risk`` needs the governing requirements from
      ``compliance``. ``prequalification`` still runs without ``bid_leveling``: its bid
      values then fall back to each quote's ``Quote Total`` line (stated in its ``reason``).
      The slot of a stage without output holds an empty report whose id ends in
      ``::EXECUTION_FAILED`` / ``::SKIPPED`` (:func:`placeholder_report`). The Validator
      still runs on all four reports, and each failed or skipped stage is passed to the
      gate as a ``GateContext.stage_failures`` entry, so the gate returns
      ``ESCALATE_MANUAL_CHECK`` with the stage named in its rationale (Req 14.4). The run is
      then ``PARTIAL``. A failed specialist emits no telemetry record (its model calls are
      unknown, and none are invented).
    - The Validator Service or the H-CAIL Gate raising is not recoverable: it raises
      :class:`PipelineStageError` with the per-stage status and the partial outputs. No
      result that bypassed either is ever returned.
    """
    clock: Callable[[], datetime] = now if now is not None else (lambda: datetime.now(UTC))
    tick: Callable[[], float] = monotonic if monotonic is not None else time.perf_counter
    router = router if router is not None else ModelRouter(settings)

    manifest = prepare_manifest(inputs, settings)
    package_id = inputs.package_id
    common: dict[str, Any] = {
        "package_id": package_id,
        "settings": settings,
        "router": router,
        "manifest": manifest,
        "backend": backend,
        "transport": transport,
    }
    pricing = load_cloud_pricing()

    statuses: list[StageExecutionStatus] = []
    outputs: dict[StageName, Any] = {}
    telemetry: list[SpecialistTelemetry] = []
    stage_failures: list[str] = []
    pipeline_start = tick()

    def next_sequence_no(stage: StageName) -> int:
        expected = STAGE_ORDER[len(statuses)]
        if stage is not expected:  # control-flow invariant, not data-driven
            raise AssertionError(f"stage {stage} out of order; expected {expected}")
        return len(statuses) + 1

    def offset_ms(t: float) -> float:
        return (t - pipeline_start) * 1000.0

    def record(status: StageExecutionStatus) -> None:
        """Append a stage status, then notify the completion observer (if any)."""
        statuses.append(status)
        if stage_completed_observer is not None:
            stage_completed_observer(status)

    def skip_stage(stage: StageName, reason: str) -> None:
        """Record a specialist stage that cannot run because its curated input is missing."""
        sequence_no = next_sequence_no(stage)
        logger.warning("pipeline %s: stage %s skipped: %s", package_id, stage, reason)
        record(
            StageExecutionStatus(
                stage=stage, sequence_no=sequence_no, status=StageStatus.SKIPPED, reason=reason
            )
        )
        stage_failures.append(f"{stage.value} SKIPPED ({reason})")

    async def run_stage(
        stage: StageName,
        body: Callable[[], Awaitable[Any]],
        *,
        recoverable: bool,
        reason: str | None = None,
    ) -> Any:
        """Run one stage under the air-gap guard and record its status.

        Returns the stage output, or ``None`` when a ``recoverable`` stage failed.
        """
        sequence_no = next_sequence_no(stage)
        if stage_observer is not None:
            stage_observer(stage)
        logger.info("pipeline %s: stage %d/%d %s", package_id, sequence_no, len(STAGE_ORDER), stage)
        started = tick()
        try:
            with enforce_airgap_guard(settings):
                output = await body()
        except (AirGapViolationError, PipelineInputError):
            raise
        except Exception as exc:
            violation = _airgap_violation_in(exc)
            if violation is not None:
                raise violation from exc
            finished = tick()
            error = _safe_error(exc, settings)
            logger.error("pipeline %s: stage %s failed: %s", package_id, stage, error)
            record(
                StageExecutionStatus(
                    stage=stage,
                    sequence_no=sequence_no,
                    status=StageStatus.EXECUTION_FAILED,
                    started_offset_ms=offset_ms(started),
                    duration_ms=(finished - started) * 1000.0,
                    error=error,
                    reason=reason,
                )
            )
            if recoverable:
                stage_failures.append(f"{stage.value} EXECUTION_FAILED ({error})")
                return None
            halted = f"pipeline halted: {stage.value} EXECUTION_FAILED"
            for i, s in enumerate(STAGE_ORDER, start=1):
                if i > sequence_no:
                    record(
                        StageExecutionStatus(
                            stage=s, sequence_no=i, status=StageStatus.SKIPPED, reason=halted
                        )
                    )
            raise PipelineStageError(stage, tuple(statuses), outputs, error) from exc
        finished = tick()
        duration_ms = (finished - started) * 1000.0
        if stage in SPECIALIST_STAGES:
            telemetry.append(
                record_for_run(
                    settings,
                    specialist=stage.value,
                    calls=_call_results(output),
                    guard_active=True,
                    pricing=pricing,
                    latency_ms=duration_ms,
                )
            )
        record(
            StageExecutionStatus(
                stage=stage,
                sequence_no=sequence_no,
                status=StageStatus.SUCCEEDED,
                started_offset_ms=offset_ms(started),
                duration_ms=duration_ms,
                procurement_outcome=MappingProxyType(_summarise(stage, output)),
                procurement_status=procurement_status_of(stage, output),
                reason=reason,
            )
        )
        outputs[stage] = output
        return output

    # 1. Compliance.
    async def _compliance() -> ComplianceAgentResult:
        return await run_compliance_audit(ComplianceAgentInput(**common), now=clock)

    compliance: ComplianceAgentResult | None = await run_stage(
        StageName.COMPLIANCE, _compliance, recoverable=True
    )

    # 2. Bid leveling & CNP.
    async def _bids() -> BidLevelingAgentResult:
        return await run_bid_leveling(
            BidLevelingAgentInput(
                **common, cwicr_db_path=inputs.knowledge_base_path(CWICR_DB_FILENAME)
            ),
            now=clock,
        )

    bids: BidLevelingAgentResult | None = await run_stage(
        StageName.BID_LEVELING, _bids, recoverable=True
    )

    # 3. Schedule risk & equivalents (curated: governing requirements + untrusted reasons).
    async def _risk(source: ComplianceAgentResult) -> RiskAgentResult:
        return await run_schedule_and_equivalents(
            RiskAgentInput(
                **common,
                oem_catalog_path=inputs.knowledge_base_path(OEM_CATALOG_FILENAME),
                governing_requirements={
                    p: r.winning_requirement for p, r in source.governing.items()
                },
                untrusted_requirement_parameters=dict(source.untrusted_parameters),
            ),
            now=clock(),
        )

    risk: RiskAgentResult | None = None
    if compliance is None:
        skip_stage(
            StageName.SCHEDULE_RISK,
            "compliance EXECUTION_FAILED: governing requirements unavailable",
        )
    else:
        source = compliance
        risk = await run_stage(StageName.SCHEDULE_RISK, lambda: _risk(source), recoverable=True)

    # 4. Vendor prequalification (curated: bid values only; Quote Total fallback without them).
    bid_values = bid_values_from(bids) if bids is not None else None
    prequal_reason = (
        None
        if bids is not None
        else "bid_leveling EXECUTION_FAILED: bid values fall back to each quote's Quote Total"
    )

    async def _prequal() -> PrequalAgentResult:
        return await run_prequalification(
            PrequalAgentInput(
                **common,
                registry_path=inputs.knowledge_base_path(REGISTRY_FILENAME),
                bid_values_usd=bid_values,
            ),
            now=clock,
        )

    prequal: PrequalAgentResult | None = await run_stage(
        StageName.PREQUALIFICATION, _prequal, recoverable=True, reason=prequal_reason
    )

    # Reports handed on: real ones, or explicitly marked empty placeholders.
    def slot(stage: StageName, agent_result: Any) -> Any:
        if agent_result is not None:
            return agent_result.report
        status = statuses[STAGE_ORDER.index(stage)].status
        return placeholder_report(stage, package_id, status, clock())

    compliance_in = cast(ComplianceReport, slot(StageName.COMPLIANCE, compliance))
    bid_report = cast(BidLevelingReport, slot(StageName.BID_LEVELING, bids))
    risk_report = cast(ScheduleRiskReport, slot(StageName.SCHEDULE_RISK, risk))
    prequal_in = cast(PrequalificationReport, slot(StageName.PREQUALIFICATION, prequal))

    # 5. Validator Service: validate, then downgrade (never bypassed, Req 16.11).
    async def _validate() -> tuple[ValidationOutcome, Any, Any]:
        index = build_evidence_index(
            inputs.package_dir,
            knowledge_base_dir=inputs.kb_dir,
            airgap_strict=settings.aegis_airgap_strict,
        )
        outcome = validate_pipeline_evidence(
            package_id,
            index,
            compliance=compliance_in,
            bid_leveling=bid_report,
            schedule_risk=risk_report,
            prequalification=prequal_in,
            now=clock,
        )
        return (
            outcome,
            apply_validation_downgrades(compliance_in, outcome),
            apply_prequal_downgrades(prequal_in, outcome),
        )

    validation, compliance_report, prequal_report = await run_stage(
        StageName.VALIDATOR, _validate, recoverable=False
    )

    # 6. H-CAIL Gate on the validated (downgraded) reports only.
    async def _gate() -> GateOutcome:
        context = build_gate_context(
            manifest, bids, risk, prequal, stage_failures=tuple(stage_failures)
        )
        return evaluate_gate(
            compliance_report,
            bid_report,
            risk_report,
            prequal_report,
            validation.report,
            context=context,
            now=clock,
            audit_trail=audit_trail,
        )

    gate: GateOutcome = await run_stage(StageName.HCAIL_GATE, _gate, recoverable=False)

    # Assembly (Req 16.8, 16.9): the downgraded compliance/prequal reports, provenance as
    # the stage-ordered union of report citations then the gate's supporting provenance,
    # and one telemetry record per specialist that ran (no pipeline roll-up in the list).
    result = ProcurementPipelineResult(
        pipeline_id=f"{package_id}::pipeline",
        package_id=package_id,
        compliance_report=compliance_report,
        bid_leveling_report=bid_report,
        schedule_risk_report=risk_report,
        prequalification_report=prequal_report,
        validation_report=validation.report,
        gate_decision=gate.decision,
        provenance=collect_provenance(
            _report_citations(compliance_report, bid_report, risk_report, prequal_report),
            gate.provenance,
        ),
        telemetry=[t.record for t in telemetry],
        completed_at=clock(),
    )
    _check_result_integrity(result, gate)
    pipeline_telemetry, tokens_reported, cost_status = _run_telemetry_flags(
        telemetry, settings.aegis_mode
    )
    run = PipelineRun(
        result=result,
        stages=tuple(statuses),
        gate=gate,
        validation=validation,
        specialist_telemetry=tuple(telemetry),
        compliance=compliance,
        bid_leveling=bids,
        schedule_risk=risk,
        prequalification=prequal,
        pipeline_telemetry=pipeline_telemetry,
        tokens_reported=tokens_reported,
        cost_status=cost_status,
        alert_findings=MappingProxyType(verdict_free_alerts(validation)),
    )
    logger.info(
        "pipeline %s: %s, decision %s (recommended vendor: %s)",
        package_id,
        run.execution_status,
        gate.decision.decision,
        gate.recommended_vendor_id,
    )
    return run
