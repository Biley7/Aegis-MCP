"""FastMCP server exposing the five AEGIS-PROCURE tools (Req 17; design section 11).

Tools (names fixed by Req 17.1; the four specialist names come from each specialist's
``*_TOOL_NAME`` constant):

- ``audit_bim_and_submittal_compliance``: Compliance Agent only.
- ``level_bids_and_clarify``: Bid Leveling Agent (with bounded CNP) only.
- ``forecast_disruption_and_equivalents``: Schedule Risk & Equivalents Agent only.
- ``vet_vendor_prequalification``: Bid Leveling then Prequal Agent (see below).
- ``run_procurement_pipeline``: the full six-stage governed pipeline.

Every tool is a thin wrapper (design principle 8): it resolves the package, loads
settings, runs the specialist or the pipeline, and returns a typed Pydantic model. No
business logic, arithmetic or verdict lives here.

Input (Req 17.4, 17.6). Each tool takes one required ``package: str``, a plain directory
name under the data root. :func:`_resolve_package` is the only place a name becomes a
path, and it is generic: the data root is ``$AEGIS_DATA_DIR`` when set, else the
repository ``data/`` directory (``<repo>/src/aegis_procure/server.py`` -> ``<repo>/data``;
this default only exists for a source/editable install, so set ``AEGIS_DATA_DIR`` for any
other layout). A package is any subdirectory of the data root holding a
``schedule_cpm.json`` (:data:`PACKAGE_MARKER_FILENAME`), discovered at call time. There is
no hardcoded package list and no package-specific branch. Names with path separators,
``.``/``..``, absolute paths or other characters outside ``[A-Za-z0-9._-]`` are rejected
before touching the filesystem, and the resolved directory must sit directly in the data
root (a symlink escaping it is rejected). The shared knowledge base (CWICR database, OEM
catalog, prequalification registry) is read from the data root.

Output (Req 17.2, 17.7). Each tool returns a local response model that embeds the frozen
Spec 1 contract unchanged (``ComplianceReport``, ``BidLevelingReport``,
``ScheduleRiskReport``, ``PrequalificationReport``, ``ProcurementPipelineResult``), so
FastMCP derives the tool ``outputSchema`` from the contracts (it builds the schema with
``mode="serialization"``) and returns ``structuredContent`` produced by pydantic's JSON
serializer, equal to ``model.model_dump(mode="json")``. Every ``ProvenanceCitation``
field (``doc_id``, ``page_no``, ``row_idx``, ``bbox``, ``ifc_guid``, ``cwicr_id``,
``oem_sku``) therefore survives serialization. Spec 1 models are ``strict=True``: JSON
gives datetimes as strings and tuples (``bbox``) as arrays, which strict
``model_validate`` (python mode) rejects. Consumers rebuild a contract with
``Contract.model_validate_json(json.dumps(payload))`` (JSON mode accepts both).

The four specialist tools return ungated output (``governance =
"UNGATED_SPECIALIST_OUTPUT"``): it has not been checked by the Validator Service nor gated
by H-CAIL. Only ``run_procurement_pipeline`` returns a validated, gated result, and even
that is a recommendation that requires human approval (Invariant 7).

Execution. Settings (``AegisSettings()``, env-driven, so ``AEGIS_MODE`` /
``AEGIS_AIRGAP_STRICT`` apply, Req 17.8), the ``ModelRouter`` and the inference backend
(``AEGIS_LLM_BACKEND`` via ``get_configured_backend``) are loaded per call. Specialist
runs execute inside ``enforce_airgap_guard(settings)``; the pipeline applies the guard to
every stage itself. Tool calls are serialized by one ``asyncio.Lock``: the air-gap guard
patches process-wide socket/httpx functions and restores them on exit, so overlapping
calls (possible over streamable-http) could otherwise restore them out of order, and
local models are loaded sequentially anyway. Tools are ``async``, so FastMCP runs them
on the event loop (its ``run_in_thread`` applies to sync tools only).

Side effects. Tools write nothing: discovery and parsing only read the package, and the
H-CAIL audit trail is a fresh in-memory trail per pipeline call (no file path is passed to
``evaluate_gate``). The tools are annotated read-only, idempotent and closed-world.

Stdio hygiene. In stdio mode stdout carries JSON-RPC, so nothing here prints; diagnostics
use ``logging``, which :func:`main` points at stderr, and the FastMCP banner is disabled.
In streamable-http mode our code writes nothing to stdout either: uvicorn's default
logging config (access log on stdout) is replaced by ``log_config=None`` so its records
propagate to the redacted stderr root handler, and its access log is off.

Transports (Req 17.10). :func:`main` (``python -m aegis_procure.server``; the
``aegis-mcp`` script is added in task 21.4) runs ``stdio`` (default) or
``streamable-http``. See :func:`main` for the options, environment variables, bind
policy and exit codes. The HTTP transport has no authentication and is meant for a
client on the same machine (Amber); in strict air-gap mode it only binds to loopback.

Errors (Req 17.5). Every tool runs through one error-translation layer
(:func:`_run_tool`): any failure leaves the server as a FastMCP ``ToolError`` whose
message has the stable, machine-parseable form ``[AEGIS_ERROR code=<CODE>] <message>``
(:data:`ERROR_MESSAGE_RE` parses it; codes are :class:`ErrorCode`):

- ``INVALID_PACKAGE_NAME`` / ``PACKAGE_NOT_FOUND``: bad or unknown ``package``
  (:class:`PackageSelectionError`); the message lists the valid package names.
- ``PIPELINE_INPUT_MISSING``: a critical package or knowledge-base input is missing
  (``PipelineInputError``, ``FileNotFoundError``); paths are shown relative to the data
  root (``<data_root>/...``).
- ``PIPELINE_STAGE_FAILED``: the Validator Service or H-CAIL Gate stage raised
  (``PipelineStageError``); no partial result is returned because the safety boundary
  did not complete.
- ``AIRGAP_VIOLATION``: an ``AirGapViolationError`` anywhere in the exception chain; only
  the blocked host is reported. Strict mode is never relaxed and there is no cloud
  fallback.
- ``CONFIGURATION_ERROR``: invalid ``AEGIS_LLM_BACKEND`` or invalid ``AegisSettings``
  values (field names and reasons only, never the offending value).
- ``DATA_ERROR``: invalid package data (schedule, OEM catalog, units, element parameters,
  malformed JSON).
- ``INTERNAL_ERROR``: anything else, and a tool result that would contain a configured
  secret (fail closed). The client gets a generic message with a reference id; the
  details and traceback go to the stderr log only.

FastMCP still masks any exception that escapes this layer (``mask_error_details=True``)
and validates tool arguments itself.

Secret safety (Req 17.9). Every outgoing error message passes through
:func:`redact_text`, which removes configured secret values (``gemini_api_key`` /
``GEMINI_API_KEY``), Google API key shapes (``AIza...``), ``x-goog-api-key`` /
``Authorization`` / ``api_key`` values and ``key=``/``token=`` query parameters, and
replaces absolute filesystem paths outside the data root with ``<path>``. Successful
results are serialized and scanned for configured secret values and Google key shapes
before they are returned; a hit raises ``INTERNAL_ERROR`` instead of returning the result.
A logging filter applies the same redaction to the ``aegis_procure``, ``fastmcp`` and
``mcp`` loggers and to the root, ``fastmcp`` and ``aegis_procure`` handlers (tracebacks
are rendered into the redacted message text).

Air-gap (Req 17.8). Tools never bypass settings: ``AegisSettings`` is loaded per call and
strict-mode violations surface as ``AIRGAP_VIOLATION``. The air-gap posture (cloud
inference disabled under strict mode) is logged to stderr at startup and per call.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib.metadata
import json
import logging
import os
import re
import signal
import sys
import tempfile
import threading
import traceback
import uuid
from collections.abc import Awaitable, Callable, Iterable, Iterator, Sequence
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Final, Literal, TypeVar

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic_settings import SettingsError

from aegis_procure.config import (
    AegisSettings,
    AirGapViolationError,
    ModelRouter,
    enforce_airgap_guard,
    is_allowed_destination,
)
from aegis_procure.contracts import (
    AegisMode,
    BidLevelingReport,
    ComplianceReport,
    PrequalificationReport,
    ProcurementPipelineResult,
    ScheduleRiskReport,
)
from aegis_procure.pipeline import (
    PackageInputs,
    PipelineInputError,
    PipelineStageError,
    bid_values_from,
    prepare_manifest,
)
from aegis_procure.pipeline import (
    run_procurement_pipeline as _run_pipeline,
)
from aegis_procure.solvers.bid_accounting import IncompatibleUnitError
from aegis_procure.solvers.compliance_z3 import (
    IncompatibleDimensionError,
    UnsupportedUnitError,
)
from aegis_procure.specialists.bid_leveling_agent import (
    BID_LEVELING_TOOL_NAME,
    CWICR_DB_FILENAME,
    BidLevelingAgentInput,
    run_bid_leveling,
)
from aegis_procure.specialists.compliance_agent import (
    COMPLIANCE_TOOL_NAME,
    ComplianceAgentInput,
    run_compliance_audit,
)
from aegis_procure.specialists.llm_adapter import InferenceBackend, get_configured_backend
from aegis_procure.specialists.package_evidence import (
    AmbiguousElementParameterError,
    PackageManifest,
)
from aegis_procure.specialists.prequal_agent import (
    PREQUAL_TOOL_NAME,
    REGISTRY_FILENAME,
    PrequalAgentInput,
    run_prequalification,
)
from aegis_procure.specialists.risk_equivalents_agent import (
    OEM_CATALOG_FILENAME,
    RISK_TOOL_NAME,
    OemCatalogError,
    RiskAgentInput,
    ScheduleDataError,
    run_schedule_and_equivalents,
)

# Fixed name (not __name__): under ``python -m`` the module is ``__main__``, and the
# logger must stay in the ``aegis_procure`` namespace that install_log_redaction covers.
logger = logging.getLogger("aegis_procure.server")

__all__ = [
    "DATA_DIR_ENV_VAR",
    "DEFAULT_HTTP_HOST",
    "DEFAULT_HTTP_PATH",
    "DEFAULT_HTTP_PORT",
    "DEFAULT_TRANSPORT",
    "ERROR_MESSAGE_RE",
    "EXIT_BIND_REFUSED",
    "HOST_ENV_VAR",
    "PACKAGE_MARKER_FILENAME",
    "PIPELINE_TOOL_NAME",
    "PORT_ENV_VAR",
    "SERVER_NAME",
    "TOOL_NAMES",
    "TRANSPORTS",
    "TRANSPORT_ENV_VAR",
    "AegisToolError",
    "BidLevelingToolResult",
    "ComplianceToolResult",
    "ErrorCode",
    "PackageSelectionError",
    "PipelineToolResult",
    "PrequalificationToolResult",
    "ScheduleRiskToolResult",
    "data_root",
    "discover_package_names",
    "install_log_redaction",
    "main",
    "mcp",
    "redact_text",
]

# ---------------------------------------------------------------------------
# Names and constants
# ---------------------------------------------------------------------------

SERVER_NAME: Final = "aegis-procure-mcp"


def _package_version() -> str:
    """Installed ``aegis_procure`` version for MCP ``serverInfo`` (FastMCP's own otherwise)."""
    try:
        return importlib.metadata.version("aegis_procure")
    except importlib.metadata.PackageNotFoundError:
        return "0.1.0"


SERVER_VERSION: Final = _package_version()
PIPELINE_TOOL_NAME: Final = "run_procurement_pipeline"
TOOL_NAMES: Final[tuple[str, ...]] = (
    COMPLIANCE_TOOL_NAME,
    BID_LEVELING_TOOL_NAME,
    RISK_TOOL_NAME,
    PREQUAL_TOOL_NAME,
    PIPELINE_TOOL_NAME,
)
_REQUIRED_TOOL_NAMES: Final = (
    "audit_bim_and_submittal_compliance",
    "level_bids_and_clarify",
    "forecast_disruption_and_equivalents",
    "vet_vendor_prequalification",
    "run_procurement_pipeline",
)
if TOOL_NAMES != _REQUIRED_TOOL_NAMES:  # explicit check: survives python -O
    raise RuntimeError(f"specialist tool-name constants drifted from Req 17.1: {TOOL_NAMES}")

DATA_DIR_ENV_VAR: Final = "AEGIS_DATA_DIR"
PACKAGE_MARKER_FILENAME: Final = "schedule_cpm.json"
_DEFAULT_DATA_DIR: Final = Path(__file__).resolve().parents[2] / "data"
_PACKAGE_NAME_RE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")

UNGATED_GOVERNANCE: Final = "UNGATED_SPECIALIST_OUTPUT"
UNGATED_NOTE: Final = (
    "Specialist output only; not validated by the Validator Service nor gated by H-CAIL. "
    "Use run_procurement_pipeline for a governed result."
)

# ---------------------------------------------------------------------------
# Secret and path redaction (Req 17.9)
# ---------------------------------------------------------------------------

_REDACTED: Final = "[REDACTED]"
_PATH_PLACEHOLDER: Final = "<path>"
_DATA_ROOT_PLACEHOLDER: Final = "<data_root>"
_SECRET_ENV_VARS: Final = frozenset({"GEMINI_API_KEY"})
_MAX_ERROR_MESSAGE_CHARS: Final = 1000

# Secret values seen in loaded settings (e.g. from a .env file); env vars are read live.
_known_secrets: set[str] = set()

# Google API keys have a fixed, distinctive shape.
_GOOGLE_API_KEY_RE: Final = re.compile(r"AIza[0-9A-Za-z_\-]{20,}")
_SECRET_PATTERNS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    (_GOOGLE_API_KEY_RE, _REDACTED),
    # Header / field style: x-goog-api-key: v, 'Authorization': 'Bearer v', api_key=v.
    (
        re.compile(
            r"(?i)(x-goog-api-key|authorization|(?:gemini[_-]?)?api[_-]?key)"
            r"(['\"]?\s*[:=]\s*['\"]?)(?:bearer\s+)?[^\s'\",;&}\]]+"
        ),
        r"\1\2" + _REDACTED,
    ),
    # Query parameters: ?key=v, &token=v.
    (
        re.compile(r"(?i)([?&](?:key|api_?key|access_token|token)=)[^&\s'\"#]+"),
        r"\1" + _REDACTED,
    ),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/\-]+=*"), "Bearer " + _REDACTED),
)

# One path-segment character in free text, and a path-tail character (separators too).
_PATH_CHARS: Final = r"[^\s/\\'\"`<>|;,()\[\]{}]"
_PATH_TAIL_CHARS: Final = r"[^\s'\"`<>|;,()\[\]{}]"
# Absolute POSIX paths (optionally ~/...), not part of a URL, word or placeholder.
_POSIX_PATH_RE: Final = re.compile(
    r"(?<![\w.:/\\~>-])~?/" + _PATH_CHARS + r"+(?:/" + _PATH_CHARS + r"*)*"
)
_WINDOWS_PATH_RE: Final = re.compile(r"(?<!\w)[A-Za-z]:\\[^\s'\"`<>|;,]*")
_FILE_URL_RE: Final = re.compile(r"(?i)file://\S+")


def _remember_secret(value: str | None) -> None:
    if value and value.strip():
        _known_secrets.add(value.strip())


def _secret_values() -> tuple[str, ...]:
    """Configured secret values, longest first (so overlapping secrets redact fully)."""
    values = set(_known_secrets)
    for name, value in os.environ.items():
        if name.upper() in _SECRET_ENV_VARS and value.strip():
            values.add(value.strip())
    return tuple(sorted(values, key=len, reverse=True))


def _refresh_known_secrets() -> None:
    """Record ``gemini_api_key`` from settings (covers ``.env``); never raises."""
    # Invalid settings are not an error here; they surface per call as CONFIGURATION_ERROR.
    with contextlib.suppress(Exception):
        _remember_secret(AegisSettings().gemini_api_key)


def _prefix_re(prefix: str) -> re.Pattern[str]:
    """``prefix`` on a path boundary, plus the rest of that path (``rest`` group)."""
    return re.compile(
        re.escape(prefix) + r"(?P<rest>[/\\]" + _PATH_TAIL_CHARS + r"*)?(?!" + _PATH_CHARS + r")"
    )


def _path_forms(path: Path) -> set[str]:
    forms = {str(path)}
    with contextlib.suppress(OSError):
        forms.add(str(path.resolve()))
    return {f for f in forms if f and f != path.anchor and len(Path(f).parts) > 1}


def _redact_paths(text: str) -> str:
    """Show data-root paths as ``<data_root>/...``; replace other absolute paths."""
    try:
        roots = _path_forms(data_root())
    except Exception:
        roots = set()
    for root in sorted(roots, key=len, reverse=True):
        text = _prefix_re(root).sub(
            lambda m: _DATA_ROOT_PLACEHOLDER + (m.group("rest") or "").replace("\\", "/"), text
        )
    # Known host prefixes may contain spaces, which the generic pattern cannot span.
    host_prefixes: set[str] = set()
    for candidate in (
        _DEFAULT_DATA_DIR.parent,
        Path.home(),
        Path(sys.prefix),
        Path(tempfile.gettempdir()),
        Path.cwd(),
    ):
        host_prefixes |= _path_forms(candidate)
    for prefix in sorted(host_prefixes, key=len, reverse=True):
        text = _prefix_re(prefix).sub(_PATH_PLACEHOLDER, text)
    text = _FILE_URL_RE.sub(_PATH_PLACEHOLDER, text)
    text = _WINDOWS_PATH_RE.sub(_PATH_PLACEHOLDER, text)
    return _POSIX_PATH_RE.sub(_PATH_PLACEHOLDER, text)


def redact_text(text: str) -> str:
    """Remove secrets and host paths from ``text`` (error messages and log records)."""
    out = str(text)
    for secret in _secret_values():
        out = out.replace(secret, _REDACTED)
    for pattern, replacement in _SECRET_PATTERNS:
        out = pattern.sub(replacement, out)
    return _redact_paths(out)


def _contains_secret(text: str) -> bool:
    """True if ``text`` (serialized JSON) holds a configured secret or a Google key shape."""
    for secret in _secret_values():
        if secret in text or json.dumps(secret)[1:-1] in text:
            return True
    return _GOOGLE_API_KEY_RE.search(text) is not None


class _RedactingFilter(logging.Filter):
    """Rewrite a record as one redacted message (args merged, traceback rendered in)."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        if record.exc_info and record.exc_info[0] is not None:
            rendered = "".join(traceback.format_exception(*record.exc_info)).rstrip()
            message = f"{message}\n{rendered}"
        elif record.exc_text:
            message = f"{message}\n{record.exc_text}"
        if record.stack_info:
            message = f"{message}\n{record.stack_info}"
        record.msg = redact_text(message)
        record.args = None
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        return True


_LOG_NAMESPACES: Final = ("aegis_procure", "fastmcp", "mcp")
_REDACTING_FILTER: Final = _RedactingFilter()


def install_log_redaction() -> None:
    """Attach the redacting filter (idempotent).

    Logger-level filters see every record created on the ``aegis_procure``, ``fastmcp``
    and ``mcp`` loggers that exist now; handler-level filters on the root, ``fastmcp`` and
    ``aegis_procure`` handlers cover loggers created later. Called at import, in
    :func:`main` after logging is configured, and at the start of every tool call."""

    def add(target: logging.Filterer) -> None:
        if _REDACTING_FILTER not in target.filters:
            target.addFilter(_REDACTING_FILTER)

    loggers = {logging.getLogger(name) for name in _LOG_NAMESPACES}
    loggers |= {
        lg
        for name, lg in list(logging.root.manager.loggerDict.items())
        if isinstance(lg, logging.Logger) and name.split(".", 1)[0] in _LOG_NAMESPACES
    }
    for lg in loggers:
        add(lg)
    for lg in (logging.getLogger(), *loggers):
        for handler in lg.handlers:
            add(handler)


# ---------------------------------------------------------------------------
# Structured tool errors (Req 17.5)
# ---------------------------------------------------------------------------


class ErrorCode(StrEnum):
    """Stable error codes carried in every tool error message."""

    INVALID_PACKAGE_NAME = "INVALID_PACKAGE_NAME"
    PACKAGE_NOT_FOUND = "PACKAGE_NOT_FOUND"
    PIPELINE_INPUT_MISSING = "PIPELINE_INPUT_MISSING"
    PIPELINE_STAGE_FAILED = "PIPELINE_STAGE_FAILED"
    AIRGAP_VIOLATION = "AIRGAP_VIOLATION"
    CONFIGURATION_ERROR = "CONFIGURATION_ERROR"
    DATA_ERROR = "DATA_ERROR"
    INTERNAL_ERROR = "INTERNAL_ERROR"


ERROR_MESSAGE_RE: Final = re.compile(
    r"\[AEGIS_ERROR code=(?P<code>[A-Z_]+)\] (?P<message>.*)", re.DOTALL
)


def _format_error(code: ErrorCode, message: str) -> str:
    text = redact_text(message)
    if len(text) > _MAX_ERROR_MESSAGE_CHARS:
        text = text[: _MAX_ERROR_MESSAGE_CHARS - 3] + "..."
    return f"[AEGIS_ERROR code={code.value}] {text}"


class AegisToolError(ToolError):
    """A ``ToolError`` whose message is ``[AEGIS_ERROR code=<CODE>] <redacted message>``."""

    def __init__(self, code: ErrorCode, message: str) -> None:
        self.code = code
        super().__init__(_format_error(code, message))


class _ConfigurationError(RuntimeError):
    """Invalid ``AegisSettings`` or ``AEGIS_LLM_BACKEND``; the message holds no values."""


class _ResultSecretLeakError(RuntimeError):
    """A serialized tool result contained a configured secret (fail closed)."""


_DATA_ERROR_TYPES: Final[tuple[type[BaseException], ...]] = (
    ScheduleDataError,
    OemCatalogError,
    AmbiguousElementParameterError,
    IncompatibleUnitError,
    UnsupportedUnitError,
    IncompatibleDimensionError,
    json.JSONDecodeError,
)


def _chain(exc: BaseException) -> Iterable[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _airgap_violation_in(exc: BaseException) -> AirGapViolationError | None:
    return next((e for e in _chain(exc) if isinstance(e, AirGapViolationError)), None)


def _settings_error_text(exc: ValidationError) -> str:
    problems = "; ".join(
        f"{'.'.join(str(p) for p in err['loc']).upper() or 'settings'} - {err['msg']}"
        for err in exc.errors(include_url=False, include_context=False, include_input=False)
    )
    return f"Invalid AEGIS settings: {problems}"


def _translate_error(tool_name: str, exc: Exception) -> AegisToolError:
    """Map a tool failure to an :class:`AegisToolError` and log it (redacted) to stderr."""
    if isinstance(exc, AegisToolError):
        logger.warning("tool %s: %s", tool_name, exc)
        return exc
    violation = _airgap_violation_in(exc)
    if violation is not None:
        error = AegisToolError(
            ErrorCode.AIRGAP_VIOLATION,
            f"Strict air-gap mode is enforced: outbound connection to host "
            f"'{violation.destination}' was blocked. The call was stopped; strict mode was "
            "not relaxed and no cloud fallback was attempted.",
        )
        logger.error("tool %s: %s", tool_name, error)
        return error
    if isinstance(exc, PipelineStageError):
        cause = type(exc.__cause__).__name__ if exc.__cause__ is not None else "error"
        error = AegisToolError(
            ErrorCode.PIPELINE_STAGE_FAILED,
            f"Pipeline stage '{exc.stage.value}' failed ({cause}). Partial results are not "
            "returned because the Validator Service / H-CAIL Gate safety boundary did not "
            "complete. Details are in the server log.",
        )
        logger.error("tool %s: %s", tool_name, error, exc_info=exc)
        return error
    if isinstance(exc, PipelineInputError):
        code, message = ErrorCode.PIPELINE_INPUT_MISSING, f"Missing pipeline input: {exc}"
    elif isinstance(exc, FileNotFoundError):
        missing = exc.filename if exc.filename is not None else exc
        code, message = ErrorCode.PIPELINE_INPUT_MISSING, f"Required input not found: {missing}"
    elif isinstance(exc, _ConfigurationError):
        code, message = ErrorCode.CONFIGURATION_ERROR, str(exc)
    elif isinstance(exc, _DATA_ERROR_TYPES):
        code, message = ErrorCode.DATA_ERROR, f"Invalid package data ({type(exc).__name__}): {exc}"
    else:
        ref = uuid.uuid4().hex[:12]
        error = AegisToolError(
            ErrorCode.INTERNAL_ERROR,
            f"Internal error in tool '{tool_name}' (ref={ref}); details are in the server log.",
        )
        if isinstance(exc, _ResultSecretLeakError):
            logger.error("tool %s (ref=%s): result withheld: %s", tool_name, ref, exc)
        else:
            logger.error("tool %s (ref=%s): unexpected error", tool_name, ref, exc_info=exc)
        return error
    error = AegisToolError(code, message)
    logger.warning("tool %s: %s", tool_name, error)
    return error


def _log_airgap_posture(settings: AegisSettings, *, level: int) -> None:
    """Log (stderr) what the air-gap settings mean for this process or call."""
    if settings.aegis_airgap_strict:
        logger.log(
            level,
            "strict air-gap mode (AEGIS_MODE=%s, AEGIS_AIRGAP_STRICT=1): cloud inference is "
            "disabled and non-localhost network access is blocked during tool calls",
            settings.aegis_mode.value,
        )
        if settings.aegis_mode is not AegisMode.AIRGAPPED:
            logger.log(
                level,
                "AEGIS_MODE=%s requests cloud models, but strict mode blocks them; such calls "
                "fail with AIRGAP_VIOLATION",
                settings.aegis_mode.value,
            )
    else:
        logger.warning(
            "AEGIS_AIRGAP_STRICT is off (AEGIS_MODE=%s): the network guard is not enforced",
            settings.aegis_mode.value,
        )


# ---------------------------------------------------------------------------
# Response models (local; they embed the frozen Spec 1 contracts unchanged)
# ---------------------------------------------------------------------------


class _ToolResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class _SpecialistToolResult(_ToolResult):
    package_id: str = Field(description="Package directory name the tool ran on.")
    governance: Literal["UNGATED_SPECIALIST_OUTPUT"] = Field(
        default=UNGATED_GOVERNANCE,
        description="Always UNGATED_SPECIALIST_OUTPUT: no Validator Service, no H-CAIL gate.",
    )
    note: str = Field(default=UNGATED_NOTE, description="Governance note for the caller.")


class ComplianceToolResult(_SpecialistToolResult):
    report: ComplianceReport = Field(description="Spec 1 ComplianceReport (five-state verdicts).")


class BidLevelingToolResult(_SpecialistToolResult):
    report: BidLevelingReport = Field(description="Spec 1 BidLevelingReport with CNP traces.")


class ScheduleRiskToolResult(_SpecialistToolResult):
    report: ScheduleRiskReport = Field(
        description="Spec 1 ScheduleRiskReport (P50/P80/P95, LD exposure, OEM equivalents)."
    )


class PrequalificationToolResult(_SpecialistToolResult):
    report: PrequalificationReport = Field(description="Spec 1 PrequalificationReport.")


class PipelineToolResult(_ToolResult):
    result: ProcurementPipelineResult = Field(
        description="Spec 1 ProcurementPipelineResult: validated reports and H-CAIL decision."
    )
    summary: dict[str, Any] = Field(
        description=(
            "PipelineRun.to_summary(): stage statuses, gate decision, validation and "
            "telemetry flags (no report bodies, no secrets)."
        )
    )


# ---------------------------------------------------------------------------
# Package resolution (the only name -> path mapping; generic, Req 17.4, 17.6)
# ---------------------------------------------------------------------------


class PackageSelectionError(AegisToolError):
    """The ``package`` argument does not name a discovered package
    (``INVALID_PACKAGE_NAME`` or ``PACKAGE_NOT_FOUND``)."""


def data_root() -> Path:
    """``$AEGIS_DATA_DIR`` if set and non-blank, else the repository ``data/`` directory."""
    raw = os.environ.get(DATA_DIR_ENV_VAR, "").strip()
    return Path(raw).expanduser().resolve() if raw else _DEFAULT_DATA_DIR


def discover_package_names(root: Path | None = None) -> tuple[str, ...]:
    """Sorted names of the subdirectories of ``root`` holding a ``schedule_cpm.json``.

    A subdirectory whose real path is not directly inside ``root`` (a symlink pointing
    elsewhere) is not a package."""
    base = data_root() if root is None else root
    if not base.is_dir():
        return ()
    real_base = base.resolve()
    return tuple(
        sorted(
            p.name
            for p in base.iterdir()
            if p.is_dir()
            and _PACKAGE_NAME_RE.fullmatch(p.name)
            and p.resolve().parent == real_base
            and (p / PACKAGE_MARKER_FILENAME).is_file()
        )
    )


def _valid_names_text(names: tuple[str, ...]) -> str:
    return ", ".join(names) if names else "(none found in the data directory)"


def _resolve_package(package: str) -> PackageInputs:
    """Map a package name to ``PackageInputs`` (path-traversal safe, discovered per call)."""
    root = data_root()
    names = discover_package_names(root)
    if (
        not isinstance(package, str)
        or not _PACKAGE_NAME_RE.fullmatch(package)
        or package in {".", ".."}
    ):
        raise PackageSelectionError(
            ErrorCode.INVALID_PACKAGE_NAME,
            "Invalid package selection: expected a package directory name "
            f"(letters, digits, '.', '_', '-'). Valid packages: {_valid_names_text(names)}",
        )
    if package not in names:
        raise PackageSelectionError(
            ErrorCode.PACKAGE_NOT_FOUND,
            f"Unknown package {package!r}. Valid packages: {_valid_names_text(names)}",
        )
    package_dir = (root / package).resolve()
    if package_dir.parent != root.resolve():  # defence in depth; discovery already checks
        raise PackageSelectionError(
            ErrorCode.INVALID_PACKAGE_NAME,
            f"Package {package!r} does not resolve inside the data directory. "
            f"Valid packages: {_valid_names_text(names)}",
        )
    return PackageInputs(package_id=package, package_dir=package_dir, knowledge_base_dir=root)


# ---------------------------------------------------------------------------
# Per-call execution context
# ---------------------------------------------------------------------------


_EXECUTION_LOCK = asyncio.Lock()
_T = TypeVar("_T")


class _CallContext:
    """Settings, router and backend loaded fresh for one tool call (Req 17.8)."""

    def __init__(self, inputs: PackageInputs) -> None:
        self.inputs = inputs
        try:
            self.settings = AegisSettings()
        except ValidationError as exc:
            raise _ConfigurationError(_settings_error_text(exc)) from exc
        except SettingsError as exc:
            raise _ConfigurationError(f"Invalid AEGIS settings: {exc}") from exc
        _remember_secret(self.settings.gemini_api_key)
        _log_airgap_posture(self.settings, level=logging.INFO)
        self.router = ModelRouter(self.settings)
        try:
            self.backend: InferenceBackend = get_configured_backend()
        except ValueError as exc:  # unknown AEGIS_LLM_BACKEND; never falls back
            raise _ConfigurationError(str(exc)) from exc

    def common(self, manifest: PackageManifest) -> dict[str, Any]:
        return {
            "package_id": self.inputs.package_id,
            "settings": self.settings,
            "router": self.router,
            "manifest": manifest,
            "backend": self.backend,
        }


def _now() -> datetime:
    return datetime.now(UTC)


def _guard_result(result: BaseModel) -> None:
    """Fail closed if the serialized result contains a configured secret (Req 17.9)."""
    if _contains_secret(result.model_dump_json()):
        raise _ResultSecretLeakError(
            f"{type(result).__name__} contained a configured secret or API key"
        )


async def _run_tool(
    tool_name: str, package: str, body: Callable[[_CallContext], Awaitable[_T]]
) -> _T:
    """The single error-translation layer shared by all five tools.

    Resolves the package, runs ``body`` with a fresh call context (one call at a time),
    scans the result for secrets, and turns any failure into an :class:`AegisToolError`.
    """
    install_log_redaction()
    _refresh_known_secrets()
    try:
        inputs = _resolve_package(package)
        async with _EXECUTION_LOCK:
            ctx = _CallContext(inputs)
            result = await body(ctx)
        if isinstance(result, BaseModel):
            _guard_result(result)
        return result
    except Exception as exc:  # CancelledError (BaseException) propagates untouched
        raise _translate_error(tool_name, exc) from None


async def _specialist(ctx: _CallContext, run: Callable[[PackageManifest], Awaitable[_T]]) -> _T:
    """Discover the package (same preflight as the pipeline), then run under the guard."""
    manifest = prepare_manifest(ctx.inputs, ctx.settings)
    with enforce_airgap_guard(ctx.settings):
        return await run(manifest)


# ---------------------------------------------------------------------------
# Server and tools
# ---------------------------------------------------------------------------

_SERVER_INSTRUCTIONS: Final = (
    "AEGIS-PROCURE: air-gapped, deterministic construction procurement verification. "
    "Every tool takes one required argument, `package`: a package directory name under the "
    "data directory. Calculations, unit conversions, compliance proofs, bid accounting, "
    "Monte Carlo schedule risk and liquidated-damages exposure are computed by "
    "deterministic solvers, never by a language model; models only extract and draft. "
    "The four specialist tools return ungated specialist output. run_procurement_pipeline "
    "runs the fixed six-stage pipeline (compliance, bid leveling and CNP, schedule risk and "
    "equivalents, prequalification, Validator Service, H-CAIL gate) and returns a "
    "recommendation that always requires human approval; no tool authorizes an award."
)

_COMMON_TOOL_TEXT: Final = (
    " Arithmetic, unit conversions, inequalities, cost accounting and simulations run in "
    "deterministic solvers; any language model only extracts or drafts text. Every finding "
    "cites its source (doc_id, page_no, row_idx, bbox, ifc_guid, cwicr_id or oem_sku). "
    "Results are recommendations that require human approval. With AEGIS_AIRGAP_STRICT=1 "
    "all non-localhost network access is blocked during the call. Read-only: nothing is "
    "written."
)
_UNGATED_TOOL_TEXT: Final = (
    " Ungated specialist output: not checked by the Validator Service nor gated by H-CAIL; "
    "use run_procurement_pipeline for a governed result."
)

_ANNOTATIONS: Final = ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False
)


def _package_param_description() -> str:
    names = discover_package_names()
    return (
        "Package directory name under the data directory (AEGIS_DATA_DIR or the repository "
        "data/ folder); any subdirectory containing schedule_cpm.json. Packages found at "
        f"server start: {_valid_names_text(names)}."
    )


PackageArg = Annotated[str, Field(description=_package_param_description())]

mcp: FastMCP = FastMCP(
    name=SERVER_NAME,
    version=SERVER_VERSION,
    instructions=_SERVER_INSTRUCTIONS,
    mask_error_details=True,
    strict_input_validation=True,
)


@mcp.tool(
    name=COMPLIANCE_TOOL_NAME,
    title="Audit BIM and submittal compliance",
    description=(
        "Audit vendor submittals and the latest IFC model revision against the governing "
        "specification and RFI requirements for one package. Precedence is resolved by the "
        "precedence solver and each clause verdict (PASS, FAIL, ALERT, MANUAL_CHECK, NA) is "
        "proven by the compliance solver; IFC revision changes keep their IFC GUIDs."
        + _COMMON_TOOL_TEXT
        + _UNGATED_TOOL_TEXT
    ),
    annotations=_ANNOTATIONS,
)
async def audit_bim_and_submittal_compliance(package: PackageArg) -> ComplianceToolResult:
    async def body(ctx: _CallContext) -> ComplianceToolResult:
        result = await _specialist(
            ctx,
            lambda m: run_compliance_audit(ComplianceAgentInput(**ctx.common(m)), now=_now),
        )
        return ComplianceToolResult(package_id=ctx.inputs.package_id, report=result.report)

    return await _run_tool(COMPLIANCE_TOOL_NAME, package, body)


@mcp.tool(
    name=BID_LEVELING_TOOL_NAME,
    title="Level bids and clarify",
    description=(
        "Level every vendor bid for one package against the owner Bid Form and IFC "
        "quantities: CWICR-grounded plug costs for excluded or missing scope, true landed "
        "cost by the bid accounting solver, and at most two rounds of Contract Net "
        "clarification (cfp, propose, refine) for ambiguous lines. Unresolved prices stay "
        "unresolved; none is guessed." + _COMMON_TOOL_TEXT + _UNGATED_TOOL_TEXT
    ),
    annotations=_ANNOTATIONS,
)
async def level_bids_and_clarify(package: PackageArg) -> BidLevelingToolResult:
    async def body(ctx: _CallContext) -> BidLevelingToolResult:
        cwicr_db = ctx.inputs.knowledge_base_path(CWICR_DB_FILENAME)
        result = await _specialist(
            ctx,
            lambda m: run_bid_leveling(
                BidLevelingAgentInput(**ctx.common(m), cwicr_db_path=cwicr_db), now=_now
            ),
        )
        return BidLevelingToolResult(package_id=ctx.inputs.package_id, report=result.report)

    return await _run_tool(BID_LEVELING_TOOL_NAME, package, body)


@mcp.tool(
    name=RISK_TOOL_NAME,
    title="Forecast disruption and equivalents",
    description=(
        "Forecast supplier lead-time disruption for one package: a fixed-seed 5,000-trial "
        "Monte Carlo simulation over the affected BOM/CPM subgraph gives P50/P80/P95 slip "
        "and LD exposure = max(0, P80 slip days) x LD per day. For at-risk vendors, lists "
        "OEM equivalents from the grounded local catalog that satisfy the governing "
        "requirements (derived by the compliance extraction and precedence solver)."
        + _COMMON_TOOL_TEXT
        + _UNGATED_TOOL_TEXT
    ),
    annotations=_ANNOTATIONS,
)
async def forecast_disruption_and_equivalents(
    package: PackageArg,
) -> ScheduleRiskToolResult:
    async def body(ctx: _CallContext) -> ScheduleRiskToolResult:
        catalog = ctx.inputs.knowledge_base_path(OEM_CATALOG_FILENAME)
        # No governing_requirements: the agent runs the compliance extraction and
        # precedence itself (documented RiskAgentInput behaviour).
        result = await _specialist(
            ctx,
            lambda m: run_schedule_and_equivalents(
                RiskAgentInput(**ctx.common(m), oem_catalog_path=catalog), now=_now()
            ),
        )
        return ScheduleRiskToolResult(package_id=ctx.inputs.package_id, report=result.report)

    return await _run_tool(RISK_TOOL_NAME, package, body)


@mcp.tool(
    name=PREQUAL_TOOL_NAME,
    title="Vet vendor prequalification",
    description=(
        "Score every quoting vendor of one package from the local prequalification "
        "registry (financial, safety, capacity, bonding and claims evidence) with the "
        "deterministic prequalification scorer; missing or conflicting evidence yields "
        "ALERT or MANUAL_CHECK, never a guessed score. Bid values come from bid leveling "
        "(true landed cost), as in the full pipeline." + _COMMON_TOOL_TEXT + _UNGATED_TOOL_TEXT
    ),
    annotations=_ANNOTATIONS,
)
async def vet_vendor_prequalification(package: PackageArg) -> PrequalificationToolResult:
    async def body(ctx: _CallContext) -> PrequalificationToolResult:
        cwicr_db = ctx.inputs.knowledge_base_path(CWICR_DB_FILENAME)
        registry = ctx.inputs.knowledge_base_path(REGISTRY_FILENAME)

        async def run(manifest: PackageManifest) -> Any:
            # Bid leveling first so bid values match the pipeline's stage-4 hand-off.
            bids = await run_bid_leveling(
                BidLevelingAgentInput(**ctx.common(manifest), cwicr_db_path=cwicr_db), now=_now
            )
            return await run_prequalification(
                PrequalAgentInput(
                    **ctx.common(manifest),
                    registry_path=registry,
                    bid_values_usd=bid_values_from(bids),
                ),
                now=_now,
            )

        result = await _specialist(ctx, run)
        return PrequalificationToolResult(package_id=ctx.inputs.package_id, report=result.report)

    return await _run_tool(PREQUAL_TOOL_NAME, package, body)


@mcp.tool(
    name=PIPELINE_TOOL_NAME,
    title="Run procurement pipeline",
    description=(
        "Run the fixed six-stage ARCHER pipeline for one package: compliance, bid leveling "
        "and CNP, schedule risk and equivalents, vendor prequalification, then the Validator "
        "Service (citation and consistency checks, downgrades) and the H-CAIL gate. Returns "
        "the validated ProcurementPipelineResult and a run summary (stage statuses, gate "
        "decision, telemetry). The gate decision is RECOMMEND_AWARD, "
        "HOLD_FOR_CLARIFICATION or ESCALATE_MANUAL_CHECK and always requires human "
        "approval; it is never an award. The H-CAIL audit trail is in memory for this call."
        + _COMMON_TOOL_TEXT
    ),
    annotations=_ANNOTATIONS,
)
async def run_procurement_pipeline(package: PackageArg) -> PipelineToolResult:
    async def body(ctx: _CallContext) -> PipelineToolResult:
        run = await _run_pipeline(
            ctx.inputs, ctx.settings, router=ctx.router, backend=ctx.backend, now=_now
        )
        return PipelineToolResult(result=run.result, summary=run.to_summary())

    return await _run_tool(PIPELINE_TOOL_NAME, package, body)


# ---------------------------------------------------------------------------
# Entry point: transport selection (Req 17.10). The CLI script is task 21.4.
# ---------------------------------------------------------------------------

TRANSPORT_ENV_VAR: Final = "AEGIS_MCP_TRANSPORT"
HOST_ENV_VAR: Final = "AEGIS_MCP_HOST"
PORT_ENV_VAR: Final = "AEGIS_MCP_PORT"
TRANSPORTS: Final[tuple[str, ...]] = ("stdio", "streamable-http")
DEFAULT_TRANSPORT: Final = "stdio"
DEFAULT_HTTP_HOST: Final = "127.0.0.1"
# 8765 rather than FastMCP's 8000, which commonly collides with local dev servers.
DEFAULT_HTTP_PORT: Final = 8765
DEFAULT_HTTP_PATH: Final = "/mcp"

EXIT_USAGE: Final = 2  # argparse's own exit status for invalid options
EXIT_BIND_REFUSED: Final = 3

_PROG: Final = "aegis-mcp"
# uvicorn options for streamable-http: no logging config of its own (its default sends
# the access log to stdout), so its records propagate to the redacted stderr handler.
_UVICORN_CONFIG: Final[dict[str, Any]] = {
    "log_config": None,
    "log_level": "warning",
    "access_log": False,
}


def _env_default(name: str, fallback: str) -> str:
    raw = os.environ.get(name, "").strip()
    return raw or fallback


def _port(value: str) -> int:
    try:
        port = int(value, 10)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"invalid port {value!r}: expected 1-65535") from None
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"invalid port {port}: expected 1-65535")
    return port


def _http_path(value: str) -> str:
    if not value.startswith("/") or any(c.isspace() for c in value) or "?" in value:
        raise argparse.ArgumentTypeError(
            f"invalid path {value!r}: expected an absolute URL path such as /mcp"
        )
    return value


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=_PROG,
        description=(
            "AEGIS-PROCURE MCP server. stdio (default) is for a client that launches the "
            "server as a child process; streamable-http serves one local HTTP endpoint "
            "without authentication, intended for a client on the same machine."
        ),
    )
    parser.add_argument(
        "--transport",
        default=_env_default(TRANSPORT_ENV_VAR, DEFAULT_TRANSPORT),
        help=f"one of {', '.join(TRANSPORTS)} (env {TRANSPORT_ENV_VAR}; "
        f"default {DEFAULT_TRANSPORT})",
    )
    parser.add_argument(
        "--host",
        default=_env_default(HOST_ENV_VAR, DEFAULT_HTTP_HOST),
        help=f"streamable-http bind host (env {HOST_ENV_VAR}; default {DEFAULT_HTTP_HOST}); "
        "strict air-gap mode only allows 127.0.0.1, ::1 or localhost",
    )
    parser.add_argument(
        "--port",
        default=_env_default(PORT_ENV_VAR, str(DEFAULT_HTTP_PORT)),
        type=_port,
        help=f"streamable-http port (env {PORT_ENV_VAR}; default {DEFAULT_HTTP_PORT})",
    )
    parser.add_argument(
        "--path",
        default=DEFAULT_HTTP_PATH,
        type=_http_path,
        help=f"streamable-http endpoint path (default {DEFAULT_HTTP_PATH})",
    )
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="non-strict mode only: allow binding streamable-http to a non-loopback host "
        "(no authentication is provided; never allowed under AEGIS_AIRGAP_STRICT=1)",
    )
    return parser


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = _build_arg_parser()
    args = parser.parse_args(None if argv is None else list(argv))
    # argparse does not check env-derived defaults against choices; check explicitly.
    transport = str(args.transport).strip().lower()
    if transport not in TRANSPORTS:
        parser.error(
            f"invalid transport {args.transport!r} (from --transport or {TRANSPORT_ENV_VAR}): "
            f"choose from {', '.join(TRANSPORTS)}"
        )
    args.transport = transport
    args.host = str(args.host).strip()
    if not args.host:
        parser.error("invalid host: must not be empty")
    return args


def _strict_airgap_for_bind() -> bool:
    """Strict-mode flag for the bind decision; unreadable settings fail closed (strict)."""
    try:
        return AegisSettings().aegis_airgap_strict
    except (ValidationError, SettingsError):
        return True


def _check_http_bind(host: str, *, allow_remote: bool) -> str | None:
    """Return a refusal message, or None if binding streamable-http to ``host`` is allowed."""
    if is_allowed_destination(host):
        return None
    if _strict_airgap_for_bind():
        return (
            f"refusing to bind streamable-http to non-loopback host {host!r}: strict air-gap "
            "mode (AEGIS_AIRGAP_STRICT=1, or settings unreadable) only allows 127.0.0.1, "
            "::1 or localhost. --allow-remote does not override strict mode."
        )
    if not allow_remote:
        return (
            f"refusing to bind streamable-http to non-loopback host {host!r} without "
            "--allow-remote. The HTTP transport has no authentication; it is intended for a "
            "client on the same machine."
        )
    logger.warning(
        "binding streamable-http to non-loopback host %r (--allow-remote, strict air-gap "
        "mode off): the endpoint has NO authentication and is reachable from the network",
        host,
    )
    return None


@contextlib.contextmanager
def _sigterm_as_keyboard_interrupt() -> Iterator[None]:
    """Treat SIGTERM like Ctrl-C so ``terminate()`` shuts down cleanly with exit 0.

    Only installed on the main thread and only over the default handler (an embedding
    application's own handler is left alone); restored on exit. uvicorn swaps in its own
    handlers while serving and re-raises a captured signal after its graceful shutdown,
    which then reaches this handler."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.getsignal(signal.SIGTERM)
    if previous is not signal.SIG_DFL:
        yield
        return
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def _configure_logging() -> None:
    """Send this package's logs to stderr only (stdout is the stdio JSON-RPC channel)."""
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            stream=sys.stderr,
            level=logging.WARNING,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )


def _log_startup_posture() -> None:
    """Startup air-gap sanity check (stderr only); invalid settings are reported, not fatal:
    every tool call then fails with CONFIGURATION_ERROR."""
    try:
        settings = AegisSettings()
    except (ValidationError, SettingsError) as exc:
        detail = _settings_error_text(exc) if isinstance(exc, ValidationError) else str(exc)
        logger.error("startup: %s", detail)
        return
    _remember_secret(settings.gemini_api_key)
    _log_airgap_posture(settings, level=logging.WARNING)


def main(argv: Sequence[str] | None = None) -> None:
    """Run the MCP server over ``stdio`` or ``streamable-http`` (Req 17.10).

    Options (``argv`` defaults to ``sys.argv[1:]``):

    - ``--transport {stdio,streamable-http}``: env ``AEGIS_MCP_TRANSPORT``, else ``stdio``.
    - ``--host``: env ``AEGIS_MCP_HOST``, else ``127.0.0.1``.
    - ``--port``: env ``AEGIS_MCP_PORT``, else ``8765`` (1-65535).
    - ``--path``: endpoint path, default ``/mcp`` (URL ``http://<host>:<port>/mcp``).
    - ``--allow-remote``: see the bind policy.

    ``--host``/``--port``/``--path``/``--allow-remote`` only apply to streamable-http.

    Bind policy (steering C.1, Req 17.8). Loopback hosts (``127.0.0.1``, ``::1``,
    ``localhost``, as accepted by ``is_allowed_destination``) are always allowed. Under
    strict air-gap mode (``AEGIS_AIRGAP_STRICT=1``, the default, or settings that cannot be
    loaded) any other host is refused, even with ``--allow-remote``. With strict mode off,
    a non-loopback host needs ``--allow-remote`` and is logged as a warning. There is no
    authentication: the HTTP transport is for a client on the same machine. FastMCP's
    Host/Origin guard is enabled (``host_origin_protection="auto"``), which validates the
    Host and Origin headers for loopback binds (DNS-rebinding protection).

    Output. Logging goes to stderr only, with the redaction filter installed before any
    other step; the air-gap posture is logged at startup; the FastMCP banner is off. Only
    argparse writes elsewhere: ``--help`` prints usage to stdout when explicitly asked
    for (argparse default; the server does not start), usage errors go to stderr.

    Shutdown. Ctrl-C (``KeyboardInterrupt``) and SIGTERM end the process with exit 0 and a
    one-line stderr note; in stdio mode, EOF on stdin ends the session and the process.

    Exit codes: 0 normal shutdown, 2 invalid options (argparse), 3 bind refused.
    """
    install_log_redaction()
    _configure_logging()
    install_log_redaction()
    args = _parse_args(argv)
    _log_startup_posture()

    transport: Literal["stdio", "streamable-http"] = "stdio"
    transport_kwargs: dict[str, Any] = {}
    if args.transport == "streamable-http":
        transport = "streamable-http"
        refusal = _check_http_bind(args.host, allow_remote=args.allow_remote)
        if refusal is not None:
            logger.error("startup: %s", refusal)
            sys.stderr.write(f"{_PROG}: error: {refusal}\n")
            sys.stderr.flush()
            raise SystemExit(EXIT_BIND_REFUSED)
        transport_kwargs = {
            "host": args.host,
            "port": args.port,
            "path": args.path,
            "host_origin_protection": "auto",
            "uvicorn_config": dict(_UVICORN_CONFIG),
        }
        logger.warning(
            "serving MCP over streamable-http on %s:%d%s (no authentication; local use only)",
            args.host,
            args.port,
            args.path,
        )
    else:
        logger.info("serving MCP over stdio")

    try:
        with _sigterm_as_keyboard_interrupt():
            mcp.run(transport=transport, show_banner=False, **transport_kwargs)
    except KeyboardInterrupt:
        sys.stderr.write(f"{_PROG}: interrupted, shutting down\n")
        sys.stderr.flush()
        return


# Redact from the first record on, also for in-process (in-memory client) use.
_refresh_known_secrets()
install_log_redaction()


if __name__ == "__main__":
    main()
