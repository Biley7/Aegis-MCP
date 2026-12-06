/**
 * Framework-free SSE reader for POST /api/pipeline/run/stream.
 * Uses fetch + ReadableStream because EventSource cannot POST a body.
 * No fixtures or mock fallback here.
 */
import type { PipelineRunRequest, PipelineSseEvent } from "../types/contracts";
import { ApiError, networkError, parseApiError, PIPELINE_STREAM_PATH, pipelineStreamRequest } from "./api";

export interface StreamHandlers {
  /** Called once per valid, non-duplicate event. frameId is the SSE `id:` or null. */
  onEvent(ev: PipelineSseEvent, frameId: number | null): void;
  /** Called with the running malformed-frame count each time a frame is rejected. */
  onMalformed(count: number): void;
}

export interface StreamEndInfo {
  /** True only if the server closed the stream normally (no abort, no read error). */
  closedCleanly: boolean;
  /** True if a pipeline_completed or pipeline_error event was delivered. */
  sawTerminal: boolean;
  /** True if the caller's AbortSignal ended the stream. */
  aborted: boolean;
  malformedCount: number;
  /** run_id of the last delivered event, or null. */
  lastRunId: string | null;
}

const KNOWN_TYPES: ReadonlySet<string> = new Set([
  "stage_started",
  "stage_completed",
  "pipeline_completed",
  "pipeline_error",
]);

function isAbort(cause: unknown, signal: AbortSignal): boolean {
  if (signal.aborted) return true;
  return typeof cause === "object" && cause !== null && (cause as { name?: string }).name === "AbortError";
}

interface RawFrame {
  id: string | null;
  event: string | null;
  data: string | null;
}

/** Parse one frame's text (already \n-normalized). Returns null for comment-only/empty frames. */
function parseFrame(text: string): RawFrame | null {
  let id: string | null = null;
  let event: string | null = null;
  const data: string[] = [];
  for (const line of text.split("\n")) {
    if (line === "" || line.startsWith(":")) continue;
    const colon = line.indexOf(":");
    const field = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? "" : line.slice(colon + 1);
    if (value.startsWith(" ")) value = value.slice(1);
    if (field === "id") id = value;
    else if (field === "event") event = value;
    else if (field === "data") data.push(value);
  }
  if (data.length === 0) return null;
  return { id, event, data: data.join("\n") };
}

function validate(frame: RawFrame): PipelineSseEvent | null {
  let parsed: unknown;
  try {
    parsed = JSON.parse(frame.data ?? "");
  } catch {
    return null;
  }
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) return null;
  const type = (parsed as { type?: unknown }).type;
  if (typeof type !== "string" || !KNOWN_TYPES.has(type)) return null;
  if (frame.event !== type) return null;
  return parsed as PipelineSseEvent;
}

function dedupeKey(ev: PipelineSseEvent): string {
  if (ev.type === "pipeline_completed" || ev.type === "pipeline_error") return ev.type;
  return `${ev.type}:${String(ev.stage)}`;
}

export async function streamPipeline(
  body: PipelineRunRequest,
  handlers: StreamHandlers,
  signal: AbortSignal,
): Promise<StreamEndInfo> {
  const info: StreamEndInfo = {
    closedCleanly: false,
    sawTerminal: false,
    aborted: false,
    malformedCount: 0,
    lastRunId: null,
  };

  let response: Response;
  try {
    response = await fetch(PIPELINE_STREAM_PATH, { ...pipelineStreamRequest(body), signal });
  } catch (cause) {
    if (isAbort(cause, signal)) return { ...info, aborted: true };
    throw networkError(cause);
  }
  if (response.status !== 200) throw await parseApiError(response);
  if (!response.body) {
    throw new ApiError(response.status, "INVALID_RESPONSE", "Stream response had no body");
  }

  const seenIds = new Set<number>();
  const seenKeys = new Set<string>();

  const dispatch = (text: string): void => {
    const frame = parseFrame(text);
    if (frame === null) return;
    const ev = validate(frame);
    if (ev === null) {
      info.malformedCount += 1;
      handlers.onMalformed(info.malformedCount);
      return;
    }
    let frameId: number | null = null;
    if (frame.id !== null && /^-?\d+$/.test(frame.id.trim())) frameId = Number(frame.id.trim());
    if (frameId !== null && seenIds.has(frameId)) return;
    const key = dedupeKey(ev);
    if (seenKeys.has(key)) return;
    if (frameId !== null) seenIds.add(frameId);
    seenKeys.add(key);
    info.lastRunId = typeof ev.run_id === "string" ? ev.run_id : info.lastRunId;
    if (ev.type === "pipeline_completed" || ev.type === "pipeline_error") info.sawTerminal = true;
    handlers.onEvent(ev, frameId);
  };

  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  const drain = (final: boolean): void => {
    // Hold back a trailing \r: it may be the first half of \r\n split across chunks.
    let held = "";
    if (!final && buffer.endsWith("\r")) {
      held = "\r";
      buffer = buffer.slice(0, -1);
    }
    buffer = buffer.replace(/\r\n|\r/g, "\n");
    let idx: number;
    while ((idx = buffer.indexOf("\n\n")) !== -1) {
      const text = buffer.slice(0, idx);
      buffer = buffer.slice(idx + 2);
      dispatch(text);
    }
    if (final) {
      if (buffer.trim() !== "") dispatch(buffer);
      buffer = "";
    } else {
      buffer += held;
    }
  };

  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      drain(false);
    }
    buffer += decoder.decode();
    drain(true);
    info.closedCleanly = true;
  } catch (cause) {
    if (isAbort(cause, signal)) {
      info.aborted = true;
    }
    // Any other mid-stream read failure leaves closedCleanly=false so the caller
    // can recover via lastRunId (e.g. GET /api/runs/{id}).
  } finally {
    try {
      reader.releaseLock();
    } catch {
      /* ignore */
    }
  }
  return info;
}
