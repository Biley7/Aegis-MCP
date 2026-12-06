import type { AuditEventOut, AuditTrailOut, RunDetailOut } from "../types/contracts";
import EmptyState from "./ui/EmptyState";
import Mono from "./ui/Mono";
import Panel from "./ui/Panel";

interface AuditTimelineProps {
  trail: AuditTrailOut | null;
  run: RunDetailOut | null;
  loading: boolean;
  error: string | null;
  preview: boolean;
}

const GENESIS_RE = /^0+$/;

function truncHash(h: string): string {
  return h.length > 12 ? `${h.slice(0, 12)}…` : h;
}

function ActorBadge({ type }: { type: AuditEventOut["actor_type"] }) {
  const human = type === "human";
  return (
    <span
      className="inline-flex items-center rounded border px-1.5 py-0.5 text-[11px] font-semibold uppercase"
      style={
        human
          ? { borderColor: "var(--accent)", color: "var(--accent)" }
          : { borderColor: "var(--border)", color: "var(--muted)" }
      }
    >
      {human ? "Human" : "Machine"}
    </span>
  );
}

function ChainChip({ valid }: { valid: boolean }) {
  return (
    <span
      className="inline-flex items-center rounded border px-2 py-0.5 text-xs font-semibold"
      style={
        valid
          ? { borderColor: "var(--accent)", color: "var(--accent)" }
          : { borderColor: "currentColor", color: "var(--fail, #b42318)" }
      }
    >
      {valid ? "Chain Verified" : "Chain Invalid"}
    </span>
  );
}

function HashLine({ label, value }: { label: string; value: string }) {
  const genesis = GENESIS_RE.test(value);
  return (
    <div className="text-xs text-muted">
      {label}:{" "}
      <Mono title={value} className="text-ink">
        {genesis ? "genesis" : truncHash(value)}
      </Mono>
    </div>
  );
}

export default function AuditTimeline({ trail, run, loading, error, preview }: AuditTimelineProps) {
  if (preview) {
    return (
      <Panel title="Audit Trail">
        <EmptyState title="Audit trail not available in fixture preview" />
      </Panel>
    );
  }
  if (loading) {
    return (
      <Panel title="Audit Trail">
        <div className="text-sm text-muted" role="status">
          Loading audit trail…
        </div>
      </Panel>
    );
  }
  if (error) {
    return (
      <Panel title="Audit Trail">
        <div className="text-sm" role="alert" style={{ color: "var(--fail, #b42318)" }}>
          {error}
        </div>
      </Panel>
    );
  }
  if (!trail || trail.events.length === 0) {
    return (
      <Panel title="Audit Trail">
        <EmptyState title="No audit events recorded for this run" />
      </Panel>
    );
  }

  const events = [...trail.events].sort((a, b) => a.seq - b.seq);
  const authNotes = run?.human_decision?.final_authorization?.notes;

  return (
    <Panel title="Audit Trail" actions={<ChainChip valid={trail.audit_chain_valid === true} />}>
      <p className="mb-4 text-xs text-muted">
        Hashes cannot be recomputed in the browser because the hashed payload is not exposed. The server verifies the
        chain on every read.
      </p>
      <ol className="flex flex-col gap-3">
        {events.map((ev) => (
          <li key={ev.entry_id} className="rounded-md border border-border p-3">
            <div className="flex flex-wrap items-center gap-2 text-sm">
              <span className="num font-semibold">#{ev.seq}</span>
              <ActorBadge type={ev.actor_type} />
              <Mono>{ev.actor_id}</Mono>
              {ev.actor_type === "human" && (
                <span className="text-xs text-muted">(caller-asserted, not authenticated)</span>
              )}
              <span className="font-semibold">{ev.action}</span>
              <span className="num ml-auto text-xs text-muted">{ev.timestamp}</span>
            </div>
            {ev.notes ? <p className="mt-2 text-sm">{ev.notes}</p> : null}
            {ev.action === "FINAL_AUTHORIZATION" && !ev.notes && authNotes ? (
              <div className="mt-2 text-sm">
                <div className="text-xs font-semibold text-muted">
                  Authorizer notes — stored outside the hash chain (not tamper-evident)
                </div>
                <p>{authNotes}</p>
              </div>
            ) : null}
            <div className="mt-2 flex flex-col gap-0.5">
              <HashLine label="entry_hash" value={ev.entry_hash} />
              <HashLine label="prev_hash" value={ev.prev_hash} />
            </div>
          </li>
        ))}
      </ol>
    </Panel>
  );
}
