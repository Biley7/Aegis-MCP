import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import type { ProvenanceCitation } from "../types/contracts";

interface CitationPopoverProps {
  citation: ProvenanceCitation;
  label?: string;
}

const present = (v: unknown): boolean =>
  v !== null && v !== undefined && !(typeof v === "string" && v.trim() === "");

const isHttp = (s: string): boolean => /^https?:\/\//i.test(s);

export default function CitationPopover({ citation, label }: CitationPopoverProps) {
  const [open, setOpen] = useState(false);
  const [alignRight, setAlignRight] = useState(false);
  const rootRef = useRef<HTMLSpanElement>(null);
  const btnRef = useRef<HTMLButtonElement>(null);
  const popRef = useRef<HTMLDivElement>(null);
  const id = useId();

  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setOpen(false);
        btnRef.current?.focus();
      }
    };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  // Keep the popover inside the viewport horizontally.
  useLayoutEffect(() => {
    if (!open) return;
    const btn = btnRef.current;
    const pop = popRef.current;
    if (!btn || !pop) return;
    const left = btn.getBoundingClientRect().left;
    setAlignRight(left + pop.offsetWidth > window.innerWidth - 8);
  }, [open]);

  const c = citation;
  const rows: Array<[string, ReactNode]> = [];
  const add = (name: string, value: unknown, node?: ReactNode) => {
    if (present(value)) rows.push([name, node ?? String(value)]);
  };
  add("source_type", c.source_type);
  add("doc_id", c.doc_id);
  add("page_no", c.page_no);
  add("row_idx", c.row_idx);
  if (Array.isArray(c.bbox) && c.bbox.length === 4) {
    add("bbox", c.bbox, `[${c.bbox.join(", ")}]`);
  }
  add("ifc_guid", c.ifc_guid);
  add("cwicr_id", c.cwicr_id);
  add("oem_sku", c.oem_sku);
  if (present(c.section)) {
    const s = (c.section as string).trim();
    add(
      "section",
      s,
      isHttp(s) ? (
        <a href={s} target="_blank" rel="noopener noreferrer" className="underline">
          {s}
        </a>
      ) : (
        s
      ),
    );
  }

  const buttonText = label ?? c.doc_id;

  return (
    <span ref={rootRef} className="relative inline-block">
      <button
        ref={btnRef}
        type="button"
        className="mono rounded border border-border px-1.5 py-0.5 text-xs text-ink"
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-controls={open ? id : undefined}
        onClick={() => setOpen((o) => !o)}
      >
        {buttonText}
      </button>
      {open && (
        <div
          ref={popRef}
          id={id}
          role="dialog"
          aria-label="Citation details"
          className={`absolute top-full z-50 mt-1 w-80 max-w-[90vw] rounded border border-border bg-panel p-3 text-left text-xs text-ink shadow-lg ${
            alignRight ? "right-0" : "left-0"
          }`}
        >
          <dl className="m-0 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1">
            {rows.map(([name, node]) => (
              <div key={name} className="contents">
                <dt className="text-secondary">{name}</dt>
                <dd className={`m-0 break-all ${name === "section" ? "" : "mono num"}`}>{node}</dd>
              </div>
            ))}
          </dl>
          {present(c.quote) && (
            <blockquote className="mt-2 border-l-2 border-border pl-2 text-secondary">
              {c.quote}
            </blockquote>
          )}
        </div>
      )}
    </span>
  );
}
