import type { ReactNode } from "react";

interface EmptyStateProps {
  title: ReactNode;
  note?: ReactNode;
  action?: ReactNode;
  className?: string;
}

export default function EmptyState({ title, note, action, className = "" }: EmptyStateProps) {
  return (
    <div
      className={`flex flex-col items-center justify-center gap-1 rounded-md border border-dashed border-border px-4 py-8 text-center ${className}`}
    >
      <div className="text-sm font-semibold text-ink">{title}</div>
      {note && <div className="max-w-md text-sm text-muted">{note}</div>}
      {action && <div className="mt-3">{action}</div>}
    </div>
  );
}
