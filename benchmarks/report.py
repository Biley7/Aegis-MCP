"""Markdown report generated from the in-memory benchmark result object.

``render_report`` reads only the ``results.json``-shaped mapping returned by
``benchmarks.eval_archer.run_benchmark``; it recomputes nothing. No package, vendor or
document identifier is written here: all names come from the result object.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

DIMENSION_ORDER = ("compliance", "bid", "schedule", "prequal", "governance")


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.2f}%"


def _usd(value: float | None) -> str:
    return "n/a" if value is None else f"${value:,.4f}"


def _ms(value: float | None) -> str:
    return "n/a" if value is None else f"{value:,.0f} ms"


def _row(cells: Sequence[Any]) -> str:
    return "| " + " | ".join(str(c).replace("|", "\\|") for c in cells) + " |"


def _table(header: Sequence[str], rows: Sequence[Sequence[Any]]) -> list[str]:
    lines = [_row(header), _row(["---"] * len(header))]
    lines += [_row(r) for r in rows]
    lines.append("")
    return lines


def _basis(profile: Mapping[str, Any]) -> tuple[str, str]:
    return str(profile.get("cost_basis") or "n/a"), str(profile.get("latency_basis") or "n/a")


def _scope_rows(
    profiles: Sequence[Mapping[str, Any]], scope: str, package_id: str | None
) -> list[list[Any]]:
    rows: list[list[Any]] = []
    for p in profiles:
        if p["status"] != "executed":
            rows.append([p["profile_id"], "skipped", "-", "-", "-", "-", p["skipped_reason"]])
            continue
        block = p["aggregate"] if package_id is None else p["per_package"][package_id]
        m = block["metrics"]
        cost_b, lat_b = _basis(p)
        rows.append(
            [
                p["profile_id"],
                "executed",
                _pct(m["union_accuracy"]),
                _pct(m["hallucination_rate"]),
                f"{_usd(m['avg_cost_usd'])} ({cost_b})",
                f"{_ms(m['avg_latency_ms'])} ({lat_b})",
                f"cost_status={block['cost_status']}",
            ]
        )
    return rows


_COMPARISON_HEADER = (
    "Profile",
    "Status",
    "Union Accuracy",
    "Hallucination rate",
    "Avg cost",
    "Avg latency",
    "Notes",
)


def _dimension_table(profiles: Sequence[Mapping[str, Any]], package_id: str | None) -> list[str]:
    header = ["Profile", *DIMENSION_ORDER, "Overall (micro)", "Overall (macro)"]
    rows: list[list[Any]] = []
    for p in profiles:
        if p["status"] != "executed":
            continue
        block = p["aggregate"] if package_id is None else p["per_package"][package_id]
        breakdown = block["per_dimension_breakdown"]
        cells: list[Any] = [p["profile_id"]]
        for name in DIMENSION_ORDER:
            dim = breakdown["per_dimension"][name]
            tag = " (vacuous)" if dim["vacuous"] else f" ({dim['numerator']}/{dim['denominator']})"
            cells.append(_pct(dim["accuracy"]) + tag)
        cells.append(_pct(breakdown["micro_accuracy"]))
        cells.append(_pct(breakdown["macro_accuracy"]))
        rows.append(cells)
    return _table(header, rows) if rows else ["No executed profiles.", ""]


def _hallucination_table(
    profiles: Sequence[Mapping[str, Any]], package_id: str | None
) -> list[str]:
    rows: list[list[Any]] = []
    for p in profiles:
        if p["status"] != "executed":
            continue
        block = p["aggregate"] if package_id is None else p["per_package"][package_id]
        h = block["hallucination"]
        rows.append(
            [
                p["profile_id"],
                _pct(h["rate"]),
                h["count"],
                h["total_citations"],
                h["measurement"],
            ]
        )
    header = ["Profile", "Rate", "Invalid citations", "Citations checked", "Measurement"]
    return _table(header, rows) if rows else ["No executed profiles.", ""]


def _pareto_lines(pareto: Mapping[str, Any]) -> list[str]:
    optimal = ", ".join(f"`{p}`" for p in pareto["optimal"]) or "none"
    lines = [f"- Pareto-optimal: {optimal}"]
    for name, dominators in pareto["dominated"].items():
        lines.append(f"- `{name}` is dominated by: {', '.join(f'`{d}`' for d in dominators)}")
    for name, reason in pareto["excluded"].items():
        lines.append(f"- `{name}` excluded: {reason}")
    lines.append("")
    return lines


def render_report(result: Mapping[str, Any]) -> str:
    """Render the Markdown benchmark report."""
    backend = result["execution_backend"]
    profiles = result["profiles"]
    packages = result["packages"]
    out: list[str] = ["# ARCHER Benchmark Report", ""]

    out += [
        "## Scope and honesty notice",
        "",
        f"- Execution backend: `{backend}`",
        f"- Generated at: {result['generated_at']}",
        f"- Results digest (sha256, excludes `generated_at` and `hardware_info`): "
        f"`{result['results_digest']}`",
        f"- {result['benchmark_notice']}",
        "- Fixtures are synthetic. Scores measure agreement with the planted Gold_Oracle, "
        "not performance on real projects.",
    ]
    if backend == "deterministic_test":
        out += [
            "- Deterministic-test results verify the harness and the pipeline. They are not a "
            "model-quality comparison: every `aegis_*` profile runs the same deterministic "
            "pipeline, so their Union Accuracy is equal by construction.",
            "- Cost and latency are modeled assumptions (basis `modeled`). Modeled cost is not "
            "a Gemini charge and no network call was made.",
            "- `naive_single_prompt` is a rule-based text reader here, not a language model.",
        ]
    else:
        out += [
            "- Live backend: latency is measured wall time and cost comes from run telemetry "
            "(basis `measured`). Profiles that could not run are listed as skipped and were "
            "not replaced by deterministic output.",
        ]
    out.append("")

    out += ["## Profile comparison (aggregate across packages)", ""]
    out += _table(_COMPARISON_HEADER, _scope_rows(profiles, "aggregate", None))
    out += [
        "Aggregate Union Accuracy is the micro average across packages "
        "(sum of numerators over sum of denominators). Cost and latency are means across "
        "packages. Hallucination rate is invalid citations over citations checked.",
        "",
    ]

    for index, package_id in enumerate(packages):
        out += [f"## Package {index + 1} results: `{package_id}`", ""]
        out += _table(_COMPARISON_HEADER, _scope_rows(profiles, "package", package_id))
        out += ["### Union Accuracy per dimension", ""]
        out += _dimension_table(profiles, package_id)
        out += ["### Pareto-optimal profiles", ""]
        out += _pareto_lines(result["pareto_frontier"]["per_package"][package_id])

    out += ["## Union Accuracy per dimension (aggregate)", ""]
    out += _dimension_table(profiles, None)

    out += ["## Hallucination rate", ""]
    out += _hallucination_table(profiles, None)
    out += [
        "Hallucination counts come from the Validator Service. The naive baseline has no "
        "Validator: its rate is reported as 0.0 with a not-applicable measurement tag and "
        "its citations are not validated.",
        "",
    ]

    out += ["## Cost and latency", ""]
    rows: list[list[Any]] = []
    for p in profiles:
        if p["status"] != "executed":
            continue
        m = p["aggregate"]["metrics"]
        cost_b, lat_b = _basis(p)
        rows.append(
            [
                p["profile_id"],
                _usd(m["avg_cost_usd"]),
                cost_b,
                p["cost_status"],
                _ms(m["avg_latency_ms"]),
                lat_b,
            ]
        )
    out += (
        _table(
            ["Profile", "Avg cost", "Cost basis", "Cost status", "Avg latency", "Latency basis"],
            rows,
        )
        if rows
        else ["No executed profiles.", ""]
    )
    if backend == "deterministic_test":
        out += [
            "Modeled values come from `benchmarks/modeled_assumptions.json`; they are "
            "illustrative assumptions, not billing data and not measurements.",
            "",
        ]

    out += ["## Pareto-optimal profiles (aggregate)", ""]
    out += _pareto_lines(result["pareto_frontier"]["aggregate"])
    out += [
        "Dominance maximizes Union Accuracy and minimizes cost and latency. Skipped profiles "
        "and profiles on a different backend are not compared.",
        "",
    ]

    out += ["## Skipped profiles", ""]
    skipped = [p for p in profiles if p["status"] == "skipped"]
    if skipped:
        out += _table(
            ["Profile", "Reason"], [[p["profile_id"], p["skipped_reason"]] for p in skipped]
        )
    else:
        out += ["No profile was skipped.", ""]

    out += ["## Models", ""]
    model_rows = [
        [p["profile_id"], ", ".join(f"{k}={v}" for k, v in sorted(p["models"].items())) or "-"]
        for p in profiles
        if p["status"] == "executed"
    ]
    out += _table(["Profile", "Models"], model_rows) if model_rows else ["None executed.", ""]

    hw = result["hardware_info"]
    out += ["## Hardware", ""]
    out += _table(["Field", "Value"], [[k, hw[k]] for k in sorted(hw)])
    out += [
        "## Scoring configuration",
        "",
        f"- Tolerances: {result['scoring_config']['tolerances']}",
        f"- Empty-set policy: `{result['scoring_config']['empty_set_policy']}`",
        "",
    ]
    return "\n".join(out).rstrip("\n") + "\n"
