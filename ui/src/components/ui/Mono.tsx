import type { ReactNode } from "react";

interface MonoProps {
  children?: ReactNode;
  className?: string;
  title?: string;
}

/** Monospace face for IFC GUIDs, CWICR ids, OEM SKUs and audit hashes. */
export default function Mono({ children, className = "", title }: MonoProps) {
  return (
    <span className={`mono break-all text-[0.85em] ${className}`} title={title}>
      {children}
    </span>
  );
}
