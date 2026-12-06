# Spec 3 Implementation Summary and Frontend Handoff

Spec: `03-archer-benchmark-and-api` (Requirement 21, task 12.3).
Audience: the developer building the Control Tower UI (Spec 4) and anyone deploying the API.

Every shape, status code, error code and example in this document was taken from the code
(`src/aegis_procure/api.py`, `run_store.py`, `benchmarks/*.py`, `run_airgapped.sh`, `Dockerfile`,
`docker-compose.yml`, `scripts/verify_live_ollama.py`) and from real output: JSON samples captured
from a running `deterministic_test` API (strict air-gap) and the committed
`benchmarks/results.json`. Where a section departs from the original `design.md`, it says so.
Large Spec 1 `result` bodies are abbreviated with `...`; their field names are the Spec 1 contract
models named in section 4.4.

Contents: 1 Overview and verification · 2 Files · 3 Deployment · 4 REST reference · 5 SSE ·
6 H-CAIL · 7 Benchmark · 8 Provenance · 9 Known limitations · 10 Not verified.

---

## 1. Overview and final verification results

Spec 3 adds, without changing Spec 1 or the Spec 2 behavior:

- a benchmark harness (`benchmarks/`) that scores four profiles against the gold oracles with
  Union Accuracy and writes `benchmarks/results.json` and `benchmarks/BENCHMARK_REPORT.md`;
- a FastAPI control-plane API (`aegis_procure.api`) with the MCP server mounted at `/mcp`;
- a SQLite run store (`aegis_procure.run_store`) holding runs and a hash-chained H-CAIL audit trail;
- the human review endpoints (decision and final authorization), Server-Sent Events progress,
  and a read-only benchmark endpoint;
- `run_airgapped.sh`, a `Dockerfile`, `docker-compose.yml` and `scripts/verify_live_ollama.py`.

### 1.1 Final verification (task 12.2 gate, counts re-checked for this document)

| Check | Result |
|---|---|
| Full suite | **932 passed** = 225 Spec 1 + 433 Spec 2 + 274 Spec 3 (from the 12.2 gate run) |
| Collection re-checked now | `uv run pytest tests/ --co -q` → `932 tests collected` |
| Environment of the gate run | `AEGIS_MODE=airgapped`, `AEGIS_AIRGAP_STRICT=1`, deterministic backend |
| `uv run ruff check .` | All checks passed |
| `uv run ruff format --check .` | 65 files already formatted (re-run now: same result) |
| Frozen paths (`contracts.py`, `config.py`, `ingestion/`, `solvers/`) | `git diff --stat HEAD` empty, `git status --short` empty (re-checked now) |
| Benchmark `results_digest` | `86be69a15ed40f0296e8b48fec237eb57663111a1d95e3d6d77e329aecde7b61` |

The 932-test pass was not re-run for this document (the suite takes several minutes; `test_api.py`
alone is about 3.5 minutes). Only collection and ruff were re-run.

### 1.2 Spec 3 test counts per file (verified with `uv run pytest tests/ --co -q`)

| File | Tests |
|---|---|
| `tests/test_api.py` | 54 |
| `tests/test_benchmark.py` | 64 |
| `tests/test_deployment_artifacts.py` | 19 |
| `tests/test_run_store.py` | 95 |
| `tests/test_spec3_boundaries.py` | 13 |
| `tests/test_spec3_compat.py` | 12 |
| `tests/test_streamable_http_mcp.py` | 17 |
| **Spec 3 total** | **274** |

Spec 1 + Spec 2 files (unchanged counts): `test_airgap_guard` 32, `test_bid_leveling_agent` 20,
`test_compliance_agent` 20, `test_contracts` 130, `test_datasets` 34, `test_hcail_gate` 42,
`test_ingestion` 20, `test_llm_adapter` 64, `test_mcp_contracts` 127, `test_package_evidence` 8,
`test_pipeline` 25, `test_prequal_agent` 16, `test_risk_equivalents_agent` 20, `test_solvers` 43,
`test_telemetry_support` 30, `test_validator_service` 27 (= 658; the Wave 1 baseline).

---

## 2. Files created and modified

### 2.1 Created (all untracked in git; none in the Frozen_Paths)

| Path | Purpose |
|---|---|
| `src/aegis_procure/api.py` | FastAPI app, models, routes, SSE, error handling, `aegis-api` CLI |
| `src/aegis_procure/run_store.py` | SQLite run store, audit-chain verification, gate state machine |
| `benchmarks/__init__.py` | Package marker |
| `benchmarks/eval_archer.py` | Harness CLI and `run_benchmark` library entry |
| `benchmarks/scoring.py` | Union Accuracy engine |
| `benchmarks/dimensions.py` | Per-dimension prediction/gold extraction and matchers (only reader of `y_gold.json`) |
| `benchmarks/calibration.py` | Verdict precision/recall and hallucination metrics |
| `benchmarks/profiles.py` | Profile definitions, availability, modeled cost/latency |
| `benchmarks/baselines.py` | Naive baseline (deterministic text baseline and live single prompt) |
| `benchmarks/pareto.py` | Pareto frontier |
| `benchmarks/report.py` | Markdown report renderer |
| `benchmarks/modeled_assumptions.json` | Illustrative cost/latency assumptions (not billing data) |
| `benchmarks/results.json` | Committed deterministic benchmark output |
| `benchmarks/BENCHMARK_REPORT.md` | Human-readable report from the same result object |
| `run_airgapped.sh` | One-command strict air-gapped startup |
| `Dockerfile`, `.dockerignore`, `docker-compose.yml` | Container artifacts |
| `scripts/verify_live_ollama.py` | Live Ollama diagnostic (never run in deterministic mode) |
| `tests/test_api.py`, `test_benchmark.py`, `test_deployment_artifacts.py`, `test_run_store.py`, `test_spec3_boundaries.py`, `test_spec3_compat.py`, `test_streamable_http_mcp.py` | 274 tests |

### 2.2 Modified (additive only)

| File | Change | Justification |
|---|---|---|
| `src/aegis_procure/pipeline.py` | New optional keyword `stage_completed_observer: Callable[[StageExecutionStatus], None] \| None = None` on `run_procurement_pipeline`. A local `record()` appends each `StageExecutionStatus` and then calls the observer. Called once per stage in `STAGE_ORDER`: after success, after a recoverable failure, for a `SKIPPED` stage, and for each later stage skipped after a non-recoverable failure. Not called when `AirGapViolationError` or `PipelineInputError` propagates. Default `None` leaves behavior unchanged. | SSE `stage_completed` events need the status the moment a stage ends. The pre-existing `stage_observer` fires only before a stage. |
| `src/aegis_procure/services/hcail_gate.py` | (a) New enum member `AuditEntryKind.HUMAN_CLARIFICATION_REQUEST`. (b) New classmethod `HcailAuditTrail.from_entries(entries)` that rebuilds an in-memory trail from sealed entries and raises `AuditTrailIntegrityError` if an item is not a `ChainedAuditEntry` or the chain does not verify. (c) `_reviews()` now skips `HUMAN_CLARIFICATION_REQUEST` entries. | (a) The decision endpoint has a third choice, `REQUEST_CLARIFICATION`, that must be recorded in the chain. (b) The run store persists entries as rows and must rebuild a verified trail to append with the Spec 2 helpers. (c) A clarification request is not a review: without the filter, it would count as the one allowed review and block a later approval. |
| `pyproject.toml` | Added script `aegis-api = "aegis_procure.api:main"`; ruff `src` now includes `benchmarks`; pytest `pythonpath = ["src", "."]` so `benchmarks` is importable. | CLI entry, lint scope, test imports. |
| `.gitignore` | Added `data/aegis_runs.sqlite*`. | The run database is runtime state. |
| `.env.example` | Added `AEGIS_RUN_STORE_PATH`, `AEGIS_CORS_ORIGINS`, `AEGIS_API_HOST`, `AEGIS_API_PORT`. | Document the new variables. |

No change to `contracts.py`, `config.py`, `ingestion/` or `solvers/`.

---

## 3. Deployment contract

### 3.1 `run_airgapped.sh`

```
./run_airgapped.sh [--backend live|deterministic_test] [--port N] [--skip-benchmark] [--help|-h]
```

| Option | Default | Meaning |
|---|---|---|
| `--backend live\|deterministic_test` (also `--backend=...`) | `deterministic_test` | LLM backend. `live` needs a local Ollama with `gemma4:e4b` and `qwen3.5`. The backend is never switched automatically. |
| `--port N` (also `--port=N`) | `8000` | Port on `127.0.0.1`. Integer 1 to 65535. |
| `--skip-benchmark` | off | Do not run the benchmark before starting the API. |
| `--help`, `-h` | | Print usage, exit 0. |

The script always exports `AEGIS_MODE=airgapped`, `AEGIS_AIRGAP_STRICT=1`, `AEGIS_LLM_BACKEND=<backend>`,
`HF_HUB_OFFLINE=1`, and unsets `GEMINI_API_KEY`. It binds `127.0.0.1` only. It never downloads or syncs
packages. Steps: environment checks (uv, Python, `import aegis_procure`), dataset check/generation
and `--validate-only`, Ollama check (live only), benchmark (unless skipped), then `exec aegis-api`.

Benchmark step: deterministic runs `eval_archer.py --backend deterministic_test` (all profiles).
Live runs `eval_archer.py --backend live --profiles naive_single_prompt,aegis_airgapped_local`, which
overwrites `benchmarks/results.json` with a live result.

Exit codes:

| Code | Cause |
|---|---|
| 0 | `--help`, or `AEGIS_PREFLIGHT_ONLY=1` completed (`PREFLIGHT OK`), or normal server shutdown |
| 1 | Environment not prepared (uv or Python missing, `aegis_procure` not importable), dataset generation or validation failed, benchmark failed, `AEGIS_OLLAMA_URL` not loopback |
| 2 | Invalid or unknown argument, invalid `--backend`, invalid `--port` |
| 3 | Live backend: Ollama not reachable |
| 4 | Live backend: a required Ollama model is missing |
| 130 | Interrupted (SIGINT/SIGTERM) before the final `exec` |

Test and diagnostic overrides:

| Variable | Meaning |
|---|---|
| `AEGIS_UV_BIN` | uv executable to use (default `uv`). When set, the script uses `uv run --no-sync` instead of `.venv/bin`. |
| `AEGIS_OLLAMA_URL` | Ollama base URL for the live check. Refused unless the host is loopback. Default `http://127.0.0.1:11434`. |
| `AEGIS_PREFLIGHT_ONLY=1` | Run every check, print `PREFLIGHT OK`, exit 0 before the benchmark and the server. |

### 3.2 `aegis-api` CLI

```
uv run aegis-api [--host H] [--port N] [--allow-remote]
```

| Option | Env var | Default | Notes |
|---|---|---|---|
| `--host` | `AEGIS_API_HOST` | `127.0.0.1` | Strict air-gap allows only `127.0.0.1`, `::1`, `localhost`. |
| `--port` | `AEGIS_API_PORT` | `8000` | 1 to 65535. |
| `--allow-remote` | | off | Non-strict mode only: allows a non-loopback bind. Never allowed under `AEGIS_AIRGAP_STRICT=1`. |

Exit codes: 0 normal shutdown (Ctrl-C or SIGTERM), 2 invalid options (argparse; empty host), 3 bind
refused (non-loopback host under strict mode, or without `--allow-remote`). Logs go to stderr through
the redaction filter. uvicorn is started with `timeout_graceful_shutdown=30` (seconds), `access_log=False`,
`server_header=False`. There is no authentication.

### 3.3 URLs (default `http://127.0.0.1:8000`)

| URL | Content |
|---|---|
| `/api/...` | REST API (section 4) |
| `/api/health` | Health |
| `/docs` | FastAPI Swagger UI |
| `/mcp` | MCP streamable-HTTP endpoint. Use exactly `/mcp`; `/mcp/` answers 307. |

Any other path outside `/api` and `/mcp` returns the standard error body with 404 `NOT_FOUND`.

### 3.4 Environment variables

| Variable | Used by | Default | Meaning |
|---|---|---|---|
| `AEGIS_MODE` | `config.AegisSettings` | `airgapped` | `airgapped`, `cloud`, `hybrid_pareto`. The API overrides it per request (`mode`). |
| `AEGIS_AIRGAP_STRICT` | `config.AegisSettings` | `1` (true) | Strict loopback-only network guard. Forced on for `mode: "airgapped"` requests. |
| `AEGIS_LLM_BACKEND` | `llm_adapter` | `deterministic_test` | `deterministic_test` or `live`. A request may override with `llm_backend`. |
| `AEGIS_DATA_DIR` | `server.data_root()` | `<repo>/data` | Directory holding package folders and shared catalogs. |
| `AEGIS_RUN_STORE_PATH` | `run_store` | `<repo>/data/aegis_runs.sqlite` | SQLite file for runs and audit events. Created on startup. |
| `AEGIS_CORS_ORIGINS` | `api` | `http://localhost:5173,http://127.0.0.1:5173` | Comma-separated explicit origins. A wildcard or malformed entry stops startup with `ConfigurationError`. |
| `AEGIS_API_HOST`, `AEGIS_API_PORT` | `aegis-api` | `127.0.0.1`, `8000` | Bind address and port. |
| `OLLAMA_HOST` | `AegisSettings` | `http://127.0.0.1:11434` | Ollama base URL. Health and preflight probe it only if the host is loopback. |
| `OLLAMA_FAST_MODEL` | `AegisSettings` | `gemma4:e4b` | Fast extraction model. |
| `OLLAMA_REASON_MODEL` | `AegisSettings` | `qwen3.5` | Reasoning model. |
| `OLLAMA_KEEP_ALIVE` | `AegisSettings` | `2m` | Model keep-alive. |
| `GEMINI_API_KEY` | `AegisSettings` | unset | Needed only for live cloud/hybrid runs. Never logged. |
| `GEMINI_FAST_MODEL`, `GEMINI_REASON_MODEL` | `AegisSettings` | `gemini-2.5-flash`, `gemini-2.5-pro` | Cloud model names. |
| `HF_HUB_OFFLINE` | Hugging Face / Docling | set to `1` by the script and the image | The API also sets it to `1` for the duration of a live cloud/hybrid run and restores it. |
| `AEGIS_CLOUD_PRICING_PATH` | `telemetry_support` | unset | JSON file with cloud pricing for cost computation. |

### 3.5 Docker

`docker-compose.yml` defines two profiles. No profile starts by default.

| Profile | Command | Behavior |
|---|---|---|
| `airgapped` | `docker compose --profile airgapped run --rm aegis-airgapped [args]` | `AEGIS_MODE=airgapped`, `AEGIS_AIRGAP_STRICT=1`, backend `${AEGIS_LLM_BACKEND:-deterministic_test}`, no credentials. Attached to an `internal: true` network. Binds `127.0.0.1` in the container. **No published ports.** |
| `cloud` | `GEMINI_API_KEY=... docker compose --profile cloud up` | `AEGIS_MODE=cloud`, strict off, binds `0.0.0.0` with `--allow-remote`, publishes `127.0.0.1:8000:8000` only. Key comes from the caller's environment. |

Image: `python:3.12-slim-bookworm`, uv copied from `ghcr.io/astral-sh/uv:0.13.6`, `uv sync --frozen --no-dev`,
non-root user `aegis` (uid 10001), `ENTRYPOINT ["aegis-api"]`, `HF_HUB_OFFLINE=1`,
`TRANSFORMERS_OFFLINE=1`, `AEGIS_RUN_STORE_PATH=/app/data/aegis_runs.sqlite`. Ollama and Docling models are
not in the image (Docling falls back to `pdfplumber`). Volumes `aegis_data` and `aegis_benchmarks`.

Limitations (by design; details in section 9): the air-gapped container cannot be reached from the host,
and live Ollama inside the container is unsupported. For a reachable air-gapped API with local models,
run `./run_airgapped.sh` natively.

---

## 4. REST API reference

Base: `http://127.0.0.1:8000`. All bodies are JSON (`Content-Type: application/json`) except the SSE
endpoint (section 5). Request bodies reject unknown fields (`extra="forbid"` → 422). Timestamps are
ISO 8601 UTC; most API timestamps end in `Z`; fields stored as raw text (`human_decision.decided_at`,
`final_authorization.authorized_at`, SSE `timestamp`, `summary.completed_at`) use `+00:00`.

### 4.1 Cross-cutting behavior

- **CORS**: allowed origins come from `AEGIS_CORS_ORIGINS`. Methods `GET`, `POST`. Allowed headers
  `Content-Type`, `X-Request-ID`. Exposed header `X-Request-ID`. Credentials off.
- **Request id**: every response (including errors and SSE) carries `X-Request-ID`. A client-supplied
  value is kept only if it matches `[A-Za-z0-9._-]{1,64}`; otherwise a new UUID hex is generated.
- **Pipeline lock**: runs execute one at a time (one `asyncio.Lock`). A second run request waits.
- **Persistence**: a run is stored only after the pipeline finished. A failed or cancelled run leaves no row.
- **No authentication**. `reviewer` and `authorizer` are caller-asserted strings (section 6.6).

### 4.2 Error body and error codes

Every API failure uses one shape:

```json
{"error": {"code": "RUN_NOT_FOUND", "message": "Run not found.", "request_id": "6c95b72e96754f0f86c0e635369abe2e"}}
```

| Field | Type | Notes |
|---|---|---|
| `error.code` | string | Stable machine-readable code (table below) |
| `error.message` | string | Human-readable; secrets and host paths redacted; at most 1000 characters |
| `error.request_id` | string | Same value as the `X-Request-ID` response header |

| HTTP | `code` | When |
|---|---|---|
| 400 | `INVALID_PACKAGE_NAME` | `package_id` is not `[A-Za-z0-9._-]+` (for example `../etc`), or is `.`/`..`. Observed message: `Invalid package name: expected letters, digits, '.', '_' or '-'.` |
| 403 | `AIRGAP_VIOLATION` | The pipeline attempted non-loopback network access under strict mode |
| 404 | `PACKAGE_NOT_FOUND` | Valid name, no such package (message `Unknown package.`) |
| 404 | `RUN_NOT_FOUND` | Unknown run, or a `run_id` that is not a UUID (message `Run not found.`; the input is never echoed) |
| 404 | `NOT_FOUND` | Unknown path |
| 405 | `METHOD_NOT_ALLOWED` | Wrong method on a known path; `Allow` header is set |
| 409 | `INVALID_GATE_TRANSITION` | Decision or authorization not allowed in the current state (section 6.3) |
| 409 | `AUDIT_CHAIN_INVALID` | Stored audit chain does not verify; the change is refused |
| 409 | `PIPELINE_INPUT_MISSING` | A required input file of the package is missing |
| 422 | `VALIDATION_ERROR` | Bad request body or query (schema, enum, length, malformed JSON), or a reviewer/authorizer/notes the store rejects (for example an id that names the machine gate) |
| 422 | `CLOUD_NOT_CONFIGURED` | Live cloud or hybrid run requested and `GEMINI_API_KEY` is not configured |
| 500 | `PIPELINE_STAGE_FAILED` | A non-recoverable stage failed |
| 500 | `CONFIGURATION_ERROR` | Invalid AEGIS settings or invalid `AEGIS_LLM_BACKEND` |
| 500 | `INTERNAL_ERROR` | Unhandled error; message carries a `ref` that appears in the server log |
| 503 | `LLM_BACKEND_UNAVAILABLE` | Live backend requested and Ollama is unreachable or a required model is missing (see limitation 9.1) |
| 503 | `RUN_STORE_UNAVAILABLE` | The SQLite store failed |
| any | `HTTP_<status>` | Any other HTTP exception status |

Real error samples:

```json
// POST /api/pipeline/run  {"package_id":"../etc","mode":"airgapped"}  → 400
{"error":{"code":"INVALID_PACKAGE_NAME","message":"Invalid package name: expected letters, digits, '.', '_' or '-'.","request_id":"1cab7cbee87c4190ad3d84975ad8e70d"}}

// POST /api/pipeline/run  {"package_id":"package_zzz","mode":"airgapped"}  → 404
{"error":{"code":"PACKAGE_NOT_FOUND","message":"Unknown package.","request_id":"4f5786c4390a4b9a8aa0c043c7db8fd7"}}

// POST /api/pipeline/run  {"package_id":"package_a_switchgear","mode":"nope"}  → 422
{"error":{"code":"VALIDATION_ERROR","message":"Invalid request: body.mode: literal_error (expected='airgapped', 'cloud' or 'hybrid_pareto')","request_id":"85de51953d3f4907acbeabd645fd9676"}}

// malformed JSON body → 422
{"error":{"code":"VALIDATION_ERROR","message":"Invalid request: body.1: json_invalid","request_id":"bc8cf7bef8364ee3abdfa5d2e1567052"}}

// POST /api/runs/<unknown uuid>/hcail-decision → 404
{"error":{"code":"RUN_NOT_FOUND","message":"Run not found.","request_id":"6c95b72e96754f0f86c0e635369abe2e"}}

// POST /api/runs/<pending run>/authorize → 409
{"error":{"code":"INVALID_GATE_TRANSITION","message":"run 'ae0ad3ac-d3aa-4c6b-9454-45d5a06e4a74' is PENDING_HUMAN_REVIEW; final authorization needs APPROVED","request_id":"e8df960149914b82b0425608dae9208e"}}

// POST /api/runs/<approved run>/hcail-decision → 409
{"error":{"code":"INVALID_GATE_TRANSITION","message":"run 'ae0ad3ac-d3aa-4c6b-9454-45d5a06e4a74' is APPROVED; no further decision is allowed","request_id":"201b065a3efe44789dca6bc97db6ab30"}}
```

Validation messages list `field: error_type (constraint=value)`; the offending input value is never echoed.
A non-canonical run id (for example `not-a-uuid`) returns 404 `RUN_NOT_FOUND`, not 422.

### 4.3 Endpoint index

| Method | Path | Success | Purpose |
|---|---|---|---|
| GET | `/api/health` | 200 | System status |
| GET | `/api/packages` | 200 | Discovered packages |
| GET | `/api/packages/{package_id}/provenance` | 200 | Data origin inventory |
| POST | `/api/pipeline/run` | 200 | Run the pipeline, return the stored run |
| POST | `/api/pipeline/run/stream` | 200 (SSE) | Run the pipeline with stage events |
| GET | `/api/runs` | 200 | Run summaries, newest first |
| GET | `/api/runs/{run_id}` | 200 | One run with H-CAIL state |
| POST | `/api/runs/{run_id}/hcail-decision` | 200 | Human APPROVE / REJECT / REQUEST_CLARIFICATION |
| POST | `/api/runs/{run_id}/authorize` | 200 | Human final authorization |
| GET | `/api/runs/{run_id}/audit-trail` | 200 | Audit events and chain verification |
| GET | `/api/benchmarks` | 200 | `benchmarks/results.json` with `available` |
| POST | `/mcp` | 200 | MCP streamable HTTP (not REST; section 4.13) |

### 4.4 `GET /api/health`

Never fails because Ollama or the settings are unavailable. The Ollama probe is `GET <OLLAMA_HOST>/api/tags`
(a model list, not inference) with a 1.5 s timeout, performed only for loopback hosts.

Response (real sample, Ollama running locally):

```json
{
  "status": "ok",
  "version": "0.1.0",
  "mode": "airgapped",
  "airgap_strict": true,
  "llm_backend": "deterministic_test",
  "ollama_reachable": true,
  "ollama_models": ["gemma4-16k:latest", "gemma4:e4b", "qwen3.5-16k:latest", "qwen3.5:latest"],
  "required_models_present": true,
  "packages_available": 2,
  "run_store_ok": true,
  "ollama_probe_note": null
}
```

| Field | Type | Notes |
|---|---|---|
| `status` | `"ok"` \| `"degraded"` | `degraded` if the backend setting is invalid, settings fail to load, or the run store check fails. Ollama being down does **not** degrade it. |
| `version` | string | Server version |
| `mode` | string \| null | `airgapped`, `cloud`, `hybrid_pareto`; null if settings are invalid |
| `airgap_strict` | bool \| null | null if settings are invalid |
| `llm_backend` | string | `deterministic_test`, `live`, or `invalid` |
| `ollama_reachable` | bool | |
| `ollama_models` | string[] | Sorted model names reported by Ollama |
| `required_models_present` | bool | `OLLAMA_FAST_MODEL` and `OLLAMA_REASON_MODEL` present (an untagged name matches any tag; a tagged name matches exactly) |
| `packages_available` | int | Count of valid packages |
| `run_store_ok` | bool | |
| `ollama_probe_note` | string \| null | Reason when the probe failed or was skipped |

### 4.5 `GET /api/packages`

Packages are discovered at call time: any subdirectory of the data directory with `schedule_cpm.json`
that also has requirement documents, vendor quotes and IFC revisions. No code change is needed to add one.

```json
[
  {
    "package_id": "package_a_switchgear",
    "name": "Package A Switchgear",
    "csi_division": "26",
    "description": "2 BIM revision(s) (hyperion_revA, hyperion_revB), 4 vendor quote(s), 2 requirement document(s) (RFI_104_Addendum, Spec_Div26_262413).",
    "bim_revisions": ["hyperion_revA", "hyperion_revB"],
    "quote_count": 4,
    "has_gold_oracle": true,
    "provenance_files": ["CWICR_PROVENANCE.md", "DATASET_CONTRACT.md", "cwicr_rates.sqlite", "oem_equivalents.json", "vendor_prequal_registry.json"]
  },
  {
    "package_id": "package_b_chiller_ood",
    "name": "Package B Chiller Ood",
    "csi_division": "23",
    "description": "2 BIM revision(s) (titan_revA, titan_revB), 3 vendor quote(s), 2 requirement document(s) (RFI_209_Addendum, Spec_Div23_236416).",
    "bim_revisions": ["titan_revA", "titan_revB"],
    "quote_count": 3,
    "has_gold_oracle": true,
    "provenance_files": ["CWICR_PROVENANCE.md", "DATASET_CONTRACT.md", "cwicr_rates.sqlite", "oem_equivalents.json", "vendor_prequal_registry.json"]
  }
]
```

| Field | Type | Notes |
|---|---|---|
| `package_id` | string | Directory name; use it as the `package_id` everywhere |
| `name` | string | Display name derived from the id (`name` is cosmetic; do not parse it) |
| `csi_division` | string \| null | Two digits, from the requirement document ids |
| `description` | string | Generated summary |
| `bim_revisions` | string[] | IFC revision ids |
| `quote_count` | int | Vendor quote PDFs |
| `has_gold_oracle` | bool | Whether `y_gold.json` exists (never read by the API) |
| `provenance_files` | string[] | Shared knowledge-base files present in the data directory |

### 4.6 `GET /api/packages/{package_id}/provenance`

Errors: 400 `INVALID_PACKAGE_NAME`, 404 `PACKAGE_NOT_FOUND`. The id is matched against discovered names and is
never joined into a path.

```json
{
  "package_id": "package_a_switchgear",
  "cwicr_provenance": {"title": "CWICR Unit-Rate Database Provenance", "summary": "`cwicr_rates.sqlite` is generated by `data/generate_datasets.py`.", "sha256": "b2c332ec...2721"},
  "dataset_contract": {"title": "AEGIS-PROCURE Dataset Contract (Spec 2)", "summary": "Binding contract between the dataset generator ...", "sha256": "cc76716c...6941"},
  "artifacts": [
    {"path": "package_a_switchgear/RFI_104_Addendum.pdf", "kind": "pdf", "role": "raw", "size_bytes": 4403, "sha256": "93ac095f...7344"},
    {"path": "CWICR_PROVENANCE.md", "kind": "markdown", "role": "raw", "size_bytes": 946, "sha256": "b2c332ec...2721"}
  ],
  "provenance": {
    "cwicr": {
      "derived_planning_rates": true,
      "notice": "AEGIS-CWICR-* identifiers are derived planning rates generated for this project. They are not official CWICR codes and not official, independently verified quotations."
    },
    "oem_catalog": {
      "family_count": 8,
      "families_with_unverified_attributes": 7,
      "note": "Unverified attributes are never treated as verified; they yield MANUAL_CHECK."
    },
    "vendor_registry": {"synthetic": true, "disclosure": "<text from vendor_prequal_registry.json>"},
    "notice": "Procurement packages, vendor records and rates are synthetic test data. Attributes listed as unverified in the OEM catalog are never treated as verified and resolve to MANUAL_CHECK."
  }
}
```

(The real sample lists 14 artifacts: the package PDFs, IFC files, quotes and `schedule_cpm.json`, then the five shared files. SHA-256 values are shortened here.)

| Field | Type | Notes |
|---|---|---|
| `cwicr_provenance`, `dataset_contract` | `{title: string\|null, summary: string\|null, sha256: string\|null}` | First `#` heading, first paragraph and digest of the Markdown file; nulls if unreadable |
| `artifacts[].path` | string | Relative to the data directory |
| `artifacts[].kind` | `"pdf"\|"ifc"\|"json"\|"markdown"\|"sqlite"\|"other"` | By file suffix |
| `artifacts[].role` | `"raw"\|"derived"` | Always `raw` in practice; `y_gold.json` is excluded from the inventory |
| `artifacts[].size_bytes`, `sha256` | int, string | |
| `provenance.cwicr` | object | `derived_planning_rates` is always `true` |
| `provenance.oem_catalog` | object | `family_count`, `families_with_unverified_attributes` (both null if the catalog is unreadable), `note` |
| `provenance.vendor_registry` | object | `synthetic: true` and the registry's own disclosure text |
| `provenance.notice` | string | General synthetic-data notice |

### 4.7 `POST /api/pipeline/run`

Runs the six stages, persists the run, returns the stored run. Synchronous. The captured deterministic runs reported `latency_ms` of 282 to 348, while the Wave 1 notes measured
25 to 45 s per run when Docling weights load (see section 9). Use the SSE endpoint for progress and set a generous client timeout.

Request:

```json
{"package_id": "package_a_switchgear", "mode": "airgapped"}
```

| Field | Type | Required | Values |
|---|---|---|---|
| `package_id` | string, 1 to 256 chars | yes | A package from `/api/packages` |
| `mode` | enum | yes | `airgapped`, `cloud`, `hybrid_pareto` |
| `llm_backend` | enum \| null | no | `live`, `deterministic_test`. Omitted/null: use `AEGIS_LLM_BACKEND` |

Behavior: `mode: "airgapped"` always runs with strict air-gap on. A `cloud` or `hybrid_pareto` request with the
deterministic backend runs deterministically (real sample: HTTP 200, `mode: "cloud"`, `airgap_enforced: true`
because the process runs strict). A live request is preflighted before the pipeline starts: live cloud/hybrid
needs `GEMINI_API_KEY` (else 422 `CLOUD_NOT_CONFIGURED`); live airgapped/hybrid needs Ollama reachable with the
two required models (else 503 `LLM_BACKEND_UNAVAILABLE`). The backend is never switched silently.

Response 200: a run detail (section 4.8), here with `result` and `summary` abbreviated and the audit trail shown in full:

```json
{
  "run_id": "ae0ad3ac-d3aa-4c6b-9454-45d5a06e4a74",
  "package_id": "package_a_switchgear",
  "mode": "airgapped",
  "llm_backend": "deterministic_test",
  "airgap_enforced": true,
  "created_at": "2026-12-06T11:20:40.533533Z",
  "completed_at": "2026-12-06T11:20:40.881535Z",
  "gate_status": "PENDING_HUMAN_REVIEW",
  "recommended_action": "RECOMMEND_AWARD",
  "recommended_vendor_id": "VEND-APEX-001",
  "hallucination_count": 0,
  "latency_ms": 347.9732080013491,
  "cost_usd": 0.0,
  "cost_status": "zero_local",
  "audit_chain_valid": true,
  "authorization_state": "MACHINE_RECOMMENDATION",
  "result": { "...": "Spec 1 ProcurementPipelineResult, see 4.9" },
  "summary": { "...": "PipelineRun.to_summary(), see 4.9" },
  "machine_recommendation": {
    "audit_entry_id": "HCAIL-000000-dc3091a769591ec6",
    "authorization_state": "MACHINE_RECOMMENDATION",
    "decision": "RECOMMEND_AWARD",
    "recommended_vendor_id": "VEND-APEX-001"
  },
  "human_decision": null,
  "audit_trail": [
    {
      "seq": 0,
      "run_id": "ae0ad3ac-d3aa-4c6b-9454-45d5a06e4a74",
      "timestamp": "2026-12-06T11:20:40.879755Z",
      "actor_type": "machine",
      "actor_id": "aegis_procure.services.hcail_gate",
      "action": "GATE_DECISION",
      "notes": "Machine recommendation: RECOMMEND_AWARD; not an award.",
      "prev_hash": "0000000000000000000000000000000000000000000000000000000000000000",
      "entry_hash": "dc3091a769591ec60c1147e57818dd5ac7dbf0e2f03465aa2020fc287839c3fc",
      "entry_id": "HCAIL-000000-dc3091a769591ec6"
    }
  ]
}
```

Package B (`package_b_chiller_ood`) real result, same fields: `recommended_action: "ESCALATE_MANUAL_CHECK"`,
`recommended_vendor_id: null`, `gate_status: "PENDING_HUMAN_REVIEW"`, `machine_recommendation.decision:
"ESCALATE_MANUAL_CHECK"`.

### 4.8 `GET /api/runs/{run_id}` and the run models

`GET /api/runs/{run_id}` returns the same `RunDetailOut` as `POST /api/pipeline/run`, read from the store
(sample `run_get_after_authorize.json` shows it after authorization). 404 `RUN_NOT_FOUND` for an unknown or non-UUID id.

**`RunSummaryOut`** (items of `GET /api/runs`; also the first 14 fields of the detail):

| Field | Type | Notes |
|---|---|---|
| `run_id` | string (UUID) | |
| `package_id` | string | |
| `mode` | string | `airgapped`, `cloud`, `hybrid_pareto` |
| `llm_backend` | string | `deterministic_test` or `live` |
| `airgap_enforced` | bool | From pipeline telemetry |
| `created_at`, `completed_at` | datetime | |
| `gate_status` | enum | `PENDING_HUMAN_REVIEW`, `APPROVED`, `REJECTED`, `CLARIFICATION_REQUESTED` |
| `recommended_action` | string | Machine gate decision: `RECOMMEND_AWARD`, `HOLD_FOR_CLARIFICATION`, `ESCALATE_MANUAL_CHECK` |
| `recommended_vendor_id` | string \| null | Null unless the machine recommends a vendor |
| `hallucination_count` | int | Invalid citations found by the Validator Service |
| `latency_ms` | float | Wall-clock pipeline time (measured) |
| `cost_usd` | float | From telemetry |
| `cost_status` | string | `zero_local`, `computed`, `unknown` |

**`RunDetailOut`** adds:

| Field | Type | Notes |
|---|---|---|
| `audit_chain_valid` | bool | Fresh verification of the stored chain on every read |
| `authorization_state` | enum | `MACHINE_RECOMMENDATION`, `HUMAN_APPROVED`, `FINAL_AUTHORIZED`, `HUMAN_REJECTED` |
| `result` | object | Spec 1 `ProcurementPipelineResult` (never changes after creation) |
| `summary` | object | `PipelineRun.to_summary()` |
| `machine_recommendation` | object | Immutable snapshot of the gate decision at creation: `audit_entry_id`, `authorization_state` (always `MACHINE_RECOMMENDATION`), `decision`, `recommended_vendor_id` |
| `human_decision` | object \| null | Null until a human acts; see section 6.4 |
| `audit_trail` | `AuditEventOut[]` | Section 4.12 |

`GET /api/runs` query parameters:

| Param | Type | Default | Validation |
|---|---|---|---|
| `package_id` | string | none | 1 to 256 chars |
| `gate_status` | enum | none | The four gate statuses; other values → 422 |
| `limit` | int | 100 | 1 to 500; otherwise 422 |

Response: array of `RunSummaryOut`, newest first (real sample, abbreviated to the Package A item):

```json
[
  {
    "run_id": "ae0ad3ac-d3aa-4c6b-9454-45d5a06e4a74",
    "package_id": "package_a_switchgear",
    "mode": "airgapped",
    "llm_backend": "deterministic_test",
    "airgap_enforced": true,
    "created_at": "2026-12-06T11:20:40.533533Z",
    "completed_at": "2026-12-06T11:20:40.881535Z",
    "gate_status": "APPROVED",
    "recommended_action": "RECOMMEND_AWARD",
    "recommended_vendor_id": "VEND-APEX-001",
    "hallucination_count": 0,
    "latency_ms": 347.9732080013491,
    "cost_usd": 0.0,
    "cost_status": "zero_local"
  }
]
```

### 4.9 `result` and `summary` contents

`result` is the Spec 1 `ProcurementPipelineResult` (`src/aegis_procure/contracts.py`), serialized with
`model_dump(mode="json")`. Do not expect this document to restate every field; use the contract names.

| `result` key | Spec 1 model | Real content (Package A) |
|---|---|---|
| `package_id`, `pipeline_id`, `completed_at` | | `"package_a_switchgear"`, `"package_a_switchgear::pipeline"`, timestamp |
| `compliance_report` | `ComplianceReport` | `report_id`, `package_id`, `generated_at`, `results[]` (per requirement: `requirement_id`, `verdict`, `claimed_value`, `required_value`, `unit_normalized`, `citations[]`, ...) |
| `bid_leveling_report` | `BidLevelingReport` | `vendor_bids[]` with `base_quoted_total_usd`, `plug_cost_total_usd`, `revision_adjustment_total_usd`, `true_landed_cost_usd`, `line_items[]` (`line_id`, `price_status`, `unit_price`, `extended_amount`, `cwicr_id`, `citation`, ...), `plug_adjustments[]`, `clarification_traces[]` |
| `schedule_risk_report` | `ScheduleRiskReport` | `nodes[]` (`node_id`, `depends_on`, `is_critical_path`, `supplier_lead_time_weeks_p50`), `forecasts[]` (`node_id`, `p50_weeks`, `p80_weeks`, `p95_weeks`, `expected_slip_days_p80`, `ld_exposure_usd`, `slip_probability`, `risk_drivers`), `equivalents[]` (`original_requirement_id`, `candidate_oem_sku`, `candidate_description`, `match_confidence`, `citation`) |
| `prequalification_report` | `PrequalificationReport` | `scorecards[]` (`vendor_id`, `verdict`, `risk_triggers`, `bid_value_usd`, `bonding_capacity_usd`, `citations[]`, ...) |
| `gate_decision` | `HcailGateDecision` | `decision`, `rationale`, `requires_human_approval`, `triggering_verdicts` (Verdict[]), `decided_at` |
| `validation_report` | `AuditValidationReport` | `report_id`, `is_valid`, `checks_performed[]` (strings like `doc_id:150`), `inconsistencies_found[]`, `generated_at` |
| `provenance` | `ProvenanceCitation[]` | 129 flat citations in Package A |
| `telemetry` | `TelemetryRecord[]` | 4 records: `mode`, `airgap_enforced`, `models_used`, `input_tokens`, `output_tokens`, `cost_usd`, `latency_ms` |

Citation (`ProvenanceCitation`), real example:

```json
{"bbox": [42.0, 78.0, 142.0, 96.0], "cwicr_id": null, "doc_id": "Spec_Div26_262413", "ifc_guid": null, "oem_sku": null, "page_no": 4, "quote": "26-2413-2.2.A", "row_idx": 1, "section": "2.2.A", "source_type": "pdf_table"}
```

Verdict values everywhere: `PASS`, `FAIL`, `ALERT`, `MANUAL_CHECK`, `NA`. A bid `price_status` includes
`PRICED`, `INCLUDED_ZERO` and `BLANK_MISSING` (distinct states; the benchmark treats them as unequal).

`summary` (`PipelineRun.to_summary()`), real top-level keys:

| Key | Type | Notes |
|---|---|---|
| `pipeline_id`, `package_id`, `completed_at` | string | |
| `execution_status` | `"COMPLETED"\|"PARTIAL"` | `PARTIAL`: at least one specialist stage produced no output |
| `failed_stages` | string[] | Stage ids |
| `stages[]` | `{stage, sequence_no, status, procurement_status, reason, error}` | `status` ∈ `SUCCEEDED`, `EXECUTION_FAILED`, `SKIPPED`; `procurement_status` ∈ `CLEAN`, `FINDINGS`, `NOT_EVALUATED` |
| `gate` | object | `decision`, `recommended_vendor_id`, `requires_human_approval`, `authorization_state`, `triggering_verdicts`, `package_findings[]`, `per_vendor{vendor_id: {decision, reasons[]}}` |
| `validation` | `{is_valid, inconsistency_count, alert_finding_count}` | |
| `provenance_count` | int | |
| `telemetry` | object | `tokens_reported`, `cost_status`, `missing_specialists[]`, `pipeline{...}`, `specialists[]` (each: `specialist`, `mode`, `airgap_enforced`, `models_used`, `input_tokens`, `output_tokens`, `cost_usd`, `tokens_reported`, `cost_status`, `call_count`, `live_call_count`, `inference_sources[]`) |

Real `summary.gate.per_vendor` for Package A:

```json
{
  "VEND-APEX-001":     {"decision": "RECOMMEND_AWARD",       "reasons": []},
  "VEND-MERIDIAN-003": {"decision": "HOLD_FOR_CLARIFICATION", "reasons": ["LD_EXPOSURE"]},
  "VEND-NEXUS-004":    {"decision": "ESCALATE_MANUAL_CHECK",  "reasons": ["PREQUAL_ALERT", "UNRESOLVED_BID_LINE:A-02"]},
  "VEND-VOLTCORE-002": {"decision": "HOLD_FOR_CLARIFICATION", "reasons": ["COMPLIANCE_FAIL:26-2413-2.3.A", "COMPLIANCE_FAIL:RFI-104-R1"]}
}
```

In deterministic runs `inference_sources` is `["deterministic_fixture"]`, tokens are 0 and
`cost_status` is `zero_local`. A live run reports `live_call_count` > 0 and measured tokens where the
backend reported them.

### 4.10 `GET /api/runs/{run_id}/audit-trail`

```json
{
  "run_id": "ae0ad3ac-d3aa-4c6b-9454-45d5a06e4a74",
  "audit_chain_valid": true,
  "events": [
    {"seq": 0, "run_id": "ae0ad3ac-...", "timestamp": "2026-12-06T11:20:40.879755Z", "actor_type": "machine", "actor_id": "aegis_procure.services.hcail_gate", "action": "GATE_DECISION", "notes": "Machine recommendation: RECOMMEND_AWARD; not an award.", "prev_hash": "0000...0000", "entry_hash": "dc3091a7...39c3fc", "entry_id": "HCAIL-000000-dc3091a769591ec6"},
    {"seq": 1, "run_id": "ae0ad3ac-...", "timestamp": "2026-12-06T11:21:02.643648Z", "actor_type": "human", "actor_id": "a.reviewer", "action": "HUMAN_APPROVAL", "notes": "Verified evidence and recommendation.", "prev_hash": "dc3091a7...39c3fc", "entry_hash": "916b952e...d20d46", "entry_id": "HCAIL-000001-916b952e80daef39"},
    {"seq": 2, "run_id": "ae0ad3ac-...", "timestamp": "2026-12-06T11:21:02.658190Z", "actor_type": "human", "actor_id": "j.doe", "action": "FINAL_AUTHORIZATION", "notes": "", "prev_hash": "916b952e...d20d46", "entry_hash": "21a818dd...7211e6", "entry_id": "HCAIL-000002-21a818ddaaba4a31"}
  ]
}
```

(Hashes shortened with `...` here; the real values are 64 hex characters.)

### 4.11 `POST /api/runs/{run_id}/hcail-decision`

Request:

```json
{"decision": "APPROVE", "reviewer": "a.reviewer", "notes": "Verified evidence and recommendation."}
```

| Field | Type | Constraint |
|---|---|---|
| `decision` | enum | `APPROVE`, `REJECT`, `REQUEST_CLARIFICATION` |
| `reviewer` | string | Trimmed, 1 to 128 chars |
| `notes` | string | Trimmed, 1 to 2000 chars (required, not optional) |

Response 200 (`DecisionResponseOut`), real sample:

```json
{
  "run_id": "ae0ad3ac-d3aa-4c6b-9454-45d5a06e4a74",
  "gate_status": "APPROVED",
  "authorization_state": "HUMAN_APPROVED",
  "machine_recommendation": {
    "audit_entry_id": "HCAIL-000000-dc3091a769591ec6",
    "authorization_state": "MACHINE_RECOMMENDATION",
    "decision": "RECOMMEND_AWARD",
    "recommended_vendor_id": "VEND-APEX-001"
  },
  "human_decision": {
    "decision": "APPROVE",
    "reviewer": "a.reviewer",
    "notes": "Verified evidence and recommendation.",
    "decided_at": "2026-12-06T11:21:02.643648+00:00",
    "audit_entry_id": "HCAIL-000001-916b952e80daef39"
  },
  "audit_chain_valid": true,
  "audit_trail": [ "... all AuditEventOut items, including the new one ..." ]
}
```

Errors: 404 `RUN_NOT_FOUND`; 409 `INVALID_GATE_TRANSITION` (run already `APPROVED` or `REJECTED`), 409
`AUDIT_CHAIN_INVALID`; 422 `VALIDATION_ERROR` (bad body, or a reviewer id that names the machine gate).

### 4.12 `POST /api/runs/{run_id}/authorize`

Request:

```json
{"authorizer": "j.doe", "notes": "Final authorization recorded."}
```

| Field | Type | Constraint |
|---|---|---|
| `authorizer` | string | Trimmed, 1 to 128 chars |
| `notes` | string | Trimmed, 1 to 2000 chars |

Response 200 (`AuthorizationResponseOut` = `DecisionResponseOut` plus `final_authorization`), real sample:

```json
{
  "run_id": "ae0ad3ac-d3aa-4c6b-9454-45d5a06e4a74",
  "gate_status": "APPROVED",
  "authorization_state": "FINAL_AUTHORIZED",
  "machine_recommendation": { "...": "unchanged" },
  "human_decision": {
    "decision": "APPROVE",
    "reviewer": "a.reviewer",
    "notes": "Verified evidence and recommendation.",
    "decided_at": "2026-12-06T11:21:02.643648+00:00",
    "audit_entry_id": "HCAIL-000001-916b952e80daef39"
  },
  "audit_chain_valid": true,
  "audit_trail": [ "... 3 events; seq 2 is FINAL_AUTHORIZATION with notes \"\" ..." ],
  "final_authorization": {
    "audit_entry_id": "HCAIL-000002-21a818ddaaba4a31",
    "authorized_at": "2026-12-06T11:21:02.658190+00:00",
    "authorized_vendor_id": "VEND-APEX-001",
    "authorizer": "j.doe",
    "notes": "Final authorization recorded."
  }
}
```

`human_decision` in the authorize response (and in later `GET /api/runs/{id}`) stays the approval record. The
authorization is under `final_authorization` (the `GET` detail also carries it inside `human_decision.final_authorization`).
Errors: 404 `RUN_NOT_FOUND`; 409 `INVALID_GATE_TRANSITION` (run is not `APPROVED`, the machine decision is not
`RECOMMEND_AWARD` with a vendor, or already authorized); 409 `AUDIT_CHAIN_INVALID`; 422 `VALIDATION_ERROR`.

**`AuditEventOut`** (used in every audit trail array):

| Field | Type | Notes |
|---|---|---|
| `seq` | int | 0-based position in the chain |
| `run_id` | string | |
| `timestamp` | datetime | Time recorded |
| `actor_type` | `"machine"\|"human"` | |
| `actor_id` | string | Machine: `aegis_procure.services.hcail_gate`. Human: the caller-asserted id |
| `action` | enum | `GATE_DECISION`, `HUMAN_APPROVAL`, `HUMAN_REJECTION`, `FINAL_AUTHORIZATION`, `HUMAN_CLARIFICATION_REQUEST` |
| `notes` | string \| null | Display note; see 6.5 |
| `prev_hash` | string | 64 hex; the previous entry's `entry_hash` (zeros for `seq` 0) |
| `entry_hash` | string | 64 hex |
| `entry_id` | string | `HCAIL-<seq:06d>-<first 16 hex of entry_hash>` |

### 4.13 `GET /api/benchmarks`

Serves `benchmarks/results.json` exactly as the harness wrote it, plus `"available": true`. The API never
generates or modifies it. Structure in section 7.

| Situation | Response |
|---|---|
| File present and valid | 200: the full results object plus `"available": true` |
| File absent | 200: `{"available": false, "metrics": []}` |
| Unreadable | 200: `{"available": false, "metrics": [], "note": "Benchmark results could not be read."}` |
| Not valid JSON object | 200: `{"available": false, "metrics": [], "note": "Benchmark results file is not valid JSON; rerun the benchmark harness."}` |

The response is about 49 KB for the committed file.

### 4.14 `POST /mcp`

The MCP streamable-HTTP endpoint of the Spec 2 server, mounted by the same process. Send JSON-RPC with
`Accept: application/json, text/event-stream`. The server answers `text/event-stream` and issues an
`mcp-session-id` header on `initialize`. Real `initialize` result (abbreviated instructions):

```
HTTP/1.1 200 OK
content-type: text/event-stream
mcp-session-id: ab3842a796e242afa3311d0a54f7de07
x-request-id: 8651c6af53e14603adf07e888ac8eb16

event: message
data: {"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-03-26","capabilities":{"logging":{},"prompts":{"listChanged":true},"resources":{"subscribe":false,"listChanged":true},"tools":{"listChanged":true}},"serverInfo":{"name":"aegis-procure-mcp","version":"0.1.0"},"instructions":"AEGIS-PROCURE: air-gapped, deterministic construction procurement verification. ..."}}
```

Tools: `audit_bim_and_submittal_compliance`, `level_bids_and_clarify`, `forecast_disruption_and_equivalents`,
`vet_vendor_prequalification`, `run_procurement_pipeline`; each takes one required argument `package`. MCP tools
never record human decisions or authorizations; those exist only as REST endpoints. A UI should use REST.

---

## 5. SSE contract (`POST /api/pipeline/run/stream`)

Request body: identical to `POST /api/pipeline/run` (section 4.7). Because the stream is a POST, use
`fetch` with a readable stream; `EventSource` cannot send a body.

### 5.1 Before the stream opens

The request is validated and preflighted before any stream starts. Package errors (400, 404), body errors (422),
`CLOUD_NOT_CONFIGURED` (422) and `LLM_BACKEND_UNAVAILABLE` (503) are ordinary JSON error responses with
the standard error body, not SSE events. A 200 response means the stream is open.

Response headers: `Content-Type: text/event-stream`, `Cache-Control: no-cache`, `X-Accel-Buffering: no`,
`X-Request-ID`.

### 5.2 Frame format

Each frame has an increasing numeric `id` (starting at 1), an `event` name and one compact JSON `data` line,
followed by a blank line. There are no comment/keep-alive frames. Real raw frames (Package B, deterministic):

```
id: 1
event: stage_started
data: {"type":"stage_started","run_id":"83599f6f-4f8f-4c9e-bf99-1e280e5c4016","stage":"compliance","sequence_no":1,"total_stages":6,"timestamp":"2026-12-06T11:20:47.139488+00:00"}

id: 2
event: stage_completed
data: {"type":"stage_completed","run_id":"83599f6f-4f8f-4c9e-bf99-1e280e5c4016","stage":"compliance","sequence_no":1,"status":"SUCCEEDED","elapsed_ms":6.586709001567215,"procurement_status":"FINDINGS","verdict_summary":{"results":21,"verdict:ALERT":1,"verdict:FAIL":1,"verdict:PASS":19},"reason":null}

id: 12
event: stage_completed
data: {"type":"stage_completed","run_id":"83599f6f-4f8f-4c9e-bf99-1e280e5c4016","stage":"hcail_gate","sequence_no":6,"status":"SUCCEEDED","elapsed_ms":0.32354198629036546,"procurement_status":"FINDINGS","verdict_summary":{"decision":"ESCALATE_MANUAL_CHECK","requires_human_approval":true,"package_findings":1},"reason":null}

id: 13
event: pipeline_completed
data: {"type":"pipeline_completed","run_id":"83599f6f-4f8f-4c9e-bf99-1e280e5c4016","gate_status":"PENDING_HUMAN_REVIEW","recommended_action":"ESCALATE_MANUAL_CHECK","recommended_vendor_id":null,"audit_chain_valid":true,"result":{"bid_leveling_report":{...},...},"summary":{"completed_at":"...","execution_status":"COMPLETED",...}}
```

A full successful run emits 13 frames: 6 × (`stage_started`, `stage_completed`) then `pipeline_completed`.

### 5.3 Events and payload fields

The `type` field in the data always equals the `event` name. `run_id` is the UUID the run will be stored under.

| Event | Field | Type | Notes |
|---|---|---|---|
| `stage_started` | `type` | string | `"stage_started"` |
| | `run_id` | string | |
| | `stage` | string | Stage id (5.4) |
| | `sequence_no` | int | 1 to 6 |
| | `total_stages` | int | Always 6 |
| | `timestamp` | string | ISO 8601 with `+00:00` |
| `stage_completed` | `type`, `run_id`, `stage`, `sequence_no` | | as above |
| | `status` | `"SUCCEEDED"\|"EXECUTION_FAILED"\|"SKIPPED"` | |
| | `elapsed_ms` | float \| null | Null when `SKIPPED` |
| | `procurement_status` | `"CLEAN"\|"FINDINGS"\|"NOT_EVALUATED"` | |
| | `verdict_summary` | object | Per-stage counts (below) |
| | `reason` | string \| null | Set for skipped or failed stages |
| `pipeline_completed` | `type`, `run_id` | | |
| | `gate_status` | string | Initial gate status, `PENDING_HUMAN_REVIEW` |
| | `recommended_action` | string | Machine gate decision |
| | `recommended_vendor_id` | string \| null | |
| | `audit_chain_valid` | bool | |
| | `result` | object | Same `result` as in `RunDetailOut` |
| | `summary` | object | Same `summary` as in `RunDetailOut` |
| `pipeline_error` | `type` | string | `"pipeline_error"` |
| | `run_id` | string | |
| | `code` | string | An error code from 4.2 (for example `PIPELINE_STAGE_FAILED`, `AIRGAP_VIOLATION`, `INTERNAL_ERROR`) |
| | `message` | string | Redacted, at most 1000 chars |
| | `stage` | string \| null | Last stage that had started, if any |

`verdict_summary` keys per stage, observed in the real stream (verdict keys appear only for verdicts that occur):

| Stage | Keys |
|---|---|
| `compliance` | `results`, `verdict:ALERT`, `verdict:FAIL`, `verdict:MANUAL_CHECK`, `verdict:PASS`, `verdict:NA` |
| `bid_leveling` | `vendor_bids`, `excluded_vendors`, `unresolved_lines`, `cnp_clarifications` |
| `schedule_risk` | `forecasts`, `equivalents`, `unresolved_vendors` |
| `prequalification` | `scorecards`, `unscored_vendors`, `verdict:*` |
| `validator` | `is_valid`, `inconsistencies`, `citations_checked`, `compliance_alert_verdicts`, `prequal_alert_verdicts` |
| `hcail_gate` | `decision`, `requires_human_approval`, `package_findings` |

The content for `SKIPPED` or failed stages was not observed in real output (the deterministic runs never skip);
the code passes the stage's `procurement_outcome` through.

`pipeline_completed` is emitted only **after** the run has been persisted, so `GET /api/runs/{run_id}` works as soon as you
receive it.

### 5.4 Stage ids and order

| `sequence_no` | `stage` |
|---|---|
| 1 | `compliance` |
| 2 | `bid_leveling` |
| 3 | `schedule_risk` |
| 4 | `prequalification` |
| 5 | `validator` |
| 6 | `hcail_gate` |

Order is fixed and always this one. A `SKIPPED` stage emits `stage_completed` only (no `stage_started`).
If a non-recoverable stage fails, you receive its `stage_completed` with `EXECUTION_FAILED`, then
`stage_completed` with `SKIPPED` for each later stage, then `pipeline_error` with `PIPELINE_STAGE_FAILED`.

### 5.5 Completion, failure and disconnect

- **Completion**: the stream ends right after `pipeline_completed`.
- **Failure**: the stream ends right after `pipeline_error`. The HTTP status is still 200 (headers were already sent). No run is stored. `AirGapViolationError` and missing-input errors raise before a stage reports, so they arrive as a `pipeline_error` without a preceding `stage_completed`.
- **Client disconnect**: the server polls every 0.5 s while idle. When it sees the disconnect it cancels the pipeline task. A cancelled run is not persisted. See limitation 9.2 for the race around the store write.
- **Queued runs**: if another run holds the pipeline lock, no event arrives until it is your turn.
- **Reconnect**: not supported. `id` values are per-stream counters and there is no resume. Start a new run.

---

## 6. H-CAIL contract

### 6.1 Value sets

| Name | Values |
|---|---|
| `gate_status` | `PENDING_HUMAN_REVIEW`, `APPROVED`, `REJECTED`, `CLARIFICATION_REQUESTED` |
| `authorization_state` | `MACHINE_RECOMMENDATION`, `HUMAN_APPROVED`, `FINAL_AUTHORIZED`, `HUMAN_REJECTED` |
| Machine decision (`recommended_action`) | `RECOMMEND_AWARD`, `HOLD_FOR_CLARIFICATION`, `ESCALATE_MANUAL_CHECK` |
| Human `decision` (request) | `APPROVE`, `REJECT`, `REQUEST_CLARIFICATION` |
| Audit `action` | `GATE_DECISION`, `HUMAN_APPROVAL`, `HUMAN_REJECTION`, `FINAL_AUTHORIZATION`, `HUMAN_CLARIFICATION_REQUEST` |

`gate_status` and `authorization_state` are derived from the audit events, not stored independently, and they
are checked against the chain on every write.

### 6.2 State machine

```
                         APPROVE                         authorize
PENDING_HUMAN_REVIEW ───────────────▶ APPROVED  ─────────────────────▶ APPROVED
(MACHINE_RECOMMENDATION)              (HUMAN_APPROVED)                 (FINAL_AUTHORIZED)
   │  ▲                                 terminal for decisions           terminal
   │  │ REQUEST_CLARIFICATION
   │  └──────────────┐
   │ REJECT          ▼
   │        CLARIFICATION_REQUESTED  ── APPROVE / REJECT / REQUEST_CLARIFICATION ──▶ (as above)
   ▼        (authorization_state stays MACHINE_RECOMMENDATION)
REJECTED (HUMAN_REJECTED), terminal
```

Authorization does not change `gate_status`; it stays `APPROVED` and `authorization_state` becomes `FINAL_AUTHORIZED`.

### 6.3 Transition rules

| Current `gate_status` | `APPROVE` | `REJECT` | `REQUEST_CLARIFICATION` | `authorize` |
|---|---|---|---|---|
| `PENDING_HUMAN_REVIEW` | 200 → `APPROVED` | 200 → `REJECTED` | 200 → `CLARIFICATION_REQUESTED` | 409 |
| `CLARIFICATION_REQUESTED` | 200 → `APPROVED` | 200 → `REJECTED` | 200 (stays) | 409 |
| `APPROVED` | 409 | 409 | 409 | 200 once, if machine decision is `RECOMMEND_AWARD` with a vendor; otherwise 409; a second call 409 |
| `REJECTED` | 409 | 409 | 409 | 409 |

All 409s are `INVALID_GATE_TRANSITION`. 422 `VALIDATION_ERROR` covers a body that fails the schema, and a
`reviewer`/`authorizer` that names the machine gate. A human may approve a `HOLD_FOR_CLARIFICATION` or
`ESCALATE_MANUAL_CHECK` run per the code (approval records a review, not an award), but `authorize` then returns 409
because only a `RECOMMEND_AWARD` with a recommended vendor can be authorized. This path is covered by the store
rules above; it was not exercised in the captured samples.

### 6.4 `human_decision`

Null until the first human action. After a decision:

| Field | Type | Notes |
|---|---|---|
| `decision` | string | `APPROVE`, `REJECT`, `REQUEST_CLARIFICATION` |
| `reviewer` | string | Caller-asserted |
| `notes` | string | |
| `decided_at` | string | ISO 8601 with `+00:00` |
| `audit_entry_id` | string | The chain entry for this decision |
| `final_authorization` | object (only in `GET /api/runs/{id}` after authorization) | `audit_entry_id`, `authorized_at`, `authorized_vendor_id`, `authorizer`, `notes` |

`machine_recommendation` never changes. The runs table rejects updates to `result_json` and
`gate_decision_json`, and the audit table rejects UPDATE and DELETE (SQLite triggers).

### 6.5 Audit trail and hash-chain semantics

- Each event's `entry_hash` is SHA-256 of the canonical JSON (sorted keys, compact separators) of
  `{"previous_hash": <prev_hash>, "entry": <hashed body>}`. The hashed body holds `sequence_no`, `kind`, `actor_type`,
  `actor_id`, `recorded_at`, `package_id`, `subject_entry_id` and `payload`.
- `prev_hash` of the first event is 64 zeros. `entry_id` is `HCAIL-<seq>-<first 16 hex of the hash>`.
- The `payload` is **not** exposed by the API, so a client cannot recompute the hashes from the API fields. Rely on
  `audit_chain_valid`, which the server recomputes on every read and checks again after every write.
- `notes` is a display column. It is cross-checked against the hashed payload: for approvals, rejections and
  clarification requests it must equal `payload.note`; for the machine entry it must equal the deterministic
  machine note. A mismatch makes the chain invalid.
- **Authorizer notes are not hash-covered.** The Spec 2 `record_final_authorization` takes no note, so the
  `FINAL_AUTHORIZATION` event has `notes: ""`. The authorizer's `notes` are stored only in `human_decision_json`
  under `final_authorization`, and are returned in `final_authorization.notes`. A change to them would not
  break the chain.
- Writes use one `BEGIN IMMEDIATE` transaction: re-read, verify chain, apply, insert event, update status, verify again, commit.
  Any failure rolls back.

### 6.6 Reviewer identity

`reviewer` and `authorizer` are free-text strings supplied by the caller. The API has no authentication, so
the identity is **caller-asserted and unauthenticated**. The only server check is that the string does not name
the machine gate. The UI must not present these values as verified identities.

### 6.7 Machine recommendation immutability

`machine_recommendation`, `result`, `recommended_action`, `recommended_vendor_id` and `package_id` never change
after creation. A human decision changes only `gate_status`, `authorization_state`, `human_decision`, and appends
audit events. No endpoint awards a vendor on its own; `FINAL_AUTHORIZED` records a human authorization.

---

## 7. Benchmark contract

### 7.1 Running the harness

```
uv run python benchmarks/eval_archer.py [--backend deterministic_test|live] [--packages all|id,id]
    [--profiles all|id,id] [--output PATH] [--report PATH] [--generated-at ISO8601] [--repetitions N]
```

| Option | Default | Notes |
|---|---|---|
| `--backend` | `deterministic_test` | `live` uses local Ollama (and Gemini for cloud profiles) |
| `--packages` | `all` | Comma-separated package ids |
| `--profiles` | `all` | Comma-separated profile ids (section 7.3) |
| `--output` | `benchmarks/results.json` | |
| `--report` | `benchmarks/BENCHMARK_REPORT.md` | |
| `--generated-at` | now (UTC) | Fixed timestamp for a reproducible file |
| `--repetitions` | 1 | Live latency averaging; integer ≥ 1 |

Exit codes: 0 success (skipped profiles are not failures), 2 invalid argument, 3 dataset invalid or `y_gold.json` missing,
4 internal error. Deterministic runs execute with `HF_HUB_OFFLINE=1` and strict air-gap on.

### 7.2 `results.json` top-level structure (real file)

```json
{
  "schema_version": 1,
  "generated_at": "2026-12-06T11:10:52Z",
  "execution_backend": "deterministic_test",
  "benchmark_notice": "Synthetic fixtures and modeled costs are not real-world measurements. Modeled cost is an assumption from benchmarks/modeled_assumptions.json, not a Gemini API charge.",
  "hardware_info": {"cpu_count": 10, "machine": "arm64", "memory_bytes": 17179869184, "platform": "macOS-27.0.1-arm64-arm-64bit", "python": "3.12.14"},
  "scoring_config": {"empty_set_policy": "vacuous_1.0_excluded_from_micro", "tolerances": {"compliance_value_abs": 1e-06, "usd_abs": 0.01}},
  "packages": ["package_a_switchgear", "package_b_chiller_ood"],
  "profiles": [ { "...": "section 7.4" } ],
  "metrics": [ { "...": "section 7.5" } ],
  "pareto_frontier": { "...": "section 7.7" },
  "results_digest": "86be69a15ed40f0296e8b48fec237eb57663111a1d95e3d6d77e329aecde7b61"
}
```

| Field | Type | Notes |
|---|---|---|
| `schema_version` | int | 1 |
| `generated_at` | string | `YYYY-MM-DDTHH:MM:SSZ` |
| `execution_backend` | string | `deterministic_test` or `live` (one backend per file) |
| `benchmark_notice` | string | Show it next to any benchmark chart |
| `hardware_info` | object | `platform`, `machine`, `python`, `cpu_count`, `memory_bytes` (nullable); no hostname or user |
| `scoring_config` | object | Tolerances and empty-set policy used |
| `packages` | string[] | Packages scored, in order |
| `profiles` | object[] | One entry per selected profile, in profile order |
| `metrics` | object[] | Flat list for executed profiles (7.5) |
| `pareto_frontier` | object | 7.7 |
| `results_digest` | string | 64 hex (7.8) |

`GET /api/benchmarks` adds `available: true` to this object.

### 7.3 Identifiers

Profile ids (fixed order): `naive_single_prompt`, `aegis_airgapped_local`, `aegis_cloud_frontier`, `aegis_hybrid_pareto`.
Package ids in the committed file: `package_a_switchgear`, `package_b_chiller_ood`. The flat `metrics` list uses the
extra `package_id` value `"aggregate"` for the all-package row.

| Profile | Description |
|---|---|
| `naive_single_prompt` | Single unguided prompt (live), or a documented deterministic text baseline |
| `aegis_airgapped_local` | Full AEGIS pipeline, strict air-gap, local Ollama models loaded sequentially |
| `aegis_cloud_frontier` | Full pipeline with cloud (Gemini) models |
| `aegis_hybrid_pareto` | Full pipeline, local extraction, cloud only for escalated items |

### 7.4 `profiles[]` entry

Executed profile (real, `aegis_airgapped_local`, `aggregate` abbreviated):

```json
{
  "profile_id": "aegis_airgapped_local",
  "description": "Full AEGIS pipeline, strict air-gap, local Ollama models loaded sequentially.",
  "execution_backend": "deterministic_test",
  "status": "executed",
  "skipped_reason": null,
  "models": {"inference": "deterministic_fixture"},
  "cost_basis": "modeled",
  "latency_basis": "modeled",
  "cost_status": "zero_local",
  "aggregate": {
    "metrics": {"avg_cost_usd": 0.0, "avg_latency_ms": 157500.0, "hallucination_rate": 0.0, "union_accuracy": 1.0},
    "per_dimension_breakdown": {
      "micro_accuracy": 1.0, "macro_accuracy": 1.0, "numerator": 201, "denominator": 201, "vacuous": false,
      "per_dimension": {
        "bid":        {"accuracy": 1.0, "numerator": 115, "denominator": 115, "vacuous": false},
        "compliance": {"accuracy": 1.0, "numerator": 46,  "denominator": 46,  "vacuous": false},
        "governance": {"accuracy": 1.0, "numerator": 22,  "denominator": 22,  "vacuous": false},
        "prequal":    {"accuracy": 1.0, "numerator": 7,   "denominator": 7,   "vacuous": false},
        "schedule":   {"accuracy": 1.0, "numerator": 11,  "denominator": 11,  "vacuous": false}
      }
    },
    "verdict_calibration": {
      "per_verdict": {
        "ALERT": {"tp": 2, "fp": 0, "fn": 0, "precision": 1.0, "precision_reason": null, "recall": 1.0, "recall_reason": null},
        "FAIL": {"tp": 4, "fp": 0, "fn": 0, "precision": 1.0, "precision_reason": null, "recall": 1.0, "recall_reason": null},
        "MANUAL_CHECK": {"tp": 1, "fp": 0, "fn": 0, "precision": 1.0, "precision_reason": null, "recall": 1.0, "recall_reason": null}
      },
      "total_gold": 53, "total_predicted": 53,
      "verdict_distribution": {"ALERT": 2, "FAIL": 4, "MANUAL_CHECK": 1, "NA": 0, "PASS": 46}
    },
    "hallucination": {"count": 0, "rate": 0.0, "verified_citations": 261, "total_citations": 261, "inconsistencies": 0, "rate_basis": "invalid_over_total_citations", "measurement": "validator_service"},
    "cost_status": "zero_local"
  },
  "per_package": {
    "package_a_switchgear":  { "...": "same keys as aggregate; per_dimension entries also carry matched[], missing[], spurious[], mismatched[]" },
    "package_b_chiller_ood": { "...": "same" }
  }
}
```

| Field | Type | Notes |
|---|---|---|
| `profile_id`, `description`, `execution_backend` | string | |
| `status` | `"executed"\|"skipped"` | |
| `skipped_reason` | string \| null | Set when `skipped` |
| `models` | object | Executed: `{"inference": "deterministic_fixture"}` (deterministic); cloud/hybrid add `modeled_fast: "gemini-2.5-flash"`, `modeled_reason: "gemini-2.5-pro"`. Skipped: `{}` |
| `cost_basis`, `latency_basis` | `"modeled"\|"measured"` \| null | Null when skipped. Always `modeled` in the committed file |
| `cost_status` | string \| null | `zero_local`, `computed`, `mixed`, null if skipped |
| `aggregate` | block \| null | Over all packages; null if skipped |
| `per_package` | `{package_id: block}` | `{}` if skipped |

Scope block (`aggregate` and each `per_package` entry):

| Field | Notes |
|---|---|
| `metrics` | `ArcherBenchmarkMetrics` (7.5) |
| `per_dimension_breakdown` | `micro_accuracy`, `macro_accuracy`, `numerator`, `denominator`, `vacuous`, `per_dimension{compliance,bid,schedule,prequal,governance}` each `{accuracy, numerator, denominator, vacuous}`. Only `per_package` blocks add `matched`, `missing`, `spurious`, `mismatched` key lists. The aggregate block omits the key lists. |
| `verdict_calibration` | `per_verdict` for `FAIL`, `ALERT`, `MANUAL_CHECK` (`tp`, `fp`, `fn`, `precision`, `recall`, with `*_reason` strings when a ratio is `null` because the denominator is 0), `total_gold`, `total_predicted`, `verdict_distribution` (all five verdicts) |
| `hallucination` | `count`, `rate`, `verified_citations`, `total_citations`, `inconsistencies`, `rate_basis`, `measurement` |
| `cost_status` | |
| `modeled_escalation_count` | Hybrid profile only (aggregate: 4) |

Skipped profile shape:

```json
{
  "profile_id": "aegis_cloud_frontier", "description": "...", "execution_backend": "live",
  "status": "skipped", "skipped_reason": "GEMINI_API_KEY not configured",
  "models": {}, "cost_basis": null, "latency_basis": null, "cost_status": null,
  "aggregate": null, "per_package": {}
}
```

Skip reasons (from `profiles.availability` and the harness): `GEMINI_API_KEY not configured` (live cloud or hybrid
profile without a key); `Ollama unavailable at <host>: <error>`; `required Ollama model(s) not installed: <names>`;
`live naive baseline failed: <failure>`. Deterministic runs never skip. A skipped profile is never replaced by a
deterministic result, has no rows in the flat `metrics` list, and appears in `pareto_frontier.*.excluded` with its reason.
A UI must handle `aggregate: null`.

### 7.5 `ArcherBenchmarkMetrics` and the flat `metrics` list

`ArcherBenchmarkMetrics` (Spec 1 contract, frozen):

| Field | Type | Range |
|---|---|---|
| `union_accuracy` | float | 0 to 1 |
| `hallucination_rate` | float | 0 to 1 |
| `avg_latency_ms` | float | ≥ 0 |
| `avg_cost_usd` | float | ≥ 0 |

`metrics[]` has one item per executed profile × (each package + `"aggregate"`); the committed file has 12 items.

```json
{"profile_id": "aegis_airgapped_local", "package_id": "aggregate", "metrics": {"avg_cost_usd": 0.0, "avg_latency_ms": 157500.0, "hallucination_rate": 0.0, "union_accuracy": 1.0}}
```

Real values in the committed file (identical for both packages and the aggregate, except naive):

| Profile | `union_accuracy` | `hallucination_rate` | `avg_latency_ms` | `avg_cost_usd` |
|---|---|---|---|---|
| `naive_single_prompt` | 0.2933 aggregate (A 0.2927, B 0.2941) | 0.0 | 800.0 | 0.0 |
| `aegis_airgapped_local` | 1.0 | 0.0 | 157500.0 | 0.0 |
| `aegis_cloud_frontier` | 1.0 | 0.0 | 33500.0 | 0.0637 |
| `aegis_hybrid_pareto` | 1.0 | 0.0 | 167500.0 | 0.02 |

### 7.6 Scoring rules

Union Accuracy per dimension: `matched / |predicted keys ∪ gold keys|`. A key only in gold is `missing`, only in the
prediction is `spurious`, on both sides but rejected by the matcher is `mismatched`. All three lower the score.

- **Empty-set policy** (`vacuous_1.0_excluded_from_micro`): a dimension with an empty union scores 1.0 and `vacuous: true`,
  and adds nothing to the micro numerator or denominator. If every dimension is vacuous, overall accuracy is 1.0 and vacuous.
- **Micro** = Σ numerators / Σ denominators over non-vacuous dimensions. **Macro** = unweighted mean of non-vacuous accuracies.
  `metrics.union_accuracy` is the micro value.
- **Tolerances**: USD 0.01 absolute; compliance numeric values 1e-6 absolute; quantities and match confidence 1e-9.
- **Hallucination** counts come only from the Validator Service (invalid citations over total checked citations).
  The naive baseline does not validate citations, so its rate is a placeholder 0.0 with
  `rate_basis` `not_applicable_deterministic_baseline` (or `not_applicable_live_baseline_citations_not_validated` live).
  Do not present the naive 0.0 as a measured result.
- **Dimensions** and keys:

| Dimension | Key | Match rule |
|---|---|---|
| `compliance` | `requirement_id` | verdict, `claimed_value`, `required_value`, `unit_normalized` equal (numbers within 1e-6) and gold `citation_doc_ids` ⊆ predicted citation doc ids |
| `bid` | `line::<vendor>::<line>` | `price_status` equal (`INCLUDED_ZERO` ≠ `BLANK_MISSING`) |
| | `plug::<vendor>::<line>` | `cwicr_id` equal and `plug_amount_usd` within 0.01 |
| | `landed::<vendor>` | four USD totals within 0.01, `landed_cost_complete` equal, `unresolved_line_ids` set equal |
| | `qty::<vendor>::<line>` | `(quoted_quantity, required_quantity)` equal |
| `schedule` | `<vendor>::<ld_milestone_node>` | `ld_class` equal, `ld_exposure_usd` ≥ gold lower bound, `(exposure > 2,000,000) == exceeds_2m`; only the contractual LD milestone forecast is scored |
| | `equiv::<requirement>::<sku>` | `match_confidence` equal and `citation.doc_id` equal |
| `prequal` | `vendor_id` | verdict, `risk_triggers` set, `bid_value_usd` (0.01) equal and gold citation doc ⊆ predicted |
| `governance` | `package::decision`, `package::recommended_vendor`, `package::findings`, `package::requires_human_approval`, `vendor::<id>::decision`, `vendor::<id>::reasons` | exact equality; reads only the machine gate, never a human decision |

### 7.7 Deviations from the original design

- **Extra `qty::` keys in the `bid` dimension.** The design listed line status, plugs and landed cost. The harness also scores
  `qty::<vendor>::<line>` (quoted and required quantity), which the existing `tests/test_pipeline.py::test_reports_match_gold`
  already compares. These raise the `bid` denominator (115 in the aggregate).
- **Governance findings prefix strip.** Gate package findings read `BIM_<VERDICT>:<requirement_id>` (for example `BIM_FAIL:...`);
  the gold keeps only the requirement id, so the matcher removes the `BIM_<WORD>:` prefix before comparing.
- **Equivalents compared on confidence and citation.** The design's "match type from a `MANUAL_CHECK:` description prefix" is not used.
  The matcher compares `match_confidence` and `citation.doc_id`, as the existing pipeline test does. (The description text still starts with
  `MANUAL_CHECK:` for unverified OEM attributes; see section 8.)
- **Compliance also compares `required_value` and `unit_normalized`**, not only the verdict and claimed value, as in the existing test.
- **Money tolerance 0.01 USD** relaxes the exact equality of the existing test.

### 7.8 Pareto and digest

`pareto_frontier` shape (real aggregate; each `per_package` entry has the same shape):

```json
{
  "aggregate": {
    "optimal": ["aegis_airgapped_local", "aegis_cloud_frontier", "naive_single_prompt"],
    "dominated": {"aegis_hybrid_pareto": ["aegis_airgapped_local"]},
    "excluded": {}
  },
  "per_package": {"package_a_switchgear": {"...": "same shape"}, "package_b_chiller_ood": {"...": "same shape"}}
}
```

| Field | Type | Notes |
|---|---|---|
| `optimal` | string[] | Profiles no other profile dominates |
| `dominated` | `{profile_id: string[]}` | Each dominated profile mapped to the profiles that dominate it |
| `excluded` | `{profile_id: string}` | Skipped, non-finite, or mixed-backend profiles with the reason |

Dominance: higher-or-equal accuracy, lower-or-equal cost and latency, and strictly better in at least one.
Only executed profiles with finite metrics and one shared `execution_backend` are compared; with mixed backends, the largest group
is compared and the rest are excluded with `mixed execution_backend: ...`. In the committed file the hybrid profile is dominated
by the air-gapped profile (higher modeled cost and latency, equal accuracy). The naive profile is optimal because it is cheapest and fastest,
despite its low accuracy.

`results_digest` is SHA-256 over the canonical JSON (sorted keys, compact separators) of the result **without**
`generated_at`, `hardware_info` and `results_digest`. Two deterministic runs on any machine produce the same digest. The
committed digest is `86be69a15ed40f0296e8b48fec237eb57663111a1d95e3d6d77e329aecde7b61`. A live result is not expected to reproduce.

### 7.9 `GET /api/benchmarks` and rerunning

See 4.13 for the endpoint. The UI should read `execution_backend`, `profiles[].status`, `cost_basis` and `latency_basis`
before labeling any number. To regenerate: `uv run python benchmarks/eval_archer.py` (deterministic, all profiles, overwrites
`benchmarks/results.json` and `BENCHMARK_REPORT.md`). `./run_airgapped.sh` runs it before starting the server unless `--skip-benchmark`.
With `--backend live` the script overwrites the file with a live result containing only the two profiles it runs.

---

## 8. Provenance notes

- **Synthetic vendor records.** `vendor_prequal_registry.json` and the vendor quotes are synthetic test fixtures, not real business records.
  The registry carries its own disclosure text, returned by the provenance endpoint.
- **`AEGIS-CWICR-*` rates.** These identifiers name derived planning rates generated by `data/generate_datasets.py` for this project.
  They are not official CWICR codes and not official, independently verified quotations.
- **Unverified OEM attributes.** The OEM catalog marks attributes as verified or unverified (7 of 8 families have unverified attributes).
  Unverified attributes are never treated as verified: matches that depend on them stay `MANUAL_CHECK`. Example from a real run: an
  equivalent for `ABB-RELIAGEAR-SG` is described as `MANUAL_CHECK: unverified catalog attribute(s) max_short_circuit_rating_ka, bus_conductor_material ...`.
- **Deterministic versus live.** In `deterministic_test` mode the specialists return deterministic fixtures
  and no model runs. In `live` mode, local models perform the extraction. Only a live run measures model behavior.
- **Modeled versus measured.** In the committed benchmark, cost and latency are **modeled** from `benchmarks/modeled_assumptions.json`
  (`cost_basis` and `latency_basis` are `modeled`). The file states these are illustrative round numbers, not billing data and not
  measurements. `cost_usd` and `latency_ms` on a stored run are measured wall time and telemetry for that run, and are `zero_local`/0 tokens for the deterministic backend.
- **The deterministic benchmark verifies the harness, not model quality.** `aegis_*` profiles score 1.0 because the deterministic
  fixtures reproduce the gold. The naive baseline's 0.29 is a documented text-parsing baseline, not a model.
- **All `aegis_*` profiles have equal accuracy by construction** in deterministic mode (one deterministic pipeline run is used for all
  three). They differ only in modeled cost and modeled latency. Do not read the Pareto chart as a model-quality comparison.

---

## 9. Known limitations and decisions

1. **Live backend failures map to 503 through a preflight, not through the adapter.** `llm_adapter.call_structured` catches
   `InferenceBackendError` and turns it into a failed parse, so specialists emit `MANUAL_CHECK`/`ALERT` instead of raising. A
   mid-run Ollama failure therefore yields a stored run with degraded findings, not a 503. The 503 comes from a preflight before the
   run (`GET <OLLAMA_HOST>/api/tags` and model check). The code still maps a raised `InferenceBackendError` to 503.
2. **Client-disconnect race.** On disconnect the server cancels the pipeline task. If the disconnect arrives after the run finished
   and during or just before the store write, the run can be persisted although the client never saw `pipeline_completed`. The run is
   then visible in `GET /api/runs`.
3. **Reviewer and authorizer are unauthenticated.** Any caller can supply any `reviewer`/`authorizer` string (6.6).
4. **Authorizer notes are not hash-covered** (6.5).
5. **No authentication or authorization on the API.** Intended for a client on the same machine. CORS only restricts browsers;
   it is not access control.
6. **The audit payload is not exposed**, so clients cannot recompute hashes (6.5).
7. **Docker air-gapped profile has no published ports**: strict mode refuses a non-loopback bind, and publishing a port needs `0.0.0.0`
   inside the container. Live Ollama inside the container is unsupported (the container's `127.0.0.1` is not the host, and the internal
   network has no route to the host). An optional Linux-only `network_mode: host` is documented in the compose file as a trade-off that gives up Docker-level isolation.
8. **Docker image tag.** The `uv` image is pinned to `ghcr.io/astral-sh/uv:0.13.6`; the tag was verified to exist with `docker manifest inspect`.
   `docker build` was **not run** (section 10).
9. **Docling cache incident.** During development, an early probe in non-strict cloud mode downloaded about 506 MB of Docling models to
   `~/.cache/huggingface`. The directory was moved to `~/.cache/huggingface.aegis-probe-backup`, and **can be deleted by the user**.
   Strict mode and `HF_HUB_OFFLINE=1` prevent this; the API sets `HF_HUB_OFFLINE=1` itself for live cloud/hybrid runs.
10. **Unintended live Ollama request.** During the task 12.2 smoke test, one live Ollama request was sent unintentionally. It was killed.
    No live result from it is used anywhere in this document or in the committed files.
11. **Graceful shutdown.** A 30 s graceful-shutdown timeout was added (`timeout_graceful_shutdown=30`), and SIGTERM is handled like Ctrl-C
    (exit 0 per the `main` docstring). SIGTERM **during an in-flight pipeline run is unproven**.
12. **Run duration.** Pipeline runs serialize on one lock. The Wave 1 probe measured 25 to 45 s per deterministic run, mostly loading cached Docling weights
    per PDF. The stored `latency_ms` of the captured sample runs was 282 to 348 ms. `test_api.py` takes about 3.5 minutes. Use SSE for progress and a generous client timeout.
13. **Unknown paths outside `/api`** reach the MCP mount gate; it answers with the standard error body, except `/mcp` and `/.well-known/*`, which go to the MCP app.
14. **Modeled benchmark numbers** are not measurements (section 8).

---

## 10. NOT verified

These were not executed or not confirmed. They are not claimed to work.

| Item | Status |
|---|---|
| Live Ollama pipeline through the API or `scripts/verify_live_ollama.py` | Not run in the final verification. The script exists and its exit codes are 0 (live observed, pipeline completed), 2 usage, 3 Ollama unreachable, 4 model missing, 5 pipeline failure or no live call observed. |
| Live benchmark (`--backend live`) | Not run. Skip behavior is covered by tests with injected probes only. |
| Live Gemini (cloud and hybrid profiles, cloud compose profile) | Not run. No key was used. |
| Docker image build and container air-gap run | `docker build` not run; the compose profiles were not started. Compose and Dockerfile content is checked by `test_deployment_artifacts.py` (static checks). |
| In-flight graceful shutdown | SIGTERM during a running pipeline not tested. |
| Concurrent run behavior under real load | Serialization by lock is covered by tests; no load test. |
| Frontend integration | No UI exists in this spec. |

The 932-test pass, ruff results and frozen-path check in section 1 are the executed verifications. Everything marked above is open.
