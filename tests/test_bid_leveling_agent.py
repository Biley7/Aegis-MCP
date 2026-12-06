"""Tests for the Bid Leveling and CNP Agent (task 12.4; Requirements 10.6-10.11).

Runs the agent on the committed ``data/`` packages with the deterministic_test
backend, strict air-gap settings and an injected fixed UTC clock.
"""

from __future__ import annotations

import ast
import asyncio
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import aegis_procure.specialists.bid_leveling_agent as bla
from aegis_procure.config import AegisSettings, ModelRouter
from aegis_procure.contracts import CnpMessage, Verdict
from aegis_procure.specialists.bid_leveling_agent import (
    BID_LEVELING_TOOL_NAME,
    CNP_MAX_ROUNDS,
    BidLevelingAgentInput,
    BidLevelingAgentResult,
    CnpResponderContext,
    SimulatedNoPricingResponder,
    VendorBidEvidence,
    VendorResponder,
    VendorResponse,
    build_bid_leveling_report,
    build_quote_context,
    cnp_message_id,
    quote_lines_fixture,
    quote_rows,
    resolve_manifest,
    run_bid_leveling,
    validate_vendor_response,
)
from aegis_procure.specialists.llm_adapter import InferenceBackend, call_structured
from aegis_procure.specialists.package_evidence import PackageManifest, parse_footnotes

DATA = Path(__file__).resolve().parents[1] / "data"
PACKAGE_IDS = ("package_a_switchgear", "package_b_chiller_ood")
AGENT_FILE = Path(bla.__file__)

NOW = datetime(2025, 3, 1, 9, 30, tzinfo=UTC)
APEX, VOLTCORE, NEXUS = "VEND-APEX-001", "VEND-VOLTCORE-002", "VEND-NEXUS-004"
MESSAGE_ID_RE = re.compile(r"^VEND-NEXUS-004::A-02::r([12])::(\d+)::(cfp|propose|refine)$")


def _settings() -> AegisSettings:
    return AegisSettings(_env_file=None, aegis_mode="airgapped", aegis_airgap_strict=True)


def _clock() -> datetime:
    return NOW


def _gold(package_id: str) -> dict[str, Any]:
    return json.loads((DATA / package_id / "y_gold.json").read_text(encoding="utf-8"))


def _input(
    package_id: str, manifest: PackageManifest, responder: VendorResponder | None = None
) -> BidLevelingAgentInput:
    settings = _settings()
    return BidLevelingAgentInput(
        package_id=package_id,
        settings=settings,
        router=ModelRouter(settings),
        manifest=manifest,
        backend=InferenceBackend.DETERMINISTIC_TEST,
        responder=responder,
    )


@dataclass(frozen=True)
class _Run:
    manifest: PackageManifest
    result: BidLevelingAgentResult


def _run_package(package_id: str) -> _Run:
    settings = _settings()
    manifest = resolve_manifest(
        BidLevelingAgentInput(
            package_id=package_id,
            settings=settings,
            router=ModelRouter(settings),
            package_dir=DATA / package_id,
        )
    )
    result = asyncio.run(run_bid_leveling(_input(package_id, manifest), now=_clock))
    return _Run(manifest, result)


@pytest.fixture(scope="module")
def run_a() -> _Run:
    return _run_package("package_a_switchgear")


@pytest.fixture(scope="module")
def run_b() -> _Run:
    return _run_package("package_b_chiller_ood")


@pytest.fixture(scope="module")
def runs(run_a: _Run, run_b: _Run) -> dict[str, _Run]:
    return {"package_a_switchgear": run_a, "package_b_chiller_ood": run_b}


def _evidence(result: BidLevelingAgentResult, vendor_id: str) -> VendorBidEvidence:
    matches = [ev for ev in result.vendor_evidence if ev.vendor_id == vendor_id]
    assert len(matches) == 1
    return matches[0]


def _report_line(result: BidLevelingAgentResult, vendor_id: str, line_id: str):
    (bid,) = [b for b in result.report.vendor_bids if b.vendor_id == vendor_id]
    (li,) = [li for li in bid.line_items if li.line_id == line_id]
    return li


# ---------------------------------------------------------------------------
# VoltCore: INCLUDED_ZERO / BLANK_MISSING / footnote exclusions, revision, landed cost
# ---------------------------------------------------------------------------


def test_voltcore_price_status_classifications_and_plugs(run_a: _Run) -> None:
    ev = _evidence(run_a.result, VOLTCORE)
    quote = run_a.manifest.quote_for_vendor(VOLTCORE)
    assert quote is not None
    note_7 = parse_footnotes(run_a.manifest.citations(quote.doc_id))[7]

    a03 = ev.line("A-03")
    assert a03 is not None and a03.line_item is not None
    assert a03.line_item.price_status == "INCLUDED_ZERO"
    assert a03.line_item.unit_price == 0.0 and a03.plug is None

    a04 = ev.line("A-04")
    assert a04 is not None and a04.line_item is not None and a04.plug is not None
    assert a04.line_item.price_status == "BLANK_MISSING"
    assert a04.line_item.unit_price is None
    assert (a04.plug.plug_amount_usd, a04.plug.cwicr_id) == (9600.0, "AEGIS-CWICR-DIV26-003")

    expected_plugs = {
        "A-05": (18500.0, "AEGIS-CWICR-DIV26-001"),
        "A-06": (24000.0, "AEGIS-CWICR-DIV26-002"),
        "A-07": (15000.0, "AEGIS-CWICR-DIV26-004"),
    }
    for line_id, (amount, cwicr_id) in expected_plugs.items():
        ln = ev.line(line_id)
        assert ln is not None and ln.line_item is not None and ln.plug is not None
        assert ln.line_item.price_status == "FOOTNOTE_EXCLUDED"
        assert ln.line_item.footnote_text == note_7.text
        assert ln.raw_cell is not None and "Note 7" in (ln.raw_cell.value_text or "")
        assert ln.line_item.unit_price is None
        assert (ln.plug.plug_amount_usd, ln.plug.cwicr_id, ln.plug.reason) == (
            amount,
            cwicr_id,
            "FOOTNOTE_EXCLUDED",
        )

    for plug in ev.plug_adjustments:
        assert plug.citation.source_type == "cwicr_db"
        assert plug.citation.cwicr_id == plug.cwicr_id
        assert plug.citation.doc_id == "cwicr_rates"
    assert ev.unresolved_line_ids == ()


def test_voltcore_revision_and_true_landed_cost(run_a: _Run) -> None:
    ev = _evidence(run_a.result, VOLTCORE)
    assert ev.base_quoted_total_usd == 1_140_000.0
    cit = ev.base_total_citation
    assert cit is not None and cit.source_type == "pdf_text"
    assert cit.doc_id == "VoltCore_Industrial"
    assert cit.quote.startswith("Quote Total:") and "1,140,000" in cit.quote

    lc = run_a.result.landed_cost(VOLTCORE)
    assert lc is not None and lc.breakdown is not None
    by_line = {e.line_id: e for e in lc.revision_evidence}
    a01 = by_line["A-01"].adjustment
    assert (a01.quoted_quantity, a01.revised_quantity, a01.unit_price) == (2.0, 3.0, 455_000.0)
    assert a01.additional_cost_usd == 455_000.0
    basis = by_line["A-01"].quantity_basis
    assert basis.revision_doc_id == run_a.result.bid_form.latest_revision_id
    assert len(basis.element_guids) == 3

    bd = lc.breakdown
    assert bd.true_landed_cost_usd == 1_662_100.0
    assert bd.true_landed_cost_usd == (
        bd.base_quoted_total_usd + bd.plug_cost_total_usd + bd.revision_adjustment_total_usd
    )
    assert (bd.plug_cost_total_usd, bd.revision_adjustment_total_usd) == (67_100.0, 455_000.0)
    assert lc.landed_cost_complete and lc.unresolved_line_ids == ()
    (bid,) = [b for b in run_a.result.report.vendor_bids if b.vendor_id == VOLTCORE]
    assert bid.true_landed_cost_usd == 1_662_100.0
    assert run_a.result.cnp_traces(VOLTCORE) == ()


# ---------------------------------------------------------------------------
# Nexus: TBD -> MANUAL_CHECK via the bounded simulated CNP loop
# ---------------------------------------------------------------------------


def test_nexus_tbd_stays_unresolved_manual_check(run_a: _Run) -> None:
    ev = _evidence(run_a.result, NEXUS)
    a02 = ev.line("A-02")
    assert a02 is not None and a02.line_item is not None
    assert a02.line_item.price_status == "AMBIGUOUS_TBD"
    assert a02.plug is None and not a02.resolved
    assert a02.line_item.unit_price is None
    assert _report_line(run_a.result, NEXUS, "A-02").unit_price is None

    lc = run_a.result.landed_cost(NEXUS)
    assert lc is not None
    assert not lc.landed_cost_complete
    assert lc.unresolved_line_ids == ("A-02",)

    (outcome,) = [o for o in run_a.result.cnp_outcomes if o.vendor_id == NEXUS]
    assert outcome.verdict is Verdict.MANUAL_CHECK
    assert outcome.clarified_price is None
    assert run_a.result.clarified_prices == ()


def test_nexus_cnp_trace_sequence_ids_and_timestamps(run_a: _Run) -> None:
    traces = run_a.result.cnp_traces(NEXUS)
    assert len(traces) == 1
    assert [o.line_id for o in run_a.result.cnp_outcomes] == ["A-02"]
    trace = traces[0]
    assert (trace.vendor_id, trace.line_id) == (NEXUS, "A-02")
    assert trace.terminated and trace.termination_reason == "ROUND_LIMIT_REACHED"
    assert [(m.message_type, m.round_no) for m in trace.messages] == [
        ("cfp", 1),
        ("propose", 1),
        ("cfp", 2),
        ("refine", 2),
    ]

    ids = [m.payload["message_id"] for m in trace.messages]
    assert len(set(ids)) == len(ids)
    for seq, (msg, mid) in enumerate(zip(trace.messages, ids, strict=True), start=1):
        m = MESSAGE_ID_RE.match(mid)
        assert m is not None, mid
        assert (int(m.group(1)), int(m.group(2)), m.group(3)) == (
            msg.round_no,
            seq,
            msg.message_type,
        )
        assert mid == cnp_message_id(NEXUS, "A-02", msg.round_no, seq, msg.message_type)
        assert msg.timestamp == NOW
        assert msg.timestamp.utcoffset() == timedelta(0)
    assert trace.messages[1].payload["in_reply_to"] == ids[0]
    assert trace.messages[3].payload["in_reply_to"] == ids[2]
    assert run_a.result.report.generated_at == NOW

    (bid,) = [b for b in run_a.result.report.vendor_bids if b.vendor_id == NEXUS]
    assert bid.clarification_traces == [trace]


def test_nexus_simulated_payloads_are_labeled_and_priceless(run_a: _Run) -> None:
    (trace,) = run_a.result.cnp_traces(NEXUS)
    responses = [m for m in trace.messages if m.message_type in ("propose", "refine")]
    assert len(responses) == 2
    for msg in responses:
        p = msg.payload
        assert p["simulated"] is True
        assert p["source"] == bla.SIMULATED_RESPONDER_SOURCE
        assert p["actual_vendor_response"] is False
        assert p.get("price_text") is None
        assert "extended_text" not in p and "unit_price_usd" not in p
        assert "$" not in json.dumps(p)


# ---------------------------------------------------------------------------
# CNP bounds and behaviour with injected responders (Req 10.7-10.11)
# ---------------------------------------------------------------------------


@dataclass
class _ScriptedResponder:
    """Answers each round with a scripted response and records what it saw."""

    by_round: Mapping[int, VendorResponse]
    seen: list[tuple[CnpMessage, CnpResponderContext]] = field(default_factory=list)

    async def respond(self, cfp: CnpMessage, context: CnpResponderContext) -> VendorResponse:
        self.seen.append((cfp, context))
        return self.by_round[cfp.round_no]


def _actual(message_type: str, price: str | None, extended: str | None) -> VendorResponse:
    payload = {"price_text": price, "extended_text": extended, "source": "test_vendor_channel"}
    return VendorResponse(message_type, payload, is_actual_vendor_response=True)  # type: ignore[arg-type]


async def _run_nexus_with(run_a: _Run, responder: VendorResponder) -> BidLevelingAgentResult:
    return await run_bid_leveling(
        _input("package_a_switchgear", run_a.manifest, responder), now=_clock
    )


async def test_valid_round_two_price_is_accepted_but_never_merged(run_a: _Run) -> None:
    responder = _ScriptedResponder(
        {1: _actual("propose", "TBD", None), 2: _actual("refine", "$27,500.00", "$27,500.00")}
    )
    result = await _run_nexus_with(run_a, responder)

    (trace,) = result.cnp_traces(NEXUS)
    assert trace.termination_reason == "ACCEPTED"
    assert [(m.message_type, m.round_no) for m in trace.messages] == [
        ("cfp", 1),
        ("propose", 1),
        ("cfp", 2),
        ("refine", 2),
        ("accept", 2),
    ]
    assert "governing_scope" not in trace.messages[0].payload
    assert "governing_scope" in trace.messages[2].payload
    accept = trace.messages[-1]
    assert accept.payload["in_reply_to"] == trace.messages[3].payload["message_id"]

    (price,) = result.clarified_prices
    assert (price.vendor_id, price.line_id, price.round_no) == (NEXUS, "A-02", 2)
    assert (price.unit_price_usd, price.extended_amount_usd) == (27_500.0, 27_500.0)
    assert price.requires_human_signoff is True
    assert price.merged_into_landed_cost is False
    assert price.accept_message_id == accept.payload["message_id"]

    lc = result.landed_cost(NEXUS)
    baseline = run_a.result.landed_cost(NEXUS)
    assert lc is not None and lc.breakdown is not None
    assert baseline is not None and baseline.breakdown is not None
    assert lc.breakdown.true_landed_cost_usd == baseline.breakdown.true_landed_cost_usd
    assert not lc.landed_cost_complete and lc.unresolved_line_ids == ("A-02",)
    assert _report_line(result, NEXUS, "A-02").unit_price is None
    (outcome,) = result.cnp_outcomes
    assert outcome.verdict is Verdict.MANUAL_CHECK


async def test_refusing_responder_ends_vendor_refused(run_a: _Run) -> None:
    responder = _ScriptedResponder({1: VendorResponse("refuse", {}, True)})
    result = await _run_nexus_with(run_a, responder)
    (trace,) = result.cnp_traces(NEXUS)
    assert trace.termination_reason == "VENDOR_REFUSED"
    assert [m.message_type for m in trace.messages] == ["cfp", "refuse"]
    assert len(responder.seen) == 1
    assert result.clarified_prices == ()


async def test_simulated_flag_with_a_price_is_rejected(run_a: _Run) -> None:
    sneaky = VendorResponse(
        "propose",
        {"simulated": True, "price_text": "$27,500.00", "extended_text": "$27,500.00"},
        is_actual_vendor_response=True,
    )
    sneaky_r2 = VendorResponse("refine", sneaky.payload, is_actual_vendor_response=True)
    result = await _run_nexus_with(run_a, _ScriptedResponder({1: sneaky, 2: sneaky_r2}))
    (trace,) = result.cnp_traces(NEXUS)
    assert trace.termination_reason == "ROUND_LIMIT_REACHED"
    assert result.clarified_prices == ()

    item = result.bid_form.item("A-02")
    assert item is not None
    check = validate_vendor_response(item, sneaky, "propose")
    assert not check.accepted and check.unit_price_usd is None
    assert any("simulated" in p for p in check.problems)


async def test_always_invalid_responder_never_exceeds_two_rounds(run_a: _Run) -> None:
    garbage = VendorResponse("propose", {"price_text": "call us"}, is_actual_vendor_response=True)
    responder = _ScriptedResponder({1: garbage, 2: garbage})
    result = await _run_nexus_with(run_a, responder)
    (trace,) = result.cnp_traces(NEXUS)
    assert CNP_MAX_ROUNDS == 2
    assert max(m.round_no for m in trace.messages) == 2
    assert len(trace.messages) == 4 and len(responder.seen) == 2
    assert [ctx.round_no for _, ctx in responder.seen] == [1, 2]
    assert all(ctx.max_rounds == CNP_MAX_ROUNDS for _, ctx in responder.seen)
    assert trace.termination_reason == "ROUND_LIMIT_REACHED"
    assert result.clarified_prices == ()


async def test_actual_response_with_inconsistent_extended_is_rejected(run_a: _Run) -> None:
    responder = _ScriptedResponder(
        {
            1: _actual("propose", "$27,500.00", "$55,000.00"),
            2: _actual("refine", "$27,500.00", "$55,000.00"),
        }
    )
    result = await _run_nexus_with(run_a, responder)
    (trace,) = result.cnp_traces(NEXUS)
    assert trace.termination_reason == "ROUND_LIMIT_REACHED"
    assert result.clarified_prices == ()
    (outcome,) = result.cnp_outcomes
    assert any("does not equal" in p for p in outcome.round_problems)
    assert trace.messages[2].payload["previous_response_issues"]


# ---------------------------------------------------------------------------
# Apex: clean bid
# ---------------------------------------------------------------------------


def test_apex_all_priced_complete(run_a: _Run) -> None:
    ev = _evidence(run_a.result, APEX)
    assert all(ln.line_item is not None for ln in ev.lines)
    assert {ln.line_item.price_status for ln in ev.lines if ln.line_item} == {"PRICED"}
    assert ev.plug_adjustments == ()
    assert run_a.result.cnp_traces(APEX) == ()
    lc = run_a.result.landed_cost(APEX)
    assert lc is not None and lc.breakdown is not None
    assert lc.landed_cost_complete and lc.unresolved_line_ids == ()
    assert lc.breakdown.true_landed_cost_usd == 1_380_000.0


# ---------------------------------------------------------------------------
# y_gold parity for both packages (generic: no per-package branching)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("package_id", PACKAGE_IDS)
def test_matches_y_gold(package_id: str, runs: dict[str, _Run]) -> None:
    gold = _gold(package_id)
    result = runs[package_id].result
    form = result.bid_form

    got_lines = {}
    for ev in result.vendor_evidence:
        for ln in ev.lines:
            assert ln.line_item is not None
            item = form.item(ln.line_id)
            assert item is not None
            got_lines[(ev.vendor_id, ln.line_id)] = {
                "cwicr_ref": item.cwicr_id,
                "expected_price_status": ln.line_item.price_status,
                "quoted_quantity": ln.quoted_quantity,
                "required_quantity": ln.required_quantity,
            }
    want_lines = {
        (g["vendor_id"], g["line_id"]): {
            k: v for k, v in g.items() if k not in ("vendor_id", "line_id")
        }
        for g in gold["bid_lines"]
    }
    assert got_lines == want_lines

    got_plugs = {
        (ev.vendor_id, p.line_id): (p.cwicr_id, p.reason, p.plug_amount_usd)
        for ev in result.vendor_evidence
        for p in ev.plug_adjustments
    }
    want_plugs = {
        (g["vendor_id"], g["line_id"]): (g["cwicr_id"], g["reason"], g["plug_amount_usd"])
        for g in gold["cwicr_adjustments"]
    }
    assert got_plugs == want_plugs

    fields = (
        "quoted_quantity",
        "revised_quantity",
        "additional_quantity",
        "unit_price",
        "additional_cost_usd",
    )
    got_rev = {
        (lc.vendor_id, a.line_id): tuple(getattr(a, f) for f in fields)
        for lc in result.landed_costs
        for a in lc.revision_adjustments
    }
    want_rev = {
        (g["vendor_id"], g["line_id"]): tuple(g[f] for f in fields)
        for g in gold["quantity_reconciliation"]
    }
    assert got_rev == want_rev

    got_landed = {}
    for lc in result.landed_costs:
        assert lc.breakdown is not None
        got_landed[lc.vendor_id] = {
            "base_quoted_total_usd": lc.breakdown.base_quoted_total_usd,
            "landed_cost_complete": lc.landed_cost_complete,
            "plug_cost_total_usd": lc.breakdown.plug_cost_total_usd,
            "revision_adjustment_total_usd": lc.breakdown.revision_adjustment_total_usd,
            "true_landed_cost_usd": lc.breakdown.true_landed_cost_usd,
            "unresolved_line_ids": list(lc.unresolved_line_ids),
        }
    want_landed = {
        g["vendor_id"]: {k: v for k, v in g.items() if k != "vendor_id"}
        for g in gold["landed_cost"]
    }
    assert got_landed == want_landed

    got_cnp = {
        (o.vendor_id, o.line_id): (o.price_status, o.termination_reason, o.verdict.value)
        for o in result.cnp_outcomes
    }
    want_cnp = {
        (g["vendor_id"], g["line_id"]): (
            g["price_status"],
            g["expected_termination_reason_deterministic_test"],
            g["expected_verdict"],
        )
        for g in gold["cnp_clarifications"]
    }
    assert got_cnp == want_cnp
    assert result.excluded_vendor_ids == ()
    assert result.report.package_id == package_id


# ---------------------------------------------------------------------------
# ContextTuple curation and evidence check
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("package_id", PACKAGE_IDS)
def test_extraction_context_is_curated_per_vendor(package_id: str, runs: dict[str, _Run]) -> None:
    run = runs[package_id]
    quotes = {q.vendor_id: q for q in run.manifest.vendor_quotes}
    extraction = [c for c in run.result.llm_calls if c.label.startswith("quote_lines:")]
    assert len(extraction) == len(quotes)
    for call in extraction:
        ctx = call.context
        vendor_id = ctx.curated_context["vendor_id"]
        quote = quotes[vendor_id]
        assert call.label == f"quote_lines:{vendor_id}"
        assert ctx.allowed_tools == []
        assert ctx.model_tier == "fast_extract"
        assert ctx.curated_context["doc_id"] == quote.doc_id
        assert [r["row_ref"] for r in ctx.curated_context["rows"]] == [
            r.row_ref for r in quote_rows(run.manifest, quote)
        ]
        notes = parse_footnotes(run.manifest.citations(quote.doc_id))
        assert ctx.curated_context["footnotes"] == [notes[n].line for n in sorted(notes)]
        dumped = json.dumps(ctx.curated_context)
        for other_id, other in quotes.items():
            if other_id != vendor_id:
                assert other_id not in dumped
                assert other.doc_id not in dumped


def test_cnp_drafting_context_uses_deep_reason(run_a: _Run) -> None:
    drafting = [c for c in run_a.result.llm_calls if c.label.startswith("cnp_cfp:")]
    assert [c.label for c in drafting] == [
        "cnp_cfp:VEND-NEXUS-004:A-02:r1",
        "cnp_cfp:VEND-NEXUS-004:A-02:r2",
    ]
    for call in drafting:
        assert call.context.model_tier == "deep_reason"
        assert call.context.allowed_tools == []
        assert call.context.curated_context["line_id"] == "A-02"
        dumped = json.dumps(call.context.curated_context)
        others = {ev.vendor_id for ev in run_a.result.vendor_evidence} - {NEXUS}
        assert not any(v in dumped for v in others)


async def test_evidence_check_rejects_altered_cell_text(run_a: _Run) -> None:
    quote = run_a.manifest.quote_for_vendor(VOLTCORE)
    assert quote is not None
    ctx = build_quote_context(run_a.manifest, quote)

    def altered_fixture(context: Any) -> dict[str, Any]:
        drafts = quote_lines_fixture(context)
        for line in drafts["lines"]:
            if line["line_id"] == "A-01":
                line["unit_price_text"] = "$450,000.00"
        return drafts

    settings = _settings()
    rows = {r.row_ref: r for r in quote_rows(run_a.manifest, quote)}
    result = await call_structured(
        settings,
        ModelRouter(settings),
        ctx,
        bla._QuoteLineDrafts,
        altered_fixture,
        evidence_check=bla._quote_evidence_check(rows),
        backend=InferenceBackend.DETERMINISTIC_TEST,
    )
    assert result.parsed is None
    assert any("differs" in e for e in result.validation_errors)

    ev = bla.build_vendor_evidence(
        run_a.manifest, quote, run_a.result.bid_form, result, None, "cwicr_rates"
    )
    assert not ev.extraction_succeeded
    assert all(ln.line_item is None and not ln.resolved for ln in ev.lines)


def test_report_builder_and_tool_name(run_a: _Run) -> None:
    report, excluded = build_bid_leveling_report(
        "package_a_switchgear", run_a.result.vendor_evidence, generated_at=NOW
    )
    assert excluded == ()
    assert report.generated_at == NOW
    assert {b.vendor_id for b in report.vendor_bids} == {
        ev.vendor_id for ev in run_a.result.vendor_evidence
    }
    assert BID_LEVELING_TOOL_NAME == "level_bids_and_clarify"


async def test_default_responder_is_labeled_simulated_fixture(run_a: _Run) -> None:
    (trace,) = run_a.result.cnp_traces(NEXUS)
    cfp = trace.messages[0]
    ctx = CnpResponderContext(NEXUS, "A-02", 1, 1, CNP_MAX_ROUNDS, "propose", (cfp,))
    response = await SimulatedNoPricingResponder().respond(cfp, ctx)
    assert response.message_type == "propose"
    assert response.is_actual_vendor_response is False
    item = run_a.result.bid_form.item("A-02")
    assert item is not None
    assert not validate_vendor_response(item, response, "propose").accepted


# ---------------------------------------------------------------------------
# Static scan: no package / vendor branching in the agent source
# ---------------------------------------------------------------------------


def _forbidden_tokens() -> set[str]:
    registry = json.loads((DATA / "vendor_prequal_registry.json").read_text(encoding="utf-8"))
    tokens = {"vend-", "switchgear", "chiller", "hyperion", "titan", *PACKAGE_IDS}
    for vendor in registry["vendors"]:
        tokens.add(vendor["vendor_id"].lower())
        tokens.add(vendor["vendor_id"].split("-")[1].lower())  # APEX, VOLTCORE, ...
    for package_id in PACKAGE_IDS:
        for path in (DATA / package_id).rglob("*"):
            if path.suffix in (".pdf", ".ifc"):
                tokens.add(path.stem.lower())
    return tokens


def test_agent_source_has_no_package_or_vendor_string_constants() -> None:
    tree = ast.parse(AGENT_FILE.read_text(encoding="utf-8"), filename=str(AGENT_FILE))
    tokens = _forbidden_tokens()
    hits = [
        (node.lineno, node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        for token in tokens
        if token in node.value.lower()
    ]
    assert hits == []
