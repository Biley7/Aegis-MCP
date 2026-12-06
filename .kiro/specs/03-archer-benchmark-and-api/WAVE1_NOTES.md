# Wave 1 Notes (task 1.1)

Probe scripts were in `/tmp/aegis_probe/` and are not committed. No source file was changed.

## 1. Regression baseline

`uv run pytest tests/ --co -q` collects **658 tests** (matches the expectation).

| File | Tests |
|---|---|
| test_airgap_guard.py | 32 |
| test_bid_leveling_agent.py | 20 |
| test_compliance_agent.py | 20 |
| test_contracts.py | 130 |
| test_datasets.py | 34 |
| test_hcail_gate.py | 42 |
| test_ingestion.py | 20 |
| test_llm_adapter.py | 64 |
| test_mcp_contracts.py | 127 |
| test_package_evidence.py | 8 |
| test_pipeline.py | 25 |
| test_prequal_agent.py | 16 |
| test_risk_equivalents_agent.py | 20 |
| test_solvers.py | 43 |
| test_telemetry_support.py | 30 |
| test_validator_service.py | 27 |
| **Total** | **658** |

Frozen_Paths (`contracts.py`, `config.py`, `ingestion/`, `solvers/`) "before" state:
- `git diff --stat HEAD -- <four paths>`: empty (exit 0).
- `git status --short`: only `?? .kiro/specs/03-archer-benchmark-and-api/` (untracked spec directory). The working tree has no other changes.

## 2. Gold comparisons to reuse in the Scoring_Engine (tests/test_pipeline.py lines ~297-403)

`test_gate_and_validation_match_gold` (`gold = y_gold["hcail"]`, `gate = run.gate`):
- `gate.decision.decision == gold["package_decision"]`
- `gate.recommended_vendor_id == gold["recommended_vendor_id"]`
- `{v: a.decision for v, a in gate.per_vendor.items()} == gold["per_vendor"]` (vendor_id -> decision)
- `gate.decision.requires_human_approval is True`
- `gate.authorization_state is AuthorizationState.MACHINE_RECOMMENDATION`
- `run.result.validation_report.is_valid is gold["expected_validation_is_valid"]` (True), `inconsistencies_found == []`, `run.alert_findings == {}`

`test_reports_match_gold` (`result = run.result`):
- **compliance**: key `requirement_id`, same key set both sides. Compares `(verdict, claimed_value, required_value, unit_normalized)` to `(expected_verdict, claimed_value, required_value, unit_normalized)`. Gold `citation_doc_ids` must be a subset of `{c.doc_id for c in a.citations}`. The test compares `required_value` and `unit_normalized` too, not only verdict and claimed value, so the Scoring_Engine should too.
- **bid lines**: key `(vendor_id, line_id)`. `li.price_status == expected_price_status`. The test also compares `(quoted_quantity, required_quantity)` from `run.bid_leveling.vendor_evidence[].lines[]`, which is not in the report model.
- **landed cost**: per vendor, `(base_quoted_total_usd, plug_cost_total_usd, revision_adjustment_total_usd, true_landed_cost_usd, landed_cost_complete, unresolved_line_ids)`. The last two come from `run.bid_leveling.landed_costs`. The test uses exact equality; the design's 0.01 USD tolerance is a relaxation.
- **plugs**: the test does not compare `cwicr_adjustments` against gold. The design's `plug::` key is additional. Check the real field names in `y_gold.json` before coding.
- **schedule**: for each gold row, `forecasts[g["forecast_node_id"]]` (from `result.schedule_risk_report.forecasts` keyed by `node_id`). `ld_class` comes from `run.schedule_risk.vendor_risks[].ld_class.value` (not from the report). `(forecast.ld_exposure_usd > 2_000_000) is g["exceeds_2m"]` and `forecast.ld_exposure_usd >= g["ld_exposure_lower_bound_usd"]`.
- **equivalents**: key `(original_requirement_id, candidate_oem_sku)`, value `(match_confidence, citation.doc_id)` against gold `(match_confidence, citation_doc_id)`. The test compares `match_confidence` and the citation doc, not a "MANUAL_CHECK: " description prefix as the design's match-type rule says. Verify the real field before relying on the prefix.
- **prequal**: key `vendor_id`, `(verdict, risk_triggers, bid_value_usd)` against `(expected_verdict, expected_risk_triggers, bid_value_usd)`, and `g["citation_doc_id"] in {c.doc_id for c in card.citations}`.

## 3. LLM adapter (`specialists/llm_adapter.py`)

`LlmCallResult` (frozen dataclass), fields:
`backend: InferenceBackend`, `source: InferenceSource`, `model_name: str | None`, `raw_text: str`, `parsed: BaseModel | None`, `validation_errors: tuple[str, ...]`, `repair_attempts: int` (0..`MAX_REPAIR_PASSES`), `input_tokens: int | None`, `output_tokens: int | None` (None = not measured; fixtures report 0), `latency_ms: float`, `airgap_enforced: bool`. Properties: `is_llm_output`, `succeeded` (`parsed is not None`).

Public entry points:
- `get_configured_backend(environ=None) -> InferenceBackend` (reads `AEGIS_LLM_BACKEND`; blank gives `DETERMINISTIC_TEST`; unknown raises `ValueError`).
- `async call_structured(settings, router, context, response_model, deterministic_fixture, *, evidence_check=None, backend=None, transport=None) -> LlmCallResult`.
- `gemini_response_schema(schema)`, `build_messages(context, response_schema)`, `InferenceBackend`, `InferenceSource`, `InferenceBackendError(backend, reason)`, `RawInference`.

Findings for later tasks:
- **`InferenceBackendError` never escapes `call_structured`.** It is caught and turned into `parsed=None` with `validation_errors`, so specialists emit MANUAL_CHECK/ALERT. Task 5.3's mapping of `InferenceBackendError` to HTTP 503 will only fire if something else raises it. A dead live backend would yield a run with MANUAL_CHECK/ALERT findings, not an exception. Requirement 12.8 ("live inference call fails -> 503") needs a deliberate design choice, for example inspecting per-call results or a preflight check. Raise this with the user before implementing 5.3. `AirGapViolationError` does propagate.
- The adapter exposes no per-call observer. `call_structured` is imported by name into each specialist (`compliance_agent`, `bid_leveling_agent`, `risk_equivalents_agent`, `prequal_agent`). The Live_Diagnostic (task 10.3) can observe calls through the `transport` argument that the pipeline passes down (a recording `httpx.AsyncBaseTransport`), as the design says. Repair attempts and token counts are only visible on `LlmCallResult`, which specialists consume internally. They are not on `PipelineRun`; check the telemetry fields on `PipelineRun`/`StageExecutionStatus` before promising per-call repair counts.
- The live naive baseline (task 8.1) can call `call_structured` directly (`router` from `config.ModelRouter`, a simple Pydantic response model, `backend=InferenceBackend.LIVE`-equivalent) under `airgap_guard`, and read `LlmCallResult.raw_text`, `parsed`, tokens and latency.
- `pipeline.py` has 4 occurrences of `stage_observer`; the observer fires only before a stage (see design D2).

## 4. FastMCP mount probe

Versions: fastmcp 4.2.7, FastAPI 0.165.1. Probe: `mcp_app = server.mcp.http_app(path="/mcp", host_origin_protection="auto")`, a throwaway `FastAPI(lifespan=...)` with `GET /api/health`, driven through `httpx.ASGITransport` with the app lifespan active. Strict env, `HF_HUB_OFFLINE=1`.

| Form | `POST /mcp` | `POST /mcp/` | `POST /mcp/mcp` |
|---|---|---|---|
| `app.mount("/", mcp_app)` (**winner**) | **200** (SSE `initialize` result) | 307 -> `/mcp` | 404 |
| `app.mount("/mcp", mcp_app)` | 307 -> `/mcp/` | 404 | 200 |

- `/api/health` returned 200 in both forms. In the root form, API routes declared before the mount take priority.
- The `mcp_app.lifespan(app)` entered through an `AsyncExitStack` ran startup on enter and shutdown on exit (`events == ["started", "stopped"]`). Creating and running a second app in the same process also worked (both runs: 200, started/stopped), so tests can create several apps.
- With `mount("/mcp", ...)` the real endpoint becomes `/mcp/mcp`, which is wrong for clients. Use the root mount.

Winning form:

```python
import contextlib
from fastapi import FastAPI
from aegis_procure import server

def create_app(..., mount_mcp: bool = True) -> FastAPI:
    mcp_app = server.mcp.http_app(path="/mcp", host_origin_protection="auto") if mount_mcp else None

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        async with contextlib.AsyncExitStack() as stack:
            store.initialize()
            stack.callback(store.close)
            if mcp_app is not None:
                await stack.enter_async_context(mcp_app.lifespan(app))
            yield

    app = FastAPI(lifespan=lifespan)
    # ... declare every /api/* route first ...
    if mcp_app is not None:
        app.mount("/", mcp_app)   # LAST, so /api/* wins; client URL is exactly /mcp
    return app
```

Caveats: `/mcp/` redirects (307) to `/mcp`, so clients must use `/mcp`. The mount must be registered after all `/api` routes. Unknown paths outside `/api` fall through to the MCP app and return 404 from it, so the error body will not be the `{"error": {...}}` shape for those. `server.mcp` is a module-level singleton, but `http_app` creates a new app and session manager per call.

## 5. Deterministic cloud/hybrid under strict mode

Probe: `AegisSettings(_env_file=None, aegis_mode=<mode>, aegis_airgap_strict=True)`, `InferenceBackend.DETERMINISTIC_TEST`, fresh `HcailAuditTrail`, `HF_HUB_OFFLINE=1`, 60 s `wait_for`, all four combinations:

| Mode | Package | Gate decision | Stages |
|---|---|---|---|
| cloud | package_a_switchgear | RECOMMEND_AWARD | 6/6 SUCCEEDED (38.6 s) |
| cloud | package_b_chiller_ood | ESCALATE_MANUAL_CHECK | 6/6 SUCCEEDED (25.8 s) |
| hybrid_pareto | package_a_switchgear | RECOMMEND_AWARD | 6/6 SUCCEEDED (35.0 s) |
| hybrid_pareto | package_b_chiller_ood | ESCALATE_MANUAL_CHECK | 6/6 SUCCEEDED (33.5 s) |

No network access was needed. Never probed with strict off (it hangs on Docling/HF).

Timing finding: one deterministic pipeline run takes **about 25-45 s** here, mostly loading cached Docling model weights per PDF (`Loading weights ... 770` lines on stderr). Plan for this:
- The benchmark runs 4 profiles x 2 packages (the three full-pipeline profiles are the same deterministic run), so budget minutes. Consider caching one pipeline run per (package, mode) in the harness when the backend is `deterministic_test`.
- API and SSE tests should not run the real pipeline more often than necessary; use module-scoped fixtures. Use generous test timeouts.
- `HF_HUB_OFFLINE=1` is needed for any live cloud/hybrid run (non-strict), which is when the HF download hang occurs. It is harmless in strict mode.
