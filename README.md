<p align="center">
  <img src="docs/assets/banner.png" alt="AEGIS-PROCURE MCP" width="100%">
</p>

<p align="center">
  <em>Air-gapped neuro-symbolic construction procurement &amp; BIM verification MCP suite built for Kaya AI's <strong>Amber</strong> orchestrator.</em>
</p>

<p align="center">
  <img alt="Kaya AI Track 03" src="https://img.shields.io/badge/Kaya%20AI-Track%2003-0b3d91?style=flat-square">
  <img alt="Tests: 932 Passing" src="https://img.shields.io/badge/Tests-932%20Passing-2e7d32?style=flat-square">
  <img alt="Air-Gap: Strict ($0.00/run)" src="https://img.shields.io/badge/Air--Gap-Strict%20(%240.00%2Frun)-111827?style=flat-square">
  <img alt="Hallucinations: 0.0000" src="https://img.shields.io/badge/Hallucinations-0.0000-2e7d32?style=flat-square">
  <img alt="MCP: stdio + /mcp" src="https://img.shields.io/badge/MCP-stdio%20%2B%20%2Fmcp-5b21b6?style=flat-square">
  <img alt="Python 3.11+" src="https://img.shields.io/badge/Python-3.11%2B-3776ab?style=flat-square">
  <img alt="React + TypeScript" src="https://img.shields.io/badge/React%20%2B%20TypeScript-Control%20Tower-0369a1?style=flat-square">
</p>

<p align="center">
  <a href="#demo-video">Demo Video</a> &middot;
  <a href="#research-backed-engineering-foundations">Research Foundations</a> &middot;
  <a href="#architecture">Architecture</a> &middot;
  <a href="#visual-tour">Visual Tour</a> &middot;
  <a href="#mcp-tools">MCP Tools</a> &middot;
  <a href="#benchmarks">Benchmarks</a> &middot;
  <a href="#quickstart">Quickstart</a> &middot;
  <a href="#provenance">Provenance</a>
</p>

---

## Demo Video

<p align="center">
  <a href="https://youtu.be/rTyGcJ3K-EU">
    <img src="https://img.youtube.com/vi/rTyGcJ3K-EU/maxresdefault.jpg" alt="AEGIS-PROCURE MCP technical demo" width="80%">
  </a>
  <br>
  <a href="https://youtu.be/rTyGcJ3K-EU"><strong>Watch Full Technical Demo on YouTube</strong></a>
</p>

The demo shows:

- **Project Hyperion** (CSI Division 26 switchgear): BIM Rev A to Rev B delta, bid leveling and schedule-risk exposure on the seen package.
- **Project Titan** (CSI Division 23 chillers): an unseen, out-of-distribution package run with no package-specific rules.
- **REST-only H-CAIL authorization**: a human approves and authorizes over the Control Tower REST API, and the decision is sealed into a SHA-256 hash-chained audit trail that can be re-verified.

---

## The Problem: Why Naive LLM Procurement Agents Fail

> *"An agent that says 'not sure — check with a human' saves millions over one that confidently guesses wrong."*

| Concern | Naive Single-Prompt LLM | AEGIS-PROCURE MCP |
|---|---|---|
| Spec / BIM verification | Reads the spec as prose and judges compliance in free text. | Z3/Python compliance proofs and IfcOpenShell property-set diffs; every changed element keeps its IFC GUID. |
| Missing / footnote pricing | Skips `TBD`, blank scope and Page 4 exclusions, or invents a number. | Plug costs from the local CWICR table, true landed cost from a bid-accounting solver, and a bounded two-round clarification for lines that stay ambiguous. |
| Uncertainty handling | Always answers. | Five-state verdicts `PASS \| FAIL \| ALERT \| MANUAL_CHECK \| NA`. Missing or ambiguous evidence is never guessed. |
| Citation integrity | Citations are unchecked text. | Every finding cites `doc_id`, `page_no`, `row_idx`, `bbox`, `ifc_guid`, `cwicr_id` or `oem_sku`; the Validator Service checks them against disk and downgrades failures to `ALERT`. |
| Data privacy / cost | Sends bid and design data to a hosted API. | Strict air-gap guard blocks non-loopback network access (`AirGapViolationError`). Local execution cost is modeled at $0.00 per run. |
| Award governance | May state an award. | MCP tools recommend only. Review and final authorization exist only on the REST API and need a human. |

---

## Research-Backed Engineering Foundations

AEGIS-PROCURE is built on neuro-symbolic verification, multi-agent negotiation and formal evaluation methodology. Each pillar maps to code and to a specific procurement failure it prevents.

| Pillar | Implementation | Failure prevented |
|---|---|---|
| **Neuro-Symbolic Verification (Epistemic Firewall)**, from Reliability-LLM | An AST-enforced boundary isolates LLM extraction from Z3 SMT proofs, IfcOpenShell BIM diffs and a fixed-seed 5,000-trial Monte Carlo over the CPM subgraph (`src/aegis_procure/solvers/`). | An LLM doing arithmetic, unit conversion or a compliance proof. |
| **LLM-MR-CNP (Multi-Round Contract Net Protocol)** | Bounded two-round vendor clarification (`cfp`, `propose`, `refine`) over missing or ambiguous bid lines (`TBD`, blank scope, Page 4 exclusions). | An unresolved line priced by guesswork, or a clarification loop that never ends. |
| **ARCHER Union Accuracy and Pareto framing** | Full-package Union Accuracy (A<sub>U</sub>) over seen (Div 26) and unseen out-of-distribution (Div 23) packages, with a Pareto view of cost and latency (`benchmarks/`). | Silent omissions that per-item accuracy hides. |
| **H-CAIL (Human-Centered AI in the Loop)** | Hard authority split: MCP tools recommend only. Human review and final authorization happen over REST into a SHA-256 hash-chained SQLite audit trail. | A model authorizing an award, or an unreviewed `ALERT` or `MANUAL_CHECK`. |
| **Grounded cost and citation verification (CWICR + Validator)** | Local planning rates plus deterministic disk-receipt verification. Citations that do not resolve are downgraded to `ALERT`. | Fabricated vendors, SKUs, IFC GUIDs, rates or source documents. |

AORCHESTRA (curated `(Instruction, Curated_Context, Minimal_Tools, Model_Tier)` tuples per specialist) and MAS-DecStream (worker, service and support agent separation) also inform the design.

> **Attribution note.** The repository records these works by name only; it contains no bibliographic entries, so none are reproduced here. They are architectural inspiration. The project claims no affiliation with their authors and no experimental validation of those works. The only external data reference in the repository is the DDC-CWICR dataset structure ([upstream](https://github.com/datadrivenconstruction/OpenConstructionEstimate-DDC-CWICR)), see [Provenance](#provenance).

---

## Architecture

<p align="center">
  <img src="docs/assets/01-epistemic-firewall.png" alt="Epistemic firewall architecture" width="100%">
  <br>
  <sub><strong>Epistemic firewall.</strong> LLMs extract, draft and summarize. Solvers calculate and prove. The Validator checks citations, and the H-CAIL gate hands the decision to a human.</sub>
</p>

The pipeline runs six stages in a fixed order. An LLM cannot reorder or skip a stage.

| # | Stage | Role |
|---|---|---|
| 1 | BIM & Compliance | Clause precedence, Z3 compliance proofs, IFC Rev A to Rev B property-set and quantity diff. |
| 2 | Bid Leveling & CNP | CWICR plug costs, landed cost, bounded two-round clarification. |
| 3 | Schedule Risk & OEM | Monte Carlo P50/P80/P95 slip, LD exposure, grounded OEM equivalents. |
| 4 | Vendor Prequalification | Deterministic scoring from the local registry; the final verdict uses the five-state contract. |
| 5 | Citation Validator | Checks every citation against disk and downgrades invalid findings to `ALERT`. |
| 6 | H-CAIL Gate | Emits `RECOMMEND_AWARD`, `HOLD_FOR_CLARIFICATION` or `ESCALATE_MANUAL_CHECK`, always pending human review. |

<details>
<summary>Mermaid architecture flowchart (text-native)</summary>

```mermaid
flowchart TB
    Amber["Kaya AI Amber (orchestrator, MCP client)"]
    UI["Control Tower UI (React + Vite)"]
    API["FastAPI bridge (REST + SSE, /api)"]
    MCP["FastMCP server (stdio / streamable-http)"]

    subgraph PIPE["Deterministic pipeline (fixed order)"]
        direction LR
        S1["1 Compliance"] --> S2["2 Bid Leveling + CNP"] --> S3["3 Schedule Risk + Equivalents"] --> S4["4 Vendor Pre-Qualification"] --> S5["5 Validator Service"] --> S6["6 H-CAIL Gate"]
    end

    subgraph SPEC["Specialists (workers)"]
        direction LR
        A1["compliance_agent"]
        A2["bid_leveling_agent"]
        A3["risk_equivalents_agent"]
        A4["prequal_agent"]
    end

    ING["Ingestion: Docling / pdfplumber, IFC bridge"]
    SOL["Solvers: Z3 + Python (no LLM imports)"]
    VAL["Validator Service"]
    HG["H-CAIL Gate (human authorization)"]
    TEL["Telemetry support"]
    OLL["Local Ollama: gemma4:e4b, qwen3.5"]
    CLOUD["Optional cloud inference (non-strict only)"]
    STORE[("Run store + hash-chained audit trail (SQLite)")]

    Amber -->|MCP tools| MCP
    UI -->|HTTP / SSE| API
    API --> PIPE
    MCP --> PIPE
    PIPE --> SPEC
    SPEC --> ING
    SPEC --> SOL
    SPEC -->|extraction, drafting, rationale only| OLL
    SPEC -.->|optional| CLOUD
    S5 --- VAL
    S6 --- HG
    PIPE --> TEL
    API --> STORE
    HG --> STORE
```

</details>

---

## Visual Tour

<table>
  <tr>
    <td width="50%" valign="top">
      <img src="docs/assets/02-control-tower-overview.png" alt="Control Tower overview">
      <br><sub><strong>Control Tower.</strong> Strict air-gapped mode ($0.00/run) and six-stage SSE pipeline telemetry.</sub>
    </td>
    <td width="50%" valign="top">
      <img src="docs/assets/03-package-a-bim-bids.png" alt="Package A BIM and bids">
      <br><sub><strong>Project Hyperion (Div 26 switchgear).</strong> BIM Rev A to Rev B delta, and the VoltCore $1.14M to $1.66M plug-cost trap against Apex at $1.38M.</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <img src="docs/assets/04-schedule-oem-risk.png" alt="Schedule and OEM risk">
      <br><sub><strong>5,000-trial Monte Carlo schedule risk.</strong> Meridian carries about $6.0M of LD exposure; OEM equivalents (Eaton, ABB) come from the grounded local catalog.</sub>
    </td>
    <td width="50%" valign="top">
      <img src="docs/assets/05-package-b-ood-alert.png" alt="Package B unseen OOD alert">
      <br><sub><strong>Unseen Project Titan (Div 23 chillers).</strong> No hardcoded rules. Missing Chiller CH-3 capacity raises <code>ALERT</code> and the run ends <code>ESCALATED — NO AWARD</code>.</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <img src="docs/assets/06-hcail-audit-trail.png" alt="H-CAIL audit trail">
      <br><sub><strong>H-CAIL human authority gate.</strong> Verified citations, then REST-only human Approve and Authorize sealed into a SHA-256 hash chain.</sub>
    </td>
    <td width="50%" valign="top">
      <img src="docs/assets/07-archer-pareto.png" alt="ARCHER Pareto view">
      <br><sub><strong>ARCHER Union Accuracy and Pareto cost profiles.</strong> 29.33% for the naive baseline against 100% for the deterministic harness, across seen and unseen packages.</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <img src="docs/assets/08-mcp-and-tests.png" alt="FastMCP integration and tests">
      <br><sub><strong>Live FastMCP integration and test rigor.</strong> Five Amber tools registered in Kiro, and 932 tests passed under <code>AEGIS_AIRGAP_STRICT=1</code>.</sub>
    </td>
    <td width="50%" valign="top">
      <img src="docs/assets/09-firewall-code-proof.png%20.png" alt="Epistemic firewall code proof">
      <br><sub><strong>Code-level epistemic firewall.</strong> Frozen five-state <code>Verdict</code> contracts and an automated AST guard that forbids LLM imports inside solvers.</sub>
    </td>
  </tr>
</table>

---

## MCP Tools

Five FastMCP tools (`src/aegis_procure/server.py`) are served over `stdio` and Streamable HTTP. All five are read-only and idempotent (`readOnlyHint`, `idempotentHint`) and take one argument, `package`: a package directory name under the data directory.

| Tool | Input | Output | Scope |
|---|---|---|---|
| `audit_bim_and_submittal_compliance` | `package: str` | `ComplianceToolResult` (`package_id`, `report`) | Clause precedence, Z3 verdicts per clause, IFC revision changes with GUIDs. Ungated specialist output. |
| `level_bids_and_clarify` | `package: str` | `BidLevelingToolResult` (`package_id`, `report`) | CWICR-grounded plug costs, true landed cost, at most two CNP clarification rounds. Unresolved prices stay unresolved. Ungated. |
| `forecast_disruption_and_equivalents` | `package: str` | `ScheduleRiskToolResult` (`package_id`, `report`) | Fixed-seed 5,000-trial Monte Carlo P50/P80/P95, LD exposure = max(0, P80 slip days) x LD per day, grounded OEM equivalents. Ungated. |
| `vet_vendor_prequalification` | `package: str` | `PrequalificationToolResult` (`package_id`, `report`) | Deterministic registry scoring; missing or conflicting evidence yields `ALERT` or `MANUAL_CHECK`. Ungated. |
| `run_procurement_pipeline` | `package: str` | `PipelineToolResult` (`result`, `summary`) | Full fixed six-stage pipeline with Validator and H-CAIL gate. Returns a recommendation, never an award. |

> **Governance.** None of the five MCP tools can authorize an award. Human review (`POST /api/runs/{run_id}/hcail-decision`) and final authorization (`POST /api/runs/{run_id}/authorize`) exist only on the Control Tower REST API. Final authorization is allowed only after a human approval of a `RECOMMEND_AWARD` run.

<details>
<summary>Client configuration for Amber, Kiro and Claude Desktop (stdio)</summary>

```json
{
  "mcpServers": {
    "aegis-procure": {
      "command": "uv",
      "args": ["run", "--directory", "/absolute/path/to/Aegis-MCP", "aegis-mcp"],
      "env": {
        "AEGIS_MODE": "airgapped",
        "AEGIS_AIRGAP_STRICT": "1",
        "AEGIS_LLM_BACKEND": "deterministic_test"
      }
    }
  }
}
```

Streamable HTTP is available at `http://127.0.0.1:8000/mcp` when the API is running (use exactly `/mcp`), or from the standalone server with `uv run aegis-mcp --transport streamable-http` (default `127.0.0.1:8765`).

</details>

---

## Case Studies: Seen vs. Unseen Generalization

| | Project Hyperion | Project Titan |
|---|---|---|
| Package | `package_a_switchgear` | `package_b_chiller_ood` |
| CSI division | 26 (switchgear) | 23 (chillers), out of distribution |
| Vendor quotes | 4 | 3 |
| Verified citations | 150 of 150 | 111 of 111 |
| Hallucinations | 0 | 0 |
| Gate outcome (deterministic harness) | `RECOMMEND_AWARD`, pending human review | `ESCALATE_MANUAL_CHECK`, pending human review |
| Injected fake references | 5 of 5 flagged invalid and downgraded to `ALERT` | 5 of 5 flagged invalid and downgraded to `ALERT` |
| Zero-hardcoding guard | Static tests fail if specialist, server or benchmark source contains package, vendor or document literals. | Same guards apply; Titan needed no package-specific code. |

Fake-reference injection (a fabricated OEM SKU, IFC GUID, CWICR id, document id and page number) is covered by `tests/test_validator_service.py` on both packages. Static guards: `tests/test_compliance_agent.py`, `test_bid_leveling_agent.py`, `test_prequal_agent.py`, `test_risk_equivalents_agent.py`, `test_mcp_contracts.py`, `test_benchmark.py` and `test_spec3_boundaries.py`.

---

## Benchmarks

Source: `benchmarks/results.json` (schema 1, generated `2026-12-06T11:10:52Z`, digest `86be69a1...e7b61`). Full report: [`benchmarks/BENCHMARK_REPORT.md`](benchmarks/BENCHMARK_REPORT.md).

| Profile | Package A (Div 26) | Unseen Package B (Div 23) | Aggregate | Hallucination rate | Modeled cost / run |
|---|---|---|---|---|---|
| `naive_single_prompt` | 29.27% | 29.41% | 29.33% | 0.0000 (not applicable, no citations) | $0.0000 |
| `aegis_airgapped_local` | 100.00% | 100.00% | 100.00% | 0.0000 (0 / 261) | $0.0000 |
| `aegis_cloud_frontier` | 100.00% | 100.00% | 100.00% | 0.0000 (0 / 261) | $0.0637 |
| `aegis_hybrid_pareto` | 100.00% | 100.00% | 100.00% | 0.0000 (0 / 261) | $0.0200 |

Values are ARCHER Union Accuracy (A<sub>U</sub>). Aggregate is the micro average across packages.

> **Disclosure: deterministic harness verification.** These results come from the `deterministic_test` backend on synthetic fixtures. Cost and latency are modeled from `benchmarks/modeled_assumptions.json`, not measured or billed. The run verifies pipeline determinism and harness scoring, not live LLM quality. The three `aegis_*` profiles are equal on accuracy by construction. The naive baseline has no citations, so its 0.0000 hallucination rate is a placeholder.

Engineering rigor:

- 932 pytest tests pass under `AEGIS_MODE=airgapped AEGIS_AIRGAP_STRICT=1` (225 Spec 1, 433 Spec 2, 274 Spec 3), with no failures or skips in the Spec 4 gate run.
- 65 files are Ruff-formatted (`ruff format --check`).
- 30 of 30 live API and Vite-proxy smoke checks pass (`ui/scripts/smoke-api.mjs`; 28 of 28 direct to the API).
- Not verified: live Ollama inference, any cloud inference, Docker builds, and incremental SSE delivery through the Vite proxy.

---

## Quickstart

Prerequisites: `uv`, Node.js and npm. Install dependencies first (`uv sync`, `cd ui && npm install`); strict mode never downloads at run time.

**macOS / Linux: air-gapped backend and `/mcp`**

```bash
./run_airgapped.sh --backend deterministic_test --skip-benchmark
```

**Windows PowerShell: backend**

```powershell
$env:AEGIS_MODE = "airgapped"
$env:AEGIS_AIRGAP_STRICT = "1"
$env:AEGIS_LLM_BACKEND = "deterministic_test"
$env:HF_HUB_OFFLINE = "1"
uv run aegis-api --host 127.0.0.1 --port 8000
```

**Control Tower frontend** (start the backend on port 8000 first; open `http://localhost:5173`, not `127.0.0.1`)

```bash
cd ui && npm install && npm run dev
```

**Amber stdio MCP client demo**

```bash
uv run python amber_client_demo.py                                  # Package A
uv run python amber_client_demo.py --package package_b_chiller_ood  # Package B
```

**Full air-gapped test suite and live Ollama verification**

```bash
AEGIS_MODE=airgapped AEGIS_AIRGAP_STRICT=1 uv run pytest tests/ -q
uv run python scripts/verify_live_ollama.py   # needs local Ollama with gemma4:e4b and qwen3.5
```

<details>
<summary>Running on custom unseen packages</summary>

`GET /api/packages` discovers packages at call time. Add a folder under `data/` in the same layout as the two shipped packages: specification and addendum PDFs, `quotes/` PDFs, IFC revision files, `schedule_cpm.json` and `y_gold.json`. The package then appears in the UI selector, in `POST /api/pipeline/run`, and as a valid `package` argument for the MCP tools, with no code change. There is no upload endpoint, and `data/vendor_prequal_registry.json` and `data/oem_equivalents.json` are shared files.

</details>

---

## Provenance

- **Synthetic procurement fixtures.** Specifications, RFIs, vendor quotes, IFC models and schedules are generated by `data/generate_datasets.py`. They are not real projects.
- **CWICR rates are derived.** Identifiers use the project namespace `AEGIS-CWICR-DIV{23|26}-NNN` (`is_source_native_id = 0`). They are not official DDC-CWICR codes, and rates are project-modeled planning values. The table layout follows the public DDC-CWICR dataset; no upstream data is copied. See [`data/CWICR_PROVENANCE.md`](data/CWICR_PROVENANCE.md).
- **Vendor registry is synthetic.** `data/vendor_prequal_registry.json` describes no real vendors or decisions.
- **OEM equivalents.** 7 of 8 catalog families carry unverified attributes. Unverified attributes are never treated as verified and resolve to `MANUAL_CHECK`.
- **Limits.** No authentication: reviewer and authorizer identities are self-reported and the API is for local use. Authorizer notes are stored outside the hash chain.

<details>
<summary>Repository structure</summary>

```text
src/aegis_procure/   contracts, config, ingestion, solvers, specialists, services, server, api, pipeline
data/                dataset generator, CWICR SQLite, OEM catalog, vendor registry, packages A and B
benchmarks/          ARCHER harness, results.json, BENCHMARK_REPORT.md
ui/                  Control Tower (React, Vite, Tailwind, Recharts)
scripts/             verify_live_ollama.py
tests/               backend test suite
docs/assets/         README images
```

</details>

---

<p align="center">
  <strong>Binayak Roy</strong> &amp; <strong>Dighal Saha</strong><br>
  Kaya AI Grand Challenge (Track 03: Vertical Agents, Student Division)
</p>
