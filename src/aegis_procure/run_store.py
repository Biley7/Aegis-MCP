"""Persistent run store: SQLite ``runs`` plus an append-only ``audit_events`` table.

This module holds the storage layer only (schema, path resolution, connection handling and
integrity triggers). Run creation, queries, chain verification and the human-decision
transactions extend :class:`RunStore` in later tasks, using the two context managers
defined here:

* :meth:`RunStore._connect` for reads (a short-lived connection, closed on exit).
* :meth:`RunStore._write_transaction` for state changes (``BEGIN IMMEDIATE``, commit on
  success, rollback on any exception, so a gate state change can never exist without its
  audit event).

Design rules (see ``design.md`` section 3):

* The path is the constructor argument, else ``AEGIS_RUN_STORE_PATH``, else
  ``<repo>/data/aegis_runs.sqlite``. Constructing a store never touches the filesystem.
* Every public method opens its own short-lived connection (WAL, ``foreign_keys=ON``,
  ``busy_timeout``), so a second :class:`RunStore` on the same file sees committed data.
* Every statement that carries a caller-supplied value is parameterized.
* This module computes no hashes. Hash chaining belongs to the Spec 2 H-CAIL helpers
  (``services/hcail_gate.py``); rows here only persist their output.
* Nothing here is specific to a package or vendor, and no LLM SDK is imported.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from aegis_procure.contracts import HcailGateDecision
from aegis_procure.services.hcail_gate import (
    GATE_ACTOR_ID,
    RECOMMEND_AWARD,
    AuditEntry,
    AuditEntryKind,
    AuthorizationError,
    AuthorizationState,
    ChainedAuditEntry,
    GateInputError,
    GateOutcome,
    HcailAuditTrail,
    record_final_authorization,
    record_human_approval,
)

__all__ = [
    "AUDIT_ACTOR_TYPES",
    "COST_STATUSES",
    "DEFAULT_DB_PATH",
    "ENV_VAR",
    "GATE_STATUSES",
    "HUMAN_DECISIONS",
    "AuditChainInvalidError",
    "AuditEventRecord",
    "DecisionResult",
    "InvalidRunError",
    "InvalidTransitionError",
    "NewRun",
    "RunAlreadyExistsError",
    "RunNotFoundError",
    "RunRecord",
    "RunStore",
    "RunStoreError",
    "RunSummary",
    "RunValidationError",
    "derive_authorization_state",
    "derive_gate_status",
    "resolve_db_path",
]

ENV_VAR: Final = "AEGIS_RUN_STORE_PATH"

#: ``<repo>/src/aegis_procure/run_store.py`` -> ``<repo>/data/aegis_runs.sqlite``.
DEFAULT_DB_PATH: Final = Path(__file__).resolve().parents[2] / "data" / "aegis_runs.sqlite"

GATE_STATUSES: Final = (
    "PENDING_HUMAN_REVIEW",
    "APPROVED",
    "REJECTED",
    "CLARIFICATION_REQUESTED",
)
AUDIT_ACTOR_TYPES: Final = ("machine", "human")
COST_STATUSES: Final = ("zero_local", "computed", "unknown")

#: Seconds SQLite waits on a locked database before raising ``OperationalError``.
BUSY_TIMEOUT_MS: Final = 5000


class RunStoreError(RuntimeError):
    """Base class for run store failures."""


class InvalidRunError(RunStoreError, ValueError):
    """A run or its audit trail is malformed (nothing was written)."""


class RunAlreadyExistsError(RunStoreError):
    """A run with the same ``run_id`` is already stored (nothing was written)."""


class RunNotFoundError(RunStoreError):
    """No run with this ``run_id`` exists (API: 404 ``RUN_NOT_FOUND``)."""


class InvalidTransitionError(RunStoreError):
    """The gate state machine forbids this decision (API: 409 ``INVALID_GATE_TRANSITION``)."""


class AuditChainInvalidError(RunStoreError):
    """The stored audit chain does not verify (API: 409 ``AUDIT_CHAIN_INVALID``)."""


class RunValidationError(RunStoreError, ValueError):
    """Invalid reviewer, authorizer, notes or decision (API: 422 ``VALIDATION_ERROR``)."""


#: Accepted values of ``apply_human_decision(decision=...)``.
HUMAN_DECISIONS: Final = ("APPROVE", "REJECT", "REQUEST_CLARIFICATION")
_STATUS_BY_DECISION: Final = {
    "APPROVE": "APPROVED",
    "REJECT": "REJECTED",
    "REQUEST_CLARIFICATION": "CLARIFICATION_REQUESTED",
}
_MAX_ACTOR_LEN: Final = 128
_MAX_NOTES_LEN: Final = 2000


@dataclass(frozen=True)
class DecisionResult:
    """Outcome of a committed human decision or final authorization."""

    run: RunRecord
    event: AuditEventRecord
    authorization_state: AuthorizationState


@dataclass(frozen=True)
class NewRun:
    """Input for :meth:`RunStore.create_run`: plain values, no pipeline objects.

    ``result_envelope`` is the ``PipelineToolResult``-shaped JSON object
    ``{"result": ..., "summary": ...}``. Timestamps must be timezone-aware.
    ``notes`` is accepted for compatibility but ignored: the machine audit row always carries
    the deterministic note from :func:`_machine_note`, because the note is not part of the
    hashed body and :meth:`RunStore.verify_audit_chain` can only check what it can derive.
    """

    run_id: str
    package_id: str
    mode: str
    llm_backend: str
    airgap_enforced: bool
    created_at: datetime
    completed_at: datetime
    recommended_action: str
    hallucination_count: int
    latency_ms: float
    cost_usd: float
    cost_status: str
    result_envelope: Mapping[str, Any]
    notes: str | None = None


@dataclass(frozen=True)
class RunSummary:
    """A run without its large JSON bodies (for listings)."""

    run_id: str
    package_id: str
    mode: str
    llm_backend: str
    airgap_enforced: bool
    created_at: datetime
    completed_at: datetime
    gate_status: str
    recommended_action: str
    recommended_vendor_id: str | None
    hallucination_count: int
    latency_ms: float
    cost_usd: float
    cost_status: str


@dataclass(frozen=True, kw_only=True)
class RunRecord(RunSummary):
    """A stored run with its envelope, machine recommendation snapshot and human decision."""

    result: Mapping[str, Any]
    gate_decision: Mapping[str, Any]
    human_decision: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class AuditEventRecord:
    """One persisted audit row (a sealed ``ChainedAuditEntry`` plus its run)."""

    run_id: str
    seq: int
    timestamp: datetime
    actor_type: str
    actor_id: str
    action: str
    notes: str
    prev_hash: str
    entry_hash: str
    entry_id: str
    package_id: str
    subject_entry_id: str | None
    payload: Mapping[str, Any]


def resolve_db_path(
    path: Path | str | None = None, environ: Mapping[str, str] | None = None
) -> Path:
    """Return the database path: explicit argument, else ``AEGIS_RUN_STORE_PATH``, else default."""
    if path is not None and str(path).strip():
        return Path(path).expanduser()
    env = os.environ if environ is None else environ
    from_env = env.get(ENV_VAR, "").strip()
    if from_env:
        return Path(from_env).expanduser()
    return DEFAULT_DB_PATH


def _sql_in(values: tuple[str, ...]) -> str:
    """Render fixed module constants as an SQL ``IN`` list (never used with caller input)."""
    return ", ".join("'" + value.replace("'", "''") + "'" for value in values)


_SCHEMA_STATEMENTS: Final[tuple[str, ...]] = (
    f"""
    CREATE TABLE IF NOT EXISTS runs (
        run_id TEXT PRIMARY KEY NOT NULL CHECK (length(run_id) > 0),
        package_id TEXT NOT NULL CHECK (length(package_id) > 0),
        mode TEXT NOT NULL,
        llm_backend TEXT NOT NULL,
        airgap_enforced INTEGER NOT NULL CHECK (airgap_enforced IN (0, 1)),
        created_at TEXT NOT NULL,
        completed_at TEXT NOT NULL,
        gate_status TEXT NOT NULL CHECK (gate_status IN ({_sql_in(GATE_STATUSES)})),
        recommended_action TEXT NOT NULL,
        hallucination_count INTEGER NOT NULL CHECK (hallucination_count >= 0),
        latency_ms REAL NOT NULL CHECK (latency_ms >= 0),
        cost_usd REAL NOT NULL CHECK (cost_usd >= 0),
        cost_status TEXT NOT NULL CHECK (cost_status IN ({_sql_in(COST_STATUSES)})),
        result_json TEXT NOT NULL,
        gate_decision_json TEXT NOT NULL,
        human_decision_json TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_runs_created_at ON runs (created_at DESC, run_id)",
    "CREATE INDEX IF NOT EXISTS idx_runs_package ON runs (package_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_runs_gate_status ON runs (gate_status, created_at DESC)",
    f"""
    CREATE TABLE IF NOT EXISTS audit_events (
        run_id TEXT NOT NULL REFERENCES runs (run_id),
        seq INTEGER NOT NULL CHECK (seq >= 0),
        timestamp TEXT NOT NULL,
        actor_type TEXT NOT NULL CHECK (actor_type IN ({_sql_in(AUDIT_ACTOR_TYPES)})),
        actor_id TEXT NOT NULL CHECK (length(actor_id) > 0),
        action TEXT NOT NULL CHECK (length(action) > 0),
        notes TEXT NOT NULL,
        prev_hash TEXT NOT NULL,
        entry_hash TEXT NOT NULL,
        entry_id TEXT NOT NULL CHECK (length(entry_id) > 0),
        package_id TEXT NOT NULL,
        subject_entry_id TEXT,
        payload_json TEXT NOT NULL,
        PRIMARY KEY (run_id, seq)
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS audit_events_no_update
    BEFORE UPDATE ON audit_events
    BEGIN
        SELECT RAISE(ABORT, 'audit_events is append-only: UPDATE rejected');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS audit_events_no_delete
    BEFORE DELETE ON audit_events
    BEGIN
        SELECT RAISE(ABORT, 'audit_events is append-only: DELETE rejected');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS runs_immutable_record
    BEFORE UPDATE ON runs
    WHEN OLD.run_id IS NOT NEW.run_id
        OR OLD.created_at IS NOT NEW.created_at
        OR OLD.package_id IS NOT NEW.package_id
        OR OLD.result_json IS NOT NEW.result_json
        OR OLD.gate_decision_json IS NOT NEW.gate_decision_json
    BEGIN
        SELECT RAISE(ABORT, 'runs: immutable column change rejected');
    END
    """,
)


class RunStore:
    """SQLite-backed store for pipeline runs and their hash-chained audit events."""

    def __init__(self, path: Path | str | None = None) -> None:
        self._path: Final[Path] = resolve_db_path(path)
        self._initialized = False

    @property
    def path(self) -> Path:
        return self._path

    # ------------------------------------------------------------------ connections

    def _open(self) -> sqlite3.Connection:
        """Open one configured connection. Autocommit mode; transactions are explicit."""
        conn = sqlite3.connect(
            self._path,
            timeout=BUSY_TIMEOUT_MS / 1000,
            isolation_level=None,
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
        except BaseException:
            conn.close()
            raise
        return conn

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Yield a short-lived connection and always close it."""
        conn = self._open()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _write_transaction(self) -> Iterator[sqlite3.Connection]:
        """Yield a connection inside ``BEGIN IMMEDIATE``; commit on success, else roll back."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")

    # ------------------------------------------------------------------- lifecycle

    def initialize(self) -> None:
        """Create the parent directory, tables, indexes and triggers. Safe to call repeatedly."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._write_transaction() as conn:
            for statement in _SCHEMA_STATEMENTS:
                conn.execute(statement)
        self._initialized = True

    def close(self) -> None:
        """Mark the store closed. Connections are per call, so nothing is held open.

        Idempotent. A later :meth:`initialize` (or any query) opens fresh connections.
        """
        self._initialized = False

    def health_check(self) -> bool:
        """Return True when the database is readable and the schema is present."""
        if not self._path.is_file():
            return False
        try:
            with self._connect() as conn:
                tables = {
                    row["name"]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN (?, ?)",
                        ("runs", "audit_events"),
                    )
                }
                conn.execute("SELECT 1 FROM runs LIMIT 1").fetchall()
        except (sqlite3.Error, OSError):
            return False
        return tables == {"runs", "audit_events"}

    # --------------------------------------------------------------- run creation

    def _ensure_initialized(self) -> None:
        if not self._initialized or not self._path.is_file():
            self.initialize()

    def create_run(self, record: NewRun, trail: HcailAuditTrail) -> RunRecord:
        """Persist a run, its immutable machine recommendation and every audit entry.

        One ``BEGIN IMMEDIATE`` transaction inserts the run (``PENDING_HUMAN_REVIEW``) and one
        ``audit_events`` row per entry of ``trail``; any failure rolls everything back.
        """
        gate_entry = _validate_new_run(record, trail)
        entries = trail.entries()
        gate_payload = gate_entry.payload
        decision = gate_payload["decision"]["decision"]
        gate_snapshot = {
            "decision": decision,
            "recommended_vendor_id": gate_payload.get("recommended_vendor_id"),
            "authorization_state": gate_payload.get("authorization_state"),
            "audit_entry_id": gate_entry.entry_id,
        }
        machine_note = _machine_note(decision)
        try:
            result_json = _dumps(dict(record.result_envelope))
        except (TypeError, ValueError) as exc:
            raise InvalidRunError(f"result_envelope is not JSON-serializable: {exc}") from exc
        self._ensure_initialized()
        try:
            with self._write_transaction() as conn:
                conn.execute(
                    "INSERT INTO runs (run_id, package_id, mode, llm_backend, airgap_enforced,"
                    " created_at, completed_at, gate_status, recommended_action,"
                    " hallucination_count, latency_ms, cost_usd, cost_status, result_json,"
                    " gate_decision_json, human_decision_json)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                    (
                        record.run_id,
                        record.package_id,
                        record.mode,
                        record.llm_backend,
                        int(record.airgap_enforced),
                        _iso(record.created_at),
                        _iso(record.completed_at),
                        "PENDING_HUMAN_REVIEW",
                        record.recommended_action,
                        record.hallucination_count,
                        float(record.latency_ms),
                        float(record.cost_usd),
                        record.cost_status,
                        result_json,
                        _dumps(gate_snapshot),
                    ),
                )
                for entry in entries:
                    conn.execute(
                        "INSERT INTO audit_events (run_id, seq, timestamp, actor_type, actor_id,"
                        " action, notes, prev_hash, entry_hash, entry_id, package_id,"
                        " subject_entry_id, payload_json)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            record.run_id,
                            entry.sequence_no,
                            entry.recorded_at.isoformat(),
                            entry.actor_type,
                            entry.actor_id,
                            str(entry.kind),
                            _entry_notes(entry, machine_note),
                            entry.previous_hash,
                            entry.entry_hash,
                            entry.entry_id,
                            entry.package_id,
                            entry.subject_entry_id,
                            entry.payload_json,
                        ),
                    )
        except sqlite3.IntegrityError as exc:
            with self._connect() as conn:
                exists = conn.execute(
                    "SELECT 1 FROM runs WHERE run_id = ?", (record.run_id,)
                ).fetchone()
            if exists is not None:
                raise RunAlreadyExistsError(f"run {record.run_id!r} already exists") from exc
            raise InvalidRunError(f"run rejected by the database: {exc}") from exc
        stored = self.get_run(record.run_id)
        if stored is None:  # pragma: no cover - committed just above
            raise RunStoreError(f"run {record.run_id!r} missing after commit")
        return stored

    # --------------------------------------------------------------------- queries

    def get_run(self, run_id: str) -> RunRecord | None:
        """Return the run, or ``None`` when no such run exists."""
        self._ensure_initialized()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return None if row is None else _run_from_row(row)

    def list_runs(
        self,
        *,
        package_id: str | None = None,
        gate_status: str | None = None,
        limit: int = 100,
    ) -> list[RunSummary]:
        """List runs newest first (``created_at`` descending, then ``run_id``)."""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        if gate_status is not None and gate_status not in GATE_STATUSES:
            raise ValueError(f"gate_status must be one of {', '.join(GATE_STATUSES)}")
        clauses: list[str] = []
        params: list[Any] = []
        if package_id is not None:
            clauses.append("package_id = ?")
            params.append(package_id)
        if gate_status is not None:
            clauses.append("gate_status = ?")
            params.append(gate_status)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        self._ensure_initialized()
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM runs{where} ORDER BY created_at DESC, run_id ASC LIMIT ?",
                params,
            ).fetchall()
        return [_summary_from_row(row) for row in rows]

    def audit_events(self, run_id: str) -> list[AuditEventRecord]:
        """Return the run's audit rows in sequence order (empty for an unknown run)."""
        self._ensure_initialized()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM audit_events WHERE run_id = ? ORDER BY seq ASC", (run_id,)
            ).fetchall()
        return [_event_from_row(row) for row in rows]

    def verify_audit_chain(self, run_id: str) -> bool:
        """Return True only when the run's stored audit trail is intact and consistent.

        Rebuilds ``ChainedAuditEntry`` objects from the rows and verifies them with
        ``HcailAuditTrail.from_entries`` (no hashing here). Returns False for an unknown run,
        no events, a ``seq`` gap, a hash-chain mismatch, row columns that disagree with the
        hashed body (``notes``, ``actor_*``, ``timestamp``, ``action``, ``package_id``), an
        unknown action, an invalid review sequence, a ``gate_status`` that differs from the
        status derived from the events, or any exception.
        """
        try:
            self._ensure_initialized()
            with self._connect() as conn:
                return _load_verified_chain(conn, run_id) is not None
        except Exception:  # any failure to verify means the trail cannot be trusted
            return False

    def authorization_state(self, run_id: str) -> AuthorizationState | None:
        """Return the authority state derived from the run's audit events (``None`` if unknown)."""
        events = self.audit_events(run_id)
        return derive_authorization_state(events) if events else None

    # ------------------------------------------------------------ human decisions

    def apply_human_decision(
        self,
        run_id: str,
        decision: str,
        reviewer: str,
        notes: str,
        *,
        now: Callable[[], datetime] | datetime | None = None,
    ) -> DecisionResult:
        """Record a human ``APPROVE`` / ``REJECT`` / ``REQUEST_CLARIFICATION`` atomically.

        Inside one ``BEGIN IMMEDIATE`` transaction: re-read the run, refuse when the audit chain
        does not verify, enforce the state machine (``APPROVED`` and ``REJECTED`` are terminal;
        ``CLARIFICATION_REQUESTED`` may be reviewed again), append the entry through the Spec 2
        helper on a rebuilt trail, insert the event row, update ``gate_status`` and
        ``human_decision_json``, re-verify the chain and commit. Any failure rolls back.
        ``result_json`` and ``gate_decision_json`` are never touched.

        Raises :class:`RunValidationError` (422), :class:`RunNotFoundError` (404),
        :class:`InvalidTransitionError` or :class:`AuditChainInvalidError` (409).
        """
        if decision not in HUMAN_DECISIONS:
            raise RunValidationError(f"decision must be one of {', '.join(HUMAN_DECISIONS)}")
        who = _clean_text(reviewer, "reviewer", _MAX_ACTOR_LEN)
        note = _clean_text(notes, "notes", _MAX_NOTES_LEN)
        moment = _resolve_now(now)
        self._ensure_initialized()
        with self._write_transaction() as conn:
            run, entries = _locked_chain(conn, run_id)
            if run["gate_status"] in ("APPROVED", "REJECTED"):
                raise InvalidTransitionError(
                    f"run {run_id!r} is {run['gate_status']}; no further decision is allowed"
                )
            trail, outcome, gate_entry = _rebuild(
                entries, AuthorizationState.MACHINE_RECOMMENDATION
            )
            try:
                if decision == "REQUEST_CLARIFICATION":
                    trail.append(
                        AuditEntry(
                            kind=AuditEntryKind.HUMAN_CLARIFICATION_REQUEST,
                            actor_type="human",
                            actor_id=_require_human(who, "reviewer"),
                            recorded_at=moment,
                            package_id=gate_entry.package_id,
                            payload={"note": note, "gate_entry_id": gate_entry.entry_id},
                            subject_entry_id=gate_entry.entry_id,
                        )
                    )
                else:
                    record_human_approval(
                        trail,
                        outcome,
                        approver_id=who,
                        approved=decision == "APPROVE",
                        note=note,
                        now=lambda: moment,
                    )
            except AuthorizationError as exc:
                raise InvalidTransitionError(str(exc)) from exc
            except GateInputError as exc:
                raise RunValidationError(str(exc)) from exc
            new_entry = trail.entries()[-1]
            new_status = _STATUS_BY_DECISION[decision]
            human = {
                "decision": decision,
                "reviewer": who,
                "notes": note,
                "decided_at": moment.isoformat(),
                "audit_entry_id": new_entry.entry_id,
            }
            _insert_event(conn, run_id, new_entry)
            _update_human_state(conn, run_id, new_status, human)
            _require_valid_after_write(conn, run_id)
            event_id = new_entry.entry_id
        return self._decision_result(run_id, event_id)

    def apply_final_authorization(
        self,
        run_id: str,
        authorizer: str,
        notes: str,
        *,
        now: Callable[[], datetime] | datetime | None = None,
    ) -> DecisionResult:
        """Record the human final authorization of an approved ``RECOMMEND_AWARD`` atomically.

        Allowed only from ``APPROVED``, only when the persisted machine recommendation is
        ``RECOMMEND_AWARD`` with a recommended vendor, and only once per run. ``gate_status``
        stays ``APPROVED``. ``record_final_authorization`` takes no note, so the audit row has
        no ``note`` in its payload (and an empty ``notes`` column, as chain verification
        requires); the authorizer's notes are stored under ``final_authorization`` in
        ``human_decision_json`` only, which is not hash-covered.

        Raises the same typed errors as :meth:`apply_human_decision`.
        """
        who = _clean_text(authorizer, "authorizer", _MAX_ACTOR_LEN)
        note = _clean_text(notes, "notes", _MAX_NOTES_LEN)
        moment = _resolve_now(now)
        self._ensure_initialized()
        with self._write_transaction() as conn:
            run, entries = _locked_chain(conn, run_id)
            if run["gate_status"] != "APPROVED":
                raise InvalidTransitionError(
                    f"run {run_id!r} is {run['gate_status']}; final authorization needs APPROVED"
                )
            snapshot = json.loads(run["gate_decision_json"])
            vendor = snapshot.get("recommended_vendor_id")
            if snapshot.get("decision") != RECOMMEND_AWARD or not vendor:
                raise InvalidTransitionError(
                    f"run {run_id!r} is not a RECOMMEND_AWARD with a recommended vendor"
                )
            state = derive_authorization_state(entries)
            if state is AuthorizationState.FINAL_AUTHORIZED:
                raise InvalidTransitionError(f"run {run_id!r} is already authorized")
            if state is not AuthorizationState.HUMAN_APPROVED:
                raise InvalidTransitionError(f"run {run_id!r} has no human approval")
            trail, outcome, _gate_entry = _rebuild(entries, state)
            try:
                record_final_authorization(trail, outcome, authorizer_id=who, now=lambda: moment)
            except AuthorizationError as exc:
                raise InvalidTransitionError(str(exc)) from exc
            except GateInputError as exc:
                raise RunValidationError(str(exc)) from exc
            new_entry = trail.entries()[-1]
            previous = run["human_decision_json"]
            human = json.loads(previous) if previous else {}
            human["final_authorization"] = {
                "authorizer": who,
                "notes": note,
                "authorized_at": moment.isoformat(),
                "audit_entry_id": new_entry.entry_id,
                "authorized_vendor_id": vendor,
            }
            _insert_event(conn, run_id, new_entry)
            _update_human_state(conn, run_id, "APPROVED", human)
            _require_valid_after_write(conn, run_id)
            event_id = new_entry.entry_id
        return self._decision_result(run_id, event_id)

    def _decision_result(self, run_id: str, entry_id: str) -> DecisionResult:
        run = self.get_run(run_id)
        events = self.audit_events(run_id)
        event = next((e for e in events if e.entry_id == entry_id), None)
        if run is None or event is None:  # pragma: no cover - committed just above
            raise RunStoreError(f"run {run_id!r} missing its decision after commit")
        return DecisionResult(
            run=run, event=event, authorization_state=derive_authorization_state(events)
        )


# ------------------------------------------------------------------------ helpers


def _load_verified_chain(
    conn: sqlite3.Connection, run_id: str
) -> tuple[sqlite3.Row, list[ChainedAuditEntry]] | None:
    """Return the run row and its entries when the stored trail verifies, else ``None``.

    Checks, in order: events exist, ``seq`` has no gaps, every row agrees with its hashed
    body, the hash chain verifies (Spec 2 ``HcailAuditTrail.from_entries``), the first entry is
    the machine gate decision, the review sequence is valid, ``gate_status`` equals the derived
    status, and every ``FINAL_AUTHORIZATION`` belongs to a ``RECOMMEND_AWARD`` with a
    recommended vendor, names that vendor, and references the gate decision.
    """
    run = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    rows = conn.execute(
        "SELECT * FROM audit_events WHERE run_id = ? ORDER BY seq ASC", (run_id,)
    ).fetchall()
    if run is None or not rows:
        return None
    entries: list[ChainedAuditEntry] = []
    for expected_seq, row in enumerate(rows):
        if row["seq"] != expected_seq:
            return None
        entry = _entry_from_audit_row(row)
        if entry is None or entry.package_id != run["package_id"]:
            return None
        entries.append(entry)
    HcailAuditTrail.from_entries(entries)  # raises on any chain mismatch
    gate_entry = entries[0]
    if gate_entry.kind is not AuditEntryKind.GATE_DECISION:
        return None
    derived = derive_gate_status(entries)
    if derived is None or derived != run["gate_status"]:
        return None
    gate_payload = gate_entry.payload
    for entry in entries[1:]:
        if entry.kind is AuditEntryKind.GATE_DECISION:
            return None
        if entry.subject_entry_id != gate_entry.entry_id:
            return None
        if entry.kind is AuditEntryKind.FINAL_AUTHORIZATION:
            vendor = gate_payload.get("recommended_vendor_id")
            decision = gate_payload.get("decision")
            if (
                not isinstance(decision, dict)
                or decision.get("decision") != RECOMMEND_AWARD
                or not vendor
                or entry.payload.get("authorized_vendor_id") != vendor
            ):
                return None
    return run, entries


def _locked_chain(
    conn: sqlite3.Connection, run_id: str
) -> tuple[sqlite3.Row, list[ChainedAuditEntry]]:
    """Inside a write transaction: the run row and verified entries, or a typed error."""
    exists = conn.execute("SELECT 1 FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    if exists is None:
        raise RunNotFoundError(f"run {run_id!r} does not exist")
    try:
        loaded = _load_verified_chain(conn, run_id)
    except Exception as exc:
        raise AuditChainInvalidError(f"audit chain of run {run_id!r} does not verify") from exc
    if loaded is None:
        raise AuditChainInvalidError(f"audit chain of run {run_id!r} does not verify")
    return loaded


def _require_valid_after_write(conn: sqlite3.Connection, run_id: str) -> None:
    try:
        loaded = _load_verified_chain(conn, run_id)
    except Exception as exc:
        raise AuditChainInvalidError("audit chain does not verify after the write") from exc
    if loaded is None:
        raise AuditChainInvalidError("audit chain does not verify after the write")


def _rebuild(
    entries: list[ChainedAuditEntry], state: AuthorizationState
) -> tuple[HcailAuditTrail, GateOutcome, ChainedAuditEntry]:
    """Rebuild the trail and a minimal ``GateOutcome`` from the persisted gate entry."""
    trail = HcailAuditTrail.from_entries(entries)
    gate_entry = entries[0]
    payload = gate_entry.payload
    outcome = GateOutcome(
        package_id=gate_entry.package_id,
        decision=HcailGateDecision.model_validate_json(_dumps(payload["decision"])),
        per_vendor={},
        recommended_vendor_id=payload.get("recommended_vendor_id"),
        authorization_state=state,
        provenance=(),
        package_findings=(),
        audit_entry_id=gate_entry.entry_id,
        audit_trail=trail,
    )
    return trail, outcome, gate_entry


def _insert_event(conn: sqlite3.Connection, run_id: str, entry: ChainedAuditEntry) -> None:
    conn.execute(
        "INSERT INTO audit_events (run_id, seq, timestamp, actor_type, actor_id,"
        " action, notes, prev_hash, entry_hash, entry_id, package_id,"
        " subject_entry_id, payload_json)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            run_id,
            entry.sequence_no,
            entry.recorded_at.isoformat(),
            entry.actor_type,
            entry.actor_id,
            str(entry.kind),
            _entry_notes(entry, ""),
            entry.previous_hash,
            entry.entry_hash,
            entry.entry_id,
            entry.package_id,
            entry.subject_entry_id,
            entry.payload_json,
        ),
    )


def _update_human_state(
    conn: sqlite3.Connection, run_id: str, status: str, human: Mapping[str, Any]
) -> None:
    conn.execute(
        "UPDATE runs SET gate_status = ?, human_decision_json = ? WHERE run_id = ?",
        (status, _dumps(dict(human)), run_id),
    )


def _clean_text(value: Any, what: str, max_len: int) -> str:
    if not isinstance(value, str):
        raise RunValidationError(f"{what} must be a string")
    text = value.strip()
    if not 1 <= len(text) <= max_len:
        raise RunValidationError(f"{what} must be 1 to {max_len} characters after stripping")
    if what in ("reviewer", "authorizer"):
        _require_human(text, what)
    return text


def _require_human(text: str, what: str) -> str:
    if text.casefold() == GATE_ACTOR_ID.casefold():
        raise RunValidationError(f"{what} must identify a human, not the machine gate")
    return text


def _resolve_now(now: Callable[[], datetime] | datetime | None) -> datetime:
    moment = datetime.now(UTC) if now is None else now() if callable(now) else now
    if not isinstance(moment, datetime) or moment.utcoffset() is None:
        raise RunValidationError("now must be a timezone-aware datetime")
    return moment.astimezone(UTC)


def _dumps(obj: Any) -> str:
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _machine_note(decision: str) -> str:
    return f"Machine recommendation: {decision}; not an award."


def _entry_notes(entry: ChainedAuditEntry, machine_note: str) -> str:
    note = entry.payload.get("note")
    if isinstance(note, str) and note.strip():
        return note
    return machine_note if entry.actor_type == "machine" else ""


def _validate_new_run(record: NewRun, trail: HcailAuditTrail) -> ChainedAuditEntry:
    """Check the inputs and return the machine ``GATE_DECISION`` entry of the trail."""
    for name in ("run_id", "package_id", "mode", "llm_backend", "recommended_action"):
        value = getattr(record, name)
        if not isinstance(value, str) or not value.strip():
            raise InvalidRunError(f"{name} must be a non-empty string")
    for name in ("created_at", "completed_at"):
        value = getattr(record, name)
        if not isinstance(value, datetime) or value.utcoffset() is None:
            raise InvalidRunError(f"{name} must be a timezone-aware datetime")
    if not isinstance(record.result_envelope, Mapping) or not {"result", "summary"} <= set(
        record.result_envelope
    ):
        raise InvalidRunError("result_envelope must be a mapping with 'result' and 'summary'")
    if record.cost_status not in COST_STATUSES:
        raise InvalidRunError(f"cost_status must be one of {', '.join(COST_STATUSES)}")
    entries = trail.entries()
    if not entries or not trail.verify_chain():
        raise InvalidRunError("audit trail must be non-empty and pass hash-chain verification")
    if any(e.package_id != record.package_id for e in entries):
        raise InvalidRunError("audit trail entries must belong to the run's package")
    gates = [e for e in entries if e.kind is AuditEntryKind.GATE_DECISION]
    if not gates:
        raise InvalidRunError("audit trail has no GATE_DECISION entry")
    gate_entry = gates[0]
    gate_payload = gate_entry.payload
    decision = gate_payload.get("decision")
    if not isinstance(decision, dict) or not isinstance(decision.get("decision"), str):
        raise InvalidRunError("GATE_DECISION entry has no decision")
    return gate_entry


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _summary_kwargs(row: sqlite3.Row) -> dict[str, Any]:
    snapshot = json.loads(row["gate_decision_json"])
    return {
        "run_id": row["run_id"],
        "package_id": row["package_id"],
        "mode": row["mode"],
        "llm_backend": row["llm_backend"],
        "airgap_enforced": bool(row["airgap_enforced"]),
        "created_at": _dt(row["created_at"]),
        "completed_at": _dt(row["completed_at"]),
        "gate_status": row["gate_status"],
        "recommended_action": row["recommended_action"],
        "recommended_vendor_id": snapshot.get("recommended_vendor_id"),
        "hallucination_count": row["hallucination_count"],
        "latency_ms": row["latency_ms"],
        "cost_usd": row["cost_usd"],
        "cost_status": row["cost_status"],
    }


def _summary_from_row(row: sqlite3.Row) -> RunSummary:
    return RunSummary(**_summary_kwargs(row))


def _run_from_row(row: sqlite3.Row) -> RunRecord:
    human = row["human_decision_json"]
    return RunRecord(
        **_summary_kwargs(row),
        result=json.loads(row["result_json"]),
        gate_decision=json.loads(row["gate_decision_json"]),
        human_decision=None if human is None else json.loads(human),
    )


def _event_from_row(row: sqlite3.Row) -> AuditEventRecord:
    return AuditEventRecord(
        run_id=row["run_id"],
        seq=row["seq"],
        timestamp=_dt(row["timestamp"]),
        actor_type=row["actor_type"],
        actor_id=row["actor_id"],
        action=row["action"],
        notes=row["notes"],
        prev_hash=row["prev_hash"],
        entry_hash=row["entry_hash"],
        entry_id=row["entry_id"],
        package_id=row["package_id"],
        subject_entry_id=row["subject_entry_id"],
        payload=json.loads(row["payload_json"]),
    )


def _entry_from_audit_row(row: sqlite3.Row) -> ChainedAuditEntry | None:
    """Rebuild a sealed entry from a row, or ``None`` when a column disagrees with the body.

    ``timestamp`` is stored exactly as ``recorded_at.isoformat()``, the string the hash covers,
    so a value that does not round-trip is a mismatch. ``notes`` is not hashed: when the
    payload carries a ``note`` the column must equal it, a human row without one must be
    empty, and a machine row must hold the deterministic note derived from its decision.
    """
    kind = AuditEntryKind(row["action"])  # unknown action -> ValueError -> caller returns False
    recorded_at = datetime.fromisoformat(row["timestamp"])
    if recorded_at.isoformat() != row["timestamp"]:
        return None
    entry = ChainedAuditEntry(
        entry_id=row["entry_id"],
        sequence_no=row["seq"],
        kind=kind,
        actor_type=row["actor_type"],
        actor_id=row["actor_id"],
        recorded_at=recorded_at,
        package_id=row["package_id"],
        subject_entry_id=row["subject_entry_id"],
        payload_json=row["payload_json"],
        previous_hash=row["prev_hash"],
        entry_hash=row["entry_hash"],
    )
    payload = entry.payload
    note = payload.get("note")
    notes = row["notes"]
    if isinstance(note, str) and note.strip():
        if notes != note:
            return None
    elif entry.actor_type == "human":
        if notes != "":
            return None
    else:
        decision = payload.get("decision")
        inner = decision.get("decision") if isinstance(decision, dict) else None
        if not isinstance(inner, str) or notes != _machine_note(inner):
            return None
    return entry


def _kinds(events: Iterable[ChainedAuditEntry | AuditEventRecord]) -> list[AuditEntryKind]:
    out: list[AuditEntryKind] = []
    for event in events:
        raw = event.kind if isinstance(event, ChainedAuditEntry) else event.action
        out.append(AuditEntryKind(raw))
    return out


def derive_gate_status(events: Iterable[ChainedAuditEntry | AuditEventRecord]) -> str | None:
    """Return the gate status implied by the events, or ``None`` for an invalid sequence.

    The last review event decides: none -> ``PENDING_HUMAN_REVIEW``; approval or final
    authorization -> ``APPROVED``; rejection -> ``REJECTED``; clarification request ->
    ``CLARIFICATION_REQUESTED``. A final authorization is valid only when the latest
    approval or rejection before it is an approval, and at most once.
    """
    status = "PENDING_HUMAN_REVIEW"
    last_decision: AuditEntryKind | None = None
    finalized = False
    for kind in _kinds(events):
        if kind is AuditEntryKind.HUMAN_APPROVAL or kind is AuditEntryKind.HUMAN_REJECTION:
            last_decision = kind
            status = "APPROVED" if kind is AuditEntryKind.HUMAN_APPROVAL else "REJECTED"
        elif kind is AuditEntryKind.FINAL_AUTHORIZATION:
            if last_decision is not AuditEntryKind.HUMAN_APPROVAL or finalized:
                return None
            finalized = True
            status = "APPROVED"
        elif kind is AuditEntryKind.HUMAN_CLARIFICATION_REQUEST:
            status = "CLARIFICATION_REQUESTED"
    return status


def derive_authorization_state(
    events: Iterable[ChainedAuditEntry | AuditEventRecord],
) -> AuthorizationState:
    """Return the authority state implied by the events.

    ``MACHINE_RECOMMENDATION`` until a human acts; then ``HUMAN_APPROVED`` or
    ``HUMAN_REJECTED`` (latest decision wins; a clarification request changes nothing);
    ``FINAL_AUTHORIZED`` once a final authorization follows an approval.
    """
    state = AuthorizationState.MACHINE_RECOMMENDATION
    for kind in _kinds(events):
        if kind is AuditEntryKind.HUMAN_APPROVAL:
            state = AuthorizationState.HUMAN_APPROVED
        elif kind is AuditEntryKind.HUMAN_REJECTION:
            state = AuthorizationState.HUMAN_REJECTED
        elif (
            kind is AuditEntryKind.FINAL_AUTHORIZATION
            and state is AuthorizationState.HUMAN_APPROVED
        ):
            state = AuthorizationState.FINAL_AUTHORIZED
    return state
