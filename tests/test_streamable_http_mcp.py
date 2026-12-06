"""Streamable HTTP MCP tests against the real API app served by uvicorn (task 5.8).

The app from ``create_app`` (MCP mounted at ``/mcp``, temporary run store) runs under a real
``uvicorn.Server`` on an ephemeral loopback port in a background thread. Clients are the
installed MCP SDK (``streamable_http_client`` + ``ClientSession``) and ``fastmcp.Client``
over HTTP. The transport is never mocked. Everything runs with strict air-gap settings and
the deterministic backend; no model is downloaded and no non-loopback host is contacted.
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from fastmcp import Client
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from aegis_procure import api, server
from aegis_procure.run_store import RunStore

PKG_A = "package_a_switchgear"
PKG_B = "package_b_chiller_ood"
REQUIRED_TOOL_NAMES = (
    "audit_bim_and_submittal_compliance",
    "level_bids_and_clarify",
    "forecast_disruption_and_equivalents",
    "vet_vendor_prequalification",
    "run_procurement_pipeline",
)
FORBIDDEN_NAME_PARTS = ("hcail", "approve", "authorize", "decision", "human")
EXPECTED_DECISIONS = {PKG_A: "RECOMMEND_AWARD", PKG_B: "ESCALATE_MANUAL_CHECK"}
STRICT_ENV = {
    "AEGIS_MODE": "airgapped",
    "AEGIS_AIRGAP_STRICT": "1",
    "HF_HUB_OFFLINE": "1",
    "AEGIS_LLM_BACKEND": "deterministic_test",
}
STARTUP_TIMEOUT_S = 60.0
SHUTDOWN_TIMEOUT_S = 30.0
CALL_TIMEOUT_S = 600.0


@dataclass
class LiveServer:
    """A uvicorn server in a background thread. ``stop`` is idempotent."""

    server: uvicorn.Server
    thread: threading.Thread
    port: int
    stopped: bool = field(default=False)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def mcp_url(self) -> str:
        return f"{self.base_url}/mcp"

    def stop(self) -> None:
        if self.stopped:
            return
        self.server.should_exit = True
        self.thread.join(SHUTDOWN_TIMEOUT_S)
        self.stopped = not self.thread.is_alive()


@pytest.fixture(scope="module", autouse=True)
def _strict_env() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as mp:
        for name, value in STRICT_ENV.items():
            mp.setenv(name, value)
        mp.delenv("GEMINI_API_KEY", raising=False)
        mp.delenv(server.DATA_DIR_ENV_VAR, raising=False)
        yield


@pytest.fixture(scope="module")
def live(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LiveServer]:
    store = RunStore(tmp_path_factory.mktemp("runs") / "runs.sqlite")
    application = api.create_app(run_store=store, mount_mcp=True)
    config = uvicorn.Config(
        application,
        host="127.0.0.1",
        port=0,
        log_config=None,
        access_log=False,
        lifespan="on",
        server_header=False,
    )
    uv_server = uvicorn.Server(config)
    thread = threading.Thread(target=uv_server.run, name="uvicorn-test", daemon=True)
    thread.start()
    deadline = time.monotonic() + STARTUP_TIMEOUT_S
    while not uv_server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            uv_server.should_exit = True
            thread.join(SHUTDOWN_TIMEOUT_S)
            pytest.fail("uvicorn did not start")
        time.sleep(0.05)
    port = uv_server.servers[0].sockets[0].getsockname()[1]
    handle = LiveServer(uv_server, thread, port)
    try:
        yield handle
    finally:
        handle.stop()
        assert handle.stopped, "server thread did not exit"


def _run(coro: Any) -> Any:
    async def bounded() -> Any:
        return await asyncio.wait_for(coro, CALL_TIMEOUT_S)

    return asyncio.run(bounded())


def _tool_view(tool: Any) -> dict[str, Any]:
    return {
        "name": tool.name,
        "description": tool.description,
        "inputSchema": tool.input_schema,
        "outputSchema": tool.output_schema,
        "annotations": tool.annotations.model_dump(mode="json", exclude_none=True)
        if tool.annotations
        else None,
    }


def _views(tools: list[Any]) -> dict[str, dict[str, Any]]:
    return {t.name: _tool_view(t) for t in tools}


def _packages() -> list[str]:
    return list(server.discover_package_names(server.data_root()))


async def _sdk_session(url: str, calls: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    out: dict[str, Any] = {"results": []}
    async with (
        streamable_http_client(url) as (read, write),
        ClientSession(read, write) as session,
    ):
        out["init"] = await session.initialize()
        out["tools"] = (await session.list_tools()).tools
        for tool, arguments in calls:
            out["results"].append(await session.call_tool(tool, arguments))
    return out


async def _fastmcp_session(url: str, calls: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    out: dict[str, Any] = {"results": []}
    async with Client(url) as client:
        out["tools"] = await client.list_tools()
        for tool, arguments in calls:
            out["results"].append(await client.call_tool(tool, arguments, raise_on_error=False))
    return out


async def _in_process_tools() -> list[Any]:
    async with Client(server.mcp) as client:
        return await client.list_tools()


@pytest.fixture(scope="module")
def sdk_session(live: LiveServer) -> dict[str, Any]:
    """One SDK session: initialize, list tools and run the pipeline for every package."""
    calls = [(server.PIPELINE_TOOL_NAME, {"package": p}) for p in _packages()]
    return _run(_sdk_session(live.mcp_url, calls))  # type: ignore[no-any-return]


@pytest.fixture(scope="module")
def fastmcp_session(live: LiveServer) -> dict[str, Any]:
    """One fastmcp.Client session over HTTP: list tools and run the pipeline for Package B."""
    return _run(  # type: ignore[no-any-return]
        _fastmcp_session(live.mcp_url, [(server.PIPELINE_TOOL_NAME, {"package": PKG_B})])
    )


@pytest.fixture(scope="module")
def in_process_views() -> dict[str, dict[str, Any]]:
    return _views(_run(_in_process_tools()))


def _structured(result: Any) -> dict[str, Any]:
    assert not result.is_error
    payload = result.structured_content
    assert isinstance(payload, dict)
    return payload


# --- initialization and discovery ------------------------------------------


def test_sdk_initializes(sdk_session: dict[str, Any]) -> None:
    init = sdk_session["init"]
    assert init.server_info.name == server.SERVER_NAME
    assert init.server_info.version == server.SERVER_VERSION
    assert init.capabilities.tools is not None


def test_sdk_lists_exactly_the_five_tools(sdk_session: dict[str, Any]) -> None:
    names = [t.name for t in sdk_session["tools"]]
    assert sorted(names) == sorted(REQUIRED_TOOL_NAMES)


def test_fastmcp_lists_exactly_the_five_tools(fastmcp_session: dict[str, Any]) -> None:
    names = [t.name for t in fastmcp_session["tools"]]
    assert sorted(names) == sorted(REQUIRED_TOOL_NAMES)


def test_sdk_schemas_equal_in_process(
    sdk_session: dict[str, Any], in_process_views: dict[str, dict[str, Any]]
) -> None:
    assert _views(sdk_session["tools"]) == in_process_views


def test_fastmcp_schemas_equal_in_process(
    fastmcp_session: dict[str, Any], in_process_views: dict[str, dict[str, Any]]
) -> None:
    assert _views(fastmcp_session["tools"]) == in_process_views


def test_no_tool_exposes_human_decision_or_approval(sdk_session: dict[str, Any]) -> None:
    for tool in sdk_session["tools"]:
        lowered = tool.name.lower()
        assert not any(part in lowered for part in FORBIDDEN_NAME_PARTS), tool.name


# --- pipeline over HTTP ----------------------------------------------------


def test_discovered_packages_include_both_spec2_packages() -> None:
    assert {PKG_A, PKG_B} <= set(_packages())


@pytest.mark.parametrize("package", [PKG_A, PKG_B])
def test_sdk_pipeline_result_validates_and_matches_gate(
    sdk_session: dict[str, Any], package: str
) -> None:
    index = _packages().index(package)
    payload = _structured(sdk_session["results"][index])
    assert set(payload) == {"result", "summary"}
    parsed = server.PipelineToolResult.model_validate_json(json.dumps(payload))
    assert parsed.result.package_id == package
    assert payload["summary"]["execution_status"] == "COMPLETED"
    assert payload["summary"]["gate"]["decision"] == EXPECTED_DECISIONS[package]
    assert payload["result"]["gate_decision"]["decision"] == EXPECTED_DECISIONS[package]
    assert payload["result"]["gate_decision"]["requires_human_approval"] is True


def test_every_discovered_package_runs_to_a_gate_decision(sdk_session: dict[str, Any]) -> None:
    packages = _packages()
    assert len(sdk_session["results"]) == len(packages)
    for result in sdk_session["results"]:
        payload = _structured(result)
        server.PipelineToolResult.model_validate_json(json.dumps(payload))
        assert payload["summary"]["gate"]["requires_human_approval"] is True


def test_fastmcp_pipeline_result_matches_sdk_result(
    sdk_session: dict[str, Any], fastmcp_session: dict[str, Any]
) -> None:
    payload = _structured(fastmcp_session["results"][0])
    server.PipelineToolResult.model_validate_json(json.dumps(payload))
    assert payload["summary"]["gate"]["decision"] == EXPECTED_DECISIONS[PKG_B]
    via_sdk = _structured(sdk_session["results"][_packages().index(PKG_B)])
    gate = {k: v for k, v in payload["result"]["gate_decision"].items() if k != "decided_at"}
    sdk_gate = {k: v for k, v in via_sdk["result"]["gate_decision"].items() if k != "decided_at"}
    assert gate == sdk_gate
    assert payload["result"]["package_id"] == via_sdk["result"]["package_id"] == PKG_B


# --- same server: API and URL behavior ------------------------------------


def test_same_server_answers_api_health(live: LiveServer) -> None:
    response = httpx.get(f"{live.base_url}/api/health", timeout=30, trust_env=False)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] in {"ok", "degraded"}
    assert body["airgap_strict"] is True
    assert body["llm_backend"] == "deterministic_test"
    assert body["run_store_ok"] is True


def test_trailing_slash_does_not_serve_mcp(live: LiveServer) -> None:
    response = httpx.post(
        f"{live.base_url}/mcp/",
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        follow_redirects=False,
        timeout=30,
        trust_env=False,
    )
    if response.is_redirect:
        assert response.headers["location"].rstrip("/").endswith("/mcp")
    else:
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "NOT_FOUND"


def test_unknown_path_uses_the_standard_error_body(live: LiveServer) -> None:
    response = httpx.get(f"{live.base_url}/nope", timeout=30, trust_env=False)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"


# --- app options and CLI ---------------------------------------------------


def test_main_refuses_non_loopback_host_under_strict_mode(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        api.main(["--host", "0.0.0.0"])
    assert excinfo.value.code == server.EXIT_BIND_REFUSED == 3
    assert "0.0.0.0" in capsys.readouterr().err


def test_create_app_without_mcp_serves_no_mcp_endpoint(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "nomcp.sqlite")
    application = api.create_app(run_store=store, mount_mcp=False)
    with TestClient(application) as client:
        assert client.get("/api/health").status_code == 200
        for method in ("GET", "POST"):
            response = client.request(method, "/mcp")
            assert response.status_code == 404
            assert response.json()["error"]["code"] == "NOT_FOUND"


# --- shutdown (keep last: it stops the shared server) ----------------------


def test_zz_shutdown_stops_server_and_refuses_connections(
    live: LiveServer, sdk_session: dict[str, Any]
) -> None:
    assert live.thread.is_alive()
    live.stop()
    assert live.stopped
    assert not live.thread.is_alive()
    assert live.server.started is False or live.server.should_exit
    with pytest.raises(OSError), socket.create_connection(("127.0.0.1", live.port), timeout=2):
        pass
    with pytest.raises(httpx.TransportError):
        httpx.get(f"{live.base_url}/api/health", timeout=5, trust_env=False)
    with pytest.raises(Exception):  # noqa: B017 - any transport failure is a refusal
        _run(_sdk_session(live.mcp_url, []))
