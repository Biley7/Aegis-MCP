import { useMemo, useState } from "react";
import type { ClauseAuditResult, ProvenanceCitation, RunDetailOut } from "../types/contracts";
import Banner from "./ui/Banner";
import EmptyState from "./ui/EmptyState";
import Mono from "./ui/Mono";
import Panel from "./ui/Panel";
import VerdictBadge from "./ui/VerdictBadge";
import CitationPopover from "./CitationPopover";

interface BimComplianceViewProps {
  run: RunDetailOut;
  preview: boolean;
}

export const DELTA_NOTICE =
  "Structured quantity and property-set deltas (Rev A → Rev B) are not provided by the API; only cited Rev A/Rev B property values are shown.";

export const AUTHORITY_RULE = "RFI > Addendum > BIM Rev B > Base Spec";

/** Split at the LAST '::'. Ids without a separator have no subject. */
export function splitRequirementId(id: string): { subject: string; clause: string } {
  const i = id.lastIndexOf("::");
  if (i < 0) return { subject: "(unscoped)", clause: id };
  return { subject: id.slice(0, i), clause: id.slice(i + 2) };
}

function citationKey(c: ProvenanceCitation): string {
  return [c.ifc_guid ?? "", c.doc_id, c.section ?? "", c.quote].join("\u0001");
}

function fmt(v: unknown): string {
  if (v === null || v === undefined) return "not supplied";
  if (Array.isArray(v)) return v.join(", ");
  return String(v);
}

function ValueText({ value }: { value: unknown }) {
  return typeof value === "number" ? <span className="num">{value}</span> : <span>{fmt(value)}</span>;
}

interface Row {
  subject: string;
  isBim: boolean;
  cells: Map<string, ClauseAuditResult[]>;
}

export default function BimComplianceView({ run, preview }: BimComplianceViewProps) {
  const results: ClauseAuditResult[] = run?.result?.compliance_report?.results ?? [];
  const [selected, setSelected] = useState<string | null>(null);

  const { rows, clauses } = useMemo(() => {
    const bySubject = new Map<string, Row>();
    const clauseSet: string[] = [];
    for (const r of results) {
      const { subject, clause } = splitRequirementId(r.requirement_id);
      if (!clauseSet.includes(clause)) clauseSet.push(clause);
      let row = bySubject.get(subject);
      if (!row) {
        row = { subject, isBim: false, cells: new Map() };
        bySubject.set(subject, row);
      }
      if ((r.citations ?? []).some((c) => c.source_type === "ifc_bim" && c.ifc_guid === subject)) {
        row.isBim = true;
      }
      const list = row.cells.get(clause) ?? [];
      list.push(r);
      row.cells.set(clause, list);
    }
    return { rows: [...bySubject.values()], clauses: clauseSet };
  }, [results]);

  const bimGroups = useMemo(() => {
    const seen = new Set<string>();
    const all: ProvenanceCitation[] = [];
    const add = (c: ProvenanceCitation) => {
      if (c.source_type !== "ifc_bim" || !c.ifc_guid) return;
      const k = citationKey(c);
      if (seen.has(k)) return;
      seen.add(k);
      all.push(c);
    };
    (run?.result?.provenance ?? []).forEach(add);
    results.forEach((r) => (r.citations ?? []).forEach(add));
    const byGuid = new Map<string, ProvenanceCitation[]>();
    for (const c of all) {
      const key = c.ifc_guid as string;
      byGuid.set(key, [...(byGuid.get(key) ?? []), c]);
    }
    const revisions = [...new Set(all.map((c) => c.doc_id))].sort();
    return { byGuid, revisions };
  }, [run, results]);

  const sections: Array<{ title: string; rows: Row[] }> = [
    { title: "Vendors", rows: rows.filter((r) => !r.isBim) },
    { title: "BIM elements (IFC GUID)", rows: rows.filter((r) => r.isBim) },
  ];

  const selectedResults: ClauseAuditResult[] = (() => {
    if (!selected) return [];
    const [subject, clause] = selected.split("\u0001");
    return rows.find((r) => r.subject === subject)?.cells.get(clause ?? "") ?? [];
  })();

  return (
    <div className="flex flex-col gap-4" data-testid="bim-compliance-view">
      {preview && (
        <div>
          <span
            className="mono border border-border px-1.5 py-0.5 text-[11px] font-semibold tracking-wide text-muted"
            title="Fixture data, not a real run"
          >
            ILLUSTRATIVE
          </span>
        </div>
      )}

      <Banner variant="warn" title="Revision deltas not available">
        {DELTA_NOTICE}
      </Banner>

      <Panel title="Compliance matrix (subject × clause)">
        {results.length === 0 ? (
          <EmptyState title="No compliance results" note="This run has no clause audit results to display." />
        ) : (
          <div className="flex flex-col gap-4">
            {sections.map(
              (sec) =>
                sec.rows.length > 0 && (
                  <div key={sec.title} className="overflow-x-auto">
                    <div className="mb-1 text-xs font-semibold uppercase tracking-wide text-muted">{sec.title}</div>
                    <table className="w-full border-collapse text-sm">
                      <thead>
                        <tr>
                          <th className="border-b border-border px-2 py-1.5 text-left font-medium text-muted">
                            Subject
                          </th>
                          {clauses.map((c) => (
                            <th
                              key={c}
                              className="border-b border-border px-2 py-1.5 text-left font-medium text-muted"
                            >
                              <Mono>{c}</Mono>
                            </th>
                          ))}
                        </tr>
                      </thead>
                      <tbody>
                        {sec.rows.map((row) => (
                          <tr key={row.subject}>
                            <td className="border-b border-border px-2 py-1.5 align-top">
                              <Mono>{row.subject}</Mono>
                            </td>
                            {clauses.map((clause) => {
                              const cell = row.cells.get(clause);
                              const key = `${row.subject}\u0001${clause}`;
                              return (
                                <td key={clause} className="border-b border-border px-2 py-1.5 align-top">
                                  {!cell ? (
                                    <span className="text-muted">-</span>
                                  ) : (
                                    <button
                                      type="button"
                                      className="flex flex-col items-start gap-1 text-left"
                                      aria-expanded={selected === key}
                                      onClick={() => setSelected(selected === key ? null : key)}
                                    >
                                      {cell.map((r, i) => (
                                        <span key={i} className="flex flex-col items-start gap-0.5">
                                          <VerdictBadge verdict={r.verdict} />
                                          <span className="text-xs text-secondary">
                                            claimed <ValueText value={r.claimed_value} /> / required{" "}
                                            <ValueText value={r.required_value} />
                                          </span>
                                        </span>
                                      ))}
                                    </button>
                                  )}
                                </td>
                              );
                            })}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ),
            )}

            {selected && selectedResults.length > 0 && (
              <div className="rounded-md border border-border p-3" data-testid="clause-detail">
                {selectedResults.map((r, i) => (
                  <div key={i} className="flex flex-col gap-2">
                    <div className="flex items-center gap-2">
                      <Mono>{r.requirement_id}</Mono>
                      <VerdictBadge verdict={r.verdict} />
                    </div>
                    <div className="text-xs font-semibold uppercase tracking-wide text-muted">Rationale</div>
                    <p className="whitespace-pre-wrap text-sm text-ink">{r.rationale}</p>
                    <div className="flex flex-wrap items-center gap-2">
                      {(r.citations ?? []).length === 0 ? (
                        <span className="text-sm text-muted">No citations</span>
                      ) : (
                        r.citations.map((c, j) => (
                          <CitationPopover key={j} citation={c} label={c.ifc_guid ?? c.doc_id} />
                        ))
                      )}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
      </Panel>

      <Panel title="BIM Rev A / Rev B cited property values">
        {bimGroups.byGuid.size === 0 ? (
          <EmptyState title="No BIM citations" note="No ifc_bim citations were supplied for this run." />
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full border-collapse text-sm">
              <thead>
                <tr>
                  <th className="border-b border-border px-2 py-1.5 text-left font-medium text-muted">IFC GUID</th>
                  {bimGroups.revisions.map((rev) => (
                    <th key={rev} className="border-b border-border px-2 py-1.5 text-left font-medium text-muted">
                      <Mono>{rev}</Mono>
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {[...bimGroups.byGuid.entries()].map(([guid, cites]) => (
                  <tr key={guid}>
                    <td className="border-b border-border px-2 py-1.5 align-top">
                      <Mono>{guid}</Mono>
                    </td>
                    {bimGroups.revisions.map((rev) => {
                      const inRev = cites.filter((c) => c.doc_id === rev);
                      return (
                        <td key={rev} className="border-b border-border px-2 py-1.5 align-top">
                          {inRev.length === 0 ? (
                            <span className="text-muted">not cited</span>
                          ) : (
                            <ul className="flex flex-col gap-1.5">
                              {inRev.map((c, i) => (
                                <li key={i} className="flex flex-col gap-0.5">
                                  <span className="text-xs text-muted">
                                    property: {c.section ? <Mono>{c.section}</Mono> : "not supplied"}
                                  </span>
                                  <span className="text-sm text-ink">{c.quote}</span>
                                  <CitationPopover citation={c} label="source" />
                                </li>
                              ))}
                            </ul>
                          )}
                        </td>
                      );
                    })}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Panel>

      <Panel title="Authority precedence">
        <div className="text-xs font-semibold uppercase tracking-wide text-muted">
          Architecture rule (not run data)
        </div>
        <div className="mono mt-1 text-sm text-ink">{AUTHORITY_RULE}</div>
      </Panel>
    </div>
  );
}
