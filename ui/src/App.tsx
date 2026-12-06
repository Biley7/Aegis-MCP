import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import * as api from "./lib/api";
import { previewSource } from "./lib/dataSource";
import { AppStoreProvider, selectIsPreview, useAppStore } from "./state/store";
import type { RunDetailOut } from "./types/contracts";
import { useConnection } from "./hooks/useConnection";
import { usePipelineRun } from "./hooks/usePipelineRun";
import Banner from "./components/ui/Banner";
import Button from "./components/ui/Button";
import EmptyState from "./components/ui/EmptyState";
import ErrorBoundary from "./components/ui/ErrorBoundary";
import PreviewBanner from "./components/PreviewBanner";
import RunErrorCard from "./components/RunErrorCard";
import TelemetryStrip from "./components/TelemetryStrip";
import TopBar from "./components/TopBar";
import PipelineStepper, { type StepperViewId } from "./components/PipelineStepper";
import ExecutiveSummary from "./components/ExecutiveSummary";
import BimComplianceView from "./components/BimComplianceView";
import BidLevelingMatrix from "./components/BidLevelingMatrix";
import ScheduleRiskPanel from "./components/ScheduleRiskPanel";
import HcailGatePanel from "./components/HcailGatePanel";
import AuditTimeline from "./components/AuditTimeline";
import ParetoBenchmarkView from "./components/ParetoBenchmarkView";
import ProvenanceDrawer from "./components/ProvenanceDrawer";

function describe(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function ViewSection({ id, title, children }: { id: string; title: string; children: ReactNode }) {
  return (
    <section id={id} aria-label={title}>
      <ErrorBoundary view={title}>{children}</ErrorBoundary>
    </section>
  );
}

function scrollToSection(id: StepperViewId): void {
  document.getElementById(id)?.scrollIntoView({ behavior: "smooth", block: "start" });
}

function Shell() {
  const { state, dispatch } = useAppStore();
  const conn = useConnection();
  const pipe = usePipelineRun();
  const { reload } = conn;
  const [notice, setNotice] = useState<string | null>(null);
  const [auditLoading, setAuditLoading] = useState(false);
  const [auditError, setAuditError] = useState<string | null>(null);
  const isPreview = selectIsPreview(state);
  const handledRunRef = useRef<string | null>(null);
  const loadSeqRef = useRef(0);

  const running = pipe.state.phase === "running";
  const { selection } = state;

  const loadAuditTrail = useCallback(
    async (runId: string, source: "live" | "preview", seq: number) => {
      setAuditLoading(true);
      setAuditError(null);
      try {
        const trail =
          source === "live"
            ? await api.getAuditTrail(runId)
            : await previewSource.getAuditTrail(runId);
        if (seq === loadSeqRef.current) dispatch({ type: "SET_AUDIT_TRAIL", source, trail });
      } catch (e) {
        if (seq === loadSeqRef.current) setAuditError(`Audit trail could not be loaded: ${describe(e)}`);
      } finally {
        if (seq === loadSeqRef.current) setAuditLoading(false);
      }
    },
    [dispatch],
  );

  /** Loads a persisted run. Never starts a pipeline. */
  const onLoadRun = useCallback(
    (runId: string) => {
      const source = conn.isPreview ? "preview" : "live";
      const seq = ++loadSeqRef.current;
      setNotice(null);
      void (async () => {
        try {
          const run = source === "live" ? await api.getRun(runId) : await previewSource.getRun(runId);
          if (seq !== loadSeqRef.current) return;
          dispatch({ type: "SET_CURRENT_RUN", source, run });
          await loadAuditTrail(runId, source, seq);
        } catch (e) {
          if (seq === loadSeqRef.current) setNotice(`Run ${runId} could not be loaded: ${describe(e)}`);
        }
      })();
    },
    [conn.isPreview, dispatch, loadAuditTrail],
  );

  const onPackageChange = useCallback(
    (packageId: string) => {
      loadSeqRef.current += 1;
      setNotice(null);
      pipe.reset();
      dispatch({ type: "SELECT_PACKAGE", packageId });
      void reload(packageId);
    },
    [dispatch, pipe, reload],
  );

  const onRunAudit = useCallback(() => {
    if (!conn.canAct || !selection.packageId) return;
    setNotice(null);
    pipe.start({
      package_id: selection.packageId,
      mode: selection.mode,
      llm_backend: selection.backend,
    });
  }, [conn.canAct, pipe, selection.backend, selection.mode, selection.packageId]);

  /** HITL action refetched the run: store it, reload its audit trail and the history. Never in preview. */
  const onRunRefetched = useCallback(
    (run: RunDetailOut) => {
      if (isPreview) return;
      const seq = ++loadSeqRef.current;
      dispatch({ type: "SET_CURRENT_RUN", source: "live", run });
      void loadAuditTrail(run.run_id, "live", seq);
      void reload();
    },
    [isPreview, dispatch, loadAuditTrail, reload],
  );

  // Completed or recovered run: put it in the store, load its audit trail, refresh history.
  const { phase, run: pipeRun } = pipe.state;
  useEffect(() => {
    if (!pipeRun || (phase !== "completed" && phase !== "recovered")) return;
    if (handledRunRef.current === pipeRun.run_id) return;
    handledRunRef.current = pipeRun.run_id;
    const seq = ++loadSeqRef.current;
    dispatch({ type: "SET_CURRENT_RUN", source: "live", run: pipeRun });
    void loadAuditTrail(pipeRun.run_id, "live", seq);
    void reload();
  }, [phase, pipeRun, dispatch, loadAuditTrail, reload]);

  const { degraded, health } = state;
  const loading = state.connection === "probing";
  const noPackages = !loading && state.packages.length === 0;

  let body: ReactNode;
  if (loading) {
    body = (
      <div role="status" aria-live="polite" className="py-16 text-center text-sm text-muted">
        Connecting to backend…
      </div>
    );
  } else if (noPackages) {
    body = (
      <EmptyState
        title="No packages available"
        note={
          state.loadErrors.length > 0
            ? "Packages could not be loaded. See the errors above."
            : "The backend reported no procurement packages."
        }
      />
    );
  } else {
    const run = state.currentRun?.value ?? null;
    const benchLoading = state.benchmarks === null && state.loadErrors.length === 0;
    const benchError = state.loadErrors.find((m) => m.startsWith("benchmarks:")) ?? null;
    body = (
      <div className="flex flex-col gap-4">
        <ViewSection id="stepper" title="Pipeline Stepper">
          <PipelineStepper
            stages={pipe.state.stages}
            run={run}
            phase={pipe.state.phase}
            onNavigate={scrollToSection}
            preview={isPreview}
          />
        </ViewSection>
        {run ? (
          <>
            <ViewSection id="summary" title="Executive Decision Summary">
              <ExecutiveSummary run={run} preview={isPreview} />
            </ViewSection>
            <ViewSection id="bim" title="BIM & Compliance">
              <BimComplianceView run={run} preview={isPreview} />
            </ViewSection>
            <ViewSection id="bids" title="Bid Leveling">
              <BidLevelingMatrix run={run} preview={isPreview} />
            </ViewSection>
            <ViewSection id="schedule" title="Schedule Risk">
              <ScheduleRiskPanel run={run} preview={isPreview} />
            </ViewSection>
            <ViewSection id="hcail" title="H-CAIL Gate">
              <HcailGatePanel run={run} preview={isPreview} onRunRefetched={onRunRefetched} />
            </ViewSection>
            <ViewSection id="audit" title="Audit Trail">
              <AuditTimeline
                trail={state.auditTrail?.value ?? null}
                run={run}
                loading={auditLoading}
                error={auditError}
                preview={isPreview}
              />
            </ViewSection>
          </>
        ) : (
          <EmptyState title="Run an audit or choose a persisted run" />
        )}
        <ViewSection id="benchmark" title="Benchmark">
          <ParetoBenchmarkView
            benchmarks={state.benchmarks?.value ?? null}
            loading={benchLoading}
            error={benchError}
            preview={isPreview}
          />
        </ViewSection>
      </div>
    );
  }

  const err = pipe.state.error;

  return (
    <div className="min-h-screen bg-canvas font-sans text-ink">
      <ErrorBoundary view="Top bar">
        <TopBar
          running={running}
          onRunAudit={onRunAudit}
          onLoadRun={onLoadRun}
          onPackageChange={onPackageChange}
        />
      </ErrorBoundary>
      <ErrorBoundary view="Telemetry">
        <TelemetryStrip />
      </ErrorBoundary>

      <main className="mx-auto flex max-w-7xl flex-col gap-4 p-6">
        {(state.connection === "preview" || state.connection === "reconnecting") && (
          <PreviewBanner
            onReconnect={() => void conn.reconnect()}
            reconnecting={state.connection === "reconnecting"}
          />
        )}

        {degraded && (
          <Banner variant="warn" title="Backend is degraded">
            The backend is reachable but reports a degraded status
            {health && !health.run_store_ok ? ": run store unavailable" : ""}
            {health && !health.required_models_present ? ": required local models missing" : ""}
            {health?.ollama_probe_note ? `. ${health.ollama_probe_note}` : "."}
          </Banner>
        )}

        {state.loadErrors.map((m) => (
          <Banner key={m} variant="error" title="Data failed to load">
            {m}
          </Banner>
        ))}

        {notice && (
          <Banner variant="warn" title="Notice" action={<Button onClick={() => setNotice(null)}>Dismiss</Button>}>
            {notice}
          </Banner>
        )}

        {/* Run lifecycle status */}
        {running && !pipe.state.waitingNotice && (
          <Banner variant="info" title="Pipeline running">
            Stages execute in the fixed backend order. Progress appears in the stepper.
          </Banner>
        )}
        {running && pipe.state.waitingNotice && (
          <Banner
            variant="warn"
            title="Waiting for the backend"
            action={<Button onClick={pipe.cancel}>Cancel</Button>}
          >
            No progress frame has arrived for 60 seconds. The request is still open. Cancelling stops waiting in
            this page but may not stop the backend run.
          </Banner>
        )}
        {phase === "cancelled" && (
          <Banner variant="info" title="Run cancelled">
            The page stopped waiting. The backend may still persist the run; check Run history.
          </Banner>
        )}
        {phase === "recovered" && (
          <Banner variant="info" title="Run recovered from the persisted record">
            The stream closed early, but the backend has the run stored. Showing the persisted run.
          </Banner>
        )}
        {phase === "interrupted" && (
          <Banner
            variant="warn"
            title="Run interrupted, not completed"
            action={<Button onClick={pipe.runWithoutStreaming}>Run without streaming</Button>}
          >
            The stream closed before the pipeline finished and the backend has no persisted run for it.
            {err ? ` ${err.message}` : ""}
            {err?.requestId ? ` (request_id ${err.requestId})` : ""}
          </Banner>
        )}
        {phase === "error" && err && (
          <RunErrorCard
            error={err}
            backend={selection.backend}
            mode={selection.mode}
            onSwitchToDeterministic={() => dispatch({ type: "SELECT_BACKEND", backend: "deterministic_test" })}
            onSwitchToAirgapped={() => dispatch({ type: "SELECT_MODE", mode: "airgapped" })}
          />
        )}

        {body}
      </main>

      <ErrorBoundary view="Provenance">
        <ProvenanceDrawer
          open={state.ui.provenanceOpen}
          onClose={() => dispatch({ type: "SET_PROVENANCE_OPEN", open: false })}
          packageId={selection.packageId || null}
          preview={isPreview}
          run={state.currentRun?.value ?? null}
        />
      </ErrorBoundary>
    </div>
  );
}

export default function App() {
  return (
    <AppStoreProvider previewSource={previewSource}>
      <Shell />
    </AppStoreProvider>
  );
}
