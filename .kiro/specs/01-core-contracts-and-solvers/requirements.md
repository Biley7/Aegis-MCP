# Requirements Document

## Introduction

This document defines the requirements for Spec 1 of AEGIS-PROCURE MCP: the Python project foundation, the frozen shared Pydantic contracts, the air-gap security guard and model router foundation, deterministic IFC/PDF ingestion, and five deterministic procurement solvers. These requirements describe the behavior already committed by `design.md` and are the foundation consumed by Specs 2 and 3. No LLM specialists, FastMCP server, FastAPI endpoints, UI, datasets, or benchmark implementation are in scope.

## Glossary

- **The System**: the `aegis_procure` Python package being built in Spec 1.
- **Contract**: a frozen, `extra="forbid"` Pydantic v2 model defined in `contracts.py` shared by all Specs.
- **Verdict**: the five-state enum `PASS | FAIL | ALERT | MANUAL_CHECK | NA`.
- **AegisMode**: the enum `airgapped | cloud | hybrid_pareto` describing the active inference mode.
- **Strict Air-Gap Mode**: the runtime state when `AEGIS_AIRGAP_STRICT=1`, under which non-localhost outbound network communication must be blocked.
- **The Air-Gap Guard**: the `enforce_airgap_guard` context manager in `config.py`.
- **The Model Router**: the `ModelRouter` class in `config.py` that selects and tracks model backend/tier residency.
- **The IFC Bridge**: the `ifc_bridge.py` module performing IFC4 ingestion and revision diffing.
- **The PDF Parser**: the `docling_parser.py` module performing document ingestion with deterministic fallback.
- **The Precedence Resolver**: the `precedence_graph.py` solver resolving conflicting requirement values by document authority.
- **The Compliance Solver**: the `compliance_z3.py` solver performing Z3-backed deterministic compliance verification.
- **The Bid Accounting Solver**: the `bid_accounting.py` solver performing deterministic bid leveling arithmetic.
- **The Schedule Solver**: the `schedule_mc.py` solver performing fixed-seed Monte Carlo schedule risk simulation.
- **The Prequal Scorer**: the `prequal_scorer.py` solver performing deterministic vendor risk scoring.
- **Authority Level**: one of `RFI`, `ADDENDUM`, `BIM_REV_B`, `BASE_SPEC`, ranked in that descending order of precedence.
- **CWICR**: the Construction Work Item Cost Reference lookup used for bid accounting plug-cost pricing; only a repository interface and test implementation are in scope for Spec 1.

## Requirements

### Requirement 1: Python project foundation

**User Story:** As a developer extending AEGIS-PROCURE MCP, I want a reproducible Python 3.11+ project foundation managed by `uv`, so that Specs 2 and 3 can build on a consistent, lint-clean, testable base.

#### Acceptance Criteria

1. THE System SHALL target Python 3.11 or later.
2. THE System SHALL define its package using a `src/` layout with the package name `aegis_procure`.
3. THE System SHALL declare `pydantic>=2.7`, `pydantic-settings`, `z3-solver`, `numpy`, `ifcopenshell`, `docling`, `pdfplumber`, `httpx`, `mcp`, `fastmcp`, `fastapi`, `uvicorn`, `reportlab`, `pytest`, and `pytest-asyncio` as dependencies in `pyproject.toml`.
4. THE System SHALL configure Ruff-compatible formatting and linting rules in `pyproject.toml`.
5. THE System SHALL configure `pytest` and `pytest-asyncio` for test execution.
6. WHERE dependency resolution succeeds, THE System SHALL produce a reproducible `uv.lock` file.
7. THE System SHALL NOT define a `server.py`, `api.py`, or `[project.scripts]` entry point for Spec 1, since the real FastMCP server is a Spec 2 deliverable.
8. IF a required dependency cannot be installed due to an environmental or platform constraint, THEN THE System SHALL report the exact failure rather than silently downgrading Python or omitting the dependency.

### Requirement 2: Frozen shared contracts

**User Story:** As a developer of Specs 2 and 3, I want a complete, frozen set of shared Pydantic contracts, so that I can consume stable data models without redefining them.

#### Acceptance Criteria

1. THE System SHALL define every shared contract model using `ConfigDict(frozen=True, extra="forbid")`.
2. THE System SHALL define `Verdict` as exactly the literal values `PASS`, `FAIL`, `ALERT`, `MANUAL_CHECK`, `NA`.
3. THE System SHALL define `AegisMode` as exactly the literal values `airgapped`, `cloud`, `hybrid_pareto`.
4. THE System SHALL define `TelemetryRecord` with `input_tokens`, `output_tokens`, `latency_ms`, and `cost_usd` fields that reject negative values.
5. THE System SHALL define `ProvenanceCitation` with a `source_type` restricted to `pdf_text`, `pdf_table`, `ifc_bim`, `cwicr_db`, `oem_catalog`, `prequal_registry`, and with non-negative `page_no` and `row_idx` when present.
6. THE System SHALL define `ContextTuple` with exactly the four fields `instruction`, `curated_context`, `allowed_tools`, and `model_tier`, where `model_tier` is restricted to `fast_extract`, `deep_reason`, `deterministic`.
7. THE System SHALL define `BimElementSnapshot`, `BimDiffDelta`, `SpecRequirement`, `SubmittalClaim`, `ClauseAuditResult`, and `ComplianceReport` supporting IFC GUID identity, IFC class, element name, storey/room/container information, property-set data, quantity information, requirement identifiers, required and claimed values, requirement authority, source provenance, and five-state clause verdicts.
8. WHEN a `BimDiffDelta` is produced for an element whose quantities changed and whose properties also changed, THE System SHALL record the quantity change and the property change as independently identifiable entries on that delta.
9. THE System SHALL define `QuoteLineItem` with a `price_status` field restricted to `PRICED`, `INCLUDED_ZERO`, `BLANK_MISSING`, `FOOTNOTE_EXCLUDED`, `AMBIGUOUS_TBD`.
10. THE System SHALL define `CnpMessage` with a `message_type` field restricted to `cfp`, `propose`, `refine`, `refuse`, `accept`.
11. THE System SHALL define `PlugCostAdjustment`, `CnpClarificationTrace`, `VendorLeveledBid`, and `BidLevelingReport` supporting original quoted quantities and units, normalized quantities and units, unit prices and extended amounts, included-zero versus blank distinction, footnote exclusions, ambiguous pricing, plug-cost adjustments, CWICR provenance, vendor clarification rounds, and deterministic validation outcomes.
12. WHEN a `QuoteLineItem` is normalized, THE System SHALL preserve the original raw quantity and raw unit fields unchanged alongside the normalized fields.
13. THE System SHALL define `BomScheduleNode`, `LeadTimeForecast`, `OemEquivalentMatch`, and `ScheduleRiskReport` supporting localized BOM/CPM dependency relationships, supplier lead times, critical-path indicators, and grounded OEM equivalent evidence.
14. THE System SHALL define `LeadTimeForecast` with `p50_weeks`, `p80_weeks`, `p95_weeks`, `slip_probability`, `expected_slip_days_p80`, `ld_exposure_usd`, and `risk_drivers` fields.
15. THE System SHALL define `VendorPrequalScorecard` and `PrequalificationReport` with separate `numeric_score` and `verdict` fields, where `verdict` uses the `Verdict` enum.
16. THE System SHALL define `HcailGateDecision` with a `decision` field restricted to `RECOMMEND_AWARD`, `HOLD_FOR_CLARIFICATION`, `ESCALATE_MANUAL_CHECK`.
17. THE System SHALL define `ArcherBenchmarkMetrics` with `union_accuracy`, `hallucination_rate`, `avg_latency_ms`, and `avg_cost_usd` fields.
18. THE System SHALL define `ProcurementPipelineResult` capable of holding one `ComplianceReport`, one `BidLevelingReport`, one `ScheduleRiskReport`, one `PrequalificationReport`, one `AuditValidationReport`, one `HcailGateDecision`, a list of `ProvenanceCitation`, and a list of `TelemetryRecord`.
19. WHEN any shared contract model is serialized to JSON and deserialized back, THE System SHALL produce a model equal to the original.
20. IF an unexpected field is supplied when constructing any shared contract model, THEN THE System SHALL raise a validation error rather than discarding the field.
21. IF an attempt is made to mutate a field on an already-constructed shared contract instance, THEN THE System SHALL raise an error rather than allowing the mutation.

### Requirement 3: Configuration and strict air-gap enforcement

**User Story:** As an operator deploying AEGIS-PROCURE MCP in a private, air-gapped environment, I want configuration and a network guard that provably blocks non-localhost traffic in strict mode, so that no procurement data can leave the deployment.

#### Acceptance Criteria

1. THE System SHALL read `AEGIS_MODE`, `AEGIS_AIRGAP_STRICT`, `OLLAMA_HOST`, `OLLAMA_FAST_MODEL`, `OLLAMA_REASON_MODEL`, `OLLAMA_KEEP_ALIVE`, `GEMINI_API_KEY`, `GEMINI_FAST_MODEL`, and `GEMINI_REASON_MODEL` from the environment via `pydantic-settings`.
2. THE System SHALL default `AEGIS_MODE` to `airgapped` and `AEGIS_AIRGAP_STRICT` to `True` when unset.
3. THE System SHALL support constructing settings from an explicit mapping without reading or modifying the real process environment, for test purposes.
4. IF settings are rendered as a string or representation, THEN THE System SHALL NOT include the literal `GEMINI_API_KEY` value in that output.
5. THE System SHALL define `AirGapViolationError` as a distinct `RuntimeError` subclass.
6. WHILE strict air-gap mode is active, THE System SHALL block outbound connection attempts to any destination other than `127.0.0.1`, `localhost`, or `::1` and raise `AirGapViolationError`.
7. WHILE strict air-gap mode is active, THE System SHALL block outbound HTTPX synchronous requests to non-localhost destinations and raise `AirGapViolationError`.
8. WHILE strict air-gap mode is active, THE System SHALL block outbound HTTPX asynchronous requests to non-localhost destinations and raise `AirGapViolationError`.
9. WHILE strict air-gap mode is active, THE System SHALL permit outbound connection attempts to `127.0.0.1`, `localhost`, and `::1`.
10. IF a hostname resolves to a non-loopback address, THEN THE System SHALL block the connection even when the literal hostname string does not match a known external host.
11. WHEN the air-gap guard context is exited, THE System SHALL restore the original socket and HTTPX request behavior.
12. WHERE strict air-gap mode is disabled, THE System SHALL permit outbound connections without raising `AirGapViolationError`.
13. THE System SHALL implement a `ModelRouter` that selects a model backend and model name based on the active `AegisMode` and the requested `ContextTuple.model_tier`.
14. IF strict air-gap mode is active, THEN THE Model Router SHALL NOT select a cloud model backend under any requested tier.
15. WHILE two requests for different local Ollama model tiers are made in sequence, THE Model Router SHALL unload the previously resident local model before loading the next, such that at no point are two local models resident simultaneously.
16. THE Model Router SHALL use the configured `OLLAMA_KEEP_ALIVE` value when tracking a loaded local model.
17. THE System SHALL NOT import an LLM SDK into any module under `solvers/`.

### Requirement 4: Deterministic IFC ingestion

**User Story:** As a compliance specialist consumer (Spec 2), I want deterministic extraction and revision comparison of IFC4 BIM models, so that quantity and property changes are detected with exact provenance.

#### Acceptance Criteria

1. THE IFC Bridge SHALL load IFC4 files using IfcOpenShell.
2. WHEN an IFC element is extracted, THE IFC Bridge SHALL produce a `BimElementSnapshot` containing the element's `GlobalId`, IFC class, name, storey/container/room information, property sets, and quantities.
3. WHEN two IFC revisions are compared, THE IFC Bridge SHALL attempt `IfcDiff` with `relationships=["property", "type", "container"]` using the constructor signature supported by the installed IfcOpenShell version.
4. THE IFC Bridge SHALL pair the `IfcDiff` attempt with an independent deterministic property-set and quantity comparison using `ifcopenshell.util.element.get_psets()`-derived data.
5. THE IFC Bridge SHALL detect added elements, deleted elements, modified properties, modified quantities, type changes, and container changes between two revisions.
6. WHEN a switchgear assembly quantity changes from 2 to 3 and its SCCR property changes from 65kA to 100kA across two revisions, THE IFC Bridge SHALL report both changes, each tied to the correct IFC GUID.
7. IF the installed IfcOpenShell version's `IfcDiff` API does not support the attempted constructor signature, THEN THE IFC Bridge SHALL fall back to the independent deterministic comparison rather than failing ingestion.

### Requirement 5: Deterministic PDF ingestion

**User Story:** As a compliance specialist consumer (Spec 2), I want offline-capable PDF extraction with preserved provenance, so that specification text and tables can be audited without network dependency.

#### Acceptance Criteria

1. THE PDF Parser SHALL extract document id, page number, text blocks, table structures, row indices, and bounding boxes where the source format provides them.
2. WHILE strict air-gap mode is active, IF locally cached Docling model artifacts are not available, THEN THE PDF Parser SHALL use `pdfplumber` extraction instead of attempting a model download.
3. WHILE strict air-gap mode is active, THE PDF Parser SHALL NOT initiate a Hugging Face model download.
4. IF Docling extraction is unavailable for any reason, THEN THE PDF Parser SHALL fall back to `pdfplumber` rather than failing ingestion.
5. THE PDF Parser SHALL preserve page, row, and bounding-box information in both the Docling and `pdfplumber` extraction paths when the source format provides that information.
6. THE PDF Parser SHALL NOT fabricate a bounding box or provenance identifier that the source format does not provide.

### Requirement 6: Document precedence resolution

**User Story:** As a compliance specialist consumer (Spec 2), I want deterministic resolution of conflicting requirement values by document authority, so that the correct governing requirement is always identified with full audit history.

#### Acceptance Criteria

1. THE Precedence Resolver SHALL rank authority levels in the order `RFI` > `ADDENDUM` > `BIM_REV_B` > `BASE_SPEC`.
2. WHEN two or more `SpecRequirement` values for the same parameter have different authority levels, THE Precedence Resolver SHALL select the value with the highest-ranked authority as the winning requirement.
3. WHEN two or more `SpecRequirement` values for the same parameter share the same authority level, THE Precedence Resolver SHALL select the value with the later timestamp as the winning requirement.
4. IF a `SpecRequirement` has a missing or invalid timestamp, THEN THE Precedence Resolver SHALL resolve the conflict using a documented deterministic fallback rather than raising an error.
5. THE Precedence Resolver SHALL preserve both the winning requirement's citation and every superseded requirement's citation in its result.
6. THE Precedence Resolver SHALL NOT discard any input `SpecRequirement` from its result.
7. WHEN a Base Specification requires SCCR >= 65kA and RFI #104 requires SCCR >= 100kA for the same parameter, THE Precedence Resolver SHALL select RFI #104 as authoritative while retaining the Base Specification citation as superseded.

### Requirement 7: Deterministic compliance verification

**User Story:** As a compliance specialist consumer (Spec 2), I want deterministic, Z3-backed verification of engineering requirements against submittal claims, so that compliance verdicts are provable and never guessed.

#### Acceptance Criteria

1. THE Compliance Solver SHALL evaluate `>=`, `<=`, `==`, numeric range, required boolean flag, and enum set membership constraints.
2. THE Compliance Solver SHALL normalize compatible units, including `kA`, `A`, `V`, `kV`, `kW`, `Tons`, `GPM`, and `L/s`, before evaluating a numeric constraint.
3. IF a requirement's unit and a claim's unit belong to different physical dimensions, THEN THE Compliance Solver SHALL reject the comparison rather than evaluating it numerically.
4. THE Compliance Solver SHALL retain both the original and the normalized values associated with a clause audit result.
5. THE Compliance Solver SHALL attach the source provenance citation to every clause audit result.
6. WHEN a verified requirement is satisfied, THE Compliance Solver SHALL emit `PASS`.
7. WHEN a verified requirement is violated, THEN THE Compliance Solver SHALL emit `FAIL`.
8. IF a required source property is missing or malformed, THEN THE Compliance Solver SHALL emit `ALERT`.
9. IF a claimed value is ambiguous or unparseable, THEN THE Compliance Solver SHALL emit `MANUAL_CHECK` rather than treating the value as zero or any other numeric default.
10. IF a requirement does not apply to the submittal's scope, THEN THE Compliance Solver SHALL emit `NA`.
11. WHEN a claimed SCCR of 65kA is evaluated against a required SCCR of >= 100kA, THE Compliance Solver SHALL emit `FAIL`.
12. WHEN a claimed material of Aluminum is evaluated against a required material of Copper, THE Compliance Solver SHALL emit `FAIL`.

### Requirement 8: Deterministic bid accounting

**User Story:** As a bid leveling specialist consumer (Spec 2), I want deterministic pricing classification and landed-cost accounting with full auditability, so that vendor bids can be leveled without losing original evidence.

#### Acceptance Criteria

1. THE Bid Accounting Solver SHALL normalize compatible quantities and units, including `ft`/`m` and `Tons`/`kW_th` using a documented conversion convention.
2. IF two quantities use incompatible units, THEN THE Bid Accounting Solver SHALL reject the conversion rather than mixing the units.
3. WHEN a vendor line item shows an explicit `$0.00` price marked as included, THE Bid Accounting Solver SHALL classify it as `INCLUDED_ZERO`.
4. WHEN a vendor line item has a blank price cell, THE Bid Accounting Solver SHALL classify it as `BLANK_MISSING`.
5. WHEN a vendor line item's scope is excluded by a footnote, THE Bid Accounting Solver SHALL classify it as `FOOTNOTE_EXCLUDED`.
6. WHEN a vendor line item shows `TBD` or `per site walk` as its price, THE Bid Accounting Solver SHALL classify it as `AMBIGUOUS_TBD`.
7. WHEN a vendor line item shows an explicit numeric price, THE Bid Accounting Solver SHALL classify it as `PRICED`.
8. IF a line item is classified `AMBIGUOUS_TBD`, THEN THE System SHALL map that classification to `MANUAL_CHECK` at the report layer.
9. THE Bid Accounting Solver SHALL calculate plug costs for footnote-excluded and blank-missing scope using an injected CWICR repository lookup.
10. THE Bid Accounting Solver SHALL preserve the exact `cwicr_id` from a repository lookup in the resulting citation.
11. WHEN a vendor-quoted quantity is less than a revised BIM quantity for the same line, THE Bid Accounting Solver SHALL calculate the additional cost as the quantity difference multiplied by the unit price.
12. THE Bid Accounting Solver SHALL NOT recompute the full revised quantity at the unit price as a replacement for the original quoted amount, in order to avoid double counting.
13. THE Bid Accounting Solver SHALL calculate the True Total Landed Cost as the sum of the base quoted total, all plug-cost adjustments, and all revision adjustments.
14. THE Bid Accounting Solver SHALL keep the original bid value, plug-cost adjustments, and revision adjustments independently auditable in its result.
15. THE Bid Accounting Solver SHALL NOT overwrite a raw vendor value with a normalized value.

### Requirement 9: Deterministic schedule risk simulation

**User Story:** As a schedule risk specialist consumer (Spec 2), I want a fixed-seed Monte Carlo simulation of supplier lead times and dependency propagation, so that schedule risk and liquidated-damages exposure are reproducible and grounded.

#### Acceptance Criteria

1. THE Schedule Solver SHALL use a fixed random seed of 42 and exactly 5000 simulation trials.
2. THE Schedule Solver SHALL support triangular or PERT lead-time distributions with named risk drivers.
3. THE Schedule Solver SHALL propagate a supplier delay only to BOM/CPM nodes that are dependents of the delayed node.
4. THE Schedule Solver SHALL NOT propagate a supplier delay to a BOM/CPM node that is not a dependent of the delayed node.
5. THE Schedule Solver SHALL produce P50, P80, and P95 lead-time estimates such that P50 <= P80 <= P95.
6. THE Schedule Solver SHALL produce a slip probability between 0 and 1 inclusive.
7. THE Schedule Solver SHALL calculate `ld_exposure_usd` as `max(0, expected_slip_days_p80) * ld_per_day_usd`.
8. IF a distribution input has a negative lead time or violates `low <= mode <= high`, THEN THE Schedule Solver SHALL reject the input via validation before simulation runs.
9. THE Schedule Solver SHALL report risk drivers that trace back to an input distribution rather than fabricating a risk driver.
10. WHEN the simulation is run twice with the same seed and the same inputs, THE Schedule Solver SHALL produce identical results.

### Requirement 10: Deterministic vendor prequalification scoring

**User Story:** As a vendor prequalification specialist consumer (Spec 2), I want deterministic weighted risk scoring with a separate five-state audit verdict, so that vendor risk is traceable without conflating a numeric score with a compliance decision.

#### Acceptance Criteria

1. THE Prequal Scorer SHALL compute a deterministic weighted numeric score from license validity, OSHA/safety evidence, EMR, bonding capacity, bid value, and historical schedule variance.
2. WHEN EMR <= 1.0, THE Prequal Scorer SHALL classify the EMR band as PASS-band.
3. WHEN EMR is greater than 1.0 and less than or equal to 1.25, THE Prequal Scorer SHALL classify the EMR band as FLAG-band.
4. WHEN EMR is greater than 1.25, THE Prequal Scorer SHALL classify the EMR band as FAIL-band.
5. THE Prequal Scorer SHALL attach a provenance citation to each evidence item used in scoring.
6. IF required evidence is missing, THEN THE Prequal Scorer SHALL record the gap explicitly rather than fabricating a value and SHALL emit a `verdict` of `ALERT` for that scorecard.
7. THE Prequal Scorer SHALL keep `numeric_score` and the five-state `verdict` as independently computed fields.
8. THE Prequal Scorer SHALL NOT substitute an EMR FLAG-band classification for `ALERT` or force it to `PASS` or `FAIL`; it SHALL emit `MANUAL_CHECK` when all other evidence is present and acceptable.

### Requirement 11: Comprehensive automated testing

**User Story:** As a maintainer of AEGIS-PROCURE MCP, I want comprehensive automated tests covering contracts, configuration, ingestion, and solvers, so that Spec 1's guarantees are verifiable and regressions are caught automatically.

#### Acceptance Criteria

1. THE System SHALL provide `tests/test_solvers.py`, `tests/test_airgap_guard.py`, and `tests/test_ingestion.py`.
2. THE System SHALL make all tests runnable via `uv run pytest tests/ -q`.
3. THE System SHALL test the air-gap guard using mocked network calls rather than real external network access.
4. THE System SHALL test IFC ingestion using programmatically generated temporary IFC4 fixtures rather than checked-in production data.
5. THE System SHALL test PDF ingestion using a programmatically generated temporary PDF rather than checked-in production data.
6. THE System SHALL test bid accounting's CWICR integration using a temporary SQLite fixture rather than a fabricated production database.
7. IF a required dependency or system library is unavailable in the test environment, THEN THE System SHALL report the exact blocker separately from any implementation test failure.

### Requirement 12: Scope boundary enforcement

**User Story:** As the project owner, I want Spec 1 to strictly exclude later-phase functionality, so that Specs 2 and 3 are not prematurely implemented and architectural sequencing is preserved.

#### Acceptance Criteria

1. THE System SHALL NOT implement an LLM specialist agent in Spec 1.
2. THE System SHALL NOT implement a vendor clarification agent or live CNP orchestration in Spec 1.
3. THE System SHALL NOT implement dataset PDF/IFC generators, real CWICR data, or real OEM datasets in Spec 1.
4. THE System SHALL NOT implement a FastMCP server, Amber client, FastAPI endpoints, or a React/Vite UI in Spec 1.
5. THE System SHALL NOT implement Docker deployment, the ARCHER benchmark, or a final README/deployment script in Spec 1.
