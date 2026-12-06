# Requirements Document

## Introduction

Spec 4 delivers the AEGIS-PROCURE MCP Enterprise Control Tower (`ui/`) and the final root `README.md`. The Control Tower is a React interface over the frozen Spec 3 FastAPI control plane. It presents the deterministic six-stage pipeline, the five-state verdicts, grounded evidence, bid leveling, schedule risk, vendor prequalification, the H-CAIL human review and authorization workflow, the hash-chained audit trail, ARCHER benchmark results, and data provenance. Specs 1 to 3 are frozen: this spec reads them and never changes them. The design records the Spec 3 readiness audit and the contract gaps the UI must disclose.

## Glossary

- **Control_Tower**: The React/TypeScript/Vite application in `ui/`.
- **Backend_API**: The frozen Spec 3 FastAPI service exposing `/api/*`.
- **Frozen_Paths**: `src/`, `data/`, `tests/`, `benchmarks/`, `scripts/`, `pyproject.toml`, `uv.lock`, `.gitignore`, `.env.example`, `run_airgapped.sh`, `Dockerfile`, `docker-compose.yml`, and `.kiro/specs/01-*`, `02-*`, `03-*`.
- **API_Client**: The typed module `ui/src/lib/api.ts` that calls the Backend_API.
- **SSE_Client**: The module `ui/src/lib/sse.ts` that parses the Server-Sent Events stream from `POST /api/pipeline/run/stream`.
- **Preview_Mode**: The state in which the Control_Tower shows isolated fixtures because `GET /api/health` is unreachable.
- **Preview_Fixtures**: The illustrative data in `ui/src/lib/mockFallback.ts`.
- **Run**: A persisted pipeline execution returned as `RunDetailOut`.
- **Verdict**: One of `PASS`, `FAIL`, `ALERT`, `MANUAL_CHECK`, `NA`.
- **H_CAIL_Gate**: The Human-in-the-loop governance gate; its machine output is a recommendation, never an award.
- **Review_Decision**: A human `APPROVE`, `REJECT`, or `REQUEST_CLARIFICATION` posted to `/api/runs/{run_id}/hcail-decision`.
- **Final_Authorization**: The human action posted to `/api/runs/{run_id}/authorize`.
- **Audit_Trail**: The ordered `AuditEventOut` list and `audit_chain_valid` flag from the Backend_API.
- **Pipeline_Stepper**: The component showing the six fixed stages.
- **Benchmark_View**: The component showing `GET /api/benchmarks` data.
- **Provenance_Drawer**: The component showing `GET /api/packages/{package_id}/provenance` data.
- **Verification_Gate**: The final set of build, regression, smoke, and immutability checks.
- **Implementation_Summary**: `.kiro/specs/04-control-tower-ui/IMPLEMENTATION_SUMMARY.md`.
- **README**: The root `README.md`.

## Requirements

### Requirement 1: Spec 3 Readiness Audit

**User Story:** As a project owner, I want the Spec 3 backend audited before any UI code is written, so that the UI is built against verified contracts and not guessed behavior.

#### Acceptance Criteria

1. WHEN implementation of this spec begins, THE Control_Tower build process SHALL first re-inspect the steering file, the three prior implementation summaries, `contracts.py`, `api.py`, `run_store.py`, `pipeline.py`, `hcail_gate.py`, and the `benchmarks/` integration.
2. THE Implementation_Summary SHALL classify every audit finding as Verified, Implemented but not runtime-verified, Non-blocking limitation, or Critical integration blocker.
3. THE Implementation_Summary SHALL report findings for authorizer-note hashing, the clarification audit event, unknown-path handling, and graceful shutdown with API preflight.
4. IF a critical integration blocker is found, THEN THE Control_Tower build process SHALL document the file, endpoint, contract mismatch, and required correction, and SHALL stop for user approval.
5. THE Control_Tower build process SHALL record the Git working-tree state before writing any file.

### Requirement 2: Backend Freeze and File Isolation

**User Story:** As a project owner, I want Specs 1 to 3 untouched, so that the verified backend guarantees are preserved.

#### Acceptance Criteria

1. THE Control_Tower build process SHALL write only under `ui/`, `.kiro/specs/04-control-tower-ui/`, and the root `README.md`.
2. THE Control_Tower build process SHALL NOT create, edit, delete, or reformat any Frozen_Paths file.
3. WHEN the Verification_Gate runs, THE Control_Tower build process SHALL run `git diff --stat` and `git status --short` over the Frozen_Paths and report zero changes introduced by this spec.
4. IF a Frozen_Paths file shows a change introduced by this spec, THEN THE Control_Tower build process SHALL revert only that change.
5. THE Control_Tower SHALL NOT implement procurement arithmetic, unit conversion, Monte Carlo, liquidated-damages, bid accounting, or compliance-proof logic.

### Requirement 3: Frontend Stack, Build, and Proxy

**User Story:** As a developer, I want a standard strict TypeScript build with a dev proxy, so that the UI runs against the local API without CORS setup.

#### Acceptance Criteria

1. THE Control_Tower SHALL use React 18 or later, TypeScript in strict mode, Vite, Tailwind CSS, `lucide-react`, and `recharts`.
2. THE Control_Tower SHALL configure the Vite dev server to proxy `/api` to `http://127.0.0.1:8000` with proxy timeouts that do not terminate a long-running stream.
3. THE Control_Tower SHALL NOT add a global state-management library, a unit-test framework, or an end-to-end test framework.
4. THE Control_Tower SHALL NOT load fonts, scripts, styles, or images from a network host.
5. WHEN `npx tsc --noEmit` runs in `ui/`, THE Control_Tower SHALL exit with code 0.
6. WHEN `npm run build` runs in `ui/`, THE Control_Tower SHALL exit with code 0.

### Requirement 4: Typed Contracts and API Client

**User Story:** As a developer, I want TypeScript types that mirror the frozen contracts, so that the UI cannot drift from the backend.

#### Acceptance Criteria

1. THE Control_Tower SHALL provide `ui/src/types/contracts.ts` mirroring the Verdict enum, the Spec 1 Pydantic models, the Spec 3 API response models, the SSE event payloads, the benchmark structures, and the Audit_Trail records with exact field names, nullability, and enum values.
2. THE Control_Tower SHALL NOT declare a type field that is absent from `contracts.py`, `api.py`, the Spec 3 implementation summary, or a captured Backend_API response.
3. THE API_Client SHALL expose one typed function for each of the eleven Backend_API routes listed in the design.
4. WHEN the Backend_API returns a non-2xx response with the standard error body, THE API_Client SHALL raise an error carrying the HTTP status, `error.code`, `error.message`, and `error.request_id`.
5. IF the Backend_API response is not the standard error shape, THEN THE API_Client SHALL raise an error with code `HTTP_<status>`.
6. IF a network failure occurs, THEN THE API_Client SHALL raise an error with status 0.
7. THE API_Client SHALL NOT import Preview_Fixtures.

### Requirement 5: Offline Preview Mode

**User Story:** As a presenter, I want a clearly labeled fixture preview when the backend is down, so that the interface remains demonstrable without risking misleading procurement data.

#### Acceptance Criteria

1. WHEN the Control_Tower loads, THE Control_Tower SHALL request `/api/health` before requesting any other data.
2. WHEN `/api/health` responds successfully, THE Control_Tower SHALL load data only from the Backend_API.
3. IF `/api/health` is unreachable, THEN THE Control_Tower SHALL enter Preview_Mode and display the banner `Backend offline — viewing fixture preview`.
4. WHILE the Control_Tower is in Preview_Mode, THE Control_Tower SHALL label every fixture panel as illustrative and SHALL use vendor identifiers that are visibly non-real.
5. WHILE the Control_Tower is in Preview_Mode, THE Control_Tower SHALL disable Run Audit, Review_Decision, and Final_Authorization actions.
6. THE Control_Tower SHALL import Preview_Fixtures from exactly one data-source module and from no API_Client module.
7. WHEN the user activates Reconnect and `/api/health` succeeds, THE Control_Tower SHALL discard all Preview_Fixtures data before displaying live data.
8. THE Control_Tower SHALL NOT display Preview_Fixtures data and Backend_API data in the same view at the same time.
9. WHEN the Control_Tower is in Preview_Mode, THE Control_Tower SHALL NOT reconnect automatically.

### Requirement 6: Error and Loading Resilience

**User Story:** As an operator, I want clear loading and error states, so that I can tell what failed and what to do.

#### Acceptance Criteria

1. THE Control_Tower SHALL render distinct loading, success, error, empty, and reconnecting states for every data view.
2. IF a Backend_API response is empty or a list is empty, THEN THE Control_Tower SHALL render an empty state without throwing.
3. IF `POST /api/pipeline/run/stream` returns 503 with code `LLM_BACKEND_UNAVAILABLE`, THEN THE Control_Tower SHALL explain that the live model backend is unavailable and SHALL offer a one-click switch of the backend selector to `deterministic_test`.
4. IF the Control_Tower receives 422 with code `CLOUD_NOT_CONFIGURED`, THEN THE Control_Tower SHALL explain that the cloud key is not configured and SHALL NOT retry.
5. THE Control_Tower SHALL NOT resend a pipeline run request automatically after any failure.
6. IF a view throws during rendering, THEN THE Control_Tower SHALL contain the failure to that view and keep the other views usable.
7. THE Control_Tower SHALL display `request_id` for server errors that include it.

### Requirement 7: Visual System and Branding

**User Story:** As a stakeholder, I want a serious enterprise look, so that the product reads as a decision-support tool.

#### Acceptance Criteria

1. THE Control_Tower SHALL default to the light theme and SHALL provide a one-click theme toggle that persists the choice locally.
2. THE Control_Tower SHALL apply the specified light and dark palette values for canvas, panel, border, ink, secondary, muted, and accent colors.
3. THE Control_Tower SHALL use Emerald `#059669` for PASS, Crimson `#DC2626` for FAIL, Amber `#D97706` for ALERT and MANUAL_CHECK, and Slate `#64748B` for NA, and SHALL NOT use these colors for decoration.
4. THE Control_Tower SHALL render financial, engineering, probability, latency, and confidence figures with tabular numerals.
5. THE Control_Tower SHALL render IFC GUIDs, CWICR identifiers, OEM SKUs, and audit hashes in a monospace face.
6. THE Control_Tower SHALL render an inline SVG emblem of 28 × 28 pixels with a chamfered shield, an isometric A, an amber `#F59E0B` keystone, the wordmark `AEGIS-PROCURE`, and a monospace `MCP` badge.
7. THE Control_Tower SHALL NOT use gradients, neon glow, emoji logos, or glassmorphism.

### Requirement 8: Control Bar and Telemetry

**User Story:** As an analyst, I want selectors and live telemetry in one bar, so that I can configure and read a run at a glance.

#### Acceptance Criteria

1. THE Control_Tower SHALL provide a package selector populated from `GET /api/packages`.
2. THE Control_Tower SHALL provide a mode selector with Air-Gapped Local, Cloud Frontier, and Hybrid Pareto, mapped to the API values `airgapped`, `cloud`, and `hybrid_pareto`.
3. THE Control_Tower SHALL provide a backend selector with Deterministic Harness and Live Local/Cloud, mapped to `deterministic_test` and `live`.
4. WHEN the user selects the Live backend, THE Control_Tower SHALL display a confirmation stating that a real model run will start if the backend can reach its model service.
5. THE Control_Tower SHALL display an air-gap indicator derived from `airgap_strict` in the health response and `airgap_enforced` in the Run.
6. THE Control_Tower SHALL provide a Run Audit button, a persisted-run history selector from `GET /api/runs`, a Data & Provenance button, and a theme toggle.
7. WHEN the user selects a run from history, THE Control_Tower SHALL load it through `GET /api/runs/{run_id}` and SHALL NOT start a new pipeline execution.
8. THE Control_Tower SHALL display telemetry for mode, air-gap status, models used, latency in milliseconds, cost with its `cost_status`, citation count, validator-measured hallucination count, and gate state, using only values supplied by the Backend_API.
9. IF a telemetry value is absent from the Backend_API response, THEN THE Control_Tower SHALL display "not reported" for that value.
10. THE Control_Tower SHALL NOT display a hallucination figure that is not read from a Backend_API response.

### Requirement 9: Six-Stage Pipeline Stepper and SSE Handling

**User Story:** As an operator, I want real-time progress through the fixed pipeline, so that I can see which stage is running and what it found.

#### Acceptance Criteria

1. THE Pipeline_Stepper SHALL display the six stages in the fixed order: BIM & Compliance, Bid Leveling & CNP, Schedule Risk & OEM, Vendor Prequalification, Citation Validator, H-CAIL Gate.
2. WHEN the SSE_Client receives `stage_started`, THE Pipeline_Stepper SHALL mark the stage Running.
3. WHEN the SSE_Client receives `stage_completed`, THE Pipeline_Stepper SHALL mark the stage Completed or Failed from `status`, and SHALL display `elapsed_ms` and `verdict_summary` when present.
4. THE Pipeline_Stepper SHALL allow the user to select a stage to navigate to the matching view.
5. WHEN the SSE_Client receives a frame that repeats an earlier SSE `id` or an earlier `(type, stage)` pair, THE SSE_Client SHALL ignore it.
6. IF the SSE_Client receives a frame that is not valid JSON, lacks `type`, or has an unknown `type`, THEN THE SSE_Client SHALL ignore it, count it, and continue.
7. WHEN the SSE_Client receives `pipeline_completed`, THE Control_Tower SHALL fetch `GET /api/runs/{run_id}` and display the persisted Run.
8. WHEN the SSE_Client receives `pipeline_error`, THE Control_Tower SHALL display the error `code` and `message` and SHALL mark the stage Failed when `stage` is present.
9. IF the stream closes before `pipeline_completed` or `pipeline_error`, THEN THE Control_Tower SHALL request the Run for the observed `run_id`, and SHALL report the run as recovered only if the Backend_API returns it.
10. IF the stream closes before completion and the Backend_API has no Run for the observed `run_id`, THEN THE Control_Tower SHALL report the run as interrupted and not completed.
11. WHERE the user chooses "Run without streaming", THE Control_Tower SHALL use `POST /api/pipeline/run` only after confirming that no Run exists for the observed `run_id`.
12. WHILE a run request is in flight, THE Control_Tower SHALL disable Run Audit.
13. WHILE no SSE frame has arrived for 60 seconds, THE Control_Tower SHALL display a waiting notice and a Cancel control without aborting the request.

### Requirement 10: Executive Decision Summary

**User Story:** As a procurement lead, I want four summary cards and an explicit governance notice, so that I read the outcome as a recommendation only.

#### Acceptance Criteria

1. THE Control_Tower SHALL display cards for recommended vendor, vendor cost relationship, maximum schedule LD exposure, and citations with validator status.
2. THE Control_Tower SHALL read the recommended vendor from `recommended_vendor_id` of the Run.
3. THE Control_Tower SHALL display the backend cost fields `base_quoted_total_usd`, `plug_cost_total_usd`, `revision_adjustment_total_usd`, and `true_landed_cost_usd` without computing a difference or total.
4. THE Control_Tower SHALL select the maximum `ld_exposure_usd` from `forecasts` for display and SHALL NOT recompute any exposure.
5. IF `recommended_action` is not `RECOMMEND_AWARD`, THEN THE Control_Tower SHALL display `ESCALATED — NO AWARD`.
6. THE Control_Tower SHALL always display `Machine Recommendation Only — MCP tools cannot award. Human approval and final authorization are required.` while showing a Run.
7. IF the Backend_API supplies no overall confidence value, THEN THE Control_Tower SHALL display "Not reported by backend" in the confidence slot.

### Requirement 11: BIM Diff and Clause Compliance

**User Story:** As a compliance engineer, I want per-clause verdicts with exact evidence, so that I can verify each finding.

#### Acceptance Criteria

1. THE Control_Tower SHALL display a vendor-by-clause matrix from `compliance_report.results`, grouping by the portion of `requirement_id` before the last `::`.
2. THE Control_Tower SHALL display each Verdict with a five-state badge using the specified semantic colors.
3. THE Control_Tower SHALL display `rationale` verbatim as the proof summary for each result.
4. THE Control_Tower SHALL display Rev A and Rev B `ifc_bim` citations grouped by `ifc_guid` with the exact GUID, property name, and quote.
5. IF the Backend_API exposes no structured BIM diff, THEN THE Control_Tower SHALL state that quantity and property-set deltas are not provided by the API and SHALL NOT synthesize a delta.
6. THE Control_Tower SHALL display the precedence `RFI > Addendum > BIM Rev B > Base Spec` as a labeled architecture rule and not as run data.
7. WHEN the user selects a citation, THE CitationPopover SHALL display each populated field among `doc_id`, `page_no`, `row_idx`, `bbox`, `ifc_guid`, `cwicr_id`, `oem_sku`, `section`, and `quote`.
8. THE CitationPopover SHALL NOT display a value for a field that is null or absent.

### Requirement 12: Bid Leveling and CNP Clarification

**User Story:** As a cost engineer, I want an apples-to-apples bid view with the clarification history, so that I can see what the backend added and why.

#### Acceptance Criteria

1. THE Control_Tower SHALL display, for each vendor, the quote lines with `price_status` chips for `PRICED`, `INCLUDED_ZERO`, `BLANK_MISSING`, `FOOTNOTE_EXCLUDED`, and `AMBIGUOUS_TBD`.
2. THE Control_Tower SHALL display plug adjustments with `plug_amount_usd`, `reason`, and exact `cwicr_id`.
3. THE Control_Tower SHALL display `base_quoted_total_usd`, `plug_cost_total_usd`, `revision_adjustment_total_usd`, and `true_landed_cost_usd` as supplied.
4. THE Control_Tower SHALL separate original vendor quote values from backend-calculated adjustments in distinct, labeled regions.
5. WHEN the user opens the CNP drawer for a vendor line, THE Control_Tower SHALL display the messages of `clarification_traces` in `round_no` order with each `message_type` and the `termination_reason`.
6. IF a vendor has no clarification traces, THEN THE Control_Tower SHALL display an empty state for that vendor.

### Requirement 13: Schedule Risk and OEM Equivalents

**User Story:** As a project scheduler, I want delivery percentiles, LD exposure, and grounded substitutes, so that I can judge delay risk and alternatives.

#### Acceptance Criteria

1. THE Control_Tower SHALL chart `p50_weeks`, `p80_weeks`, and `p95_weeks` for each forecast using Recharts.
2. THE Control_Tower SHALL mark forecast nodes whose `is_critical_path` is true in `nodes`.
3. THE Control_Tower SHALL display `ld_exposure_usd` and `risk_drivers` for each forecast, labeled as Liquidated Damages exposure and kept separate from cost totals.
4. THE Control_Tower SHALL display for each equivalent the `candidate_oem_sku`, `candidate_description`, `match_confidence`, and the citation documentation URL when `citation.section` holds one.
5. IF `candidate_description` begins with `MANUAL_CHECK:`, THEN THE Control_Tower SHALL display a `MANUAL_CHECK` badge and SHALL NOT label the equivalent approved.
6. THE Control_Tower SHALL display the `citation.quote` of an equivalent verbatim as its specification evidence.

### Requirement 14: Prequalification, H-CAIL Console, and Audit Timeline

**User Story:** As a reviewing engineer, I want the governance workflow to enforce separate review and authorization steps, so that no award happens without human authority.

#### Acceptance Criteria

1. THE Control_Tower SHALL display each prequalification scorecard with `emr`, `osha_evidence_present`, `license_valid`, `bonding_capacity_usd`, `historical_schedule_variance_days`, `verdict`, and `risk_triggers`.
2. THE Control_Tower SHALL display the machine recommendation and every triggered escalation from `summary.gate` and `gate_decision`, including `package_findings`, per-vendor `reasons`, and `triggering_verdicts`.
3. WHEN the user submits a Review_Decision, THE Control_Tower SHALL call `POST /api/runs/{run_id}/hcail-decision` with `decision`, `reviewer`, and `notes`.
4. THE Control_Tower SHALL require `reviewer` of 1 to 128 characters and `notes` of 1 to 2000 characters after trimming before enabling submission.
5. THE Control_Tower SHALL label `reviewer` and `authorizer` values as caller-asserted and not authenticated.
6. WHEN a Review_Decision or Final_Authorization request completes or fails with a 409, THE Control_Tower SHALL refetch `GET /api/runs/{run_id}` and render gate state from that response.
7. WHILE a Review_Decision or Final_Authorization request is in flight, THE Control_Tower SHALL disable the submit controls.
8. THE Control_Tower SHALL reveal the Final_Authorization step only WHEN the refetched Run has `gate_status` `APPROVED`, `authorization_state` `HUMAN_APPROVED`, `machine_recommendation.decision` `RECOMMEND_AWARD`, and a non-null `recommended_vendor_id`.
9. IF a Run has `gate_status` `REJECTED` or `CLARIFICATION_REQUESTED`, THEN THE Control_Tower SHALL NOT offer Final_Authorization.
10. WHEN the user submits Final_Authorization, THE Control_Tower SHALL call `POST /api/runs/{run_id}/authorize` with `authorizer` and `notes`.
11. THE Control_Tower SHALL NOT infer a gate state from the success of a request without refetching the Run.
12. THE Control_Tower SHALL display success and failure feedback for every governance request.
13. THE AuditTimeline SHALL display events from `GET /api/runs/{run_id}/audit-trail` with `seq`, `actor_type`, `actor_id`, `action`, `timestamp`, `notes`, a truncated `entry_hash`, and a truncated `prev_hash`.
14. WHEN `audit_chain_valid` is true in the response, THE AuditTimeline SHALL display `Chain Verified`.
15. IF `audit_chain_valid` is false, THEN THE AuditTimeline SHALL display `Chain Invalid` and SHALL NOT display `Chain Verified`.
16. THE AuditTimeline SHALL label authorizer notes as stored outside the hash chain.

### Requirement 15: ARCHER Benchmark and Pareto View

**User Story:** As a judge, I want the real benchmark results with honest labeling, so that I can interpret cost and accuracy correctly.

#### Acceptance Criteria

1. THE Benchmark_View SHALL render values only from `GET /api/benchmarks` and SHALL NOT embed any benchmark number.
2. THE Benchmark_View SHALL render a grouped bar chart of `union_accuracy` by package and aggregate for each executed profile.
3. THE Benchmark_View SHALL render a scatter plot of `avg_cost_usd` against `union_accuracy` marking profiles listed in `pareto_frontier.aggregate.optimal`.
4. THE Benchmark_View SHALL render a table with `union_accuracy`, `avg_cost_usd`, `avg_latency_ms`, `hallucination_rate`, Pareto status, and execution backend for each profile.
5. THE Benchmark_View SHALL display a disclosure banner naming Deterministic Harness Verification, Live Local Model Execution, or Live Cloud Model Execution according to `execution_backend` and the executed profiles.
6. WHERE a profile has `cost_basis` or `latency_basis` equal to `modeled`, THE Benchmark_View SHALL label that figure as modeled and not measured.
7. IF a profile has `status` `skipped` or `aggregate` null, THEN THE Benchmark_View SHALL list the profile with its `skipped_reason` and exclude it from the charts.
8. IF `available` is false, THEN THE Benchmark_View SHALL render an empty state showing `note` when present.
9. IF a profile's `hallucination.rate_basis` starts with `not_applicable`, THEN THE Benchmark_View SHALL label that hallucination rate as not measured.
10. THE Benchmark_View SHALL display the `benchmark_notice` text beside the charts.

### Requirement 16: Data Provenance Drawer

**User Story:** As an auditor, I want the origin and limits of the data stated plainly, so that synthetic and derived values are never mistaken for verified evidence.

#### Acceptance Criteria

1. WHEN the user opens the Provenance_Drawer, THE Control_Tower SHALL request `GET /api/packages/{package_id}/provenance` for the selected package.
2. THE Provenance_Drawer SHALL list the artifacts with `path`, `kind`, `role`, `size_bytes`, and a truncated `sha256`.
3. THE Provenance_Drawer SHALL display the CWICR notice that `AEGIS-CWICR-*` identifiers are derived planning rates and not official codes or quotations.
4. THE Provenance_Drawer SHALL display the vendor registry as synthetic with its disclosure text.
5. THE Provenance_Drawer SHALL display the OEM catalog `family_count` and `families_with_unverified_attributes` and state that unverified attributes resolve to `MANUAL_CHECK`.
6. THE Provenance_Drawer SHALL group content under public-source evidence, derived estimates, synthetic demonstration records, and unverified information.
7. IF the provenance request fails, THEN THE Provenance_Drawer SHALL show the error and SHALL NOT show placeholder content.

### Requirement 17: Root README

**User Story:** As a judge, I want an accurate, concise README, so that I can run and evaluate the project.

#### Acceptance Criteria

1. THE README SHALL describe AEGIS-PROCURE MCP, its five typed FastMCP tools over `stdio` and `streamable-http`, its integration with Kaya AI's Amber, and the difference between machine recommendation and human authorization.
2. THE README SHALL include a Mermaid architecture diagram covering Amber, the FastMCP server, the deterministic pipeline, the four specialists, ingestion, Z3/Python solvers, the Validator Service, the H-CAIL Gate, local Ollama models, optional cloud inference, and the Control_Tower.
3. THE README SHALL describe Reliability-LLM, ARCHER, AORCHESTRA, MAS-DecStream / LLM-MR-CNP, and H-CAIL as architectural foundations and SHALL NOT claim formal affiliation or experimental validation beyond actual results.
4. THE README SHALL document the commands `./run_airgapped.sh`, `cd ui && npm install && npm run dev`, `uv run python amber_client_demo.py`, and `uv run python scripts/verify_live_ollama.py`.
5. THE README SHALL document Package A and Package B execution and a custom-package workflow only to the extent the implementation supports it.
6. THE README SHALL publish backend test counts, build status, benchmark results, citation counts, hallucination metrics, and cost only from commands run and files read during the Verification_Gate.
7. THE README SHALL label deterministic benchmark results as deterministic harness verification and SHALL disclose that cost and latency are modeled where `cost_basis` or `latency_basis` is `modeled`.
8. THE README SHALL NOT claim that live Ollama, Gemini, or Docker verification passed unless that verification ran successfully during this spec.
9. THE README SHALL disclose derived CWICR planning rates, synthetic vendor records, grounded versus unverified OEM information, deterministic versus live inference, and air-gap mode limits.

### Requirement 18: Verification Gate and Implementation Summary

**User Story:** As a project owner, I want measured evidence of completion, so that I can trust what is reported.

#### Acceptance Criteria

1. THE Verification_Gate SHALL run `npm install`, `npx tsc --noEmit`, and `npm run build` in `ui/` and report each exit code.
2. THE Verification_Gate SHALL run `uv run pytest tests/ -q` and report the actual passed, failed, and skipped counts.
3. THE Verification_Gate SHALL start the Backend_API on a test port with the deterministic backend and strict air-gap, and verify health, packages, benchmarks, provenance, an SSE pipeline run for Package A and Package B, run retrieval, run history, and audit-trail retrieval.
4. THE Verification_Gate SHALL exercise the H-CAIL review and authorization flow on a deterministic run in a temporary run store, and SHALL NOT write to the project's `data/aegis_runs.sqlite`.
5. THE Verification_Gate SHALL verify the `/api` proxy of the Vite dev server against the running Backend_API.
6. THE Verification_Gate SHALL NOT send a request with `llm_backend` set to `live`.
7. WHEN the Verification_Gate finishes, THE Control_Tower build process SHALL stop every test server it started and confirm that no test process remains.
8. IF a check depends on unavailable Ollama, Gemini credentials, or Docker, THEN THE Implementation_Summary SHALL report that check as unverified.
9. THE Implementation_Summary SHALL contain the audit findings, files created and modified, frontend architecture, integrated endpoints, preview behavior, H-CAIL workflow, audit-chain display, benchmark and provenance disclosure, exact verification results, remaining limitations, and confirmation that no Frozen_Paths file changed.
10. IF any required verification fails, THEN THE Implementation_Summary SHALL report it and the related task SHALL remain incomplete.
