"""Contract tests: enums, frozen/forbid-extra, JSON round-trip, field validation."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from aegis_procure.contracts import (
    AegisMode,
    AuditValidationReport,
    BidLevelingReport,
    BimChangeType,
    BimDiffDelta,
    BimElementSnapshot,
    BimPropertyValue,
    BomScheduleNode,
    ClauseAuditResult,
    CnpClarificationTrace,
    CnpMessage,
    ComplianceReport,
    ContextTuple,
    FrozenModel,
    HcailGateDecision,
    LeadTimeForecast,
    PlugCostAdjustment,
    PrequalificationReport,
    ProcurementPipelineResult,
    ProvenanceCitation,
    QuoteLineItem,
    ScheduleRiskReport,
    SpecRequirement,
    SubmittalClaim,
    TelemetryRecord,
    VendorLeveledBid,
    VendorPrequalScorecard,
    Verdict,
)


def make_citation(**overrides) -> ProvenanceCitation:
    data = {"source_type": "pdf_text", "doc_id": "doc-1", "quote": "rated 630 A"}
    data.update(overrides)
    return ProvenanceCitation(**data)


def make_telemetry(**overrides) -> TelemetryRecord:
    data = {
        "mode": AegisMode.AIRGAPPED,
        "airgap_enforced": True,
        "models_used": ["local-a"],
        "input_tokens": 10,
        "output_tokens": 5,
        "latency_ms": 12.5,
        "cost_usd": 0.0,
    }
    data.update(overrides)
    return TelemetryRecord(**data)


def make_context(**overrides) -> ContextTuple:
    data = {
        "instruction": "extract",
        "curated_context": {"k": 1, "nested": {"a": [1, 2]}},
        "allowed_tools": ["t1"],
        "model_tier": "fast_extract",
    }
    data.update(overrides)
    return ContextTuple(**data)


FACTORIES = [make_citation, make_telemetry, make_context]


# --- Enums -------------------------------------------------------------------


def test_verdict_members():
    assert {m.name: m.value for m in Verdict} == {
        "PASS": "PASS",
        "FAIL": "FAIL",
        "ALERT": "ALERT",
        "MANUAL_CHECK": "MANUAL_CHECK",
        "NA": "NA",
    }


def test_aegis_mode_members():
    assert {m.name: m.value for m in AegisMode} == {
        "AIRGAPPED": "airgapped",
        "CLOUD": "cloud",
        "HYBRID_PARETO": "hybrid_pareto",
    }


def test_frozen_model_config():
    cfg = FrozenModel.model_config
    assert cfg["frozen"] is True
    assert cfg["extra"] == "forbid"
    assert cfg["strict"] is True


# --- Frozen / forbid extra ---------------------------------------------------


@pytest.mark.parametrize("factory", FACTORIES)
def test_instances_are_frozen(factory):
    inst = factory()
    field = next(iter(type(inst).model_fields))
    with pytest.raises(ValidationError):
        setattr(inst, field, getattr(inst, field))


def test_frozen_rejects_new_attribute():
    with pytest.raises(ValidationError):
        make_citation().unknown = 1


@pytest.mark.parametrize("factory", FACTORIES)
def test_extra_field_rejected(factory):
    base = factory().model_dump()
    with pytest.raises(ValidationError):
        type(factory())(**base, unexpected="x")


# --- JSON round-trip ---------------------------------------------------------


@pytest.mark.parametrize(
    "inst",
    [
        make_citation(),
        make_citation(
            page_no=3,
            row_idx=0,
            section="4.1",
            bbox=(0.0, 1.5, 10.0, 20.25),
            ifc_guid="g",
            cwicr_id="c",
            oem_sku="s",
        ),
        make_telemetry(),
        make_telemetry(mode=AegisMode.HYBRID_PARETO, models_used=[]),
        make_context(),
        make_context(curated_context={}, allowed_tools=[], model_tier="deterministic"),
    ],
)
def test_json_round_trip(inst):
    restored = type(inst).model_validate_json(inst.model_dump_json())
    assert restored == inst
    assert isinstance(restored, type(inst))


def test_round_trip_preserves_bbox_tuple_and_enum():
    c = make_citation(bbox=(1.0, 2.0, 3.0, 4.0))
    assert ProvenanceCitation.model_validate_json(c.model_dump_json()).bbox == (
        1.0,
        2.0,
        3.0,
        4.0,
    )
    t = make_telemetry(mode=AegisMode.CLOUD)
    assert TelemetryRecord.model_validate_json(t.model_dump_json()).mode is AegisMode.CLOUD


# --- Non-negative fields -----------------------------------------------------


@pytest.mark.parametrize("field", ["input_tokens", "output_tokens"])
def test_telemetry_int_fields(field):
    for ok in (0, 7):
        assert getattr(make_telemetry(**{field: ok}), field) == ok
    with pytest.raises(ValidationError):
        make_telemetry(**{field: -1})


@pytest.mark.parametrize("field", ["latency_ms", "cost_usd"])
def test_telemetry_float_fields(field):
    for ok in (0, 0.0, 3.5):
        assert getattr(make_telemetry(**{field: ok}), field) == ok
    for bad in (-1, -0.001):
        with pytest.raises(ValidationError):
            make_telemetry(**{field: bad})


@pytest.mark.parametrize("field", ["page_no", "row_idx"])
def test_citation_index_fields(field):
    for ok in (None, 0, 12):
        assert getattr(make_citation(**{field: ok}), field) == ok
    with pytest.raises(ValidationError):
        make_citation(**{field: -1})


# --- bbox validator ----------------------------------------------------------


@pytest.mark.parametrize(
    "bbox",
    [(0.0, 0.0, 1.0, 1.0), (1.0, 2.0, 1.0, 2.0), (-5.0, -5.0, -1.0, -1.0), None],
)
def test_bbox_valid(bbox):
    assert make_citation(bbox=bbox).bbox == bbox


@pytest.mark.parametrize(
    "bbox",
    [
        (2.0, 0.0, 1.0, 1.0),
        (0.0, 2.0, 1.0, 1.0),
        (math.nan, 0.0, 1.0, 1.0),
        (0.0, 0.0, math.inf, 1.0),
        (0.0, 0.0, 1.0),
    ],
)
def test_bbox_invalid(bbox):
    with pytest.raises(ValidationError):
        make_citation(bbox=bbox)


# --- identifier / non-empty validators --------------------------------------


@pytest.mark.parametrize("field", ["doc_id", "quote"])
def test_non_empty_fields(field):
    assert getattr(make_citation(**{field: "x"}), field) == "x"
    for bad in ("", "   "):
        with pytest.raises(ValidationError):
            make_citation(**{field: bad})


def test_missing_required_fields_rejected():
    with pytest.raises(ValidationError):
        ProvenanceCitation(source_type="pdf_text", quote="q")
    with pytest.raises(ValidationError):
        ProvenanceCitation(source_type="pdf_text", doc_id="d")


def test_at_least_one_identifier_positive():
    c = make_citation(doc_id="d", ifc_guid=None, cwicr_id=None, oem_sku=None)
    assert c.doc_id == "d"


def test_at_least_one_identifier_negative():
    # doc_id is the only identifier here; blank doc_id is rejected either way.
    with pytest.raises(ValidationError):
        make_citation(doc_id=" ", ifc_guid="g", cwicr_id="c", oem_sku="s")


def test_invalid_source_type_rejected():
    with pytest.raises(ValidationError):
        make_citation(source_type="bogus")


# --- BIM and compliance contracts -------------------------------------------

UTC_TS = datetime(2024, 5, 1, 12, 30, tzinfo=UTC)


def make_bim_snapshot(**overrides) -> BimElementSnapshot:
    data = {
        "ifc_guid": "guid-1",
        "ifc_class": "IfcElectricDistributionBoard",
        "name": "SWBD-1",
        "storey": "L1",
        "property_sets": {
            "Pset_Electrical": [
                BimPropertyValue(name="SCCR", value="65kA"),
                BimPropertyValue(name="Rating", value=630, unit="A"),
                BimPropertyValue(name="Spare", value=None),
            ]
        },
        "quantities": {"quantity": 2.0, "length": 1.5},
        "revision_id": "revB",
    }
    data.update(overrides)
    return BimElementSnapshot(**data)


def make_bim_delta(**overrides) -> BimDiffDelta:
    data = {
        "ifc_guid": "guid-1",
        "change_types": [
            BimChangeType.PROPERTY_MODIFIED,
            BimChangeType.QUANTITY_MODIFIED,
        ],
        "property_changes": {"SCCR": ("65kA", "100kA")},
        "quantity_changes": {"quantity": (2.0, 3.0)},
        "revision_from": "revA",
        "revision_to": "revB",
    }
    data.update(overrides)
    return BimDiffDelta(**data)


def make_spec_requirement(**overrides) -> SpecRequirement:
    data = {
        "requirement_id": "R-1",
        "authority": "ADDENDUM",
        "parameter": "SCCR",
        "operator": ">=",
        "required_value": 100.0,
        "unit": "kA",
        "timestamp": UTC_TS,
        "citation": make_citation(),
    }
    data.update(overrides)
    return SpecRequirement(**data)


def make_clause_result(**overrides) -> ClauseAuditResult:
    data = {
        "requirement_id": "R-1",
        "verdict": Verdict.FAIL,
        "required_value": 100.0,
        "claimed_value": 65.0,
        "unit_normalized": True,
        "citations": [make_citation(), make_citation(doc_id="doc-2", page_no=2)],
        "rationale": "65 < 100",
    }
    data.update(overrides)
    return ClauseAuditResult(**data)


def make_report(**overrides) -> ComplianceReport:
    data = {
        "report_id": "rep-1",
        "package_id": "pkg-a",
        "results": [
            make_clause_result(),
            make_clause_result(requirement_id="R-2", verdict=Verdict.PASS, claimed_value=100.0),
        ],
        "generated_at": UTC_TS,
    }
    data.update(overrides)
    return ComplianceReport(**data)


def test_bim_change_type_members():
    assert {m.name: m.value for m in BimChangeType} == {
        "ADDED": "ADDED",
        "DELETED": "DELETED",
        "PROPERTY_MODIFIED": "PROPERTY_MODIFIED",
        "QUANTITY_MODIFIED": "QUANTITY_MODIFIED",
        "TYPE_CHANGED": "TYPE_CHANGED",
        "CONTAINER_CHANGED": "CONTAINER_CHANGED",
    }


BIM_FACTORIES = [
    make_bim_snapshot,
    make_bim_delta,
    make_spec_requirement,
    make_clause_result,
    make_report,
]


@pytest.mark.parametrize("factory", BIM_FACTORIES)
def test_bim_models_frozen(factory):
    inst = factory()
    field = next(iter(type(inst).model_fields))
    with pytest.raises(ValidationError):
        setattr(inst, field, getattr(inst, field))


@pytest.mark.parametrize("factory", BIM_FACTORIES)
def test_bim_models_extra_forbidden(factory):
    inst = factory()
    base = {k: getattr(inst, k) for k in type(inst).model_fields}
    with pytest.raises(ValidationError):
        type(inst)(**base, unexpected="x")


@pytest.mark.parametrize("factory", BIM_FACTORIES)
def test_bim_models_json_round_trip(factory):
    inst = factory()
    restored = type(inst).model_validate_json(inst.model_dump_json())
    assert restored == inst
    assert isinstance(restored, type(inst))


def test_snapshot_round_trip_preserves_nested_content():
    restored = BimElementSnapshot.model_validate_json(make_bim_snapshot().model_dump_json())
    props = restored.property_sets["Pset_Electrical"]
    assert all(isinstance(p, BimPropertyValue) for p in props)
    assert props[1] == BimPropertyValue(name="Rating", value=630, unit="A")
    assert restored.quantities == {"quantity": 2.0, "length": 1.5}


def test_delta_round_trip_preserves_tuples_and_enums():
    restored = BimDiffDelta.model_validate_json(make_bim_delta().model_dump_json())
    assert restored.property_changes["SCCR"] == ("65kA", "100kA")
    assert restored.quantity_changes["quantity"] == (2.0, 3.0)
    assert restored.change_types == [
        BimChangeType.PROPERTY_MODIFIED,
        BimChangeType.QUANTITY_MODIFIED,
    ]
    assert all(isinstance(c, BimChangeType) for c in restored.change_types)


def test_spec_requirement_round_trip_timestamp_and_citation():
    restored = SpecRequirement.model_validate_json(make_spec_requirement().model_dump_json())
    assert restored.timestamp == UTC_TS
    assert restored.timestamp.utcoffset() == timedelta(0)
    assert restored.citation == make_citation()


def test_clause_result_round_trip_verdict_and_citations():
    restored = ClauseAuditResult.model_validate_json(make_clause_result().model_dump_json())
    assert restored.verdict is Verdict.FAIL
    assert [c.doc_id for c in restored.citations] == ["doc-1", "doc-2"]


def test_report_round_trip_aggregates_results():
    restored = ComplianceReport.model_validate_json(make_report().model_dump_json())
    assert [r.verdict for r in restored.results] == [Verdict.FAIL, Verdict.PASS]
    assert restored.generated_at == UTC_TS


def test_submittal_claim_round_trip():
    claim = SubmittalClaim(requirement_id="R-1", claimed_value="65kA", citation=make_citation())
    assert SubmittalClaim.model_validate_json(claim.model_dump_json()) == claim


def test_delta_property_and_quantity_changes_are_distinguishable():
    delta = make_bim_delta()
    assert BimChangeType.PROPERTY_MODIFIED in delta.change_types
    assert BimChangeType.QUANTITY_MODIFIED in delta.change_types
    assert delta.property_changes == {"SCCR": ("65kA", "100kA")}
    assert delta.quantity_changes == {"quantity": (2.0, 3.0)}
    assert "SCCR" not in delta.quantity_changes
    assert "quantity" not in delta.property_changes
    # Survives serialization as well.
    restored = BimDiffDelta.model_validate_json(delta.model_dump_json())
    assert set(restored.property_changes) == {"SCCR"}
    assert set(restored.quantity_changes) == {"quantity"}


# --- UTC-aware datetimes -----------------------------------------------------


def test_spec_timestamp_utc_accepted_and_none_allowed():
    assert make_spec_requirement(timestamp=UTC_TS).timestamp == UTC_TS
    assert make_spec_requirement(timestamp=None).timestamp is None


def test_spec_timestamp_naive_rejected():
    with pytest.raises(ValidationError):
        make_spec_requirement(timestamp=datetime(2024, 5, 1, 12, 30))


def test_spec_timestamp_non_utc_offset_rejected():
    with pytest.raises(ValidationError):
        make_spec_requirement(timestamp=datetime(2024, 5, 1, tzinfo=timezone(timedelta(hours=2))))


def test_report_generated_at_utc_accepted():
    assert make_report(generated_at=UTC_TS).generated_at == UTC_TS


def test_report_generated_at_naive_rejected():
    with pytest.raises(ValidationError):
        make_report(generated_at=datetime(2024, 5, 1, 12, 30))


# --- Literal enforcement -----------------------------------------------------


@pytest.mark.parametrize("authority", ["RFI", "ADDENDUM", "BIM_REV_B", "BASE_SPEC"])
def test_spec_authority_valid(authority):
    assert make_spec_requirement(authority=authority).authority == authority


def test_spec_authority_invalid():
    with pytest.raises(ValidationError):
        make_spec_requirement(authority="MEMO")


@pytest.mark.parametrize("operator", [">=", "<=", "==", "range", "flag", "enum_in"])
def test_spec_operator_valid(operator):
    assert make_spec_requirement(operator=operator).operator == operator


@pytest.mark.parametrize("operator", [">", "!=", "in", ""])
def test_spec_operator_invalid(operator):
    with pytest.raises(ValidationError):
        make_spec_requirement(operator=operator)


# --- Bid leveling and CNP contracts -----------------------------------------

PRICE_STATUSES = ["PRICED", "INCLUDED_ZERO", "BLANK_MISSING", "FOOTNOTE_EXCLUDED", "AMBIGUOUS_TBD"]
MESSAGE_TYPES = ["cfp", "propose", "refine", "refuse", "accept"]
TERMINATION_REASONS = ["ACCEPTED", "ROUND_LIMIT_REACHED", "VENDOR_REFUSED"]


def make_line_item(**overrides) -> QuoteLineItem:
    data = {
        "vendor_id": "V1",
        "line_id": "L1",
        "description": "630 A breaker",
        "raw_quantity": 2.0,
        "raw_unit": "ea",
        "unit_price": 100.0,
        "extended_amount": 200.0,
        "price_status": "PRICED",
        "citation": make_citation(),
    }
    data.update(overrides)
    return QuoteLineItem(**data)


def make_plug(**overrides) -> PlugCostAdjustment:
    data = {
        "line_id": "L2",
        "reason": "BLANK_MISSING",
        "plug_amount_usd": 350.0,
        "cwicr_id": "CW-1",
        "citation": make_citation(),
    }
    data.update(overrides)
    return PlugCostAdjustment(**data)


def make_cnp_message(**overrides) -> CnpMessage:
    data = {
        "round_no": 1,
        "message_type": "cfp",
        "vendor_id": "V1",
        "line_id": "L2",
        "payload": {"question": "price?", "nested": {"a": [1, 2]}},
        "timestamp": UTC_TS,
    }
    data.update(overrides)
    return CnpMessage(**data)


def make_trace(**overrides) -> CnpClarificationTrace:
    data = {
        "line_id": "L2",
        "vendor_id": "V1",
        "messages": [
            make_cnp_message(),
            make_cnp_message(round_no=2, message_type="propose"),
        ],
        "terminated": True,
        "termination_reason": "ACCEPTED",
    }
    data.update(overrides)
    return CnpClarificationTrace(**data)


def make_vendor_bid(**overrides) -> VendorLeveledBid:
    data = {
        "vendor_id": "V1",
        "line_items": [
            make_line_item(),
            make_line_item(
                line_id="L2", price_status="BLANK_MISSING", unit_price=None, extended_amount=None
            ),
        ],
        "plug_adjustments": [make_plug()],
        "clarification_traces": [make_trace()],
        "base_quoted_total_usd": 200.0,
        "plug_cost_total_usd": 350.0,
        "revision_adjustment_total_usd": 0.0,
        "true_landed_cost_usd": 550.0,
    }
    data.update(overrides)
    return VendorLeveledBid(**data)


def make_leveling_report(**overrides) -> BidLevelingReport:
    data = {
        "report_id": "BL-1",
        "package_id": "PKG-A",
        "vendor_bids": [make_vendor_bid(), make_vendor_bid(vendor_id="V2")],
        "generated_at": UTC_TS,
    }
    data.update(overrides)
    return BidLevelingReport(**data)


@pytest.mark.parametrize("factory", [make_line_item, make_leveling_report])
def test_bid_models_frozen(factory):
    inst = factory()
    field = next(iter(type(inst).model_fields))
    with pytest.raises(ValidationError):
        setattr(inst, field, "changed")


@pytest.mark.parametrize("factory", [make_line_item, make_leveling_report])
def test_bid_models_forbid_extra(factory):
    data = factory().model_dump()
    data["unexpected"] = 1
    with pytest.raises(ValidationError):
        type(factory())(**data)


@pytest.mark.parametrize(
    "factory",
    [
        make_line_item,
        lambda: make_line_item(normalized_quantity=2.0, normalized_unit="each"),
        make_plug,
        make_cnp_message,
        make_trace,
        make_vendor_bid,
        make_leveling_report,
    ],
)
def test_bid_models_json_round_trip(factory):
    inst = factory()
    restored = type(inst).model_validate_json(inst.model_dump_json())
    assert restored == inst
    assert isinstance(restored, type(inst))


def test_line_item_round_trip_normalized_fields():
    plain = make_line_item()
    assert plain.normalized_quantity is None and plain.normalized_unit is None
    norm = make_line_item(normalized_quantity=2.0, normalized_unit="each")
    restored = QuoteLineItem.model_validate_json(norm.model_dump_json())
    assert (restored.normalized_quantity, restored.normalized_unit) == (2.0, "each")


def test_cnp_message_round_trip_preserves_timestamp_and_payload():
    restored = CnpMessage.model_validate_json(make_cnp_message().model_dump_json())
    assert restored.timestamp == UTC_TS
    assert restored.timestamp.utcoffset() == timedelta(0)
    assert restored.payload == {"question": "price?", "nested": {"a": [1, 2]}}


def test_aggregate_round_trip_preserves_nested_types():
    restored = BidLevelingReport.model_validate_json(make_leveling_report().model_dump_json())
    assert [b.vendor_id for b in restored.vendor_bids] == ["V1", "V2"]
    bid = restored.vendor_bids[0]
    assert len(bid.line_items) == 2 and len(bid.plug_adjustments) == 1
    assert all(isinstance(m, CnpMessage) for m in bid.clarification_traces[0].messages)
    assert restored.generated_at == UTC_TS


@pytest.mark.parametrize("status", PRICE_STATUSES)
def test_price_status_accepted(status):
    assert make_line_item(price_status=status).price_status == status


@pytest.mark.parametrize("status", ["priced", "UNKNOWN", "", None])
def test_price_status_invalid_rejected(status):
    with pytest.raises(ValidationError):
        make_line_item(price_status=status)


@pytest.mark.parametrize("mtype", MESSAGE_TYPES)
def test_message_type_accepted(mtype):
    assert make_cnp_message(message_type=mtype).message_type == mtype


@pytest.mark.parametrize("mtype", ["CFP", "bid", "", None])
def test_message_type_invalid_rejected(mtype):
    with pytest.raises(ValidationError):
        make_cnp_message(message_type=mtype)


def test_line_item_raw_values_preserved_after_normalization():
    original = make_line_item(raw_quantity=12.5, raw_unit="ft")
    assert original.normalized_quantity is None
    via_copy = original.model_copy(update={"normalized_quantity": 3.81, "normalized_unit": "m"})
    via_ctor = make_line_item(
        raw_quantity=12.5, raw_unit="ft", normalized_quantity=3.81, normalized_unit="m"
    )
    for norm in (via_copy, via_ctor):
        assert norm.raw_quantity == original.raw_quantity == 12.5
        assert norm.raw_unit == original.raw_unit == "ft"
        assert (norm.normalized_quantity, norm.normalized_unit) == (3.81, "m")
    # Original is untouched.
    assert original.normalized_quantity is None and original.normalized_unit is None


@pytest.mark.parametrize("round_no", [1, 2])
def test_round_no_accepted(round_no):
    assert make_cnp_message(round_no=round_no).round_no == round_no


@pytest.mark.parametrize("round_no", [0, 3, -1])
def test_round_no_out_of_range_rejected(round_no):
    with pytest.raises(ValidationError):
        make_cnp_message(round_no=round_no)


def test_cnp_timestamp_utc_accepted_naive_rejected():
    assert make_cnp_message(timestamp=UTC_TS).timestamp == UTC_TS
    with pytest.raises(ValidationError):
        make_cnp_message(timestamp=datetime(2024, 5, 1, 12, 30))


def test_leveling_report_generated_at_utc_accepted_naive_rejected():
    assert make_leveling_report(generated_at=UTC_TS).generated_at == UTC_TS
    with pytest.raises(ValidationError):
        make_leveling_report(generated_at=datetime(2024, 5, 1, 12, 30))


@pytest.mark.parametrize("reason", TERMINATION_REASONS)
def test_termination_reason_accepted(reason):
    assert make_trace(termination_reason=reason).termination_reason == reason


@pytest.mark.parametrize("reason", ["accepted", "TIMEOUT", "", None])
def test_termination_reason_invalid_rejected(reason):
    with pytest.raises(ValidationError):
        make_trace(termination_reason=reason)


# --- Contract Compatibility Gate (Requirement 2.18) --------------------------


class TestContractCompatibilityGate:
    """The pipeline envelope must hold all specialist reports with no adapter."""

    @staticmethod
    def _build():
        compliance = make_report()
        bid_leveling = make_leveling_report(
            vendor_bids=[make_vendor_bid(line_items=[make_line_item()])]
        )
        schedule = ScheduleRiskReport(
            report_id="SR-1",
            package_id="PKG-1",
            nodes=[
                BomScheduleNode(
                    node_id="N1",
                    description="Switchgear lineup",
                    is_critical_path=True,
                    supplier_lead_time_weeks_p50=20.0,
                )
            ],
            forecasts=[
                LeadTimeForecast(
                    node_id="N1",
                    p50_weeks=20.0,
                    p80_weeks=24.0,
                    p95_weeks=28.0,
                    slip_probability=0.3,
                    expected_slip_days_p80=14.0,
                    ld_exposure_usd=5000.0,
                    risk_drivers=["copper"],
                )
            ],
            generated_at=UTC_TS,
        )
        prequal = PrequalificationReport(
            report_id="PQ-1",
            package_id="PKG-1",
            scorecards=[
                VendorPrequalScorecard(
                    vendor_id="V1",
                    license_valid=True,
                    osha_evidence_present=True,
                    emr=0.9,
                    bonding_capacity_usd=1_000_000.0,
                    bid_value_usd=250_000.0,
                    numeric_score=82.5,
                    citations=[make_citation(source_type="prequal_registry")],
                    verdict=Verdict.PASS,
                )
            ],
            generated_at=UTC_TS,
        )
        validation = AuditValidationReport(
            report_id="AV-1",
            checks_performed=["citations_resolve"],
            is_valid=True,
            generated_at=UTC_TS,
        )
        gate = HcailGateDecision(
            decision="HOLD_FOR_CLARIFICATION",
            rationale="FAIL verdict on R-1",
            requires_human_approval=True,
            triggering_verdicts=[Verdict.FAIL],
            decided_at=UTC_TS,
        )
        provenance = [make_citation()]
        telemetry = [make_telemetry()]
        result = ProcurementPipelineResult(
            pipeline_id="PIPE-1",
            package_id="PKG-1",
            compliance_report=compliance,
            bid_leveling_report=bid_leveling,
            schedule_risk_report=schedule,
            prequalification_report=prequal,
            validation_report=validation,
            gate_decision=gate,
            provenance=provenance,
            telemetry=telemetry,
            completed_at=UTC_TS,
        )
        return result, (compliance, bid_leveling, schedule, prequal, validation, gate)

    def test_envelope_holds_all_reports_without_adapter(self):
        result, (compliance, bid, schedule, prequal, validation, gate) = self._build()
        assert result.compliance_report == compliance
        assert result.bid_leveling_report == bid
        assert result.schedule_risk_report == schedule
        assert result.prequalification_report == prequal
        assert result.validation_report == validation
        assert result.gate_decision == gate
        assert result.compliance_report.results
        assert result.bid_leveling_report.vendor_bids[0].line_items
        assert result.schedule_risk_report.nodes and result.schedule_risk_report.forecasts
        assert result.prequalification_report.scorecards

    def test_full_pipeline_json_round_trip(self):
        result, _ = self._build()
        restored = ProcurementPipelineResult.model_validate_json(result.model_dump_json())
        assert restored == result
