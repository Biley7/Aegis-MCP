"""Amber client demonstration: a real MCP client for the AEGIS-PROCURE server (Req 18).

The demo launches the AEGIS-PROCURE FastMCP server as a child process over stdio with the
real MCP Python SDK (``mcp.ClientSession``, ``mcp.StdioServerParameters``,
``mcp.client.stdio.stdio_client``), then:

1. initializes the session and prints the server name and version (Req 18.2);
2. calls ``list_tools()`` and checks that the five expected tool names are present
   (Req 18.3);
3. calls ``run_procurement_pipeline`` for the selected package and prints a structured
   audit report (Req 18.4), or the full structured result as JSON with ``--json``.

Usage::

    uv run python amber_client_demo.py                                  # Package A
    uv run python amber_client_demo.py --package package_b_chiller_ood  # Package B
    uv run python amber_client_demo.py --json > result.json
    uv run python amber_client_demo.py --server-command "python -m aegis_procure.server"

Environment. The child server gets a copy of this process's environment. ``AEGIS_MODE``,
``AEGIS_AIRGAP_STRICT`` and ``AEGIS_LLM_BACKEND`` default to ``airgapped``, ``1`` and
``deterministic_test`` (Req 18.9) unless already set; explicit values are kept. The
environment is never printed.

MCP boundary (Req 18.8). STATIC GUARD: this module must not import ``aegis_procure`` (or
any submodule) and must not call pipeline code directly. Every result shown here comes
from the MCP response (``summary`` and ``result`` of the ``run_procurement_pipeline``
structured content). The report only formats values; it computes no verdicts, costs or
schedule figures.

The pipeline result is a machine recommendation. It is never an award: human approval and
final authorization are required (Invariant 7).

Failures and shutdown (Req 18.6, 18.7). Expected failures print one diagnostic line on
stderr (no traceback unless ``--debug``); the report or JSON stays on stdout. The server
must spawn, answer ``initialize`` and ``list_tools`` within ``--startup-timeout`` seconds;
the pipeline call must answer within ``--timeout`` seconds. The demo always leaves through
the SDK's ``ClientSession``/``stdio_client`` context managers, including on errors and
Ctrl-C. ``stdio_client`` (mcp 2.3.0) spawns the server in its own session/process group,
and on exit closes its stdin, waits up to 2 s, then SIGTERMs the whole group and SIGKILLs
it after 2 more seconds, so no server process outlives the demo.

Exit codes: ``0`` success, ``1`` the pipeline tool returned an error, ``2`` invalid
command-line arguments, ``3`` MCP protocol problem (missing tools, unexpected or
unparseable result, connection lost after startup), ``4`` the server could not be started
or exited before initialization, ``5`` timeout (startup or pipeline call), ``130``
interrupted (Ctrl-C).
"""

from __future__ import annotations

# STATIC GUARD (Req 18.8): no ``aegis_procure`` imports in this file. Only the standard
# library and the MCP SDK are allowed; tests check this with an AST scan.
import argparse
import asyncio
import json
import os
import shlex
import sys
import traceback
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import anyio
from mcp import ClientSession, MCPError, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import CONNECTION_CLOSED, REQUEST_TIMEOUT, CallToolResult

DEFAULT_PACKAGE: Final = "package_a_switchgear"
DEFAULT_SERVER_COMMAND: Final = "uv run aegis-mcp"
FALLBACK_SERVER_COMMAND: Final = "python -m aegis_procure.server"
DEFAULT_TIMEOUT_SECONDS: Final = 120.0
DEFAULT_STARTUP_TIMEOUT_SECONDS: Final = 30.0
PIPELINE_TOOL_NAME: Final = "run_procurement_pipeline"
EXPECTED_TOOL_NAMES: Final[tuple[str, ...]] = (
    "audit_bim_and_submittal_compliance",
    "level_bids_and_clarify",
    "forecast_disruption_and_equivalents",
    "vet_vendor_prequalification",
    PIPELINE_TOOL_NAME,
)
# Defaults for the child server; values already set in the environment win (Req 18.9).
CHILD_ENV_DEFAULTS: Final[Mapping[str, str]] = {
    "AEGIS_MODE": "airgapped",
    "AEGIS_AIRGAP_STRICT": "1",
    "AEGIS_LLM_BACKEND": "deterministic_test",
}
APPROVAL_NOTICE: Final = (
    "Machine recommendation only — not an award; human approval and final authorization required"
)
# Prefix the risk specialist puts on OEM candidates that need manual verification.
OEM_MANUAL_CHECK_PREFIX: Final = "MANUAL_CHECK: "

EXIT_OK: Final = 0
EXIT_TOOL_ERROR: Final = 1
EXIT_USAGE: Final = 2
EXIT_PROTOCOL_ERROR: Final = 3
EXIT_STARTUP_FAILURE: Final = 4
EXIT_TIMEOUT: Final = 5
EXIT_INTERRUPTED: Final = 130

_REPO_ROOT: Final = Path(__file__).resolve().parent


class DemoError(Exception):
    """A failure reported to the user as a one-line diagnostic with an exit code."""

    def __init__(self, message: str, exit_code: int) -> None:
        super().__init__(message)
        self.exit_code = exit_code


@dataclass(frozen=True)
class DemoOptions:
    package: str
    server_command: tuple[str, ...]
    emit_json: bool
    timeout_seconds: float
    startup_timeout_seconds: float = DEFAULT_STARTUP_TIMEOUT_SECONDS
    debug: bool = False


@dataclass(frozen=True)
class DemoOutcome:
    server_name: str
    server_version: str
    tool_names: tuple[str, ...]
    payload: dict[str, Any]


# ---------------------------------------------------------------------------
# Command line and child process parameters
# ---------------------------------------------------------------------------


def _positive_float(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from None
    if not value > 0:
        raise argparse.ArgumentTypeError("must be greater than 0")
    return value


def parse_args(argv: Sequence[str] | None = None) -> DemoOptions:
    parser = argparse.ArgumentParser(
        description=(
            "Launch the AEGIS-PROCURE MCP server over stdio, verify its tools and run the "
            "governed procurement pipeline for one package."
        )
    )
    parser.add_argument(
        "--package",
        default=DEFAULT_PACKAGE,
        help=f"package directory name under the data root (default: {DEFAULT_PACKAGE})",
    )
    parser.add_argument(
        "--server-command",
        default=DEFAULT_SERVER_COMMAND,
        help=(
            "command that starts the MCP server on stdio, split shell-style and run without "
            f"a shell (default: {DEFAULT_SERVER_COMMAND!r})"
        ),
    )
    parser.add_argument(
        "--json",
        dest="emit_json",
        action="store_true",
        help="print the full structured pipeline result as JSON instead of the report",
    )
    parser.add_argument(
        "--timeout",
        type=_positive_float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=(
            f"seconds to wait for the '{PIPELINE_TOOL_NAME}' call "
            f"(default: {DEFAULT_TIMEOUT_SECONDS:g})"
        ),
    )
    parser.add_argument(
        "--startup-timeout",
        type=_positive_float,
        default=DEFAULT_STARTUP_TIMEOUT_SECONDS,
        help=(
            "seconds to wait for the server to answer initialize and list_tools "
            f"(default: {DEFAULT_STARTUP_TIMEOUT_SECONDS:g})"
        ),
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="also print the traceback of a failure on stderr",
    )
    args = parser.parse_args(argv)
    try:
        command = tuple(shlex.split(args.server_command))
    except ValueError as exc:
        parser.error(f"--server-command: {exc}")
    if not command:
        parser.error("--server-command must not be empty")
    return DemoOptions(
        package=args.package,
        server_command=command,
        emit_json=args.emit_json,
        timeout_seconds=args.timeout,
        startup_timeout_seconds=args.startup_timeout,
        debug=args.debug,
    )


def build_child_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Copy of ``base`` (default ``os.environ``) with the air-gapped deterministic defaults."""
    env = dict(os.environ if base is None else base)
    for name, value in CHILD_ENV_DEFAULTS.items():
        env.setdefault(name, value)
    return env


def build_server_params(options: DemoOptions) -> StdioServerParameters:
    command, *args = options.server_command
    # cwd = repository root so ``uv run`` resolves this project from any invocation dir.
    return StdioServerParameters(
        command=command, args=args, env=build_child_env(), cwd=str(_REPO_ROOT)
    )


# ---------------------------------------------------------------------------
# MCP session
# ---------------------------------------------------------------------------


def _tool_error_text(result: CallToolResult) -> str:
    texts = [getattr(item, "text", "") for item in result.content]
    text = "\n".join(t for t in texts if t).strip()
    return text or "(the server returned an error without a message)"


def _extract_payload(result: CallToolResult) -> dict[str, Any]:
    """``structured_content``, else the JSON text content; must hold result and summary."""
    payload: Any = result.structured_content
    if payload is None:
        for item in result.content:
            text = getattr(item, "text", None)
            if not text:
                continue
            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                continue
            break
    if not isinstance(payload, dict) or not {"result", "summary"} <= payload.keys():
        raise DemoError(
            f"'{PIPELINE_TOOL_NAME}' returned no structured result with 'result' and 'summary'",
            EXIT_PROTOCOL_ERROR,
        )
    return payload


def verify_tools(tool_names: Sequence[str]) -> None:
    missing = [name for name in EXPECTED_TOOL_NAMES if name not in tool_names]
    if missing:
        raise DemoError(
            "MCP server is missing expected tool(s): "
            + ", ".join(missing)
            + f" (discovered: {', '.join(tool_names) or 'none'})",
            EXIT_PROTOCOL_ERROR,
        )


def _spawn_error(executable: str, exc: OSError) -> DemoError:
    """Diagnostic for an ``OSError`` raised while ``stdio_client`` spawns the server."""
    if isinstance(exc, FileNotFoundError):
        reason = "not found"
    elif isinstance(exc, PermissionError):
        reason = "permission denied"
    else:
        reason = exc.strerror or str(exc) or type(exc).__name__
    return DemoError(
        f"could not start MCP server: {executable} {reason}; "
        f"try --server-command '{FALLBACK_SERVER_COMMAND}'",
        EXIT_STARTUP_FAILURE,
    )


def _startup_error(exc: MCPError, step: str, timeout_seconds: float) -> DemoError:
    """Diagnostic for an ``MCPError`` raised by ``initialize`` or ``list_tools``."""
    if exc.code == CONNECTION_CLOSED:
        if step == "initialize":
            return DemoError("MCP server exited before initialization", EXIT_STARTUP_FAILURE)
        return DemoError(
            "MCP server closed the connection before tool discovery completed",
            EXIT_STARTUP_FAILURE,
        )
    if exc.code == REQUEST_TIMEOUT:
        return _startup_timeout_error(step, timeout_seconds)
    return DemoError(
        f"MCP server rejected {step} (error {exc.code}: {exc.message})", EXIT_PROTOCOL_ERROR
    )


def _startup_timeout_error(step: str, timeout_seconds: float) -> DemoError:
    return DemoError(
        f"timed out waiting for MCP server to initialize (no answer to {step} within "
        f"{timeout_seconds:g} s)",
        EXIT_TIMEOUT,
    )


def _pipeline_timeout_error(timeout_seconds: float) -> DemoError:
    return DemoError(
        f"timed out after {timeout_seconds:g} s waiting for {PIPELINE_TOOL_NAME}", EXIT_TIMEOUT
    )


async def _drive_session(session: ClientSession, options: DemoOptions) -> DemoOutcome:
    """Initialize, verify tools and run the pipeline; failures become ``DemoError``.

    ``anyio.fail_after`` bounds each phase. On expiry it cancels the pending request (the
    SDK then sends ``notifications/cancelled`` to the server) and raises ``TimeoutError``.
    The SDK reports a closed transport as ``MCPError(CONNECTION_CLOSED)``.
    """
    step = "initialize"
    try:
        with anyio.fail_after(options.startup_timeout_seconds):
            init = await session.initialize()
            step = "list_tools"
            listed = await session.list_tools()
    except TimeoutError as exc:
        raise _startup_timeout_error(step, options.startup_timeout_seconds) from exc
    except MCPError as exc:
        raise _startup_error(exc, step, options.startup_timeout_seconds) from exc
    tool_names = tuple(tool.name for tool in listed.tools)
    verify_tools(tool_names)
    try:
        with anyio.fail_after(options.timeout_seconds):
            result = await session.call_tool(PIPELINE_TOOL_NAME, {"package": options.package})
    except TimeoutError as exc:
        raise _pipeline_timeout_error(options.timeout_seconds) from exc
    except MCPError as exc:
        if exc.code == REQUEST_TIMEOUT:
            raise _pipeline_timeout_error(options.timeout_seconds) from exc
        if exc.code == CONNECTION_CLOSED:
            raise DemoError(
                f"MCP server closed the connection while running {PIPELINE_TOOL_NAME}",
                EXIT_PROTOCOL_ERROR,
            ) from exc
        raise DemoError(
            f"MCP server rejected {PIPELINE_TOOL_NAME} (error {exc.code}: {exc.message})",
            EXIT_PROTOCOL_ERROR,
        ) from exc
    if not isinstance(result, CallToolResult):
        raise DemoError(
            f"'{PIPELINE_TOOL_NAME}' returned an unexpected result type ({type(result).__name__})",
            EXIT_PROTOCOL_ERROR,
        )
    if result.is_error:
        raise DemoError(_tool_error_text(result), EXIT_TOOL_ERROR)
    return DemoOutcome(
        server_name=init.server_info.name,
        server_version=init.server_info.version,
        tool_names=tool_names,
        payload=_extract_payload(result),
    )


async def run_demo(options: DemoOptions) -> DemoOutcome:
    """Launch the server, initialize, verify tools and run the pipeline over MCP.

    Every exit path, including errors and cancellation (Ctrl-C), leaves through the
    ``ClientSession`` and ``stdio_client`` context managers, so the SDK closes the
    server's stdin and terminates its process group before this coroutine returns.
    """
    params = build_server_params(options)
    spawned = False
    try:
        async with stdio_client(params) as (read_stream, write_stream):
            spawned = True
            async with ClientSession(read_stream, write_stream) as session:
                return await _drive_session(session, options)
    except OSError as exc:
        # stdio_client raises OSError from anyio.open_process before yielding.
        if spawned:
            raise
        raise _spawn_error(options.server_command[0], exc) from exc


# ---------------------------------------------------------------------------
# Report formatting (display only: every value comes from the MCP response)
# ---------------------------------------------------------------------------


def _money(value: Any) -> str:
    return f"{value:,.2f}" if isinstance(value, int | float) else "-"


def _num(value: Any, digits: int = 1) -> str:
    return f"{value:,.{digits}f}" if isinstance(value, int | float) else "-"


def _text(value: Any) -> str:
    if value is None or value == "" or value == []:
        return "-"
    if isinstance(value, list | tuple):
        return ", ".join(str(v) for v in value)
    return str(value)


def _table(headers: Sequence[str], rows: Sequence[Sequence[str]], right: set[int]) -> list[str]:
    widths = [len(h) for h in headers]
    for row in rows:
        widths = [max(w, len(cell)) for w, cell in zip(widths, row, strict=True)]

    def fmt(cells: Sequence[str]) -> str:
        parts = [
            cell.rjust(widths[i]) if i in right else cell.ljust(widths[i])
            for i, cell in enumerate(cells)
        ]
        return "  " + "  ".join(parts).rstrip()

    return [fmt(headers), "  " + "  ".join("-" * w for w in widths), *(fmt(r) for r in rows)]


def _section(title: str) -> list[str]:
    return ["", f"== {title} " + "=" * max(0, 74 - len(title))]


def _vendor_of(node_id: str) -> tuple[str, str]:
    vendor, sep, local = node_id.partition("::")
    return (vendor, local) if sep else ("-", node_id)


def _first_citation(citations: Sequence[Mapping[str, Any]]) -> str:
    if not citations:
        return "-"
    first = citations[0]
    where = _text(first.get("doc_id"))
    if first.get("page_no") is not None:
        where += f" p.{first['page_no']}"
    if first.get("row_idx") is not None:
        where += f" row {first['row_idx']}"
    guid = next((c["ifc_guid"] for c in citations if c.get("ifc_guid")), None)
    return f"{where}; ifc_guid {guid}" if guid else where


def _server_section(outcome: DemoOutcome) -> list[str]:
    lines = _section("Server / tools discovered")
    lines.append(f"  server: {outcome.server_name} {outcome.server_version} (stdio)")
    lines += [f"  [ok] {name}" for name in outcome.tool_names if name in EXPECTED_TOOL_NAMES]
    lines += [f"  [extra] {n}" for n in outcome.tool_names if n not in EXPECTED_TOOL_NAMES]
    return lines


def _stages_section(summary: Mapping[str, Any]) -> list[str]:
    lines = _section("Pipeline stages")
    lines.append(
        f"  package: {summary.get('package_id')}  execution: {summary.get('execution_status')}"
        f"  failed stages: {_text(summary.get('failed_stages'))}"
    )
    rows = [
        [
            str(s.get("sequence_no")),
            _text(s.get("stage")),
            _text(s.get("status")),
            _text(s.get("procurement_status")),
            _text(s.get("reason") or s.get("error")),
        ]
        for s in summary.get("stages", [])
    ]
    return lines + _table(["#", "stage", "status", "procurement", "note"], rows, {0})


def _compliance_section(report: Mapping[str, Any]) -> list[str]:
    lines = _section("Compliance findings")
    results = report.get("results", [])
    counts = Counter(r.get("verdict") for r in results)
    order = ("PASS", "FAIL", "ALERT", "MANUAL_CHECK", "NA")
    lines.append(f"  {len(results)} checks: " + "  ".join(f"{v}={counts.get(v, 0)}" for v in order))
    rows = [
        [
            _text(r.get("requirement_id")),
            _text(r.get("verdict")),
            _first_citation(r.get("citations", [])),
        ]
        for r in results
        if r.get("verdict") != "PASS"
    ]
    if rows:
        lines += _table(["requirement_id", "verdict", "first citation"], rows, set())
    return lines


def _bid_section(report: Mapping[str, Any]) -> list[str]:
    lines = _section("Bid leveling (USD)")
    bids = report.get("vendor_bids", [])
    rows = [
        [
            _text(b.get("vendor_id")),
            _money(b.get("base_quoted_total_usd")),
            _money(b.get("plug_cost_total_usd")),
            _money(b.get("revision_adjustment_total_usd")),
            _money(b.get("true_landed_cost_usd")),
            str(len(b.get("plug_adjustments", []))),
        ]
        for b in bids
    ]
    lines += _table(
        ["vendor", "base quoted", "plugs", "revisions", "true landed", "#plugs"],
        rows,
        {1, 2, 3, 4, 5},
    )
    traces = [t for b in bids for t in b.get("clarification_traces", [])]
    lines.append(f"  CNP clarification traces: {len(traces)}")
    for t in traces:
        messages = t.get("messages", [])
        rounds = max((m.get("round_no", 0) for m in messages), default=0)
        flow = " > ".join(_text(m.get("message_type")) for m in messages)
        lines.append(
            f"    {t.get('vendor_id')} line {t.get('line_id')}: {t.get('termination_reason')}"
            f" (terminated={t.get('terminated')}, rounds={rounds}: {flow or '-'})"
        )
    return lines


def _milestone_ids(nodes: Sequence[Mapping[str, Any]]) -> list[str]:
    """Sink nodes of each vendor subgraph (nodes with predecessors that nothing depends on)."""
    depended_on = {dep for n in nodes for dep in n.get("depends_on", [])}
    return [
        n["node_id"] for n in nodes if n.get("depends_on") and n.get("node_id") not in depended_on
    ]


def _schedule_section(report: Mapping[str, Any]) -> list[str]:
    lines = _section("Schedule risk (milestones, weeks) and OEM equivalents")
    forecasts = {f.get("node_id"): f for f in report.get("forecasts", [])}
    rows = []
    for node_id in _milestone_ids(report.get("nodes", [])):
        f = forecasts.get(node_id, {})
        vendor, local = _vendor_of(node_id)
        rows.append(
            [
                vendor,
                local,
                _num(f.get("p50_weeks")),
                _num(f.get("p80_weeks")),
                _num(f.get("p95_weeks")),
                _num(f.get("expected_slip_days_p80")),
                _money(f.get("ld_exposure_usd")),
            ]
        )
    lines += _table(
        ["vendor", "milestone", "P50", "P80", "P95", "P80 slip d", "LD exposure USD"],
        rows,
        {2, 3, 4, 5, 6},
    )
    equivalents = report.get("equivalents", [])
    lines.append(f"  OEM equivalents: {len(equivalents)}")
    for e in equivalents:
        description = _text(e.get("candidate_description"))
        match_type = (
            "MANUAL_CHECK"
            if description.startswith(OEM_MANUAL_CHECK_PREFIX)
            else "ACCEPTABLE_EQUIVALENT"
        )
        lines.append(
            f"    {e.get('original_requirement_id')} -> sku {e.get('candidate_oem_sku')}: "
            f"{match_type} (confidence {_num(e.get('match_confidence'), 2)})"
        )
    return lines


def _prequal_section(report: Mapping[str, Any]) -> list[str]:
    lines = _section("Prequalification")
    rows = [
        [
            _text(s.get("vendor_id")),
            _text(s.get("verdict")),
            _num(s.get("numeric_score"), 3),
            _text(s.get("risk_triggers")),
        ]
        for s in report.get("scorecards", [])
    ]
    return lines + _table(["vendor", "verdict", "score", "risk triggers"], rows, {2})


def _validation_section(report: Mapping[str, Any]) -> list[str]:
    lines = _section("Citation validation (Validator Service)")
    checks = report.get("checks_performed", [])
    issues = report.get("inconsistencies_found", [])
    lines.append(
        f"  is_valid: {report.get('is_valid')}  check groups: {len(checks)}  "
        f"inconsistencies: {len(issues)}"
    )
    for i in range(0, len(checks), 5):
        lines.append("    " + "  ".join(checks[i : i + 5]))
    lines += [f"    ! {issue}" for issue in issues]
    return lines


def _gate_section(result: Mapping[str, Any], summary: Mapping[str, Any]) -> list[str]:
    lines = _section("H-CAIL decision")
    gate = summary.get("gate", {})
    decision = result.get("gate_decision", {})
    lines.append(f"  package decision: {gate.get('decision', decision.get('decision'))}")
    lines.append(f"  recommended vendor: {_text(gate.get('recommended_vendor_id'))}")
    lines.append(
        "  triggering verdicts: "
        + _text(gate.get("triggering_verdicts", decision.get("triggering_verdicts")))
    )
    if gate.get("package_findings"):
        lines.append(f"  package findings: {_text(gate['package_findings'])}")
    rows = [
        [vendor, _text(v.get("decision")), _text(v.get("reasons"))]
        for vendor, v in sorted(gate.get("per_vendor", {}).items())
    ]
    lines += _table(["vendor", "decision", "reasons"], rows, set())
    lines.append("  rationale:")
    lines += [f"    {line}" for line in str(decision.get("rationale", "-")).splitlines()]
    return lines


def _telemetry_section(summary: Mapping[str, Any]) -> list[str]:
    lines = _section("Telemetry")
    telemetry = summary.get("telemetry", {})
    lines.append(
        f"  tokens_reported: {telemetry.get('tokens_reported')}  "
        f"cost_status: {telemetry.get('cost_status')}  "
        f"missing specialists: {_text(telemetry.get('missing_specialists'))}"
    )
    records = [*telemetry.get("specialists", [])]
    if telemetry.get("pipeline"):
        records.append(telemetry["pipeline"])
    rows = [
        [
            _text(t.get("specialist")),
            _text(t.get("mode")),
            _text(t.get("airgap_enforced")),
            _text(t.get("models_used")),
            f"{t.get('input_tokens', 0):,}/{t.get('output_tokens', 0):,}",
            _num(t.get("cost_usd"), 4),
            _text(t.get("call_count")),
            _text(t.get("inference_sources")),
        ]
        for t in records
    ]
    return lines + _table(
        ["specialist", "mode", "airgap", "models", "tokens in/out", "cost USD", "calls", "source"],
        rows,
        {4, 5, 6},
    )


def _approval_section(result: Mapping[str, Any], summary: Mapping[str, Any]) -> list[str]:
    lines = _section("Human approval status")
    gate = summary.get("gate", {})
    required = gate.get(
        "requires_human_approval",
        result.get("gate_decision", {}).get("requires_human_approval"),
    )
    lines.append(f"  requires_human_approval: {required}")
    lines.append(f"  authorization_state: {_text(gate.get('authorization_state'))}")
    lines.append(f"  {APPROVAL_NOTICE}")
    return lines


def format_report(outcome: DemoOutcome) -> str:
    result: Mapping[str, Any] = outcome.payload["result"]
    summary: Mapping[str, Any] = outcome.payload["summary"]
    lines = [f"AEGIS-PROCURE audit report: {summary.get('package_id', result.get('package_id'))}"]
    lines += _server_section(outcome)
    lines += _stages_section(summary)
    lines += _compliance_section(result.get("compliance_report", {}))
    lines += _bid_section(result.get("bid_leveling_report", {}))
    lines += _schedule_section(result.get("schedule_risk_report", {}))
    lines += _prequal_section(result.get("prequalification_report", {}))
    lines += _validation_section(result.get("validation_report", {}))
    lines += _gate_section(result, summary)
    lines += _telemetry_section(summary)
    lines += _approval_section(result, summary)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _leaf_exceptions(exc: BaseException) -> Iterator[BaseException]:
    """``exc`` itself, or every non-group exception nested in it (anyio task groups)."""
    if isinstance(exc, BaseExceptionGroup):
        for inner in exc.exceptions:
            yield from _leaf_exceptions(inner)
    else:
        yield exc


def _diagnose(exc: BaseException) -> tuple[str, int] | None:
    """One-line diagnostic and exit code for ``exc``; ``None`` means re-raise it.

    Ctrl-C wins over anything else (the user asked to stop), then a classified
    ``DemoError``, then any other ``Exception`` as an unexpected failure. Other
    ``BaseException`` types (``SystemExit``, ...) are not handled here.
    """
    leaves = list(_leaf_exceptions(exc))
    if any(isinstance(e, KeyboardInterrupt | asyncio.CancelledError) for e in leaves):
        return "interrupted; MCP server shut down", EXIT_INTERRUPTED
    for leaf in leaves:
        if isinstance(leaf, DemoError):
            return f"error: {leaf}", leaf.exit_code
    for leaf in leaves:
        if isinstance(leaf, Exception):
            return (
                f"error: unexpected failure: {type(leaf).__name__}: {leaf} "
                "(rerun with --debug for the traceback)",
                EXIT_PROTOCOL_ERROR,
            )
    return None


def main(argv: Sequence[str] | None = None) -> int:
    options = parse_args(argv)
    try:
        # asyncio.run turns Ctrl-C into cancellation of run_demo, waits for the context
        # managers to shut the server down, then raises KeyboardInterrupt here.
        outcome = asyncio.run(run_demo(options))
        if options.emit_json:
            print(json.dumps(outcome.payload, indent=2, ensure_ascii=False))
        else:
            print(format_report(outcome))
    except BaseException as exc:
        diagnosis = _diagnose(exc)
        if diagnosis is None:
            raise
        message, exit_code = diagnosis
        if options.debug:
            traceback.print_exception(exc, file=sys.stderr)
        print(f"amber_client_demo: {message}", file=sys.stderr)
        return exit_code
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
