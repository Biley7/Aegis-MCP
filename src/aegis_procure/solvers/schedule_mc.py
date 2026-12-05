"""Monte Carlo schedule risk solver (deterministic, no LLM)."""

from __future__ import annotations

from typing import Literal

import numpy as np
from pydantic import Field, model_validator

from aegis_procure.contracts import BomScheduleNode, FrozenModel, LeadTimeForecast

SEED: int = 42
TRIALS: int = 5000


class RiskDistribution(FrozenModel):
    node_id: str
    kind: Literal["triangular", "pert"]
    low_weeks: float = Field(ge=0)
    mode_weeks: float = Field(ge=0)
    high_weeks: float = Field(ge=0)
    risk_driver: str

    @model_validator(mode="after")
    def _ordered(self) -> RiskDistribution:
        if not (self.low_weeks <= self.mode_weeks <= self.high_weeks):
            raise ValueError(
                f"RiskDistribution for node {self.node_id!r} must satisfy "
                f"low_weeks <= mode_weeks <= high_weeks, got "
                f"low={self.low_weeks}, mode={self.mode_weeks}, high={self.high_weeks}"
            )
        return self


def _draw(dist: RiskDistribution, rng: np.random.Generator) -> np.ndarray:
    low, mode, high = dist.low_weeks, dist.mode_weeks, dist.high_weeks
    if high == low:
        return np.full(TRIALS, float(high))
    if dist.kind == "triangular":
        return rng.triangular(low, mode, high, size=TRIALS)
    mean = (low + 4 * mode + high) / 6
    alpha = 1 + 4 * (mean - low) / (high - low)
    beta_param = 1 + 4 * (high - mean) / (high - low)
    return low + rng.beta(alpha, beta_param, size=TRIALS) * (high - low)


def _topological_order(nodes: list[BomScheduleNode]) -> list[str]:
    ids = {n.node_id for n in nodes}
    indegree: dict[str, int] = {}
    dependents: dict[str, list[str]] = {n.node_id: [] for n in nodes}
    for n in nodes:
        deps = set(n.depends_on)
        missing = deps - ids
        if missing:
            raise ValueError(f"Node {n.node_id!r} depends on unknown nodes: {sorted(missing)}")
        indegree[n.node_id] = len(deps)
        for d in deps:
            dependents[d].append(n.node_id)
    ready = [n.node_id for n in nodes if indegree[n.node_id] == 0]
    order: list[str] = []
    while ready:
        current = ready.pop(0)
        order.append(current)
        for child in dependents[current]:
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
    if len(order) != len(ids):
        raise ValueError("Cyclic dependency detected in schedule nodes")
    return order


def simulate(
    nodes: list[BomScheduleNode],
    distributions: list[RiskDistribution],
    ld_per_day_usd: float,
) -> list[LeadTimeForecast]:
    """Run a seeded Monte Carlo schedule simulation with dependency-scoped delay propagation."""
    rng = np.random.default_rng(SEED)
    node_map = {n.node_id: n for n in nodes}
    dist_map: dict[str, RiskDistribution] = {d.node_id: d for d in distributions}
    order = _topological_order(nodes)

    completion: dict[str, np.ndarray] = {}
    drivers: dict[str, set[str]] = {}
    # Draw in input order so sampling is independent of graph shape.
    own: dict[str, np.ndarray] = {}
    for n in nodes:
        dist = dist_map.get(n.node_id)
        if dist is None:
            own[n.node_id] = np.full(TRIALS, float(n.supplier_lead_time_weeks_p50))
        else:
            own[n.node_id] = _draw(dist, rng)

    for node_id in order:
        node = node_map[node_id]
        samples = own[node_id]
        found: set[str] = set()
        dist = dist_map.get(node_id)
        if dist is not None:
            found.add(dist.risk_driver)
        if node.depends_on:
            dep_ids = list(dict.fromkeys(node.depends_on))
            dep_max = np.max([completion[d] for d in dep_ids], axis=0)
            samples = np.maximum(samples, dep_max)
            for d in dep_ids:
                found |= drivers[d]
        completion[node_id] = samples
        drivers[node_id] = found

    forecasts: list[LeadTimeForecast] = []
    for node in nodes:
        samples = completion[node.node_id]
        p50, p80, p95 = (float(x) for x in np.percentile(samples, [50, 80, 95]))
        slip_days = (p80 - node.supplier_lead_time_weeks_p50) * 7.0
        forecasts.append(
            LeadTimeForecast(
                node_id=node.node_id,
                p50_weeks=p50,
                p80_weeks=p80,
                p95_weeks=p95,
                slip_probability=float(np.mean(samples > node.supplier_lead_time_weeks_p50)),
                expected_slip_days_p80=slip_days,
                ld_exposure_usd=max(0.0, slip_days) * ld_per_day_usd,
                risk_drivers=sorted(drivers[node.node_id]),
            )
        )
    return forecasts
