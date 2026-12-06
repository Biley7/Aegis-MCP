"""ARCHER benchmark harness: command line and library entry point.

``run_benchmark`` evaluates every selected package under every selected profile through one
code path and returns the in-memory result object that ``results.json`` and
``BENCHMARK_REPORT.md`` are both written from. Scoring uses Union Accuracy
(``benchmarks.scoring``) over the Gold_Oracle; hallucination counts come only from the
Validator Service outcome. A profile that cannot run (live backend, missing key or model) is
recorded as ``skipped`` with its reason and is never replaced by a deterministic result.

Exit codes: 0 success (skipped profiles are not failures), 2 invalid argument, 3 dataset
invalid or Gold_Oracle missing, 4 internal error.

Deterministic mode reports modeled cost and latency (``benchmarks/modeled_assumptions.json``)
and is reproducible: ``results_digest`` hashes the canonical result without ``generated_at``
and ``hardware_info``. No wall-clock time enters a deterministic result.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import platform
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

if __package__ in (None, ""):  # script execution: make the repo root importable
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aegis_procure.contracts import ArcherBenchmarkMetrics
from aegis_procure.server import data_root, discover_package_names
from aegis_procure.specialists.llm_adapter import InferenceBackend
from benchmarks import baselines, calibration, dimensions, profiles
from benchmarks.pareto import Point, pareto_frontier
from benchmarks.scoring import (
    AggregateScore,
    DimensionScore,
    ScoringConfig,
    aggregate_scores,
)

SCHEMA_VERSION = 1
BENCHMARK_DIR = Path(__file__).resolve().parent
DEFAULT_OUTPUT = BENCHMARK_DIR / "results.json"
DEFAULT_REPORT = BENCHMARK_DIR / "BENCHMARK_REPORT.md"
BACKEND_CHOICES = ("deterministic_test", "live")

EXIT_OK = 0
EXIT_INVALID_ARGUMENT = 2
EXIT_DATASET_INVALID = 3
EXIT_INTERNAL_ERROR = 4

BENCHMARK_NOTICE = (
    "Synthetic fixtures and modeled costs are not real-world measurements. Modeled cost is an "
    "assumption from benchmarks/modeled_assumptions.json, not a Gemini API charge."
)
NAIVE_DETERMINISTIC_HALLUCINATION = "not_applicable_deterministic_baseline"
NAIVE_LIVE_HALLUCINATION = "not_applicable_live_baseline_citations_not_validated"
PIPELINE_HALLUCINATION = "validator_service"

AegisRunner = Callable[..., Any]
LiveNaiveRunner = Callable[..., tuple[Any, dict[str, Any]]]


class BenchmarkArgumentError(ValueError):
    """An argument is invalid; the message names it."""


class BenchmarkDatasetError(RuntimeError):
    """A selected package has no valid dataset or no Gold_Oracle; the message names the file."""


# ---------------------------------------------------------------------------
# Per-run evaluation records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _PackageEval:
    """Everything measured for one profile on one package."""

    scores: Mapping[str, DimensionScore]
    overall: AggregateScore
    verdict_pred: Mapping[str, str]
    verdict_gold: Mapping[str, str]
    hallucination: Mapping[str, Any]
    cost_usd: float
    latency_ms: float
    cost_status: str
    extra: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class _ProfileMeta:
    models: Mapping[str, Any]
    cost_basis: str
    latency_basis: str
    notes: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def utc_timestamp(moment: datetime | None = None) -> str:
    moment = moment or datetime.now(UTC)
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_timestamp(text: str) -> str:
    """Parse an ISO timestamp and return it as UTC ``YYYY-MM-DDTHH:MM:SSZ``."""
    try:
        parsed = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise BenchmarkArgumentError(
            f"argument --generated-at: {text!r} is not an ISO 8601 timestamp"
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return utc_timestamp(parsed)


def hardware_info() -> dict[str, Any]:
    """Platform facts only: no hostname, no username."""
    memory: int | None
    try:
        memory = int(os.sysconf("SC_PAGE_SIZE")) * int(os.sysconf("SC_PHYS_PAGES"))
    except (AttributeError, ValueError, OSError):
        memory = None
    return {
        "platform": platform.platform(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "cpu_count": os.cpu_count(),
        "memory_bytes": memory,
    }


def _ratio(numerator: int, denominator: int) -> float:
    return 1.0 if denominator == 0 else numerator / denominator


def _mean(values: Sequence[float]) -> float:
    return math.fsum(values) / len(values) if values else 0.0


def _metrics(accuracy: float, halluc_rate: float, latency: float, cost: float) -> dict[str, Any]:
    """Build the frozen metrics record and dump it."""
    model = ArcherBenchmarkMetrics(
        union_accuracy=min(1.0, max(0.0, accuracy)),
        hallucination_rate=min(1.0, max(0.0, halluc_rate)),
        avg_latency_ms=max(0.0, latency),
        avg_cost_usd=max(0.0, cost),
    )
    return model.model_dump(mode="json")


# ---------------------------------------------------------------------------
# Argument resolution and dataset checks
# ---------------------------------------------------------------------------


def resolve_packages(selection: str | Sequence[str], root: Path) -> list[str]:
    """Package ids to evaluate. ``all`` means every discovered package."""
    discovered = discover_package_names(root)
    names = _split(selection)
    if not names or names == ["all"]:
        if not discovered:
            raise BenchmarkDatasetError(f"no package found under {root} (no schedule_cpm.json)")
        return list(discovered)
    if "all" in names:
        raise BenchmarkArgumentError("argument --packages: 'all' cannot be combined with ids")
    out: list[str] = []
    for name in names:
        if name in out:
            continue
        if name not in discovered:
            if not (root / name).is_dir():
                raise BenchmarkDatasetError(f"package directory not found: {root / name}")
            raise BenchmarkDatasetError(
                f"package {name!r} is not a dataset (missing {dimensions.SCHEDULE_FILE})"
            )
        out.append(name)
    return out


def resolve_profiles(selection: str | Sequence[str]) -> list[str]:
    names = _split(selection)
    if not names or names == ["all"]:
        return list(profiles.PROFILE_IDS)
    if "all" in names:
        raise BenchmarkArgumentError("argument --profiles: 'all' cannot be combined with ids")
    for name in names:
        if name not in profiles.PROFILE_IDS:
            raise BenchmarkArgumentError(
                f"argument --profiles: unknown profile {name!r}; "
                f"valid: all, {', '.join(profiles.PROFILE_IDS)}"
            )
    return [p for p in profiles.PROFILE_IDS if p in names]


def _split(selection: str | Sequence[str]) -> list[str]:
    if isinstance(selection, str):
        return [part.strip() for part in selection.split(",") if part.strip()]
    return [str(part).strip() for part in selection if str(part).strip()]


def check_dataset(package_dir: Path) -> None:
    """Fail with the missing or unreadable file named (Gold_Oracle, schedule, documents)."""
    gold = package_dir / dimensions.GOLD_FILE
    if not gold.is_file():
        raise BenchmarkDatasetError(f"missing Gold_Oracle file: {gold}")
    for path in (gold, package_dir / dimensions.SCHEDULE_FILE):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise BenchmarkDatasetError(f"unreadable dataset file {path}: {exc}") from exc
        if not isinstance(data, dict):
            raise BenchmarkDatasetError(f"dataset file {path} must be a JSON object")
    for section in ("compliance", "bid_lines", "cwicr_adjustments", "landed_cost", "hcail"):
        if section not in dimensions.load_gold(package_dir):
            raise BenchmarkDatasetError(f"{gold}: missing section {section!r}")
    if not any(package_dir.rglob("*.pdf")):
        raise BenchmarkDatasetError(f"no PDF documents under {package_dir}")


# ---------------------------------------------------------------------------
# Evaluation of one profile on one package
# ---------------------------------------------------------------------------


def _flat_verdicts(
    maps: Mapping[str, Mapping[str, Mapping[str, str]]], side: str
) -> dict[str, str]:
    return {
        f"{dim}::{key}": verdict for dim in sorted(maps) for key, verdict in maps[dim][side].items()
    }


def _naive_verdicts(preds: Any, package_dir: Path) -> tuple[dict[str, str], dict[str, str]]:
    gold = dimensions.load_gold(package_dir)
    pred_side: dict[str, str] = {}
    for key, value in (preds.maps.get("compliance") or {}).items():
        verdict = value.get("verdict") if isinstance(value, Mapping) else None
        if verdict is not None:
            pred_side[f"compliance::{key}"] = str(getattr(verdict, "value", verdict))
    gold_side = {
        f"compliance::{g['requirement_id']}": g["expected_verdict"] for g in gold["compliance"]
    }
    gold_side.update({f"prequal::{g['vendor_id']}": g["expected_verdict"] for g in gold["prequal"]})
    return pred_side, gold_side


def _naive_halluc(basis: str) -> dict[str, Any]:
    return {
        "hallucination_count": 0,
        "total_citations_checked": 0,
        "verified_citation_count": 0,
        "hallucination_rate": 0.0,
        "hallucination_rate_basis": basis,
        "inconsistency_count": 0,
    }


async def _eval_aegis(
    profile_id: str,
    package_dir: Path,
    backend: InferenceBackend,
    *,
    repetitions: int,
    runner: AegisRunner,
    runner_kwargs: Mapping[str, Any],
    config: ScoringConfig,
) -> tuple[_PackageEval, Mapping[str, Any]]:
    outcomes = []
    for _ in range(max(1, repetitions if backend is InferenceBackend.LIVE else 1)):
        outcomes.append(await runner(profile_id, package_dir, backend, **runner_kwargs))
    first = outcomes[0]
    scores = dimensions.score_run(first.run, package_dir, config)
    maps = dimensions.verdict_maps(first.run, package_dir)
    halluc = calibration.hallucination_metrics(first.run.validation)
    halluc = {**halluc, "measurement": PIPELINE_HALLUCINATION}
    cl = [o.cost_latency for o in outcomes]
    extra: dict[str, Any] = {}
    if cl[0].escalation_count is not None:
        extra["escalation_count"] = cl[0].escalation_count
    evaluation = _PackageEval(
        scores=scores,
        overall=aggregate_scores(scores),
        verdict_pred=_flat_verdicts(maps, "pred"),
        verdict_gold=_flat_verdicts(maps, "gold"),
        hallucination=halluc,
        cost_usd=_mean([c.cost_usd for c in cl]),
        latency_ms=_mean([c.latency_ms for c in cl]),
        cost_status=cl[0].cost_status,
        extra=extra,
    )
    meta = {
        "models": dict(first.models),
        "cost_basis": cl[0].cost_basis,
        "latency_basis": cl[0].latency_basis,
    }
    return evaluation, meta


def _eval_naive(
    package_dir: Path,
    backend: InferenceBackend,
    *,
    environ: Mapping[str, str] | None,
    assumptions: Mapping[str, Any],
    live_runner: LiveNaiveRunner,
    config: ScoringConfig,
    repetitions: int,
    transport: Any,
) -> tuple[_PackageEval | None, Mapping[str, Any], str | None]:
    """Returns ``(evaluation, meta, failure_reason)``; a failed live naive run has no evaluation."""
    if backend is InferenceBackend.DETERMINISTIC_TEST:
        preds = baselines.deterministic_naive(package_dir)
        cl = profiles.modeled_cost_and_latency(profiles.NAIVE_PROFILE_ID, None, assumptions)
        settings = profiles.build_settings(profiles.NAIVE_PROFILE_ID, backend, environ)
        meta = {
            "models": profiles.profile_models(profiles.NAIVE_PROFILE_ID, backend, settings),
            "cost_basis": cl.cost_basis,
            "latency_basis": cl.latency_basis,
        }
        halluc = _naive_halluc(NAIVE_DETERMINISTIC_HALLUCINATION)
        latency, cost, status = cl.latency_ms, cl.cost_usd, cl.cost_status
    else:
        settings = profiles.build_settings(profiles.NAIVE_PROFILE_ID, backend, environ)
        latencies: list[float] = []
        preds = None
        for _ in range(max(1, repetitions)):
            kwargs: dict[str, Any] = {} if transport is None else {"transport": transport}
            attempt, info = live_runner(package_dir, settings, **kwargs)
            if not info.get("succeeded"):
                return None, {}, f"live naive baseline failed: {info.get('failure')}"
            preds = preds if preds is not None else attempt
            latencies.append(float(info.get("latency_ms") or 0.0))
        meta = {
            "models": {"reason": settings.ollama_reason_model},
            "cost_basis": "measured",
            "latency_basis": "measured",
        }
        halluc = _naive_halluc(NAIVE_LIVE_HALLUCINATION)
        latency, cost, status = _mean(latencies), 0.0, "zero_local"
    scores = dimensions.score_predictions(preds, package_dir, config)
    pred_v, gold_v = _naive_verdicts(preds, package_dir)
    evaluation = _PackageEval(
        scores=scores,
        overall=aggregate_scores(scores),
        verdict_pred=pred_v,
        verdict_gold=gold_v,
        hallucination={**halluc, "measurement": halluc["hallucination_rate_basis"]},
        cost_usd=cost,
        latency_ms=latency,
        cost_status=status,
    )
    return evaluation, meta, None


# ---------------------------------------------------------------------------
# Block builders
# ---------------------------------------------------------------------------


def _hallucination_block(items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    count = sum(int(i["hallucination_count"]) for i in items)
    total = sum(int(i["total_citations_checked"]) for i in items)
    basis = items[0]["hallucination_rate_basis"]
    if len({i["hallucination_rate_basis"] for i in items}) > 1:
        basis = "mixed"
    return {
        "count": count,
        "rate": (count / total) if total else 0.0,
        "verified_citations": total - count,
        "total_citations": total,
        "inconsistencies": sum(int(i["inconsistency_count"]) for i in items),
        "rate_basis": basis,
        "measurement": items[0]["measurement"],
    }


def _scope_block(
    evals: Sequence[_PackageEval], key_prefixes: Sequence[str] | None
) -> dict[str, Any]:
    """One result block over ``evals`` (one package, or several for the aggregate)."""
    if len(evals) == 1:
        breakdown = evals[0].overall.to_dict()
    else:
        merged: dict[str, DimensionScore] = {}
        for name in dimensions.DIMENSIONS:
            num = sum(e.scores[name].numerator for e in evals)
            den = sum(e.scores[name].denominator for e in evals)
            merged[name] = DimensionScore(
                numerator=num,
                denominator=den,
                matched=(),
                missing=(),
                spurious=(),
                mismatched=(),
                accuracy=_ratio(num, den),
                vacuous=den == 0,
            )
        agg = aggregate_scores(merged)
        breakdown = agg.to_dict()
        for entry in breakdown["per_dimension"].values():
            for listing in ("matched", "missing", "spurious", "mismatched"):
                entry.pop(listing, None)
    num = sum(e.overall.numerator for e in evals)
    den = sum(e.overall.denominator for e in evals)
    pred: dict[str, str] = {}
    gold: dict[str, str] = {}
    for index, e in enumerate(evals):
        prefix = f"{key_prefixes[index]}::" if key_prefixes else ""
        pred.update({f"{prefix}{k}": v for k, v in e.verdict_pred.items()})
        gold.update({f"{prefix}{k}": v for k, v in e.verdict_gold.items()})
    halluc = _hallucination_block([e.hallucination for e in evals])
    latency = _mean([e.latency_ms for e in evals])
    cost = _mean([e.cost_usd for e in evals])
    statuses = {e.cost_status for e in evals}
    block: dict[str, Any] = {
        "metrics": _metrics(_ratio(num, den), halluc["rate"], latency, cost),
        "per_dimension_breakdown": breakdown,
        "verdict_calibration": calibration.verdict_calibration(pred, gold),
        "hallucination": halluc,
        "cost_status": statuses.pop() if len(statuses) == 1 else "mixed",
    }
    extras = [e.extra for e in evals if e.extra]
    if extras:
        block["modeled_escalation_count"] = sum(int(x.get("escalation_count", 0)) for x in extras)
    return block


def _point(block: Mapping[str, Any], backend: str) -> Point:
    m = block["metrics"]
    return Point(
        accuracy=m["union_accuracy"],
        cost_usd=m["avg_cost_usd"],
        latency_ms=m["avg_latency_ms"],
        status="executed",
        execution_backend=backend,
    )


def _skipped_point(reason: str, backend: str) -> Point:
    return Point(
        None, None, None, status="skipped", execution_backend=backend, exclusion_reason=reason
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def results_digest(result: Mapping[str, Any]) -> str:
    """sha256 of the canonical result without ``generated_at``, ``hardware_info`` and digest."""
    body = {
        k: v
        for k, v in result.items()
        if k not in ("generated_at", "hardware_info", "results_digest")
    }
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def serialize_results(result: Mapping[str, Any]) -> str:
    """Sorted keys, 2-space indent, trailing newline."""
    return json.dumps(result, sort_keys=True, indent=2, allow_nan=False) + "\n"


async def run_benchmark_async(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Evaluate the selected packages and profiles and return the result object.

    Deterministic runs execute with ``HF_HUB_OFFLINE=1`` (restored afterwards); strict air-gap
    mode is always on for them. Arguments: see :func:`_run_impl`.
    """
    backend = args[0] if args else kwargs.get("backend", "deterministic_test")
    with profiles.hf_offline_scope(backend == "deterministic_test"):
        return await _run_impl(*args, **kwargs)


async def _run_impl(
    backend: str = "deterministic_test",
    packages: str | Sequence[str] = "all",
    profile_ids: str | Sequence[str] = "all",
    *,
    data_dir: Path | str | None = None,
    generated_at: str | None = None,
    repetitions: int = 1,
    environ: Mapping[str, str] | None = None,
    ollama_probe: profiles.OllamaProbe | None = None,
    assumptions: Mapping[str, Any] | None = None,
    aegis_runner: AegisRunner | None = None,
    live_naive_runner: LiveNaiveRunner | None = None,
    transport: Any = None,
) -> dict[str, Any]:
    """Implementation of :func:`run_benchmark_async`."""
    if backend not in BACKEND_CHOICES:
        raise BenchmarkArgumentError(
            f"argument --backend: {backend!r} is not one of {', '.join(BACKEND_CHOICES)}"
        )
    if isinstance(repetitions, bool) or not isinstance(repetitions, int) or repetitions < 1:
        raise BenchmarkArgumentError("argument --repetitions: must be an integer >= 1")
    inference = InferenceBackend(backend)
    stamp = normalize_timestamp(generated_at) if generated_at else utc_timestamp()
    root = Path(data_dir) if data_dir is not None else data_root()
    selected_profiles = resolve_profiles(profile_ids)
    package_ids = resolve_packages(packages, root)
    for package_id in package_ids:
        check_dataset(root / package_id)

    config = ScoringConfig()
    loaded = assumptions if assumptions is not None else profiles.load_assumptions()
    runner = aegis_runner or profiles.run_aegis_profile
    naive_live = live_naive_runner or baselines.live_naive
    runner_kwargs: dict[str, Any] = {"environ": environ, "assumptions": loaded}
    if transport is not None:
        runner_kwargs["transport"] = transport

    profile_results: list[dict[str, Any]] = []
    points_agg: dict[str, Point] = {}
    points_pkg: dict[str, dict[str, Point]] = {p: {} for p in package_ids}
    flat_metrics: list[dict[str, Any]] = []

    for profile_id in selected_profiles:
        spec = profiles.get_profile(profile_id)
        runnable, reason = profiles.availability(spec, inference, environ, ollama_probe)
        evals: dict[str, _PackageEval] = {}
        meta: Mapping[str, Any] = {}
        if runnable:
            for package_id in package_ids:
                package_dir = root / package_id
                try:
                    if spec.runs_pipeline:
                        evaluation, meta = await _eval_aegis(
                            profile_id,
                            package_dir,
                            inference,
                            repetitions=repetitions,
                            runner=runner,
                            runner_kwargs=runner_kwargs,
                            config=config,
                        )
                        failure = None
                    else:
                        evaluation, meta, failure = _eval_naive(
                            package_dir,
                            inference,
                            environ=environ,
                            assumptions=loaded,
                            live_runner=naive_live,
                            config=config,
                            repetitions=repetitions,
                            transport=transport,
                        )
                except profiles.ProfileNotRunnableError as exc:
                    evaluation, failure = None, str(exc)
                if evaluation is None:
                    runnable, reason = False, failure
                    evals = {}
                    break
                evals[package_id] = evaluation

        base: dict[str, Any] = {
            "profile_id": profile_id,
            "description": spec.description,
            "execution_backend": backend,
        }
        if not runnable or not evals:
            skip_reason = reason or "profile not runnable"
            base.update(
                {
                    "status": "skipped",
                    "skipped_reason": skip_reason,
                    "models": {},
                    "cost_basis": None,
                    "latency_basis": None,
                    "cost_status": None,
                    "aggregate": None,
                    "per_package": {},
                }
            )
            profile_results.append(base)
            points_agg[profile_id] = _skipped_point(skip_reason, backend)
            for package_id in package_ids:
                points_pkg[package_id][profile_id] = _skipped_point(skip_reason, backend)
            continue

        ordered = [evals[p] for p in package_ids]
        aggregate = _scope_block(ordered, package_ids)
        per_package = {p: _scope_block([evals[p]], None) for p in package_ids}
        base.update(
            {
                "status": "executed",
                "skipped_reason": None,
                "models": dict(meta["models"]),
                "cost_basis": meta["cost_basis"],
                "latency_basis": meta["latency_basis"],
                "cost_status": aggregate["cost_status"],
                "aggregate": aggregate,
                "per_package": per_package,
            }
        )
        profile_results.append(base)
        points_agg[profile_id] = _point(aggregate, backend)
        flat_metrics.append(
            {"profile_id": profile_id, "package_id": "aggregate", "metrics": aggregate["metrics"]}
        )
        for package_id in package_ids:
            points_pkg[package_id][profile_id] = _point(per_package[package_id], backend)
            flat_metrics.append(
                {
                    "profile_id": profile_id,
                    "package_id": package_id,
                    "metrics": per_package[package_id]["metrics"],
                }
            )

    result: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": stamp,
        "execution_backend": backend,
        "benchmark_notice": BENCHMARK_NOTICE,
        "hardware_info": hardware_info(),
        "scoring_config": config.to_dict(),
        "packages": package_ids,
        "profiles": profile_results,
        "metrics": flat_metrics,
        "pareto_frontier": {
            "aggregate": pareto_frontier(points_agg).to_dict(),
            "per_package": {p: pareto_frontier(points_pkg[p]).to_dict() for p in package_ids},
        },
    }
    result["results_digest"] = results_digest(result)
    return result


def run_benchmark(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Synchronous wrapper of :func:`run_benchmark_async` (do not call inside a running loop)."""
    return asyncio.run(run_benchmark_async(*args, **kwargs))


def write_outputs(result: Mapping[str, Any], output: Path, report: Path) -> None:
    from benchmarks.report import render_report

    output.parent.mkdir(parents=True, exist_ok=True)
    report.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(serialize_results(result), encoding="utf-8")
    report.write_text(render_report(result), encoding="utf-8")


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


class _ArgParser(argparse.ArgumentParser):
    def error(self, message: str) -> Any:  # type: ignore[override]
        raise BenchmarkArgumentError(f"invalid argument: {message}")


def build_parser() -> argparse.ArgumentParser:
    parser = _ArgParser(
        prog="eval_archer", description="Run the ARCHER benchmark (Union Accuracy, Pareto)."
    )
    parser.add_argument(
        "--backend", default="deterministic_test", choices=BACKEND_CHOICES, help="execution backend"
    )
    parser.add_argument("--packages", default="all", help="all or comma-separated package ids")
    parser.add_argument("--profiles", default="all", help="all or comma-separated profile ids")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT), help="results.json path")
    parser.add_argument("--report", default=str(DEFAULT_REPORT), help="Markdown report path")
    parser.add_argument("--generated-at", default=None, help="ISO 8601 UTC timestamp")
    parser.add_argument("--repetitions", type=int, default=1, help="live latency averaging (>= 1)")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        try:
            args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
        except SystemExit as exc:  # --help
            return int(exc.code or 0)
        if args.repetitions < 1:
            raise BenchmarkArgumentError("argument --repetitions: must be an integer >= 1")
        if not str(args.output).strip():
            raise BenchmarkArgumentError("argument --output: path must not be empty")
        if not str(args.report).strip():
            raise BenchmarkArgumentError("argument --report: path must not be empty")
        result = run_benchmark(
            args.backend,
            args.packages,
            args.profiles,
            generated_at=args.generated_at,
            repetitions=args.repetitions,
        )
        write_outputs(result, Path(args.output), Path(args.report))
    except BenchmarkArgumentError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_INVALID_ARGUMENT
    except BenchmarkDatasetError as exc:
        print(f"error: dataset: {exc}", file=sys.stderr)
        return EXIT_DATASET_INVALID
    except Exception as exc:
        print(f"error: internal benchmark error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_INTERNAL_ERROR
    executed = [p["profile_id"] for p in result["profiles"] if p["status"] == "executed"]
    skipped = [p["profile_id"] for p in result["profiles"] if p["status"] == "skipped"]
    print(
        f"benchmark complete: backend={result['execution_backend']} "
        f"executed={executed} skipped={skipped} digest={result['results_digest']}"
    )
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
