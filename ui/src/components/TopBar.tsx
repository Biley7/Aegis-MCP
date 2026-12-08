import { useEffect, useState } from "react";
import { Database, Lock, Moon, Play, Sun, Unlock } from "lucide-react";
import Brand from "./Brand";
import Button from "./ui/Button";
import { useAppStore } from "../state/store";
import { toggleTheme } from "../lib/theme";
import { formatShortTimestamp, shortPackageLabel } from "../lib/format";
import type { AegisMode, LlmBackend, PackageOut } from "../types/contracts";

const PACKAGE_LABELS: Record<string, string> = {
  package_a_switchgear: "Package A: Project Hyperion — Div 26 Switchgear",
  package_b_chiller_ood: "Package B: Project Titan — Div 23 Chiller OOD",
};

/** Display label for a package; falls back to the API-supplied name. */
export function packageLabel(pkg: Pick<PackageOut, "package_id" | "name">): string {
  return PACKAGE_LABELS[pkg.package_id] ?? pkg.name;
}

export const MODE_OPTIONS: { value: AegisMode; label: string }[] = [
  { value: "airgapped", label: "Air-Gapped Local $0.00" },
  { value: "cloud", label: "Cloud Frontier" },
  { value: "hybrid_pareto", label: "Hybrid Pareto" },
];

export const BACKEND_OPTIONS: { value: LlmBackend; label: string }[] = [
  { value: "deterministic_test", label: "Deterministic Harness" },
  { value: "live", label: "Live Local/Cloud" },
];

export const LIVE_CONFIRM_TEXT =
  "A real model run will start if the backend can reach its model service.";

const SELECT_CLASS =
  "rounded-md border border-border bg-panel px-2 py-1.5 text-sm text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-accent disabled:cursor-not-allowed disabled:opacity-50";

interface FieldProps {
  label: string;
  children: React.ReactNode;
}

function Field({ label, children }: FieldProps) {
  return (
    <label className="flex flex-col gap-0.5 text-[11px] font-medium uppercase tracking-wide text-muted">
      {label}
      {children}
    </label>
  );
}

export interface TopBarProps {
  /** True while a pipeline request is in flight. */
  running: boolean;
  onRunAudit: () => void;
  /** Loads a persisted run by id. Must never start a pipeline. */
  onLoadRun: (runId: string) => void;
  onPackageChange: (packageId: string) => void;
}

export default function TopBar({ running, onRunAudit, onLoadRun, onPackageChange }: TopBarProps) {
  const { state, dispatch } = useAppStore();
  const [confirmLive, setConfirmLive] = useState(false);
  const isPreview = state.connection === "preview" || state.connection === "reconnecting";
  const canAct = state.connection === "live";
  const { selection } = state;

  useEffect(() => {
    if (!confirmLive) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setConfirmLive(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [confirmLive]);

  const strict = state.health?.airgap_strict ?? null;
  const runEnforced = state.currentRun?.value.airgap_enforced ?? null;
  const lockText =
    strict === null
      ? "Air-gap: not reported"
      : strict
        ? "Air-gap: strict"
        : "Air-gap: not strict";
  const runText =
    runEnforced === null ? null : runEnforced ? "run enforced" : "run not enforced";

  return (
    <header className="border-b border-border bg-panel">
      <div className="flex flex-wrap items-end gap-x-4 gap-y-3 px-6 py-3">
        <Brand className="mr-2 self-center" />

        <Field label="Package">
          <select
            className={`${SELECT_CLASS} min-w-[300px] max-w-[24rem]`}
            value={selection.packageId}
            disabled={running || state.packages.length === 0}
            onChange={(e) => onPackageChange(e.target.value)}
          >
            {state.packages.length === 0 && <option value="">No packages</option>}
            {state.packages.map(({ value }) => (
              <option key={value.package_id} value={value.package_id}>
                {packageLabel(value)}
              </option>
            ))}
          </select>
        </Field>

        <Field label="Mode">
          <select
            className={SELECT_CLASS}
            value={selection.mode}
            disabled={running}
            onChange={(e) => dispatch({ type: "SELECT_MODE", mode: e.target.value as AegisMode })}
          >
            {MODE_OPTIONS.map((o) => (
              <option key={o.value} value={o.value}>
                {o.label}
              </option>
            ))}
          </select>
        </Field>

        <Field label="Backend">
          <select
            className={SELECT_CLASS}
            value={selection.backend}
            disabled={running || !canAct}
            onChange={(e) => {
              const next = e.target.value as LlmBackend;
              if (next === "live") setConfirmLive(true);
              else dispatch({ type: "SELECT_BACKEND", backend: next });
            }}
          >
            {BACKEND_OPTIONS.map((o) => (
              <option key={o.value} value={o.value}>
                {o.label}
              </option>
            ))}
          </select>
        </Field>

        <div
          className="flex h-[34px] items-center gap-1.5 self-end text-sm text-secondary"
          title={`${lockText}${runText ? `; ${runText}` : ""}`}
          data-testid="airgap-indicator"
        >
          {strict ? (
            <Lock aria-hidden="true" size={16} style={{ color: "var(--verdict-pass)" }} />
          ) : (
            <Unlock aria-hidden="true" size={16} style={{ color: "var(--muted)" }} />
          )}
          <span>
            {lockText}
            {runText ? ` · ${runText}` : ""}
          </span>
        </div>

        <div className="ml-auto flex flex-wrap items-end gap-3">
          <Field label="Run history">
            <select
              className={`${SELECT_CLASS} max-w-[18rem]`}
              value={state.currentRun?.value.run_id ?? ""}
              disabled={running || state.history.length === 0}
              onChange={(e) => {
                if (e.target.value) onLoadRun(e.target.value);
              }}
            >
              <option value="">
                {state.history.length === 0 ? "No persisted runs" : `Select run (${state.history.length})`}
              </option>
              {state.history.map(({ value }) => (
                <option key={value.run_id} value={value.run_id}>
                  {`${formatShortTimestamp(value.created_at)} · ${shortPackageLabel(value.package_id)}`}
                </option>
              ))}
            </select>
          </Field>

          <Button
            variant="primary"
            onClick={onRunAudit}
            disabled={!canAct || running || !selection.packageId}
            title={isPreview ? "Disabled in preview: backend offline" : undefined}
          >
            <Play aria-hidden="true" size={14} />
            {running ? "Running…" : "Run Audit"}
          </Button>

          <Button onClick={() => dispatch({ type: "SET_PROVENANCE_OPEN", open: true })}>
            <Database aria-hidden="true" size={14} />
            Data &amp; Provenance
          </Button>

          <Button
            variant="ghost"
            aria-label={state.ui.theme === "dark" ? "Switch to light theme" : "Switch to dark theme"}
            onClick={() => dispatch({ type: "SET_THEME", theme: toggleTheme() })}
          >
            {state.ui.theme === "dark" ? (
              <Sun aria-hidden="true" size={16} />
            ) : (
              <Moon aria-hidden="true" size={16} />
            )}
          </Button>
        </div>
      </div>

      {confirmLive && (
        <div className="fixed inset-0 z-50 flex items-center justify-center" style={{ background: "rgba(9, 11, 16, 0.45)" }}>
          <div
            role="dialog"
            aria-modal="true"
            aria-labelledby="live-confirm-title"
            className="w-full max-w-md rounded-md border border-border bg-panel p-5 text-ink"
            style={{ boxShadow: "var(--shadow-drawer)" }}
          >
            <h2 id="live-confirm-title" className="text-base font-semibold">
              Use the Live backend?
            </h2>
            <p className="mt-2 text-sm text-secondary">{LIVE_CONFIRM_TEXT}</p>
            <div className="mt-4 flex justify-end gap-2">
              <Button onClick={() => setConfirmLive(false)}>Cancel</Button>
              <Button
                variant="primary"
                onClick={() => {
                  dispatch({ type: "SELECT_BACKEND", backend: "live" });
                  setConfirmLive(false);
                }}
              >
                Select Live backend
              </Button>
            </div>
          </div>
        </div>
      )}
    </header>
  );
}
