"""Tests for deterministic solvers.

Currently holds the Strict Epistemic Firewall static check (Requirement 3.17):
no module under ``solvers/`` may import an LLM SDK or client library.
"""

from __future__ import annotations

import ast
from pathlib import Path

SOLVERS_DIR = Path(__file__).resolve().parents[1] / "src" / "aegis_procure" / "solvers"

# Dotted module-name prefixes of LLM SDKs / clients / agent frameworks.
LLM_SDK_DENYLIST = frozenset(
    {
        "openai",
        "anthropic",
        "google.generativeai",
        "google.genai",
        "ollama",
        "langchain",
        "langchain_core",
        "langchain_community",
        "langchain_openai",
        "langchain_anthropic",
        "langgraph",
        "llama_index",
        "llama_cpp",
        "transformers",
        "mcp",
        "fastmcp",
        "litellm",
        "cohere",
        "huggingface_hub",
        "mistralai",
        "groq",
        "vllm",
        "boto3",  # Bedrock runtime client lives here
    }
)


def _imported_modules(tree: ast.AST) -> list[str]:
    """Return full dotted module names imported anywhere in the tree."""
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            # Relative imports (level > 0) stay inside the package; skipped.
            names.append(node.module)
            # `from google import genai` -> also check google.genai
            names.extend(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def _is_denied(module: str) -> str | None:
    """Return the matching denylist entry if module equals or is under it."""
    for banned in LLM_SDK_DENYLIST:
        if module == banned or module.startswith(banned + "."):
            return banned
    return None


def find_llm_imports(path: Path) -> list[str]:
    """Scan a .py file or a directory (recursively) for denylisted imports.

    Uses ast only; nothing is imported or executed. Returns human-readable
    violation strings naming the file and the offending import.
    """
    files = [path] if path.is_file() else sorted(path.rglob("*.py"))
    violations: list[str] = []
    for file in files:
        tree = ast.parse(file.read_text(encoding="utf-8"), filename=str(file))
        for module in _imported_modules(tree):
            banned = _is_denied(module)
            if banned is not None:
                violations.append(
                    f"{file}: imports '{module}' (matches denylisted LLM SDK '{banned}')"
                )
    return violations


def test_no_solver_imports_llm_sdk() -> None:
    assert SOLVERS_DIR.is_dir(), f"solvers directory not found at {SOLVERS_DIR}"
    violations = find_llm_imports(SOLVERS_DIR)
    assert not violations, "Epistemic firewall violated:\n" + "\n".join(violations)


def test_scanner_flags_synthetic_llm_import(tmp_path: Path) -> None:
    bad = tmp_path / "fake_solver.py"
    bad.write_text(
        "import numpy\nimport openai\nfrom anthropic.types import Message\n"
        "from google import genai\n",
        encoding="utf-8",
    )
    violations = find_llm_imports(bad)
    joined = "\n".join(violations)
    assert "openai" in joined
    assert "anthropic.types" in joined
    assert "google.genai" in joined
    assert "numpy" not in joined
    assert all(str(bad) in v for v in violations)

    # Directory mode and clean files.
    assert find_llm_imports(tmp_path) == violations
    good = tmp_path / "sub" / "good.py"
    good.parent.mkdir()
    good.write_text("import z3\nimport pydantic\nfrom . import sibling\n", encoding="utf-8")
    assert find_llm_imports(good) == []


# ---------------------------------------------------------------------------
# Prequal scorer: EMR boundary regression tests (Requirements 10.2, 10.3, 10.4)
# ---------------------------------------------------------------------------

import pytest  # noqa: E402

from aegis_procure.contracts import Verdict  # noqa: E402
from aegis_procure.solvers.prequal_scorer import (  # noqa: E402
    VendorEvidenceInput,
    classify_emr,
    score_vendor,
)


def _good_evidence_with_emr(emr: float) -> VendorEvidenceInput:
    return VendorEvidenceInput(
        vendor_id="V-EMR",
        license_valid=True,
        osha_evidence_present=True,
        emr=emr,
        bonding_capacity_usd=2_000_000.0,
        bid_value_usd=1_000_000.0,
        historical_schedule_variance_days=0.0,
    )


class TestPrequalScorerEmrBoundaries:
    @pytest.mark.parametrize(
        ("emr", "band"),
        [
            (0.0, "PASS_BAND"),
            (0.99, "PASS_BAND"),
            (1.0, "PASS_BAND"),
            (1.0001, "FLAG_BAND"),
            (1.2499, "FLAG_BAND"),
            (1.25, "FLAG_BAND"),
            (1.2501, "FAIL_BAND"),
            (None, "MISSING"),
        ],
    )
    def test_classify_emr_boundaries(self, emr: float | None, band: str) -> None:
        assert classify_emr(emr) == band

    def test_emr_exactly_1_0_yields_pass(self) -> None:
        assert score_vendor(_good_evidence_with_emr(1.0)).verdict == Verdict.PASS

    def test_emr_exactly_1_25_yields_manual_check(self) -> None:
        assert score_vendor(_good_evidence_with_emr(1.25)).verdict == Verdict.MANUAL_CHECK

    def test_emr_just_above_1_25_yields_fail(self) -> None:
        assert score_vendor(_good_evidence_with_emr(1.2501)).verdict == Verdict.FAIL


# ---------------------------------------------------------------------------
# Precedence resolver: Base Spec vs RFI #104 regression (Requirement 6.7)
# ---------------------------------------------------------------------------

from datetime import UTC, datetime  # noqa: E402

from aegis_procure.contracts import ProvenanceCitation, SpecRequirement  # noqa: E402
from aegis_procure.solvers.precedence_graph import resolve_precedence  # noqa: E402


class TestPrecedenceResolver:
    @staticmethod
    def _base() -> SpecRequirement:
        return SpecRequirement(
            requirement_id="BASE-SCCR-1",
            authority="BASE_SPEC",
            parameter="SCCR",
            operator=">=",
            required_value=65.0,
            unit="kA",
            timestamp=datetime(2024, 1, 15, tzinfo=UTC),
            citation=ProvenanceCitation(
                source_type="pdf_text",
                doc_id="base-spec-001",
                page_no=12,
                quote="SCCR >= 65kA required",
            ),
        )

    @staticmethod
    def _rfi() -> SpecRequirement:
        return SpecRequirement(
            requirement_id="RFI-104",
            authority="RFI",
            parameter="SCCR",
            operator=">=",
            required_value=100.0,
            unit="kA",
            timestamp=datetime(2024, 6, 1, tzinfo=UTC),
            citation=ProvenanceCitation(
                source_type="pdf_text",
                doc_id="rfi-104",
                page_no=1,
                quote="Per RFI #104, SCCR >= 100kA required",
            ),
        )

    @pytest.mark.parametrize("rfi_first", [False, True])
    def test_rfi_104_supersedes_base_spec_sccr_retaining_citation(self, rfi_first: bool) -> None:
        base, rfi = self._base(), self._rfi()
        candidates = [rfi, base] if rfi_first else [base, rfi]

        result = resolve_precedence(candidates)

        assert result.winning_requirement.requirement_id == "RFI-104"
        assert result.winning_requirement.required_value == 100.0
        assert result.winning_requirement.citation.doc_id == "rfi-104"
        assert len(result.superseded_requirements) == 1
        superseded = result.superseded_requirements[0]
        assert superseded.requirement_id == "BASE-SCCR-1"
        assert superseded.required_value == 65.0
        assert superseded.citation.doc_id == "base-spec-001"
        assert superseded == base


# ---------------------------------------------------------------------------
# Compliance Z3: named regression scenarios (Requirements 7.6-7.12)
# ---------------------------------------------------------------------------

from aegis_procure.contracts import ClauseAuditResult, SubmittalClaim  # noqa: E402
from aegis_procure.solvers.compliance_z3 import (  # noqa: E402
    evaluate_clause,
    is_requirement_applicable,
)


def _cite(doc_id: str = "doc-1") -> ProvenanceCitation:
    return ProvenanceCitation(source_type="pdf_text", doc_id=doc_id, page_no=1, quote="q")


def _req(
    requirement_id: str,
    parameter: str,
    operator: str,
    required_value: object,
    unit: str | None,
) -> SpecRequirement:
    return SpecRequirement(
        requirement_id=requirement_id,
        authority="BASE_SPEC",
        parameter=parameter,
        operator=operator,  # type: ignore[arg-type]
        required_value=required_value,  # type: ignore[arg-type]
        unit=unit,
        timestamp=None,
        citation=_cite("spec"),
    )


def _claim(requirement_id: str, value: str | None, unit: str | None) -> SubmittalClaim:
    return SubmittalClaim(
        requirement_id=requirement_id,
        claimed_value=value,
        unit=unit,
        citation=_cite("submittal"),
    )


class TestComplianceZ3Regressions:
    def test_65ka_vs_required_100ka_fails(self) -> None:
        req = _req("REQ-SCCR", "SCCR", ">=", 100.0, "kA")
        result = evaluate_clause(req, _claim("REQ-SCCR", "65", "kA"))
        assert result.verdict == Verdict.FAIL

    def test_aluminum_vs_required_copper_fails(self) -> None:
        req = _req("REQ-MAT", "Material", "enum_in", ["Copper"], None)
        result = evaluate_clause(req, _claim("REQ-MAT", "Aluminum", None))
        assert result.verdict == Verdict.FAIL

    def test_missing_property_alerts(self) -> None:
        req = _req("REQ-X", "SCCR", ">=", 65.0, "kA")
        result = evaluate_clause(req, _claim("REQ-X", None, None))
        assert result.verdict == Verdict.ALERT

    def test_tbd_requires_manual_check(self) -> None:
        req = _req("REQ-Y", "SCCR", ">=", 65.0, "kA")
        result = evaluate_clause(req, _claim("REQ-Y", "TBD", "kA"))
        assert result.verdict == Verdict.MANUAL_CHECK

    def test_valid_satisfaction_passes(self) -> None:
        req = _req("REQ-OK", "SCCR", ">=", 65.0, "kA")
        result = evaluate_clause(req, _claim("REQ-OK", "100", "kA"))
        assert result.verdict == Verdict.PASS

    def test_not_applicable_yields_na_via_caller_convention(self) -> None:
        req = _req("REQ-Z", "SCCR", ">=", 65.0, "kA")
        other = _claim("REQ-OTHER", "100", "kA")
        assert is_requirement_applicable(req, other) is False

        # Caller convention: check applicability first, emit NA without evaluate_clause.
        if not is_requirement_applicable(req, other):
            result = ClauseAuditResult(
                requirement_id=req.requirement_id,
                verdict=Verdict.NA,
                required_value=req.required_value,
                claimed_value=other.claimed_value,
                unit_normalized=False,
                citations=[req.citation],
                rationale="Requirement not applicable to this claim",
            )
        else:
            result = evaluate_clause(req, other)
        assert result.verdict == Verdict.NA

        matching = _claim("REQ-Z", "100", "kA")
        assert is_requirement_applicable(req, matching) is True


# ---------------------------------------------------------------------------
# Schedule Monte Carlo: fixed seed and trial count (Requirement 9.1)
# ---------------------------------------------------------------------------

import numpy as np  # noqa: E402

from aegis_procure.contracts import BomScheduleNode  # noqa: E402
from aegis_procure.solvers import schedule_mc  # noqa: E402
from aegis_procure.solvers.schedule_mc import (  # noqa: E402
    SEED,
    TRIALS,
    RiskDistribution,
    simulate,
)


class _SpyRng:
    """Proxy around a real Generator that records calls and sample sizes."""

    def __init__(self, rng: np.random.Generator, log: dict) -> None:
        self._rng = rng
        self._log = log

    def triangular(self, left, mode, right, size=None):
        self._log["sizes"].append(size)
        out = self._rng.triangular(left, mode, right, size=size)
        self._log["first_draw"] = self._log.get("first_draw", out)
        return out

    def __getattr__(self, name: str):
        return getattr(self._rng, name)


def _mc_inputs() -> tuple[list[BomScheduleNode], list[RiskDistribution]]:
    nodes = [
        BomScheduleNode(
            node_id="N1",
            description="Switchgear",
            depends_on=[],
            is_critical_path=True,
            supplier_lead_time_weeks_p50=20.0,
        )
    ]
    dists = [
        RiskDistribution(
            node_id="N1",
            kind="triangular",
            low_weeks=16.0,
            mode_weeks=20.0,
            high_weeks=32.0,
            risk_driver="Transformer shortage",
        )
    ]
    return nodes, dists


class TestScheduleMcDeterminism:
    def test_module_constants(self) -> None:
        assert SEED == 42
        assert TRIALS == 5000

    def test_exactly_5000_trials_and_seed_42_used(self, monkeypatch: pytest.MonkeyPatch) -> None:
        log: dict = {"seeds": [], "sizes": []}
        real_default_rng = np.random.default_rng

        def spy_default_rng(seed=None):
            log["seeds"].append(seed)
            return _SpyRng(real_default_rng(seed), log)

        monkeypatch.setattr(schedule_mc.np.random, "default_rng", spy_default_rng)
        nodes, dists = _mc_inputs()
        simulate(nodes, dists, ld_per_day_usd=500.0)

        assert log["seeds"] == [42]
        assert log["sizes"] == [5000]

        # First draw matches an independently seeded generator.
        expected = np.random.default_rng(42).triangular(16.0, 20.0, 32.0, size=5000)
        assert len(log["first_draw"]) == 5000
        np.testing.assert_array_equal(log["first_draw"], expected)

    def test_repeated_runs_are_identical(self) -> None:
        nodes, dists = _mc_inputs()
        first = simulate(nodes, dists, ld_per_day_usd=500.0)
        second = simulate(nodes, dists, ld_per_day_usd=500.0)

        assert len(first) == len(second) == 1
        a, b = first[0], second[0]
        assert a.p50_weeks == b.p50_weeks
        assert a.p80_weeks == b.p80_weeks
        assert a.p95_weeks == b.p95_weeks
        assert a.slip_probability == b.slip_probability
        assert a.expected_slip_days_p80 == b.expected_slip_days_p80
        assert a.ld_exposure_usd == b.ld_exposure_usd
        assert a.risk_drivers == b.risk_drivers
        assert first == second


class TestSqliteCwicrRepositoryLookups:
    """Temp-SQLite fixture-backed lookups preserve exact cwicr_id (Req 8.9, 8.10)."""

    @staticmethod
    def _repo(tmp_path: Path):
        from aegis_procure.solvers.bid_accounting import SqliteCwicrRepository

        return SqliteCwicrRepository(tmp_path / "cwicr.db")

    @staticmethod
    def _rate(cwicr_id: str, desc: str, unit: str, cost: float):
        from aegis_procure.solvers.bid_accounting import CwicrRate

        return CwicrRate(cwicr_id=cwicr_id, description=desc, unit=unit, unit_cost_usd=cost)

    def test_insert_and_lookup_exact(self, tmp_path: Path) -> None:
        repo = self._repo(tmp_path)
        rate = self._rate("CWICR-001", "Copper busway, 400A", "ft", 45.50)
        repo.insert_rate(rate)
        found = repo.lookup("CWICR-001")
        assert found is not None
        assert found.cwicr_id == "CWICR-001"
        assert found == rate

    def test_lookup_on_empty_database_returns_none(self, tmp_path: Path) -> None:
        assert self._repo(tmp_path).lookup("ANYTHING") is None

    def test_lookup_nonexistent_id_returns_none(self, tmp_path: Path) -> None:
        repo = self._repo(tmp_path)
        repo.insert_rate(self._rate("CWICR-001", "A", "ft", 1.0))
        repo.insert_rate(self._rate("CWICR-002", "B", "m", 2.0))
        assert repo.lookup("DOES-NOT-EXIST") is None
        assert repo.lookup("cwicr-001") is None  # case-sensitive, no normalization

    def test_multiple_ids_preserved_independently(self, tmp_path: Path) -> None:
        repo = self._repo(tmp_path)
        rates = [
            self._rate("CWICR-001", "Busway", "ft", 45.5),
            self._rate("CWICR-002", "Chiller", "Tons", 1200.25),
            self._rate("CWICR-003", "Breaker", "ea", 8800.0),
        ]
        for r in rates:
            repo.insert_rate(r)
        for r in rates:
            found = repo.lookup(r.cwicr_id)
            assert found is not None
            assert found.cwicr_id == r.cwicr_id
            assert found.description == r.description
            assert found.unit == r.unit
            assert found.unit_cost_usd == r.unit_cost_usd

    def test_new_instance_sees_persisted_data(self, tmp_path: Path) -> None:
        rate = self._rate("CWICR-001", "Copper busway, 400A", "ft", 45.50)
        self._repo(tmp_path).insert_rate(rate)
        second = self._repo(tmp_path)
        assert second is not None
        assert second.lookup("CWICR-001") == rate

    def test_reinsert_same_id_replaces_row(self, tmp_path: Path) -> None:
        # insert_rate uses INSERT OR REPLACE: the later value wins, no error.
        repo = self._repo(tmp_path)
        repo.insert_rate(self._rate("CWICR-001", "Busway", "ft", 45.50))
        repo.insert_rate(self._rate("CWICR-001", "Busway", "ft", 52.75))
        found = repo.lookup("CWICR-001")
        assert found is not None
        assert found.cwicr_id == "CWICR-001"
        assert found.unit_cost_usd == 52.75


# ---------------------------------------------------------------------------
# Task 13.4: named pricing-table regression (Req 8.3-8.8)
# ---------------------------------------------------------------------------

from aegis_procure.solvers.bid_accounting import (  # noqa: E402
    RawVendorCell,
    classify_price_status,
)


def _price_status_to_verdict(status: str) -> Verdict | None:
    """Test-local encoding of the design's documented report-layer convention.

    bid_accounting.py has no verdict mapping (QuoteLineItem carries no verdict).
    The convention that AMBIGUOUS_TBD -> MANUAL_CHECK is for the report-assembly
    layer (Spec 2) to follow; this helper documents and pins it here.
    """
    if status == "AMBIGUOUS_TBD":
        return Verdict.MANUAL_CHECK
    return None  # other statuses do not force a verdict by themselves


class TestBidAccountingPricingTable:
    """One cell per price_status: $0.00 included, blank, footnote, TBD, numeric."""

    def test_explicit_zero_included(self) -> None:
        cell = RawVendorCell(value_text="$0.00", explicit_zero_included=True)
        assert classify_price_status(cell) == "INCLUDED_ZERO"

    @pytest.mark.parametrize("text", [None, "   "])
    def test_blank_cell_is_missing(self, text: str | None) -> None:
        assert classify_price_status(RawVendorCell(value_text=text)) == "BLANK_MISSING"

    def test_footnote_excluded_beats_numeric_value(self) -> None:
        cell = RawVendorCell(value_text="100", footnote_text="Excluded per Addendum 2")
        assert classify_price_status(cell) == "FOOTNOTE_EXCLUDED"

    @pytest.mark.parametrize("text", ["TBD", "per site walk", "Per Site Walk"])
    def test_tbd_phrases_are_ambiguous(self, text: str) -> None:
        assert classify_price_status(RawVendorCell(value_text=text)) == "AMBIGUOUS_TBD"

    def test_explicit_numeric_price(self) -> None:
        cell = RawVendorCell(value_text="$125,000.00")
        assert classify_price_status(cell) == "PRICED"

    def test_ambiguous_tbd_maps_to_manual_check_at_report_layer(self) -> None:
        status = classify_price_status(RawVendorCell(value_text="TBD"))
        assert _price_status_to_verdict(status) == Verdict.MANUAL_CHECK
        priced = classify_price_status(RawVendorCell(value_text="$125,000.00"))
        assert _price_status_to_verdict(priced) is None


# ---------------------------------------------------------------------------
# Task 13.5: Bid accounting revision reconciliation (Req 8.11, 8.12)
# ---------------------------------------------------------------------------

from aegis_procure.contracts import PlugCostAdjustment  # noqa: E402
from aegis_procure.solvers.bid_accounting import (  # noqa: E402
    RevisionAdjustment,
    compute_true_landed_cost,
    reconcile_revision_quantity,
)


class TestBidAccountingRevisionReconciliation:
    """Named regression: quoted 2, revised 3, $10,000/unit -> +$10,000, no double count."""

    @staticmethod
    def _revision() -> RevisionAdjustment:
        return reconcile_revision_quantity(
            line_id="LINE-SWGR-1", quoted_quantity=2, revised_quantity=3, unit_price=10000.0
        )

    def test_named_scenario_prices_only_the_delta(self) -> None:
        result = self._revision()
        assert result.quoted_quantity == 2.0
        assert result.revised_quantity == 3.0
        assert result.additional_quantity == 1.0
        # Not 30000.0 (full revised quantity re-priced): that would double count.
        assert result.additional_cost_usd == 10000.0

    def test_landed_cost_is_additive_over_original_quote(self) -> None:
        result = compute_true_landed_cost(
            base_quoted_total_usd=20000.0,
            plug_adjustments=[],
            revision_adjustments=[self._revision()],
        )
        # 30000.0 happens to equal 3 * 10000 in this single-line case, but the path
        # under test is additive (original quote + delta), not a naive replacement.
        # The next test proves it by adding an unrelated plug adjustment.
        assert result.true_landed_cost_usd == 30000.0
        assert result.revision_adjustment_total_usd == 10000.0
        assert result.plug_cost_total_usd == 0.0

    def test_plug_and_revision_combine_without_double_counting(self) -> None:
        plug = PlugCostAdjustment(
            line_id="LINE-OTHER",
            reason="BLANK_MISSING",
            plug_amount_usd=500.0,
            citation=_cite("quote-1"),
        )
        result = compute_true_landed_cost(
            base_quoted_total_usd=20000.0,
            plug_adjustments=[plug],
            revision_adjustments=[self._revision()],
        )
        assert result.true_landed_cost_usd == 30500.0

    def test_quantity_decrease_never_yields_negative_cost(self) -> None:
        result = reconcile_revision_quantity(
            line_id="LINE-X", quoted_quantity=5, revised_quantity=3, unit_price=1000.0
        )
        assert result.additional_quantity == 0.0
        assert result.additional_cost_usd == 0.0
