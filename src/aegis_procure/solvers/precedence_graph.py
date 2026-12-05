"""Deterministic spec-precedence resolution. No LLM imports."""

from __future__ import annotations

from datetime import UTC, datetime

from aegis_procure.contracts import FrozenModel, SpecRequirement

_AUTHORITY_RANK: dict[str, int] = {
    "RFI": 3,
    "ADDENDUM": 2,
    "BIM_REV_B": 1,
    "BASE_SPEC": 0,
}

# Earliest possible value; used for comparison only, never written to output.
_MIN_TIMESTAMP = datetime.min.replace(tzinfo=UTC)


class PrecedenceResolution(FrozenModel):
    parameter: str
    winning_requirement: SpecRequirement
    superseded_requirements: list[SpecRequirement]


def _comparable_timestamp(req: SpecRequirement) -> datetime:
    ts = req.timestamp
    if ts is None:
        return _MIN_TIMESTAMP
    if ts.tzinfo is None or ts.utcoffset() is None:
        return ts.replace(tzinfo=UTC)
    return ts


def resolve_precedence(candidates: list[SpecRequirement]) -> PrecedenceResolution:
    """Pick the governing requirement for one parameter.

    Order: highest authority rank, then latest timestamp (missing timestamp
    sorts earliest), then lexicographically smallest ``requirement_id``.
    Every input candidate ends up in the winner or the superseded list,
    unmodified.
    """
    if not candidates:
        raise ValueError("resolve_precedence requires at least one candidate")

    parameters = {c.parameter for c in candidates}
    if len(parameters) != 1:
        raise ValueError(f"all candidates must share the same parameter; got {sorted(parameters)}")

    # Sort by id first, then a stable descending sort on (rank, timestamp):
    # equal keys keep ascending requirement_id order.
    ordered = sorted(candidates, key=lambda c: c.requirement_id)
    ordered.sort(
        key=lambda c: (_AUTHORITY_RANK[c.authority], _comparable_timestamp(c)),
        reverse=True,
    )

    return PrecedenceResolution(
        parameter=ordered[0].parameter,
        winning_requirement=ordered[0],
        superseded_requirements=ordered[1:],
    )
