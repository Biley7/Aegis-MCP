# Requirements Document

## Introduction

Spec 2 (`02-datasets-specialists-mcp`) delivers the grounded datasets, four vertical procurement specialists, the enterprise MAS service layer (Validator Service, H-CAIL Gate, Telemetry Support), the deterministic ARCHER pipeline orchestrator, and a FastMCP server with an Amber client demonstration for AEGIS-PROCURE MCP. It builds exclusively on Spec 1's frozen contracts, settings/air-gap guard/router, ingestion modules, and deterministic solvers, without modifying any Spec 1 file. Spec 3 (benchmarking, API bridge, UI) is explicitly out of scope.

## Glossary

- **AEGIS-PROCURE MCP**: the overall system (THE SYSTEM, when referred to generically below).
- **Dataset Generator**: `data/generate_datasets.py`, the reproducible offline script producing all grounded knowledge bases and procurement packages.
- **CWICR Database**: `data/cwicr_rates.sqlite`, the grounded unit-rate database modeled on the public DDC-CWICR dataset structure.
- **OEM Catalog**: `data/oem_equivalents.json`, the grounded manufacturer equipment-equivalents catalog.
- **Vendor Registry**: `data/vendor_prequal_registry.json`, the synthetic vendor prequalification evidence fixture.
- **Package A**: `data/package_a_switchgear/`, Project Hyperion, the primary known benchmark scenario (Division 26 switchgear).
- **Package B**: `data/package_b_chiller_ood/`, Project Titan, the unseen out-of-distribution benchmark scenario (Division 23 chiller).
- **LLM Adapter**: `specialists/llm_adapter.py`, the sole module permitted to perform LLM inference calls.
- **AORCHESTRA Context Tuple**: the `ContextTuple` (instruction, curated_context, allowed_tools, model_tier) every specialist must construct before an LLM call.
- **Compliance Agent**: `specialists/compliance_agent.py`, exposing MCP tool `audit_bim_and_submittal_compliance`.
- **Bid Leveling Agent**: `specialists/bid_leveling_agent.py`, exposing MCP tool `level_bids_and_clarify`.
- **Risk Equivalents Agent**: `specialists/risk_equivalents_agent.py`, exposing MCP tool `forecast_disruption_and_equivalents`.
- **Prequal Agent**: `specialists/prequal_agent.py`, exposing MCP tool `vet_vendor_prequalification`.
- **CNP Clarification Loop**: the bounded two-round `cfp -> propose -> refine` Contract Net Protocol used by the Bid Leveling Agent.
- **Validator Service**: `services/validator_service.py`, the final deterministic evidence-verification boundary.
- **H-CAIL Gate**: `services/hcail_gate.py`, the deterministic governance gate producing `HcailGateDecision`.
- **Telemetry Support**: `services/telemetry_support.py`, the module aggregating `TelemetryRecord` data.
- **Pipeline Orchestrator**: `src/aegis_procure/pipeline.py`, exposing `run_procurement_pipeline`, enforcing the fixed six-stage execution order.
- **MCP Server**: `src/aegis_procure/server.py`, the FastMCP server exposing the five MCP tools.
- **Amber Client Demo**: `amber_client_demo.py`, the real stdio MCP client demonstration.
- **Deterministic Test Backend**: the `AEGIS_LLM_BACKEND=deterministic_test` inference mode using fixture-backed parsing instead of real LLM calls.
- **Live Backend**: the `AEGIS_LLM_BACKEND=live` inference mode using the real configured Ollama/Gemini backend via Spec 1's `ModelRouter`.
- **Five-State Verdict**: one of `PASS`, `FAIL`, `ALERT`, `MANUAL_CHECK`, `NA` (Spec 1's `Verdict` enum).
- **Ground Truth Oracle**: `y_gold.json`, the immutable, independently generated expected-outcome file for a package.

## Requirements

### Requirement 1: Reproducible Dataset Generation

**User Story:** As a benchmark engineer, I want a single offline script that reproducibly generates all grounded knowledge bases and procurement packages, so that every test run and benchmark starts from identical, auditable data.

#### Acceptance Criteria

1. THE Dataset Generator SHALL produce `data/cwicr_rates.sqlite`, `data/oem_equivalents.json`, `data/vendor_prequal_registry.json`, `data/package_a_switchgear/`, and `data/package_b_chiller_ood/` when executed.
2. THE Dataset Generator SHALL use a fixed random seed for every randomized generation step.
3. WHEN the Dataset Generator is executed twice against the same output location, THE Dataset Generator SHALL produce logically identical generated artifacts on both runs.
4. THE Dataset Generator SHALL assign stable, deterministic IDs, GUIDs, vendor IDs, document IDs, and line IDs to every generated record.
5. THE Dataset Generator SHALL NOT derive any value in generated ground-truth data from the current system clock.
6. THE Dataset Generator SHALL generate all IFC, PDF, SQLite, and JSON artifacts programmatically.
7. WHEN the Dataset Generator is executed against an output location that already contains generated artifacts, THE Dataset Generator SHALL overwrite or upsert those artifacts without creating duplicate records.
8. WHEN the Dataset Generator completes writing artifacts, THE Dataset Generator SHALL validate every generated output before reporting success.
9. THE Dataset Generator SHALL generate IFC files that Spec 1's IFC ingestion module can load successfully.
10. THE Dataset Generator SHALL generate PDF files containing extractable text and extractable tables rather than rasterized images of text.
11. THE Dataset Generator SHALL execute without downloading any document, dataset, model, or dependency from an external network location.
12. THE Dataset Generator SHALL keep raw generated source records separate from derived analytical outputs.

### Requirement 2: Grounded CWICR Unit-Rate Database

**User Story:** As a cost estimator, I want a grounded unit-rate database covering Division 26 and Division 23 cost categories, so that bid leveling can apply defensible plug costs to excluded or ambiguous quote lines.

#### Acceptance Criteria

1. THE CWICR Database SHALL contain rate entries for Division 26 categories: freight, crane rigging, seismic anchoring, factory witness testing, and additional switchgear bay.
2. THE CWICR Database SHALL contain rate entries for Division 23 categories: chiller glycol fill, factory performance testing, vibration isolators, and rigging.
3. THE CWICR Database SHALL store, for every rate entry, a stable identifier, description, unit, rate, division, and source provenance.
4. THE CWICR Database SHALL store schema and version metadata.
5. IF the reference source does not provide a stable source-native identifier for a derived rate entry, THEN THE CWICR Database SHALL use a deterministic, explicitly namespaced project identifier and SHALL record that the identifier is derived rather than source-native.
6. THE CWICR Database SHALL NOT present a derived identifier as an official CWICR identifier.
7. THE CWICR Database SHALL NOT present a modeled or derived rate as an officially published rate.
8. WHEN a lookup is performed by `cwicr_id`, THE CWICR Database SHALL return the corresponding rate record.
9. THE CWICR Database SHALL be queryable through a deterministic SQLite repository interface compatible with Spec 1's bid accounting solver.
10. THE CWICR Database SHALL contain sufficient grounded entries to resolve every planted exclusion in Package A and Package B.

### Requirement 3: Grounded OEM Equivalents Catalog

**User Story:** As a procurement risk analyst, I want a grounded catalog of real manufacturer equipment families with documented technical attributes, so that schedule-risk-driven equivalent recommendations are explainable and never fabricated.

#### Acceptance Criteria

1. THE OEM Catalog SHALL include the equipment families: Eaton Magnum PXR, Eaton Pow-R-Line, Schneider Electric MasterPacT MTZ, Schneider Electric QED-2, ABB ReliaGear, ABB Emax 2, Trane CenTraVac, and YORK YK.
2. THE OEM Catalog SHALL record, for each family, manufacturer, product family, equipment category, relevant ratings and technical parameters, and a public documentation reference.
3. THE OEM Catalog SHALL record, for each family, which properties were actually verified against public documentation.
4. THE OEM Catalog SHALL record explicit technical compatibility criteria for each family.
5. THE OEM Catalog SHALL distinguish an exact equipment match from a technically acceptable equivalent.
6. IF a specification cannot be verified from available public documentation, THEN THE OEM Catalog SHALL represent that specification as unknown rather than filling it with an invented value.
7. THE OEM Catalog SHALL NOT include an invented model number, SKU, capacity, rating, performance value, or manufacturer claim.
8. THE OEM Catalog SHALL NOT mark two product families as equivalent solely because they share an equipment category.
9. THE OEM Catalog SHALL be usable by the Risk Equivalents Agent without network access at runtime.

### Requirement 4: Vendor Prequalification Registry

**User Story:** As a prequalification reviewer, I want a transparently synthetic vendor evidence registry covering every vendor in both packages, so that prequalification scoring is deterministic and auditable without relying on real business data.

#### Acceptance Criteria

1. THE Vendor Registry SHALL include a record for every vendor participating in Package A and Package B.
2. THE Vendor Registry SHALL record, for each vendor, a stable vendor ID, vendor name, package association, license information, license validity, EMR value with source reference, OSHA/safety evidence with source reference, bonding limit, historical schedule variance, and evidence status.
3. THE Vendor Registry SHALL disclose explicitly that vendor identities and records are synthetic test fixtures.
4. THE Vendor Registry SHALL NOT imply that a synthetic vendor record represents an actual registered business.
5. THE Vendor Registry SHALL provide evidence sufficient for deterministic prequalification scoring for every planted scenario.
6. THE Vendor Registry SHALL include conflicting evidence for the Package A Nexus scenario vendor.
7. WHERE a vendor record contains conflicting evidence, THE Vendor Registry SHALL preserve that conflict rather than silently resolving it to a single value.

### Requirement 5: Package A — Project Hyperion Planted Scenarios

**User Story:** As a benchmark designer, I want Package A to contain four distinct, independently verifiable vendor scenarios built on a two-revision IFC model and an authoritative RFI, so that compliance, bid leveling, schedule risk, and prequalification behavior can each be exercised against a known answer.

#### Acceptance Criteria

1. THE Dataset Generator SHALL produce `hyperion_revA.ifc` and `hyperion_revB.ifc` as valid IFC4 files loadable by Spec 1's IFC ingestion module.
2. THE Dataset Generator SHALL encode Revision A with two `IfcElectricDistributionBoard` assemblies, SCCR 65 kA, and copper busbar.
3. THE Dataset Generator SHALL encode Revision B with three `IfcElectricDistributionBoard` assemblies, SCCR 100 kA, and the additional assembly located in Electrical Room 2B.
4. THE Dataset Generator SHALL assign the additional Revision B assembly its own distinct IFC GUID.
5. THE Dataset Generator SHALL preserve the same IFC GUID across revisions for every element that persists between Revision A and Revision B.
6. THE Dataset Generator SHALL produce `Spec_Div26_262413.pdf` specifying 480V main switchgear requirements, an SCCR requirement of 65 kA, and copper busbar.
7. THE Dataset Generator SHALL produce `RFI_104_Addendum.pdf` as a later-authority document overriding the SCCR requirement to `>= 100 kA` and requiring a Dual-Feed ATS, with stable document ID, page references, and section references.
8. THE Dataset Generator SHALL produce `schedule_cpm.json` containing a zero-float milestone `M-14 Energization` targeting Week 42, a liquidated-damages rate of `$75,000/day`, supplier-dependent OFCI activities, predecessor relationships, lead-time distributions, and named risk drivers.
9. THE Dataset Generator SHALL produce four vendor quotation PDFs: `quotes/Apex_Power_Systems.pdf`, `quotes/VoltCore_Industrial.pdf`, `quotes/Meridian_Electrical.pdf`, and `quotes/Nexus_Switchgear.pdf`.
10. THE Dataset Generator SHALL encode `Apex_Power_Systems.pdf` as a `$1,380,000` total, Revision B quantities, RFI #104-compliant copper busbar at 100 kA SCCR, full scope, 34-40 week lead time, and a clean prequalification record.
11. THE Dataset Generator SHALL encode `VoltCore_Industrial.pdf` as a `$1,140,000` total, Revision A quantities (two bays), aluminum busbar, 65 kA SCCR, an `INCLUDED_ZERO` spare-fuses line, a `BLANK_MISSING` seismic-anchoring line, and a footnote excluding freight, crane rigging, and factory witness testing.
12. THE Dataset Generator SHALL encode `Meridian_Electrical.pdf` as a `$1,295,000` total, technically compliant equipment, and a 48-56 week lead time.
13. THE Dataset Generator SHALL encode `Nexus_Switchgear.pdf` with a Busway Tap Box line priced as `"TBD / per site walk"` and a corresponding conflicting-evidence vendor record in the Vendor Registry.
14. THE Dataset Generator SHALL produce `y_gold.json` for Package A containing expected clause-level verdicts, BIM difference findings, bid pricing classifications, compliance outcomes, CWICR adjustments, quantity reconciliation, schedule risk classifications, vendor prequalification outcomes, H-CAIL decisions, and required provenance references.
15. THE Dataset Generator SHALL generate Package A's ground truth from the scenario definition independently of any specialist agent's runtime output.

### Requirement 6: Package B — Project Titan Out-of-Distribution Scenario

**User Story:** As a benchmark designer, I want an unseen Division 23 chiller package processed by the same generic specialists and solvers as Package A, so that the system's generalization can be verified without package-specific code paths.

#### Acceptance Criteria

1. THE Dataset Generator SHALL produce `titan_revA.ifc` and `titan_revB.ifc` as valid IFC4 files loadable by Spec 1's IFC ingestion module, encoding 2,000-ton cooling-capacity chiller equipment with BOM/quantity relationships and spatial relationships.
2. THE Dataset Generator SHALL plant exactly one `IfcChiller` element in Package B missing its required capacity property set.
3. WHEN the Compliance Agent evaluates the `IfcChiller` element missing its capacity property, THE Compliance Agent SHALL emit `ALERT` for the corresponding clause rather than treating the missing capacity as zero.
4. THE Compliance Agent SHALL preserve the exact IFC GUID of the element with missing capacity in the corresponding finding's citations.
5. THE Dataset Generator SHALL include unit comparisons between Tons and kW_th and between GPM and L/s using documented engineering conversion conventions.
6. WHEN a unit comparison is normalized, THE system SHALL preserve both the original value and the normalized value.
7. THE Dataset Generator SHALL produce `Spec_Div23_236416.pdf` and `RFI_209_Addendum.pdf` with chiller technical requirements, capacity requirements, factory performance testing requirements, glycol fill requirements, vibration isolation requirements, rigging requirements, and traceable citations.
8. THE Dataset Generator SHALL produce a Package B `schedule_cpm.json` with supplier lead times, OFCI dependencies, critical milestones, delay distributions, named risk drivers, and an applicable LD rate, compatible with Spec 1's generic schedule solver.
9. THE Dataset Generator SHALL produce three vendor quotation PDFs for Package B with hidden commercial exclusions among glycol fill, factory performance testing, vibration isolators, and rigging.
10. THE Dataset Generator SHALL produce `y_gold.json` for Package B containing expected outcomes for IFC property completeness, the missing-capacity alert, unit normalization, compliance, bid pricing classifications, CWICR adjustments, schedule risk, prequalification, H-CAIL decision, and provenance.
11. THE Pipeline Orchestrator SHALL process Package B using the same specialist and solver interfaces used for Package A, without a Package B-specific conditional code path.

### Requirement 7: LLM Adapter and Inference Backend Selection

**User Story:** As a system integrator, I want a single controlled LLM adapter supporting both a deterministic test backend and a real inference backend, so that specialist behavior is testable offline and air-gap compliant while remaining compatible with real local or cloud inference.

#### Acceptance Criteria

1. THE LLM Adapter SHALL construct every LLM call through Spec 1's `ModelRouter`, `AegisSettings`, `ContextTuple`, and `enforce_airgap_guard`.
2. WHERE `AEGIS_LLM_BACKEND` is set to `deterministic_test`, THE LLM Adapter SHALL NOT call Ollama or Gemini and SHALL NOT require network access.
3. WHERE `AEGIS_LLM_BACKEND` is set to `deterministic_test`, THE LLM Adapter SHALL produce schema-valid outputs from deterministic parser-backed fixtures using the same specialist interfaces and output validation used by the live backend.
4. THE LLM Adapter SHALL NOT present a deterministic test backend result as genuine LLM output.
5. WHERE `AEGIS_LLM_BACKEND` is set to `live`, THE LLM Adapter SHALL use the backend and model selected by Spec 1's `ModelRouter`.
6. IF strict air-gap mode is active, THEN THE LLM Adapter SHALL NOT call the Gemini backend under any `AEGIS_LLM_BACKEND` value.
7. WHEN the Live Backend selects the Ollama backend, THE LLM Adapter SHALL communicate only with the configured localhost Ollama endpoint.
8. WHEN the Live Backend switches from one Ollama model to another, THE LLM Adapter SHALL unload the previously loaded model before the new model becomes active, and SHALL NOT keep both models resident concurrently.
9. IF an Ollama or Gemini call times out or returns a malformed response, THEN THE LLM Adapter SHALL NOT silently fall back to the other backend.
10. WHEN a structured LLM response fails contract validation, THE LLM Adapter SHALL perform at most two bounded repair passes using only the validation errors and minimum required context.
11. IF a structured LLM response still fails validation after the bounded repair passes, THEN THE LLM Adapter SHALL return a result that causes the calling specialist to emit `MANUAL_CHECK` or `ALERT` rather than a fabricated value.
12. THE LLM Adapter SHALL NOT allow a repair pass to alter deterministic evidence or solver outcomes.
13. THE test suite SHALL default to the Deterministic Test Backend.

### Requirement 8: AORCHESTRA Curated Context

**User Story:** As a system architect, I want every specialist call to construct an explicit, inspectable curated-context tuple, so that no specialist ever sends unrestricted document histories into model context.

#### Acceptance Criteria

1. WHEN a specialist invokes the LLM Adapter, THE specialist SHALL construct an explicit `ContextTuple` with `instruction`, `curated_context`, `allowed_tools`, and `model_tier`.
2. THE specialist SHALL include in `curated_context` only the evidence needed for that specific specialist task.
3. THE specialist SHALL NOT pass a complete raw document history or an unrestricted dataset into `curated_context`.

### Requirement 9: Compliance Agent

**User Story:** As a compliance reviewer, I want an agent that extracts requirement and submittal claims and resolves them using the deterministic precedence and Z3 solvers, so that compliance verdicts are provable rather than guessed.

#### Acceptance Criteria

1. THE Compliance Agent SHALL ingest specification PDFs, RFI/addendum PDFs, and IFC revisions for a package using Spec 1's ingestion modules.
2. THE Compliance Agent SHALL resolve requirement precedence using `solvers/precedence_graph.py`.
3. THE Compliance Agent SHALL evaluate clause compliance using `solvers/compliance_z3.py`.
4. THE Compliance Agent SHALL compare BIM Revision A and Revision B using Spec 1's IFC diffing.
5. THE Compliance Agent SHALL produce a `ComplianceReport` composed of `ClauseAuditResult` entries.
6. THE Compliance Agent SHALL expose its capability as the MCP tool `audit_bim_and_submittal_compliance`.
7. THE Compliance Agent SHALL NOT allow an LLM to perform a numeric compliance calculation, decide an inequality, override a Z3 verdict, or invent a missing IFC property.
8. THE Compliance Agent SHALL support both the Deterministic Test Backend and the Live Backend.

### Requirement 10: Bid Leveling and CNP Agent

**User Story:** As a bid leveling analyst, I want an agent that classifies vendor pricing, applies grounded cost adjustments, and runs a bounded clarification loop for ambiguous lines, so that the true landed cost of every bid is auditable.

#### Acceptance Criteria

1. THE Bid Leveling Agent SHALL parse vendor quotation PDFs and extract itemized prices and quantities while preserving the original pricing evidence.
2. THE Bid Leveling Agent SHALL classify each price line's status using `solvers/bid_accounting.py`.
3. THE Bid Leveling Agent SHALL apply grounded CWICR adjustments using the CWICR Database.
4. THE Bid Leveling Agent SHALL reconcile BIM revision quantity changes using `solvers/bid_accounting.py`'s revision reconciliation.
5. THE Bid Leveling Agent SHALL compute the True Total Landed Cost using `solvers/bid_accounting.py`.
6. THE Bid Leveling Agent SHALL expose its capability as the MCP tool `level_bids_and_clarify`.
7. WHEN a vendor quote line is ambiguous or incomplete, THE Bid Leveling Agent SHALL run the CNP Clarification Loop using the message sequence `cfp -> propose -> refine`, bounded to a maximum of two rounds.
8. THE Bid Leveling Agent SHALL record every CNP message with a stable message ID in an immutable `CnpClarificationTrace`.
9. IF a vendor quote line's price text is `"TBD"` or `"per site walk"`, THEN THE Bid Leveling Agent SHALL classify that line as requiring `MANUAL_CHECK` rather than converting it into a valid price.
10. THE Bid Leveling Agent SHALL NOT automatically convert a missing or ambiguous quote line into a valid price.
11. WHERE the Deterministic Test Backend is active, THE Bid Leveling Agent SHALL simulate clarification responses through fixed fixtures and SHALL NOT present a simulated response as a real vendor response.

### Requirement 11: Schedule Risk and OEM Equivalents Agent

**User Story:** As a schedule risk analyst, I want an agent that forecasts disruption using the deterministic Monte Carlo solver and surfaces grounded OEM equivalents, so that liquidated-damages exposure and mitigation options are both defensible.

#### Acceptance Criteria

1. THE Risk Equivalents Agent SHALL read a package's CPM graph and identify OFCI BOM dependencies and supplier lead-time claims.
2. THE Risk Equivalents Agent SHALL invoke Spec 1's deterministic Monte Carlo solver to produce P50, P80, and P95 lead-time estimates and liquidated-damages exposure.
3. THE Risk Equivalents Agent SHALL propagate delays only through the BOM/CPM nodes affected by the originating risk.
4. THE Risk Equivalents Agent SHALL NOT modify a value produced by the Monte Carlo solver.
5. THE Risk Equivalents Agent SHALL identify grounded OEM equivalents using the OEM Catalog when a schedule risk justifies an equivalent search.
6. THE Risk Equivalents Agent SHALL distinguish an exact OEM match from an acceptable OEM equivalent and SHALL preserve the OEM Catalog's source citation for each match.
7. IF the OEM Catalog's public technical evidence is insufficient to support a match, THEN THE Risk Equivalents Agent SHALL emit `MANUAL_CHECK` rather than a fabricated match.
8. THE Risk Equivalents Agent SHALL expose its capability as the MCP tool `forecast_disruption_and_equivalents`.
9. THE Risk Equivalents Agent SHALL NOT allow an LLM to invent an OEM model, SKU, rating, or compatibility claim.

### Requirement 12: Vendor Prequalification Agent

**User Story:** As a prequalification reviewer, I want an agent that scores vendor evidence using the deterministic scorer and preserves evidence conflicts, so that prequalification outcomes are reproducible and never silently resolved.

#### Acceptance Criteria

1. THE Prequal Agent SHALL load vendor registry records for the relevant package.
2. THE Prequal Agent SHALL score vendor evidence using Spec 1's `score_vendor(VendorEvidenceInput)` without reimplementing the weighted scoring algorithm.
3. THE Prequal Agent SHALL preserve individual evidence citations for each scored vendor.
4. WHERE a vendor record contains conflicting or incomplete evidence, THE Prequal Agent SHALL surface that conflict rather than silently resolving it.
5. THE Prequal Agent SHALL produce a `VendorPrequalScorecard` and `PrequalificationReport` for the package.
6. THE Prequal Agent SHALL expose its capability as the MCP tool `vet_vendor_prequalification`.
7. THE Prequal Agent SHALL preserve the distinction between numeric score, PASS/FLAG/FAIL scoring outcome, and the five-state audit verdict.
8. THE Prequal Agent SHALL NOT invent vendor qualification data.

### Requirement 13: Validator Service

**User Story:** As an audit reviewer, I want every citation reaching a pipeline result to be verified against the actual underlying evidence, so that fabricated or nonexistent identifiers are never presented as valid findings.

#### Acceptance Criteria

1. THE Validator Service SHALL validate every citation and evidence-dependent claim before it reaches a pipeline result.
2. THE Validator Service SHALL verify `doc_id` against the package's actual document artifacts.
3. THE Validator Service SHALL verify `page_no` against the actual page boundaries of the referenced PDF.
4. THE Validator Service SHALL verify `ifc_guid` against the actual IFC models of the package.
5. THE Validator Service SHALL verify `cwicr_id` against the generated CWICR Database.
6. THE Validator Service SHALL verify `oem_sku` against the OEM Catalog.
7. IF a citation references a fabricated or nonexistent identifier, THEN THE Validator Service SHALL reject that citation as invalid.
8. THE Validator Service SHALL preserve the original claim associated with an invalid citation.
9. THE Validator Service SHALL record the validation outcome and reason for every check performed.
10. IF a finding's citation fails validation, THEN THE Validator Service SHALL downgrade that finding to `ALERT` rather than deleting it.
11. THE Validator Service SHALL return a typed `AuditValidationReport`.

### Requirement 14: H-CAIL Risk and Authority Gate

**User Story:** As a procurement authority, I want a deterministic governance gate that requires human sign-off before any award decision, so that no LLM or automated process can independently authorize a procurement award.

#### Acceptance Criteria

1. THE H-CAIL Gate SHALL produce exactly one of `RECOMMEND_AWARD`, `HOLD_FOR_CLARIFICATION`, or `ESCALATE_MANUAL_CHECK` using only validated pipeline evidence.
2. IF a critical compliance failure exists in the validated evidence, THEN THE H-CAIL Gate SHALL NOT produce `RECOMMEND_AWARD`.
3. IF unresolved pricing or vendor clarification cases exist in the validated evidence, THEN THE H-CAIL Gate SHALL produce `HOLD_FOR_CLARIFICATION` or a stricter decision.
4. IF conflicting, incomplete, or ambiguous high-stakes evidence exists, THEN THE H-CAIL Gate SHALL produce `ESCALATE_MANUAL_CHECK`.
5. WHEN the validated evidence contains any `MANUAL_CHECK` or `ALERT` verdict, THE H-CAIL Gate SHALL set `requires_human_approval` to true.
6. WHEN the H-CAIL Gate produces `RECOMMEND_AWARD`, THE H-CAIL Gate SHALL still require human authorization before the recommendation becomes a final award.
7. THE H-CAIL Gate SHALL NOT select a vendor as awarded solely because it has the lowest total cost.
8. THE H-CAIL Gate SHALL preserve the decision rationale and supporting provenance in the returned `HcailGateDecision`.
9. THE H-CAIL Gate SHALL record every decision in an append-only audit trail.
10. THE H-CAIL Gate SHALL NOT allow an LLM to make or override the gate decision.

### Requirement 15: Telemetry Support

**User Story:** As a cost auditor, I want accurate, honest telemetry for every specialist execution, so that air-gapped runs are never misrepresented as incurring a paid API cost.

#### Acceptance Criteria

1. THE Telemetry Support module SHALL aggregate Spec 1's `TelemetryRecord` contract for inference mode, models used, input tokens, output tokens, latency, USD cost, and air-gap enforcement status.
2. WHEN a specialist executes under strict air-gap enforcement, THE Telemetry Support module SHALL record a `cost_usd` of `0.00` for model API usage.
3. THE Telemetry Support module SHALL NOT represent local compute execution as a paid API cost.
4. WHERE cloud inference cost cannot be sourced from available usage or pricing information, THE Telemetry Support module SHALL report that cost as unknown rather than inventing a value.
5. THE Telemetry Support module SHALL NOT invent a token count.
6. THE Telemetry Support module SHALL NOT report air-gap enforcement as active without corresponding guard status evidence.
7. THE Telemetry Support module SHALL preserve per-specialist telemetry where the underlying data supports it.

### Requirement 16: Deterministic Pipeline Orchestration

**User Story:** As a system architect, I want the full procurement pipeline to execute in a fixed, Python-controlled order, so that no LLM can reorder, skip, or bypass a governance stage.

#### Acceptance Criteria

1. THE Pipeline Orchestrator SHALL execute the stages in the fixed order: Compliance, Bid Leveling & CNP, Schedule Risk & Equivalents, Vendor Pre-Qualification, Validator Service, H-CAIL Gate.
2. THE Pipeline Orchestrator SHALL NOT allow an LLM to select or reorder specialist execution.
3. THE Pipeline Orchestrator SHALL pass specialist outputs between stages using typed Spec 1 contracts.
4. THE Pipeline Orchestrator SHALL limit each stage's input to the curated context that stage requires, rather than an unrestricted document-history dump.
5. IF a downstream stage fails, THEN THE Pipeline Orchestrator SHALL preserve the partial findings already produced by earlier stages.
6. THE Pipeline Orchestrator SHALL distinguish an execution failure from a procurement failure in its reported stage status.
7. THE Pipeline Orchestrator SHALL maintain a deterministic status for every stage it executes.
8. THE Pipeline Orchestrator SHALL aggregate the four specialist reports, the validation report, and the gate decision into a `ProcurementPipelineResult`.
9. THE Pipeline Orchestrator SHALL attach audit provenance and telemetry records to the `ProcurementPipelineResult`.
10. IF a critical required input is missing, THEN THE Pipeline Orchestrator SHALL stop or escalate safely rather than fabricating a placeholder result.
11. THE Pipeline Orchestrator SHALL NOT invoke the H-CAIL Gate before the Validator Service has run.
12. THE Pipeline Orchestrator SHALL execute successfully for both Package A and Package B using the same generic package inputs.

### Requirement 17: FastMCP Server

**User Story:** As an MCP client integrator, I want a FastMCP server exposing exactly five strictly typed procurement tools, so that an orchestrator like Amber can discover and invoke procurement capability over a standard protocol.

#### Acceptance Criteria

1. THE MCP Server SHALL expose exactly five MCP tools: `audit_bim_and_submittal_compliance`, `level_bids_and_clarify`, `forecast_disruption_and_equivalents`, `vet_vendor_prequalification`, and `run_procurement_pipeline`.
2. THE MCP Server SHALL define typed inputs and typed outputs for every tool, serialized using Spec 1's Pydantic contracts.
3. THE MCP Server SHALL provide a clear tool description for every tool.
4. THE MCP Server SHALL require explicit package selection as a tool input.
5. IF a tool is invoked with an invalid package selection or missing input, THEN THE MCP Server SHALL return a clear, structured error message.
6. THE MCP Server SHALL NOT hardcode behavior that only functions for Package A.
7. THE MCP Server SHALL preserve provenance fields through tool response serialization.
8. THE MCP Server SHALL respect the configured air-gap mode when executing a tool.
9. THE MCP Server SHALL NOT expose an API secret in a tool response or error message.
10. THE MCP Server SHALL support both the `stdio` and `streamable-http` transports.
11. THE system SHALL expose a `aegis-mcp` CLI entry point that runs the MCP Server.

### Requirement 18: Amber MCP Client Demonstration

**User Story:** As a judge or integrator evaluating the system, I want a real MCP client that launches the server over stdio and exercises the full pipeline tool, so that end-to-end MCP interoperability is demonstrated rather than assumed.

#### Acceptance Criteria

1. THE Amber Client Demo SHALL launch the MCP Server as a child process communicating over stdio using the real MCP Python SDK.
2. THE Amber Client Demo SHALL establish and initialize an MCP client session.
3. THE Amber Client Demo SHALL call `list_tools()` and verify that all five expected tool names are present.
4. THE Amber Client Demo SHALL call `run_procurement_pipeline` and print a structured audit report including specialist results, compliance findings, bid leveling summary, schedule risk, prequalification, citation validation, H-CAIL decision, telemetry, and human approval status.
5. THE Amber Client Demo SHALL default to Package A and SHALL support a `--package package_b_chiller_ood` option to select Package B.
6. IF the MCP Server fails to start or the client session times out, THEN THE Amber Client Demo SHALL handle the failure and report a clear diagnostic.
7. THE Amber Client Demo SHALL shut down the child server process cleanly on completion or failure.
8. THE Amber Client Demo SHALL NOT bypass the MCP Server by importing pipeline code directly instead of using MCP calls.
9. THE Amber Client Demo SHALL support the Deterministic Test Backend.

### Requirement 19: Regression Protection and Quality Gates

**User Story:** As the project maintainer, I want Spec 1's frozen contracts, tests, and architectural firewall preserved untouched, so that Spec 2 never silently breaks the foundation Spec 3 will also depend on.

#### Acceptance Criteria

1. THE system SHALL NOT modify `contracts.py`, `config.py`, `ingestion/ifc_bridge.py`, `ingestion/docling_parser.py`, or any file under `solvers/`.
2. THE system SHALL NOT modify `tests/test_contracts.py`, `tests/test_airgap_guard.py`, `tests/test_ingestion.py`, or `tests/test_solvers.py`.
3. WHEN the full test suite is executed, THE system SHALL report all 225 Spec 1 tests passing alongside the new Spec 2 tests.
4. THE system SHALL NOT import an LLM SDK inside any module under `solvers/` or `ingestion/`.
5. WHEN `uv run ruff check .` and `uv run ruff format --check .` are executed, THE system SHALL report no violations.
6. WHEN the test suite is executed with `AEGIS_MODE=airgapped`, `AEGIS_AIRGAP_STRICT=1`, and `AEGIS_LLM_BACKEND=deterministic_test`, THE system SHALL complete without attempting external network access.
7. THE system SHALL NOT implement `benchmarks/eval_archer.py`, `api.py`, a React/Vite UI, a Control Tower dashboard, deployment scripts, or Docker Compose configuration as part of Spec 2.
