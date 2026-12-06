# Implementation Plan: AEGIS-PROCURE Control Tower (Spec 4)

## Overview

Twelve required tasks build `ui/`, the root `README.md`, and the implementation summary. Only `ui/`, `.kiro/specs/04-control-tower-ui/`, and `README.md` may be written. Language: TypeScript (React 18, Vite, Tailwind, `lucide-react`, `recharts`). No unit-test or end-to-end framework and no optional tasks. Every API field used must come from `contracts.py`, `api.py`, the Spec 3 summary, or a captured response.

## Tasks

- [x] 1. Re-run the readiness audit and record the baseline
  - [x] 1.1 Record `git status --short` and `git log -1`, confirm `ui/` state, and snapshot the frozen-path diff baseline
    - _Requirements: 1.5, 2.3_
  - [x] 1.2 Re-inspect steering, the three prior implementation summaries, `contracts.py`, `api.py`, `run_store.py`, `pipeline.py`, `hcail_gate.py`, and `benchmarks/` and compare with the design's audit table
    - Do not start the live backend; do not send `llm_backend: "live"`
    - If a critical blocker appears, document file, endpoint, mismatch, and correction, then stop and ask the user
    - _Requirements: 1.1, 1.2, 1.3, 1.4_

- [x] 2. Scaffold `ui/` with tooling, theme tokens, and branding
  - [x] 2.1 Create `package.json`, `vite.config.ts` (proxy `/api` to `http://127.0.0.1:8000`, no proxy timeouts), strict `tsconfig`, Tailwind and PostCSS config, `index.html`, `main.tsx`; reuse any existing `ui/` config
    - Use system and monospace font stacks only; no network assets
    - _Requirements: 3.1, 3.2, 3.3, 3.4_
  - [x] 2.2 Implement `index.css` with light and dark CSS-variable tokens, `.num` and `.mono` utilities, the theme toggle with `localStorage`, and the shared primitives (`VerdictBadge`, `Panel`, `Banner`, `Mono`, `EmptyState`, `Drawer`, `Button`, error boundary)
    - _Requirements: 6.6, 7.1, 7.2, 7.3, 7.4, 7.5, 7.7_
  - [x] 2.3 Implement `Brand.tsx` (28 × 28 chamfered shield, isometric A, `#F59E0B` keystone, `AEGIS-PROCURE` wordmark, `MCP` badge)
    - _Requirements: 7.6_

- [x] 3. Typed contracts and API client
  - [x] 3.1 Write `types/contracts.ts` mirroring `contracts.py`, the API models, SSE events, benchmark structures, and audit records with exact names and nullability
    - _Requirements: 4.1, 4.2_
  - [x] 3.2 Write `lib/api.ts` with the eleven typed functions, `ApiError` (status, code, message, request id), `HTTP_<status>` fallback, and status 0 for network failure; it must not import fixtures
    - _Requirements: 4.3, 4.4, 4.5, 4.6, 4.7_
  - [x] 3.3 Write `scripts/smoke-api.mjs` (Node `fetch`, no framework) that calls each read endpoint and checks the response keys the types rely on
    - _Requirements: 4.2, 18.3_

- [x] 4. SSE client and pipeline run controller
  - [x] 4.1 Write `lib/sse.ts` (fetch stream, frame splitter, `id`/`event`/`data` parser, malformed-frame counter, abort support)
    - _Requirements: 9.5, 9.6_
  - [x] 4.2 Write `hooks/usePipelineRun.ts`: stage reducer with dedupe, `pipeline_completed` then `GET /api/runs/{id}`, `pipeline_error`, premature-close recovery by `run_id`, 60 s waiting notice and Cancel, single-flight guard, no automatic retry, and a user-initiated non-stream fallback that checks for an existing run first
    - _Requirements: 6.3, 6.4, 6.5, 9.2, 9.3, 9.7, 9.8, 9.9, 9.10, 9.11, 9.12, 9.13_

- [x] 5. App state, connection and preview mode, shell views
  - [x] 5.1 Write `state/store.tsx` (reducer, selectors) and `hooks/useConnection.ts` (health probe, passive 15 s poll while live, manual Reconnect, discard of the other mode's data)
    - _Requirements: 5.1, 5.2, 5.7, 5.8, 5.9_
  - [x] 5.2 Write `lib/mockFallback.ts` (illustrative fixtures typed by the contracts, non-real vendor ids) and `lib/dataSource.ts` as its only importer; add the offline banner and disable consequential actions in preview
    - _Requirements: 5.3, 5.4, 5.5, 5.6_
  - [x] 5.3 Write `TopBar.tsx` and `TelemetryStrip.tsx` (package, mode, backend selectors with live confirmation, air-gap lock, Run Audit, history selector, provenance button, theme toggle, telemetry fields with "not reported" fallback), plus `App.tsx` layout, loading/empty/error states, and the 503 and `CLOUD_NOT_CONFIGURED` cards
    - Checkpoint: `npx tsc --noEmit` exits 0
    - _Requirements: 6.1, 6.2, 6.7, 8.1, 8.2, 8.3, 8.4, 8.5, 8.6, 8.7, 8.8, 8.9, 8.10_

- [x] 6. Pipeline stepper and executive summary
  - [x] 6.1 Write `PipelineStepper.tsx` (six fixed stages, status, `elapsed_ms`, verdict counts, click navigation; loaded runs use `summary.stages`)
    - _Requirements: 9.1, 9.2, 9.3, 9.4_
  - [x] 6.2 Write `ExecutiveSummary.tsx` (four cards, `ESCALATED — NO AWARD`, governance notice, "Not reported by backend" confidence slot, no arithmetic)
    - _Requirements: 10.1, 10.2, 10.3, 10.4, 10.5, 10.6, 10.7_

- [x] 7. BIM and clause compliance view
  - [x] 7.1 Write `BimComplianceView.tsx` (vendor-by-clause matrix grouped on the last `::`, verdict badges, verbatim rationale, Rev A/B `ifc_bim` citations by GUID, unsupported-diff notice, labeled precedence rule)
    - _Requirements: 11.1, 11.2, 11.3, 11.4, 11.5, 11.6_
  - [x] 7.2 Write `CitationPopover.tsx` showing only populated citation fields
    - _Requirements: 11.7, 11.8_

- [x] 8. Bid leveling and CNP drawer
  - [x] 8.1 Write `BidLevelingMatrix.tsx` (price-status chips, plug rows with CWICR ids, four backend totals, separated quote and adjustment regions)
    - _Requirements: 12.1, 12.2, 12.3, 12.4_
  - [x] 8.2 Add the CNP drawer (messages by `round_no`, `message_type`, `termination_reason`, empty state)
    - _Requirements: 12.5, 12.6_

- [x] 9. Schedule risk and OEM equivalents
  - [x] 9.1 Write `ScheduleRiskPanel.tsx` with the Recharts P50/P80/P95 chart, critical-path markers, LD exposure and risk drivers
    - _Requirements: 13.1, 13.2, 13.3_
  - [x] 9.2 Add OEM equivalent cards (SKU, description, confidence, documentation URL, verbatim evidence quote, `MANUAL_CHECK` badge)
    - Checkpoint: `npx tsc --noEmit` exits 0
    - _Requirements: 13.4, 13.5, 13.6_

- [x] 10. H-CAIL console and audit timeline
  - [x] 10.1 Write `HcailGatePanel.tsx`: prequalification scorecards, machine recommendation and escalation triggers, review form with validation, and refetch after every action
    - _Requirements: 14.1, 14.2, 14.3, 14.4, 14.5, 14.6, 14.7, 14.11, 14.12_
  - [x] 10.2 Add the gated Final Authorization step with the exact eligibility rule and no authorization for rejected or clarification-pending runs
    - _Requirements: 14.8, 14.9, 14.10_
  - [x] 10.3 Write `AuditTimeline.tsx` with truncated hashes, the backend-driven chain status, and the unhashed-authorizer-notes label
    - _Requirements: 14.13, 14.14, 14.15, 14.16_

- [x] 11. Benchmark view and provenance drawer
  - [x] 11.1 Write `ParetoBenchmarkView.tsx` (grouped bars, cost-versus-accuracy scatter with optimal markers, table, disclosure banner, modeled and not-measured labels, skipped and unavailable states, benchmark notice)
    - _Requirements: 15.1, 15.2, 15.3, 15.4, 15.5, 15.6, 15.7, 15.8, 15.9, 15.10_
  - [x] 11.2 Write `ProvenanceDrawer.tsx` with four evidence groups, artifact list, CWICR and synthetic disclosures, OEM unverified counts, and error state
    - Checkpoint: `npx tsc --noEmit` and `npm run build` exit 0
    - _Requirements: 16.1, 16.2, 16.3, 16.4, 16.5, 16.6, 16.7_

- [x] 12. README, verification gate, and implementation summary
  - [x] 12.1 Run `npm install`, `npx tsc --noEmit`, `npm run build`, and fix all errors
    - _Requirements: 3.5, 3.6, 18.1_
  - [x] 12.2 Run `uv run pytest tests/ -q` and record the real counts
    - _Requirements: 18.2_
  - [x] 12.3 Start the API on port 8142 with a temporary run store (`AEGIS_RUN_STORE_PATH` under `/tmp`), deterministic backend, strict air-gap; run `scripts/smoke-api.mjs` covering Package A and B SSE runs, run retrieval and history, audit trail, review then authorize, 409 and 404 shapes, and an OPTIONS preflight; check the `/api` proxy through the Vite dev server; run `AEGIS_PREFLIGHT_ONLY=1 ./run_airgapped.sh`; stop all test servers and confirm none remain
    - Never send `llm_backend: "live"`
    - _Requirements: 18.3, 18.4, 18.5, 18.6, 18.7, 18.8_
  - [x] 12.4 Read `benchmarks/results.json` and the test output, then write the root `README.md` with only measured figures, the Mermaid architecture, quickstart, provenance and limitation disclosures
    - _Requirements: 17.1, 17.2, 17.3, 17.4, 17.5, 17.6, 17.7, 17.8, 17.9_
  - [x] 12.5 Run `git diff --stat -- src/ tests/ data/ benchmarks/ scripts/ pyproject.toml uv.lock` and `git status --short`; revert only changes this spec introduced; write `IMPLEMENTATION_SUMMARY.md` with the 13 required sections and mark the spec complete only if every gate passed
    - _Requirements: 1.2, 1.3, 2.1, 2.2, 2.3, 2.4, 2.5, 18.9, 18.10_

## Notes

- Write scope is limited to `ui/`, `.kiro/specs/04-control-tower-ui/`, and `README.md`. Do not modify `src/`, `tests/`, `data/`, `benchmarks/`, `scripts/`, `pyproject.toml`, or `uv.lock`.
- Never start the live backend and never send `llm_backend: "live"`. Strict air-gap mode stays enabled for every test server.
- Use only field names that appear in `contracts.py`, `api.py`, the Spec 3 summary, or a captured response. Do not invent API fields.
- The UI performs no arithmetic on backend figures. It displays backend values verbatim and shows "not reported" when a value is absent.
- Preview-mode fixtures are illustrative only. They are imported solely through `lib/dataSource.ts`, and consequential actions are disabled in preview.
- All test servers must be stopped before the spec is marked complete.
- Checkpoints (`npx tsc --noEmit`, `npm run build`) must exit 0 before the next task starts.

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.2"] },
    { "id": 1, "tasks": ["2.1"] },
    { "id": 2, "tasks": ["2.2", "2.3", "3.1"] },
    { "id": 3, "tasks": ["3.2", "4.1"] },
    { "id": 4, "tasks": ["3.3", "4.2", "5.1"] },
    { "id": 5, "tasks": ["5.2"] },
    { "id": 6, "tasks": ["5.3"] },
    { "id": 7, "tasks": ["6.1", "6.2", "7.1", "8.1", "9.1", "10.1", "11.1", "11.2"] },
    { "id": 8, "tasks": ["7.2", "8.2", "9.2", "10.2", "10.3"] },
    { "id": 9, "tasks": ["12.1", "12.2"] },
    { "id": 10, "tasks": ["12.3"] },
    { "id": 11, "tasks": ["12.4"] },
    { "id": 12, "tasks": ["12.5"] }
  ]
}
```
