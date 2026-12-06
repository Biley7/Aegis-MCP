"""Benchmark profiles, availability checks, profile execution and modeled cost/latency.

The four profiles are ``naive_single_prompt``, ``aegis_airgapped_local``,
``aegis_cloud_frontier`` and ``aegis_hybrid_pareto``. The three AEGIS profiles call the real
``run_procurement_pipeline`` with an explicit ``InferenceBackend`` and a fresh
``HcailAuditTrail``. This module never substitutes a deterministic result for a skipped
live profile: ``availability`` reports why a profile cannot run, and ``run_aegis_profile``
refuses to run an unavailable live profile.

Cost and latency (design D7):

- ``deterministic_test``: modeled from ``modeled_assumptions.json`` and tagged ``modeled``.
  Modeled numbers are assumptions, not billing data and not measurements.
- ``live``: latency is the monotonic wall time of the pipeline call and cost comes from the
  run's own telemetry; both are tagged ``measured``.

The naive baseline lives in ``benchmarks/baselines.py`` (``deterministic_naive`` and
``live_naive``); this module only describes the profile and checks its availability.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from aegis_procure.config import AegisSettings, is_allowed_destination
from aegis_procure.contracts import AegisMode, Verdict
from aegis_procure.pipeline import PackageInputs, PipelineRun, run_procurement_pipeline
from aegis_procure.services.hcail_gate import HcailAuditTrail
from aegis_procure.specialists.llm_adapter import InferenceBackend

NAIVE_PROFILE_ID = "naive_single_prompt"
AIRGAPPED_PROFILE_ID = "aegis_airgapped_local"
CLOUD_PROFILE_ID = "aegis_cloud_frontier"
HYBRID_PROFILE_ID = "aegis_hybrid_pareto"

PROFILE_IDS: tuple[str, ...] = (
    NAIVE_PROFILE_ID,
    AIRGAPPED_PROFILE_ID,
    CLOUD_PROFILE_ID,
    HYBRID_PROFILE_ID,
)

GEMINI_KEY_MISSING_REASON = "GEMINI_API_KEY not configured"
GEMINI_KEY_ENV_VAR = "GEMINI_API_KEY"
HF_OFFLINE_ENV_VAR = "HF_HUB_OFFLINE"
MODELED_NOTICE = "MODELED ASSUMPTIONS; not billing data; not real-world measurements"
DEFAULT_ASSUMPTIONS_PATH = Path(__file__).resolve().parent / "modeled_assumptions.json"
OLLAMA_PROBE_TIMEOUT_S = 2.0


@dataclass(frozen=True)
class ProfileSpec:
    """Static description of one benchmark profile.

    ``aegis_mode`` is ``None`` for the naive baseline (it runs no pipeline). ``cloud_priced``
    profiles need ``GEMINI_API_KEY`` in live mode. ``needs_local_models`` profiles need the
    local Ollama models in live mode.
    """

    profile_id: str
    description: str
    aegis_mode: AegisMode | None
    runs_pipeline: bool
    cloud_priced: bool
    needs_local_models: bool


PROFILES: Mapping[str, ProfileSpec] = {
    NAIVE_PROFILE_ID: ProfileSpec(
        NAIVE_PROFILE_ID,
        "Single unguided prompt (live) or documented deterministic text baseline.",
        None,
        False,
        False,
        True,
    ),
    AIRGAPPED_PROFILE_ID: ProfileSpec(
        AIRGAPPED_PROFILE_ID,
        "Full AEGIS pipeline, strict air-gap, local Ollama models loaded sequentially.",
        AegisMode.AIRGAPPED,
        True,
        False,
        True,
    ),
    CLOUD_PROFILE_ID: ProfileSpec(
        CLOUD_PROFILE_ID,
        "Full AEGIS pipeline with cloud (Gemini) models.",
        AegisMode.CLOUD,
        True,
        True,
        False,
    ),
    HYBRID_PROFILE_ID: ProfileSpec(
        HYBRID_PROFILE_ID,
        "Full AEGIS pipeline, local extraction, cloud only for escalated items.",
        AegisMode.HYBRID_PARETO,
        True,
        True,
        True,
    ),
}


def get_profile(profile: ProfileSpec | str) -> ProfileSpec:
    if isinstance(profile, ProfileSpec):
        return profile
    try:
        return PROFILES[profile]
    except KeyError:
        raise ValueError(f"unknown profile {profile!r}; expected one of {PROFILE_IDS}") from None


def _backend(backend: InferenceBackend | str) -> InferenceBackend:
    return backend if isinstance(backend, InferenceBackend) else InferenceBackend(backend)


def _env(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if environ is None else environ


def _gemini_key(environ: Mapping[str, str] | None) -> str | None:
    value = _env(environ).get(GEMINI_KEY_ENV_VAR)
    return value if value is not None and value.strip() else None


# ---------------------------------------------------------------------------
# Settings and models
# ---------------------------------------------------------------------------


def build_settings(
    profile: ProfileSpec | str,
    backend: InferenceBackend | str,
    environ: Mapping[str, str] | None = None,
) -> AegisSettings:
    """Settings for ``profile`` on ``backend`` (never reads a ``.env`` file).

    ``deterministic_test``: strict air-gap stays ON for every AEGIS profile and the profile's
    mode is recorded (the deterministic backend never routes to a model, so cloud and hybrid
    modes need no network). ``live``: airgapped stays strict; cloud and hybrid turn strict
    off and take the Gemini key from ``environ``.
    """
    spec = get_profile(profile)
    be = _backend(backend)
    env = _env(environ)
    mode = spec.aegis_mode if spec.aegis_mode is not None else AegisMode.AIRGAPPED
    overrides: dict[str, Any] = {"aegis_mode": mode, "aegis_airgap_strict": True}
    for field_name in ("ollama_host", "ollama_fast_model", "ollama_reason_model"):
        value = env.get(field_name.upper())
        if value and value.strip():
            overrides[field_name] = value.strip()
    if be is InferenceBackend.LIVE and mode is not AegisMode.AIRGAPPED:
        overrides["aegis_airgap_strict"] = False
        key = _gemini_key(env)
        if key is not None:
            overrides["gemini_api_key"] = key
        for field_name in ("gemini_fast_model", "gemini_reason_model"):
            value = env.get(field_name.upper())
            if value and value.strip():
                overrides[field_name] = value.strip()
    return AegisSettings(_env_file=None, **overrides)


def profile_models(
    profile: ProfileSpec | str,
    backend: InferenceBackend | str,
    settings: AegisSettings,
) -> dict[str, str | None]:
    """Model labels for result metadata (names come from ``settings``, not literals)."""
    spec = get_profile(profile)
    be = _backend(backend)
    if be is InferenceBackend.DETERMINISTIC_TEST:
        labels: dict[str, str | None] = {"inference": "deterministic_fixture"}
        if spec.cloud_priced:
            labels["modeled_fast"] = settings.gemini_fast_model
            labels["modeled_reason"] = settings.gemini_reason_model
        return labels
    if spec.profile_id == CLOUD_PROFILE_ID:
        return {"fast": settings.gemini_fast_model, "reason": settings.gemini_reason_model}
    if spec.profile_id == HYBRID_PROFILE_ID:
        return {
            "fast": settings.ollama_fast_model,
            "reason": settings.ollama_reason_model,
            "escalation": settings.gemini_reason_model,
        }
    return {"fast": settings.ollama_fast_model, "reason": settings.ollama_reason_model}


@contextmanager
def hf_offline_scope(enabled: bool) -> Iterator[None]:
    """Set ``HF_HUB_OFFLINE=1`` for the block when ``enabled``; restore it afterwards."""
    if not enabled:
        yield
        return
    previous = os.environ.get(HF_OFFLINE_ENV_VAR)
    os.environ[HF_OFFLINE_ENV_VAR] = "1"
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(HF_OFFLINE_ENV_VAR, None)
        else:
            os.environ[HF_OFFLINE_ENV_VAR] = previous


# ---------------------------------------------------------------------------
# Availability
# ---------------------------------------------------------------------------


class OllamaUnavailableError(RuntimeError):
    """The local Ollama endpoint could not be queried."""


OllamaProbe = Callable[[str], Sequence[str]]


def probe_ollama(
    host: str, *, transport: httpx.BaseTransport | None = None, timeout: float = 2.0
) -> list[str]:
    """Names of the models Ollama reports at ``GET {host}/api/tags`` (loopback hosts only)."""
    parsed = urlparse(host if "://" in host else f"http://{host}")
    hostname = parsed.hostname or ""
    if not is_allowed_destination(hostname):
        raise OllamaUnavailableError(f"refusing to probe non-loopback Ollama host {hostname!r}")
    url = f"{parsed.scheme}://{parsed.netloc}/api/tags"
    try:
        with httpx.Client(transport=transport, timeout=timeout) as client:
            response = client.get(url)
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise OllamaUnavailableError(f"Ollama not reachable at {parsed.netloc}: {exc}") from exc
    models = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(models, list):
        raise OllamaUnavailableError("Ollama /api/tags returned an unexpected payload")
    return [str(m.get("name", "")) for m in models if isinstance(m, dict)]


def _model_present(wanted: str, installed: Sequence[str]) -> bool:
    if wanted in installed:
        return True
    if ":" not in wanted:
        return any(name.split(":", 1)[0] == wanted for name in installed)
    return False


def availability(
    profile: ProfileSpec | str,
    backend: InferenceBackend | str,
    environ: Mapping[str, str] | None = None,
    ollama_probe: OllamaProbe | None = None,
) -> tuple[bool, str | None]:
    """``(runnable, skipped_reason)``. Deterministic runs are always runnable.

    Live cloud and hybrid profiles need ``GEMINI_API_KEY``. Live profiles that use local
    models (airgapped, hybrid, naive) need Ollama reachable on loopback with the required
    models installed. The naive baseline is checked for the reason model only.
    """
    spec = get_profile(profile)
    if _backend(backend) is InferenceBackend.DETERMINISTIC_TEST:
        return True, None
    if spec.cloud_priced and _gemini_key(environ) is None:
        return False, GEMINI_KEY_MISSING_REASON
    if not spec.needs_local_models:
        return True, None
    settings = build_settings(spec, InferenceBackend.LIVE, environ)
    probe = ollama_probe if ollama_probe is not None else probe_ollama
    try:
        installed = list(probe(settings.ollama_host))
    except Exception as exc:  # probe failures of any kind mean the profile cannot run
        return False, f"Ollama unavailable at {settings.ollama_host}: {exc}"
    needed = (
        [settings.ollama_reason_model]
        if spec.profile_id == NAIVE_PROFILE_ID
        else [settings.ollama_fast_model, settings.ollama_reason_model]
    )
    missing = [m for m in needed if not _model_present(m, installed)]
    if missing:
        return False, f"required Ollama model(s) not installed: {', '.join(missing)}"
    return True, None


# ---------------------------------------------------------------------------
# Modeled assumptions, cost and latency
# ---------------------------------------------------------------------------


def load_assumptions(path: Path | str | None = None) -> dict[str, Any]:
    """Load and sanity-check the modeled assumptions file."""
    target = Path(path) if path is not None else DEFAULT_ASSUMPTIONS_PATH
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("notice") != MODELED_NOTICE:
        raise ValueError(f"{target}: not a modeled-assumptions file (notice missing or changed)")
    for key in ("schema_version", "prices_per_1m_tokens_usd", "profiles"):
        if key not in data:
            raise ValueError(f"{target}: missing key {key!r}")
    return data


@dataclass(frozen=True)
class CostLatency:
    """Cost and latency of one profile run with their basis tags."""

    cost_usd: float
    latency_ms: float
    cost_basis: str
    latency_basis: str
    cost_status: str
    escalation_count: int | None = None


def count_escalations(run: PipelineRun) -> int:
    """Items a hybrid run would hand to the cloud tier.

    ALERT and MANUAL_CHECK compliance and prequalification verdicts, plus unresolved bid
    lines reported by bid leveling.
    """
    result = run.result
    verdicts = [r.verdict for r in result.compliance_report.results]
    verdicts += [s.verdict for s in result.prequalification_report.scorecards]
    flagged = sum(1 for v in verdicts if v in (Verdict.ALERT, Verdict.MANUAL_CHECK))
    unresolved = 0
    if run.bid_leveling is not None:
        unresolved = sum(len(lc.unresolved_line_ids) for lc in run.bid_leveling.landed_costs)
    return flagged + unresolved


def _token_cost(
    prices: Mapping[str, Any], tier: str, input_tokens: int, output_tokens: int
) -> float:
    price = prices[tier]
    return (input_tokens * float(price["input"]) + output_tokens * float(price["output"])) / 1e6


def modeled_cost_and_latency(
    profile: ProfileSpec | str,
    run: PipelineRun | None,
    assumptions: Mapping[str, Any],
) -> CostLatency:
    """Modeled cost and latency from the assumptions file (``deterministic_test`` only).

    Local and naive profiles cost 0.0 with ``cost_status='zero_local'``. Cloud profiles
    price every specialist call; the hybrid profile adds one cloud call per escalated item.
    ``run`` may be ``None`` only for the naive profile.
    """
    spec = get_profile(profile)
    entry = assumptions["profiles"][spec.profile_id]
    prices = assumptions["prices_per_1m_tokens_usd"]
    latency = float(sum(entry["latency_ms_per_stage"].values()))
    model = entry["cost_model"]
    cost = 0.0
    status = "zero_local"
    escalations: int | None = None
    if model == "cloud_priced":
        status = "computed"
        for call in entry["specialist_calls"].values():
            cost += int(call["calls"]) * _token_cost(
                prices, call["tier"], int(call["input_tokens"]), int(call["output_tokens"])
            )
    elif model == "hybrid_escalation":
        if run is None:
            raise ValueError("the hybrid profile needs a PipelineRun to count escalations")
        status = "computed"
        escalations = count_escalations(run)
        esc = entry["escalation"]
        cost = escalations * _token_cost(
            prices,
            esc["tier"],
            int(esc["input_tokens_per_item"]),
            int(esc["output_tokens_per_item"]),
        )
        latency += escalations * float(esc["latency_ms_per_item"])
    return CostLatency(
        cost_usd=cost,
        latency_ms=latency,
        cost_basis="modeled",
        latency_basis="modeled",
        cost_status=status,
        escalation_count=escalations,
    )


def measured_cost_and_latency(run: PipelineRun, wall_ms: float) -> CostLatency:
    """Live mode: wall time of the pipeline call and cost from the run's telemetry."""
    status = str(run.cost_status)
    cost = 0.0
    if status == "computed" and run.pipeline_telemetry is not None:
        cost = float(run.pipeline_telemetry.record.cost_usd)
    return CostLatency(
        cost_usd=cost,
        latency_ms=wall_ms,
        cost_basis="measured",
        latency_basis="measured",
        cost_status=status,
    )


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


class ProfileNotRunnableError(RuntimeError):
    """A live profile was asked to run although ``availability`` reports it cannot."""


@dataclass(frozen=True)
class ProfileRunOutcome:
    """One AEGIS profile run: the real ``PipelineRun`` plus timing and cost."""

    profile_id: str
    package_id: str
    backend: InferenceBackend
    mode: AegisMode
    airgap_strict: bool
    models: Mapping[str, str | None]
    run: PipelineRun
    wall_ms: float
    cost_latency: CostLatency = field(compare=False)


async def run_aegis_profile(
    profile: ProfileSpec | str,
    package_dir: Path | str,
    backend: InferenceBackend | str,
    *,
    now: Callable[[], datetime] | None = None,
    monotonic: Callable[[], float] | None = None,
    transport: Any = None,
    environ: Mapping[str, str] | None = None,
    assumptions: Mapping[str, Any] | None = None,
) -> ProfileRunOutcome:
    """Run the real pipeline for an AEGIS profile with an explicit backend.

    A fresh ``HcailAuditTrail`` is created per run. ``monotonic`` times the pipeline call
    (default ``time.perf_counter``). In ``live`` mode an unavailable profile raises
    ``ProfileNotRunnableError``; nothing falls back to the deterministic backend.
    """
    import time

    spec = get_profile(profile)
    if not spec.runs_pipeline:
        raise ValueError(f"{spec.profile_id} is not a pipeline profile")
    be = _backend(backend)
    if be is InferenceBackend.LIVE and spec.cloud_priced and _gemini_key(environ) is None:
        raise ProfileNotRunnableError(GEMINI_KEY_MISSING_REASON)
    settings = build_settings(spec, be, environ)
    inputs = PackageInputs.from_directory(package_dir)
    tick = monotonic if monotonic is not None else time.perf_counter
    hf_offline = be is InferenceBackend.LIVE and spec.cloud_priced
    with hf_offline_scope(hf_offline):
        started = tick()
        run = await run_procurement_pipeline(
            inputs,
            settings,
            backend=be,
            audit_trail=HcailAuditTrail(),
            now=now,
            transport=transport,
            monotonic=monotonic,
        )
        wall_ms = (tick() - started) * 1000.0
    if be is InferenceBackend.DETERMINISTIC_TEST:
        loaded = assumptions if assumptions is not None else load_assumptions()
        cost_latency = modeled_cost_and_latency(spec, run, loaded)
    else:
        cost_latency = measured_cost_and_latency(run, wall_ms)
    return ProfileRunOutcome(
        profile_id=spec.profile_id,
        package_id=inputs.package_id,
        backend=be,
        mode=settings.aegis_mode,
        airgap_strict=settings.aegis_airgap_strict,
        models=profile_models(spec, be, settings),
        run=run,
        wall_ms=wall_ms,
        cost_latency=cost_latency,
    )
