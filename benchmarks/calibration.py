"""Verdict calibration and hallucination metrics for the ARCHER benchmark.

Verdict calibration
-------------------
For each of ``FAIL``, ``ALERT`` and ``MANUAL_CHECK`` the module reports precision and
recall over verdict elements matched by key:

* key on both sides: if the predicted and gold verdicts are equal and the verdict is
  ``v``, that is a TP for ``v``. If they differ, it is an FP for the predicted verdict
  and an FN for the gold verdict.
* key only in gold (missing prediction): FN for the gold verdict.
* key only in prediction (spurious): FP for the predicted verdict.

A zero denominator yields ``None`` with a ``reason`` string, never ``0.0``.

Hallucination metrics read only the Validator Service outcome. This module contains no
citation logic of its own, no LLM and no network access.
"""

from __future__ import annotations

from collections.abc import Hashable, Mapping
from typing import Any

from aegis_procure.services.validator_service import ValidationOutcome

CALIBRATED_VERDICTS: tuple[str, ...] = ("FAIL", "ALERT", "MANUAL_CHECK")
ALL_VERDICTS: tuple[str, ...] = ("PASS", "FAIL", "ALERT", "MANUAL_CHECK", "NA")

NO_CITATIONS_BASIS = "no_citations_checked"


def _verdict_str(value: Any) -> str:
    """Return the plain verdict string (handles enum members with ``.value``)."""
    return str(getattr(value, "value", value))


def _ratio(numerator: int, denominator: int, reason: str) -> dict[str, Any]:
    if denominator == 0:
        return {"value": None, "reason": reason}
    return {"value": numerator / denominator, "reason": None}


def verdict_calibration(
    pred_verdicts: Mapping[Hashable, str],
    gold_verdicts: Mapping[Hashable, str],
) -> dict[str, Any]:
    """Per-verdict precision/recall plus the distribution of predicted verdicts."""
    tp = dict.fromkeys(ALL_VERDICTS, 0)
    fp = dict.fromkeys(ALL_VERDICTS, 0)
    fn = dict.fromkeys(ALL_VERDICTS, 0)
    distribution = dict.fromkeys(ALL_VERDICTS, 0)

    pred = {key: _verdict_str(v) for key, v in pred_verdicts.items()}
    gold = {key: _verdict_str(v) for key, v in gold_verdicts.items()}

    for verdict in pred.values():
        distribution[verdict] = distribution.get(verdict, 0) + 1

    for key in pred.keys() | gold.keys():
        p = pred.get(key)
        g = gold.get(key)
        if p is not None and g is not None:
            if p == g:
                tp[p] = tp.get(p, 0) + 1
            else:
                fp[p] = fp.get(p, 0) + 1
                fn[g] = fn.get(g, 0) + 1
        elif g is not None:
            fn[g] = fn.get(g, 0) + 1
        elif p is not None:
            fp[p] = fp.get(p, 0) + 1

    per_verdict: dict[str, Any] = {}
    for verdict in CALIBRATED_VERDICTS:
        t, f_p, f_n = tp[verdict], fp[verdict], fn[verdict]
        precision = _ratio(t, t + f_p, f"no predicted {verdict} verdicts (TP + FP = 0)")
        recall = _ratio(t, t + f_n, f"no gold {verdict} verdicts (TP + FN = 0)")
        per_verdict[verdict] = {
            "precision": precision["value"],
            "precision_reason": precision["reason"],
            "recall": recall["value"],
            "recall_reason": recall["reason"],
            "tp": t,
            "fp": f_p,
            "fn": f_n,
        }

    return {
        "per_verdict": per_verdict,
        "verdict_distribution": {v: distribution[v] for v in ALL_VERDICTS},
        "total_predicted": len(pred),
        "total_gold": len(gold),
    }


def hallucination_metrics(validation: ValidationOutcome) -> dict[str, Any]:
    """Hallucination counts taken solely from the Validator Service outcome."""
    total = len(validation.citation_results)
    invalid = len(validation.invalid_results)
    if total == 0:
        rate = 0.0
        basis = NO_CITATIONS_BASIS
    else:
        rate = invalid / total
        basis = "invalid_over_total_citations"
    return {
        "hallucination_count": invalid,
        "total_citations_checked": total,
        "verified_citation_count": total - invalid,
        "hallucination_rate": rate,
        "hallucination_rate_basis": basis,
        "inconsistency_count": len(validation.report.inconsistencies_found),
    }
