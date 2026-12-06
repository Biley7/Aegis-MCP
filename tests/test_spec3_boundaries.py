"""Spec 3 boundary tests (task 12.1): static AST scans and additive-change guards.

Covers Requirements 1.1, 1.7, 1.8, 1.9, 10.12, 16.2 and 20.8. Every check is static or
in-memory: no network, no model download, strict air-gap environment throughout.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import json
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
from fastmcp import Client

from aegis_procure.api import router
from aegis_procure.pipeline import run_procurement_pipeline
from aegis_procure.server import mcp
from aegis_procure.services.hcail_gate import AuditEntryKind

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "aegis_procure"
DATA = ROOT / "data"
BENCH = ROOT / "benchmarks"

FROZEN_PATHS = (
    "src/aegis_procure/contracts.py",
    "src/aegis_procure/config.py",
    "src/aegis_procure/ingestion/",
    "src/aegis_procure/solvers/",
)

LLM_SDK_ROOTS = frozenset(
    {
        "openai",
        "anthropic",
        "google",
        "litellm",
        "langchain",
        "langchain_core",
        "langchain_community",
        "llama_index",
        "transformers",
        "ollama",
        "cohere",
        "mistralai",
        "groq",
        "vertexai",
        "huggingface_hub",
        "genai",
    }
)

REQUIRED_TOOL_NAMES = {
    "audit_bim_and_submittal_compliance",
    "level_bids_and_clarify",
    "forecast_disruption_and_equivalents",
    "vet_vendor_prequalification",
    "run_procurement_pipeline",
}
FORBIDDEN_TOOL_NAME = re.compile(r"hcail|approve|authorize|decision|human", re.IGNORECASE)


@pytest.fixture(autouse=True)
def _strict_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AEGIS_MODE", "airgapped")
    monkeypatch.setenv("AEGIS_AIRGAP_STRICT", "1")
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("AEGIS_LLM_BACKEND", "deterministic_test")


# --- helpers ---------------------------------------------------------------


def _py_files(*targets: Path) -> list[Path]:
    files: list[Path] = []
    for target in targets:
        files.extend(sorted(target.rglob("*.py")) if target.is_dir() else [target])
    return [f for f in files if "__pycache__" not in f.parts]


def _parse(path: Path) -> ast.AST:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _imported_modules(tree: ast.AST) -> list[str]:
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            modules.append(node.module)
    return modules


def _docstring_nodes(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                ids.add(id(body[0].value))
    return ids


def _string_constants(path: Path) -> list[str]:
    tree = _parse(path)
    skip = _docstring_nodes(tree)
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip
    ]


def _package_dirs() -> list[Path]:
    return sorted(p for p in DATA.iterdir() if (p / "schedule_cpm.json").is_file())


def _forbidden_literals() -> set[str]:
    """Package ids, vendor ids/names and document stems, discovered from the data directory."""
    tokens: set[str] = set()
    for package_dir in _package_dirs():
        tokens.add(package_dir.name)
        tokens |= {p for p in package_dir.name.split("_") if len(p) >= 5 and p != "package"}
        for doc in (*package_dir.glob("*.*"), *(package_dir / "quotes").glob("*.pdf")):
            if doc.suffix in {".pdf", ".ifc"}:
                tokens.add(doc.stem)
                if doc.suffix == ".ifc" or doc.parent.name == "quotes":
                    # Project/vendor name only; generic first words such as "Spec" or "RFI"
                    # of the document stems are not package-specific.
                    tokens.add(doc.stem.split("_")[0])
    registry = json.loads((DATA / "vendor_prequal_registry.json").read_text(encoding="utf-8"))
    for vendor in registry["vendors"]:
        tokens.add(vendor["vendor_id"])
        tokens.add(vendor["vendor_name"])
        tokens.add(vendor["vendor_name"].split()[0])
        tokens.add(vendor["package_id"])
    return {t.lower() for t in tokens if len(t) >= 4}


# --- no LLM SDK imports ----------------------------------------------------


def test_llm_sdk_roots_are_not_vacuous() -> None:
    assert _py_files(SRC / "solvers")
    assert _py_files(SRC / "ingestion")
    assert (SRC / "api.py").is_file()
    assert (SRC / "run_store.py").is_file()


def test_no_llm_sdk_imports_in_deterministic_modules() -> None:
    targets = _py_files(SRC / "solvers", SRC / "ingestion", SRC / "api.py", SRC / "run_store.py")
    offenders = sorted(
        f"{path.relative_to(ROOT)}: {module}"
        for path in targets
        for module in _imported_modules(_parse(path))
        if module.split(".")[0] in LLM_SDK_ROOTS or module.startswith("google.genai")
    )
    assert offenders == []


# --- no package / vendor / document literals ----------------------------------


def test_forbidden_literal_set_is_discovered_dynamically() -> None:
    tokens = _forbidden_literals()
    assert {"package_a_switchgear", "vend-apex-001", "apex"} <= tokens


def test_no_package_vendor_or_document_literals() -> None:
    tokens = _forbidden_literals()
    targets = _py_files(SRC / "api.py", SRC / "run_store.py", BENCH)
    hits = sorted(
        {
            (str(path.relative_to(ROOT)), token, const[:60])
            for path in targets
            for const in _string_constants(path)
            for token in tokens
            if token in const.lower()
        }
    )
    assert hits == []


# --- no sum() over forecasts -----------------------------------------------


@pytest.mark.parametrize("name", ["scoring.py", "dimensions.py"])
def test_no_builtin_sum_in_benchmark_scoring(name: str) -> None:
    tree = _parse(BENCH / name)
    calls = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "sum"
    ]
    assert calls == [], f"{name} calls sum() at lines {calls}"


# --- MCP surface -------------------------------------------------------------


def test_mcp_tool_set_is_the_five_spec2_tools_with_no_governance_tools() -> None:
    async def _names() -> list[str]:
        async with Client(mcp) as client:
            return [tool.name for tool in await client.list_tools()]

    names = asyncio.run(_names())
    assert len(names) == len(set(names))
    assert set(names) == REQUIRED_TOOL_NAMES
    assert [n for n in names if FORBIDDEN_TOOL_NAME.search(n)] == []


def test_api_router_exposes_rest_only_governance_routes() -> None:
    routes = {
        (path, method)
        for route in router.routes
        for path in [getattr(route, "path", "")]
        for method in (getattr(route, "methods", None) or ())
    }
    assert ("/api/runs/{run_id}/hcail-decision", "POST") in routes
    assert ("/api/runs/{run_id}/authorize", "POST") in routes
    mcp_names = {t.name for t in asyncio.run(_list_tools())}
    assert not any("authorize" in n or "hcail" in n for n in mcp_names)


async def _list_tools() -> list:
    async with Client(mcp) as client:
        return await client.list_tools()


# --- additive-change guards ------------------------------------------------


def test_run_procurement_pipeline_signature_is_additive() -> None:
    old = [
        "inputs",
        "settings",
        "router",
        "backend",
        "now",
        "audit_trail",
        "transport",
        "stage_observer",
        "monotonic",
    ]
    params = list(inspect.signature(run_procurement_pipeline).parameters)
    assert params[: len(old)] == old
    assert params[len(old) :] == ["stage_completed_observer"]


def test_audit_entry_kind_keeps_original_members() -> None:
    assert [(m.name, m.value) for m in AuditEntryKind] == [
        ("GATE_DECISION", "GATE_DECISION"),
        ("HUMAN_APPROVAL", "HUMAN_APPROVAL"),
        ("HUMAN_REJECTION", "HUMAN_REJECTION"),
        ("FINAL_AUTHORIZATION", "FINAL_AUTHORIZATION"),
        ("HUMAN_CLARIFICATION_REQUEST", "HUMAN_CLARIFICATION_REQUEST"),
    ]


def test_console_scripts_are_declared() -> None:
    scripts = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "scripts"
    ]
    assert scripts["aegis-mcp"] == "aegis_procure.server:main"
    assert scripts["aegis-api"] == "aegis_procure.api:main"


def test_run_store_does_not_hash() -> None:
    path = SRC / "run_store.py"
    modules = _imported_modules(_parse(path))
    assert not [m for m in modules if m.split(".")[0] == "hashlib"]
    source = path.read_text(encoding="utf-8")
    assert "sha256" not in source.lower()


# --- Frozen_Paths guard ----------------------------------------------------


def test_frozen_paths_are_unmodified_against_head() -> None:
    git = shutil.which("git")
    if git is None:
        pytest.skip("Frozen_Paths guard skipped: git executable is not available")
    if not (ROOT / ".git").exists():
        pytest.skip("Frozen_Paths guard skipped: not a Git checkout (.git missing)")
    probe = subprocess.run(
        [git, "rev-parse", "--verify", "HEAD"], cwd=ROOT, capture_output=True, text=True
    )
    if probe.returncode != 0:
        pytest.skip("Frozen_Paths guard skipped: repository has no HEAD commit")
    diff = subprocess.run(
        [git, "diff", "--quiet", "HEAD", "--", *FROZEN_PATHS],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert diff.returncode == 0, (
        "Frozen_Paths differ from HEAD: "
        + subprocess.run(
            [git, "diff", "--stat", "HEAD", "--", *FROZEN_PATHS],
            cwd=ROOT,
            capture_output=True,
            text=True,
        ).stdout
    )
