# Implementation Plan: 03-archer-benchmark-and-api

## Overview

Python 3.11+ (uv-managed 3.12), pytest with `asyncio_mode = "auto"`, Ruff. Six waves, in order: integration foundation, run store, API and MCP, ARCHER benchmark, deployment and diagnostics, integration and handoff. After each wave, run the wave's tests, inspect changed files, fix failures, and confirm earlier behavior is intact before starting the next wave. Do not start the React UI (Spec 4). Do not edit the Frozen_Paths. All tests use temporary directories, temporary SQLite files and the `deterministic_test` backend.

## Tasks

- [x] 1. Wave 1: Repository inspection and integration foundation
  - [x] 1.1 Record the regression baseline and probe open integration questions
    - Run `uv run pytest tests/ --co -q` and record the count (658 expected) and the per-file counts.
    - Record `git status --short` and `git diff --stat HEAD` for the four Frozen_Paths as the "before" state.
    - Read `tests/test_pipeline.py::test_reports_match_gold` and `test_gate_and_validation_match_gold` and note the exact field comparisons to reuse in the Scoring_Engine.
    - Read the `LlmCallResult` fields in `specialists/llm_adapter.py` (repair attempts, model name, token counts) and the adapter's public call entry points to decide how the live naive baseline and the Live_Diagnostic observe calls.
    - Probe the FastMCP mount: build `mcp.http_app(path="/mcp", host_origin_protection="auto")`, mount it in a throwaway FastAPI app, and confirm the final URL, the trailing-slash behavior, and that the combined `AsyncExitStack` lifespan starts and stops the session manager. Record the winning mount form.
    - Probe that a deterministic run with `mode=cloud` and strict mode on completes without network access, and note the `HF_HUB_OFFLINE=1` requirement for live cloud runs.
    - Keep the notes for the Handoff_Document; do not commit probe scripts.
    - _Requirements: 1.3, 1.4, 16.4, 20.5_

  - [x] 1.2 Add the additive pipeline completion observer
    - In `src/aegis_procure/pipeline.py`, add the optional keyword `stage_completed_observer: Callable[[StageExecutionStatus], None] | None = None` to `run_procurement_pipeline`.
    - Call it after each status is appended in `run_stage` (success and recoverable failure) and in `skip_stage`, and for the halted stages when a non-recoverable stage fails, in stage order.
    - Do not change any existing parameter, return value or default behavior.
    - _Requirements: 1.4, 1.5, 1.6, 13.4_

  - [x] 1.3 Add the additive H-CAIL changes
    - In `src/aegis_procure/services/hcail_gate.py`, add `AuditEntryKind.HUMAN_CLARIFICATION_REQUEST` and the classmethod `HcailAuditTrail.from_entries(entries)` that rebuilds an in-memory trail and raises `AuditTrailIntegrityError` when the chain does not verify.
    - Do not change the hash algorithm, `GENESIS_HASH`, or any existing signature or behavior.
    - Add the new names to `__all__` only if the module already lists the neighbouring public names there.
    - _Requirements: 1.4, 9.4, 15.1, 15.6_

  - [x] 1.4 Add the additive project configuration
    - In `pyproject.toml`, add `aegis-api = "aegis_procure.api:main"` under `[project.scripts]` without touching `aegis-mcp`, add `"."` to the pytest `pythonpath`, and add `benchmarks` to the ruff `src` list.
    - Create `benchmarks/__init__.py` and an empty `scripts/` directory marker if needed.
    - Append to `.gitignore`: `data/aegis_runs.sqlite*`.
    - Append to `.env.example`: `AEGIS_RUN_STORE_PATH`, `AEGIS_CORS_ORIGINS`, `AEGIS_API_HOST`, `AEGIS_API_PORT` with safe defaults and comments.
    - Do not add new runtime dependencies.
    - _Requirements: 1.4, 8.1, 8.2, 10.2, 10.3, 10.5_

  - [x] 1.5 Write compatibility tests in `tests/test_spec3_compat.py`
    - Observer: six callbacks in `STAGE_ORDER` for both discovered packages, skipped stages reported, and unchanged results when the argument is omitted (compare a run with and without the observer using fixed `now` and `monotonic` clocks).
    - `from_entries`: round trip of a real pipeline trail, rejection of an altered entry, rejection of a reordered list.
    - Clarification: append a `HUMAN_CLARIFICATION_REQUEST` entry with `subject_entry_id` set to `RUN-CLARIFICATION:<id>`, then call the unmodified `record_human_approval` successfully on the same gate outcome, and confirm the chain verifies.
    - Confirm the five MCP tool names are unchanged.
    - _Requirements: 1.2, 1.5, 1.6, 9.4, 15.6, 16.2_

- [x] 2. Checkpoint: Wave 1
  - Run `uv run pytest tests/ -q` and confirm all 658 earlier tests and the new compatibility tests pass.
  - Run `uv run ruff check .` and `uv run ruff format --check .`.
  - Run `git diff --stat HEAD` on the Frozen_Paths and confirm it is empty.
  - Ask the user if questions arise.

- [x] 3. Wave 2: Persistent storage and H-CAIL integration
  - [x] 3.1 Implement the Run_Store schema and connection handling in `src/aegis_procure/run_store.py`
    - Resolve the database path from the constructor argument, then `AEGIS_RUN_STORE_PATH`, then `data/aegis_runs.sqlite`; create the parent directory.
    - Open a short-lived connection per call with WAL, `foreign_keys=ON` and a busy timeout; use parameterized SQL everywhere.
    - Create the `runs` and `audit_events` tables with the required columns, the extra recompute columns (`entry_id`, `package_id`, `subject_entry_id`, `payload_json`), the `gate_status` and `actor_type` CHECK constraints, and the primary key `(run_id, seq)`.
    - Create triggers that abort UPDATE and DELETE on `audit_events` and abort UPDATE of `run_id`, `created_at`, `package_id`, `result_json` and `gate_decision_json` on `runs`.
    - Implement idempotent `initialize()`, `close()` and `health_check()`.
    - _Requirements: 8.1, 8.2, 8.3, 8.4, 8.5, 8.7, 8.9, 9.1, 9.2, 9.3_

  - [x] 3.2 Implement run creation and queries
    - `create_run(record, trail)`: in one `BEGIN IMMEDIATE` transaction insert the run row (envelope `result_json` shaped like `PipelineToolResult`, immutable `gate_decision_json`, `PENDING_HUMAN_REVIEW`) and every entry of the pipeline's `HcailAuditTrail` as audit rows.
    - `get_run`, `list_runs` (newest first, `package_id` and `gate_status` filters, limit) and `audit_events`.
    - Return typed record objects, not raw rows.
    - _Requirements: 8.6, 8.8, 8.10, 9.5, 12.9_

  - [x] 3.3 Implement `verify_audit_chain`
    - Rebuild `ChainedAuditEntry` objects from rows and verify them with `HcailAuditTrail.from_entries`.
    - Return `False` for no events, a `seq` gap, a chain mismatch, row columns (`notes`, `actor_*`, `timestamp`, `action`) that disagree with the hashed payload, a `gate_status` that differs from the status derived from the last review event, or any exception.
    - _Requirements: 9.4, 9.6, 9.7, 9.8, 9.9_

  - [x] 3.4 Implement the transactional human decision
    - `apply_human_decision(run_id, decision, reviewer, notes, *, now)`: under `BEGIN IMMEDIATE`, re-read the status, enforce the state machine, refuse when the chain does not verify, rebuild the trail and a minimal `GateOutcome` from the persisted gate entry, call `record_human_approval` for approve or reject, or append the clarification entry for `REQUEST_CLARIFICATION`, insert the new event row, and update `gate_status` and `human_decision_json`, then commit.
    - Roll back everything on any failure so no gate state change exists without its audit event.
    - Never modify `result_json` or `gate_decision_json`.
    - Add `apply_final_authorization(run_id, authorizer, notes, *, now)` using `record_final_authorization` in the same transactional style (only from `APPROVED` on a `RECOMMEND_AWARD` with a recommended vendor, once per run), plus `authorization_state` derived from the audit events and included in chain verification.
    - Define the typed errors the API maps to 404, 409 and 422.
    - _Requirements: 8.9, 9.10, 15.1, 15.2, 15.5, 15.6, 15.8, 15.10_

  - [x] 3.5 Write `tests/test_run_store.py`
    - Schema and constraints, env override, isolated temp database, restart persistence through a second `RunStore` instance.
    - Atomic create and atomic decision, including an injected failure after the event insert that leaves no partial state.
    - Every state transition in the state machine, including repeated clarification, and 409 conditions for `APPROVED` and `REJECTED`.
    - Chain verification passes on a fresh run and after decisions; tampering (drop a trigger on a separate connection, then edit a payload, a hash, an actor, `seq`, delete a row, and change `gate_status`) makes `verify_audit_chain` return `False`.
    - Update and delete on `audit_events` are rejected; `result_json` and `gate_decision_json` cannot change.
    - Parameterized-SQL check: a run id containing SQL metacharacters is handled as plain data.
    - _Requirements: 8.1, 8.2, 8.3, 8.5, 8.6, 8.8, 8.9, 8.10, 9.3, 9.5, 9.7, 9.8, 9.9, 9.10, 15.5, 15.6, 15.10_

- [x] 4. Checkpoint: Wave 2
  - Run `uv run pytest tests/test_run_store.py tests/test_spec3_compat.py tests/test_hcail_gate.py tests/test_pipeline.py -q` and confirm all pass.
  - Inspect `run_store.py` for any hash computation of its own and remove it if found.
  - Ask the user if questions arise.

- [x] 5. Wave 3: FastAPI and MCP control plane
  - [x] 5.1 Build the application factory, lifecycle, configuration and error handling in `src/aegis_procure/api.py`
    - `create_app(run_store, data_dir, settings_factory, cors_origins, mount_mcp)`, a production `app`, and a lifespan that initializes and closes the store and enters the MCP lifespan through one `AsyncExitStack`.
    - CORS from `AEGIS_CORS_ORIGINS` with the two default origins, startup failure for wildcard or malformed origins, `GET` and `POST` only, no credentials.
    - Pydantic request and response models from the design, a request id per request, the `{"error": {code, message, request_id}}` body for every failure, `RequestValidationError` mapped to 422 without echoing values, a catch-all handler returning `INTERNAL_ERROR`, and message redaction through `server.redact_text`.
    - Reuse `server.data_root`, `server.discover_package_names` and the package name rule.
    - _Requirements: 1.2, 1.8, 10.1, 10.2, 10.4, 10.5, 10.6, 10.9, 10.10, 10.11_

  - [x] 5.2 Implement health, package and provenance endpoints
    - `GET /api/health` with the loopback-only Ollama probe (timeout at most 2 seconds, never fails the endpoint) and all required fields.
    - `GET /api/packages` with structure validation through the existing package discovery, data-derived `name`, `csi_division`, `description`, `bim_revisions`, `quote_count`, `has_gold_oracle` and `provenance_files`.
    - `GET /api/packages/{package_id}/provenance` with the CWICR and dataset contract summaries, the artifact inventory (relative paths, size, SHA-256, role), and provenance metadata including the derived-rate notice, the synthetic-vendor disclosure and the OEM unverified-family count.
    - `INVALID_PACKAGE_NAME` (400) and `PACKAGE_NOT_FOUND` (404); never join user input to a filesystem path.
    - _Requirements: 11.1, 11.2, 11.3, 11.4, 11.5, 11.6, 11.7, 11.8, 11.9, 11.10, 11.11, 11.12_

  - [x] 5.3 Implement the pipeline execution service and `POST /api/pipeline/run`
    - Validate package, mode and backend; resolve `llm_backend` from the request or `get_configured_backend`; build settings with the requested mode (strict forced on for `airgapped`); require `GEMINI_API_KEY` for live cloud and hybrid runs and set `HF_HUB_OFFLINE=1` for them.
    - Hold one `asyncio.Lock` around the run; call `run_procurement_pipeline` with a fresh `HcailAuditTrail`, the explicit backend and `monotonic` timing.
    - Persist through `RunStore.create_run`, verify the chain, and return `run_id`, `gate_status`, `audit_chain_valid`, `result`, `summary`, `audit_trail` and the run metadata.
    - Because the adapter swallows `InferenceBackendError` (task 1.1 finding), run a loopback Ollama preflight (or Gemini key check) before any live run and return 503 `LLM_BACKEND_UNAVAILABLE` when it fails; also map any `InferenceBackendError` that does escape. Map `AirGapViolationError` to 403, `PipelineInputError` to 409, `PipelineStageError` to 500, and configuration errors to 500, all sanitized.
    - _Requirements: 12.1, 12.2, 12.3, 12.4, 12.5, 12.6, 12.7, 12.8, 12.9, 12.10, 12.11_

  - [x] 5.4 Implement `POST /api/pipeline/run/stream`
    - Share the execution service with task 5.3 and bridge the two Pipeline observers to an `asyncio.Queue` that a `StreamingResponse` drains as `id`, `event` and one-line `data` frames.
    - Emit `stage_started`, `stage_completed` (stage, status, `elapsed_ms`, `procurement_status`, `verdict_summary`, `reason`), `pipeline_completed` (after persistence) and `pipeline_error` (sanitized), then close the stream.
    - Return normal HTTP errors for invalid requests before the stream opens.
    - Cancel the Pipeline task and persist nothing when the client disconnects; log the disconnect.
    - Do not synthesize any event and do not replay events.
    - _Requirements: 13.1, 13.2, 13.3, 13.4, 13.5, 13.6, 13.7, 13.8, 13.9, 13.10, 13.11, 13.12_

  - [x] 5.5 Implement run history, retrieval, decision, audit trail and benchmark endpoints
    - `GET /api/runs` (newest first, `package_id`, `gate_status`, `limit`), `GET /api/runs/{run_id}`, `GET /api/runs/{run_id}/audit-trail` with the real verification result.
    - `POST /api/runs/{run_id}/hcail-decision` with reviewer (1 to 128) and notes (1 to 2000) validation after stripping, the machine-actor rejection, the state machine, the 404, 409 and 422 mappings, and a response with the updated status, the unchanged machine recommendation, the human decision and the audit trail.
    - `GET /api/benchmarks` serving `benchmarks/results.json` with `available: true`, or `{"available": false, "metrics": []}` when absent; never generate results.
    - `POST /api/runs/{run_id}/authorize` with `{authorizer, notes}` validation (1 to 128 and 1 to 2000 after stripping, machine actor rejected), 404, 409 and 422 mappings, response with `authorization_state`, the audit trail and `audit_chain_valid`; include `authorization_state` in run responses.
    - _Requirements: 14.1, 14.2, 14.3, 14.4, 14.5, 14.6, 14.7, 14.8, 15.1, 15.2, 15.3, 15.4, 15.5, 15.6, 15.7, 15.8, 15.9, 15.10, 15.11, 15.12, 15.13, 15.14, 15.15_

  - [x] 5.6 Mount FastMCP and implement `main`
    - Mount the existing `server.mcp` using the mount form confirmed in task 1.1 so the client URL is `/mcp`; add no tool and no human-decision route to MCP.
    - `main(argv)` with `--host` (env `AEGIS_API_HOST`, default `127.0.0.1`), `--port` (env `AEGIS_API_PORT`, default 8000) and `--allow-remote`, reusing `server._check_http_bind` and `EXIT_BIND_REFUSED`; configure stderr logging with the existing redaction filter; start uvicorn.
    - Verify that `uv run aegis-api --help` and `uv run aegis-mcp --help` both work.
    - _Requirements: 10.2, 10.3, 10.7, 10.8, 10.12, 16.1, 16.2, 16.3, 16.4, 16.7_

  - [x] 5.7 Write `tests/test_api.py`
    - Health including Ollama offline and a non-loopback Ollama host; packages including a copied temporary package that appears without code changes, and an invalid directory that is omitted; provenance for both packages, path traversal strings, unknown package.
    - Pipeline run for both packages: gate decisions match the Spec 2 demo (`RECOMMEND_AWARD` for Package A, `ESCALATE_MANUAL_CHECK` for Package B), audit chain valid, status `PENDING_HUMAN_REVIEW`; backend echo and `AEGIS_LLM_BACKEND` default; cloud live without a key returns 422; strict air-gap violation returns 403 using a synthetic `AirGapViolationError`; live backend failure returns 503 without fallback.
    - SSE: exact event sequence of six started and six completed events then `pipeline_completed`, stage names and order, `elapsed_ms` values, persisted run retrievable after the final event, error event sanitization, invalid request returns a normal HTTP error, disconnect persists nothing.
    - Runs list ordering and filters, run retrieval, 404s.
    - Decisions for all three values, 409 on finalized runs, repeated clarification then approve, 422 for blank reviewer, blank notes and machine actor id, machine recommendation unchanged, audit chain valid after each decision, tampered database detected and decisions refused with `AUDIT_CHAIN_INVALID`.
    - Persistence after re-instantiating the app on the same SQLite file.
    - Authorize: success after approval on a Package A run, 409 for pending, rejected, clarification, already authorized and non-award (Package B) runs, 422 validation, chain valid afterwards.
    - Benchmarks available and unavailable.
    - Security: no sentinel `GEMINI_API_KEY`, no absolute repository or temporary path, no traceback text in any response body or captured log; CORS defaults and invalid configuration; bind policy for `0.0.0.0` under strict mode.
    - _Requirements: 8.8, 9.7, 9.8, 10.5, 10.6, 10.7, 10.9, 10.10, 10.11, 11.1, 11.3, 11.4, 11.5, 11.6, 11.7, 11.8, 11.9, 12.1, 12.3, 12.4, 12.6, 12.7, 12.8, 13.2, 13.7, 13.8, 13.9, 14.1, 14.2, 14.4, 14.7, 15.3, 15.4, 15.5, 15.6, 15.8, 15.10_

  - [x] 5.8 Write `tests/test_streamable_http_mcp.py`
    - Start the real app (MCP mounted) under uvicorn on an ephemeral loopback port in a background thread, with strict air-gap environment and a temporary run store.
    - Using the installed MCP client and the FastMCP client over Streamable HTTP: complete initialization, assert `list_tools` returns exactly the five tool names with schemas equal to the in-process `Client(server.mcp)` listing, call `run_procurement_pipeline` for each package and compare the shape with the Spec 2 result model, and assert no tool name mentions a human decision or approval.
    - Confirm the same server also answers `GET /api/health`.
    - Confirm `main(["--host", "0.0.0.0"])` exits with status 3 under strict mode, and `create_app(mount_mcp=False)` serves no `/mcp`.
    - Stop the server cleanly and assert the session manager shut down.
    - _Requirements: 10.7, 10.12, 16.1, 16.2, 16.4, 16.5, 16.6, 16.7, 20.3_

- [x] 6. Checkpoint: Wave 3
  - Run `uv run pytest tests/test_api.py tests/test_streamable_http_mcp.py tests/test_run_store.py tests/test_mcp_contracts.py tests/test_pipeline.py -q` and confirm all pass.
  - Run the full suite once and confirm earlier behavior is intact.
  - Inspect `api.py` for duplicated pipeline logic, absolute path leaks and package literals.
  - Ask the user if questions arise.

- [x] 7. Wave 4: ARCHER benchmark scoring core
  - [x] 7.1 Implement the Union Accuracy engine in `benchmarks/scoring.py`
    - Generic `union_accuracy(pred, gold, matcher)` returning matched, missing, spurious, mismatched, numerator, denominator and accuracy.
    - The empty-set policy (vacuous 1.0, excluded from the micro aggregate), micro and macro overall scores, and a `ScoringConfig` with the documented tolerances (0.01 USD, 1e-6 compliance value).
    - Document the empty-set behavior in the module docstring.
    - _Requirements: 2.1, 2.2, 2.3, 2.4, 2.5, 2.6, 2.7, 2.8, 2.9, 2.10_

  - [x] 7.2 Implement the five dimension extractors
    - Compliance, bid (line status, plug, landed cost), schedule (single milestone forecast, equivalents), prequal and governance, each returning prediction and gold maps with the real keys from the design table.
    - Read `ld_milestone_node_id` from the package's `schedule_cpm.json`; never sum LD across nodes.
    - Apply subset scoring to `citation_doc_ids` and reuse the comparison fields identified in task 1.1.
    - Score governance from `run.gate` only; never read run-store human decisions.
    - Load the Gold_Oracle in this module only.
    - _Requirements: 3.1, 3.2, 3.3, 3.4, 3.5, 3.6, 3.7, 3.8, 3.9, 3.10, 3.11, 3.12, 3.13, 3.14_

  - [x] 7.3 Implement calibration and hallucination metrics
    - Per-verdict precision and recall for `FAIL`, `ALERT` and `MANUAL_CHECK` with null-plus-reason for zero denominators, and the five-state verdict distribution.
    - Hallucination count, verified and total citation counts and rate from `run.validation.citation_results` and `invalid_results`; no citation logic of its own.
    - _Requirements: 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 4.7_

  - [x] 7.4 Implement the Pareto calculator in `benchmarks/pareto.py`
    - `dominates` and `pareto_frontier` over (accuracy maximize, cost minimize, latency minimize), with `optimal`, `dominated` (plus dominators) and `excluded` (skipped, missing or non-finite metrics, mixed backends).
    - _Requirements: 6.1, 6.2, 6.3, 6.4, 6.5, 6.6, 6.7_

- [x] 8. Wave 4: ARCHER profiles, harness and artifacts
  - [x] 8.1 Implement the baselines in `benchmarks/baselines.py`
    - `deterministic_naive`: raw quote totals and base-spec text only, printed `$` amounts read as priced (including `$0.00 (Included)`), blank, excluded and TBD cells omitted, no RFI, diff, CWICR, Monte Carlo, Validator, specialist, solver or model call; tagged `deterministic_test`.
    - Live naive baseline: one unguided prompt over raw concatenated PDF text to loopback Ollama under the air-gap guard, parsed into the same prediction maps; no diffing, precedence, Z3, CWICR, Monte Carlo or Validator inside the baseline.
    - _Requirements: 5.4, 5.5, 5.6, 5.7_

  - [x] 8.2 Implement profiles and modeled assumptions in `benchmarks/profiles.py`
    - The four profile definitions with their modes, models and settings (deterministic cloud and hybrid runs keep strict mode on; live cloud runs set `HF_HUB_OFFLINE=1`).
    - `benchmarks/modeled_assumptions.json` with modeled token counts, modeled prices per 1M tokens and modeled latency, each with a `basis` and `as_of` statement that they are assumptions and not billing data.
    - Modeled hybrid escalation count derived from the run's ALERT, MANUAL_CHECK and unresolved bid items.
    - Live skip rules: `GEMINI_API_KEY not configured` for the cloud and hybrid profiles, an explicit reason when Ollama or a model is missing; never substitute deterministic output.
    - Cost and latency basis tags (`modeled` or `measured`) and cost status handling.
    - _Requirements: 5.1, 5.3, 5.8, 5.9, 5.10, 5.11, 5.12, 5.13_

  - [x] 8.3 Implement `benchmarks/eval_archer.py` and `benchmarks/report.py`
    - CLI options and exit codes from the design; package discovery through `server.discover_package_names`; dataset and Gold_Oracle checks; per-package and aggregate metrics; `ArcherBenchmarkMetrics` records built through the frozen model.
    - `results.json` with `schema_version`, `generated_at`, `execution_backend`, `hardware_info` (no hostname or username), `scoring_config`, profiles, the flat `metrics` list, `pareto_frontier`, `results_digest` and the synthetic-and-modeled data notice.
    - `BENCHMARK_REPORT.md` generated from the same result object with all sections required by Requirement 7.4 and the skipped-profile reasons.
    - _Requirements: 5.2, 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 7.7, 7.8, 7.9_

  - [x] 8.4 Generate the deterministic benchmark artifacts
    - Run `uv run python benchmarks/eval_archer.py --backend deterministic_test` and inspect `benchmarks/results.json` and `benchmarks/BENCHMARK_REPORT.md` for both packages.
    - Run it a second time and confirm `results_digest` is unchanged.
    - Confirm the full pipeline profiles score above `naive_single_prompt` on both packages and that no figure is presented as a real-world measurement.
    - _Requirements: 5.2, 7.2, 7.4, 7.5, 7.6_

  - [x] 8.5 Write `tests/test_benchmark.py`
    - Exact match returns 1.0; one omission, one spurious element and one wrong value each lower the score by the expected fraction on a hand-built fixture; empty-set behavior at dimension and overall level.
    - Extra valid citation documents are not penalized; a missing required citation document is penalized.
    - Contractual LD uses only `{vendor_id}::{ld_milestone_node_id}`: a fixture whose other nodes carry large LD exposure gives the same result as one where they are zero.
    - Included-zero versus missing price are scored as different statuses; landed cost tolerance edges at 0.01 USD.
    - Governance ignores a recorded human decision.
    - Calibration arithmetic on a fixture, including a null-with-reason case; hallucination counts from a pipeline run with an injected invalid citation using the real Validator Service.
    - Pareto cases: strict domination, ties, incomparable profiles, skipped and missing-metric exclusion, mixed-backend refusal, per-package and aggregate.
    - Deterministic benchmark run: both packages scored, four profiles present, `results_digest` identical across two runs, records validate as `ArcherBenchmarkMetrics`, backend tags correct, a live-backend run with no key marks the cloud profiles `skipped` with the exact reason and no substituted result, modeled cost labeled `modeled`.
    - Static checks: no package, vendor or document literal in `benchmarks/`; no `sum(` over forecast exposure in `scoring.py`.
    - _Requirements: 2.1, 2.2, 2.3, 2.4, 2.7, 2.8, 2.9, 3.3, 3.4, 3.6, 3.7, 3.11, 3.12, 3.13, 3.14, 4.2, 4.4, 4.5, 4.6, 5.2, 5.3, 5.9, 5.10, 5.11, 5.12, 6.2, 6.3, 6.4, 6.5, 6.6, 6.7, 7.3, 7.5, 7.8, 1.8_

- [x] 9. Checkpoint: Wave 4
  - Run `uv run pytest tests/test_benchmark.py tests/test_pipeline.py tests/test_datasets.py -q` and confirm all pass.
  - Re-run the deterministic benchmark and confirm the artifacts are unchanged.
  - Inspect `benchmarks/` for any citation validation of its own or any hardcoded Gemini price presented as billing.
  - Ask the user if questions arise.

- [x] 10. Wave 5: Air-gapped deployment and diagnostics
  - [x] 10.1 Create `run_airgapped.sh`
    - Executable bit set, `set -euo pipefail`, `--backend`, `--port`, `--skip-benchmark`, `--help`.
    - Export the three environment variables, `HF_HUB_OFFLINE=1`, and unset `GEMINI_API_KEY`; print the selected backend; check Python, `uv` and that `aegis_procure` imports, otherwise print preparation instructions and exit without downloading; verify and validate both datasets with the existing generator (`--validate-only`, and the no-argument run when missing); probe `127.0.0.1:11434/api/tags` and verify both models for `live`, failing fast with `ollama pull` commands; run the benchmark unless skipped (`deterministic_test` backend, or only the two local profiles for `live`); start `aegis-api` on `127.0.0.1`; print the REST, health, docs and MCP URLs.
    - Never switch backends and never bind a non-loopback host.
    - _Requirements: 17.1, 17.2, 17.3, 17.4, 17.5, 17.6, 17.7, 17.8, 17.9, 17.10, 17.11, 17.12_

  - [x] 10.2 Create `Dockerfile` and `docker-compose.yml`
    - Slim Python 3.12 image pinned by tag, `uv` from a pinned image tag, `uv sync --frozen --no-dev`, non-root user, `HF_HUB_OFFLINE=1`, volumes for `data` and `benchmarks`, a comment separating offline runtime from online image construction.
    - Compose profile `airgapped`: strict environment, no credentials, `internal: true` network, loopback bind, no published port, persistent volumes. Compose profile `cloud`: `AEGIS_MODE=cloud`, `AEGIS_AIRGAP_STRICT=0`, `GEMINI_API_KEY` from the environment without a default, container bind with `--allow-remote`, port published to `127.0.0.1` only.
    - Comments for the Ollama loopback limitation, the port-publishing limitation and the Linux host-network override as an explicit non-default choice. Add a `.dockerignore` that excludes `.env`, `.venv`, caches and the run database.
    - _Requirements: 18.1, 18.2, 18.3, 18.4, 18.5, 18.6, 18.7, 18.8_

  - [x] 10.3 Create `scripts/verify_live_ollama.py`
    - Standalone CLI with `--package`; forces the strict air-gapped live environment; checks Ollama and both models; runs the real pipeline with a recording `httpx` transport passed through the pipeline `transport` argument to log model transitions and `keep_alive`; reports per-stage wall time, repair attempts, air-gap enforcement, Union Accuracy through `benchmarks.scoring`, and the final result.
    - Exit codes 0, 2, 3, 4 and 5; prints `LIVE_EXECUTION_OBSERVED: true` only when a real Ollama call was recorded; never substitutes deterministic output.
    - _Requirements: 19.1, 19.2, 19.3, 19.4, 19.5, 19.6, 19.7, 19.8_

  - [x] 10.4 Write `tests/test_deployment_artifacts.py`
    - `bash -n run_airgapped.sh`, executable bit, `--help` output, `--backend live` fails fast with `ollama pull` text when Ollama is not listening on the loopback test port or is absent, and `deterministic_test` does not need Ollama (use a stubbed `uv` and `aegis-api` on a temporary `PATH` so no server starts).
    - `verify_live_ollama.py` exit status 3 with no Ollama and guidance text; usage errors exit 2.
    - Static checks on the Dockerfile and compose file: no hardcoded key, strict variables on the air-gapped service, no `0.0.0.0` bind for it, `GEMINI_API_KEY` only as `${GEMINI_API_KEY}` style pass-through, `.env` ignored. Run `docker compose config` only when Docker is installed and otherwise report explicitly that it was not run.
    - _Requirements: 17.1, 17.5, 17.9, 17.10, 18.2, 18.3, 18.4, 18.5, 19.4, 20.9_

- [x] 11. Checkpoint: Wave 5
  - Run `uv run pytest tests/test_deployment_artifacts.py -q` and the earlier Spec 3 tests.
  - Run `./run_airgapped.sh --backend deterministic_test --skip-benchmark` in a terminal, confirm the printed URLs and that `GET /api/health` answers, then stop it. Do not leave a server running.
  - If Docker is available, run `docker compose config`; do not claim image build or air-gap container execution unless they were actually run.
  - Ask the user if questions arise.

- [x] 12. Wave 6: Integration, regression and handoff
  - [x] 12.1 Write `tests/test_spec3_boundaries.py`
    - AST scan: no LLM SDK import in `solvers/`, `ingestion/`, `api.py`, `run_store.py`; no package, vendor or document literals in `api.py`, `run_store.py`, `benchmarks/`; no `sum(` over forecasts in `scoring.py`; the MCP tool name set equals the five Spec 2 names; no `hcail`, `approve`, `authorize` or `decision` tool is registered on `server.mcp`.
    - Frozen_Paths guard: `git diff --quiet HEAD -- <Frozen_Paths>` equivalent check that skips with an explicit message when not in a Git checkout.
    - _Requirements: 1.1, 1.7, 1.8, 1.9, 10.12, 16.2, 20.8_

  - [x] 12.2 Run the final verification gate and fix every failure
    - `uv sync` (skip downloads when the environment is already prepared and offline).
    - `uv run python benchmarks/eval_archer.py --backend deterministic_test`; verify the Package A and Package B results, `results.json` and the report.
    - `uv run pytest tests/ -v` and record the actual total (658 plus Spec 3 tests).
    - `AEGIS_MODE=airgapped AEGIS_AIRGAP_STRICT=1 AEGIS_LLM_BACKEND=deterministic_test uv run pytest tests/ -q`.
    - `uv run ruff check .` and `uv run ruff format --check .`.
    - `git diff --stat HEAD` on the Frozen_Paths, and confirm the five MCP tools and their schemas are unchanged.
    - Record what was not executed (live Ollama, live Gemini, Docker build and container air-gap run) unless it was actually run.
    - _Requirements: 20.5, 20.6, 20.7, 20.8, 20.9, 1.3_

  - [x] 12.3 Write the Handoff_Document `.kiro/specs/03-archer-benchmark-and-api/IMPLEMENTATION_SUMMARY.md`
    - Every REST endpoint with exact request and response JSON, field names, types, enums, error format and status codes; the SSE contract with exact payloads and stage ids; the `results.json` structure and `ArcherBenchmarkMetrics` records with profile and package ids, skipped behavior and Pareto metadata; the H-CAIL states, decision schemas, audit trail structure and transition rules; the deployment contract (script options, startup commands, host, port, URLs, environment variables).
    - Provenance notes: synthetic vendor records, derived `AEGIS-CWICR-*` planning rates, unverified OEM attributes staying `MANUAL_CHECK`, deterministic versus live measurements, modeled versus measured cost and latency.
    - The additive Spec 2 changes with justification, unresolved dependencies (reviewer authentication, final authorization, Docker loopback limits), the verified versus unverified environments, and the final test counts and Ruff results from task 12.2.
    - _Requirements: 21.1, 21.2, 21.3, 21.4, 21.5, 21.6, 21.7, 21.8, 21.9, 21.10, 15.11_

- [x] 13. Final checkpoint
  - Confirm all tests pass, the Handoff_Document is complete, and the final report separates deterministic-test verification, live local-model verification, cloud-model verification and deployment verification.
  - Do not start Spec 4. Wait for the user's approval.

## Notes

- All tasks are required. There are no optional tasks and no property-based test tasks.
- Checkpoint tasks (2, 4, 6, 9, 11, 13) are verification gates, not coding work.
- Spec 2 file changes are limited to tasks 1.2 and 1.3 and must stay additive.
- Live Ollama, live Gemini and real Docker air-gap runs are reported only if they were actually executed.
- The React Control Tower belongs to Spec 4 and is not part of this plan.

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1"] },
    { "id": 1, "tasks": ["1.2", "1.3", "1.4"] },
    { "id": 2, "tasks": ["1.5"] },
    { "id": 3, "tasks": ["2"] },
    { "id": 4, "tasks": ["3.1"] },
    { "id": 5, "tasks": ["3.2"] },
    { "id": 6, "tasks": ["3.3"] },
    { "id": 7, "tasks": ["3.4"] },
    { "id": 8, "tasks": ["3.5"] },
    { "id": 9, "tasks": ["4"] },
    { "id": 10, "tasks": ["5.1"] },
    { "id": 11, "tasks": ["5.2", "5.3", "5.5", "5.6"] },
    { "id": 12, "tasks": ["5.4"] },
    { "id": 13, "tasks": ["5.7", "5.8"] },
    { "id": 14, "tasks": ["6"] },
    { "id": 15, "tasks": ["7.1"] },
    { "id": 16, "tasks": ["7.2", "7.3", "7.4"] },
    { "id": 17, "tasks": ["8.1", "8.2"] },
    { "id": 18, "tasks": ["8.3"] },
    { "id": 19, "tasks": ["8.4", "8.5"] },
    { "id": 20, "tasks": ["9"] },
    { "id": 21, "tasks": ["10.1", "10.2", "10.3"] },
    { "id": 22, "tasks": ["10.4"] },
    { "id": 23, "tasks": ["11"] },
    { "id": 24, "tasks": ["12.1"] },
    { "id": 25, "tasks": ["12.2"] },
    { "id": 26, "tasks": ["12.3"] },
    { "id": 27, "tasks": ["13"] }
  ]
}
```
