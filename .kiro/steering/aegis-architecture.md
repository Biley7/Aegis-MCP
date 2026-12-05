---
inclusion: always
---

# AEGIS-PROCURE MCP — Permanent Architecture Rules

## A. Project Identity

- Project: AEGIS-PROCURE MCP (Air-Gapped, Neuro-Symbolic, BIM-Linked Procurement Specialist Suite; Kaya AI Grand Challenge Track 03, Vertical Agents + Private Deployment).
- Python package: `aegis_procure`.
- Source layout: `src/aegis_procure/`.
- Python 3.11+.
- Package management: `uv`.
- MCP integration: FastMCP.
- Supported transports: `stdio` and `streamable-http`.
- Primary orchestrator: Kaya AI's Amber.
- Deployment target: single-machine private deployment with strict air-gapped execution.

## B. Eight Architectural Invariants

### 1. Deterministic Orchestration — ARCHER H5

The procurement pipeline MUST follow this fixed execution sequence:

`Compliance → Bid Leveling & CNP → Schedule Risk & Equivalents → Vendor Pre-Qualification → Validator Service → H-CAIL Gate`

Never allow an LLM to improvise execution order, bypass a stage, or directly orchestrate unrestricted tool calls.

### 2. Strict Epistemic Firewall — Reliability-LLM

LLMs may ONLY perform:
- Structured information extraction.
- Semantic clarification drafting.
- Evidence-grounded rationale synthesis.

LLMs MUST NOT perform:
- Arithmetic.
- Unit conversions.
- Engineering inequalities.
- Bid accounting.
- Monte Carlo calculations.
- Liquidated Damages calculations.
- Deterministic compliance proofs.

All mathematical calculations and Z3/Python proofs MUST execute inside `src/aegis_procure/solvers/`.

Solver modules MUST NOT import any LLM SDK or invoke an LLM.

### 3. Curated Context 4-Tuple — AORCHESTRA

Every specialist MUST receive an explicit:

`(Instruction, Curated_Context, Minimal_Tools, Model_Tier)`

Never pass entire raw document histories or unrestricted datasets to specialists.

### 4. Five-State First-Class Verdict Space — ARCHER

Every audit and compliance check MUST emit exactly one of:

`PASS | FAIL | ALERT | MANUAL_CHECK | NA`

Never guess on missing, corrupted, ambiguous, or unparseable data.

- `PASS`: Verified requirement satisfied.
- `FAIL`: Verified requirement violated.
- `ALERT`: Missing, corrupted, or invalid source evidence.
- `MANUAL_CHECK`: Ambiguous or insufficiently interpretable evidence.
- `NA`: Requirement does not apply.

These five states must remain consistent throughout the system.

Prequalification may maintain a separate numeric score, but its final audit verdict must use the five-state contract.

### 5. Multi-Round Progressive Vendor Clarification — LLM-MR-CNP

Ambiguous, excluded, or incomplete bid lines trigger a bounded two-round Contract Net clarification workflow.

Use: `cfp → propose → refine`

Apply progressive specification disclosure, deterministic post-validation, and explicit termination conditions.

Never allow unlimited clarification loops.

### 6. Localized BOM/CPM Subgraph and Delay-Penalty Costing

Propagate supplier delays only through affected OFCI BOM/CPM dependency nodes.

Use a deterministic, fixed-seed 5,000-trial Monte Carlo simulation to produce P50/P80/P95 estimates.

Calculate:

`LD Exposure = max(0, Expected P80 Slip Days) × LD Per Day`

Keep LD exposure distinguishable from other commercial cost components.

Preserve the procurement cost relationship:

`CT = CV + CF + P`

where the individual terms are explicitly defined in the relevant accounting contracts.

### 7. Enterprise MAS Separation and H-CAIL Governance

Maintain three distinct architectural layers:

- Workers: `specialists/`
- Service Agents: `services/validator_service.py`, `services/hcail_gate.py`
- Support Agents: `services/telemetry_support.py`

Human authorization MUST be required for `MANUAL_CHECK`, `ALERT`, and high-stakes award recommendations.

An LLM must never independently authorize an award.

### 8. Grounded Evidence and Provenance

Every finding MUST reference at least one verifiable source identifier, such as:

`doc_id`, `page_no`, `row_idx`, `bbox`, `ifc_guid`, `cwicr_id`, or `oem_sku`.

Never fabricate citations, manufacturer models, vendor evidence, source documents, or identifiers.

## C. Critical Implementation Safeguards

### 1. Strict Air-Gap Mode

Configuration:

```env
AEGIS_MODE=airgapped
AEGIS_AIRGAP_STRICT=1
```

Strict air-gap mode MUST prevent non-localhost outbound network communication.

Allowed hosts:

- `127.0.0.1`
- `localhost`
- `::1`

External destinations MUST raise `AirGapViolationError`.

All network enforcement must be testable, scoped appropriately, and reversible after the guard is deactivated. Do not silently disable strict mode when a request fails.

### 2. Offline PDF Parsing Fallback

`docling_parser.py` must:

- Prefer locally cached Docling models.
- Never trigger an uncontrolled Hugging Face download in strict air-gap mode.
- Automatically fall back to deterministic `pdfplumber` extraction.
- Preserve page numbers, table rows, and bounding-box provenance.

An unavailable Docling model must not prevent offline PDF ingestion.

### 3. IFC Property-Set Diffing

`ifc_bridge.py` must attempt:

`IfcDiff(..., relationships=["property", "type", "container"])`

Pair this with deterministic comparison using `ifcopenshell.util.element.get_psets()`.

The implementation MUST detect both quantity changes and property-set modifications.

Examples:
- SCCR: `65kA → 100kA`.
- Switchgear quantity: `2 → 3`.

Every modification must retain its exact IFC GUID.

### 4. Sequential Local Ollama Loading

Use:

- `gemma4:e4b` for fast structured extraction.
- `qwen3.5` for deeper cross-document and CNP reasoning.

Load models sequentially, never concurrently, with `keep_alive = "2m"`.

Respect the 16GB unified-memory target.

## D. Three-Spec Execution Roadmap

All future implementation must happen through these three sequential Kiro Specs. Never implement future Spec functionality prematurely.

### Spec 1 — `01-core-contracts-and-solvers`

- `pyproject.toml`
- `contracts.py`
- `config.py`
- `ingestion/`
- `solvers/`
- Unit tests.

### Spec 2 — `02-datasets-specialists-mcp`

- `data/generate_datasets.py`
- Package A: Switchgear.
- Package B: Unseen OOD Chiller.
- CWICR SQLite database.
- Grounded OEM catalog.
- Vendor prequalification registry.
- Four procurement specialists.
- Validator, H-CAIL, and telemetry services.
- FastMCP server.
- Amber client demonstration.

### Spec 3 — `03-archer-benchmark-and-ui`

- `benchmarks/eval_archer.py`.
- ARCHER Union Accuracy (`A_U`) evaluation.
- FastAPI bridge.
- React Control Tower UI.
- H-CAIL human approval interface.
- `run_airgapped.sh`.
- `docker-compose.yml`.
- Judge-ready README.

## E. Target Directory Architecture (target, not current state)

```text
aegis-procure-mcp/
├── .kiro/
│   ├── steering/
│   │   └── aegis-architecture.md
│   └── specs/
│       ├── 01-core-contracts-and-solvers/
│       ├── 02-datasets-specialists-mcp/
│       └── 03-archer-benchmark-and-ui/
├── README.md
├── LICENSE
├── pyproject.toml
├── docker-compose.yml
├── run_airgapped.sh
├── .env.example
├── .gitignore
├── src/
│   └── aegis_procure/
│       ├── __init__.py
│       ├── config.py
│       ├── contracts.py
│       ├── server.py
│       ├── api.py
│       ├── ingestion/
│       │   ├── __init__.py
│       │   ├── docling_parser.py
│       │   └── ifc_bridge.py
│       ├── solvers/
│       │   ├── __init__.py
│       │   ├── precedence_graph.py
│       │   ├── compliance_z3.py
│       │   ├── bid_accounting.py
│       │   ├── schedule_mc.py
│       │   └── prequal_scorer.py
│       ├── specialists/
│       │   ├── __init__.py
│       │   ├── compliance_agent.py
│       │   ├── bid_leveling_agent.py
│       │   ├── risk_equivalents_agent.py
│       │   └── prequal_agent.py
│       └── services/
│           ├── __init__.py
│           ├── validator_service.py
│           ├── hcail_gate.py
│           └── telemetry_support.py
├── data/
│   ├── generate_datasets.py
│   ├── cwicr_rates.sqlite
│   ├── oem_equivalents.json
│   ├── vendor_prequal_registry.json
│   ├── package_a_switchgear/
│   │   ├── quotes/
│   │   └── y_gold.json
│   └── package_b_chiller_ood/
│       ├── quotes/
│       └── y_gold.json
├── benchmarks/
│   ├── eval_archer.py
│   └── results.json
├── tests/
│   ├── test_solvers.py
│   ├── test_airgap_guard.py
│   ├── test_ingestion.py
│   └── test_mcp_contracts.py
├── amber_client_demo.py
└── ui/
    ├── package.json
    ├── vite.config.ts
    └── src/
        ├── App.tsx
        ├── types/
        │   └── contracts.ts
        └── components/
            ├── PipelineStepper.tsx
            ├── BimComplianceView.tsx
            ├── BidLevelingMatrix.tsx
            ├── ScheduleRiskPanel.tsx
            ├── HcailGateModal.tsx
            └── ParetoBenchmarkView.tsx
```

## F. UI Design Standard (Spec 3)

- Minimalist enterprise Control Tower.
- High-contrast, professional interface.
- Light/dark theme toggle.
- Crisp tabular numerals.
- Custom unboxed wordmark/logo.
- Clean data tables and provenance trails.
- No generic purple gradients or excessive neon styling.
- Clear pipeline execution states and human approval indicators.
