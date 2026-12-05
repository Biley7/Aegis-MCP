# Spec 1 Implementation Summary: Core Contracts and Solvers

## 1. Overview

Spec 1 (`01-core-contracts-and-solvers`) is complete. All required (non-optional) tasks are finished. The final verification run shows 225 tests passing, `ruff check .` clean, and `ruff format --check .` clean (22 files already formatted).

## 2. Files created

Repo root:
- `pyproject.toml`: project metadata, dependencies, pytest and ruff configuration.
- `uv.lock`: locked dependency set produced by `uv sync`.

`src/aegis_procure/`:
- `contracts.py`: all frozen shared Pydantic contracts and enums (Spec 1's frozen public surface).
- `config.py`: `AegisSettings`, the air-gap guard (`enforce_airgap_guard`, `AirGapViolationError`), and `ModelRouter`.
- `ingestion/ifc_bridge.py`: IFC loading, snapshot extraction, and deterministic revision diffing via ifcopenshell.
- `ingestion/docling_parser.py`: PDF to `ProvenanceCitation` parsing with Docling and an offline pdfplumber fallback.
- `solvers/precedence_graph.py`: authority/timestamp precedence resolution for spec requirements.
- `solvers/compliance_z3.py`: unit normalization and Z3-backed clause evaluation.
- `solvers/bid_accounting.py`: CWICR lookup, unit conversion, price-status classification, revision reconciliation, landed cost.
- `solvers/schedule_mc.py`: seeded Monte Carlo lead-time simulation.
- `solvers/prequal_scorer.py`: deterministic vendor prequalification scoring.

(`__init__.py` files exist in `aegis_procure`, `ingestion`, `solvers`, plus empty `services` and `specialists` packages reserved for Spec 2/3.)

`tests/`:
- `test_contracts.py`: contract validation, immutability, serialization round-trips (130 tests).
- `test_airgap_guard.py`: settings, air-gap guard, and router behavior, fully mock-based (32 tests).
- `test_ingestion.py`: IFC bridge and PDF parser, offline (20 tests).
- `test_solvers.py`: named regression scenarios for all 5 solvers (43 tests).

## 3. Public contracts summary (`contracts.py`)

All models inherit `FrozenModel` (`frozen=True`, `extra="forbid"`, `strict=True`). Timestamps on report/message/decision models must be timezone-aware UTC.

**Base and enums**
- `FrozenModel`: base class for every shared contract.
- `Verdict` (StrEnum): `PASS`, `FAIL`, `ALERT`, `MANUAL_CHECK`, `NA`.
- `AegisMode` (StrEnum): `airgapped`, `cloud`, `hybrid_pareto`.
- `BimChangeType` (StrEnum): `ADDED`, `DELETED`, `PROPERTY_MODIFIED`, `QUANTITY_MODIFIED`, `TYPE_CHANGED`, `CONTAINER_CHANGED`.

**Provenance, telemetry, context**
- `ProvenanceCitation`: source reference (pdf text/table, IFC, CWICR, OEM catalog, prequal registry) with page, section, row, bbox, ids, and a non-empty quote.
- `TelemetryRecord`: per-run mode, air-gap flag, models used, token counts, latency, and cost.
- `ContextTuple`: instruction, curated context, allowed tools, and `model_tier` (`fast_extract`, `deep_reason`, `deterministic`) for one agent call.

**BIM and compliance**
- `BimPropertyValue`: one named IFC property value with optional unit.
- `BimElementSnapshot`: an element's class, spatial location, property sets, quantities, and revision id.
- `BimDiffDelta`: per-GUID diff with change types, separate property and quantity change dicts, class and container before/after.
- `SpecRequirement`: a governing requirement (authority RFI/ADDENDUM/BIM_REV_B/BASE_SPEC, parameter, operator, value, unit, timestamp, citation).
- `SubmittalClaim`: a vendor's claimed value for a requirement id.
- `ClauseAuditResult`: verdict for one requirement, with required/claimed values, `unit_normalized`, citations, rationale.
- `ComplianceReport`: collection of `ClauseAuditResult` for a package.

**Bid leveling and CNP**
- `QuoteLineItem`: one vendor quote line; raw quantity/unit preserved, optional normalized pair, `price_status` (PRICED, INCLUDED_ZERO, BLANK_MISSING, FOOTNOTE_EXCLUDED, AMBIGUOUS_TBD).
- `PlugCostAdjustment`: plug amount applied to a line with missing/excluded/ambiguous price.
- `CnpMessage`: one Contract Net Protocol message (round 1 or 2; cfp/propose/refine/refuse/accept).
- `CnpClarificationTrace`: message history and termination reason (ACCEPTED, ROUND_LIMIT_REACHED, VENDOR_REFUSED) for a vendor line.
- `VendorLeveledBid`: a vendor's lines, plugs, traces, and base/plug/revision/true-landed totals.
- `BidLevelingReport`: all `VendorLeveledBid` for a package.

**Schedule and equivalents**
- `BomScheduleNode`: BOM schedule node with dependencies, critical-path flag, and P50 supplier lead time.
- `LeadTimeForecast`: per-node P50/P80/P95 weeks, slip probability, P80 slip days, LD exposure, risk drivers.
- `OemEquivalentMatch`: candidate OEM SKU matched to an original requirement, with confidence and citation.
- `ScheduleRiskReport`: nodes, forecasts, and equivalents for a package.

**Prequalification**
- `VendorPrequalScorecard`: license/OSHA/EMR/bonding/schedule-variance evidence, risk triggers, numeric score, citations, verdict.
- `PrequalificationReport`: scorecards for a package.

**Governance and pipeline**
- `HcailGateDecision`: human-in-the-loop gate outcome (RECOMMEND_AWARD, HOLD_FOR_CLARIFICATION, ESCALATE_MANUAL_CHECK) with rationale and triggering verdicts.
- `AuditValidationReport`: cross-report consistency checks and any inconsistencies found.
- `ProcurementPipelineResult`: aggregate of all four reports, validation, gate decision, provenance, and telemetry.
- `ArcherBenchmarkMetrics`: union accuracy, hallucination rate, average latency and cost (bounded 0..1 for the rates).

**Non-contract models defined elsewhere** (public, but not part of the frozen `contracts.py` file): `ModelTierSelection` (`config.py`), `PrecedenceResolution`, `CwicrRate`, `RawVendorCell`, `RevisionAdjustment`, `LandedCostBreakdown`, `RiskDistribution`, `VendorEvidenceInput` (solver modules).

## 4. Public solver and ingestion interfaces

### `config.py`
- `AegisSettings`: env-driven settings (mode, strict flag, Ollama/Gemini hosts and models); API key redacted in repr/str.
- `AirGapViolationError(destination, reason=...)`: raised on blocked outbound connection or cloud routing under strict mode.
- `is_allowed_destination(host)`: true for loopback destinations.
- `enforce_airgap_guard(settings)`: context manager patching `socket.connect` and httpx transports to block non-localhost traffic when strict; restores originals on exit.
- `ModelTierSelection`: backend (`ollama`/`gemini`/`deterministic`), model name, keep-alive.
- `ModelRouter(settings)`: `route(context)` picks backend/model (cloud never selected under strict); `load(selection)` tracks the single loaded Ollama model (bookkeeping only).

### `ingestion/ifc_bridge.py`
- `load_ifc(path)`: open an IFC file with ifcopenshell.
- `extract_snapshot(ifc_file, element, revision_id)`: build a `BimElementSnapshot` for one element.
- `extract_all_snapshots(ifc_file, revision_id)`: snapshot every `IfcProduct` with a GlobalId.
- `diff_revisions(file_a_path, file_b_path, revision_from, revision_to)`: deterministic per-GUID diff returning `list[BimDiffDelta]`; ifcdiff is attempted best-effort and never affects results.

### `ingestion/docling_parser.py`
- `parse_pdf(path, *, airgap_strict=True)`: returns `list[ProvenanceCitation]`; uses Docling when allowed and cached, otherwise (or on any Docling failure) pdfplumber.
- `DoclingUnavailableError`: raised internally when Docling cannot be used.

### `solvers/precedence_graph.py`
- `PrecedenceResolution`: winning requirement plus superseded list for a parameter.
- `resolve_precedence(candidates)`: pick the governing requirement by authority rank, then latest timestamp, then smallest `requirement_id`; raises on empty input or mixed parameters.

### `solvers/compliance_z3.py`
- `normalize(value, unit)`: convert to a canonical unit; returns `(value, canonical_unit)`.
- `UnsupportedUnitError`, `IncompatibleDimensionError`: raised for unknown units or mismatched dimensions.
- `is_requirement_applicable(requirement, claim)`: whether a claim addresses the requirement.
- `evaluate_clause(requirement, claim)`: Z3-backed evaluation returning a `ClauseAuditResult`.

### `solvers/bid_accounting.py`
- `CwicrRate`, `CwicrRepository` (Protocol with `lookup`), `SqliteCwicrRepository(db_path)` with `create_schema`, `insert_rate`, `lookup`: CWICR rate access.
- `convert_quantity(value, from_unit, to_unit)`: unit conversion; raises `IncompatibleUnitError` on mismatch.
- `RawVendorCell`, `classify_price_status(cell)`: map raw vendor cell text to a price status.
- `RevisionAdjustment`, `reconcile_revision_quantity(line_id, quoted_quantity, revised_quantity, unit_price)`: price only the additional quantity.
- `LandedCostBreakdown`, `compute_true_landed_cost(base_quoted_total_usd, plug_adjustments, revision_adjustments)`: sum base, plugs, and revisions.

### `solvers/schedule_mc.py`
- `SEED` (42), `TRIALS` (5000): fixed simulation constants.
- `RiskDistribution`: triangular or PERT distribution for a node (validates low <= mode <= high).
- `simulate(nodes, distributions, ld_per_day_usd)`: seeded Monte Carlo with dependency-scoped delay propagation; returns `list[LeadTimeForecast]`.

### `solvers/prequal_scorer.py`
- `VendorEvidenceInput`: raw vendor evidence where `None` means missing.
- `classify_emr(emr)`: PASS_BAND (<=1.0), FLAG_BAND (<=1.25), FAIL_BAND, or MISSING.
- `score_vendor(evidence)`: weighted score over present dimensions plus verdict; returns `VendorPrequalScorecard`.

## 5. Known deviations from design (documented, non-blocking)

These came out of the task 16.3 audit. They are intentional implementation choices, not defects, and none violates scope. Spec 2 consumers should use the actual signatures below when integrating.

1. `config.py`: `AirGapViolationError.__init__` takes `reason` as positional-or-keyword rather than keyword-only.
2. `ingestion/docling_parser.py`: `parse_pdf` takes `airgap_strict: bool` (keyword-only) instead of `settings: AegisSettings`, to avoid a hard dependency on config. Documented in the module docstring.
3. `solvers/bid_accounting.py`: `reconcile_revision_quantity` takes an extra leading `line_id` parameter not in the original design snippet, and validates `unit_price >= 0`.
4. `solvers/compliance_z3.py`: when only one of the requirement/claim units is set, normalization is skipped and raw values are compared directly. The design did not specify this case.

## 6. Environmental blockers encountered

None. `uv sync` succeeded fully. All dependencies, including `ifcopenshell`, `docling`, `z3-solver`, and `torch` (transitive), installed cleanly.

- The environment uses Python 3.12.14 (uv-managed), not the system Python 3.14.7.
- `ifcdiff` (an optional best-effort integration in the design) is not installed and is not a `pyproject.toml` dependency. This is by design: `_attempt_ifcdiff` in `ifc_bridge.py` handles `ImportError` gracefully, and the deterministic snapshot comparison remains authoritative.

## 7. Test results summary

Final verification run (`uv run pytest tests/ -q`): **225 passed, 0 failed, 0 errors, 0 skipped** in 0.77s.

| File | Tests |
|---|---|
| `tests/test_contracts.py` | 130 |
| `tests/test_airgap_guard.py` | 32 (mock-based, no real network calls) |
| `tests/test_ingestion.py` | 20 (fully offline) |
| `tests/test_solvers.py` | 43 (named regression scenarios for all 5 solvers) |

`uv run ruff check .`: All checks passed. `uv run ruff format --check .`: 22 files already formatted.

## 8. Confirmation for downstream Specs

`contracts.py` is now frozen under the design's contract-compatibility gate. Specs 2 and 3 should treat it as a stable dependency. Changes must be additive only and carry explicit justification. Fields and enum members must not be silently renamed, removed, or retyped, and the serialized structure must not change.
