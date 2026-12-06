import { useState } from "react";
import type { ReactNode } from "react";
import type {
  CnpClarificationTrace,
  CnpMessage,
  PriceStatus,
  QuoteLineItem,
  RunDetailOut,
  VendorLeveledBid,
} from "../types/contracts";
import { formatUsd } from "../lib/format";
import CitationPopover from "./CitationPopover";
import Button from "./ui/Button";
import Drawer from "./ui/Drawer";
import EmptyState from "./ui/EmptyState";
import Mono from "./ui/Mono";
import Panel from "./ui/Panel";

interface BidLevelingMatrixProps {
  run: RunDetailOut;
  preview: boolean;
  onOpenCnp?: (vendorId: string, lineId: string) => void;
  renderCnp?: (trace: CnpClarificationTrace) => ReactNode;
}

const STATUS_LABEL: Record<PriceStatus, string> = {
  PRICED: "PRICED",
  INCLUDED_ZERO: "INCLUDED_ZERO",
  BLANK_MISSING: "BLANK_MISSING",
  FOOTNOTE_EXCLUDED: "FOOTNOTE_EXCLUDED",
  AMBIGUOUS_TBD: "AMBIGUOUS_TBD",
};

/** Amber for exclusion/ambiguity states, neutral otherwise. Never red/green. */
function isFlagged(status: PriceStatus): boolean {
  return status === "BLANK_MISSING" || status === "FOOTNOTE_EXCLUDED" || status === "AMBIGUOUS_TBD";
}

function StatusChip({ status }: { status: PriceStatus }) {
  const flagged = isFlagged(status);
  return (
    <span
      className={`mono inline-block rounded border px-1.5 py-0.5 text-[11px] font-semibold ${
        flagged ? "" : "border-border text-secondary"
      } ${status === "AMBIGUOUS_TBD" ? "border-dashed" : ""}`}
      style={flagged ? { color: "var(--verdict-alert)", borderColor: "var(--verdict-alert)" } : undefined}
      data-price-status={status}
    >
      {STATUS_LABEL[status] ?? status}
    </span>
  );
}

function money(value: number | null): string {
  return value === null ? "—" : formatUsd(value);
}

function qty(value: number | null | undefined): string {
  return typeof value === "number" ? value.toLocaleString("en-US") : "—";
}

const TOTALS: { key: keyof VendorLeveledBid; label: string }[] = [
  { key: "base_quoted_total_usd", label: "Base quoted total" },
  { key: "plug_cost_total_usd", label: "Plug cost total" },
  { key: "revision_adjustment_total_usd", label: "BIM Rev B revision adjustment" },
  { key: "true_landed_cost_usd", label: "True landed cost" },
];

function QuoteLines({
  vendor,
  onOpen,
  traceLines,
}: {
  vendor: VendorLeveledBid;
  onOpen: (lineId: string) => void;
  traceLines: Set<string>;
}) {
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-left text-xs">
        <thead className="text-muted">
          <tr className="border-b border-border">
            <th className="py-1.5 pr-3 font-medium">Line</th>
            <th className="py-1.5 pr-3 font-medium">Description</th>
            <th className="py-1.5 pr-3 text-right font-medium">Qty (raw)</th>
            <th className="py-1.5 pr-3 text-right font-medium">Unit price</th>
            <th className="py-1.5 pr-3 text-right font-medium">Extended (as supplied)</th>
            <th className="py-1.5 pr-3 font-medium">Price status</th>
            <th className="py-1.5 font-medium">Source</th>
          </tr>
        </thead>
        <tbody>
          {vendor.line_items.map((li: QuoteLineItem) => (
            <tr key={li.line_id} className="border-b border-border align-top last:border-b-0">
              <td className="py-1.5 pr-3">
                <Mono>{li.line_id}</Mono>
              </td>
              <td className="py-1.5 pr-3 text-ink">
                {li.description}
                {li.footnote_text && (
                  <div className="mt-1 text-muted">Footnote: {li.footnote_text}</div>
                )}
                {li.cwicr_id && (
                  <div className="mt-1 text-muted">
                    Line CWICR: <Mono>{li.cwicr_id}</Mono>
                  </div>
                )}
                {li.normalized_quantity !== null && (
                  <div className="mt-1 text-muted">
                    Normalized: <span className="num">{qty(li.normalized_quantity)}</span>
                    {li.normalized_unit ? ` ${li.normalized_unit}` : ""}
                  </div>
                )}
              </td>
              <td className="num py-1.5 pr-3 text-right">
                {qty(li.raw_quantity)} {li.raw_unit}
              </td>
              <td className="num py-1.5 pr-3 text-right">{money(li.unit_price)}</td>
              <td className="num py-1.5 pr-3 text-right">{money(li.extended_amount)}</td>
              <td className="py-1.5 pr-3">
                <StatusChip status={li.price_status} />
              </td>
              <td className="py-1.5">
                <div className="flex flex-col items-start gap-1">
                  <CitationPopover citation={li.citation} label="Quote citation" />
                  {traceLines.has(li.line_id) && (
                    <Button variant="secondary" onClick={() => onOpen(li.line_id)}>
                      CNP clarification
                    </Button>
                  )}
                </div>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

const KNOWN_PAYLOAD_KEYS = [
  "clarification_text",
  "vendor_cell_text",
  "request",
  "disclosure_level",
  "clarification_text_source",
];

function fmtValue(v: unknown): string {
  if (typeof v === "string") return v;
  if (v === null || v === undefined) return String(v);
  if (typeof v === "object") return JSON.stringify(v, null, 2);
  return String(v);
}

function orderedMessages(messages: CnpMessage[]): CnpMessage[] {
  return [...messages].sort((a, b) =>
    a.round_no !== b.round_no ? a.round_no - b.round_no : String(a.timestamp).localeCompare(String(b.timestamp)),
  );
}

function MessageCard({ m }: { m: CnpMessage }) {
  const payload = (m.payload ?? {}) as Record<string, unknown>;
  const known = KNOWN_PAYLOAD_KEYS.filter((k) => k in payload);
  const unknown = Object.keys(payload).filter((k) => !KNOWN_PAYLOAD_KEYS.includes(k));
  return (
    <li className="rounded-md border border-border p-3 text-xs" data-message-type={m.message_type}>
      <div className="mb-2 flex flex-wrap items-center gap-x-3 gap-y-1">
        <span className="mono font-semibold text-ink">{m.message_type}</span>
        <span className="text-muted">
          round <span className="num">{m.round_no}</span>
        </span>
        <span className="mono text-muted">{m.timestamp}</span>
      </div>
      {known.length > 0 && (
        <dl className="space-y-1.5">
          {known.map((k) => (
            <div key={k}>
              <dt className="mono text-muted">{k}</dt>
              <dd className="whitespace-pre-wrap break-words text-ink">{fmtValue(payload[k])}</dd>
            </div>
          ))}
        </dl>
      )}
      {unknown.length > 0 && (
        <details className="mt-2">
          <summary className="cursor-pointer text-secondary">Other payload fields ({unknown.length})</summary>
          <dl className="mt-1 space-y-1.5">
            {unknown.map((k) => (
              <div key={k}>
                <dt className="mono text-muted">{k}</dt>
                <dd className="mono whitespace-pre-wrap break-words text-ink">{fmtValue(payload[k])}</dd>
              </div>
            ))}
          </dl>
        </details>
      )}
      {known.length === 0 && unknown.length === 0 && <span className="text-muted">Empty payload</span>}
    </li>
  );
}

function CnpDrawerBody({ vendor, trace }: { vendor: VendorLeveledBid; trace: CnpClarificationTrace }) {
  const msgs = orderedMessages(trace.messages ?? []);
  const line = vendor.line_items.find((li) => li.line_id === trace.line_id);
  return (
    <div className="space-y-5">
      <section aria-label="CNP negotiation">
        <h3 className="mb-2 text-xs font-semibold uppercase tracking-wide text-secondary">
          Negotiation: cfp → propose → refine
        </h3>
        {msgs.length === 0 ? (
          <EmptyState title="No messages in this trace" />
        ) : (
          <ol className="space-y-2">
            {msgs.map((m, i) => (
              <MessageCard key={`${m.round_no}-${m.message_type}-${m.timestamp}-${i}`} m={m} />
            ))}
          </ol>
        )}
      </section>

      <section aria-label="CNP termination" className="text-xs">
        <h3 className="mb-1 font-semibold uppercase tracking-wide text-secondary">Termination</h3>
        <div className="text-ink">
          terminated: <span className="mono font-semibold">{String(trace.terminated)}</span>
          {" · "}
          termination_reason: <span className="mono font-semibold">{trace.termination_reason}</span>
        </div>
      </section>

      <section aria-label="Post-clarification reconciliation" className="rounded-md border border-border p-3 text-xs">
        <h3 className="mb-1 font-semibold uppercase tracking-wide text-secondary">
          Post-clarification reconciliation
        </h3>
        <p className="mb-2 text-muted">
          The original vendor quote and the backend calculations are separate. Values below are shown as
          supplied; nothing is recomputed in the UI.
        </p>
        <div className="mb-3">
          <div className="mb-1 text-muted">Original vendor quote, line {trace.line_id}</div>
          {line ? (
            <dl className="grid grid-cols-3 gap-x-4 gap-y-1">
              <div>
                <dt className="text-muted">Price status</dt>
                <dd>
                  <StatusChip status={line.price_status} />
                </dd>
              </div>
              <div>
                <dt className="text-muted">Unit price</dt>
                <dd className="num text-ink">{money(line.unit_price)}</dd>
              </div>
              <div>
                <dt className="text-muted">Extended (as supplied)</dt>
                <dd className="num text-ink">{money(line.extended_amount)}</dd>
              </div>
            </dl>
          ) : (
            <span className="text-muted">Line not found in vendor quote.</span>
          )}
        </div>
        <div>
          <div className="mb-1 text-muted">Backend-calculated totals, vendor {vendor.vendor_id}</div>
          <dl className="grid grid-cols-2 gap-x-4 gap-y-2">
            {TOTALS.map((t) => (
              <div key={t.key}>
                <dt className="text-muted">{t.label}</dt>
                <dd className="num text-sm font-semibold text-ink">{formatUsd(vendor[t.key] as number)}</dd>
              </div>
            ))}
          </dl>
        </div>
      </section>
    </div>
  );
}

function VendorBlock({
  vendor,
  gate,
  onOpenCnp,
  renderCnp,
}: {
  vendor: VendorLeveledBid;
  gate: { decision: string; reasons: string[] } | undefined;
  onOpenCnp?: (vendorId: string, lineId: string) => void;
  renderCnp?: (trace: CnpClarificationTrace) => ReactNode;
}) {
  const traces = vendor.clarification_traces ?? [];
  const traceLines = new Set(traces.map((t) => t.line_id));
  const [openLine, setOpenLine] = useState<string | null>(null);
  const activeTrace = openLine === null ? undefined : traces.find((t) => t.line_id === openLine);
  const handleOpen = (lineId: string) => {
    setOpenLine(lineId);
    onOpenCnp?.(vendor.vendor_id, lineId);
  };

  return (
    <Panel
      title={
        <span>
          Vendor <Mono>{vendor.vendor_id}</Mono>
        </span>
      }
    >
      <div className="space-y-5">
        <section aria-label="Original vendor quote">
          <h3 className="mb-2 text-xs font-semibold uppercase tracking-wide text-secondary">
            Original vendor quote
          </h3>
          {vendor.line_items.length === 0 ? (
            <EmptyState title="No quote lines" />
          ) : (
            <QuoteLines vendor={vendor} onOpen={handleOpen} traceLines={traceLines} />
          )}
        </section>

        <section
          aria-label="Backend-calculated adjustments"
          className="rounded-md border border-border p-3"
        >
          <h3 className="mb-1 text-xs font-semibold uppercase tracking-wide text-secondary">
            Backend-calculated adjustments
          </h3>
          <p className="mb-2 text-xs text-muted">
            Computed by the backend, not vendor-supplied. CWICR ids (AEGIS-CWICR-*) are derived planning
            rates, not official CWICR codes or quotations.
          </p>
          {vendor.plug_adjustments.length === 0 ? (
            <p className="mb-3 text-xs text-muted">No plug adjustments.</p>
          ) : (
            <div className="mb-3 overflow-x-auto">
              <table className="w-full text-left text-xs">
                <thead className="text-muted">
                  <tr className="border-b border-border">
                    <th className="py-1.5 pr-3 font-medium">Line</th>
                    <th className="py-1.5 pr-3 font-medium">Reason</th>
                    <th className="py-1.5 pr-3 text-right font-medium">Plug amount</th>
                    <th className="py-1.5 pr-3 font-medium">Derived planning rate id</th>
                    <th className="py-1.5 font-medium">Source</th>
                  </tr>
                </thead>
                <tbody>
                  {vendor.plug_adjustments.map((p, i) => (
                    <tr key={`${p.line_id}-${i}`} className="border-b border-border last:border-b-0">
                      <td className="py-1.5 pr-3">
                        <Mono>{p.line_id}</Mono>
                      </td>
                      <td className="mono py-1.5 pr-3">{p.reason}</td>
                      <td className="num py-1.5 pr-3 text-right">{formatUsd(p.plug_amount_usd)}</td>
                      <td className="py-1.5 pr-3">{p.cwicr_id ? <Mono>{p.cwicr_id}</Mono> : "—"}</td>
                      <td className="py-1.5">
                        <CitationPopover citation={p.citation} label="Plug citation" />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          <dl className="grid grid-cols-2 gap-x-4 gap-y-2 text-xs md:grid-cols-4">
            {TOTALS.map((t) => (
              <div key={t.key}>
                <dt className="text-muted">{t.label}</dt>
                <dd className="num text-sm font-semibold text-ink">{formatUsd(vendor[t.key] as number)}</dd>
              </div>
            ))}
          </dl>
        </section>

        <section aria-label="Machine gate hint" className="text-xs">
          <h3 className="mb-1 font-semibold uppercase tracking-wide text-secondary">
            Machine gate hint (recommendation only)
          </h3>
          {gate ? (
            <div className="text-ink">
              <span className="mono font-semibold">{gate.decision}</span>
              {gate.reasons.length > 0 && (
                <ul className="mt-1 list-disc pl-5 text-secondary">
                  {gate.reasons.map((r, i) => (
                    <li key={i}>{r}</li>
                  ))}
                </ul>
              )}
            </div>
          ) : (
            <span className="text-muted">not reported</span>
          )}
        </section>

        {traces.length === 0 && (
          <section aria-label="CNP clarification">
            <EmptyState title="No CNP clarification for this vendor" />
          </section>
        )}

        <Drawer
          open={activeTrace !== undefined}
          title={
            activeTrace ? (
              <span>
                CNP clarification · <Mono>{activeTrace.vendor_id}</Mono> · <Mono>{activeTrace.line_id}</Mono>
              </span>
            ) : (
              "CNP clarification"
            )
          }
          onClose={() => setOpenLine(null)}
          width="36rem"
        >
          {activeTrace && <CnpDrawerBody vendor={vendor} trace={activeTrace} />}
        </Drawer>

        {renderCnp && traces.length > 0 && (
          <section aria-label="CNP clarification traces" className="space-y-2">
            {traces.map((t) => (
              <div key={`${t.vendor_id}-${t.line_id}`}>{renderCnp(t)}</div>
            ))}
          </section>
        )}
      </div>
    </Panel>
  );
}

export default function BidLevelingMatrix({ run, preview, onOpenCnp, renderCnp }: BidLevelingMatrixProps) {
  const bids = run.result?.bid_leveling_report?.vendor_bids ?? [];
  const perVendor = run.summary?.gate?.per_vendor ?? {};

  return (
    <div className="space-y-4">
      {preview && (
        <div className="mono text-xs font-semibold tracking-wide text-muted">ILLUSTRATIVE — fixture data</div>
      )}
      {bids.length === 0 ? (
        <EmptyState title="No bid leveling data" note="This run reports no vendor bids." />
      ) : (
        <>
          <Panel title="Vendor totals (as supplied by backend, in reported order)">
            <div className="overflow-x-auto">
              <table className="w-full text-left text-xs">
                <thead className="text-muted">
                  <tr className="border-b border-border">
                    <th className="py-1.5 pr-3 font-medium">Vendor</th>
                    {TOTALS.map((t) => (
                      <th key={t.key} className="py-1.5 pr-3 text-right font-medium">
                        {t.label}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {bids.map((b) => (
                    <tr key={b.vendor_id} className="border-b border-border last:border-b-0">
                      <td className="py-1.5 pr-3">
                        <Mono>{b.vendor_id}</Mono>
                      </td>
                      {TOTALS.map((t) => (
                        <td key={t.key} className="num py-1.5 pr-3 text-right">
                          {formatUsd(b[t.key] as number)}
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </Panel>
          {bids.map((b) => (
            <VendorBlock
              key={b.vendor_id}
              vendor={b}
              gate={perVendor[b.vendor_id]}
              onOpenCnp={onOpenCnp}
              renderCnp={renderCnp}
            />
          ))}
        </>
      )}
    </div>
  );
}
