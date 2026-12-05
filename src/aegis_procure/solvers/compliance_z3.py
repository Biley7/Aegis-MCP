"""Deterministic compliance checking: unit normalization and clause evaluation.

This module must not import any LLM SDK.
"""

from __future__ import annotations

import math
from fractions import Fraction

import z3

from aegis_procure.contracts import ClauseAuditResult, SpecRequirement, SubmittalClaim, Verdict

_UNIT_DIMENSIONS: dict[str, tuple[str, float]] = {
    # unit -> (dimension, factor to dimension base unit)
    "A": ("current", 1.0),
    "kA": ("current", 1_000.0),
    "V": ("voltage", 1.0),
    "kV": ("voltage", 1_000.0),
    "kW": ("power", 1_000.0),
    "Tons": ("cooling_capacity", 3.5168),  # refrigeration tons -> kW_th
    "GPM": ("flow", 0.0630902),  # -> L/s
    "L/s": ("flow", 1.0),
}


class UnsupportedUnitError(ValueError):
    """Raised when a unit string is not in _UNIT_DIMENSIONS."""


class IncompatibleDimensionError(ValueError):
    """Raised when two units belong to different physical dimensions."""


def normalize(value: float, unit: str) -> tuple[float, str]:
    """Return (value_in_dimension_base_unit, dimension).

    Raises UnsupportedUnitError for an unknown unit string.
    """
    try:
        dimension, factor = _UNIT_DIMENSIONS[unit]
    except KeyError:
        raise UnsupportedUnitError(f"Unsupported unit: {unit!r}") from None
    return (value * factor, dimension)


def is_requirement_applicable(requirement: SpecRequirement, claim: SubmittalClaim) -> bool:
    """Minimal applicability check: the claim must reference the requirement."""
    return requirement.requirement_id == claim.requirement_id


def _to_float(value: object) -> float | None:
    """Parse a finite float from a number or numeric string; None if ambiguous."""
    if isinstance(value, bool):
        return None
    try:
        result = float(value.strip()) if isinstance(value, str) else float(value)  # type: ignore[arg-type]
    except (ValueError, TypeError):
        return None
    return result if math.isfinite(result) else None


def _real(value: float) -> z3.RealNumRef:
    """Exact Z3 rational for a float (avoids binary/decimal rounding surprises)."""
    frac = Fraction(value)
    return z3.RealVal(f"{frac.numerator}/{frac.denominator}")


def evaluate_clause(requirement: SpecRequirement, claim: SubmittalClaim) -> ClauseAuditResult:
    """Evaluate one submittal claim against one spec requirement.

    Always returns a ClauseAuditResult; never raises for bad evidence.

    NA is NOT decided here. A caller must filter non-applicable requirements
    first (e.g. with ``is_requirement_applicable``) and emit Verdict.NA itself
    without calling this function.

    Order: None -> ALERT; flag; enum_in; numeric (>=, <=, ==, range) with unit
    normalization and a Z3 Solver().check() deciding PASS (sat) / FAIL (unsat).
    Unparseable values, malformed ranges, and unit/dimension problems ->
    MANUAL_CHECK.
    """
    cited = [requirement.citation, claim.citation]
    claimed = claim.claimed_value
    required = requirement.required_value
    op = requirement.operator

    def result(verdict: Verdict, rationale: str, normalized: bool = False) -> ClauseAuditResult:
        return ClauseAuditResult(
            requirement_id=requirement.requirement_id,
            verdict=verdict,
            required_value=required,
            claimed_value=claimed,
            unit_normalized=normalized,
            citations=cited,
            rationale=rationale,
        )

    if claimed is None:
        return result(Verdict.ALERT, "Missing or malformed source evidence: claimed_value is None")

    if op == "flag":
        if not isinstance(claimed, bool) or not isinstance(required, bool):
            return result(
                Verdict.MANUAL_CHECK,
                f"Flag comparison needs boolean values; got claimed={claimed!r}, "
                f"required={required!r}",
            )
        ok = claimed == required
        return result(
            Verdict.PASS if ok else Verdict.FAIL,
            f"Flag {'matches' if ok else 'does not match'}: claimed {claimed}, required {required}",
        )

    if op == "enum_in":
        if not isinstance(claimed, str) or not isinstance(required, list):
            return result(
                Verdict.MANUAL_CHECK,
                f"enum_in needs a string claim and a list of allowed values; "
                f"got claimed={claimed!r}",
            )
        ok = claimed in required
        return result(
            Verdict.PASS if ok else Verdict.FAIL,
            f"Claimed {claimed!r} is {'in' if ok else 'not in'} allowed set {required!r}",
        )

    # Numeric operators: >=, <=, ==, range
    claimed_num = _to_float(claimed)
    if claimed_num is None:
        return result(
            Verdict.MANUAL_CHECK,
            f"Ambiguous or unparseable claimed value {claimed!r}; manual check required",
        )

    if op == "range":
        if not isinstance(required, list) or len(required) != 2:
            return result(Verdict.MANUAL_CHECK, "Malformed range requirement: expected [low, high]")
        bounds = [_to_float(b) for b in required]
        if bounds[0] is None or bounds[1] is None:
            return result(Verdict.MANUAL_CHECK, "Malformed range requirement: non-numeric bound")
        req_nums = [bounds[0], bounds[1]]
    else:
        single = _to_float(required)
        if single is None:
            return result(Verdict.MANUAL_CHECK, f"Requirement value {required!r} is not numeric")
        req_nums = [single]

    normalized = False
    if requirement.unit is not None and claim.unit is not None:
        try:
            claimed_num, claim_dim = normalize(claimed_num, claim.unit)
            req_norm = [normalize(r, requirement.unit) for r in req_nums]
            req_dim = req_norm[0][1]
            if claim_dim != req_dim:
                raise IncompatibleDimensionError(
                    f"Dimension mismatch: claim unit {claim.unit!r} is {claim_dim}, "
                    f"requirement unit {requirement.unit!r} is {req_dim}"
                )
            req_nums = [r[0] for r in req_norm]
        except (UnsupportedUnitError, IncompatibleDimensionError) as exc:
            return result(Verdict.MANUAL_CHECK, f"Unit problem, not evaluated numerically: {exc}")
        normalized = True

    solver = z3.Solver()
    x = z3.Real("x")
    solver.add(x == _real(claimed_num))
    if op == ">=":
        solver.add(x >= _real(req_nums[0]))
    elif op == "<=":
        solver.add(x <= _real(req_nums[0]))
    elif op == "==":
        solver.add(x == _real(req_nums[0]))
    else:  # range
        solver.add(x >= _real(req_nums[0]), x <= _real(req_nums[1]))

    outcome = solver.check()
    if outcome == z3.sat:
        verdict = Verdict.PASS
    elif outcome == z3.unsat:
        verdict = Verdict.FAIL
    else:
        return result(Verdict.MANUAL_CHECK, "Solver returned unknown", normalized)
    suffix = " (unit-normalized)" if normalized else ""
    return result(
        verdict,
        f"Claimed {claimed!r} {'satisfies' if verdict == Verdict.PASS else 'violates'} "
        f"{op} {required!r}{suffix}",
        normalized,
    )
