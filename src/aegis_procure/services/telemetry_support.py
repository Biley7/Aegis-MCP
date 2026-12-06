"""Telemetry Support agent (Support layer, Requirement 15).

Turns the :class:`~aegis_procure.specialists.llm_adapter.LlmCallResult` objects a
specialist produced into Spec 1 :class:`~aegis_procure.contracts.TelemetryRecord`
roll-ups, without overstating anything.

Honesty rules
-------------
Spec 1's ``TelemetryRecord`` has no way to say "unknown". This module therefore
wraps each record in :class:`SpecialistTelemetry`, whose companion fields carry
what the record alone cannot:

* ``tokens_reported``: False when any live call reported ``None`` tokens. The
  record's token fields then hold only the sum of the counts that *were*
  reported, so they are a lower bound. Missing counts are never estimated
  (Req 15.5).
* ``cost_status``: ``"zero_local"`` (no paid API used; local compute is not
  billed, Req 15.2/15.3), ``"computed"`` (from caller-supplied pricing and
  reported tokens), or ``"unknown"``. When the status is ``"unknown"`` the
  record's ``cost_usd`` is 0.0 only because the contract requires a number.
  **That 0.0 is not a cost claim; consumers must read ``cost_status``** (Req 15.4).
* ``airgap_enforced``: True only when strict mode is configured AND the caller
  attests that ``enforce_airgap_guard`` was active for the stage. The setting
  alone is not evidence (Req 15.6). ``LlmCallResult.airgap_enforced`` is copied
  from the setting by the adapter, so it is deliberately not used as evidence.
* ``models_used`` lists only models that actually produced output. Fixture
  calls contribute no model name.

Pricing
-------
Gemini prices change, so none are hardcoded. Callers pass a
:class:`CloudPricing` (or load one from the JSON file named by
``AEGIS_CLOUD_PRICING_PATH``). The cost sum is plain Python arithmetic: this is
telemetry bookkeeping, not engineering or bid accounting, so it does not belong
in ``solvers/`` and never involves an LLM.

This module performs no inference and no network I/O, imports no HTTP client
or LLM SDK, and never writes to stdout (it may run inside the MCP stdio server).
"""

from __future__ import annotations

import json
import logging
import math
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator

from aegis_procure.config import AegisSettings
from aegis_procure.contracts import AegisMode, FrozenModel, TelemetryRecord
from aegis_procure.specialists.llm_adapter import InferenceSource, LlmCallResult

logger = logging.getLogger(__name__)

CLOUD_PRICING_ENV_VAR = "AEGIS_CLOUD_PRICING_PATH"

CostStatus = Literal["zero_local", "computed", "unknown"]
SourceName = Literal["deterministic_fixture", "ollama", "gemini"]

_TOKENS_PER_PRICE_UNIT = 1_000_000


# ---------------------------------------------------------------------------
# Contracts local to the Support layer
# ---------------------------------------------------------------------------


class CloudPricing(FrozenModel):
    """Caller-supplied cloud prices in USD per 1M tokens.

    ``rates`` maps model name -> ``(usd_per_1m_input, usd_per_1m_output)``.
    ``source`` and ``as_of`` record where and when the prices were taken, so a
    computed cost can be traced back to its price basis.
    """

    rates: dict[str, tuple[float, float]]
    source: str
    as_of: str

    @field_validator("source", "as_of")
    @classmethod
    def _non_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("must be a non-empty string")
        return v

    @field_validator("rates")
    @classmethod
    def _valid_rates(cls, v: dict[str, tuple[float, float]]) -> dict[str, tuple[float, float]]:
        for model, (usd_in, usd_out) in v.items():
            if not model.strip():
                raise ValueError("pricing model names must be non-empty")
            for price in (usd_in, usd_out):
                if not math.isfinite(price) or price < 0:
                    raise ValueError(f"price for {model!r} must be finite and >= 0, got {price}")
        return v


class SpecialistTelemetry(FrozenModel):
    """One specialist's (or the pipeline's) telemetry plus honesty metadata."""

    specialist: str
    record: TelemetryRecord
    tokens_reported: bool
    cost_status: CostStatus
    cost_basis: str
    airgap_guard_evidence: str
    call_count: int = Field(ge=0)
    fixture_call_count: int = Field(ge=0)
    live_call_count: int = Field(ge=0)
    inference_sources: tuple[SourceName, ...] = ()

    @field_validator("specialist", "airgap_guard_evidence", "cost_basis")
    @classmethod
    def _non_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("must be a non-empty string")
        return v

    @model_validator(mode="after")
    def _consistent(self) -> SpecialistTelemetry:
        if self.call_count != self.fixture_call_count + self.live_call_count:
            raise ValueError("call_count must equal fixture_call_count + live_call_count")
        if self.cost_status != "computed" and self.record.cost_usd != 0.0:
            raise ValueError(f"cost_status {self.cost_status!r} requires cost_usd == 0.0")
        if not self.tokens_reported and self.live_call_count == 0:
            raise ValueError("only live calls can leave tokens unreported")
        if self.record.airgap_enforced and "gemini" in self.inference_sources:
            raise ValueError("a record containing a cloud call cannot claim air-gap enforcement")
        if self.live_call_count == 0 and self.record.models_used:
            raise ValueError("models_used must be empty when no live call ran")
        return self


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _check_inputs(
    specialist: str, calls: Sequence[LlmCallResult], latency_ms: float | None
) -> None:
    if not specialist.strip():
        raise ValueError("specialist must be a non-empty string")
    for call in calls:
        if not isinstance(call, LlmCallResult):
            raise TypeError(f"calls must be LlmCallResult instances, got {type(call).__name__}")
    if latency_ms is not None and (not math.isfinite(latency_ms) or latency_ms < 0):
        raise ValueError(f"latency_ms must be finite and >= 0, got {latency_ms}")


def _sum_reported(values: Sequence[int | None]) -> int:
    return sum(v for v in values if v is not None)


def _guard_evidence(settings: AegisSettings, guard_active: bool) -> tuple[bool, str]:
    """Return (enforced, evidence). Enforcement needs both the setting and the guard."""
    if settings.aegis_airgap_strict and guard_active:
        return True, "enforce_airgap_guard active during stage (AEGIS_AIRGAP_STRICT=1)"
    if settings.aegis_airgap_strict:
        return False, (
            "not enforced: AEGIS_AIRGAP_STRICT=1 but enforce_airgap_guard was not "
            "active for this stage"
        )
    return False, "not enforced: AEGIS_AIRGAP_STRICT=0 (enforce_airgap_guard is a no-op)"


def _build(
    settings: AegisSettings,
    *,
    specialist: str,
    calls: Sequence[LlmCallResult],
    latency_ms: float | None,
    airgap_enforced: bool,
    evidence: str,
    cost_usd: float,
    cost_status: CostStatus,
    cost_basis: str,
) -> SpecialistTelemetry:
    live = [c for c in calls if c.is_llm_output]
    models = sorted({c.model_name for c in live if c.model_name})
    tokens_reported = all(c.input_tokens is not None and c.output_tokens is not None for c in calls)
    sources = tuple(sorted({c.source.value for c in calls}))
    total_latency = latency_ms if latency_ms is not None else sum(c.latency_ms for c in calls)
    if not tokens_reported:
        logger.warning(
            "Telemetry for %s: a live call did not report token usage; token totals "
            "are a lower bound",
            specialist,
        )
    record = TelemetryRecord(
        mode=settings.aegis_mode,
        airgap_enforced=airgap_enforced,
        models_used=models,
        input_tokens=_sum_reported([c.input_tokens for c in calls]),
        output_tokens=_sum_reported([c.output_tokens for c in calls]),
        latency_ms=float(total_latency),
        cost_usd=float(cost_usd),
    )
    return SpecialistTelemetry(
        specialist=specialist,
        record=record,
        tokens_reported=tokens_reported,
        cost_status=cost_status,
        cost_basis=cost_basis,
        airgap_guard_evidence=evidence,
        call_count=len(calls),
        fixture_call_count=len(calls) - len(live),
        live_call_count=len(live),
        inference_sources=sources,
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def airgapped_record(
    settings: AegisSettings,
    *,
    specialist: str,
    calls: Sequence[LlmCallResult],
    guard_active: bool,
    latency_ms: float | None = None,
) -> SpecialistTelemetry:
    """Telemetry for a stage that made no cloud call.

    ``cost_usd`` is always 0.0 with ``cost_status="zero_local"``: no model API
    was used and local compute is not billed (Req 15.2, 15.3). ``latency_ms``
    overrides the sum of call latencies when the caller measured the whole
    stage. Raises ``ValueError`` if any call came from Gemini.
    """
    _check_inputs(specialist, calls, latency_ms)
    if any(c.source is InferenceSource.GEMINI for c in calls):
        raise ValueError("a call sourced from gemini cannot be recorded as an air-gapped record")
    enforced, evidence = _guard_evidence(settings, guard_active)
    return _build(
        settings,
        specialist=specialist,
        calls=calls,
        latency_ms=latency_ms,
        airgap_enforced=enforced,
        evidence=evidence,
        cost_usd=0.0,
        cost_status="zero_local",
        cost_basis="no paid API usage; local compute is not billed",
    )


def cloud_record(
    settings: AegisSettings,
    *,
    specialist: str,
    calls: Sequence[LlmCallResult],
    guard_active: bool,
    pricing: CloudPricing | None,
    latency_ms: float | None = None,
) -> SpecialistTelemetry:
    """Telemetry for a stage that may include Gemini calls.

    Cost is computed only when ``pricing`` covers every Gemini model used and
    every Gemini call reported both token counts. Otherwise ``cost_usd`` is 0.0
    with ``cost_status="unknown"``, which is not a cost claim (Req 15.4).
    Ollama and fixture calls are local and add 0 to the cost. Unreported Ollama
    token counts do not block the cost, since they carry no price; they still
    set ``tokens_reported=False``.

    A record with a Gemini call never claims air-gap enforcement. Raises
    ``ValueError`` for Gemini calls under ``AEGIS_MODE=airgapped`` or strict
    air-gap mode, since those settings make a cloud call impossible.
    """
    _check_inputs(specialist, calls, latency_ms)
    gemini = [c for c in calls if c.source is InferenceSource.GEMINI]

    if gemini and settings.aegis_mode is AegisMode.AIRGAPPED:
        raise ValueError("gemini calls are inconsistent with AEGIS_MODE=airgapped")
    if gemini and settings.aegis_airgap_strict:
        raise ValueError("gemini calls are inconsistent with AEGIS_AIRGAP_STRICT=1")

    if gemini:
        enforced = False
        evidence = "not enforced: stage made cloud inference call(s)"
    else:
        enforced, evidence = _guard_evidence(settings, guard_active)

    cost_usd = 0.0
    cost_status: CostStatus
    if not gemini:
        cost_status = "zero_local"
        cost_basis = "no paid API usage; local compute is not billed"
    else:
        gemini_models = sorted({c.model_name for c in gemini if c.model_name})
        missing = [m for m in gemini_models if pricing is None or m not in pricing.rates]
        unreported = any(c.input_tokens is None or c.output_tokens is None for c in gemini)
        if pricing is None:
            cost_status = "unknown"
            cost_basis = "unknown: no cloud pricing supplied"
        elif missing:
            cost_status = "unknown"
            cost_basis = f"unknown: no pricing for {', '.join(missing)}"
        elif unreported:
            cost_status = "unknown"
            cost_basis = "unknown: a gemini call did not report token usage"
        else:
            for call in gemini:
                usd_in, usd_out = pricing.rates[call.model_name]  # type: ignore[index]
                cost_usd += (
                    call.input_tokens * usd_in + call.output_tokens * usd_out  # type: ignore[operator]
                ) / _TOKENS_PER_PRICE_UNIT
            cost_status = "computed"
            cost_basis = f"pricing source={pricing.source}; as_of={pricing.as_of}"
        if cost_status == "unknown":
            logger.warning("Telemetry for %s: cloud cost %s", specialist, cost_basis)

    return _build(
        settings,
        specialist=specialist,
        calls=calls,
        latency_ms=latency_ms,
        airgap_enforced=enforced,
        evidence=evidence,
        cost_usd=cost_usd,
        cost_status=cost_status,
        cost_basis=cost_basis,
    )


def record_for_run(
    settings: AegisSettings,
    *,
    specialist: str,
    calls: Sequence[LlmCallResult],
    guard_active: bool,
    pricing: CloudPricing | None = None,
    latency_ms: float | None = None,
) -> SpecialistTelemetry:
    """Choose ``cloud_record`` if any call came from Gemini, else ``airgapped_record``.

    Handles ``hybrid_pareto`` runs, where one stage may mix local and cloud calls.
    """
    if any(c.source is InferenceSource.GEMINI for c in calls):
        return cloud_record(
            settings,
            specialist=specialist,
            calls=calls,
            guard_active=guard_active,
            pricing=pricing,
            latency_ms=latency_ms,
        )
    return airgapped_record(
        settings,
        specialist=specialist,
        calls=calls,
        guard_active=guard_active,
        latency_ms=latency_ms,
    )


def aggregate(
    items: Sequence[SpecialistTelemetry], *, specialist: str = "pipeline"
) -> SpecialistTelemetry:
    """Roll per-specialist telemetry up into one record.

    Sums tokens, latency (stages run sequentially) and cost; unions models and
    sources. ``tokens_reported`` and ``airgap_enforced`` hold only if they hold
    for every item. ``cost_status`` is ``"unknown"`` if any item is unknown, else
    ``"computed"`` if any item is computed, else ``"zero_local"``; an unknown
    item makes the summed ``cost_usd`` meaningless, so it is reported as 0.0.
    Raises ``ValueError`` for an empty sequence or mixed modes. The inputs are
    left unchanged, so per-specialist telemetry is preserved (Req 15.7).
    """
    if not items:
        raise ValueError("aggregate requires at least one SpecialistTelemetry item")
    modes = {i.record.mode for i in items}
    if len(modes) != 1:
        raise ValueError(
            f"cannot aggregate telemetry across modes: {sorted(m.value for m in modes)}"
        )

    statuses = {i.cost_status for i in items}
    cost_status: CostStatus
    if "unknown" in statuses:
        cost_status = "unknown"
    elif "computed" in statuses:
        cost_status = "computed"
    else:
        cost_status = "zero_local"
    cost_usd = 0.0 if cost_status == "unknown" else sum(i.record.cost_usd for i in items)
    bases = list(dict.fromkeys(i.cost_basis for i in items))

    enforced = all(i.record.airgap_enforced for i in items)
    if enforced:
        evidence = f"enforce_airgap_guard active during all {len(items)} aggregated stage(s)"
    else:
        not_enforced = [i.specialist for i in items if not i.record.airgap_enforced]
        evidence = f"not enforced for: {', '.join(not_enforced)}"

    record = TelemetryRecord(
        mode=modes.pop(),
        airgap_enforced=enforced,
        models_used=sorted({m for i in items for m in i.record.models_used}),
        input_tokens=sum(i.record.input_tokens for i in items),
        output_tokens=sum(i.record.output_tokens for i in items),
        latency_ms=float(sum(i.record.latency_ms for i in items)),
        cost_usd=float(cost_usd),
    )
    return SpecialistTelemetry(
        specialist=specialist,
        record=record,
        tokens_reported=all(i.tokens_reported for i in items),
        cost_status=cost_status,
        cost_basis="; ".join(bases),
        airgap_guard_evidence=evidence,
        call_count=sum(i.call_count for i in items),
        fixture_call_count=sum(i.fixture_call_count for i in items),
        live_call_count=sum(i.live_call_count for i in items),
        inference_sources=tuple(sorted({s for i in items for s in i.inference_sources})),
    )


def load_cloud_pricing(environ: Mapping[str, str] | None = None) -> CloudPricing | None:
    """Load pricing from the JSON file named by ``AEGIS_CLOUD_PRICING_PATH``.

    Returns ``None`` when the variable is unset or blank. A set-but-unreadable
    or malformed file raises ``ValueError`` rather than silently yielding
    "no pricing". Expected shape::

        {"source": "...", "as_of": "YYYY-MM-DD",
         "models": {"<model>": {"usd_per_1m_input": 0.0, "usd_per_1m_output": 0.0}}}

    Local file read only; no network access.
    """
    env = os.environ if environ is None else environ
    raw = env.get(CLOUD_PRICING_ENV_VAR)
    if raw is None or not raw.strip():
        return None
    path = Path(raw.strip())
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read {CLOUD_PRICING_ENV_VAR}={str(path)!r}: {exc}") from None
    try:
        models = data["models"]
        rates = {
            str(name): (float(entry["usd_per_1m_input"]), float(entry["usd_per_1m_output"]))
            for name, entry in models.items()
        }
        return CloudPricing(rates=rates, source=data["source"], as_of=data["as_of"])
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise ValueError(f"invalid pricing file {str(path)!r}: {exc}") from None
