# Spec 4 Implementation Summary: AEGIS-PROCURE Enterprise Control Tower UI

**Status: implementation complete; verification partial.** Every gate defined in the task list passed (`tsc`, `build`, backend pytest, API smoke test direct and through the Vite proxy, preflight, frozen-path check). The UI was **never rendered in a browser** and no component has a runtime test, so layout, interaction and visual quality are unverified. Do not read "complete" as "visually QA'd".

Sources: `AUDIT_NOTES.md`, `BASELINE.md`, `PYTEST_RESULT.md`, `VERIFICATION_NOTES.md`, `design.md` (Spec 3 Readiness Audit), `README.md`, the `ui/` tree, and commands re-run in task 12.5.

---

## 1. Spec 3 readiness audit findings

Classes: **Verified**, **Implemented but not runtime-verified**, **Non-blocking limitation**, **Critical blocker**. There were **no Critical blockers**.

### 1.1 The four reported deviations

| # | Deviation | Class | UI handling |
|---|---|---|---|
| 1 | Authorizer notes are not in the audit hash (`record_final_authorization` has no note parameter; `FINAL_AUTHORIZATION` event `notes` is `""`; notes live in `human_decision.final_authorization.notes`). | Verified in source; **Non-blocking limitation** | Notes are labeled "Stored outside the hash chain". Smoke test confirmed `FINAL_AUTHORIZATION` notes `""`. |
| 2 | `HUMAN_CLARIFICATION_REQUEST` is excluded from `_reviews`, maps to `CLARIFICATION_REQUESTED`, and does not consume the single review. | Verified (source, and smoke: Package B clarification then authorize 409) | Panel keeps `REQUEST_CLARIFICATION` enabled in that state; state is refetched after every POST. |
| 3 | Unknown API paths return the standard `NOT_FOUND` body. | Verified (runtime in audit and smoke: 404 `NOT_FOUND`) | Generic error card shows code, message, request_id. |
| 4 | Graceful shutdown and preflight. | Preflight and CORS preflight: **Verified** in task 12.3. SIGTERM: idle shutdown observed (process gone in 0.36 s), exit code not captured, in-flight SIGTERM unproven. **Non-blocking limitation** | None needed in UI. |

### 1.2 Contract gaps

All gaps below are **Non-blocking limitations**, confirmed against `contracts.py`. The UI never synthesizes missing data.

| Gap | UI behavior |
|---|---|
| No `BimDiffDelta` list in `ProcurementPipelineResult`, no IFC diff route. | Shows `ifc_bim` citations grouped by `ifc_guid`, plus a notice that structured deltas are not exposed. No delta is computed. |
| `ClauseAuditResult` has no vendor or authority field. | `requirement_id` split on the last `::` for grouping; authority only inside `rationale`, verbatim. |
| No Z3 proof object. | `rationale` shown verbatim. |
| `OemEquivalentMatch` has no verification field. | `candidate_description` and `citation.quote` verbatim; `MANUAL_CHECK:` prefix rendered as a badge. |
| No savings or confidence field. | Backend cost fields shown side by side; confidence slot reads "Not reported by backend". |
| Precedence rule `RFI > Addendum > BIM Rev B > Base Spec` is policy, not data. | Static "Architecture rule" note. |
| `result.telemetry` lacks specialist names. | Uses `summary.telemetry.pipeline`. |
| Reviewer and authorizer identities unauthenticated. | Labeled "caller-asserted, not authenticated". |
| `llm_backend: "live"` starts a real Ollama run when reachable. | Confirmation dialog; request only on explicit Run click (see section 5/12). |

### 1.3 Other audit findings

| Finding | Class |
|---|---|
| All 11 routes exist and match the expected list; no route differs. | Verified (source) |
| `/health`, `/benchmarks`, `/pipeline/run` Package A | Verified (runtime, audit) |
| SSE payloads and order | Verified (source; runtime in smoke: 13 frames, fixed order, no duplicates, both packages) |
| Run retrieval, history, audit trail, review/authorize | Verified (runtime, smoke) |
| `503 LLM_BACKEND_UNAVAILABLE` and `RUN_STORE_UNAVAILABLE` | **Implemented but not runtime-verified** |
| SIGTERM during an in-flight run | **Implemented but not runtime-verified** (Spec 3 limitation 11) |
| Benchmarks are modeled, not measured | Non-blocking limitation, disclosed in UI |

### 1.4 Disclosed audit incident

During the design-phase audit one request with `llm_backend: "live"` was sent to test the 503 path. Ollama was reachable on loopback, so the preflight passed and a real local pipeline run started. It hung past the 240 s timeout; the API process was stopped and exited. Nothing was persisted (temp database deleted), no traffic left the machine, and no result from it is used. After that, `llm_backend: "live"` was never sent again (VERIFICATION_NOTES, header).

### 1.5 AUDIT_NOTES corrections 1-6 (SSE) and how the UI handled them

Per `AUDIT_NOTES.md` section 2. The notes mark these as UI handling notes, not mismatches. This summary records them as design requirements. It does not claim each was runtime-tested, because no component has a runtime UI test.

1. `SKIPPED` stage emits `stage_completed` without `stage_started`. The stepper reducer must accept it.
2. After a stage failure, `pipeline_error` applies only to the named stage and must not overwrite `SKIPPED` or completed later stages.
3. `AIRGAP_VIOLATION` and `PIPELINE_INPUT_MISSING` can arrive as an in-stream `pipeline_error`. The same `RunErrorCard.tsx` renders both HTTP bodies and stream errors.
4. `verdict_summary` typed as `Record<string, string | number | boolean>`.
5. Skipped or failed `verdict_summary` content never observed. Rendered defensively.
6. `pipeline_completed` follows persistence, so `GET /api/runs/{id}` works immediately.

Additional notes folded into the UI: `PIPELINE_INPUT_MISSING` and `PIPELINE_STAGE_FAILED` added to the typed error-code union; repeat clarification allowed; non-UUID run id returns 404 `RUN_NOT_FOUND` (Documented only); naive-profile hallucination 0.0 is a placeholder and is footnoted.

---

## 2. Files created and modified

**Modified: none outside permitted paths.** Tracked files are unchanged (`git diff --stat` empty, section 13).

**Created (untracked), from `git status --short`:**
- `README.md` (root)
- `.kiro/specs/04-control-tower-ui/`: `.config.kiro`, `requirements.md`, `design.md`, `tasks.md`, `tasks.meta.json`, `AUDIT_NOTES.md`, `BASELINE.md`, `PYTEST_RESULT.md`, `VERIFICATION_NOTES.md`, `IMPLEMENTATION_SUMMARY.md`
- `ui/` config: `.gitignore`, `index.html`, `package.json`, `package-lock.json`, `postcss.config.js`, `tailwind.config.ts`, `tsconfig.json`, `tsconfig.node.json`, `vite.config.ts`
- `ui/scripts/smoke-api.mjs`
- `ui/src/` (listed in section 3)

Ignored, not committed: `ui/dist/`, `ui/node_modules/`.

Extra files beyond the steering file's component list: `RunErrorCard.tsx`, `PreviewBanner.tsx`, `ErrorBoundary.tsx`, `CitationPopover.tsx`, `ProvenanceDrawer.tsx`, `ExecutiveSummary.tsx`, `TelemetryStrip.tsx`, `AuditTimeline.tsx`, `Brand.tsx`, the `components/ui/` primitives, `lib/format.ts`, `lib/verdict.ts`, `lib/theme.ts`, `lib/sse.ts`, `lib/dataSource.ts`, `lib/mockFallback.ts`, and the two hooks. `HcailGatePanel.tsx` is used instead of the steering file's `HcailGateModal.tsx` (noted in AUDIT_NOTES section 8; the authorize step is a confirmation inside the panel).

---

## 3. Frontend architecture and component structure

Stack: Vite 5, React, TypeScript, Tailwind, Recharts. Files under `ui/src/`:

- **Entry:** `main.tsx`, `App.tsx`, `index.css`, `vite-env.d.ts`
- **State:** `state/store.tsx` (reducer; every datum is `Tagged<T>` with `source: 'live' | 'preview'`; never imports `mockFallback`; live data is rejected when connection is not live and vice versa)
- **Hooks:** `hooks/useConnection.ts` (probe, reconnect, preview switch), `hooks/usePipelineRun.ts` (SSE run, dedupe, error handling)
- **Lib:** `api.ts` (typed client, `ApiError`, `parseApiError`), `sse.ts`, `dataSource.ts` (only importer of `mockFallback`), `mockFallback.ts`, `format.ts`, `verdict.ts`, `theme.ts`
- **Types:** `types/contracts.ts` (mirrors backend contracts, five-state verdict union)
- **Views:** `TopBar`, `PipelineStepper`, `ExecutiveSummary`, `BimComplianceView`, `BidLevelingMatrix`, `ScheduleRiskPanel`, `HcailGatePanel`, `AuditTimeline`, `ParetoBenchmarkView`, `ProvenanceDrawer`, `TelemetryStrip`, `CitationPopover`, `RunErrorCard`, `PreviewBanner`, `Brand`
- **Primitives:** `components/ui/` `Banner`, `Button`, `Drawer`, `EmptyState`, `ErrorBoundary`, `Mono`, `Panel`, `VerdictBadge`

Dev server proxies `/api` to the backend (default 8000). Light/dark theme toggle via `lib/theme.ts`. Whether the visual standard (high-contrast, tabular numerals, no purple gradients) is met has **not** been checked in a browser.

---

## 4. API endpoints integrated

All 11 routes, no route differed from the expected list. Client functions in `lib/api.ts`:

| Method | Path | Function |
|---|---|---|
| GET | `/api/health` | `getHealth` |
| GET | `/api/packages` | `listPackages` |
| GET | `/api/packages/{id}/provenance` | `getProvenance` |
| POST | `/api/pipeline/run` | `runPipeline` |
| POST | `/api/pipeline/run/stream` | `pipelineStreamRequest` (SSE) |
| GET | `/api/runs` | `listRuns` |
| GET | `/api/runs/{id}` | `getRun` |
| GET | `/api/runs/{id}/audit-trail` | `getAuditTrail` |
| POST | `/api/runs/{id}/hcail-decision` | `postDecision` |
| POST | `/api/runs/{id}/authorize` | `authorize` |
| GET | `/api/benchmarks` | `getBenchmarks` |

`/mcp` is not used by the UI. The smoke script exercised every route except that the non-streaming `POST /pipeline/run` was only exercised in the design audit (the smoke test used the stream route).

---

## 5. Offline preview behavior

- On load `useConnection` probes `/api/health`. If unreachable, the app enters **preview** and shows `PreviewBanner`.
- Preview data comes only from `lib/mockFallback.ts` through `lib/dataSource.ts`. Re-checked in this task: only `dataSource.ts` imports it (`store.tsx` and `api.ts` only mention it in comments).
- Preview data is tagged `source: 'preview'`; the store refuses to mix live and preview data. In preview, pipeline runs, review and authorization actions are disabled (`canAct` requires `connection === "live"`), and the backend selector is forced to `deterministic_test`.
- Reconnecting returns to live. **This path was never exercised in a browser.**

Backend selector: default `deterministic_test` (`store.tsx:151`). Selecting "Live Local/Cloud" opens a confirmation (`TopBar.tsx`); `SELECT_BACKEND live` is dispatched only from that confirmation. `onRunAudit` (`App.tsx:113`) passes `selection.backend` and runs only on an explicit Run click. Grep found no other source of `llm_backend` and no automatic live request. This is a code reading, not a runtime test.

---

## 6. H-CAIL review and authorization workflow

- `HcailGatePanel.tsx` shows prequalification scorecards, the machine recommendation and escalation triggers, and the review form (validated; reviewer identity labeled caller-asserted, not authenticated).
- Review (`APPROVE`, `REJECT`, `REQUEST_CLARIFICATION`) and Final Authorization are separate steps, matching the two routes. Authorization is offered only for `RECOMMEND_AWARD` with a vendor after approval; rejected and clarification-pending runs cannot be authorized.
- The panel refetches the run and audit trail after every POST and renders server state, not local guesses. Server 409s are shown through `RunErrorCard`.
- Authorizer notes are labeled "Stored outside the hash chain".
- No LLM or UI path authorizes an award without a human action.
- Backend behavior verified by smoke test: Package A 409 before approval, APPROVE 200 `HUMAN_APPROVED`, second decision 409, authorize 200 `FINAL_AUTHORIZED`; Package B `REQUEST_CLARIFICATION` then authorize 409. The **panel's rendering of these states was not verified**.

---

## 7. Audit-chain display behavior

`AuditTimeline.tsx` lists events with truncated hashes and shows chain status from the backend's `audit_chain_valid` flag. The UI cannot recompute hashes because the payload is not exposed, and it does not claim to. Smoke test: 3 events after authorization, chain valid, `FINAL_AUTHORIZATION` notes `""`.

---

## 8. Benchmark and provenance disclosure

- `ParetoBenchmarkView.tsx` shows `benchmark_notice`, `execution_backend`, `cost_basis` and `latency_basis`, with modeled and not-measured labels, skipped and unavailable empty states, and grouped bars, a cost-versus-accuracy scatter and a table.
- Figures from `results.json` (deterministic harness): naive 0.2933 union accuracy; airgapped local 1.0, $0, 157,500 ms; cloud frontier 1.0, $0.0637, 33,500 ms; hybrid 1.0, $0.02, 167,500 ms, dominated by airgapped local. Cost and latency are modeled, not measured. Hallucination 0.0 is a harness result, and the naive value is a placeholder. The `aegis_*` profiles score 1.0 by construction, so the chart is **not** a model-quality comparison.
- `ProvenanceDrawer.tsx` shows four evidence groups, an artifact list, CWICR and synthetic-data disclosures, and OEM unverified counts.

---

## 9. Exact frontend verification results

Re-run in task 12.5 in `/Users/binayakroy/AEGIS MCP/ui`:

```
$ npx tsc --noEmit; echo exit=$?
tsc_exit=0

$ npm run build
vite v5.4.21 building for production...
✓ 2204 modules transformed.
dist/index.html                   0.44 kB │ gzip:   0.30 kB
dist/assets/index-BaK1PdJ-.css   14.36 kB │ gzip:   3.80 kB
dist/assets/index-DRq0B-1P.js   674.56 kB │ gzip: 190.51 kB
(!) Some chunks are larger than 500 kB after minification.
✓ built in 1.12s
build_exit=0
```

The 12.1 first-turn build exit code is reconfirmed by this run (0). The 500 kB chunk warning is not an error. No frontend unit, component or end-to-end tests exist, so there is no test result to report.

---

## 10. Exact backend regression results

From `PYTEST_RESULT.md` (task 12.2): `uv run pytest tests/ -q` with `AEGIS_MODE=airgapped AEGIS_AIRGAP_STRICT=1 AEGIS_LLM_BACKEND=deterministic_test HF_HUB_OFFLINE=1`:

```
932 passed, 1 warning in 253.15s (0:04:13)
```

Exit 0, no failures, no skips. The warning is a third-party `DeprecationWarning` from fastapi/opentelemetry. The suite was **not re-run in task 12.5**; it is still accurate because the frozen-path diff is empty and HEAD is unchanged (section 13).

---

## 11. API smoke-test results

From `VERIFICATION_NOTES.md` (task 12.3), deterministic backend, strict air-gap, temporary stores under `/tmp` (deleted afterward):

- **Direct (8142):** `node scripts/smoke-api.mjs http://127.0.0.1:8142` gave **28 passed, 0 failed**. Coverage: health, packages, provenance A and B, benchmarks, SSE runs A and B (13 frames each, fixed order, no duplicates), run detail and history, audit trail, review then authorize, 409/404/400/422 shapes, CORS preflight.
- **Script bug:** the first run gave 12 passed, 8 failed. `streamRun` in `ui/scripts/smoke-api.mjs` read the response body inside an `assert` template string, which locked the stream. Fixed to read the body only on non-200. No backend defect.
- **Proxy:** `SMOKE_PROXY_URL=http://localhost:5199` gave **30 passed, 0 failed**. SSE through the proxy returned 13 frames. Vite binds `[::1]` only, so use `localhost`, not `127.0.0.1`.
- **CORS:** allowed origin `http://localhost:5173` gave 200 with matching `access-control-allow-origin`. Disallowed origin preflight gave 400.
- **Preflight:** `AEGIS_PREFLIGHT_ONLY=1 ./run_airgapped.sh` exited 0 and printed `PREFLIGHT OK`.
- **Shutdown:** SIGTERM to the idle 8142 API: process gone in 0.36 s. Exit code and shutdown logs not captured.
- **Cleanup:** `lsof -i :8142 -i :8000 -i :5199` returned nothing in 12.3. Re-run in 12.5: no listeners (`lsof_exit=1`). No server was started in 12.5.

---

## 12. Remaining unverified items and limitations

Not verified:
- **Browser rendering and visual QA were never performed.** Only `tsc` and `vite build` ran. No screenshot or manual inspection exists.
- **No runtime UI test of any component** (no unit, component or e2e tests). The reducer rules, stepper handling of skipped stages, preview-to-live switching, forms and the confirmation dialog are untested at runtime.
- **SSE incremental delivery through the proxy** is unverified. The deterministic run completes in milliseconds, so frames arrived together even when connecting directly.
- **SIGTERM exit code** not captured; **in-flight SIGTERM** unproven.
- **Live Ollama, Gemini/cloud and Docker paths** unverified in this spec.
- **503 `LLM_BACKEND_UNAVAILABLE`** path not runtime-verified.

Limitations:
- Production bundle is 674.56 kB (190.51 kB gzip), above Vite's 500 kB warning threshold. No code-splitting.
- `npm audit` reports **2 vulnerabilities (1 moderate, 1 high)**. Not triaged or fixed; `npm audit fix --force` was not run.
- Hallucination and benchmark numbers come from a deterministic harness, not live-model measurement. Cost and latency are modeled.
- Reviewer and authorizer identities are unauthenticated.
- Authorizer notes are not covered by the audit hash.
- The API exposes no structured BIM diff; the UI shows citations only.
- `README.md` figures are copied from recorded results. They were not re-measured in this task, except the build and `tsc` figures in section 9.

---

## 13. Confirmation: no frozen backend files modified

Run in `/Users/binayakroy/AEGIS MCP` in task 12.5.

```
$ git diff --stat -- src/ tests/ data/ benchmarks/ scripts/ pyproject.toml uv.lock run_airgapped.sh Dockerfile docker-compose.yml .gitignore .env.example .kiro/specs/01-core-contracts-and-solvers .kiro/specs/02-datasets-specialists-mcp .kiro/specs/03-archer-benchmark-and-api
(empty output)

$ git status --short
?? .kiro/specs/04-control-tower-ui/
?? README.md
?? ui/.gitignore
?? ui/index.html
?? ui/package-lock.json
?? ui/package.json
?? ui/postcss.config.js
?? ui/scripts/
?? ui/src/
?? ui/tailwind.config.ts
?? ui/tsconfig.json
?? ui/tsconfig.node.json
?? ui/vite.config.ts

$ git status --short --ignored | head
(first 10 lines are the same "??" entries as above; ignored entries follow: .pytest_cache/, .ruff_cache/, .venv/, __pycache__ directories, data/aegis_runs.sqlite, ui/dist/, ui/node_modules/. data/aegis_runs.sqlite is git-ignored, so it does not show in diff or status.)

$ git log -1 --oneline
c73ba42 (HEAD -> main, origin/main) feat(spec-3): ARCHER benchmark, persistent FastAPI/SSE control plane, Streamable HTTP MCP mount, H-CAIL authorize endpoint, and air-gapped packaging (932 tests)
```

Comparison with `BASELINE.md`: HEAD is `c73ba42`, as at baseline. The frozen-path diff is empty. The only new untracked paths are Spec 4 outputs (`.kiro/specs/04-control-tower-ui/`, `README.md`, `ui/*`). `README.md` is a new root file, not a modification of a frozen file. No revert was needed.

Note on the `.gitignore` check: `ui/.gitignore` is a new untracked file; the root `.gitignore` is unchanged.
