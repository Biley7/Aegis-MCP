import { useRef, useState } from "react";
import { ApiError, authorize, getRun, postDecision } from "../lib/api";
import type { HumanDecisionKind, RunDetailOut, VendorPrequalScorecard } from "../types/contracts";
import CitationPopover from "./CitationPopover";
import Banner from "./ui/Banner";
import Button from "./ui/Button";
import EmptyState from "./ui/EmptyState";
import Panel from "./ui/Panel";
import VerdictBadge from "./ui/VerdictBadge";

interface HcailGatePanelProps {
  run: RunDetailOut;
  preview: boolean;
  onRunRefetched(run: RunDetailOut): void;
}

const REVIEWER_MAX = 128;
const NOTES_MAX = 2000;
const NOT_REPORTED = "not reported";
const ESCALATION_REASONS = new Set([
  "MANUAL_CHECK",
  "ALERT",
  "LD_EXPOSURE",
  "COMPLIANCE_FAIL",
  "UNRESOLVED_BID_LINE",
  "PREQUAL_ALERT",
]);

const usd = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", maximumFractionDigits: 0 });

function tri(value: boolean | null | undefined): string {
  if (value === true) return "true";
  if (value === false) return "false";
  return NOT_REPORTED;
}

function numOrNot(value: number | null | undefined, fmt?: (n: number) => string): string {
  if (value === null || value === undefined) return NOT_REPORTED;
  return fmt ? fmt(value) : String(value);
}

function IllustrativeTag() {
  return (
    <span className="rounded border border-border px-1.5 py-0.5 text-[11px] font-semibold uppercase text-muted">
      Illustrative
    </span>
  );
}

function ReasonChip({ reason }: { reason: string }) {
  const escalated = ESCALATION_REASONS.has(reason);
  return (
    <span
      className="mono inline-flex items-center rounded border px-1.5 py-0.5 text-[11px] font-semibold"
      style={
        escalated
          ? { color: "var(--verdict-alert)", borderColor: "var(--verdict-alert)" }
          : { color: "var(--secondary)", borderColor: "var(--border)" }
      }
      data-escalation={escalated ? "true" : "false"}
    >
      {reason}
    </span>
  );
}

function ScorecardTable({ scorecards }: { scorecards: VendorPrequalScorecard[] }) {
  return (
    <div className="overflow-x-auto">
      <table className="num w-full text-left text-sm">
        <thead>
          <tr className="border-b border-border text-xs text-muted">
            <th className="py-1.5 pr-3 font-medium">Vendor</th>
            <th className="py-1.5 pr-3 text-right font-medium">EMR</th>
            <th className="py-1.5 pr-3 font-medium">OSHA evidence</th>
            <th className="py-1.5 pr-3 font-medium">License valid</th>
            <th className="py-1.5 pr-3 text-right font-medium">Bonding capacity</th>
            <th className="py-1.5 pr-3 text-right font-medium">Schedule variance (days)</th>
            <th className="py-1.5 pr-3 font-medium">Verdict</th>
            <th className="py-1.5 pr-3 font-medium">Risk triggers</th>
            <th className="py-1.5 pr-3 text-right font-medium">Numeric score</th>
            <th className="py-1.5 font-medium">Citations</th>
          </tr>
        </thead>
        <tbody>
          {scorecards.map((s) => (
            <tr key={s.vendor_id} className="border-b border-border align-top last:border-b-0">
              <td className="py-2 pr-3 font-mono text-xs text-ink">{s.vendor_id}</td>
              <td className="py-2 pr-3 text-right">{numOrNot(s.emr)}</td>
              <td className="py-2 pr-3">{tri(s.osha_evidence_present)}</td>
              <td className="py-2 pr-3">{tri(s.license_valid)}</td>
              <td className="py-2 pr-3 text-right">{numOrNot(s.bonding_capacity_usd, (n) => usd.format(n))}</td>
              <td className="py-2 pr-3 text-right">{numOrNot(s.historical_schedule_variance_days)}</td>
              <td className="py-2 pr-3">
                <VerdictBadge verdict={s.verdict} />
              </td>
              <td className="py-2 pr-3">
                {s.risk_triggers.length === 0 ? (
                  <span className="text-muted">None reported</span>
                ) : (
                  <div className="flex flex-wrap gap-1">
                    {s.risk_triggers.map((t, i) => (
                      <ReasonChip key={`${t}-${i}`} reason={t} />
                    ))}
                  </div>
                )}
              </td>
              <td className="py-2 pr-3 text-right">{s.numeric_score}</td>
              <td className="py-2">
                {s.citations.length === 0 ? (
                  <span className="text-muted">None</span>
                ) : (
                  <div className="flex flex-wrap gap-1">
                    {s.citations.map((c, i) => (
                      <CitationPopover key={`${c.doc_id}-${i}`} citation={c} />
                    ))}
                  </div>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

interface Feedback {
  kind: "success" | "error";
  message: string;
  code?: string;
  requestId?: string;
  detail?: string;
}

const DECISION_LABEL: Record<HumanDecisionKind, string> = {
  APPROVE: "Approve",
  REQUEST_CLARIFICATION: "Request Clarification",
  REJECT: "Reject",
};

function lockedReason(run: RunDetailOut, vendor: string | null, preview: boolean): string {
  if (run.authorization_state === "FINAL_AUTHORIZED") return "A final authorization has already been recorded for this run.";
  if (run.gate_status === "REJECTED" || run.authorization_state === "HUMAN_REJECTED")
    return "The human review rejected this run. Final authorization is not available.";
  if (run.gate_status === "CLARIFICATION_REQUESTED")
    return "Clarification was requested. Final authorization is not available until a human approves the run.";
  if (run.gate_status !== "APPROVED" || run.authorization_state !== "HUMAN_APPROVED")
    return "Human review is still pending. Final authorization unlocks only after a human approval is recorded.";
  if (run.machine_recommendation?.decision !== "RECOMMEND_AWARD")
    return `The machine recommendation (${run.machine_recommendation?.decision ?? NOT_REPORTED}) is not an award recommendation, so it cannot be authorized as an award.`;
  if (!vendor) return "The recommendation names no vendor, so there is nothing to authorize.";
  return preview ? "Preview data cannot be authorized." : "Final authorization is not available.";
}

function FinalAuthorizationStep({ run, preview, onRunRefetched }: HcailGatePanelProps) {
  const [authorizer, setAuthorizer] = useState("");
  const [notes, setNotes] = useState("");
  const [confirmed, setConfirmed] = useState(false);
  const [inFlight, setInFlight] = useState(false);
  const [feedback, setFeedback] = useState<Feedback | null>(null);
  const submitting = useRef(false);

  const vendor = run.machine_recommendation?.recommended_vendor_id ?? run.recommended_vendor_id ?? null;
  const unlocked =
    run.gate_status === "APPROVED" &&
    run.authorization_state === "HUMAN_APPROVED" &&
    run.machine_recommendation?.decision === "RECOMMEND_AWARD" &&
    vendor !== null;

  const authTrim = authorizer.trim();
  const notesTrim = notes.trim();
  const valid =
    authTrim.length >= 1 && authTrim.length <= REVIEWER_MAX && notesTrim.length >= 1 && notesTrim.length <= NOTES_MAX;
  const disabled = preview || inFlight;

  async function submit() {
    if (submitting.current || preview || !valid || !confirmed || !unlocked) return;
    submitting.current = true;
    setInFlight(true);
    setFeedback(null);
    let outcome: Feedback;
    try {
      const res = await authorize(run.run_id, { authorizer: authTrim, notes: notesTrim });
      outcome = {
        kind: "success",
        message: `Final authorization accepted by the server (audit entry ${res.final_authorization.audit_entry_id}). State below comes from the refetched run.`,
      };
      setNotes("");
      setConfirmed(false);
    } catch (e) {
      if (e instanceof ApiError) {
        outcome = {
          kind: "error",
          message: e.message,
          code: e.code,
          requestId: e.requestId,
          detail: e.status === 409 ? "Conflict (409). The run state may have changed; see the refetched state." : undefined,
        };
      } else {
        outcome = { kind: "error", message: e instanceof Error ? e.message : String(e), code: "UNKNOWN_ERROR" };
      }
    }
    try {
      const fresh = await getRun(run.run_id);
      onRunRefetched(fresh);
    } catch (e) {
      const why = e instanceof ApiError ? `${e.code}: ${e.message}` : e instanceof Error ? e.message : String(e);
      outcome = {
        ...outcome,
        detail: `${outcome.detail ? `${outcome.detail} ` : ""}Refetch of the run failed (${why}). Displayed state may be stale.`,
      };
    }
    setFeedback(outcome);
    submitting.current = false;
    setInFlight(false);
  }

  const fa = run.human_decision?.final_authorization;

  return (
    <Panel title="Step 3: Final award authorization" actions={preview ? <IllustrativeTag /> : undefined}>
      {run.authorization_state === "FINAL_AUTHORIZED" ? (
        <div>
          {fa ? (
            <dl className="num grid grid-cols-1 gap-x-6 gap-y-2 text-sm sm:grid-cols-2">
              <div>
                <dt className="text-xs text-muted">Authorizer (caller-asserted, not authenticated)</dt>
                <dd className="text-ink">{fa.authorizer}</dd>
              </div>
              <div>
                <dt className="text-xs text-muted">Authorized at</dt>
                <dd className="font-mono text-ink">{fa.authorized_at}</dd>
              </div>
              <div>
                <dt className="text-xs text-muted">Authorized vendor</dt>
                <dd className="font-mono text-ink">{fa.authorized_vendor_id}</dd>
              </div>
              <div className="sm:col-span-2">
                <dt className="text-xs text-muted">Notes</dt>
                <dd className="whitespace-pre-wrap text-ink">{fa.notes}</dd>
              </div>
            </dl>
          ) : (
            <p className="text-sm text-muted">No final authorization detail was returned.</p>
          )}
          <p className="mt-3 text-xs text-muted">Authorizer notes are stored outside the tamper-evident hash chain</p>
        </div>
      ) : !unlocked ? (
        <Banner variant="info" title="Locked">
          {lockedReason(run, vendor, preview)}
        </Banner>
      ) : (
        <div className="flex flex-col gap-3">
          <p className="text-sm text-ink">
            Recommended vendor: <span className="font-mono">{vendor}</span>
          </p>
          <label className="flex flex-col gap-1 text-sm">
            <span className="text-ink">
              Authorizer <span className="text-xs text-muted">(caller-asserted, not authenticated)</span>
            </span>
            <input
              type="text"
              value={authorizer}
              maxLength={REVIEWER_MAX + 64}
              disabled={disabled}
              onChange={(e) => setAuthorizer(e.target.value)}
              aria-invalid={authorizer.length > 0 && (authTrim.length < 1 || authTrim.length > REVIEWER_MAX)}
              className="rounded-md border border-border bg-panel px-2 py-1.5 text-sm text-ink disabled:opacity-50"
            />
            <span className="num text-xs text-muted">
              {authTrim.length}/{REVIEWER_MAX} (1 to {REVIEWER_MAX} after trimming)
            </span>
          </label>
          <label className="flex flex-col gap-1 text-sm">
            <span className="text-ink">Notes</span>
            <textarea
              value={notes}
              rows={4}
              disabled={disabled}
              onChange={(e) => setNotes(e.target.value)}
              aria-invalid={notes.length > 0 && (notesTrim.length < 1 || notesTrim.length > NOTES_MAX)}
              className="rounded-md border border-border bg-panel px-2 py-1.5 text-sm text-ink disabled:opacity-50"
            />
            <span className="num text-xs text-muted">
              {notesTrim.length}/{NOTES_MAX} (1 to {NOTES_MAX} after trimming). Stored outside the tamper-evident hash chain.
            </span>
          </label>
          <label className="flex items-start gap-2 text-sm text-ink">
            <input
              type="checkbox"
              checked={confirmed}
              disabled={disabled}
              onChange={(e) => setConfirmed(e.target.checked)}
              className="mt-0.5"
            />
            <span>I am a human authorizer; this records a final authorization of vendor {vendor}</span>
          </label>
          <div className="flex flex-wrap items-center gap-2">
            <Button variant="primary" disabled={disabled || !valid || !confirmed} onClick={() => void submit()}>
              Record Final Authorization
            </Button>
            {inFlight && <span className="text-xs text-muted">Submitting…</span>}
            {preview && <span className="text-xs text-muted">Actions disabled in preview.</span>}
          </div>
        </div>
      )}

      {feedback && (
        <div className="mt-3">
          {feedback.kind === "success" ? (
            <Banner variant="info" title="Request succeeded">
              {feedback.message}
              {feedback.detail && <div>{feedback.detail}</div>}
            </Banner>
          ) : (
            <Banner variant="error" title="Request failed">
              <div>{feedback.message}</div>
              <div className="mono text-xs">
                {feedback.code && <>Code: {feedback.code}</>}
                {feedback.requestId && <> · Request ID: {feedback.requestId}</>}
              </div>
              {feedback.detail && <div>{feedback.detail}</div>}
            </Banner>
          )}
        </div>
      )}
    </Panel>
  );
}

export default function HcailGatePanel({ run, preview, onRunRefetched }: HcailGatePanelProps) {
  const [reviewer, setReviewer] = useState("");
  const [notes, setNotes] = useState("");
  const [inFlight, setInFlight] = useState(false);
  const [feedback, setFeedback] = useState<Feedback | null>(null);
  const submitting = useRef(false);

  const result = run.result;
  const scorecards = result?.prequalification_report?.scorecards ?? [];
  const gateDecision = result?.gate_decision;
  const gate = run.summary?.gate;
  const perVendor = gate?.per_vendor ?? {};
  const packageFindings = gate?.package_findings ?? [];
  const triggering = gateDecision?.triggering_verdicts ?? gate?.triggering_verdicts ?? [];

  const reviewerTrim = reviewer.trim();
  const notesTrim = notes.trim();
  const reviewerOk = reviewerTrim.length >= 1 && reviewerTrim.length <= REVIEWER_MAX;
  const notesOk = notesTrim.length >= 1 && notesTrim.length <= NOTES_MAX;
  const formValid = reviewerOk && notesOk;

  const reviewable = run.gate_status === "PENDING_HUMAN_REVIEW" || run.gate_status === "CLARIFICATION_REQUESTED";
  const decided = run.gate_status === "APPROVED" || run.gate_status === "REJECTED";
  const canAuthorizeAward = run.recommended_action === "RECOMMEND_AWARD";
  const disabled = preview || inFlight;

  async function submit(decision: HumanDecisionKind) {
    if (submitting.current || preview || !formValid) return;
    submitting.current = true;
    setInFlight(true);
    setFeedback(null);
    let outcome: Feedback;
    try {
      const res = await postDecision(run.run_id, { decision, reviewer: reviewerTrim, notes: notesTrim });
      outcome = {
        kind: "success",
        message: `${DECISION_LABEL[decision]} recorded by the server (audit entry ${res.human_decision.audit_entry_id}). Gate state below comes from the refetched run.`,
      };
      setNotes("");
    } catch (e) {
      if (e instanceof ApiError) {
        outcome = {
          kind: "error",
          message: e.message,
          code: e.code,
          requestId: e.requestId,
          detail: e.status === 422 ? "The server rejected the input (422)." : e.status === 409 ? "Conflict (409)." : undefined,
        };
      } else {
        outcome = { kind: "error", message: e instanceof Error ? e.message : String(e), code: "UNKNOWN_ERROR" };
      }
    }
    // Always refetch, after success or any failure, and render state only from that response.
    try {
      const fresh = await getRun(run.run_id);
      onRunRefetched(fresh);
    } catch (e) {
      const why = e instanceof ApiError ? `${e.code}: ${e.message}` : e instanceof Error ? e.message : String(e);
      outcome = {
        ...outcome,
        detail: `${outcome.detail ? `${outcome.detail} ` : ""}Refetch of the run failed (${why}). Displayed gate state may be stale.`,
      };
    }
    setFeedback(outcome);
    submitting.current = false;
    setInFlight(false);
  }

  const decisionButton = (decision: HumanDecisionKind, variant: "primary" | "secondary" | "danger") => (
    <Button variant={variant} disabled={disabled || !formValid} onClick={() => void submit(decision)}>
      {DECISION_LABEL[decision]}
    </Button>
  );

  const hd = run.human_decision;

  return (
    <div className="flex flex-col gap-4">
      {/* (A) Prequalification scorecards */}
      <Panel title="Vendor prequalification" actions={preview ? <IllustrativeTag /> : undefined}>
        {scorecards.length === 0 ? (
          <EmptyState title="No prequalification scorecards" note="This run has no vendor scorecards to display." />
        ) : (
          <ScorecardTable scorecards={scorecards} />
        )}
      </Panel>

      {/* (B) Step 1 Machine Recommendation */}
      <Panel title="Step 1: Machine recommendation" actions={preview ? <IllustrativeTag /> : undefined}>
        <dl className="num grid grid-cols-1 gap-x-6 gap-y-2 text-sm sm:grid-cols-2">
          <div>
            <dt className="text-xs text-muted">Recommended action</dt>
            <dd className="font-mono text-ink">{run.recommended_action}</dd>
          </div>
          <div>
            <dt className="text-xs text-muted">Recommended vendor</dt>
            <dd className="font-mono text-ink">{run.recommended_vendor_id ?? "None"}</dd>
          </div>
          <div>
            <dt className="text-xs text-muted">Requires human approval</dt>
            <dd className="text-ink">
              {gateDecision ? String(gateDecision.requires_human_approval) : gate ? String(gate.requires_human_approval) : NOT_REPORTED}
            </dd>
          </div>
          <div>
            <dt className="text-xs text-muted">Triggering verdicts</dt>
            <dd className="flex flex-wrap gap-1">
              {triggering.length === 0 ? (
                <span className="text-muted">None</span>
              ) : (
                triggering.map((v, i) => <VerdictBadge key={`${v}-${i}`} verdict={v} />)
              )}
            </dd>
          </div>
        </dl>

        <div className="mt-3">
          <div className="text-xs text-muted">Gate rationale (verbatim)</div>
          <p className="mt-0.5 whitespace-pre-wrap text-sm text-ink">{gateDecision?.rationale ?? NOT_REPORTED}</p>
        </div>

        <div className="mt-3">
          <div className="text-xs text-muted">Package findings</div>
          {packageFindings.length === 0 ? (
            <p className="text-sm text-muted">None reported</p>
          ) : (
            <ul className="list-disc pl-5 text-sm text-ink">
              {packageFindings.map((f, i) => (
                <li key={i}>{f}</li>
              ))}
            </ul>
          )}
        </div>

        <div className="mt-3">
          <div className="text-xs text-muted">Per-vendor decisions</div>
          {Object.keys(perVendor).length === 0 ? (
            <p className="text-sm text-muted">None reported</p>
          ) : (
            <ul className="mt-1 flex flex-col gap-2">
              {Object.entries(perVendor).map(([vendor, d]) => (
                <li key={vendor} className="flex flex-wrap items-center gap-2 text-sm">
                  <span className="font-mono text-xs text-ink">{vendor}</span>
                  <span className="font-mono text-xs text-secondary">{d.decision}</span>
                  {d.reasons.length === 0 ? (
                    <span className="text-xs text-muted">no reasons</span>
                  ) : (
                    d.reasons.map((r, i) => <ReasonChip key={`${r}-${i}`} reason={r} />)
                  )}
                </li>
              ))}
            </ul>
          )}
        </div>

        <p className="mt-3 text-xs text-muted">
          Gate status: <span className="font-mono text-ink">{run.gate_status}</span> · Authorization state:{" "}
          <span className="font-mono text-ink">{run.authorization_state}</span> · Audit chain valid:{" "}
          <span className="font-mono text-ink">{String(run.audit_chain_valid)}</span>
        </p>
      </Panel>

      {/* (C) Step 2 Human Review */}
      <Panel title="Step 2: Human review" actions={preview ? <IllustrativeTag /> : undefined}>
        {decided && (
          <div>
            <p className="text-sm text-ink">
              Recorded human decision: <span className="font-mono font-semibold">{hd?.decision ?? run.gate_status}</span>
            </p>
            {hd ? (
              <dl className="num mt-2 grid grid-cols-1 gap-x-6 gap-y-2 text-sm sm:grid-cols-2">
                <div>
                  <dt className="text-xs text-muted">Reviewer (caller-asserted, not authenticated)</dt>
                  <dd className="text-ink">{hd.reviewer}</dd>
                </div>
                <div>
                  <dt className="text-xs text-muted">Decided at</dt>
                  <dd className="font-mono text-ink">{hd.decided_at}</dd>
                </div>
                <div className="sm:col-span-2">
                  <dt className="text-xs text-muted">Notes</dt>
                  <dd className="whitespace-pre-wrap text-ink">{hd.notes}</dd>
                </div>
              </dl>
            ) : (
              <p className="mt-1 text-sm text-muted">No human decision detail was returned.</p>
            )}
          </div>
        )}

        {reviewable && (
          <div className="flex flex-col gap-3">
            {!canAuthorizeAward && (
              <Banner variant="warn">
                Approval records a review only. This recommendation ({run.recommended_action}) cannot be authorized as
                an award.
              </Banner>
            )}
            {run.gate_status === "CLARIFICATION_REQUESTED" && (
              <p className="text-xs text-muted">
                Clarification was requested. You may request clarification again, approve, or reject.
              </p>
            )}
            <label className="flex flex-col gap-1 text-sm">
              <span className="text-ink">
                Reviewer <span className="text-xs text-muted">(caller-asserted, not authenticated)</span>
              </span>
              <input
                type="text"
                value={reviewer}
                maxLength={REVIEWER_MAX + 64}
                disabled={disabled}
                onChange={(e) => setReviewer(e.target.value)}
                aria-invalid={reviewer.length > 0 && !reviewerOk}
                className="rounded-md border border-border bg-panel px-2 py-1.5 text-sm text-ink disabled:opacity-50"
              />
              <span className="num text-xs text-muted">
                {reviewerTrim.length}/{REVIEWER_MAX} (1 to {REVIEWER_MAX} after trimming)
              </span>
            </label>
            <label className="flex flex-col gap-1 text-sm">
              <span className="text-ink">Notes</span>
              <textarea
                value={notes}
                rows={4}
                disabled={disabled}
                onChange={(e) => setNotes(e.target.value)}
                aria-invalid={notes.length > 0 && !notesOk}
                className="rounded-md border border-border bg-panel px-2 py-1.5 text-sm text-ink disabled:opacity-50"
              />
              <span className="num text-xs text-muted">
                {notesTrim.length}/{NOTES_MAX} (1 to {NOTES_MAX} after trimming)
              </span>
            </label>
            <div className="flex flex-wrap items-center gap-2">
              {decisionButton("APPROVE", "primary")}
              {decisionButton("REQUEST_CLARIFICATION", "secondary")}
              {decisionButton("REJECT", "danger")}
              {inFlight && <span className="text-xs text-muted">Submitting…</span>}
              {preview && <span className="text-xs text-muted">Actions disabled in preview.</span>}
            </div>
          </div>
        )}

        {!reviewable && !decided && (
          <p className="text-sm text-muted">Review is not available for gate status {run.gate_status}.</p>
        )}

        {feedback && (
          <div className="mt-3">
            {feedback.kind === "success" ? (
              <Banner variant="info" title="Request succeeded">
                {feedback.message}
                {feedback.detail && <div>{feedback.detail}</div>}
              </Banner>
            ) : (
              <Banner variant="error" title="Request failed">
                <div>{feedback.message}</div>
                <div className="mono text-xs">
                  {feedback.code && <>Code: {feedback.code}</>}
                  {feedback.requestId && <> · Request ID: {feedback.requestId}</>}
                </div>
                {feedback.detail && <div>{feedback.detail}</div>}
              </Banner>
            )}
          </div>
        )}
      </Panel>

      {/* HcailAuthorizeSlot: Step 3 Final Award Authorization */}
      <FinalAuthorizationStep run={run} preview={preview} onRunRefetched={onRunRefetched} />
    </div>
  );
}
