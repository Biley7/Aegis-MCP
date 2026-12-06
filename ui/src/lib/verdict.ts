// Local union; replaced by the shared contract type once src/types/contracts.ts lands.
export type VerdictValue = "PASS" | "FAIL" | "ALERT" | "MANUAL_CHECK" | "NA";

export interface VerdictStyle {
  label: string;
  /** CSS variable reference, e.g. `var(--verdict-pass)`. */
  color: string;
}

export const VERDICT_STYLES: Record<VerdictValue, VerdictStyle> = {
  PASS: { label: "PASS", color: "var(--verdict-pass)" },
  FAIL: { label: "FAIL", color: "var(--verdict-fail)" },
  ALERT: { label: "ALERT", color: "var(--verdict-alert)" },
  MANUAL_CHECK: { label: "MANUAL CHECK", color: "var(--verdict-manual-check)" },
  NA: { label: "N/A", color: "var(--verdict-na)" },
};

export function isVerdict(value: unknown): value is VerdictValue {
  return typeof value === "string" && Object.prototype.hasOwnProperty.call(VERDICT_STYLES, value);
}

/** Unknown values fall back to the NA style with the raw text as label, never throwing. */
export function verdictStyle(value: string | null | undefined): VerdictStyle {
  if (isVerdict(value)) return VERDICT_STYLES[value];
  return { label: value ? String(value) : "N/A", color: "var(--verdict-na)" };
}
