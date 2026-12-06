# Spec 2 Implementation Summary: Datasets, Specialists, MCP

## 1. Overview and final verification

Spec 2 (`02-datasets-specialists-mcp`) adds the generated benchmark datasets, the four procurement specialists, the Validator / H-CAIL / Telemetry services, the six-stage pipeline, the FastMCP server, and the Amber client demo. Spec 1 files are unchanged (section 11).

Final verification (task 23), run in this order on macOS, Python 3.12.14 (uv-managed):

| # | Command | Result |
|---|---|---|
| 1 | `uv sync` | Exit 0. Resolved 183 packages, checked 157. |
| 2 | `uv run python data/generate_datasets.py` | Exit 0. "generated and validated 23 artifacts: IFC=4, PDF=11, SQLite=1, JSON=6, MD=1 (raw=21, derived=2)". All 23 SHA-1s were identical before and after the run (`diff` of the two listings was empty). |
| 2b | `uv run python data/generate_datasets.py --validate-only` | Exit 0. "validated 23 artifacts". |
| 3 | `uv run pytest tests/ -v` (AEGIS_* variables unset) | **658 passed, 0 failed, 0 skipped, 0 errors** in 25.76 s. |
| 4 | `AEGIS_MODE=airgapped AEGIS_AIRGAP_STRICT=1 AEGIS_LLM_BACKEND=deterministic_test uv run pytest tests/ -q` | **658 passed, 0 failed, 0 skipped, 0 errors** in 25.58 s. |
| 5 | The 4 Spec 1 test files alone | **225 passed** in 0.58 s. |
| 6 | `uv run ruff check .` / `uv run ruff format --check .` | "All checks passed!" / "45 files already formatted". |
| 7 | `uv run python amber_client_demo.py` | Exit 0. Package A: `RECOMMEND_AWARD`, recommended `VEND-APEX-001`. |
| 7b | `uv run python amber_client_demo.py --package package_b_chiller_ood` | Exit 0. Package B: `ESCALATE_MANUAL_CHECK`, no recommended vendor. |
| 8 | `git diff --stat HEAD -- <Spec 1 frozen paths>` | Empty. |
| 9 | Spec 3 files | None present (section 11). |
| 10 | `tests/test_solvers.py::test_no_solver_imports_llm_sdk` | 1 passed. |

The developer shell exports `AEGIS_MODE=airgapped`, `AEGIS_AIRGAP_STRICT=1` and `AEGIS_LLM_BACKEND=deterministic_test` by default. Run 3 removed them explicitly with `env -u`. Runs 5 to 7 inherited them.

The strict run's captured logs contain `ERROR` lines, for example `AIRGAP_VIOLATION ... 'evil.example.com'` and `injected bid failure`. Negative tests produce these lines on purpose and assert on them. None of them is a test error. Spec 1's guard tests use fake DNS and spies. The MCP air-gap test raises a synthetic `AirGapViolationError`. No test opens a real external connection.

Per-file counts (identical in runs 3 and 4):

| File | Tests | Spec |
|---|---|---|
| `tests/test_contracts.py` | 130 | 1 |
| `tests/test_airgap_guard.py` | 32 | 1 |
| `tests/test_ingestion.py` | 20 | 1 |
| `tests/test_solvers.py` | 43 | 1 |
| `tests/test_datasets.py` | 34 | 2 |
| `tests/test_package_evidence.py` | 8 | 2 |
| `tests/test_llm_adapter.py` | 64 | 2 |
| `tests/test_compliance_agent.py` | 20 | 2 |
| `tests/test_bid_leveling_agent.py` | 20 | 2 |
| `tests/test_risk_equivalents_agent.py` | 20 | 2 |
| `tests/test_prequal_agent.py` | 16 | 2 |
| `tests/test_validator_service.py` | 27 | 2 |
| `tests/test_hcail_gate.py` | 42 | 2 |
| `tests/test_telemetry_support.py` | 30 | 2 |
| `tests/test_pipeline.py` | 25 | 2 |
| `tests/test_mcp_contracts.py` | 127 | 2 |
| **Total** | **658** (225 Spec 1 + 433 Spec 2) | |

## 2. Files created and modified

All paths below are new (untracked) unless marked modified.

`data/`:
- `generate_datasets.py`: offline generator and validator for all 23 artifacts (`--output-dir`, `--force`, `--validate-only`).
- `DATASET_CONTRACT.md`: binding dataset contract. Sections A to I cover layouts. Section E defines the canonical keys and section J the normative evaluation rules. It is hand-maintained and not one of the 23 generated artifacts.
- The 23 generated artifacts (section 3).

`src/aegis_procure/specialists/` (Workers):
- `llm_adapter.py`: the only LLM boundary. It selects the backend with `AEGIS_LLM_BACKEND` (`deterministic_test` default, or `live`), loads Ollama sequentially (`keep_alive`; the previous model is unloaded with `keep_alive: 0`), and runs structured-output repair (max 2 passes). It is the only Spec 2 module that imports `httpx`.
- `package_evidence.py`: generic package discovery and PDF classification by page-1 header lines.
- `compliance_agent.py`, `bid_leveling_agent.py`, `risk_equivalents_agent.py`, `prequal_agent.py`: the four specialists. MCP tool-name constants live here.

`src/aegis_procure/services/` (Service and Support agents):
- `validator_service.py`: independent evidence index and citation validation, plus compliance and prequal downgrades.
- `hcail_gate.py`: the §J10 gate, authorization states, and a hash-chained audit trail.
- `telemetry_support.py`: honest telemetry roll-ups.

`src/aegis_procure/pipeline.py`: the six-stage deterministic pipeline (`STAGE_ORDER`).

`src/aegis_procure/server.py`: the FastMCP server (section 5).

`amber_client_demo.py`: MCP SDK stdio client that prints an audit report (`--package`, JSON output option).

`tests/`: 12 new files (section 1 table).

Modified, additive only (`git diff HEAD`):
- `pyproject.toml` (+5 lines): `[project.scripts] aegis-mcp = "aegis_procure.server:main"`, and under `[tool.ruff]` `extend-exclude = [".kiro"]` with a comment (ruff 0.17 formats Python fences in Markdown).
- `.env.example` (+4 lines): comment lines and `AEGIS_LLM_BACKEND=deterministic_test`. The variable is read directly by `llm_adapter.py` and is not an `AegisSettings` field.

Unchanged and tracked: `src/aegis_procure/services/__init__.py`, `specialists/__init__.py`, `benchmarks/.gitkeep`, `ui/.gitkeep`.

## 3. Generated dataset inventory

23 artifacts (`expected_artifacts()` in `generate_datasets.py`). By kind: IFC 4, PDF 11, SQLite 1, JSON 6, MD 1. By role: raw 21, derived 2 (the two `y_gold.json` files).

| Path (under `data/`) | Kind |
|---|---|
| `cwicr_rates.sqlite` | SQLite |
| `CWICR_PROVENANCE.md` | MD |
| `oem_equivalents.json` | JSON |
| `vendor_prequal_registry.json` | JSON |
| `package_a_switchgear/hyperion_revA.ifc`, `hyperion_revB.ifc` | IFC |
| `package_a_switchgear/Spec_Div26_262413.pdf`, `RFI_104_Addendum.pdf` | PDF |
| `package_a_switchgear/schedule_cpm.json` | JSON |
| `package_a_switchgear/quotes/{Apex_Power_Systems,VoltCore_Industrial,Meridian_Electrical,Nexus_Switchgear}.pdf` | PDF |
| `package_a_switchgear/y_gold.json` | JSON (derived) |
| `package_b_chiller_ood/titan_revA.ifc` (2 `IfcChiller`), `titan_revB.ifc` (3 `IfcChiller`) | IFC |
| `package_b_chiller_ood/Spec_Div23_236416.pdf`, `RFI_209_Addendum.pdf` | PDF |
| `package_b_chiller_ood/schedule_cpm.json` (5 nodes) | JSON |
| `package_b_chiller_ood/quotes/{Glacier_Thermal_Systems,Boreal_Mechanical,Cascade_Chiller_Works}.pdf` | PDF |
| `package_b_chiller_ood/y_gold.json` | JSON (derived) |

Determinism: rerunning the generator in the same directory rewrote all 23 files with byte-identical content (SHA-1 listings matched). Tests `test_req_1_3_fresh_dir_generation_is_reproduced` and `test_req_1_3_1_7_rerun_same_dir_is_reproduced_without_duplicates` cover a fresh directory and a rerun. The fingerprints were verified with ifcopenshell 0.9.0.post1, reportlab 5.1.3, pdfplumber 0.11.11 and the bundled SQLite. Other versions of IfcOpenShell, ReportLab or SQLite may produce different bytes, though the validators should still pass.

## 4. Grounding sources

CWICR (`cwicr_rates.sqlite`, `CWICR_PROVENANCE.md`):
- The table layout follows the public DDC-CWICR dataset (Data Driven Construction, https://github.com/datadrivenconstruction/OpenConstructionEstimate-DDC-CWICR). `schema_meta.source_name` = `DDC-CWICR-pattern`.
- No upstream data is copied or downloaded.
- IDs are derived (`AEGIS-CWICR-DIV{23|26}-NNN`) and every row has `is_source_native_id = 0`. Rates are round, project-modeled planning values. None of them is an official CWICR code or rate.
- The 9 rows:

| cwicr_id | Description | Unit | USD |
|---|---|---|---|
| `AEGIS-CWICR-DIV23-001` | Chiller loop propylene glycol fill and concentration test | LS | 22,000 |
| `AEGIS-CWICR-DIV23-002` | Chiller factory performance testing (witnessed) | LS | 35,000 |
| `AEGIS-CWICR-DIV23-003` | Chiller vibration isolators, spring type, per chiller set | set | 9,500 |
| `AEGIS-CWICR-DIV23-004` | Chiller rigging and setting, crane and crew | LS | 42,000 |
| `AEGIS-CWICR-DIV26-001` | Freight and delivery of LV switchgear lineup to site | LS | 18,500 |
| `AEGIS-CWICR-DIV26-002` | Crane rigging and setting of LV switchgear sections | LS | 24,000 |
| `AEGIS-CWICR-DIV26-003` | Seismic anchoring of LV switchgear, per section | section | 3,200 |
| `AEGIS-CWICR-DIV26-004` | Factory witness testing (FWT) of LV switchgear lineup | LS | 15,000 |
| `AEGIS-CWICR-DIV26-005` | Additional LV switchgear section (bay), furnished | section | 185,000 |

OEM catalog (`oem_equivalents.json`):
- The catalog is hand-authored from real manufacturer product families. Each `oem_sku` is a project family key, not a manufacturer part number.
- Values not confirmed from a manufacturer source are listed in `unverified_attributes` and left out of `attributes`.
- There are 8 families:

| oem_sku | Category | Primary source (`public_reference.url`) | Verified | Unverified |
|---|---|---|---|---|
| `ABB-EMAX-2` | lv_power_circuit_breaker | abb.com …/air-circuit-breakers/emax2 (listing from library.e.abb.com Emax2 overview PDF) | frame_current_max_a, frame_current_min_a, frame_size_count, listing_standard, max_interrupting_rating_ka_at_480v | max_voltage_vac |
| `ABB-RELIAGEAR-SG` | lv_switchgear | electrification.us.abb.com/products/switchgear/reliagear-lv-sg-switchgear | breaker_family, breaker_frame_current_max_a/min_a, main_bus_rating_max_a/min_a, max_voltage_vac | bus_conductor_material, listing_standard, max_short_circuit_rating_ka |
| `EATON-MAGNUM-PXR` | lv_switchgear | eaton.com …/magnum-pxr-low-voltage-switchgear.html (bus/current/kA/listing from eaton.com/ca front-access Magnum PXR page) | bus_conductor_material, bus_plating_optional, bus_plating_standard, listing_standard, max_continuous_current_a, max_short_circuit_rating_ka, max_voltage_vac | none |
| `EATON-POW-R-LINE-C` | lv_switchboard | eaton.com …/pow-r-line-c-switchboards.html | main_bus_rating_max_a, max_voltage_vac | bus_conductor_material, listing_standard, max_short_circuit_rating_ka |
| `SCHNEIDER-MASTERPACT-MTZ` | lv_power_circuit_breaker | se.com/us/en/product-range/65745-masterpact-mtz-circuit-breakers-ul-ansi/ (frame current from se.com …/masterpact-mtz/) | frame_current_max_a, frame_current_min_a, frame_size_count | listing_standard, max_interrupting_rating_ka_at_480v, max_voltage_vac |
| `SCHNEIDER-QED-2` | lv_switchboard | download.se.com … ML_Product_QED-2_One_Pager (overcurrent from productinfo.se.com Digest Plus) | max_overcurrent_device_a, max_short_circuit_rating_ka, max_voltage_vac | bus_conductor_material, listing_standard, main_bus_rating_max_a |
| `TRANE-CENTRAVAC` | centrifugal_chiller | trane.com …/canada/…/centrifugal-liquid-cooled-chillers.html (compressor/refrigerant from the Trane Asia-Pacific page) | capacity_max_tons, capacity_min_tons, compressor_type, refrigerant_options | full_load_efficiency_kw_per_ton |
| `YORK-YK` | centrifugal_chiller | docs.johnsoncontrols.com YK Style G Engineering Guide (Form 160.75-EG1); refrigerants from the YK Style H operations guide | capacity_max_kw_th, capacity_max_tons, capacity_min_kw_th, capacity_min_tons, compressor_type, refrigerant_options | full_load_efficiency_kw_per_ton |

Vendor registry (`vendor_prequal_registry.json`):
- `disclosure`: "SYNTHETIC TEST FIXTURE DATA. Vendor identities, licenses, EMR, OSHA, bonding and schedule records are fabricated for testing and do not represent real businesses or filings."
- 7 vendors: `VEND-APEX-001`, `VEND-VOLTCORE-002`, `VEND-MERIDIAN-003`, `VEND-NEXUS-004`, `VEND-GLACIER-101`, `VEND-BOREAL-102`, `VEND-CASCADE-103`.
- A `null` field means the evidence is missing. Conflicts are surfaced and never resolved.

## 5. MCP interface for Spec 3 (from `src/aegis_procure/server.py`)

Server: name `aegis-procure-mcp`. The version is the installed `aegis_procure` package version (`0.1.0`, falling back to `"0.1.0"` if the package is not installed). The server is created with `mask_error_details=True` and `strict_input_validation=True`.

Tools (`TOOL_NAMES`; an import-time check fails if they drift):

| Tool | Runs | Returns |
|---|---|---|
| `audit_bim_and_submittal_compliance` | Compliance agent | `ComplianceToolResult` |
| `level_bids_and_clarify` | Bid leveling agent (with CNP) | `BidLevelingToolResult` |
| `forecast_disruption_and_equivalents` | Schedule risk and equivalents agent | `ScheduleRiskToolResult` |
| `vet_vendor_prequalification` | Bid leveling, then prequal agent | `PrequalificationToolResult` |
| `run_procurement_pipeline` | The full six-stage pipeline | `PipelineToolResult` |

Input (identical for all five tools): one required argument, `package: str`.
- The value must fully match `[A-Za-z0-9][A-Za-z0-9._-]{0,127}`. `.` and `..` are rejected.
- The value must name a discovered package. A package is any subdirectory of the data root that holds `schedule_cpm.json` (`PACKAGE_MARKER_FILENAME`) and whose real path sits directly in the root. Symlinks that escape the root are rejected.
- The data root is `$AEGIS_DATA_DIR` if set and non-blank, else `<repo>/data` (source or editable install only).
- Packages are discovered on every call. There is no hardcoded package list.

Output models (frozen, `extra="forbid"`):
- The four specialist results share these fields: `package_id: str`, `governance: "UNGATED_SPECIALIST_OUTPUT"`, `note: str`, and `report` holding the Spec 1 contract (`ComplianceReport`, `BidLevelingReport`, `ScheduleRiskReport` or `PrequalificationReport`). This output has not passed the Validator or H-CAIL.
- `PipelineToolResult` has two fields:
  - `result`: a Spec 1 `ProcurementPipelineResult` with `pipeline_id, package_id, compliance_report, bid_leveling_report, schedule_risk_report, prequalification_report, validation_report, gate_decision, provenance, telemetry, completed_at`.
  - `summary`: a dict with `pipeline_id, package_id, completed_at, execution_status, failed_stages, stages[] {stage, sequence_no, status, procurement_status, reason, error, …}, gate {decision, recommended_vendor_id, requires_human_approval, authorization_state, triggering_verdicts, package_findings, per_vendor {vendor_id: {decision, reasons}}}, validation {is_valid, inconsistency_count, alert_finding_count, …}, provenance_count, telemetry {tokens_reported, cost_status, missing_specialists, pipeline, specialists[]}`.
- `structuredContent` equals `model.model_dump(mode="json")`. Spec 1 models are `strict=True`, so rebuild them with `Contract.model_validate_json(json.dumps(payload))`, not `model_validate`.

Errors: a FastMCP `ToolError` whose message is `[AEGIS_ERROR code=<CODE>] <message>`. `ERROR_MESSAGE_RE` parses it. Messages are redacted (secrets and host paths) and clipped to 1000 characters.

| Code | Cause |
|---|---|
| `INVALID_PACKAGE_NAME` | `package` fails the name rule or resolves outside the root. The message lists valid packages. |
| `PACKAGE_NOT_FOUND` | Unknown package. The message lists valid packages. |
| `PIPELINE_INPUT_MISSING` | `PipelineInputError` or `FileNotFoundError`. Paths are shown as `<data_root>/...`. |
| `PIPELINE_STAGE_FAILED` | The Validator or H-CAIL stage raised. No partial result is returned. |
| `AIRGAP_VIOLATION` | `AirGapViolationError` anywhere in the exception chain. Only the blocked host is named. |
| `CONFIGURATION_ERROR` | Invalid `AEGIS_LLM_BACKEND` or `AegisSettings` value. Field names only, never the value. |
| `DATA_ERROR` | Schedule, OEM catalog, unit, ambiguous element parameter, or JSON decode errors. |
| `INTERNAL_ERROR` | Anything else, or a result containing a configured secret (fails closed). The message is generic with `ref=<12 hex>`. |

Transports and CLI (`main()`; also `python -m aegis_procure.server`; console script `aegis-mcp`):

| Option | Env var | Default |
|---|---|---|
| `--transport {stdio,streamable-http}` | `AEGIS_MCP_TRANSPORT` | `stdio` |
| `--host` | `AEGIS_MCP_HOST` | `127.0.0.1` |
| `--port` (1 to 65535) | `AEGIS_MCP_PORT` | `8765` |
| `--path` | none | `/mcp` |
| `--allow-remote` | none | off |

Bind policy:
- Loopback (`127.0.0.1`, `::1`, `localhost`) is always allowed.
- Under strict air-gap mode, or when settings are unreadable, any other host is refused even with `--allow-remote`.
- With strict mode off, a non-loopback host needs `--allow-remote` and logs a warning.
- `host_origin_protection="auto"` is set.
- There is no authentication.

Exit codes: 0 normal shutdown (also Ctrl-C and SIGTERM), 2 invalid options, 3 bind refused (`EXIT_BIND_REFUSED`).

Logging goes to stderr only, and the FastMCP banner is off. Tool calls are serialized by one `asyncio.Lock`.

Tool annotations (all five tools): `readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False`.

## 6. `y_gold.json` schema (for the Spec 3 ARCHER `A_U` evaluator)

Both files share one schema (`schema_version` 1, `sort_keys=True`, two-space indent).

Top-level keys: `schema_version`, `package_id`, `generation_method` (`"scenario_definition"`), `oracle_notice` ("Benchmark labels for evaluation only; never runtime input; not derived from agent output"), `rules_reference` (`"DATASET_CONTRACT.md sections E and J"`), `key_conventions`, `required_provenance`, plus the label sections below.

`y_gold.json` is an oracle. No specialist, service, pipeline or server code reads it. The labels are computed by a plain-Python implementation of §J inside the generator, which imports none of the specialists, services or pipeline. `validate_y_gold` then cross-checks the labels against the Spec 1 solvers.

| Section | Fields | Key | Maps to pipeline result |
|---|---|---|---|
| `compliance[]` | requirement_id, subject_type (`vendor` / `ifc_element`), subject_id, clause_id, parameter, operator, required_value, required_unit, claimed_value, claimed_unit, original_claim, unit_normalized, expected_verdict, citation_doc_ids | `requirement_id = "{vendor_id}::{clause_id}"` or `"{ifc_guid}::{clause_id}"` (governing clause) | `result.compliance_report.results[]` by `requirement_id`: `verdict`, `claimed_value`, `required_value`, `unit_normalized`, `citations[].doc_id` |
| `bim_diffs[]` | ifc_guid, element_name, change_types, property_changes | `ifc_guid` | Not in the MCP result. Compare with Spec 1 `ifc_bridge.diff_revisions`. Changed GUIDs appear as `ifc_guid` in compliance citations. |
| `precedence[]` | parameter, governing_clause_id, governing_doc_id, superseded_clause_ids | `parameter` | Indirect: the `clause_id` suffix of compliance `requirement_id`. No separate field. |
| `bid_lines[]` | vendor_id, line_id, expected_price_status, quoted_quantity, required_quantity, cwicr_ref | `(vendor_id, line_id)`; `line_id` = Bid Form Item Code | `result.bid_leveling_report.vendor_bids[].line_items[]` (`vendor_id`, `line_id`, `price_status`). `raw_quantity` = quoted quantity. `required_quantity` is not in the MCP result. |
| `cwicr_adjustments[]` | vendor_id, line_id, reason, cwicr_id, cwicr_unit, cwicr_unit_cost_usd, plug_quantity, plug_amount_usd | `(vendor_id, line_id) -> cwicr_id` | `vendor_bids[].plug_adjustments[]` (`line_id`, `reason`, `plug_amount_usd`, `cwicr_id`) |
| `quantity_reconciliation[]` | vendor_id, line_id, quoted_quantity, revised_quantity, additional_quantity, unit_price, additional_cost_usd | `(vendor_id, line_id)` | Aggregated only: `vendor_bids[].revision_adjustment_total_usd` |
| `landed_cost[]` | vendor_id, base_quoted_total_usd, plug_cost_total_usd, revision_adjustment_total_usd, true_landed_cost_usd, landed_cost_complete, unresolved_line_ids | `vendor_id` | `vendor_bids[]` totals (first four). `landed_cost_complete` / `unresolved_line_ids`: not in the result. Derive them from unplugged non-priced lines, from `clarification_traces` not `ACCEPTED`, or from `summary.gate.per_vendor[].reasons` (`UNRESOLVED_BID_LINE:<line_id>`). |
| `cnp_clarifications[]` | vendor_id, line_id, price_status, max_rounds, message_sequence, expected_termination_reason_deterministic_test, expected_verdict | `(vendor_id, line_id)` | `vendor_bids[].clarification_traces[]` (`vendor_id`, `line_id`, `termination_reason`, `messages[]`). `message_sequence` lists message types in protocol order (`cfp, propose, refine`). The trace re-sends `cfp` in round 2, so the actual trace is `(1,cfp) (1,propose) (2,cfp) (2,refine)`. |
| `schedule[]` | vendor_id, cpm_node_id, forecast_node_id, ld_class, ld_exposure_lower_bound_usd, ld_exposure_analytic_p80_usd, p80_weeks_analytic, p_on_time_analytic, target_week, exceeds_2m | `forecast_node_id = "{vendor_id}::{ld_milestone_node_id}"` | `result.schedule_risk_report.forecasts[]` by `node_id`, using `ld_exposure_usd`. `ld_class` = `NO_LD_EXPOSURE` if that value is 0, else `LD_EXPOSURE`. Gold checks `ld_exposure_usd >= lower_bound` and `(ld_exposure_usd > 2,000,000) == exceeds_2m`; the analytic values are reference only. |
| `equivalents[]` | vendor_id, original_requirement_id, candidate_oem_sku, equipment_category, evaluated_criteria[] {attribute, requirement_parameter, governing_clause_id, outcome}, expected_match_type, match_confidence, description_prefix, citation_doc_id | `(original_requirement_id = "{vendor_id}::{vendor_lead_time_node_id}", candidate_oem_sku)` | `result.schedule_risk_report.equivalents[]` (`original_requirement_id`, `candidate_oem_sku`, `match_confidence`, `citation.doc_id`). Match type: `candidate_description` starting with `"MANUAL_CHECK: "` (confidence 0.0) is `MANUAL_CHECK`, else `ACCEPTABLE_EQUIVALENT` (0.8). |
| `prequal[]` | vendor_id, expected_verdict, expected_risk_triggers, conflicting_evidence, conflict_fields, bid_value_usd, citation_doc_id | `vendor_id` | `result.prequalification_report.scorecards[]` (`verdict`, `risk_triggers`, `bid_value_usd`, `citations[].doc_id`) |
| `hcail` | package_decision, recommended_vendor_id, per_vendor, per_vendor_reasons, escalating_bim_findings, expected_validation_is_valid, requires_human_approval, recommendation_is_not_award | per package | `result.gate_decision.decision`, `summary.gate.recommended_vendor_id`, `summary.gate.per_vendor[v].decision` / `.reasons`, `summary.gate.package_findings` (`BIM_ALERT:<requirement_id>`), `result.validation_report.is_valid`, `gate_decision.requires_human_approval` |
| `required_provenance` | doc_ids, ifc_guids, cwicr_ids, oem_skus | per package | `result.provenance[]` (`doc_id`, `ifc_guid`, `cwicr_id`, `oem_sku`) |

Notes:
- `citation_doc_ids` is a minimum subset. A finding must cite at least these doc IDs and may cite more real ones (for example the previous IFC revision of a modified element). `tests/test_pipeline.py::test_reports_match_gold` checks `set(gold) <= set(cited)`.
- `property_changes` is a dict `"<Pset>.<property>" -> [before, after]`, a JSON list, for example `{"Pset_AegisElectricalRatings.sccr": [65.0, 100.0]}`.
- Doc IDs are file stems (§J11).
- Only the milestone forecast carries contractual LD. Every forecast node carries a non-zero `ld_exposure_usd` from the solver (section 10).
- Headline labels, asserted by `tests/test_datasets.py`:
  - Package A: `RECOMMEND_AWARD`, recommended `VEND-APEX-001`. VoltCore true landed cost 1,662,100.00. Nexus `unresolved_line_ids == ["A-02"]`.
  - Package B: CH-3 capacity (`1U71FRTAPHGPV0j8ZbysPy::23-6416-2.2.A`) is `ALERT` with `claimed_value` null. The package is `ESCALATE_MANUAL_CHECK` with `recommended_vendor_id` null.

## 7. Scenario results (pipeline, deterministic backend)

The demo output matched y_gold in both runs. `test_reports_match_gold` and `test_gate_and_validation_match_gold` check the same parity in-process, and the `test_stdio_*` tests check it over stdio.

Package A (`package_a_switchgear`, switchgear):
- Compliance: 25 checks, PASS 23, FAIL 2. The FAILs are `VEND-VOLTCORE-002::26-2413-2.3.A` (Aluminum vs Copper) and `VEND-VOLTCORE-002::RFI-104-R1` (65 < 100 kA; RFI-104-R1 supersedes 26-2413-2.2.B).
- BIM diffs: SWGR-MSB-1 and SWGR-MSB-2 SCCR changed from 65 to 100 (PROPERTY_MODIFIED). SWGR-MSB-3 was ADDED (2 to 3 sections).

| Vendor | Base | Plugs | Revisions | True landed | Prequal | Gate |
|---|---|---|---|---|---|---|
| VEND-APEX-001 | 1,380,000 | 0 | 0 | 1,380,000 | PASS 1.000 | RECOMMEND_AWARD |
| VEND-MERIDIAN-003 | 1,295,000 | 0 | 0 | 1,295,000 | PASS 0.942 (SCHEDULE_VARIANCE_RISK) | HOLD (LD_EXPOSURE; M-14 P80 53.4 wk, LD 6,001,878.08) |
| VEND-NEXUS-004 | 1,310,000 | 0 | 0 | 1,310,000 | ALERT 0.977 (MISSING / CONFLICTING osha_evidence_present, SCHEDULE_VARIANCE_RISK) | ESCALATE (PREQUAL_ALERT, UNRESOLVED_BID_LINE:A-02) |
| VEND-VOLTCORE-002 | 1,140,000 | 67,100 | 455,000 | 1,662,100 | PASS 1.000 | HOLD (2 compliance FAILs) |

VoltCore detail:
- Plugs: A-04 BLANK_MISSING 3 × 3,200 (DIV26-003); A-05 18,500 (DIV26-001); A-06 24,000 (DIV26-002); A-07 15,000 (DIV26-004).
- Revisions: A-01 reconciled from 2 to 3 at 455,000. A-03 INCLUDED_ZERO reconciled from 2 to 3 at 0.

Other Package A results:
- CNP: Nexus A-02 (AMBIGUOUS_TBD) ended `ROUND_LIMIT_REACHED` after 2 rounds.
- Equivalents (Meridian only): `EATON-MAGNUM-PXR` ACCEPTABLE_EQUIVALENT 0.8; `ABB-RELIAGEAR-SG` MANUAL_CHECK 0.0 (unverified SCCR and bus material).
- Package decision: `RECOMMEND_AWARD` for `VEND-APEX-001`. Meridian is cheaper but ineligible. The rationale states that lowest cost alone never selects a vendor.

Package B (`package_b_chiller_ood`, chillers; out-of-distribution relative to A):
- Compliance: 21 checks, PASS 19, FAIL 1 (`VEND-CASCADE-103::RFI-209-R1`, 2300 < 2400 GPM), ALERT 1 (CH-3 capacity missing; never treated as zero).
- BIM diff: CH-3 ADDED.

| Vendor | Base | Plugs | Revisions | True landed | Prequal | Gate |
|---|---|---|---|---|---|---|
| VEND-GLACIER-101 | 1,982,000 | 22,000 | 0 | 2,004,000 | PASS 1.000 | RECOMMEND_AWARD |
| VEND-BOREAL-102 | 1,325,000 | 105,500 | 640,000 | 2,070,500 | MANUAL_CHECK 0.875 (EMR_FLAG_BAND) | ESCALATE (PREQUAL_MANUAL_CHECK) |
| VEND-CASCADE-103 | 1,908,000 | 0 | 0 | 1,908,000 | FAIL 0.789 (LICENSE_INVALID, SCHEDULE_VARIANCE_RISK) | HOLD (COMPLIANCE_FAIL:RFI-209-R1, PREQUAL_FAIL, LD_EXPOSURE; M-22 P80 53.2 wk, LD 2,574,877.25) |

Other Package B results:
- No CNP: every line is priced or plugged.
- Equivalents (Cascade only): `TRANE-CENTRAVAC` and `YORK-YK`, both ACCEPTABLE_EQUIVALENT 0.8.
- Package decision: `ESCALATE_MANUAL_CHECK` with package finding `BIM_ALERT:1U71FRTAPHGPV0j8ZbysPy::23-6416-2.2.A`. Glacier is eligible but withheld until the package-level finding is resolved. There is no recommended vendor.

OOD statement: Package B runs through the same code path as Package A, with no package-specific branching. The static scan tests reject package, vendor or document literals:
- `tests/test_pipeline.py::test_pipeline_source_has_no_package_constants`
- `tests/test_pipeline.py::test_both_packages_share_one_code_path`: the same six entry-point functions run in the same order for both packages.
- `tests/test_mcp_contracts.py::test_server_has_no_package_or_vendor_specific_constants`
- `tests/test_mcp_contracts.py::test_renamed_package_copy_runs_through_the_same_generic_path`
- `test_agent_source_has_no_package_or_vendor_string_constants` (bid leveling and risk agents)
- `test_agent_code_has_no_package_specific_literals` (compliance agent)
- `test_no_package_or_vendor_specific_strings` (prequal agent)

## 8. Validator, H-CAIL, telemetry

Validator Service (`services/validator_service.py`):
- It rebuilds an evidence index from the package artifacts, independent of the specialists, and checks every citation identifier against that real evidence.
- On genuine data it reports `is_valid: True` with 0 inconsistencies for both packages, across 20 check groups.
- Negative tests in `tests/test_validator_service.py` run on both packages where parametrized. Each injection below is flagged:
  - a fake OEM SKU
  - a fake IFC GUID (results in ALERT)
  - a fake CWICR ID
  - a page number past the last page (ALERT)
  - an unknown doc_id (ALERT)
  - an altered table quote
  - a bbox outside the page
  - a GUID that exists only in the other IFC revision
  - a value asserted for an unverified OEM attribute
  - an altered prequal registry quote (the scorecard becomes ALERT with trigger appended; score and citations kept)
  - a source_type / doc kind mismatch
  - a corrupt PDF (recorded in `load_errors`; citations to it are invalid)
- `test_no_silent_deletion_across_all_injections` shows that downgrades never delete findings or alter citations.
- In the pipeline, the gate only sees downgraded reports (`test_gate_receives_downgraded_compliance_report`).

H-CAIL gate (`services/hcail_gate.py`):
- Decisions follow the §J10 rules (per-vendor first match; package-level escalation on BIM ALERT / MANUAL_CHECK or invalid validation). Ties break on lowest true landed cost, then smallest `vendor_id`.
- `requires_human_approval` is always `True`. The rationale ends with "Machine recommendation only; requires human approval and final authorization; this is not an award."
- `AuthorizationState`: `MACHINE_RECOMMENDATION` (the only state the gate emits), `HUMAN_APPROVED`, `HUMAN_REJECTED`, `FINAL_AUTHORIZED`.
- `HcailAuditTrail` is append-only and hash-chained. Each entry's hash is sha256 of the canonical JSON of `{previous_hash, entry}`, and the first entry chains from `GENESIS_HASH` (64 zeros). There is no update or delete API.
- The trail is in-memory by default. With a file path, each entry is appended as a JSON line (`"a"` mode, flushed and fsynced), and an existing file must pass chain verification on load.
- `record_human_approval` and `record_final_authorization` are human-only. Machine actor IDs and blank IDs are rejected. Final authorization needs a prior approval, is blocked by a rejection, and applies only to `RECOMMEND_AWARD`.
- These functions are Python API only. They are not MCP tools, and the server never calls them. Each pipeline call uses a fresh in-memory trail with exactly one gate decision.

Telemetry (`services/telemetry_support.py`) honesty rules:
- `tokens_reported=False` when any live call reported no token count. Token fields are then a lower bound and missing counts are never estimated.
- `cost_status` is `zero_local`, `computed` or `unknown`. With `unknown`, `cost_usd = 0.0` is a placeholder required by the contract, not a cost claim.
- `airgap_enforced` is true only if strict mode is configured and the guard was active for the stage.
- `models_used` lists only models that produced output; fixture calls add none.
- No prices are hardcoded. Cloud pricing comes from the file named by `AEGIS_CLOUD_PRICING_PATH`.
- Demo result for both packages: all specialists `airgapped`, `airgap_enforced=True`, no models, 0/0 tokens, `cost_status=zero_local`, source `deterministic_fixture`.

## 9. Pipeline execution order

`pipeline.STAGE_ORDER = (COMPLIANCE, BID_LEVELING, SCHEDULE_RISK, PREQUALIFICATION, VALIDATOR, HCAIL_GATE)`. The values are `compliance, bid_leveling, schedule_risk, prequalification, validator, hcail_gate`.
- Execution uses plain Python control flow. `next_sequence_no` asserts that each stage is the expected next one, and no LLM chooses the order.
- Specialist failures complete the run as `PARTIAL` and force `ESCALATE_MANUAL_CHECK`. A Validator or Gate failure raises `PipelineStageError`, and an air-gap violation always propagates.

Tests in `tests/test_pipeline.py`:
- `test_stage_order_constant`: AST check that the constant is a literal.
- `test_stages_run_in_fixed_order`: both packages; six stages with `sequence_no` 1 to 6; validator before gate.
- `test_validator_failure_never_reaches_gate`
- `test_bid_leveling_failure_is_partial`
- `test_compliance_failure_skips_schedule_risk`
- `test_airgap_violation_propagates`
- `test_one_gate_decision_per_run_in_audit_trail`
- `test_deterministic_with_fixed_clocks`

`tests/test_mcp_contracts.py::test_pipeline_description_states_fixed_stage_order` checks the tool description. The demo printed the six stages in order, all `SUCCEEDED`, for both packages.

## 10. Known limitations and deviations

- **OEM catalog**: values come from manufacturer web pages and documents as confirmed during task 3.1. Some sources could not be fully confirmed. For example, ABB ReliaGear's UL 1558 guide sits behind a signed, expiring URL, and Trane's regional pages state different capacity ranges. Those values are marked unverified, which yields `MANUAL_CHECK`. The values are family-level, not configured products.
- **CWICR**: IDs are derived and rates are modeled (section 4). They are not official DDC-CWICR data.
- **CNP**: in deterministic mode the default `SimulatedNoPricingResponder` never returns a price, so every clarified line ends `ROUND_LIMIT_REACHED` and stays unresolved. No real vendor channel exists. A response is accepted only if it is explicitly labeled as an actual vendor response and passes deterministic post-validation.
- **CNP status sets differ**: the bid leveling agent clarifies unplugged `AMBIGUOUS_TBD`, `BLANK_MISSING` and `FOOTNOTE_EXCLUDED` lines (`CNP_STATUSES`). The generator emits `cnp_clarifications` labels only for `AMBIGUOUS_TBD` and `BLANK_MISSING` (`CNP_PRICE_STATUSES`). The current data has no unplugged `FOOTNOTE_EXCLUDED` line, so this does not affect results. It would matter for a future dataset.
- **Contract §J5 wording**: `DATASET_CONTRACT.md` §J5 still says "`INCLUDED_ZERO` uses a quoted quantity of `0`". Both the generator and the agent actually use a unit price of 0 (VoltCore A-03 reconciled from 2 to 3 at 0.00; Cascade B-04 quoted at the full quantity, so not reconciled). The text should say "unit price".
- **Docling**: Spec 1 `parse_pdf` treats any non-empty candidate cache directory (`DOCLING_ARTIFACTS_PATH`, `~/.cache/docling/models`, `models--docling-project*` in the HF hub) as "cached". It does not check the directory layout, and on any Docling failure it falls back to pdfplumber. No Docling cache exists on this machine, so every run here used the pdfplumber path. The Docling path is not exercised against these datasets.
- **Schedule LD on non-milestone nodes**: Spec 1 `simulate` applies `ld_per_day` to every node, so non-milestone forecasts carry non-zero `ld_exposure_usd`. Examples: Package A `OFCI-XFMR` about 1.89M and `OFCI-UPS` about 1.86M for every vendor; Package B `OFCI-CT` and `OFCI-BAS`. These are solver artifacts. Contractual LD is only the `{vendor_id}::{ld_milestone_node_id}` forecast, which is what the gate and y_gold use.
- **Telemetry latency**: `latency_ms` is the stage's wall time on the pipeline's injectable `monotonic` clock, not per-model latency.
- **Live LLM paths**: Ollama and Gemini are tested only with injected or mocked httpx transports in `tests/test_llm_adapter.py`. No live Ollama daemon or Gemini key was used.
- **HTTP transport**: there is no authentication, so it is for local use only. The streamable-http transport, the bind policy and exit code 3 are implemented in `server.py`, but no automated test covers them. All MCP tests use in-process or stdio sessions.
- **`ifcdiff`**: not installed. The deterministic snapshot diff is authoritative, and the generator logs "ifcdiff not installed; using deterministic comparison only".
- **Not in the MCP result**: per-line `required_quantity`, per-line reconciliation, `landed_cost_complete`, `ld_class`, BIM diffs, and the precedence table. Section 6 lists how to derive each one.
- **`AEGIS_LLM_BACKEND`**: read from the environment by `llm_adapter.py`, because `AegisSettings` (frozen Spec 1) uses `extra="ignore"`.
- **Stale docstring**: the `server.py` module docstring says the `aegis-mcp` script "is added in task 21.4". It now exists in `pyproject.toml`.
- **Byte determinism**: depends on the pinned library versions (section 3).

## 11. Spec 1 unchanged; no Spec 3 work

`git diff --stat HEAD -- src/aegis_procure/contracts.py src/aegis_procure/config.py src/aegis_procure/ingestion src/aegis_procure/solvers tests/test_contracts.py tests/test_airgap_guard.py tests/test_ingestion.py tests/test_solvers.py` printed nothing. `git status --short` on the same paths plus the three `__init__.py` files also printed nothing. The only tracked files with changes are `pyproject.toml` and `.env.example`, both additive (section 2). All 225 Spec 1 tests pass.

Firewall (Req 19.4):
- `test_no_solver_imports_llm_sdk` passes.
- A grep for `httpx`, `requests`, `urllib3`, `aiohttp`, `ollama`, `openai`, `anthropic`, `google*`, `litellm`, `langchain` and `transformers` imports under `solvers/` and `ingestion/` found none.
- Among `specialists/`, `services/`, `pipeline.py` and `server.py`, only `specialists/llm_adapter.py` imports `httpx`. Across `src/`, the only other `httpx` import is Spec 1 `config.py`, which uses it for the air-gap guard's transport patching.
- No LLM SDK is imported anywhere in `src/`.

Scope (Req 19.7): `benchmarks/eval_archer.py`, `src/aegis_procure/api.py`, `docker-compose.yml` and `run_airgapped.sh` do not exist. `ui/` contains only the `ui/.gitkeep` committed with Spec 1; there is no UI code. No FastAPI bridge, React UI, Control Tower, H-CAIL approval interface or deployment script was implemented.
