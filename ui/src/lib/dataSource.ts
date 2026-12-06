/**
 * The ONLY module allowed to import lib/mockFallback (Requirement 5.6).
 * lib/api.ts must never import this file or mockFallback.
 */
import type { PreviewSource } from "../state/store";
import {
  PREVIEW_AUDIT_TRAIL,
  PREVIEW_BENCHMARKS,
  PREVIEW_PACKAGES,
  PREVIEW_PROVENANCE,
  PREVIEW_RUN_DETAIL,
  PREVIEW_RUN_ID,
  PREVIEW_RUN_SUMMARY,
} from "./mockFallback";

function notFound(what: string): Error {
  return new Error(`ILLUSTRATIVE FIXTURE: no preview ${what}`);
}

export const previewSource: PreviewSource = {
  async listPackages() {
    return structuredClone(PREVIEW_PACKAGES);
  },
  async listRuns(packageId) {
    const all = [PREVIEW_RUN_SUMMARY];
    return structuredClone(packageId ? all.filter((r) => r.package_id === packageId) : all);
  },
  async getRun(runId) {
    if (runId !== PREVIEW_RUN_ID) throw notFound("run");
    return structuredClone(PREVIEW_RUN_DETAIL);
  },
  async getAuditTrail(runId) {
    if (runId !== PREVIEW_RUN_ID) throw notFound("audit trail");
    return structuredClone(PREVIEW_AUDIT_TRAIL);
  },
  async getBenchmarks() {
    return structuredClone(PREVIEW_BENCHMARKS);
  },
  async getProvenance(packageId) {
    if (packageId !== PREVIEW_PROVENANCE.package_id) throw notFound("provenance");
    return structuredClone(PREVIEW_PROVENANCE);
  },
};
