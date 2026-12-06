import { useEffect, useMemo, useState } from "react";
import type { ReactNode } from "react";
import { ApiError, getProvenance } from "../lib/api";
import type { ArtifactOut, OemEquivalentMatch, PackageProvenanceOut, RunDetailOut } from "../types/contracts";
import Banner from "./ui/Banner";
import Drawer from "./ui/Drawer";
import EmptyState from "./ui/EmptyState";
import Mono from "./ui/Mono";

interface ProvenanceDrawerProps {
  open: boolean;
  onClose(): void;
  packageId: string | null;
  preview: boolean;
  run: RunDetailOut | null;
}

type LoadState =
  | { status: "idle" }
  | { status: "loading" }
  | { status: "error"; error: ApiError | Error }
  | { status: "ok"; data: PackageProvenanceOut };

const PREVIEW_MESSAGE = "Provenance is not available in fixture preview";

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="mb-6">
      <h3 className="mb-2 border-b border-border pb-1 text-xs font-semibold uppercase tracking-wide text-secondary">
        {title}
      </h3>
      <div className="space-y-3 text-sm text-ink">{children}</div>
    </section>
  );
}

function notReported(v: number | null | undefined): string {
  return v === null || v === undefined ? "not reported" : String(v);
}

function isUrl(s: string | null): s is string {
  return !!s && /^https?:\/\//i.test(s.trim());
}

function ArtifactTable({ rows }: { rows: ArtifactOut[] }) {
  if (rows.length === 0) return <div className="text-sm text-muted">No artifacts in this group.</div>;
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-left text-xs">
        <thead className="text-secondary">
          <tr>
            <th className="py-1 pr-2 font-medium">Path</th>
            <th className="py-1 pr-2 font-medium">Kind</th>
            <th className="py-1 pr-2 font-medium">Role</th>
            <th className="py-1 pr-2 text-right font-medium">Size (bytes)</th>
            <th className="py-1 font-medium">SHA-256</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((a) => (
            <tr key={`${a.path}|${a.sha256}`} className="border-t border-border align-top">
              <td className="py-1 pr-2"><Mono>{a.path}</Mono></td>
              <td className="py-1 pr-2">{a.kind}</td>
              <td className="py-1 pr-2">{a.role}</td>
              <td className="num py-1 pr-2 text-right">{a.size_bytes}</td>
              <td className="py-1"><Mono title={a.sha256}>{a.sha256.slice(0, 12)}…</Mono></td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function DocSummary({ label, doc }: { label: string; doc: PackageProvenanceOut["cwicr_provenance"] }) {
  return (
    <div className="rounded-md border border-border p-3">
      <div className="text-xs font-semibold text-secondary">{label}</div>
      <div className="font-semibold">{doc.title ?? "not reported"}</div>
      <p className="text-secondary">{doc.summary ?? "not reported"}</p>
      <div className="mt-1 text-xs text-secondary">
        SHA-256: {doc.sha256 ? <Mono title={doc.sha256}>{doc.sha256.slice(0, 12)}…</Mono> : "not reported"}
      </div>
    </div>
  );
}

export default function ProvenanceDrawer({ open, onClose, packageId, preview, run }: ProvenanceDrawerProps) {
  const [state, setState] = useState<LoadState>({ status: "idle" });

  useEffect(() => {
    if (!open || preview || !packageId) {
      setState({ status: "idle" });
      return;
    }
    const controller = new AbortController();
    let stale = false;
    setState({ status: "loading" });
    getProvenance(packageId, controller.signal).then(
      (data) => {
        if (!stale) setState({ status: "ok", data });
      },
      (error: unknown) => {
        if (stale || controller.signal.aborted) return;
        setState({ status: "error", error: error instanceof Error ? error : new Error(String(error)) });
      },
    );
    return () => {
      stale = true;
      controller.abort();
    };
  }, [open, packageId, preview]);

  const equivalents: OemEquivalentMatch[] | null = run?.result?.schedule_risk_report?.equivalents ?? null;
  const oemCitations = useMemo(
    () => (equivalents ?? []).filter((e) => e.citation?.source_type === "oem_catalog"),
    [equivalents],
  );
  const manualChecks = useMemo(
    () => (equivalents ?? []).filter((e) => e.candidate_description.startsWith("MANUAL_CHECK:")),
    [equivalents],
  );

  let body: ReactNode;
  if (preview) {
    body = <Banner variant="preview">{PREVIEW_MESSAGE}</Banner>;
  } else if (!packageId) {
    body = <EmptyState title="No package selected" note="Select a package to view its provenance." />;
  } else if (state.status === "loading" || state.status === "idle") {
    body = <div className="text-sm text-muted" role="status">Loading provenance…</div>;
  } else if (state.status === "error") {
    const err = state.error;
    const api = err instanceof ApiError ? err : null;
    body = (
      <Banner variant="error" title="Could not load provenance">
        {api && <div>Code: <Mono>{api.code}</Mono></div>}
        <div>{err.message}</div>
        {api?.requestId && <div>Request ID: <Mono>{api.requestId}</Mono></div>}
      </Banner>
    );
  } else {
    const d = state.data;
    const p = d.provenance;
    const rawFiles = d.artifacts.filter((a) => a.role === "raw" && (a.kind === "pdf" || a.kind === "ifc"));
    const cwicrArtifacts = d.artifacts.filter(
      (a) => /cwicr/i.test(a.path) && /sqlite/i.test(`${a.kind} ${a.path}`),
    );
    const syntheticArtifacts = d.artifacts.filter((a) => /packages?|quotes/i.test(a.path) && !cwicrArtifacts.includes(a));
    body = (
      <>
        <Section title="Public-source evidence">
          {run === null ? (
            <div className="text-muted">Load a run to list OEM documentation sources</div>
          ) : oemCitations.length === 0 ? (
            <div className="text-muted">The loaded run cites no OEM catalog sources.</div>
          ) : (
            <ul className="space-y-2">
              {oemCitations.map((e, i) => (
                <li key={`${e.candidate_oem_sku}-${i}`} className="rounded-md border border-border p-2">
                  <div>
                    SKU: <Mono>{e.citation.oem_sku ?? e.candidate_oem_sku}</Mono>
                  </div>
                  <div className="break-all">
                    {isUrl(e.citation.section) ? (
                      <a className="text-accent underline" href={e.citation.section} target="_blank" rel="noreferrer noopener">
                        {e.citation.section}
                      </a>
                    ) : (
                      <span>{e.citation.section ?? "not reported"}</span>
                    )}
                  </div>
                  <div className="text-secondary">“{e.citation.quote}”</div>
                </li>
              ))}
            </ul>
          )}
          <div className="text-xs font-semibold text-secondary">Raw source documents and IFC models</div>
          <ArtifactTable rows={rawFiles} />
        </Section>

        <Section title="Derived estimates">
          <Banner variant="info">
            {p.cwicr?.notice ?? "not reported"}
          </Banner>
          <DocSummary label="CWICR provenance" doc={d.cwicr_provenance} />
          <div className="text-xs font-semibold text-secondary">CWICR SQLite artifact</div>
          <ArtifactTable rows={cwicrArtifacts} />
        </Section>

        <Section title="Synthetic demonstration records">
          <Banner variant="warn" title={p.vendor_registry?.synthetic ? "Vendor registry is synthetic" : "Vendor registry"}>
            {p.vendor_registry?.disclosure ?? "not reported"}
          </Banner>
          <p className="text-secondary">{p.notice}</p>
          <div className="text-xs font-semibold text-secondary">Package and quote artifacts</div>
          <ArtifactTable rows={syntheticArtifacts} />
        </Section>

        <Section title="Unverified information">
          <dl className="space-y-1">
            <div className="flex justify-between gap-3">
              <dt className="text-secondary">OEM catalog families</dt>
              <dd className="num">{notReported(p.oem_catalog?.family_count)}</dd>
            </div>
            <div className="flex justify-between gap-3">
              <dt className="text-secondary">Families with unverified attributes</dt>
              <dd className="num">{notReported(p.oem_catalog?.families_with_unverified_attributes)}</dd>
            </div>
          </dl>
          <p className="text-secondary">Unverified attributes resolve to MANUAL_CHECK.</p>
          {p.oem_catalog?.note && <p className="text-secondary">{p.oem_catalog.note}</p>}
          {manualChecks.length > 0 && (
            <ul className="space-y-1">
              {manualChecks.map((e, i) => (
                <li key={`${e.candidate_oem_sku}-${i}`} className="rounded-md border border-border p-2">
                  <Mono>{e.candidate_oem_sku}</Mono>: {e.candidate_description}
                </li>
              ))}
            </ul>
          )}
        </Section>

        <Section title="All artifacts">
          <ArtifactTable rows={d.artifacts} />
          <DocSummary label="Dataset contract" doc={d.dataset_contract} />
        </Section>
      </>
    );
  }

  return (
    <Drawer open={open} title="Data & Provenance" onClose={onClose} width="40rem">
      {body}
      <Section title="Evidence limitations">
        <p className="text-secondary">
          This view shows deterministic fixture and dataset provenance only. Live model inference is not shown here.
        </p>
      </Section>
    </Drawer>
  );
}
