# Implementation Plan

## Overview

Implements Spec 2 (`02-datasets-specialists-mcp`) in five dependency-ordered waves: grounded datasets, LLM adapter and four specialists, enterprise services and the deterministic pipeline, the FastMCP server and Amber client, and final regression verification. Every task reuses Spec 1's frozen contracts, config, ingestion, and solvers without modification.

## Tasks

- [x] 1. Scaffold Spec 2 package structure and env config
  - Add `AEGIS_LLM_BACKEND` to `.env.example` (default `deterministic_test`) without editing `AegisSettings`
  - Confirm `src/aegis_procure/specialists/__init__.py` and `src/aegis_procure/services/__init__.py` exist (already present from Spec 1)
  - _Requirements: 7.2, 19.1_

- [x] 2. CWICR database generator
  - [x] 2.1 Implement `generate_cwicr_db` in `data/generate_datasets.py` writing `schema_meta` and `cwicr_rates` tables with all Division 26 and Division 23 planted categories, derived `AEGIS-CWICR-*` ids, and provenance fields
    - _Requirements: 2.1, 2.2, 2.3, 2.4, 2.5, 2.6, 2.7, 2.9_
  - [x] 2.2 Verify lookups resolve via `SqliteCwicrRepository.lookup` from `solvers/bid_accounting.py` without modification
    - _Requirements: 2.8, 2.9, 2.10_

- [x] 3. OEM equivalents catalog generator
  - [x] 3.1 Implement `generate_oem_catalog` writing all 8 required families with verified/unverified attribute splits, compatibility criteria, match_type, and public references
    - _Requirements: 3.1, 3.2, 3.3, 3.4, 3.5, 3.9_
  - [x] 3.2 Add validation that no numeric rating appears without being listed in `verified_attributes` or explicitly omitted
    - _Requirements: 3.6, 3.7, 3.8_

- [x] 4. Vendor prequalification registry generator
  - Implement `generate_vendor_registry` writing one record per Package A/B vendor, the synthetic disclosure banner, and the Nexus conflicting-evidence scenario
  - _Requirements: 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 4.7_

- [x] 5. Package A dataset generation
  - [x] 5.1 Generate `hyperion_revA.ifc` / `hyperion_revB.ifc` with deterministic GUIDs, correct assembly counts, SCCR, busbar material, and Electrical Room 2B containment
    - _Requirements: 5.1, 5.2, 5.3, 5.4, 5.5, 1.9_
  - [x] 5.2 Generate `Spec_Div26_262413.pdf` and `RFI_104_Addendum.pdf` with ReportLab tables/text and stable citations
    - _Requirements: 5.6, 5.7, 1.10_
  - [x] 5.3 Generate `schedule_cpm.json` with milestone, LD rate, OFCI dependencies, and risk drivers
    - _Requirements: 5.8_
  - [x] 5.4 Generate the four vendor quote PDFs (Apex, VoltCore, Meridian, Nexus) with their planted pricing/scope/compliance traps
    - _Requirements: 5.9, 5.10, 5.11, 5.12, 5.13_
  - [x] 5.5 Generate Package A `y_gold.json` independently from the scenario constants
    - _Requirements: 5.14, 5.15_

- [x] 6. Package B dataset generation
  - [x] 6.1 Generate `titan_revA.ifc` / `titan_revB.ifc` including the planted missing-capacity `IfcChiller`
    - _Requirements: 6.1, 6.2, 1.9_
  - [x] 6.2 Generate `Spec_Div23_236416.pdf`, `RFI_209_Addendum.pdf`, and `schedule_cpm.json` for Package B
    - _Requirements: 6.7, 6.8_
  - [x] 6.3 Generate the three Package B vendor quote PDFs with hidden exclusions (glycol fill, factory performance test, vibration isolators, rigging)
    - _Requirements: 6.9_
  - [x] 6.4 Generate Package B `y_gold.json`
    - _Requirements: 6.10_

- [x] 7. Dataset generator reproducibility, idempotency, and offline validation
  - Implement `validate_outputs` (IFC reopen check, PDF text/table extraction check, SQLite/JSON schema checks) and idempotent rerun behavior across all generators from tasks 2-6
  - _Requirements: 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.7, 1.8, 1.11, 1.12_

- [x] 8. Dataset generation tests
  - Write `tests/test_datasets.py` covering generator rerun idempotency, IFC reopen, PDF extractable content, SQLite/JSON schema validation, and `y_gold.json` validity for both packages
  - _Requirements: 1.1, 1.3, 1.8, 1.9, 1.10, 2.8, 5.1, 5.14, 6.1, 6.10_

- [x] 9. LLM Adapter
  - [x] 9.1 Implement `InferenceBackend`, `get_configured_backend`, and `LlmCallResult` in `specialists/llm_adapter.py`
    - _Requirements: 7.2, 7.4, 7.13_
  - [x] 9.2 Implement `_call_ollama` (sequential load/unload via `ModelRouter.load`, localhost-only, `enforce_airgap_guard`) and `_call_gemini` (strict-mode hard-block, API key from env)
    - _Requirements: 7.1, 7.5, 7.6, 7.7, 7.8, 7.9_
  - [x] 9.3 Implement `call_structured` with bounded two-pass repair and deterministic-fixture dispatch
    - _Requirements: 7.3, 7.10, 7.11, 7.12_
  - [x] 9.4 Write adapter unit tests (deterministic backend never calls network; repair bound enforced; strict air-gap blocks Gemini)
    - _Requirements: 7.2, 7.6, 7.9, 7.10, 7.11_

- [x] 10. Checkpoint: datasets and LLM adapter complete
  - Run `uv run pytest tests/test_datasets.py tests/ -k "llm_adapter" -q` and confirm green before starting specialists
  - _Requirements: 19.3_

- [x] 11. Compliance Agent
  - [x] 11.1 Implement PDF/IFC ingestion wiring, `ContextTuple` construction, and candidate `SpecRequirement`/`SubmittalClaim` extraction (LLM-eligible draft step + deterministic fixture)
    - _Requirements: 8.1, 8.2, 8.3, 9.1_
  - [x] 11.2 Wire `resolve_precedence` and `evaluate_clause` calls and assemble `ComplianceReport`
    - _Requirements: 9.2, 9.3, 9.5, 9.7_
  - [x] 11.3 Wire `diff_revisions` output into relevant clause rationale/citations
    - _Requirements: 9.4_
  - [x] 11.4 Write `tests/test_compliance_agent.py` covering Apex/VoltCore SCCR and busbar verdicts and the Package B missing-capacity ALERT with preserved GUID
    - _Requirements: 6.3, 6.4, 9.6, 9.8_

- [x] 12. Bid Leveling and CNP Agent
  - [x] 12.1 Implement quote PDF parsing, `classify_price_status` wiring, and CWICR plug-cost lookup
    - _Requirements: 10.1, 10.2, 10.3_
  - [x] 12.2 Implement revision-quantity reconciliation and true landed cost computation
    - _Requirements: 10.4, 10.5_
  - [x] 12.3 Implement the bounded two-round CNP clarification loop with immutable trace and deterministic-fixture vendor responses
    - _Requirements: 10.7, 10.8, 10.9, 10.10, 10.11_
  - [x] 12.4 Write `tests/test_bid_leveling_agent.py` covering VoltCore's INCLUDED_ZERO/BLANK_MISSING/footnote classifications and Nexus's TBD → MANUAL_CHECK path
    - _Requirements: 10.6, 10.9, 10.10_

- [x] 13. Schedule Risk and OEM Equivalents Agent
  - [x] 13.1 Implement CPM graph loading and `schedule_mc.simulate` wiring
    - _Requirements: 11.1, 11.2, 11.3, 11.4_
  - [x] 13.2 Implement OEM equivalents lookup against the catalog with exact/acceptable/MANUAL_CHECK classification
    - _Requirements: 11.5, 11.6, 11.7, 11.9_
  - [x] 13.3 Write `tests/test_risk_equivalents_agent.py` covering Meridian's P80 LD exposure exceeding $2,000,000 and a grounded equivalent match with citation
    - _Requirements: 11.2, 11.6, 11.8_

- [x] 14. Vendor Prequalification Agent
  - [x] 14.1 Implement registry loading, `VendorEvidenceInput` mapping, and `score_vendor` wiring
    - _Requirements: 12.1, 12.2, 12.3_
  - [x] 14.2 Implement conflicting-evidence surfacing for the Nexus scenario
    - _Requirements: 12.4, 12.7, 12.8_
  - [x] 14.3 Write `tests/test_prequal_agent.py` covering Apex's clean PASS and Nexus's unresolved conflict
    - _Requirements: 12.5, 12.6_

- [x] 15. Checkpoint: four specialists complete
  - Run `uv run pytest tests/test_compliance_agent.py tests/test_bid_leveling_agent.py tests/test_risk_equivalents_agent.py tests/test_prequal_agent.py -q` and confirm green before starting services/pipeline
  - _Requirements: 19.3_

- [x] 16. Validator Service
  - [x] 16.1 Implement `build_evidence_index` over a package's documents, IFC files, CWICR database, and OEM catalog
    - _Requirements: 13.2, 13.3, 13.4, 13.5, 13.6_
  - [x] 16.2 Implement `validate_pipeline_evidence` checking every citation across all four reports and `apply_validation_downgrades`
    - _Requirements: 13.1, 13.7, 13.8, 13.9, 13.10, 13.11_
  - [x] 16.3 Write `tests/test_validator_service.py` with the five mandatory negative tests (fake oem_sku, fake ifc_guid, fake cwicr_id, invalid page number, unknown doc_id)
    - _Requirements: 13.2, 13.3, 13.4, 13.5, 13.6, 13.7, 13.10_

- [x] 17. H-CAIL Gate
  - [x] 17.1 Implement `evaluate_gate` with the four-branch deterministic decision rule and append-only audit trail
    - _Requirements: 14.1, 14.2, 14.3, 14.4, 14.5, 14.6, 14.7, 14.8, 14.9, 14.10_
  - [x] 17.2 Write `tests/test_hcail_gate.py` table-driven over all four branches asserting `requires_human_approval` is always true
    - _Requirements: 14.2, 14.3, 14.4, 14.5, 14.6, 14.7_

- [x] 18. Telemetry Support
  - [x] 18.1 Implement `airgapped_record`, `cloud_record`, and `aggregate`
    - _Requirements: 15.1, 15.2, 15.3, 15.4, 15.5, 15.6, 15.7_
  - [x] 18.2 Write `tests/test_telemetry_support.py` asserting zero-cost air-gapped records and no fabricated token counts
    - _Requirements: 15.2, 15.3, 15.5_

- [x] 19. Pipeline Orchestrator
  - [x] 19.1 Implement `PackageInputs`, `PipelineInputError`, `StageExecutionStatus`, and `run_procurement_pipeline` enforcing the fixed six-stage order
    - _Requirements: 16.1, 16.2, 16.3, 16.4, 16.10, 16.11_
  - [x] 19.2 Implement partial-failure handling and stage status distinguishing execution failure from procurement failure
    - _Requirements: 16.5, 16.6, 16.7_
  - [x] 19.3 Assemble the final `ProcurementPipelineResult` with provenance and telemetry
    - _Requirements: 16.8, 16.9_
  - [x] 19.4 Write `tests/test_pipeline.py` running both packages end-to-end and asserting stage order and Validator-before-Gate ordering
    - _Requirements: 16.1, 16.11, 16.12_

- [x] 20. Checkpoint: services and pipeline complete
  - Run `uv run pytest tests/test_validator_service.py tests/test_hcail_gate.py tests/test_telemetry_support.py tests/test_pipeline.py -q` and confirm green before starting the MCP layer
  - _Requirements: 19.3_

- [x] 21. FastMCP server
  - [x] 21.1 Implement `src/aegis_procure/server.py` with the five typed tools and generic `_resolve_package` helper
    - _Requirements: 17.1, 17.2, 17.3, 17.4, 17.6, 17.7_
  - [x] 21.2 Implement structured tool error handling and air-gap/secret-safety checks
    - _Requirements: 17.5, 17.8, 17.9_
  - [x] 21.3 Add `stdio` and `streamable-http` transport support and `main()` entry point
    - _Requirements: 17.10_
  - [x] 21.4 Add `[project.scripts] aegis-mcp = "aegis_procure.server:main"` to `pyproject.toml`
    - _Requirements: 17.11_
  - [x] 21.5 Write `tests/test_mcp_contracts.py` covering tool discovery, schema shape, Package A/B execution, and invalid-package error handling
    - _Requirements: 17.1, 17.2, 17.3, 17.5, 17.6, 17.7_

- [x] 22. Amber client demonstration
  - [x] 22.1 Implement `amber_client_demo.py` with real stdio launch, session init, `list_tools` verification, and `run_procurement_pipeline` call with `--package` support
    - _Requirements: 18.1, 18.2, 18.3, 18.4, 18.5, 18.8, 18.9_
  - [x] 22.2 Implement startup-failure/timeout handling and clean child-process shutdown
    - _Requirements: 18.6, 18.7_
  - [x] 22.3 Add an MCP contract test that exercises the real client against the real server over stdio for both packages
    - _Requirements: 18.1, 18.2, 18.3, 18.4_

- [x] 23. Full regression and quality gate verification
  - Run `uv run pytest tests/ -q`, `uv run ruff check .`, `uv run ruff format --check .`, and the strict air-gap test invocation; confirm all 225 Spec 1 tests plus new Spec 2 tests pass and no Spec 1 file was modified
  - _Requirements: 19.1, 19.2, 19.3, 19.4, 19.5, 19.6, 19.7_

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1"] },
    { "id": 1, "tasks": ["2.1", "3.1", "4"] },
    { "id": 2, "tasks": ["2.2", "3.2"] },
    { "id": 3, "tasks": ["5.1", "5.2", "5.3", "6.1", "6.2"] },
    { "id": 4, "tasks": ["5.4", "6.3"] },
    { "id": 5, "tasks": ["5.5", "6.4"] },
    { "id": 6, "tasks": ["7"] },
    { "id": 7, "tasks": ["8", "9.1"] },
    { "id": 8, "tasks": ["9.2"] },
    { "id": 9, "tasks": ["9.3"] },
    { "id": 10, "tasks": ["9.4"] },
    { "id": 11, "tasks": ["10"] },
    { "id": 12, "tasks": ["11.1", "12.1", "13.1", "14.1"] },
    { "id": 13, "tasks": ["11.2", "12.2", "13.2", "14.2"] },
    { "id": 14, "tasks": ["11.3", "12.3"] },
    { "id": 15, "tasks": ["11.4", "12.4", "13.3", "14.3"] },
    { "id": 16, "tasks": ["15"] },
    { "id": 17, "tasks": ["16.1", "17.1", "18.1"] },
    { "id": 18, "tasks": ["16.2", "17.2", "18.2"] },
    { "id": 19, "tasks": ["16.3"] },
    { "id": 20, "tasks": ["19.1"] },
    { "id": 21, "tasks": ["19.2"] },
    { "id": 22, "tasks": ["19.3"] },
    { "id": 23, "tasks": ["19.4"] },
    { "id": 24, "tasks": ["20"] },
    { "id": 25, "tasks": ["21.1"] },
    { "id": 26, "tasks": ["21.2"] },
    { "id": 27, "tasks": ["21.3", "21.4"] },
    { "id": 28, "tasks": ["21.5"] },
    { "id": 29, "tasks": ["22.1"] },
    { "id": 30, "tasks": ["22.2"] },
    { "id": 31, "tasks": ["22.3"] },
    { "id": 32, "tasks": ["23"] }
  ]
}
```

## Notes

- No optional (`- [ ]*`) tasks are included, per scope instructions for this spec.
- Checkpoints (tasks 10, 15, 20) gate progression at the dataset/adapter, specialist, and service/pipeline integration boundaries before the MCP layer begins.
- Spec 1's `tests/test_contracts.py`, `tests/test_airgap_guard.py`, `tests/test_ingestion.py`, and `tests/test_solvers.py` are never edited by any task above.
