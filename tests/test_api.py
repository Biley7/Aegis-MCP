"""Control-plane API tests (task 5.7; Req 8.8, 9.7, 9.8, 10.x, 11.x, 12.x, 13.x, 14.x, 15.x).

Every test runs with strict air-gap settings, ``HF_HUB_OFFLINE=1``, the deterministic test
backend, a sentinel ``GEMINI_API_KEY`` and a dead loopback ``OLLAMA_HOST``; nothing talks to a
real Ollama and nothing is downloaded. One real pipeline run per package (through the HTTP
endpoint) and one streamed run are executed once per module. Tests that mutate state work on
a fresh SQLite copy of that baseline store, so no test re-runs the pipeline. The last test is a
security sweep over every response body and log record collected during the module.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastmcp import Client as McpClient
from starlette.testclient import TestClient

from aegis_procure import api, server
from aegis_procure.config import AegisSettings, AirGapViolationError
from aegis_procure.pipeline import STAGE_ORDER, PipelineInputError
from aegis_procure.run_store import RunStore
from aegis_procure.services.hcail_gate import GATE_ACTOR_ID
from aegis_procure.specialists.llm_adapter import InferenceBackendError

REPO = Path(__file__).resolve().parents[1]
DATA = REPO / "data"
PKG_A = "package_a_switchgear"
PKG_B = "package_b_chiller_ood"
SENTINEL_KEY = "sentinel-gemini-key-9f3a7c1e5b2d4086"
DEAD_OLLAMA = "http://127.0.0.1:9"
HUMAN = "pm.raj"
UNKNOWN_RUN = "00000000-0000-4000-8000-000000000000"

# Everything the security sweep inspects at the end of the module.
BODIES: list[str] = []
LOGS: list[str] = []
TMP_ROOTS: list[str] = []


class Client(TestClient):
    """TestClient that records every non-streaming response body for the sweep."""

    def send(self, request: Any, **kwargs: Any) -> Any:
        response = super().send(request, **kwargs)
        if not kwargs.get("stream"):
            BODIES.append(response.text)
        return response


# ---------------------------------------------------------------------------
# Environment, app and store helpers
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module", autouse=True)
def _strict_env(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    TMP_ROOTS.append(str(tmp_path_factory.getbasetemp().resolve()))
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("AEGIS_MODE", "airgapped")
        mp.setenv("AEGIS_AIRGAP_STRICT", "1")
        mp.setenv("HF_HUB_OFFLINE", "1")
        mp.setenv("AEGIS_LLM_BACKEND", "deterministic_test")
        mp.setenv("GEMINI_API_KEY", SENTINEL_KEY)
        mp.setenv("OLLAMA_HOST", DEAD_OLLAMA)
        mp.delenv("AEGIS_CORS_ORIGINS", raising=False)
        mp.delenv("AEGIS_DATA_DIR", raising=False)
        yield


@pytest.fixture(autouse=True)
def _collect_logs(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    caplog.set_level(logging.DEBUG)
    yield
    LOGS.append(caplog.text)


def settings_factory(**overrides: Any) -> Callable[[], AegisSettings]:
    def factory() -> AegisSettings:
        return AegisSettings(_env_file=None, **overrides)

    return factory


def make_app(
    db: Path,
    *,
    data_dir: Path = DATA,
    factory: Callable[[], AegisSettings] | None = None,
    mount_mcp: bool = False,
    **kwargs: Any,
) -> FastAPI:
    return api.create_app(
        run_store=RunStore(db),
        data_dir=data_dir,
        settings_factory=factory or settings_factory(),
        mount_mcp=mount_mcp,
        **kwargs,
    )


def copy_store(src: Path, dst: Path) -> Path:
    source = sqlite3.connect(src)
    target = sqlite3.connect(dst)
    try:
        source.backup(target)
    finally:
        source.close()
        target.close()
    return dst


def parse_sse(text: str) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        fields: dict[str, str] = {}
        for line in block.split("\n"):
            key, _, value = line.partition(": ")
            fields[key] = value
        frames.append(
            {"id": int(fields["id"]), "event": fields["event"], "data": json.loads(fields["data"])}
        )
    return frames


def error_code(response: Any) -> str:
    body = response.json()
    assert set(body) == {"error"}
    assert set(body["error"]) == {"code", "message", "request_id"}
    return str(body["error"]["code"])


@dataclass(frozen=True)
class Baseline:
    db: Path
    a: dict[str, Any]
    b: dict[str, Any]
    stream_text: str
    frames: list[dict[str, Any]]
    streamed_run: dict[str, Any]


@pytest.fixture(scope="module")
def baseline(_strict_env: None, tmp_path_factory: pytest.TempPathFactory) -> Baseline:
    db = tmp_path_factory.mktemp("baseline") / "runs.sqlite"
    with Client(make_app(db)) as client:
        a = client.post("/api/pipeline/run", json={"package_id": PKG_A, "mode": "airgapped"})
        b = client.post("/api/pipeline/run", json={"package_id": PKG_B, "mode": "airgapped"})
        assert a.status_code == 200, a.text
        assert b.status_code == 200, b.text
    stream_db = tmp_path_factory.mktemp("stream") / "runs.sqlite"
    with Client(make_app(stream_db)) as client:
        response = client.post(
            "/api/pipeline/run/stream",
            json={"package_id": PKG_A, "mode": "airgapped", "llm_backend": "deterministic_test"},
        )
        assert response.status_code == 200, response.text
        BODIES.append(response.text)
        frames = parse_sse(response.text)
        run_id = frames[-1]["data"]["run_id"]
        stored = client.get(f"/api/runs/{run_id}")
        assert stored.status_code == 200
    return Baseline(db, a.json(), b.json(), response.text, frames, stored.json())


@pytest.fixture
def db(baseline: Baseline, tmp_path: Path) -> Path:
    return copy_store(baseline.db, tmp_path / "runs.sqlite")


@pytest.fixture
def client(db: Path) -> Iterator[Client]:
    with Client(make_app(db)) as c:
        yield c


def decide(client: Client, run_id: str, decision: str, notes: str = "reviewed") -> Any:
    return client.post(
        f"/api/runs/{run_id}/hcail-decision",
        json={"decision": decision, "reviewer": HUMAN, "notes": notes},
    )


def authorize(client: Client, run_id: str, authorizer: str = "dir.mehta") -> Any:
    return client.post(
        f"/api/runs/{run_id}/authorize", json={"authorizer": authorizer, "notes": "award signed"}
    )


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------


def test_health_reports_offline_ollama_without_failing(client: Client) -> None:
    response = client.get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["mode"] == "airgapped"
    assert body["airgap_strict"] is True
    assert body["llm_backend"] == "deterministic_test"
    assert body["ollama_reachable"] is False
    assert body["ollama_models"] == []
    assert body["required_models_present"] is False
    assert body["packages_available"] == 2
    assert body["run_store_ok"] is True
    assert body["ollama_probe_note"]
    assert response.headers["x-request-id"]


def test_health_skips_probe_for_non_loopback_ollama_host(db: Path) -> None:
    factory = settings_factory(ollama_host="http://ollama.example.com:11434")
    with Client(make_app(db, factory=factory)) as client:
        body = client.get("/api/health").json()
    assert body["ollama_reachable"] is False
    assert "not a loopback host" in body["ollama_probe_note"]


# ---------------------------------------------------------------------------
# Packages and provenance
# ---------------------------------------------------------------------------


def test_packages_lists_both_datasets(client: Client) -> None:
    packages = {p["package_id"]: p for p in client.get("/api/packages").json()}
    assert set(packages) == {PKG_A, PKG_B}
    a = packages[PKG_A]
    assert a["csi_division"] == "26"
    assert a["bim_revisions"] and a["quote_count"] == 4
    assert a["has_gold_oracle"] is True
    assert "CWICR_PROVENANCE.md" in a["provenance_files"]
    assert packages[PKG_B]["csi_division"] == "23"


def test_copied_package_appears_and_invalid_directory_is_omitted(tmp_path: Path, db: Path) -> None:
    data = tmp_path / "data"
    shutil.copytree(
        DATA, data, ignore=shutil.ignore_patterns("__pycache__", "aegis_runs*", "package_b*")
    )
    shutil.copytree(DATA / PKG_A, data / "package_a_copy")
    (data / "broken_pkg").mkdir()
    (data / "broken_pkg" / "schedule_cpm.json").write_text("{}", encoding="utf-8")
    with Client(make_app(db, data_dir=data)) as client:
        ids = {p["package_id"] for p in client.get("/api/packages").json()}
        assert ids == {PKG_A, "package_a_copy"}
        provenance = client.get("/api/packages/package_a_copy/provenance")
        assert provenance.status_code == 200
        assert client.get("/api/packages/broken_pkg/provenance").status_code in (200, 404)
        assert client.get("/api/health").json()["packages_available"] == 2


@pytest.mark.parametrize("package_id", [PKG_A, PKG_B])
def test_provenance_for_both_packages(client: Client, package_id: str) -> None:
    response = client.get(f"/api/packages/{package_id}/provenance")
    assert response.status_code == 200
    body = response.json()
    assert body["package_id"] == package_id
    assert body["cwicr_provenance"]["sha256"] and body["dataset_contract"]["sha256"]
    paths = [a["path"] for a in body["artifacts"]]
    assert paths and all(not p.startswith("/") and ".." not in p for p in paths)
    assert not any(p.endswith("y_gold.json") for p in paths)
    assert all(len(a["sha256"]) == 64 and a["size_bytes"] > 0 for a in body["artifacts"])
    assert any(p.startswith(package_id) for p in paths)
    block = body["provenance"]
    assert "derived" in block["cwicr"]["notice"].lower()
    assert block["vendor_registry"]["synthetic"] is True and block["vendor_registry"]["disclosure"]
    assert block["oem_catalog"]["families_with_unverified_attributes"] is not None


@pytest.mark.parametrize(
    "name", ["..", "%2e%2e", "..%2f..%2fetc", "a%2Fb", "..%5C..", ".hidden", "pkg;rm", "x" * 300]
)
def test_provenance_rejects_path_traversal_names(client: Client, name: str) -> None:
    response = client.get(f"/api/packages/{name}/provenance")
    assert response.status_code in (400, 404)
    assert error_code(response) in {"INVALID_PACKAGE_NAME", "NOT_FOUND"}


def test_provenance_unknown_package_is_404(client: Client) -> None:
    response = client.get("/api/packages/no_such_package/provenance")
    assert response.status_code == 404
    assert error_code(response) == "PACKAGE_NOT_FOUND"


# ---------------------------------------------------------------------------
# Pipeline run
# ---------------------------------------------------------------------------


def test_package_a_run_recommends_award_pending_review(baseline: Baseline) -> None:
    run = baseline.a
    assert run["recommended_action"] == "RECOMMEND_AWARD"
    assert run["recommended_vendor_id"]
    assert run["gate_status"] == "PENDING_HUMAN_REVIEW"
    assert run["authorization_state"] == "MACHINE_RECOMMENDATION"
    assert run["audit_chain_valid"] is True
    assert run["airgap_enforced"] is True and run["mode"] == "airgapped"
    assert run["llm_backend"] == "deterministic_test"  # AEGIS_LLM_BACKEND default
    assert run["result"] and run["summary"] and run["audit_trail"]
    assert run["human_decision"] is None
    assert run["machine_recommendation"]["decision"] == "RECOMMEND_AWARD"


def test_package_b_run_escalates_to_manual_check(baseline: Baseline) -> None:
    run = baseline.b
    assert run["recommended_action"] == "ESCALATE_MANUAL_CHECK"
    assert run["gate_status"] == "PENDING_HUMAN_REVIEW"
    assert run["audit_chain_valid"] is True


def test_run_request_validation(client: Client) -> None:
    cases = [
        ({"package_id": PKG_A}, 422, "VALIDATION_ERROR"),
        ({"package_id": PKG_A, "mode": "bogus"}, 422, "VALIDATION_ERROR"),
        ({"package_id": PKG_A, "mode": "airgapped", "llm_backend": "bogus"}, 422, None),
        ({"package_id": PKG_A, "mode": "airgapped", "extra": 1}, 422, None),
        ({"package_id": "../etc", "mode": "airgapped"}, 400, "INVALID_PACKAGE_NAME"),
        ({"package_id": "nope", "mode": "airgapped"}, 404, "PACKAGE_NOT_FOUND"),
    ]
    for payload, status, code in cases:
        response = client.post("/api/pipeline/run", json=payload)
        assert response.status_code == status, payload
        if code:
            assert error_code(response) == code
    assert client.get("/api/runs").json().__len__() == 2  # nothing was persisted


def test_cloud_live_without_key_returns_422(db: Path) -> None:
    with Client(make_app(db, factory=settings_factory(gemini_api_key=None))) as client:
        response = client.post(
            "/api/pipeline/run",
            json={"package_id": PKG_A, "mode": "cloud", "llm_backend": "live"},
        )
        assert response.status_code == 422
        assert error_code(response) == "CLOUD_NOT_CONFIGURED"
        assert len(client.get("/api/runs").json()) == 2


def test_live_backend_failure_returns_503_without_fallback(client: Client) -> None:
    response = client.post(
        "/api/pipeline/run",
        json={"package_id": PKG_A, "mode": "airgapped", "llm_backend": "live"},
    )
    assert response.status_code == 503
    assert error_code(response) == "LLM_BACKEND_UNAVAILABLE"
    assert len(client.get("/api/runs").json()) == 2  # no deterministic fallback run


def _raising_pipeline(exc: Exception) -> Callable[..., Any]:
    async def fake(*args: Any, **kwargs: Any) -> Any:
        raise exc

    return fake


def test_airgap_violation_maps_to_403(client: Client, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        api,
        "run_procurement_pipeline",
        _raising_pipeline(AirGapViolationError("example.com", "blocked outbound call")),
    )
    response = client.post("/api/pipeline/run", json={"package_id": PKG_A, "mode": "airgapped"})
    assert response.status_code == 403
    assert error_code(response) == "AIRGAP_VIOLATION"


def test_escaped_backend_error_maps_to_503(client: Client, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        api,
        "run_procurement_pipeline",
        _raising_pipeline(InferenceBackendError("ollama", "connection refused")),
    )
    response = client.post("/api/pipeline/run", json={"package_id": PKG_A, "mode": "airgapped"})
    assert response.status_code == 503
    assert error_code(response) == "LLM_BACKEND_UNAVAILABLE"
    assert len(client.get("/api/runs").json()) == 2


# ---------------------------------------------------------------------------
# SSE streaming
# ---------------------------------------------------------------------------


def test_sse_event_sequence_and_stage_order(baseline: Baseline) -> None:
    frames = baseline.frames
    stages = [s.value for s in STAGE_ORDER]
    assert len(stages) == 6
    assert [f["id"] for f in frames] == list(range(1, 14))
    expected = [
        e for stage in stages for e in (("stage_started", stage), ("stage_completed", stage))
    ]
    got = [(f["event"], f["data"]["stage"]) for f in frames[:-1]]
    assert got == expected
    assert frames[-1]["event"] == "pipeline_completed"
    assert all(f["data"]["type"] == f["event"] for f in frames)
    for frame in frames[:-1]:
        data = frame["data"]
        if frame["event"] == "stage_started":
            assert data["total_stages"] == 6
            assert data["sequence_no"] == stages.index(data["stage"]) + 1
        else:
            assert isinstance(data["elapsed_ms"], (int, float)) and data["elapsed_ms"] >= 0
            assert data["status"] and data["procurement_status"]
            assert isinstance(data["verdict_summary"], dict)
    assert baseline.stream_text.endswith("\n\n")


def test_sse_persisted_run_is_retrievable_after_final_event(baseline: Baseline) -> None:
    final = baseline.frames[-1]["data"]
    stored = baseline.streamed_run
    assert final["run_id"] == stored["run_id"]
    assert final["gate_status"] == stored["gate_status"] == "PENDING_HUMAN_REVIEW"
    assert final["recommended_action"] == "RECOMMEND_AWARD"
    assert final["audit_chain_valid"] is True and stored["audit_chain_valid"] is True
    assert stored["llm_backend"] == "deterministic_test"


def test_sse_error_event_is_sanitized(client: Client, monkeypatch: pytest.MonkeyPatch) -> None:
    leak = f"stage blew up with {SENTINEL_KEY} reading /Users/someone/private/file.py"
    monkeypatch.setattr(
        api, "run_procurement_pipeline", _raising_pipeline(PipelineInputError(leak))
    )
    response = client.post(
        "/api/pipeline/run/stream", json={"package_id": PKG_A, "mode": "airgapped"}
    )
    assert response.status_code == 200
    BODIES.append(response.text)
    frames = parse_sse(response.text)
    assert [f["event"] for f in frames] == ["pipeline_error"]
    data = frames[0]["data"]
    assert data["code"] == "PIPELINE_INPUT_MISSING"
    assert SENTINEL_KEY not in response.text
    assert "/Users/someone" not in response.text
    assert "Traceback" not in response.text
    assert len(client.get("/api/runs").json()) == 2


def test_sse_invalid_request_is_a_normal_http_error(client: Client) -> None:
    for payload, status in (
        ({"package_id": "nope", "mode": "airgapped"}, 404),
        ({"package_id": PKG_A, "mode": "bogus"}, 422),
        ({"package_id": "../x", "mode": "airgapped"}, 400),
    ):
        response = client.post("/api/pipeline/run/stream", json=payload)
        assert response.status_code == status
        assert response.headers["content-type"].startswith("application/json")
        assert "error" in response.json()


async def test_sse_disconnect_cancels_pipeline_and_persists_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = RunStore(tmp_path / "disconnect.sqlite")
    store.initialize()
    prepared = await api.prepare_pipeline_run(
        api.PipelineRunRequest(package_id=PKG_A, mode="airgapped"), DATA, settings_factory()
    )

    class StillConnected:
        async def is_disconnected(self) -> bool:
            return False

    caplog.set_level(logging.INFO, logger="aegis_procure.api")
    generator = api._stream_pipeline_events(StillConnected(), prepared, store, asyncio.Lock())  # type: ignore[arg-type]
    first = await anext(generator)
    assert "event: stage_started" in first
    await generator.aclose()
    assert store.list_runs() == []
    assert "cancelling pipeline" in caplog.text


# ---------------------------------------------------------------------------
# Runs: list, retrieval, 404
# ---------------------------------------------------------------------------


def test_runs_list_is_newest_first_with_filters(client: Client, baseline: Baseline) -> None:
    runs = client.get("/api/runs").json()
    assert [r["run_id"] for r in runs] == [baseline.b["run_id"], baseline.a["run_id"]]
    assert "result" not in runs[0]
    only_a = client.get("/api/runs", params={"package_id": PKG_A}).json()
    assert [r["run_id"] for r in only_a] == [baseline.a["run_id"]]
    assert client.get("/api/runs", params={"limit": 1}).json()[0]["run_id"] == baseline.b["run_id"]
    pending = client.get("/api/runs", params={"gate_status": "PENDING_HUMAN_REVIEW"}).json()
    assert len(pending) == 2
    assert client.get("/api/runs", params={"gate_status": "APPROVED"}).json() == []
    assert client.get("/api/runs", params={"gate_status": "BOGUS"}).status_code == 422
    assert client.get("/api/runs", params={"limit": 0}).status_code == 422
    assert client.get("/api/runs", params={"limit": 501}).status_code == 422


def test_run_retrieval_and_audit_trail(client: Client, baseline: Baseline) -> None:
    run_id = baseline.a["run_id"]
    detail = client.get(f"/api/runs/{run_id}")
    assert detail.status_code == 200
    assert detail.json()["recommended_action"] == "RECOMMEND_AWARD"
    assert detail.json()["authorization_state"] == "MACHINE_RECOMMENDATION"
    trail = client.get(f"/api/runs/{run_id}/audit-trail").json()
    assert trail["run_id"] == run_id and trail["audit_chain_valid"] is True
    assert trail["events"][0]["actor_type"] == "machine"
    assert [e["seq"] for e in trail["events"]] == list(range(len(trail["events"])))


@pytest.mark.parametrize("run_id", [UNKNOWN_RUN, "not-a-uuid", "12345"])
def test_unknown_runs_return_404(client: Client, run_id: str) -> None:
    for method, path in (
        ("get", f"/api/runs/{run_id}"),
        ("get", f"/api/runs/{run_id}/audit-trail"),
    ):
        response = getattr(client, method)(path)
        assert response.status_code == 404
        assert error_code(response) == "RUN_NOT_FOUND"
    response = decide(client, run_id, "APPROVE")
    assert response.status_code == 404 and error_code(response) == "RUN_NOT_FOUND"
    response = authorize(client, run_id)
    assert response.status_code == 404 and error_code(response) == "RUN_NOT_FOUND"


# ---------------------------------------------------------------------------
# H-CAIL decisions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("decision", "status", "state"),
    [
        ("APPROVE", "APPROVED", "HUMAN_APPROVED"),
        ("REJECT", "REJECTED", "HUMAN_REJECTED"),
        ("REQUEST_CLARIFICATION", "CLARIFICATION_REQUESTED", "MACHINE_RECOMMENDATION"),
    ],
)
def test_each_decision_updates_status_and_keeps_machine_recommendation(
    client: Client, baseline: Baseline, decision: str, status: str, state: str
) -> None:
    run_id = baseline.a["run_id"]
    before = len(client.get(f"/api/runs/{run_id}/audit-trail").json()["events"])
    response = decide(client, run_id, decision, "  looks fine  ")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["gate_status"] == status
    assert body["authorization_state"] == state
    assert body["machine_recommendation"] == baseline.a["machine_recommendation"]
    assert body["human_decision"]["decision"] == decision
    assert body["human_decision"]["reviewer"] == HUMAN
    assert body["human_decision"]["notes"] == "looks fine"
    assert body["audit_chain_valid"] is True
    assert len(body["audit_trail"]) == before + 1
    assert body["audit_trail"][-1]["actor_type"] == "human"
    stored = client.get(f"/api/runs/{run_id}").json()
    assert stored["gate_status"] == status and stored["audit_chain_valid"] is True
    assert stored["machine_recommendation"] == baseline.a["machine_recommendation"]
    assert stored["recommended_action"] == "RECOMMEND_AWARD"


@pytest.mark.parametrize("final", ["APPROVE", "REJECT"])
def test_finalized_runs_refuse_further_decisions(
    client: Client, baseline: Baseline, final: str
) -> None:
    run_id = baseline.a["run_id"]
    assert decide(client, run_id, final).status_code == 200
    for decision in ("APPROVE", "REJECT", "REQUEST_CLARIFICATION"):
        response = decide(client, run_id, decision)
        assert response.status_code == 409
        assert error_code(response) == "INVALID_GATE_TRANSITION"
    assert client.get(f"/api/runs/{run_id}").json()["audit_chain_valid"] is True


def test_repeated_clarification_then_approve(client: Client, baseline: Baseline) -> None:
    run_id = baseline.b["run_id"]
    for _ in range(2):
        response = decide(client, run_id, "REQUEST_CLARIFICATION", "need more data")
        assert response.status_code == 200
        assert response.json()["gate_status"] == "CLARIFICATION_REQUESTED"
        assert response.json()["audit_chain_valid"] is True
    final = decide(client, run_id, "APPROVE", "clarified")
    assert final.status_code == 200
    assert final.json()["gate_status"] == "APPROVED"
    assert final.json()["audit_chain_valid"] is True
    assert final.json()["machine_recommendation"]["decision"] == "ESCALATE_MANUAL_CHECK"


def test_decision_validation_returns_422(client: Client, baseline: Baseline) -> None:
    run_id = baseline.a["run_id"]
    url = f"/api/runs/{run_id}/hcail-decision"
    good = {"decision": "APPROVE", "reviewer": HUMAN, "notes": "ok"}
    bad_payloads = [
        {**good, "reviewer": "   "},
        {**good, "notes": "   "},
        {**good, "reviewer": GATE_ACTOR_ID},
        {**good, "reviewer": GATE_ACTOR_ID.upper()},
        {**good, "decision": "MAYBE"},
        {**good, "reviewer": "r" * 129},
        {**good, "notes": "n" * 2001},
        {**good, "extra": "field"},
        {"decision": "APPROVE"},
    ]
    for payload in bad_payloads:
        response = client.post(url, json=payload)
        assert response.status_code == 422, payload
        assert error_code(response) == "VALIDATION_ERROR"
    assert client.get(f"/api/runs/{run_id}").json()["gate_status"] == "PENDING_HUMAN_REVIEW"


# ---------------------------------------------------------------------------
# Final authorization (REST only)
# ---------------------------------------------------------------------------


def test_authorize_after_approval_on_package_a(client: Client, baseline: Baseline) -> None:
    run_id = baseline.a["run_id"]
    assert decide(client, run_id, "APPROVE").status_code == 200
    response = authorize(client, run_id)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["authorization_state"] == "FINAL_AUTHORIZED"
    assert body["gate_status"] == "APPROVED"
    assert body["audit_chain_valid"] is True
    assert body["final_authorization"]["authorizer"] == "dir.mehta"
    assert (
        body["final_authorization"]["authorized_vendor_id"] == baseline.a["recommended_vendor_id"]
    )
    assert body["machine_recommendation"] == baseline.a["machine_recommendation"]
    assert body["audit_trail"][-1]["actor_type"] == "human"
    stored = client.get(f"/api/runs/{run_id}").json()
    assert stored["authorization_state"] == "FINAL_AUTHORIZED"
    assert stored["audit_chain_valid"] is True
    again = authorize(client, run_id)
    assert again.status_code == 409 and error_code(again) == "INVALID_GATE_TRANSITION"


def test_authorize_refused_for_pending_rejected_and_clarification(
    client: Client, baseline: Baseline
) -> None:
    run_id = baseline.a["run_id"]
    pending = authorize(client, run_id)
    assert pending.status_code == 409 and error_code(pending) == "INVALID_GATE_TRANSITION"
    assert decide(client, run_id, "REQUEST_CLARIFICATION").status_code == 200
    assert authorize(client, run_id).status_code == 409
    assert decide(client, run_id, "REJECT").status_code == 200
    rejected = authorize(client, run_id)
    assert rejected.status_code == 409 and error_code(rejected) == "INVALID_GATE_TRANSITION"
    stored = client.get(f"/api/runs/{run_id}").json()
    assert stored["authorization_state"] == "HUMAN_REJECTED"
    assert stored["audit_chain_valid"] is True


def test_authorize_refused_for_non_award_package_b(client: Client, baseline: Baseline) -> None:
    run_id = baseline.b["run_id"]
    assert decide(client, run_id, "APPROVE").status_code == 200
    response = authorize(client, run_id)
    assert response.status_code == 409
    assert error_code(response) == "INVALID_GATE_TRANSITION"
    assert client.get(f"/api/runs/{run_id}").json()["audit_chain_valid"] is True


def test_authorize_validation_returns_422(client: Client, baseline: Baseline) -> None:
    run_id = baseline.a["run_id"]
    assert decide(client, run_id, "APPROVE").status_code == 200
    url = f"/api/runs/{run_id}/authorize"
    good = {"authorizer": "dir.mehta", "notes": "signed"}
    for payload in (
        {**good, "authorizer": "  "},
        {**good, "notes": ""},
        {**good, "authorizer": GATE_ACTOR_ID},
        {**good, "authorizer": "a" * 129},
        {**good, "notes": "n" * 2001},
        {**good, "extra": 1},
        {"authorizer": "dir.mehta"},
    ):
        response = client.post(url, json=payload)
        assert response.status_code == 422, payload
        assert error_code(response) == "VALIDATION_ERROR"
    assert client.get(f"/api/runs/{run_id}").json()["authorization_state"] == "HUMAN_APPROVED"


async def test_authorization_is_rest_only_and_not_exposed_through_mcp() -> None:
    async with McpClient(server.mcp) as mcp_client:
        names = {tool.name for tool in await mcp_client.list_tools()}
    assert len(names) == 5
    assert not any(
        word in name.lower() for name in names for word in ("authoriz", "approv", "decision")
    )
    paths = {getattr(route, "path", "") for route in api.router.routes}
    assert "/api/runs/{run_id}/authorize" in paths


# ---------------------------------------------------------------------------
# Tamper detection and persistence
# ---------------------------------------------------------------------------


def test_tampered_database_is_detected_and_decisions_are_refused(
    db: Path, baseline: Baseline
) -> None:
    run_id = baseline.a["run_id"]
    conn = sqlite3.connect(db, isolation_level=None)
    try:
        conn.execute("DROP TRIGGER audit_events_no_update")
        conn.execute(
            "UPDATE audit_events SET entry_hash = ? WHERE run_id = ? AND seq = 0",
            ("f" * 64, run_id),
        )
    finally:
        conn.close()
    with Client(make_app(db)) as client:
        trail = client.get(f"/api/runs/{run_id}/audit-trail").json()
        assert trail["audit_chain_valid"] is False
        assert client.get(f"/api/runs/{run_id}").json()["audit_chain_valid"] is False
        untouched = client.get(f"/api/runs/{baseline.b['run_id']}").json()
        assert untouched["audit_chain_valid"] is True
        for response in (decide(client, run_id, "APPROVE"), authorize(client, run_id)):
            assert response.status_code == 409
            assert error_code(response) == "AUDIT_CHAIN_INVALID"


def test_state_persists_after_reinstantiating_the_app(db: Path, baseline: Baseline) -> None:
    run_id = baseline.a["run_id"]
    with Client(make_app(db)) as first:
        assert decide(first, run_id, "APPROVE").status_code == 200
        assert authorize(first, run_id).status_code == 200
    with Client(make_app(db)) as second:
        stored = second.get(f"/api/runs/{run_id}").json()
        assert stored["gate_status"] == "APPROVED"
        assert stored["authorization_state"] == "FINAL_AUTHORIZED"
        assert stored["audit_chain_valid"] is True
        assert stored["human_decision"]["reviewer"] == HUMAN
        assert len(second.get("/api/runs").json()) == 2


# ---------------------------------------------------------------------------
# Benchmarks
# ---------------------------------------------------------------------------


def test_benchmarks_available_when_results_file_exists(db: Path, tmp_path: Path) -> None:
    results = tmp_path / "results.json"
    results.write_text(
        json.dumps({"metrics": [{"name": "A_U", "value": 0.5}], "generated_by": "harness"}),
        encoding="utf-8",
    )
    app = make_app(db)
    app.state.benchmarks_path = results
    with Client(app) as client:
        body = client.get("/api/benchmarks").json()
    assert body["available"] is True
    assert body["metrics"] == [{"name": "A_U", "value": 0.5}]
    assert body["generated_by"] == "harness"


def test_benchmarks_unavailable_when_absent_or_invalid(db: Path, tmp_path: Path) -> None:
    app = make_app(db)
    app.state.benchmarks_path = tmp_path / "missing.json"
    with Client(app) as client:
        assert client.get("/api/benchmarks").json() == {"available": False, "metrics": []}
        assert not (tmp_path / "missing.json").exists()  # never generated
        bad = tmp_path / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        app.state.benchmarks_path = bad
        body = client.get("/api/benchmarks").json()
    assert body["available"] is False and body["metrics"] == []


# ---------------------------------------------------------------------------
# CORS, bind policy, error shape
# ---------------------------------------------------------------------------


def test_cors_defaults_and_preflight(client: Client) -> None:
    assert api.parse_cors_origins() == api.DEFAULT_CORS_ORIGINS
    ok = client.options(
        "/api/health",
        headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "GET"},
    )
    assert ok.status_code == 200
    assert ok.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert "access-control-allow-credentials" not in ok.headers
    allowed = ok.headers["access-control-allow-methods"]
    assert "GET" in allowed and "POST" in allowed and "DELETE" not in allowed
    denied = client.options(
        "/api/health",
        headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "GET"},
    )
    assert "access-control-allow-origin" not in denied.headers
    put = client.options(
        "/api/health",
        headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "PUT"},
    )
    assert put.status_code == 400


def test_cors_environment_and_invalid_configuration(
    monkeypatch: pytest.MonkeyPatch, db: Path
) -> None:
    monkeypatch.setenv("AEGIS_CORS_ORIGINS", "https://ui.example.org:8443/, http://localhost:3000")
    assert api.parse_cors_origins() == ("https://ui.example.org:8443", "http://localhost:3000")
    for bad in ("*", "http://*.example.com", "ftp://host", "http://host/path", "host", "http://"):
        monkeypatch.setenv("AEGIS_CORS_ORIGINS", bad)
        with pytest.raises(api.ConfigurationError):
            api.parse_cors_origins()
        with pytest.raises(api.ConfigurationError):
            make_app(db)
    monkeypatch.delenv("AEGIS_CORS_ORIGINS")
    with pytest.raises(api.ConfigurationError):
        make_app(db, cors_origins=["*"])


def test_bind_policy_refuses_all_interfaces_under_strict_mode(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        api.main(["--host", "0.0.0.0"])
    assert excinfo.value.code == server.EXIT_BIND_REFUSED == 3
    with pytest.raises(SystemExit) as remote:
        api.main(["--host", "0.0.0.0", "--allow-remote"])
    assert remote.value.code == 3


def test_main_bounds_graceful_shutdown_of_in_flight_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: SIGTERM with a run in flight must not block shutdown indefinitely."""
    import uvicorn

    captured: dict[str, object] = {}
    monkeypatch.setattr(uvicorn, "run", lambda *_a, **kw: captured.update(kw))
    api.main(["--host", "127.0.0.1", "--port", "8149"])
    assert captured["host"] == "127.0.0.1"
    assert captured["timeout_graceful_shutdown"] == api._GRACEFUL_SHUTDOWN_S == 30


def test_error_bodies_are_uniform_and_carry_request_ids(db: Path) -> None:
    with Client(make_app(db, mount_mcp=True)) as client:
        missing = client.get("/api/nope", headers={"X-Request-ID": "req-123"})
        assert missing.status_code == 404
        assert error_code(missing) == "NOT_FOUND"
        assert missing.headers["x-request-id"] == "req-123"
        assert missing.json()["error"]["request_id"] == "req-123"
        wrong_method = client.post("/api/health")
        assert wrong_method.status_code == 405
        assert error_code(wrong_method) == "METHOD_NOT_ALLOWED"
        assert client.get("/api/health").status_code == 200  # MCP mount does not shadow /api
        unknown = client.get("/somewhere/else")
        assert unknown.status_code == 404 and error_code(unknown) == "NOT_FOUND"
        unsafe = client.get("/api/health", headers={"X-Request-ID": "bad id with spaces"})
        assert unsafe.headers["x-request-id"] != "bad id with spaces"
        invalid = client.post("/api/pipeline/run", json={"package_id": PKG_A, "mode": "bogus"})
        assert "bogus" not in invalid.text  # validation errors never echo values


# ---------------------------------------------------------------------------
# Security sweep (keep last: it inspects everything collected above)
# ---------------------------------------------------------------------------


def test_zz_security_sweep_over_all_bodies_and_logs() -> None:
    assert len(BODIES) > 50
    corpus = BODIES + LOGS
    repo = str(REPO)
    repo_resolved = str(REPO.resolve())
    leaks: list[str] = []
    for text in corpus:
        if SENTINEL_KEY in text:
            leaks.append("GEMINI_API_KEY sentinel")
        if "Traceback" in text:
            leaks.append("traceback text")
        for root in (repo, repo_resolved, *TMP_ROOTS):
            if root and root in text:
                leaks.append(f"absolute path {root}")
    assert not leaks, sorted(set(leaks))
