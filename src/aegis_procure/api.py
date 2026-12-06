"""AEGIS-PROCURE Control Plane API (FastAPI) with the MCP server mounted at ``/mcp``.

Layout (later tasks add routes to :data:`router` and helpers to the marked sections):

1. Configuration (CORS origins, ``ConfigurationError``)
2. Request and response models
3. Errors (``ApiError`` and the exception handlers)
4. Request-id middleware
5. Dependencies (accessors for ``app.state``)
6. Routes (``router`` with prefix ``/api``)
7. Application factory (``create_app``) and the production ``app``

Importing this module never opens the run-store database. No LLM SDK is imported here;
inference stays in ``specialists/llm_adapter.py``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import sys
import time
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Final, Literal
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError
from pydantic_settings import SettingsError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from aegis_procure import server
from aegis_procure.config import AegisSettings, AirGapViolationError, is_allowed_destination
from aegis_procure.contracts import AegisMode
from aegis_procure.pipeline import (
    STAGE_ORDER,
    PackageInputs,
    PipelineInputError,
    PipelineRun,
    PipelineStageError,
    StageExecutionStatus,
    StageName,
    run_procurement_pipeline,
)
from aegis_procure.run_store import (
    AuditChainInvalidError,
    InvalidTransitionError,
    NewRun,
    RunNotFoundError,
    RunRecord,
    RunStore,
    RunStoreError,
    RunValidationError,
)
from aegis_procure.services.hcail_gate import AuthorizationState, HcailAuditTrail
from aegis_procure.specialists.llm_adapter import (
    InferenceBackend,
    InferenceBackendError,
    get_configured_backend,
)
from aegis_procure.specialists.package_evidence import PackageManifest, discover_package

logger = logging.getLogger("aegis_procure.api")

__all__ = [
    "CORS_ORIGINS_ENV_VAR",
    "DEFAULT_CORS_ORIGINS",
    "REQUEST_ID_HEADER",
    "ApiError",
    "AuditEventOut",
    "ConfigurationError",
    "ErrorBody",
    "FinalAuthorizationRequest",
    "GateStatus",
    "HumanDecisionRequest",
    "PipelineExecution",
    "PipelineRunRequest",
    "PreparedRun",
    "RunDetailOut",
    "RunSummaryOut",
    "app",
    "create_app",
    "execute_pipeline",
    "main",
    "parse_cors_origins",
    "prepare_pipeline_run",
    "router",
    "run_pipeline_service",
]

# ---------------------------------------------------------------------------
# 1. Configuration
# ---------------------------------------------------------------------------

CORS_ORIGINS_ENV_VAR: Final = "AEGIS_CORS_ORIGINS"
DEFAULT_CORS_ORIGINS: Final[tuple[str, ...]] = (
    "http://localhost:5173",
    "http://127.0.0.1:5173",
)
CORS_METHODS: Final[tuple[str, ...]] = ("GET", "POST")
REQUEST_ID_HEADER: Final = "X-Request-ID"
_REQUEST_ID_RE: Final = re.compile(r"[A-Za-z0-9._-]{1,64}")
PACKAGE_NAME_RE: Final = server._PACKAGE_NAME_RE  # one name rule shared with the MCP server


class ConfigurationError(RuntimeError):
    """Invalid API configuration (for example ``AEGIS_CORS_ORIGINS``). Raised at startup."""


def _validate_origin(origin: str) -> str:
    """Return ``origin`` normalised (no trailing slash) or raise ``ConfigurationError``."""
    text = origin.strip()
    if not text:
        raise ConfigurationError(f"{CORS_ORIGINS_ENV_VAR} contains an empty entry.")
    if "*" in text:
        raise ConfigurationError(
            f"{CORS_ORIGINS_ENV_VAR} must list explicit origins; a wildcard is not allowed."
        )
    try:
        parts = urlsplit(text)
        _ = parts.port  # raises ValueError on a malformed port
    except ValueError:
        parts = None
    if (
        parts is None
        or parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        raise ConfigurationError(
            f"{CORS_ORIGINS_ENV_VAR} entry {text[:80]!r} is not a valid origin "
            "(expected scheme://host[:port], with http or https and no path)."
        )
    return text.rstrip("/")


def parse_cors_origins(
    origins: Sequence[str] | str | None = None, *, environ: os._Environ[str] | None = None
) -> tuple[str, ...]:
    """Validate explicit ``origins``, else ``AEGIS_CORS_ORIGINS``, else the defaults."""
    if origins is None:
        raw = (environ if environ is not None else os.environ).get(CORS_ORIGINS_ENV_VAR, "")
        if not raw.strip():
            return DEFAULT_CORS_ORIGINS
        items: Sequence[str] = raw.split(",")
    elif isinstance(origins, str):
        items = origins.split(",")
    else:
        items = origins
    seen: dict[str, None] = {}
    for item in items:
        seen[_validate_origin(item)] = None
    if not seen:
        raise ConfigurationError(f"{CORS_ORIGINS_ENV_VAR} lists no origins.")
    return tuple(seen)


def _default_settings_factory() -> AegisSettings:
    return AegisSettings(_env_file=None)


# ---------------------------------------------------------------------------
# 2. Request and response models
# ---------------------------------------------------------------------------

GateStatus = Literal["PENDING_HUMAN_REVIEW", "APPROVED", "REJECTED", "CLARIFICATION_REQUESTED"]

_Reviewer = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
_Notes = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Response(BaseModel):
    model_config = ConfigDict(frozen=True)


class PipelineRunRequest(_Request):
    package_id: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    mode: Literal["airgapped", "cloud", "hybrid_pareto"]
    llm_backend: Literal["live", "deterministic_test"] | None = None


class HumanDecisionRequest(_Request):
    decision: Literal["APPROVE", "REJECT", "REQUEST_CLARIFICATION"]
    reviewer: _Reviewer
    notes: _Notes


class FinalAuthorizationRequest(_Request):
    authorizer: _Reviewer
    notes: _Notes


class ErrorDetail(_Response):
    code: str
    message: str
    request_id: str


class ErrorBody(_Response):
    error: ErrorDetail


class AuditEventOut(_Response):
    seq: int
    run_id: str
    timestamp: datetime
    actor_type: Literal["machine", "human"]
    actor_id: str
    action: str
    notes: str | None
    prev_hash: str
    entry_hash: str
    entry_id: str


class RunSummaryOut(_Response):
    run_id: str
    package_id: str
    mode: str
    llm_backend: str
    airgap_enforced: bool
    created_at: datetime
    completed_at: datetime
    gate_status: GateStatus
    recommended_action: str
    recommended_vendor_id: str | None
    hallucination_count: int
    latency_ms: float
    cost_usd: float
    cost_status: str


class RunDetailOut(RunSummaryOut):
    audit_chain_valid: bool
    authorization_state: AuthorizationState
    result: dict[str, Any]
    summary: dict[str, Any]
    machine_recommendation: dict[str, Any]
    human_decision: dict[str, Any] | None
    audit_trail: list[AuditEventOut]


class HealthOut(_Response):
    status: Literal["ok", "degraded"]
    version: str
    mode: str | None
    airgap_strict: bool | None
    llm_backend: str
    ollama_reachable: bool
    ollama_models: list[str]
    required_models_present: bool
    packages_available: int
    run_store_ok: bool
    ollama_probe_note: str | None


class PackageOut(_Response):
    package_id: str
    name: str
    csi_division: str | None
    description: str
    bim_revisions: list[str]
    quote_count: int
    has_gold_oracle: bool
    provenance_files: list[str]


class DocumentSummaryOut(_Response):
    title: str | None
    summary: str | None
    sha256: str | None


class ArtifactOut(_Response):
    path: str
    kind: str
    role: Literal["raw", "derived"]
    size_bytes: int
    sha256: str


class ProvenanceBlockOut(_Response):
    cwicr: dict[str, Any]
    oem_catalog: dict[str, Any]
    vendor_registry: dict[str, Any]
    notice: str


class PackageProvenanceOut(_Response):
    package_id: str
    cwicr_provenance: DocumentSummaryOut
    dataset_contract: DocumentSummaryOut
    artifacts: list[ArtifactOut]
    provenance: ProvenanceBlockOut


# ---------------------------------------------------------------------------
# 3. Errors
# ---------------------------------------------------------------------------

_MAX_MESSAGE_CHARS: Final = 1000
_CONSTRAINT_CTX_KEYS: Final = (
    "min_length",
    "max_length",
    "gt",
    "ge",
    "lt",
    "le",
    "multiple_of",
    "pattern",
    "expected",
)


class ApiError(Exception):
    """An expected failure with a stable ``code`` and HTTP ``status``."""

    def __init__(self, code: str, status: int, message: str) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.message = message


def _request_id(request: Request) -> str:
    state_id = getattr(request.state, "request_id", None)
    return state_id if isinstance(state_id, str) and state_id else uuid.uuid4().hex


def _safe_message(message: str) -> str:
    text = server.redact_text(message)
    if len(text) > _MAX_MESSAGE_CHARS:
        text = text[: _MAX_MESSAGE_CHARS - 3] + "..."
    return text


def error_response(
    request: Request, status: int, code: str, message: str, headers: dict[str, str] | None = None
) -> JSONResponse:
    """The one error body for every failure: ``{"error": {code, message, request_id}}``."""
    rid = _request_id(request)
    body = ErrorBody(
        error=ErrorDetail(code=code, message=_safe_message(message), request_id=rid)
    ).model_dump(mode="json")
    out_headers = dict(headers or {})
    out_headers[REQUEST_ID_HEADER] = rid
    return JSONResponse(body, status_code=status, headers=out_headers)


def _constraint_text(error: Any) -> str:
    """``field: type (constraint=value, ...)`` from a pydantic error, never the input value."""
    loc = ".".join(str(part)[:80] for part in error.get("loc", ())) or "request"
    ctx = error.get("ctx") or {}
    constraints = ", ".join(
        f"{key}={ctx[key]}"
        for key in _CONSTRAINT_CTX_KEYS
        if key in ctx and isinstance(ctx[key], (str, int, float))
    )
    text = f"{loc}: {error.get('type', 'invalid')}"
    return f"{text} ({constraints})" if constraints else text


async def _handle_api_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, ApiError)
    return error_response(request, exc.status, exc.code, exc.message)


async def _handle_validation_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    details = "; ".join(_constraint_text(err) for err in exc.errors()[:20])
    return error_response(request, 422, "VALIDATION_ERROR", f"Invalid request: {details}")


_HTTP_CODES: Final = {404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED"}


async def _handle_http_exception(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)
    code = _HTTP_CODES.get(exc.status_code, f"HTTP_{exc.status_code}")
    phrase = {404: "Resource not found.", 405: "Method not allowed."}.get(
        exc.status_code, "Request failed."
    )
    headers = {k: v for k, v in (exc.headers or {}).items() if k.lower() == "allow"}
    return error_response(request, exc.status_code, code, phrase, headers)


async def _handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
    ref = uuid.uuid4().hex[:8]
    logger.error("unhandled error ref=%s path=%s", ref, request.url.path, exc_info=exc)
    return error_response(
        request, 500, "INTERNAL_ERROR", f"Internal server error (ref {ref}). See the server log."
    )


def _install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(ApiError, _handle_api_error)
    app.add_exception_handler(RequestValidationError, _handle_validation_error)
    app.add_exception_handler(StarletteHTTPException, _handle_http_exception)
    app.add_exception_handler(Exception, _handle_unexpected)


# ---------------------------------------------------------------------------
# 4. Request-id middleware (pure ASGI, safe for streaming responses)
# ---------------------------------------------------------------------------


class RequestIdMiddleware:
    """Assign each HTTP request an id (a safe incoming ``X-Request-ID`` or a new UUID)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        incoming = ""
        for name, value in scope.get("headers", ()):
            if name == b"x-request-id":
                incoming = value.decode("latin-1")
                break
        rid = incoming if _REQUEST_ID_RE.fullmatch(incoming) else uuid.uuid4().hex
        scope.setdefault("state", {})["request_id"] = rid

        async def send_with_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [
                    (k, v) for k, v in message.get("headers", ()) if k.lower() != b"x-request-id"
                ]
                headers.append((b"x-request-id", rid.encode("latin-1")))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_id)


# ---------------------------------------------------------------------------
# 5. Dependencies (state injected by create_app)
# ---------------------------------------------------------------------------


def get_run_store(request: Request) -> RunStore:
    return request.app.state.run_store  # type: ignore[no-any-return]


def get_data_dir(request: Request) -> Path:
    return request.app.state.data_dir  # type: ignore[no-any-return]


def get_settings_factory(request: Request) -> Callable[[], AegisSettings]:
    return request.app.state.settings_factory  # type: ignore[no-any-return]


def get_pipeline_lock(request: Request) -> asyncio.Lock:
    return request.app.state.pipeline_lock  # type: ignore[no-any-return]


# ---------------------------------------------------------------------------
# 6. Routes (tasks 5.2-5.6 register on this router; all paths are under /api)
# ---------------------------------------------------------------------------

router = APIRouter(prefix="/api")

OLLAMA_PROBE_TIMEOUT_S: Final = 1.5
CWICR_PROVENANCE_FILENAME: Final = "CWICR_PROVENANCE.md"
DATASET_CONTRACT_FILENAME: Final = "DATASET_CONTRACT.md"
CWICR_DB_FILENAME: Final = "cwicr_rates.sqlite"
OEM_CATALOG_FILENAME: Final = "oem_equivalents.json"
VENDOR_REGISTRY_FILENAME: Final = "vendor_prequal_registry.json"
GOLD_ORACLE_FILENAME: Final = "y_gold.json"
SHARED_PROVENANCE_FILES: Final[tuple[str, ...]] = (
    CWICR_PROVENANCE_FILENAME,
    DATASET_CONTRACT_FILENAME,
    CWICR_DB_FILENAME,
    OEM_CATALOG_FILENAME,
    VENDOR_REGISTRY_FILENAME,
)
_CSI_DIVISION_RE: Final = re.compile(r"Div(\d{2})")
_KIND_BY_SUFFIX: Final = {
    ".pdf": "pdf",
    ".ifc": "ifc",
    ".json": "json",
    ".md": "markdown",
    ".sqlite": "sqlite",
}
# Every inventoried file is raw input. The only derived artifact (y_gold.json) is excluded.
_DERIVED_SUFFIXES: Final[frozenset[str]] = frozenset()
_HASH_CHUNK: Final = 1 << 20
_CWICR_NOTICE: Final = (
    "AEGIS-CWICR-* identifiers are derived planning rates generated for this project. "
    "They are not official CWICR codes and not official, independently verified quotations."
)
_GENERAL_NOTICE: Final = (
    "Procurement packages, vendor records and rates are synthetic test data. Attributes listed "
    "as unverified in the OEM catalog are never treated as verified and resolve to MANUAL_CHECK."
)
_REGISTRY_DISCLOSURE_FALLBACK: Final = (
    "Vendor prequalification records are synthetic test fixtures, not real business records."
)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_HASH_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _load_json_object(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _markdown_summary(path: Path) -> DocumentSummaryOut:
    """Title (first ``#`` heading) and first paragraph of a Markdown file, plus its digest."""
    try:
        text = path.read_text(encoding="utf-8")
        digest: str | None = _sha256_file(path)
    except OSError:
        return DocumentSummaryOut(title=None, summary=None, sha256=None)
    title: str | None = None
    paragraph: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if title is None:
            if stripped.startswith("#"):
                title = stripped.lstrip("#").strip() or None
            continue
        if not stripped:
            if paragraph:
                break
            continue
        if stripped.startswith("#") and not paragraph:
            continue
        paragraph.append(stripped)
    summary = " ".join(paragraph) or None
    return DocumentSummaryOut(title=title, summary=summary, sha256=digest)


def _is_valid_name(name: str) -> bool:
    return bool(PACKAGE_NAME_RE.fullmatch(name)) and name not in {".", ".."}


def _humanize(package_id: str) -> str:
    words = re.split(r"[._-]+", package_id)
    return " ".join(word.capitalize() for word in words if word)


def _csi_division(manifest: PackageManifest) -> str | None:
    docs = sorted(manifest.requirement_documents, key=lambda d: d.authority != "BASE_SPEC")
    for doc in docs:
        match = _CSI_DIVISION_RE.search(doc.doc_id)
        if match:
            return match.group(1)
    return None


def _structure_is_valid(manifest: PackageManifest) -> bool:
    return bool(
        manifest.schedule_path is not None
        and manifest.requirement_documents
        and manifest.vendor_quotes
        and manifest.ifc_revisions
    )


def _describe(manifest: PackageManifest) -> str:
    revisions = [rev.revision_id for rev in manifest.ifc_revisions]
    documents = [doc.doc_id for doc in manifest.requirement_documents]
    return (
        f"{len(revisions)} BIM revision(s) ({', '.join(revisions)}), "
        f"{len(manifest.vendor_quotes)} vendor quote(s), "
        f"{len(documents)} requirement document(s) ({', '.join(documents)})."
    )


def _list_packages(data_dir: Path) -> list[PackageOut]:
    shared = [name for name in SHARED_PROVENANCE_FILES if (data_dir / name).is_file()]
    packages: list[PackageOut] = []
    for name in server.discover_package_names(data_dir):
        package_dir = data_dir / name
        try:
            manifest = discover_package(package_dir, airgap_strict=True, package_id=name)
        except Exception:  # structure validation: an unreadable directory is simply omitted
            logger.warning("package %r failed structure validation; omitted", name)
            continue
        if not _structure_is_valid(manifest):
            logger.warning("package %r is missing required parts; omitted", name)
            continue
        packages.append(
            PackageOut(
                package_id=name,
                name=_humanize(name),
                csi_division=_csi_division(manifest),
                description=_describe(manifest),
                bim_revisions=[rev.revision_id for rev in manifest.ifc_revisions],
                quote_count=len(manifest.vendor_quotes),
                has_gold_oracle=(package_dir / GOLD_ORACLE_FILENAME).is_file(),
                provenance_files=list(shared),
            )
        )
    return packages


async def _probe_ollama(settings: AegisSettings) -> tuple[bool, list[str], str | None]:
    """``(reachable, model names, note)``. Loopback hosts only; never raises."""
    try:
        host = urlsplit(settings.ollama_host).hostname or ""
    except ValueError:
        host = ""
    if not host or not is_allowed_destination(host):
        return False, [], "Ollama host is not a loopback host; probe skipped."
    url = f"{settings.ollama_host.rstrip('/')}/api/tags"
    try:
        async with httpx.AsyncClient(timeout=OLLAMA_PROBE_TIMEOUT_S, trust_env=False) as client:
            response = await client.get(url)
        response.raise_for_status()
        raw_models = response.json().get("models", [])
        names = sorted(str(m["name"]) for m in raw_models if isinstance(m, dict) and m.get("name"))
    except Exception as exc:
        return False, [], f"Ollama probe failed ({type(exc).__name__})."
    return True, names, None


def _model_present(required: str, available: Sequence[str]) -> bool:
    """``qwen3.5`` matches ``qwen3.5:latest``; a tagged name must match exactly."""
    if ":" in required:
        return required in available
    return any(name.split(":", 1)[0] == required for name in available)


@router.get("/health", response_model=HealthOut)
async def get_health(
    store: Annotated[RunStore, Depends(get_run_store)],
    data_dir: Annotated[Path, Depends(get_data_dir)],
    settings_factory: Annotated[Callable[[], AegisSettings], Depends(get_settings_factory)],
) -> HealthOut:
    """System status. Never fails because Ollama or the settings are unavailable."""
    degraded = False
    try:
        backend = get_configured_backend().value
    except ValueError:
        backend = "invalid"
        degraded = True
    try:
        settings: AegisSettings | None = settings_factory()
    except Exception:
        settings = None
        degraded = True
    if settings is not None:
        reachable, models, note = await _probe_ollama(settings)
        required = (settings.ollama_fast_model, settings.ollama_reason_model)
        required_present = reachable and all(_model_present(r, models) for r in required)
        mode: str | None = str(getattr(settings.aegis_mode, "value", settings.aegis_mode))
        strict: bool | None = settings.aegis_airgap_strict
    else:
        reachable, models, required_present = False, [], False
        note = "Settings are invalid; Ollama probe skipped."
        mode, strict = None, None
    try:
        store_ok = bool(await asyncio.to_thread(store.health_check))
    except Exception:
        store_ok = False
    if not store_ok:
        degraded = True
    try:
        packages = len(await asyncio.to_thread(_list_packages, data_dir))
    except Exception:
        packages = 0
    return HealthOut(
        status="degraded" if degraded else "ok",
        version=server.SERVER_VERSION,
        mode=mode,
        airgap_strict=strict,
        llm_backend=backend,
        ollama_reachable=reachable,
        ollama_models=models,
        required_models_present=required_present,
        packages_available=packages,
        run_store_ok=store_ok,
        ollama_probe_note=note,
    )


@router.get("/packages", response_model=list[PackageOut])
def list_packages(data_dir: Annotated[Path, Depends(get_data_dir)]) -> list[PackageOut]:
    """Valid packages discovered under the data directory (no code change needed to add one)."""
    return _list_packages(data_dir)


def _artifact(path: Path, base: Path, role_override: str | None = None) -> ArtifactOut:
    suffix = path.suffix.lower()
    role = role_override or ("derived" if suffix in _DERIVED_SUFFIXES else "raw")
    return ArtifactOut(
        path=path.relative_to(base).as_posix(),
        kind=_KIND_BY_SUFFIX.get(suffix, "other"),
        role="derived" if role == "derived" else "raw",
        size_bytes=path.stat().st_size,
        sha256=_sha256_file(path),
    )


def _artifact_inventory(data_dir: Path, package_dir: Path) -> list[ArtifactOut]:
    base = data_dir.resolve()
    files = [
        p
        for p in sorted(package_dir.rglob("*"))
        if p.is_file()
        and not p.is_symlink()
        and not p.name.startswith(".")
        and p.name != GOLD_ORACLE_FILENAME  # the oracle is never read by the API
        and p.resolve().is_relative_to(base)
    ]
    files += [data_dir / n for n in SHARED_PROVENANCE_FILES if (data_dir / n).is_file()]
    return [_artifact(p.resolve(), base) for p in files]


def _provenance_block(data_dir: Path) -> ProvenanceBlockOut:
    catalog = _load_json_object(data_dir / OEM_CATALOG_FILENAME)
    families = catalog.get("families") if catalog else None
    if isinstance(families, list):
        entries = [f for f in families if isinstance(f, dict)]
        oem: dict[str, Any] = {
            "family_count": len(entries),
            "families_with_unverified_attributes": sum(
                1 for f in entries if f.get("unverified_attributes")
            ),
            "note": "Unverified attributes are never treated as verified; they yield MANUAL_CHECK.",
        }
    else:
        oem = {"family_count": None, "families_with_unverified_attributes": None, "note": None}
    registry = _load_json_object(data_dir / VENDOR_REGISTRY_FILENAME)
    disclosure = registry.get("disclosure") if registry else None
    return ProvenanceBlockOut(
        cwicr={"derived_planning_rates": True, "notice": _CWICR_NOTICE},
        oem_catalog=oem,
        vendor_registry={
            "synthetic": True,
            "disclosure": disclosure
            if isinstance(disclosure, str) and disclosure.strip()
            else _REGISTRY_DISCLOSURE_FALLBACK,
        },
        notice=_GENERAL_NOTICE,
    )


def _resolve_package_name(package_id: str, data_dir: Path) -> str:
    """Validate ``package_id`` and return the matching discovered name (400 or 404 otherwise)."""
    if not _is_valid_name(package_id):
        raise ApiError(
            "INVALID_PACKAGE_NAME",
            400,
            "Invalid package name: expected letters, digits, '.', '_' or '-'.",
        )
    discovered = {name: name for name in server.discover_package_names(data_dir)}
    name = discovered.get(package_id)  # the key from the discovered set, not user input
    if name is None:
        raise ApiError("PACKAGE_NOT_FOUND", 404, "Unknown package.")
    return name


@router.get("/packages/{package_id}/provenance", response_model=PackageProvenanceOut)
def get_package_provenance(
    package_id: str, data_dir: Annotated[Path, Depends(get_data_dir)]
) -> PackageProvenanceOut:
    """Data origins for one discovered package. The id is matched, never joined to a path."""
    name = _resolve_package_name(package_id, data_dir)
    package_dir = (data_dir / name).resolve()
    return PackageProvenanceOut(
        package_id=name,
        cwicr_provenance=_markdown_summary(data_dir / CWICR_PROVENANCE_FILENAME),
        dataset_contract=_markdown_summary(data_dir / DATASET_CONTRACT_FILENAME),
        artifacts=_artifact_inventory(data_dir, package_dir),
        provenance=_provenance_block(data_dir),
    )


# ---------------------------------------------------------------------------
# 6b. Pipeline execution service (shared by POST /api/pipeline/run and the SSE route)
# ---------------------------------------------------------------------------

TOTAL_STAGES: Final = 6
HF_OFFLINE_ENV_VAR: Final = "HF_HUB_OFFLINE"


@dataclass(frozen=True)
class PreparedRun:
    """A validated run request: everything resolved before any pipeline work starts."""

    run_id: str
    inputs: PackageInputs
    settings: AegisSettings
    mode: str
    backend: InferenceBackend
    offline_hub: bool


@dataclass(frozen=True)
class PipelineExecution:
    """Result of one executed and persisted pipeline run."""

    run_id: str
    record: RunRecord
    detail: RunDetailOut
    run: PipelineRun


def _enum_text(value: Any) -> str:
    return str(getattr(value, "value", value))


def _build_settings(factory: Callable[[], AegisSettings], mode: str) -> AegisSettings:
    try:
        base = factory()
    except (ValidationError, SettingsError) as exc:
        raise ApiError("CONFIGURATION_ERROR", 500, "Invalid AEGIS settings.") from exc
    update: dict[str, Any] = {"aegis_mode": AegisMode(mode)}
    if mode == AegisMode.AIRGAPPED.value:
        update["aegis_airgap_strict"] = True  # air-gapped mode is never non-strict
    return base.model_copy(update=update)


async def _live_preflight(settings: AegisSettings, mode: str) -> None:
    """Fail with 503/422 before the pipeline starts when a live backend cannot work."""
    if mode in (AegisMode.CLOUD.value, AegisMode.HYBRID_PARETO.value) and not (
        settings.gemini_api_key
    ):
        raise ApiError(
            "CLOUD_NOT_CONFIGURED",
            422,
            "Live cloud or hybrid runs require GEMINI_API_KEY to be configured.",
        )
    if mode == AegisMode.CLOUD.value:
        return
    reachable, models, note = await _probe_ollama(settings)
    required = (settings.ollama_fast_model, settings.ollama_reason_model)
    if not reachable:
        raise ApiError(
            "LLM_BACKEND_UNAVAILABLE",
            503,
            f"Live backend unavailable: Ollama is not reachable. {note or ''}".strip(),
        )
    missing = [name for name in required if not _model_present(name, models)]
    if missing:
        raise ApiError(
            "LLM_BACKEND_UNAVAILABLE",
            503,
            f"Live backend unavailable: Ollama model(s) not present: {', '.join(missing)}.",
        )


async def prepare_pipeline_run(
    request: PipelineRunRequest,
    data_dir: Path,
    settings_factory: Callable[[], AegisSettings],
) -> PreparedRun:
    """Validate a run request and resolve backend and settings. Raises ``ApiError`` only.

    Called before any stream opens, so every request error is a normal HTTP error.
    """
    name = _resolve_package_name(request.package_id, data_dir)
    try:
        backend = (
            InferenceBackend(request.llm_backend)
            if request.llm_backend is not None
            else get_configured_backend()
        )
    except ValueError as exc:
        raise ApiError("CONFIGURATION_ERROR", 500, "Invalid AEGIS_LLM_BACKEND setting.") from exc
    settings = _build_settings(settings_factory, request.mode)
    server._remember_secret(settings.gemini_api_key)
    live_cloud = backend is InferenceBackend.LIVE and request.mode != AegisMode.AIRGAPPED.value
    if backend is InferenceBackend.LIVE:
        await _live_preflight(settings, request.mode)
    package_dir = (data_dir / name).resolve()
    return PreparedRun(
        run_id=str(uuid.uuid4()),
        inputs=PackageInputs(package_id=name, package_dir=package_dir, knowledge_base_dir=data_dir),
        settings=settings,
        mode=request.mode,
        backend=backend,
        offline_hub=live_cloud,
    )


def _map_execution_error(exc: Exception) -> Exception:
    """Translate a pipeline or store failure to an ``ApiError``; other errors pass through."""
    if isinstance(exc, ApiError):
        return exc
    if isinstance(exc, AirGapViolationError):
        return ApiError("AIRGAP_VIOLATION", 403, f"Blocked by strict air-gap mode: {exc}")
    if isinstance(exc, InferenceBackendError):
        return ApiError("LLM_BACKEND_UNAVAILABLE", 503, f"Live inference backend failed: {exc}")
    if isinstance(exc, PipelineInputError):
        return ApiError("PIPELINE_INPUT_MISSING", 409, f"Pipeline input missing: {exc}")
    if isinstance(exc, PipelineStageError):
        return ApiError("PIPELINE_STAGE_FAILED", 500, f"Pipeline stage failed: {exc}")
    if isinstance(exc, RunStoreError):
        return ApiError("RUN_STORE_UNAVAILABLE", 503, "The run store is unavailable.")
    if isinstance(exc, (ValidationError, SettingsError)):
        return ApiError("CONFIGURATION_ERROR", 500, "Invalid AEGIS configuration.")
    return exc


def _run_detail(store: RunStore, record: RunRecord) -> RunDetailOut:
    """Build the full run response from the stored record and its audit events."""
    events = store.audit_events(record.run_id)
    state = store.authorization_state(record.run_id)
    if state is None:
        raise RunStoreError(f"no audit events for run {record.run_id!r}")
    envelope = record.result
    summary_fields = {
        name: getattr(record, name) for name in RunSummaryOut.model_fields if hasattr(record, name)
    }
    return RunDetailOut(
        **summary_fields,
        audit_chain_valid=store.verify_audit_chain(record.run_id),
        authorization_state=state,
        result=dict(envelope["result"]),
        summary=dict(envelope["summary"]),
        machine_recommendation=dict(record.gate_decision),
        human_decision=None if record.human_decision is None else dict(record.human_decision),
        audit_trail=[
            AuditEventOut(
                seq=e.seq,
                run_id=e.run_id,
                timestamp=e.timestamp,
                actor_type=e.actor_type,  # type: ignore[arg-type]
                actor_id=e.actor_id,
                action=e.action,
                notes=e.notes,
                prev_hash=e.prev_hash,
                entry_hash=e.entry_hash,
                entry_id=e.entry_id,
            )
            for e in events
        ],
    )


async def execute_pipeline(
    prepared: PreparedRun,
    store: RunStore,
    lock: asyncio.Lock,
    *,
    stage_observer: Callable[[StageName], None] | None = None,
    stage_completed_observer: Callable[[StageExecutionStatus], None] | None = None,
    transport: Any = None,
) -> PipelineExecution:
    """Run the pipeline for ``prepared`` under the pipeline lock and persist the result.

    Raises ``ApiError`` for every expected failure (see ``_map_execution_error``). A run is
    stored only after the pipeline completed, so a cancelled or failed run leaves no row.
    """
    try:
        async with lock:
            previous = os.environ.get(HF_OFFLINE_ENV_VAR)
            if prepared.offline_hub:
                os.environ[HF_OFFLINE_ENV_VAR] = "1"
            try:
                trail = HcailAuditTrail()
                created_at = datetime.now(UTC)
                started = time.monotonic()
                run = await run_procurement_pipeline(
                    prepared.inputs,
                    prepared.settings,
                    backend=prepared.backend,
                    audit_trail=trail,
                    transport=transport,
                    stage_observer=stage_observer,
                    stage_completed_observer=stage_completed_observer,
                )
                latency_ms = (time.monotonic() - started) * 1000.0
            finally:
                if prepared.offline_hub:
                    if previous is None:
                        os.environ.pop(HF_OFFLINE_ENV_VAR, None)
                    else:
                        os.environ[HF_OFFLINE_ENV_VAR] = previous
        envelope = server.PipelineToolResult(result=run.result, summary=run.to_summary())
        telemetry = run.pipeline_telemetry
        airgap = (
            telemetry.record.airgap_enforced
            if telemetry is not None
            else prepared.settings.aegis_airgap_strict
        )
        cost_usd = telemetry.record.cost_usd if telemetry is not None else 0.0
        new_run = NewRun(
            run_id=prepared.run_id,
            package_id=prepared.inputs.package_id,
            mode=prepared.mode,
            llm_backend=prepared.backend.value,
            airgap_enforced=bool(airgap),
            created_at=created_at,
            completed_at=datetime.now(UTC),
            recommended_action=_enum_text(run.gate.decision.decision),
            hallucination_count=len(run.validation.invalid_results),
            latency_ms=latency_ms,
            cost_usd=cost_usd,
            cost_status=run.cost_status,
            result_envelope=envelope.model_dump(mode="json"),
        )
        record = await asyncio.to_thread(store.create_run, new_run, trail)
        detail = await asyncio.to_thread(_run_detail, store, record)
    except Exception as exc:
        mapped = _map_execution_error(exc)
        if mapped is exc:
            raise
        raise mapped from exc
    return PipelineExecution(run_id=prepared.run_id, record=record, detail=detail, run=run)


async def run_pipeline_service(
    request: PipelineRunRequest,
    *,
    store: RunStore,
    data_dir: Path,
    settings_factory: Callable[[], AegisSettings],
    lock: asyncio.Lock,
    stage_observer: Callable[[StageName], None] | None = None,
    stage_completed_observer: Callable[[StageExecutionStatus], None] | None = None,
) -> PipelineExecution:
    """Validate, execute and persist one run (the single path used by every run endpoint)."""
    prepared = await prepare_pipeline_run(request, data_dir, settings_factory)
    return await execute_pipeline(
        prepared,
        store,
        lock,
        stage_observer=stage_observer,
        stage_completed_observer=stage_completed_observer,
    )


@router.post("/pipeline/run", response_model=RunDetailOut)
async def post_pipeline_run(
    body: PipelineRunRequest,
    store: Annotated[RunStore, Depends(get_run_store)],
    data_dir: Annotated[Path, Depends(get_data_dir)],
    settings_factory: Annotated[Callable[[], AegisSettings], Depends(get_settings_factory)],
    lock: Annotated[asyncio.Lock, Depends(get_pipeline_lock)],
) -> RunDetailOut:
    """Run the six-stage pipeline, persist it, and return the run with its H-CAIL state."""
    execution = await run_pipeline_service(
        body, store=store, data_dir=data_dir, settings_factory=settings_factory, lock=lock
    )
    return execution.detail


# ---------------------------------------------------------------------------
# 6c. SSE streaming run (POST /api/pipeline/run/stream)
# ---------------------------------------------------------------------------

SSE_HEADERS: Final = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
_SSE_POLL_SECONDS: Final = 0.5
_STREAM_END: Final = object()


def _sse_frame(event_id: int, event: str, payload: dict[str, Any]) -> str:
    data = json.dumps(payload, separators=(",", ":"), default=str)
    return f"id: {event_id}\nevent: {event}\ndata: {data}\n\n"


def _error_event(run_id: str, exc: BaseException, stage: StageName | None) -> dict[str, Any]:
    mapped = _map_execution_error(exc) if isinstance(exc, Exception) else exc
    if isinstance(mapped, ApiError):
        code, message = mapped.code, _safe_message(mapped.message)
    else:
        ref = uuid.uuid4().hex[:8]
        logger.error("unhandled stream error ref=%s run_id=%s", ref, run_id, exc_info=exc)
        code, message = "INTERNAL_ERROR", f"Internal server error (ref {ref})."
    return {
        "type": "pipeline_error",
        "run_id": run_id,
        "code": code,
        "message": message,
        "stage": None if stage is None else stage.value,
    }


async def _stream_pipeline_events(
    request: Request,
    prepared: PreparedRun,
    store: RunStore,
    lock: asyncio.Lock,
) -> AsyncIterator[str]:
    """Yield SSE frames for one run. Events come only from the observers and the final result.

    The observers are plain callbacks invoked inside the event loop (the pipeline is async and
    runs in a task on this loop), so ``put_nowait`` is safe without ``call_soon_threadsafe``.
    """
    run_id = prepared.run_id
    queue: asyncio.Queue[Any] = asyncio.Queue()
    current_stage: list[StageName | None] = [None]

    def on_started(stage: StageName) -> None:
        current_stage[0] = stage
        queue.put_nowait(
            (
                "stage_started",
                {
                    "type": "stage_started",
                    "run_id": run_id,
                    "stage": stage.value,
                    "sequence_no": STAGE_ORDER.index(stage) + 1,
                    "total_stages": TOTAL_STAGES,
                    "timestamp": datetime.now(UTC).isoformat(),
                },
            )
        )

    def on_completed(status: StageExecutionStatus) -> None:
        skipped = status.status.value == "SKIPPED"
        queue.put_nowait(
            (
                "stage_completed",
                {
                    "type": "stage_completed",
                    "run_id": run_id,
                    "stage": status.stage.value,
                    "sequence_no": status.sequence_no,
                    "status": status.status.value,
                    "elapsed_ms": None if skipped else status.duration_ms,
                    "procurement_status": status.procurement_status.value,
                    "verdict_summary": dict(status.procurement_outcome),
                    "reason": status.reason,
                },
            )
        )

    async def runner() -> None:
        try:
            execution = await execute_pipeline(
                prepared,
                store,
                lock,
                stage_observer=on_started,
                stage_completed_observer=on_completed,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            queue.put_nowait(("pipeline_error", _error_event(run_id, exc, current_stage[0])))
        else:
            detail = execution.detail
            queue.put_nowait(
                (
                    "pipeline_completed",
                    {
                        "type": "pipeline_completed",
                        "run_id": run_id,
                        "gate_status": _enum_text(detail.gate_status),
                        "recommended_action": detail.recommended_action,
                        "recommended_vendor_id": detail.recommended_vendor_id,
                        "audit_chain_valid": detail.audit_chain_valid,
                        "result": detail.result,
                        "summary": detail.summary,
                    },
                )
            )
        finally:
            queue.put_nowait(_STREAM_END)

    task = asyncio.create_task(runner(), name=f"sse-pipeline-{run_id}")
    event_id = 0
    try:
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), timeout=_SSE_POLL_SECONDS)
            except TimeoutError:
                if await request.is_disconnected():
                    logger.info("sse client disconnected; cancelling run_id=%s", run_id)
                    return
                continue
            if item is _STREAM_END:
                return
            event_id += 1
            name, payload = item
            yield _sse_frame(event_id, name, payload)
    finally:
        if not task.done():
            logger.info("sse stream closed early; cancelling pipeline run_id=%s", run_id)
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task


@router.post("/pipeline/run/stream")
async def post_pipeline_run_stream(
    body: PipelineRunRequest,
    request: Request,
    store: Annotated[RunStore, Depends(get_run_store)],
    data_dir: Annotated[Path, Depends(get_data_dir)],
    settings_factory: Annotated[Callable[[], AegisSettings], Depends(get_settings_factory)],
    lock: Annotated[asyncio.Lock, Depends(get_pipeline_lock)],
) -> StreamingResponse:
    """Run the pipeline and stream stage progress as Server-Sent Events."""
    prepared = await prepare_pipeline_run(body, data_dir, settings_factory)
    return StreamingResponse(
        _stream_pipeline_events(request, prepared, store, lock),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


# ---------------------------------------------------------------------------
# 6d. Run history, audit trail, H-CAIL decisions and benchmarks (REST only, never MCP)
# ---------------------------------------------------------------------------

MAX_RUN_LIST_LIMIT: Final = 500
DEFAULT_RUN_LIST_LIMIT: Final = 100
BENCHMARKS_RELATIVE_PATH: Final = Path("benchmarks") / "results.json"
_REPO_ROOT: Final = Path(__file__).resolve().parents[2]


class AuditTrailOut(_Response):
    run_id: str
    audit_chain_valid: bool
    events: list[AuditEventOut]


class HumanDecisionOut(_Response):
    decision: str
    reviewer: str
    notes: str
    decided_at: str
    audit_entry_id: str


class DecisionResponseOut(_Response):
    run_id: str
    gate_status: GateStatus
    authorization_state: AuthorizationState
    machine_recommendation: dict[str, Any]
    human_decision: HumanDecisionOut
    audit_chain_valid: bool
    audit_trail: list[AuditEventOut]


class AuthorizationResponseOut(DecisionResponseOut):
    final_authorization: dict[str, Any]


def default_benchmarks_path() -> Path:
    """``<repo>/benchmarks/results.json`` (the harness output; the API never writes it)."""
    return _REPO_ROOT / BENCHMARKS_RELATIVE_PATH


def get_benchmarks_path(request: Request) -> Path:
    path = getattr(request.app.state, "benchmarks_path", None)
    return path if isinstance(path, Path) else default_benchmarks_path()


def _canonical_run_id(run_id: str) -> str:
    """Return the canonical UUID text, or raise 404 ``RUN_NOT_FOUND`` (never echo the input)."""
    try:
        return str(uuid.UUID(run_id))
    except (ValueError, AttributeError, TypeError):
        raise ApiError("RUN_NOT_FOUND", 404, "Run not found.") from None


def _map_store_error(exc: RunStoreError) -> ApiError:
    if isinstance(exc, RunNotFoundError):
        return ApiError("RUN_NOT_FOUND", 404, "Run not found.")
    if isinstance(exc, InvalidTransitionError):
        return ApiError("INVALID_GATE_TRANSITION", 409, str(exc))
    if isinstance(exc, AuditChainInvalidError):
        return ApiError(
            "AUDIT_CHAIN_INVALID",
            409,
            "The run's audit chain does not verify; refusing the change.",
        )
    if isinstance(exc, RunValidationError):
        return ApiError("VALIDATION_ERROR", 422, str(exc))
    return ApiError("RUN_STORE_UNAVAILABLE", 503, "The run store is unavailable.")


async def _store_call(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run a blocking store call in a worker thread and map typed store errors."""
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except RunStoreError as exc:
        raise _map_store_error(exc) from exc


def _audit_out(events: Sequence[Any]) -> list[AuditEventOut]:
    return [
        AuditEventOut(
            seq=e.seq,
            run_id=e.run_id,
            timestamp=e.timestamp,
            actor_type=e.actor_type,
            actor_id=e.actor_id,
            action=e.action,
            notes=e.notes,
            prev_hash=e.prev_hash,
            entry_hash=e.entry_hash,
            entry_id=e.entry_id,
        )
        for e in events
    ]


def _summary_out(summary: Any) -> RunSummaryOut:
    return RunSummaryOut(**{name: getattr(summary, name) for name in RunSummaryOut.model_fields})


def _load_run_detail(store: RunStore, run_id: str) -> RunDetailOut:
    record = store.get_run(run_id)
    if record is None:
        raise RunNotFoundError(run_id)
    return _run_detail(store, record)


def _load_audit_trail(store: RunStore, run_id: str) -> AuditTrailOut:
    if store.get_run(run_id) is None:
        raise RunNotFoundError(run_id)
    events = store.audit_events(run_id)
    return AuditTrailOut(
        run_id=run_id,
        audit_chain_valid=store.verify_audit_chain(run_id),
        events=_audit_out(events),
    )


def _decision_fields(store: RunStore, result: Any) -> dict[str, Any]:
    run = result.run
    human = dict(run.human_decision or {})
    return {
        "run_id": run.run_id,
        "gate_status": run.gate_status,
        "authorization_state": result.authorization_state,
        "machine_recommendation": dict(run.gate_decision),
        "human_decision": HumanDecisionOut(
            **{name: human[name] for name in HumanDecisionOut.model_fields}
        ),
        "audit_chain_valid": store.verify_audit_chain(run.run_id),
        "audit_trail": _audit_out(store.audit_events(run.run_id)),
    }


def _decide(store: RunStore, run_id: str, body: HumanDecisionRequest) -> DecisionResponseOut:
    result = store.apply_human_decision(run_id, body.decision, body.reviewer, body.notes)
    return DecisionResponseOut(**_decision_fields(store, result))


def _authorize(
    store: RunStore, run_id: str, body: FinalAuthorizationRequest
) -> AuthorizationResponseOut:
    result = store.apply_final_authorization(run_id, body.authorizer, body.notes)
    final = dict((result.run.human_decision or {}).get("final_authorization") or {})
    return AuthorizationResponseOut(**_decision_fields(store, result), final_authorization=final)


@router.get("/runs", response_model=list[RunSummaryOut])
async def list_runs(
    store: Annotated[RunStore, Depends(get_run_store)],
    package_id: Annotated[str | None, Query(min_length=1, max_length=256)] = None,
    gate_status: GateStatus | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_RUN_LIST_LIMIT)] = DEFAULT_RUN_LIST_LIMIT,
) -> list[RunSummaryOut]:
    """Stored runs, newest first, optionally filtered by package and gate status."""
    summaries = await _store_call(
        store.list_runs, package_id=package_id, gate_status=gate_status, limit=limit
    )
    return [_summary_out(s) for s in summaries]


@router.get("/runs/{run_id}", response_model=RunDetailOut)
async def get_run(run_id: str, store: Annotated[RunStore, Depends(get_run_store)]) -> RunDetailOut:
    """One stored run with its result, H-CAIL state and audit trail."""
    return await _store_call(_load_run_detail, store, _canonical_run_id(run_id))  # type: ignore[no-any-return]


@router.get("/runs/{run_id}/audit-trail", response_model=AuditTrailOut)
async def get_audit_trail(
    run_id: str, store: Annotated[RunStore, Depends(get_run_store)]
) -> AuditTrailOut:
    """The run's audit events plus the real hash-chain verification result."""
    return await _store_call(_load_audit_trail, store, _canonical_run_id(run_id))  # type: ignore[no-any-return]


@router.post("/runs/{run_id}/hcail-decision", response_model=DecisionResponseOut)
async def post_hcail_decision(
    run_id: str,
    body: HumanDecisionRequest,
    store: Annotated[RunStore, Depends(get_run_store)],
) -> DecisionResponseOut:
    """Record a human APPROVE / REJECT / REQUEST_CLARIFICATION (reviewer is not authenticated)."""
    return await _store_call(_decide, store, _canonical_run_id(run_id), body)  # type: ignore[no-any-return]


@router.post("/runs/{run_id}/authorize", response_model=AuthorizationResponseOut)
async def post_authorize(
    run_id: str,
    body: FinalAuthorizationRequest,
    store: Annotated[RunStore, Depends(get_run_store)],
) -> AuthorizationResponseOut:
    """Record the human final authorization of an approved award recommendation."""
    return await _store_call(_authorize, store, _canonical_run_id(run_id), body)  # type: ignore[no-any-return]


def _read_benchmarks(path: Path) -> dict[str, Any]:
    """Return the stored results with ``available`` true; never generates anything."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"available": False, "metrics": []}
    except OSError:
        return {
            "available": False,
            "metrics": [],
            "note": "Benchmark results could not be read.",
        }
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return {
            "available": False,
            "metrics": [],
            "note": "Benchmark results file is not valid JSON; rerun the benchmark harness.",
        }
    return {**data, "available": True}


@router.get("/benchmarks")
async def get_benchmarks(
    path: Annotated[Path, Depends(get_benchmarks_path)],
) -> dict[str, Any]:
    """Serve ``benchmarks/results.json`` as written by the harness (absent: available false)."""
    return await asyncio.to_thread(_read_benchmarks, path)


# ---------------------------------------------------------------------------
# 7. MCP mount gate and application factory
# ---------------------------------------------------------------------------


class _McpGate:
    """ASGI wrapper mounted at ``/`` that serves only the MCP endpoint.

    Any other path would otherwise fall through to the MCP app's bare 404, so unknown
    paths (and wrong methods on ``/api`` routes) get the standard error body instead.
    """

    def __init__(self, mcp_app: ASGIApp, application: FastAPI) -> None:
        self._mcp_app = mcp_app
        self._application = application

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._mcp_app(scope, receive, send)
            return
        path: str = scope.get("path", "")
        if path == "/mcp" or path.startswith("/.well-known/"):
            await self._mcp_app(scope, receive, send)
            return
        request = Request(scope, receive)
        allowed = self._partial_match(scope) if path.startswith("/api/") else None
        if allowed is not None:
            headers = {"Allow": allowed} if allowed else None
            response = error_response(
                request, 405, "METHOD_NOT_ALLOWED", "Method not allowed.", headers
            )
        else:
            response = error_response(request, 404, "NOT_FOUND", "Resource not found.")
        await response(scope, receive, send)

    def _partial_match(self, scope: Scope) -> str | None:
        """``None`` if no /api route matches the path; else the Allow value ("" if unknown)."""
        for route in self._application.router.routes:
            match, _ = route.matches(scope)
            if match.name == "PARTIAL":
                methods = getattr(route, "methods", None)
                return ", ".join(sorted(methods)) if methods else ""
        return None


def create_app(
    *,
    run_store: RunStore | None = None,
    data_dir: Path | None = None,
    settings_factory: Callable[[], AegisSettings] | None = None,
    cors_origins: Sequence[str] | None = None,
    mount_mcp: bool = True,
) -> FastAPI:
    """Build the API. Collaborators are injectable; nothing is opened until startup.

    Raises ``ConfigurationError`` for a wildcard or malformed CORS origin.
    """
    origins = parse_cors_origins(cors_origins)
    server.install_log_redaction()  # idempotent; keeps secrets and paths out of log records
    store = run_store if run_store is not None else RunStore()
    # Built here, not at import, so each app owns its own session manager.
    mcp_app = server.mcp.http_app(path="/mcp", host_origin_protection="auto") if mount_mcp else None

    @contextlib.asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        async with contextlib.AsyncExitStack() as stack:
            store.initialize()
            stack.callback(store.close)
            if mcp_app is not None:
                await stack.enter_async_context(mcp_app.lifespan(application))
            yield

    application = FastAPI(
        title="AEGIS-PROCURE Control Plane API",
        version=server.SERVER_VERSION,
        lifespan=lifespan,
    )
    application.state.run_store = store
    application.state.data_dir = (
        data_dir if data_dir is not None else server.data_root()
    ).resolve()
    application.state.settings_factory = settings_factory or _default_settings_factory
    application.state.pipeline_lock = asyncio.Lock()
    application.state.benchmarks_path = default_benchmarks_path()
    application.state.cors_origins = origins

    _install_error_handlers(application)
    application.include_router(router)
    # Outermost last: CORS wraps the request-id middleware, so preflights are answered
    # without touching routes and every response still carries X-Request-ID.
    application.add_middleware(RequestIdMiddleware)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=list(origins),
        allow_methods=list(CORS_METHODS),
        allow_headers=["Content-Type", REQUEST_ID_HEADER],
        expose_headers=[REQUEST_ID_HEADER],
        allow_credentials=False,
    )
    if mcp_app is not None:
        # Mounted LAST so every /api route wins; the client URL is exactly /mcp.
        application.mount("/", _McpGate(mcp_app, application))
    return application


# Production entrypoint. Creating the app does not open the database (RunStore is lazy).
app: FastAPI = create_app()


# ---------------------------------------------------------------------------
# 8. Command-line entrypoint
# ---------------------------------------------------------------------------

HOST_ENV_VAR: Final = "AEGIS_API_HOST"
PORT_ENV_VAR: Final = "AEGIS_API_PORT"
DEFAULT_API_HOST: Final = "127.0.0.1"
DEFAULT_API_PORT: Final = 8000
_PROG: Final = "aegis-api"


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=_PROG,
        description=(
            "AEGIS-PROCURE control-plane API (also serves the MCP endpoint at /mcp). "
            "No authentication is provided; intended for a client on the same machine."
        ),
    )
    parser.add_argument(
        "--host",
        default=server._env_default(HOST_ENV_VAR, DEFAULT_API_HOST),
        help=f"bind host (env {HOST_ENV_VAR}; default {DEFAULT_API_HOST}); strict air-gap "
        "mode only allows 127.0.0.1, ::1 or localhost",
    )
    parser.add_argument(
        "--port",
        default=server._env_default(PORT_ENV_VAR, str(DEFAULT_API_PORT)),
        type=server._port,
        help=f"bind port (env {PORT_ENV_VAR}; default {DEFAULT_API_PORT}; 1-65535)",
    )
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="non-strict mode only: allow binding a non-loopback host "
        "(never allowed under AEGIS_AIRGAP_STRICT=1)",
    )
    return parser


#: Seconds uvicorn waits for in-flight requests after SIGTERM/SIGINT before cancelling them.
_GRACEFUL_SHUTDOWN_S = 30


def main(argv: Sequence[str] | None = None) -> None:
    """Run the API (and the mounted ``/mcp`` endpoint) with uvicorn.

    Exit codes: 0 normal shutdown (Ctrl-C or SIGTERM), 2 invalid options (argparse),
    3 bind refused (non-loopback host under strict air-gap mode, or without
    ``--allow-remote``). Logs go to stderr through the redaction filter; no banner.
    """
    import uvicorn

    server.install_log_redaction()
    server._configure_logging()
    server.install_log_redaction()
    parser = _build_arg_parser()
    args = parser.parse_args(None if argv is None else list(argv))
    host = str(args.host).strip()
    if not host:
        parser.error("invalid host: must not be empty")
    server._log_startup_posture()

    refusal = server._check_http_bind(host, allow_remote=args.allow_remote)
    if refusal is not None:
        logger.error("startup: %s", refusal)
        sys.stderr.write(f"{_PROG}: error: {refusal}\n")
        sys.stderr.flush()
        raise SystemExit(server.EXIT_BIND_REFUSED)

    logger.warning(
        "serving API and MCP on %s:%d (no authentication; local use only)", host, args.port
    )
    try:
        with server._sigterm_as_keyboard_interrupt():
            uvicorn.run(
                app,
                host=host,
                port=args.port,
                log_level="info",
                log_config=None,
                access_log=False,
                lifespan="on",
                server_header=False,
                timeout_graceful_shutdown=_GRACEFUL_SHUTDOWN_S,
            )
    except KeyboardInterrupt:
        sys.stderr.write(f"{_PROG}: interrupted, shutting down\n")
        sys.stderr.flush()


if __name__ == "__main__":
    main()
