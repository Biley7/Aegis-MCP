# Task 12.2 — Backend pytest result (Req 18.2)

Command: `uv run pytest tests/ -q`
Env: `AEGIS_MODE=airgapped AEGIS_AIRGAP_STRICT=1 AEGIS_LLM_BACKEND=deterministic_test HF_HUB_OFFLINE=1`
Log: `/tmp/pytest_spec4.log`

## Summary line

```
932 passed, 1 warning in 253.15s (0:04:13)
```

Exit code 0. No failures, no skips.

Warnings: 1 `DeprecationWarning` from `.venv/.../fastapi/telemetry/_api.py:10` (opentelemetry._logs deprecated). It comes from a third-party package. There is also a pytest-asyncio `asyncio_default_fixture_loop_scope` unset notice at startup, which is not counted in the summary.

## Frozen-path check

- `git status --short` before and after the run: identical. Only untracked Spec 4 files appear (`.kiro/specs/04-control-tower-ui/`, `ui/*`).
- `git diff --stat -- src/ tests/ data/ benchmarks/ scripts/ pyproject.toml uv.lock run_airgapped.sh Dockerfile docker-compose.yml`: empty.
- The test run created no untracked files and modified no tracked files, including `data/aegis_runs.sqlite` and the benchmark outputs.
