# Requirements Document

## Introduction

Spec 3 of AEGIS-PROCURE MCP adds the ARCHER benchmark harness, a persistent SQLite run store, a FastAPI control plane with Server-Sent Events and human H-CAIL decisions, the existing FastMCP server mounted over Streamable HTTP, one-command air-gapped deployment artifacts, a live Ollama diagnostic, and the automated verification suite. It builds on the completed Spec 1 (frozen contracts and solvers) and Spec 2 (datasets, specialists, pipeline, MCP server, H-CAIL helpers) and does not rebuild their functionality. The React Control Tower UI belongs to Spec 4 and is out of scope.

These requirements follow the design in `design.md`, which was written first and verified against the repository: 658 collected tests, the real `y_gold.json` key structures, the real `run_procurement_pipeline` signature, the real H-CAIL helpers, and the installed FastMCP, MCP and FastAPI versions.

## Glossary

- **Benchmark_Harness**: The `benchmarks/eval_archer.py` program and its supporting modules in `benchmarks/`.
- **Scoring_Engine**: The Union Accuracy computation in `benchmarks/scoring.py`.
- **Pareto_Calculator**: The Pareto frontier computation in `benchmarks/pareto.py`.
- **Run_Store**: The SQLite-backed run and audit store in `src/aegis_procure/run_store.py`.
- **Control_Plane_API**: The FastAPI application in `src/aegis_procure/api.py`.
- **MCP_Mount**: The part of the Control_Plane_API that serves the existing FastMCP application at `/mcp` over Streamable HTTP.
- **Startup_Script**: The `run_airgapped.sh` shell script.
- **Container_Artifacts**: The `Dockerfile` and `docker-compose.yml` files.
- **Live_Diagnostic**: The `scripts/verify_live_ollama.py` command-line program.
- **Pipeline**: The existing six-stage `run_procurement_pipeline` function from Spec 2: Compliance, Bid Leveling and CNP, Schedule Risk and Equivalents, Vendor Pre-Qualification, Validator Service, H-CAIL Gate.
- **Package**: A data directory that contains a `schedule_cpm.json` file, discovered dynamically from `AEGIS_DATA_DIR`.
- **Gold_Oracle**: A package's `y_gold.json` file. Only the Benchmark_Harness reads its contents.
- **Union_Accuracy**: The ratio of correctly matched elements to the size of the union of predicted and gold elements, written A_U.
- **Element**: One scored item identified by a key taken from the dataset contracts.
- **Dimension**: One of `compliance`, `bid`, `schedule`, `prequal`, `governance`.
- **Profile**: One of `naive_single_prompt`, `aegis_airgapped_local`, `aegis_cloud_frontier`, `aegis_hybrid_pareto`.
- **Execution_Backend**: Either `deterministic_test` (no model call) or `live` (real Ollama or Gemini calls).
- **Contractual_LD_Key**: The forecast key `{vendor_id}::{ld_milestone_node_id}`.
- **Machine_Recommendation**: The H-CAIL gate decision emitted by the Pipeline. It is not an award.
- **Human_Decision**: A review recorded through the Control_Plane_API as `APPROVE`, `REJECT` or `REQUEST_CLARIFICATION`.
- **Gate_Status**: One of `PENDING_HUMAN_REVIEW`, `APPROVED`, `REJECTED`, `CLARIFICATION_REQUESTED`.
- **Audit_Chain**: The per-run, append-only, hash-chained sequence of audit events whose hashing rules are implemented by Spec 2 `hcail_gate.py`.
- **Frozen_Paths**: `src/aegis_procure/contracts.py`, `src/aegis_procure/config.py`, `src/aegis_procure/ingestion/`, and `src/aegis_procure/solvers/`.
- **Strict_Mode**: The configuration `AEGIS_MODE=airgapped` with `AEGIS_AIRGAP_STRICT=1`.
- **Loopback_Host**: `127.0.0.1`, `localhost` or `::1`.
- **Handoff_Document**: `.kiro/specs/03-archer-benchmark-and-api/IMPLEMENTATION_SUMMARY.md`.

## Requirements

### Requirement 1: Compatibility with Specs 1 and 2

**User Story:** As a maintainer, I want Spec 3 to build on the existing contracts and pipeline without breaking them, so that the whole system keeps working.

#### Acceptance Criteria

1. THE Spec 3 implementation SHALL leave every file in the Frozen_Paths unmodified.
2. THE Spec 3 implementation SHALL reuse the existing Spec 1 contracts and the Spec 2 `run_procurement_pipeline`, specialist interfaces, H-CAIL helpers and Validator Service instead of duplicating their logic.
3. THE Spec 3 implementation SHALL keep every existing Spec 1 and Spec 2 test passing, starting from the 658 tests that pytest collects before Spec 3 work begins.
4. THE Spec 3 implementation SHALL limit changes to existing Spec 2 files to additive, backward-compatible changes that are documented with their justification in the Handoff_Document.
5. WHEN `run_procurement_pipeline` is called without the new optional `stage_completed_observer` argument, THE Pipeline SHALL behave exactly as before the change.
6. WHEN `stage_completed_observer` is provided, THE Pipeline SHALL call it once for each of the six stages in execution order, after the stage status is recorded, including stages that were skipped.
7. THE Spec 3 implementation SHALL preserve the Spec 2 static AST solver-firewall test and the zero-package-branching tests.
8. THE Spec 3 implementation SHALL contain no package, vendor or source-document identifier literals in `api.py`, `run_store.py` or the modules under `benchmarks/`.
9. THE Spec 3 implementation SHALL contain no import of an LLM SDK in `solvers/`, `ingestion/`, `api.py` or `run_store.py`.

### Requirement 2: Union Accuracy scoring

**User Story:** As a benchmark reviewer, I want an exact Union Accuracy score, so that omissions, spurious claims and wrong values are all penalized.

#### Acceptance Criteria

1. THE Scoring_Engine SHALL compute Union_Accuracy as the count of elements present in both prediction and gold whose values match, divided by the count of elements present in either.
2. THE Scoring_Engine SHALL count an element that is in gold and absent from the prediction as a silent omission that lowers the score.
3. THE Scoring_Engine SHALL count an element that is in the prediction and absent from gold as a spurious assertion that lowers the score.
4. THE Scoring_Engine SHALL count an element present on both sides with a different verdict, status or value as incorrect.
5. WHERE a numeric comparison is configured with a tolerance, THE Scoring_Engine SHALL treat values within that tolerance as equal and values beyond it as incorrect.
6. THE Scoring_Engine SHALL document and record every configured tolerance in the results output.
7. IF the union of predicted and gold elements for a Dimension is empty, THEN THE Scoring_Engine SHALL report accuracy 1.0 for that Dimension, mark it vacuous, and exclude it from the micro-averaged numerator and denominator.
8. IF the union of predicted and gold elements across all Dimensions is empty, THEN THE Scoring_Engine SHALL report overall accuracy 1.0 and mark the result vacuous.
9. WHEN prediction and gold are identical, THE Scoring_Engine SHALL return Union_Accuracy 1.0.
10. THE Scoring_Engine SHALL report overall Union_Accuracy as the micro average across Dimensions, and per-Dimension Union_Accuracy for each of the five Dimensions.

### Requirement 3: Dimension keys and matching rules

**User Story:** As a benchmark reviewer, I want each dimension scored with the real dataset keys, so that the score is comparable with the Spec 2 oracle.

#### Acceptance Criteria

1. THE Scoring_Engine SHALL key compliance elements by `{vendor_id or ifc_guid}::{clause_id}` and compare the verdict and the claimed value.
2. THE Scoring_Engine SHALL key bid line elements by `(vendor_id, line_id)` and compare the `PriceStatus` as an enumerated value.
3. THE Scoring_Engine SHALL treat `INCLUDED_ZERO` and `BLANK_MISSING` as different statuses and never as equal.
4. THE Scoring_Engine SHALL compare true landed cost and CWICR plug amounts within an absolute tolerance of 0.01 USD.
5. THE Scoring_Engine SHALL key schedule elements by `{vendor_id}::{ld_milestone_node_id}` and read the milestone identifier from the package's `schedule_cpm.json`.
6. THE Scoring_Engine SHALL read contractual Liquidated Damages only from the forecast at the Contractual_LD_Key.
7. THE Scoring_Engine SHALL NOT sum LD exposure across schedule nodes.
8. THE Scoring_Engine SHALL compare the OEM equivalent match type (`ACCEPTABLE_EQUIVALENT` or `MANUAL_CHECK`) for each `(original_requirement_id, candidate_oem_sku)` pair.
9. THE Scoring_Engine SHALL key prequalification elements by `vendor_id` and compare the verdict and the risk-trigger set.
10. THE Scoring_Engine SHALL score governance on the Machine_Recommendation, the recommended vendor, the package findings, the per-vendor decisions and the per-vendor escalation reasons.
11. THE Scoring_Engine SHALL NOT score a Human_Decision as a machine prediction.
12. WHEN a gold element lists `citation_doc_ids`, THE Scoring_Engine SHALL count the element as correct only if the gold document set is a subset of the predicted document set.
13. IF a prediction cites additional valid documents beyond the gold set, THEN THE Scoring_Engine SHALL apply no penalty for the additional documents.
14. IF a prediction omits a required gold citation document, THEN THE Scoring_Engine SHALL count the element as incorrect.

### Requirement 4: Calibration, abstention and hallucination metrics

**User Story:** As a risk reviewer, I want verdict calibration and hallucination counts from the Validator Service, so that abstention behavior and fabricated evidence are visible.

#### Acceptance Criteria

1. THE Benchmark_Harness SHALL compute precision and recall separately for `FAIL`, `ALERT` and `MANUAL_CHECK` verdicts.
2. IF a precision or recall denominator is zero, THEN THE Benchmark_Harness SHALL report the value as null with a stated reason instead of 0.0.
3. THE Benchmark_Harness SHALL report the count of predicted verdicts for all five verdict states, including states with a count of zero.
4. THE Benchmark_Harness SHALL take the hallucination count from the Validator Service citation results of the same Pipeline run.
5. THE Benchmark_Harness SHALL report verified citation count, total citations checked and hallucination rate as invalid citations divided by total citations checked.
6. IF the Validator Service checked zero citations, THEN THE Benchmark_Harness SHALL report hallucination rate 0.0 and state that no citations were checked.
7. THE Benchmark_Harness SHALL NOT implement its own citation validation.

### Requirement 5: Benchmark profiles and execution backends

**User Story:** As a benchmark reviewer, I want four clearly defined profiles on both packages, so that I can compare a naive baseline against the AEGIS pipeline.

#### Acceptance Criteria

1. THE Benchmark_Harness SHALL evaluate the profiles `naive_single_prompt`, `aegis_airgapped_local`, `aegis_cloud_frontier` and `aegis_hybrid_pareto` on every selected package.
2. THE Benchmark_Harness SHALL evaluate both Package A (switchgear) and Package B (unseen chiller) through the same code path.
3. THE Benchmark_Harness SHALL tag every profile result with its Execution_Backend.
4. WHEN the Execution_Backend is `deterministic_test`, THE Benchmark_Harness SHALL run the `naive_single_prompt` profile as a documented deterministic baseline that uses only raw quote totals and base specification text.
5. WHEN the Execution_Backend is `deterministic_test`, THE Benchmark_Harness SHALL exclude IFC revision diffing, RFI overrides, CWICR adjustments and Monte Carlo LD calculations from the `naive_single_prompt` baseline.
6. THE Benchmark_Harness SHALL NOT present deterministic baseline output as the output of a real language model.
7. WHEN the Execution_Backend is `live`, THE Benchmark_Harness SHALL run `naive_single_prompt` as one unguided prompt over raw concatenated procurement text with no diffing, precedence resolution, Z3 proof, CWICR accounting, Monte Carlo simulation or Validator Service in the baseline.
8. THE Benchmark_Harness SHALL run `aegis_airgapped_local` with `AEGIS_MODE=airgapped` and `AEGIS_AIRGAP_STRICT=1`, using the models `gemma4:e4b` and `qwen3.5` loaded sequentially when the Execution_Backend is `live`.
9. IF the Execution_Backend is `live` and `GEMINI_API_KEY` is not configured, THEN THE Benchmark_Harness SHALL mark `aegis_cloud_frontier` and `aegis_hybrid_pareto` as `skipped` with `skipped_reason` equal to `GEMINI_API_KEY not configured`.
10. IF a profile is skipped, THEN THE Benchmark_Harness SHALL NOT substitute a deterministic result for it.
11. WHEN the Execution_Backend is `deterministic_test`, THE Benchmark_Harness SHALL compute cost and latency for cloud-priced profiles from the modeled assumptions file and tag them `modeled`.
12. THE Benchmark_Harness SHALL NOT label modeled cost as an actual Gemini API charge.
13. IF the Execution_Backend is `live` and a required local Ollama model is unavailable, THEN THE Benchmark_Harness SHALL mark the affected profile `skipped` with an explicit reason.

### Requirement 6: Pareto frontier

**User Story:** As a decision maker, I want the Pareto frontier over accuracy, cost and latency, so that I can see which profiles are not dominated.

#### Acceptance Criteria

1. THE Pareto_Calculator SHALL maximize Union_Accuracy, minimize average cost and minimize average latency.
2. THE Pareto_Calculator SHALL mark a profile as dominated only when another comparable profile is at least as good on all three metrics and strictly better on at least one.
3. THE Pareto_Calculator SHALL exclude skipped profiles from comparison.
4. IF a profile has a missing or non-finite metric, THEN THE Pareto_Calculator SHALL exclude it from comparison and record the reason.
5. THE Pareto_Calculator SHALL NOT compare profiles that have different Execution_Backend values.
6. THE Pareto_Calculator SHALL compute Pareto membership for each package and for the aggregate across packages.
7. THE Pareto_Calculator SHALL report, for each dominated profile, the profiles that dominate it.

### Requirement 7: Benchmark artifacts and command line

**User Story:** As a benchmark reviewer, I want reproducible result files and a command-line interface, so that I can rerun and compare benchmarks.

#### Acceptance Criteria

1. THE Benchmark_Harness SHALL accept the options `--backend deterministic_test|live`, `--packages all|<package ids>`, `--profiles <profile ids>`, `--output <path>` and `--report <path>`.
2. THE Benchmark_Harness SHALL write `benchmarks/results.json` containing `schema_version`, `generated_at`, `execution_backend`, `hardware_info`, per-profile `per_dimension_breakdown`, `verdict_calibration`, `pareto_frontier` and a flat `metrics` list.
3. THE Benchmark_Harness SHALL write each metrics record as a valid `ArcherBenchmarkMetrics` object, with profile and package identity stored beside it as separate metadata.
4. THE Benchmark_Harness SHALL write `benchmarks/BENCHMARK_REPORT.md` containing the profile comparison, Package A results, Package B results, Union_Accuracy, hallucination rate, cost, latency, Pareto-optimal profiles, skipped-profile reasons, hardware information and Execution_Backend.
5. WHEN the Execution_Backend is `deterministic_test`, THE Benchmark_Harness SHALL produce identical scored results on repeated runs, excluding `generated_at` and `hardware_info`.
6. THE Benchmark_Harness SHALL state in `results.json` and in the report that synthetic fixtures and modeled costs are not real-world measurements.
7. IF an argument is invalid, THEN THE Benchmark_Harness SHALL exit with status 2 and name the invalid argument.
8. IF a selected package has no valid dataset or no Gold_Oracle, THEN THE Benchmark_Harness SHALL exit with status 3 and name the missing file.
9. THE Benchmark_Harness SHALL NOT record a hostname or username in `hardware_info`.

### Requirement 8: Persistent run store

**User Story:** As an operator, I want pipeline runs saved to disk, so that history survives a restart.

#### Acceptance Criteria

1. THE Run_Store SHALL persist runs in a SQLite database at `data/aegis_runs.sqlite` by default.
2. WHERE the environment variable `AEGIS_RUN_STORE_PATH` is set, THE Run_Store SHALL use that path instead of the default.
3. THE Run_Store SHALL accept an explicit database path so tests can use isolated temporary databases.
4. THE Run_Store SHALL create a `runs` table with the columns `run_id`, `package_id`, `mode`, `llm_backend`, `airgap_enforced`, `created_at`, `completed_at`, `gate_status`, `recommended_action`, `hallucination_count`, `latency_ms`, `cost_usd`, `result_json` and `gate_decision_json`.
5. THE Run_Store SHALL restrict `gate_status` to `PENDING_HUMAN_REVIEW`, `APPROVED`, `REJECTED` and `CLARIFICATION_REQUESTED`.
6. WHEN a run is created, THE Run_Store SHALL store the complete result, the Machine_Recommendation and the initial machine audit event in one transaction.
7. THE Run_Store SHALL use parameterized SQL for every statement that includes a caller-supplied value.
8. WHEN the application is restarted or a new Run_Store instance opens the same database, THE Run_Store SHALL return all previously committed runs and audit events.
9. THE Run_Store SHALL reject any attempt to change a stored run's `result_json` or `gate_decision_json`.
10. THE Run_Store SHALL return runs in descending order of `created_at`, filtered by `package_id` and `gate_status` when those filters are given.

### Requirement 9: Hash-chained audit integrity

**User Story:** As an auditor, I want a tamper-evident audit trail, so that any change to a recorded decision is detectable.

#### Acceptance Criteria

1. THE Run_Store SHALL create an `audit_events` table with the columns `seq`, `run_id`, `timestamp`, `actor_type`, `actor_id`, `action`, `notes`, `prev_hash` and `entry_hash`.
2. THE Run_Store SHALL restrict `actor_type` to `machine` and `human`.
3. THE Run_Store SHALL reject updates and deletes on `audit_events` rows.
4. THE Run_Store SHALL compute and verify entry hashes only through the Spec 2 H-CAIL hashing rules and SHALL NOT implement a separate hash algorithm.
5. THE Run_Store SHALL order each run's audit events by `seq` starting at 0 with no gaps.
6. THE Run_Store SHALL expose `verify_audit_chain(run_id)` returning a boolean.
7. WHEN every event of a run chains correctly from the genesis hash to the latest event, THE Run_Store SHALL return `True` from `verify_audit_chain`.
8. IF any audit event or its stored fields have been altered, removed or reordered, THEN THE Run_Store SHALL return `False` from `verify_audit_chain`.
9. IF the stored `gate_status` differs from the status derived from the audit events, THEN THE Run_Store SHALL return `False` from `verify_audit_chain`.
10. IF a state-changing transaction fails, THEN THE Run_Store SHALL roll it back so that no gate state change exists without its audit event.

### Requirement 10: API architecture and security

**User Story:** As an integrator, I want a testable, secure API application, so that it can run locally and in tests without leaking information.

#### Acceptance Criteria

1. THE Control_Plane_API SHALL provide a `create_app` function that accepts an injectable Run_Store, data directory, settings factory and CORS origin list.
2. THE Control_Plane_API SHALL provide a production application object and a `main` function registered as the console script `aegis-api`.
3. THE Control_Plane_API SHALL keep the existing console script `aegis-mcp` unchanged.
4. WHEN the application starts, THE Control_Plane_API SHALL initialize the Run_Store and the MCP application lifespan, and WHEN it stops, THE Control_Plane_API SHALL close them.
5. THE Control_Plane_API SHALL read allowed CORS origins from `AEGIS_CORS_ORIGINS` and default to `http://localhost:5173` and `http://127.0.0.1:5173`.
6. IF `AEGIS_CORS_ORIGINS` contains a wildcard or a malformed origin, THEN THE Control_Plane_API SHALL refuse to start and report the configuration problem.
7. WHILE Strict_Mode is active, THE Control_Plane_API SHALL refuse to bind to any host that is not a Loopback_Host, including `0.0.0.0`.
8. WHILE Strict_Mode is not active and a non-loopback host is requested, THE Control_Plane_API SHALL bind only when `--allow-remote` is given.
9. IF a request fails, THEN THE Control_Plane_API SHALL return a JSON body with `error.code`, `error.message` and `error.request_id`.
10. THE Control_Plane_API SHALL NOT include stack traces, absolute filesystem paths, API keys or raw exception text in any HTTP response.
11. IF a request body or parameter is invalid, THEN THE Control_Plane_API SHALL return HTTP 422 with field names and constraints and without echoing submitted values.
12. THE Control_Plane_API SHALL NOT expose any Human_Decision operation as an MCP tool.

### Requirement 11: Health, package discovery and provenance endpoints

**User Story:** As an integrator, I want health, package and provenance endpoints, so that a client can show system status and data origins.

#### Acceptance Criteria

1. WHEN `GET /api/health` is called, THE Control_Plane_API SHALL return `status`, `version`, `mode`, `airgap_strict`, `llm_backend`, `ollama_reachable`, `ollama_models`, `required_models_present`, `packages_available` and `run_store_ok`.
2. THE Control_Plane_API SHALL probe Ollama at `/api/tags` with a timeout of at most 2 seconds and only when the configured Ollama host is a Loopback_Host.
3. IF Ollama is offline or the probe fails, THEN THE Control_Plane_API SHALL still return HTTP 200 from the health endpoint with `ollama_reachable` set to false.
4. WHEN `GET /api/packages` is called, THE Control_Plane_API SHALL return `package_id`, `name`, `csi_division`, `description`, `bim_revisions`, `quote_count`, `has_gold_oracle` and `provenance_files` for each valid package found under `AEGIS_DATA_DIR`.
5. THE Control_Plane_API SHALL omit a directory from the package list when its structure fails validation.
6. WHEN a new valid package directory is added to the data directory, THE Control_Plane_API SHALL list it without a code change.
7. WHEN `GET /api/packages/{package_id}/provenance` is called for a valid package, THE Control_Plane_API SHALL return the CWICR provenance summary, the dataset contract summary, an artifact inventory with relative paths, sizes and SHA-256 digests, and provenance metadata.
8. IF `package_id` fails the package name rule or resolves outside the data directory, THEN THE Control_Plane_API SHALL return HTTP 400 with code `INVALID_PACKAGE_NAME`.
9. IF `package_id` is a valid name that is not a discovered package, THEN THE Control_Plane_API SHALL return HTTP 404 with code `PACKAGE_NOT_FOUND`.
10. THE Control_Plane_API SHALL state in the provenance response that `AEGIS-CWICR-*` identifiers are derived planning rates and not official independently verified quotations.
11. THE Control_Plane_API SHALL state in the provenance response that vendor prequalification records are synthetic.
12. THE Control_Plane_API SHALL report in the provenance response how many OEM catalog families carry unverified attributes.

### Requirement 12: Pipeline run endpoint

**User Story:** As an integrator, I want to run the procurement pipeline over REST and have the result saved, so that a UI can start a run and review it later.

#### Acceptance Criteria

1. WHEN `POST /api/pipeline/run` receives a valid `package_id`, `mode` and optional `llm_backend`, THE Control_Plane_API SHALL execute the existing Pipeline once and return `run_id`, `gate_status`, `audit_chain_valid`, `result` and `audit_trail`.
2. THE Control_Plane_API SHALL NOT reimplement any Pipeline stage.
3. WHERE `llm_backend` is omitted, THE Control_Plane_API SHALL use the backend configured by `AEGIS_LLM_BACKEND` and SHALL return and store the resolved backend value.
4. THE Control_Plane_API SHALL NOT switch the backend silently when a live backend is unavailable.
5. WHEN the requested mode is `airgapped`, THE Control_Plane_API SHALL run the Pipeline with Strict_Mode enforced and the air-gap guard active.
6. IF a live run needs a non-local destination under Strict_Mode, THEN THE Control_Plane_API SHALL return HTTP 403 with code `AIRGAP_VIOLATION`.
7. IF a live `cloud` or `hybrid_pareto` run is requested and `GEMINI_API_KEY` is not configured, THEN THE Control_Plane_API SHALL return HTTP 422 with code `CLOUD_NOT_CONFIGURED`.
8. IF a live inference call fails, THEN THE Control_Plane_API SHALL return HTTP 503 with code `LLM_BACKEND_UNAVAILABLE`.
9. WHEN a run completes, THE Control_Plane_API SHALL persist the full result, the Machine_Recommendation, the machine audit event, the telemetry values and `PENDING_HUMAN_REVIEW` as the Gate_Status.
10. THE Control_Plane_API SHALL execute at most one Pipeline run at a time.
11. THE Control_Plane_API SHALL NOT mark any run as authorized or awarded on completion.

### Requirement 13: Server-Sent Events streaming

**User Story:** As a UI developer, I want real-time stage events, so that the interface can show true pipeline progress.

#### Acceptance Criteria

1. WHEN `POST /api/pipeline/run/stream` receives a valid request, THE Control_Plane_API SHALL respond with `text/event-stream` and execute the same Pipeline path as `POST /api/pipeline/run`.
2. THE Control_Plane_API SHALL emit only the event types `stage_started`, `stage_completed`, `pipeline_completed` and `pipeline_error`, each with a JSON data payload.
3. WHEN a stage begins, THE Control_Plane_API SHALL emit `stage_started` for that stage, driven by the Pipeline stage observer.
4. WHEN a stage finishes, THE Control_Plane_API SHALL emit `stage_completed` containing the stage name, status, elapsed milliseconds and the verdict summary taken from the Pipeline stage status.
5. WHEN the six stages complete, THE Control_Plane_API SHALL emit `pipeline_completed` containing `run_id`, the complete result and the machine gate recommendation.
6. THE Control_Plane_API SHALL persist the run before it emits `pipeline_completed`.
7. IF the Pipeline fails after the stream has opened, THEN THE Control_Plane_API SHALL emit `pipeline_error` with a sanitized code and message and close the stream.
8. IF a request is invalid, THEN THE Control_Plane_API SHALL return a normal HTTP error response before the stream opens.
9. WHEN the client disconnects, THE Control_Plane_API SHALL cancel the running Pipeline, close the stream and persist no partial run.
10. THE Control_Plane_API SHALL close the stream after `pipeline_completed` or `pipeline_error`.
11. THE Control_Plane_API SHALL NOT emit an event that does not correspond to a real Pipeline observer callback.
12. THE Control_Plane_API SHALL treat a repeated request as a new run and SHALL NOT replay or duplicate an earlier run.

### Requirement 14: Run history, retrieval, audit trail and benchmark endpoints

**User Story:** As an integrator, I want to list and retrieve runs and their audit trails, so that a UI can build a history view.

#### Acceptance Criteria

1. WHEN `GET /api/runs` is called, THE Control_Plane_API SHALL return runs newest first with summary metrics for each run.
2. WHERE the query parameters `package_id` or `gate_status` are given, THE Control_Plane_API SHALL return only runs that match them.
3. WHEN `GET /api/runs/{run_id}` is called for a stored run, THE Control_Plane_API SHALL return `run_id`, `gate_status`, `audit_chain_valid`, `result` and `audit_trail`.
4. IF `run_id` does not exist, THEN THE Control_Plane_API SHALL return HTTP 404 with code `RUN_NOT_FOUND`.
5. WHEN `GET /api/runs/{run_id}/audit-trail` is called, THE Control_Plane_API SHALL return `run_id`, `audit_chain_valid` and `events`, with `audit_chain_valid` coming from `verify_audit_chain`.
6. WHEN `GET /api/benchmarks` is called and `benchmarks/results.json` exists, THE Control_Plane_API SHALL return its contents together with `available` set to true.
7. IF `benchmarks/results.json` does not exist, THEN THE Control_Plane_API SHALL return HTTP 200 with `{"available": false, "metrics": []}`.
8. THE Control_Plane_API SHALL NOT generate or invent benchmark results.

### Requirement 15: H-CAIL human decisions

**User Story:** As a procurement reviewer, I want to approve, reject or request clarification on a machine recommendation, so that humans keep authority over awards.

#### Acceptance Criteria

1. WHEN `POST /api/runs/{run_id}/hcail-decision` receives `decision`, `reviewer` and `notes`, THE Control_Plane_API SHALL record the decision through the Spec 2 H-CAIL helpers, append a human audit event and update the Gate_Status in one transaction.
2. THE Control_Plane_API SHALL accept the decision values `APPROVE`, `REJECT` and `REQUEST_CLARIFICATION` and map them to the Gate_Status values `APPROVED`, `REJECTED` and `CLARIFICATION_REQUESTED`.
3. IF `reviewer` or `notes` is empty or contains only whitespace, THEN THE Control_Plane_API SHALL return HTTP 422 with code `VALIDATION_ERROR`.
4. IF `reviewer` identifies the machine gate actor, THEN THE Control_Plane_API SHALL return HTTP 422 with code `VALIDATION_ERROR`.
5. IF the Gate_Status is `APPROVED` or `REJECTED`, THEN THE Control_Plane_API SHALL return HTTP 409 with code `INVALID_GATE_TRANSITION` for any further decision.
6. WHILE the Gate_Status is `CLARIFICATION_REQUESTED`, THE Control_Plane_API SHALL accept a further `APPROVE`, `REJECT` or `REQUEST_CLARIFICATION` decision.
7. IF `run_id` does not exist, THEN THE Control_Plane_API SHALL return HTTP 404 with code `RUN_NOT_FOUND`.
8. IF the audit chain of the run does not verify, THEN THE Control_Plane_API SHALL refuse the decision with HTTP 409 and code `AUDIT_CHAIN_INVALID`.
9. WHEN a decision is recorded, THE Control_Plane_API SHALL verify the resulting audit chain and return the updated Gate_Status, the unchanged Machine_Recommendation, the Human_Decision and the audit trail.
10. THE Control_Plane_API SHALL NOT change the stored Machine_Recommendation when a Human_Decision is recorded.
11. THE Control_Plane_API SHALL record the reviewer identifier as asserted by the caller and SHALL state in the Handoff_Document that it is not authenticated.
12. WHEN `POST /api/runs/{run_id}/authorize` receives `authorizer` and `notes`, THE Control_Plane_API SHALL record the final authorization through the Spec 2 `record_final_authorization` helper, append a human `FINAL_AUTHORIZATION` audit event and persist it in one transaction, leaving the Gate_Status `APPROVED`.
13. IF the Gate_Status is not `APPROVED`, or the Machine_Recommendation is not `RECOMMEND_AWARD` with a recommended vendor, or the run is already authorized, THEN THE Control_Plane_API SHALL return HTTP 409 with code `INVALID_GATE_TRANSITION`.
14. IF `authorizer` or `notes` is empty, whitespace-only or identifies the machine gate actor, THEN THE Control_Plane_API SHALL return HTTP 422 with code `VALIDATION_ERROR`.
15. THE Control_Plane_API SHALL expose `authorization_state` (`MACHINE_RECOMMENDATION`, `HUMAN_APPROVED`, `HUMAN_REJECTED`, `FINAL_AUTHORIZED`) derived from the audit events, and SHALL expose the authorize operation through REST only and never as an MCP tool.

### Requirement 16: Streamable HTTP MCP mount

**User Story:** As an Amber client developer, I want the MCP server reachable over Streamable HTTP through the same process, so that one service serves REST and MCP.

#### Acceptance Criteria

1. THE MCP_Mount SHALL serve the existing Spec 2 FastMCP application at the URL path `/mcp`.
2. THE MCP_Mount SHALL expose exactly the five existing tools `audit_bim_and_submittal_compliance`, `level_bids_and_clarify`, `forecast_disruption_and_equivalents`, `vet_vendor_prequalification` and `run_procurement_pipeline`.
3. THE MCP_Mount SHALL NOT define a second implementation of any MCP tool.
4. WHEN the Control_Plane_API starts, THE MCP_Mount SHALL start the FastMCP session manager through a combined lifespan, and WHEN it stops, THE MCP_Mount SHALL shut the session manager down.
5. WHEN a client connects to `/mcp` over Streamable HTTP, THE MCP_Mount SHALL complete MCP initialization and list the five tools with schemas equal to those served by the in-process FastMCP server.
6. WHEN a client calls `run_procurement_pipeline` over Streamable HTTP for a valid package, THE MCP_Mount SHALL return the same result shape as the Spec 2 stdio server.
7. WHERE the Control_Plane_API is created with `mount_mcp` false, THE Control_Plane_API SHALL NOT serve `/mcp`.

### Requirement 17: One-command air-gapped startup

**User Story:** As an operator, I want a single command to start the system in strict air-gapped mode, so that I get a safe, checked environment.

#### Acceptance Criteria

1. THE Startup_Script SHALL be executable and SHALL accept `--backend live|deterministic_test`, `--port <number>` and `--skip-benchmark`.
2. THE Startup_Script SHALL export `AEGIS_MODE=airgapped`, `AEGIS_AIRGAP_STRICT=1` and `AEGIS_LLM_BACKEND` set to the selected backend.
3. THE Startup_Script SHALL default to the `deterministic_test` backend and print the selected backend.
4. THE Startup_Script SHALL verify that Python and `uv` are available and that the existing environment can import `aegis_procure`.
5. IF the environment is not prepared, THEN THE Startup_Script SHALL print the preparation instructions and exit without downloading packages.
6. THE Startup_Script SHALL verify that both procurement datasets exist and validate them before starting the server.
7. IF a dataset is missing, THEN THE Startup_Script SHALL generate it through the existing `data/generate_datasets.py` interface.
8. WHEN the backend is `live`, THE Startup_Script SHALL check Ollama at `127.0.0.1:11434` and verify that `gemma4:e4b` and `qwen3.5` are present.
9. IF the backend is `live` and Ollama or a required model is unavailable, THEN THE Startup_Script SHALL exit non-zero with the exact `ollama pull` instructions and SHALL NOT switch to another backend.
10. WHEN the backend is `deterministic_test`, THE Startup_Script SHALL run without Ollama.
11. THE Startup_Script SHALL start the API on `127.0.0.1` and print the REST, health, documentation and MCP URLs.
12. WHERE `--skip-benchmark` is not given, THE Startup_Script SHALL run the benchmark with the selected backend before starting the API.

### Requirement 18: Container artifacts

**User Story:** As an operator, I want container definitions for the air-gapped and cloud profiles, so that I can deploy reproducibly without weakening the air gap.

#### Acceptance Criteria

1. THE Container_Artifacts SHALL provide a Dockerfile based on a slim Python 3.11 or newer image with `uv`, installing locked dependencies from `uv.lock`.
2. THE Container_Artifacts SHALL define an air-gapped compose profile with `AEGIS_MODE=airgapped`, `AEGIS_AIRGAP_STRICT=1`, no cloud credentials, an internal network without external access, and persistent volumes for data and benchmarks.
3. THE Container_Artifacts SHALL define a cloud compose profile with `AEGIS_MODE=cloud` that takes Gemini credentials only from environment variables.
4. THE Container_Artifacts SHALL NOT contain a hardcoded secret and SHALL NOT copy or commit a `.env` file.
5. THE Container_Artifacts SHALL bind the air-gapped service to a Loopback_Host.
6. THE Container_Artifacts SHALL document that building the image needs network access or preloaded images and caches, and that running the container does not.
7. THE Container_Artifacts SHALL document the loopback limitation for reaching Ollama and for publishing ports, and SHALL present any host-network configuration as an explicit, non-default operator choice.
8. THE Container_Artifacts SHALL NOT weaken the host or in-process air-gap protections to make Docker connectivity convenient.

### Requirement 19: Live Ollama diagnostic

**User Story:** As an operator, I want a diagnostic that runs the real pipeline on local models, so that I can confirm live behavior without guessing.

#### Acceptance Criteria

1. THE Live_Diagnostic SHALL run the existing Pipeline with `AEGIS_MODE=airgapped`, `AEGIS_AIRGAP_STRICT=1` and `AEGIS_LLM_BACKEND=live`.
2. THE Live_Diagnostic SHALL run Package A by default and the package named by `--package` when given.
3. THE Live_Diagnostic SHALL report Ollama availability, required model availability, model transitions, per-stage wall-clock latency, schema repair attempts, air-gap enforcement status, final Union_Accuracy and the final pipeline result.
4. IF Ollama is unreachable, THEN THE Live_Diagnostic SHALL exit with status 3 and print actionable guidance.
5. IF a required model is missing, THEN THE Live_Diagnostic SHALL exit with status 4 and print the `ollama pull` commands.
6. IF the Pipeline fails, THEN THE Live_Diagnostic SHALL exit with status 5 and print a sanitized error.
7. THE Live_Diagnostic SHALL report live execution as observed only when at least one real Ollama call was recorded.
8. THE Live_Diagnostic SHALL NOT fabricate or substitute deterministic output for a live result.

### Requirement 20: Verification and regression

**User Story:** As a maintainer, I want automated tests and a final gate, so that Spec 3 is verified without breaking earlier work.

#### Acceptance Criteria

1. THE Spec 3 test suite SHALL include `tests/test_benchmark.py`, `tests/test_api.py` and `tests/test_streamable_http_mcp.py`, plus the supporting files `tests/test_spec3_compat.py`, `tests/test_run_store.py`, `tests/test_deployment_artifacts.py` and `tests/test_spec3_boundaries.py`.
2. THE Spec 3 test suite SHALL use temporary SQLite databases, temporary data directories and the `deterministic_test` backend.
3. THE Spec 3 test suite SHALL exercise the real mounted `/mcp` endpoint over a real loopback HTTP connection without mocking the transport.
4. THE Spec 3 test suite SHALL assert fixture-grounded outcomes and SHALL NOT assert arbitrary performance margins.
5. WHEN the full suite runs, THE Spec 3 implementation SHALL pass every Spec 1, Spec 2 and Spec 3 test, with the total count reported from the actual run.
6. WHEN the full suite runs with `AEGIS_MODE=airgapped`, `AEGIS_AIRGAP_STRICT=1` and `AEGIS_LLM_BACKEND=deterministic_test`, THE Spec 3 implementation SHALL pass every test.
7. THE Spec 3 implementation SHALL pass `ruff check .` and `ruff format --check .`.
8. THE Spec 3 implementation SHALL show no Git changes attributable to Spec 3 in the Frozen_Paths.
9. IF a test needs a live dependency that is unavailable, THEN THE final report SHALL name the unexecuted verification explicitly and SHALL NOT claim it passed.

### Requirement 21: Handoff document and provenance honesty

**User Story:** As the Spec 4 developer, I want an exact integration contract, so that I can build the UI without guessing fields.

#### Acceptance Criteria

1. THE Handoff_Document SHALL document every REST endpoint with its request JSON, response JSON, field names, data types, enum values, error format and HTTP status codes.
2. THE Handoff_Document SHALL document the SSE event names, exact payloads, stage identifiers, completion behavior and failure behavior.
3. THE Handoff_Document SHALL document the complete `results.json` structure, the `ArcherBenchmarkMetrics` records, package and profile identifiers, skipped-profile behavior and Pareto metadata.
4. THE Handoff_Document SHALL document the Gate_Status values, decision request and response schemas, audit trail structure and review transition behavior.
5. THE Handoff_Document SHALL document the `run_airgapped.sh` options, API startup commands, default host and port, REST and MCP URLs and required environment variables.
6. THE Handoff_Document SHALL explain that vendor prequalification records are synthetic.
7. THE Handoff_Document SHALL explain that `AEGIS-CWICR-*` rates are derived planning rates and not official verified quotations.
8. THE Handoff_Document SHALL explain that OEM models with unverified specifications keep their `MANUAL_CHECK` status.
9. THE Handoff_Document SHALL explain the difference between deterministic and live benchmark measurements and between modeled and measured cost and latency.
10. THE Handoff_Document SHALL list the changes made to existing Spec 2 files and the unresolved dependencies, including that live Ollama, live Gemini and Docker air-gap execution are verified only if they were actually run.
