"""Run store tests (task 3.5; Req 8.1-8.10, 9.3-9.10, 15.5, 15.6, 15.10).

Two real deterministic pipeline runs (Package A: ``RECOMMEND_AWARD``; Package B:
``ESCALATE_MANUAL_CHECK``) are executed once per module under strict air-gapped settings with
fixed clocks and fresh audit trails. Every test then builds its own runs from those results
under a different ``run_id`` in a temporary SQLite file, so no test re-runs the pipeline.
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import itertools
import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import aegis_procure.run_store as run_store_module
from aegis_procure.config import AegisSettings
from aegis_procure.pipeline import PackageInputs, PipelineRun, run_procurement_pipeline
from aegis_procure.run_store import (
    DEFAULT_DB_PATH,
    ENV_VAR,
    AuditChainInvalidError,
    InvalidRunError,
    InvalidTransitionError,
    NewRun,
    RunAlreadyExistsError,
    RunNotFoundError,
    RunStore,
    RunValidationError,
    resolve_db_path,
)
from aegis_procure.services.hcail_gate import (
    GATE_ACTOR_ID,
    AuditEntry,
    AuditEntryKind,
    AuthorizationState,
    HcailAuditTrail,
)
from aegis_procure.specialists.llm_adapter import InferenceBackend

DATA = Path(__file__).resolve().parents[1] / "data"
NOW = datetime(2026, 4, 1, 12, 0, tzinfo=UTC)
SETTINGS = AegisSettings(_env_file=None, aegis_mode="airgapped", aegis_airgap_strict=True)
HUMAN = "pm.raj"


# ---------------------------------------------------------------------------
# Shared real pipeline runs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Source:
    run: PipelineRun
    trail: HcailAuditTrail
    envelope: dict[str, Any]


def _execute(package_id: str) -> Source:
    trail = HcailAuditTrail()
    run = asyncio.run(
        run_procurement_pipeline(
            PackageInputs.from_directory(DATA / package_id),
            SETTINGS,
            backend=InferenceBackend.DETERMINISTIC_TEST,
            now=lambda: NOW,
            monotonic=functools.partial(next, itertools.count(0.0, 1.0)),
            audit_trail=trail,
        )
    )
    envelope = {"result": run.result.model_dump(mode="json"), "summary": run.to_summary()}
    return Source(run, trail, envelope)


@pytest.fixture(scope="module")
def award() -> Source:
    source = _execute("package_a_switchgear")
    assert source.run.gate.decision.decision == "RECOMMEND_AWARD"
    return source


@pytest.fixture(scope="module")
def non_award() -> Source:
    source = _execute("package_b_chiller_ood")
    assert source.run.gate.decision.decision != "RECOMMEND_AWARD"
    return source


def make_new_run(source: Source, run_id: str, **overrides: Any) -> NewRun:
    values: dict[str, Any] = {
        "run_id": run_id,
        "package_id": source.run.gate.package_id,
        "mode": "airgapped",
        "llm_backend": "deterministic_test",
        "airgap_enforced": True,
        "created_at": NOW,
        "completed_at": NOW + timedelta(seconds=5),
        "recommended_action": source.run.gate.decision.decision,
        "hallucination_count": 0,
        "latency_ms": 12.5,
        "cost_usd": 0.0,
        "cost_status": "zero_local",
        "result_envelope": source.envelope,
    }
    values.update(overrides)
    return NewRun(**values)


def tick(minutes: int) -> datetime:
    return NOW + timedelta(minutes=minutes)


@pytest.fixture
def store(tmp_path: Path) -> RunStore:
    s = RunStore(tmp_path / "runs.sqlite")
    s.initialize()
    return s


def create(store: RunStore, source: Source, run_id: str = "run-1", **overrides: Any) -> str:
    store.create_run(make_new_run(source, run_id, **overrides), source.trail)
    return run_id


def raw(store: RunStore) -> sqlite3.Connection:
    conn = sqlite3.connect(store.path, isolation_level=None)
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def event_count(store: RunStore, run_id: str) -> int:
    return len(store.audit_events(run_id))


# ---------------------------------------------------------------------------
# Path resolution, schema, constraints
# ---------------------------------------------------------------------------


def test_path_resolution_and_no_filesystem_touch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(ENV_VAR, raising=False)
    assert resolve_db_path() == DEFAULT_DB_PATH
    assert resolve_db_path("  ") == DEFAULT_DB_PATH
    env_path = tmp_path / "from_env" / "env.sqlite"
    monkeypatch.setenv(ENV_VAR, str(env_path))
    assert resolve_db_path() == env_path
    explicit = tmp_path / "explicit.sqlite"
    assert resolve_db_path(explicit) == explicit
    assert resolve_db_path(None, {ENV_VAR: "/x/y.sqlite"}) == Path("/x/y.sqlite")
    assert RunStore().path == env_path
    # Constructing a store creates nothing; initialize() creates the parent and the file.
    assert not env_path.parent.exists()
    s = RunStore()
    assert s.health_check() is False
    s.initialize()
    assert env_path.is_file()
    assert s.health_check() is True
    s.initialize()  # idempotent


def test_schema_objects_exist(store: RunStore) -> None:
    with raw(store) as conn:
        names = {
            (r[0], r[1])
            for r in conn.execute(
                "SELECT type, name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
            )
        }
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert {("table", "runs"), ("table", "audit_events")} <= names
    assert {
        ("trigger", "audit_events_no_update"),
        ("trigger", "audit_events_no_delete"),
        ("trigger", "runs_immutable_record"),
    } <= names
    assert {"idx_runs_created_at", "idx_runs_package", "idx_runs_gate_status"} <= {
        n for t, n in names if t == "index"
    }


_RUN_COLUMNS = (
    "run_id, package_id, mode, llm_backend, airgap_enforced, created_at, completed_at,"
    " gate_status, recommended_action, hallucination_count, latency_ms, cost_usd, cost_status,"
    " result_json, gate_decision_json"
)


def _run_row(**over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "run_id": "r",
        "package_id": "p",
        "mode": "airgapped",
        "llm_backend": "deterministic_test",
        "airgap_enforced": 1,
        "created_at": NOW.isoformat(),
        "completed_at": NOW.isoformat(),
        "gate_status": "PENDING_HUMAN_REVIEW",
        "recommended_action": "RECOMMEND_AWARD",
        "hallucination_count": 0,
        "latency_ms": 1.0,
        "cost_usd": 0.0,
        "cost_status": "zero_local",
        "result_json": "{}",
        "gate_decision_json": "{}",
    }
    row.update(over)
    return row


@pytest.mark.parametrize(
    "bad",
    [
        {"run_id": ""},
        {"package_id": ""},
        {"airgap_enforced": 2},
        {"gate_status": "AWARDED"},
        {"hallucination_count": -1},
        {"latency_ms": -0.1},
        {"cost_usd": -1.0},
        {"cost_status": "free"},
        {"mode": None},
    ],
)
def test_runs_table_constraints_reject_bad_rows(store: RunStore, bad: dict[str, Any]) -> None:
    row = _run_row(**bad)
    with raw(store) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                f"INSERT INTO runs ({_RUN_COLUMNS}) VALUES ({','.join('?' * 15)})",
                tuple(row.values()),
            )
        row = _run_row()
        conn.execute(
            f"INSERT INTO runs ({_RUN_COLUMNS}) VALUES ({','.join('?' * 15)})", tuple(row.values())
        )
        with pytest.raises(sqlite3.IntegrityError):  # primary key
            conn.execute(
                f"INSERT INTO runs ({_RUN_COLUMNS}) VALUES ({','.join('?' * 15)})",
                tuple(row.values()),
            )


def test_audit_events_constraints(store: RunStore, award: Source) -> None:
    create(store, award)
    insert = (
        "INSERT INTO audit_events (run_id, seq, timestamp, actor_type, actor_id, action, notes,"
        " prev_hash, entry_hash, entry_id, package_id, subject_entry_id, payload_json)"
        " VALUES (?, ?, 't', ?, ?, 'a', '', 'p', 'h', 'e', 'pk', NULL, '{}')"
    )
    with raw(store) as conn:
        for args in (
            ("no-such-run", 9, "human", "x"),  # foreign key
            ("run-1", 9, "robot", "x"),  # actor_type
            ("run-1", 9, "human", ""),  # empty actor_id
            ("run-1", -1, "human", "x"),  # negative seq
            ("run-1", 0, "human", "x"),  # primary key (run_id, seq)
        ):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(insert, args)


def test_audit_events_are_append_only(store: RunStore, award: Source) -> None:
    create(store, award)
    with raw(store) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE audit_events SET actor_id = 'evil'")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM audit_events")
    assert store.verify_audit_chain("run-1") is True
    assert event_count(store, "run-1") == 1


@pytest.mark.parametrize(
    "column", ["run_id", "package_id", "created_at", "result_json", "gate_decision_json"]
)
def test_immutable_run_columns_cannot_change(store: RunStore, award: Source, column: str) -> None:
    create(store, award)
    before = store.get_run("run-1")
    with raw(store) as conn:
        value = "run-2" if column == "run_id" else "changed"
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(f"UPDATE runs SET {column} = ?", (value,))
    assert store.get_run("run-1") == before


# ---------------------------------------------------------------------------
# Creation, persistence, queries
# ---------------------------------------------------------------------------


def test_create_run_round_trip_and_restart_persistence(tmp_path: Path, award: Source) -> None:
    path = tmp_path / "nested" / "runs.sqlite"
    first = RunStore(path)
    created = first.create_run(make_new_run(award, "run-1"), award.trail)
    first.close()

    second = RunStore(path)  # a "restarted" process
    loaded = second.get_run("run-1")
    assert loaded == created
    assert loaded is not None
    assert loaded.gate_status == "PENDING_HUMAN_REVIEW"
    assert loaded.human_decision is None
    assert loaded.recommended_vendor_id == award.run.gate.recommended_vendor_id
    assert loaded.gate_decision["decision"] == "RECOMMEND_AWARD"
    assert loaded.gate_decision["audit_entry_id"] == award.run.gate.audit_entry_id
    assert loaded.result == award.envelope
    assert second.audit_events("run-1")[0].entry_id == award.run.gate.audit_entry_id
    assert second.verify_audit_chain("run-1") is True
    assert second.get_run("missing") is None
    assert second.audit_events("missing") == []

    # A decision made through one instance is visible through another.
    second.apply_human_decision("run-1", "APPROVE", HUMAN, "ok", now=tick(1))
    assert RunStore(path).get_run("run-1").gate_status == "APPROVED"  # type: ignore[union-attr]


def test_create_run_audit_rows_mirror_trail(store: RunStore, award: Source) -> None:
    create(store, award)
    events = store.audit_events("run-1")
    entries = award.trail.entries()
    assert [e.entry_id for e in events] == [e.entry_id for e in entries]
    assert events[0].seq == 0
    assert events[0].actor_type == "machine"
    assert events[0].actor_id == GATE_ACTOR_ID
    assert events[0].action == "GATE_DECISION"
    assert events[0].prev_hash == entries[0].previous_hash
    assert events[0].entry_hash == entries[0].entry_hash
    assert "not an award" in events[0].notes
    assert events[0].package_id == award.run.gate.package_id


def test_duplicate_run_id_rejected_without_side_effects(store: RunStore, award: Source) -> None:
    create(store, award)
    with pytest.raises(RunAlreadyExistsError):
        store.create_run(make_new_run(award, "run-1", hallucination_count=7), award.trail)
    assert event_count(store, "run-1") == 1
    run = store.get_run("run-1")
    assert run is not None and run.hallucination_count == 0


def test_create_run_is_atomic_when_a_later_event_insert_fails(
    store: RunStore, award: Source
) -> None:
    trail = HcailAuditTrail.from_entries(award.trail.entries())
    trail.append(
        AuditEntry(
            kind=AuditEntryKind.HUMAN_CLARIFICATION_REQUEST,
            actor_type="human",
            actor_id=HUMAN,
            recorded_at=NOW,
            package_id=award.run.gate.package_id,
            payload={"note": "q"},
            subject_entry_id=award.run.gate.audit_entry_id,
        )
    )
    with raw(store) as conn:
        conn.execute(
            "CREATE TRIGGER boom BEFORE INSERT ON audit_events WHEN NEW.seq = 1"
            " BEGIN SELECT RAISE(ABORT, 'injected'); END"
        )
    with pytest.raises(InvalidRunError):
        store.create_run(make_new_run(award, "run-x"), trail)
    assert store.get_run("run-x") is None
    assert store.audit_events("run-x") == []
    assert store.list_runs() == []


@pytest.mark.parametrize(
    "override",
    [
        {"run_id": " "},
        {"cost_status": "free"},
        {"created_at": datetime(2026, 1, 1)},
        {"result_envelope": {"result": {}}},
        {"result_envelope": {"result": {"x": float("nan")}, "summary": {}}},
    ],
)
def test_invalid_new_run_writes_nothing(
    store: RunStore, award: Source, override: dict[str, Any]
) -> None:
    record = dataclasses.replace(make_new_run(award, "run-1"), **override)
    with pytest.raises(InvalidRunError):
        store.create_run(record, award.trail)
    assert store.list_runs() == []
    with raw(store) as conn:
        assert conn.execute("SELECT count(*) FROM audit_events").fetchone()[0] == 0


def test_trail_package_mismatch_and_empty_trail_rejected(store: RunStore, award: Source) -> None:
    with pytest.raises(InvalidRunError):
        store.create_run(make_new_run(award, "r", package_id="other"), award.trail)
    with pytest.raises(InvalidRunError):
        store.create_run(make_new_run(award, "r"), HcailAuditTrail())
    assert store.list_runs() == []


def test_list_runs_ordering_filters_and_limit(
    store: RunStore, award: Source, non_award: Source
) -> None:
    create(store, award, "a-old", created_at=tick(0))
    create(store, award, "a-new", created_at=tick(10))
    create(store, non_award, "b-mid", created_at=tick(5))
    create(store, award, "a-tie", created_at=tick(10))
    store.apply_human_decision("a-old", "REJECT", HUMAN, "no", now=tick(20))

    assert [r.run_id for r in store.list_runs()] == ["a-new", "a-tie", "b-mid", "a-old"]
    assert [r.run_id for r in store.list_runs(limit=2)] == ["a-new", "a-tie"]
    pkg_b = non_award.run.gate.package_id
    assert [r.run_id for r in store.list_runs(package_id=pkg_b)] == ["b-mid"]
    assert [r.run_id for r in store.list_runs(gate_status="REJECTED")] == ["a-old"]
    assert store.list_runs(package_id=pkg_b, gate_status="REJECTED") == []
    summary = store.list_runs(limit=1)[0]
    assert not hasattr(summary, "result")
    for bad in (0, -1, True, "5"):
        with pytest.raises(ValueError):
            store.list_runs(limit=bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        store.list_runs(gate_status="NOPE")


def test_sql_metacharacters_in_run_id_are_plain_data(store: RunStore, award: Source) -> None:
    nasty = "x'; DROP TABLE runs; --"
    create(store, award, nasty)
    create(store, award, "normal")
    assert store.get_run(nasty) is not None
    assert store.get_run("x' OR '1'='1") is None
    assert store.get_run("%") is None
    assert store.audit_events("normal' OR '1'='1") == []
    store.apply_human_decision(nasty, "APPROVE", HUMAN, "n'; DELETE FROM runs; --", now=tick(1))
    store.apply_final_authorization(nasty, "a'; --", "n", now=tick(2))
    assert store.verify_audit_chain(nasty) is True
    assert {r.run_id for r in store.list_runs()} == {nasty, "normal"}
    assert store.get_run("normal").gate_status == "PENDING_HUMAN_REVIEW"  # type: ignore[union-attr]
    assert store.list_runs(package_id="p' OR '1'='1") == []
    with pytest.raises(RunNotFoundError):
        store.apply_human_decision("nope' OR '1'='1", "APPROVE", HUMAN, "n")


# ---------------------------------------------------------------------------
# Human decisions and the state machine
# ---------------------------------------------------------------------------

_STATUS = {
    "APPROVE": "APPROVED",
    "REJECT": "REJECTED",
    "REQUEST_CLARIFICATION": "CLARIFICATION_REQUESTED",
}
_STATE = {
    "APPROVE": AuthorizationState.HUMAN_APPROVED,
    "REJECT": AuthorizationState.HUMAN_REJECTED,
    "REQUEST_CLARIFICATION": AuthorizationState.MACHINE_RECOMMENDATION,
}


@pytest.mark.parametrize("decision", list(_STATUS))
def test_decision_from_pending(store: RunStore, award: Source, decision: str) -> None:
    create(store, award)
    before = store.get_run("run-1")
    assert before is not None
    result = store.apply_human_decision(
        "run-1", decision, f"  {HUMAN} ", " looks fine ", now=tick(1)
    )

    assert result.run.gate_status == _STATUS[decision]
    assert result.authorization_state is _STATE[decision]
    assert store.authorization_state("run-1") is _STATE[decision]
    assert result.event.seq == 1
    assert result.event.actor_type == "human"
    assert result.event.actor_id == HUMAN
    assert result.event.notes == "looks fine"
    assert result.event.timestamp == tick(1)
    assert result.run.human_decision is not None
    assert result.run.human_decision["decision"] == decision
    assert result.run.human_decision["reviewer"] == HUMAN
    assert result.run.human_decision["notes"] == "looks fine"
    assert result.run.human_decision["audit_entry_id"] == result.event.entry_id
    # The machine recommendation snapshot and the envelope are untouched.
    assert result.run.result == before.result
    assert result.run.gate_decision == before.gate_decision
    assert result.run.recommended_action == before.recommended_action
    assert store.verify_audit_chain("run-1") is True
    assert event_count(store, "run-1") == 2


def test_event_hash_links_to_gate_entry(store: RunStore, award: Source) -> None:
    create(store, award)
    result = store.apply_human_decision("run-1", "APPROVE", HUMAN, "ok", now=tick(1))
    gate_event = store.audit_events("run-1")[0]
    assert result.event.prev_hash == gate_event.entry_hash
    assert result.event.subject_entry_id == gate_event.entry_id
    assert result.event.action == "HUMAN_APPROVAL"


def test_repeated_clarification_then_approve(store: RunStore, award: Source) -> None:
    create(store, award)
    for i in range(3):
        result = store.apply_human_decision(
            "run-1", "REQUEST_CLARIFICATION", HUMAN, f"question {i}", now=tick(i + 1)
        )
        assert result.run.gate_status == "CLARIFICATION_REQUESTED"
        assert result.run.human_decision["notes"] == f"question {i}"  # type: ignore[index]
        assert store.verify_audit_chain("run-1") is True
    assert event_count(store, "run-1") == 4
    assert store.authorization_state("run-1") is AuthorizationState.MACHINE_RECOMMENDATION

    approved = store.apply_human_decision("run-1", "APPROVE", HUMAN, "clarified", now=tick(9))
    assert approved.run.gate_status == "APPROVED"
    assert event_count(store, "run-1") == 5
    assert [e.seq for e in store.audit_events("run-1")] == [0, 1, 2, 3, 4]
    assert store.verify_audit_chain("run-1") is True


def test_clarification_then_reject(store: RunStore, award: Source) -> None:
    create(store, award)
    store.apply_human_decision("run-1", "REQUEST_CLARIFICATION", HUMAN, "q", now=tick(1))
    rejected = store.apply_human_decision("run-1", "REJECT", HUMAN, "no", now=tick(2))
    assert rejected.run.gate_status == "REJECTED"
    assert rejected.authorization_state is AuthorizationState.HUMAN_REJECTED
    assert store.verify_audit_chain("run-1") is True


@pytest.mark.parametrize("terminal", ["APPROVE", "REJECT"])
@pytest.mark.parametrize("again", ["APPROVE", "REJECT", "REQUEST_CLARIFICATION"])
def test_terminal_states_refuse_further_decisions(
    store: RunStore, award: Source, terminal: str, again: str
) -> None:
    create(store, award)
    store.apply_human_decision("run-1", terminal, HUMAN, "final", now=tick(1))
    before = (store.get_run("run-1"), store.audit_events("run-1"))
    with pytest.raises(InvalidTransitionError):
        store.apply_human_decision("run-1", again, "other.person", "again", now=tick(2))
    assert (store.get_run("run-1"), store.audit_events("run-1")) == before
    assert store.verify_audit_chain("run-1") is True


def test_non_award_run_can_be_reviewed(store: RunStore, non_award: Source) -> None:
    create(store, non_award, "b-1")
    result = store.apply_human_decision("b-1", "REJECT", HUMAN, "escalation confirmed", now=tick(1))
    assert result.run.gate_status == "REJECTED"
    assert store.verify_audit_chain("b-1") is True


@pytest.mark.parametrize(
    ("decision", "reviewer", "notes"),
    [
        ("DELETE", HUMAN, "n"),
        ("approve", HUMAN, "n"),
        ("APPROVE", "", "n"),
        ("APPROVE", "   ", "n"),
        ("APPROVE", GATE_ACTOR_ID, "n"),
        ("APPROVE", GATE_ACTOR_ID.upper(), "n"),
        ("APPROVE", "x" * 129, "n"),
        ("APPROVE", HUMAN, ""),
        ("APPROVE", HUMAN, "  "),
        ("APPROVE", HUMAN, "n" * 2001),
        ("APPROVE", None, "n"),
        ("APPROVE", HUMAN, None),
    ],
)
def test_invalid_decision_input_is_rejected_without_writes(
    store: RunStore, award: Source, decision: str, reviewer: Any, notes: Any
) -> None:
    create(store, award)
    with pytest.raises(RunValidationError):
        store.apply_human_decision("run-1", decision, reviewer, notes, now=tick(1))
    assert store.get_run("run-1").gate_status == "PENDING_HUMAN_REVIEW"  # type: ignore[union-attr]
    assert event_count(store, "run-1") == 1


def test_naive_clock_rejected_and_boundary_lengths_accepted(store: RunStore, award: Source) -> None:
    create(store, award)
    with pytest.raises(RunValidationError):
        store.apply_human_decision("run-1", "APPROVE", HUMAN, "n", now=datetime(2026, 1, 1))
    result = store.apply_human_decision(
        "run-1", "APPROVE", "x" * 128, "n" * 2000, now=lambda: tick(1)
    )
    assert result.run.gate_status == "APPROVED"


def test_unknown_run_raises_not_found(store: RunStore) -> None:
    with pytest.raises(RunNotFoundError):
        store.apply_human_decision("ghost", "APPROVE", HUMAN, "n")
    with pytest.raises(RunNotFoundError):
        store.apply_final_authorization("ghost", HUMAN, "n")
    assert store.authorization_state("ghost") is None
    assert store.verify_audit_chain("ghost") is False


def test_decision_rolls_back_when_failure_follows_event_insert(
    store: RunStore, award: Source
) -> None:
    create(store, award)
    before = (store.get_run("run-1"), store.audit_events("run-1"))
    with raw(store) as conn:
        conn.execute(
            "CREATE TRIGGER boom BEFORE UPDATE ON runs"
            " BEGIN SELECT RAISE(ABORT, 'injected failure'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="injected failure"):
        store.apply_human_decision("run-1", "APPROVE", HUMAN, "ok", now=tick(1))
    # The event insert preceded the failing update; neither may persist.
    assert (store.get_run("run-1"), store.audit_events("run-1")) == before
    assert store.verify_audit_chain("run-1") is True

    with raw(store) as conn:
        conn.execute("DROP TRIGGER boom")
    assert (
        store.apply_human_decision("run-1", "APPROVE", HUMAN, "ok", now=tick(1)).run.gate_status
        == "APPROVED"
    )
    assert event_count(store, "run-1") == 2


def test_decision_rolls_back_when_post_write_verification_fails(
    store: RunStore, award: Source, monkeypatch: pytest.MonkeyPatch
) -> None:
    create(store, award)
    before = (store.get_run("run-1"), store.audit_events("run-1"))

    def fail(*_args: object) -> None:
        raise AuditChainInvalidError("injected")

    monkeypatch.setattr(run_store_module, "_require_valid_after_write", fail)
    with pytest.raises(AuditChainInvalidError):
        store.apply_human_decision("run-1", "REJECT", HUMAN, "no", now=tick(1))
    assert (store.get_run("run-1"), store.audit_events("run-1")) == before


def test_final_authorization_rolls_back_on_failure(store: RunStore, award: Source) -> None:
    create(store, award)
    store.apply_human_decision("run-1", "APPROVE", HUMAN, "ok", now=tick(1))
    before = (store.get_run("run-1"), store.audit_events("run-1"))
    with raw(store) as conn:
        conn.execute(
            "CREATE TRIGGER boom BEFORE UPDATE ON runs"
            " BEGIN SELECT RAISE(ABORT, 'injected failure'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        store.apply_final_authorization("run-1", "dir.chen", "go", now=tick(2))
    assert (store.get_run("run-1"), store.audit_events("run-1")) == before
    assert store.authorization_state("run-1") is AuthorizationState.HUMAN_APPROVED


# ---------------------------------------------------------------------------
# Final authorization
# ---------------------------------------------------------------------------


def test_approve_then_authorize_succeeds(store: RunStore, award: Source) -> None:
    create(store, award)
    store.apply_human_decision("run-1", "APPROVE", HUMAN, "approved by PM", now=tick(1))
    before = store.get_run("run-1")
    assert before is not None
    result = store.apply_final_authorization(
        "run-1", " dir.chen ", " budget confirmed ", now=tick(2)
    )

    assert result.authorization_state is AuthorizationState.FINAL_AUTHORIZED
    assert store.authorization_state("run-1") is AuthorizationState.FINAL_AUTHORIZED
    assert result.run.gate_status == "APPROVED"
    assert result.event.action == "FINAL_AUTHORIZATION"
    assert result.event.actor_type == "human"
    assert result.event.actor_id == "dir.chen"
    assert result.event.seq == 2
    assert result.event.notes == ""  # the helper takes no note; the column must stay empty
    assert result.event.payload["authorized_vendor_id"] == award.run.gate.recommended_vendor_id
    assert event_count(store, "run-1") == 3
    assert store.verify_audit_chain("run-1") is True
    # Gate snapshot and envelope are unchanged.
    assert result.run.result == before.result
    assert result.run.gate_decision == before.gate_decision


def test_final_authorization_notes_stored_in_human_decision_json(
    store: RunStore, award: Source
) -> None:
    create(store, award)
    store.apply_human_decision("run-1", "APPROVE", HUMAN, "approved by PM", now=tick(1))
    store.apply_final_authorization("run-1", "dir.chen", "budget confirmed", now=tick(2))
    human = store.get_run("run-1").human_decision  # type: ignore[union-attr]
    assert human is not None
    # The earlier approval record is preserved next to the authorization.
    assert human["decision"] == "APPROVE"
    assert human["notes"] == "approved by PM"
    final = human["final_authorization"]
    assert final["authorizer"] == "dir.chen"
    assert final["notes"] == "budget confirmed"
    assert final["authorized_at"] == tick(2).isoformat()
    assert final["authorized_vendor_id"] == award.run.gate.recommended_vendor_id
    assert final["audit_entry_id"] == store.audit_events("run-1")[-1].entry_id
    with raw(store) as conn:
        stored = json.loads(conn.execute("SELECT human_decision_json FROM runs").fetchone()[0])
    assert stored["final_authorization"]["notes"] == "budget confirmed"


def test_authorization_state_progression(store: RunStore, award: Source) -> None:
    create(store, award)
    assert store.authorization_state("run-1") is AuthorizationState.MACHINE_RECOMMENDATION
    store.apply_human_decision("run-1", "REQUEST_CLARIFICATION", HUMAN, "q", now=tick(1))
    assert store.authorization_state("run-1") is AuthorizationState.MACHINE_RECOMMENDATION
    store.apply_human_decision("run-1", "APPROVE", HUMAN, "ok", now=tick(2))
    assert store.authorization_state("run-1") is AuthorizationState.HUMAN_APPROVED
    store.apply_final_authorization("run-1", "dir.chen", "go", now=tick(3))
    assert store.authorization_state("run-1") is AuthorizationState.FINAL_AUTHORIZED
    assert store.verify_audit_chain("run-1") is True


def test_authorize_refused_while_pending(store: RunStore, award: Source) -> None:
    create(store, award)
    with pytest.raises(InvalidTransitionError):
        store.apply_final_authorization("run-1", "dir.chen", "go", now=tick(1))
    assert event_count(store, "run-1") == 1


def test_authorize_refused_after_rejection(store: RunStore, award: Source) -> None:
    create(store, award)
    store.apply_human_decision("run-1", "REJECT", HUMAN, "no", now=tick(1))
    with pytest.raises(InvalidTransitionError):
        store.apply_final_authorization("run-1", "dir.chen", "go", now=tick(2))
    assert event_count(store, "run-1") == 2
    assert store.authorization_state("run-1") is AuthorizationState.HUMAN_REJECTED


def test_authorize_refused_while_clarification_requested(store: RunStore, award: Source) -> None:
    create(store, award)
    store.apply_human_decision("run-1", "REQUEST_CLARIFICATION", HUMAN, "q", now=tick(1))
    with pytest.raises(InvalidTransitionError):
        store.apply_final_authorization("run-1", "dir.chen", "go", now=tick(2))
    assert event_count(store, "run-1") == 2


def test_authorize_refused_when_already_authorized(store: RunStore, award: Source) -> None:
    create(store, award)
    store.apply_human_decision("run-1", "APPROVE", HUMAN, "ok", now=tick(1))
    store.apply_final_authorization("run-1", "dir.chen", "go", now=tick(2))
    before = (store.get_run("run-1"), store.audit_events("run-1"))
    with pytest.raises(InvalidTransitionError, match="already authorized"):
        store.apply_final_authorization("run-1", "dir.other", "again", now=tick(3))
    assert (store.get_run("run-1"), store.audit_events("run-1")) == before
    # An authorized (approved) run is terminal for human decisions too.
    with pytest.raises(InvalidTransitionError):
        store.apply_human_decision("run-1", "REJECT", HUMAN, "late", now=tick(4))


def test_authorize_refused_for_non_award_decision(store: RunStore, non_award: Source) -> None:
    create(store, non_award, "b-1")
    store.apply_human_decision("b-1", "APPROVE", HUMAN, "ok", now=tick(1))
    with pytest.raises(InvalidTransitionError, match="RECOMMEND_AWARD"):
        store.apply_final_authorization("b-1", "dir.chen", "go", now=tick(2))
    assert event_count(store, "b-1") == 2
    assert store.verify_audit_chain("b-1") is True


def test_authorize_refused_for_award_without_recommended_vendor(
    store: RunStore, award: Source
) -> None:
    """A RECOMMEND_AWARD whose snapshot names no vendor is not authorizable."""
    create(store, award)
    store.apply_human_decision("run-1", "APPROVE", HUMAN, "ok", now=tick(1))
    with raw(store) as conn:
        conn.execute("DROP TRIGGER runs_immutable_record")
        snapshot = json.loads(conn.execute("SELECT gate_decision_json FROM runs").fetchone()[0])
        snapshot["recommended_vendor_id"] = None
        conn.execute("UPDATE runs SET gate_decision_json = ?", (json.dumps(snapshot),))
    with pytest.raises(InvalidTransitionError):
        store.apply_final_authorization("run-1", "dir.chen", "go", now=tick(2))


def test_authorize_input_validation(store: RunStore, award: Source) -> None:
    create(store, award)
    store.apply_human_decision("run-1", "APPROVE", HUMAN, "ok", now=tick(1))
    for authorizer, notes in (
        ("", "n"),
        (GATE_ACTOR_ID, "n"),
        ("dir.chen", ""),
        ("dir.chen", "n" * 2001),
    ):
        with pytest.raises(RunValidationError):
            store.apply_final_authorization("run-1", authorizer, notes, now=tick(2))
    assert event_count(store, "run-1") == 2


# ---------------------------------------------------------------------------
# Chain verification and tampering
# ---------------------------------------------------------------------------


def _decided_run(store: RunStore, source: Source) -> str:
    """A run with a clarification and an approval (three events)."""
    run_id = create(store, source)
    store.apply_human_decision(run_id, "REQUEST_CLARIFICATION", HUMAN, "q", now=tick(1))
    store.apply_human_decision(run_id, "APPROVE", HUMAN, "ok", now=tick(2))
    assert store.verify_audit_chain(run_id) is True
    return run_id


def _edit_payload(conn: sqlite3.Connection) -> None:
    payload = json.loads(
        conn.execute("SELECT payload_json FROM audit_events WHERE seq = 1").fetchone()[0]
    )
    payload["note"] = "tampered"
    conn.execute(
        "UPDATE audit_events SET payload_json = ? WHERE seq = 1",
        (json.dumps(payload, sort_keys=True, separators=(",", ":")),),
    )


def _swap_seq(conn: sqlite3.Connection) -> None:
    conn.execute("UPDATE audit_events SET seq = 99 WHERE seq = 1")
    conn.execute("UPDATE audit_events SET seq = 1 WHERE seq = 2")
    conn.execute("UPDATE audit_events SET seq = 2 WHERE seq = 99")


award_vendor_marker = "VEND-APEX-001"
_TAMPERS = {
    "payload": _edit_payload,
    "gate_payload": lambda c: c.execute(
        "UPDATE audit_events SET payload_json = replace(payload_json, ?, ?) WHERE seq = 0",
        (award_vendor_marker, "VEND-FORGED"),
    ),
    "entry_hash": lambda c: c.execute(
        "UPDATE audit_events SET entry_hash = ? WHERE seq = 1", ("f" * 64,)
    ),
    "prev_hash": lambda c: c.execute(
        "UPDATE audit_events SET prev_hash = ? WHERE seq = 2", ("0" * 64,)
    ),
    "actor_id": lambda c: c.execute("UPDATE audit_events SET actor_id = 'mallory' WHERE seq = 2"),
    "actor_type": lambda c: c.execute(
        "UPDATE audit_events SET actor_type = 'machine' WHERE seq = 2"
    ),
    "action": lambda c: c.execute(
        "UPDATE audit_events SET action = 'HUMAN_REJECTION' WHERE seq = 2"
    ),
    "unknown_action": lambda c: c.execute("UPDATE audit_events SET action = 'BOGUS' WHERE seq = 2"),
    "timestamp": lambda c: c.execute(
        "UPDATE audit_events SET timestamp = ? WHERE seq = 2",
        ((tick(2) + timedelta(hours=1)).isoformat(),),
    ),
    "notes": lambda c: c.execute("UPDATE audit_events SET notes = 'forged' WHERE seq = 2"),
    "machine_notes": lambda c: c.execute("UPDATE audit_events SET notes = 'x' WHERE seq = 0"),
    "seq_gap": lambda c: c.execute("UPDATE audit_events SET seq = 7 WHERE seq = 2"),
    "seq_swap": _swap_seq,
    "package_id": lambda c: c.execute("UPDATE audit_events SET package_id = 'other' WHERE seq = 2"),
    "delete_last": lambda c: c.execute("DELETE FROM audit_events WHERE seq = 2"),
    "delete_middle": lambda c: c.execute("DELETE FROM audit_events WHERE seq = 1"),
    "delete_first": lambda c: c.execute("DELETE FROM audit_events WHERE seq = 0"),
    "delete_all": lambda c: c.execute("DELETE FROM audit_events"),
    "gate_status": lambda c: c.execute("UPDATE runs SET gate_status = 'REJECTED'"),
    "gate_status_pending": lambda c: c.execute(
        "UPDATE runs SET gate_status = 'PENDING_HUMAN_REVIEW'"
    ),
}


@pytest.mark.parametrize("name", list(_TAMPERS))
def test_tampering_breaks_chain_verification(store: RunStore, award: Source, name: str) -> None:
    run_id = _decided_run(store, award)
    with raw(store) as conn:
        for trigger in ("audit_events_no_update", "audit_events_no_delete"):
            conn.execute(f"DROP TRIGGER {trigger}")
        _TAMPERS[name](conn)
    assert store.verify_audit_chain(run_id) is False


def test_tampered_chain_blocks_decisions(store: RunStore, award: Source) -> None:
    run_id = create(store, award)
    with raw(store) as conn:
        conn.execute("DROP TRIGGER audit_events_no_update")
        conn.execute("UPDATE audit_events SET entry_hash = ?", ("a" * 64,))
    for call in (
        lambda: store.apply_human_decision(run_id, "APPROVE", HUMAN, "ok", now=tick(1)),
        lambda: store.apply_final_authorization(run_id, "dir.chen", "go", now=tick(1)),
    ):
        with pytest.raises(AuditChainInvalidError):
            call()
    assert event_count(store, run_id) == 1
    assert store.get_run(run_id).gate_status == "PENDING_HUMAN_REVIEW"  # type: ignore[union-attr]


def test_final_authorization_for_wrong_vendor_fails_verification(
    store: RunStore, award: Source
) -> None:
    """A FINAL_AUTHORIZATION on a snapshot that is not an award does not verify."""
    run_id = create(store, award)
    store.apply_human_decision(run_id, "APPROVE", HUMAN, "ok", now=tick(1))
    store.apply_final_authorization(run_id, "dir.chen", "go", now=tick(2))
    assert store.verify_audit_chain(run_id) is True
    # Rebuild the gate entry's view: the snapshot is only consulted via the gate entry payload,
    # so rewriting that entry (hash included) is what an attacker would need; breaking the hash
    # alone must already fail.
    with raw(store) as conn:
        conn.execute("DROP TRIGGER audit_events_no_update")
        conn.execute(
            "UPDATE audit_events SET payload_json = replace(payload_json, ?, 'VEND-OTHER')"
            " WHERE seq = 2",
            (award.run.gate.recommended_vendor_id,),
        )
    assert store.verify_audit_chain(run_id) is False


def test_chain_valid_on_fresh_non_award_run(store: RunStore, non_award: Source) -> None:
    create(store, non_award, "b-1")
    assert store.verify_audit_chain("b-1") is True
    assert store.authorization_state("b-1") is AuthorizationState.MACHINE_RECOMMENDATION


def test_two_runs_share_a_database_independently(store: RunStore, award: Source) -> None:
    create(store, award, "run-1")
    create(store, award, "run-2")
    store.apply_human_decision("run-1", "APPROVE", HUMAN, "ok", now=tick(1))
    assert store.get_run("run-2").gate_status == "PENDING_HUMAN_REVIEW"  # type: ignore[union-attr]
    assert event_count(store, "run-2") == 1
    assert store.verify_audit_chain("run-1") is True
    assert store.verify_audit_chain("run-2") is True


def test_dataclass_records_are_frozen(store: RunStore, award: Source) -> None:
    create(store, award)
    run = store.get_run("run-1")
    assert run is not None
    with pytest.raises(dataclasses.FrozenInstanceError):
        run.gate_status = "APPROVED"  # type: ignore[misc]
