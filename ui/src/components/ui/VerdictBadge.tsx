import { verdictStyle } from "../../lib/verdict";

interface VerdictBadgeProps {
  verdict: string | null | undefined;
  className?: string;
}

export default function VerdictBadge({ verdict, className = "" }: VerdictBadgeProps) {
  const { label, color } = verdictStyle(verdict);
  return (
    <span
      className={`inline-flex items-center gap-1.5 rounded border px-2 py-0.5 text-xs font-semibold tracking-wide ${className}`}
      style={{ color, borderColor: color }}
      data-verdict={verdict ?? "NA"}
    >
      <span aria-hidden="true" className="inline-block h-1.5 w-1.5 rounded-full" style={{ background: color }} />
      {label}
    </span>
  );
}
