# Design Document

## Requirements Traceability

This design was authored first; `requirements.md` was then derived from it. Mapping: Requirement 1 → §1 (generator); Requirement 2 → §1.2; Requirement 3 → §1.3; Requirement 4 → §1.4; Requirements 5-6 → §1 scenario encodings + §11 "no Package-B-specific path"; Requirement 7 → §2 (LLM Adapter); Requirement 8 → §2-§6 (ContextTuple construction in every specialist); Requirement 9 → §3; Requirement 10 → §4; Requirement 11 → §5; Requirement 12 → §6; Requirement 13 → §7; Requirement 14 → §8; Requirement 15 → §9; Requirement 16 → §10; Requirement 17 → §11; Requirement 18 → §12; Requirement 19 → Error Handling table + Testing Strategy regression bullet.

## Overview

Spec 2 builds the grounded dataset generator, the four vertical specialist agents, the enterprise MAS service layer (Validator Service, H-CAIL Gate, Telemetry Support), the deterministic ARCHER pipeline orchestrator, and a FastMCP server with an Amber client demonstration. Everything in this spec is a consumer of Spec 1's frozen contracts (`contracts.py`), settings/air-gap guard/router (`config.py`), ingestion (`ingestion/ifc_bridge.py`, `ingestion/docling_parser.py`), and the five deterministic solvers (`solvers/precedence_graph.py`, `solvers/compliance_z3.py`, `solvers/bid_accounting.py`, `solvers/schedule_mc.py`, `solvers/prequal_scorer.py`). Spec 1's files are not modified.

### Key decisions

1. **LLM boundary is a single adapter module.** `specialists/llm_adapter.py` is the only place that talks to Ollama or Gemini. Every specialist constructs an explicit `ContextTuple` and calls the adapter; no specialist imports an HTTP client for inference directly.
2. **`AEGIS_LLM_BACKEND` is a new, additive setting.** `AegisSettings` is a Spec 1 frozen file. Rather than edit it, `llm_adapter.py` reads `AEGIS_LLM_BACKEND` directly from the environment (default `deterministic_test`) via a small local helper, independent of `AegisSettings`. This avoids touching a frozen file while still satisfying the `.env` convention. If `AegisSettings` gains this field in a future spec it can be adopted without changing the adapter's public call signature.
3. **`deterministic_test` backend uses fixture-backed parsers, not canned LLM strings pretending to be real.** Each specialist's deterministic path runs the same extraction logic a human-authored parser would (regex/structured scan over the same `ProvenanceCitation` list the live LLM path would summarize), so test runs exercise real control flow and real Pydantic validation, never literal copies of expected test assertions. The adapter tags every result with `inference_backend` so a result is never presented as live LLM output when it is not.
4. **CWICR data is DDC-CWICR-inspired, not scraped.** `data/generate_datasets.py` hand-encodes a small set of Division 23/26 unit rates in the pattern of the public `datadrivenconstruction/OpenConstructionEstimate-DDC-CWICR` dataset (CSV-style work items with code, description, unit, rate, division) ([DDC CWICR data dictionary](https://github.com/datadrivenconstruction/OpenConstructionEstimate-DDC-CWICR/blob/main/DATA_DICTIONARY.md)). Because the generator cannot download that repository at build or run time (offline requirement), every `cwicr_id` in this project is a **derived, explicitly namespaced identifier** (`AEGIS-CWICR-<div>-<seq>`), not a source-native DDC code. The schema records `source_name="DDC-CWICR-pattern"`, `is_source_native_id=False`, and a `license_note` pointing at the DDC CWICR repository and its license file, so provenance never overstates authenticity.
5. **OEM catalog entries carry per-field verification state.** Rather than a flat spec sheet, each `oem_equivalents.json` entry has a `verified_attributes: list[str]` and `unverified_attributes: list[str]` split, so "unknown" is representable without fabricating a value.
6. **Four specialists are plain async functions + a thin class wrapper**, not an agent framework. This keeps the deterministic/live split simple and keeps solver calls directly visible in the specialist code (auditable, no hidden tool-call indirection).
7. **The pipeline orchestrator is pure Python control flow** (`src/aegis_procure/pipeline.py`), not an LLM-driven planner, satisfying Invariant 1 (ARCHER H5 deterministic order).
8. **FastMCP tools are thin wrappers** around the orchestrator/specialists; they serialize Pydantic contracts with `.model_dump(mode="json")` and do no business logic themselves.
9. **Dataset generator is a single reproducible script** using `random.Random(seed)` (never the global RNG or wall-clock), writing CSV/JSON/SQLite/IFC/PDF artifacts keyed by stable string IDs so reruns are idempotent (`INSERT OR REPLACE`, deterministic filenames, no append-only logs in generated ground truth).

## Architecture

```mermaid
flowchart TD
    subgraph Data["data/ (generated, offline)"]
        GEN[generate_datasets.py]
        CW[cwicr_rates.sqlite]
        OEM[oem_equivalents.json]
        VPR[vendor_prequal_registry.json]
        PA[package_a_switchgear/]
        PB[package_b_chiller_ood/]
        GEN --> CW & OEM & VPR & PA & PB
    end

    subgraph Spec1["Spec 1 (frozen, reused only)"]
        CONTRACTS[contracts.py]
        CONFIG[config.py: AegisSettings, enforce_airgap_guard, ModelRouter]
        ING[ingestion: ifc_bridge, docling_parser]
        SOLV[solvers: precedence_graph, compliance_z3, bid_accounting, schedule_mc, prequal_scorer]
    end

    subgraph Specialists["src/aegis_procure/specialists/"]
        LLM[llm_adapter.py]
        C1[compliance_agent.py]
        C2[bid_leveling_agent.py]
        C3[risk_equivalents_agent.py]
        C4[prequal_agent.py]
        LLM --> C1 & C2 & C3 & C4
    end

    subgraph Services["src/aegis_procure/services/"]
        VAL[validator_service.py]
        GATE[hcail_gate.py]
        TEL[telemetry_support.py]
    end

    PIPE[pipeline.py: run_procurement_pipeline]
    SRV[server.py: FastMCP]
    AMBER[amber_client_demo.py]

    C1 & C2 & C3 & C4 --> PIPE
    VAL --> PIPE
    GATE --> PIPE
    TEL --> PIPE
    SOLV --> C1 & C2 & C3 & C4
    ING --> C1 & C2
    CONFIG --> LLM
    CONTRACTS --> C1 & C2 & C3 & C4 & VAL & GATE & TEL & PIPE
    PA & PB --> PIPE
    CW & OEM & VPR --> C2 & C3 & C4

    PIPE --> SRV
    SRV -- stdio / streamable-http --> AMBER
```

### Deterministic pipeline sequence (fixed in Python, not LLM-selectable)

```mermaid
sequenceDiagram
    participant O as pipeline.run_procurement_pipeline
    participant Comp as compliance_agent
    participant Bid as bid_leveling_agent
    participant Risk as risk_equivalents_agent
    participant Pre as prequal_agent
    participant Val as validator_service
    participant Gate as hcail_gate

    O->>Comp: ComplianceReport
    O->>Bid: BidLevelingReport (uses Comp revision deltas)
    O->>Risk: ScheduleRiskReport (uses Bid lead-time claims)
    O->>Pre: PrequalificationReport
    O->>Val: AuditValidationReport (all four reports + package artifacts)
    O->>Gate: HcailGateDecision (validated evidence only)
    O->>O: assemble ProcurementPipelineResult + TelemetryRecord list
```

## Components and Interfaces

### 1. Dataset generator — `data/generate_datasets.py`

Single-file script, callable as `uv run python data/generate_datasets.py [--force]`.

```python
SEED = 20261205  # fixed; never derived from wall-clock

def main(output_dir: Path = DATA_DIR, *, force: bool = False) -> GenerationReport: ...

def generate_cwicr_db(db_path: Path) -> None: ...
def generate_oem_catalog(path: Path) -> None: ...
def generate_vendor_registry(path: Path) -> None: ...
def generate_package_a(pkg_dir: Path, cwicr_db: Path) -> None: ...
def generate_package_b(pkg_dir: Path, cwicr_db: Path) -> None: ...
def validate_outputs(output_dir: Path) -> GenerationReport: ...
```

- `GenerationReport` (local Pydantic model, not a Spec 1 contract) records counts of IFC/PDF/SQLite/JSON files written and any validation failures; the generator exits non-zero if `validate_outputs` finds a problem (e.g. an IFC file ifcopenshell cannot reopen, a PDF with no extractable text).
- Idempotency: every writer uses deterministic filenames and either truncate-and-rewrite (files) or `INSERT OR REPLACE` keyed by primary id (SQLite), so re-running produces byte-identical JSON (via sorted keys + fixed float formatting) and logically identical SQLite/IFC content.
- IFC construction uses `ifcopenshell.api` the same way `tests/test_ingestion.py` already does (`project.create_file`, `root.create_entity`, deterministic GUIDs via `uuid.uuid5` + `ifcopenshell.guid.compress`), guaranteeing compatibility with Spec 1's `load_ifc`/`extract_all_snapshots`.
- PDFs use ReportLab's `Table`/`Paragraph` flowables so pdfplumber (Spec 1's fallback parser, always available) can extract real text and tabular cells — never a rasterized image of text.

#### 1.2 CWICR database schema (`data/cwicr_rates.sqlite`)

```sql
CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
-- rows: ('schema_version','1'), ('source_name','DDC-CWICR-pattern'),
--       ('source_url','https://github.com/datadrivenconstruction/OpenConstructionEstimate-DDC-CWICR'),
--       ('license_note', '<see data/CWICR_PROVENANCE.md>')

CREATE TABLE cwicr_rates (
    cwicr_id TEXT PRIMARY KEY,         -- e.g. AEGIS-CWICR-DIV26-004
    division TEXT NOT NULL,            -- '23' or '26'
    description TEXT NOT NULL,
    unit TEXT NOT NULL,
    unit_cost_usd REAL NOT NULL,
    is_source_native_id INTEGER NOT NULL CHECK (is_source_native_id IN (0,1)),
    source_reference TEXT NOT NULL     -- citation string, never claims official DDC id
);
```

This schema is a superset of Spec 1's `SqliteCwicrRepository.SCHEMA` (`cwicr_id, description, unit, unit_cost_usd`): the extra columns are additive and `SqliteCwicrRepository.lookup()` still works unmodified against this table because it only selects its four known columns. A thin `data/cwicr_repository.py` re-export is **not** needed — Spec 2 code imports `SqliteCwicrRepository` directly from `aegis_procure.solvers.bid_accounting` and points it at `data/cwicr_rates.sqlite`.

Planted rows (minimum set, Division 26): freight, crane rigging, seismic anchoring, factory witness testing, additional switchgear bay. Division 23: chiller glycol fill, factory performance testing, vibration isolators, rigging. Each has a stable `AEGIS-CWICR-DIV{23|26}-{NNN}` id.

#### 1.3 OEM equivalents catalog (`data/oem_equivalents.json`)

```json
{
  "schema_version": 1,
  "source_note": "Manufacturer product families only; no invented SKUs/ratings.",
  "families": [
    {
      "oem_sku": "EATON-MAGNUM-PXR",
      "manufacturer": "Eaton",
      "product_family": "Magnum PXR / Magnum DS Low-Voltage Switchgear",
      "category": "electrical_switchgear",
      "verified_attributes": ["manufacturer", "product_family", "category", "breaker_frame_type"],
      "unverified_attributes": ["max_sccr_ka"],
      "public_reference": {
        "title": "Eaton Magnum DS/PXR low-voltage switchgear catalog",
        "url": "https://www.eaton.com/...",
        "accessed_or_version": "manufacturer published catalog"
      },
      "compatibility_criteria": ["voltage_class", "busbar_material", "sccr_rating_ge"],
      "match_type": "ACCEPTABLE_EQUIVALENT"
    }
  ]
}
```

- `match_type` is one of `EXACT_MATCH`, `ACCEPTABLE_EQUIVALENT`, `MANUAL_CHECK` (insufficient public evidence).
- Numeric ratings the generator cannot verify from public documentation at authoring time are omitted from `verified_attributes` and left absent from the attribute payload (never filled with an invented number); `risk_equivalents_agent.py` must treat an absent verified rating as `MANUAL_CHECK` territory, never `0` or a guess.
- Includes all 8 required families: Eaton Magnum PXR, Eaton Pow-R-Line, Schneider MasterPacT MTZ, Schneider QED-2, ABB ReliaGear, ABB Emax 2, Trane CenTraVac, YORK YK.

#### 1.4 Vendor prequalification registry (`data/vendor_prequal_registry.json`)

```json
{
  "schema_version": 1,
  "disclosure": "SYNTHETIC TEST FIXTURE DATA. Not real companies or filings.",
  "vendors": [
    {
      "vendor_id": "VEND-APEX-001",
      "vendor_name": "Apex Power Systems (synthetic)",
      "package_id": "package_a_switchgear",
      "license_valid": true,
      "license_source_ref": "doc:VPR-APEX-001#license",
      "emr": 0.87,
      "emr_source_ref": "doc:VPR-APEX-001#emr",
      "osha_evidence_present": true,
      "osha_source_ref": "doc:VPR-APEX-001#osha",
      "bonding_limit_usd": 5000000,
      "historical_schedule_variance_days": 3,
      "evidence_status": "COMPLETE",
      "conflicting_evidence": false
    }
  ]
}
```

- Nexus (Package A, Scenario 4) has `evidence_status: "CONFLICTING"`, `conflicting_evidence: true`, and two OSHA entries with different `osha_evidence_present` values under `conflict_detail`, which `prequal_agent.py` must surface rather than resolve.
- Every record maps 1:1 onto Spec 1's `VendorEvidenceInput` fields, so loading a record is a direct field mapping, not a reinterpretation.

### 2. LLM Adapter — `specialists/llm_adapter.py`

```python
class InferenceBackend(StrEnum):
    DETERMINISTIC_TEST = "deterministic_test"
    LIVE = "live"

def get_configured_backend() -> InferenceBackend:
    """Reads AEGIS_LLM_BACKEND env var; defaults to DETERMINISTIC_TEST."""

@dataclass(frozen=True)
class LlmCallResult:
    backend: InferenceBackend
    raw_text: str
    parsed: BaseModel | None
    repair_attempts: int
    model_name: str | None
    input_tokens: int
    output_tokens: int
    latency_ms: float

async def call_structured(
    settings: AegisSettings,
    router: ModelRouter,
    context: ContextTuple,
    response_model: type[BaseModelT],
    deterministic_fixture: Callable[[ContextTuple], dict[str, Any]],
) -> LlmCallResult:
    """
    1. selection = router.route(context)       # reuses Spec 1 ModelRouter
    2. if selection.backend == "deterministic": call deterministic_fixture(context)
       elif get_configured_backend() is DETERMINISTIC_TEST: call deterministic_fixture(context)
       else: dispatch to _call_ollama / _call_gemini based on selection.backend
    3. validate raw JSON against response_model; on failure, up to 2 bounded
       repair passes (re-send validation errors + minimal original context only)
    4. if still invalid: return LlmCallResult(parsed=None, ...) so caller emits
       MANUAL_CHECK/ALERT; never raises past this boundary for a validation failure
    """

async def _call_ollama(settings: AegisSettings, selection: ModelTierSelection, context: ContextTuple) -> tuple[str, int, int, float]: ...
async def _call_gemini(settings: AegisSettings, selection: ModelTierSelection, context: ContextTuple) -> tuple[str, int, int, float]: ...
```

- `_call_ollama` posts to `f"{settings.ollama_host}/api/chat"` with `{"model": selection.model_name, "keep_alive": selection.keep_alive, "format": "json", "stream": False, "messages": [...]}` inside `with enforce_airgap_guard(settings):`. Before issuing the call it invokes `router.load(selection)` so the previous model is marked unloaded first (sequential loading, Invariant/Critical Safeguard C.4).
- `_call_gemini` is only reachable when `ModelRouter.route()` returned backend `"gemini"`, which Spec 1's router already refuses under strict air-gap mode (raises `AirGapViolationError`). `_call_gemini` additionally hard-checks `settings.aegis_airgap_strict is False` and `settings.gemini_api_key` is set, raising `AirGapViolationError`/`ValueError` otherwise — belt-and-suspenders, never silently falling back to a different backend.
- `deterministic_fixture` is supplied by each specialist: a pure function that reads the curated context already assembled (the `ProvenanceCitation` list, OCR'd quote text, etc.) and returns a plain dict shaped like the target contract, using simple parsing (regex over quote text, table lookups) — not hardcoded expected test values. This is what Requirement 4.4 "same specialist interfaces" is validated against.
- Bounded repair: `call_structured` keeps a repair counter; repair request payload is `{"errors": [...], "instruction": context.instruction, "schema": response_model.model_json_schema()}` — never the full curated context again, and never the deterministic evidence objects (so repair cannot alter solver inputs).

### 3. Specialist 1 — `compliance_agent.py`

```python
@dataclass(frozen=True)
class ComplianceAgentInput:
    package_dir: Path
    package_id: str
    spec_pdf: Path
    rfi_pdf: Path
    ifc_rev_a: Path
    ifc_rev_b: Path
    settings: AegisSettings
    router: ModelRouter

async def run_compliance_audit(inp: ComplianceAgentInput) -> tuple[ComplianceReport, list[TelemetryRecord]]:
    """
    1. citations_spec = parse_pdf(inp.spec_pdf, airgap_strict=inp.settings.aegis_airgap_strict)
       citations_rfi  = parse_pdf(inp.rfi_pdf, airgap_strict=...)
    2. ContextTuple(instruction="Extract SpecRequirement candidates...",
                     curated_context={"spec_citations": [...], "rfi_citations": [...]},
                     allowed_tools=[], model_tier="fast_extract")
       -> call_structured(..., response_model=_ExtractedRequirements, deterministic_fixture=_extract_requirements_fixture)
       -> build list[SpecRequirement] (LLM drafts text groupings; requirement_id/operator/value
          assembled by code from structured fixture/LLM JSON, never a bare LLM arithmetic claim)
    3. group by `parameter`; resolve_precedence(candidates) per group (solvers/precedence_graph.py)
    4. extract SubmittalClaim per IFC rev via ifc_bridge.extract_all_snapshots + a mapping from
       IFC property to requirement parameter (deterministic lookup table, e.g. SCCR, busbar material)
    5. evaluate_clause(winning_requirement, claim) per requirement (solvers/compliance_z3.py)
       -> ClauseAuditResult list
    6. diff_revisions(ifc_rev_a, ifc_rev_b, "A", "B") (ifc_bridge.py) folded into rationale/citations
       of the relevant ClauseAuditResult entries (e.g. quantity-changed bay)
    7. assemble ComplianceReport(report_id=..., package_id=..., results=[...], generated_at=utcnow())
    """
```

MCP tool name: `audit_bim_and_submittal_compliance`. LLM-eligible work: drafting candidate `SpecRequirement`/`SubmittalClaim` text groupings and rationale phrasing only; `resolve_precedence` and `evaluate_clause` are the sole deciders of verdict and precedence, matching Invariant 2.

### 4. Specialist 2 — `bid_leveling_agent.py`

```python
async def run_bid_leveling(inp: BidLevelingAgentInput) -> tuple[BidLevelingReport, list[TelemetryRecord]]:
    """
    1. citations = parse_pdf(quote_pdf, ...) per vendor
    2. ContextTuple(model_tier="fast_extract") -> call_structured(..., response_model=_ExtractedLines,
       deterministic_fixture=_extract_lines_fixture) -> list[RawVendorCell-shaped drafts] per line
    3. classify_price_status(cell) (solvers/bid_accounting.py) -> price_status per line (deterministic)
    4. cwicr_repo = SqliteCwicrRepository(data/cwicr_rates.sqlite); for FOOTNOTE_EXCLUDED/BLANK_MISSING/
       AMBIGUOUS_TBD lines with a known cwicr_id mapping, cwicr_repo.lookup(cwicr_id) -> PlugCostAdjustment
    5. reconcile_revision_quantity(line_id, quoted_qty, revised_qty, unit_price) for lines whose
       quantity must track the Rev A->B BOM delta (quantity sourced from compliance_agent's diff)
    6. two-round CNP for AMBIGUOUS_TBD / FOOTNOTE_EXCLUDED lines lacking a resolvable CWICR plug:
       cfp (round 1) -> propose -> refine (round 2, if still ambiguous); deterministic_test mode
       answers from a fixed per-vendor fixture file, tagged inference_backend=deterministic_test
    7. compute_true_landed_cost(base_total, plug_adjustments, revision_adjustments) (solvers/bid_accounting.py)
    8. assemble VendorLeveledBid per vendor, BidLevelingReport over all vendors
    """
```

MCP tool name: `level_bids_and_clarify`. `"TBD"`/`"per site walk"` text is classified `AMBIGUOUS_TBD` by `classify_price_status` (already handles these phrases per Spec 1) and is never converted to a valid price; if CNP exhausts 2 rounds without resolution the line stays `AMBIGUOUS_TBD` and downstream `validator_service`/`hcail_gate` see it as unresolved evidence.

#### CNP message flow (bounded two rounds)

```mermaid
sequenceDiagram
    participant Agent as bid_leveling_agent
    participant Vendor as Vendor (fixture in test mode / LLM-drafted in live mode)
    Agent->>Vendor: cfp (round 1, line_id, progressive spec disclosure)
    Vendor->>Agent: propose (round 1)
    Agent->>Agent: deterministic validation of proposal
    alt resolved
        Agent->>Vendor: accept
    else still ambiguous
        Agent->>Vendor: cfp (round 2, more disclosure)
        Vendor->>Agent: refine (round 2)
        Agent->>Agent: deterministic validation
        Agent->>Agent: terminated=True, reason ACCEPTED or ROUND_LIMIT_REACHED
    end
```

`CnpClarificationTrace.messages` stores every `CnpMessage` (stable `round_no`, `message_type`, timestamp) so the full history survives in the frozen contract; `termination_reason` is one of the three Spec 1 literals (`ACCEPTED`, `ROUND_LIMIT_REACHED`, `VENDOR_REFUSED`).

### 5. Specialist 3 — `risk_equivalents_agent.py`

```python
async def run_schedule_and_equivalents(inp: RiskAgentInput) -> tuple[ScheduleRiskReport, list[TelemetryRecord]]:
    """
    1. nodes = [BomScheduleNode(**n) for n in json.load(open(package_dir/'schedule_cpm.json'))['nodes']]
    2. distributions = [RiskDistribution(**d) for d in schedule_cpm.json['distributions']]
       (LLM may only draft `risk_driver` label text and explanatory rationale strings -
       low/mode/high weeks come directly from the generated schedule file, never from the LLM)
    3. forecasts = schedule_mc.simulate(nodes, distributions, ld_per_day_usd) (solvers/schedule_mc.py)
    4. ld_exposure review: for forecasts with material ld_exposure_usd, consult
       data/oem_equivalents.json for a candidate family matching the flagged requirement's category
       -> OemEquivalentMatch(match_confidence from catalog match_type: EXACT=1.0, ACCEPTABLE=0.6-0.9,
          MANUAL_CHECK candidates omitted from equivalents and instead surfaced via citation note)
    5. assemble ScheduleRiskReport(nodes=nodes, forecasts=forecasts, equivalents=[...])
    """
```

MCP tool name: `forecast_disruption_and_equivalents`. `schedule_mc.simulate` output values (P50/P80/P95, `ld_exposure_usd`) are passed through unmodified into `LeadTimeForecast`; the agent never recomputes or overrides them.

### 6. Specialist 4 — `prequal_agent.py`

```python
async def run_prequalification(inp: PrequalAgentInput) -> tuple[PrequalificationReport, list[TelemetryRecord]]:
    """
    1. records = [r for r in vendor_prequal_registry.json['vendors'] if r['package_id'] == inp.package_id]
    2. for each record: evidence = VendorEvidenceInput(vendor_id=..., license_valid=..., emr=...,
       bonding_capacity_usd=record['bonding_limit_usd'], bid_value_usd=<from bid leveling report>,
       historical_schedule_variance_days=..., citations=[ProvenanceCitation(source_type='prequal_registry', ...)])
    3. scorecard = score_vendor(evidence)  # solvers/prequal_scorer.py — not reimplemented
    4. if record['conflicting_evidence']: append a risk_triggers entry via a *new* VendorPrequalScorecard
       built with the unresolved conflict surfaced in citations/triggers (frozen model -> rebuild, not mutate);
       conflict is never silently resolved to one value
    5. assemble PrequalificationReport(scorecards=[...])
    """
```

MCP tool name: `vet_vendor_prequalification`. Uses `score_vendor(VendorEvidenceInput)` exactly as Spec 1 defines it; no reimplementation of weights or bands.

### 7. Validator Service — `services/validator_service.py`

```python
@dataclass(frozen=True)
class PackageEvidenceIndex:
    """Precomputed lookup sets built once per package for O(1) validation checks."""
    doc_ids: frozenset[str]
    pdf_page_counts: dict[str, int]
    ifc_guids: frozenset[str]
    cwicr_ids: frozenset[str]
    oem_skus: frozenset[str]

def build_evidence_index(package_dir: Path, cwicr_db: Path, oem_catalog: Path) -> PackageEvidenceIndex: ...

def validate_pipeline_evidence(
    package_id: str,
    index: PackageEvidenceIndex,
    *reports: ComplianceReport | BidLevelingReport | ScheduleRiskReport | PrequalificationReport,
) -> AuditValidationReport:
    """
    Walks every ProvenanceCitation reachable from the four reports.
    For each citation:
      - doc_id present in index.doc_ids? else record inconsistency
      - page_no (if set) within index.pdf_page_counts[doc_id]? else inconsistency
      - ifc_guid (if set) in index.ifc_guids? else inconsistency
      - cwicr_id (if set) in index.cwicr_ids? else inconsistency
      - oem_sku (if set) in index.oem_skus? else inconsistency
    Does not mutate or delete findings; returns AuditValidationReport(is_valid=not inconsistencies,
    inconsistencies_found=[...], checks_performed=[...]).
    """

def apply_validation_downgrades(
    report: ComplianceReport, validation: AuditValidationReport
) -> ComplianceReport:
    """Rebuilds ClauseAuditResult entries whose citations failed validation with verdict=ALERT
    (new frozen instances; originals are never deleted from the returned list — the downgraded
    entries carry an amended rationale noting the failed check)."""
```

`validate_pipeline_evidence` is read-only and purely additive (produces a report); `apply_validation_downgrades` is the only place that changes a `Verdict` based on validation, and it only ever downgrades toward `ALERT`, matching Requirement 6's "never silently delete, only downgrade."

### 8. H-CAIL Gate — `services/hcail_gate.py`

```python
def evaluate_gate(
    compliance: ComplianceReport,
    bid_leveling: BidLevelingReport,
    schedule_risk: ScheduleRiskReport,
    prequalification: PrequalificationReport,
    validation: AuditValidationReport,
) -> HcailGateDecision:
    """
    Pure function over validated evidence, deterministic rule order:
    1. Any ClauseAuditResult.verdict in {FAIL} -> ESCALATE_MANUAL_CHECK is too strong for a plain
       compliance FAIL alone unless paired with ALERT/MANUAL_CHECK elsewhere; a clean FAIL with no
       ambiguity still blocks RECOMMEND_AWARD -> HOLD_FOR_CLARIFICATION at minimum.
    2. Any verdict in {ALERT, MANUAL_CHECK} anywhere (compliance, prequal scorecards) OR any
       AMBIGUOUS_TBD / unresolved CnpClarificationTrace (termination_reason != ACCEPTED) in bid
       leveling OR `not validation.is_valid` -> ESCALATE_MANUAL_CHECK, requires_human_approval=True.
    3. Else if any ClauseAuditResult.verdict == FAIL or any VendorPrequalScorecard.verdict == FAIL
       -> HOLD_FOR_CLARIFICATION, requires_human_approval=True.
    4. Else -> RECOMMEND_AWARD, requires_human_approval=True (a recommendation always still needs
       human sign-off before becoming a final award; the gate never marks anything "awarded").
    rationale: human-readable string citing the specific triggering findings.
    triggering_verdicts: deduplicated list of the Verdict values that drove the decision.
    """
```

`requires_human_approval` is `True` for every decision branch — Requirement 7's "never automatically award" is enforced by `evaluate_gate` never returning a state that bypasses human approval, and by `RECOMMEND_AWARD` being explicitly a *recommendation* contract field, not an award record.

### 9. Telemetry Support — `services/telemetry_support.py`

```python
def airgapped_record(settings: AegisSettings, models_used: list[str], input_tokens: int, output_tokens: int, latency_ms: float) -> TelemetryRecord:
    """cost_usd forced to 0.0; airgap_enforced=settings.aegis_airgap_strict."""

def cloud_record(settings: AegisSettings, model_name: str, input_tokens: int, output_tokens: int, latency_ms: float, usd_per_1k_input: float | None, usd_per_1k_output: float | None) -> TelemetryRecord:
    """cost_usd computed from provided per-1k rates; if rates are None, cost_usd=0.0 and the
    record's... (TelemetryRecord has no "unknown cost" flag in Spec 1, so unknown cost is
    represented as 0.0 plus a companion log/warning — cost is never a fabricated nonzero guess)."""

def aggregate(records: Iterable[TelemetryRecord]) -> TelemetryRecord:
    """Sums tokens/cost/latency across a specialist's calls into one roll-up record per specialist
    for attachment to ProcurementPipelineResult.telemetry; mode/airgap_enforced taken from the
    first record (all records in one pipeline run share the same settings)."""
```

### 10. Pipeline Orchestrator — `src/aegis_procure/pipeline.py`

```python
@dataclass(frozen=True)
class PackageInputs:
    package_id: str
    package_dir: Path
    spec_pdf: Path
    rfi_pdf: Path
    ifc_rev_a: Path
    ifc_rev_b: Path
    quote_pdfs: list[Path]
    schedule_json: Path
    cwicr_db: Path
    oem_catalog: Path
    vendor_registry: Path

async def run_procurement_pipeline(
    inputs: PackageInputs, settings: AegisSettings
) -> ProcurementPipelineResult:
    """
    Fixed order (Invariant 1), each stage wrapped so a raised exception becomes a
    StageFailure recorded in telemetry/provenance rather than crashing the whole pipeline
    where a partial result is more useful; a missing *required* input (e.g. package_dir
    does not exist) raises PipelineInputError before any stage runs.

    1. compliance_report, tel1 = await run_compliance_audit(...)
    2. bid_report, tel2       = await run_bid_leveling(...)       # receives compliance_report's
                                                                    diff/quantity deltas as curated context
    3. risk_report, tel3      = await run_schedule_and_equivalents(...)  # receives bid_report's
                                                                    lead-time claims as curated context
    4. prequal_report, tel4   = await run_prequalification(...)   # receives bid_report's bid values
    5. validation = validate_pipeline_evidence(package_id, index, compliance_report, bid_report,
                                                 risk_report, prequal_report)
       compliance_report = apply_validation_downgrades(compliance_report, validation)
    6. decision = evaluate_gate(compliance_report, bid_report, risk_report, prequal_report, validation)
    7. telemetry = [aggregate(tel1), aggregate(tel2), aggregate(tel3), aggregate(tel4)]
    8. return ProcurementPipelineResult(..., validation_report=validation, gate_decision=decision,
             provenance=<deduplicated citations from all four reports>, telemetry=telemetry,
             completed_at=utcnow())
    """

class PipelineInputError(RuntimeError): ...

@dataclass(frozen=True)
class StageExecutionStatus:
    stage: Literal["compliance", "bid_leveling", "schedule_risk", "prequalification"]
    succeeded: bool
    error: str | None
```

`PackageInputs` is Spec 2's own dataclass (not a Spec 1 contract) because it is a path-oriented worker-process input, not a serializable audit artifact — it never crosses the MCP boundary itself. Each stage's curated context passed to the next stage is a small derived dict (e.g. `{"rev_delta_lines": [...]}`), never the full prior report object, honoring Invariant 3.

### 11. FastMCP Server — `src/aegis_procure/server.py`

Installed FastMCP is `4.2.7`; confirmed `FastMCP(name=..., instructions=...)` constructor and `mcp_instance.run(transport=...)` (sync) / `run_async` signatures by direct inspection. `@mcp.tool` decorator registers a tool from a typed async function; FastMCP serializes the return value's JSON-compatible structure automatically when it is a Pydantic model or dict.

```python
mcp = FastMCP(name="aegis-procure-mcp", instructions="...")

@mcp.tool(description="Audit BIM/submittal compliance against spec+RFI precedence for a package.")
async def audit_bim_and_submittal_compliance(package: Literal["package_a_switchgear", "package_b_chiller_ood"]) -> dict: ...

@mcp.tool(description="Level vendor bids with CWICR-grounded plug costs and bounded CNP clarification.")
async def level_bids_and_clarify(package: Literal[...]) -> dict: ...

@mcp.tool(description="Forecast schedule disruption (P50/P80/P95, LD exposure) and grounded OEM equivalents.")
async def forecast_disruption_and_equivalents(package: Literal[...]) -> dict: ...

@mcp.tool(description="Score vendor prequalification evidence deterministically.")
async def vet_vendor_prequalification(package: Literal[...]) -> dict: ...

@mcp.tool(description="Run the full six-stage deterministic procurement pipeline for a package.")
async def run_procurement_pipeline(package: Literal[...]) -> dict: ...

def main() -> None:
    settings = AegisSettings()
    transport = os.environ.get("AEGIS_MCP_TRANSPORT", "stdio")
    mcp.run(transport=transport)
```

- Every tool resolves `package` to a `PackageInputs` via a small, generic `_resolve_package(package: str) -> PackageInputs` lookup over `data/package_a_switchgear` / `data/package_b_chiller_ood` — no per-package `if package == "package_a_switchgear": ...` branching inside business logic, only in this one path-resolution helper (satisfying "no hidden Package-A-only behavior").
- Tool return values are `result.model_dump(mode="json")`; this preserves every `ProvenanceCitation` field through MCP JSON serialization.
- Errors (bad package name, missing files, pipeline failure) are raised as `ToolError`/returned as structured `{"error": ...}` payloads per FastMCP's error-handling convention — never a bare stack trace leaking internals.
- `pyproject.toml` gains `[project.scripts] aegis-mcp = "aegis_procure.server:main"`.

### 12. Amber client demonstration — `amber_client_demo.py`

```python
async def main(package: str) -> None:
    params = StdioServerParameters(command="uv", args=["run", "aegis-mcp"], env=os.environ.copy())
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            assert {t.name for t in tools.tools} >= EXPECTED_TOOL_NAMES
            result = await session.call_tool("run_procurement_pipeline", {"package": package})
            _print_report(result)
```

Uses the real, inspected `StdioServerParameters(command=..., args=..., env=...)` and `ClientSession` constructor/`call_tool` signatures from the installed `mcp` 2.3.0 SDK. `--package` CLI flag defaults to `package_a_switchgear`; child process lifecycle is managed by the `stdio_client` async context manager, which terminates the subprocess on exit (including on exception).

## Data Models

Spec 2 introduces no new frozen contracts in `contracts.py` (it is frozen). New types are either:
- **Local dataclasses/Pydantic models scoped to Spec 2 modules** (`GenerationReport`, `PackageInputs`, `PackageEvidenceIndex`, `StageExecutionStatus`, `LlmCallResult`, `InferenceBackend`) — never serialized across the MCP boundary and never duplicating a Spec 1 contract's purpose.
- **JSON/SQLite file schemas** for `oem_equivalents.json`, `vendor_prequal_registry.json`, `cwicr_rates.sqlite`, `schedule_cpm.json`, `y_gold.json` — documented above and in the dataset generator module docstring.

All data that crosses a specialist/service/pipeline/MCP boundary uses the existing Spec 1 contracts unmodified: `ProvenanceCitation`, `SpecRequirement`, `SubmittalClaim`, `ClauseAuditResult`, `ComplianceReport`, `QuoteLineItem`, `PlugCostAdjustment`, `CnpMessage`, `CnpClarificationTrace`, `VendorLeveledBid`, `BidLevelingReport`, `BomScheduleNode`, `LeadTimeForecast`, `OemEquivalentMatch`, `ScheduleRiskReport`, `VendorPrequalScorecard`, `PrequalificationReport`, `HcailGateDecision`, `AuditValidationReport`, `ProcurementPipelineResult`, `TelemetryRecord`, `ContextTuple`.

### `y_gold.json` shape (both packages)

```json
{
  "schema_version": 1,
  "package_id": "package_a_switchgear",
  "generation_method": "scenario_definition",
  "expected_clause_verdicts": [{"requirement_id": "...", "verdict": "FAIL", "citation_doc_id": "..."}],
  "expected_bim_diffs": [{"ifc_guid": "...", "change_types": ["QUANTITY_MODIFIED"]}],
  "expected_bid_price_classifications": [{"vendor_id": "...", "line_id": "...", "price_status": "FOOTNOTE_EXCLUDED"}],
  "expected_cwicr_adjustments": [{"vendor_id": "...", "line_id": "...", "cwicr_id": "AEGIS-CWICR-DIV26-001"}],
  "expected_schedule_risk": [{"vendor_id": "Meridian_Electrical", "p80_ld_exposure_usd_gt": 2000000}],
  "expected_prequal_outcomes": [{"vendor_id": "VEND-NEXUS-004", "verdict": "ALERT", "conflicting_evidence": true}],
  "expected_hcail_decision": {"vendor_id": "VEND-NEXUS-004", "decision": "ESCALATE_MANUAL_CHECK"},
  "required_provenance": ["doc_id values that must appear in at least one finding's citations"]
}
```

`y_gold.json` is generated directly from each scenario's planted parameters (the same literal constants the PDF/IFC/schedule generators use), independent of any agent code path, so it is never circular with respect to the pipeline's own output.

## Error Handling

| Condition | Handling |
|---|---|
| Docling/Ollama/Gemini unreachable or malformed response | `llm_adapter.call_structured` falls back through bounded repair, then returns `parsed=None`; calling specialist emits `MANUAL_CHECK`/`ALERT` for the affected item, never raises past the specialist boundary for this case |
| `AEGIS_LLM_BACKEND=live` but `aegis_mode=airgapped`/`aegis_airgap_strict=1` and model_tier requires cloud | `ModelRouter.route` already raises `AirGapViolationError` (Spec 1 behavior, reused as-is) |
| Vendor quote line price "TBD"/"per site walk" | `classify_price_status` -> `AMBIGUOUS_TBD`; CNP attempts resolution; unresolved after round 2 -> stays `AMBIGUOUS_TBD`, flows to `MANUAL_CHECK` via H-CAIL |
| Fabricated/nonexistent `oem_sku`, `ifc_guid`, `cwicr_id`, out-of-range `page_no`, unknown `doc_id` | `validate_pipeline_evidence` records an inconsistency; `apply_validation_downgrades` downgrades the specific `ClauseAuditResult` to `ALERT`; finding is never deleted |
| Missing IFC capacity property (Package B trap) | `extract_snapshot` already omits the missing quantity key (Spec 1 behavior); `compliance_agent`'s requirement/claim mapping treats an absent key as "no claim" -> `evaluate_clause` receives `claimed_value=None` -> `Verdict.ALERT` (never treated as 0) |
| A pipeline stage raises an unexpected exception | Caught at the stage boundary in `pipeline.py`; `StageExecutionStatus(succeeded=False, error=str(exc))` recorded; pipeline continues only if the stage's output is not required by the next stage's typed signature — if it is required (all four specialist stages are inputs to Validator/H-CAIL), the pipeline halts and raises `PipelineInputError` wrapping the stage error rather than fabricating a placeholder report |
| Dataset generator rerun | All writers are idempotent (`INSERT OR REPLACE`, deterministic overwrite); `validate_outputs` is run at the end of `main()` and raises `DatasetValidationError` listing every problem found, no partial silent success |
| FastMCP tool called with unknown `package` value | Raises a FastMCP `ToolError` with a clear message listing valid package names; no stack trace leakage |
| MCP server process fails to start / times out (Amber client) | `amber_client_demo.py` catches the `stdio_client`/`ClientSession.initialize()` exception, prints a clear diagnostic, and ensures the child process is terminated via the context manager before exiting non-zero |

## Testing Strategy

- **Dataset tests (`tests/test_datasets.py`)**: run the generator into a `tmp_path`, then assert: both packages exist with every required artifact; `ifcopenshell.open()` succeeds on all 4 IFC files; `pdfplumber` extracts non-empty text from every PDF; the SQLite file has the expected `cwicr_rates` row count and every division-26/23 planted category resolves by id; JSON catalogs validate against the shapes above; running the generator twice into the same directory yields byte-identical JSON files and the same SQLite row set; `y_gold.json` validates and its ids resolve into the package's own artifacts.
- **Specialist unit tests**: one test module per specialist (e.g. `tests/test_compliance_agent.py`) using `AEGIS_LLM_BACKEND=deterministic_test`, fixed fixtures, and the generated Package A/B data; assert the four planted Package A scenarios (Apex/VoltCore/Meridian/Nexus) and the two Package B OOD traps (missing capacity, unit mismatch) produce the `y_gold.json`-documented outcomes.
- **Validator negative tests**: construct reports with one deliberately fabricated identifier at a time (fake `oem_sku`, fake `ifc_guid`, fake `cwicr_id`, invalid `page_no`, unknown `doc_id`) and assert `validate_pipeline_evidence` flags each one and `apply_validation_downgrades` produces `ALERT`.
- **H-CAIL gate unit tests**: table-driven tests over the four decision branches (clean pass, FAIL-only, ALERT/MANUAL_CHECK present, unresolved CNP), each asserting `requires_human_approval is True` always and the correct `decision`/`triggering_verdicts`.
- **Pipeline integration tests (`tests/test_mcp_contracts.py` or a dedicated `tests/test_pipeline.py`)**: run `run_procurement_pipeline` end-to-end for both packages with `deterministic_test`, assert stage order via instrumented call tracking, assert `ProcurementPipelineResult` validates, assert Validator runs before the gate (ordering check on recorded stage timestamps/sequence).
- **MCP contract tests (`tests/test_mcp_contracts.py`)**: spin up the FastMCP server in-process (FastMCP supports in-memory client testing) or via `amber_client_demo`-style stdio launch; assert all 5 tool names are discoverable, input/output schemas match, Package A and B both execute, and an unknown package produces a clean tool error (no crash).
- **Regression protection**: no edits to `tests/test_contracts.py`, `tests/test_airgap_guard.py`, `tests/test_ingestion.py`, `tests/test_solvers.py` (including the AST firewall test in `test_solvers.py`); full suite (`uv run pytest tests/ -q`) must still report 225 Spec 1 tests passing alongside the new Spec 2 tests.
- **Air-gap integration test**: run `tests/` with `AEGIS_MODE=airgapped AEGIS_AIRGAP_STRICT=1 AEGIS_LLM_BACKEND=deterministic_test` and confirm no network calls occur (reusing Spec 1's `enforce_airgap_guard` mock-based assertions pattern from `test_airgap_guard.py` for the new Ollama call site in `llm_adapter.py`, verifying it is never reached in `deterministic_test` mode).

No property-based testing is introduced: every Spec 2 behavior under test is either (a) deterministic-but-example-shaped (named scenario fixtures: Apex/VoltCore/Meridian/Nexus, Package B traps), (b) integration/IO-shaped (dataset generation, MCP transport, process lifecycle), or (c) simple branching logic over a small enumerated state space (H-CAIL decision table, price-status classification already covered by Spec 1). None of these are the invariant/round-trip/idempotence-style properties PBT is suited for; example-based and integration tests give clearer, more auditable pass/fail signal for a procurement compliance system where every scenario must map to a named, inspectable ground-truth entry.
