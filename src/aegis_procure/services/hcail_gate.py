"""H-CAIL Risk and Authority Gate (Spec 2 Requirement 14, ``DATASET_CONTRACT.md`` §J10).

A pure, deterministic Python service agent. It reads the validated outputs of the four
specialist stages plus the Validator Service report and produces exactly one of
``RECOMMEND_AWARD`` / ``HOLD_FOR_CLARIFICATION`` / ``ESCALATE_MANUAL_CHECK`` (Req 14.1).
No LLM can make or override the decision (Req 14.10): this module imports no LLM SDK,
no HTTP client and nothing from ``aegis_procure.specialists`` (MAS layer separation,
steering invariant 7); it depends only on the Spec 1 contracts.

Decision rule (§J10, first match per vendor):

1. any ``ALERT`` / ``MANUAL_CHECK`` among the vendor's compliance results
   (``requirement_id`` prefixed ``"{vendor_id}::"``) or its prequal scorecard, any unresolved
   bid line (from :class:`GateContext`, from unplugged non-priced quote lines, or from a
   ``CnpClarificationTrace`` that did not end ``ACCEPTED``), or missing / excluded / unscored
   / conflicting stage evidence -> ``ESCALATE_MANUAL_CHECK``;
2. else any ``FAIL`` (vendor compliance or prequal) -> ``HOLD_FOR_CLARIFICATION``;
3. else contractual LD exposure > 0 at ``"{vendor_id}::{ld_milestone_node_id}"``
   -> ``HOLD_FOR_CLARIFICATION``;
4. else the vendor is eligible (``RECOMMEND_AWARD``).

Package decision: any BIM-element finding (a ``requirement_id`` whose subject is not a vendor)
of ``ALERT`` / ``MANUAL_CHECK``, an invalid validation report, inconsistent package ids or a
stage execution failure -> ``ESCALATE_MANUAL_CHECK`` (Req 14.4); else eligible vendors ->
``RECOMMEND_AWARD`` for the eligible vendor with the lowest ``true_landed_cost_usd`` (ties ->
smallest ``vendor_id``). The lowest-cost vendor overall is never recommended unless it is
eligible (Req 14.7). Else any hold -> ``HOLD_FOR_CLARIFICATION``; else
``ESCALATE_MANUAL_CHECK``.

``requires_human_approval`` is always ``True`` (Req 14.5 / 14.6): a recommendation is never an
award. Every decision is written to an append-only, hash-chained :class:`HcailAuditTrail`
(Req 14.9). :func:`record_human_approval` and :func:`record_final_authorization` are human-only
actions: no LLM path calls them and the MCP server never calls them automatically (the Spec 3
H-CAIL approval UI does, on behalf of an authenticated human).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Literal

from aegis_procure.contracts import (
    AuditValidationReport,
    BidLevelingReport,
    ClauseAuditResult,
    ComplianceReport,
    HcailGateDecision,
    PrequalificationReport,
    ProvenanceCitation,
    ScheduleRiskReport,
    VendorLeveledBid,
    VendorPrequalScorecard,
    Verdict,
)

__all__ = [
    "ESCALATE_MANUAL_CHECK",
    "GATE_ACTOR_ID",
    "GENESIS_HASH",
    "HOLD_FOR_CLARIFICATION",
    "NOT_AN_AWARD_NOTICE",
    "RECOMMEND_AWARD",
    "AuditEntry",
    "AuditEntryKind",
    "AuditTrailIntegrityError",
    "AuthorizationError",
    "AuthorizationState",
    "ChainedAuditEntry",
    "GateContext",
    "GateDecisionValue",
    "GateInputError",
    "GateOutcome",
    "HcailAuditTrail",
    "VendorGateAssessment",
    "evaluate_gate",
    "record_final_authorization",
    "record_human_approval",
]

GateDecisionValue = Literal["RECOMMEND_AWARD", "HOLD_FOR_CLARIFICATION", "ESCALATE_MANUAL_CHECK"]

RECOMMEND_AWARD: Final = "RECOMMEND_AWARD"
HOLD_FOR_CLARIFICATION: Final = "HOLD_FOR_CLARIFICATION"
ESCALATE_MANUAL_CHECK: Final = "ESCALATE_MANUAL_CHECK"

NOT_AN_AWARD_NOTICE: Final = (
    "Machine recommendation only; requires human approval and final authorization; "
    "this is not an award."
)
#: Actor id of machine-made gate decisions in the audit trail (never a human identifier).
GATE_ACTOR_ID: Final = "aegis_procure.services.hcail_gate"
#: ``previous_hash`` of the first audit entry.
GENESIS_HASH: Final = "0" * 64

_KEY_SEPARATOR: Final = "::"  # DATASET_CONTRACT §E
_ESCALATING_VERDICTS: Final = frozenset({Verdict.ALERT, Verdict.MANUAL_CHECK})
# Price statuses that leave a line unpriced unless a CWICR plug covers it (§J4).
_UNPRICED_STATUSES: Final = frozenset({"BLANK_MISSING", "FOOTNOTE_EXCLUDED", "AMBIGUOUS_TBD"})


class AuthorizationState(StrEnum):
    """Authority state of a gate outcome. The gate itself only ever emits
    ``MACHINE_RECOMMENDATION``; the other states require recorded human actions."""

    MACHINE_RECOMMENDATION = "MACHINE_RECOMMENDATION"
    HUMAN_APPROVED = "HUMAN_APPROVED"
    FINAL_AUTHORIZED = "FINAL_AUTHORIZED"
    HUMAN_REJECTED = "HUMAN_REJECTED"


class AuditEntryKind(StrEnum):
    GATE_DECISION = "GATE_DECISION"
    HUMAN_APPROVAL = "HUMAN_APPROVAL"
    HUMAN_REJECTION = "HUMAN_REJECTION"
    FINAL_AUTHORIZATION = "FINAL_AUTHORIZATION"
    #: Human request for clarification on a gate decision. Not a review: it neither approves
    #: nor rejects, so it does not count in ``_reviews`` and a later approval stays possible.
    HUMAN_CLARIFICATION_REQUEST = "HUMAN_CLARIFICATION_REQUEST"


_MACHINE_KINDS: Final = frozenset({AuditEntryKind.GATE_DECISION})


class GateInputError(ValueError):
    """Malformed gate input (e.g. a blank id or a non-UTC clock)."""


class AuthorizationError(RuntimeError):
    """A human approval / final authorization request violates the authority rules."""


class AuditTrailIntegrityError(RuntimeError):
    """The audit trail (in memory or on disk) fails hash-chain verification."""


# ---------------------------------------------------------------------------
# Inputs and outputs
# ---------------------------------------------------------------------------


def _require_text(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise GateInputError(f"{what} must be a non-empty string")
    return value


def _text_tuple(values: Any, what: str) -> tuple[str, ...]:
    if isinstance(values, str) or not isinstance(values, Iterable):
        raise GateInputError(f"{what} must be a sequence of strings, not {type(values).__name__}")
    return tuple(_require_text(v, f"{what} entry") for v in values)


def _citation_tuple(values: Any, what: str) -> tuple[ProvenanceCitation, ...]:
    if not isinstance(values, Iterable):
        raise GateInputError(f"{what} must be a sequence of ProvenanceCitation")
    out = tuple(values)
    for c in out:
        if not isinstance(c, ProvenanceCitation):
            raise GateInputError(f"{what} entries must be ProvenanceCitation")
    return out


@dataclass(frozen=True)
class GateContext:
    """Facts the frozen Spec 1 reports cannot express. The pipeline derives every field from
    deterministic stage outputs (never from an LLM).

    - ``vendor_ids``: every vendor that submitted a quote for the package (quote cover
      ``Vendor ID:``). Vendors seen in the bid / prequal reports or in the fields below are
      assessed too, so a vendor missing here is never silently dropped.
    - ``ld_milestone_node_id``: the schedule's contractual LD milestone (``schedule_cpm.json``
      ``ld_milestone_node_id``); LD is read at ``f"{vendor_id}::{ld_milestone_node_id}"``.
    - ``unresolved_bid_lines``: ``vendor_id -> line_ids`` still unresolved after CWICR plugs
      and CNP (bid leveling ``unresolved_line_ids``). Default empty: the gate also derives
      unresolved lines from the report itself.
    - ``excluded_bid_vendor_ids``: vendors left out of ``BidLevelingReport.vendor_bids``
      because their Quote Total was unreadable. Default empty.
    - ``unscored_prequal_vendor_ids``: vendors with no prequal scorecard (no obtainable bid
      value). Default empty.
    - ``unresolved_schedule_vendor_ids``: vendors with no usable lead-time claim, hence no
      forecast. Default empty.
    - ``stage_failures``: execution failures (stage name / error text) of pipeline stages;
      any entry escalates the package. Default empty.
    - ``vendor_citations``: real citations from stage outputs for facts the frozen reports
      carry without provenance (``LeadTimeForecast`` has no citation field): e.g. the quote
      cover lead-time line, the quote header of an excluded / unscored vendor. They are
      attached to LD / missing-evidence findings. Default empty.
    """

    vendor_ids: tuple[str, ...]
    ld_milestone_node_id: str
    unresolved_bid_lines: Mapping[str, tuple[str, ...]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    excluded_bid_vendor_ids: tuple[str, ...] = ()
    unscored_prequal_vendor_ids: tuple[str, ...] = ()
    unresolved_schedule_vendor_ids: tuple[str, ...] = ()
    stage_failures: tuple[str, ...] = ()
    vendor_citations: Mapping[str, tuple[ProvenanceCitation, ...]] = field(
        default_factory=lambda: MappingProxyType({})
    )

    def __post_init__(self) -> None:
        set_ = object.__setattr__
        set_(self, "vendor_ids", _text_tuple(self.vendor_ids, "vendor_ids"))
        _require_text(self.ld_milestone_node_id, "ld_milestone_node_id")
        for name in (
            "excluded_bid_vendor_ids",
            "unscored_prequal_vendor_ids",
            "unresolved_schedule_vendor_ids",
            "stage_failures",
        ):
            set_(self, name, _text_tuple(getattr(self, name), name))
        if not isinstance(self.unresolved_bid_lines, Mapping):
            raise GateInputError("unresolved_bid_lines must be a mapping")
        lines = {
            _require_text(k, "unresolved_bid_lines key"): _text_tuple(
                v, f"unresolved_bid_lines[{k!r}]"
            )
            for k, v in sorted(self.unresolved_bid_lines.items())
        }
        set_(self, "unresolved_bid_lines", MappingProxyType(lines))
        if not isinstance(self.vendor_citations, Mapping):
            raise GateInputError("vendor_citations must be a mapping")
        cites = {
            _require_text(k, "vendor_citations key"): _citation_tuple(v, f"vendor_citations[{k!r}]")
            for k, v in sorted(self.vendor_citations.items())
        }
        set_(self, "vendor_citations", MappingProxyType(cites))


@dataclass(frozen=True)
class VendorGateAssessment:
    """Per-vendor §J10 outcome.

    ``reasons`` lists every non-clean finding in a fixed order (compliance by clause id,
    prequal, bid, schedule), using the ``y_gold`` vocabulary (``COMPLIANCE_FAIL:<clause_id>``,
    ``PREQUAL_ALERT``, ``UNRESOLVED_BID_LINE:<line_id>``, ``LD_EXPOSURE``, ...); ``decision`` is
    the first matching rule. ``triggering_verdicts`` are the verdicts of the findings at the
    deciding rule (LD exposure counts as ``FAIL``: a verified milestone violation).
    ``citations`` are copied from the triggering findings; for an eligible vendor they are the
    citations of the evidence it cleared.
    """

    vendor_id: str
    decision: GateDecisionValue
    reasons: tuple[str, ...]
    triggering_requirement_ids: tuple[str, ...]
    triggering_verdicts: tuple[Verdict, ...]
    citations: tuple[ProvenanceCitation, ...]
    true_landed_cost_usd: float | None


@dataclass(frozen=True)
class GateOutcome:
    """Gate result. ``decision`` is the Spec 1 contract; the richer per-vendor data, the
    recommended vendor and the authority state live here because ``HcailGateDecision`` has
    no vendor field. ``authorization_state`` is ``MACHINE_RECOMMENDATION`` as emitted by
    :func:`evaluate_gate`; only the human-action functions return outcomes in another state.
    ``audit_trail`` is the trail the decision was recorded in."""

    package_id: str
    decision: HcailGateDecision
    per_vendor: Mapping[str, VendorGateAssessment]
    recommended_vendor_id: str | None
    authorization_state: AuthorizationState
    provenance: tuple[ProvenanceCitation, ...]
    package_findings: tuple[str, ...]
    audit_entry_id: str
    audit_trail: HcailAuditTrail = field(compare=False, repr=False)
    authorization_entry_ids: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Append-only, hash-chained audit trail (Req 14.9)
# ---------------------------------------------------------------------------


def _canonical_json(obj: Any) -> str:
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def _require_utc(value: Any, what: str) -> datetime:
    if not isinstance(value, datetime):
        raise GateInputError(f"{what} must be a datetime")
    offset = value.utcoffset()
    if offset is None:
        raise GateInputError(f"{what} must be timezone-aware (UTC)")
    return value.astimezone(UTC)


@dataclass(frozen=True)
class AuditEntry:
    """An entry to record. ``GATE_DECISION`` entries are machine entries (actor
    :data:`GATE_ACTOR_ID`); every other kind is a human entry. ``subject_entry_id`` links a
    human entry to the ``GATE_DECISION`` it reviews. ``payload`` must be JSON-serializable."""

    kind: AuditEntryKind
    actor_type: Literal["machine", "human"]
    actor_id: str
    recorded_at: datetime
    package_id: str
    payload: Mapping[str, Any]
    subject_entry_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, AuditEntryKind):
            raise GateInputError("kind must be an AuditEntryKind")
        expected = "machine" if self.kind in _MACHINE_KINDS else "human"
        if self.actor_type != expected:
            raise GateInputError(f"{self.kind} entries must have actor_type {expected!r}")
        _require_text(self.actor_id, "actor_id")
        _require_text(self.package_id, "package_id")
        object.__setattr__(self, "recorded_at", _require_utc(self.recorded_at, "recorded_at"))
        if not isinstance(self.payload, Mapping):
            raise GateInputError("payload must be a mapping")
        if expected == "human" and not self.subject_entry_id:
            raise GateInputError(f"{self.kind} entries must reference a gate decision entry")


@dataclass(frozen=True)
class ChainedAuditEntry:
    """A sealed trail entry. ``entry_hash`` = sha256 of the canonical JSON of
    ``{"previous_hash": ..., "entry": <hashed body>}``; ``entry_id`` is derived from the
    sequence number and hash. ``payload`` returns a fresh copy, so callers cannot alter the
    stored record."""

    entry_id: str
    sequence_no: int
    kind: AuditEntryKind
    actor_type: Literal["machine", "human"]
    actor_id: str
    recorded_at: datetime
    package_id: str
    subject_entry_id: str | None
    payload_json: str
    previous_hash: str
    entry_hash: str

    @property
    def payload(self) -> dict[str, Any]:
        loaded: dict[str, Any] = json.loads(self.payload_json)
        return loaded

    def hashed_body(self) -> dict[str, Any]:
        return {
            "sequence_no": self.sequence_no,
            "kind": str(self.kind),
            "actor_type": self.actor_type,
            "actor_id": self.actor_id,
            "recorded_at": self.recorded_at.isoformat(),
            "package_id": self.package_id,
            "subject_entry_id": self.subject_entry_id,
            "payload": self.payload,
        }

    def to_record(self) -> dict[str, Any]:
        """JSON-lines record (what is written to the trail file)."""
        return {
            "entry_id": self.entry_id,
            "previous_hash": self.previous_hash,
            "entry_hash": self.entry_hash,
            "entry": self.hashed_body(),
        }


def _chain_hash(previous_hash: str, body: Mapping[str, Any]) -> str:
    data = _canonical_json({"previous_hash": previous_hash, "entry": body})
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _entry_id(sequence_no: int, entry_hash: str) -> str:
    return f"HCAIL-{sequence_no:06d}-{entry_hash[:16]}"


def _entry_is_sound(entry: ChainedAuditEntry, sequence_no: int, previous_hash: str) -> bool:
    if entry.sequence_no != sequence_no or entry.previous_hash != previous_hash:
        return False
    try:
        expected = _chain_hash(previous_hash, entry.hashed_body())
    except (TypeError, ValueError):
        return False
    return entry.entry_hash == expected and entry.entry_id == _entry_id(sequence_no, expected)


def _entry_from_record(record: Any) -> ChainedAuditEntry:
    try:
        body = record["entry"]
        return ChainedAuditEntry(
            entry_id=record["entry_id"],
            sequence_no=body["sequence_no"],
            kind=AuditEntryKind(body["kind"]),
            actor_type=body["actor_type"],
            actor_id=body["actor_id"],
            recorded_at=datetime.fromisoformat(body["recorded_at"]),
            package_id=body["package_id"],
            subject_entry_id=body["subject_entry_id"],
            payload_json=_canonical_json(body["payload"]),
            previous_hash=record["previous_hash"],
            entry_hash=record["entry_hash"],
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise AuditTrailIntegrityError(f"malformed audit record: {exc}") from exc


class HcailAuditTrail:
    """Append-only, hash-chained H-CAIL audit trail.

    There is no update or delete API. ``entries()`` returns an immutable tuple. In-memory by
    default (no side effects); with ``path`` every entry is also appended as one JSON line to
    that file, opened in ``"a"`` mode only (never truncated). An existing file is loaded and
    must pass chain verification, and new entries continue its chain. One writer per file.
    """

    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._entries: list[ChainedAuditEntry] = []
        if path is not None and path.exists():
            self._load(path)

    @classmethod
    def from_entries(cls, entries: Iterable[ChainedAuditEntry]) -> HcailAuditTrail:
        """Rebuild an in-memory trail (no file) from sealed entries.

        Raises :class:`AuditTrailIntegrityError` if an item is not a ``ChainedAuditEntry`` or
        the hash chain does not verify.
        """
        items = tuple(entries)
        if not all(isinstance(e, ChainedAuditEntry) for e in items):
            raise AuditTrailIntegrityError("from_entries() takes ChainedAuditEntry objects")
        trail = cls()
        trail._entries = list(items)
        if not trail.verify_chain():
            raise AuditTrailIntegrityError("audit trail hash chain is broken")
        return trail

    def _load(self, path: Path) -> None:
        with path.open("r", encoding="utf-8") as fh:
            for line_no, line in enumerate(fh, start=1):
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise AuditTrailIntegrityError(f"{path}:{line_no}: invalid JSON") from exc
                self._entries.append(_entry_from_record(record))
        if not self.verify_chain():
            raise AuditTrailIntegrityError(f"{path}: audit trail hash chain is broken")

    @property
    def path(self) -> Path | None:
        return self._path

    def __len__(self) -> int:
        return len(self._entries)

    def append(self, entry: AuditEntry) -> str:
        """Seal ``entry`` onto the chain and return its ``entry_id``."""
        if not isinstance(entry, AuditEntry):
            raise GateInputError("append() takes an AuditEntry")
        with self._lock:
            sequence_no = len(self._entries)
            previous_hash = self._entries[-1].entry_hash if self._entries else GENESIS_HASH
            try:
                payload_json = _canonical_json(dict(entry.payload))
            except (TypeError, ValueError) as exc:
                raise GateInputError(f"audit payload is not JSON-serializable: {exc}") from exc
            draft = ChainedAuditEntry(
                entry_id="",
                sequence_no=sequence_no,
                kind=entry.kind,
                actor_type=entry.actor_type,
                actor_id=entry.actor_id,
                recorded_at=entry.recorded_at,
                package_id=entry.package_id,
                subject_entry_id=entry.subject_entry_id,
                payload_json=payload_json,
                previous_hash=previous_hash,
                entry_hash="",
            )
            entry_hash = _chain_hash(previous_hash, draft.hashed_body())
            sealed = replace(
                draft, entry_id=_entry_id(sequence_no, entry_hash), entry_hash=entry_hash
            )
            if self._path is not None:
                # Persist first: a failed write leaves the in-memory chain unchanged.
                with self._path.open("a", encoding="utf-8") as fh:
                    fh.write(_canonical_json(sealed.to_record()) + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
            self._entries.append(sealed)
            return sealed.entry_id

    def entries(self) -> tuple[ChainedAuditEntry, ...]:
        with self._lock:
            return tuple(self._entries)

    def get(self, entry_id: str) -> ChainedAuditEntry | None:
        for entry in self.entries():
            if entry.entry_id == entry_id:
                return entry
        return None

    def verify_chain(self) -> bool:
        """Recompute every hash and link; ``False`` on any mismatch."""
        previous_hash = GENESIS_HASH
        for sequence_no, entry in enumerate(self.entries()):
            if not _entry_is_sound(entry, sequence_no, previous_hash):
                return False
            previous_hash = entry.entry_hash
        return True


# ---------------------------------------------------------------------------
# Gate evaluation
# ---------------------------------------------------------------------------

_Level = Literal["escalate", "hold"]


@dataclass(frozen=True)
class _Finding:
    level: _Level
    reason: str
    verdict: Verdict
    requirement_id: str | None
    citations: tuple[ProvenanceCitation, ...]


def _dedupe(groups: Iterable[Iterable[ProvenanceCitation]]) -> tuple[ProvenanceCitation, ...]:
    seen: set[ProvenanceCitation] = set()
    out: list[ProvenanceCitation] = []
    for group in groups:
        for citation in group:
            if citation not in seen:
                seen.add(citation)
                out.append(citation)
    return tuple(out)


def _sorted_verdicts(verdicts: Iterable[Verdict]) -> list[Verdict]:
    return sorted(set(verdicts), key=str)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _known_vendor_ids(
    context: GateContext,
    bid_leveling: BidLevelingReport,
    prequalification: PrequalificationReport,
) -> tuple[str, ...]:
    known = set(context.vendor_ids)
    known.update(b.vendor_id for b in bid_leveling.vendor_bids)
    known.update(s.vendor_id for s in prequalification.scorecards)
    known.update(context.unresolved_bid_lines)
    known.update(context.excluded_bid_vendor_ids)
    known.update(context.unscored_prequal_vendor_ids)
    known.update(context.unresolved_schedule_vendor_ids)
    return tuple(sorted(v for v in known if v.strip()))


def _compliance_findings(
    results: Sequence[tuple[str, ClauseAuditResult]],
) -> tuple[list[_Finding], list[ClauseAuditResult]]:
    findings: list[_Finding] = []
    passed: list[ClauseAuditResult] = []
    for clause_id, r in sorted(results, key=lambda cr: (cr[0], cr[1].requirement_id)):
        if r.verdict in _ESCALATING_VERDICTS or r.verdict is Verdict.FAIL:
            level: _Level = "hold" if r.verdict is Verdict.FAIL else "escalate"
            findings.append(
                _Finding(
                    level,
                    f"COMPLIANCE_{r.verdict}:{clause_id}",
                    r.verdict,
                    r.requirement_id,
                    tuple(r.citations),
                )
            )
        else:
            passed.append(r)
    return findings, passed


def _prequal_findings(
    vendor_id: str, cards: Sequence[VendorPrequalScorecard], context: GateContext
) -> list[_Finding]:
    fallback = context.vendor_citations.get(vendor_id, ())
    if vendor_id in context.unscored_prequal_vendor_ids:
        cites = _dedupe([*(c.citations for c in cards), fallback])
        return [_Finding("escalate", "PREQUAL_UNSCORED", Verdict.ALERT, None, cites)]
    if not cards:
        return [_Finding("escalate", "PREQUAL_SCORECARD_MISSING", Verdict.ALERT, None, fallback)]
    if len(cards) > 1:
        cites = _dedupe(c.citations for c in cards)
        return [
            _Finding("escalate", "PREQUAL_SCORECARD_CONFLICT", Verdict.MANUAL_CHECK, None, cites)
        ]
    card = cards[0]
    if card.verdict in _ESCALATING_VERDICTS:
        level: _Level = "escalate"
    elif card.verdict is Verdict.FAIL:
        level = "hold"
    else:
        return []
    return [_Finding(level, f"PREQUAL_{card.verdict}", card.verdict, None, tuple(card.citations))]


def _unresolved_line_ids(
    vendor_id: str, bid: VendorLeveledBid | None, context: GateContext
) -> list[str]:
    """Context lines first (Bid Form order), then unplugged unpriced quote lines, then lines
    whose CNP trace did not terminate ``ACCEPTED``; duplicates dropped."""
    ordered = list(context.unresolved_bid_lines.get(vendor_id, ()))
    if bid is not None:
        plugged = {p.line_id for p in bid.plug_adjustments}
        ordered += [
            li.line_id
            for li in bid.line_items
            if li.price_status in _UNPRICED_STATUSES and li.line_id not in plugged
        ]
        ordered += [
            t.line_id
            for t in bid.clarification_traces
            if not (t.terminated and t.termination_reason == "ACCEPTED")
        ]
    return list(dict.fromkeys(ordered))


def _bid_findings(
    vendor_id: str, bids: Sequence[VendorLeveledBid], context: GateContext
) -> list[_Finding]:
    fallback = context.vendor_citations.get(vendor_id, ())
    findings: list[_Finding] = []
    if vendor_id in context.excluded_bid_vendor_ids:
        findings.append(_Finding("escalate", "BID_EXCLUDED", Verdict.ALERT, None, fallback))
    elif not bids:
        findings.append(_Finding("escalate", "BID_MISSING", Verdict.ALERT, None, fallback))
    elif len(bids) > 1:
        cites = _dedupe([li.citation for li in b.line_items] for b in bids)
        findings.append(_Finding("escalate", "BID_CONFLICT", Verdict.MANUAL_CHECK, None, cites))
    bid = bids[0] if len(bids) == 1 else None
    if bid is not None and not math.isfinite(bid.true_landed_cost_usd):
        cites = tuple(li.citation for li in bid.line_items)
        findings.append(_Finding("escalate", "LANDED_COST_INVALID", Verdict.ALERT, None, cites))
    for line_id in _unresolved_line_ids(vendor_id, bid, context):
        cites = (
            tuple(li.citation for li in bid.line_items if li.line_id == line_id)
            if bid is not None
            else ()
        )
        findings.append(
            _Finding(
                "escalate",
                f"UNRESOLVED_BID_LINE:{line_id}",
                Verdict.MANUAL_CHECK,
                f"{vendor_id}{_KEY_SEPARATOR}{line_id}",
                cites or fallback,
            )
        )
    return findings


def _schedule_findings(
    vendor_id: str, schedule_risk: ScheduleRiskReport, context: GateContext
) -> list[_Finding]:
    fallback = context.vendor_citations.get(vendor_id, ())
    key = f"{vendor_id}{_KEY_SEPARATOR}{context.ld_milestone_node_id}"
    forecasts = [f for f in schedule_risk.forecasts if f.node_id == key]
    findings: list[_Finding] = []
    if vendor_id in context.unresolved_schedule_vendor_ids:
        findings.append(
            _Finding("escalate", "SCHEDULE_UNRESOLVED", Verdict.MANUAL_CHECK, key, fallback)
        )
    if not forecasts:
        if vendor_id not in context.unresolved_schedule_vendor_ids:
            findings.append(
                _Finding("escalate", "LD_FORECAST_MISSING", Verdict.ALERT, key, fallback)
            )
    elif len(forecasts) > 1:
        findings.append(
            _Finding("escalate", "LD_FORECAST_CONFLICT", Verdict.MANUAL_CHECK, key, fallback)
        )
    elif forecasts[0].ld_exposure_usd > 0:
        findings.append(_Finding("hold", "LD_EXPOSURE", Verdict.FAIL, key, fallback))
    return findings


def _assess_vendor(
    vendor_id: str,
    compliance_results: Sequence[tuple[str, ClauseAuditResult]],
    bid_leveling: BidLevelingReport,
    schedule_risk: ScheduleRiskReport,
    prequalification: PrequalificationReport,
    context: GateContext,
) -> VendorGateAssessment:
    bids = [b for b in bid_leveling.vendor_bids if b.vendor_id == vendor_id]
    cards = [s for s in prequalification.scorecards if s.vendor_id == vendor_id]
    compliance_found, passed = _compliance_findings(compliance_results)
    findings = [
        *compliance_found,
        *_prequal_findings(vendor_id, cards, context),
        *_bid_findings(vendor_id, bids, context),
        *_schedule_findings(vendor_id, schedule_risk, context),
    ]
    escalations = [f for f in findings if f.level == "escalate"]
    holds = [f for f in findings if f.level == "hold"]
    decision: GateDecisionValue
    if escalations:
        decision, deciding = ESCALATE_MANUAL_CHECK, escalations
    elif holds:
        decision, deciding = HOLD_FOR_CLARIFICATION, holds
    else:
        decision, deciding = RECOMMEND_AWARD, []
    if deciding:
        citations = _dedupe(f.citations for f in deciding)
    else:  # eligible: cite the evidence the vendor cleared
        citations = _dedupe(
            [
                *(r.citations for r in passed),
                *(c.citations for c in cards),
                context.vendor_citations.get(vendor_id, ()),
            ]
        )
    cost = bids[0].true_landed_cost_usd if len(bids) == 1 else None
    return VendorGateAssessment(
        vendor_id=vendor_id,
        decision=decision,
        reasons=tuple(f.reason for f in findings),
        triggering_requirement_ids=tuple(
            dict.fromkeys(f.requirement_id for f in deciding if f.requirement_id)
        ),
        triggering_verdicts=tuple(_sorted_verdicts(f.verdict for f in deciding)),
        citations=citations,
        true_landed_cost_usd=cost,
    )


def _eligible_cost(assessment: VendorGateAssessment) -> float:
    # An eligible vendor has exactly one leveled bid with a finite landed cost (otherwise
    # BID_MISSING / BID_CONFLICT / LANDED_COST_INVALID would have escalated it).
    cost = assessment.true_landed_cost_usd
    if cost is None or not math.isfinite(cost):
        raise AssertionError(f"eligible vendor {assessment.vendor_id} has no landed cost")
    return cost


def _format_usd(value: float) -> str:
    return f"USD {value:,.2f}"


def _vendor_line(a: VendorGateAssessment) -> str:
    text = f"Vendor {a.vendor_id}: {a.decision}"
    if a.reasons:
        text += f" ({'; '.join(a.reasons)})"
    if a.triggering_requirement_ids:
        text += f" [triggering requirement_ids: {', '.join(a.triggering_requirement_ids)}]"
    return text + "."


def _rationale(
    package_id: str,
    decision: GateDecisionValue,
    per_vendor: Mapping[str, VendorGateAssessment],
    package_findings: Sequence[str],
    validation: AuditValidationReport,
    eligible: Sequence[str],
    recommended: str | None,
) -> str:
    lines = [f"H-CAIL gate decision for package {package_id}: {decision}."]
    if package_findings:
        lines.append(f"Package-level escalation: {'; '.join(package_findings)}.")
        if not validation.is_valid and validation.inconsistencies_found:
            lines.append(
                f"Validator inconsistencies ({validation.report_id}): "
                f"{'; '.join(validation.inconsistencies_found)}."
            )
        if eligible:
            lines.append(
                "Eligible vendors withheld from recommendation until the package-level "
                f"findings are resolved: {', '.join(eligible)}."
            )
    if recommended is not None:
        cost = _eligible_cost(per_vendor[recommended])
        lines.append(
            f"Recommended vendor {recommended}: lowest true landed cost ({_format_usd(cost)}) "
            f"among eligible vendors [{', '.join(eligible)}]."
        )
        priced = [
            a
            for a in per_vendor.values()
            if a.true_landed_cost_usd is not None and math.isfinite(a.true_landed_cost_usd)
        ]
        cheapest = min(priced, key=lambda a: (a.true_landed_cost_usd, a.vendor_id))
        if cheapest.vendor_id != recommended:
            assert cheapest.true_landed_cost_usd is not None
            lines.append(
                f"Lowest true landed cost overall is {cheapest.vendor_id} "
                f"({_format_usd(cheapest.true_landed_cost_usd)}), which is not eligible "
                f"({cheapest.decision}); lowest cost alone never selects a vendor."
            )
    elif decision == HOLD_FOR_CLARIFICATION:
        lines.append("No vendor is eligible; at least one vendor is held for clarification.")
    elif not package_findings:
        lines.append("No vendor is eligible and none can be held; human review is required.")
    lines.extend(_vendor_line(per_vendor[v]) for v in per_vendor)
    lines.append(NOT_AN_AWARD_NOTICE)
    return "\n".join(lines)


def evaluate_gate(
    compliance: ComplianceReport,
    bid_leveling: BidLevelingReport,
    schedule_risk: ScheduleRiskReport,
    prequalification: PrequalificationReport,
    validation: AuditValidationReport,
    *,
    context: GateContext,
    now: Callable[[], datetime] | None = None,
    audit_trail: HcailAuditTrail | None = None,
) -> GateOutcome:
    """Apply §J10 to validated evidence and record the decision in the audit trail.

    Pure apart from the ``audit_trail`` append (a fresh in-memory trail when ``None``). The
    returned outcome is a machine recommendation only; ``requires_human_approval`` is always
    ``True``.
    """
    if not isinstance(context, GateContext):
        raise GateInputError("context must be a GateContext")
    decided_at = _require_utc((now or _utc_now)(), "now()")
    trail = audit_trail if audit_trail is not None else HcailAuditTrail()
    package_id = compliance.package_id

    vendor_ids = _known_vendor_ids(context, bid_leveling, prequalification)
    known = set(vendor_ids)
    vendor_results: dict[str, list[tuple[str, ClauseAuditResult]]] = {v: [] for v in vendor_ids}
    element_results: list[ClauseAuditResult] = []
    for result in compliance.results:
        subject, sep, clause_id = result.requirement_id.partition(_KEY_SEPARATOR)
        if sep and subject in known:
            vendor_results[subject].append((clause_id, result))
        else:
            element_results.append(result)

    per_vendor = MappingProxyType(
        {
            v: _assess_vendor(
                v, vendor_results[v], bid_leveling, schedule_risk, prequalification, context
            )
            for v in vendor_ids
        }
    )

    # Package-level findings (Req 14.4).
    package_findings: list[str] = []
    package_verdicts: list[Verdict] = []
    escalating_elements = sorted(
        (r for r in element_results if r.verdict in _ESCALATING_VERDICTS),
        key=lambda r: r.requirement_id,
    )
    for r in escalating_elements:
        package_findings.append(f"BIM_{r.verdict}:{r.requirement_id}")
        package_verdicts.append(r.verdict)
    package_ids = sorted(
        {
            compliance.package_id,
            bid_leveling.package_id,
            schedule_risk.package_id,
            prequalification.package_id,
        }
    )
    if len(package_ids) > 1:
        package_findings.append(f"PACKAGE_ID_MISMATCH:{','.join(package_ids)}")
        package_verdicts.append(Verdict.ALERT)
    if not validation.is_valid:
        package_findings.append(f"VALIDATION_INVALID:{validation.report_id}")
        package_verdicts.append(Verdict.ALERT)
    for failure in context.stage_failures:
        package_findings.append(f"STAGE_FAILURE:{failure}")
        package_verdicts.append(Verdict.ALERT)

    eligible = [v for v, a in per_vendor.items() if a.decision == RECOMMEND_AWARD]
    recommended: str | None = None
    decision: GateDecisionValue
    if package_findings:
        decision, verdicts = ESCALATE_MANUAL_CHECK, _sorted_verdicts(package_verdicts)
    elif eligible:
        decision, verdicts = RECOMMEND_AWARD, []
        recommended = min(eligible, key=lambda v: (_eligible_cost(per_vendor[v]), v))
    else:
        blocking = [vv for a in per_vendor.values() for vv in a.triggering_verdicts]
        if any(a.decision == HOLD_FOR_CLARIFICATION for a in per_vendor.values()):
            decision = HOLD_FOR_CLARIFICATION
        else:
            decision = ESCALATE_MANUAL_CHECK
        verdicts = _sorted_verdicts(blocking) if blocking else [Verdict.ALERT]

    ordered_vendors = ([recommended] if recommended else []) + [
        v for v in vendor_ids if v != recommended
    ]
    provenance = _dedupe(
        [
            *(r.citations for r in escalating_elements),
            *(per_vendor[v].citations for v in ordered_vendors),
        ]
    )
    gate_decision = HcailGateDecision(
        decision=decision,
        rationale=_rationale(
            package_id, decision, per_vendor, package_findings, validation, eligible, recommended
        ),
        requires_human_approval=True,
        triggering_verdicts=verdicts,
        decided_at=decided_at,
    )
    payload = {
        "package_id": package_id,
        "decision": gate_decision.model_dump(mode="json"),
        "recommended_vendor_id": recommended,
        "authorization_state": str(AuthorizationState.MACHINE_RECOMMENDATION),
        "package_findings": package_findings,
        "per_vendor": {
            v: {
                "decision": a.decision,
                "reasons": list(a.reasons),
                "triggering_requirement_ids": list(a.triggering_requirement_ids),
                "triggering_verdicts": [str(x) for x in a.triggering_verdicts],
            }
            for v, a in per_vendor.items()
        },
        "input_report_ids": {
            "compliance": compliance.report_id,
            "bid_leveling": bid_leveling.report_id,
            "schedule_risk": schedule_risk.report_id,
            "prequalification": prequalification.report_id,
            "validation": validation.report_id,
        },
        "stage_failures": list(context.stage_failures),
        "provenance": [c.model_dump(mode="json") for c in provenance],
    }
    entry_id = trail.append(
        AuditEntry(
            kind=AuditEntryKind.GATE_DECISION,
            actor_type="machine",
            actor_id=GATE_ACTOR_ID,
            recorded_at=decided_at,
            package_id=package_id,
            payload=payload,
        )
    )
    return GateOutcome(
        package_id=package_id,
        decision=gate_decision,
        per_vendor=per_vendor,
        recommended_vendor_id=recommended,
        authorization_state=AuthorizationState.MACHINE_RECOMMENDATION,
        provenance=provenance,
        package_findings=tuple(package_findings),
        audit_entry_id=entry_id,
        audit_trail=trail,
    )


# ---------------------------------------------------------------------------
# Human-only actions (Req 14.6). Never called by an LLM path or automatically by the MCP
# server; the Spec 3 H-CAIL UI calls them for an authenticated human.
# ---------------------------------------------------------------------------


def _require_human_id(value: Any, what: str) -> str:
    text = _require_text(value, what).strip()
    if text == GATE_ACTOR_ID:
        raise AuthorizationError(f"{what} must identify a human, not the machine gate")
    return text


def _gate_entry(trail: HcailAuditTrail, outcome: GateOutcome) -> ChainedAuditEntry:
    if not trail.verify_chain():
        raise AuditTrailIntegrityError("audit trail hash chain is broken")
    entry = trail.get(outcome.audit_entry_id)
    if entry is None or entry.kind is not AuditEntryKind.GATE_DECISION:
        raise AuthorizationError(
            f"{outcome.audit_entry_id!r} is not a gate decision recorded in this audit trail"
        )
    payload = entry.payload
    if (
        payload.get("decision") != outcome.decision.model_dump(mode="json")
        or payload.get("recommended_vendor_id") != outcome.recommended_vendor_id
    ):
        raise AuthorizationError("outcome does not match its recorded gate decision")
    return entry


def _reviews(trail: HcailAuditTrail, gate_entry_id: str) -> list[ChainedAuditEntry]:
    return [
        e
        for e in trail.entries()
        if e.subject_entry_id == gate_entry_id
        and e.kind is not AuditEntryKind.HUMAN_CLARIFICATION_REQUEST
    ]


def record_human_approval(
    trail: HcailAuditTrail,
    outcome: GateOutcome,
    *,
    approver_id: str,
    approved: bool,
    note: str | None = None,
    now: Callable[[], datetime] | None = None,
) -> GateOutcome:
    """Record one human review (approval or rejection) of a gate decision.

    One review per gate decision; a new review needs a new gate evaluation. Returns a new
    outcome (``HUMAN_APPROVED`` / ``HUMAN_REJECTED``); ``outcome`` is not mutated.
    Authenticating ``approver_id`` is the caller's (Spec 3 UI) responsibility.
    """
    human = _require_human_id(approver_id, "approver_id")
    if not isinstance(approved, bool):
        raise GateInputError("approved must be a bool")
    if note is not None and not isinstance(note, str):
        raise GateInputError("note must be a string or None")
    gate_entry = _gate_entry(trail, outcome)
    if _reviews(trail, gate_entry.entry_id):
        raise AuthorizationError(f"gate decision {gate_entry.entry_id} was already reviewed")
    kind = AuditEntryKind.HUMAN_APPROVAL if approved else AuditEntryKind.HUMAN_REJECTION
    entry_id = trail.append(
        AuditEntry(
            kind=kind,
            actor_type="human",
            actor_id=human,
            recorded_at=_require_utc((now or _utc_now)(), "now()"),
            package_id=outcome.package_id,
            payload={
                "approved": approved,
                "note": note,
                "gate_decision": outcome.decision.decision,
                "recommended_vendor_id": outcome.recommended_vendor_id,
            },
            subject_entry_id=gate_entry.entry_id,
        )
    )
    state = AuthorizationState.HUMAN_APPROVED if approved else AuthorizationState.HUMAN_REJECTED
    return replace(outcome, authorization_state=state, authorization_entry_ids=(entry_id,))


def record_final_authorization(
    trail: HcailAuditTrail,
    outcome: GateOutcome,
    *,
    authorizer_id: str,
    now: Callable[[], datetime] | None = None,
) -> GateOutcome:
    """Record the human final authorization of a ``RECOMMEND_AWARD``.

    Requires a prior ``HUMAN_APPROVAL`` of the same gate decision in ``trail`` (no rejection,
    no earlier final authorization). Returns a new ``FINAL_AUTHORIZED`` outcome.
    """
    human = _require_human_id(authorizer_id, "authorizer_id")
    gate_entry = _gate_entry(trail, outcome)
    if outcome.decision.decision != RECOMMEND_AWARD or outcome.recommended_vendor_id is None:
        raise AuthorizationError(
            "only a RECOMMEND_AWARD with a recommended vendor can be authorized"
        )
    reviews = _reviews(trail, gate_entry.entry_id)
    kinds = {e.kind for e in reviews}
    if AuditEntryKind.FINAL_AUTHORIZATION in kinds:
        raise AuthorizationError(f"gate decision {gate_entry.entry_id} is already authorized")
    if AuditEntryKind.HUMAN_REJECTION in kinds:
        raise AuthorizationError(f"gate decision {gate_entry.entry_id} was rejected")
    approvals = [e for e in reviews if e.kind is AuditEntryKind.HUMAN_APPROVAL]
    if not approvals:
        raise AuthorizationError("final authorization requires a prior human approval")
    entry_id = trail.append(
        AuditEntry(
            kind=AuditEntryKind.FINAL_AUTHORIZATION,
            actor_type="human",
            actor_id=human,
            recorded_at=_require_utc((now or _utc_now)(), "now()"),
            package_id=outcome.package_id,
            payload={
                "authorized_vendor_id": outcome.recommended_vendor_id,
                "approval_entry_id": approvals[0].entry_id,
            },
            subject_entry_id=gate_entry.entry_id,
        )
    )
    return replace(
        outcome,
        authorization_state=AuthorizationState.FINAL_AUTHORIZED,
        authorization_entry_ids=(approvals[0].entry_id, entry_id),
    )
