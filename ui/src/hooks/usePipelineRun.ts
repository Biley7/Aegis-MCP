/**
 * Pipeline run lifecycle hook (SSE stream, recovery, user-clicked non-streaming fallback).
 * Self-contained reducer. No automatic retry anywhere: every network call is made at
 * most once per user action.
 */
import { useCallback, useEffect, useReducer, useRef } from "react";
import { ApiError, getRun, listRuns, runPipeline } from "../lib/api";
import { streamPipeline, type StreamEndInfo } from "../lib/sse";
import type {
  PipelineErrorEvent,
  PipelineRunRequest,
  PipelineSseEvent,
  RunDetailOut,
} from "../types/contracts";

export type RunPhase =
  | "idle"
  | "running"
  | "completed"
  | "recovered"
  | "interrupted"
  | "error"
  | "cancelled";

export type StageUiStatus = "pending" | "running" | "completed" | "failed" | "skipped";

export interface StageState {
  status: StageUiStatus;
  elapsedMs: number | null;
  verdictSummary: Record<string, string | number | boolean> | null;
  procurementStatus: string | null;
  reason: string | null;
}

export interface RunError {
  status: number;
  code: string;
  message: string;
  requestId: string | null;
  stage?: string | null;
}

export interface PipelineRunState {
  phase: RunPhase;
  stages: Record<string, StageState>;
  runId: string | null;
  run: RunDetailOut | null;
  error: RunError | null;
  malformedCount: number;
  /** True after WAITING_MS without any frame. Never aborts the stream. */
  waitingNotice: boolean;
  recoveredFromPersisted: boolean;
}

export const PIPELINE_STAGE_IDS = [
  "compliance",
  "bid_leveling",
  "schedule_risk",
  "prequalification",
  "validator",
  "hcail_gate",
] as const;

export const WAITING_MS = 60_000;

/** HTTP status for in-stream pipeline_error codes (the stream itself is always HTTP 200). */
const STREAM_ERROR_STATUS: Record<string, number> = {
  AIRGAP_VIOLATION: 403,
  PIPELINE_INPUT_MISSING: 409,
  CLOUD_NOT_CONFIGURED: 422,
  LLM_BACKEND_UNAVAILABLE: 503,
  PIPELINE_STAGE_FAILED: 500,
};

function pendingStage(): StageState {
  return { status: "pending", elapsedMs: null, verdictSummary: null, procurementStatus: null, reason: null };
}

function initialStages(): Record<string, StageState> {
  const out: Record<string, StageState> = {};
  for (const id of PIPELINE_STAGE_IDS) out[id] = pendingStage();
  return out;
}

function initialState(): PipelineRunState {
  return {
    phase: "idle",
    stages: initialStages(),
    runId: null,
    run: null,
    error: null,
    malformedCount: 0,
    waitingNotice: false,
    recoveredFromPersisted: false,
  };
}

type Action =
  | { type: "reset" }
  | { type: "begin" }
  | { type: "begin_fallback" }
  | { type: "event"; ev: PipelineSseEvent }
  | { type: "malformed"; count: number }
  | { type: "waiting" }
  | { type: "phase"; phase: RunPhase; error?: RunError | null; run?: RunDetailOut | null; recovered?: boolean }
  | { type: "run_id"; runId: string };

function toError(cause: unknown): RunError {
  if (cause instanceof ApiError) {
    return {
      status: cause.status,
      code: cause.code,
      message: cause.message,
      requestId: cause.requestId ?? null,
    };
  }
  return {
    status: 0,
    code: "NETWORK_ERROR",
    message: cause instanceof Error ? cause.message : String(cause),
    requestId: null,
  };
}

function streamErrorToRunError(ev: PipelineErrorEvent): RunError {
  return {
    status: STREAM_ERROR_STATUS[ev.code] ?? 500,
    code: ev.code,
    message: ev.message,
    requestId: null,
    stage: ev.stage,
  };
}

/** Fill stage statuses from a persisted run summary (recovery and fallback paths). */
function applyRunSummary(
  stages: Record<string, StageState>,
  run: RunDetailOut,
): Record<string, StageState> {
  const next = { ...stages };
  const list = run.summary?.stages;
  if (!Array.isArray(list)) return next;
  for (const s of list) {
    const prev = next[s.stage] ?? pendingStage();
    next[s.stage] = {
      ...prev,
      status: s.status === "SUCCEEDED" ? "completed" : s.status === "SKIPPED" ? "skipped" : "failed",
      procurementStatus: s.procurement_status ?? prev.procurementStatus,
      reason: s.reason ?? s.error ?? prev.reason,
    };
  }
  return next;
}

function reducer(state: PipelineRunState, action: Action): PipelineRunState {
  switch (action.type) {
    case "reset":
      return initialState();
    case "begin":
      return { ...initialState(), phase: "running" };
    case "begin_fallback":
      return { ...state, phase: "running", error: null, run: null, waitingNotice: false, recoveredFromPersisted: false };
    case "run_id":
      return state.runId === action.runId ? state : { ...state, runId: action.runId };
    case "malformed":
      return { ...state, malformedCount: action.count, waitingNotice: false };
    case "waiting":
      return state.phase === "running" ? { ...state, waitingNotice: true } : state;
    case "phase": {
      const run = action.run === undefined ? state.run : action.run;
      const stages = action.run ? applyRunSummary(state.stages, action.run) : state.stages;
      return {
        ...state,
        phase: action.phase,
        error: action.error === undefined ? state.error : action.error,
        run,
        stages,
        recoveredFromPersisted: action.recovered ?? state.recoveredFromPersisted,
        waitingNotice: false,
      };
    }
    case "event": {
      const ev = action.ev;
      const base: PipelineRunState = {
        ...state,
        runId: typeof ev.run_id === "string" ? ev.run_id : state.runId,
        waitingNotice: false,
      };
      if (ev.type === "stage_started") {
        const prev = state.stages[ev.stage] ?? pendingStage();
        return { ...base, stages: { ...state.stages, [ev.stage]: { ...prev, status: "running" } } };
      }
      if (ev.type === "stage_completed") {
        // SKIPPED stages arrive without a preceding stage_started.
        const prev = state.stages[ev.stage] ?? pendingStage();
        const status: StageUiStatus =
          ev.status === "SUCCEEDED" ? "completed" : ev.status === "SKIPPED" ? "skipped" : "failed";
        return {
          ...base,
          stages: {
            ...state.stages,
            [ev.stage]: {
              status,
              elapsedMs: typeof ev.elapsed_ms === "number" ? ev.elapsed_ms : null,
              verdictSummary: ev.verdict_summary && typeof ev.verdict_summary === "object" ? ev.verdict_summary : null,
              procurementStatus: ev.procurement_status ?? prev.procurementStatus,
              reason: ev.reason ?? null,
            },
          },
        };
      }
      if (ev.type === "pipeline_error") {
        // Only the named stage fails, and only if it has not already reached a final state.
        let stages = state.stages;
        if (ev.stage) {
          const prev = state.stages[ev.stage] ?? pendingStage();
          if (prev.status === "running" || prev.status === "pending") {
            stages = { ...stages, [ev.stage]: { ...prev, status: "failed", reason: prev.reason ?? ev.message } };
          }
        }
        return { ...base, stages, phase: "error", error: streamErrorToRunError(ev) };
      }
      // pipeline_completed: phase is set after getRun succeeds.
      return base;
    }
    default:
      return state;
  }
}

export interface UsePipelineRun {
  state: PipelineRunState;
  start: (body: PipelineRunRequest) => void;
  cancel: () => void;
  runWithoutStreaming: () => void;
  reset: () => void;
}

export function usePipelineRun(): UsePipelineRun {
  const [state, dispatch] = useReducer(reducer, undefined, initialState);

  const stateRef = useRef(state);
  stateRef.current = state;
  const busyRef = useRef(false);
  const genRef = useRef(0);
  const mountedRef = useRef(true);
  const abortRef = useRef<AbortController | null>(null);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const lastBodyRef = useRef<PipelineRunRequest | null>(null);
  const startedAtRef = useRef<number>(0);
  const seenRunIdRef = useRef<string | null>(null);

  const clearTimer = useCallback(() => {
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
  }, []);

  const armTimer = useCallback(
    (gen: number) => {
      clearTimer();
      timerRef.current = setTimeout(() => {
        timerRef.current = null;
        if (gen === genRef.current && mountedRef.current) dispatch({ type: "waiting" });
      }, WAITING_MS);
    },
    [clearTimer],
  );

  /** Abort in-flight work, invalidate its callbacks, release the single-flight lock. */
  const teardown = useCallback(() => {
    genRef.current += 1;
    abortRef.current?.abort();
    abortRef.current = null;
    clearTimer();
    busyRef.current = false;
  }, [clearTimer]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      teardown();
    };
  }, [teardown]);

  const start = useCallback(
    (body: PipelineRunRequest) => {
      if (busyRef.current) return;
      busyRef.current = true;
      const gen = ++genRef.current;
      const controller = new AbortController();
      abortRef.current = controller;
      lastBodyRef.current = body;
      startedAtRef.current = Date.now();
      seenRunIdRef.current = null;
      const live = (): boolean => gen === genRef.current && mountedRef.current;

      dispatch({ type: "begin" });
      armTimer(gen);

      let terminal: PipelineSseEvent | null = null;

      const finish = (): void => {
        if (gen === genRef.current) {
          clearTimer();
          busyRef.current = false;
          abortRef.current = null;
        }
      };

      void (async () => {
        let info: StreamEndInfo;
        try {
          info = await streamPipeline(
            body,
            {
              onEvent: (ev) => {
                if (!live()) return;
                if (typeof ev.run_id === "string") seenRunIdRef.current = ev.run_id;
                if (ev.type === "pipeline_completed" || ev.type === "pipeline_error") terminal = ev;
                armTimer(gen);
                dispatch({ type: "event", ev });
              },
              onMalformed: (count) => {
                if (!live()) return;
                armTimer(gen);
                dispatch({ type: "malformed", count });
              },
            },
            controller.signal,
          );
        } catch (cause) {
          if (live()) dispatch({ type: "phase", phase: "error", error: toError(cause) });
          finish();
          return;
        }
        if (!live()) return;
        if (info.aborted) {
          finish();
          return;
        }
        const runId = seenRunIdRef.current ?? info.lastRunId;
        const term = terminal as PipelineSseEvent | null;

        if (term && term.type === "pipeline_error") {
          // Reducer already set phase "error".
          finish();
          return;
        }
        if (term && term.type === "pipeline_completed") {
          try {
            const run = await getRun(term.run_id);
            if (live()) dispatch({ type: "phase", phase: "completed", run, error: null });
          } catch (cause) {
            if (live()) dispatch({ type: "phase", phase: "error", error: toError(cause) });
          }
          finish();
          return;
        }

        // Stream closed without a terminal event. Never report completion from the close alone.
        if (!runId) {
          dispatch({ type: "phase", phase: "interrupted" });
          finish();
          return;
        }
        try {
          const run = await getRun(runId);
          if (live()) dispatch({ type: "phase", phase: "recovered", run, error: null, recovered: true });
        } catch (cause) {
          if (live()) {
            if (cause instanceof ApiError && cause.status === 404) {
              dispatch({ type: "phase", phase: "interrupted" });
            } else {
              dispatch({ type: "phase", phase: "interrupted", error: toError(cause) });
            }
          }
        }
        finish();
      })();
    },
    [armTimer, clearTimer],
  );

  const cancel = useCallback(() => {
    if (!busyRef.current) return;
    teardown();
    dispatch({ type: "phase", phase: "cancelled" });
  }, [teardown]);

  const reset = useCallback(() => {
    teardown();
    seenRunIdRef.current = null;
    lastBodyRef.current = null;
    dispatch({ type: "reset" });
  }, [teardown]);

  const runWithoutStreaming = useCallback(() => {
    const current = stateRef.current;
    if (busyRef.current) return;
    if (current.phase !== "interrupted" && current.phase !== "error") return;
    const body = lastBodyRef.current;
    if (!body) return;

    busyRef.current = true;
    const gen = ++genRef.current;
    const controller = new AbortController();
    abortRef.current = controller;
    const live = (): boolean => gen === genRef.current && mountedRef.current;
    const finish = (): void => {
      if (gen === genRef.current) {
        busyRef.current = false;
        abortRef.current = null;
      }
    };
    const observed = seenRunIdRef.current ?? current.runId;
    const clickedAt = startedAtRef.current;

    dispatch({ type: "begin_fallback" });

    void (async () => {
      try {
        // Duplicate guard: a run may already be persisted from the interrupted attempt.
        if (observed) {
          try {
            const existing = await getRun(observed, controller.signal);
            if (live()) dispatch({ type: "phase", phase: "recovered", run: existing, error: null, recovered: true });
            finish();
            return;
          } catch (cause) {
            if (!(cause instanceof ApiError && cause.status === 404)) throw cause;
          }
        } else {
          const runs = await listRuns({ package_id: body.package_id, limit: 20 }, controller.signal);
          const created = runs.find((r) => {
            const t = Date.parse(r.created_at);
            return Number.isFinite(t) && t >= clickedAt;
          });
          if (created) {
            const existing = await getRun(created.run_id, controller.signal);
            if (live()) {
              dispatch({ type: "run_id", runId: created.run_id });
              dispatch({ type: "phase", phase: "recovered", run: existing, error: null, recovered: true });
            }
            finish();
            return;
          }
        }
        if (!live()) return;
        const run = await runPipeline(body, controller.signal);
        if (live()) {
          dispatch({ type: "run_id", runId: run.run_id });
          dispatch({ type: "phase", phase: "completed", run, error: null, recovered: false });
        }
      } catch (cause) {
        if (live() && !(cause instanceof DOMException && cause.name === "AbortError")) {
          dispatch({ type: "phase", phase: "error", error: toError(cause) });
        }
      }
      finish();
    })();
  }, []);

  return { state, start, cancel, runWithoutStreaming, reset };
}
