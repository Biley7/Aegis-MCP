import { useMemo, useState } from "react";
import {
  Bar,
  BarChart,
  CartesianGrid,
  Legend,
  ResponsiveContainer,
  Scatter,
  ScatterChart,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import type {
  BenchmarkProfile,
  BenchmarksAvailable,
  BenchmarksResponse,
  ParetoScope,
  ProfileScope,
} from "../types/contracts";
import Banner from "./ui/Banner";
import EmptyState from "./ui/EmptyState";
import Mono from "./ui/Mono";
import Panel from "./ui/Panel";

interface ParetoBenchmarkViewProps {
  benchmarks: BenchmarksResponse | null;
  loading: boolean;
  error: string | null;
  preview: boolean;
}

const AGGREGATE = "aggregate";
const CLOUD_IDS = new Set(["aegis_cloud_frontier", "aegis_hybrid_pareto"]);

/** Series identity colors. Chosen to be distinct from the five verdict colors. */
const SERIES_COLORS = ["#2563EB", "#7C3AED", "#0891B2", "#BE185D", "#65A30D", "#475569"];

const PROFILE_COLORS: Record<string, string> = {
  naive_single_prompt: "#64748B",
  aegis_airgapped_local: "#059669",
  aegis_cloud_frontier: "#1D4ED8",
  aegis_hybrid_pareto: "#D97706",
};

const tickStyle = { fill: "var(--muted)", fontSize: 11, fontVariantNumeric: "tabular-nums" as const };

const fmtFixed = (n: number, d: number) =>
  n.toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
const fmtAcc = (n: number) => fmtFixed(n, 4);
const fmtUsd = (n: number) => `$${fmtFixed(n, 4)}`;
const fmtMs = (n: number) => `${n.toLocaleString("en-US", { maximumFractionDigits: 0 })} ms`;

function isExecuted(p: BenchmarkProfile): boolean {
  return p.status !== "skipped" && p.aggregate !== null;
}

function IllustrativeTag() {
  return (
    <span className="rounded border border-border px-1.5 py-0.5 text-[11px] font-semibold uppercase text-muted">
      Illustrative
    </span>
  );
}

function Chip({ children, title }: { children: string; title?: string }) {
  return (
    <span
      className="inline-flex items-center rounded border border-border px-1.5 py-0.5 text-[11px] font-medium text-secondary"
      title={title}
    >
      {children}
    </span>
  );
}

function basisLabel(basis: string | null): string {
  if (basis === "modeled") return "modeled, not measured";
  return basis ?? "not reported";
}

function disclosureTitle(b: BenchmarksAvailable): string {
  if (b.execution_backend === "deterministic_test") return "Deterministic Harness Verification";
  if (b.execution_backend === "live") {
    const cloud = b.profiles.some((p) => isExecuted(p) && CLOUD_IDS.has(p.profile_id));
    return cloud ? "Live Cloud Model Execution" : "Live Local Model Execution";
  }
  return `Benchmark backend: ${b.execution_backend}`;
}

function paretoStatus(profileId: string, scope: ParetoScope | undefined): string {
  if (!scope) return "not reported";
  if (scope.optimal.includes(profileId)) return "optimal";
  const dom = scope.dominated[profileId];
  if (dom) return `dominated by ${dom.join(", ")}`;
  const ex = scope.excluded[profileId];
  if (ex !== undefined) return `excluded: ${ex}`;
  return "not reported";
}

interface ScatterPoint {
  profile_id: string;
  cost: number;
  accuracy: number;
}

function PointTooltip({ active, payload }: { active?: boolean; payload?: Array<{ payload: ScatterPoint }> }) {
  if (!active || !payload || payload.length === 0) return null;
  const first = payload[0];
  if (!first) return null;
  const d = first.payload;
  return (
    <div
      className="num rounded-md border border-border bg-panel px-3 py-2 text-xs text-ink"
      style={{ boxShadow: "var(--shadow-panel)" }}
    >
      <div className="font-mono font-semibold">{d.profile_id}</div>
      <div>Cost: {fmtUsd(d.cost)}</div>
      <div>Union accuracy: {fmtAcc(d.accuracy)}</div>
    </div>
  );
}

function Loaded({ b, preview }: { b: BenchmarksAvailable; preview: boolean }) {
  const [scopeId, setScopeId] = useState<string>(AGGREGATE);

  const executed = b.profiles.filter(isExecuted);
  const skipped = b.profiles.filter((p) => !isExecuted(p));
  const colorOf = (id: string) => {
    const known = PROFILE_COLORS[id];
    if (known) return known;
    const i = b.profiles.findIndex((p) => p.profile_id === id);
    return SERIES_COLORS[(i < 0 ? 0 : i) % SERIES_COLORS.length] ?? "#475569";
  };

  const xKeys = [...b.packages, AGGREGATE];

  const barData = useMemo(
    () =>
      xKeys.map((pkg) => {
        const row: Record<string, string | number> = { package: pkg };
        for (const m of b.metrics) {
          if (m.package_id === pkg && executed.some((p) => p.profile_id === m.profile_id)) {
            row[m.profile_id] = m.metrics.union_accuracy;
          }
        }
        return row;
      }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [b],
  );

  const optimal = b.pareto_frontier.aggregate.optimal;
  const points: ScatterPoint[] = executed.flatMap((p) =>
    p.aggregate
      ? [
          {
            profile_id: p.profile_id,
            cost: p.aggregate.metrics.avg_cost_usd,
            accuracy: p.aggregate.metrics.union_accuracy,
          },
        ]
      : [],
  );
  const optimalPts = points.filter((pt) => optimal.includes(pt.profile_id));
  const otherPts = points.filter((pt) => !optimal.includes(pt.profile_id));

  const allModeled = executed.some((p) => p.cost_basis === "modeled");
  const costAxis = allModeled ? "Modeled cost (USD)" : "Measured cost";

  const scopeOf = (p: BenchmarkProfile): ProfileScope | null =>
    scopeId === AGGREGATE ? p.aggregate : (p.per_package[scopeId] ?? null);
  const paretoScope: ParetoScope | undefined =
    scopeId === AGGREGATE ? b.pareto_frontier.aggregate : b.pareto_frontier.per_package[scopeId];

  const deterministic = b.execution_backend === "deterministic_test";
  const dimensions = Array.from(
    new Set(
      executed.flatMap((p) => {
        const s = scopeOf(p);
        return s ? Object.keys(s.per_dimension_breakdown.per_dimension) : [];
      }),
    ),
  );

  return (
    <div className="flex flex-col gap-4">
      <Banner variant={deterministic ? "warn" : "info"} title={disclosureTitle(b)}>
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs">
          <span>
            Generated: <span className="num">{b.generated_at}</span>
          </span>
          <span>
            Results digest: <Mono title={b.results_digest}>{b.results_digest.slice(0, 12)}…</Mono>
          </span>
        </div>
        {deterministic && (
          <p className="mt-1 text-xs">
            aegis_* profiles score identically by construction; this verifies the harness, not model quality
          </p>
        )}
      </Banner>

      <Panel title="Union accuracy and cost" actions={preview ? <IllustrativeTag /> : undefined}>
        <div className="grid gap-4 lg:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_16rem]">
          <div>
            <h3 className="mb-1 text-xs font-semibold text-secondary">Union accuracy by package</h3>
            {executed.length === 0 ? (
              <EmptyState title="No executed profiles" />
            ) : (
              <div style={{ width: "100%", height: 280 }} aria-label="Union accuracy by package and aggregate">
                <ResponsiveContainer width="100%" height="100%">
                  <BarChart data={barData} margin={{ top: 8, right: 12, bottom: 8, left: 0 }}>
                    <CartesianGrid stroke="var(--border)" strokeDasharray="3 3" vertical={false} />
                    <XAxis dataKey="package" tick={tickStyle} stroke="var(--border)" interval={0} />
                    <YAxis
                      domain={[0, 1]}
                      tick={tickStyle}
                      stroke="var(--border)"
                      label={{
                        value: "Union accuracy",
                        angle: -90,
                        position: "insideLeft",
                        fill: "var(--muted)",
                        fontSize: 11,
                      }}
                    />
                    <Tooltip
                      contentStyle={{ background: "var(--panel)", border: "1px solid var(--border)", fontSize: 12 }}
                      formatter={(v: unknown) => (typeof v === "number" ? fmtAcc(v) : String(v))}
                    />
                    <Legend wrapperStyle={{ fontSize: 11, color: "var(--secondary)" }} />
                    {executed.map((p) => (
                      <Bar key={p.profile_id} dataKey={p.profile_id} name={p.profile_id} fill={colorOf(p.profile_id)} />
                    ))}
                  </BarChart>
                </ResponsiveContainer>
              </div>
            )}
          </div>

          <div>
            <h3 className="mb-1 text-xs font-semibold text-secondary">Cost vs union accuracy (aggregate)</h3>
            {points.length === 0 ? (
              <EmptyState title="No executed profiles" />
            ) : (
              <div style={{ width: "100%", height: 280 }} aria-label="Scatter of cost against union accuracy">
                <ResponsiveContainer width="100%" height="100%">
                  <ScatterChart margin={{ top: 8, right: 16, bottom: 28, left: 0 }}>
                    <CartesianGrid stroke="var(--border)" strokeDasharray="3 3" />
                    <XAxis
                      type="number"
                      dataKey="cost"
                      name="Cost"
                      tick={tickStyle}
                      stroke="var(--border)"
                      label={{ value: costAxis, position: "insideBottom", offset: -16, fill: "var(--muted)", fontSize: 11 }}
                    />
                    <YAxis
                      type="number"
                      dataKey="accuracy"
                      name="Union accuracy"
                      domain={[0, 1]}
                      tick={tickStyle}
                      stroke="var(--border)"
                      label={{
                        value: "Union accuracy",
                        angle: -90,
                        position: "insideLeft",
                        fill: "var(--muted)",
                        fontSize: 11,
                      }}
                    />
                    <Tooltip content={<PointTooltip />} cursor={{ strokeDasharray: "3 3" }} />
                    <Legend verticalAlign="top" height={24} wrapperStyle={{ fontSize: 11, color: "var(--secondary)" }} />
                    <Scatter name="Pareto-optimal (diamond)" data={optimalPts} shape="diamond" fill="var(--ink)" />
                    <Scatter name="Not optimal (circle)" data={otherPts} shape="circle" fill="var(--muted)" />
                  </ScatterChart>
                </ResponsiveContainer>
              </div>
            )}
          </div>

          <aside className="rounded-md border border-border p-3 text-xs text-secondary">
            <div className="mb-1 font-semibold text-ink">Benchmark notice</div>
            <p>{b.benchmark_notice}</p>
          </aside>
        </div>
      </Panel>

      <Panel title="Profile comparison" actions={preview ? <IllustrativeTag /> : undefined}>
        <div role="tablist" aria-label="Benchmark scope" className="mb-3 flex flex-wrap gap-2">
          {[...b.packages, AGGREGATE].map((id) => (
            <button
              key={id}
              role="tab"
              type="button"
              aria-selected={scopeId === id}
              onClick={() => setScopeId(id)}
              className={`rounded border px-2.5 py-1 text-xs font-medium ${
                scopeId === id ? "border-ink bg-canvas text-ink" : "border-border text-secondary"
              }`}
            >
              {id}
            </button>
          ))}
        </div>

        <div className="overflow-x-auto">
          <table className="num w-full text-left text-sm">
            <thead>
              <tr className="border-b border-border text-xs text-muted">
                <th className="py-1.5 pr-3 font-medium">Profile</th>
                <th className="py-1.5 pr-3 text-right font-medium">Union accuracy</th>
                <th className="py-1.5 pr-3 text-right font-medium">Avg cost (USD)</th>
                <th className="py-1.5 pr-3 text-right font-medium">Avg latency</th>
                <th className="py-1.5 pr-3 text-right font-medium">Hallucination rate</th>
                <th className="py-1.5 pr-3 font-medium">Pareto status</th>
                <th className="py-1.5 pr-3 font-medium">Backend</th>
                <th className="py-1.5 font-medium">Basis</th>
              </tr>
            </thead>
            <tbody>
              {executed.map((p) => {
                const s = scopeOf(p);
                if (!s) {
                  return (
                    <tr key={p.profile_id} className="border-b border-border">
                      <td className="py-2 pr-3 font-mono text-xs">{p.profile_id}</td>
                      <td colSpan={7} className="py-2 text-muted">
                        No results for this scope.
                      </td>
                    </tr>
                  );
                }
                const notMeasured =
                  p.profile_id === "naive_single_prompt" || s.hallucination.rate_basis.startsWith("not_applicable");
                return (
                  <tr key={p.profile_id} className="border-b border-border align-top last:border-b-0">
                    <td className="py-2 pr-3">
                      <div className="font-mono text-xs text-ink">{p.profile_id}</div>
                      <div className="text-xs text-muted">{p.description}</div>
                    </td>
                    <td className="py-2 pr-3 text-right">{fmtAcc(s.metrics.union_accuracy)}</td>
                    <td className="py-2 pr-3 text-right">{fmtUsd(s.metrics.avg_cost_usd)}</td>
                    <td className="whitespace-nowrap py-2 pr-3 text-right">{fmtMs(s.metrics.avg_latency_ms)}</td>
                    <td className="py-2 pr-3 text-right">
                      {notMeasured ? (
                        <span className="text-muted" title={s.hallucination.rate_basis}>
                          not measured
                        </span>
                      ) : (
                        fmtAcc(s.hallucination.rate)
                      )}
                    </td>
                    <td className="py-2 pr-3 text-xs">{paretoStatus(p.profile_id, paretoScope)}</td>
                    <td className="py-2 pr-3 text-xs">{p.execution_backend}</td>
                    <td className="py-2">
                      <div className="flex flex-wrap gap-1">
                        <Chip title="cost_basis">{`cost: ${basisLabel(p.cost_basis)}`}</Chip>
                        <Chip title="latency_basis">{`latency: ${basisLabel(p.latency_basis)}`}</Chip>
                      </div>
                    </td>
                  </tr>
                );
              })}
              {skipped.map((p) => (
                <tr key={p.profile_id} className="border-b border-border align-top last:border-b-0">
                  <td className="py-2 pr-3">
                    <div className="font-mono text-xs text-ink">{p.profile_id}</div>
                    <div className="text-xs text-muted">{p.description}</div>
                  </td>
                  <td colSpan={5} className="py-2 pr-3 text-sm text-secondary">
                    Skipped: {p.skipped_reason ?? "no reason reported"}
                  </td>
                  <td className="py-2 pr-3 text-xs">{p.execution_backend}</td>
                  <td className="py-2 text-xs text-muted">excluded from charts</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>

        {dimensions.length > 0 && (
          <div className="mt-4 overflow-x-auto">
            <h3 className="mb-1 text-xs font-semibold text-secondary">Per-dimension accuracy ({scopeId})</h3>
            <table className="num w-full text-left text-sm">
              <thead>
                <tr className="border-b border-border text-xs text-muted">
                  <th className="py-1.5 pr-3 font-medium">Profile</th>
                  {dimensions.map((d) => (
                    <th key={d} className="py-1.5 pr-3 text-right font-medium">
                      {d}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {executed.map((p) => {
                  const s = scopeOf(p);
                  return (
                    <tr key={p.profile_id} className="border-b border-border last:border-b-0">
                      <td className="py-1.5 pr-3 font-mono text-xs">{p.profile_id}</td>
                      {dimensions.map((d) => {
                        const score = s?.per_dimension_breakdown.per_dimension[d];
                        return (
                          <td key={d} className="py-1.5 pr-3 text-right">
                            {score ? (
                              <>
                                {fmtAcc(score.accuracy)}
                                {score.vacuous && <span className="text-muted"> (vacuous)</span>}
                              </>
                            ) : (
                              <span className="text-muted">not reported</span>
                            )}
                          </td>
                        );
                      })}
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </Panel>
    </div>
  );
}

export default function ParetoBenchmarkView({ benchmarks, loading, error, preview }: ParetoBenchmarkViewProps) {
  if (error) {
    return (
      <Banner variant="error" title="Benchmarks could not be loaded">
        {error}
      </Banner>
    );
  }
  if (loading) {
    return <EmptyState title="Loading benchmarks…" />;
  }
  if (benchmarks === null) {
    return <EmptyState title="No benchmark data" note="Benchmark results have not been loaded." />;
  }
  if (!benchmarks.available) {
    return <EmptyState title="Benchmark results unavailable" note={benchmarks.note} />;
  }
  return <Loaded b={benchmarks} preview={preview} />;
}
