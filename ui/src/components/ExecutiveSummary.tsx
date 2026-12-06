import { ShieldAlert } from "lucide-react";
import Banner from "./ui/Banner";
import Panel from "./ui/Panel";
import { formatUsd } from "../lib/format";
import type { LeadTimeForecast, RunDetailOut, VendorLeveledBid } from "../types/contracts";

export const GOVERNANCE_NOTICE =
  "Machine Recommendation Only — MCP tools cannot award. Human approval and final authorization are required.";
export const ESCALATED_TEXT = "ESCALATED — NO AWARD";

interface ExecutiveSummaryProps {
  run: RunDetailOut;
  preview: boolean;
}

function CostRow({ label, value }: { label: string; value: number }) {
  return (
    <div className="flex items-baseline justify-between gap-3 text-sm">
      <dt className="text-secondary">{label}</dt>
      <dd className="num text-ink">{formatUsd(value)}</dd>
    </div>
  );
}

function VendorCost({ bid, showId }: { bid: VendorLeveledBid; showId: boolean }) {
  return (
    <div className="space-y-1">
      {showId && <div className="mono text-xs text-muted">{bid.vendor_id}</div>}
      <dl className="space-y-1">
        <CostRow label="Base quoted total" value={bid.base_quoted_total_usd} />
        <CostRow label="Plug cost total" value={bid.plug_cost_total_usd} />
        <CostRow label="Revision adjustment total" value={bid.revision_adjustment_total_usd} />
        <CostRow label="True landed cost" value={bid.true_landed_cost_usd} />
      </dl>
    </div>
  );
}

/** Comparison only: picks the forecast the backend reports as largest. */
function maxLdForecast(forecasts: LeadTimeForecast[]): LeadTimeForecast | null {
  let best: LeadTimeForecast | null = null;
  for (const f of forecasts) {
    if (best === null || f.ld_exposure_usd > best.ld_exposure_usd) best = f;
  }
  return best;
}

function PreviewTag() {
  return (
    <span className="rounded border border-border px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-muted">
      ILLUSTRATIVE FIXTURE
    </span>
  );
}

export default function ExecutiveSummary({ run, preview }: ExecutiveSummaryProps) {
  const vendorId = run.recommended_vendor_id;
  const bids = run.result?.bid_leveling_report?.vendor_bids ?? [];
  const costBids = vendorId === null ? bids : bids.filter((b) => b.vendor_id === vendorId);
  const forecasts = run.result?.schedule_risk_report?.forecasts ?? [];
  const maxLd = maxLdForecast(forecasts);
  const validation = run.result?.validation_report;
  const isValid = validation?.is_valid === true;
  const escalated = run.recommended_action !== "RECOMMEND_AWARD";
  const rationale = run.result?.gate_decision?.rationale;

  return (
    <div className="space-y-4" data-testid="executive-summary">
      {preview && (
        <div>
          <PreviewTag />
        </div>
      )}

      {escalated && (
        <div
          role="alert"
          className="flex items-center gap-3 rounded-md border-2 px-4 py-3 text-base font-bold"
          style={{ borderColor: "var(--verdict-fail)", color: "var(--verdict-fail)" }}
        >
          <ShieldAlert aria-hidden="true" size={20} />
          <span>{ESCALATED_TEXT}</span>
        </div>
      )}

      <Banner variant="warn" title={GOVERNANCE_NOTICE} />

      <div className="grid gap-4 md:grid-cols-2">
        <Panel title="Recommended Vendor">
          {vendorId === null ? (
            <p className="text-sm text-secondary">No vendor recommended</p>
          ) : (
            <p className="mono text-lg text-ink">{vendorId}</p>
          )}
          <p className="mt-1 text-xs text-muted">
            Machine action: <span className="mono">{run.recommended_action}</span>
          </p>
        </Panel>

        <Panel title="Cost relationship (as supplied by backend)">
          {costBids.length === 0 ? (
            <p className="text-sm text-secondary">No vendor cost data</p>
          ) : (
            <div className="space-y-3">
              {costBids.map((b) => (
                <VendorCost key={b.vendor_id} bid={b} showId={vendorId === null || costBids.length > 1} />
              ))}
            </div>
          )}
          <p className="mt-3 text-xs text-muted">Savings figure not provided by backend</p>
        </Panel>

        <Panel title="Max Schedule LD Exposure">
          {maxLd === null ? (
            <p className="text-sm text-secondary">No forecasts</p>
          ) : (
            <div>
              <p className="num text-lg text-ink">{formatUsd(maxLd.ld_exposure_usd)}</p>
              <p className="text-xs text-secondary">
                Liquidated Damages exposure · node <span className="mono">{maxLd.node_id}</span>
              </p>
            </div>
          )}
        </Panel>

        <Panel title="Citations & Validator">
          <dl className="space-y-1 text-sm">
            <div className="flex justify-between gap-3">
              <dt className="text-secondary">Citations</dt>
              <dd className="num text-ink">{run.summary?.provenance_count ?? "not reported"}</dd>
            </div>
            <div className="flex justify-between gap-3">
              <dt className="text-secondary">Validator</dt>
              <dd className="text-ink">
                {validation === undefined ? "not reported" : isValid ? "Verified (is_valid: true)" : "Not verified (is_valid: false)"}
              </dd>
            </div>
            <div className="flex justify-between gap-3">
              <dt className="text-secondary">Inconsistencies</dt>
              <dd className="num text-ink">{validation ? validation.inconsistencies_found.length : "not reported"}</dd>
            </div>
            <div className="flex justify-between gap-3">
              <dt className="text-secondary">Hallucination count</dt>
              <dd className="num text-ink">{run.hallucination_count}</dd>
            </div>
            <div className="flex justify-between gap-3">
              <dt className="text-secondary">Confidence</dt>
              <dd className="text-muted">Not reported by backend</dd>
            </div>
          </dl>
        </Panel>
      </div>

      <details className="rounded-md border border-border bg-panel px-4 py-2 text-sm">
        <summary className="cursor-pointer font-semibold text-ink">Gate rationale</summary>
        <p className="mt-2 whitespace-pre-wrap text-secondary">{rationale ?? "not reported"}</p>
      </details>
    </div>
  );
}
