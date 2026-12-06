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
        width={28}
        height={28}
        viewBox="0 0 28 28"
        fill="none"
        aria-hidden="true"
        focusable="false"
        style={{ display: "block", flex: "none" }}
      >
        {/* Chamfered shield */}
        <path
          d="M8 2 H20 L26 8 V16 L14 26 L2 16 V8 Z"
          stroke="currentColor"
          strokeWidth={1.5}
          strokeLinejoin="miter"
          fill="none"
        />
        {/* Isometric structural A: 30-degree legs, crossbar */}
        <path
          d="M8 19 L14 6.5 L20 19"
          stroke="var(--accent, #1D4ED8)"
          strokeWidth={1.75}
          strokeLinejoin="miter"
          strokeLinecap="butt"
          fill="none"
        />
        <path
          d="M10.2 15 H17.8"
          stroke="var(--accent, #1D4ED8)"
          strokeWidth={1.75}
          strokeLinecap="butt"
        />
        {/* Signal Amber keystone */}
        <path d="M14 9.5 L16.25 12.5 L14 15.5 L11.75 12.5 Z" fill="#F59E0B" />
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
