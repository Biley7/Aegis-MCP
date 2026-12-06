"""Dimension extractors for the ARCHER benchmark.

Each dimension turns a :class:`PipelineRun` (prediction side) and the package's
``y_gold.json`` (gold side) into ``key -> value`` maps plus a matcher that the
Union Accuracy engine in :mod:`benchmarks.scoring` consumes.

This module is the only place in ``src`` and ``benchmarks`` that reads
``y_gold.json`` (:func:`load_gold`). Comparison fields mirror the ones proven by
``tests/test_pipeline.py::test_reports_match_gold`` and
``test_gate_and_validation_match_gold``; the 0.01 USD tolerance relaxes the exact
money equality used there. Package, vendor and document identifiers are never
hard-coded: keys come from the data, and the LD milestone id comes from the
package's ``schedule_cpm.json``.

Rules enforced here:

* ``citation_doc_ids`` use subset scoring (extra real citations never lower the score).
* Contractual LD is the single forecast ``{vendor_id}::{ld_milestone_node_id}``.
  Exposure is never combined across nodes.
* ``INCLUDED_ZERO`` and ``BLANK_MISSING`` are distinct statuses (strict equality).
* Governance reads only ``run.gate``; human decisions are never consulted.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from benchmarks.scoring import (
    DimensionScore,
    Matcher,
    ScoringConfig,
    union_accuracy,
)

DIMENSIONS: tuple[str, ...] = ("compliance", "bid", "schedule", "prequal", "governance")
GOLD_FILE = "y_gold.json"
SCHEDULE_FILE = "schedule_cpm.json"
TWO_MILLION_USD = 2_000_000.0
NO_LD_CLASS = "NO_LD_EXPOSURE"
LD_CLASS = "LD_EXPOSURE"

PredMap = Mapping[str, Any]


@dataclass(frozen=True)
class DimensionInput:
    """Prediction map, gold map and matcher for one dimension."""

    pred_map: PredMap
    gold_map: PredMap
    matcher: Matcher


@dataclass(frozen=True)
class Predictions:
    """Dimension name -> prediction map. Baselines may fill it directly."""

    maps: Mapping[str, PredMap] = field(default_factory=dict)

    def get(self, dimension: str) -> PredMap:
        return self.maps.get(dimension, {})


# ---------------------------------------------------------------------------
# Gold and schedule readers
# ---------------------------------------------------------------------------


def load_gold(package_dir: Path | str) -> dict[str, Any]:
    """Read the Gold_Oracle of one package. The only reader of ``y_gold.json``."""
    path = Path(package_dir) / GOLD_FILE
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: gold oracle must be a JSON object")
    return data


def load_ld_milestone_id(package_dir: Path | str) -> str:
    """Contractual LD milestone node id from the package's ``schedule_cpm.json``."""
    path = Path(package_dir) / SCHEDULE_FILE
    data = json.loads(path.read_text(encoding="utf-8"))
    milestone = data.get("ld_milestone_node_id") if isinstance(data, dict) else None
    if not isinstance(milestone, str) or not milestone:
        raise ValueError(f"{path}: missing ld_milestone_node_id")
    return milestone


# ---------------------------------------------------------------------------
# Matching helpers
# ---------------------------------------------------------------------------


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _close(a: Any, b: Any, tol: float) -> bool:
    """Numbers within ``tol``; both ``None`` match; anything else needs equality."""
    if a is None or b is None:
        return a is None and b is None
    if _is_number(a) and _is_number(b):
        return math.isclose(float(a), float(b), rel_tol=0.0, abs_tol=tol)
    return bool(a == b)


def _text(value: Any) -> Any:
    """Enum members compare by value, so enums and plain strings interoperate."""
    return value.value if isinstance(value, Enum) else value


def _as_set(values: Any) -> frozenset[Any]:
    return frozenset(_text(v) for v in (values or ()))


# ---------------------------------------------------------------------------
# Compliance
# ---------------------------------------------------------------------------


def _compliance_pred(run: Any) -> dict[str, Any]:
    return {
        r.requirement_id: {
            "verdict": _text(r.verdict),
            "claimed_value": r.claimed_value,
            "required_value": r.required_value,
            "unit_normalized": r.unit_normalized,
            "doc_ids": frozenset(c.doc_id for c in r.citations),
        }
        for r in run.result.compliance_report.results
    }


def _compliance_gold(gold: Mapping[str, Any]) -> dict[str, Any]:
    return {
        g["requirement_id"]: {
            "verdict": g["expected_verdict"],
            "claimed_value": g["claimed_value"],
            "required_value": g["required_value"],
            "unit_normalized": g["unit_normalized"],
            "doc_ids": frozenset(g["citation_doc_ids"]),
        }
        for g in gold["compliance"]
    }


def _compliance_matcher(config: ScoringConfig) -> Matcher:
    tol = config.compliance_value_abs

    def match(key: Any, pred: Any, gold: Any) -> bool:
        return (
            pred["verdict"] == gold["verdict"]
            and _close(pred["claimed_value"], gold["claimed_value"], tol)
            and _close(pred["required_value"], gold["required_value"], tol)
            and pred["unit_normalized"] == gold["unit_normalized"]
            and set(gold["doc_ids"]) <= set(pred["doc_ids"])
        )

    return match


# ---------------------------------------------------------------------------
# Bid: line status, quantities, plugs, landed cost
# ---------------------------------------------------------------------------


def _bid_pred(run: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    report = run.result.bid_leveling_report
    for bid in report.vendor_bids:
        for li in bid.line_items:
            out[f"line::{bid.vendor_id}::{li.line_id}"] = _text(li.price_status)
        for adj in bid.plug_adjustments:
            out[f"plug::{bid.vendor_id}::{adj.line_id}"] = {
                "cwicr_id": adj.cwicr_id,
                "plug_amount_usd": adj.plug_amount_usd,
            }
    evidence = run.bid_leveling
    landed = {lc.vendor_id: lc for lc in evidence.landed_costs} if evidence is not None else {}
    for bid in report.vendor_bids:
        lc = landed.get(bid.vendor_id)
        out[f"landed::{bid.vendor_id}"] = {
            "base_quoted_total_usd": bid.base_quoted_total_usd,
            "plug_cost_total_usd": bid.plug_cost_total_usd,
            "revision_adjustment_total_usd": bid.revision_adjustment_total_usd,
            "true_landed_cost_usd": bid.true_landed_cost_usd,
            "landed_cost_complete": lc.landed_cost_complete if lc is not None else None,
            "unresolved_line_ids": (frozenset(lc.unresolved_line_ids) if lc is not None else None),
        }
    if evidence is not None:
        for ev in evidence.vendor_evidence:
            for ln in ev.lines:
                out[f"qty::{ev.vendor_id}::{ln.line_id}"] = (
                    ln.quoted_quantity,
                    ln.required_quantity,
                )
    return out


def _bid_gold(gold: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for g in gold["bid_lines"]:
        out[f"line::{g['vendor_id']}::{g['line_id']}"] = g["expected_price_status"]
        out[f"qty::{g['vendor_id']}::{g['line_id']}"] = (
            g["quoted_quantity"],
            g["required_quantity"],
        )
    for g in gold["cwicr_adjustments"]:
        out[f"plug::{g['vendor_id']}::{g['line_id']}"] = {
            "cwicr_id": g["cwicr_id"],
            "plug_amount_usd": g["plug_amount_usd"],
        }
    for g in gold["landed_cost"]:
        out[f"landed::{g['vendor_id']}"] = {
            "base_quoted_total_usd": g["base_quoted_total_usd"],
            "plug_cost_total_usd": g["plug_cost_total_usd"],
            "revision_adjustment_total_usd": g["revision_adjustment_total_usd"],
            "true_landed_cost_usd": g["true_landed_cost_usd"],
            "landed_cost_complete": g["landed_cost_complete"],
            "unresolved_line_ids": frozenset(g["unresolved_line_ids"]),
        }
    return out


_LANDED_MONEY = (
    "base_quoted_total_usd",
    "plug_cost_total_usd",
    "revision_adjustment_total_usd",
    "true_landed_cost_usd",
)


def _bid_matcher(config: ScoringConfig) -> Matcher:
    tol = config.usd_abs

    def match(key: Any, pred: Any, gold: Any) -> bool:
        kind = str(key).split("::", 1)[0]
        if kind == "line":
            return bool(pred == gold)  # enum-string equality: INCLUDED_ZERO != BLANK_MISSING
        if kind == "qty":
            return bool(
                isinstance(pred, tuple)
                and len(pred) == len(gold)
                and all(_close(p, g, 1e-9) for p, g in zip(pred, gold, strict=True))
            )
        if kind == "plug":
            return pred["cwicr_id"] == gold["cwicr_id"] and _close(
                pred["plug_amount_usd"], gold["plug_amount_usd"], tol
            )
        if kind == "landed":
            return (
                all(_close(pred[f], gold[f], tol) for f in _LANDED_MONEY)
                and pred["landed_cost_complete"] == gold["landed_cost_complete"]
                and pred["unresolved_line_ids"] == gold["unresolved_line_ids"]
            )
        return bool(pred == gold)

    return match


# ---------------------------------------------------------------------------
# Schedule: single contractual LD forecast + OEM equivalents
# ---------------------------------------------------------------------------


def _schedule_pred(run: Any, ld_milestone_id: str) -> dict[str, Any]:
    suffix = f"::{ld_milestone_id}"
    out: dict[str, Any] = {}
    report = run.result.schedule_risk_report
    classes: dict[str, str] = {}
    if run.schedule_risk is not None:
        classes = {vr.vendor_id: _text(vr.ld_class) for vr in run.schedule_risk.vendor_risks}
    # One lookup per forecast whose node id is the contractual milestone key.
    for forecast in report.forecasts:
        if not forecast.node_id.endswith(suffix):
            continue
        vendor_id = forecast.node_id[: -len(suffix)]
        exposure = forecast.ld_exposure_usd
        out[forecast.node_id] = {
            "ld_class": classes.get(vendor_id, NO_LD_CLASS if exposure == 0 else LD_CLASS),
            "ld_exposure_usd": exposure,
        }
    for m in report.equivalents:
        out[f"equiv::{m.original_requirement_id}::{m.candidate_oem_sku}"] = {
            "match_confidence": m.match_confidence,
            "citation_doc_id": m.citation.doc_id,
        }
    return out


def _schedule_gold(gold: Mapping[str, Any], ld_milestone_id: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for g in gold["schedule"]:
        out[f"{g['vendor_id']}::{ld_milestone_id}"] = {
            "ld_class": g["ld_class"],
            "ld_exposure_lower_bound_usd": g["ld_exposure_lower_bound_usd"],
            "exceeds_2m": g["exceeds_2m"],
        }
    for g in gold["equivalents"]:
        out[f"equiv::{g['original_requirement_id']}::{g['candidate_oem_sku']}"] = {
            "match_confidence": g["match_confidence"],
            "citation_doc_id": g["citation_doc_id"],
        }
    return out


def _schedule_matcher(config: ScoringConfig) -> Matcher:
    def match(key: Any, pred: Any, gold: Any) -> bool:
        if str(key).startswith("equiv::"):
            return _close(pred["match_confidence"], gold["match_confidence"], 1e-9) and (
                pred["citation_doc_id"] == gold["citation_doc_id"]
            )
        exposure = pred["ld_exposure_usd"]
        return (
            pred["ld_class"] == gold["ld_class"]
            and exposure >= gold["ld_exposure_lower_bound_usd"]
            and (exposure > TWO_MILLION_USD) == gold["exceeds_2m"]
        )

    return match


# ---------------------------------------------------------------------------
# Prequalification
# ---------------------------------------------------------------------------


def _prequal_pred(run: Any) -> dict[str, Any]:
    return {
        c.vendor_id: {
            "verdict": _text(c.verdict),
            "risk_triggers": _as_set(c.risk_triggers),
            "bid_value_usd": c.bid_value_usd,
            "doc_ids": frozenset(x.doc_id for x in c.citations),
        }
        for c in run.result.prequalification_report.scorecards
    }


def _prequal_gold(gold: Mapping[str, Any]) -> dict[str, Any]:
    return {
        g["vendor_id"]: {
            "verdict": g["expected_verdict"],
            "risk_triggers": _as_set(g["expected_risk_triggers"]),
            "bid_value_usd": g["bid_value_usd"],
            "doc_ids": frozenset([g["citation_doc_id"]]),
        }
        for g in gold["prequal"]
    }


def _prequal_matcher(config: ScoringConfig) -> Matcher:
    def match(key: Any, pred: Any, gold: Any) -> bool:
        return (
            pred["verdict"] == gold["verdict"]
            and pred["risk_triggers"] == gold["risk_triggers"]
            and _close(pred["bid_value_usd"], gold["bid_value_usd"], config.usd_abs)
            and set(gold["doc_ids"]) <= set(pred["doc_ids"])
        )

    return match


# ---------------------------------------------------------------------------
# Governance (machine recommendation only)
# ---------------------------------------------------------------------------


_BIM_FINDING_PREFIX = re.compile(r"^BIM_[A-Z_]+:")


def _finding_ref(finding: str) -> str:
    """Gate BIM findings read ``BIM_<VERDICT>:<requirement_id>``; gold keeps the id only."""
    return _BIM_FINDING_PREFIX.sub("", finding, count=1)


def _governance_pred(run: Any) -> dict[str, Any]:
    gate = run.gate
    out: dict[str, Any] = {
        "package::decision": _text(gate.decision.decision),
        "package::recommended_vendor": gate.recommended_vendor_id,
        "package::findings": frozenset(_finding_ref(f) for f in gate.package_findings),
        "package::requires_human_approval": gate.decision.requires_human_approval,
    }
    for vendor_id, assessment in gate.per_vendor.items():
        out[f"vendor::{vendor_id}::decision"] = _text(assessment.decision)
        out[f"vendor::{vendor_id}::reasons"] = _as_set(assessment.reasons)
    return out


def _governance_gold(gold: Mapping[str, Any]) -> dict[str, Any]:
    h = gold["hcail"]
    out: dict[str, Any] = {
        "package::decision": h["package_decision"],
        "package::recommended_vendor": h["recommended_vendor_id"],
        "package::findings": _as_set(h["escalating_bim_findings"]),
        "package::requires_human_approval": h["requires_human_approval"],
    }
    for vendor_id, decision in h["per_vendor"].items():
        out[f"vendor::{vendor_id}::decision"] = decision
    for vendor_id, reasons in h["per_vendor_reasons"].items():
        out[f"vendor::{vendor_id}::reasons"] = _as_set(reasons)
    return out


def _governance_matcher(config: ScoringConfig) -> Matcher:
    def match(key: Any, pred: Any, gold: Any) -> bool:
        return bool(pred == gold)

    return match


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def predictions_from_run(run: Any, package_dir: Path | str) -> Predictions:
    """Fill a :class:`Predictions` from a ``PipelineRun``."""
    milestone = load_ld_milestone_id(package_dir)
    return Predictions(
        maps={
            "compliance": _compliance_pred(run),
            "bid": _bid_pred(run),
            "schedule": _schedule_pred(run, milestone),
            "prequal": _prequal_pred(run),
            "governance": _governance_pred(run),
        }
    )


def gold_inputs(
    package_dir: Path | str, config: ScoringConfig | None = None
) -> dict[str, tuple[PredMap, Matcher]]:
    """Gold map and matcher per dimension."""
    cfg = config or ScoringConfig()
    gold = load_gold(package_dir)
    milestone = load_ld_milestone_id(package_dir)
    return {
        "compliance": (_compliance_gold(gold), _compliance_matcher(cfg)),
        "bid": (_bid_gold(gold), _bid_matcher(cfg)),
        "schedule": (_schedule_gold(gold, milestone), _schedule_matcher(cfg)),
        "prequal": (_prequal_gold(gold), _prequal_matcher(cfg)),
        "governance": (_governance_gold(gold), _governance_matcher(cfg)),
    }


def dimension_inputs(
    run: Any, package_dir: Path | str, config: ScoringConfig | None = None
) -> dict[str, DimensionInput]:
    """Prediction map, gold map and matcher for every dimension of a run."""
    preds = predictions_from_run(run, package_dir)
    return _combine(preds, package_dir, config)


def _combine(
    preds: Predictions, package_dir: Path | str, config: ScoringConfig | None
) -> dict[str, DimensionInput]:
    golds = gold_inputs(package_dir, config)
    return {
        name: DimensionInput(preds.get(name), gold_map, matcher)
        for name, (gold_map, matcher) in golds.items()
    }


def score_predictions(
    preds: Predictions, package_dir: Path | str, config: ScoringConfig | None = None
) -> dict[str, DimensionScore]:
    """Score injected predictions (for baselines) against the package gold."""
    return {
        name: union_accuracy(d.pred_map, d.gold_map, matcher=d.matcher)
        for name, d in _combine(preds, package_dir, config).items()
    }


def score_run(
    run: Any, package_dir: Path | str, config: ScoringConfig | None = None
) -> dict[str, DimensionScore]:
    """Union Accuracy for every dimension of one pipeline run."""
    return score_predictions(predictions_from_run(run, package_dir), package_dir, config)


def verdict_maps(run: Any, package_dir: Path | str) -> dict[str, dict[str, dict[str, str]]]:
    """Key -> verdict maps for calibration: ``{dimension: {"pred": ..., "gold": ...}}``."""
    gold = load_gold(package_dir)
    return {
        "compliance": {
            "pred": {
                r.requirement_id: str(_text(r.verdict))
                for r in run.result.compliance_report.results
            },
            "gold": {g["requirement_id"]: g["expected_verdict"] for g in gold["compliance"]},
        },
        "prequal": {
            "pred": {
                c.vendor_id: str(_text(c.verdict))
                for c in run.result.prequalification_report.scorecards
            },
            "gold": {g["vendor_id"]: g["expected_verdict"] for g in gold["prequal"]},
        },
    }
