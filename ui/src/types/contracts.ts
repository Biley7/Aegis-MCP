/**
 * Typed mirror of the frozen backend contracts.
 *
 * Sources:
 *  - src/aegis_procure/contracts.py (Spec 1 contracts, serialized with model_dump(mode="json"))
 *  - src/aegis_procure/api.py and run_store.py (Spec 3 REST models)
 *  - Spec 3 IMPLEMENTATION_SUMMARY.md section 5 (SSE) and section 7 (benchmarks)
 *
 * Conventions: Python `X | None` is `X | null` (the key is always present in JSON),
 * `datetime` is an ISO 8601 string, fixed tuples are TS tuples. No field here is invented.
 */

// ---------------------------------------------------------------------------
// Enums and primitives (contracts.py)
// ---------------------------------------------------------------------------

export type Verdict = "PASS" | "FAIL" | "ALERT" | "MANUAL_CHECK" | "NA";

export type AegisMode = "airgapped" | "cloud" | "hybrid_pareto";

export type ISODateTime = string;

export type Bbox = [number, number, number, number];

export type ProvenanceSourceType =
  | "pdf_text"
  | "pdf_table"
  | "ifc_bim"
  | "cwicr_db"
  | "oem_catalog"
  | "prequal_registry";

export interface ProvenanceCitation {
  source_type: ProvenanceSourceType;
  doc_id: string;
  page_no: number | null;
  section: string | null;
  row_idx: number | null;
  bbox: Bbox | null;
  ifc_guid: string | null;
  cwicr_id: string | null;
  oem_sku: string | null;
  quote: string;
}

export interface TelemetryRecord {
  mode: AegisMode;
  airgap_enforced: boolean;
  models_used: string[];
  input_tokens: number;
  output_tokens: number;
  latency_ms: number;
  cost_usd: number;
}

export type ModelTier = "fast_extract" | "deep_reason" | "deterministic";

export interface ContextTuple {
  instruction: string;
  curated_context: Record<string, unknown>;
  allowed_tools: string[];
  model_tier: ModelTier;
}

// ---------------------------------------------------------------------------
// BIM and compliance
// ---------------------------------------------------------------------------

export interface BimPropertyValue {
  name: string;
  value: string | number | boolean | null;
  unit: string | null;
}

export interface BimElementSnapshot {
  ifc_guid: string;
  ifc_class: string;
  name: string | null;
  storey: string | null;
  container: string | null;
  room: string | null;
  property_sets: Record<string, BimPropertyValue[]>;
  quantities: Record<string, number>;
  revision_id: string;
}

export type BimChangeType =
  | "ADDED"
  | "DELETED"
  | "PROPERTY_MODIFIED"
  | "QUANTITY_MODIFIED"
  | "TYPE_CHANGED"
  | "CONTAINER_CHANGED";

/** frozen contract; NOT present in any API response */
export interface BimDiffDelta {
  ifc_guid: string;
  change_types: BimChangeType[];
  property_changes: Record<string, [unknown, unknown]>;
  quantity_changes: Record<string, [number, number]>;
  old_ifc_class: string | null;
  new_ifc_class: string | null;
  old_container: string | null;
  new_container: string | null;
  revision_from: string;
  revision_to: string;
}

export type SpecAuthority = "RFI" | "ADDENDUM" | "BIM_REV_B" | "BASE_SPEC";

export type SpecOperator = ">=" | "<=" | "==" | "range" | "flag" | "enum_in";

export type RequiredValue = string | number | boolean | string[];

export type ClaimedValue = string | number | boolean | null;

export interface SpecRequirement {
  requirement_id: string;
  authority: SpecAuthority;
  parameter: string;
  operator: SpecOperator;
  required_value: RequiredValue;
  unit: string | null;
  timestamp: ISODateTime | null;
  citation: ProvenanceCitation;
}

export interface SubmittalClaim {
  requirement_id: string;
  claimed_value: ClaimedValue;
  unit: string | null;
  citation: ProvenanceCitation;
}

export interface ClauseAuditResult {
  requirement_id: string;
  verdict: Verdict;
  required_value: RequiredValue;
  claimed_value: ClaimedValue;
  unit_normalized: boolean;
  citations: ProvenanceCitation[];
  rationale: string;
}

export interface ComplianceReport {
  report_id: string;
  package_id: string;
  results: ClauseAuditResult[];
  generated_at: ISODateTime;
}

// ---------------------------------------------------------------------------
// Bid leveling and CNP
// ---------------------------------------------------------------------------

export type PriceStatus =
  | "PRICED"
  | "INCLUDED_ZERO"
  | "BLANK_MISSING"
  | "FOOTNOTE_EXCLUDED"
  | "AMBIGUOUS_TBD";

export interface QuoteLineItem {
  vendor_id: string;
  line_id: string;
  description: string;
  raw_quantity: number;
  raw_unit: string;
  normalized_quantity: number | null;
  normalized_unit: string | null;
  unit_price: number | null;
  extended_amount: number | null;
  price_status: PriceStatus;
  footnote_text: string | null;
  cwicr_id: string | null;
  citation: ProvenanceCitation;
}

export type PlugReason = "FOOTNOTE_EXCLUDED" | "BLANK_MISSING" | "AMBIGUOUS_TBD";

export interface PlugCostAdjustment {
  line_id: string;
  reason: PlugReason;
  plug_amount_usd: number;
  cwicr_id: string | null;
  citation: ProvenanceCitation;
}

export type CnpMessageType = "cfp" | "propose" | "refine" | "refuse" | "accept";

export interface CnpMessage {
  round_no: 1 | 2;
  message_type: CnpMessageType;
  vendor_id: string;
  line_id: string;
  payload: Record<string, unknown>;
  timestamp: ISODateTime;
}

export type CnpTerminationReason = "ACCEPTED" | "ROUND_LIMIT_REACHED" | "VENDOR_REFUSED";

export interface CnpClarificationTrace {
  line_id: string;
  vendor_id: string;
  messages: CnpMessage[];
  terminated: boolean;
  termination_reason: CnpTerminationReason;
}

export interface VendorLeveledBid {
  vendor_id: string;
  line_items: QuoteLineItem[];
  plug_adjustments: PlugCostAdjustment[];
  clarification_traces: CnpClarificationTrace[];
  base_quoted_total_usd: number;
  plug_cost_total_usd: number;
  revision_adjustment_total_usd: number;
  true_landed_cost_usd: number;
}

export interface BidLevelingReport {
  report_id: string;
  package_id: string;
  vendor_bids: VendorLeveledBid[];
  generated_at: ISODateTime;
}

// ---------------------------------------------------------------------------
// Schedule risk and equivalents
// ---------------------------------------------------------------------------

export interface BomScheduleNode {
  node_id: string;
  description: string;
  depends_on: string[];
  is_critical_path: boolean;
  supplier_lead_time_weeks_p50: number;
}

export interface LeadTimeForecast {
  node_id: string;
  p50_weeks: number;
  p80_weeks: number;
  p95_weeks: number;
  /** 0 to 1 */
  slip_probability: number;
  /** May be negative (ahead of schedule). */
  expected_slip_days_p80: number;
  ld_exposure_usd: number;
  risk_drivers: string[];
}

export interface OemEquivalentMatch {
  original_requirement_id: string;
  candidate_oem_sku: string;
  candidate_description: string;
  /** 0 to 1 */
  match_confidence: number;
  citation: ProvenanceCitation;
}

export interface ScheduleRiskReport {
  report_id: string;
  package_id: string;
  nodes: BomScheduleNode[];
  forecasts: LeadTimeForecast[];
  equivalents: OemEquivalentMatch[];
  generated_at: ISODateTime;
}

// ---------------------------------------------------------------------------
// Prequalification
// ---------------------------------------------------------------------------

export interface VendorPrequalScorecard {
  vendor_id: string;
  license_valid: boolean | null;
  osha_evidence_present: boolean | null;
  emr: number | null;
  bonding_capacity_usd: number | null;
  bid_value_usd: number;
  historical_schedule_variance_days: number | null;
  risk_triggers: string[];
  numeric_score: number;
  citations: ProvenanceCitation[];
  verdict: Verdict;
}

export interface PrequalificationReport {
  report_id: string;
  package_id: string;
  scorecards: VendorPrequalScorecard[];
  generated_at: ISODateTime;
}

// ---------------------------------------------------------------------------
// Governance and pipeline
// ---------------------------------------------------------------------------

export type MachineDecision = "RECOMMEND_AWARD" | "HOLD_FOR_CLARIFICATION" | "ESCALATE_MANUAL_CHECK";

export interface HcailGateDecision {
  decision: MachineDecision;
  rationale: string;
  requires_human_approval: boolean;
  triggering_verdicts: Verdict[];
  decided_at: ISODateTime;
}

export interface AuditValidationReport {
  report_id: string;
  checks_performed: string[];
  inconsistencies_found: string[];
  is_valid: boolean;
  generated_at: ISODateTime;
}

export interface ProcurementPipelineResult {
  pipeline_id: string;
  package_id: string;
  compliance_report: ComplianceReport;
  bid_leveling_report: BidLevelingReport;
  schedule_risk_report: ScheduleRiskReport;
  prequalification_report: PrequalificationReport;
  validation_report: AuditValidationReport;
  gate_decision: HcailGateDecision;
  provenance: ProvenanceCitation[];
  telemetry: TelemetryRecord[];
  completed_at: ISODateTime;
}

export interface ArcherBenchmarkMetrics {
  /** 0 to 1 */
  union_accuracy: number;
  /** 0 to 1 */
  hallucination_rate: number;
  avg_latency_ms: number;
  avg_cost_usd: number;
}

// ---------------------------------------------------------------------------
// Spec 3 REST models (api.py)
// ---------------------------------------------------------------------------

export type GateStatus =
  | "PENDING_HUMAN_REVIEW"
  | "APPROVED"
  | "REJECTED"
  | "CLARIFICATION_REQUESTED";

export type AuthorizationState =
  | "MACHINE_RECOMMENDATION"
  | "HUMAN_APPROVED"
  | "FINAL_AUTHORIZED"
  | "HUMAN_REJECTED";

export type LlmBackend = "live" | "deterministic_test";

export type HumanDecisionKind = "APPROVE" | "REJECT" | "REQUEST_CLARIFICATION";

export type AuditAction =
  | "GATE_DECISION"
  | "HUMAN_APPROVAL"
  | "HUMAN_REJECTION"
  | "FINAL_AUTHORIZATION"
  | "HUMAN_CLARIFICATION_REQUEST";

export interface ErrorDetail {
  code: string;
  message: string;
  request_id: string;
}

/** Standard error body returned for every API failure. */
export interface ApiErrorBody {
  error: ErrorDetail;
}

/** Codes documented in Spec 3 section 4.2; `HTTP_<status>` covers other statuses. */
export type ApiErrorCode =
  | "INVALID_PACKAGE_NAME"
  | "AIRGAP_VIOLATION"
  | "PACKAGE_NOT_FOUND"
  | "RUN_NOT_FOUND"
  | "NOT_FOUND"
  | "METHOD_NOT_ALLOWED"
  | "INVALID_GATE_TRANSITION"
  | "AUDIT_CHAIN_INVALID"
  | "PIPELINE_INPUT_MISSING"
  | "VALIDATION_ERROR"
  | "CLOUD_NOT_CONFIGURED"
  | "PIPELINE_STAGE_FAILED"
  | "CONFIGURATION_ERROR"
  | "INTERNAL_ERROR"
  | "LLM_BACKEND_UNAVAILABLE"
  | "RUN_STORE_UNAVAILABLE"
  | `HTTP_${number}`;

export interface HealthOut {
  status: "ok" | "degraded";
  version: string;
  mode: string | null;
  airgap_strict: boolean | null;
  llm_backend: string;
  ollama_reachable: boolean;
  ollama_models: string[];
  required_models_present: boolean;
  packages_available: number;
  run_store_ok: boolean;
  ollama_probe_note: string | null;
}

export interface PackageOut {
  package_id: string;
  name: string;
  csi_division: string | null;
  description: string;
  bim_revisions: string[];
  quote_count: number;
  has_gold_oracle: boolean;
  provenance_files: string[];
}

export interface DocumentSummaryOut {
  title: string | null;
  summary: string | null;
  sha256: string | null;
}

export interface ArtifactOut {
  path: string;
  kind: string;
  role: "raw" | "derived";
  size_bytes: number;
  sha256: string;
}

export interface ProvenanceBlockOut {
  /** Observed: derived_planning_rates, notice. */
  cwicr: { derived_planning_rates?: boolean; notice?: string; [key: string]: unknown };
  /** Observed: family_count, families_with_unverified_attributes (nullable), note. */
  oem_catalog: {
    family_count?: number | null;
    families_with_unverified_attributes?: number | null;
    note?: string;
    [key: string]: unknown;
  };
  /** Observed: synthetic, disclosure. */
  vendor_registry: { synthetic?: boolean; disclosure?: string; [key: string]: unknown };
  notice: string;
}

export interface PackageProvenanceOut {
  package_id: string;
  cwicr_provenance: DocumentSummaryOut;
  dataset_contract: DocumentSummaryOut;
  artifacts: ArtifactOut[];
  provenance: ProvenanceBlockOut;
}

export interface PipelineRunRequest {
  package_id: string;
  mode: AegisMode;
  llm_backend?: LlmBackend | null;
}

export interface HumanDecisionRequest {
  decision: HumanDecisionKind;
  /** Trimmed, 1 to 128 chars. Caller-asserted, not authenticated. */
  reviewer: string;
  /** Trimmed, 1 to 2000 chars. */
  notes: string;
}

export interface FinalAuthorizationRequest {
  /** Trimmed, 1 to 128 chars. Caller-asserted, not authenticated. */
  authorizer: string;
  /** Trimmed, 1 to 2000 chars. Stored outside the audit hash chain. */
  notes: string;
}

export interface AuditEventOut {
  seq: number;
  run_id: string;
  timestamp: ISODateTime;
  actor_type: "machine" | "human";
  actor_id: string;
  action: AuditAction | (string & {});
  notes: string | null;
  prev_hash: string;
  entry_hash: string;
  entry_id: string;
}

export interface RunSummaryOut {
  run_id: string;
  package_id: string;
  mode: string;
  llm_backend: string;
  airgap_enforced: boolean;
  created_at: ISODateTime;
  completed_at: ISODateTime;
  gate_status: GateStatus;
  recommended_action: string;
  recommended_vendor_id: string | null;
  hallucination_count: number;
  latency_ms: number;
  cost_usd: number;
  cost_status: string;
}

export type StageId =
  | "compliance"
  | "bid_leveling"
  | "schedule_risk"
  | "prequalification"
  | "validator"
  | "hcail_gate";

export type StageStatus = "SUCCEEDED" | "EXECUTION_FAILED" | "SKIPPED";

export type ProcurementStatus = "CLEAN" | "FINDINGS" | "NOT_EVALUATED";

export interface RunSummaryStage {
  stage: StageId | (string & {});
  sequence_no: number;
  status: StageStatus;
  procurement_status: ProcurementStatus;
  reason: string | null;
  error: string | null;
}

export interface GateSummary {
  decision: MachineDecision | (string & {});
  recommended_vendor_id: string | null;
  requires_human_approval: boolean;
  authorization_state: AuthorizationState | (string & {});
  triggering_verdicts: Verdict[];
  package_findings: string[];
  per_vendor: Record<string, { decision: string; reasons: string[] }>;
  [key: string]: unknown;
}

export interface SpecialistTelemetrySummary {
  specialist: string;
  mode: string;
  airgap_enforced: boolean;
  models_used: string[];
  input_tokens: number;
  output_tokens: number;
  cost_usd: number;
  tokens_reported: boolean;
  cost_status: string;
  call_count: number;
  live_call_count: number;
  inference_sources: string[];
  [key: string]: unknown;
}

export interface TelemetrySummary {
  tokens_reported: boolean;
  cost_status: string;
  missing_specialists: string[];
  pipeline: { models_used?: string[]; latency_ms?: number; cost_usd?: number; [key: string]: unknown };
  specialists: SpecialistTelemetrySummary[];
  [key: string]: unknown;
}

/** PipelineRun.to_summary(): documented top-level keys typed, the rest tolerated. */
export interface RunSummaryBlock {
  pipeline_id: string;
  package_id: string;
  completed_at: string;
  execution_status: "COMPLETED" | "PARTIAL";
  failed_stages: string[];
  stages: RunSummaryStage[];
  gate: GateSummary;
  validation: { is_valid: boolean; inconsistency_count: number; alert_finding_count: number; [key: string]: unknown };
  provenance_count: number;
  telemetry: TelemetrySummary;
  [key: string]: unknown;
}

export interface MachineRecommendation {
  audit_entry_id: string;
  authorization_state: "MACHINE_RECOMMENDATION";
  decision: MachineDecision | (string & {});
  recommended_vendor_id: string | null;
  [key: string]: unknown;
}

export interface FinalAuthorizationRecord {
  audit_entry_id: string;
  authorized_at: string;
  authorized_vendor_id: string;
  authorizer: string;
  notes: string;
}

export interface HumanDecisionOut {
  decision: string;
  reviewer: string;
  notes: string;
  decided_at: string;
  audit_entry_id: string;
}

/** `human_decision` as returned inside RunDetailOut (adds final_authorization after authorization). */
export interface HumanDecisionDetail extends HumanDecisionOut {
  final_authorization?: FinalAuthorizationRecord;
  [key: string]: unknown;
}

export interface RunDetailOut extends RunSummaryOut {
  audit_chain_valid: boolean;
  authorization_state: AuthorizationState;
  /** Backend types this as dict[str, Any]; documented shape is ProcurementPipelineResult. */
  result: ProcurementPipelineResult;
  summary: RunSummaryBlock;
  machine_recommendation: MachineRecommendation;
  human_decision: HumanDecisionDetail | null;
  audit_trail: AuditEventOut[];
}

export interface AuditTrailOut {
  run_id: string;
  audit_chain_valid: boolean;
  events: AuditEventOut[];
}

export interface DecisionResponseOut {
  run_id: string;
  gate_status: GateStatus;
  authorization_state: AuthorizationState;
  machine_recommendation: MachineRecommendation;
  human_decision: HumanDecisionOut;
  audit_chain_valid: boolean;
  audit_trail: AuditEventOut[];
}

export interface AuthorizationResponseOut extends DecisionResponseOut {
  final_authorization: FinalAuthorizationRecord;
}

// ---------------------------------------------------------------------------
// SSE events (Spec 3 section 5)
// ---------------------------------------------------------------------------

export type VerdictSummary = Record<string, string | number | boolean>;

export interface StageStartedEvent {
  type: "stage_started";
  run_id: string;
  stage: StageId | (string & {});
  sequence_no: number;
  total_stages: number;
  timestamp: string;
}

export interface StageCompletedEvent {
  type: "stage_completed";
  run_id: string;
  stage: StageId | (string & {});
  sequence_no: number;
  status: StageStatus;
  /** null when SKIPPED */
  elapsed_ms: number | null;
  procurement_status: ProcurementStatus;
  verdict_summary: VerdictSummary;
  reason: string | null;
}

export interface PipelineCompletedEvent {
  type: "pipeline_completed";
  run_id: string;
  gate_status: GateStatus;
  recommended_action: string;
  recommended_vendor_id: string | null;
  audit_chain_valid: boolean;
  result: ProcurementPipelineResult;
  summary: RunSummaryBlock;
}

export interface PipelineErrorEvent {
  type: "pipeline_error";
  run_id: string;
  code: ApiErrorCode | (string & {});
  message: string;
  /** Last stage that had started, if any. */
  stage: StageId | (string & {}) | null;
}

export type PipelineSseEvent =
  | StageStartedEvent
  | StageCompletedEvent
  | PipelineCompletedEvent
  | PipelineErrorEvent;

// ---------------------------------------------------------------------------
// Benchmarks (Spec 3 section 7; benchmarks/results.json plus `available`)
// ---------------------------------------------------------------------------

export type BenchmarkProfileId =
  | "naive_single_prompt"
  | "aegis_airgapped_local"
  | "aegis_cloud_frontier"
  | "aegis_hybrid_pareto";

export interface BenchmarkMetricRow {
  profile_id: BenchmarkProfileId | (string & {});
  /** A package id, or "aggregate". */
  package_id: string;
  metrics: ArcherBenchmarkMetrics;
}

export interface DimensionScore {
  accuracy: number;
  numerator: number;
  denominator: number;
  vacuous: boolean;
  /** Present only in per_package blocks. */
  matched?: string[];
  missing?: string[];
  spurious?: string[];
  mismatched?: string[];
}

export interface PerDimensionBreakdown {
  micro_accuracy: number;
  macro_accuracy: number;
  numerator: number;
  denominator: number;
  vacuous: boolean;
  per_dimension: Record<string, DimensionScore>;
  [key: string]: unknown;
}

export interface VerdictCalibrationEntry {
  tp: number;
  fp: number;
  fn: number;
  precision: number | null;
  precision_reason: string | null;
  recall: number | null;
  recall_reason: string | null;
}

export interface VerdictCalibration {
  per_verdict: Record<string, VerdictCalibrationEntry>;
  total_gold: number;
  total_predicted: number;
  verdict_distribution: Record<string, number>;
  [key: string]: unknown;
}

export interface HallucinationBlock {
  count: number;
  rate: number;
  verified_citations: number;
  total_citations: number;
  inconsistencies: number;
  /** e.g. invalid_over_total_citations, not_applicable_deterministic_baseline */
  rate_basis: string;
  measurement: string;
  [key: string]: unknown;
}

/** `aggregate` and each `per_package` entry of a profile. */
export interface ProfileScope {
  metrics: ArcherBenchmarkMetrics;
  per_dimension_breakdown: PerDimensionBreakdown;
  verdict_calibration: VerdictCalibration;
  hallucination: HallucinationBlock;
  cost_status: string | null;
  /** Hybrid profile only. */
  modeled_escalation_count?: number;
  [key: string]: unknown;
}

export interface BenchmarkProfile {
  profile_id: BenchmarkProfileId | (string & {});
  description: string;
  execution_backend: string;
  status: "executed" | "skipped";
  skipped_reason: string | null;
  /** {} when skipped. Observed keys: inference, modeled_fast, modeled_reason. */
  models: Record<string, string>;
  cost_basis: "modeled" | "measured" | null;
  latency_basis: "modeled" | "measured" | null;
  cost_status: string | null;
  /** null when the profile was skipped. */
  aggregate: ProfileScope | null;
  /** {} when the profile was skipped. */
  per_package: Record<string, ProfileScope>;
}

export interface ParetoScope {
  /** Profiles no other profile dominates. */
  optimal: string[];
  /** Dominated profile -> profiles that dominate it. */
  dominated: Record<string, string[]>;
  /** Excluded profile -> reason. */
  excluded: Record<string, string>;
}

export interface ParetoFrontier {
  aggregate: ParetoScope;
  per_package: Record<string, ParetoScope>;
}

export interface HardwareInfo {
  platform: string;
  machine: string;
  python: string;
  cpu_count: number | null;
  memory_bytes: number | null;
  [key: string]: unknown;
}

export interface ScoringConfig {
  empty_set_policy: string;
  tolerances: Record<string, number>;
  [key: string]: unknown;
}

export interface BenchmarksAvailable {
  available: true;
  schema_version: number;
  generated_at: string;
  execution_backend: string;
  benchmark_notice: string;
  hardware_info: HardwareInfo;
  scoring_config: ScoringConfig;
  packages: string[];
  profiles: BenchmarkProfile[];
  metrics: BenchmarkMetricRow[];
  pareto_frontier: ParetoFrontier;
  results_digest: string;
}

export interface BenchmarksUnavailable {
  available: false;
  metrics: BenchmarkMetricRow[];
  note?: string;
}

export type BenchmarksResponse = BenchmarksAvailable | BenchmarksUnavailable;
