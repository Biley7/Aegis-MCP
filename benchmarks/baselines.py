"""Naive baselines for the ARCHER benchmark (task 8.1).

Two baselines, both deliberately weak and both clearly labelled:

* :func:`deterministic_naive` is a documented rule-based reader, **not** a language
  model. Its output is tagged ``deterministic_test`` and must never be presented as
  model output (Requirement 5.6).
* :func:`live_naive` sends one unguided prompt over raw concatenated PDF text to a
  loopback Ollama under the air-gap guard.

Neither baseline performs IFC diffing, RFI precedence, unit conversion, Z3 proofs,
CWICR accounting, Monte Carlo simulation, Validator Service checks, or specialist,
solver or pipeline calls. The only project import used for reading documents is
Spec 1 ``parse_pdf``. Package, vendor and document identifiers are never
hard-coded; table columns are recovered from header-cell bbox x-ranges as described
in ``data/DATASET_CONTRACT.md`` sections A to C.
"""

from __future__ import annotations

import json
import re
import time
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from aegis_procure.config import (
    AegisSettings,
    AirGapViolationError,
    enforce_airgap_guard,
    is_allowed_destination,
)
from aegis_procure.contracts import ProvenanceCitation
from aegis_procure.ingestion.docling_parser import parse_pdf
from benchmarks.dimensions import Predictions

DETERMINISTIC_EXECUTION_BACKEND = "deterministic_test"
LIVE_EXECUTION_BACKEND = "live"

BASELINE_DESCRIPTION = """\
Deterministic naive baseline (rule-based, NOT a language model; tagged deterministic_test).
Reads package PDFs with Spec 1 parse_pdf only (strict air-gap, no model, no network).
Rules:
1. bid: every itemized quote row whose Unit Price cell shows a printed '$' amount is
   predicted PRICED. The literal '$0.00 (Included)' is therefore also read as PRICED
   (the documented planted mistake). Blank, Excluded and TBD cells produce no prediction
   (silent omission). No quantity (qty::) prediction is made.
2. landed: landed::{vendor} is the printed 'Quote Total: $X' amount with no plugs and no
   revision adjustment, and is marked complete with no unresolved lines.
3. compliance: each vendor declaration is compared with the matching base-spec clause
   (document authority BASE_SPEC) of the same Parameter only. RFI and addendum clauses are
   ignored, so no override applies. IFC revisions are never read or diffed, so no BIM
   element checks. No unit conversion: a claim in a unit different from the clause unit is
   compared as the raw number and unit_normalized is False.
4. schedule, prequal, governance: no predictions (no mechanism), counted as silent omissions.
5. No CWICR, no Monte Carlo, no Validator, no specialist, solver, service or model call.
"""

LIVE_NAIVE_PROMPT = """\
Below is the raw text of every document in a procurement package (specifications, RFIs,
addenda and vendor quotes), concatenated in file order.

Read it and report your findings as ONE JSON object, with no other text, using exactly
these keys:

{
  "compliance": [{"requirement_id": "<vendor_id>::<clause_id>",
                  "verdict": "PASS|FAIL|ALERT|MANUAL_CHECK|NA",
                  "claimed_value": <value or null>, "required_value": <value or null>,
                  "unit_normalized": true|false, "doc_ids": ["<document id>", ...]}],
  "bid_lines": [{"vendor_id": "<id>", "line_id": "<item code>",
                 "price_status": "PRICED|INCLUDED_ZERO|BLANK_MISSING|FOOTNOTE_EXCLUDED|
                                 AMBIGUOUS_TBD"}],
  "landed_cost": [{"vendor_id": "<id>", "landed_cost_usd": <number>}],
  "governance": {"decision": "<your overall recommendation>",
                 "recommended_vendor_id": "<id or null>"}
}

DOCUMENTS:
"""

_WS = re.compile(r"\s+")
_DOC_AUTHORITY = re.compile(r"Authority:\s*([A-Z_]+)")
_DOC_VENDOR = re.compile(r"Vendor ID:\s*(\S+)")
_QUOTE_TOTAL = re.compile(r"Quote Total:\s*\$\s*([\d,]+(?:\.\d+)?)")
_PRINTED_AMOUNT = re.compile(r"^\$\s*[\d,]+(?:\.\d+)?")

_REQUIREMENT_HEADER = ("Clause ID", "Parameter", "Operator", "Required Value", "Unit")
_DECLARATION_HEADER = ("Parameter", "Declared Value", "Unit")
_QUOTE_HEADER = ("Item Code", "Unit Price")

OLLAMA_TIMEOUT_S = 600.0


def _clean(text: str) -> str:
    return _WS.sub(" ", text).strip()


def _package_pdfs(package_dir: Path | str) -> list[Path]:
    return sorted(Path(package_dir).rglob("*.pdf"), key=lambda p: (str(p.parent), p.name))


# ---------------------------------------------------------------------------
# Generic table recovery from pdf_table citations (header bbox x-ranges)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Table:
    doc_id: str
    page_no: int
    names: tuple[str, ...]
    rows: tuple[Mapping[str, str], ...]


def _tables(citations: Sequence[ProvenanceCitation], header: Sequence[str]) -> list[_Table]:
    """Tables whose header row contains every name in ``header``; cells keyed by header name."""
    pages: dict[tuple[str, int], dict[int, list[ProvenanceCitation]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for c in citations:
        if c.source_type == "pdf_table" and c.page_no is not None and c.row_idx is not None:
            pages[(c.doc_id, c.page_no)][c.row_idx].append(c)
    wanted = set(header)
    out: list[_Table] = []
    for (doc_id, page_no), rows in sorted(pages.items()):
        header_idx = next(
            (i for i in sorted(rows) if wanted <= {_clean(c.quote) for c in rows[i]}), None
        )
        if header_idx is None:
            continue
        columns = {
            _clean(c.quote): (c.bbox[0], c.bbox[2]) for c in rows[header_idx] if c.bbox is not None
        }
        parsed: list[Mapping[str, str]] = []
        for i in sorted(rows):
            if i <= header_idx:
                continue
            row: dict[str, str] = {}
            for c in rows[i]:
                if c.bbox is None:
                    continue
                centre = (c.bbox[0] + c.bbox[2]) / 2.0
                for name, (x0, x1) in columns.items():
                    if x0 <= centre <= x1:
                        row[name] = _clean(c.quote)
                        break
            parsed.append(row)
        out.append(_Table(doc_id, page_no, tuple(columns), tuple(parsed)))
    return out


def _parse_amount(text: str) -> float | None:
    try:
        return float(text.replace("$", "").replace(",", "").strip())
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Deterministic naive baseline
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Clause:
    clause_id: str
    parameter: str
    operator: str
    required: Any
    unit: str | None
    doc_id: str


def _parse_required(operator: str, text: str) -> Any:
    t = text.strip()
    if operator == "flag":
        return t.lower() == "true"
    if operator == "enum_in":
        return [p.strip() for p in t.split(";") if p.strip()]
    if operator == "range":
        parts = t.split("..")
        lo, hi = (_parse_amount(p) for p in parts) if len(parts) == 2 else (None, None)
        return [lo, hi] if lo is not None and hi is not None else None
    return _parse_amount(t)


def _parse_declared(text: str) -> Any:
    t = text.strip()
    if t.lower() in ("true", "false"):
        return t.lower() == "true"
    number = _parse_amount(t)
    return number if number is not None else t


def _naive_verdict(operator: str, required: Any, claimed: Any) -> str:
    """Raw comparison, no unit conversion. Undecidable comparisons are MANUAL_CHECK."""
    try:
        if operator == "flag":
            if isinstance(claimed, bool) and isinstance(required, bool):
                return "PASS" if claimed == required else "FAIL"
        elif operator == "enum_in":
            if isinstance(claimed, str) and isinstance(required, list):
                return "PASS" if claimed in required else "FAIL"
        elif isinstance(claimed, float) and not isinstance(claimed, bool):
            if operator == "range" and isinstance(required, list):
                return "PASS" if required[0] <= claimed <= required[1] else "FAIL"
            if isinstance(required, float):
                ok = {
                    ">=": claimed >= required,
                    "<=": claimed <= required,
                    "==": claimed == required,
                }.get(operator)
                if ok is not None:
                    return "PASS" if ok else "FAIL"
    except TypeError:
        pass
    return "MANUAL_CHECK"


def _read_package(
    package_dir: Path | str,
) -> tuple[dict[str, list[ProvenanceCitation]], dict[str, str]]:
    """Parse every package PDF (strict air-gap). Returns doc_id -> citations, doc_id -> text."""
    citations: dict[str, list[ProvenanceCitation]] = {}
    texts: dict[str, str] = {}
    for pdf in _package_pdfs(package_dir):
        cits = parse_pdf(pdf, airgap_strict=True)
        citations[pdf.stem] = cits
        texts[pdf.stem] = "\n".join(c.quote for c in cits if c.source_type == "pdf_text")
    return citations, texts


def deterministic_naive(package_dir: Path | str) -> Predictions:
    """Rule-based naive baseline. See :data:`BASELINE_DESCRIPTION`."""
    citations, texts = _read_package(package_dir)

    base_clauses: list[_Clause] = []
    vendor_docs: dict[str, str] = {}  # doc_id -> vendor_id
    for doc_id, text in sorted(texts.items()):
        vendor = _DOC_VENDOR.search(text)
        authority = _DOC_AUTHORITY.search(text)
        if vendor:
            vendor_docs[doc_id] = vendor.group(1)
        elif authority and authority.group(1) == "BASE_SPEC":
            for table in _tables(citations[doc_id], _REQUIREMENT_HEADER):
                for row in table.rows:
                    operator = row.get("Operator", "")
                    cid, param = row.get("Clause ID"), row.get("Parameter")
                    if not cid or not param or not operator:
                        continue
                    unit = row.get("Unit", "-")
                    base_clauses.append(
                        _Clause(
                            cid,
                            param,
                            operator,
                            _parse_required(operator, row.get("Required Value", "")),
                            None if unit in ("-", "") else unit,
                            doc_id,
                        )
                    )

    compliance: dict[str, Any] = {}
    bid: dict[str, Any] = {}
    for doc_id, vendor_id in vendor_docs.items():
        declared: dict[str, tuple[Any, str | None]] = {}
        for table in _tables(citations[doc_id], _DECLARATION_HEADER):
            for row in table.rows:
                param, value = row.get("Parameter"), row.get("Declared Value")
                if param and value:
                    unit = row.get("Unit", "-")
                    declared[param] = (_parse_declared(value), None if unit in ("-", "") else unit)
        for clause in base_clauses:
            if clause.parameter not in declared:
                continue  # no declaration: silent omission
            claimed, claim_unit = declared[clause.parameter]
            compliance[f"{vendor_id}::{clause.clause_id}"] = {
                "verdict": _naive_verdict(clause.operator, clause.required, claimed),
                "claimed_value": claimed,
                "required_value": clause.required,
                "unit_normalized": claim_unit is not None and claim_unit == clause.unit,
                "doc_ids": frozenset({doc_id, clause.doc_id}),
            }

        for table in _tables(citations[doc_id], _QUOTE_HEADER):
            for row in table.rows:
                line_id = row.get("Item Code")
                if line_id and _PRINTED_AMOUNT.match(row.get("Unit Price", "")):
                    bid[f"line::{vendor_id}::{line_id}"] = "PRICED"
        total = _QUOTE_TOTAL.search(texts[doc_id])
        if total:
            amount = float(total.group(1).replace(",", ""))
            bid[f"landed::{vendor_id}"] = {
                "base_quoted_total_usd": amount,
                "plug_cost_total_usd": 0.0,
                "revision_adjustment_total_usd": 0.0,
                "true_landed_cost_usd": amount,
                "landed_cost_complete": True,
                "unresolved_line_ids": frozenset(),
            }

    return Predictions(maps={"compliance": compliance, "bid": bid})


# ---------------------------------------------------------------------------
# Live naive baseline
# ---------------------------------------------------------------------------

_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)
_STATUSES = {
    "PRICED",
    "INCLUDED_ZERO",
    "BLANK_MISSING",
    "FOOTNOTE_EXCLUDED",
    "AMBIGUOUS_TBD",
}
_VERDICTS = {"PASS", "FAIL", "ALERT", "MANUAL_CHECK", "NA"}


def _loads_lenient(text: str) -> dict[str, Any] | None:
    candidates = [m.group(1) for m in _FENCE.finditer(text)] + [text]
    for cand in candidates:
        start, end = cand.find("{"), cand.rfind("}")
        if start < 0 or end <= start:
            continue
        try:
            data = json.loads(cand[start : end + 1])
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return None


def _num(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        return _parse_amount(value)
    return None


def _items(value: Any) -> list[Mapping[str, Any]]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _str(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def parse_live_findings(text: str) -> Predictions:
    """Leniently turn the model's JSON reply into prediction maps (never fabricates)."""
    data = _loads_lenient(text)
    if data is None:
        return Predictions()

    compliance: dict[str, Any] = {}
    for item in _items(data.get("compliance")):
        key, verdict = _str(item.get("requirement_id")), _str(item.get("verdict"))
        if key is None or verdict is None or verdict.upper() not in _VERDICTS:
            continue

        def scalar(v: Any) -> Any:
            return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else v

        required = item.get("required_value")
        docs = item.get("doc_ids")
        compliance[key] = {
            "verdict": verdict.upper(),
            "claimed_value": scalar(item.get("claimed_value")),
            "required_value": [scalar(r) for r in required]
            if isinstance(required, list)
            else scalar(required),
            "unit_normalized": item.get("unit_normalized") is True,
            "doc_ids": frozenset(d for d in docs if isinstance(d, str))
            if isinstance(docs, list)
            else frozenset(),
        }

    bid: dict[str, Any] = {}
    for item in _items(data.get("bid_lines")):
        vendor, line = _str(item.get("vendor_id")), _str(item.get("line_id"))
        status = _str(item.get("price_status"))
        if vendor and line and status and status.upper() in _STATUSES:
            bid[f"line::{vendor}::{line}"] = status.upper()
    for item in _items(data.get("landed_cost")):
        vendor, amount = _str(item.get("vendor_id")), _num(item.get("landed_cost_usd"))
        if vendor and amount is not None:
            bid[f"landed::{vendor}"] = {
                "base_quoted_total_usd": amount,
                "plug_cost_total_usd": 0.0,
                "revision_adjustment_total_usd": 0.0,
                "true_landed_cost_usd": amount,
                "landed_cost_complete": True,
                "unresolved_line_ids": frozenset(),
            }

    governance: dict[str, Any] = {}
    gov = data.get("governance")
    if isinstance(gov, dict):
        if (decision := _str(gov.get("decision"))) is not None:
            governance["package::decision"] = decision
        if "recommended_vendor_id" in gov and (
            gov["recommended_vendor_id"] is None or _str(gov["recommended_vendor_id"])
        ):
            governance["package::recommended_vendor"] = gov["recommended_vendor_id"]

    return Predictions(maps={"compliance": compliance, "bid": bid, "governance": governance})


def _loopback_base_url(settings: AegisSettings) -> str:
    raw = settings.ollama_host.strip()
    try:
        url = httpx.URL(raw)
    except Exception:
        raise AirGapViolationError(raw, "ollama_host is not a valid URL") from None
    if url.scheme not in ("http", "https") or not url.host:
        raise AirGapViolationError(raw, "ollama_host must be an http(s) URL with a host")
    if not is_allowed_destination(url.host):
        raise AirGapViolationError(url.host, "ollama_host must be a localhost endpoint")
    return raw.rstrip("/")


def live_naive(
    package_dir: Path | str,
    settings: AegisSettings,
    *,
    transport: httpx.BaseTransport | None = None,
) -> tuple[Predictions, dict[str, Any]]:
    """One unguided prompt over raw concatenated PDF text to a loopback Ollama.

    A failure (unreachable backend, HTTP error, unparseable reply) returns empty
    predictions and a ``meta`` that records the failure. It never fabricates a result
    and never falls back to the deterministic baseline. A non-loopback ``ollama_host``
    raises :class:`AirGapViolationError`.
    """
    model = settings.ollama_reason_model
    meta: dict[str, Any] = {
        "execution_backend": LIVE_EXECUTION_BACKEND,
        "model": model,
        "succeeded": False,
        "failure": None,
        "latency_ms": None,
        "input_tokens": None,
        "output_tokens": None,
    }
    base = _loopback_base_url(settings)

    _, texts = _read_package(package_dir)
    raw_text = "\n\n".join(f"=== {doc_id} ===\n{text}" for doc_id, text in sorted(texts.items()))
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": LIVE_NAIVE_PROMPT + raw_text}],
        "stream": False,
        "format": "json",
        "options": {"temperature": 0},
        "keep_alive": settings.ollama_keep_alive,
    }

    start = time.perf_counter()
    try:
        with (
            enforce_airgap_guard(settings),
            httpx.Client(transport=transport, timeout=OLLAMA_TIMEOUT_S) as client,
        ):
            response = client.post(f"{base}/api/chat", json=payload)
    except httpx.HTTPError as exc:
        meta["latency_ms"] = (time.perf_counter() - start) * 1000.0
        meta["failure"] = f"transport error: {type(exc).__name__}: {exc}"
        return Predictions(), meta
    meta["latency_ms"] = (time.perf_counter() - start) * 1000.0

    if not response.is_success:
        meta["failure"] = f"HTTP {response.status_code}"
        return Predictions(), meta
    try:
        body = response.json()
    except ValueError:
        meta["failure"] = "non-JSON response body"
        return Predictions(), meta
    if not isinstance(body, dict):
        meta["failure"] = "non-object response body"
        return Predictions(), meta

    for field, source in (("input_tokens", "prompt_eval_count"), ("output_tokens", "eval_count")):
        v = body.get(source)
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            meta[field] = v
    message = body.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or not content.strip():
        meta["failure"] = "response missing message.content"
        return Predictions(), meta

    preds = parse_live_findings(content)
    if not any(preds.maps.get(d) for d in preds.maps):
        meta["failure"] = "no parseable findings in model reply"
        return Predictions(), meta
    meta["succeeded"] = True
    return preds, meta
