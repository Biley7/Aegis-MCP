import type { ButtonHTMLAttributes } from "react";

export type ButtonVariant = "primary" | "secondary" | "ghost" | "danger";

interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: ButtonVariant;
}

const VARIANT_CLASSES: Record<ButtonVariant, string> = {
  primary: "border-transparent bg-accent text-white hover:opacity-90",
  secondary: "border-border bg-panel text-ink hover:bg-canvas",
  ghost: "border-transparent bg-transparent text-secondary hover:bg-canvas hover:text-ink",
  danger: "border-transparent text-white hover:opacity-90",
};

export default function Button({
  variant = "secondary",
  type = "button",
  className = "",
  style,
  ...rest
}: ButtonProps) {
  const dangerStyle = variant === "danger" ? { background: "var(--verdict-fail)" } : undefined;
  return (
    <button
      type={type}
      className={`inline-flex items-center justify-center gap-2 rounded-md border px-3 py-1.5 text-sm font-medium focus:outline-none focus-visible:ring-2 focus-visible:ring-accent disabled:cursor-not-allowed disabled:opacity-50 ${VARIANT_CLASSES[variant]} ${className}`}
      style={{ ...dangerStyle, ...style }}
      {...rest}
    />
  );
}
