# Implementation Plan

## Overview

This plan implements Spec 1 of AEGIS-PROCURE MCP: the Python project foundation, frozen shared contracts, air-gap configuration guard, deterministic IFC/PDF ingestion, and five deterministic solvers, each with unit, example, and property-based tests. Implementation language is Python 3.11+, managed with `uv`.

## Tasks

- [x] 1. Project foundation
  - Create `pyproject.toml` with Python 3.11+ requirement, `src/` layout, package name `aegis_procure`, the full dependency list (`pydantic>=2.7`, `pydantic-settings`, `z3-solver`, `numpy`, `ifcopenshell`, `docling`, `pdfplumber`, `httpx`, `mcp`, `fastmcp`, `fastapi`, `uvicorn`, `reportlab`, `pytest`, `pytest-asyncio`), plus dev dependencies `ruff` and `hypothesis`
  - Configure Ruff lint/format rules and pytest/pytest-asyncio settings in `pyproject.toml`
  - Do NOT add a `[project.scripts]` entry or `server.py`/`api.py`
  - Run `uv sync` and report lock/resolution results or exact blockers
  - _Requirements: 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.7, 1.8_

- [x] 2. Core contracts: enums, base model, and simple shared models
  - [x] 2.1 Implement `Verdict`, `AegisMode`, `FrozenModel` base, `ProvenanceCitation`, `TelemetryRecord`, `ContextTuple` in `src/aegis_procure/contracts.py`
    - _Requirements: 2.1, 2.2, 2.3, 2.4, 2.5, 2.6_
  - [x] 2.2 Write contract tests for frozen/forbid-extra behavior, JSON round-trip, and non-negative field validation for the models above in `tests/test_contracts.py`
    - _Requirements: 2.19, 2.20, 2.21_
  - [ ]* 2.3 Property test: Property 1 (mutation/unknown-field rejection) using Hypothesis-generated instances of the models above, >=100 examples
    - _Requirements: 2.1, 2.20, 2.21_
  - [ ]* 2.4 Property test: Property 2 (JSON round-trip) for the models above
    - _Requirements: 2.19_
  - [ ]* 2.5 Property test: Property 3 (non-negative numeric fields) for `TelemetryRecord` and `ProvenanceCitation`
    - _Requirements: 2.4, 2.5_

- [x] 3. Core contracts: BIM and compliance models
  - [x] 3.1 Implement `BimPropertyValue`, `BimElementSnapshot`, `BimChangeType`, `BimDiffDelta`, `SpecRequirement`, `SubmittalClaim`, `ClauseAuditResult`, `ComplianceReport` in `contracts.py`
    - _Requirements: 2.7, 2.8_
  - [x] 3.2 Extend `tests/test_contracts.py` with structural/round-trip tests for the BIM and compliance models
    - _Requirements: 2.19, 2.20, 2.21_
  - [ ]* 3.3 Property test: Property 4 (`BimDiffDelta` distinguishes quantity vs property modification) over generated `BimElementSnapshot` pairs
    - _Requirements: 2.8_

- [x] 4. Core contracts: bid leveling and CNP models
  - [x] 4.1 Implement `QuoteLineItem`, `PlugCostAdjustment`, `CnpMessage`, `CnpClarificationTrace`, `VendorLeveledBid`, `BidLevelingReport` in `contracts.py`
    - _Requirements: 2.9, 2.10, 2.11, 2.12_
  - [x] 4.2 Extend `tests/test_contracts.py` with structural/round-trip tests for these models, including explicit `price_status` and `message_type` literal coverage
    - _Requirements: 2.9, 2.10, 2.19_
  - [ ]* 4.3 Property test: Property 5 (raw vendor values never overwritten by normalization) over generated `QuoteLineItem` normalization inputs
    - _Requirements: 2.12_

- [x] 5. Core contracts: schedule, prequal, governance, and pipeline models
  - [x] 5.1 Implement `BomScheduleNode`, `LeadTimeForecast`, `OemEquivalentMatch`, `ScheduleRiskReport` in `contracts.py`
    - _Requirements: 2.13, 2.14_
  - [x] 5.2 Implement `VendorPrequalScorecard`, `PrequalificationReport` in `contracts.py`
    - _Requirements: 2.15_
  - [x] 5.3 Implement `HcailGateDecision`, `AuditValidationReport`, `ProcurementPipelineResult`, `ArcherBenchmarkMetrics` in `contracts.py`
    - _Requirements: 2.16, 2.17, 2.18_
  - [x] 5.4 Write the Contract Compatibility Gate integration test: construct one instance of each of `ComplianceReport`, `BidLevelingReport`, `ScheduleRiskReport`, `PrequalificationReport`, `AuditValidationReport`, `HcailGateDecision`, and assemble a `ProcurementPipelineResult` without any adapter layer
    - _Requirements: 2.18_
  - [x] 5.5 Checkpoint: run `uv run pytest tests/test_contracts.py -q` and confirm `contracts.py` is complete and internally consistent before starting configuration and solver work
    - _Requirements: 2.1, 2.19, 2.20, 2.21_

- [x] 6. Configuration: `AegisSettings`
  - [x] 6.1 Implement `AegisSettings` in `src/aegis_procure/config.py` using `pydantic-settings`, with documented defaults, redacted `__repr__`/`__str__`, and construction from an explicit mapping for tests
    - _Requirements: 3.1, 3.2, 3.3, 3.4_
  - [x] 6.2 Write `tests/test_airgap_guard.py` setup fixtures and settings-construction tests (defaults, overrides, no real env mutation)
    - _Requirements: 3.1, 3.2, 3.3_
  - [ ]* 6.3 Property test: Property 6 (settings boolean/env parsing determinism) over generated env dictionaries
    - _Requirements: 3.1, 3.2, 3.3_
  - [ ]* 6.4 Property test: Property 7 (Gemini API key never exposed in str/repr) over generated secret strings
    - _Requirements: 3.4_

- [x] 7. Configuration: air-gap guard
  - [x] 7.1 Implement `AirGapViolationError` and `is_allowed_destination` in `config.py`
    - _Requirements: 3.5, 3.6, 3.9_
  - [x] 7.2 Implement `enforce_airgap_guard` context manager patching `socket.socket.connect`, `httpx.HTTPTransport.handle_request`, and `httpx.AsyncHTTPTransport.handle_async_request`, including DNS-resolution-based blocking and full restoration on exit
    - _Requirements: 3.6, 3.7, 3.8, 3.10, 3.11, 3.12_
  - [x] 7.3 Write mock-based tests in `tests/test_airgap_guard.py` covering blocked/allowed sync socket, blocked/allowed httpx sync, blocked/allowed httpx async, restoration after exit, and strict-mode-disabled passthrough
    - _Requirements: 3.6, 3.7, 3.8, 3.9, 3.11, 3.12_
  - [ ]* 7.4 Property test: Property 8 (sync socket host partition) over generated hostnames
    - _Requirements: 3.6, 3.9_
  - [ ]* 7.5 Property test: Property 9 (httpx sync/async host partition) over generated URLs
    - _Requirements: 3.7, 3.8_
  - [ ]* 7.6 Property test: Property 10 (DNS-resolved external destinations cannot bypass the guard) using a mocked resolver
    - _Requirements: 3.10_
  - [x] 7.7 Checkpoint: run `uv run pytest tests/test_airgap_guard.py -q` and confirm no real outbound network call occurred during the run
    - _Requirements: 3.6, 3.7, 3.8, 3.9, 3.10, 3.11, 3.12_

- [x] 8. Configuration: `ModelRouter`
  - [x] 8.1 Implement `ModelTierSelection` and `ModelRouter` (`route`, `load`, `currently_loaded_ollama_model`) in `config.py`, raising `AirGapViolationError` on disallowed cloud selection
    - _Requirements: 3.13, 3.14, 3.15, 3.16, 3.17_
  - [x] 8.2 Write unit tests for routing decisions across `airgapped`/`cloud`/`hybrid_pareto` modes and tiers, and for sequential load/unload bookkeeping
    - _Requirements: 3.13, 3.15, 3.16_
  - [ ]* 8.3 Property test: Property 11 (never selects cloud under strict mode) over generated mode/tier combinations
    - _Requirements: 3.14_
  - [ ]* 8.4 Property test: Property 12 (never two local models resident simultaneously) over generated route/load call sequences
    - _Requirements: 3.15, 3.16_
  - [x] 8.5 Verify no module under `solvers/` imports an LLM SDK (static check as part of the test suite, e.g. an import-scan test)
    - _Requirements: 3.17_

- [x] 9. IFC ingestion
  - [x] 9.1 Implement `load_ifc`, `extract_snapshot`, `extract_all_snapshots` in `src/aegis_procure/ingestion/ifc_bridge.py` using IfcOpenShell, populating `BimElementSnapshot`
    - _Requirements: 4.1, 4.2_
  - [x] 9.2 Implement `diff_revisions`: runtime-introspected `IfcDiff` attempt plus independent deterministic `get_psets()`-based comparison, unioned into `BimDiffDelta` records
    - _Requirements: 4.3, 4.4, 4.5, 4.7_
  - [x] 9.3 Write `tests/test_ingestion.py` fixtures that programmatically generate two small temporary IFC4 models (Revision A: 2 switchgear assemblies at 65kA SCCR; Revision B: 3 assemblies at 100kA SCCR) via `ifcopenshell.api`
    - _Requirements: 4.6_
  - [x] 9.4 Write IFC ingestion tests: correct GUID extraction, added/deleted element handling, property-set change detection, quantity change detection, and exact GUID provenance on the regression fixture
    - _Requirements: 4.2, 4.5, 4.6_
  - [x] 9.5 Write a test forcing the `IfcDiff` attempt to fail/be unsupported and confirming the independent comparison still detects all changes
    - _Requirements: 4.7_

- [x] 10. PDF ingestion
  - [x] 10.1 Implement `_docling_artifacts_cached`, `_parse_with_docling`, `_parse_with_pdfplumber`, and `parse_pdf` in `src/aegis_procure/ingestion/docling_parser.py`
    - _Requirements: 5.1, 5.2, 5.3, 5.4, 5.5, 5.6_
  - [x] 10.2 Write a `tests/test_ingestion.py` fixture generating a temporary PDF via ReportLab containing a small table with identifiable cells across at least one page
    - _Requirements: 5.1_
  - [x] 10.3 Write PDF ingestion tests: correct doc_id/page_no/row_idx/bbox extraction via `pdfplumber`, deterministic fallback when Docling artifacts are absent, and no network call attempted under strict air-gap mode (mock-verified)
    - _Requirements: 5.1, 5.2, 5.3, 5.4, 5.5, 5.6_

- [x] 11. Precedence resolver solver
  - [x] 11.1 Implement `_AUTHORITY_RANK`, `PrecedenceResolution`, and `resolve_precedence` in `src/aegis_procure/solvers/precedence_graph.py`
    - _Requirements: 6.1, 6.2, 6.3, 6.4, 6.5, 6.6_
  - [x] 11.2 Write the named regression test: Base Spec SCCR>=65kA vs RFI #104 SCCR>=100kA resolves to RFI #104 with Base Spec citation retained as superseded
    - _Requirements: 6.7_
  - [ ]* 11.3 Property test: Property 13 (authority ranking) over generated requirement sets
    - _Requirements: 6.1, 6.2_
  - [ ]* 11.4 Property test: Property 14 (timestamp tiebreak determinism) over generated same-authority pairs
    - _Requirements: 6.3_
  - [ ]* 11.5 Property test: Property 15 (never raises/drops on missing timestamps) over generated malformed-timestamp sets
    - _Requirements: 6.4, 6.5, 6.6_

- [x] 12. Compliance Z3 solver
  - [x] 12.1 Implement `_UNIT_DIMENSIONS` and `normalize` in `src/aegis_procure/solvers/compliance_z3.py`
    - _Requirements: 7.2_
  - [x] 12.2 Implement `evaluate_clause` covering `>=`/`<=`/`==`/range, flag, enum_in, missing/ambiguous/NA handling, and Z3-backed numeric constraint checking
    - _Requirements: 7.1, 7.3, 7.4, 7.5, 7.6, 7.7, 7.8, 7.9, 7.10_
  - [x] 12.3 Write the named regression tests: 65kA vs required 100kA -> FAIL; Aluminum vs required Copper -> FAIL; missing property -> ALERT; "TBD" -> MANUAL_CHECK; valid satisfaction -> PASS; not-applicable -> NA
    - _Requirements: 7.6, 7.7, 7.8, 7.9, 7.10, 7.11, 7.12_
  - [ ]* 12.4 Property test: Property 16 (verdict matches reference comparison after normalization) over generated compatible-unit tuples
    - _Requirements: 7.1, 7.2, 7.6, 7.7_
  - [ ]* 12.5 Property test: Property 17 (cross-dimension rejection) over generated incompatible unit pairs
    - _Requirements: 7.3_
  - [ ]* 12.6 Property test: Property 18 (ambiguous input never treated as zero) over generated unparseable claim strings
    - _Requirements: 7.9_

- [x] 13. Bid accounting solver
  - [x] 13.1 Implement `CwicrRate`, `CwicrRepository` protocol, `SqliteCwicrRepository`, `_QUANTITY_UNIT_FACTORS`, `classify_price_status`, `convert_quantity` in `src/aegis_procure/solvers/bid_accounting.py`
    - _Requirements: 8.1, 8.2, 8.3, 8.4, 8.5, 8.6, 8.7, 8.9, 8.10_
  - [x] 13.2 Implement `reconcile_revision_quantity`, `LandedCostBreakdown`, `compute_true_landed_cost`
    - _Requirements: 8.11, 8.12, 8.13, 8.14, 8.15_
  - [x] 13.3 Write temp-SQLite fixture-backed tests for `SqliteCwicrRepository` lookups preserving exact `cwicr_id`
    - _Requirements: 8.9, 8.10_
  - [x] 13.4 Write the named pricing-table regression test: explicit `$0.00` included vs blank vs footnote-excluded vs `TBD` vs explicit numeric price, each classified correctly, with `AMBIGUOUS_TBD` mapped to `MANUAL_CHECK` at the report layer
    - _Requirements: 8.3, 8.4, 8.5, 8.6, 8.7, 8.8_
  - [x] 13.5 Write the named revision reconciliation regression test: quoted quantity 2, revised quantity 3, unit price $10,000 -> additional cost $10,000, no double counting
    - _Requirements: 8.11, 8.12_
  - [ ]* 13.6 Property test: Property 19 (price-status classification mapping) over generated raw cell representations
    - _Requirements: 8.3, 8.4, 8.5, 8.6, 8.7_
  - [ ]* 13.7 Property test: Property 20 (`AMBIGUOUS_TBD` implies `MANUAL_CHECK`) over generated ambiguous line items
    - _Requirements: 8.8_
  - [ ]* 13.8 Property test: Property 21 (revision reconciliation never double counts) over generated quantity/price triples
    - _Requirements: 8.11, 8.12_
  - [ ]* 13.9 Property test: Property 22 (true landed cost exact sum, components independently retrievable) over generated adjustment sets
    - _Requirements: 8.13, 8.14_
  - [ ]* 13.10 Property test: Property 23 (CWICR id preserved exactly) over generated repository rows
    - _Requirements: 8.9, 8.10_

- [x] 14. Schedule Monte Carlo solver
  - [x] 14.1 Implement `RiskDistribution` (with ordering validator) and the fixed `SEED`/`TRIALS` constants in `src/aegis_procure/solvers/schedule_mc.py`
    - _Requirements: 9.2, 9.8_
  - [x] 14.2 Implement `simulate`: sampling, dependency-scoped delay propagation, percentile calculation, slip probability, LD exposure, and traced risk drivers
    - _Requirements: 9.1, 9.3, 9.4, 9.5, 9.6, 9.7, 9.9, 9.10_
  - [x] 14.3 Write tests confirming exactly 5000 trials are executed and seed=42 is used
    - _Requirements: 9.1_
  - [ ]* 14.4 Property test: Property 24 (fixed-seed reproducibility) over generated configurations
    - _Requirements: 9.1, 9.10_
  - [ ]* 14.5 Property test: Property 25 (percentile ordering and probability bounds) over generated configurations
    - _Requirements: 9.5, 9.6_
  - [ ]* 14.6 Property test: Property 26 (delay propagation confined to dependents) over generated dependency graphs
    - _Requirements: 9.3, 9.4_
  - [ ]* 14.7 Property test: Property 27 (LD exposure formula exact, clamped at zero) over generated slip-day/rate pairs
    - _Requirements: 9.7_
  - [ ]* 14.8 Property test: Property 28 (invalid distribution inputs rejected before simulation) over generated invalid distributions
    - _Requirements: 9.8_

- [x] 15. Vendor prequalification scorer
  - [x] 15.1 Implement `_WEIGHTS`, `classify_emr`, and `score_vendor` in `src/aegis_procure/solvers/prequal_scorer.py`, including re-normalized weighting over available evidence and explicit missing-evidence handling
    - _Requirements: 10.1, 10.2, 10.3, 10.4, 10.5, 10.6, 10.7, 10.8_
  - [x] 15.2 Write EMR boundary regression tests at exactly 1.0 and 1.25
    - _Requirements: 10.2, 10.3, 10.4_
  - [ ]* 15.3 Property test: Property 29 (EMR band classification at boundaries) over generated EMR floats
    - _Requirements: 10.2, 10.3, 10.4_
  - [ ]* 15.4 Property test: Property 30 (deterministic scoring) over generated evidence inputs
    - _Requirements: 10.1_
  - [ ]* 15.5 Property test: Property 31 (verdict never silently forced) over generated evidence sets with missing fields and FLAG-band EMR
    - _Requirements: 10.6, 10.7, 10.8_

- [x] 16. Final quality gates and scope audit
  - [x] 16.1 Run `uv run pytest tests/ -q` for the full suite and record passed/failed/skipped counts
    - _Requirements: 11.2, 11.7_
  - [x] 16.2 Run `uv run ruff check .` and `uv run ruff format --check .`, fixing real issues rather than suppressing rules
    - _Requirements: 1.4_
  - [x] 16.3 Audit `contracts.py`, `config.py`, `ingestion/`, and `solvers/` against this design's public interfaces and confirm no Spec 2/3 functionality (specialists, FastMCP server, FastAPI, UI, datasets, benchmark) was implemented
    - _Requirements: 12.1, 12.2, 12.3, 12.4, 12.5_
  - [x] 16.4 Document final contract/public-interface summary and any environmental blockers encountered during `uv sync`/test execution
    - _Requirements: 1.8, 11.7_

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1"] },
    { "id": 1, "tasks": ["2.1"] },
    { "id": 2, "tasks": ["2.2", "2.3", "2.4", "2.5", "3.1"] },
    { "id": 3, "tasks": ["3.2", "3.3", "4.1"] },
    { "id": 4, "tasks": ["4.2", "4.3", "5.1", "5.2", "5.3"] },
    { "id": 5, "tasks": ["5.4"] },
    { "id": 6, "tasks": ["5.5"] },
    { "id": 7, "tasks": ["6.1", "9.1", "10.1"] },
    { "id": 8, "tasks": ["6.2", "6.3", "6.4", "7.1", "9.2", "9.3", "10.2"] },
    { "id": 9, "tasks": ["7.2", "9.4", "9.5", "10.3"] },
    { "id": 10, "tasks": ["7.3", "7.4", "7.5", "7.6"] },
    { "id": 11, "tasks": ["7.7", "8.1"] },
    { "id": 12, "tasks": ["8.2", "8.3", "8.4", "8.5"] },
    { "id": 13, "tasks": ["11.1", "12.1", "13.1", "14.1", "15.1"] },
    { "id": 14, "tasks": ["11.2", "11.3", "11.4", "11.5", "12.2", "13.2", "14.2", "15.2"] },
    { "id": 15, "tasks": ["12.3", "12.4", "12.5", "12.6", "13.3", "13.4", "13.5", "14.3", "14.4", "14.5", "14.6", "14.7", "14.8", "15.3", "15.4", "15.5"] },
    { "id": 16, "tasks": ["13.6", "13.7", "13.8", "13.9", "13.10"] },
    { "id": 17, "tasks": ["16.1"] },
    { "id": 18, "tasks": ["16.2", "16.3"] },
    { "id": 19, "tasks": ["16.4"] }
  ]
}
```

## Notes

- Tasks marked `[ ]*` are optional property-based tests (Hypothesis, >=100 examples each); they are strongly recommended but may be deferred if time-constrained without blocking the non-optional tasks in later waves.
- `contracts.py` is treated as frozen once task 5.5's checkpoint passes; later tasks must not retroactively change field names, enum values, or serialized structures.
- No task in this plan creates `server.py`, `api.py`, specialists, datasets, the FastMCP server, or the UI — those are explicitly out of scope per the design's Dependencies and Deferred Work section.
