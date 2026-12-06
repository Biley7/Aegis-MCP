"""Live Ollama diagnostic (Spec 3, Requirement 19).

Runs the real six-stage procurement pipeline on the local Ollama models under
``AEGIS_MODE=airgapped``, ``AEGIS_AIRGAP_STRICT=1`` and ``AEGIS_LLM_BACKEND=live``, and
reports what happened. It never substitutes deterministic output for a live result.

Usage::

    uv run python scripts/verify_live_ollama.py [--package PACKAGE_ID]

Exit codes: 0 live execution observed and the pipeline completed; 2 usage error;
3 Ollama unreachable; 4 required model missing; 5 pipeline failure (or no live call observed).

``main(argv, *, probe=None, transport=None)`` is importable for tests: ``probe`` replaces the
Ollama availability check and ``transport`` replaces the real HTTP transport underneath the
recording wrapper. A run through an injected transport is never reported as live.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
for _path in (REPO_ROOT, REPO_ROOT / "src"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_OLLAMA_UNREACHABLE = 3
EXIT_MODEL_MISSING = 4
EXIT_PIPELINE_FAILED = 5

FORCED_ENV: dict[str, str] = {
    "AEGIS_MODE": "airgapped",
    "AEGIS_AIRGAP_STRICT": "1",
    "AEGIS_LLM_BACKEND": "live",
    "HF_HUB_OFFLINE": "1",
}
PROBE_TIMEOUT_S = 3.0
MAX_ERROR_CHARS = 500

ProbeResult = tuple[bool, list[str], str | None]
Probe = Callable[[Any], Awaitable[ProbeResult]]


# ---------------------------------------------------------------------------
# Recording transport
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RecordedRequest:
    """One request that went through the recording transport."""

    path: str
    model: str | None
    keep_alive: Any
    elapsed_ms: float
    status_code: int | None
    is_unload: bool


@dataclass
class RecordingTransport(httpx.AsyncBaseTransport):
    """Wraps another transport and records endpoint, model, keep_alive and elapsed time.

    ``aclose`` is a no-op because the pipeline opens a client (and so closes its transport)
    for every call; the owner calls :meth:`close` once at the end.
    """

    inner: httpx.AsyncBaseTransport
    records: list[RecordedRequest] = field(default_factory=list)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        model: str | None = None
        keep_alive: Any = None
        try:
            body = json.loads(request.content)
            if isinstance(body, dict):
                model = body.get("model") if isinstance(body.get("model"), str) else None
                keep_alive = body.get("keep_alive")
        except (httpx.RequestNotRead, ValueError, TypeError):
            pass
        path = request.url.path
        is_unload = path.endswith("/api/generate") and keep_alive in (0, "0")
        start = time.perf_counter()
        status: int | None = None
        try:
            response = await self.inner.handle_async_request(request)
            status = response.status_code
            return response
        finally:
            self.records.append(
                RecordedRequest(
                    path=path,
                    model=model,
                    keep_alive=keep_alive,
                    elapsed_ms=(time.perf_counter() - start) * 1000.0,
                    status_code=status,
                    is_unload=is_unload,
                )
            )

    async def aclose(self) -> None:
        return None

    async def close(self) -> None:
        await self.inner.aclose()

    @property
    def answered(self) -> list[RecordedRequest]:
        """Requests that received an HTTP response."""
        return [r for r in self.records if r.status_code is not None]


# ---------------------------------------------------------------------------
# Ollama availability
# ---------------------------------------------------------------------------


async def default_probe(settings: Any) -> ProbeResult:
    """``(reachable, model names, note)`` for the configured Ollama host. Never raises.

    Only loopback hosts are contacted (``is_allowed_destination``).
    """
    from aegis_procure.config import is_allowed_destination

    try:
        host = urlsplit(settings.ollama_host).hostname or ""
    except ValueError:
        host = ""
    if not host or not is_allowed_destination(host):
        return False, [], "OLLAMA_HOST is not a loopback host; refusing to contact it."
    url = f"{settings.ollama_host.rstrip('/')}/api/tags"
    try:
        async with httpx.AsyncClient(timeout=PROBE_TIMEOUT_S, trust_env=False) as client:
            response = await client.get(url)
        response.raise_for_status()
        body = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        return False, [], f"{type(exc).__name__}"
    models = body.get("models") if isinstance(body, dict) else None
    names = [
        m["name"] for m in models or [] if isinstance(m, dict) and isinstance(m.get("name"), str)
    ]
    return True, names, None


def model_present(required: str, available: Sequence[str]) -> bool:
    """True if ``required`` is installed; ``name`` and ``name:latest`` are interchangeable."""

    def canonical(name: str) -> str:
        name = name.strip()
        return name[: -len(":latest")] if name.endswith(":latest") else name

    wanted = canonical(required)
    return any(canonical(a) == wanted for a in available)


# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------


@contextmanager
def forced_environment() -> Iterator[None]:
    """Set the strict live environment for the process and restore it afterwards."""
    saved = {k: os.environ.get(k) for k in FORCED_ENV}
    os.environ.update(FORCED_ENV)
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def _out(line: str = "") -> None:
    print(line, flush=True)


def _err(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def print_transitions(records: Sequence[RecordedRequest]) -> None:
    _out("Ollama requests (in order):")
    if not records:
        _out("  none recorded")
        return
    current: str | None = None
    for i, r in enumerate(records, start=1):
        kind = "unload" if r.is_unload else r.path.rsplit("/", 1)[-1]
        status = "no response" if r.status_code is None else f"HTTP {r.status_code}"
        _out(
            f"  {i:>3}. {kind:<8} model={r.model} keep_alive={r.keep_alive!r} "
            f"{r.elapsed_ms:,.0f} ms {status}"
        )
        if not r.is_unload and r.model and r.model != current:
            _out(f"       model transition: {current or '(none)'} -> {r.model}")
            current = r.model


def _stage_calls(run: Any, stage_value: str) -> list[Any]:
    agent = getattr(run, stage_value, None)
    if agent is None:
        return []
    return [c.result for c in agent.llm_calls]


def print_stage_report(run: Any) -> None:
    _out("Per-stage wall time and schema repair attempts:")
    for s in run.stages:
        duration = "n/a" if s.duration_ms is None else f"{s.duration_ms:,.0f} ms"
        calls = _stage_calls(run, s.stage.value)
        repairs = sum(c.repair_attempts for c in calls)
        parsed = sum(1 for c in calls if c.succeeded)
        _out(
            f"  {s.sequence_no}. {s.stage.value:<17} {s.status.value:<16} {duration:>12}  "
            f"llm_calls={len(calls)} parsed={parsed} repair_attempts={repairs}"
        )


def print_airgap(run: Any, settings: Any) -> None:
    mode = getattr(settings.aegis_mode, "value", settings.aegis_mode)
    _out("Air-gap enforcement:")
    _out(f"  settings: AEGIS_MODE={mode} AEGIS_AIRGAP_STRICT={settings.aegis_airgap_strict}")
    flags = {t.specialist: t.record.airgap_enforced for t in run.specialist_telemetry}
    for name, enforced in flags.items():
        _out(f"  telemetry {name}: airgap_enforced={enforced}")
    ok = bool(flags) and all(flags.values()) and settings.aegis_airgap_strict
    _out(f"  AIRGAP_ENFORCED: {str(ok).lower()}")


def print_accuracy(run: Any, package_dir: Path) -> None:
    from benchmarks import dimensions
    from benchmarks.scoring import aggregate_scores

    _out("Union Accuracy against the Gold_Oracle:")
    try:
        scores = dimensions.score_run(run, package_dir)
        overall = aggregate_scores(scores)
    except Exception as exc:  # reporting must not hide the rest of the diagnostic
        from aegis_procure.server import redact_text

        _out(f"  unavailable: {redact_text(f'{type(exc).__name__}: {exc}')[:MAX_ERROR_CHARS]}")
        return
    for name in dimensions.DIMENSIONS:
        s = scores.get(name)
        if s is not None:
            _out(f"  {name:<11} {s.numerator}/{s.denominator} = {s.accuracy:.4f}")
    _out(
        f"  overall     {overall.numerator}/{overall.denominator} "
        f"micro={overall.micro_accuracy:.4f} macro={overall.macro_accuracy:.4f}"
    )


def print_result(run: Any) -> None:
    gate = run.gate
    _out("Final pipeline result:")
    _out(f"  execution_status: {run.execution_status.value}")
    _out(f"  gate_decision: {gate.decision.decision}")
    _out(f"  recommended_vendor: {gate.recommended_vendor_id}")
    failed = ", ".join(s.value for s in run.failed_stages) or "none"
    _out(f"  failed_stages: {failed}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="verify_live_ollama.py",
        description=(
            "Run the real procurement pipeline on local Ollama models under strict air-gap "
            "mode and report model transitions, latency, repairs and Union Accuracy."
        ),
    )
    parser.add_argument(
        "--package",
        default=None,
        help="package directory name under the data root (default: first discovered package)",
    )
    return parser


def _sanitize(exc: BaseException) -> str:
    from aegis_procure.server import redact_text

    text = redact_text(f"{type(exc).__name__}: {exc}")
    return text[:MAX_ERROR_CHARS]


def main(
    argv: Sequence[str] | None = None,
    *,
    probe: Probe | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    """Run the diagnostic and return the exit code."""
    try:
        args = build_parser().parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else EXIT_USAGE

    with forced_environment():
        return asyncio.run(_run(args, probe or default_probe, transport))


async def _run(args: argparse.Namespace, probe: Probe, transport: Any) -> int:
    from aegis_procure.config import AegisSettings
    from aegis_procure.server import data_root, discover_package_names

    root = data_root()
    names = discover_package_names(root)
    if not names:
        _err(f"usage error: no packages found under {root.name}/ (need schedule_cpm.json)")
        return EXIT_USAGE
    package_id = args.package if args.package is not None else names[0]
    if package_id not in names:
        _err(f"usage error: unknown package {package_id!r}; available: {', '.join(names)}")
        return EXIT_USAGE

    settings = AegisSettings()
    _out("AEGIS live Ollama diagnostic")
    _out(f"  package: {package_id}")
    _out(f"  ollama_host: {settings.ollama_host}")

    reachable, available, note = await probe(settings)
    _out(f"OLLAMA_REACHABLE: {str(reachable).lower()}")
    if not reachable:
        _err(
            "Ollama is not reachable on the configured loopback host"
            + (f" ({note})" if note else "")
            + ".\n"
            "  1. Start it:  ollama serve\n"
            "  2. Check OLLAMA_HOST (loopback only, default http://127.0.0.1:11434).\n"
            "  3. Re-run this diagnostic."
        )
        return EXIT_OLLAMA_UNREACHABLE

    required = (settings.ollama_fast_model, settings.ollama_reason_model)
    missing = [m for m in required if not model_present(m, available)]
    for model in required:
        _out(f"  model {model}: {'missing' if model in missing else 'present'}")
    if missing:
        _err("Required model(s) missing. Pull them (online machine, then copy), then re-run:")
        for model in missing:
            _err(f"  ollama pull {model}")
        return EXIT_MODEL_MISSING

    from aegis_procure.pipeline import PackageInputs, run_procurement_pipeline
    from aegis_procure.server import redact_text
    from aegis_procure.services.hcail_gate import HcailAuditTrail
    from aegis_procure.specialists.llm_adapter import InferenceBackend

    package_dir = root / package_id
    inner = transport if transport is not None else httpx.AsyncHTTPTransport()
    recorder = RecordingTransport(inner=inner)
    injected = transport is not None
    start = time.perf_counter()
    try:
        run = await run_procurement_pipeline(
            PackageInputs.from_directory(package_dir),
            settings,
            backend=InferenceBackend.LIVE,
            audit_trail=HcailAuditTrail(),
            transport=recorder,
        )
    except Exception as exc:
        _out("Pipeline failed.")
        print_transitions(recorder.records)
        _out(f"LIVE_EXECUTION_OBSERVED: {str(bool(recorder.answered) and not injected).lower()}")
        _err(f"pipeline error: {_sanitize(exc)}")
        return EXIT_PIPELINE_FAILED
    finally:
        await recorder.close()
    total_s = time.perf_counter() - start

    _out(f"Pipeline finished in {total_s:,.1f} s")
    print_transitions(recorder.records)
    print_stage_report(run)
    print_airgap(run, settings)
    print_accuracy(run, package_dir)
    print_result(run)

    observed = bool(recorder.answered) and not injected
    if injected:
        _out("TRANSPORT: injected (test double); not a real Ollama call")
    _out(f"LIVE_EXECUTION_OBSERVED: {str(observed).lower()}")
    if not observed:
        _err("No real Ollama request was recorded; this run is not a live result.")
        return EXIT_PIPELINE_FAILED
    if run.failed_stages:
        failed = ", ".join(s.value for s in run.failed_stages)
        errors = "; ".join(redact_text(s.error) for s in run.stages if s.error)
        _err(f"pipeline did not complete: failed stages: {failed}. {errors[:MAX_ERROR_CHARS]}")
        return EXIT_PIPELINE_FAILED
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
