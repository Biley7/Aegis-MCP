import type { ReactNode } from "react";
import { useAppState } from "../state/store";
import { formatLatencyMs, formatUsd, titleCase } from "../lib/format";

export const NOT_REPORTED = "not reported";

interface ItemProps {
  label: string;
  children: ReactNode;
  note?: string;
}

function Item({ label, children, note }: ItemProps) {
  return (
    <div className="flex min-w-0 flex-col gap-0.5">
      <dt className="text-[11px] font-medium uppercase tracking-wide text-muted">{label}</dt>
      <dd className="text-sm text-ink">
        {children}
        {note && <span className="ml-1 text-[11px] text-muted">({note})</span>}
      </dd>
    </div>
  );
}

function absent(): ReactNode {
  return <span className="text-muted">{NOT_REPORTED}</span>;
}

/** Telemetry values come only from the loaded run and health response. Nothing is computed here. */
export default function TelemetryStrip() {
  const state = useAppState();
  const tagged = state.currentRun;
  const run = tagged?.value ?? null;
  const isPreviewData = tagged?.source === "preview";
  const pipeline = run?.summary?.telemetry?.pipeline;

  const models = pipeline?.models_used;
  const latency =
    typeof pipeline?.latency_ms === "number"
      ? pipeline.latency_ms
      : typeof run?.latency_ms === "number"
        ? run.latency_ms
        : null;
  const cost = typeof run?.cost_usd === "number" ? run.cost_usd : null;
  const provenanceCount =
    typeof run?.summary?.provenance_count === "number" ? run.summary.provenance_count : null;
  // Only a figure read from a live Backend_API run is shown; preview fixtures never supply one.
  const hallucination =
    tagged?.source === "live" && typeof tagged.value.hallucination_count === "number"
      ? tagged.value.hallucination_count
      : null;

  return (
    <div className="border-b border-border bg-canvas px-6 py-2.5" data-testid="telemetry-strip">
      <dl className="flex flex-wrap items-start gap-x-8 gap-y-2">
        {isPreviewData && (
          <div className="self-center">
            <span
              className="mono border border-border px-1.5 py-0.5 text-[11px] font-semibold tracking-wide text-muted"
              title="Fixture data, not a real run"
            >
              ILLUSTRATIVE
            </span>
          </div>
        )}
        <Item label="Mode">{run?.mode ? <span className="mono">{run.mode}</span> : absent()}</Item>
        <Item label="Air-gap">
          {typeof run?.airgap_enforced === "boolean"
            ? run.airgap_enforced
              ? "enforced"
              : "not enforced"
            : absent()}
        </Item>
        <Item label="Models used">
          {Array.isArray(models) && models.length > 0 ? (
            <span className="mono">{models.join(", ")}</span>
          ) : (
            absent()
          )}
        </Item>
        <Item label="Latency">
          {latency !== null ? <span className="num tabular-nums">{formatLatencyMs(latency)}</span> : absent()}
        </Item>
        <Item label="Cost">
          {cost !== null ? (
            <span className="num tabular-nums">
              {formatUsd(cost)}
              {run?.cost_status ? (
                <span className="ml-1 text-muted">
                  {run.cost_status === "zero_local" ? "Local Air-Gap" : titleCase(run.cost_status)}
                </span>
              ) : null}
            </span>
          ) : (
            absent()
          )}
        </Item>
        <Item label="Citations">
          {provenanceCount !== null ? <span className="num tabular-nums">{provenanceCount}</span> : absent()}
        </Item>
        <Item label="Hallucinations" note={hallucination !== null ? "validator-measured" : undefined}>
          {hallucination !== null ? <span className="num tabular-nums">{hallucination}</span> : absent()}
        </Item>
        <Item label="Gate">
          {run?.gate_status ? <span>{titleCase(run.gate_status)}</span> : absent()}
        </Item>
      </dl>
    </div>
  );
}
