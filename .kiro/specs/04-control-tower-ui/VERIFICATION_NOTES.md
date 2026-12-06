# Task 12.3 Verification Notes

Backend: `AEGIS_MODE=airgapped AEGIS_AIRGAP_STRICT=1 AEGIS_LLM_BACKEND=deterministic_test HF_HUB_OFFLINE=1`. `llm_backend: "live"` was never sent.

## 1. API start
- 8142 API: PID 60777, store `/tmp/aegis_spec4_smoke.sqlite`. `/api/health` returned 200 (`status=ok`, `llm_backend=deterministic_test`, `airgap_strict=true`, `packages_available=2`, `run_store_ok=true`).
- 8000 API (port was free per `lsof`): PID 60962, store `/tmp/aegis_spec4_proxy.sqlite`, same health result.

## 2. Smoke test (`node scripts/smoke-api.mjs http://127.0.0.1:8142`)
- First run: 12 passed, 8 failed. Cause was a script bug, not the backend: `streamRun` evaluated `await res.text()` inside an `assert(...)` template string on every call, which consumed the body and caused `Invalid state: ReadableStream is locked` for both SSE runs; the dependent checks 6, 7 and 8 were skipped.
- Fix in `ui/scripts/smoke-api.mjs` (`streamRun`): read the error body only when status is not 200.
- Re-run: **28 passed, 0 failed, exit 0**. Covered: health and safety gate, packages, provenance A and B, benchmarks, SSE runs A and B (13 frames each, fixed stage order, no duplicates), run detail and history, audit trail, Package A 409 before approval then APPROVE 200 `HUMAN_APPROVED`, second decision 409, authorize 200 `FINAL_AUTHORIZED`, 3 audit events with chain valid and `FINAL_AUTHORIZATION` notes `""`, Package B `REQUEST_CLARIFICATION` then authorize 409, 404 `RUN_NOT_FOUND`, 404 `NOT_FOUND`, 400/404 bad package, 422 bad body, CORS preflight.
- No backend or contract mismatch found. Package A decision `RECOMMEND_AWARD`, Package B `ESCALATE_MANUAL_CHECK`, both `PENDING_HUMAN_REVIEW`.

## 3. Vite proxy (`npm run dev -- --port 5199 --strictPort`, proxy to 8000)
- `SMOKE_PROXY_URL=http://localhost:5199 node scripts/smoke-api.mjs http://127.0.0.1:8142`: **30 passed, 0 failed, exit 0** (proxy health and packages pass).
- Vite binds `[::1]:5199` only, so `http://127.0.0.1:5199` fails with `fetch failed` (2 failures in that attempt). Use `localhost`. Not a backend defect.
- SSE POST through 5199 to `/api/pipeline/run/stream`: HTTP 200, `text/event-stream; charset=utf-8`, **13 frames** (6 stage_started, 6 stage_completed, pipeline_completed).
- Incremental delivery: **not demonstrable.** All stage frames arrived at t=0.618 s (through proxy) and t=0.364 s (direct to 8000). The deterministic backend finishes in milliseconds and the frames arrive together even without the proxy, so the proxy shows no extra buffering, but incremental streaming is not verified.

## 4. CORS preflight (8142)
- `Origin: http://localhost:5173`: HTTP 200, `access-control-allow-origin: http://localhost:5173`, `access-control-allow-methods: GET, POST`, `access-control-allow-headers: Accept, Accept-Language, Content-Language, Content-Type, X-Request-ID`, `access-control-max-age: 600`, `vary: Origin, ...`.
- `Origin: http://evil.example.com` preflight: HTTP 400 `Disallowed CORS origin`, no `access-control-allow-origin`.
- Simple GET with disallowed origin: 200 but no `access-control-allow-origin` (browser blocks read).

## 5. `AEGIS_PREFLIGHT_ONLY=1 ./run_airgapped.sh`
- Exit code 0. Output: backend `deterministic_test`, `Datasets OK (2 procurement packages).`, **`PREFLIGHT OK` printed**. No server or benchmark started. `git status` afterward showed no change to `benchmarks/results.json`.

## 6. Shutdown
- SIGTERM to PID 60777 (8142, idle): process gone in 0.36 s. The exact exit code was **not observed** (process was owned by the background-process tool, which reported only "exited"); the shutdown log lines were not captured either.
- The 8000 instance and Vite were stopped via the process tool. `lsof -i :8142 -i :8000 -i :5199` returned nothing (rc 1) and `ps` showed no `aegis-api` or `vite`.
- Deleted only `/tmp/aegis_spec4_*` files (both sqlite stores and temp outputs).

## 7. Frozen paths
- `git diff --stat -- src/ tests/ data/ benchmarks/ scripts/ pyproject.toml uv.lock run_airgapped.sh Dockerfile docker-compose.yml`: empty.
- `git status --short`: only untracked `.kiro/specs/04-control-tower-ui/` and `ui/*`. `data/aegis_runs.sqlite` does not appear.

## Not verified
- Incremental (non-burst) SSE delivery through the proxy.
- Exact SIGTERM exit code and graceful-shutdown log of the 8142 API.
- Any `llm_backend: "live"` path (intentionally not exercised).
