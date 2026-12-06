import type { ReactNode } from "react";
import { AlertTriangle, Eye, Info, XCircle } from "lucide-react";

export type BannerVariant = "info" | "warn" | "error" | "preview";

interface BannerProps {
  variant?: BannerVariant;
  title?: ReactNode;
  children?: ReactNode;
  action?: ReactNode;
  className?: string;
}

const VARIANTS: Record<BannerVariant, { color: string; Icon: typeof Info }> = {
  info: { color: "var(--accent)", Icon: Info },
  warn: { color: "var(--verdict-alert)", Icon: AlertTriangle },
  error: { color: "var(--verdict-fail)", Icon: XCircle },
  preview: { color: "var(--muted)", Icon: Eye },
};

export default function Banner({ variant = "info", title, children, action, className = "" }: BannerProps) {
  const { color, Icon } = VARIANTS[variant];
  return (
    <div
      role={variant === "error" ? "alert" : "status"}
      data-variant={variant}
      className={`flex items-start gap-3 rounded-md border border-border bg-panel px-4 py-3 text-sm text-ink ${className}`}
      style={{ borderLeft: `3px solid ${color}` }}
    >
      <Icon aria-hidden="true" size={16} className="mt-0.5 shrink-0" style={{ color }} />
      <div className="min-w-0 flex-1">
        {title && <div className="font-semibold">{title}</div>}
        {children && <div className="text-secondary">{children}</div>}
      </div>
      {action && <div className="shrink-0">{action}</div>}
    </div>
  );
}
