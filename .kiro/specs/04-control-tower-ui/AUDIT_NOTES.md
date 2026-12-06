# Spec 4 Task 1.2: Spec 3 Re-Inspection Notes

Read-only re-inspection. No server started, no `llm_backend: "live"` request sent, no backend file modified. Git state at inspection: HEAD `c73ba42`, only untracked path is `.kiro/specs/04-control-tower-ui/`; `ui/` holds only `.gitkeep`.

Sources read: `.kiro/steering/aegis-architecture.md`, Spec 1/2/3 `IMPLEMENTATION_SUMMARY.md` (Spec 3 in full), `contracts.py`, `api.py` (routes, error handlers, SSE generator), `run_store.py` (decision, authorization, status derivation), `services/hcail_gate.py` (`_reviews`, `record_final_authorization`), `pipeline.py` (observer hook, per the Spec 3 summary), `benchmarks/results.json` (parsed structure).

## Verdict

**No BLOCKER.** The design's audit table matches the source. Items below are UI handling notes or corrections to wording in the design; none needs a backend change.

Classification key: V = Verified in source this session; S = Documented in Spec 3 summary only, not re-verified; N = Non-blocking limitation.

## 1. Route list (V)

`@router.*` decorators in `api.py` (prefix `/api`):

| Method | Path | Line |
|---|---|---|
| GET | `/health` | 658 |
| GET | `/packages` | 711 |
| GET | `/packages/{package_id}/provenance` | 788 |
| POST | `/pipeline/run` | 1060 |
| POST | `/pipeline/run/stream` | 1213 |
| GET | `/runs` (query: `package_id`, `gate_status`, `limit` 1 to 500, default 100) | 1380 |
| GET | `/runs/{run_id}` | 1394 |
| GET | `/runs/{run_id}/audit-trail` | 1400 |
| POST | `/runs/{run_id}/hcail-decision` | 1408 |
| POST | `/runs/{run_id}/authorize` | 1418 |
| GET | `/benchmarks` | 1453 |

Eleven routes, matching the design's API client list. `/mcp` is a separate mount; the UI does not use it.

## 2. SSE payloads (V from `_stream_pipeline_events`, lines 1106 to 1210)

- Frame: `id: <n>\nevent: <name>\ndata: <compact JSON>\n\n`. `id` counts from 1 per stream. `data.type` equals `event`.
- `stage_started`: `type, run_id, stage, sequence_no, total_stages (6), timestamp`.
- `stage_completed`: `type, run_id, stage, sequence_no, status, elapsed_ms (null if SKIPPED), procurement_status, verdict_summary, reason`.
- `pipeline_completed`: `type, run_id, gate_status, recommended_action, recommended_vendor_id, audit_chain_valid, result, summary`.
- `pipeline_error`: `type, run_id, code, message, stage` (stage is the last started stage or null). Built by `_error_event` (line 1090).
- Stream ends right after `pipeline_completed` or `pipeline_error`. HTTP status stays 200.
- Clean run: 13 frames, six stage pairs then `pipeline_completed`.

UI handling notes (N, not mismatches):
1. A `SKIPPED` stage emits `stage_completed` with no `stage_started`. The stepper reducer must accept a completion for a stage never seen as running. The design's dedupe key `(type, stage)` is compatible.
2. After a non-recoverable stage failure the order is: `stage_completed` (`EXECUTION_FAILED`), `stage_completed` (`SKIPPED`) per later stage, then `pipeline_error` (`PIPELINE_STAGE_FAILED`). The design rule "pipeline_error sets stage Failed for `stage`" should not overwrite an already `SKIPPED` later stage or a completed one with a different status; apply it only to the named stage.
3. `AIRGAP_VIOLATION` (403) and `PIPELINE_INPUT_MISSING` (409) raised inside the pipeline arrive as an in-stream `pipeline_error` with no preceding `stage_completed`, not as an HTTP error. The design's error table lists 403 as HTTP only. The UI must render the same error card for both paths (HTTP body and `pipeline_error` event).
4. `verdict_summary` keys are flat strings such as `verdict:FAIL`, plus stage-specific counts (hcail_gate: `decision`, `requires_human_approval`, `package_findings`; validator: `is_valid` boolean). The type should be `Record<string, string | number | boolean>`.
5. Skipped or failed stage `verdict_summary` content was never observed (S). Render defensively.
6. `pipeline_completed` is emitted only after the run is persisted, so `GET /api/runs/{run_id}` works immediately.

## 3. Error codes (V in `api.py`)

Standard body `{"error": {"code", "message", "request_id"}}`; request id also in `X-Request-ID`.

| HTTP | Code | Source |
|---|---|---|
| 400 | `INVALID_PACKAGE_NAME` | api.py:777 |
| 403 | `AIRGAP_VIOLATION` | api.py:917 |
| 404 | `PACKAGE_NOT_FOUND`, `RUN_NOT_FOUND`, `NOT_FOUND` | api.py:784, 1284/1289, `_HTTP_CODES` 396 |
| 405 | `METHOD_NOT_ALLOWED` | `_HTTP_CODES` 396 |
| 409 | `INVALID_GATE_TRANSITION`, `AUDIT_CHAIN_INVALID`, `PIPELINE_INPUT_MISSING` | api.py:1291, 1294, 921 |
| 422 | `VALIDATION_ERROR`, `CLOUD_NOT_CONFIGURED` | api.py:393, 855 |
| 500 | `PIPELINE_STAGE_FAILED`, `CONFIGURATION_ERROR`, `INTERNAL_ERROR` | api.py:923, 842/895/927, 413 |
| 503 | `LLM_BACKEND_UNAVAILABLE`, `RUN_STORE_UNAVAILABLE` | api.py:865/872/919, 925/1300 |
| other | `HTTP_<status>` | api.py:401 |

The design's error table covers all of these except `METHOD_NOT_ALLOWED`, `PACKAGE_NOT_FOUND`, `CONFIGURATION_ERROR`, `INTERNAL_ERROR`, `PIPELINE_STAGE_FAILED` and `PIPELINE_INPUT_MISSING` by name. The generic "show code, message, request_id" card covers them; add `PIPELINE_INPUT_MISSING` and `PIPELINE_STAGE_FAILED` to the typed code union.

A non-UUID `run_id` returns 404 `RUN_NOT_FOUND`, not 422 (S).

## 4. H-CAIL transitions (V in `run_store.py` and `hcail_gate.py`)

- `derive_gate_status` (run_store.py ~1020): last review event decides. Approval or final authorization gives `APPROVED`; rejection gives `REJECTED`; clarification gives `CLARIFICATION_REQUESTED`; none gives `PENDING_HUMAN_REVIEW`.
- `apply_human_decision` (~565): `APPROVED` and `REJECTED` refuse any further decision with `InvalidTransitionError` (409). `CLARIFICATION_REQUESTED` may be reviewed again, including another `REQUEST_CLARIFICATION`.
- `apply_final_authorization` (~641): requires `RECOMMEND_AWARD` with a vendor and `gate_status` `APPROVED`; once only.
- `authorization_state` derives from events: `MACHINE_RECOMMENDATION`, `HUMAN_APPROVED`, `HUMAN_REJECTED`, `FINAL_AUTHORIZED`. A clarification request changes nothing.

Design correction (wording only): the design's state diagram does not show `ClarificationRequested -> ClarificationRequested` (repeat clarification, 200). The panel must not disable `REQUEST_CLARIFICATION` while in that state. The panel's rule "refetch after every POST and render server state" already covers this.

An approved `HOLD_FOR_CLARIFICATION` or `ESCALATE_MANUAL_CHECK` run can be approved, but `authorize` returns 409. The design's Step 3 gating (only render for `RECOMMEND_AWARD` with vendor) is consistent.

## 5. The four deviations

| # | Topic | Result |
|---|---|---|
| 1 | Authorizer notes not in hash | V. `record_final_authorization(trail, outcome, *, authorizer_id, now)` has no note parameter; payload is `authorized_vendor_id` and `approval_entry_id` only. `FINAL_AUTHORIZATION` event `notes` is `""`. Notes live in `human_decision.final_authorization.notes`. N: label "Stored outside the hash chain". |
| 2 | Clarification event and `_reviews` | V. `HUMAN_CLARIFICATION_REQUEST` exists in `AuditEntryKind` (hcail_gate.py:128); `_reviews` excludes it (1008 to 1014); run_store maps it to `CLARIFICATION_REQUESTED`. Does not consume the single review. Intentional. |
| 3 | Unknown paths | V (source: `_HTTP_CODES`, `_handle_http_exception`; design records a runtime 404 check). Standard body with `NOT_FOUND`. Spec 3 summary 9.13 notes unknown non-`/api` paths hit the MCP mount gate and still return the standard body, except `/mcp` and `/.well-known/*`. |
| 4 | Graceful shutdown and preflight | Implemented, not fully runtime-verified (N). `timeout_graceful_shutdown=30` at api.py:1654. SIGTERM during an in-flight run is unproven (Spec 3 limitation 11). CORS preflight and `AEGIS_PREFLIGHT_ONLY=1` not run here. Re-check in the Spec 4 verification gate. |

## 6. Contract gaps the design lists (all V against `contracts.py`)

- `ProcurementPipelineResult` fields: `pipeline_id, package_id, compliance_report, bid_leveling_report, schedule_risk_report, prequalification_report, validation_report, gate_decision, provenance, telemetry, completed_at`. No `BimDiffDelta` list. `grep BimDiffDelta api.py pipeline.py` finds nothing. Confirmed gap.
- `ClauseAuditResult`: `requirement_id, verdict, required_value, claimed_value, unit_normalized, citations, rationale`. No vendor, no authority field. Confirmed. `required_value` is `str | float | bool | list[str]`; `claimed_value` is `str | float | bool | None`.
- `OemEquivalentMatch`: `original_requirement_id, candidate_oem_sku, candidate_description, match_confidence (0 to 1), citation`. No verification field. The `MANUAL_CHECK: ` prefix constant is `OEM_MANUAL_CHECK_PREFIX` in `risk_equivalents_agent.py:168`. Confirmed.
- `LeadTimeForecast`: `node_id, p50_weeks, p80_weeks, p95_weeks, slip_probability, expected_slip_days_p80 (can be negative), ld_exposure_usd, risk_drivers`. The design mentions `p50_weeks`, `p80_weeks`, `p95_weeks`, `ld_exposure_usd`, `risk_drivers`; add `slip_probability` and the negative-slip case to the type notes.
- `ArcherBenchmarkMetrics`: `union_accuracy, hallucination_rate, avg_latency_ms, avg_cost_usd`.

## 7. `benchmarks/results.json` structure (V, parsed)

Top-level keys: `benchmark_notice, execution_backend, generated_at, hardware_info, metrics, packages, pareto_frontier, profiles, results_digest, schema_version, scoring_config`. `GET /api/benchmarks` adds `available: true`.

- `schema_version` 1; `execution_backend` `deterministic_test`; `generated_at` `2026-12-06T11:10:52Z`; `results_digest` `86be69a15ed40f0296e8b48fec237eb57663111a1d95e3d6d77e329aecde7b61`.
- `packages`: `package_a_switchgear`, `package_b_chiller_ood`.
- `profiles` (4, all `executed`, `cost_basis` and `latency_basis` `modeled`): `naive_single_prompt` (`cost_status` `zero_local`), `aegis_airgapped_local` (`zero_local`), `aegis_cloud_frontier` (`computed`), `aegis_hybrid_pareto` (`computed`, extra `modeled_escalation_count`).
- Profile keys: `profile_id, description, execution_backend, status, skipped_reason, models, cost_basis, latency_basis, cost_status, aggregate, per_package`. `aggregate` and each `per_package[pkg]` hold `metrics, per_dimension_breakdown, verdict_calibration, hallucination, cost_status`.
- `per_dimension_breakdown.per_dimension.<dim>` has `accuracy, numerator, denominator, vacuous`. Inside `per_package` it also has `matched, missing, spurious, mismatched`. Dimensions: `compliance, bid, schedule, prequal, governance`.
- `metrics[]`: 12 rows (4 profiles x 2 packages + aggregate), each `{profile_id, package_id, metrics{avg_cost_usd, avg_latency_ms, hallucination_rate, union_accuracy}}`.
- Values: naive aggregate `union_accuracy` 0.2933 (A 0.2927, B 0.2941), latency 800, cost 0; airgapped 1.0 / 157500 ms / $0; cloud 1.0 / 33500 ms / $0.0637; hybrid 1.0 / 167500 ms / $0.02. Hallucination rate 0.0 everywhere.
- `pareto_frontier.aggregate`: `optimal` = `aegis_airgapped_local`, `aegis_cloud_frontier`, `naive_single_prompt`; `dominated` = `{aegis_hybrid_pareto: [aegis_airgapped_local]}`; `excluded` = `{}`. `per_package` has the same shape for both packages.

UI handling notes:
1. Benchmark figures are modeled, not measured; the view must show `benchmark_notice`, `cost_basis`, `latency_basis`, and `execution_backend`.
2. The naive profile's `hallucination_rate` 0.0 is a placeholder (`rate_basis` `not_applicable_*`). Do not present it as measured. The chart should read `hallucination.rate_basis` or footnote it.
3. All `aegis_*` profiles score 1.0 by construction in deterministic mode; the Pareto view must not read as a model-quality comparison.
4. `aggregate: null` and `per_package: {}` for skipped profiles, and `available: false` payloads, must render empty states (design already covers this).

## 8. Other checks

- Steering invariants relevant to the UI are consistent with the design: five-state verdict set, H-CAIL human authorization for `MANUAL_CHECK`/`ALERT`/award, no LLM award. The steering file lists UI components under `ui/src/components/` (`PipelineStepper`, `BimComplianceView`, `BidLevelingMatrix`, `ScheduleRiskPanel`, `HcailGateModal`, `ParetoBenchmarkView`). The design uses `HcailGatePanel` instead of `HcailGateModal` and adds extra files; the design's scope note covers the extras but not this rename. Low impact: keep the design name or add a `HcailGateModal` for the authorize confirmation step.
- Steering says UI precedence rule `RFI > Addendum > BIM Rev B > Base Spec` is policy, not response data. The design already renders it as a static note.
- Default CORS origins `http://localhost:5173` and `http://127.0.0.1:5173` (api.py:112). The Vite proxy avoids CORS in development anyway.
- Spec 3 summary section 10 confirms no frontend integration was ever tested; Spec 4 smoke script must cover it.

## 9. Not re-verified in this task

- Runtime behavior (no server was started): SSE `hcail_gate` and `pipeline_completed` frames on a live stream, 503 path, preflight script, CORS preflight, SIGTERM during a run. The Spec 4 smoke test and verification gate cover these.
- Full test suite (932 tests) not re-run.

## 10. Blockers

None.
