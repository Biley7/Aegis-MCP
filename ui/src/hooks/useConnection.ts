/**
 * Connection lifecycle: probe on mount, passive health poll while live,
 * manual reconnect from preview. Mount this hook exactly once (in App).
 *
 * Rules (design: "Connection and preview state machine"):
 *  - getHealth() is the first request. Nothing else is sent before it resolves.
 *  - Success -> live (status "degraded" is still live, flagged in the store).
 *  - Failure (status 0 or non-2xx, or any thrown error) -> preview.
 *  - Poll every 15 s ONLY while live; 2 consecutive failures -> preview.
 *  - No automatic reconnection from preview; reconnect() is user-driven.
 */
import { useCallback, useEffect, useRef } from "react";
import * as api from "../lib/api";
import {
  selectCanAct,
  selectIsPreview,
  useAppStore,
  type Action,
  type AppState,
  type ConnectionState,
  type PreviewSource,
} from "../state/store";
import type { HealthOut } from "../types/contracts";

export const HEALTH_POLL_INTERVAL_MS = 15_000;
export const HEALTH_FAILURES_BEFORE_PREVIEW = 2;

type Dispatch = (action: Action) => void;

function describe(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function isAbort(error: unknown): boolean {
  return error instanceof DOMException && error.name === "AbortError";
}

/** Live data orchestration: packages, then runs for the package, plus benchmarks. */
export async function loadLiveData(
  dispatch: Dispatch,
  packageId?: string,
  signal?: AbortSignal,
): Promise<void> {
  const errors: string[] = [];
  const [pkgRes, benchRes] = await Promise.allSettled([
    api.listPackages(signal),
    api.getBenchmarks(signal),
  ]);
  if (signal?.aborted) return;

  const packages = pkgRes.status === "fulfilled" ? pkgRes.value : undefined;
  if (pkgRes.status === "rejected") errors.push(`packages: ${describe(pkgRes.reason)}`);
  const benchmarks = benchRes.status === "fulfilled" ? benchRes.value : undefined;
  if (benchRes.status === "rejected") errors.push(`benchmarks: ${describe(benchRes.reason)}`);

  const resolvedId =
    packageId && packages?.some((p) => p.package_id === packageId)
      ? packageId
      : (packages?.[0]?.package_id ?? packageId);

  let history;
  if (resolvedId) {
    try {
      history = await api.listRuns({ package_id: resolvedId }, signal);
    } catch (e) {
      if (signal?.aborted || isAbort(e)) return;
      errors.push(`runs: ${describe(e)}`);
    }
  }
  if (signal?.aborted) return;

  dispatch({
    type: "DATA_LOADED",
    payload: { source: "live", packages, history, benchmarks, errors },
  });
}

/** Preview data orchestration through the injected PreviewSource (type only here). */
export async function loadPreviewData(
  source: PreviewSource,
  dispatch: Dispatch,
  packageId?: string,
  signal?: AbortSignal,
): Promise<void> {
  const errors: string[] = [];
  const [pkgRes, benchRes] = await Promise.allSettled([
    source.listPackages(),
    source.getBenchmarks(),
  ]);
  if (signal?.aborted) return;

  const packages = pkgRes.status === "fulfilled" ? pkgRes.value : undefined;
  if (pkgRes.status === "rejected") errors.push(`packages: ${describe(pkgRes.reason)}`);
  const benchmarks = benchRes.status === "fulfilled" ? benchRes.value : undefined;
  if (benchRes.status === "rejected") errors.push(`benchmarks: ${describe(benchRes.reason)}`);

  const resolvedId =
    packageId && packages?.some((p) => p.package_id === packageId)
      ? packageId
      : (packages?.[0]?.package_id ?? packageId);

  let history;
  try {
    history = await source.listRuns(resolvedId);
  } catch (e) {
    errors.push(`runs: ${describe(e)}`);
  }
  if (signal?.aborted) return;

  dispatch({
    type: "DATA_LOADED",
    payload: { source: "preview", packages, history, benchmarks, errors },
  });
}

export interface UseConnection {
  connection: ConnectionState;
  health: HealthOut | null;
  /** Health said "degraded": still live, show a warning. */
  degraded: boolean;
  isPreview: boolean;
  canAct: boolean;
  /** User-driven: preview -> reconnecting -> live, or back to preview. */
  reconnect: () => Promise<void>;
  /** Reload data for the current connection (live API or injected preview source). */
  reload: (packageId?: string) => Promise<void>;
}

export function useConnection(): UseConnection {
  const { state, dispatch, previewSource } = useAppStore();

  // Latest values for async callbacks without re-subscribing effects.
  const stateRef = useRef<AppState>(state);
  stateRef.current = state;
  const previewRef = useRef<PreviewSource | null>(previewSource);
  previewRef.current = previewSource;

  const abortRef = useRef<AbortController | null>(null);
  const generationRef = useRef(0);
  const reconnectingRef = useRef(false);

  const enterLive = useCallback(
    async (health: HealthOut, signal: AbortSignal) => {
      dispatch({ type: "CONNECTION_LIVE", health });
      await loadLiveData(dispatch, stateRef.current.selection.packageId, signal);
    },
    [dispatch],
  );

  const enterPreview = useCallback(
    async (signal: AbortSignal) => {
      dispatch({ type: "CONNECTION_PREVIEW" });
      const source = previewRef.current;
      if (source) {
        await loadPreviewData(source, dispatch, stateRef.current.selection.packageId, signal);
      }
    },
    [dispatch],
  );

  const newController = useCallback(() => {
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    generationRef.current += 1;
    return controller;
  }, []);

  // Probe on mount: getHealth() is the very first request.
  useEffect(() => {
    const controller = newController();
    let cancelled = false;
    (async () => {
      let health: HealthOut;
      try {
        health = await api.getHealth(controller.signal);
      } catch (e) {
        if (cancelled || isAbort(e)) return;
        await enterPreview(controller.signal);
        return;
      }
      if (cancelled) return;
      await enterLive(health, controller.signal);
    })().catch(() => {
      /* loaders record their own errors; nothing else to do */
    });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [enterLive, enterPreview, newController]);

  // Passive health poll, only while live.
  const isLive = state.connection === "live";
  useEffect(() => {
    if (!isLive) return;
    let failures = 0;
    let inFlight = false;
    let stopped = false;
    const controller = new AbortController();

    const tick = async () => {
      if (inFlight || stopped) return;
      inFlight = true;
      try {
        const health = await api.getHealth(controller.signal);
        if (stopped) return;
        failures = 0;
        dispatch({ type: "HEALTH_UPDATED", health });
      } catch (e) {
        if (stopped || isAbort(e)) return;
        failures += 1;
        if (failures >= HEALTH_FAILURES_BEFORE_PREVIEW) {
          stopped = true;
          window.clearInterval(timer);
          const next = newController();
          await enterPreview(next.signal);
        }
      } finally {
        inFlight = false;
      }
    };

    const timer = window.setInterval(() => {
      void tick();
    }, HEALTH_POLL_INTERVAL_MS);

    return () => {
      stopped = true;
      window.clearInterval(timer);
      controller.abort();
    };
  }, [isLive, dispatch, enterPreview, newController]);

  // Abort anything outstanding on unmount.
  useEffect(() => () => abortRef.current?.abort(), []);

  const reconnect = useCallback(async () => {
    if (stateRef.current.connection !== "preview" || reconnectingRef.current) return;
    reconnectingRef.current = true;
    const controller = newController();
    dispatch({ type: "CONNECTION_RECONNECTING" });
    try {
      let health: HealthOut;
      try {
        health = await api.getHealth(controller.signal);
      } catch (e) {
        if (isAbort(e)) return;
        await enterPreview(controller.signal);
        return;
      }
      await enterLive(health, controller.signal);
    } finally {
      reconnectingRef.current = false;
    }
  }, [dispatch, enterLive, enterPreview, newController]);

  const reload = useCallback(
    async (packageId?: string) => {
      const current = stateRef.current;
      const id = packageId ?? current.selection.packageId;
      const signal = abortRef.current?.signal;
      if (current.connection === "live") {
        await loadLiveData(dispatch, id, signal);
      } else if (selectIsPreview(current) && previewRef.current) {
        await loadPreviewData(previewRef.current, dispatch, id, signal);
      }
    },
    [dispatch],
  );

  return {
    connection: state.connection,
    health: state.health,
    degraded: state.degraded,
    isPreview: selectIsPreview(state),
    canAct: selectCanAct(state),
    reconnect,
    reload,
  };
}
