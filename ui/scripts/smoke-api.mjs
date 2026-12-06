#!/usr/bin/env node
/**
 * AEGIS-PROCURE Control Tower: API smoke test (Spec 4, task 3.3).
 *
 * Usage:
 *   node scripts/smoke-api.mjs [baseUrl]            default http://127.0.0.1:8142
 *   SMOKE_PROXY_URL=http://127.0.0.1:5173 node scripts/smoke-api.mjs
 *       additionally re-runs the health and packages checks through the proxy
 *       (for example the Vite dev server).
 *
 * WARNING: this script WRITES RUNS to whatever run store the target API uses
 * (pipeline runs, human decisions, final authorizations, audit events).
 * Start the API with a temporary AEGIS_RUN_STORE_PATH, for example:
 *   AEGIS_RUN_STORE_PATH=$(mktemp -d)/runs.sqlite ...
 *
 * SAFETY: only llm_backend "deterministic_test" is ever sent. The script never
 * sends "live" and aborts when /api/health reports a non-deterministic backend
 * or a non-strict air-gap.
 *
 * Requirements: Node 18+ (global fetch), no dependencies, no test framework.
 * Exit code 0 when every check passes, 1 otherwise.
 */

const BASE = (process.argv[2] || "http://127.0.0.1:8142").replace(/\/+$/, "");
const PROXY = (process.env.SMOKE_PROXY_URL || "").replace(/\/+$/, "");
const BACKEND = "deterministic_test"; // the only backend this script may send
const STAGES = [
  "compliance",
  "bid_leveling",
  "schedule_risk",
  "prequalification",
  "validator",
  "hcail_gate",
];
const PKG_A = "package_a_switchgear";
const PKG_B = "package_b_chiller_ood";
const UNKNOWN_UUID = "00000000-0000-4000-8000-000000000000";

let passed = 0;
let failed = 0;

function pass(name, detail = "") {
  passed += 1;
  console.log(`PASS  ${name}${detail ? ` (${detail})` : ""}`);
}
function fail(name, reason) {
  failed += 1;
  console.log(`FAIL  ${name}: ${reason}`);
}
/** Run one named check; assertion failures and exceptions become FAIL lines. */
async function check(name, fn) {
  try {
    const detail = await fn();
    pass(name, typeof detail === "string" ? detail : "");
    return true;
  } catch (err) {
    fail(name, err instanceof Error ? err.message : String(err));
    return false;
  }
}
function assert(cond, msg) {
  if (!cond) throw new Error(msg);
}
function hasKeys(obj, keys, label) {
  assert(obj !== null && typeof obj === "object", `${label} is not an object`);
  const missing = keys.filter((k) => !(k in obj));
  assert(missing.length === 0, `${label} missing keys: ${missing.join(", ")}`);
}
function isObj(v) {
  return v !== null && typeof v === "object" && !Array.isArray(v);
}

async function http(base, method, path, body, headers = {}) {
  const init = { method, headers: { ...headers } };
  if (body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  const res = await fetch(`${base}${path}`, init);
  const text = await res.text();
  let json = null;
  try {
    json = text ? JSON.parse(text) : null;
  } catch {
    json = null;
  }
  return { status: res.status, headers: res.headers, json, text };
}
const api = (method, path, body, headers) => http(BASE, method, path, body, headers);

function expectStatus(res, status, label) {
  assert(res.status === status, `${label}: expected HTTP ${status}, got ${res.status} ${res.text.slice(0, 200)}`);
}
function expectError(res, status, code, label) {
  expectStatus(res, status, label);
  assert(isObj(res.json) && isObj(res.json.error), `${label}: body is not {error:{...}}`);
  hasKeys(res.json.error, ["code", "message", "request_id"], `${label} error`);
  if (code) assert(res.json.error.code === code, `${label}: expected code ${code}, got ${res.json.error.code}`);
}

const HEALTH_KEYS = [
  "status", "version", "mode", "airgap_strict", "llm_backend", "ollama_reachable",
  "ollama_models", "required_models_present", "packages_available", "run_store_ok",
  "ollama_probe_note",
];
const PACKAGE_KEYS = [
  "package_id", "name", "csi_division", "description", "bim_revisions", "quote_count",
  "has_gold_oracle", "provenance_files",
];
const RUN_SUMMARY_KEYS = [
  "run_id", "package_id", "mode", "llm_backend", "airgap_enforced", "created_at",
  "completed_at", "gate_status", "recommended_action", "recommended_vendor_id",
  "hallucination_count", "latency_ms", "cost_usd", "cost_status",
];
const RUN_DETAIL_KEYS = [
  ...RUN_SUMMARY_KEYS, "audit_chain_valid", "authorization_state", "result", "summary",
  "machine_recommendation", "human_decision", "audit_trail",
];
const RESULT_KEYS = [
  "pipeline_id", "package_id", "compliance_report", "bid_leveling_report",
  "schedule_risk_report", "prequalification_report", "validation_report", "gate_decision",
  "provenance", "telemetry", "completed_at",
];
const AUDIT_EVENT_KEYS = [
  "seq", "run_id", "timestamp", "actor_type", "actor_id", "action", "notes", "prev_hash",
  "entry_hash", "entry_id",
];

/** Parse an SSE byte stream into frames {id, event, data(raw), json}. */
async function readSse(res) {
  const frames = [];
  const decoder = new TextDecoder();
  let buf = "";
  const flush = (block) => {
    if (!block.trim()) return;
    const f = { id: null, event: null, data: "", json: null, malformed: false };
    for (const line of block.split("\n")) {
      if (line.startsWith(":")) continue;
      const i = line.indexOf(":");
      const field = i === -1 ? line : line.slice(0, i);
      const value = i === -1 ? "" : line.slice(i + 1).replace(/^ /, "");
      if (field === "id") f.id = value;
      else if (field === "event") f.event = value;
      else if (field === "data") f.data += (f.data ? "\n" : "") + value;
    }
    try {
      f.json = JSON.parse(f.data);
    } catch {
      f.malformed = true;
    }
    frames.push(f);
  };
  for await (const chunk of res.body) {
    buf += decoder.decode(chunk, { stream: true }).replace(/\r\n/g, "\n");
    let idx;
    while ((idx = buf.indexOf("\n\n")) !== -1) {
      flush(buf.slice(0, idx));
      buf = buf.slice(idx + 2);
    }
  }
  buf += decoder.decode();
  flush(buf.replace(/\r\n/g, "\n"));
  return frames;
}

async function streamRun(packageId) {
  const res = await fetch(`${BASE}/api/pipeline/run/stream`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
    body: JSON.stringify({ package_id: packageId, mode: "airgapped", llm_backend: BACKEND }),
  });
  if (res.status !== 200) {
    throw new Error(`stream HTTP ${res.status} ${(await res.text()).slice(0, 200)}`);
  }
  const ct = res.headers.get("content-type") || "";
  assert(ct.includes("text/event-stream"), `content-type is "${ct}", expected text/event-stream`);
  return readSse(res);
}

function validateFrames(frames) {
  assert(frames.length === 13, `expected 13 frames, got ${frames.length}`);
  const bad = frames.filter((f) => f.malformed || !isObj(f.json));
  assert(bad.length === 0, `${bad.length} frame(s) not valid JSON`);
  const seen = new Set();
  const started = [];
  const completed = [];
  for (const f of frames) {
    const t = f.json.type;
    assert(f.event === t, `frame event "${f.event}" != payload type "${t}"`);
    const key = `${t}:${f.json.stage ?? ""}`;
    assert(!seen.has(key), `duplicate frame ${key}`);
    seen.add(key);
    if (t === "stage_started") started.push(f.json.stage);
    if (t === "stage_completed") completed.push(f.json.stage);
  }
  assert(JSON.stringify(started) === JSON.stringify(STAGES), `stage_started order: ${started.join(",")}`);
  assert(JSON.stringify(completed) === JSON.stringify(STAGES), `stage_completed order: ${completed.join(",")}`);
  const last = frames[frames.length - 1].json;
  assert(last.type === "pipeline_completed", `last frame is ${last.type}, expected pipeline_completed`);
  assert(typeof last.run_id === "string" && last.run_id.length > 0, "pipeline_completed has no run_id");
  assert(!frames.some((f) => f.json.type === "pipeline_error"), "pipeline_error frame present");
  hasKeys(last, ["gate_status", "recommended_action", "audit_chain_valid", "result", "summary"], "pipeline_completed");
  return last.run_id;
}

async function main() {
  console.log(`AEGIS smoke test against ${BASE}${PROXY ? ` (proxy ${PROXY})` : ""}`);
  console.log("NOTE: this writes runs to the API's run store; use a temporary AEGIS_RUN_STORE_PATH.\n");

  // (1) health + safety gate
  let health = null;
  const healthOk = await check("1 GET /api/health shape", async () => {
    const res = await api("GET", "/api/health");
    expectStatus(res, 200, "health");
    hasKeys(res.json, HEALTH_KEYS, "health");
    assert(["ok", "degraded"].includes(res.json.status), `status "${res.json.status}"`);
    assert(Array.isArray(res.json.ollama_models), "ollama_models is not an array");
    health = res.json;
    return `status=${health.status}, backend=${health.llm_backend}`;
  });
  if (!healthOk) return abort("health check failed; refusing to continue");
  if (health.llm_backend !== "deterministic_test" || health.airgap_strict !== true) {
    fail(
      "1 safety gate",
      `llm_backend=${JSON.stringify(health.llm_backend)} airgap_strict=${JSON.stringify(health.airgap_strict)}; ` +
        "need deterministic_test and strict air-gap. Aborting without sending any run request.",
    );
    return abort("unsafe backend configuration");
  }
  pass("1 safety gate", "deterministic_test + airgap_strict");

  // (2) packages
  let packages = [];
  await check("2 GET /api/packages shape", async () => {
    const res = await api("GET", "/api/packages");
    expectStatus(res, 200, "packages");
    assert(Array.isArray(res.json), "body is not an array");
    res.json.forEach((p, i) => hasKeys(p, PACKAGE_KEYS, `packages[${i}]`));
    const ids = res.json.map((p) => p.package_id);
    for (const id of [PKG_A, PKG_B]) assert(ids.includes(id), `package ${id} missing (have ${ids.join(", ")})`);
    packages = res.json;
    return `${ids.length} packages`;
  });

  // (3) provenance
  for (const id of [PKG_A, PKG_B]) {
    await check(`3 provenance ${id}`, async () => {
      const res = await api("GET", `/api/packages/${id}/provenance`);
      expectStatus(res, 200, "provenance");
      hasKeys(res.json, ["package_id", "cwicr_provenance", "dataset_contract", "artifacts", "provenance"], "provenance");
      assert(res.json.package_id === id, `package_id ${res.json.package_id}`);
      hasKeys(res.json.cwicr_provenance, ["title", "summary", "sha256"], "cwicr_provenance");
      hasKeys(res.json.dataset_contract, ["title", "summary", "sha256"], "dataset_contract");
      assert(Array.isArray(res.json.artifacts), "artifacts is not an array");
      res.json.artifacts.forEach((a, i) => hasKeys(a, ["path", "kind", "role", "size_bytes", "sha256"], `artifacts[${i}]`));
      hasKeys(res.json.provenance, ["cwicr", "oem_catalog", "vendor_registry", "notice"], "provenance block");
      return `${res.json.artifacts.length} artifacts`;
    });
  }

  // (4) benchmarks
  await check("4 GET /api/benchmarks", async () => {
    const res = await api("GET", "/api/benchmarks");
    expectStatus(res, 200, "benchmarks");
    assert(res.json.available === true, `available=${res.json.available}`);
    hasKeys(res.json, ["execution_backend", "profiles", "metrics", "pareto_frontier"], "benchmarks");
    assert(typeof res.json.execution_backend === "string", "execution_backend not a string");
    assert(Array.isArray(res.json.profiles) && res.json.profiles.length > 0, "profiles empty");
    res.json.profiles.forEach((p, i) =>
      hasKeys(p, ["profile_id", "execution_backend", "status", "aggregate", "per_package"], `profiles[${i}]`));
    assert(Array.isArray(res.json.metrics) && res.json.metrics.length > 0, "metrics empty");
    hasKeys(res.json.metrics[0], ["profile_id", "package_id", "metrics"], "metrics[0]");
    hasKeys(res.json.pareto_frontier, ["aggregate"], "pareto_frontier");
    hasKeys(res.json.pareto_frontier.aggregate, ["optimal", "dominated", "excluded"], "pareto_frontier.aggregate");
    return `${res.json.profiles.length} profiles, backend=${res.json.execution_backend}`;
  });

  // (5) SSE runs
  const runIds = {};
  for (const id of [PKG_A, PKG_B]) {
    await check(`5 SSE run ${id}`, async () => {
      const frames = await streamRun(id);
      runIds[id] = validateFrames(frames);
      return `run_id=${runIds[id]}`;
    });
  }

  // (6) run detail + history, (7) audit trail
  for (const id of [PKG_A, PKG_B]) {
    const runId = runIds[id];
    if (!runId) {
      fail(`6 run detail ${id}`, "skipped: no run_id from SSE");
      fail(`7 audit trail ${id}`, "skipped: no run_id from SSE");
      continue;
    }
    await check(`6 GET /api/runs/{id} ${id}`, async () => {
      const res = await api("GET", `/api/runs/${runId}`);
      expectStatus(res, 200, "run detail");
      hasKeys(res.json, RUN_DETAIL_KEYS, "run detail");
      assert(res.json.run_id === runId, "run_id mismatch");
      assert(res.json.package_id === id, "package_id mismatch");
      assert(res.json.llm_backend === BACKEND, `llm_backend ${res.json.llm_backend}`);
      assert(typeof res.json.audit_chain_valid === "boolean", "audit_chain_valid not boolean");
      hasKeys(res.json.result, RESULT_KEYS, "result");
      hasKeys(res.json.summary, ["stages", "gate"], "summary");
      assert(Array.isArray(res.json.summary.stages) && res.json.summary.stages.length === 6, "summary.stages is not 6 entries");
      assert(
        JSON.stringify(res.json.summary.stages.map((s) => s.stage)) === JSON.stringify(STAGES),
        "summary.stages order differs from fixed order",
      );
      hasKeys(res.json.summary.gate, ["decision", "requires_human_approval", "authorization_state"], "summary.gate");
      return `gate=${res.json.gate_status}, decision=${res.json.summary.gate.decision}`;
    });
    await check(`6 GET /api/runs?package_id= contains run ${id}`, async () => {
      const res = await api("GET", `/api/runs?package_id=${encodeURIComponent(id)}`);
      expectStatus(res, 200, "run list");
      assert(Array.isArray(res.json), "body is not an array");
      const hit = res.json.find((r) => r.run_id === runId);
      assert(hit, `run ${runId} not in list of ${res.json.length}`);
      hasKeys(hit, RUN_SUMMARY_KEYS, "run list entry");
      assert(res.json.every((r) => r.package_id === id), "list contains other packages");
    });
    await check(`7 audit trail ${id}`, async () => {
      const res = await api("GET", `/api/runs/${runId}/audit-trail`);
      expectStatus(res, 200, "audit trail");
      hasKeys(res.json, ["run_id", "audit_chain_valid", "events"], "audit trail");
      assert(res.json.audit_chain_valid === true, "audit_chain_valid is not true");
      assert(res.json.events.length >= 1, "no events");
      res.json.events.forEach((e, i) => hasKeys(e, AUDIT_EVENT_KEYS, `events[${i}]`));
      const first = res.json.events[0];
      assert(first.seq === 0, `first seq ${first.seq}`);
      assert(first.action === "GATE_DECISION", `seq 0 action ${first.action}`);
    });
  }

  // (8) H-CAIL flow
  await hcailFlow(runIds);

  // (9) error shapes
  await check("9 unknown run uuid -> 404 RUN_NOT_FOUND", async () => {
    expectError(await api("GET", `/api/runs/${UNKNOWN_UUID}`), 404, "RUN_NOT_FOUND", "unknown uuid");
  });
  await check("9 non-uuid run id -> 404", async () => {
    expectError(await api("GET", "/api/runs/not-a-uuid"), 404, null, "non-uuid");
  });
  await check("9 /api/nope -> 404 NOT_FOUND", async () => {
    expectError(await api("GET", "/api/nope"), 404, "NOT_FOUND", "unknown path");
  });
  await check("9 bad package -> 400/404", async () => {
    const res = await api("GET", "/api/packages/does_not_exist/provenance");
    assert([400, 404].includes(res.status), `expected 400/404, got ${res.status}`);
    expectError(res, res.status, null, "bad package");
  });
  await check("9 bad body -> 422", async () => {
    // Intentionally invalid: no package_id/mode, and no llm_backend of any kind.
    expectError(await api("POST", "/api/pipeline/run", {}), 422, null, "bad body");
  });

  // (10) CORS preflight
  await check("10 CORS preflight (Origin http://localhost:5173)", async () => {
    const res = await api("OPTIONS", "/api/health", undefined, {
      Origin: "http://localhost:5173",
      "Access-Control-Request-Method": "GET",
    });
    const allow = res.headers.get("access-control-allow-origin");
    console.log(`      status=${res.status} access-control-allow-origin=${allow ?? "(missing)"}`);
    assert(allow, `access-control-allow-origin header missing (HTTP ${res.status})`);
    return `HTTP ${res.status}, allow-origin=${allow}`;
  });

  // Optional proxy re-run
  if (PROXY) {
    await check("P proxy health", async () => {
      const res = await http(PROXY, "GET", "/api/health");
      expectStatus(res, 200, "proxy health");
      hasKeys(res.json, HEALTH_KEYS, "proxy health");
      assert(res.json.llm_backend === "deterministic_test" && res.json.airgap_strict === true, "proxy target is not deterministic/strict");
    });
    await check("P proxy packages", async () => {
      const res = await http(PROXY, "GET", "/api/packages");
      expectStatus(res, 200, "proxy packages");
      assert(Array.isArray(res.json), "body is not an array");
      res.json.forEach((p, i) => hasKeys(p, PACKAGE_KEYS, `packages[${i}]`));
      const ids = res.json.map((p) => p.package_id);
      for (const id of [PKG_A, PKG_B]) assert(ids.includes(id), `package ${id} missing`);
    });
  }
  void packages;
  return summary();
}

async function hcailFlow(runIds) {
  const a = runIds[PKG_A];
  const b = runIds[PKG_B];
  const human = { reviewer: "smoke-reviewer", notes: "smoke test review" };
  const auth = { authorizer: "smoke-authorizer", notes: "smoke test authorization notes" };

  if (!a) {
    fail("8 H-CAIL Package A flow", "skipped: no Package A run");
  } else {
    const detail = await api("GET", `/api/runs/${a}`);
    const rec = detail.json?.summary?.gate?.decision;
    if (rec !== "RECOMMEND_AWARD") {
      fail("8 Package A expects RECOMMEND_AWARD", `got ${rec}; authorization steps skipped`);
    } else {
      pass("8 Package A expects RECOMMEND_AWARD");
      await check("8 authorize before approval -> 409 INVALID_GATE_TRANSITION", async () => {
        expectError(await api("POST", `/api/runs/${a}/authorize`, auth), 409, "INVALID_GATE_TRANSITION", "early authorize");
      });
      await check("8 APPROVE -> 200 HUMAN_APPROVED", async () => {
        const res = await api("POST", `/api/runs/${a}/hcail-decision`, { decision: "APPROVE", ...human });
        expectStatus(res, 200, "approve");
        assert(res.json.authorization_state === "HUMAN_APPROVED", `state ${res.json.authorization_state}`);
        assert(res.json.audit_chain_valid === true, "audit chain invalid after approve");
      });
      await check("8 second decision -> 409", async () => {
        expectError(await api("POST", `/api/runs/${a}/hcail-decision`, { decision: "REJECT", ...human }), 409, null, "second decision");
      });
      await check("8 authorize -> 200 FINAL_AUTHORIZED", async () => {
        const res = await api("POST", `/api/runs/${a}/authorize`, auth);
        expectStatus(res, 200, "authorize");
        assert(res.json.authorization_state === "FINAL_AUTHORIZED", `state ${res.json.authorization_state}`);
        assert(isObj(res.json.final_authorization), "final_authorization missing");
        assert(res.json.final_authorization.notes === auth.notes, "final_authorization.notes not returned");
      });
      await check("8 audit trail: 3 events, chain valid, FINAL_AUTHORIZATION notes ''", async () => {
        const res = await api("GET", `/api/runs/${a}/audit-trail`);
        expectStatus(res, 200, "audit trail");
        assert(res.json.audit_chain_valid === true, "audit_chain_valid is not true");
        assert(res.json.events.length === 3, `expected 3 events, got ${res.json.events.length}: ${res.json.events.map((e) => e.action).join(",")}`);
        const fin = res.json.events.find((e) => e.action === "FINAL_AUTHORIZATION");
        assert(fin, "no FINAL_AUTHORIZATION event");
        assert(fin.notes === "", `FINAL_AUTHORIZATION notes is ${JSON.stringify(fin.notes)}, expected ''`);
      });
    }
  }

  if (!b) {
    fail("8 H-CAIL Package B flow", "skipped: no Package B run");
  } else {
    await check("8 Package B REQUEST_CLARIFICATION -> CLARIFICATION_REQUESTED", async () => {
      const res = await api("POST", `/api/runs/${b}/hcail-decision`, { decision: "REQUEST_CLARIFICATION", ...human });
      expectStatus(res, 200, "clarification");
      assert(res.json.gate_status === "CLARIFICATION_REQUESTED", `gate_status ${res.json.gate_status}`);
    });
    await check("8 Package B authorize after clarification -> 409", async () => {
      expectError(await api("POST", `/api/runs/${b}/authorize`, auth), 409, null, "authorize after clarification");
    });
  }
}

function abort(reason) {
  console.log(`\nABORTED: ${reason}`);
  return summary();
}

function summary() {
  console.log(`\nSummary: ${passed} passed, ${failed} failed`);
  return failed === 0 ? 0 : 1;
}

main()
  .then((code) => {
    process.exitCode = code;
  })
  .catch((err) => {
    console.log(`FAIL  unexpected error: ${err instanceof Error ? err.message : String(err)}`);
    process.exitCode = 1;
  });
