import type { RunError } from "../hooks/usePipelineRun";
import type { AegisMode, LlmBackend } from "../types/contracts";
import Banner from "./ui/Banner";
import Button from "./ui/Button";
import Mono from "./ui/Mono";

export interface RunErrorCardProps {
  error: RunError;
  backend: LlmBackend;
  mode: AegisMode;
  /** Only changes the backend selector. Never starts a run. */
  onSwitchToDeterministic: () => void;
  /** Only changes the mode selector. Never starts a run. */
  onSwitchToAirgapped: () => void;
}

/** Error card for a failed run request (HTTP error body or in-stream pipeline_error). No retry control. */
export default function RunErrorCard({
  error,
  backend,
  mode,
  onSwitchToDeterministic,
  onSwitchToAirgapped,
}: RunErrorCardProps) {
  const meta = (
    <div className="mt-2 text-xs text-muted">
      <span className="mono">{error.code}</span>
      {error.status > 0 && <span className="num"> · HTTP {error.status}</span>}
      {error.stage ? <span> · stage {error.stage}</span> : null}
      {error.requestId ? (
        <span>
          {" "}
          · request_id <Mono>{error.requestId}</Mono>
        </span>
      ) : null}
    </div>
  );

  if (error.code === "LLM_BACKEND_UNAVAILABLE") {
    return (
      <Banner
        variant="error"
        title="Live model backend is unavailable"
        action={
          <Button onClick={onSwitchToDeterministic} disabled={backend === "deterministic_test"}>
            Switch to deterministic_test
          </Button>
        }
      >
        The server could not reach its live model service, so no run was started. Switching only changes the
        backend selector; press Run Audit to run again.
        {error.message ? <div className="mt-1">{error.message}</div> : null}
        {meta}
      </Banner>
    );
  }

  if (error.code === "CLOUD_NOT_CONFIGURED") {
    return (
      <Banner
        variant="error"
        title="Cloud mode is not configured"
        action={
          <Button onClick={onSwitchToAirgapped} disabled={mode === "airgapped"}>
            Switch to Air-Gapped Local
          </Button>
        }
      >
        The cloud key (GEMINI_API_KEY) is not configured on the backend. The request was not retried. Switching
        only changes the mode selector.
        {error.message ? <div className="mt-1">{error.message}</div> : null}
        {meta}
      </Banner>
    );
  }

  if (error.code === "AIRGAP_VIOLATION") {
    return (
      <Banner variant="error" title="Air-gap violation blocked the run">
        Strict air-gap mode refused a non-localhost network destination. The run did not complete.
        {error.message ? <div className="mt-1">{error.message}</div> : null}
        {meta}
      </Banner>
    );
  }

  return (
    <Banner variant="error" title="Run request failed">
      {error.message || "The request failed without a message."}
      {meta}
    </Banner>
  );
}
