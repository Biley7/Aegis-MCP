# Design Document

## Overview

Spec 1 builds the foundation of AEGIS-PROCURE MCP: the frozen Pydantic contracts consumed by every later Spec, the air-gap security guard and model router, deterministic IFC/PDF ingestion, and five deterministic solver modules that act as the "epistemic firewall" separating LLM reasoning from arithmetic, unit conversion, and compliance proofs.

Nothing in this Spec invokes an LLM. Nothing in this Spec implements FastMCP, FastAPI, the UI, specialists, datasets, or the benchmark. Those belong to Specs 2 and 3 per `.kiro/steering/aegis-architecture.md`.

### Key decisions

| Decision | Choice | Rationale |
|---|---|---|
| Contract immutability | `ConfigDict(frozen=True, extra="forbid")` on every shared contract | Prevents silent drift once Specs 2/3 depend on them; unknown fields fail loudly instead of being dropped |
| Mutation pattern | "Copy-with-changes" via `model_copy(update=...)` wherever a pipeline stage must evolve a record (e.g., resolving precedence, adding a clarification round) | Frozen models cannot be mutated in place; all stages append new frozen records rather than editing history |
| Enum discipline | Dedicated `enum.Enum`/`StrEnum`-like classes for `Verdict` and `AegisMode`; `Literal[...]` for closed string sets that are naturally string-like (price_status, message types, source_type, gate decisions, model tiers) | Matches explicit spec wording ("exactly", "Literal") and keeps JSON schema simple |
| Units | A small internal unit-dimension registry in `compliance_z3.py` and a separate one in `bid_accounting.py` (quantity units, not engineering units) | Compliance units (kA, V, Tons, GPM...) and bid quantity units (ft, m, Tons thermal vs refrigeration) are different domains with different conversion tables; keeping them separate avoids one module needing to know about the other's dimension space |
| Air-gap enforcement point | Monkeypatch `socket.socket.connect`, `httpx.HTTPTransport.handle_request`, and `httpx.AsyncHTTPTransport.handle_async_request` inside a context manager/decorator | These are the lowest common chokepoints that both raw sockets and httpx (sync+async) funnel through, without needing to patch every call site |
| CWICR for Spec 1 | `CwicrRepository` protocol + `SqliteCwicrRepository` test/dev implementation | Spec 1 needs a real, testable repository shape without owning the real catalog (that is Spec 2's dataset work) |
| IFC regression fixtures | Generated programmatically in test setup via `ifcopenshell.api`, not checked in as static files | Keeps the critical SCCR/quantity regression case executable and inspectable, and avoids any "fabricated dataset" ambiguity |
| Z3 usage scope | Z3 is used for the inequality/range/enum-membership *proof* step only; unit normalization is plain deterministic Python that runs before constraints are handed to Z3 | Keeps Z3's role auditable and narrow: it proves the already-normalized numeric/boolean/enum constraint, it does not do unit math |

## Architecture

### High-level module map

```mermaid
flowchart TB
    subgraph Contracts["contracts.py (frozen, shared)"]
        C1[Verdict / AegisMode]
        C2[ProvenanceCitation / TelemetryRecord / ContextTuple]
        C3[BIM & Compliance models]
        C4[Bid Leveling & CNP models]
        C5[Schedule & Equivalents models]
        C6[Prequal models]
        C7[Governance & Pipeline models]
    end

    subgraph Config["config.py"]
        CFG[AegisSettings]
        GUARD[enforce_airgap_guard]
        ROUTER[ModelRouter]
    end

    subgraph Ingestion["ingestion/"]
        IFC[ifc_bridge.py]
        PDF[docling_parser.py]
    end

    subgraph Solvers["solvers/ (no LLM imports)"]
        S1[precedence_graph.py]
        S2[compliance_z3.py]
        S3[bid_accounting.py]
        S4[schedule_mc.py]
        S5[prequal_scorer.py]
    end

    IFC --> C3
    PDF --> C2
    S1 --> C3
    S2 --> C3
    S2 --> S1
    S3 --> C4
    S4 --> C5
    S5 --> C6
    CFG --> ROUTER
    GUARD --> ROUTER
```

`ROUTER` (ModelRouter) is foundational plumbing only: it decides *which* model tier/backend would be used and enforces loading discipline. It is not invoked by any solver. Solvers depend only on `contracts.py`.

### Package layout (Spec 1 scope)

```text
src/aegis_procure/
├── __init__.py
├── contracts.py
├── config.py
├── ingestion/
│   ├── __init__.py
│   ├── ifc_bridge.py
│   └── docling_parser.py
└── solvers/
    ├── __init__.py
    ├── precedence_graph.py
    ├── compliance_z3.py
    ├── bid_accounting.py
    ├── schedule_mc.py
    └── prequal_scorer.py
tests/
├── test_solvers.py
├── test_airgap_guard.py
├── test_ingestion.py
└── test_contracts.py
pyproject.toml
.env.example   (unchanged)
```

`specialists/` and `services/__init__.py` already exist as empty placeholders from repo scaffolding; Spec 1 does not add content to them. `src/aegis_procure/server.py` and `api.py` are **not** created in Spec 1 — the `aegis-mcp` CLI entry point is deferred to Spec 2 per the architecture's explicit instruction. `pyproject.toml` will therefore define the package and dev tooling but no `[project.scripts]` entry yet.

## Components and Interfaces

### 1. `contracts.py`

All models use `from __future__ import annotations`, Pydantic v2, Python 3.11 typing (`X | None`, `Literal`, `tuple[...]`).

#### 1.1 Enums

```python
class Verdict(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    ALERT = "ALERT"
    MANUAL_CHECK = "MANUAL_CHECK"
    NA = "NA"


class AegisMode(str, Enum):
    AIRGAPPED = "airgapped"
    CLOUD = "cloud"
    HYBRID_PARETO = "hybrid_pareto"
```

#### 1.2 Base model

```python
class FrozenModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)
```

All shared contracts inherit `FrozenModel` unless explicitly noted as mutable (none are — every shared contract is frozen per Spec requirement 2.1).

#### 1.3 `ProvenanceCitation`

```python
class ProvenanceCitation(FrozenModel):
    source_type: Literal[
        "pdf_text",
        "pdf_table",
        "ifc_bim",
        "cwicr_db",
        "oem_catalog",
        "prequal_registry",
    ]
    doc_id: str
    page_no: int | None = None
    section: str | None = None
    row_idx: int | None = None
    bbox: tuple[float, float, float, float] | None = None
    ifc_guid: str | None = None
    cwicr_id: str | None = None
    oem_sku: str | None = None
    quote: str

    @field_validator("doc_id", "quote")
    @classmethod
    def _non_empty(cls, v: str) -> str: ...

    @field_validator("page_no", "row_idx")
    @classmethod
    def _non_negative(cls, v: int | None) -> int | None: ...

    @field_validator("bbox")
    @classmethod
    def _valid_bbox(cls, v: tuple[float, float, float, float] | None):
        # x0 <= x1 and y0 <= y1 and all finite
        ...

    @model_validator(mode="after")
    def _at_least_one_identifier(self) -> "ProvenanceCitation":
        # one of doc_id-with-page/row/section, ifc_guid, cwicr_id, oem_sku
        # must be meaningfully populated for the declared source_type
        ...
```

#### 1.4 `TelemetryRecord`

```python
class TelemetryRecord(FrozenModel):
    mode: AegisMode
    airgap_enforced: bool
    models_used: list[str]
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    latency_ms: float = Field(ge=0)
    cost_usd: float = Field(ge=0)
```

#### 1.5 `ContextTuple`

```python
class ContextTuple(FrozenModel):
    instruction: str
    curated_context: dict[str, Any]
    allowed_tools: list[str]
    model_tier: Literal["fast_extract", "deep_reason", "deterministic"]
```

#### 1.6 BIM and compliance contracts

```python
class BimPropertyValue(FrozenModel):
    name: str
    value: str | float | int | bool | None
    unit: str | None = None


class BimElementSnapshot(FrozenModel):
    ifc_guid: str
    ifc_class: str
    name: str | None = None
    storey: str | None = None
    container: str | None = None
    room: str | None = None
    property_sets: dict[str, list[BimPropertyValue]] = Field(default_factory=dict)
    quantities: dict[str, float] = Field(default_factory=dict)
    revision_id: str


class BimChangeType(str, Enum):
    ADDED = "ADDED"
    DELETED = "DELETED"
    PROPERTY_MODIFIED = "PROPERTY_MODIFIED"
    QUANTITY_MODIFIED = "QUANTITY_MODIFIED"
    TYPE_CHANGED = "TYPE_CHANGED"
    CONTAINER_CHANGED = "CONTAINER_CHANGED"


class BimDiffDelta(FrozenModel):
    ifc_guid: str
    change_types: list[BimChangeType]  # one delta may carry multiple flags
    property_changes: dict[str, tuple[Any, Any]] = Field(default_factory=dict)  # name -> (old, new)
    quantity_changes: dict[str, tuple[float, float]] = Field(
        default_factory=dict
    )  # name -> (old, new)
    old_ifc_class: str | None = None
    new_ifc_class: str | None = None
    old_container: str | None = None
    new_container: str | None = None
    revision_from: str
    revision_to: str


class SpecRequirement(FrozenModel):
    requirement_id: str
    authority: Literal["RFI", "ADDENDUM", "BIM_REV_B", "BASE_SPEC"]
    parameter: str
    operator: Literal[">=", "<=", "==", "range", "flag", "enum_in"]
    required_value: str | float | bool | list[str]
    unit: str | None = None
    timestamp: datetime | None = None  # UTC-aware when present
    citation: ProvenanceCitation


class SubmittalClaim(FrozenModel):
    requirement_id: str
    claimed_value: str | float | bool | None
    unit: str | None = None
    citation: ProvenanceCitation


class ClauseAuditResult(FrozenModel):
    requirement_id: str
    verdict: Verdict
    required_value: str | float | bool | list[str]
    claimed_value: str | float | bool | None
    unit_normalized: bool
    citations: list[ProvenanceCitation]
    rationale: str


class ComplianceReport(FrozenModel):
    report_id: str
    package_id: str
    results: list[ClauseAuditResult]
    generated_at: datetime
```

`BimDiffDelta.change_types` is a list (not a single enum) because the spec explicitly requires distinguishing simultaneous quantity and property modifications on the same element; `quantity_changes` and `property_changes` are separate dicts so a consumer can tell `SCCR: 65kA -> 100kA` (property) apart from `Quantity: 2 -> 3` (quantity) even when both occur on one GUID.

#### 1.7 Bid leveling and CNP contracts

```python
class QuoteLineItem(FrozenModel):
    vendor_id: str
    line_id: str
    description: str
    raw_quantity: float
    raw_unit: str
    normalized_quantity: float | None = None
    normalized_unit: str | None = None
    unit_price: float | None = None
    extended_amount: float | None = None
    price_status: Literal[
        "PRICED",
        "INCLUDED_ZERO",
        "BLANK_MISSING",
        "FOOTNOTE_EXCLUDED",
        "AMBIGUOUS_TBD",
    ]
    footnote_text: str | None = None
    cwicr_id: str | None = None
    citation: ProvenanceCitation


class PlugCostAdjustment(FrozenModel):
    line_id: str
    reason: Literal["FOOTNOTE_EXCLUDED", "BLANK_MISSING", "AMBIGUOUS_TBD"]
    plug_amount_usd: float
    cwicr_id: str | None = None
    citation: ProvenanceCitation


class CnpMessage(FrozenModel):
    round_no: int = Field(ge=1, le=2)
    message_type: Literal["cfp", "propose", "refine", "refuse", "accept"]
    vendor_id: str
    line_id: str
    payload: dict[str, Any]
    timestamp: datetime


class CnpClarificationTrace(FrozenModel):
    line_id: str
    vendor_id: str
    messages: list[CnpMessage]
    terminated: bool
    termination_reason: Literal["ACCEPTED", "ROUND_LIMIT_REACHED", "VENDOR_REFUSED"]


class VendorLeveledBid(FrozenModel):
    vendor_id: str
    line_items: list[QuoteLineItem]
    plug_adjustments: list[PlugCostAdjustment]
    clarification_traces: list[CnpClarificationTrace]
    base_quoted_total_usd: float
    plug_cost_total_usd: float
    revision_adjustment_total_usd: float
    true_landed_cost_usd: float


class BidLevelingReport(FrozenModel):
    report_id: str
    package_id: str
    vendor_bids: list[VendorLeveledBid]
    generated_at: datetime
```

`QuoteLineItem` keeps `raw_quantity`/`raw_unit` permanently alongside `normalized_quantity`/`normalized_unit`; the bid accounting solver is required to populate the normalized pair without ever touching the raw pair.

#### 1.8 Schedule risk and equivalents contracts

```python
class BomScheduleNode(FrozenModel):
    node_id: str
    description: str
    depends_on: list[str] = Field(default_factory=list)
    is_critical_path: bool
    supplier_lead_time_weeks_p50: float = Field(ge=0)


class LeadTimeForecast(FrozenModel):
    node_id: str
    p50_weeks: float = Field(ge=0)
    p80_weeks: float = Field(ge=0)
    p95_weeks: float = Field(ge=0)
    slip_probability: float = Field(ge=0, le=1)
    expected_slip_days_p80: float
    ld_exposure_usd: float = Field(ge=0)
    risk_drivers: list[str]


class OemEquivalentMatch(FrozenModel):
    original_requirement_id: str
    candidate_oem_sku: str
    candidate_description: str
    match_confidence: float = Field(ge=0, le=1)
    citation: ProvenanceCitation


class ScheduleRiskReport(FrozenModel):
    report_id: str
    package_id: str
    nodes: list[BomScheduleNode]
    forecasts: list[LeadTimeForecast]
    equivalents: list[OemEquivalentMatch]
    generated_at: datetime
```

`expected_slip_days_p80` is intentionally not constrained `ge=0` at the contract level (a forecast could in principle show an *ahead-of-schedule* expectation); the solver's LD formula applies `max(0, ...)` explicitly, keeping the clamping logic visible in the solver rather than hidden in a validator.

#### 1.9 Vendor prequalification contracts

```python
class VendorPrequalScorecard(FrozenModel):
    vendor_id: str
    license_valid: bool | None
    osha_evidence_present: bool | None
    emr: float | None = Field(default=None, ge=0)
    bonding_capacity_usd: float | None = Field(default=None, ge=0)
    bid_value_usd: float
    historical_schedule_variance_days: float | None = None
    risk_triggers: list[str]
    numeric_score: float
    citations: list[ProvenanceCitation]
    verdict: Verdict


class PrequalificationReport(FrozenModel):
    report_id: str
    package_id: str
    scorecards: list[VendorPrequalScorecard]
    generated_at: datetime
```

`numeric_score` (continuous risk score) and `verdict` (five-state) are both present but independently computed fields — the design explicitly forbids deriving one from the other through an implicit shortcut (see Correctness Property 8.3).

#### 1.10 Governance and pipeline contracts

```python
class HcailGateDecision(FrozenModel):
    decision: Literal["RECOMMEND_AWARD", "HOLD_FOR_CLARIFICATION", "ESCALATE_MANUAL_CHECK"]
    rationale: str
    requires_human_approval: bool
    triggering_verdicts: list[Verdict]
    decided_at: datetime


class AuditValidationReport(FrozenModel):
    report_id: str
    checks_performed: list[str]
    inconsistencies_found: list[str]
    is_valid: bool
    generated_at: datetime


class ProcurementPipelineResult(FrozenModel):
    pipeline_id: str
    package_id: str
    compliance_report: ComplianceReport
    bid_leveling_report: BidLevelingReport
    schedule_risk_report: ScheduleRiskReport
    prequalification_report: PrequalificationReport
    validation_report: AuditValidationReport
    gate_decision: HcailGateDecision
    provenance: list[ProvenanceCitation]
    telemetry: list[TelemetryRecord]
    completed_at: datetime


class ArcherBenchmarkMetrics(FrozenModel):
    union_accuracy: float = Field(ge=0, le=1)
    hallucination_rate: float = Field(ge=0, le=1)
    avg_latency_ms: float = Field(ge=0)
    avg_cost_usd: float = Field(ge=0)
```

`ProcurementPipelineResult` holds exactly one of each of the four specialist reports (compliance, bid leveling, schedule risk, prequalification), matching the fixed ARCHER H5 execution sequence. `ArcherBenchmarkMetrics` is defined now so Spec 3 consumes it unchanged.

### 2. `config.py`

#### 2.1 `AegisSettings`

```python
class AegisSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    aegis_mode: AegisMode = AegisMode.AIRGAPPED
    aegis_airgap_strict: bool = True

    ollama_host: str = "http://127.0.0.1:11434"
    ollama_fast_model: str = "gemma4:e4b"
    ollama_reason_model: str = "qwen3.5"
    ollama_keep_alive: str = "2m"

    gemini_api_key: str | None = None
    gemini_fast_model: str = "gemini-2.5-flash"
    gemini_reason_model: str = "gemini-2.5-pro"

    def __repr__(self) -> str:
        # redacts gemini_api_key
        ...
```

Tests construct `AegisSettings(_env_file=None, **overrides)` or pass an explicit dict to avoid touching the real process environment, satisfying "testable settings construction without modifying the real environment."

#### 2.2 `AirGapViolationError`

```python
class AirGapViolationError(RuntimeError):
    def __init__(self, destination: str, *, reason: str = "non-localhost destination blocked"): ...
```

#### 2.3 `enforce_airgap_guard`

```python
_ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1"}


@contextmanager
def enforce_airgap_guard(settings: AegisSettings) -> Iterator[None]:
    """
    Patches socket.socket.connect, httpx.HTTPTransport.handle_request, and
    httpx.AsyncHTTPTransport.handle_async_request for the duration of the
    context. No-op if settings.aegis_airgap_strict is False.
    Restores the original callables on exit, including on exception.
    """
    ...


def is_allowed_destination(host: str) -> bool:
    """Normalizes host (strips brackets/scope id, lowercases) and checks
    against _ALLOWED_HOSTS. Does not perform DNS resolution itself —
    callers resolve first and pass the resolved literal through this
    same check so hostname spoofing cannot bypass it."""
    ...
```

Enforcement detail for "reject DNS-resolved external destinations": the socket patch wraps `connect` *after* the address tuple has already been resolved to an IP literal by the caller (the normal Python socket flow resolves before calling `connect`), so the guard checks the literal IP, not the original hostname string — a hostname that resolves externally cannot present as `127.0.0.1` at this layer. The httpx patches check the request URL host, and for any host that is not already a loopback literal, the guard performs its own `socket.getaddrinfo` resolution and blocks if none of the resolved addresses are loopback, closing the hostname-rebinding gap.

**Documented limitation**: this is a process-level, Python-API guard. It cannot prevent outbound traffic from non-Python subprocesses, compiled extensions that bypass the `socket`/`httpx` layers, or raw file-descriptor tricks. It is not an operating-system firewall or network namespace boundary. The design document and README (Spec 3) must state this explicitly; Spec 1's tests only claim coverage of the three specified channels (sync socket, httpx sync, httpx async).

#### 2.4 `ModelRouter`

```python
class ModelTierSelection(FrozenModel):
    backend: Literal["ollama", "gemini", "deterministic"]
    model_name: str | None
    keep_alive: str | None


class ModelRouter:
    def __init__(self, settings: AegisSettings) -> None: ...

    def route(self, context: ContextTuple) -> ModelTierSelection:
        """Pure decision function: given mode + strict flag + model_tier,
        returns which backend/model would be used. Never calls the model."""
        ...

    def load(self, selection: ModelTierSelection) -> None:
        """Tracks currently-resident local model; if selection.backend ==
        'ollama' and a different Ollama model is currently resident,
        unloads it first (sequential loading), then marks the new one
        resident with the configured keep_alive."""
        ...

    @property
    def currently_loaded_ollama_model(self) -> str | None: ...
```

`route()` raises `AirGapViolationError` if it would otherwise select `gemini` while `settings.aegis_airgap_strict` is `True`. `model_tier == "deterministic"` always returns `backend="deterministic", model_name=None` regardless of mode — this is the tier solvers would be tagged with if they ever needed a `ContextTuple`, though in Spec 1 solvers are called directly with typed arguments, not through the router. `load()` is a bookkeeping simulation (no real Ollama HTTP call in Spec 1) sufficient to test sequential-loading discipline; Spec 2 wires it to the real Ollama HTTP API.

### 3. `ingestion/ifc_bridge.py`

```python
def load_ifc(path: str | Path) -> ifcopenshell.file: ...


def extract_snapshot(ifc_file, element, revision_id: str) -> BimElementSnapshot:
    """Reads GlobalId, is_a(), Name, containing storey/room (via
    ifcopenshell.util.element.get_container / get_pset), psets via
    ifcopenshell.util.element.get_psets(), and quantities via the
    same API's quantity sets."""
    ...


def extract_all_snapshots(ifc_file, revision_id: str) -> list[BimElementSnapshot]: ...


def diff_revisions(
    file_a_path: str | Path,
    file_b_path: str | Path,
    revision_from: str,
    revision_to: str,
) -> list[BimDiffDelta]:
    """
    1. Attempt ifcdiff.IfcDiff(file_a_path, file_b_path,
       relationships=["property", "type", "container"]).diff() and capture
       its added/deleted/changed GUID sets.
    2. Independently compute a deterministic snapshot-to-snapshot comparison
       (extract_all_snapshots on both revisions, join by GlobalId) that
       detects property value changes, quantity changes, type changes, and
       container changes by direct dict comparison.
    3. Union (1) and (2): an element is ADDED/DELETED per set membership;
       for elements present in both, compare old vs new BimElementSnapshot
       and emit a BimDiffDelta tagged with whichever of
       PROPERTY_MODIFIED / QUANTITY_MODIFIED / TYPE_CHANGED /
       CONTAINER_CHANGED apply (a single GUID can carry multiple tags).
    4. Step 2 is authoritative for correctness; step 1's output is used only
       to corroborate/annotate, so a missing or differently-shaped IfcDiff
       API in the installed ifcopenshell version degrades gracefully
       (logged, not fatal) rather than breaking ingestion.
    """
    ...
```

If the installed `ifcopenshell` version's `IfcDiff` constructor signature does not accept `relationships=`, the implementation introspects the callable's signature at runtime and calls it with whatever subset of keyword arguments it supports, falling back to a positional/default call. This satisfies "use the supported IfcDiff API discovered in the installed version" without hardcoding an assumption.

### 4. `ingestion/docling_parser.py`

```python
def parse_pdf(path: str | Path, *, settings: AegisSettings) -> list[ProvenanceCitation]:
    """
    Returns typed text/table extraction results as provenance-bearing
    records (ProvenanceCitation with source_type in {pdf_text, pdf_table}).
    """
    if settings.aegis_airgap_strict and not _docling_artifacts_cached():
        return _parse_with_pdfplumber(path)
    try:
        return _parse_with_docling(path)
    except DoclingUnavailableError:
        return _parse_with_pdfplumber(path)


def _docling_artifacts_cached() -> bool:
    """Checks the local Docling/Hugging Face cache directory for the
    required model artifacts without making a network call."""
    ...


def _parse_with_docling(path) -> list[ProvenanceCitation]: ...
def _parse_with_pdfplumber(path) -> list[ProvenanceCitation]: ...
```

Both backends populate `doc_id` (derived from filename), `page_no`, `row_idx` (for table cells, 0-indexed), and `bbox` when the source format exposes coordinates; `pdfplumber` always exposes bbox for words/table cells, so the fallback path never needs to fabricate one. `quote` carries the literal extracted text/cell value.

### 5. Solvers

#### 5.1 `solvers/precedence_graph.py`

```python
_AUTHORITY_RANK = {"RFI": 3, "ADDENDUM": 2, "BIM_REV_B": 1, "BASE_SPEC": 0}


class PrecedenceResolution(FrozenModel):
    parameter: str
    winning_requirement: SpecRequirement
    superseded_requirements: list[SpecRequirement]


def resolve_precedence(candidates: list[SpecRequirement]) -> PrecedenceResolution:
    """
    Groups by `parameter`. Within a group:
      1. Highest _AUTHORITY_RANK wins.
      2. Tie on authority -> later UTC timestamp wins.
      3. Tie on authority and timestamp (including both None/missing) ->
         deterministic fallback: lexicographically smallest requirement_id
         wins, so the result is reproducible rather than arbitrary.
    A missing or unparseable timestamp is treated as the earliest possible
    value for comparison purposes only — it never raises, and the
    original SpecRequirement (with its original timestamp field, None or
    otherwise) is preserved unchanged in the output.
    """
    ...
```

Every input `SpecRequirement` ends up in exactly one of `winning_requirement` or `superseded_requirements` — nothing is dropped, and the `citation` field on each is untouched, satisfying the "never discard" and "preserve both citations" requirements.

#### 5.2 `solvers/compliance_z3.py`

```python
_UNIT_DIMENSIONS: dict[str, tuple[str, float]] = {
    # unit -> (dimension, factor to SI base unit)
    "A": ("current", 1.0),
    "kA": ("current", 1_000.0),
    "V": ("voltage", 1.0),
    "kV": ("voltage", 1_000.0),
    "kW": ("power", 1_000.0),
    "Tons": ("cooling_capacity", 3.5168),  # refrigeration tons -> kW_th
    "GPM": ("flow", 0.0630902),  # -> L/s
    "L/s": ("flow", 1.0),
}


def normalize(value: float, unit: str) -> tuple[float, str]:
    """Returns (value_in_dimension_base_unit, dimension). Raises
    UnsupportedUnitError for an unknown unit string."""
    ...


def evaluate_clause(requirement: SpecRequirement, claim: SubmittalClaim) -> ClauseAuditResult:
    """
    1. If claim.claimed_value is None -> ALERT (missing source evidence).
    2. If claim.claimed_value is a string that fails to parse as the
       expected type for requirement.operator (e.g. "TBD", "per site
       walk", garbage) -> MANUAL_CHECK.
    3. If requirement.operator == "flag" -> direct boolean compare -> PASS/FAIL.
    4. If requirement.operator == "enum_in" -> set membership -> PASS/FAIL.
       (Aluminum vs Copper is modeled as enum_in with a required set of
       {"Copper"} and claimed "Aluminum" -> FAIL.)
    5. Else (">=", "<=", "==", "range") -> both requirement.unit and
       claim.unit must resolve to the same dimension via normalize();
       mismatched dimensions -> raise IncompatibleDimensionError, caught
       at the call boundary and surfaced as MANUAL_CHECK with a rationale
       stating the mismatch (never silently compared as raw numbers).
    6. For same-dimension numeric comparisons, build a Z3 Real/Bool
       constraint from the normalized values and requirement.operator,
       call Solver().check(), and map SAT/UNSAT to PASS/FAIL.
    7. requirement.operator may be explicitly tagged not-applicable via a
       requirement-level `applies: bool` upstream filter (handled by the
       caller before invoking evaluate_clause) -> NA is returned by the
       caller without invoking Z3 at all when a requirement does not apply
       to the submittal's scope.
    Original and normalized values are both retained: ClauseAuditResult
    carries claimed_value/required_value verbatim plus unit_normalized:bool;
    the normalized numeric intermediates are not separately persisted on the
    contract (they are reconstructible from value+unit), avoiding duplicate
    sources of truth.
    """
    ...
```

#### 5.3 `solvers/bid_accounting.py`

```python
class CwicrRepository(Protocol):
    def lookup(self, cwicr_id: str) -> CwicrRate | None: ...


class CwicrRate(FrozenModel):
    cwicr_id: str
    description: str
    unit: str
    unit_cost_usd: float = Field(ge=0)


class SqliteCwicrRepository:
    """Backed by a temp SQLite file in tests; Spec 2 supplies the real catalog."""

    def __init__(self, db_path: str | Path) -> None: ...
    def lookup(self, cwicr_id: str) -> CwicrRate | None: ...


_QUANTITY_UNIT_FACTORS = {
    ("ft", "m"): 0.3048,
    ("Tons", "kW_th"): 3.5168,  # documented convention: refrigeration ton -> kW thermal
}


def classify_price_status(
    raw_cell: RawVendorCell,
) -> Literal["PRICED", "INCLUDED_ZERO", "BLANK_MISSING", "FOOTNOTE_EXCLUDED", "AMBIGUOUS_TBD"]:
    """RawVendorCell carries: value_text, explicit_zero_included: bool,
    footnote_text: str | None. Mapping:
      - blank/None value_text -> BLANK_MISSING
      - footnote_text present and non-empty -> FOOTNOTE_EXCLUDED
      - value_text matches /^(tbd|per site walk)$/i -> AMBIGUOUS_TBD
      - value_text == "0"/"0.00" and explicit_zero_included -> INCLUDED_ZERO
      - otherwise a parseable non-negative number -> PRICED
    """
    ...


def convert_quantity(value: float, from_unit: str, to_unit: str) -> float:
    """Looks up (from_unit, to_unit) or its inverse in _QUANTITY_UNIT_FACTORS;
    raises IncompatibleUnitError if the pair is not a documented conversion."""
    ...


def reconcile_revision_quantity(
    quoted_quantity: float,
    revised_quantity: float,
    unit_price: float,
) -> RevisionAdjustment:
    """
    additional_quantity = max(0, revised_quantity - quoted_quantity)
    additional_cost_usd = additional_quantity * unit_price
    Returns a RevisionAdjustment carrying quoted_quantity, revised_quantity,
    additional_quantity, additional_cost_usd — never recomputes
    revised_quantity * unit_price as a replacement total (that would double
    count the originally quoted portion).
    """
    ...


def compute_true_landed_cost(
    base_quoted_total_usd: float,
    plug_adjustments: list[PlugCostAdjustment],
    revision_adjustments: list[RevisionAdjustment],
) -> LandedCostBreakdown:
    """true_landed_cost_usd = base_quoted_total_usd
      + sum(a.plug_amount_usd for a in plug_adjustments)
      + sum(r.additional_cost_usd for r in revision_adjustments)
    All three components remain separately accessible on the
    LandedCostBreakdown result."""
    ...
```

`AMBIGUOUS_TBD` lines are surfaced to the caller (bid leveling specialist, Spec 2) with an implied `Verdict.MANUAL_CHECK`; Spec 1's solver returns the classification and leaves verdict emission to the caller/report assembly step, since `QuoteLineItem` itself has no verdict field — `BidLevelingReport` assembly (future consumer) is expected to map `AMBIGUOUS_TBD` lines to `MANUAL_CHECK` in its own audit layer. This mapping rule is documented here so Spec 2 does not reinvent it.

#### 5.4 `solvers/schedule_mc.py`

```python
SEED = 42
TRIALS = 5000


class RiskDistribution(FrozenModel):
    node_id: str
    kind: Literal["triangular", "pert"]
    low_weeks: float = Field(ge=0)
    mode_weeks: float = Field(ge=0)
    high_weeks: float = Field(ge=0)
    risk_driver: str

    @model_validator(mode="after")
    def _ordered(self) -> "RiskDistribution":
        # low <= mode <= high
        ...


def simulate(
    nodes: list[BomScheduleNode],
    distributions: list[RiskDistribution],
    ld_per_day_usd: float,
) -> list[LeadTimeForecast]:
    """
    rng = numpy.random.default_rng(SEED)
    For each node with a distribution, draw TRIALS samples (triangular via
    rng.triangular, or a PERT approximation built from a Beta draw scaled
    to [low, high] with the mode shaping parameter). Propagate delay along
    `depends_on` edges via a topological traversal: a node's effective
    completion-time samples are
        max(own_lead_time_samples, max(dependency_completion_samples))
    computed only over its transitive dependency set — nodes with no path
    to/from the perturbed node never receive its samples.
    p50/p80/p95 = numpy.percentile(completion_samples, [50, 80, 95]).
    slip_probability = mean(completion_samples > node.supplier_lead_time_weeks_p50)
    expected_slip_days_p80 = (p80_weeks - supplier_lead_time_weeks_p50) * 7
    ld_exposure_usd = max(0.0, expected_slip_days_p80) * ld_per_day_usd
    risk_drivers = the risk_driver strings of distributions that
      contributed (directly or transitively) to this node's samples —
      never fabricated, always traced from input distributions.
    """
    ...
```

#### 5.5 `solvers/prequal_scorer.py`

```python
_WEIGHTS = {
    "license": 0.20,
    "osha": 0.15,
    "emr": 0.25,
    "bonding": 0.15,
    "schedule_variance": 0.25,
}


def classify_emr(emr: float | None) -> Literal["PASS_BAND", "FLAG_BAND", "FAIL_BAND", "MISSING"]:
    if emr is None:
        return "MISSING"
    if emr <= 1.0:
        return "PASS_BAND"
    if emr <= 1.25:
        return "FLAG_BAND"
    return "FAIL_BAND"


def score_vendor(evidence: VendorEvidenceInput) -> VendorPrequalScorecard:
    """
    Computes numeric_score as a weighted sum over available evidence only;
    missing fields are excluded from both the numerator and the weight
    denominator (re-normalized), and recorded in risk_triggers as
    "MISSING:<field>" rather than defaulted to a best/worst numeric value.

    Verdict derivation (independent of numeric_score):
      - Any required evidence field missing -> Verdict.ALERT
        (missing/corrupted source evidence, per the five-state contract).
      - EMR FAIL_BAND, license invalid, or OSHA evidence absent (when
        present-but-negative, not missing) -> Verdict.FAIL.
      - EMR FLAG_BAND with all other evidence present and acceptable ->
        Verdict.MANUAL_CHECK (a FLAG band is inherently a human-judgment
        trigger, never silently treated as PASS or forced to FAIL).
      - All evidence present and within acceptable bands -> Verdict.PASS.
    numeric_score is reported alongside verdict but never substitutes for it.
    """
    ...
```

## Data Models

Summarized above in full within Components and Interfaces. Relationships:

```mermaid
erDiagram
    SpecRequirement ||--o{ ClauseAuditResult : audited_by
    SubmittalClaim ||--o{ ClauseAuditResult : audited_by
    ClauseAuditResult }o--|| ComplianceReport : aggregates_into
    QuoteLineItem }o--|| VendorLeveledBid : aggregates_into
    VendorLeveledBid }o--|| BidLevelingReport : aggregates_into
    BomScheduleNode ||--o{ LeadTimeForecast : forecasted_by
    LeadTimeForecast }o--|| ScheduleRiskReport : aggregates_into
    VendorPrequalScorecard }o--|| PrequalificationReport : aggregates_into
    ComplianceReport ||--|| ProcurementPipelineResult : feeds
    BidLevelingReport ||--|| ProcurementPipelineResult : feeds
    ScheduleRiskReport ||--|| ProcurementPipelineResult : feeds
    PrequalificationReport ||--|| ProcurementPipelineResult : feeds
    ProvenanceCitation }o--o{ BimElementSnapshot : cites
```

## Error Handling

| Condition | Handling |
|---|---|
| Unknown/unsupported engineering or quantity unit | Raise `UnsupportedUnitError` (compliance) / `IncompatibleUnitError` (bid accounting); caller converts to `MANUAL_CHECK`/`ALERT` at the report layer, never silently compared |
| Cross-dimension comparison (e.g., kA vs GPM) | Raise `IncompatibleDimensionError`; never evaluated numerically |
| Missing claimed value | `Verdict.ALERT` |
| Ambiguous/unparseable claimed value (`"TBD"`, garbage) | `Verdict.MANUAL_CHECK` |
| Missing/invalid timestamp in precedence resolution | Handled via deterministic fallback ordering; never raises, never drops the requirement |
| IfcDiff API shape mismatch in installed ifcopenshell version | Logged and skipped; deterministic snapshot comparison remains authoritative |
| Docling model artifacts not cached under strict air-gap mode | Falls back to `pdfplumber`; never raises `AirGapViolationError` for this, never attempts a download |
| Attempted outbound call to a non-loopback destination under strict mode | Raise `AirGapViolationError` (never a generic `ConnectionError`/`OSError`) |
| Attempted cloud model selection under strict air-gap mode | `ModelRouter.route()` raises `AirGapViolationError` |
| Unexpected/unknown field on any frozen contract | Pydantic `ValidationError` at construction (via `extra="forbid"`) |
| Mutation attempt on a frozen contract | Pydantic raises on attribute assignment (via `frozen=True`) |
| Vendor cell ambiguous pricing (`AMBIGUOUS_TBD`) | Classified, not raised; downstream report assembly maps it to `Verdict.MANUAL_CHECK` |
| Negative/invalid Monte Carlo distribution parameters | `ValidationError` from `RiskDistribution`'s `model_validator` before simulation runs |
| EMR present but evidence otherwise missing | `Verdict.ALERT`, `numeric_score` computed only over available fields |

## Testing Strategy

- **Unit + property tests** (`pytest` + `hypothesis` for Python) for all solver modules and contract behaviors identified below as PROPERTY.
- **Example/regression tests** for the explicitly named scenarios in the spec (65kA/100kA, Aluminum/Copper, RFI #104, switchgear 2→3, $0/blank/footnote/TBD pricing, fixed-seed MC, EMR thresholds) — these remain as literal fixed-input tests in addition to the general properties, so the named cases can never silently regress even if a property's generator happens not to hit them.
- **Integration tests**: `SqliteCwicrRepository` against a temp SQLite DB; `ProcurementPipelineResult` assembled from one instance of each specialist report shape; two programmatically generated temp IFC4 files for the diff regression; one ReportLab-generated temp PDF for parser tests.
- **Mock-based tests** for the air-gap guard (mocked `socket`, mocked `httpx` transports) — no real external network calls are made in any test.
- Library: **Hypothesis** (`hypothesis>=6`) added as a dev dependency, `max_examples=100` minimum per property (configured via `settings(max_examples=100)` or a shared `conftest.py` profile), using strategies built from `st.builds`/`st.floats`/`st.sampled_from` scoped to each model's valid domain (e.g. `st.floats(min_value=0, allow_nan=False)` for non-negative fields).
- All tests run via `uv run pytest tests/ -q`; lint/format via `uv run ruff check .` and `uv run ruff format --check .`.

## Correctness Properties

### Property 1: Frozen contract rejects mutation and unknown fields.


For all valid field-value combinations `v` constructing any shared contract model `M`, attempting to set an attribute on the resulting instance raises a `ValidationError`, and constructing `M` with `v` plus one additional arbitrary unexpected key raises a `ValidationError`.
**Validates: Requirements 2.1, 2.20, 2.21**

### Property 2: Contract JSON round-trip.


For all valid instances `m` of any shared contract model `M`, `M.model_validate_json(m.model_dump_json())== m`.
**Validates: Requirements 2.19**

### Property 3: Non-negative numeric fields reject negatives.


For all generated values `x`, constructing `TelemetryRecord`/`ProvenanceCitation` with any of their non-negative-constrained fields set to `x` succeeds iff `x >= 0`.
**Validates: Requirements 2.4, 2.5**

### Property 4: `BimDiffDelta` distinguishes quantity from property modification.


For all generated pairs of `BimElementSnapshot` (old, new) sharing an `ifc_guid`, the computed `BimDiffDelta.change_types` contains `QUANTITY_MODIFIED` iff `quantities` differ, and contains `PROPERTY_MODIFIED` iff `property_sets` differ, independently of each other.
**Validates: Requirements 2.8**

### Property 5: Raw vendor values are never overwritten by normalization.


For all generated `(raw_quantity, raw_unit)` and target unit `u`, after producing `normalized_quantity`/`normalized_unit` for a `QuoteLineItem`, `raw_quantity` and `raw_unit` on the result equal the original inputs exactly.
**Validates: Requirements 2.12, 8.15**

### Property 6: Settings boolean/env parsing is deterministic.


For all generated environment variable dictionaries drawn from the documented keys and representative boolean-like string values, constructing `AegisSettings` from that dictionary twice yields field-for-field equal results, and unset keys yield the documented defaults.
**Validates: Requirements 3.1, 3.2, 3.3**

### Property 7: Settings never exposes the Gemini API key in string form.


For all generated non-empty secret strings `s` assigned to `gemini_api_key`, neither `str(settings)` nor `repr(settings)` contains `s`.
**Validates: Requirements 3.4**

### Property 8: Air-gap guard partitions hosts correctly (sync socket).


For all generated host strings `h`, a guarded `socket.socket().connect((h, port))` raises `AirGapViolationError` iff `h` (after normalization) is not in `{"127.0.0.1", "localhost", "::1"}`.
**Validates: Requirements 3.6, 3.9**

### Property 9: Air-gap guard partitions hosts correctly (httpx sync and async).


For all generated URLs `u`, a guarded `httpx.Client().request("GET", u)` and a guarded `await httpx.AsyncClient().request("GET", u)` each raise `AirGapViolationError` iff `u`'s host is not loopback.
**Validates: Requirements 3.7, 3.8**

### Property 10: DNS-resolved external destinations cannot bypass the guard.


For all generated hostnames `h` whose mocked resolution returns a non-loopback IP, a guarded request to `h` raises `AirGapViolationError` even when `h` itself is not a literal external address string.
**Validates: Requirements 3.10**

### Property 11: `ModelRouter` never selects a cloud model under strict air-gap mode.


For all generated `ContextTuple.model_tier` values and `AegisMode` values, if `aegis_airgap_strict` is `True`, `ModelRouter.route(...)` never returns `backend == "gemini"`.
**Validates: Requirements 3.14**

### Property 12: `ModelRouter` never holds two local models resident simultaneously.


For all generated sequences of `route`+`load` calls alternating between the fast and reason Ollama tiers, at no point after a `load()` call does the router report more than one currently-resident Ollama model.
**Validates: Requirements 3.15, 3.16**

### Property 13: Precedence resolver honors authority ranking.


For all generated sets of `SpecRequirement` sharing a `parameter`, each randomly tagged with an authority level, `resolve_precedence(...).winning_requirement.authority` equals the highest-ranked authority present in the set.
**Validates: Requirements 6.1, 6.2**

### Property 14: Precedence resolver timestamp tiebreak is deterministic.


For all generated pairs of same-authority `SpecRequirement` with distinct timestamps, the one with the later timestamp always wins, and re-running resolution on the same input always produces the same winner.
**Validates: Requirements 6.3**

### Property 15: Precedence resolver never raises or drops a requirement on missing/invalid timestamps.


For all generated sets of `SpecRequirement` where some timestamps are `None` or malformed, `resolve_precedence(...)` completes without raising, and the union of `winning_requirement` and `superseded_requirements` equals the input set exactly.
**Validates: Requirements 6.4, 6.5, 6.6**

### Property 16: Compliance solver verdicts match reference comparison after unit normalization.


For all generated `(operator, required_value, actual_value, unit)` tuples with compatible units, `evaluate_clause(...)` returns `PASS` iff a direct Python comparison of the two values converted to a common base unit satisfies `operator`, else `FAIL`.
**Validates: Requirements 7.1, 7.2, 7.6, 7.7**

### Property 17: Compliance solver rejects cross-dimension comparisons.


For all generated unit pairs `(u1, u2)` belonging to different physical dimensions in `_UNIT_DIMENSIONS`, attempting to normalize and compare values in `u1` and `u2` never returns `PASS` or `FAIL`; it raises `IncompatibleDimensionError`.
**Validates: Requirements 7.3**

### Property 18: Compliance solver never treats ambiguous input as zero.


For all generated unparseable `claimed_value` strings (e.g. `"TBD"`, `"n/a"`, random garbage), `evaluate_clause(...)` returns `MANUAL_CHECK`, never `PASS`/`FAIL`/`NA`, and never a value derived from treating the input as `0`.
**Validates: Requirements 7.9**

### Property 19: Bid accounting price-status classification matches the documented mapping.


For all generated raw vendor cell representations covering blank, footnote-excluded, TBD-like, explicit-zero-included, and numeric cases, `classify_price_status(...)` returns exactly the mapped status for each case.
**Validates: Requirements 8.3, 8.4, 8.5, 8.6, 8.7**

### Property 20: `AMBIGUOUS_TBD` always implies `MANUAL_CHECK` at the report layer.


For all generated line items classified `AMBIGUOUS_TBD`, the report-layer verdict mapping function returns `Verdict.MANUAL_CHECK`.
**Validates: Requirements 8.8**

### Property 21: Revision reconciliation never double counts.


For all generated `(quoted_quantity, revised_quantity >= quoted_quantity, unit_price >= 0)`, `reconcile_revision_quantity(...).additional_cost_usd == (revised_quantity - quoted_quantity) * unit_price`, and `compute_true_landed_cost(...)` summing `base_quoted_total_usd` plus this adjustment never equals `revised_quantity * unit_price` unless `quoted_quantity == 0`.
**Validates: Requirements 8.11, 8.12**

### Property 22: True landed cost is an exact sum of independently retrievable components.


For all generated `(base_total, plug_adjustments, revision_adjustments)`, `compute_true_landed_cost(...).true_landed_cost_usd` equals the exact sum of the three components, and each component remains separately readable on the result.
**Validates: Requirements 8.13, 8.14**

### Property 23: CWICR lookup preserves the exact id.


For all generated repository rows with id `c`, resolving a line item against `c` yields a result whose `cwicr_id` equals `c` unchanged.
**Validates: Requirements 8.9, 8.10**

### Property 24: Monte Carlo simulation is deterministic under a fixed seed.


For all generated valid node/distribution configurations, running `simulate(...)` twice with `SEED = 42` produces bit-identical `LeadTimeForecast` lists.
**Validates: Requirements 9.1, 9.10**

### Property 25: Percentile ordering and probability bounds hold.


For all generated valid configurations, every resulting `LeadTimeForecast` satisfies `p50_weeks <= p80_weeks <= p95_weeks` and `0 <= slip_probability <= 1`.
**Validates: Requirements 9.5, 9.6**

### Property 26: Delay propagation is confined to the dependency subgraph.


For all generated dependency graphs and an injected delay on a chosen node, every node that is not a transitive dependent of the delayed node shows a forecast identical to its no-delay baseline.
**Validates: Requirements 9.3, 9.4**

### Property 27: LD exposure formula is exact and clamped at zero.


For all generated `(expected_slip_days_p80, ld_per_day_usd >= 0)` including negative slip days, `ld_exposure_usd == max(0.0, expected_slip_days_p80) * ld_per_day_usd`.
**Validates: Requirements 9.7**

### Property 28: Invalid Monte Carlo inputs are rejected before simulation.


For all generated distributions violating `low <= mode <= high` or containing negative bounds, constructing `RiskDistribution` raises a `ValidationError` and `simulate(...)` is never reached.
**Validates: Requirements 9.8**

### Property 29: EMR band classification matches the documented thresholds exactly at boundaries.


For all generated EMR floats including the exact boundary values `1.0` and `1.25`, `classify_emr(...)` returns `PASS_BAND` iff `emr <= 1.0`, `FLAG_BAND` iff `1.0 < emr <= 1.25`, and `FAIL_BAND` iff `emr > 1.25`.
**Validates: Requirements 10.2, 10.3, 10.4**

### Property 30: Prequal scoring is deterministic.


For all generated evidence inputs, calling `score_vendor(...)` twice on identical input yields identical `numeric_score` and identical `risk_triggers`.
**Validates: Requirements 10.1**

### Property 31: Prequal verdict is never silently forced by the numeric score or by a FLAG band alone.


For all generated evidence sets with at least one missing required field, `score_vendor(...).verdict` is `Verdict.ALERT`, never `Verdict.PASS` or `Verdict.FAIL`; for all generated evidence sets with EMR in `FLAG_BAND` and all other evidence present and acceptable, the verdict is `Verdict.MANUAL_CHECK`, never `Verdict.PASS`.
**Validates: Requirements 10.6, 10.7, 10.8**

## Contract Compatibility Gate (Design-Time Review)

Performed as part of this design, ahead of implementation:

- **Naming**: all contract field names reused verbatim across modules that reference the same concept (`ifc_guid`, `cwicr_id`, `requirement_id`, `vendor_id`, `package_id`) — no module introduces a synonymous field name.
- **Enum consistency**: `Verdict` is the only five-state type anywhere in the system; `AegisMode` is the only mode type; no module defines a parallel status enum that overlaps `Verdict`'s meaning (EMR bands and CNP message types are deliberately separate, narrower literals, not replacements for `Verdict`).
- **Serialization**: every contract is JSON round-trippable (Property 2); `datetime` fields are UTC-aware (`tzinfo` enforced via validator) so Spec 2's FastMCP/FastAPI layers serialize them unambiguously.
- **Provenance propagation**: every leaf audit/result contract (`ClauseAuditResult`, `QuoteLineItem`, `PlugCostAdjustment`, `OemEquivalentMatch`, `VendorPrequalScorecard`) carries at least one `ProvenanceCitation`, and every aggregate report carries its leaves — nothing aggregates away citations.
- **Optional vs. required**: fields that represent evidence that may legitimately be absent (`emr`, `bonding_capacity_usd`, timestamps on `SpecRequirement`) are `Optional`; fields that identify *what* a record is about (`vendor_id`, `ifc_guid`, `requirement_id`, `line_id`) are required.
- **Pipeline envelope fit**: `ProcurementPipelineResult` holds exactly one typed field per specialist report plus validation, gate decision, provenance, and telemetry — verified by the Contract Compatibility Gate integration test (one instance of each nested report constructed and assembled without any adapter/translation layer).

`contracts.py` is treated as frozen after Spec 1 acceptance; any future change in Specs 2/3 must be additive (new optional fields or new models) and explicitly justified against this gate, never a silent rename, enum change, or serialization change.

## Dependencies and Deferred Work Flagged for Spec 2

- `aegis-mcp` CLI entry point and `server.py`/`api.py` are not created in Spec 1; `pyproject.toml` ships no `[project.scripts]` section yet.
- The real CWICR SQLite catalog, OEM equivalents dataset, and vendor prequalification registry are Spec 2 deliverables; Spec 1 only defines the `CwicrRepository` protocol and a test-oriented SQLite implementation.
- `ModelRouter.load()` is a bookkeeping simulation in Spec 1; Spec 2 connects it to the real Ollama HTTP API (`/api/generate`, `/api/pull` avoidance, etc.) and to the Gemini SDK for `cloud`/`hybrid_pareto` modes.
- `specialists/` and `services/` packages remain empty placeholders; their `__init__.py` files are untouched.
