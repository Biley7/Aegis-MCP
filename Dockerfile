# syntax=docker/dockerfile:1
#
# AEGIS-PROCURE API image.
#
# ============================ TWO DISTINCT PHASES ============================
# 1. IMAGE CONSTRUCTION (`docker build`)  -> NEEDS NETWORK ACCESS
#    The base image, the uv image, apt packages and every locked Python
#    dependency (docling and torch are large) are downloaded here. On a machine
#    without internet, build only after pre-loading everything (see below).
#
# 2. RUNTIME (`docker compose run/up`)    -> NEEDS NO NETWORK ACCESS
#    The container starts the venv's `aegis-api` script directly. There is no
#    `uv run`, no `pip install` and no model download at runtime.
#    HF_HUB_OFFLINE=1 stops Hugging Face downloads. The air-gapped compose
#    profile additionally attaches the container to an `internal: true` network.
#
# ===================== PRE-LOADING FOR AN OFFLINE BUILD ======================
# On a connected machine:
#   docker pull python:3.12-slim-bookworm
#   docker pull ghcr.io/astral-sh/uv:0.13.6
#   docker compose build            # or: docker build -t aegis-procure:local .
#   docker save aegis-procure:local | gzip > aegis-procure.tar.gz
# On the air-gapped machine:
#   gunzip -c aegis-procure.tar.gz | docker load
# Then run with `docker compose --profile airgapped run --rm ...`
# (no build needed).
#
# To build on the air-gapped machine itself, instead:
#   * docker save / docker load the two base images above, and
#   * populate a uv cache on a connected machine (`uv sync --frozen --no-dev`
#     with UV_CACHE_DIR=<dir>), copy that directory over, and build with a
#     bind-mounted cache or an internal package mirror.
#
# Ollama models and Docling models are NOT baked into this image. Docling falls
# back to pdfplumber when no cached model exists (see docling_parser.py).
# =============================================================================

FROM ghcr.io/astral-sh/uv:0.13.6 AS uv

FROM python:3.12-slim-bookworm

# --- build-time only (online) -------------------------------------------------
# Shared libraries commonly required by docling's torch/opencv dependencies.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=uv /uv /uvx /usr/local/bin/

ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Dependencies first (cached layer). --no-install-project defers the package
# itself until src/ is copied. Dev dependencies (ruff, hypothesis) are excluded.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src/ ./src/
COPY data/ ./data/
COPY benchmarks/ ./benchmarks/
RUN uv sync --frozen --no-dev

# Non-root runtime user. Data and benchmarks are writable (run store, results).
RUN useradd --system --create-home --uid 10001 aegis \
    && mkdir -p /app/data /app/benchmarks \
    && chown -R aegis:aegis /app/data /app/benchmarks

# --- runtime (offline) --------------------------------------------------------
# No cloud credentials are set here; they are only ever passed in at run time
# by the cloud compose profile. Never copy a .env file into this image.
ENV PATH="/app/.venv/bin:${PATH}" \
    HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1 \
    AEGIS_RUN_STORE_PATH=/app/data/aegis_runs.sqlite

USER aegis

VOLUME ["/app/data", "/app/benchmarks"]

# Entrypoint is the venv's console script (aegis_procure.api:main). Arguments
# such as --host/--port/--allow-remote come from compose `command`. Default is
# loopback, which the strict air-gap guard allows.
ENTRYPOINT ["aegis-api"]
CMD ["--host", "127.0.0.1", "--port", "8000"]
