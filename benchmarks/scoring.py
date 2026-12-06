"""Union Accuracy scoring engine for the ARCHER benchmark.

Formula, per dimension::

    A_U = |{e in E_pred & E_gold : match(e)}| / |E_pred | E_gold|

Every element is a ``key -> value`` pair. A key present only in gold is a silent
omission (``missing``). A key present only in the prediction is a spurious
assertion (``spurious``). A key present on both sides whose values the matcher
rejects is ``mismatched``. Each of the three lowers the score because it stays in
the denominator and never enters the numerator.

Empty-set policy
----------------
* If the union of predicted and gold keys for a dimension is empty, the dimension
  reports ``accuracy = 1.0`` with ``vacuous = True``. Both sides assert nothing,
  so nothing disagrees.
* A vacuous dimension contributes 0 to the micro numerator and 0 to the micro
  denominator, so it can never inflate the micro aggregate.
* The overall micro score is ``sum(numerators) / sum(denominators)`` over the
  non-vacuous dimensions. If that overall denominator is 0, the overall accuracy
  is 1.0 and the overall result is marked vacuous.
* The macro score is the unweighted mean of the non-vacuous dimension
  accuracies, with the same 1.0 / vacuous fallback when none exist.

Tolerances live in :class:`ScoringConfig` and are written to ``results.json``.
This module is pure Python: no LLM, network or package-specific imports.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Hashable, Mapping
from dataclasses import dataclass
from typing import Any

Key = Hashable
Value = Any
Matcher = Callable[[Key, Value, Value], bool]

EMPTY_SET_POLICY = "vacuous_1.0_excluded_from_micro"


@dataclass(frozen=True)
class ScoringConfig:
    """Documented comparison tolerances."""

    usd_abs: float = 0.01
    compliance_value_abs: float = 1e-6
    empty_set_policy: str = EMPTY_SET_POLICY

    def to_dict(self) -> dict[str, Any]:
        return {
            "tolerances": {
                "usd_abs": self.usd_abs,
                "compliance_value_abs": self.compliance_value_abs,
            },
            "empty_set_policy": self.empty_set_policy,
        }


def exact(key: Key, pred: Value, gold: Value) -> bool:
    """Default matcher: strict equality."""
    return bool(pred == gold)


def within_abs(tolerance: float) -> Matcher:
    """Build a matcher that treats numbers within ``tolerance`` as equal.

    Non-numeric values fall back to strict equality. Booleans are not numbers.
    """

    def _matcher(key: Key, pred: Value, gold: Value) -> bool:
        if _is_number(pred) and _is_number(gold):
            return math.isclose(float(pred), float(gold), rel_tol=0.0, abs_tol=tolerance)
        return bool(pred == gold)

    return _matcher


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _sort_key(key: Key) -> tuple[str, str]:
    return (type(key).__name__, repr(key))


def _sorted_keys(keys: Any) -> list[Key]:
    return sorted(keys, key=_sort_key)


def _key_json(key: Key) -> str:
    if isinstance(key, tuple):
        return "::".join(str(part) for part in key)
    return str(key)


@dataclass(frozen=True)
class DimensionScore:
    """Union Accuracy result for one dimension."""

    numerator: int
    denominator: int
    matched: tuple[Key, ...]
    missing: tuple[Key, ...]
    spurious: tuple[Key, ...]
    mismatched: tuple[Key, ...]
    accuracy: float
    vacuous: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "numerator": self.numerator,
            "denominator": self.denominator,
            "accuracy": self.accuracy,
            "vacuous": self.vacuous,
            "matched": [_key_json(k) for k in self.matched],
            "missing": [_key_json(k) for k in self.missing],
            "spurious": [_key_json(k) for k in self.spurious],
            "mismatched": [_key_json(k) for k in self.mismatched],
        }


def union_accuracy(
    pred: Mapping[Key, Value],
    gold: Mapping[Key, Value],
    *,
    matcher: Matcher = exact,
) -> DimensionScore:
    """Score one dimension with Union Accuracy."""
    pred_keys = set(pred)
    gold_keys = set(gold)
    both = _sorted_keys(pred_keys & gold_keys)

    matched: list[Key] = []
    mismatched: list[Key] = []
    for key in both:
        if matcher(key, pred[key], gold[key]):
            matched.append(key)
        else:
            mismatched.append(key)

    missing = _sorted_keys(gold_keys - pred_keys)
    spurious = _sorted_keys(pred_keys - gold_keys)
    denominator = len(pred_keys | gold_keys)
    numerator = len(matched)
    vacuous = denominator == 0
    accuracy = 1.0 if vacuous else numerator / denominator
    return DimensionScore(
        numerator=numerator,
        denominator=denominator,
        matched=tuple(matched),
        missing=tuple(missing),
        spurious=tuple(spurious),
        mismatched=tuple(mismatched),
        accuracy=accuracy,
        vacuous=vacuous,
    )


@dataclass(frozen=True)
class AggregateScore:
    """Micro and macro overall scores across dimensions."""

    micro_accuracy: float
    macro_accuracy: float
    numerator: int
    denominator: int
    vacuous: bool
    per_dimension: Mapping[str, DimensionScore]

    def to_dict(self) -> dict[str, Any]:
        return {
            "micro_accuracy": self.micro_accuracy,
            "macro_accuracy": self.macro_accuracy,
            "numerator": self.numerator,
            "denominator": self.denominator,
            "vacuous": self.vacuous,
            "per_dimension": {
                name: self.per_dimension[name].to_dict() for name in sorted(self.per_dimension)
            },
        }


def aggregate_scores(scores: Mapping[str, DimensionScore]) -> AggregateScore:
    """Combine dimension scores into micro and macro overall accuracy."""
    numerator = 0
    denominator = 0
    accuracies: list[float] = []
    for name in sorted(scores):
        score = scores[name]
        if score.vacuous:
            continue
        numerator += score.numerator
        denominator += score.denominator
        accuracies.append(score.accuracy)

    if denominator == 0:
        micro = 1.0
        macro = 1.0
        vacuous = True
    else:
        micro = numerator / denominator
        macro = math.fsum(accuracies) / len(accuracies)
        vacuous = False
    return AggregateScore(
        micro_accuracy=micro,
        macro_accuracy=macro,
        numerator=numerator,
        denominator=denominator,
        vacuous=vacuous,
        per_dimension=dict(scores),
    )
