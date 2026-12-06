import type { ReactNode } from "react";
import {
  Bar,
  BarChart,
  CartesianGrid,
  Legend,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import type { LeadTimeForecast, OemEquivalentMatch, RunDetailOut } from "../types/contracts";
import CitationPopover from "./CitationPopover";
import EmptyState from "./ui/EmptyState";
import Panel from "./ui/Panel";
import VerdictBadge from "./ui/VerdictBadge";

interface ScheduleRiskPanelProps {
  run: RunDetailOut;
  preview: boolean;
  /** Task 9.2 renders OEM equivalent cards through this slot. */
  renderEquivalents?: () => ReactNode;
}

const SEP = "::";

function vendorOf(nodeId: string): string {
  const i = nodeId.indexOf(SEP);
  return i >= 0 ? nodeId.slice(0, i) : "Ungrouped";
}

function shortNode(nodeId: string): string {
  const i = nodeId.indexOf(SEP);
  return i >= 0 ? nodeId.slice(i + SEP.length) : nodeId;
}

const usd = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", maximumFractionDigits: 0 });
const fmtNum = (n: number, d = 1) => n.toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });

const tickStyle = { fill: "var(--muted)", fontSize: 11, fontVariantNumeric: "tabular-nums" as const };

interface ChartDatum {
  node_id: string;
  label: string;
  p50_weeks: number;
  p80_weeks: number;
  p95_weeks: number;
  critical: boolean;
}

function ForecastTooltip({ active, payload }: { active?: boolean; payload?: Array<{ payload: ChartDatum }> }) {
  if (!active || !payload || payload.length === 0) return null;
  const first = payload[0];
  if (!first) return null;
  const d = first.payload;
  return (
    <div
      className="num rounded-md border border-border bg-panel px-3 py-2 text-xs text-ink"
      style={{ boxShadow: "var(--shadow-panel)" }}
    >
      <div className="font-mono font-semibold">{d.node_id}</div>
      {d.critical && <div className="text-muted">Zero-float critical path</div>}
      <div>P50: {fmtNum(d.p50_weeks)} wk</div>
      <div>P80: {fmtNum(d.p80_weeks)} wk</div>
      <div>P95: {fmtNum(d.p95_weeks)} wk</div>
    </div>
  );
}

function CriticalBadge() {
  return (
    <span
      className="inline-flex items-center rounded border px-1.5 py-0.5 text-[11px] font-semibold"
      style={{ borderColor: "var(--accent)", color: "var(--accent)" }}
      title="Zero-float critical-path milestone"
    >
      Critical path
    </span>
  );
}

const isHttpUrl = (s: string | null | undefined): s is string =>
  typeof s === "string" && (s.startsWith("http://") || s.startsWith("https://"));

function EquivalentCard({ eq }: { eq: OemEquivalentMatch }) {
  const manual = eq.candidate_description.startsWith("MANUAL_CHECK:");
  const section = eq.citation.section;
  return (
    <li className="rounded-md border border-border p-3">
      <div className="flex flex-wrap items-center gap-2">
        <span className="mono text-sm font-semibold text-ink">{eq.candidate_oem_sku}</span>
        {manual ? (
          <>
            <VerdictBadge verdict="MANUAL_CHECK" />
            <span className="text-xs text-secondary">Unverified attributes — not an approved equivalent</span>
          </>
        ) : (
          <span className="text-xs text-muted">Catalog match (confidence as supplied)</span>
        )}
      </div>
      <p className="mt-1 text-sm text-secondary">{eq.candidate_description}</p>
      <div className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted">
        <span>
          Match confidence: <span className="num text-ink">{eq.match_confidence}</span>
        </span>
        {isHttpUrl(section) && (
          <a
            href={section}
            target="_blank"
            rel="noopener noreferrer"
            className="underline"
            style={{ color: "var(--accent)" }}
          >
            Documentation
          </a>
        )}
        <CitationPopover citation={eq.citation} />
      </div>
      <div className="mt-2 text-xs">
        <div className="font-medium text-muted">Specification evidence</div>
        <p className="whitespace-pre-wrap text-secondary">{eq.citation.quote}</p>
      </div>
    </li>
  );
}

function EquivalentsSection({ equivalents }: { equivalents: OemEquivalentMatch[] }) {
  const groups = new Map<string, OemEquivalentMatch[]>();
  for (const e of equivalents) {
    const list = groups.get(e.original_requirement_id) ?? [];
    list.push(e);
    groups.set(e.original_requirement_id, list);
  }
  return (
    <Panel title="OEM equivalents">
      <p className="mb-3 text-xs text-muted">
        Spec differences and verification status are not separate API fields; evidence text is shown verbatim.
      </p>
      {equivalents.length === 0 ? (
        <EmptyState title="No OEM equivalents" note="This run has no equivalent candidates to display." />
      ) : (
        <div className="flex flex-col gap-4">
          {Array.from(groups.entries()).map(([reqId, list]) => (
            <section key={reqId}>
              <h4 className="mb-2 text-xs text-muted">
                Original requirement: <span className="mono text-ink">{reqId}</span>
              </h4>
              <ul className="flex flex-col gap-2">
                {list.map((e, i) => (
                  <EquivalentCard key={`${e.candidate_oem_sku}-${i}`} eq={e} />
                ))}
              </ul>
            </section>
          ))}
        </div>
      )}
    </Panel>
  );
}

export default function ScheduleRiskPanel({ run, preview, renderEquivalents }: ScheduleRiskPanelProps) {
  const report = run.result?.schedule_risk_report;
  const forecasts: LeadTimeForecast[] = report?.forecasts ?? [];
  const nodes = report?.nodes ?? [];
  const nodeById = new Map(nodes.map((n) => [n.node_id, n]));
  const isCritical = (id: string) => nodeById.get(id)?.is_critical_path === true;

  const chartData: ChartDatum[] = forecasts.map((f) => ({
    node_id: f.node_id,
    label: shortNode(f.node_id) + (isCritical(f.node_id) ? " ◆" : ""),
    p50_weeks: f.p50_weeks,
    p80_weeks: f.p80_weeks,
    p95_weeks: f.p95_weeks,
    critical: isCritical(f.node_id),
  }));

  const groups = new Map<string, LeadTimeForecast[]>();
  for (const f of forecasts) {
    const v = vendorOf(f.node_id);
    const list = groups.get(v) ?? [];
    list.push(f);
    groups.set(v, list);
  }

  return (
    <div className="flex flex-col gap-4">
      <Panel
        title="Schedule risk"
        actions={
          preview ? (
            <span className="rounded border border-border px-1.5 py-0.5 text-[11px] font-semibold uppercase text-muted">
              Illustrative
            </span>
          ) : undefined
        }
      >
        <p className="mb-3 text-xs text-muted">
          Values come from the deterministic backend Monte Carlo solver. The interface displays them as supplied and
          does not recompute percentiles or Liquidated Damages.
        </p>

        {forecasts.length === 0 ? (
          <EmptyState title="No schedule forecasts" note="This run has no lead-time forecasts to display." />
        ) : (
          <>
            <div style={{ width: "100%", height: 280 }} aria-label="P50, P80 and P95 delivery weeks per forecast">
              <ResponsiveContainer width="100%" height="100%">
                <BarChart data={chartData} margin={{ top: 8, right: 12, bottom: 8, left: 0 }}>
                  <CartesianGrid stroke="var(--border)" strokeDasharray="3 3" vertical={false} />
                  <XAxis
                    dataKey="label"
                    tick={tickStyle}
                    stroke="var(--border)"
                    tickLine={{ stroke: "var(--border)" }}
                    interval={0}
                  />
                  <YAxis
                    tick={tickStyle}
                    stroke="var(--border)"
                    tickLine={{ stroke: "var(--border)" }}
                    label={{
                      value: "Weeks",
                      angle: -90,
                      position: "insideLeft",
                      fill: "var(--muted)",
                      fontSize: 11,
                    }}
                  />
                  <Tooltip content={<ForecastTooltip />} cursor={{ fill: "var(--border)", opacity: 0.3 }} />
                  <Legend wrapperStyle={{ fontSize: 12, color: "var(--secondary)" }} />
                  <Bar dataKey="p50_weeks" name="P50" fill="var(--verdict-pass)" />
                  <Bar dataKey="p80_weeks" name="P80" fill="var(--verdict-alert)" />
                  <Bar dataKey="p95_weeks" name="P95" fill="var(--verdict-fail)" />
                </BarChart>
              </ResponsiveContainer>
            </div>
            <p className="mt-1 text-xs text-muted">◆ marks a zero-float critical-path milestone.</p>
          </>
        )}
      </Panel>

      {forecasts.length > 0 &&
        Array.from(groups.entries()).map(([vendor, list]) => (
          <Panel key={vendor} title={<span>Vendor: {vendor}</span>}>
            <div className="overflow-x-auto">
              <table className="num w-full text-left text-sm">
                <thead>
                  <tr className="border-b border-border text-xs text-muted">
                    <th className="py-1.5 pr-3 font-medium">Node</th>
                    <th className="py-1.5 pr-3 text-right font-medium">Slip probability</th>
                    <th className="py-1.5 pr-3 text-right font-medium">Expected P80 slip (days)</th>
                    <th className="py-1.5 pr-3 font-medium">Risk drivers</th>
                    <th className="py-1.5 text-right font-medium">Liquidated Damages exposure</th>
                  </tr>
                </thead>
                <tbody>
                  {list.map((f) => {
                    const node = nodeById.get(f.node_id);
                    return (
                      <tr key={f.node_id} className="border-b border-border align-top last:border-b-0">
                        <td className="py-2 pr-3">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="font-mono text-xs text-ink" title={f.node_id}>
                              {shortNode(f.node_id)}
                            </span>
                            {node?.is_critical_path && <CriticalBadge />}
                          </div>
                          {node && (
                            <div className="mt-0.5 text-xs text-muted">
                              {node.description}
                              {node.depends_on.length > 0 && <> · depends on: {node.depends_on.join(", ")}</>}
                            </div>
                          )}
                          <div className="font-mono text-[11px] text-muted">{f.node_id}</div>
                        </td>
                        <td className="py-2 pr-3 text-right">{fmtNum(f.slip_probability * 100)}%</td>
                        <td className="py-2 pr-3 text-right">
                          {fmtNum(f.expected_slip_days_p80)}
                          {f.expected_slip_days_p80 < 0 && <span className="text-muted"> (ahead of schedule)</span>}
                        </td>
                        <td className="py-2 pr-3">
                          {f.risk_drivers.length === 0 ? (
                            <span className="text-muted">None reported</span>
                          ) : (
                            <ul className="list-disc pl-4 text-xs text-secondary">
                              {f.risk_drivers.map((d, i) => (
                                <li key={i}>{d}</li>
                              ))}
                            </ul>
                          )}
                        </td>
                        <td
                          className="py-2 pl-3 text-right font-semibold text-ink"
                          style={{ borderLeft: "2px solid var(--verdict-alert)" }}
                        >
                          {usd.format(f.ld_exposure_usd)}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </Panel>
        ))}

      {forecasts.length > 0 && (
        <p className="text-xs text-muted">
          Liquidated Damages exposure is a separate delay-penalty figure and is not included in any cost total.
        </p>
      )}

      {/* OEM equivalents section (task 9.2) */}
      <EquivalentsSection equivalents={report?.equivalents ?? []} />
      {renderEquivalents?.()}
    </div>
  );
}
