"""MCP contract tests for the FastMCP server (task 21.5; Req 17.1-17.3, 17.5-17.7).

Section 1 (in-process) drives ``aegis_procure.server.mcp`` through FastMCP's in-memory
``fastmcp.Client(mcp)``: the real MCP protocol path (list_tools, call_tool, argument
validation, structured content) without a child process. Every test runs with strict
air-gapped settings, the deterministic test backend and a sentinel ``GEMINI_API_KEY`` that
must never appear in a result, an error or a log.

Structured content equals ``model_dump(mode="json")`` of the tool's response model. Spec 1
contracts are ``strict=True``, so they are rebuilt with
``Contract.model_validate_json(json.dumps(payload))`` (JSON mode accepts ISO datetimes and
arrays for tuples).

Section 2 (task 22.3; Req 18.1-18.4) launches the real server as a child process and talks
to it over stdio: with the MCP SDK client (``mcp.ClientSession`` + ``stdio_client``), with
raw newline-delimited JSON-RPC (stdout hygiene), and through ``amber_client_demo.py``.
"""

from __future__ import annotations

import ast
import asyncio
import json
import logging
import os
import queue
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

import anyio
import pytest
from fastmcp import Client
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import LATEST_PROTOCOL_VERSION, CallToolResult, InitializeResult
from pydantic import BaseModel

import aegis_procure.server as server
from aegis_procure.config import AegisSettings, AirGapViolationError
from aegis_procure.contracts import (
    BidLevelingReport,
    ComplianceReport,
    PrequalificationReport,
    ProcurementPipelineResult,
    ProvenanceCitation,
    ScheduleRiskReport,
)
from aegis_procure.pipeline import (
    KNOWLEDGE_BASE_FILENAMES,
    PackageInputs,
    PipelineRun,
    run_procurement_pipeline,
)
from aegis_procure.server import (
    DATA_DIR_ENV_VAR,
    ERROR_MESSAGE_RE,
    PIPELINE_TOOL_NAME,
    TOOL_NAMES,
    ErrorCode,
    PipelineToolResult,
    mcp,
)
from aegis_procure.specialists.bid_leveling_agent import BID_LEVELING_TOOL_NAME
from aegis_procure.specialists.compliance_agent import COMPLIANCE_TOOL_NAME
from aegis_procure.specialists.llm_adapter import get_configured_backend
from aegis_procure.specialists.prequal_agent import PREQUAL_TOOL_NAME
from aegis_procure.specialists.risk_equivalents_agent import RISK_TOOL_NAME

DATA = Path(__file__).resolve().parents[1] / "data"
PKG_A = "package_a_switchgear"
PKG_B = "package_b_chiller_ood"
PACKAGES = (PKG_A, PKG_B)

REQUIRED_TOOL_NAMES = (
    "audit_bim_and_submittal_compliance",
    "level_bids_and_clarify",
    "forecast_disruption_and_equivalents",
    "vet_vendor_prequalification",
    "run_procurement_pipeline",
)
SPECIALIST_CONTRACTS: dict[str, type[BaseModel]] = {
    COMPLIANCE_TOOL_NAME: ComplianceReport,
    BID_LEVELING_TOOL_NAME: BidLevelingReport,
    RISK_TOOL_NAME: ScheduleRiskReport,
    PREQUAL_TOOL_NAME: PrequalificationReport,
}
UNGATED = "UNGATED_SPECIALIST_OUTPUT"

# Not shaped like a Google key, so only the configured-secret redaction can remove it.
SENTINEL = "aegis-test-sentinel-Q9xZ7kP2mW4vB8nR"
STRICT_ENV = {
    "AEGIS_MODE": "airgapped",
    "AEGIS_AIRGAP_STRICT": "1",
    "AEGIS_LLM_BACKEND": "deterministic_test",
    "GEMINI_API_KEY": SENTINEL,
}
FAKE_GOOGLE_KEY = "AIza" + "SyA1b2C3d4E5f6G7h8I9j0KlMnOpQrStUv"
FAKE_ABS_PATH = "/opt/aegis-internal/secrets/state.db"
NOW = datetime(2026, 4, 1, 12, 0, tzinfo=UTC)

# Fields derived from the wall clock or a timer; everything else must match a direct call.
TIME_KEYS = frozenset(
    {"completed_at", "generated_at", "decided_at", "timestamp", "timestamps", "latency_ms"}
)
CITATION_ID_FIELDS = ("ifc_guid", "cwicr_id", "oem_sku", "page_no", "row_idx", "bbox")
EXPECTED_GATE = {
    PKG_A: ("RECOMMEND_AWARD", "VEND-APEX-001"),
    PKG_B: ("ESCALATE_MANUAL_CHECK", None),
}


# ===========================================================================
# Section 1: in-process MCP contract tests (fastmcp.Client(mcp), in memory)
# ===========================================================================

# --- helpers ---------------------------------------------------------------


def _apply_strict_env(mp: pytest.MonkeyPatch) -> None:
    for name, value in STRICT_ENV.items():
        mp.setenv(name, value)
    mp.delenv(DATA_DIR_ENV_VAR, raising=False)


@pytest.fixture(autouse=True)
def _strict_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _apply_strict_env(monkeypatch)


async def _list_tools_async() -> list[Any]:
    async with Client(mcp) as client:
        return await client.list_tools()


async def _call_async(tool: str, arguments: dict[str, Any]) -> Any:
    async with Client(mcp) as client:
        return await client.call_tool(tool, arguments, raise_on_error=False)


def _call(tool: str, arguments: dict[str, Any]) -> Any:
    """One MCP ``tools/call`` over a fresh in-memory session; errors come back as results."""
    return asyncio.run(_call_async(tool, arguments))


def _pkg_call(tool: str, package: str) -> Any:
    return _call(tool, {"package": package})


def _texts(result: Any) -> str:
    return "\n".join(getattr(block, "text", "") for block in result.content)


def _assert_no_secret(text: str) -> None:
    assert SENTINEL not in text
    assert FAKE_GOOGLE_KEY not in text


def _ok(result: Any) -> dict[str, Any]:
    assert not result.is_error, _texts(result)
    structured = result.structured_content
    assert isinstance(structured, dict)
    _assert_no_secret(_texts(result))
    _assert_no_secret(json.dumps(structured))
    return structured


def _error(result: Any, code: ErrorCode) -> str:
    """Assert a structured AEGIS error with ``code``; return its message part."""
    assert result.is_error
    assert result.structured_content is None
    text = _texts(result)
    match = ERROR_MESSAGE_RE.fullmatch(text)
    assert match is not None, text
    assert match["code"] == code.value, text
    assert match["code"] in ErrorCode.__members__
    _assert_no_secret(text)
    return match["message"]


def _capture_logs(caplog: pytest.LogCaptureFixture) -> None:
    """Capture everything from the server's namespaces, INFO+ from everything else (root
    DEBUG would also capture third-party PDF parser debug noise and slow the run)."""
    caplog.set_level(logging.INFO)
    for name in ("aegis_procure", "fastmcp", "mcp"):
        caplog.set_level(logging.DEBUG, logger=name)


def _strip_time(node: Any) -> Any:
    """``node`` without wall-clock / timer derived keys, recursively."""
    if isinstance(node, dict):
        return {k: _strip_time(v) for k, v in node.items() if k not in TIME_KEYS}
    if isinstance(node, list):
        return [_strip_time(v) for v in node]
    return node


def _citation_dicts(node: Any) -> Iterator[dict[str, Any]]:
    """Every serialized ``ProvenanceCitation`` (dicts with its required keys) in ``node``."""
    if isinstance(node, dict):
        if {"source_type", "doc_id", "quote"} <= node.keys():
            yield node
        for value in node.values():
            yield from _citation_dicts(value)
    elif isinstance(node, list):
        for value in node:
            yield from _citation_dicts(value)


def _model_citations(obj: Any) -> Iterator[ProvenanceCitation]:
    """Every ``ProvenanceCitation`` instance in a model tree."""
    if isinstance(obj, ProvenanceCitation):
        yield obj
    elif isinstance(obj, BaseModel):
        for name in type(obj).model_fields:
            yield from _model_citations(getattr(obj, name))
    elif isinstance(obj, dict):
        for value in obj.values():
            yield from _model_citations(value)
    elif isinstance(obj, list | tuple):
        for value in obj:
            yield from _model_citations(value)


def _hashable(value: Any) -> Any:
    return tuple(value) if isinstance(value, list) else value


def _id_values(citations: Iterator[Any]) -> set[tuple[str, Any]]:
    values: set[tuple[str, Any]] = set()
    for citation in citations:
        data = citation if isinstance(citation, dict) else citation.model_dump()
        for field in CITATION_ID_FIELDS:
            if data.get(field) is not None:
                values.add((field, _hashable(data[field])))
    return values


def _resolve(root: dict[str, Any], node: dict[str, Any]) -> dict[str, Any]:
    """Follow a local ``$ref`` (FastMCP currently inlines them; kept for robustness)."""
    while "$ref" in node:
        target: Any = root
        for part in node["$ref"].removeprefix("#/").split("/"):
            target = target[part]
        node = target
    return node


def _gold(package_id: str) -> dict[str, Any]:
    return json.loads((DATA / package_id / "y_gold.json").read_text(encoding="utf-8"))


async def _direct_pipeline(package_id: str, data_dir: Path = DATA) -> PipelineRun:
    """The pipeline module called directly, configured exactly as the server does."""
    return await run_procurement_pipeline(
        PackageInputs(
            package_id=package_id,
            package_dir=data_dir / package_id,
            knowledge_base_dir=data_dir,
        ),
        AegisSettings(),
        backend=get_configured_backend(),
        now=lambda: NOW,
    )


def _make_data_root(
    tmp_path: Path,
    source: str,
    *,
    name: str | None = None,
    drop_quotes: bool = False,
    drop_kb: str | None = None,
) -> Path:
    """A temp data root holding a copy of ``source`` (optionally renamed) and the KB."""
    root = tmp_path / "data_root"
    root.mkdir()
    ignore = shutil.ignore_patterns("quotes") if drop_quotes else None
    shutil.copytree(DATA / source, root / (name or source), ignore=ignore)
    for filename in KNOWLEDGE_BASE_FILENAMES:
        if filename != drop_kb:
            shutil.copy2(DATA / filename, root / filename)
    return root


# --- module-scoped results (each package runs once per tool) ----------------


@pytest.fixture(scope="module")
def tools() -> dict[str, Any]:
    with pytest.MonkeyPatch.context() as mp:
        _apply_strict_env(mp)
        listed = asyncio.run(_list_tools_async())
    return {tool.name: tool for tool in listed}


@pytest.fixture(scope="module")
def pipeline_runs() -> dict[str, tuple[dict[str, Any], PipelineRun]]:
    """``package -> (MCP structured content, direct pipeline run)``."""
    runs: dict[str, tuple[dict[str, Any], PipelineRun]] = {}
    with pytest.MonkeyPatch.context() as mp:
        _apply_strict_env(mp)
        for package in PACKAGES:
            structured = _ok(_pkg_call(PIPELINE_TOOL_NAME, package))
            runs[package] = (structured, asyncio.run(_direct_pipeline(package)))
    return runs


@pytest.fixture(scope="module")
def specialist_results() -> dict[tuple[str, str], dict[str, Any]]:
    results: dict[tuple[str, str], dict[str, Any]] = {}
    with pytest.MonkeyPatch.context() as mp:
        _apply_strict_env(mp)
        for name in SPECIALIST_CONTRACTS:
            for package in PACKAGES:
                results[(name, package)] = _ok(_pkg_call(name, package))
    return results


# --- discovery and schemas (Req 17.1, 17.2, 17.3, 17.4) ---------------------


def test_lists_exactly_the_five_required_tools(tools: dict[str, Any]) -> None:
    names = [tool.name for tool in asyncio.run(_list_tools_async())]
    assert Counter(names) == Counter(REQUIRED_TOOL_NAMES)
    assert set(tools) == set(REQUIRED_TOOL_NAMES)
    assert TOOL_NAMES == REQUIRED_TOOL_NAMES


@pytest.mark.parametrize("name", REQUIRED_TOOL_NAMES)
def test_input_schema_requires_one_package_string(tools: dict[str, Any], name: str) -> None:
    schema = tools[name].input_schema
    assert schema["type"] == "object"
    assert schema["required"] == ["package"]
    assert set(schema["properties"]) == {"package"}
    assert schema.get("additionalProperties") is False
    package = schema["properties"]["package"]
    assert package["type"] == "string"
    assert package["description"].strip()
    # The description lists the packages discovered generically at server start.
    for package_id in PACKAGES:
        assert package_id in package["description"]


@pytest.mark.parametrize(
    ("arguments", "fragment"),
    [
        ({"package": PKG_A, "unexpected": 1}, "unexpected"),
        ({"package": 5}, "package"),
        ({"package": None}, "package"),
        ({}, "package"),
    ],
    ids=["extra-arg", "int", "null", "missing"],
)
@pytest.mark.parametrize("name", REQUIRED_TOOL_NAMES)
def test_strict_input_validation_rejects_bad_arguments(
    monkeypatch: pytest.MonkeyPatch, name: str, arguments: dict[str, Any], fragment: str
) -> None:
    resolved: list[Any] = []
    real_resolve = server._resolve_package

    def spy(package: str) -> Any:
        resolved.append(package)
        return real_resolve(package)

    monkeypatch.setattr(server, "_resolve_package", spy)
    result = _call(name, arguments)
    assert result.is_error
    assert result.structured_content is None
    text = _texts(result)
    assert "validation error" in text
    assert fragment in text
    assert "Traceback" not in text
    _assert_no_secret(text)
    assert resolved == []  # rejected before the tool body ran


@pytest.mark.parametrize("name", REQUIRED_TOOL_NAMES)
def test_descriptions_and_annotations(tools: dict[str, Any], name: str) -> None:
    tool = tools[name]
    description = tool.description
    assert description and len(description.strip()) > 100
    low = description.lower()
    assert "human approval" in low
    assert "deterministic" in low
    if name == PIPELINE_TOOL_NAME:
        assert "never an award" in low
    else:
        assert "ungated" in low
        assert PIPELINE_TOOL_NAME in description
    annotations = tool.annotations.model_dump(by_alias=True)
    assert annotations["readOnlyHint"] is True
    assert annotations["openWorldHint"] is False
    assert annotations["destructiveHint"] is False
    assert annotations["idempotentHint"] is True


def test_pipeline_description_states_fixed_stage_order(tools: dict[str, Any]) -> None:
    low = tools[PIPELINE_TOOL_NAME].description.lower()
    position = low.index("fixed six-stage")
    for stage in (
        "compliance",
        "bid leveling",
        "schedule risk",
        "prequalification",
        "validator service",
        "h-cail gate",
    ):
        position = low.index(stage, position) + len(stage)


def test_pipeline_output_schema_embeds_the_result_contract(tools: dict[str, Any]) -> None:
    schema = tools[PIPELINE_TOOL_NAME].output_schema
    assert schema["type"] == "object"
    assert set(schema["required"]) == {"result", "summary"}
    assert "governance" not in schema["properties"]
    result = _resolve(schema, schema["properties"]["result"])
    contract = ProcurementPipelineResult.model_json_schema(mode="serialization")
    assert result["type"] == "object"
    assert set(result["properties"]) == set(ProcurementPipelineResult.model_fields)
    assert set(result["required"]) == set(contract["required"])
    for field in (
        "compliance_report",
        "bid_leveling_report",
        "schedule_risk_report",
        "prequalification_report",
        "validation_report",
        "gate_decision",
        "provenance",
        "telemetry",
        "completed_at",
    ):
        assert field in result["properties"]
    provenance = _resolve(schema, result["properties"]["provenance"])
    citation = _resolve(schema, provenance["items"])
    assert set(citation["properties"]) == set(ProvenanceCitation.model_fields)
    assert {"doc_id", *CITATION_ID_FIELDS} <= set(citation["properties"])


@pytest.mark.parametrize(("name", "contract"), SPECIALIST_CONTRACTS.items())
def test_specialist_output_schema_embeds_report_and_governance(
    tools: dict[str, Any], name: str, contract: type[BaseModel]
) -> None:
    schema = tools[name].output_schema
    assert schema["type"] == "object"
    assert {"package_id", "report"} <= set(schema["required"])
    properties = schema["properties"]
    assert set(properties) == {"package_id", "governance", "note", "report"}
    governance = properties["governance"]
    assert governance["const"] == UNGATED
    assert governance["type"] == "string"
    report = _resolve(schema, properties["report"])
    contract_schema = contract.model_json_schema(mode="serialization")
    assert set(report["properties"]) == set(contract.model_fields)
    assert set(report.get("required", [])) == set(contract_schema.get("required", []))


# --- execution, both packages (Req 17.2, 17.6) ------------------------------


@pytest.mark.parametrize("package", PACKAGES)
def test_pipeline_result_revalidates_and_matches_direct_call(
    pipeline_runs: dict[str, tuple[dict[str, Any], PipelineRun]], package: str
) -> None:
    structured, run = pipeline_runs[package]
    assert set(structured) == {"result", "summary"}
    result = ProcurementPipelineResult.model_validate_json(json.dumps(structured["result"]))
    assert result.package_id == package
    assert result.model_dump(mode="json") == structured["result"]
    PipelineToolResult.model_validate_json(json.dumps(structured))
    expected = PipelineToolResult(result=run.result, summary=run.to_summary()).model_dump(
        mode="json"
    )
    assert _strip_time(structured) == _strip_time(expected)
    summary = structured["summary"]
    assert summary["execution_status"] == "COMPLETED"
    assert summary["failed_stages"] == []
    assert [s["stage"] for s in summary["stages"]] == [
        "compliance",
        "bid_leveling",
        "schedule_risk",
        "prequalification",
        "validator",
        "hcail_gate",
    ]


@pytest.mark.parametrize("package", PACKAGES)
def test_pipeline_gate_decision_matches_gold(
    pipeline_runs: dict[str, tuple[dict[str, Any], PipelineRun]], package: str
) -> None:
    structured, _ = pipeline_runs[package]
    gold = _gold(package)["hcail"]
    decision, vendor = EXPECTED_GATE[package]
    assert (gold["package_decision"], gold["recommended_vendor_id"]) == (decision, vendor)
    gate = structured["summary"]["gate"]
    assert gate["decision"] == decision
    assert structured["result"]["gate_decision"]["decision"] == decision
    assert gate["recommended_vendor_id"] == vendor
    if vendor is not None:
        assert vendor in json.dumps(structured["summary"])
    assert {v: e["decision"] for v, e in gate["per_vendor"].items()} == gold["per_vendor"]
    assert gate["requires_human_approval"] is True
    assert structured["result"]["gate_decision"]["requires_human_approval"] is True
    assert gate["authorization_state"] == "MACHINE_RECOMMENDATION"


@pytest.mark.parametrize("package", PACKAGES)
@pytest.mark.parametrize(("name", "contract"), SPECIALIST_CONTRACTS.items())
def test_specialist_tool_returns_ungated_contract_report(
    specialist_results: dict[tuple[str, str], dict[str, Any]],
    name: str,
    contract: type[BaseModel],
    package: str,
) -> None:
    structured = specialist_results[(name, package)]
    assert set(structured) == {"package_id", "governance", "note", "report"}
    assert structured["package_id"] == package
    assert structured["governance"] == UNGATED
    assert PIPELINE_TOOL_NAME in structured["note"]
    report = contract.model_validate_json(json.dumps(structured["report"]))
    assert report.model_dump()["package_id"] == package
    assert report.model_dump(mode="json") == structured["report"]


def test_renamed_package_copy_runs_through_the_same_generic_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Req 17.6: a package is any directory with schedule_cpm.json, whatever its name.

    The schedule declares its own ``package_id`` (dataset contract), so the copy's schedule
    is re-labelled to the new directory name, as a genuinely new package would be."""
    renamed = "renamed_copy_of_b"
    root = _make_data_root(tmp_path, PKG_B, name=renamed)
    schedule_path = root / renamed / "schedule_cpm.json"
    schedule = json.loads(schedule_path.read_text(encoding="utf-8"))
    assert schedule["package_id"] == PKG_B
    schedule["package_id"] = renamed
    schedule_path.write_text(json.dumps(schedule), encoding="utf-8")
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(root))
    structured = _ok(_pkg_call(PIPELINE_TOOL_NAME, renamed))
    assert structured["result"]["package_id"] == renamed
    gold = _gold(PKG_B)["hcail"]
    assert structured["summary"]["gate"]["decision"] == gold["package_decision"]
    # The data root is per call: the committed packages are not visible from this root.
    _error(_pkg_call(PIPELINE_TOOL_NAME, PKG_B), ErrorCode.PACKAGE_NOT_FOUND)


# --- provenance through serialization (Req 17.7) ----------------------------


@pytest.mark.parametrize("package", PACKAGES)
def test_provenance_survives_serialization(
    pipeline_runs: dict[str, tuple[dict[str, Any], PipelineRun]], package: str
) -> None:
    structured, run = pipeline_runs[package]
    raw = list(_citation_dicts(structured["result"]))
    revalidated = [ProvenanceCitation.model_validate_json(json.dumps(c)) for c in raw]
    direct = list(_model_citations(run.result))
    assert raw
    assert Counter(c.model_dump_json() for c in revalidated) == Counter(
        c.model_dump_json() for c in direct
    )
    top_level = [
        ProvenanceCitation.model_validate_json(json.dumps(c))
        for c in structured["result"]["provenance"]
    ]
    assert top_level == list(run.result.provenance)
    mcp_ids = _id_values(iter(raw))
    assert mcp_ids == _id_values(iter(direct))
    assert {field for field, _ in mcp_ids} == set(CITATION_ID_FIELDS)


# --- structured errors (Req 17.5, 17.8, 17.9) --------------------------------


@pytest.mark.parametrize("bad", ["../etc", "/etc", "a/b", "..", ".", ""])
@pytest.mark.parametrize("name", REQUIRED_TOOL_NAMES)
def test_invalid_package_name(name: str, bad: str) -> None:
    message = _error(_pkg_call(name, bad), ErrorCode.INVALID_PACKAGE_NAME)
    for package_id in PACKAGES:
        assert package_id in message


@pytest.mark.parametrize("name", REQUIRED_TOOL_NAMES)
def test_unknown_package_lists_valid_packages(name: str) -> None:
    message = _error(_pkg_call(name, "package_z_unknown"), ErrorCode.PACKAGE_NOT_FOUND)
    assert "package_z_unknown" in message
    for package_id in PACKAGES:
        assert package_id in message


@pytest.mark.parametrize(
    ("drop_quotes", "drop_kb", "expected"),
    [
        (True, None, "no vendor quotes"),
        (False, KNOWLEDGE_BASE_FILENAMES[0], KNOWLEDGE_BASE_FILENAMES[0]),
    ],
    ids=["no-quotes", "no-knowledge-base-file"],
)
@pytest.mark.parametrize("name", REQUIRED_TOOL_NAMES)
def test_missing_input_is_reported_without_host_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    drop_quotes: bool,
    drop_kb: str | None,
    expected: str,
) -> None:
    root = _make_data_root(tmp_path, PKG_A, drop_quotes=drop_quotes, drop_kb=drop_kb)
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(root))
    message = _error(_pkg_call(name, PKG_A), ErrorCode.PIPELINE_INPUT_MISSING)
    assert expected in message
    assert str(tmp_path) not in message
    assert str(tmp_path.resolve()) not in message


def test_invalid_llm_backend_is_a_configuration_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AEGIS_LLM_BACKEND", "bogus")
    message = _error(_pkg_call(PIPELINE_TOOL_NAME, PKG_A), ErrorCode.CONFIGURATION_ERROR)
    assert "AEGIS_LLM_BACKEND" in message


def test_invalid_settings_value_is_not_echoed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AEGIS_MODE", "definitely-not-a-mode")
    message = _error(_pkg_call(PIPELINE_TOOL_NAME, PKG_A), ErrorCode.CONFIGURATION_ERROR)
    assert "AEGIS_MODE" in message
    assert "definitely-not-a-mode" not in message


@pytest.mark.parametrize("chained", [False, True], ids=["direct", "in-cause-chain"])
def test_airgap_violation_names_only_the_blocked_host(
    monkeypatch: pytest.MonkeyPatch, chained: bool
) -> None:
    async def blocked(*_args: Any, **_kwargs: Any) -> Any:
        if not chained:
            raise AirGapViolationError("evil.example.com")
        try:
            raise AirGapViolationError("evil.example.com")
        except AirGapViolationError as exc:
            raise RuntimeError("stage wrapper 10.9.8.7") from exc

    monkeypatch.setattr(server, "_run_pipeline", blocked)
    message = _error(_pkg_call(PIPELINE_TOOL_NAME, PKG_A), ErrorCode.AIRGAP_VIOLATION)
    assert re.findall(r"'([^']*)'", message) == ["evil.example.com"]
    assert "stage wrapper" not in message
    assert "10.9.8.7" not in message


def test_unexpected_error_is_generic_and_logs_are_redacted(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
) -> None:
    _capture_logs(caplog)

    async def crash(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError(
            f"backend said key={FAKE_GOOGLE_KEY} secret={SENTINEL} while reading {FAKE_ABS_PATH}"
        )

    monkeypatch.setattr(server, "_run_pipeline", crash)
    message = _error(_pkg_call(PIPELINE_TOOL_NAME, PKG_A), ErrorCode.INTERNAL_ERROR)
    ref = re.search(r"ref=([0-9a-f]{12})", message)
    assert ref is not None
    for leaked in (FAKE_GOOGLE_KEY, FAKE_ABS_PATH, "aegis-internal", "backend said"):
        assert leaked not in message
    logs = caplog.text + capfd.readouterr().err
    assert ref.group(1) in caplog.text  # details went to the (redacted) server log
    for leaked in (FAKE_GOOGLE_KEY, SENTINEL, FAKE_ABS_PATH):
        assert leaked not in logs


def test_secret_sentinel_never_leaks(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
) -> None:
    _capture_logs(caplog)
    results = [
        _pkg_call(PIPELINE_TOOL_NAME, PKG_A),
        _pkg_call(COMPLIANCE_TOOL_NAME, PKG_B),
        _pkg_call(PIPELINE_TOOL_NAME, "../etc"),
        _pkg_call(PIPELINE_TOOL_NAME, "package_z_unknown"),
        _call(PIPELINE_TOOL_NAME, {"package": 5}),
    ]
    monkeypatch.setenv("AEGIS_LLM_BACKEND", "bogus")
    results.append(_pkg_call(PIPELINE_TOOL_NAME, PKG_A))
    for result in results:
        assert SENTINEL not in _texts(result)
        assert SENTINEL not in json.dumps(result.structured_content)
    captured = capfd.readouterr()
    assert SENTINEL not in captured.out + captured.err + caplog.text


def test_pipeline_call_writes_nothing_to_stdout(capfd: pytest.CaptureFixture[str]) -> None:
    capfd.readouterr()
    _ok(_pkg_call(PIPELINE_TOOL_NAME, PKG_A))
    assert capfd.readouterr().out == ""


# --- no package-specific behaviour in the server (Req 17.6) -----------------


def _package_specific_tokens() -> set[str]:
    tokens: set[str] = set()
    for package_dir in DATA.iterdir():
        if not (package_dir / "schedule_cpm.json").is_file():
            continue
        tokens.add(package_dir.name)
        tokens |= {p for p in package_dir.name.split("_") if len(p) >= 5 and p != "package"}
        tokens |= {ifc.stem.split("_")[0] for ifc in package_dir.glob("*.ifc")}
        for quote in (package_dir / "quotes").glob("*.pdf"):
            tokens |= {quote.stem, quote.stem.split("_")[0]}
        gold = _gold(package_dir.name)
        tokens.add(gold["package_id"])
        tokens |= set(gold["hcail"]["per_vendor"])
    return {t.lower() for t in tokens if len(t) >= 4}


def test_server_has_no_package_or_vendor_specific_constants() -> None:
    tokens = _package_specific_tokens()
    assert {"package_a_switchgear", "chiller", "apex", "vend-apex-001"} <= tokens
    tree = ast.parse(Path(server.__file__).read_text(encoding="utf-8"))
    constants = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]
    hits = sorted({(t, c[:80]) for c in constants for t in tokens if t in c.lower()})
    assert hits == []


# ===========================================================================
# Section 2: real stdio MCP client <-> server (child process; task 22.3, Req 18.1-18.4)
# ===========================================================================
#
# Every test here spawns the real server (``python -m aegis_procure.server`` or the
# ``aegis-mcp`` console script) with strict air-gapped settings, the deterministic test
# backend and the secret sentinel in its environment. All of it runs offline.

REPO_ROOT = DATA.parent
DEMO_SCRIPT = REPO_ROOT / "amber_client_demo.py"
CONSOLE_SCRIPT = Path(sys.executable).parent / "aegis-mcp"
SERVER_MODULE_COMMAND = (sys.executable, "-m", "aegis_procure.server")
EXPECTED_SERVER_NAME = "aegis-procure-mcp"
EXPECTED_SERVER_VERSION = "0.1.0"
INVALID_PACKAGE = "../etc"
STDIO_TIMEOUT_S = 60.0
ORPHAN_POLL_S = 6.0
STRICT_TELEMETRY_MODE = "airgapped"


def _child_env() -> dict[str, str]:
    """This process's environment with the strict settings (and sentinel) forced on."""
    env = {**os.environ, **STRICT_ENV}
    env.pop(DATA_DIR_ENV_VAR, None)
    return env


def _marker_args(marker: str) -> list[str]:
    """A harmless unique argv token: ``--path`` only applies to streamable-http and is
    accepted (and ignored) in stdio mode, so it tags the child in the process table."""
    return ["--path", f"/mcp-test-{marker}"]


def _server_pids(marker: str) -> list[int]:
    """PIDs whose command line holds ``marker`` (``ps -A -ww``: macOS and Linux)."""
    out = subprocess.run(
        ["ps", "-A", "-ww", "-o", "pid=,args="],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    ).stdout
    return [int(line.split(None, 1)[0]) for line in out.splitlines() if marker in line]


def _wait_no_server(marker: str) -> list[int]:
    """Poll up to ``ORPHAN_POLL_S`` for the tagged server to vanish; return what remains."""
    deadline = time.monotonic() + ORPHAN_POLL_S
    while (pids := _server_pids(marker)) and time.monotonic() < deadline:
        time.sleep(0.1)
    return pids


@dataclass(frozen=True)
class StdioRun:
    init: InitializeResult
    tool_names: list[str]
    calls: dict[str, CallToolResult]
    pids_while_open: list[int]
    pids_after_exit: list[int]
    server_stderr: str


async def _drive_stdio(
    command: str,
    args: list[str],
    errlog: IO[str],
    calls: dict[str, tuple[str, dict[str, Any]]],
    marker: str,
) -> tuple[InitializeResult, list[str], dict[str, CallToolResult], list[int]]:
    params = StdioServerParameters(command=command, args=args, env=_child_env(), cwd=str(REPO_ROOT))
    results: dict[str, CallToolResult] = {}
    with anyio.fail_after(STDIO_TIMEOUT_S):
        async with (
            stdio_client(params, errlog=errlog) as (read_stream, write_stream),
            ClientSession(read_stream, write_stream) as session,
        ):
            init = await session.initialize()
            listed = await session.list_tools()
            for key, (tool, arguments) in calls.items():
                results[key] = await session.call_tool(tool, arguments)
            pids_open = _server_pids(marker)  # brief blocking ps call while the server is up
    return init, [tool.name for tool in listed.tools], results, pids_open


def _run_stdio_session(
    command: tuple[str, ...],
    calls: dict[str, tuple[str, dict[str, Any]]],
    tmp_dir: Path,
) -> StdioRun:
    """One real SDK session over stdio; the process-table check runs after it closed."""
    marker = uuid.uuid4().hex
    executable, *args = command
    err_path = tmp_dir / f"server-{marker}.stderr"
    with err_path.open("w+", encoding="utf-8") as errlog:
        init, names, results, pids_open = asyncio.run(
            _drive_stdio(executable, [*args, *_marker_args(marker)], errlog, calls, marker)
        )
    return StdioRun(
        init=init,
        tool_names=names,
        calls=results,
        pids_while_open=pids_open,
        pids_after_exit=_wait_no_server(marker),
        server_stderr=err_path.read_text(encoding="utf-8"),
    )


@pytest.fixture(scope="module")
def stdio_run(tmp_path_factory: pytest.TempPathFactory) -> StdioRun:
    """One ``python -m aegis_procure.server`` session: both pipelines and one bad call."""
    calls = {package: (PIPELINE_TOOL_NAME, {"package": package}) for package in PACKAGES}
    calls["invalid"] = (PIPELINE_TOOL_NAME, {"package": INVALID_PACKAGE})
    return _run_stdio_session(SERVER_MODULE_COMMAND, calls, tmp_path_factory.mktemp("stdio"))


def _stdio_structured(stdio_run: StdioRun, package: str) -> dict[str, Any]:
    return _ok(stdio_run.calls[package])


# --- SDK session: initialize, discovery, entry point (Req 18.1, 18.2, 18.3) --


def test_stdio_sdk_session_initializes(stdio_run: StdioRun) -> None:
    assert stdio_run.init.server_info.name == EXPECTED_SERVER_NAME
    assert stdio_run.init.server_info.version == EXPECTED_SERVER_VERSION
    assert stdio_run.init.capabilities.tools is not None


def test_stdio_lists_exactly_the_five_tools(stdio_run: StdioRun) -> None:
    assert Counter(stdio_run.tool_names) == Counter(REQUIRED_TOOL_NAMES)


def test_stdio_console_script_entry_point(tmp_path: Path) -> None:
    assert CONSOLE_SCRIPT.is_file(), f"console script missing next to {sys.executable}"
    run = _run_stdio_session((str(CONSOLE_SCRIPT),), {}, tmp_path)
    assert run.init.server_info.name == EXPECTED_SERVER_NAME
    assert run.init.server_info.version == EXPECTED_SERVER_VERSION
    assert Counter(run.tool_names) == Counter(REQUIRED_TOOL_NAMES)
    assert run.pids_while_open
    assert run.pids_after_exit == []


# --- pipeline over stdio, both packages (Req 18.4) ---------------------------


@pytest.mark.parametrize("package", PACKAGES)
def test_stdio_pipeline_result_revalidates_and_matches_in_process(
    stdio_run: StdioRun,
    pipeline_runs: dict[str, tuple[dict[str, Any], PipelineRun]],
    package: str,
) -> None:
    structured = _stdio_structured(stdio_run, package)
    assert set(structured) == {"result", "summary"}
    result = ProcurementPipelineResult.model_validate_json(json.dumps(structured["result"]))
    assert result.package_id == package
    assert result.model_dump(mode="json") == structured["result"]
    PipelineToolResult.model_validate_json(json.dumps(structured))
    in_process, _ = pipeline_runs[package]
    assert _strip_time(structured) == _strip_time(in_process)
    assert structured["summary"]["execution_status"] == "COMPLETED"


@pytest.mark.parametrize("package", PACKAGES)
def test_stdio_pipeline_gate_matches_gold(stdio_run: StdioRun, package: str) -> None:
    structured = _stdio_structured(stdio_run, package)
    gold = _gold(package)["hcail"]
    gate = structured["summary"]["gate"]
    assert gate["decision"] == gold["package_decision"] == EXPECTED_GATE[package][0]
    assert structured["result"]["gate_decision"]["decision"] == gold["package_decision"]
    assert gate["recommended_vendor_id"] == gold["recommended_vendor_id"]
    assert {v: e["decision"] for v, e in gate["per_vendor"].items()} == gold["per_vendor"]
    assert gate["requires_human_approval"] is True
    assert structured["result"]["gate_decision"]["requires_human_approval"] is True
    assert gate["authorization_state"] == "MACHINE_RECOMMENDATION"


@pytest.mark.parametrize("package", PACKAGES)
def test_stdio_pipeline_provenance_carries_source_ids(stdio_run: StdioRun, package: str) -> None:
    provenance = _stdio_structured(stdio_run, package)["result"]["provenance"]
    assert provenance
    citations = [ProvenanceCitation.model_validate_json(json.dumps(c)) for c in provenance]
    for field in ("ifc_guid", "cwicr_id", "oem_sku"):
        values = [getattr(c, field) for c in citations if getattr(c, field) is not None]
        assert values, f"no {field} in the top-level provenance of {package}"
        assert all(isinstance(v, str) and v.strip() for v in values)


@pytest.mark.parametrize("package", PACKAGES)
def test_stdio_strict_airgap_is_honored_end_to_end(stdio_run: StdioRun, package: str) -> None:
    structured = _stdio_structured(stdio_run, package)
    records = structured["result"]["telemetry"]
    assert records
    for record in records:
        assert record["mode"] == STRICT_TELEMETRY_MODE
        assert record["airgap_enforced"] is True
        assert record["cost_usd"] == 0
    telemetry = structured["summary"]["telemetry"]
    entries = [*telemetry["specialists"], telemetry["pipeline"]]
    assert len(entries) == 5
    for entry in entries:
        assert entry["mode"] == STRICT_TELEMETRY_MODE
        assert entry["airgap_enforced"] is True
        assert entry["cost_usd"] == 0
        assert entry["live_call_count"] == 0


# --- error, shutdown, secrets over stdio ------------------------------------


def test_stdio_invalid_package_is_a_structured_error(stdio_run: StdioRun) -> None:
    result = stdio_run.calls["invalid"]
    _error(result, ErrorCode.INVALID_PACKAGE_NAME)
    assert _texts(result).startswith("[AEGIS_ERROR code=INVALID_PACKAGE_NAME]")


def test_stdio_session_exit_leaves_no_server_process(stdio_run: StdioRun) -> None:
    assert stdio_run.pids_while_open  # positive control: the marker finds the live server
    assert stdio_run.pids_after_exit == []


def test_stdio_server_stderr_has_no_secret(stdio_run: StdioRun) -> None:
    _assert_no_secret(stdio_run.server_stderr)


# --- raw stdout hygiene: newline-delimited JSON-RPC only --------------------


class _StdoutLines:
    """Reads a child's stdout on a thread so every wait has a deadline."""

    def __init__(self, stream: IO[str]) -> None:
        self.lines: list[str] = []
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._thread = threading.Thread(target=self._pump, args=(stream,), daemon=True)
        self._thread.start()

    def _pump(self, stream: IO[str]) -> None:
        for line in stream:
            self._queue.put(line)
        self._queue.put(None)

    def _next(self, deadline: float) -> str | None:
        try:
            line = self._queue.get(timeout=max(0.0, deadline - time.monotonic()))
        except queue.Empty:
            raise AssertionError("timed out reading the server's stdout") from None
        if line is not None:
            self.lines.append(line)
        return line

    def response(self, request_id: int, timeout: float = STDIO_TIMEOUT_S) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while (line := self._next(deadline)) is not None:
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue  # reported by the hygiene assertion
            # A response (not a server-to-client request that reuses the id number).
            is_response = isinstance(message, dict) and "method" not in message
            if is_response and message.get("id") == request_id:
                return message
        raise AssertionError(f"stdout closed before the response to request {request_id}")

    def drain(self, timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        while self._next(deadline) is not None:
            pass


def _send(stdin: IO[str], message: dict[str, Any]) -> None:
    stdin.write(json.dumps(message) + "\n")
    stdin.flush()


def _request(request_id: int, method: str, params: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}


def _assert_jsonrpc_line(line: str) -> None:
    message = json.loads(line)
    assert isinstance(message, dict), line
    assert message.get("jsonrpc") == "2.0", line
    if "method" in message:
        assert isinstance(message["method"], str), line
    else:
        assert "id" in message, line
        assert ("result" in message) != ("error" in message), line


def test_stdio_stdout_carries_only_jsonrpc(tmp_path: Path) -> None:
    err_path = tmp_path / "server.stderr"
    with err_path.open("w", encoding="utf-8") as errlog:
        proc = subprocess.Popen(
            list(SERVER_MODULE_COMMAND),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=errlog,
            text=True,
            encoding="utf-8",
            env=_child_env(),
            cwd=REPO_ROOT,
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            reader = _StdoutLines(proc.stdout)
            _send(
                proc.stdin,
                _request(
                    1,
                    "initialize",
                    {
                        "protocolVersion": LATEST_PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "aegis-raw-stdio-test", "version": "0"},
                    },
                ),
            )
            init = reader.response(1)
            assert init["result"]["serverInfo"]["name"] == EXPECTED_SERVER_NAME
            _send(proc.stdin, {"jsonrpc": "2.0", "method": "notifications/initialized"})
            _send(proc.stdin, _request(2, "tools/list", {}))
            listed = reader.response(2)
            names = [tool["name"] for tool in listed["result"]["tools"]]
            assert Counter(names) == Counter(REQUIRED_TOOL_NAMES)
            _send(
                proc.stdin,
                _request(
                    3, "tools/call", {"name": PIPELINE_TOOL_NAME, "arguments": {"package": PKG_B}}
                ),
            )
            called = reader.response(3)["result"]
            assert not called.get("isError")
            structured = called["structuredContent"]
            assert structured["result"]["package_id"] == PKG_B
            assert structured["summary"]["gate"]["decision"] == EXPECTED_GATE[PKG_B][0]
            proc.stdin.close()
            assert proc.wait(timeout=10) == 0
            reader.drain()
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
    assert len(reader.lines) >= 3
    for line in reader.lines:
        _assert_jsonrpc_line(line)
    _assert_no_secret("".join(reader.lines))
    _assert_no_secret(err_path.read_text(encoding="utf-8"))


# --- amber_client_demo.py end to end (Req 18.1-18.4) -------------------------

_SERVER_COMMAND_ARG = shlex.join(SERVER_MODULE_COMMAND)
DEMO_CASES: dict[str, list[str]] = {
    "default": ["--server-command", _SERVER_COMMAND_ARG],
    "package_b": ["--package", PKG_B, "--server-command", _SERVER_COMMAND_ARG],
    "json": ["--json", "--server-command", _SERVER_COMMAND_ARG],
    "unknown_package": ["--package", "nope", "--server-command", _SERVER_COMMAND_ARG],
    "missing_command": [
        "--server-command",
        shlex.join([str(REPO_ROOT / f"no-such-dir-{uuid.uuid4().hex}" / "aegis-mcp")]),
    ],
}


@pytest.fixture(scope="module")
def demo_runs() -> dict[str, subprocess.CompletedProcess[str]]:
    """Every demo invocation, run concurrently (each one spawns its own server)."""
    procs = {
        name: subprocess.Popen(
            [sys.executable, str(DEMO_SCRIPT), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=_child_env(),
            cwd=REPO_ROOT,
        )
        for name, args in DEMO_CASES.items()
    }
    runs: dict[str, subprocess.CompletedProcess[str]] = {}
    try:
        for name, proc in procs.items():
            out, err = proc.communicate(timeout=STDIO_TIMEOUT_S * 2)
            runs[name] = subprocess.CompletedProcess(proc.args, proc.returncode, out, err)
    finally:
        for proc in procs.values():
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
    return runs


def _report_section(report: str, title: str) -> str:
    start = report.index(f"== {title} ")
    end = report.find("\n== ", start + 1)
    return report[start:] if end == -1 else report[start:end]


def test_demo_default_package_report(
    demo_runs: dict[str, subprocess.CompletedProcess[str]],
) -> None:
    run = demo_runs["default"]
    assert run.returncode == 0, run.stderr
    report = run.stdout
    assert report.startswith(f"AEGIS-PROCURE audit report: {PKG_A}")
    server_part = _report_section(report, "Server / tools discovered")
    assert f"server: {EXPECTED_SERVER_NAME} {EXPECTED_SERVER_VERSION} (stdio)" in server_part
    for name in REQUIRED_TOOL_NAMES:
        assert f"[ok] {name}" in server_part
    gate_part = _report_section(report, "H-CAIL decision")
    assert "package decision: RECOMMEND_AWARD" in gate_part
    assert "recommended vendor: VEND-APEX-001" in gate_part
    approval_part = _report_section(report, "Human approval status")
    assert "requires_human_approval: True" in approval_part
    assert any(
        "not an award" in line and "human approval" in line for line in approval_part.splitlines()
    )


def test_demo_package_b_escalates(demo_runs: dict[str, subprocess.CompletedProcess[str]]) -> None:
    run = demo_runs["package_b"]
    assert run.returncode == 0, run.stderr
    assert run.stdout.startswith(f"AEGIS-PROCURE audit report: {PKG_B}")
    gate_part = _report_section(run.stdout, "H-CAIL decision")
    assert "package decision: ESCALATE_MANUAL_CHECK" in gate_part
    assert "recommended vendor: -" in gate_part


def test_demo_json_output(demo_runs: dict[str, subprocess.CompletedProcess[str]]) -> None:
    run = demo_runs["json"]
    assert run.returncode == 0, run.stderr
    payload = json.loads(run.stdout)
    assert set(payload) == {"result", "summary"}
    result = ProcurementPipelineResult.model_validate_json(json.dumps(payload["result"]))
    assert result.package_id == PKG_A
    assert result.gate_decision.decision == EXPECTED_GATE[PKG_A][0]
    assert payload["summary"]["gate"]["recommended_vendor_id"] == EXPECTED_GATE[PKG_A][1]


def test_demo_missing_server_command_is_a_startup_failure(
    demo_runs: dict[str, subprocess.CompletedProcess[str]],
) -> None:
    run = demo_runs["missing_command"]
    assert run.returncode == 4, run.stderr
    assert run.stdout == ""
    assert "could not start MCP server" in run.stderr
    assert "Traceback" not in run.stderr


def test_demo_unknown_package_is_a_tool_error(
    demo_runs: dict[str, subprocess.CompletedProcess[str]],
) -> None:
    run = demo_runs["unknown_package"]
    assert run.returncode == 1, run.stderr
    assert run.stdout == ""
    assert "[AEGIS_ERROR code=PACKAGE_NOT_FOUND]" in run.stderr
    assert "Traceback" not in run.stderr


def test_demo_runs_never_leak_the_secret(
    demo_runs: dict[str, subprocess.CompletedProcess[str]],
) -> None:
    for run in demo_runs.values():
        _assert_no_secret(run.stdout + run.stderr)


def test_demo_uses_only_the_mcp_sdk_boundary() -> None:
    """Req 18.8: the demo imports nothing from ``aegis_procure`` and uses the real SDK."""
    tree = ast.parse(DEMO_SCRIPT.read_text(encoding="utf-8"))
    modules: list[str] = []
    imported: set[tuple[str, str]] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "relative import in amber_client_demo.py"
            module = node.module or ""
            modules.append(module)
            imported |= {(module, alias.name) for alias in node.names}
    assert not [m for m in modules if m.split(".")[0] == "aegis_procure"]
    assert ("mcp", "ClientSession") in imported
    assert ("mcp.client.stdio", "stdio_client") in imported
