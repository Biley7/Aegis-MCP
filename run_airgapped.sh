#!/usr/bin/env bash
# AEGIS-PROCURE MCP: one-command strict air-gapped startup.
#
# Usage: ./run_airgapped.sh [--backend live|deterministic_test] [--port N]
#                           [--skip-benchmark] [--help]
#
# Guarantees:
#   * AEGIS_MODE=airgapped and AEGIS_AIRGAP_STRICT=1 are always exported.
#   * The API binds 127.0.0.1 only.
#   * The selected backend is never switched on failure.
#   * Nothing is downloaded or synced. If the environment is not prepared, the
#     script prints the preparation instructions and exits non-zero.
#
# Test and diagnostic overrides (not needed for normal use):
#   AEGIS_UV_BIN         uv executable to use (default: uv)
#   AEGIS_OLLAMA_URL     Ollama base URL; refused unless the host is loopback
#                        (default: http://127.0.0.1:11434)
#   AEGIS_PREFLIGHT_ONLY=1  run every check, print "PREFLIGHT OK", exit 0 before
#                        the benchmark and the server start.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

BACKEND="deterministic_test"
PORT="8000"
SKIP_BENCHMARK=0
UV_BIN="${AEGIS_UV_BIN:-uv}"
OLLAMA_URL="${AEGIS_OLLAMA_URL:-http://127.0.0.1:11434}"
REQUIRED_MODELS=("gemma4:e4b" "qwen3.5")
HOST="127.0.0.1"

usage() {
  cat <<'EOF'
Usage: ./run_airgapped.sh [OPTIONS]

Start AEGIS-PROCURE in strict air-gapped mode (loopback only, no downloads).

Options:
  --backend live|deterministic_test
                      LLM backend (default: deterministic_test). "live" needs a
                      local Ollama with gemma4:e4b and qwen3.5. The backend is
                      never switched automatically.
  --port N            API port on 127.0.0.1 (default: 8000, range 1-65535)
  --skip-benchmark    Do not run the ARCHER benchmark before starting the API
  --help, -h          Show this help and exit

Steps: environment checks, dataset check and validation, optional Ollama check
(live only), benchmark (unless skipped), then `aegis-api` on 127.0.0.1.
EOF
}

die() {
  echo "ERROR: $*" >&2
  exit 1
}

cleanup() {
  # Runs only before the final exec; exec replaces this shell with the server,
  # which then receives signals directly and stops cleanly.
  trap - INT TERM
  exit 130
}
trap cleanup INT TERM

# ---------------------------------------------------------------- arguments
while [ "$#" -gt 0 ]; do
  case "$1" in
    --backend)
      [ "$#" -ge 2 ] || { echo "ERROR: --backend requires a value (live|deterministic_test)" >&2; exit 2; }
      BACKEND="$2"; shift 2 ;;
    --backend=*)
      BACKEND="${1#--backend=}"; shift ;;
    --port)
      [ "$#" -ge 2 ] || { echo "ERROR: --port requires a value" >&2; exit 2; }
      PORT="$2"; shift 2 ;;
    --port=*)
      PORT="${1#--port=}"; shift ;;
    --skip-benchmark)
      SKIP_BENCHMARK=1; shift ;;
    --help|-h)
      usage; exit 0 ;;
    *)
      echo "ERROR: unknown argument: $1" >&2
      usage >&2
      exit 2 ;;
  esac
done

case "$BACKEND" in
  live|deterministic_test) ;;
  *) echo "ERROR: invalid --backend '$BACKEND' (expected live or deterministic_test)" >&2; exit 2 ;;
esac

case "$PORT" in
  ''|*[!0-9]*) echo "ERROR: invalid --port '$PORT' (expected an integer 1-65535)" >&2; exit 2 ;;
esac
if [ "${#PORT}" -gt 5 ] || [ "$((10#$PORT))" -lt 1 ] || [ "$((10#$PORT))" -gt 65535 ]; then
  echo "ERROR: invalid --port '$PORT' (expected an integer 1-65535)" >&2
  exit 2
fi
PORT="$((10#$PORT))"

# ---------------------------------------------------------------- environment
export AEGIS_MODE="airgapped"
export AEGIS_AIRGAP_STRICT="1"
export AEGIS_LLM_BACKEND="$BACKEND"
export HF_HUB_OFFLINE="1"
unset GEMINI_API_KEY || true

echo "AEGIS-PROCURE air-gapped startup"
echo "  AEGIS_MODE=$AEGIS_MODE AEGIS_AIRGAP_STRICT=$AEGIS_AIRGAP_STRICT HF_HUB_OFFLINE=$HF_HUB_OFFLINE"
echo "  Selected backend: $BACKEND"

# ---------------------------------------------------------------- python / uv / package
print_prep() {
  cat >&2 <<'EOF'

The environment is not prepared. This script never downloads or syncs packages.
Prepare it once while online (or from a local wheel cache), then re-run:

    uv sync

For a fully offline machine: run `uv sync --frozen --offline` against a populated
uv cache, or copy a prepared .venv from a connected machine.
EOF
}

command -v "$UV_BIN" >/dev/null 2>&1 || { echo "ERROR: '$UV_BIN' (uv) was not found on PATH." >&2; print_prep; exit 1; }

if [ -x "$SCRIPT_DIR/.venv/bin/python" ] && [ -z "${AEGIS_UV_BIN:-}" ]; then
  PY=("$SCRIPT_DIR/.venv/bin/python")
  API_CMD=("$SCRIPT_DIR/.venv/bin/aegis-api")
  [ -x "${API_CMD[0]}" ] || API_CMD=("$UV_BIN" run --no-sync aegis-api)
else
  PY=("$UV_BIN" run --no-sync python)
  API_CMD=("$UV_BIN" run --no-sync aegis-api)
fi

if ! "${PY[@]}" --version >/dev/null 2>&1; then
  echo "ERROR: Python is not available in the project environment." >&2
  print_prep
  exit 1
fi

if ! "${PY[@]}" -c "import aegis_procure" >/dev/null 2>&1; then
  echo "ERROR: the existing environment cannot import 'aegis_procure'." >&2
  print_prep
  exit 1
fi

# ---------------------------------------------------------------- datasets
DATA_DIR="$SCRIPT_DIR/data"
GENERATOR="$DATA_DIR/generate_datasets.py"
[ -f "$GENERATOR" ] || die "data/generate_datasets.py is missing."

count_datasets() {
  local n=0 d
  for d in "$DATA_DIR"/*/; do
    [ -f "${d}schedule_cpm.json" ] && n=$((n + 1))
  done
  echo "$n"
}

missing_artifacts() {
  # Both shared catalogs and at least two procurement package directories.
  [ "$(count_datasets)" -ge 2 ] || return 0
  [ -f "$DATA_DIR/cwicr_rates.sqlite" ] || return 0
  [ -f "$DATA_DIR/oem_equivalents.json" ] || return 0
  [ -f "$DATA_DIR/vendor_prequal_registry.json" ] || return 0
  return 1
}

if missing_artifacts; then
  echo "Datasets missing; generating through data/generate_datasets.py (local, no network)."
  "${PY[@]}" "$GENERATOR" || die "dataset generation failed."
fi

echo "Validating datasets..."
if ! VALIDATION_LOG="$("${PY[@]}" "$GENERATOR" --validate-only 2>&1)"; then
  printf '%s\n' "$VALIDATION_LOG" >&2
  die "dataset validation failed."
fi
echo "  Datasets OK ($(count_datasets) procurement packages)."

# ---------------------------------------------------------------- ollama (live only)
if [ "$BACKEND" = "live" ]; then
  if ! "${PY[@]}" - "$OLLAMA_URL" <<'PYEOF'
import ipaddress
import sys
from urllib.parse import urlsplit

parts = urlsplit(sys.argv[1])
host = (parts.hostname or "").lower()
try:
    ok = parts.scheme in ("http", "https") and (
        host == "localhost" or ipaddress.ip_address(host).is_loopback
    )
except ValueError:
    ok = False
sys.exit(0 if ok else 1)
PYEOF
  then
    die "AEGIS_OLLAMA_URL '$OLLAMA_URL' is not a loopback address; refusing (air-gap)."
  fi

  command -v curl >/dev/null 2>&1 || die "curl is required for the Ollama check."
  TAGS_URL="${OLLAMA_URL%/}/api/tags"
  echo "Checking Ollama at $TAGS_URL ..."
  pull_help() {
    {
      echo "Install and start Ollama locally, then pull the required models:"
      echo "    ollama pull gemma4:e4b"
      echo "    ollama pull qwen3.5"
      echo "The backend was NOT switched; re-run after the models are available."
    } >&2
  }
  if ! TAGS_JSON="$(curl --silent --show-error --fail --max-time 2 --noproxy '*' "$TAGS_URL" 2>/dev/null)"; then
    echo "ERROR: Ollama is not reachable at $OLLAMA_URL." >&2
    pull_help
    exit 3
  fi
  MISSING="$(printf '%s' "$TAGS_JSON" | "${PY[@]}" -c '
import json, sys
required = sys.argv[1:]
try:
    names = [m["name"] for m in json.load(sys.stdin).get("models", []) if isinstance(m, dict) and m.get("name")]
except Exception:
    names = []
def present(req):
    if ":" in req:
        return req in names
    return any(n.split(":", 1)[0] == req for n in names)
print(" ".join(r for r in required if not present(r)))
' "${REQUIRED_MODELS[@]}")" || MISSING="${REQUIRED_MODELS[*]}"
  if [ -n "$MISSING" ]; then
    echo "ERROR: required Ollama model(s) missing: $MISSING" >&2
    pull_help
    exit 4
  fi
  echo "  Ollama OK (gemma4:e4b, qwen3.5 present)."
fi

if [ "${AEGIS_PREFLIGHT_ONLY:-0}" = "1" ]; then
  echo "PREFLIGHT OK"
  exit 0
fi

# ---------------------------------------------------------------- benchmark
if [ "$SKIP_BENCHMARK" -eq 0 ]; then
  echo "Running ARCHER benchmark (backend: $BACKEND)..."
  if [ "$BACKEND" = "live" ]; then
    "${PY[@]}" benchmarks/eval_archer.py --backend live \
      --profiles naive_single_prompt,aegis_airgapped_local \
      || die "benchmark failed (backend not switched)."
  else
    "${PY[@]}" benchmarks/eval_archer.py --backend deterministic_test \
      || die "benchmark failed."
  fi
else
  echo "Benchmark skipped (--skip-benchmark)."
fi

# ---------------------------------------------------------------- serve
BASE="http://$HOST:$PORT"
echo ""
echo "Starting AEGIS API (backend: $BACKEND) on $HOST:$PORT"
echo "  REST:   $BASE/api"
echo "  Health: $BASE/api/health"
echo "  Docs:   $BASE/docs"
echo "  MCP:    $BASE/mcp"
echo "Press Ctrl+C to stop."
trap - INT TERM
exec "${API_CMD[@]}" --host "$HOST" --port "$PORT"
