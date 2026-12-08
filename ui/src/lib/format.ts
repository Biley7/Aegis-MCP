/** Display-only formatting helpers. No arithmetic on procurement values. */

const USD = new Intl.NumberFormat("en-US", {
  style: "currency",
  currency: "USD",
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

export function formatUsd(value: number | null | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "not reported";
  return USD.format(value);
}

/** "PENDING_HUMAN_REVIEW" -> "Pending Human Review". */
export function titleCase(raw: string): string {
  return raw
    .toLowerCase()
    .split(/[_\s]+/)
    .filter(Boolean)
    .map((w) => w.charAt(0).toUpperCase() + w.slice(1))
    .join(" ");
}

export function formatLatencyMs(ms: number): string {
  return `${Math.round(ms)} ms`;
}

/** "Dec 8, 10:28 AM" from an ISO timestamp; falls back to the raw text if unparseable. */
export function formatShortTimestamp(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const date = d.toLocaleDateString("en-US", { month: "short", day: "numeric" });
  const time = d.toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit" });
  return `${date}, ${time}`;
}

/** "package_a_switchgear" -> "Pkg A". */
export function shortPackageLabel(packageId: string): string {
  const m = /^package_([a-z0-9]+)_/i.exec(packageId);
  return m?.[1] ? `Pkg ${m[1].toUpperCase()}` : packageId;
}

/** "RECOMMEND_AWARD" -> "Award (Human Approval Required)". */
export function formatRecommendation(action: string): string {
  if (action === "RECOMMEND_AWARD") return "Award (Human Approval Required)";
  return `${titleCase(action.replace(/^ESCALATE_/, "Escalate "))} (Human Approval Required)`.replace(
    /^Escalate\s+/i,
    "Escalate: ",
  );
}

function plural(n: number, one: string, many: string): string {
  return `${n} ${n === 1 ? one : many}`;
}

/** Humanizes a stage verdict summary into short display labels. Verdict-count keys are skipped. */
export function humanizeStageSummary(summary: Record<string, string | number | boolean>): string[] {
  const out: string[] = [];
  const num = (k: string): number | null => (typeof summary[k] === "number" ? (summary[k] as number) : null);
  const used = new Set<string>();
  const take = (k: string, f: (n: number) => string | null) => {
    used.add(k);
    const n = num(k);
    if (n === null) return;
    const s = f(n);
    if (s) out.push(s);
  };
  take("results", (n) => plural(n, "Check", "Checks"));
  take("vendor_bids", (n) => plural(n, "Bid", "Bids"));
  take("excluded_vendors", (n) => (n > 0 ? `${n} Excluded` : null));
  take("unresolved_lines", (n) => (n > 0 ? plural(n, "Unresolved Line", "Unresolved Lines") : null));
  take("cnp_clarifications", (n) => plural(n, "Clarification", "Clarifications"));
  take("forecasts", (n) => plural(n, "Forecast", "Forecasts"));
  take("equivalents", (n) => plural(n, "Equivalent", "Equivalents"));
  take("unresolved_vendors", (n) => (n > 0 ? plural(n, "Unresolved Vendor", "Unresolved Vendors") : null));
  take("scorecards", (n) => plural(n, "Scorecard", "Scorecards"));
  take("unscored_vendors", (n) => (n > 0 ? `${n} Unscored` : null));
  take("compliance_alert_verdicts", (n) => (n > 0 ? plural(n, "Compliance Alert", "Compliance Alerts") : null));
  take("prequal_alert_verdicts", (n) => (n > 0 ? plural(n, "Prequal Alert", "Prequal Alerts") : null));
  take("package_findings", (n) => (n > 0 ? plural(n, "Finding", "Findings") : null));

  const checked = num("citations_checked");
  const issues = num("inconsistencies");
  used.add("citations_checked");
  used.add("inconsistencies");
  if (checked !== null) out.push(`${checked} Checked · ${plural(issues ?? 0, "Issue", "Issues")}`);
  else if (issues !== null) out.push(plural(issues, "Issue", "Issues"));
  used.add("is_valid");
  if (summary.is_valid === false) out.push("Not Valid");

  used.add("decision");
  used.add("requires_human_approval");
  if (typeof summary.decision === "string") {
    const base = summary.decision === "RECOMMEND_AWARD" ? "Recommend Award" : titleCase(summary.decision);
    out.push(summary.requires_human_approval === true ? `${base} · Human Approval Req.` : base);
  }
  used.add("recommended_vendor_id");
  if (typeof summary.recommended_vendor_id === "string") out.push(summary.recommended_vendor_id);

  for (const [k, v] of Object.entries(summary)) {
    if (used.has(k) || k.startsWith("verdict:")) continue;
    out.push(`${titleCase(k)}: ${String(v)}`);
  }
  return out;
}
