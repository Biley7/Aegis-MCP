# Design Document: AEGIS-PROCURE Enterprise Control Tower (Spec 4)

## Overview

Spec 4 adds the `ui/` frontend and the final root `README.md`. It consumes the frozen Spec 3 FastAPI control plane (`src/aegis_procure/api.py`) and renders the frozen Spec 1 contracts (`contracts.py`). It adds no backend code, no solver logic, and no procurement arithmetic. The UI is a read/act surface: the machine recommends, humans review and authorize, and every figure shown comes from a backend response.

### Key decisions

| Decision | Choice | Reason |
|---|---|---|
| Backend access | Real `/api/*` routes only, through a Vite dev proxy to `127.0.0.1:8000` | Same origin, no CORS dependency in development. |
| Pipeline progress | `fetch` + `ReadableStream` SSE parser against `POST /api/pipeline/run/stream` | `EventSource` cannot POST a body. |
| State | One `useReducer` store in a React context | The app has one run, one selection, one connection state. No Redux/Zustand needed. |
| Preview mode | Fixtures live in `lib/mockFallback.ts`, imported only by one data-source module | Fixtures can never reach the production API client. |
| Derived values | Display-only selection, sorting, grouping, formatting. No sums, deltas, percentages of procurement values | Epistemic firewall: arithmetic belongs to `solvers/`. |
| Tests | `npx tsc --noEmit`, `npm run build`, and a small Node smoke script against the real API | User excluded Vitest/Playwright and property tests. |
| Missing backend data | Explicit "not provided by backend" state | Never guess fields or fabricate success. |

## Spec 3 Readiness Audit (performed before design)

Sources read: steering file, Spec 1/2/3 implementation summaries (Spec 3 in full), `contracts.py`, `api.py` routes and error handling, `hcail_gate.py` (`record_final_authorization`, `_reviews`), `run_store.py` (clarification handling). Runtime checks ran against a throw-away API on port 8142 (deterministic backend, strict air-gap, temp SQLite file under `/tmp`). Git working tree was clean and `ui/` was empty before and after the audit.

### Integration checklist

| Item | Classification | Evidence |
|---|---|---|
| All required routes exist (`health`, `packages`, `provenance`, `pipeline/run`, `pipeline/run/stream`, `runs`, `runs/{id}`, `hcail-decision`, `authorize`, `audit-trail`, `benchmarks`) | Verified (source) | `@router.*` decorators in `api.py`; all match the expected table. No route differs from the prompt. |
| `GET /api/health`, `GET /api/benchmarks`, `POST /api/pipeline/run` (Package A, deterministic) | Verified (runtime) | HTTP 200; run took about 0.4 s; response keys match the Spec 3 summary. |
| SSE names, payloads, ordering | Verified (runtime, partial) | Package B stream showed `stage_started`/`stage_completed` ids 1 to 10 in fixed order with documented fields. The `hcail_gate` stage and `pipeline_completed` frames were not captured in this audit (output was truncated by my `head`); they are documented in Spec 3 §5 and re-verified in the Spec 4 smoke test. |
| Run persistence and retrieval | Implemented, partly runtime-verified | `POST /pipeline/run` returned `RunDetailOut`. Retrieval by id and history listing are covered by Spec 3 tests; the Spec 4 smoke test re-checks them. |
| Review and authorization are separate operations | Verified (source) | Two routes; `record_final_authorization` requires a prior `HUMAN_APPROVAL` and a `RECOMMEND_AWARD` with a vendor. |
| Audit-trail fields and chain flag | Documented, runtime-verification deferred | `AuditEventOut` fields and `audit_chain_valid` per Spec 3 §4.10. Payload is not exposed, so hashes cannot be recomputed client-side. |
| Benchmark and Pareto structure | Verified (runtime) | `available: true`, `execution_backend: deterministic_test`, four profiles `executed`. |
| Standard error body | Verified (runtime) | Unknown path returns `{"error":{"code":"NOT_FOUND",...,"request_id"}}` with 404. |
| `503 LLM_BACKEND_UNAVAILABLE` | Implemented, not runtime-verified | Not reproducible here: Ollama is reachable with both models, so the preflight passes (see blocker-check note below). |
| Deterministic backend executes Package A and B | Verified (runtime A, partial B) | A: full result. B: stages 1 to 5 streamed. |

### The four reported deviations

1. **Authorizer notes are not in the audit hash.** Verified in source: `record_final_authorization(trail, outcome, *, authorizer_id, now)` has no note parameter, and its payload holds only `authorized_vendor_id` and `approval_entry_id`. The `FINAL_AUTHORIZATION` event therefore has `notes: ""`, and the authorizer's notes live only in `human_decision.final_authorization.notes`. **Classification: non-blocking limitation.** UI obligation: label authorizer notes "Stored outside the hash chain" and never imply they are tamper-evident.
2. **`HUMAN_CLARIFICATION_REQUEST` and `_reviews` filter.** Verified in source: the new kind is excluded from `_reviews`, so a clarification request does not consume the single allowed review. `run_store` maps it to `gate_status = CLARIFICATION_REQUESTED`, and authorization stays blocked. This matches the governance contract (a clarification is neither approval nor rejection). **Classification: verified, intentional.**
3. **Unknown API paths.** Verified at runtime: `GET /api/nope` returned 404 and `GET /nothing` returned the standard `NOT_FOUND` body. **Classification: verified.**
4. **Graceful shutdown and preflight.** After sending SIGTERM to an API process that was handling a request, the process was gone within 35 s with no SIGKILL needed (the exact exit code and timing were not captured). The `AEGIS_PREFLIGHT_ONLY=1 ./run_airgapped.sh` path and CORS preflight response headers were not executed in this audit. **Classification: implemented but not fully runtime-verified; non-blocking.** The Spec 4 verification gate re-runs the preflight and an OPTIONS request.

### Contract gaps the UI must handle (non-blocking)

| Gap | Where it matters | UI behavior |
|---|---|---|
| `ProcurementPipelineResult` contains no `BimDiffDelta` list. No API route returns IFC diffs. | BIM diff view | Show Rev A and Rev B `ifc_bim` citations grouped by `ifc_guid` and property (`citation.section`, `citation.quote`). Show a notice that structured quantity/pset deltas are not exposed by the API. Never synthesize a delta. |
| `ClauseAuditResult` has no vendor field and no authority field. Real `requirement_id` values are `<subject>::<clause>` where subject is an IFC GUID or a vendor id. | Compliance matrix | Split `requirement_id` on the last `::` for display grouping (documented convention, observed in Package A). Authority appears only inside `rationale` text, shown verbatim. |
| No Z3 proof object. | Z3 summaries | Show `rationale` verbatim as the proof summary. |
| `OemEquivalentMatch` has no spec-diff or verification-status fields. Unverified attributes appear as a `MANUAL_CHECK:` prefix in `candidate_description` and in `citation.quote` (`verified:` / `unverified:` segments). | OEM cards | Display `candidate_description` and `citation.quote` verbatim. Treat a `MANUAL_CHECK:` prefix as a `MANUAL_CHECK` badge. `match_confidence` is shown as returned. |
| No savings, no overall confidence, no "avoided cost trap" field. | Executive summary | Show backend fields side by side (`base_quoted_total_usd`, `plug_cost_total_usd`, `revision_adjustment_total_usd`, `true_landed_cost_usd`). No delta is computed. The confidence slot reads "Not reported by backend" and shows validator status and `match_confidence` where it exists. |
| Document precedence `RFI > Addendum > BIM Rev B > Base Spec` is architectural policy, not data in the response. | BIM view | Render as a labeled static policy note ("Architecture rule"), not as run data. |
| `result.telemetry` has no specialist names; `summary.telemetry` does. | Telemetry strip | Use `summary.telemetry.pipeline` for models, tokens, cost status. |
| Reviewer and authorizer identities are unauthenticated. | H-CAIL panel | Fields are labeled "caller-asserted, not authenticated". |
| An API request with `llm_backend: "live"` starts a real local Ollama run whenever Ollama is reachable. | Backend selector | Selecting Live Local/Cloud shows a confirmation naming the consequence. A request is sent only on an explicit Run click. |

### Blocker decision

No critical integration blocker was found. Contracts needed by the UI are stable; the gaps above are disclosed in the UI and in the implementation summary.

**Audit incident (disclosed):** during the audit I sent one request with `llm_backend: "live"` to test the 503 path. Ollama was reachable, so the preflight passed and a real local pipeline run started against loopback Ollama. It hung past my 240 s timeout. I stopped the API process; it exited. Nothing was persisted (the temp database was deleted), nothing left the machine, and no result from it is used. This is the same behavior as the Spec 3 limitation 9.1 and is why the live selector needs a confirmation.

## Architecture

```mermaid
flowchart LR
  subgraph Browser["ui/ (React + TS + Vite)"]
    App --> Store["AppStore (useReducer)"]
    Store --> DS["dataSource.ts"]
    DS -->|backend reachable| API["lib/api.ts"]
    DS -->|backend offline only| MOCK["lib/mockFallback.ts"]
    Store --> SSE["lib/sse.ts + usePipelineRun"]
    App --> Views["Views: TopBar, Stepper, Summary, BIM, Bids, Schedule, H-CAIL, Benchmark, Provenance"]
  end
  API -->|"/api proxy"| FastAPI["Spec 3 FastAPI :8000"]
  SSE -->|"POST /api/pipeline/run/stream"| FastAPI
  FastAPI --> Pipeline["Deterministic 6-stage pipeline (frozen)"]
  FastAPI --> RunStore["SQLite run store + hash-chained audit"]
```

### Module layout (`ui/`)

```text
ui/
├── package.json, vite.config.ts, tsconfig.json, tsconfig.node.json
├── tailwind.config.ts, postcss.config.js, index.html
├── scripts/smoke-api.mjs            # Node 18+ fetch smoke test, no test framework
└── src/
    ├── main.tsx, App.tsx, index.css
    ├── types/contracts.ts           # mirrors contracts.py + API models + SSE + benchmark
    ├── lib/
    │   ├── api.ts                   # typed client, ApiError, request-id capture
    │   ├── sse.ts                   # fetch-stream SSE frame parser
    │   ├── mockFallback.ts          # preview fixtures (isolated)
    │   ├── dataSource.ts            # only module allowed to import mockFallback
    │   ├── format.ts                # number/date/hash formatting (no business math)
    │   └── verdict.ts               # verdict -> label/color-token map
    ├── state/store.tsx              # reducer, actions, provider, selectors
    ├── hooks/                       # useConnection, usePipelineRun, useRunDetail
    └── components/
        ├── Brand.tsx, TopBar.tsx, TelemetryStrip.tsx, PipelineStepper.tsx
        ├── ExecutiveSummary.tsx, BimComplianceView.tsx, CitationPopover.tsx
        ├── BidLevelingMatrix.tsx, ScheduleRiskPanel.tsx, HcailGatePanel.tsx
        ├── AuditTimeline.tsx, ParetoBenchmarkView.tsx, ProvenanceDrawer.tsx
        └── ui/ (VerdictBadge, Panel, Banner, Mono, EmptyState, Drawer, Button)
```

Scope note: the steering tree lists `types/contracts.ts` and six components; the extra files above are the minimum needed for the required views and are all inside `ui/`.

### Connection and preview state machine

```mermaid
stateDiagram-v2
  [*] --> Probing: load
  Probing --> Live: GET /api/health ok
  Probing --> Preview: network error or non-2xx
  Preview --> Reconnecting: user clicks Reconnect
  Reconnecting --> Live: health ok (fixtures discarded, live data loaded)
  Reconnecting --> Preview: health fails
  Live --> Preview: health poll fails twice
```

Rules:
- State is `live | preview | probing | reconnecting`. Switching to `live` clears all preview data from the store before any live request resolves. Switching to `preview` clears live data. The store never holds both.
- `status: "degraded"` from health is still `live`, with a warning banner.
- In `preview`: Run Audit, review decisions, and authorization are disabled; a persistent banner reads `Backend offline — viewing fixture preview`; every preview panel carries an `ILLUSTRATIVE FIXTURE` tag and fixture vendors use ids such as `PREVIEW-VENDOR-A`.
- No automatic reconnection. Reconnect is a button. Health is polled passively every 15 s while `live` only to detect loss.

### Pipeline run flow

```mermaid
sequenceDiagram
  participant U as User
  participant UI as usePipelineRun
  participant API as /api/pipeline/run/stream
  participant RS as /api/runs/{id}
  U->>UI: Run Audit (once; button locks)
  UI->>API: POST {package_id, mode, llm_backend}
  alt non-200 JSON error
    API-->>UI: {error:{code,message,request_id}}
    UI-->>U: error card (503: offer switch to deterministic_test)
  else 200 stream
    API-->>UI: stage_started / stage_completed ...
    UI->>UI: dedupe by (stage, event type), update stepper
    API-->>UI: pipeline_completed {run_id, result, summary}
    UI->>RS: GET run detail (authoritative state, audit trail)
    RS-->>UI: RunDetailOut
  end
  note over UI,RS: stream ends without pipeline_completed or pipeline_error
  UI->>RS: GET /api/runs/{run_id seen in events}
  alt 200
    UI-->>U: "Recovered from persisted run"
  else 404
    UI-->>U: "Interrupted: no persisted run". Offer manual retry
  end
```

Rules:
- The run is "completed" only after `pipeline_completed` is parsed or a persisted run is fetched for the observed `run_id`. A closed connection alone is never completion.
- `pipeline_error` sets stage `Failed` for `stage` (if given) and shows `code` and `message`.
- Frames are deduplicated by SSE `id` and by `(type, stage)`. Frames that are not valid JSON, lack `type`, or have an unknown `type` are counted and shown as "N malformed events ignored"; they never throw.
- No automatic retry. The only non-stream fallback is a user-clicked "Run without streaming", which first calls `GET /api/runs?package_id=...` and refuses if a run created after the click time already exists for the observed `run_id`, to avoid duplicates.
- A 60 s no-event notice appears ("Waiting. Another run may be queued.") without aborting; a Cancel button aborts the fetch. The server cancels the pipeline on disconnect.

### H-CAIL authority workflow

```mermaid
stateDiagram-v2
  [*] --> MachineRecommendation: run loaded
  MachineRecommendation --> Review: reviewer + notes
  Review --> Approved: APPROVE (200)
  Review --> Rejected: REJECT (200)
  Review --> ClarificationRequested: REQUEST_CLARIFICATION (200)
  ClarificationRequested --> Approved
  ClarificationRequested --> Rejected
  Approved --> FinalAuthorized: authorize (200, only RECOMMEND_AWARD with vendor)
```

- The panel never infers state. After every POST (success or 409) it refetches `GET /api/runs/{id}` and renders `gate_status`, `authorization_state`, `human_decision`, and `audit_chain_valid` from that response.
- Step 3 is rendered only when the refetched run has `gate_status === "APPROVED"`, `authorization_state === "HUMAN_APPROVED"`, `machine_recommendation.decision === "RECOMMEND_AWARD"`, and a non-null `recommended_vendor_id`. Otherwise it shows why it is unavailable. The server remains the enforcement point.
- Each submit button disables while its request is in flight and after success; a ref guard prevents double clicks within one render.
- Reviewer and authorizer fields: trimmed, 1 to 128 chars. Notes: trimmed, 1 to 2000 chars (both required by the API). Validation errors from the server (422) are shown inline.

## Components and Interfaces

| Component | Props / data source | Notes |
|---|---|---|
| `Brand` | none | Inline SVG 28 × 28 chamfered shield, isometric A, `#F59E0B` keystone, wordmark `AEGIS-PROCURE`, monospace `MCP` badge. |
| `TopBar` | store | Package select (from `/api/packages`; Package A/B display labels come from `package_id` mapping with fallback to API `name`), mode select, backend select, air-gap lock, Run Audit, run-history select (`/api/runs?package_id`), Provenance button, theme toggle. |
| `TelemetryStrip` | `RunDetailOut` | Mode, `airgap_enforced` and health `airgap_strict`, `summary.telemetry.pipeline.models_used`, `latency_ms`, `cost_usd` with `cost_status`, `summary.provenance_count`, `hallucination_count` (labeled "validator-measured", shown only for a loaded run), gate state. |
| `PipelineStepper` | stage state from SSE, or `summary.stages` for a loaded run | Six fixed stages (`compliance`, `bid_leveling`, `schedule_risk`, `prequalification`, `validator`, `hcail_gate`). Status `Pending/Running/Completed/Failed` (`SKIPPED` shown as Failed with reason). `elapsed_ms`, `verdict_summary` counts, click scrolls to the matching view. |
| `ExecutiveSummary` | run detail | Four cards (see decision table above). Banner `ESCALATED — NO AWARD` when `recommended_action !== "RECOMMEND_AWARD"`; always shows `Machine Recommendation Only — MCP tools cannot award. Human approval and final authorization are required.` |
| `BimComplianceView` + `CitationPopover` | `compliance_report`, `provenance` | Vendor-by-clause matrix, five-state badges, rationale as proof summary, citation receipts showing every populated identifier and the quote. |
| `BidLevelingMatrix` | `bid_leveling_report`, `summary.gate.per_vendor` | Quote-line status chips for `INCLUDED_ZERO`, `BLANK_MISSING`, `FOOTNOTE_EXCLUDED`, `AMBIGUOUS_TBD`; plug rows with `cwicr_id`; four backend totals per vendor; CNP drawer renders `clarification_traces[].messages` ordered by `round_no` with `message_type` (`cfp`, `propose`, `refine`, `refuse`, `accept`) and `termination_reason`. Original quote fields and backend adjustments sit in visually separate columns. |
| `ScheduleRiskPanel` | `schedule_risk_report` | Recharts bar/range chart of `p50_weeks`, `p80_weeks`, `p95_weeks` per forecast node; critical-path flag from `nodes[].is_critical_path`; `ld_exposure_usd`; `risk_drivers`; OEM equivalent cards. |
| `HcailGatePanel` + `AuditTimeline` | run detail, audit trail | Prequal scorecard table, triggers from `summary.gate` (`package_findings`, `per_vendor.reasons`, `triggering_verdicts`), three-step workflow, audit events. |
| `ParetoBenchmarkView` | `GET /api/benchmarks` | Grouped bar (`union_accuracy` by package and profile), scatter (`avg_cost_usd` vs `union_accuracy`, optimal from `pareto_frontier.aggregate.optimal`), table, disclosure banner from `execution_backend`, `cost_basis`, `latency_basis`. |
| `ProvenanceDrawer` | `GET /api/packages/{id}/provenance` | Four sections: public-source documents (OEM catalog URLs from citations when a run is loaded), derived estimates (CWICR), synthetic records (vendor registry, packages), unverified attributes (counts from `oem_catalog`). |

### API client (`lib/api.ts`)

```ts
class ApiError extends Error { status: number; code: string; requestId?: string }
getHealth(): Promise<HealthOut>
listPackages(): Promise<PackageOut[]>
getProvenance(id: string): Promise<PackageProvenanceOut>
listRuns(q?: { package_id?: string; gate_status?: GateStatus; limit?: number }): Promise<RunSummaryOut[]>
getRun(id: string): Promise<RunDetailOut>
postDecision(id: string, body: HumanDecisionRequest): Promise<DecisionResponseOut>
authorize(id: string, body: FinalAuthorizationRequest): Promise<AuthorizationResponseOut>
getAuditTrail(id: string): Promise<AuditTrailOut>
getBenchmarks(): Promise<BenchmarksResponse>
runPipeline(body: PipelineRunRequest): Promise<RunDetailOut>   // fallback only
```

Non-2xx responses are parsed with the standard error body; a body that is not that shape becomes `ApiError("HTTP_<status>")`. Network failures become `ApiError` with `status: 0`. The client never imports `mockFallback`.

## Data Models

`types/contracts.ts` mirrors, with exact names, nullability, and enum values:

- `Verdict`, `AegisMode`, `ProvenanceCitation` (`source_type` union of six literals; `bbox` is a 4-tuple or null), `TelemetryRecord`.
- BIM: `BimPropertyValue`, `BimElementSnapshot`, `BimChangeType`, `BimDiffDelta` (included because it is a frozen contract, but flagged "not present in any API response" in a comment).
- Compliance: `SpecRequirement`, `SubmittalClaim`, `ClauseAuditResult`, `ComplianceReport`.
- Bids: `QuoteLineItem` (`price_status` five-literal union), `PlugCostAdjustment`, `CnpMessage`, `CnpClarificationTrace`, `VendorLeveledBid`, `BidLevelingReport`.
- Schedule: `BomScheduleNode`, `LeadTimeForecast`, `OemEquivalentMatch`, `ScheduleRiskReport`.
- Prequal: `VendorPrequalScorecard`, `PrequalificationReport`.
- Governance: `HcailGateDecision`, `AuditValidationReport`, `ProcurementPipelineResult`, `ArcherBenchmarkMetrics`.
- API: `HealthOut`, `PackageOut`, `PackageProvenanceOut`, `PipelineRunRequest`, `RunSummaryOut`, `RunDetailOut`, `HumanDecisionRequest/Out`, `FinalAuthorizationRequest`, `DecisionResponseOut`, `AuthorizationResponseOut`, `AuditEventOut`, `AuditTrailOut`, `ApiErrorBody`, `GateStatus`, `AuthorizationState`.
- SSE: discriminated union `StageStartedEvent | StageCompletedEvent | PipelineCompletedEvent | PipelineErrorEvent`.
- Benchmarks: `BenchmarksResponse` (with the `available: false` variant), `BenchmarkProfile` (`aggregate: ... | null`), `ProfileScope`, `ParetoScope`.
- `RunDetailOut.summary` and `profile.per_package` blocks that Spec 3 only partially documents are typed with the observed keys and an index signature for the rest, so unknown fields are tolerated without being relied on.

Every interface carries only fields seen in `contracts.py`, `api.py`, the Spec 3 summary, or captured responses. Task 3 includes a check of the types against live responses with the smoke script.

## Visual System

- Tailwind theme tokens as CSS variables: light (`#F6F6F3` canvas, `#FFFFFF` panel, `#E2E2DF` border, `#0F172A` ink, `#475569` secondary, `#64748B` muted, `#1D4ED8` accent) and dark (`#090B10` canvas, `#131A29` card, `#27272A` border, `#F8FAFC` ink). Default light; toggle stored in `localStorage` and applied via a `data-theme` attribute on `<html>`.
- Verdict colors: PASS `#059669`, FAIL `#DC2626`, ALERT and MANUAL_CHECK `#D97706`, NA `#64748B`. Used only in `VerdictBadge`, stage status, and gate state. Dark-mode contrast adjusted by lightening tints, not by changing hue.
- Fonts: system sans stack with Inter first; `ui-monospace, "JetBrains Mono"` for identifiers. No webfont downloads (air-gap): fonts are not fetched from a CDN.
- `font-variant-numeric: tabular-nums` through a `.num` utility on every financial, engineering, probability, latency and confidence figure; `.mono` on GUIDs, CWICR ids, OEM SKUs and hashes.
- No gradients, neon, or glass effects. 1 px borders, restrained shadows, responsive grid down to tablet width.

## Error Handling

| Condition | Behavior |
|---|---|
| Health unreachable | Preview mode with banner; actions disabled. |
| `status: degraded` | Live mode with warning banner. |
| 400/404 package errors | Inline error in the package selector region; selection reset. |
| 422 `VALIDATION_ERROR` | Inline field messages (H-CAIL forms) or error card (run). |
| 422 `CLOUD_NOT_CONFIGURED` | Card explaining that `GEMINI_API_KEY` is not configured; offer switch to Air-Gapped Local mode. No retry. |
| 503 `LLM_BACKEND_UNAVAILABLE` | Card explaining Ollama or a required model is unavailable, a "Switch to deterministic_test" button that only changes the selector, and no automatic re-run. |
| 403 `AIRGAP_VIOLATION` | Red card; shows `request_id`. |
| 409 `INVALID_GATE_TRANSITION` / `AUDIT_CHAIN_INVALID` | Show message, refetch run, re-render from server state. |
| 500 / 503 `RUN_STORE_UNAVAILABLE` | Error card with `request_id`; retry is manual. |
| Empty `runs`, `packages`, or `metrics` | Empty state components. |
| `available: false` benchmarks | Empty state with `note` text. |
| `aggregate: null` profile (skipped) | Row shows `skipped_reason`; excluded from charts. |
| SSE malformed frame, disconnect, timeout | As described in the pipeline flow. |
| Unexpected exception in a view | Per-view error boundary; other views keep working. |

## Testing Strategy

Property-based testing is not used: the work is UI rendering, API integration and documentation, and the user excluded optional property tests. Correctness is checked by:

1. `npx tsc --noEmit` (strict) and `npm run build`, both exit 0.
2. `ui/scripts/smoke-api.mjs`: Node `fetch` against a running API (default `http://127.0.0.1:8142`, also through the Vite proxy) covering health, packages, provenance, benchmarks, an SSE run (checks fixed stage order, 13 frames for a clean run, `pipeline_completed` carries `run_id`), run retrieval, history listing, audit trail, the H-CAIL approve then authorize flow on a Package A run, and the 409/404 error shape. It uses the deterministic backend only.
3. Manual browser walkthrough (Vite dev server) of: live mode, preview mode (API stopped), theme toggle, Package A and B runs, H-CAIL flow, benchmark and provenance views. Anything not exercised is reported as unverified.
4. `uv run pytest tests/ -q` as a backend regression check, and `git diff --stat` on frozen paths.
5. README figures are copied from the observed command output and `benchmarks/results.json`, never from the earlier reports.

## Requirements Traceability

| Area | Requirements |
|---|---|
| Spec 3 audit and isolation | 1, 2 |
| Stack, build, proxy | 3 |
| Typed contracts and client | 4 |
| Preview and resilience | 5, 6 |
| Theme and branding | 7 |
| Control bar and telemetry | 8 |
| Pipeline stepper and SSE | 9 |
| Executive summary | 10 |
| BIM and compliance | 11 |
| Bid leveling and CNP | 12 |
| Schedule and OEM | 13 |
| H-CAIL and audit | 14 |
| Benchmark | 15 |
| Provenance | 16 |
| README | 17 |
| Verification and report | 18 |
