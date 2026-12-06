/**
 * Application store: one useReducer in a React context.
 *
 * Connection rules (design: "Connection and preview state machine"):
 *  - Switching to `live` replaces the data slice with an empty one in the same
 *    reducer action, so preview data can never render beside live data.
 *  - Switching to `preview` does the same for live data.
 *  - Every data item is wrapped in `Tagged<T>` with `source: 'live' | 'preview'`.
 *    The reducer rejects data whose source does not match the current connection
 *    (late responses from a previous connection), and `selectDataSource` throws
 *    if a mixed slice is ever observed.
 *
 * This module never imports lib/mockFallback. Preview data arrives through the
 * `PreviewSource` interface injected into the provider (implemented in 5.2).
 */
import {
  createContext,
  useContext,
  useMemo,
  useReducer,
  type Dispatch,
  type ReactNode,
} from "react";
import type {
  AegisMode,
  AuditTrailOut,
  BenchmarksResponse,
  HealthOut,
  LlmBackend,
  PackageOut,
  PackageProvenanceOut,
  RunDetailOut,
  RunSummaryOut,
} from "../types/contracts";
import { getTheme, type Theme } from "../lib/theme";

/* ------------------------------------------------------------------ types */

export type ConnectionState = "probing" | "live" | "preview" | "reconnecting";
export type DataSourceTag = "live" | "preview";
export type ActiveView =
  | "summary"
  | "bim"
  | "bids"
  | "schedule"
  | "hcail"
  | "benchmark";

export interface Tagged<T> {
  source: DataSourceTag;
  value: T;
}

export interface Selection {
  packageId: string;
  mode: AegisMode;
  backend: LlmBackend;
}

export interface UiState {
  theme: Theme;
  provenanceOpen: boolean;
  activeView: ActiveView;
}

export interface AppState {
  connection: ConnectionState;
  /** True when the last health response had status "degraded" (still live). */
  degraded: boolean;
  health: HealthOut | null;
  packages: Tagged<PackageOut>[];
  selection: Selection;
  history: Tagged<RunSummaryOut>[];
  currentRun: Tagged<RunDetailOut> | null;
  auditTrail: Tagged<AuditTrailOut> | null;
  benchmarks: Tagged<BenchmarksResponse> | null;
  provenance: Tagged<PackageProvenanceOut> | null;
  /** Non-fatal data loading problems for the current connection. */
  loadErrors: string[];
  ui: UiState;
}

/** The data slice that is replaced atomically on connection changes. */
export type DataSlice = Pick<
  AppState,
  | "packages"
  | "history"
  | "currentRun"
  | "auditTrail"
  | "benchmarks"
  | "provenance"
  | "loadErrors"
>;

/** Preview data provider. Implemented by lib/dataSource.ts (task 5.2). */
export interface PreviewSource {
  listPackages(): Promise<PackageOut[]>;
  listRuns(packageId?: string): Promise<RunSummaryOut[]>;
  getRun(runId: string): Promise<RunDetailOut>;
  getAuditTrail(runId: string): Promise<AuditTrailOut>;
  getBenchmarks(): Promise<BenchmarksResponse>;
  getProvenance(packageId: string): Promise<PackageProvenanceOut>;
}

/* ---------------------------------------------------------------- actions */

export interface DataLoadedPayload {
  source: DataSourceTag;
  packages?: PackageOut[];
  history?: RunSummaryOut[];
  benchmarks?: BenchmarksResponse;
  provenance?: PackageProvenanceOut;
  currentRun?: RunDetailOut | null;
  auditTrail?: AuditTrailOut | null;
  errors?: string[];
}

export type Action =
  | { type: "CONNECTION_LIVE"; health: HealthOut }
  | { type: "CONNECTION_PREVIEW" }
  | { type: "CONNECTION_RECONNECTING" }
  | { type: "HEALTH_UPDATED"; health: HealthOut }
  | { type: "DATA_LOADED"; payload: DataLoadedPayload }
  | { type: "SELECT_PACKAGE"; packageId: string }
  | { type: "SELECT_MODE"; mode: AegisMode }
  | { type: "SELECT_BACKEND"; backend: LlmBackend }
  | { type: "SET_CURRENT_RUN"; source: DataSourceTag; run: RunDetailOut | null }
  | { type: "SET_AUDIT_TRAIL"; source: DataSourceTag; trail: AuditTrailOut | null }
  | { type: "SET_THEME"; theme: Theme }
  | { type: "SET_PROVENANCE_OPEN"; open: boolean }
  | { type: "SET_ACTIVE_VIEW"; view: ActiveView };

/* ---------------------------------------------------------------- reducer */

const EMPTY_DATA: DataSlice = {
  packages: [],
  history: [],
  currentRun: null,
  auditTrail: null,
  benchmarks: null,
  provenance: null,
  loadErrors: [],
};

export function createInitialState(theme: Theme = getTheme()): AppState {
  return {
    connection: "probing",
    degraded: false,
    health: null,
    ...EMPTY_DATA,
    selection: { packageId: "", mode: "airgapped", backend: "deterministic_test" },
    ui: { theme, provenanceOpen: false, activeView: "summary" },
  };
}

function tag<T>(source: DataSourceTag, value: T): Tagged<T> {
  return { source, value };
}

/** Data tagged `source` is acceptable only for the matching connection. */
function sourceAccepted(connection: ConnectionState, source: DataSourceTag): boolean {
  if (source === "live") return connection === "live";
  return connection === "preview" || connection === "reconnecting";
}

export function reducer(state: AppState, action: Action): AppState {
  switch (action.type) {
    case "CONNECTION_LIVE":
      // Atomic: connection flips and all (preview) data is dropped together.
      return {
        ...state,
        ...EMPTY_DATA,
        connection: "live",
        health: action.health,
        degraded: action.health.status === "degraded",
      };
    case "CONNECTION_PREVIEW":
      // Atomic: connection flips and all (live) data is dropped together.
      return {
        ...state,
        ...EMPTY_DATA,
        connection: "preview",
        health: null,
        degraded: false,
        // Live backend is meaningless offline; never leave `live` selected.
        selection: { ...state.selection, backend: "deterministic_test" },
      };
    case "CONNECTION_RECONNECTING":
      // Only meaningful from preview; preview data stays until the outcome.
      if (state.connection !== "preview") return state;
      return { ...state, connection: "reconnecting" };
    case "HEALTH_UPDATED":
      if (state.connection !== "live") return state;
      return {
        ...state,
        health: action.health,
        degraded: action.health.status === "degraded",
      };
    case "DATA_LOADED": {
      const p = action.payload;
      if (!sourceAccepted(state.connection, p.source)) return state; // stale
      const s = p.source;
      const packages = p.packages ? p.packages.map((x) => tag(s, x)) : state.packages;
      let packageId = state.selection.packageId;
      const first = p.packages?.[0];
      if (p.packages && first && !p.packages.some((x) => x.package_id === packageId)) {
        packageId = first.package_id;
      }
      return {
        ...state,
        packages,
        history: p.history ? p.history.map((x) => tag(s, x)) : state.history,
        benchmarks: p.benchmarks ? tag(s, p.benchmarks) : state.benchmarks,
        provenance: p.provenance ? tag(s, p.provenance) : state.provenance,
        currentRun:
          p.currentRun === undefined
            ? state.currentRun
            : p.currentRun
              ? tag(s, p.currentRun)
              : null,
        auditTrail:
          p.auditTrail === undefined
            ? state.auditTrail
            : p.auditTrail
              ? tag(s, p.auditTrail)
              : null,
        loadErrors: p.errors ?? state.loadErrors,
        selection: { ...state.selection, packageId },
      };
    }
    case "SELECT_PACKAGE":
      return {
        ...state,
        selection: { ...state.selection, packageId: action.packageId },
        // A run belongs to one package; drop it when the package changes.
        currentRun:
          state.currentRun && state.currentRun.value.package_id === action.packageId
            ? state.currentRun
            : null,
        auditTrail:
          state.currentRun && state.currentRun.value.package_id === action.packageId
            ? state.auditTrail
            : null,
        provenance: null,
      };
    case "SELECT_MODE":
      return { ...state, selection: { ...state.selection, mode: action.mode } };
    case "SELECT_BACKEND":
      return { ...state, selection: { ...state.selection, backend: action.backend } };
    case "SET_CURRENT_RUN":
      if (!sourceAccepted(state.connection, action.source)) return state;
      return {
        ...state,
        currentRun: action.run ? tag(action.source, action.run) : null,
        auditTrail: action.run ? state.auditTrail : null,
      };
    case "SET_AUDIT_TRAIL":
      if (!sourceAccepted(state.connection, action.source)) return state;
      return {
        ...state,
        auditTrail: action.trail ? tag(action.source, action.trail) : null,
      };
    case "SET_THEME":
      return { ...state, ui: { ...state.ui, theme: action.theme } };
    case "SET_PROVENANCE_OPEN":
      return { ...state, ui: { ...state.ui, provenanceOpen: action.open } };
    case "SET_ACTIVE_VIEW":
      return { ...state, ui: { ...state.ui, activeView: action.view } };
  }
}

/* -------------------------------------------------------------- selectors */

export const selectIsPreview = (s: AppState): boolean =>
  s.connection === "preview" || s.connection === "reconnecting";

export const selectIsLive = (s: AppState): boolean => s.connection === "live";

/** Actions (run, review, authorize) are allowed only against a live backend. */
export const selectCanAct = (s: AppState): boolean =>
  s.connection === "live" && !selectIsPreview(s);

/**
 * Returns the single source present in the data slice (null when empty).
 * Throws if live and preview items are ever mixed, or if the slice's source
 * disagrees with the connection state.
 */
export function selectDataSource(s: AppState): DataSourceTag | null {
  const seen = new Set<DataSourceTag>();
  for (const item of s.packages) seen.add(item.source);
  for (const item of s.history) seen.add(item.source);
  for (const item of [s.currentRun, s.auditTrail, s.benchmarks, s.provenance]) {
    if (item) seen.add(item.source);
  }
  if (seen.size > 1) {
    throw new Error("Invariant violated: live and preview data are mixed in the store");
  }
  const only: DataSourceTag | null = [...seen][0] ?? null;
  if (only !== null && !sourceAccepted(s.connection, only)) {
    throw new Error(
      `Invariant violated: ${only} data held while connection is ${s.connection}`,
    );
  }
  return only;
}

/* ---------------------------------------------------------------- context */

interface StoreContextValue {
  state: AppState;
  dispatch: Dispatch<Action>;
  previewSource: PreviewSource | null;
}

const StoreContext = createContext<StoreContextValue | null>(null);

export interface AppStoreProviderProps {
  children: ReactNode;
  /** Supplied by main/App via dataSource.ts (task 5.2). Type-only dependency here. */
  previewSource?: PreviewSource | null;
  initialState?: AppState;
}

export function AppStoreProvider({
  children,
  previewSource = null,
  initialState,
}: AppStoreProviderProps) {
  const [state, dispatch] = useReducer(
    reducer,
    initialState,
    (init) => init ?? createInitialState(),
  );
  const value = useMemo(
    () => ({ state, dispatch, previewSource }),
    [state, dispatch, previewSource],
  );
  return <StoreContext.Provider value={value}>{children}</StoreContext.Provider>;
}

function useStoreContext(): StoreContextValue {
  const ctx = useContext(StoreContext);
  if (!ctx) throw new Error("useAppStore must be used inside <AppStoreProvider>");
  return ctx;
}

export function useAppState(): AppState {
  return useStoreContext().state;
}

export function useAppDispatch(): Dispatch<Action> {
  return useStoreContext().dispatch;
}

export function usePreviewSource(): PreviewSource | null {
  return useStoreContext().previewSource;
}

export function useAppStore(): StoreContextValue {
  return useStoreContext();
}
