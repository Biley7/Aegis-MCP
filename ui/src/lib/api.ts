/**
 * Typed REST client for the Spec 3 FastAPI backend.
 * Relative URLs under /api (Vite dev proxy). No fixtures or mock fallback here.
 */
import type {
  ApiErrorBody,
  AuditTrailOut,
  AuthorizationResponseOut,
  BenchmarksResponse,
  DecisionResponseOut,
  FinalAuthorizationRequest,
  GateStatus,
  HealthOut,
  HumanDecisionRequest,
  PackageOut,
  PackageProvenanceOut,
  PipelineRunRequest,
  RunDetailOut,
  RunSummaryOut,
} from "../types/contracts";

export const API_BASE = "/api";
export const PIPELINE_STREAM_PATH = `${API_BASE}/pipeline/run/stream`;

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly requestId?: string;

  constructor(status: number, code: string, message: string, requestId?: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.requestId = requestId;
    Object.setPrototypeOf(this, ApiError.prototype);
  }
}

function isErrorBody(value: unknown): value is ApiErrorBody {
  if (typeof value !== "object" || value === null) return false;
  const err = (value as { error?: unknown }).error;
  if (typeof err !== "object" || err === null) return false;
  const e = err as Record<string, unknown>;
  return typeof e.code === "string" && typeof e.message === "string";
}

/** Convert a non-2xx response into an ApiError. Shared with sse.ts. */
export async function parseApiError(response: Response): Promise<ApiError> {
  let body: unknown = null;
  let text = "";
  try {
    text = await response.text();
    body = text ? JSON.parse(text) : null;
  } catch {
    body = null;
  }
  if (isErrorBody(body)) {
    const { code, message, request_id } = body.error;
    return new ApiError(
      response.status,
      code,
      message,
      typeof request_id === "string" ? request_id : undefined,
    );
  }
  const message = response.statusText || text.slice(0, 200) || `HTTP ${response.status}`;
  return new ApiError(response.status, `HTTP_${response.status}`, message);
}

export function networkError(cause: unknown): ApiError {
  const detail = cause instanceof Error ? cause.message : String(cause);
  return new ApiError(0, "NETWORK_ERROR", `Network error: ${detail}`);
}

interface RequestOptions {
  signal?: AbortSignal;
}

async function request<T>(
  path: string,
  init: RequestInit = {},
  options: RequestOptions = {},
): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`${API_BASE}${path}`, {
      ...init,
      headers: { Accept: "application/json", ...(init.headers ?? {}) },
      signal: options.signal,
    });
  } catch (cause) {
    // Preserve caller aborts so they can be told apart from network failures.
    if (cause instanceof DOMException && cause.name === "AbortError") throw cause;
    throw networkError(cause);
  }
  if (!response.ok) throw await parseApiError(response);
  try {
    return (await response.json()) as T;
  } catch (cause) {
    throw new ApiError(
      response.status,
      "INVALID_RESPONSE",
      `Response was not valid JSON: ${cause instanceof Error ? cause.message : String(cause)}`,
    );
  }
}

function postJson<T>(path: string, body: unknown, options?: RequestOptions): Promise<T> {
  return request<T>(
    path,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
    options,
  );
}

const enc = encodeURIComponent;

export function getHealth(signal?: AbortSignal): Promise<HealthOut> {
  return request<HealthOut>("/health", {}, { signal });
}

export function listPackages(signal?: AbortSignal): Promise<PackageOut[]> {
  return request<PackageOut[]>("/packages", {}, { signal });
}

export function getProvenance(id: string, signal?: AbortSignal): Promise<PackageProvenanceOut> {
  return request<PackageProvenanceOut>(`/packages/${enc(id)}/provenance`, {}, { signal });
}

export interface ListRunsQuery {
  package_id?: string;
  gate_status?: GateStatus;
  limit?: number;
}

export function listRuns(q: ListRunsQuery = {}, signal?: AbortSignal): Promise<RunSummaryOut[]> {
  const params = new URLSearchParams();
  if (q.package_id !== undefined) params.set("package_id", q.package_id);
  if (q.gate_status !== undefined) params.set("gate_status", q.gate_status);
  if (q.limit !== undefined) params.set("limit", String(q.limit));
  const qs = params.toString();
  return request<RunSummaryOut[]>(`/runs${qs ? `?${qs}` : ""}`, {}, { signal });
}

export function getRun(id: string, signal?: AbortSignal): Promise<RunDetailOut> {
  return request<RunDetailOut>(`/runs/${enc(id)}`, {}, { signal });
}

export function postDecision(
  id: string,
  body: HumanDecisionRequest,
  signal?: AbortSignal,
): Promise<DecisionResponseOut> {
  return postJson<DecisionResponseOut>(`/runs/${enc(id)}/hcail-decision`, body, { signal });
}

export function authorize(
  id: string,
  body: FinalAuthorizationRequest,
  signal?: AbortSignal,
): Promise<AuthorizationResponseOut> {
  return postJson<AuthorizationResponseOut>(`/runs/${enc(id)}/authorize`, body, { signal });
}

export function getAuditTrail(id: string, signal?: AbortSignal): Promise<AuditTrailOut> {
  return request<AuditTrailOut>(`/runs/${enc(id)}/audit-trail`, {}, { signal });
}

export function getBenchmarks(signal?: AbortSignal): Promise<BenchmarksResponse> {
  return request<BenchmarksResponse>("/benchmarks", {}, { signal });
}

/** Non-streaming run (user-clicked fallback only). */
export function runPipeline(body: PipelineRunRequest, signal?: AbortSignal): Promise<RunDetailOut> {
  return postJson<RunDetailOut>("/pipeline/run", body, { signal });
}

/** RequestInit for the SSE POST; sse.ts adds the AbortSignal and calls fetch. */
export function pipelineStreamRequest(body: PipelineRunRequest): RequestInit {
  return {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
    body: JSON.stringify(body),
  };
}
