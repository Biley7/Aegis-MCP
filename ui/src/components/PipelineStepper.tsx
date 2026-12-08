import { AlertTriangle, CheckCircle2, Circle, Loader2, MinusCircle, XCircle } from "lucide-react";
import type { ReactNode } from "react";
import type { PipelineRunState, StageState, StageUiStatus } from "../hooks/usePipelineRun";
import type { RunDetailOut } from "../types/contracts";
import Panel from "./ui/Panel";
import VerdictBadge from "./ui/VerdictBadge";
import { humanizeStageSummary } from "../lib/format";

export type StepperViewId = "summary" | "bim" | "bids" | "schedule" | "hcail";

export interface PipelineStepperProps {
  stages: PipelineRunState["stages"];
  run: RunDetailOut | null;
  phase: PipelineRunState["phase"];
  onNavigate: (viewId: StepperViewId) => void;
  preview: boolean;
}

interface StageDef {
  id: string;
  label: string;
  view: StepperViewId;
}

const STAGES: readonly StageDef[] = [
  { id: "compliance", label: "BIM & Compliance", view: "bim" },
  { id: "bid_leveling", label: "Bid Leveling & CNP", view: "bids" },
  { id: "schedule_risk", label: "Schedule Risk & OEM", view: "schedule" },
  { id: "prequalification", label: "Vendor Prequalification", view: "hcail" },
  { id: "validator", label: "Citation Validator", view: "summary" },
  { id: "hcail_gate", label: "H-CAIL Gate", view: "hcail" },
];

const PENDING: StageState = {
  status: "pending",
  elapsedMs: null,
  verdictSummary: null,
  procurementStatus: null,
  reason: null,
};

/** Live stage state wins; a pending live stage falls back to the persisted run summary. */
function effectiveStage(id: string, stages: PipelineStepperProps["stages"], run: RunDetailOut | null): StageState {
  const live = stages[id] ?? PENDING;
  if (live.status !== "pending") return live;
  const persisted = run?.summary?.stages?.find((s) => s.stage === id);
  if (!persisted) return live;
  const status: StageUiStatus =
    persisted.status === "SUCCEEDED" ? "completed" : persisted.status === "SKIPPED" ? "skipped" : "failed";
  return {
    ...live,
    status,
    procurementStatus: persisted.procurement_status ?? null,
    reason: persisted.reason ?? persisted.error ?? null,
  };
}

const STATUS_LABEL: Record<StageUiStatus, string> = {
  pending: "Pending",
  running: "Running",
  completed: "Completed",
  failed: "Failed",
  skipped: "Failed",
};

function StatusIcon({ status }: { status: StageUiStatus }) {
  switch (status) {
    case "running":
      return <Loader2 size={16} className="animate-spin text-accent" aria-hidden="true" />;
    case "completed":
      return <CheckCircle2 size={16} className="text-secondary" aria-hidden="true" />;
    case "failed":
      return <XCircle size={16} className="text-secondary" aria-hidden="true" />;
    case "skipped":
      return <MinusCircle size={16} className="text-secondary" aria-hidden="true" />;
    default:
      return <Circle size={16} className="text-muted" aria-hidden="true" />;
  }
}

function formatElapsed(ms: number): string {
  return ms >= 1000 ? `${(ms / 1000).toFixed(2)} s` : `${Math.round(ms)} ms`;
}

function VerdictSummary({ summary }: { summary: NonNullable<StageState["verdictSummary"]> }) {
  const entries = Object.entries(summary).filter(([key]) => key.startsWith("verdict:"));
  const labels = humanizeStageSummary(summary);
  if (entries.length === 0 && labels.length === 0) return null;
  return (
    <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1">
      {entries.map(([key, value]) => (
        <span key={key} className="inline-flex items-center gap-1">
          <VerdictBadge verdict={key.slice("verdict:".length)} />
          <span className="num text-xs font-semibold text-ink">{String(value)}</span>
        </span>
      ))}
      {labels.map((label) => (
        <span key={label} className="num text-xs text-secondary">
          {label}
        </span>
      ))}
    </div>
  );
}

function phaseNote(phase: PipelineStepperProps["phase"]): ReactNode {
  switch (phase) {
    case "recovered":
      return "Recovered from persisted run";
    case "interrupted":
      return "Stream interrupted before completion. The run is not reported as completed.";
    case "cancelled":
      return "Run cancelled. Remaining stages did not complete.";
    case "error":
      return "Run ended with an error. Remaining stages did not complete.";
    default:
      return null;
  }
}

export default function PipelineStepper({ stages, run, phase, onNavigate, preview }: PipelineStepperProps) {
  const note = phaseNote(phase);
  const finished = phase === "completed" || phase === "recovered";
  const hasAny =
    phase !== "idle" || STAGES.some((s) => effectiveStage(s.id, stages, run).status !== "pending");

  return (
    <Panel
      title="Pipeline"
      actions={
        preview ? (
          <span className="rounded border border-border px-2 py-0.5 text-xs font-semibold tracking-wide text-muted">
            ILLUSTRATIVE
          </span>
        ) : undefined
      }
    >
      {note && (
        <div
          role="status"
          className="mb-3 flex items-start gap-2 rounded border border-border px-3 py-2 text-xs text-secondary"
        >
          <AlertTriangle size={14} className="mt-0.5 shrink-0 text-muted" aria-hidden="true" />
          <span>{note}</span>
        </div>
      )}
      <ol className="grid gap-3 sm:grid-cols-2 xl:grid-cols-6" aria-label="Pipeline stages">
        {STAGES.map((def, idx) => {
          const st = effectiveStage(def.id, stages, run);
          const running = st.status === "running";
          return (
            <li key={def.id}>
              <button
                type="button"
                onClick={() => onNavigate(def.view)}
                aria-current={running ? "step" : undefined}
                className={`flex h-full w-full flex-col items-start justify-start rounded-md border bg-panel p-3 text-left hover:bg-canvas focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 ${
                  running ? "border-accent" : "border-border"
                }`}
                style={running ? { boxShadow: "inset 3px 0 0 var(--accent)" } : undefined}
              >
                <div className="flex w-full items-center justify-between gap-2">
                  <span className="num text-xs text-muted">{idx + 1}</span>
                  <StatusIcon status={st.status} />
                </div>
                <div className="mt-1 text-sm font-semibold text-ink">{def.label}</div>
                <div className={`mt-0.5 text-xs ${running ? "font-semibold text-accent" : "text-secondary"}`}>
                  {STATUS_LABEL[st.status]}
                  {running ? " now" : ""}
                  {st.status === "skipped" ? " (skipped)" : ""}
                </div>
                {st.elapsedMs !== null && (
                  <div className="num mt-1 text-xs text-muted">{formatElapsed(st.elapsedMs)}</div>
                )}
                {st.verdictSummary && <VerdictSummary summary={st.verdictSummary} />}
                {st.procurementStatus && (
                  <div className="mt-1 text-xs text-muted">
                    Procurement: <span className="mono">{st.procurementStatus}</span>
                  </div>
                )}
                {(st.status === "failed" || st.status === "skipped") && st.reason && (
                  <div className="mt-1 text-xs text-secondary">{st.reason}</div>
                )}
              </button>
            </li>
          );
        })}
      </ol>
      {!hasAny && <p className="mt-3 text-xs text-muted">No run yet. All stages are pending.</p>}
      {finished && !note && <p className="mt-3 text-xs text-muted">Pipeline run finished.</p>}
    </Panel>
  );
}
