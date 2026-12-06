"""Spec 3 compatibility tests (task 1.5; Req 1.2, 1.5, 1.6, 9.4, 15.6, 16.2).

Covers the additive Spec 2 changes made for Spec 3: the ``stage_completed_observer`` keyword
of ``run_procurement_pipeline``, ``AuditEntryKind.HUMAN_CLARIFICATION_REQUEST`` and
``HcailAuditTrail.from_entries``, and the unchanged five-tool MCP surface.

Pipeline runs are slow (about 25-45 s each), so the real runs are shared through a
module-scoped fixture. Every run uses strict air-gapped settings, the deterministic test
backend and fixed ``now`` / ``monotonic`` clocks.
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import itertools
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastmcp import Client

import aegis_procure.pipeline as pipeline
from aegis_procure import server
from aegis_procure.config import AegisSettings
from aegis_procure.pipeline import (
    STAGE_ORDER,
    PackageInputs,
    PipelineExecutionStatus,
    PipelineRun,
    StageExecutionStatus,
    StageName,
    StageStatus,
    run_procurement_pipeline,
)
from aegis_procure.services.hcail_gate import (
    AuditEntry,
    AuditEntryKind,
    AuditTrailIntegrityError,
    AuthorizationState,
    HcailAuditTrail,
    record_human_approval,
)
from aegis_procure.specialists.llm_adapter import InferenceBackend

DATA = Path(__file__).resolve().parents[1] / "data"
PKG_A = "package_a_switchgear"
PKG_B = "package_b_chiller_ood"
NOW = datetime(2026, 4, 1, 12, 0, tzinfo=UTC)
SETTINGS = AegisSettings(_env_file=None, aegis_mode="airgapped", aegis_airgap_strict=True)
FIVE_TOOL_NAMES = (
    "audit_bim_and_submittal_compliance",
    "level_bids_and_clarify",
    "forecast_disruption_and_equivalents",
    "vet_vendor_prequalification",
    "run_procurement_pipeline",
)


def _now() -> datetime:
    return NOW


def _ticker() -> Callable[[], float]:
    """Fresh fixed monotonic clock: 0, 1, 2, ... seconds per call."""
    return functools.partial(next, itertools.count(0.0, 1.0))


@dataclasses.dataclass
class Observed:
    run: PipelineRun
    stage_names: list[StageName]
    completed: list[StageExecutionStatus]
    trail: HcailAuditTrail


def _run(
    package_id: str,
    *,
    observe: bool,
) -> Observed:
    stage_names: list[StageName] = []
    completed: list[StageExecutionStatus] = []
    trail = HcailAuditTrail()
    extra = {"stage_completed_observer": completed.append} if observe else {}
    run = asyncio.run(
        run_procurement_pipeline(
            PackageInputs.from_directory(DATA / package_id),
            SETTINGS,
            backend=InferenceBackend.DETERMINISTIC_TEST,
            now=_now,
            monotonic=_ticker(),
            audit_trail=trail,
            stage_observer=stage_names.append,
            **extra,  # type: ignore[arg-type]
        )
    )
    return Observed(run, stage_names, completed, trail)


@pytest.fixture(scope="module")
def observed() -> dict[str, Observed]:
    return {PKG_A: _run(PKG_A, observe=True), PKG_B: _run(PKG_B, observe=True)}


@pytest.fixture(scope="module")
def unobserved_a() -> Observed:
    return _run(PKG_A, observe=False)


def _fresh_trail(source: HcailAuditTrail) -> HcailAuditTrail:
    return HcailAuditTrail.from_entries(source.entries())


# ---------------------------------------------------------------------------
# stage_completed_observer
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("package_id", [PKG_A, PKG_B])
def test_completed_observer_reports_six_stages_in_order(
    observed: dict[str, Observed], package_id: str
) -> None:
    item = observed[package_id]
    assert tuple(s.stage for s in item.completed) == STAGE_ORDER
    assert [s.sequence_no for s in item.completed] == [1, 2, 3, 4, 5, 6]
    assert all(s.status is StageStatus.SUCCEEDED for s in item.completed)
    # The observer sees exactly the statuses recorded on the run.
    assert tuple(item.completed) == item.run.stages
    # The pre-stage observer is unaffected.
    assert tuple(item.stage_names) == STAGE_ORDER


def test_completed_observer_reports_skipped_stage(monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("injected audit failure")

    monkeypatch.setattr(pipeline, "run_compliance_audit", boom)
    item = _run(PKG_A, observe=True)

    assert item.run.execution_status is PipelineExecutionStatus.PARTIAL
    assert tuple(s.stage for s in item.completed) == STAGE_ORDER
    by_stage = {s.stage: s for s in item.completed}
    assert by_stage[StageName.COMPLIANCE].status is StageStatus.EXECUTION_FAILED
    assert by_stage[StageName.SCHEDULE_RISK].status is StageStatus.SKIPPED
    assert by_stage[StageName.BID_LEVELING].status is StageStatus.SUCCEEDED
    assert tuple(item.completed) == item.run.stages
    # The pre-stage observer is not called for the skipped stage; the completion observer is.
    assert StageName.SCHEDULE_RISK not in item.stage_names


def test_results_unchanged_without_observer(
    observed: dict[str, Observed], unobserved_a: Observed
) -> None:
    with_obs, without = observed[PKG_A].run, unobserved_a.run
    assert unobserved_a.completed == []
    assert with_obs.result.model_dump(mode="json") == without.result.model_dump(mode="json")
    assert with_obs.to_summary() == without.to_summary()
    assert with_obs.stages == without.stages
    assert with_obs.gate.decision == without.gate.decision
    assert with_obs.gate.audit_entry_id == without.gate.audit_entry_id
    assert observed[PKG_A].trail.entries() == unobserved_a.trail.entries()


# ---------------------------------------------------------------------------
# HcailAuditTrail.from_entries
# ---------------------------------------------------------------------------


def test_from_entries_round_trip(observed: dict[str, Observed]) -> None:
    source = observed[PKG_A].trail
    rebuilt = HcailAuditTrail.from_entries(source.entries())
    assert rebuilt.entries() == source.entries()
    assert rebuilt.path is None
    assert rebuilt.verify_chain() is True
    assert rebuilt.get(observed[PKG_A].run.gate.audit_entry_id) is not None
    # The rebuilt trail keeps chaining: a new entry appends and verifies.
    gate = observed[PKG_A].run.gate
    record_human_approval(rebuilt, gate, approver_id="pm.raj", approved=True, now=_now)
    assert len(rebuilt) == len(source) + 1
    assert rebuilt.verify_chain() is True


def _clarification_trail(item: Observed) -> HcailAuditTrail:
    trail = _fresh_trail(item.trail)
    trail.append(
        AuditEntry(
            kind=AuditEntryKind.HUMAN_CLARIFICATION_REQUEST,
            actor_type="human",
            actor_id="pm.raj",
            recorded_at=NOW,
            package_id=item.run.gate.package_id,
            payload={"question": "confirm lead time"},
            subject_entry_id=f"RUN-CLARIFICATION:{item.run.gate.audit_entry_id}",
        )
    )
    return trail


def test_from_entries_rejects_altered_entry(observed: dict[str, Observed]) -> None:
    trail = _clarification_trail(observed[PKG_A])
    entries = list(trail.entries())
    assert len(entries) == 2
    altered = dataclasses.replace(entries[0], actor_id="someone.else")
    with pytest.raises(AuditTrailIntegrityError):
        HcailAuditTrail.from_entries([altered, entries[1]])
    altered_payload = dataclasses.replace(entries[1], payload_json='{"question":"changed"}')
    with pytest.raises(AuditTrailIntegrityError):
        HcailAuditTrail.from_entries([entries[0], altered_payload])
    with pytest.raises(AuditTrailIntegrityError):
        HcailAuditTrail.from_entries([entries[0], "not an entry"])  # type: ignore[list-item]


def test_from_entries_rejects_reordered_list(observed: dict[str, Observed]) -> None:
    trail = _clarification_trail(observed[PKG_A])
    first, second = trail.entries()
    with pytest.raises(AuditTrailIntegrityError):
        HcailAuditTrail.from_entries([second, first])
    with pytest.raises(AuditTrailIntegrityError):
        HcailAuditTrail.from_entries([second])  # dropped the head of the chain


# ---------------------------------------------------------------------------
# HUMAN_CLARIFICATION_REQUEST does not block a later review
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("package_id", [PKG_A, PKG_B])
@pytest.mark.parametrize("subject_form", ["run_clarification", "gate_entry_id"])
def test_clarification_then_unmodified_approval_succeeds(
    observed: dict[str, Observed], package_id: str, subject_form: str
) -> None:
    item = observed[package_id]
    gate = item.run.gate
    subject = (
        f"RUN-CLARIFICATION:{gate.audit_entry_id}"
        if subject_form == "run_clarification"
        else gate.audit_entry_id
    )
    trail = _fresh_trail(item.trail)
    clarification_id = trail.append(
        AuditEntry(
            kind=AuditEntryKind.HUMAN_CLARIFICATION_REQUEST,
            actor_type="human",
            actor_id="pm.raj",
            recorded_at=NOW,
            package_id=gate.package_id,
            payload={"question": "confirm lead time"},
            subject_entry_id=subject,
        )
    )

    approved = record_human_approval(
        trail, gate, approver_id="pm.raj", approved=True, note="clarified", now=_now
    )

    assert approved.authorization_state is AuthorizationState.HUMAN_APPROVED
    kinds = [e.kind for e in trail.entries()]
    assert kinds == [
        AuditEntryKind.GATE_DECISION,
        AuditEntryKind.HUMAN_CLARIFICATION_REQUEST,
        AuditEntryKind.HUMAN_APPROVAL,
    ]
    assert approved.authorization_entry_ids != (clarification_id,)
    assert trail.verify_chain() is True
    assert HcailAuditTrail.from_entries(trail.entries()).entries() == trail.entries()
    # The shared fixture trail is untouched by the working copy.
    assert len(item.trail) == 1


# ---------------------------------------------------------------------------
# MCP tool surface
# ---------------------------------------------------------------------------


def test_five_mcp_tool_names_unchanged() -> None:
    assert server.TOOL_NAMES == FIVE_TOOL_NAMES

    async def list_names() -> list[str]:
        async with Client(server.mcp) as client:
            return [tool.name for tool in await client.list_tools()]

    assert sorted(asyncio.run(list_names())) == sorted(FIVE_TOOL_NAMES)
