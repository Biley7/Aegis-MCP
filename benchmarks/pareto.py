"""Pareto frontier over (accuracy maximize, cost minimize, latency minimize).

Pure and deterministic. Only executed profiles with finite metrics and a single
shared ``execution_backend`` are compared. Everything else is excluded with a
reason; nothing here raises on bad input, so the harness stays robust.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

EXECUTED_STATUS = "executed"
SKIPPED_STATUS = "skipped"
MIXED_BACKEND_REASON = "mixed execution_backend"


@dataclass(frozen=True)
class Point:
    """Metrics for one profile."""

    accuracy: float | None
    cost_usd: float | None
    latency_ms: float | None
    status: str = EXECUTED_STATUS
    execution_backend: str | None = None
    exclusion_reason: str | None = None


@dataclass(frozen=True)
class ParetoResult:
    optimal: tuple[str, ...] = ()
    dominated: dict[str, list[str]] = field(default_factory=dict)
    excluded: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "optimal": list(self.optimal),
            "dominated": {k: list(self.dominated[k]) for k in sorted(self.dominated)},
            "excluded": {k: self.excluded[k] for k in sorted(self.excluded)},
        }


def _finite(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value)


def dominates(a: Point, b: Point) -> bool:
    """True when ``a`` is at least as good everywhere and strictly better somewhere."""
    at_least = (
        a.accuracy >= b.accuracy  # type: ignore[operator]
        and a.cost_usd <= b.cost_usd  # type: ignore[operator]
        and a.latency_ms <= b.latency_ms  # type: ignore[operator]
    )
    if not at_least:
        return False
    return (
        a.accuracy > b.accuracy  # type: ignore[operator]
        or a.cost_usd < b.cost_usd  # type: ignore[operator]
        or a.latency_ms < b.latency_ms  # type: ignore[operator]
    )


def _exclusion_reason(point: Point | None) -> str | None:
    if point is None:
        return "missing point"
    if point.status == SKIPPED_STATUS:
        return point.exclusion_reason or "profile skipped"
    if point.status != EXECUTED_STATUS:
        return point.exclusion_reason or f"status {point.status!r} is not executed"
    bad = [
        name
        for name, value in (
            ("accuracy", point.accuracy),
            ("cost_usd", point.cost_usd),
            ("latency_ms", point.latency_ms),
        )
        if not _finite(value)
    ]
    if bad:
        return "missing or non-finite metric: " + ", ".join(bad)
    if not point.execution_backend:
        return "missing execution_backend"
    return None


def pareto_frontier(points: Mapping[str, Point | None]) -> ParetoResult:
    """Compute optimal, dominated (with dominators) and excluded profiles.

    When comparable profiles span several backends, only the largest backend
    group is compared (ties go to the alphabetically first backend); the rest
    are excluded with reason ``mixed execution_backend``.
    """
    excluded: dict[str, str] = {}
    comparable: dict[str, Point] = {}
    for name in sorted(points):
        point = points[name]
        reason = _exclusion_reason(point)
        if reason is not None:
            excluded[name] = reason
        else:
            assert point is not None
            comparable[name] = point

    counts = Counter(p.execution_backend for p in comparable.values())
    if len(counts) > 1:
        keep = sorted(counts, key=lambda b: (-counts[b], str(b)))[0]
        for name in sorted(comparable):
            backend = comparable[name].execution_backend
            if backend != keep:
                excluded[name] = f"{MIXED_BACKEND_REASON}: {backend} (compared backend: {keep})"
                del comparable[name]

    optimal: list[str] = []
    dominated: dict[str, list[str]] = {}
    for name in sorted(comparable):
        dominators = [
            other
            for other in sorted(comparable)
            if other != name and dominates(comparable[other], comparable[name])
        ]
        if dominators:
            dominated[name] = dominators
        else:
            optimal.append(name)
    return ParetoResult(optimal=tuple(optimal), dominated=dominated, excluded=excluded)
