# AEGIS-PROCURE MCP

Air-gapped, neuro-symbolic, BIM-linked procurement specialist suite. It exposes a deterministic procurement audit pipeline to an orchestrating agent as typed FastMCP tools and to human reviewers through a local Control Tower UI. Built for the Kaya AI Grand Challenge, Track 03 (Vertical Agents + Private Deployment).

Python package: `aegis_procure` (`src/aegis_procure/`). Python 3.11+, managed with `uv`.

## 1. Overview

The system audits a procurement package (specification, RFI addendum, vendor quotes, IFC model revisions, schedule) and produces a **machine recommendation**. It never produces an award.

- **Five typed FastMCP tools**, served over `stdio` and `streamable-http` (`src/aegis_procure/server.py`):
  1. `audit_bim_and_submittal_compliance`
  2. `level_bids_and_clarify`
  3. `forecast_disruption_and_equivalents`
  4. `vet_vendor_prequalification`
  5. `run_procurement_pipeline` (runs the full fixed-order pipeline)
- **Orchestrator:** Kaya AI's Amber is the intended MCP client. `amber_client_demo.py` is a stand-in MCP client that spawns the server over stdio with the MCP Python SDK.
- **Fixed pipeline order:** Compliance, Bid Leveling and CNP, Schedule Risk and Equivalents, Vendor Pre-Qualification, Validator Service, H-CAIL Gate. An LLM cannot reorder or skip stages.
- **Five-state verdicts:** every check emits one of `PASS | FAIL | ALERT | MANUAL_CHECK | NA`. Missing, corrupted or ambiguous evidence is never guessed.
- **Machine recommendation versus human authorization.** The pipeline ends at the H-CAIL Gate with a status such as `RECOMMEND_AWARD` or `ESCALATE_MANUAL_CHECK` and a gate status of `PENDING_HUMAN_REVIEW`. A human reviewer must approve (or reject, or request clarification) through the H-CAIL review endpoint, and a separate final authorization step is allowed only after approval of a `RECOMMEND_AWARD` run. `MANUAL_CHECK`, `ALERT` and award recommendations always require a human. No LLM authorizes an award.

## 2. Architecture

```mermaid
flowchart TB
    Amber["Kaya AI Amber (orchestrator, MCP client)"]
    UI["Control Tower UI (React + Vite)"]
    API["FastAPI bridge (REST + SSE, /api)"]
    MCP["FastMCP server (stdio / streamable-http)"]

    subgraph PIPE["Deterministic pipeline (fixed order)"]
        direction LR
        S1["1 Compliance"] --> S2["2 Bid Leveling + CNP"] --> S3["3 Schedule Risk + Equivalents"] --> S4["4 Vendor Pre-Qualification"] --> S5["5 Validator Service"] --> S6["6 H-CAIL Gate"]
    end

    subgraph SPEC["Specialists (workers)"]
        direction LR
        A1["compliance_agent"]
        A2["bid_leveling_agent"]
        A3["risk_equivalents_agent"]
        A4["prequal_agent"]
    end

    ING["Ingestion: Docling / pdfplumber, IFC bridge"]
    SOL["Solvers: Z3 + Python (no LLM imports)"]
    VAL["Validator Service"]
    HG["H-CAIL Gate (human authorization)"]
    TEL["Telemetry support"]
    OLL["Local Ollama: gemma4:e4b, qwen3.5"]
    CLOUD["Optional cloud inference (non-strict only)"]
    STORE[("Run store + hash-chained audit trail (SQLite)")]

    Amber -->|MCP tools| MCP
    UI -->|HTTP / SSE| API
    API --> PIPE
    MCP --> PIPE
    PIPE --> SPEC
    SPEC --> ING
    SPEC --> SOL
    SPEC -->|extraction, drafting, rationale only| OLL
    SPEC -.->|optional| CLOUD
    S5 --- VAL
    S6 --- HG
    PIPE --> TEL
    API --> STORE
    HG --> STORE
```

**Epistemic firewall.** LLMs may only extract structured information, draft clarifications and synthesize evidence-grounded rationale. Arithmetic, unit conversion, engineering inequalities, bid accounting, the fixed-seed 5,000-trial Monte Carlo (P50/P80/P95), liquidated-damages exposure and compliance proofs run in `src/aegis_procure/solvers/`, which does not import or call any LLM. Every finding must cite a verifiable source identifier (`doc_id`, `page_no`, `row_idx`, `bbox`, `ifc_guid`, `cwicr_id` or `oem_sku`), and the Validator Service checks citations.

**Architectural and research foundations.** The design draws on the following ideas. They are used as architectural inspiration only. This project claims no affiliation with their authors and no experimental validation of those works.

| Foundation | How it informs the design |
|---|---|
| Reliability-LLM | Strict separation of LLM extraction from deterministic calculation. |
| ARCHER | Fixed execution order and the five-state verdict space; union-accuracy style benchmark. |
| AORCHESTRA | Each specialist gets an explicit `(Instruction, Curated_Context, Minimal_Tools, Model_Tier)` tuple. |
| MAS-DecStream / LLM-MR-CNP | Bounded two-round clarification (`cfp`, `propose`, `refine`) and worker, service and support agent separation. |
| H-CAIL | Human authorization gate for high-stakes and uncertain outcomes. |

## 3. Quickstart

Prerequisites: `uv`, Node.js and npm. Nothing is downloaded at run time in strict air-gap mode, so the Python environment (`uv sync`) and UI dependencies must be installed beforehand.

### Backend (strict air-gap)

```bash
./run_airgapped.sh                              # deterministic_test backend (default)
./run_airgapped.sh --backend deterministic_test
./run_airgapped.sh --backend live               # needs local Ollama with gemma4:e4b and qwen3.5
./run_airgapped.sh --port 8000 --skip-benchmark
```

The script exports `AEGIS_MODE=airgapped` and `AEGIS_AIRGAP_STRICT=1`, checks the environment and datasets, runs the benchmark (unless skipped), then starts `aegis-api` on `127.0.0.1` (default port 8000). It never switches backend on failure. `AEGIS_PREFLIGHT_ONLY=1 ./run_airgapped.sh` runs the checks and exits.

The same process mounts the MCP streamable-HTTP endpoint at `/mcp`. A standalone MCP server is available through `uv run aegis-mcp` (`--transport stdio|streamable-http`).

### Control Tower UI

```bash
cd ui && npm install && npm run dev
```

Vite serves on `localhost` (it bound to `[::1]` in verification, so use `http://localhost:<port>`, not `127.0.0.1`). The dev server proxies `/api` to `http://127.0.0.1:8000`, so start the backend on port 8000 first. If the backend is unreachable, the UI shows the banner "Backend offline - viewing fixture preview" and renders clearly labeled illustrative fixtures (`ILLUSTRATIVE FIXTURE`). Fixtures are invented, the preview audit trail is empty, and the UI never shows "Chain Verified" in preview. Use Reconnect to return to live data.

Views: pipeline stepper (six stages, live over SSE), BIM compliance, bid leveling matrix with CNP drawer, schedule risk and OEM equivalents, H-CAIL gate panel (review, then final authorization), audit timeline, provenance drawer and citation popovers, telemetry strip, executive summary, and the benchmark Pareto view.

### Amber MCP client demo

```bash
uv run python amber_client_demo.py                                  # Package A
uv run python amber_client_demo.py --package package_b_chiller_ood  # Package B
uv run python amber_client_demo.py --json > result.json
```

The demo launches the server as a child process over stdio, lists the five tools, calls `run_procurement_pipeline` and prints the audit report. It defaults to `AEGIS_MODE=airgapped`, `AEGIS_AIRGAP_STRICT=1`, `AEGIS_LLM_BACKEND=deterministic_test`.

### Packages

- **Package A** (`data/package_a_switchgear/`): switchgear, with IFC revisions A and B, specification, RFI addendum, four vendor quotes and a schedule.
- **Package B** (`data/package_b_chiller_ood/`): unseen out-of-distribution chiller package, with three vendor quotes.

Run either from the UI package selector, from `POST /api/pipeline/run` or `POST /api/pipeline/run/stream` (SSE), or through the demo with `--package`.

**Custom packages.** `GET /api/packages` discovers packages from the data directory. A custom package therefore needs to be a folder under `data/` that the discovery and dataset validation accept, in the same layout as the two packages above (specification and addendum PDFs, `quotes/` PDFs, IFC revision files, `schedule_cpm.json`, `y_gold.json`). Package names are validated against the discovered list. No upload endpoint exists, and the vendor registry and OEM catalog (`data/vendor_prequal_registry.json`, `data/oem_equivalents.json`) are shared files.

### Live Ollama diagnostic (not run in this project's final gate)

```bash
uv run python scripts/verify_live_ollama.py [--package PACKAGE_ID]
```

Runs the six-stage pipeline against local Ollama under strict air-gap with the live backend and reports what happened. Exit codes: 0 live execution observed, 2 usage error, 3 Ollama unreachable, 4 model missing, 5 pipeline failure. It is available but was **not run** during verification of this project.

## 4. Verified results

Measured during the Spec 4 Verification Gate, from commands run and files read.

| Check | Result |
|---|---|
| Backend tests, `uv run pytest tests/ -q` (strict air-gap, `deterministic_test`) | `932 passed, 1 warning in 253.15s (0:04:13)`; no failures, no skips. The warning is a third-party `DeprecationWarning`. |
| Frontend `npx tsc --noEmit` | exit 0 |
| Frontend `npm run build` | exit 0 |
| API smoke test (`ui/scripts/smoke-api.mjs`), direct to API | 28 passed, 0 failed |
| API smoke test through the Vite `/api` proxy | 30 passed, 0 failed |
| `AEGIS_PREFLIGHT_ONLY=1 ./run_airgapped.sh` | exit 0, `PREFLIGHT OK` |

The smoke test covered health, packages, provenance, benchmarks, SSE runs for Package A and B (13 frames each), run retrieval and history, audit trail, review then authorize, and error shapes. Not verified: incremental (non-burst) SSE delivery through the proxy, and the exact SIGTERM exit code of the API.

### Benchmark (`benchmarks/results.json`, `benchmarks/BENCHMARK_REPORT.md`)

**Deterministic harness verification. Cost and latency are modeled, not measured. This verifies the harness, not model quality. The `aegis_*` profiles are equal by construction.**

Backend `deterministic_test`; `cost_basis` and `latency_basis` are `modeled` for all profiles; generated `2026-12-06T11:10:52Z`. Aggregate over Package A and Package B.

| Profile | Union accuracy | Modeled avg cost (USD) | Modeled avg latency (ms) | Verified / total citations | Hallucination rate |
|---|---|---|---|---|---|
| `naive_single_prompt` (baseline) | 0.2933 | 0.0 | 800 | 0 / 0 | 0.0 (placeholder, `not_applicable_deterministic_baseline`) |
| `aegis_airgapped_local` | 1.0 | 0.0 | 157500 | 261 / 261 | 0.0 |
| `aegis_cloud_frontier` | 1.0 | 0.0637 | 33500 | 261 / 261 | 0.0 |
| `aegis_hybrid_pareto` | 1.0 | 0.02 | 167500 | 261 / 261 | 0.0 |

- Air-gapped execution cost is reported as `0.0` USD (`cost_status` `zero_local`), a modeled assumption.
- Cloud and hybrid costs are computed from assumptions in `benchmarks/modeled_assumptions.json` (modeled `gemini-2.5-flash` and `gemini-2.5-pro`), not from any Gemini API charge.
- Hallucination rate for `aegis_*` profiles is invalid citations over total citations as judged by the Validator Service. The naive baseline has no citations, so its rate is not applicable.
- The Pareto frontier lists `aegis_airgapped_local`, `aegis_cloud_frontier` and `naive_single_prompt` as optimal and `aegis_hybrid_pareto` as dominated by `aegis_airgapped_local`. Because accuracy is 1.0 by construction in deterministic mode, this is not a model-quality comparison.

## 5. Data provenance and limitations

- **CWICR rates are derived planning values.** `data/cwicr_rates.sqlite` is generated offline by `data/generate_datasets.py`. Identifiers use the project namespace `AEGIS-CWICR-DIV{23|26}-NNN` (`is_source_native_id = 0`) and are not official DDC-CWICR codes. Rates are project-modeled, not published CWICR rates. See `data/CWICR_PROVENANCE.md`.
- **Vendor registry is synthetic.** `data/vendor_prequal_registry.json` and the vendor quotes are generated fixtures, not real vendors or real decisions.
- **OEM equivalents are partly unverified.** In `data/oem_equivalents.json`, 7 of 8 families carry attributes marked unverified (as also reported by the provenance endpoint's `families_with_unverified_attributes`). Unverified attributes are never treated as verified and resolve to `MANUAL_CHECK`.
- **Deterministic harness versus live inference.** All reported results come from the deterministic backend (fixtures). Live Ollama inference was not exercised for these results.
- **Not verified in this project:** live Ollama (including `scripts/verify_live_ollama.py`), Gemini or any cloud inference, and Docker. `docker build` and `docker compose` were never run.
- **Air-gap limits.** Strict mode blocks non-loopback outbound connections (`AirGapViolationError`), and the API binds `127.0.0.1`. The Docker `airgapped` profile publishes no ports, so the API is not reachable from the host in that profile. Strict mode does not sandbox the process beyond the in-process network guard.
- **No authentication.** Reviewer and authorizer identities are self-reported and unauthenticated. The API is intended for local use only.
- **Authorizer notes are outside the hash chain.** The `FINAL_AUTHORIZATION` audit event does not hash the notes; they are stored in `human_decision.final_authorization.notes`, and the UI labels them accordingly.
- **Fields not exposed by the API.** The pipeline result does not carry the BIM structured diff (`BimDiffDelta`), the Z3 proof, savings figures or per-field confidence, so the UI does not display them.
- **Benchmark figures are modeled.** Cost and latency come from assumptions, and the synthetic fixtures are not real-world measurements.

## Repository layout

```text
src/aegis_procure/   contracts, config, ingestion, solvers, specialists, services, server, api, pipeline
data/                dataset generator, CWICR SQLite, OEM catalog, vendor registry, packages A and B
benchmarks/          ARCHER harness, results.json, BENCHMARK_REPORT.md
ui/                  Control Tower (React, Vite, Tailwind, Recharts)
scripts/             verify_live_ollama.py
tests/               backend test suite
```
