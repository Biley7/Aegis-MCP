/**
 * Preview fixtures (Requirement 5).
 *
 * ISOLATION RULE (verify with grep):
 *   grep -rln "mockFallback" ui/src   -> must list ONLY lib/dataSource.ts (and this file)
 *   grep -rn  "dataSource\|mockFallback" ui/src/lib/api.ts   -> must print nothing
 * Nothing else may import this module. Consumers get fixtures through
 * `previewSource` in lib/dataSource.ts.
 *
 * Everything here is illustrative. Vendor ids, doc ids, numbers, and text are
 * invented and do not reproduce any real vendor decision, benchmark result,
 * hash, or citation. The preview audit trail is intentionally an empty events
 * list: consumers must show "not available in preview" and never "Chain Verified".
 */
import type {
  AuditTrailOut,
  BenchmarksResponse,
  BenchmarkProfile,
  PackageOut,
  PackageProvenanceOut,
  ProcurementPipelineResult,
  ProfileScope,
  ProvenanceCitation,
  RunDetailOut,
  RunSummaryOut,
  RunSummaryBlock,
  ClauseAuditResult,
} from "../types/contracts";

export const PREVIEW_TAG = "ILLUSTRATIVE FIXTURE";

export const PREVIEW_PACKAGE_ID = "preview-package-1";
export const PREVIEW_RUN_ID = "preview-run-0000";

const FAKE_TS = "2000-01-01T00:00:00Z";
const VENDOR_A = "PREVIEW-VENDOR-A";
const VENDOR_B = "PREVIEW-VENDOR-B";

function cite(overrides: Partial<ProvenanceCitation> = {}): ProvenanceCitation {
  return {
    source_type: "pdf_text",
    doc_id: "PREVIEW-DOC-1",
    page_no: 1,
    section: null,
    row_idx: null,
    bbox: null,
    ifc_guid: null,
    cwicr_id: null,
    oem_sku: null,
    quote: `${PREVIEW_TAG}: placeholder quote, not from a real document.`,
    ...overrides,
  };
}

/* --------------------------------------------------------------- packages */

export const PREVIEW_PACKAGES: PackageOut[] = [
  {
    package_id: PREVIEW_PACKAGE_ID,
    name: `${PREVIEW_TAG} Package`,
    csi_division: null,
    description: `${PREVIEW_TAG}: illustrative package shown while the backend is offline.`,
    bim_revisions: ["PREVIEW-REV-A", "PREVIEW-REV-B"],
    quote_count: 2,
    has_gold_oracle: false,
    provenance_files: [],
  },
];

/* ---------------------------------------------------------------- run set */

const compliance: ClauseAuditResult[] = [
  {
    requirement_id: "PREVIEW-CLAUSE-1::PREVIEW-VENDOR-A",
    verdict: "PASS",
    required_value: 1,
    claimed_value: 1,
    unit_normalized: false,
    citations: [cite()],
    rationale: `${PREVIEW_TAG}: illustrative pass rationale.`,
  },
  {
    requirement_id: "PREVIEW-CLAUSE-1::PREVIEW-VENDOR-B",
    verdict: "FAIL",
    required_value: 1,
    claimed_value: 0,
    unit_normalized: false,
    citations: [cite({ doc_id: "PREVIEW-DOC-2" })],
    rationale: `${PREVIEW_TAG}: illustrative fail rationale.`,
  },
  {
    requirement_id: "PREVIEW-CLAUSE-2::PREVIEW-VENDOR-B",
    verdict: "MANUAL_CHECK",
    required_value: "PREVIEW-VALUE",
    claimed_value: null,
    unit_normalized: false,
    citations: [cite({ doc_id: "PREVIEW-DOC-2" })],
    rationale: `${PREVIEW_TAG}: illustrative ambiguous evidence.`,
  },
];

function lineItem(
  vendor_id: string,
  line_id: string,
  price_status: RunDetailOut["result"]["bid_leveling_report"]["vendor_bids"][number]["line_items"][number]["price_status"],
  extended_amount: number | null,
  footnote_text: string | null = null,
) {
  return {
    vendor_id,
    line_id,
    description: `${PREVIEW_TAG} line ${line_id}`,
    raw_quantity: 1,
    raw_unit: "ea",
    normalized_quantity: price_status === "PRICED" || price_status === "INCLUDED_ZERO" ? 1 : null,
    normalized_unit: price_status === "PRICED" || price_status === "INCLUDED_ZERO" ? "ea" : null,
    unit_price: extended_amount,
    extended_amount,
    price_status,
    footnote_text,
    cwicr_id: null,
    citation: cite({ source_type: "pdf_table", row_idx: 0 }),
  };
}

const result: ProcurementPipelineResult = {
  pipeline_id: PREVIEW_RUN_ID,
  package_id: PREVIEW_PACKAGE_ID,
  compliance_report: {
    report_id: "PREVIEW-REPORT-COMPLIANCE",
    package_id: PREVIEW_PACKAGE_ID,
    results: compliance,
    generated_at: FAKE_TS,
  },
  bid_leveling_report: {
    report_id: "PREVIEW-REPORT-BIDS",
    package_id: PREVIEW_PACKAGE_ID,
    generated_at: FAKE_TS,
    vendor_bids: [
      {
        vendor_id: VENDOR_A,
        line_items: [
          lineItem(VENDOR_A, "PREVIEW-LINE-1", "PRICED", 100),
          lineItem(VENDOR_A, "PREVIEW-LINE-2", "INCLUDED_ZERO", 0),
        ],
        plug_adjustments: [],
        clarification_traces: [],
        base_quoted_total_usd: 100,
        plug_cost_total_usd: 0,
        revision_adjustment_total_usd: 0,
        true_landed_cost_usd: 100,
      },
      {
        vendor_id: VENDOR_B,
        line_items: [
          lineItem(VENDOR_B, "PREVIEW-LINE-1", "PRICED", 90),
          lineItem(VENDOR_B, "PREVIEW-LINE-3", "BLANK_MISSING", null),
          lineItem(VENDOR_B, "PREVIEW-LINE-4", "FOOTNOTE_EXCLUDED", null, `${PREVIEW_TAG}: excluded by footnote.`),
          lineItem(VENDOR_B, "PREVIEW-LINE-5", "AMBIGUOUS_TBD", null, `${PREVIEW_TAG}: TBD.`),
        ],
        plug_adjustments: [
          {
            line_id: "PREVIEW-LINE-4",
            reason: "FOOTNOTE_EXCLUDED",
            plug_amount_usd: 11,
            cwicr_id: "PREVIEW-CWICR-1",
            citation: cite({ source_type: "cwicr_db", cwicr_id: "PREVIEW-CWICR-1" }),
          },
        ],
        clarification_traces: [
          {
            line_id: "PREVIEW-LINE-5",
            vendor_id: VENDOR_B,
            terminated: true,
            termination_reason: "ROUND_LIMIT_REACHED",
            messages: [
              {
                round_no: 1,
                message_type: "cfp",
                vendor_id: VENDOR_B,
                line_id: "PREVIEW-LINE-5",
                payload: { note: `${PREVIEW_TAG}: call for proposal` },
                timestamp: FAKE_TS,
              },
              {
                round_no: 1,
                message_type: "propose",
                vendor_id: VENDOR_B,
                line_id: "PREVIEW-LINE-5",
                payload: { note: `${PREVIEW_TAG}: vendor proposal` },
                timestamp: FAKE_TS,
              },
              {
                round_no: 2,
                message_type: "refine",
                vendor_id: VENDOR_B,
                line_id: "PREVIEW-LINE-5",
                payload: { note: `${PREVIEW_TAG}: refinement` },
                timestamp: FAKE_TS,
              },
            ],
          },
        ],
        base_quoted_total_usd: 90,
        plug_cost_total_usd: 11,
        revision_adjustment_total_usd: 0,
        true_landed_cost_usd: 101,
      },
    ],
  },
  schedule_risk_report: {
    report_id: "PREVIEW-REPORT-SCHEDULE",
    package_id: PREVIEW_PACKAGE_ID,
    generated_at: FAKE_TS,
    nodes: [
      {
        node_id: "PREVIEW-NODE-1",
        description: `${PREVIEW_TAG} node`,
        depends_on: [],
        is_critical_path: true,
        supplier_lead_time_weeks_p50: 10,
      },
    ],
    forecasts: [
      {
        node_id: "PREVIEW-NODE-1",
        p50_weeks: 10,
        p80_weeks: 12,
        p95_weeks: 14,
        slip_probability: 0.5,
        expected_slip_days_p80: 7,
        ld_exposure_usd: 1000,
        risk_drivers: [`${PREVIEW_TAG}: illustrative risk driver`],
      },
    ],
    equivalents: [
      {
        original_requirement_id: "PREVIEW-CLAUSE-1",
        candidate_oem_sku: "PREVIEW-SKU-1",
        candidate_description: `${PREVIEW_TAG}: illustrative candidate`,
        match_confidence: 0.5,
        citation: cite({ source_type: "oem_catalog", oem_sku: "PREVIEW-SKU-1" }),
      },
      {
        original_requirement_id: "PREVIEW-CLAUSE-2",
        candidate_oem_sku: "PREVIEW-SKU-2",
        candidate_description: `MANUAL_CHECK: ${PREVIEW_TAG} unverified attribute`,
        match_confidence: 0.1,
        citation: cite({ source_type: "oem_catalog", oem_sku: "PREVIEW-SKU-2" }),
      },
    ],
  },
  prequalification_report: {
    report_id: "PREVIEW-REPORT-PREQUAL",
    package_id: PREVIEW_PACKAGE_ID,
    generated_at: FAKE_TS,
    scorecards: [
      {
        vendor_id: VENDOR_A,
        license_valid: true,
        osha_evidence_present: true,
        emr: 1,
        bonding_capacity_usd: 1000,
        bid_value_usd: 100,
        historical_schedule_variance_days: 0,
        risk_triggers: [],
        numeric_score: 0.5,
        citations: [cite({ source_type: "prequal_registry" })],
        verdict: "PASS",
      },
      {
        vendor_id: VENDOR_B,
        license_valid: null,
        osha_evidence_present: false,
        emr: null,
        bonding_capacity_usd: null,
        bid_value_usd: 101,
        historical_schedule_variance_days: null,
        risk_triggers: [`${PREVIEW_TAG}: illustrative trigger`],
        numeric_score: 0.1,
        citations: [cite({ source_type: "prequal_registry", doc_id: "PREVIEW-DOC-2" })],
        verdict: "MANUAL_CHECK",
      },
    ],
  },
  validation_report: {
    report_id: "PREVIEW-REPORT-VALIDATION",
    checks_performed: [`${PREVIEW_TAG}: illustrative check`],
    inconsistencies_found: [],
    is_valid: true,
    generated_at: FAKE_TS,
  },
  gate_decision: {
    decision: "ESCALATE_MANUAL_CHECK",
    rationale: `${PREVIEW_TAG}: illustrative escalation, not a real recommendation.`,
    requires_human_approval: true,
    triggering_verdicts: ["MANUAL_CHECK", "FAIL"],
    decided_at: FAKE_TS,
  },
  provenance: [cite(), cite({ doc_id: "PREVIEW-DOC-2" })],
  telemetry: [
    {
      mode: "airgapped",
      airgap_enforced: true,
      models_used: ["preview-model"],
      input_tokens: 0,
      output_tokens: 0,
      latency_ms: 1,
      cost_usd: 0,
    },
  ],
  completed_at: FAKE_TS,
};

const summary: RunSummaryBlock = {
  pipeline_id: PREVIEW_RUN_ID,
  package_id: PREVIEW_PACKAGE_ID,
  completed_at: FAKE_TS,
  execution_status: "COMPLETED",
  failed_stages: [],
  stages: [
    "compliance",
    "bid_leveling",
    "schedule_risk",
    "prequalification",
    "validator",
    "hcail_gate",
  ].map((stage, i) => ({
    stage,
    sequence_no: i + 1,
    status: "SUCCEEDED" as const,
    procurement_status: "FINDINGS" as const,
    reason: null,
    error: null,
  })),
  gate: {
    decision: "ESCALATE_MANUAL_CHECK",
    recommended_vendor_id: null,
    requires_human_approval: true,
    authorization_state: "MACHINE_RECOMMENDATION",
    triggering_verdicts: ["MANUAL_CHECK", "FAIL"],
    package_findings: [`${PREVIEW_TAG}: illustrative package finding`],
    per_vendor: {
      [VENDOR_A]: { decision: "PASS", reasons: [`${PREVIEW_TAG}: illustrative reason`] },
      [VENDOR_B]: { decision: "MANUAL_CHECK", reasons: [`${PREVIEW_TAG}: illustrative reason`] },
    },
  },
  validation: { is_valid: true, inconsistency_count: 0, alert_finding_count: 0 },
  provenance_count: 2,
  telemetry: {
    tokens_reported: false,
    cost_status: "preview",
    missing_specialists: [],
    pipeline: { models_used: ["preview-model"], latency_ms: 1, cost_usd: 0 },
    specialists: [],
  },
};

export const PREVIEW_RUN_SUMMARY: RunSummaryOut = {
  run_id: PREVIEW_RUN_ID,
  package_id: PREVIEW_PACKAGE_ID,
  mode: "airgapped",
  llm_backend: "deterministic_test",
  airgap_enforced: true,
  created_at: FAKE_TS,
  completed_at: FAKE_TS,
  gate_status: "PENDING_HUMAN_REVIEW",
  recommended_action: "ESCALATE_MANUAL_CHECK",
  recommended_vendor_id: null,
  hallucination_count: 0,
  latency_ms: 1,
  cost_usd: 0,
  cost_status: "preview",
};

export const PREVIEW_RUN_DETAIL: RunDetailOut = {
  ...PREVIEW_RUN_SUMMARY,
  // Not a verification claim: the preview trail is empty and UIs must say so.
  audit_chain_valid: false,
  authorization_state: "MACHINE_RECOMMENDATION",
  result,
  summary,
  machine_recommendation: {
    audit_entry_id: "PREVIEW-ENTRY-0",
    authorization_state: "MACHINE_RECOMMENDATION",
    decision: "ESCALATE_MANUAL_CHECK",
    recommended_vendor_id: null,
  },
  human_decision: null,
  audit_trail: [],
};

export const PREVIEW_AUDIT_TRAIL: AuditTrailOut = {
  run_id: PREVIEW_RUN_ID,
  audit_chain_valid: false,
  events: [],
};

/* ------------------------------------------------------------- benchmarks */

function fakeScope(accuracy: number, cost: number, latency: number): ProfileScope {
  return {
    metrics: {
      union_accuracy: accuracy,
      hallucination_rate: 0,
      avg_latency_ms: latency,
      avg_cost_usd: cost,
    },
    per_dimension_breakdown: {
      micro_accuracy: accuracy,
      macro_accuracy: accuracy,
      numerator: 1,
      denominator: 2,
      vacuous: false,
      per_dimension: {},
    },
    verdict_calibration: {
      per_verdict: {},
      total_gold: 0,
      total_predicted: 0,
      verdict_distribution: {},
    },
    hallucination: {
      count: 0,
      rate: 0,
      verified_citations: 0,
      total_citations: 0,
      inconsistencies: 0,
      rate_basis: "not_applicable_preview_fixture",
      measurement: PREVIEW_TAG,
    },
    cost_status: "preview",
  };
}

function fakeProfile(id: string, accuracy: number, cost: number, latency: number): BenchmarkProfile {
  return {
    profile_id: id,
    description: `${PREVIEW_TAG}: not a real benchmark profile`,
    execution_backend: "preview_fixture",
    status: "executed",
    skipped_reason: null,
    models: {},
    cost_basis: "modeled",
    latency_basis: "modeled",
    cost_status: "preview",
    aggregate: fakeScope(accuracy, cost, latency),
    per_package: { [PREVIEW_PACKAGE_ID]: fakeScope(accuracy, cost, latency) },
  };
}

export const PREVIEW_BENCHMARKS: BenchmarksResponse = {
  available: true,
  schema_version: 0,
  generated_at: FAKE_TS,
  execution_backend: "preview_fixture",
  benchmark_notice: `${PREVIEW_TAG}: these numbers are invented and are not benchmark results.`,
  hardware_info: {
    platform: "preview",
    machine: "preview",
    python: "preview",
    cpu_count: null,
    memory_bytes: null,
  },
  scoring_config: { empty_set_policy: "preview", tolerances: {} },
  packages: [PREVIEW_PACKAGE_ID],
  profiles: [
    fakeProfile("PREVIEW-PROFILE-X", 0.11, 0.01, 111),
    fakeProfile("PREVIEW-PROFILE-Y", 0.22, 0.02, 222),
  ],
  metrics: [],
  pareto_frontier: {
    aggregate: { optimal: ["PREVIEW-PROFILE-Y"], dominated: {}, excluded: {} },
    per_package: {},
  },
  results_digest: "PREVIEW-NOT-A-DIGEST",
};

/* ------------------------------------------------------------- provenance */

export const PREVIEW_PROVENANCE: PackageProvenanceOut = {
  package_id: PREVIEW_PACKAGE_ID,
  cwicr_provenance: {
    title: `${PREVIEW_TAG}`,
    summary: `${PREVIEW_TAG}: placeholder CWICR provenance summary.`,
    sha256: null,
  },
  dataset_contract: {
    title: `${PREVIEW_TAG}`,
    summary: `${PREVIEW_TAG}: placeholder dataset contract summary.`,
    sha256: null,
  },
  artifacts: [
    {
      path: "PREVIEW/placeholder.bin",
      kind: "preview",
      role: "raw",
      size_bytes: 0,
      sha256: "PREVIEW-NOT-A-HASH",
    },
  ],
  provenance: {
    cwicr: { derived_planning_rates: true, notice: `${PREVIEW_TAG}: placeholder CWICR notice.` },
    oem_catalog: {
      family_count: null,
      families_with_unverified_attributes: null,
      note: `${PREVIEW_TAG}: placeholder OEM note.`,
    },
    vendor_registry: { synthetic: true, disclosure: `${PREVIEW_TAG}: placeholder registry disclosure.` },
    notice: `${PREVIEW_TAG}: placeholder provenance notice.`,
  },
};
