# Baseline (Task 1.1)

Requirements: 1.5, 2.3

## `git status --short`

```
?? .kiro/specs/04-control-tower-ui/
```

Matches expectation: clean except the untracked spec folder.

## `git log -1 --oneline`

```
c73ba42 (HEAD -> main, origin/main) feat(spec-3): ARCHER benchmark, persistent FastAPI/SSE control plane, Streamable HTTP MCP mount, H-CAIL authorize endpoint, and air-gapped packaging (932 tests)
```

HEAD is c73ba42, as expected.

## `ui/` state

`ui/` exists and contains only `.gitkeep` (1 entry). It is effectively empty and ready for scaffolding.

## Frozen paths

Paths: `src/ tests/ data/ benchmarks/ scripts/ pyproject.toml uv.lock run_airgapped.sh Dockerfile docker-compose.yml .gitignore .env.example`

`git diff --stat -- <frozen paths>`:

```
(empty: no differences)
```

`git status --short -- <frozen paths>`:

```
(empty: no modified or untracked files)
```

Any later non-empty output for these commands is a frozen-path violation.
