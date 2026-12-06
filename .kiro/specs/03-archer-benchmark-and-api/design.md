# Design Document: 03-archer-benchmark-and-api

## Overview

Spec 3 adds four things on top of the finished Spec 1 (frozen contracts and solvers) and Spec 2 (datasets, specialists, pipeline, MCP server):

1. **ARCHER benchmark harness** (`benchmarks/`): exact Union Accuracy scoring against both `y_gold.json` oracles, four execution profiles, calibration metrics, Pareto frontier, `results.json` and `BENCHMARK_REPORT.md`.
2. **Persistent run store** (`src/aegis_procure/run_store.py`): SQLite runs plus an append-only hash-chained audit table.
3. **FastAPI control plane** (`src/aegis_procure/api.py`): REST, SSE streaming, human H-CAIL decisions, and the existing FastMCP server mounted at `/mcp`.
4. **Deployment and diagnostics** (`run_airgapped.sh`, `Dockerfile`, `docker-compose.yml`, `scripts/verify_live_ollama.py`).

No procurement logic is rebuilt. The API and the harness both call `aegis_procure.pipeline.run_procurement_pipeline`. The React UI is Spec 4 and is out of scope.

### Inspection findings that drive the design

These were verified against the repository, not taken from the original prompts.

| Finding | Evidence | Design consequence |
|---|---|---|
| Regression baseline is 658 tests (225 Spec 1, 433 Spec 2). | `pytest --co` collects 658; Spec 2 summary agrees. | New work is measured as "658 plus Spec 3 tests, none failing". |
| `ArcherBenchmarkMetrics` has exactly four fields: `union_accuracy`, `hallucination_rate`, `avg_latency_ms`, `avg_cost_usd`. It carries no profile or package id. | `contracts.py` | Profile and package identity, per-dimension data, calibration and Pareto data live in separate metadata beside each frozen record. |
| `run_procurement_pipeline(inputs, settings, *, router, backend, now, audit_trail, transport, stage_observer, monotonic)` returns a `PipelineRun`. `stage_observer` fires only before a stage. | `pipeline.py` | `stage_completed` SSE events need a real completion hook. One additive optional keyword is added (decision D2). |
| `PipelineRun` carries `gate` (`GateOutcome` with per-vendor reasons), `validation` (`ValidationOutcome` with per-citation checks), `stages`, telemetry and `to_summary()`. | `pipeline.py` | The harness scores governance from `run.gate` and counts hallucinations from `run.validation.citation_results`. |
| `record_human_approval` allows exactly one review per gate decision. There is no clarification entry kind. | `hcail_gate.py` | The required `CLARIFICATION_REQUESTED` then re-review path needs one additive enum member (decision D3). |
| `HcailAuditTrail` can only load from a JSONL file path. `_entry_from_record` and `_entry_is_sound` are private. | `hcail_gate.py` | The run store needs a public way to rebuild and verify a trail from rows. One additive classmethod is added (decision D3). |
| `GateOutcome` is used by the human helpers only through `package_id`, `decision`, `recommended_vendor_id`, `audit_entry_id`. | `hcail_gate.py` | The API can rebuild a minimal outcome from the persisted gate entry, without storing live objects. |
| `AegisMode.CLOUD` with strict mode off and the deterministic backend made the pipeline start Docling and the HF Hub (the probe timed out). Cloud mode with strict mode on ran cleanly in deterministic mode. | Probe run during inspection | Deterministic cloud and hybrid profiles keep strict mode on (the deterministic backend never routes to a model). Live cloud runs set `HF_HUB_OFFLINE=1`. |
| fastmcp 4.2.7, mcp 2.3.0, fastapi 0.165.1, starlette 1.10.0, uvicorn 0.55.0 are installed. `FastMCP.http_app(path=...)` returns a Starlette app exposing a `lifespan`. | `pip list`, introspection | `/mcp` is mounted from `mcp.http_app`, with the lifespan composed through `AsyncExitStack` (decision D6). |
| `pyproject.toml` already depends on fastapi, uvicorn, httpx, fastmcp, mcp, pytest-asyncio. `pytest` uses `pythonpath = ["src"]`. | `pyproject.toml` | No new runtime dependency. `pythonpath` gains `"."` so tests can import the `benchmarks` package. |
| `server.py` already provides `data_root()`, `discover_package_names()`, `redact_text()`, `_check_http_bind()`, `EXIT_BIND_REFUSED`, and `PipelineToolResult`. | `server.py` | The API reuses these instead of duplicating discovery, redaction and bind policy. |
| `y_gold.json` keys and the §J rules are in `data/DATASET_CONTRACT.md`. Contractual LD is the single forecast `{vendor_id}::{ld_milestone_node_id}`. | `DATASET_CONTRACT.md` §E, §F, §J7 | The scoring engine reads the milestone id from each package's `schedule_cpm.json`, never from a package name. |

### Key decisions

**D1. Reuse, do not rebuild.** The API and benchmark call the existing pipeline. Business logic is not copied. Static tests scan `api.py`, `run_store.py` and `benchmarks/` for package, vendor and document literals, extending the Spec 2 zero-package-branching rule.

**D2. One additive pipeline hook.** `run_procurement_pipeline` gains an optional keyword `stage_completed_observer: Callable[[StageExecutionStatus], None] | None = None`. It is called after a stage's status is appended, for succeeded, failed and skipped stages. The default `None` leaves every existing call unchanged. This makes SSE `stage_completed` events report real elapsed time and real verdict summaries instead of fabricated progress.

**D3. Two additive H-CAIL changes.** In `services/hcail_gate.py`: (a) a new `AuditEntryKind.HUMAN_CLARIFICATION_REQUEST` member, and (b) a public classmethod `HcailAuditTrail.from_entries(entries)` that rebuilds an in-memory trail from `ChainedAuditEntry` objects and raises `AuditTrailIntegrityError` if the chain is broken. No hash algorithm changes and no existing signature changes. A clarification entry sets `subject_entry_id` to `RUN-CLARIFICATION:<run_id>`, so `record_human_approval`'s one-review rule (it counts entries whose subject is the gate entry) is not triggered, and a later approve or reject still works through the unmodified helper. The link to the gate entry is kept in the payload (`gate_entry_id`).

Alternative considered for `from_entries`: write rows to a temporary JSONL file and load them through `HcailAuditTrail(path)`. It needs no Spec 2 change but adds a file round trip to every verification and to every API read. Rejected for that cost. Alternative considered for clarification: store it outside the hash chain. Rejected, because every gate state change must be in the chain.

**D4. Machine recommendation and human decision are separate records.** `runs.result_json` and `runs.gate_decision_json` are written once and protected by SQLite triggers. `gate_decision_json` is the immutable machine recommendation snapshot (decision, recommended vendor, authorization state at emission). Human outcomes exist only as audit events plus the mutable `gate_status` and `human_decision_json` columns. Final authorization is a separate REST-only operation (`POST /api/runs/{run_id}/authorize`) that calls `record_final_authorization`. It leaves `gate_status` at `APPROVED` and is reported through `authorization_state` (`MACHINE_RECOMMENDATION`, `HUMAN_APPROVED`, `HUMAN_REJECTED`, `FINAL_AUTHORIZED`) derived from the audit events. It is allowed only after `APPROVED` on a `RECOMMEND_AWARD` with a recommended vendor, and once per run; otherwise 409 `INVALID_GATE_TRANSITION`. Request: `{authorizer: str 1..128, notes: str 1..2000}`. It is never an MCP tool.

**D5. Reviewer identity is asserted, not authenticated.** The API records the `reviewer` string. Authentication is a deployment concern and is documented as a limitation in the handoff. The helper already rejects the machine actor id.

**D6. FastMCP mounted from `mcp.http_app`.** `mcp.http_app(path="/mcp", host_origin_protection="auto")` is added to the FastAPI app so the client URL is exactly `/mcp`. The FastAPI lifespan enters the FastMCP app lifespan through one `AsyncExitStack` so the session manager starts and stops with the API. Final mounting details (root mount versus `/mcp` mount, trailing-slash behavior) are settled by a Wave 1 probe and then locked by `tests/test_streamable_http_mcp.py`.

**D7. Benchmark determinism.** In `deterministic_test` the scored results are reproducible byte for byte after excluding `generated_at` and `hardware_info`. Wall-clock latency is not reproducible, so deterministic mode reports modeled latency and modeled cost from `benchmarks/modeled_assumptions.json`, tagged `latency_basis: "modeled"` and `cost_basis: "modeled"`. Measured wall time is recorded separately and never enters the scored metrics or the digest. In `live` mode latency and cost are measured and tagged `measured`.

**D8. Honest profile semantics.** With the deterministic backend, all three `aegis_*` profiles run the same deterministic pipeline, so their Union Accuracy is equal by construction. The report states that deterministic-mode results verify the harness and the pipeline, not model quality. Pareto differences between those profiles come only from the labeled modeled cost and latency.

**D9. No new dependencies.** SSE is a Starlette `StreamingResponse`. Hardware info uses the standard library. Ollama probing uses `httpx`, already a dependency.

**D10. Docker honesty on loopback.** Strict mode allows only loopback binding and loopback Ollama. Docker port publishing needs a non-loopback bind inside the container. These conflict, so the air-gapped compose profile binds loopback, publishes no port, and is used for `docker compose run` and `exec` workflows. Live local-model serving uses the native `run_airgapped.sh`. A Linux `network_mode: host` override is documented as an explicit operator choice that gives up Docker network isolation (the in-process guard remains). The cloud profile runs with strict mode off, binds `0.0.0.0` with `--allow-remote` inside the container, and publishes only to `127.0.0.1` on the host.

## Architecture

```mermaid
flowchart TD
    subgraph Spec3["Spec 3 (new)"]
        EVAL["benchmarks/eval_archer.py<br/>scoring.py, baselines.py,<br/>profiles.py, pareto.py, report.py"]
        API["api.py<br/>FastAPI control plane"]
        STORE["run_store.py<br/>SQLite runs + audit_events"]
        SCRIPTS["run_airgapped.sh, Dockerfile,<br/>docker-compose.yml,<br/>scripts/verify_live_ollama.py"]
    end
    subgraph Spec2["Spec 2 (reused)"]
        PIPE["pipeline.run_procurement_pipeline"]
        HCAIL["services/hcail_gate.py"]
        VALID["services/validator_service.py"]
        MCPS["server.py (FastMCP, 5 tools)"]
        GOLD["data/*/y_gold.json (oracle)"]
    end
    subgraph Spec1["Spec 1 (frozen)"]
        CONTRACTS["contracts.py, config.py,<br/>ingestion/, solvers/"]
    end
    EVAL --> PIPE
    EVAL --> GOLD
    EVAL --> VALID
    API --> PIPE
    API --> HCAIL
    API --> STORE
    API -->|"mount /mcp"| MCPS
    STORE --> HCAIL
    SCRIPTS --> API
    SCRIPTS --> EVAL
    PIPE --> CONTRACTS
    MCPS --> PIPE
```

Layering rules:

- The API never calls specialists, solvers or services directly. It calls `run_procurement_pipeline` and the two H-CAIL helpers.
- Human decision routes exist only in the REST layer. The MCP server keeps its five tools.
- The harness reads `y_gold.json`. Nothing else in `src/` reads it. `has_gold_oracle` in the API only checks that the file exists.
- Nothing in `solvers/` or `ingestion/` is modified or imports a new dependency.

### Pipeline run sequence (REST and SSE share one execution path)

```mermaid
sequenceDiagram
    participant C as Client
    participant A as api.py
    participant P as run_procurement_pipeline
    participant S as run_store
    C->>A: POST /api/pipeline/run[/stream]
    A->>A: validate package, mode, backend (before any stream opens)
    A->>A: acquire pipeline lock, build settings
    A->>P: run (guard, observers, fresh HcailAuditTrail)
    loop each of six stages
        P-->>A: stage_observer(stage)
        A-->>C: SSE stage_started (stream only)
        P-->>A: stage_completed_observer(status)
        A-->>C: SSE stage_completed (stream only)
    end
    P-->>A: PipelineRun
    A->>S: create_run (one transaction: run row + machine audit entry)
    A->>S: verify_audit_chain
    A-->>C: JSON response or SSE pipeline_completed
```

### H-CAIL gate status state machine

```mermaid
stateDiagram-v2
    [*] --> PENDING_HUMAN_REVIEW: machine recommendation stored
    PENDING_HUMAN_REVIEW --> APPROVED: APPROVE
    PENDING_HUMAN_REVIEW --> REJECTED: REJECT
    PENDING_HUMAN_REVIEW --> CLARIFICATION_REQUESTED: REQUEST_CLARIFICATION
    CLARIFICATION_REQUESTED --> APPROVED: APPROVE
    CLARIFICATION_REQUESTED --> REJECTED: REJECT
    CLARIFICATION_REQUESTED --> CLARIFICATION_REQUESTED: REQUEST_CLARIFICATION
    APPROVED --> [*]
    REJECTED --> [*]
```

`APPROVED` and `REJECTED` are terminal (HTTP 409 on any further decision). `APPROVED` records that a human accepted the machine recommendation for the gate record. It is not an award.

## Components and Interfaces

### 1. Spec 2 additive changes (smallest backward-compatible set)

| File | Change | Why | Compatibility proof |
|---|---|---|---|
| `src/aegis_procure/pipeline.py` | New optional keyword `stage_completed_observer` on `run_procurement_pipeline`, called after each status is appended (including `SKIPPED`). | Real `stage_completed` SSE events (D2). | Default `None`; all 25 `test_pipeline.py` tests and the MCP tests pass unchanged; a new test shows six ordered callbacks. |
| `src/aegis_procure/services/hcail_gate.py` | `AuditEntryKind.HUMAN_CLARIFICATION_REQUEST`; `HcailAuditTrail.from_entries(entries)` (D3). | Clarification state and chain rebuild from SQLite rows. | All 42 `test_hcail_gate.py` tests pass unchanged; new tests cover round trip, tamper detection, and approve-after-clarification. |
| `pyproject.toml` | `aegis-api` script, `"."` added to pytest `pythonpath`, `benchmarks` added to ruff `src`. | Entrypoint and test imports. | `aegis-mcp` untouched. |
| `.gitignore`, `.env.example` | Ignore `data/aegis_runs.sqlite*`; document `AEGIS_RUN_STORE_PATH`, `AEGIS_CORS_ORIGINS`, `AEGIS_API_HOST`, `AEGIS_API_PORT`. | Run store and API config. | Additive lines only. |

No Spec 1 frozen file is touched. If a Wave 1 probe shows a further change is unavoidable, it is limited to the same additive style, documented in `IMPLEMENTATION_SUMMARY.md`, and covered by a test.

### 2. `benchmarks/` package

Files: `__init__.py`, `scoring.py`, `baselines.py`, `profiles.py`, `pareto.py`, `report.py`, `eval_archer.py`, `modeled_assumptions.json`, plus generated `results.json` and `BENCHMARK_REPORT.md`.

#### 2.1 `scoring.py`: Union Accuracy engine

```python
Prediction = Mapping[str, Hashable]          # element_key -> comparable value
ScoreResult  # frozen dataclass

def union_accuracy(pred: Mapping[Key, Value], gold: Mapping[Key, Value],
                   *, matcher: Callable[[Key, Value, Value], bool] = exact) -> DimensionScore
```

`DimensionScore` holds `numerator`, `denominator`, `matched`, `missing` (in gold, absent from prediction: silent omissions), `spurious` (in prediction, absent from gold), `mismatched` (key in both, value differs) and `accuracy`.

Formula: `A_U = |{e in E_pred ∩ E_gold : match(e)}| / |E_pred ∪ E_gold|`. Missing, spurious and mismatched elements each reduce the numerator share of the union.

**Empty-set policy.** If `|E_pred ∪ E_gold| = 0` the dimension accuracy is `1.0` with `vacuous = true`: both sides assert nothing, so nothing disagrees. A vacuous dimension contributes `0/0` to the micro aggregate, so it never inflates it. The overall `union_accuracy` is the micro average (sum of numerators over sum of denominators). If the overall denominator is 0 the value is `1.0` and `vacuous = true`. A macro mean over non-vacuous dimensions is also reported.

**Tolerances** (in `ScoringConfig`, written into `results.json` under `scoring_config`):

| Quantity | Tolerance | Basis |
|---|---|---|
| Landed cost, plug amount (USD) | absolute 0.01 | Currency precision. |
| Compliance `claimed_value` | absolute 1e-6 | Same solver on both sides; covers float representation only. |
| LD exposure | compared as a class plus the two gold bounds, not as an exact number | `DATASET_CONTRACT.md` §F and the Spec 2 summary: gold stores a lower bound and `exceeds_2m`; analytic values are reference only. |

#### 2.2 Dimension extractors (pure functions over `PipelineRun` and gold)

Each extractor returns `(pred_map, gold_map, matcher)` using the real key conventions.

| Dimension | Element key | Match rule | Prediction source | Gold source |
|---|---|---|---|---|
| `compliance` | `requirement_id` = `{vendor_id or ifc_guid}::{clause_id}` | `verdict == expected_verdict`, `claimed_value` within tolerance (both `None` is a match), and `set(gold.citation_doc_ids) <= set(pred cited doc_ids)` | `result.compliance_report.results[]` | `y_gold.compliance[]` |
| `bid` | `line::{vendor_id}::{line_id}` | `price_status == expected_price_status` (enum compare, so `INCLUDED_ZERO` never equals `BLANK_MISSING`) | `bid_leveling_report.vendor_bids[].line_items[]` | `y_gold.bid_lines[]` |
| `bid` | `plug::{vendor_id}::{line_id}` | `cwicr_id` equal and `plug_amount_usd` within 0.01 | `vendor_bids[].plug_adjustments[]` | `y_gold.cwicr_adjustments[]` |
| `bid` | `landed::{vendor_id}` | `true_landed_cost_usd` within 0.01 | `vendor_bids[]` | `y_gold.landed_cost[]` |
| `schedule` | `{vendor_id}::{ld_milestone_node_id}` | `ld_class` (0 versus non-zero) equal, `ld_exposure_usd >= ld_exposure_lower_bound_usd`, and `(ld_exposure_usd > 2_000_000) == exceeds_2m` | `schedule_risk_report.forecasts[]`, one forecast only | `y_gold.schedule[]` |
| `schedule` | `equiv::{original_requirement_id}::{candidate_oem_sku}` | match type equal (`MANUAL_CHECK` when the description starts with `MANUAL_CHECK: `, else `ACCEPTABLE_EQUIVALENT`) | `schedule_risk_report.equivalents[]` | `y_gold.equivalents[]` |
| `prequal` | `vendor_id` | `verdict == expected_verdict` and `set(risk_triggers) == set(expected_risk_triggers)` | `prequalification_report.scorecards[]` | `y_gold.prequal[]` |
| `governance` | `package::decision`, `package::recommended_vendor`, `package::findings`, `package::requires_human_approval`, `vendor::{id}::decision`, `vendor::{id}::reasons` | value equality (findings and reasons compared as sets) | `run.gate` (`GateOutcome`) | `y_gold.hcail` |

Rules that protect the Spec 2 handoff invariants:

- The milestone node id comes from `schedule_cpm.json` (`ld_milestone_node_id`) of the same package. Forecasts are looked up by that single key. No code sums `ld_exposure_usd` across nodes (a static test forbids a `sum(` over forecasts in `scoring.py`).
- `citation_doc_ids` uses subset scoring only. An extra real citation never lowers the score. A missing required one fails the element.
- Governance scores only the machine recommendation and escalation triggers. Human decisions recorded in the run store are never read by the scorer.
- The exact comparison details (for example `unit_normalized`) mirror the rules already proven by `tests/test_pipeline.py::test_reports_match_gold`. The implementation reads that test first and reuses its field choices instead of inventing new ones.

#### 2.3 Calibration and hallucination

- Per verdict `FAIL`, `ALERT`, `MANUAL_CHECK`: `precision = TP / (TP + FP)` and `recall = TP / (TP + FN)` over compliance and prequal verdict elements matched by key. A key missing on the prediction side counts as a false negative for the gold verdict; a key missing on the gold side counts as a false positive for the predicted verdict. A zero denominator yields `null` (not `0.0`) with a `reason`.
- `verdict_distribution`: count of predicted verdicts, all five states always present.
- Hallucination counts come only from the Validator Service: `hallucination_count = len(run.validation.invalid_results)`, `total_citations_checked = len(run.validation.citation_results)`, `verified_citation_count = total - invalid`, `hallucination_rate = invalid / total` (`0.0` when `total = 0`, with `hallucination_rate_basis: "no_citations_checked"`). `run.validation.report.inconsistencies_found` is also recorded.
- The harness never re-implements citation checks.

#### 2.4 Profiles (`profiles.py`)

| Profile id | Mode | Live backend | Deterministic-test backend |
|---|---|---|---|
| `naive_single_prompt` | none | One unguided Ollama prompt over raw concatenated PDF text through a loopback-only call under the air-gap guard. No diffing, RFI precedence, Z3, CWICR, Monte Carlo or Validator in the baseline itself. | `baselines.deterministic_naive`: reads raw quote totals and base-spec text only. Tagged `execution_backend: "deterministic_test"`. |
| `aegis_airgapped_local` | `airgapped`, strict on | Full pipeline, `gemma4:e4b` and `qwen3.5`, sequential loading, no external spend. | Full pipeline with `InferenceBackend.DETERMINISTIC_TEST`. |
| `aegis_cloud_frontier` | `cloud` | Full pipeline, Gemini 2.5 Flash and Pro. `skipped` with `skipped_reason: "GEMINI_API_KEY not configured"` when the key is missing. | Full pipeline, deterministic backend, strict on (see inspection findings). Modeled cost from the assumptions file. |
| `aegis_hybrid_pareto` | `hybrid_pareto` | Local extraction, cloud only for escalated items. Same skip rule. | Full pipeline; modeled escalation count equals the number of ambiguous or conflicting items in the run (ALERT, MANUAL_CHECK, unresolved bid lines). |

Deterministic naive baseline (documented, not an LLM):

- `bid`: for each Bid Form line, a printed `$` amount in the quote becomes `PRICED` (a literal `$0.00 (Included)` is therefore also read as priced, which is the planted mistake). Blank, excluded and TBD cells produce no prediction (silent omission). `landed::{vendor}` is the printed Quote Total, with no plugs or revision adjustments.
- `compliance`: vendor declarations are compared with the base-spec clause only. No RFI override, no IFC diff, no unit conversion.
- `schedule`, `prequal`, `governance`: no prediction (the baseline has no mechanism for them), so they count as silent omissions.
- The baseline is built with `parse_pdf` only (Spec 1 ingestion). It imports no specialist, solver or service. It calls no model.

Cost and latency:

- `deterministic_test`: values come from `benchmarks/modeled_assumptions.json` (per-profile modeled token counts per specialist call, modeled prices per 1M tokens, modeled per-stage latency, each with `basis` and `as_of`). Output is tagged `cost_basis: "modeled"` and `latency_basis: "modeled"`. Local profiles are `0.0` USD with `cost_status: "zero_local"`. Modeled cost is never labeled as a Gemini charge.
- `live`: latency is measured pipeline wall time per run; cost comes from the pipeline's `cost_status` (`zero_local`, `computed`, or `unknown`). `unknown` is reported as `null` metadata with `avg_cost_usd = 0.0` in the frozen record plus `cost_status: "unknown"`, exactly as Spec 2 telemetry does.

#### 2.5 Pareto (`pareto.py`)

```python
def dominates(a: Point, b: Point) -> bool   # a >= b on accuracy, a <= b on cost and latency, strict on at least one
def pareto_frontier(points: Mapping[str, Point | None]) -> ParetoResult
```

`Point = (union_accuracy, avg_cost_usd, avg_latency_ms)`. Only profiles with `status == "executed"`, finite metrics, and the same `execution_backend` are comparable. Skipped profiles and profiles with a missing metric go to `excluded` with a reason. `ParetoResult` has `optimal`, `dominated` (profile to list of dominating profiles) and `excluded`. It is computed for each package and for the aggregate. Mixed-backend inputs are never compared.

#### 2.6 `eval_archer.py` CLI and artifacts

```
python benchmarks/eval_archer.py
  --backend deterministic_test|live        (default deterministic_test)
  --packages all|<id>[,<id>...]            (default all; discovered through server.discover_package_names)
  --profiles all|<id>[,<id>...]            (default all four)
  --output benchmarks/results.json
  --report benchmarks/BENCHMARK_REPORT.md
  --generated-at <ISO UTC>                 (optional, for reproducible diffs)
  --repetitions N                          (live latency averaging, default 1)
```

Exit codes: 0 success (skipped profiles do not fail the run), 2 invalid arguments, 3 dataset validation failed or missing package, 4 internal benchmark error.

Preconditions: datasets validated with `generate_datasets.py --validate-only` semantics (the harness calls the same validator function the generator exposes, or checks that the artifacts exist when the validator is not importable); `y_gold.json` present for each selected package.

`results.json` top level:

```json
{
  "schema_version": 1,
  "generated_at": "2026-12-06T00:00:00Z",
  "execution_backend": "deterministic_test",
  "benchmark_notice": "Synthetic fixtures and modeled costs; not real-world measurements.",
  "hardware_info": {"platform": "...", "machine": "...", "python": "...", "cpu_count": 8, "memory_bytes": null},
  "scoring_config": {"tolerances": {}, "empty_set_policy": "vacuous_1.0_excluded_from_micro"},
  "packages": ["package_a_switchgear", "package_b_chiller_ood"],
  "profiles": [ProfileResult],
  "metrics": [{"profile_id": "...", "package_id": "... or aggregate", "metrics": ArcherBenchmarkMetrics}],
  "pareto_frontier": {"aggregate": ParetoResult, "per_package": {"<package_id>": ParetoResult}},
  "results_digest": "sha256 of canonical JSON excluding generated_at and hardware_info"
}
```

`ProfileResult` has `profile_id`, `status` (`executed`, `skipped`), `skipped_reason`, `execution_backend`, `models`, `cost_basis`, `latency_basis`, and for each scope (`aggregate` and per package) a block with `metrics` (a valid `ArcherBenchmarkMetrics` dump), `per_dimension_breakdown`, `verdict_calibration`, `hallucination` (`count`, `rate`, `verified_citations`, `total_citations`) and `cost_status`.

The hardware block never records a hostname or username. `BENCHMARK_REPORT.md` is generated from the same in-memory result object and contains the profile comparison, per-package tables, Union Accuracy, hallucination rate, cost, latency, Pareto-optimal profiles, skipped-profile reasons, hardware, execution backend and the synthetic and modeled-data notice.

### 3. `run_store.py`

```python
DEFAULT_DB_PATH = <repo>/data/aegis_runs.sqlite
ENV_VAR = "AEGIS_RUN_STORE_PATH"

class RunStore:
    def __init__(self, path: Path | str | None = None) -> None   # path, else env, else default
    def initialize(self) -> None                 # create schema, triggers; idempotent
    def close(self) -> None
    def create_run(self, record: NewRun, trail: HcailAuditTrail) -> RunRecord
    def get_run(self, run_id: str) -> RunRecord | None
    def list_runs(self, *, package_id=None, gate_status=None, limit=100) -> list[RunSummary]
    def audit_events(self, run_id: str) -> list[AuditEventRecord]
    def apply_human_decision(self, run_id, decision, reviewer, notes, *, now) -> DecisionResult
    def verify_audit_chain(self, run_id: str) -> bool
    def health_check(self) -> bool
```

Each public method opens a short-lived connection (WAL mode, `foreign_keys=ON`, `busy_timeout`), so a restart or a second `RunStore` instance sees committed data. All SQL is parameterized. State changes run under `BEGIN IMMEDIATE`.

**`runs` table** (required columns plus two additive): `run_id TEXT PRIMARY KEY` (UUID), `package_id`, `mode`, `llm_backend`, `airgap_enforced INTEGER`, `created_at`, `completed_at`, `gate_status` (CHECK in the four states), `recommended_action`, `hallucination_count`, `latency_ms`, `cost_usd`, `result_json`, `gate_decision_json`, plus `cost_status` and `human_decision_json` (nullable). `result_json` stores the `PipelineToolResult`-shaped envelope (`result` plus `summary`), reusing the Spec 2 model.

**`audit_events` table**: `run_id`, `seq` (per-run sequence number, equals the helper's `sequence_no`), `timestamp`, `actor_type` CHECK (`machine`, `human`), `actor_id`, `action` (the `AuditEntryKind` value), `notes`, `prev_hash`, `entry_hash`, plus the fields needed to recompute the hash: `entry_id`, `package_id`, `subject_entry_id`, `payload_json`. Primary key `(run_id, seq)`.

**Integrity triggers.** `BEFORE UPDATE` and `BEFORE DELETE` on `audit_events` abort. `BEFORE UPDATE` on `runs` aborts if `result_json`, `gate_decision_json`, `run_id`, `created_at` or `package_id` would change. A tampering test drops a trigger on a separate connection first, which is the realistic attacker model, then edits a row.

**Hashing.** The store never hashes anything itself. Rows are converted to `ChainedAuditEntry` objects (the Spec 2 dataclass) and checked through `HcailAuditTrail.from_entries`. New entries are produced only by `trail.append(...)` or the helpers, then persisted.

**`verify_audit_chain(run_id)`** returns `True` only if all of these hold: at least one event exists, `seq` runs 0..n-1 without gaps, the Spec 2 chain verification passes (genesis to last), each row's `notes`, `actor_*`, `timestamp` and `action` agree with the hashed payload, and `runs.gate_status` equals the status derived from the last review event. Any exception during verification returns `False`.

**Atomicity.** `create_run` inserts the run row and its machine audit entry in one transaction. `apply_human_decision` re-reads the status inside the transaction, validates the transition, appends the entry through the Spec 2 helper on a rebuilt trail, inserts the event row, and updates `gate_status` and `human_decision_json`, all before commit. Any failure rolls back, so a gate decision can never exist without its audit entry.

**Decision mapping.**

| Request decision | Helper call | New `gate_status` | Audit `action` |
|---|---|---|---|
| `APPROVE` | `record_human_approval(approved=True)` | `APPROVED` | `HUMAN_APPROVAL` |
| `REJECT` | `record_human_approval(approved=False)` | `REJECTED` | `HUMAN_REJECTION` |
| `REQUEST_CLARIFICATION` | `trail.append(AuditEntry(kind=HUMAN_CLARIFICATION_REQUEST, ...))` | `CLARIFICATION_REQUESTED` | `HUMAN_CLARIFICATION_REQUEST` |

The minimal `GateOutcome` handed to the helper is rebuilt from the persisted gate entry payload (`decision`, `recommended_vendor_id`) and the run's `package_id` and gate `entry_id`.

### 4. `api.py`

```python
def create_app(*, run_store: RunStore | None = None, data_dir: Path | None = None,
               settings_factory: Callable[[], AegisSettings] | None = None,
               cors_origins: Sequence[str] | None = None,
               mount_mcp: bool = True) -> FastAPI
def main(argv: Sequence[str] | None = None) -> None     # console script aegis-api
app: FastAPI = create_app()                              # production entrypoint
```

All collaborators are injectable so tests use a temporary SQLite file and a temporary data directory. The lifespan initializes and closes the run store and enters the FastMCP app lifespan through one `AsyncExitStack`. Importing `api.py` does not open the database.

**Pipeline execution service** (shared by both run endpoints):

1. Validate `package_id` with `server`'s name rule and discovery, then `mode` and `llm_backend`. `llm_backend` defaults to the process `AEGIS_LLM_BACKEND` (through `get_configured_backend`) and the resolved value is echoed and stored. It never switches silently.
2. Build `AegisSettings(_env_file=None)` from the environment and apply `aegis_mode`. For `mode == airgapped` strict mode is forced on.
3. Cloud or hybrid with `live`: require `GEMINI_API_KEY` (`CLOUD_NOT_CONFIGURED`, HTTP 422) and set `HF_HUB_OFFLINE=1` for the run. Under strict mode the existing router raises `AirGapViolationError`, returned as HTTP 403 `AIRGAP_VIOLATION`.
4. Acquire one `asyncio.Lock` (sequential model loading and no concurrent pipelines).
5. Call `run_procurement_pipeline` with a fresh `HcailAuditTrail()`, the explicit backend, and the two observers (streaming only).
6. Measure latency with a monotonic clock, call `RunStore.create_run`, run `verify_audit_chain`, and build the response.

**Error handling for the live backend.** The adapter converts call failures into empty parsed output, so a failed live call does not raise out of the pipeline. Live runs therefore start with a preflight (loopback Ollama `/api/tags` with both models present, or a Gemini key for cloud) and return HTTP 503 `LLM_BACKEND_UNAVAILABLE` when it fails. Any escaping `InferenceBackendError` maps to the same 503. No fallback backend is ever chosen.

**Endpoints.**

| Method and path | Success | Notes |
|---|---|---|
| `GET /api/health` | 200 | Never fails on Ollama being down. Ollama is probed with `httpx` at `{ollama_host}/api/tags`, 1.5 s timeout, only if the host passes `is_allowed_destination`; otherwise `ollama_reachable=false` with `ollama_probe_note`. |
| `GET /api/packages` | 200 | Discovery through `server.data_root()` and `discover_package_names`, then structure validation through `discover_package`. Invalid packages are omitted. |
| `GET /api/packages/{package_id}/provenance` | 200 | 400 `INVALID_PACKAGE_NAME`, 404 `PACKAGE_NOT_FOUND`. |
| `POST /api/pipeline/run` | 200 | Body `{package_id, mode, llm_backend?}`. |
| `POST /api/pipeline/run/stream` | 200 `text/event-stream` | Same validation, same execution path. |
| `GET /api/runs` | 200 | Newest first, optional `package_id`, `gate_status`, `limit`. |
| `GET /api/runs/{run_id}` | 200 | 404 `RUN_NOT_FOUND`. |
| `POST /api/runs/{run_id}/hcail-decision` | 200 | 404, 409 `INVALID_GATE_TRANSITION`, 422 `VALIDATION_ERROR`. |
| `POST /api/runs/{run_id}/authorize` | 200 | Body `{authorizer, notes}`. 404, 409 `INVALID_GATE_TRANSITION` or `AUDIT_CHAIN_INVALID`, 422. REST only. |
| `GET /api/runs/{run_id}/audit-trail` | 200 | Includes the real verification result. |
| `GET /api/benchmarks` | 200 | Serves `benchmarks/results.json` plus `available: true`. When absent: `{"available": false, "metrics": []}`. |
| `/mcp` | MCP | Existing five tools only. |

**Package listing fields** are derived from the data, not hardcoded: `name` is the humanized `package_id`; `csi_division` is parsed from the spec document id with the pattern `Div(\d{2})` and is `null` when it does not match; `description` is generated from the discovered equipment category, revision count and quote count; `bim_revisions` are IFC file stems in revision order; `quote_count` counts quote PDFs; `has_gold_oracle` is a file existence check; `provenance_files` lists shared provenance documents by file name.

**Provenance response.** `{package_id, cwicr_provenance: {title, summary, sha256}, dataset_contract: {title, summary, sha256}, artifacts: [{path, kind, role, size_bytes, sha256}], provenance: {cwicr: {...}, oem_catalog: {...}, vendor_registry: {synthetic: true, disclosure: "..."}, notice: "..."}}`. Paths are relative to the data root and never absolute. Summaries are the title plus the first paragraph, not the full text. The CWICR block states that `AEGIS-CWICR-*` ids are derived planning rates and not official verified quotations. The OEM block reports how many families carry unverified attributes. The registry block repeats the synthetic-data disclosure.

**Security and errors.**

- Error body for every failure: `{"error": {"code": "...", "message": "...", "request_id": "..."}}`. Messages pass through `server.redact_text`. No stack traces, absolute paths, keys or raw exception text reach a response. A catch-all handler returns `INTERNAL_ERROR` with a short reference and logs the redacted detail.
- `RequestValidationError` is mapped to HTTP 422 `VALIDATION_ERROR` with field names and constraint text only, never the submitted values.
- Path parameters go through the name regex and the discovered-package set. Provenance never joins user input to a filesystem path.
- CORS reads `AEGIS_CORS_ORIGINS` (comma separated, default `http://localhost:5173,http://127.0.0.1:5173`). A wildcard or a malformed origin fails startup with a clear configuration error. Methods are `GET` and `POST`. Credentials are not allowed.
- `main()` mirrors the `aegis-mcp` bind policy by reusing `server._check_http_bind` and `EXIT_BIND_REFUSED`: loopback always allowed; any other host is refused under strict mode (including `0.0.0.0`); with strict mode off a non-loopback host needs `--allow-remote`. Options: `--host` (env `AEGIS_API_HOST`, default `127.0.0.1`), `--port` (env `AEGIS_API_PORT`, default `8000`), `--allow-remote`.
- There is no authentication. The API is for a client on the same machine unless an operator adds their own protection.

**SSE contract.** Content type `text/event-stream`. Each event is `id: <n>`, `event: <name>`, `data: <one-line JSON>`. Events:

| Event | Payload fields |
|---|---|
| `stage_started` | `type`, `run_id`, `stage`, `sequence_no`, `total_stages` (6), `timestamp` |
| `stage_completed` | `type`, `run_id`, `stage`, `sequence_no`, `status` (`SUCCEEDED`, `EXECUTION_FAILED`, `SKIPPED`), `elapsed_ms` (null when skipped), `procurement_status`, `verdict_summary` (the stage's `procurement_outcome` counts), `reason` |
| `pipeline_completed` | `type`, `run_id`, `gate_status`, `recommended_action`, `recommended_vendor_id`, `audit_chain_valid`, `result`, `summary` |
| `pipeline_error` | `type`, `run_id`, `code`, `message` (sanitized), `stage` (when known) |

Stage identifiers are the `StageName` values: `compliance`, `bid_leveling`, `schedule_risk`, `prequalification`, `validator`, `hcail_gate`. Rules:

- The run is persisted before `pipeline_completed` is sent, so the `run_id` in that event is immediately retrievable. Before then, the id does not exist in the store.
- Request validation errors are returned as normal HTTP errors before the stream opens.
- The stream ends after `pipeline_completed` or `pipeline_error`.
- On client disconnect the pipeline task is cancelled and nothing is persisted, so no half-finished run row exists. This is logged.
- There is no resume. A retried POST is a new run. The server does not replay events.
- Events come only from the two observers, so none is synthesized.

**Human decision request and response.**

```json
{ "decision": "APPROVE | REJECT | REQUEST_CLARIFICATION", "reviewer": "string 1..128", "notes": "string 1..2000" }
```

Whitespace-only `reviewer` or `notes` is rejected with 422. A reviewer equal to the machine actor id is rejected with 422 (the helper raises `AuthorizationError`). The response contains `run_id`, `gate_status`, `machine_recommendation` (unchanged snapshot), `human_decision` (`decision`, `reviewer`, `notes`, `decided_at`, `audit_entry_id`), `audit_chain_valid` and `audit_trail`.

### 5. Deployment and diagnostics

**`run_airgapped.sh`** (executable, `set -euo pipefail`): parses `--backend live|deterministic_test` (default `deterministic_test`, printed explicitly), `--port` (default 8000), `--skip-benchmark`, `--help`. Steps: export `AEGIS_MODE=airgapped`, `AEGIS_AIRGAP_STRICT=1`, `AEGIS_LLM_BACKEND=<selected>`, `HF_HUB_OFFLINE=1`, and unset `GEMINI_API_KEY`; check Python and `uv`; check that the existing environment imports `aegis_procure` and refuse to sync or download (print the `uv sync` instruction instead); verify both dataset directories; run `data/generate_datasets.py --validate-only`, and when artifacts are missing run the generator with no arguments (its existing interface); probe `http://127.0.0.1:11434/api/tags` with a short timeout; for `live`, require `gemma4:e4b` and `qwen3.5` and fail fast with `ollama pull` instructions; run the benchmark unless skipped (deterministic backend for `deterministic_test`; for `live`, only `naive_single_prompt` and `aegis_airgapped_local`); start `aegis-api --host 127.0.0.1 --port <port>`; print the REST URL, health URL, docs URL and MCP URL. It never binds a non-loopback host and never switches backend on failure.

**`Dockerfile`**: slim Python 3.12 base pinned by tag, `uv` copied from a pinned image tag, dependencies installed with `uv sync --frozen --no-dev` from `uv.lock`, non-root user, `HF_HUB_OFFLINE=1`, volumes for `data` and `benchmarks`. The file states that building the image needs network access (or a preloaded base image and `uv` cache), while running the container does not.

**`docker-compose.yml`**: service `aegis-airgapped` (compose profile `airgapped`): `AEGIS_MODE=airgapped`, `AEGIS_AIRGAP_STRICT=1`, no credentials, `internal: true` network, loopback bind, no published port, persistent volumes. Service `aegis-cloud` (compose profile `cloud`): `AEGIS_MODE=cloud`, `AEGIS_AIRGAP_STRICT=0`, `GEMINI_API_KEY` passed from the environment with no default, bridge network, port published to `127.0.0.1:8000` only. Comments document the Ollama loopback limitation and the Linux host-network override. `.env` is never copied into the image or committed.

**`scripts/verify_live_ollama.py`**: standalone CLI (`--package`, default `package_a_switchgear`). Under `AEGIS_MODE=airgapped`, `AEGIS_AIRGAP_STRICT=1`, `AEGIS_LLM_BACKEND=live` it checks Ollama and both models, runs the real pipeline with a wrapping `httpx` transport (passed through the existing `transport` parameter) that records each Ollama request's model and `keep_alive` to report model transitions, reports per-stage wall time from `run.stages`, repair attempts from the adapter's call results, air-gap enforcement from telemetry, and the final Union Accuracy through `benchmarks.scoring`. Exit codes: 0 verified live run, 2 usage, 3 Ollama unreachable, 4 model missing, 5 pipeline failure. It prints `LIVE_EXECUTION_OBSERVED: true` only when at least one real Ollama call was seen. It never substitutes deterministic output.

## Data Models

Pydantic models (frozen where they are responses; `extra="forbid"` on requests) live in `api.py`.

```python
class PipelineRunRequest(BaseModel):
    package_id: str
    mode: Literal["airgapped", "cloud", "hybrid_pareto"]
    llm_backend: Literal["live", "deterministic_test"] | None = None

class HumanDecisionRequest(BaseModel):
    decision: Literal["APPROVE", "REJECT", "REQUEST_CLARIFICATION"]
    reviewer: str          # strip, 1..128
    notes: str             # strip, 1..2000

GateStatus = Literal["PENDING_HUMAN_REVIEW", "APPROVED", "REJECTED", "CLARIFICATION_REQUESTED"]

class AuditEventOut(BaseModel):
    seq: int; run_id: str; timestamp: datetime
    actor_type: Literal["machine", "human"]; actor_id: str
    action: str; notes: str | None
    prev_hash: str; entry_hash: str; entry_id: str

class RunDetailOut(BaseModel):
    run_id: str; package_id: str; mode: str; llm_backend: str; airgap_enforced: bool
    created_at: datetime; completed_at: datetime
    gate_status: GateStatus; recommended_action: str; recommended_vendor_id: str | None
    hallucination_count: int; latency_ms: float; cost_usd: float; cost_status: str
    audit_chain_valid: bool
    result: dict            # ProcurementPipelineResult JSON (Spec 1 contract)
    summary: dict           # PipelineRun.to_summary()
    machine_recommendation: dict
    human_decision: dict | None
    audit_trail: list[AuditEventOut]

class RunSummaryOut(BaseModel):
    run_id; package_id; mode; llm_backend; airgap_enforced; created_at; completed_at
    gate_status; recommended_action; recommended_vendor_id; hallucination_count
    latency_ms; cost_usd; cost_status
```

Benchmark models are plain dataclasses in `scoring.py` and `pareto.py`, serialized to the JSON shape in section 2.6. Frozen `ArcherBenchmarkMetrics` instances are constructed from the computed floats so contract validation (rates in 0..1) runs on every record.

## Error Handling

| Condition | HTTP | Code |
|---|---|---|
| Package name fails the name rule or resolves outside the data root | 400 | `INVALID_PACKAGE_NAME` |
| Package not discovered | 404 | `PACKAGE_NOT_FOUND` |
| Run id not in the store | 404 | `RUN_NOT_FOUND` |
| Invalid body, empty reviewer or notes, unknown enum, machine reviewer id | 422 | `VALIDATION_ERROR` |
| Decision on a finalized run | 409 | `INVALID_GATE_TRANSITION` |
| Strict mode blocks cloud routing or an outbound call | 403 | `AIRGAP_VIOLATION` |
| Cloud or hybrid live run without a Gemini key | 422 | `CLOUD_NOT_CONFIGURED` |
| Live Ollama or Gemini call failed | 503 | `LLM_BACKEND_UNAVAILABLE` |
| Pipeline input or dataset missing | 409 | `PIPELINE_INPUT_MISSING` |
| Validator or Gate stage failed (`PipelineStageError`) | 500 | `PIPELINE_STAGE_FAILED` |
| Invalid settings or `AEGIS_LLM_BACKEND` | 500 | `CONFIGURATION_ERROR` |
| Run store unavailable | 503 | `RUN_STORE_UNAVAILABLE` |
| Anything else | 500 | `INTERNAL_ERROR` |

Benchmark errors: a missing `y_gold.json` or invalid dataset exits 3 with the file name. A profile that cannot run live (Ollama or models missing, `GEMINI_API_KEY` unset) is recorded as `skipped` with an explicit reason and never replaced by deterministic output.

Run-store errors roll back the transaction. A tampered or inconsistent chain makes `audit_chain_valid` false in responses, and human decisions on such a run are refused with 409 `AUDIT_CHAIN_INVALID`.

## Correctness Properties

Not applicable. Property-based tests are intentionally excluded from this spec (no Hypothesis subtasks, per the project owner's direction). The invariants that would otherwise become properties are checked by the deterministic tests listed under Testing Strategy: Union Accuracy bounds and penalties, Pareto dominance, hash-chain integrity, state-machine transitions, and the SSE event order.

## Testing Strategy

The behavior here is table-driven scoring against fixed datasets, SQLite state transitions, HTTP contracts, process scripts and configuration. These are covered best by deterministic example tests, integration tests and a few static (AST and text) checks. Every test is deterministic and uses temporary directories and temporary SQLite files.

| Test file | Covers |
|---|---|
| `tests/test_spec3_compat.py` | Pipeline observer (six ordered callbacks, default unchanged), `from_entries` round trip and tamper detection, clarification then approval through the unmodified helper, existing H-CAIL behavior unchanged. |
| `tests/test_run_store.py` | Schema and triggers, env override, restart persistence, atomic create, atomic decision with injected failure, state machine, chain verification, tamper detection after dropping a trigger. |
| `tests/test_benchmark.py` | Exact match gives 1.0, omission, spurious and wrong value penalties, empty-set policy, extra citation docs not penalized, missing required citation penalized, LD read from the milestone key only (including a fixture where summing all nodes would give a different answer), included-zero versus missing price, Pareto dominance and exclusions, calibration arithmetic on a hand-built fixture, deterministic run reproducibility through `results_digest`, both packages scored, backend tags, skipped-profile handling, results JSON validates against `ArcherBenchmarkMetrics`, static check that the harness has no package literals. Assertions use fixture-grounded values. Expected ordering is asserted only where the fixture design guarantees it (the full pipeline scores above the naive baseline on both packages because the baseline omits whole dimensions). |
| `tests/test_api.py` | Health (including Ollama offline), packages, provenance, path traversal, unknown ids, pipeline run for both packages, SSE order across six stages, run history filters, run retrieval, decisions with 409 and 422, audit trail, benchmarks endpoint (available and absent), re-instantiating the app on the same database, tamper detection, air-gap enforcement, sanitized errors, no secrets or absolute paths in any response or captured log, CORS config, bind policy. |
| `tests/test_streamable_http_mcp.py` | Starts the real app under uvicorn on an ephemeral loopback port and connects with the installed MCP and FastMCP clients over Streamable HTTP: initialize, `list_tools` equals the five Spec 2 tools and matches the in-memory `Client(mcp)` listing, `run_procurement_pipeline` returns the Spec 1 result, no human-decision tool is exposed, strict mode rejects `0.0.0.0`. |
| `tests/test_deployment_artifacts.py` | `bash -n` and `--help` for `run_airgapped.sh`, executable bit, fail-fast behavior for `--backend live` with Ollama absent, `verify_live_ollama.py` graceful exit codes without Ollama, compose and Dockerfile static checks (no hardcoded secret, correct env values, no `0.0.0.0` in the air-gapped service). `docker compose config` runs only when Docker is installed; otherwise the test reports that explicitly. |
| `tests/test_spec3_boundaries.py` | Static AST scans: no LLM SDK imports in `solvers/`, `ingestion/`, `api.py`, `run_store.py`; no package, vendor or document literals in `api.py`, `run_store.py`, `benchmarks/`; no `sum(` over forecasts in `scoring.py`; the MCP tool name set equals the five Spec 2 names. |

Live Ollama, live Gemini and real Docker air-gap runs are not part of the automated suite. They are reported separately and never claimed as passed unless actually executed. The final gate also checks `git diff` on the four frozen Spec 1 paths and runs the strict air-gap suite and Ruff.

## Requirements Coverage

| Requirement | Design sections |
|---|---|
| 1 Compatibility and boundaries | Inspection findings, D1, D2, D3, Components 1, Testing Strategy |
| 2 Union Accuracy engine | 2.1 |
| 3 Dimension keys and matching | 2.2 |
| 4 Calibration and hallucination | 2.3 |
| 5 Benchmark profiles | 2.4, D7, D8 |
| 6 Pareto frontier | 2.5 |
| 7 Benchmark artifacts and CLI | 2.6 |
| 8 Run store persistence | 3, D4 |
| 9 Audit chain integrity | 3, D3 |
| 10 API architecture and security | 4, Error Handling |
| 11 Health, packages, provenance | 4 |
| 12 Pipeline run endpoint | 4, Pipeline execution service |
| 13 SSE streaming | 4, SSE contract, D2 |
| 14 Runs, audit trail, benchmarks endpoints | 4, 3 |
| 15 H-CAIL human decisions | 3, 4, D3, D4, D5 |
| 16 MCP mount | D6, 4 |
| 17 Startup script | 5 |
| 18 Container artifacts | 5, D10 |
| 19 Live Ollama diagnostic | 5 |
| 20 Verification and regression | Testing Strategy |
| 21 Handoff and provenance honesty | 4 (provenance response), 2.6, Testing Strategy |
