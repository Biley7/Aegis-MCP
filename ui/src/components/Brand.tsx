export interface BrandProps {
  className?: string;
}

export default function Brand({ className }: BrandProps) {
  return (
    <div
      className={className}
      role="img"
      aria-label="AEGIS-PROCURE MCP"
      style={{
        display: "inline-flex",
        alignItems: "center",
        gap: 10,
        color: "var(--ink, #0B1220)",
      }}
    >
      <svg
        width={32}
        height={32}
        viewBox="0 0 32 32"
        fill="none"
        aria-hidden="true"
        focusable="false"
        style={{ display: "block", flex: "none" }}
      >
        {/* Chamfered shield brackets (Deep Charcoal) */}
        <path d="M2.1 7 L15 0.4 V4.5 L6.7 8.8 V14.8 L2.1 20.3 Z" fill="var(--ink, #0F172A)" />
        <path d="M29.9 7 L17 0.4 V4.5 L25.3 8.8 V14.8 L29.9 20.3 Z" fill="var(--ink, #0F172A)" />
        {/* Isometric structural A (Blueprint Cobalt) */}
        <path d="M16 5.7 L29.5 22 L25.9 24.4 L16 11.3 L6.1 24.4 L2.5 22 Z" fill="#1D4ED8" />
        {/* Base plates (Deep Charcoal) */}
        <path d="M10.6 19.9 L15.2 23.3 V30 L7.4 25.2 Z" fill="var(--ink, #0F172A)" />
        <path d="M21.4 19.9 L16.8 23.3 V30 L24.6 25.2 Z" fill="var(--ink, #0F172A)" />
        {/* Signal Amber keystone */}
        <path d="M16 14.75 L19.6 18.3 L16 21.8 L12.4 18.3 Z" fill="#F59E0B" />
      </svg>
      <span
        style={{
          fontFamily: "var(--font-sans, system-ui, sans-serif)",
          fontSize: 15,
          fontWeight: 700,
          letterSpacing: "0.08em",
          lineHeight: 1,
          color: "var(--ink, #0B1220)",
        }}
      >
        AEGIS-PROCURE
      </span>
      <span
        style={{
          fontFamily:
            "var(--font-mono, ui-monospace, SFMono-Regular, Menlo, monospace)",
          fontSize: 10,
          fontWeight: 600,
          letterSpacing: "0.06em",
          lineHeight: 1,
          padding: "3px 5px",
          border: "1px solid var(--ink, #0B1220)",
          color: "var(--ink, #0B1220)",
          borderRadius: 0,
        }}
      >
        MCP
      </span>
    </div>
  );
}
