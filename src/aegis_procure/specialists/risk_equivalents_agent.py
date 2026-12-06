"""Schedule Risk and OEM Equivalents Agent (MCP tool ``forecast_disruption_and_equivalents``).

Stage 1, schedule risk (this module, task 13.1; ``data/DATASET_CONTRACT.md``
sections C, E, F, J7):

1. Load ``schedule_cpm.json`` into Spec 1 ``BomScheduleNode`` and
   ``RiskDistribution`` records, taking every field exactly as written. A
   missing or invalid schedule is a critical input error
   (``ScheduleDataError``); the agent never runs on a partial graph.
2. Per vendor quote, transcribe the page-1 cover ``Lead Time:`` line through a
   curated ``ContextTuple`` (only that vendor's cover header lines) and
   ``call_structured``. An evidence check requires every transcribed text to be
   the matching part of a cover line, so an LLM cannot invent or reorder a
   number. Numbers are then parsed by code. A vendor without a usable lead
   time gets no forecast and is listed as unresolved (H-CAIL manual check);
   a lead time is never assumed.
3. Per resolved vendor, build the vendor-node ``RiskDistribution`` (kind and
   risk driver from the schedule file) and run Spec 1
   ``schedule_mc.simulate`` once. Delay propagation is the solver's own
   dependency-scoped max over ``depends_on`` edges (Req 11.3), so nodes not
   downstream of the vendor node keep their own forecast. The agent does no
   arithmetic: forecasts are only re-keyed to ``"{vendor_id}::{node_id}"``
   (contract E) with every numeric field untouched (Req 11.4).
4. Contractual LD is the forecast at ``ld_milestone_node_id``; the LD class is
   ``NO_LD_EXPOSURE`` when its ``ld_exposure_usd`` is 0, else ``LD_EXPOSURE``.

Report nodes: ``ScheduleRiskReport.nodes`` holds one copy of the CPM graph per
resolved vendor, with ``node_id`` and ``depends_on`` prefixed the same way as
the forecasts, so every forecast key resolves to a node in the same report and
the per-vendor graphs stay separate. Node values are otherwise copied as-is.

Stage 2, OEM equivalents (task 13.2; contract J8), deterministic only:

5. Only ``LD_EXPOSURE`` vendors are searched. Candidates are the catalog
   families (``RiskAgentInput.resolved_oem_catalog_path``) whose ``category``
   equals the schedule's ``vendor_lead_time_equipment_category`` (data, never
   the package name), in ``oem_sku`` order.
6. Governing requirements come from ``RiskAgentInput.governing_requirements``
   (the compliance agent's winning requirements, keyed by Requirement Schedule
   Parameter). When not given, the agent calls the compliance agent's public
   ``extract_compliance_evidence`` + ``resolve_governing`` (precedence is never
   reimplemented here).
7. A catalog criterion's ``requirement_parameter`` is mapped to a governing
   requirement only through ``OEM_REQUIREMENT_PARAMETER_BRIDGE`` (a copy of the
   J8 table). The criterion's own ``unit`` is never compared to a Requirement
   Schedule unit; the governing requirement's unit must equal the bridge unit.
8. Every comparison is Spec 1 ``compliance_z3.evaluate_clause`` on a
   ``SpecRequirement`` (catalog operator, governing value) / ``SubmittalClaim``
   (catalog attribute value) pair. ``==`` on strings and ``contains`` use
   ``enum_in`` on case-folded strings (catalog ``criterion_operators``:
   case-insensitive). No arithmetic is done in this module.
9. Match type: a verified criterion that fails excludes the family; otherwise
   an unverified attribute, a criterion that cannot be evaluated, or no
   technical criterion at all gives ``MANUAL_CHECK`` (confidence 0.0); else
   ``ACCEPTABLE_EQUIVALENT`` (0.8). ``EXACT_MATCH`` is never emitted.

Pure deterministic Python apart from the adapter calls. No HTTP client, no
stdout output, no branching on package, vendor or file names.
"""

from __future__ import annotations

import json
import logging
import re
from collections import Counter, deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from aegis_procure.config import AegisSettings, ModelRouter, enforce_airgap_guard
from aegis_procure.contracts import (
    BomScheduleNode,
    ClauseAuditResult,
    ContextTuple,
    LeadTimeForecast,
    OemEquivalentMatch,
    ProvenanceCitation,
    ScheduleRiskReport,
    SpecRequirement,
    SubmittalClaim,
    Verdict,
)
from aegis_procure.solvers.compliance_z3 import evaluate_clause
from aegis_procure.solvers.schedule_mc import RiskDistribution, simulate
from aegis_procure.specialists.compliance_agent import (
    ComplianceAgentInput,
    extract_compliance_evidence,
    resolve_governing,
    untrusted_parameter_reasons,
)
from aegis_procure.specialists.llm_adapter import (
    InferenceBackend,
    LlmCallResult,
    call_structured,
)
from aegis_procure.specialists.package_evidence import (
    PackageManifest,
    VendorQuoteDocument,
    discover_package,
)

logger = logging.getLogger(__name__)

RISK_TOOL_NAME = "forecast_disruption_and_equivalents"
OEM_CATALOG_FILENAME = "oem_equivalents.json"
SCHEDULE_SCHEMA_VERSION = 1  # contract F (generator SCHEDULE_SCHEMA_VERSION)
FORECAST_KEY_SEPARATOR = "::"  # contract E

# Contract C: cover line ``Lead Time: <low>-<high> weeks ARO (most likely <mode>)``.
LEAD_TIME_HEADER_KEY = "Lead Time"
_NUMBER = r"\d+(?:\.\d+)?"
_LEAD_TIME_LINE_RE = re.compile(
    rf"^{LEAD_TIME_HEADER_KEY}:\s*(?P<low>{_NUMBER})\s*-\s*(?P<high>{_NUMBER})"
    rf"\s+weeks ARO \(most likely (?P<mode>{_NUMBER})\)$"
)
_PLAIN_NUMBER_RE = re.compile(rf"^{_NUMBER}$")
# Same rule as package_evidence.parse_header_fields: leading ``Key: value`` lines.
_HEADER_LINE_RE = re.compile(r"^[A-Za-z][A-Za-z ]*?:\s*.*$")

# Top-level keys this agent reads (subset of the generator's SCHEDULE_TOP_LEVEL_FIELDS).
_REQUIRED_SCHEDULE_KEYS: tuple[str, ...] = (
    "schema_version",
    "package_id",
    "ld_per_day_usd",
    "ld_milestone_node_id",
    "vendor_lead_time_node_id",
    "vendor_lead_time_equipment_category",
    "vendor_lead_time_distribution_kind",
    "vendor_lead_time_risk_driver",
    "ofci_node_ids",
    "nodes",
    "distributions",
)
_DISTRIBUTION_KINDS = frozenset({"triangular", "pert"})

# --- Contract J8: OEM equivalents -----------------------------------------------------------
OEM_CATALOG_SCHEMA_VERSION = 1
OEM_CATALOG_DOC_ID = "oem_equivalents"  # contract J11 (file stem)
OEM_CATEGORY_REQUIREMENT_PARAMETER = "equipment_category"
# J8 parameter bridge (normative table, copied verbatim; never derived by a naming rule):
# catalog criterion ``requirement_parameter`` -> (Requirement Schedule Parameter, Unit).
# Unit ``None`` is the table's ``-`` (the compliance agent types a ``-`` Unit cell as None).
OEM_REQUIREMENT_PARAMETER_BRIDGE: Mapping[str, tuple[str, str | None]] = {
    "system_voltage_v": ("system_voltage", "V"),
    "sccr_ka": ("sccr", "kA"),
    "busbar_material": ("busbar_material", None),
    "cooling_capacity_tons": ("cooling_capacity", "Tons"),
}
# J8 table rows supplied by no Requirement Schedule parameter: never applicable.
OEM_UNSUPPLIED_REQUIREMENT_PARAMETERS: frozenset[str] = frozenset(
    {
        "breaker_frame_current_a",
        "interrupting_rating_ka",
        "main_bus_rating_a",
        "refrigerant",
        "max_full_load_kw_per_ton",
    }
)
OEM_MATCH_CONFIDENCE_ACCEPTABLE = 0.8
OEM_MATCH_CONFIDENCE_MANUAL_CHECK = 0.0
OEM_MANUAL_CHECK_PREFIX = "MANUAL_CHECK: "
_CRITERION_OPERATORS = frozenset({">=", "<=", "==", "contains"})  # catalog criterion_operators


class ScheduleDataError(ValueError):
    """``schedule_cpm.json`` is missing or violates contract section F.

    The schedule is a critical input: without a valid CPM graph no forecast
    or LD figure can be defended, so the agent raises instead of guessing.
    """


class LdClass(StrEnum):
    """Contract J7 LD class of a vendor's contractual milestone forecast."""

    NO_LD_EXPOSURE = "NO_LD_EXPOSURE"
    LD_EXPOSURE = "LD_EXPOSURE"


class OemCatalogError(ValueError):
    """``oem_equivalents.json`` is missing or malformed while an ``LD_EXPOSURE``
    vendor needs an equivalents search. The catalog is the only evidence for a
    candidate, so the agent raises instead of emitting an empty or guessed list."""


class OemMatchType(StrEnum):
    """Contract J8 match types this agent emits (``EXACT_MATCH`` never is)."""

    ACCEPTABLE_EQUIVALENT = "ACCEPTABLE_EQUIVALENT"
    MANUAL_CHECK = "MANUAL_CHECK"


class CriterionOutcome(StrEnum):
    """Outcome of one applicable compatibility criterion.

    ``UNVERIFIED``: the attribute has no verified catalog value.
    ``NOT_EVALUABLE``: a verified value exists but no defensible comparison is
    possible (unit differs from the bridge, untrusted precedence, operator or
    key outside the contract, or the solver returned ``MANUAL_CHECK``/``ALERT``).
    """

    PASS = "PASS"
    FAIL = "FAIL"
    UNVERIFIED = "UNVERIFIED"
    NOT_EVALUABLE = "NOT_EVALUABLE"


# ---------------------------------------------------------------------------
# Input / output records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RiskAgentInput:
    """Input for the Risk Equivalents Agent.

    Give either ``package_dir`` (discovered here) or an already discovered
    ``manifest``. ``oem_catalog_path`` defaults to
    ``<package_dir>/../oem_equivalents.json``. ``backend`` overrides
    ``AEGIS_LLM_BACKEND``; ``transport`` is an optional ``httpx`` async
    transport forwarded to the adapter for tests (typed ``Any`` because
    specialists may not import HTTP clients).

    ``governing_requirements`` maps a Requirement Schedule Parameter to its
    governing (winning) ``SpecRequirement``, e.g. ``{p: r.winning_requirement
    for p, r in ComplianceAgentResult.governing.items()}`` (``governing`` itself
    holds ``PrecedenceResolution`` values). ``untrusted_requirement_parameters``
    (parameter -> reason, e.g. ``ComplianceAgentResult.untrusted_parameters``)
    marks parameters whose precedence cannot be trusted; their criteria are not
    evaluated. When ``governing_requirements`` is None the agent runs the
    compliance agent's extraction and precedence itself (and derives the
    untrusted parameters there too).
    """

    package_id: str
    settings: AegisSettings
    router: ModelRouter
    package_dir: Path | None = None
    manifest: PackageManifest | None = None
    oem_catalog_path: Path | None = None
    backend: InferenceBackend | None = None
    transport: Any = None
    governing_requirements: Mapping[str, SpecRequirement] | None = None
    untrusted_requirement_parameters: Mapping[str, str] | None = None

    def __post_init__(self) -> None:
        if self.package_dir is None and self.manifest is None:
            raise ValueError("RiskAgentInput needs package_dir or manifest")

    @property
    def resolved_package_dir(self) -> Path:
        if self.package_dir is not None:
            return Path(self.package_dir)
        assert self.manifest is not None
        return self.manifest.package_dir

    @property
    def resolved_oem_catalog_path(self) -> Path:
        if self.oem_catalog_path is not None:
            return Path(self.oem_catalog_path)
        return self.resolved_package_dir.parent / OEM_CATALOG_FILENAME


@dataclass(frozen=True)
class ScheduleGraph:
    """A validated ``schedule_cpm.json`` (contract F), values exactly as written.

    ``vendor_affected_node_ids`` are the vendor node and every node downstream
    of it through ``depends_on`` edges (file order): the only nodes a vendor
    delay can reach. ``doc_id`` is the file stem (contract J11). Spec 1
    ``ProvenanceCitation`` has no schedule source type, so schedule facts are
    referenced by ``doc_id`` + node id rather than by a citation object.
    """

    package_id: str
    path: Path
    ld_per_day_usd: float
    ld_milestone_node_id: str
    vendor_lead_time_node_id: str
    vendor_lead_time_equipment_category: str
    vendor_lead_time_distribution_kind: str
    vendor_lead_time_risk_driver: str
    ofci_node_ids: tuple[str, ...]
    nodes: tuple[BomScheduleNode, ...]
    distributions: tuple[RiskDistribution, ...]
    vendor_affected_node_ids: tuple[str, ...]

    @property
    def doc_id(self) -> str:
        return self.path.stem


@dataclass(frozen=True)
class LeadTimeClaim:
    """A vendor's cover ``Lead Time:`` claim, parsed by code (weeks ARO)."""

    vendor_id: str
    doc_id: str
    low_weeks: float
    mode_weeks: float
    high_weeks: float
    source_line: str
    citation: ProvenanceCitation


@dataclass(frozen=True)
class UnresolvedLeadTime:
    """A vendor with no usable lead-time claim: no forecast is produced and the
    vendor needs a human ``MANUAL_CHECK`` (H-CAIL)."""

    vendor_id: str
    doc_id: str
    reason: str
    citation: ProvenanceCitation


@dataclass(frozen=True)
class VendorScheduleRisk:
    """Per-vendor schedule summary.

    ``milestone_forecast`` is the re-keyed ``simulate`` forecast at the LD
    milestone (contractual LD). ``forecasts`` are all of that vendor's re-keyed
    forecasts in schedule node order.
    """

    vendor_id: str
    doc_id: str
    lead_time: LeadTimeClaim
    distribution: RiskDistribution
    milestone_forecast: LeadTimeForecast
    ld_class: LdClass
    equipment_category: str
    forecasts: tuple[LeadTimeForecast, ...]

    @property
    def lead_time_citation(self) -> ProvenanceCitation:
        return self.lead_time.citation

    @property
    def contractual_ld_exposure_usd(self) -> float:
        return self.milestone_forecast.ld_exposure_usd


@dataclass(frozen=True)
class LabeledLlmCall:
    """One adapter call with the context it was given (for telemetry/audit)."""

    label: str
    context: ContextTuple
    result: LlmCallResult


@dataclass(frozen=True)
class ScheduleRiskStage:
    """Output of stage 1, input to stage 2 (task 13.2)."""

    manifest: PackageManifest
    schedule: ScheduleGraph
    nodes: tuple[BomScheduleNode, ...]
    forecasts: tuple[LeadTimeForecast, ...]
    vendor_risks: tuple[VendorScheduleRisk, ...]
    unresolved_vendors: tuple[UnresolvedLeadTime, ...]
    llm_calls: tuple[LabeledLlmCall, ...]

    @property
    def ld_exposure_vendors(self) -> tuple[VendorScheduleRisk, ...]:
        """Vendors whose OEM equivalents are searched (contract J8)."""
        return tuple(v for v in self.vendor_risks if v.ld_class is LdClass.LD_EXPOSURE)


@dataclass(frozen=True)
class OemCriterion:
    """One catalog ``compatibility_criteria`` entry, as written."""

    attribute: str
    operator: str
    requirement_parameter: str
    unit: str | None


@dataclass(frozen=True)
class OemFamily:
    """One catalog family (``oem_sku`` is a project family key, not a part number)."""

    oem_sku: str
    category: str
    manufacturer: str
    product_family: str
    attributes: Mapping[str, Any]
    verified_attributes: frozenset[str]
    unverified_attributes: frozenset[str]
    criteria: tuple[OemCriterion, ...]
    public_reference: Mapping[str, Any] | None
    attribute_sources: Mapping[str, Mapping[str, Any]]

    def is_verified(self, attribute: str) -> bool:
        """Listed as verified, not listed as unverified, and has a value."""
        return (
            attribute in self.verified_attributes
            and attribute not in self.unverified_attributes
            and attribute in self.attributes
        )

    @property
    def description(self) -> str:
        return f"{self.manufacturer} {self.product_family}"

    @property
    def reference_title(self) -> str | None:
        return _nonblank(self.public_reference, "title")

    @property
    def reference_url(self) -> str | None:
        return _nonblank(self.public_reference, "url")

    def attribute_source_url(self, attribute: str) -> str | None:
        return _nonblank(self.attribute_sources.get(attribute), "url")


@dataclass(frozen=True)
class OemCatalog:
    path: Path
    families: tuple[OemFamily, ...]
    criterion_operators: frozenset[str]


@dataclass(frozen=True)
class CriterionEvaluation:
    """One applicable criterion, with the evidence it was judged on.

    ``attribute_value`` is the catalog value when the attribute is verified,
    else None (an unverified attribute is never compared). ``solver_results``
    are the Spec 1 ``evaluate_clause`` results behind a PASS / FAIL.
    """

    attribute: str
    operator: str
    requirement_parameter: str
    governing_parameter: str | None
    governing_clause_id: str | None
    governing_citation: ProvenanceCitation | None
    required_value: str | float | bool | list[str] | None
    attribute_verified: bool
    attribute_value: Any
    outcome: CriterionOutcome
    reason: str
    solver_results: tuple[ClauseAuditResult, ...] = ()


@dataclass(frozen=True)
class FamilyEvaluation:
    """J8 evaluation of one same-category family against the governing requirements.

    ``match_type`` is None when a verified criterion failed (family excluded).
    """

    family: OemFamily
    criteria: tuple[CriterionEvaluation, ...]
    match_type: OemMatchType | None
    reason: str


@dataclass(frozen=True)
class EquivalentCandidate:
    """Per-vendor emitted match with its full evaluation record."""

    vendor_id: str
    original_requirement_id: str
    equipment_category: str
    evaluation: FamilyEvaluation
    match: OemEquivalentMatch
    source_urls: tuple[str, ...]

    @property
    def match_type(self) -> OemMatchType:
        assert self.evaluation.match_type is not None
        return self.evaluation.match_type


@dataclass(frozen=True)
class EquivalentsStage:
    """Output of stage 2."""

    candidates: tuple[EquivalentCandidate, ...]
    excluded: tuple[FamilyEvaluation, ...]
    governing_requirements: Mapping[str, SpecRequirement]
    untrusted_parameters: Mapping[str, str]
    llm_calls: tuple[LabeledLlmCall, ...]

    @property
    def matches(self) -> tuple[OemEquivalentMatch, ...]:
        return tuple(c.match for c in self.candidates)


@dataclass(frozen=True)
class RiskAgentResult:
    """``equivalent_candidates`` / ``excluded_families`` hold the stage 2 audit
    records behind ``report.equivalents``; ``governing_requirements`` are the
    requirements the criteria were evaluated against (empty when no
    ``LD_EXPOSURE`` vendor or candidate family made them necessary)."""

    report: ScheduleRiskReport
    schedule: ScheduleGraph
    vendor_risks: tuple[VendorScheduleRisk, ...]
    unresolved_vendors: tuple[UnresolvedLeadTime, ...]
    llm_calls: tuple[LabeledLlmCall, ...]
    equivalent_candidates: tuple[EquivalentCandidate, ...] = ()
    excluded_families: tuple[FamilyEvaluation, ...] = ()
    governing_requirements: Mapping[str, SpecRequirement] = MappingProxyType({})


# ---------------------------------------------------------------------------
# Schedule loading (deterministic, no LLM)
# ---------------------------------------------------------------------------


def forecast_node_key(vendor_id: str, node_id: str) -> str:
    """Canonical schedule key (contract E)."""
    return f"{vendor_id}{FORECAST_KEY_SEPARATOR}{node_id}"


def _require_str(data: Mapping[str, Any], key: str, path: Path) -> str:
    value = data[key]
    if not isinstance(value, str) or not value.strip():
        raise ScheduleDataError(f"{path}: {key!r} must be a non-empty string")
    return value


def _require_node_ref(node_id: str, ids: set[str], key: str, path: Path) -> None:
    if node_id not in ids:
        raise ScheduleDataError(f"{path}: {key} {node_id!r} is not a schedule node")


def downstream_node_ids(nodes: Sequence[BomScheduleNode], origin: str) -> tuple[str, ...]:
    """``origin`` plus every node reachable from it along reversed ``depends_on``
    edges, in node order."""
    dependents: dict[str, list[str]] = {n.node_id: [] for n in nodes}
    for n in nodes:
        for dep in n.depends_on:
            if dep in dependents:
                dependents[dep].append(n.node_id)
    reached = {origin}
    queue = deque([origin])
    while queue:
        for child in dependents.get(queue.popleft(), []):
            if child not in reached:
                reached.add(child)
                queue.append(child)
    return tuple(n.node_id for n in nodes if n.node_id in reached)


def load_schedule(path: Path | None, *, package_id: str) -> ScheduleGraph:
    """Load and validate ``schedule_cpm.json`` (contract F).

    Raises ``ScheduleDataError`` when the file is missing or unreadable, the
    schema version or ``package_id`` differs, a required field is missing or
    invalid, node ids are not unique, a referenced node id does not exist, or
    the vendor node already carries a distribution.
    """
    if path is None:
        raise ScheduleDataError(f"package {package_id!r} has no schedule_cpm.json")
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ScheduleDataError(f"{path}: schedule could not be read ({exc})") from exc
    if not isinstance(data, dict):
        raise ScheduleDataError(f"{path}: top level must be a JSON object")
    missing = [k for k in _REQUIRED_SCHEDULE_KEYS if k not in data]
    if missing:
        raise ScheduleDataError(f"{path}: missing top-level fields {missing}")

    version = data["schema_version"]
    if isinstance(version, bool) or version != SCHEDULE_SCHEMA_VERSION:
        raise ScheduleDataError(
            f"{path}: schema_version {version!r} is not {SCHEDULE_SCHEMA_VERSION}"
        )
    file_package = _require_str(data, "package_id", path)
    if file_package != package_id:
        raise ScheduleDataError(
            f"{path}: package_id {file_package!r} does not match {package_id!r}"
        )
    ld_per_day = data["ld_per_day_usd"]
    if isinstance(ld_per_day, bool) or not isinstance(ld_per_day, (int, float)) or ld_per_day < 0:
        raise ScheduleDataError(f"{path}: ld_per_day_usd must be a non-negative number")

    raw_nodes, raw_dists, raw_ofci = data["nodes"], data["distributions"], data["ofci_node_ids"]
    if not isinstance(raw_nodes, list) or not raw_nodes:
        raise ScheduleDataError(f"{path}: 'nodes' must be a non-empty list")
    if not isinstance(raw_dists, list):
        raise ScheduleDataError(f"{path}: 'distributions' must be a list")
    if not isinstance(raw_ofci, list) or not all(isinstance(x, str) for x in raw_ofci):
        raise ScheduleDataError(f"{path}: 'ofci_node_ids' must be a list of strings")
    try:
        nodes = tuple(BomScheduleNode.model_validate(n) for n in raw_nodes)
        distributions = tuple(RiskDistribution.model_validate(d) for d in raw_dists)
    except ValidationError as exc:
        raise ScheduleDataError(
            f"{path}: invalid node or distribution ({exc.error_count()} error(s))"
        ) from exc

    node_counts = Counter(n.node_id for n in nodes)
    duplicated = sorted(nid for nid, c in node_counts.items() if c > 1)
    if duplicated:
        raise ScheduleDataError(f"{path}: duplicate node ids {duplicated}")
    ids = set(node_counts)
    for n in nodes:
        unknown = sorted(set(n.depends_on) - ids)
        if unknown:
            raise ScheduleDataError(f"{path}: node {n.node_id!r} depends on unknown {unknown}")
    dist_counts = Counter(d.node_id for d in distributions)
    for nid, count in dist_counts.items():
        _require_node_ref(nid, ids, "distribution node_id", path)
        if count > 1:
            raise ScheduleDataError(f"{path}: node {nid!r} has more than one distribution")

    vendor_node = _require_str(data, "vendor_lead_time_node_id", path)
    milestone = _require_str(data, "ld_milestone_node_id", path)
    _require_node_ref(vendor_node, ids, "vendor_lead_time_node_id", path)
    _require_node_ref(milestone, ids, "ld_milestone_node_id", path)
    for nid in raw_ofci:
        _require_node_ref(nid, ids, "ofci_node_ids entry", path)
    if vendor_node in dist_counts:
        raise ScheduleDataError(
            f"{path}: vendor node {vendor_node!r} must not have a distribution in the file"
        )
    kind = _require_str(data, "vendor_lead_time_distribution_kind", path)
    if kind not in _DISTRIBUTION_KINDS:
        raise ScheduleDataError(f"{path}: unknown vendor_lead_time_distribution_kind {kind!r}")

    return ScheduleGraph(
        package_id=file_package,
        path=path,
        ld_per_day_usd=float(ld_per_day),
        ld_milestone_node_id=milestone,
        vendor_lead_time_node_id=vendor_node,
        vendor_lead_time_equipment_category=_require_str(
            data, "vendor_lead_time_equipment_category", path
        ),
        vendor_lead_time_distribution_kind=kind,
        vendor_lead_time_risk_driver=_require_str(data, "vendor_lead_time_risk_driver", path),
        ofci_node_ids=tuple(raw_ofci),
        nodes=nodes,
        distributions=distributions,
        vendor_affected_node_ids=downstream_node_ids(nodes, vendor_node),
    )


# ---------------------------------------------------------------------------
# Lead-time transcription (curated context, fixture, evidence check)
# ---------------------------------------------------------------------------


class _Draft(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _LeadTimeDraft(_Draft):
    source_line: str | None
    low_weeks_text: str | None
    high_weeks_text: str | None
    mode_weeks_text: str | None


_LEAD_TIME_FIELDS: tuple[tuple[str, str], ...] = (
    ("low_weeks_text", "low"),
    ("high_weeks_text", "high"),
    ("mode_weeks_text", "mode"),
)

LEAD_TIME_INSTRUCTION = (
    "Find the line in curated_context.header_lines that starts with 'Lead Time:' and copy it "
    "verbatim into source_line. If it has the form "
    "'Lead Time: <low>-<high> weeks ARO (most likely <mode>)', copy the three numbers exactly "
    "as printed into low_weeks_text, high_weeks_text and mode_weeks_text; otherwise set them "
    "to null. If there is no such line, set every field to null. Do not compute, convert, "
    "round, or estimate."
)


def cover_header_lines(quote: VendorQuoteDocument) -> list[str]:
    """The leading ``Key: value`` lines of the quote's page-1 text."""
    lines: list[str] = []
    for raw in quote.header_citation.quote.splitlines():
        line = raw.strip()
        if not _HEADER_LINE_RE.match(line):
            break
        lines.append(line)
    return lines


def _lead_time_line(lines: Sequence[str]) -> str | None:
    prefix = f"{LEAD_TIME_HEADER_KEY}:"
    matches = [line for line in lines if line.startswith(prefix)]
    return matches[0] if len(matches) == 1 else None


def build_lead_time_context(quote: VendorQuoteDocument) -> ContextTuple:
    """Curated context: only this vendor's page-1 cover header lines."""
    citation = quote.header_citation
    return ContextTuple(
        instruction=LEAD_TIME_INSTRUCTION,
        curated_context={
            "task": "vendor_lead_time_transcription",
            "vendor_id": quote.vendor_id,
            "doc_id": quote.doc_id,
            "page_no": citation.page_no,
            "header_lines": cover_header_lines(quote),
        },
        allowed_tools=[],
        model_tier="fast_extract",
    )


def _curated_header_lines(context: ContextTuple) -> list[str]:
    lines = context.curated_context.get("header_lines", [])
    return [line for line in lines if isinstance(line, str)]


def lead_time_draft_fixture(context: ContextTuple) -> dict[str, Any]:
    """Transcribe the curated ``Lead Time:`` line (deterministic_test)."""
    line = _lead_time_line(_curated_header_lines(context))
    match = _LEAD_TIME_LINE_RE.match(line) if line is not None else None
    draft: dict[str, Any] = {"source_line": line}
    for name, group in _LEAD_TIME_FIELDS:
        draft[name] = match.group(group) if match is not None else None
    return draft


def _lead_time_evidence_check(
    header_lines: Sequence[str],
) -> Callable[[_LeadTimeDraft], list[str]]:
    """Reject a draft whose line is not a curated cover line, or whose texts are
    not exactly that line's low/high/mode parts (never echoing values)."""
    allowed = set(header_lines)
    expected_line = _lead_time_line(header_lines)

    def check(parsed: _LeadTimeDraft) -> list[str]:
        problems: list[str] = []
        line = parsed.source_line
        if line is not None and line not in allowed:
            problems.append("source_line is not a cover header line of the curated context")
            return problems
        if line != expected_line:
            problems.append("source_line is not the single 'Lead Time:' cover line")
            return problems
        match = _LEAD_TIME_LINE_RE.match(line) if line is not None else None
        for name, group in _LEAD_TIME_FIELDS:
            expected = match.group(group) if match is not None else None
            if getattr(parsed, name) != expected:
                problems.append(f"{name} is not the {group!r} value printed in source_line")
        return problems

    return check


def _parse_weeks(text: str | None) -> float | None:
    if text is None or not _PLAIN_NUMBER_RE.match(text):
        return None
    return float(text)


def _line_citation(quote: VendorQuoteDocument, line: str | None) -> ProvenanceCitation:
    """The page-1 citation narrowed to ``line`` (page bbox dropped, since it is
    not the line's bbox); the whole page-1 citation when no line was found."""
    if line is None:
        return quote.header_citation
    return quote.header_citation.model_copy(update={"quote": line, "bbox": None})


def convert_lead_time_draft(
    quote: VendorQuoteDocument, result: LlmCallResult
) -> LeadTimeClaim | UnresolvedLeadTime:
    """Deterministic conversion of a validated draft; anything unusable is unresolved."""

    def unresolved(reason: str, line: str | None = None) -> UnresolvedLeadTime:
        return UnresolvedLeadTime(
            vendor_id=quote.vendor_id,
            doc_id=quote.doc_id,
            reason=reason,
            citation=_line_citation(quote, line),
        )

    draft = result.parsed
    if not isinstance(draft, _LeadTimeDraft):
        reason = "lead-time extraction produced no valid result" + (
            f": {'; '.join(result.validation_errors)}" if result.validation_errors else ""
        )
        return unresolved(reason)
    if draft.source_line is None:
        return unresolved("quote cover has no single 'Lead Time:' line")
    low = _parse_weeks(draft.low_weeks_text)
    mode = _parse_weeks(draft.mode_weeks_text)
    high = _parse_weeks(draft.high_weeks_text)
    if low is None or mode is None or high is None:
        return unresolved(
            "'Lead Time:' line is not '<low>-<high> weeks ARO (most likely <mode>)'",
            draft.source_line,
        )
    return LeadTimeClaim(
        vendor_id=quote.vendor_id,
        doc_id=quote.doc_id,
        low_weeks=low,
        mode_weeks=mode,
        high_weeks=high,
        source_line=draft.source_line,
        citation=_line_citation(quote, draft.source_line),
    )


# ---------------------------------------------------------------------------
# Simulation wiring (Spec 1 solver; no arithmetic here)
# ---------------------------------------------------------------------------


def vendor_distribution(schedule: ScheduleGraph, claim: LeadTimeClaim) -> RiskDistribution:
    """Vendor-node distribution from the quote cover, taken literally (contract F).

    Raises ``pydantic.ValidationError`` when the claim violates
    ``low <= mode <= high``.
    """
    return RiskDistribution(
        node_id=schedule.vendor_lead_time_node_id,
        kind=schedule.vendor_lead_time_distribution_kind,  # type: ignore[arg-type]  # validated
        low_weeks=claim.low_weeks,
        mode_weeks=claim.mode_weeks,
        high_weeks=claim.high_weeks,
        risk_driver=schedule.vendor_lead_time_risk_driver,
    )


def rekey_forecast(vendor_id: str, forecast: LeadTimeForecast) -> LeadTimeForecast:
    """Change only ``node_id`` (contract E); numeric fields stay untouched (Req 11.4)."""
    return forecast.model_copy(update={"node_id": forecast_node_key(vendor_id, forecast.node_id)})


def rekey_node(vendor_id: str, node: BomScheduleNode) -> BomScheduleNode:
    """Per-vendor copy of a CPM node with ``node_id`` and ``depends_on`` prefixed."""
    return node.model_copy(
        update={
            "node_id": forecast_node_key(vendor_id, node.node_id),
            "depends_on": [forecast_node_key(vendor_id, d) for d in node.depends_on],
        }
    )


def ld_class_for(forecast: LeadTimeForecast) -> LdClass:
    """Contract J7: exposure exactly 0 -> ``NO_LD_EXPOSURE``, else ``LD_EXPOSURE``."""
    return LdClass.NO_LD_EXPOSURE if forecast.ld_exposure_usd == 0 else LdClass.LD_EXPOSURE


def simulate_vendor(
    schedule: ScheduleGraph, claim: LeadTimeClaim, distribution: RiskDistribution
) -> VendorScheduleRisk:
    """One ``simulate`` run for one vendor, re-keyed to that vendor."""
    try:
        raw = simulate(
            list(schedule.nodes),
            [*schedule.distributions, distribution],
            schedule.ld_per_day_usd,
        )
    except ValueError as exc:  # e.g. a dependency cycle detected by the solver
        raise ScheduleDataError(f"{schedule.path}: schedule cannot be simulated ({exc})") from exc
    forecasts = tuple(rekey_forecast(claim.vendor_id, f) for f in raw)
    milestone_key = forecast_node_key(claim.vendor_id, schedule.ld_milestone_node_id)
    milestone = next(f for f in forecasts if f.node_id == milestone_key)
    return VendorScheduleRisk(
        vendor_id=claim.vendor_id,
        doc_id=claim.doc_id,
        lead_time=claim,
        distribution=distribution,
        milestone_forecast=milestone,
        ld_class=ld_class_for(milestone),
        equipment_category=schedule.vendor_lead_time_equipment_category,
        forecasts=forecasts,
    )


# ---------------------------------------------------------------------------
# OEM catalog loading (contract J8; deterministic, no LLM)
# ---------------------------------------------------------------------------


def _nonblank(data: Mapping[str, Any] | None, key: str) -> str | None:
    value = data.get(key) if isinstance(data, Mapping) else None
    return value if isinstance(value, str) and value.strip() else None


def _catalog_str(entry: Mapping[str, Any], key: str, where: str) -> str:
    value = entry.get(key)
    if not isinstance(value, str) or not value.strip():
        raise OemCatalogError(f"{where}: {key!r} must be a non-empty string")
    return value


def _catalog_names(entry: Mapping[str, Any], key: str, where: str) -> frozenset[str]:
    value = entry.get(key)
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise OemCatalogError(f"{where}: {key!r} must be a list of strings")
    return frozenset(value)


def _parse_criterion(entry: Any, where: str) -> OemCriterion:
    if not isinstance(entry, dict):
        raise OemCatalogError(f"{where}: criterion must be a JSON object")
    unit = entry.get("unit")
    if unit is not None and not isinstance(unit, str):
        raise OemCatalogError(f"{where}: 'unit' must be a string or null")
    return OemCriterion(
        attribute=_catalog_str(entry, "attribute", where),
        operator=_catalog_str(entry, "operator", where),
        requirement_parameter=_catalog_str(entry, "requirement_parameter", where),
        unit=unit,
    )


def _parse_family(entry: Any, where: str) -> OemFamily:
    if not isinstance(entry, dict):
        raise OemCatalogError(f"{where}: family must be a JSON object")
    sku = _catalog_str(entry, "oem_sku", where)
    where = f"{where} ({sku})"
    attributes = entry.get("attributes")
    if not isinstance(attributes, dict):
        raise OemCatalogError(f"{where}: 'attributes' must be a JSON object")
    raw_criteria = entry.get("compatibility_criteria")
    if not isinstance(raw_criteria, list):
        raise OemCatalogError(f"{where}: 'compatibility_criteria' must be a list")
    reference = entry.get("public_reference")
    if reference is not None and not isinstance(reference, dict):
        raise OemCatalogError(f"{where}: 'public_reference' must be a JSON object or null")
    sources = entry.get("attribute_sources", {})
    if not isinstance(sources, dict) or not all(isinstance(v, dict) for v in sources.values()):
        raise OemCatalogError(f"{where}: 'attribute_sources' must map names to JSON objects")
    return OemFamily(
        oem_sku=sku,
        category=_catalog_str(entry, "category", where),
        manufacturer=_catalog_str(entry, "manufacturer", where),
        product_family=_catalog_str(entry, "product_family", where),
        attributes=MappingProxyType(dict(attributes)),
        verified_attributes=_catalog_names(entry, "verified_attributes", where),
        unverified_attributes=_catalog_names(entry, "unverified_attributes", where),
        criteria=tuple(
            _parse_criterion(c, f"{where} criterion {i}") for i, c in enumerate(raw_criteria)
        ),
        public_reference=MappingProxyType(dict(reference)) if reference is not None else None,
        attribute_sources=MappingProxyType(
            {k: MappingProxyType(dict(v)) for k, v in sources.items()}
        ),
    )


def load_oem_catalog(path: Path) -> OemCatalog:
    """Load and validate ``oem_equivalents.json``; raises ``OemCatalogError``."""
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise OemCatalogError(f"{path}: OEM catalog could not be read ({exc})") from exc
    if not isinstance(data, dict):
        raise OemCatalogError(f"{path}: top level must be a JSON object")
    version = data.get("schema_version")
    if isinstance(version, bool) or version != OEM_CATALOG_SCHEMA_VERSION:
        raise OemCatalogError(
            f"{path}: schema_version {version!r} is not {OEM_CATALOG_SCHEMA_VERSION}"
        )
    operators = data.get("criterion_operators")
    if not isinstance(operators, dict):
        raise OemCatalogError(f"{path}: 'criterion_operators' must be a JSON object")
    raw_families = data.get("families")
    if not isinstance(raw_families, list):
        raise OemCatalogError(f"{path}: 'families' must be a list")
    families = tuple(
        _parse_family(entry, f"{path} family {i}") for i, entry in enumerate(raw_families)
    )
    counts = Counter(f.oem_sku for f in families)
    duplicated = sorted(sku for sku, n in counts.items() if n > 1)
    if duplicated:
        raise OemCatalogError(f"{path}: duplicate oem_sku {duplicated}")
    return OemCatalog(
        path=path,
        families=families,
        criterion_operators=frozenset(k for k in operators if isinstance(k, str)),
    )


def candidate_families(catalog: OemCatalog, equipment_category: str) -> tuple[OemFamily, ...]:
    """Families whose ``category`` equals the vendor node's category, by ``oem_sku``."""
    return tuple(
        sorted(
            (f for f in catalog.families if f.category == equipment_category),
            key=lambda f: f.oem_sku,
        )
    )


# ---------------------------------------------------------------------------
# Criterion evaluation (Spec 1 evaluate_clause; no arithmetic here)
# ---------------------------------------------------------------------------


def _format_value(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict)) else str(value)


def _catalog_citation(family: OemFamily, attribute: str, value: Any) -> ProvenanceCitation:
    """Catalog citation for one attribute value (its own source url when it has one)."""
    return ProvenanceCitation(
        source_type="oem_catalog",
        doc_id=OEM_CATALOG_DOC_ID,
        oem_sku=family.oem_sku,
        section=family.attribute_source_url(attribute) or family.reference_url,
        quote=f"{attribute}={_format_value(value)}",
    )


def _scalar(value: Any) -> str | float | bool | None:
    """A ``SubmittalClaim`` value: numbers become floats (exact, no rounding)."""
    if isinstance(value, bool | str):
        return value
    if isinstance(value, int | float):
        return float(value)
    return None


def _solve(
    governing: SpecRequirement,
    operator: str,
    required_value: str | float | bool | list[str],
    required_citation: ProvenanceCitation,
    claimed_value: str | float | bool,
    claimed_citation: ProvenanceCitation,
    requirement_id: str,
) -> ClauseAuditResult:
    """One Spec 1 ``evaluate_clause`` call.

    Both units are None on purpose: the J8 bridge has already established that
    the governing requirement is in the bridged unit, which is the unit of the
    catalog attribute, so no conversion is needed or guessed.
    """
    requirement = SpecRequirement(
        requirement_id=requirement_id,
        authority=governing.authority,
        parameter=governing.parameter,
        operator=operator,  # type: ignore[arg-type]  # one of the Spec 1 operators
        required_value=required_value,
        unit=None,
        timestamp=governing.timestamp,
        citation=required_citation,
    )
    claim = SubmittalClaim(
        requirement_id=requirement_id,
        claimed_value=claimed_value,
        unit=None,
        citation=claimed_citation,
    )
    return evaluate_clause(requirement, claim)


def compare_criterion(
    family: OemFamily, criterion: OemCriterion, governing: SpecRequirement
) -> tuple[CriterionOutcome, str, tuple[ClauseAuditResult, ...]]:
    """Catalog ``criterion_operators`` semantics, each decided by ``evaluate_clause``:

    - ``>=`` / ``<=`` / numeric ``==``: ``attribute <op> requirement value``
      (a one-element requirement list is its single value);
    - string ``==``: ``enum_in`` of the case-folded attribute in the case-folded
      requirement value(s);
    - ``contains``: ``enum_in`` of each case-folded requirement value in the
      case-folded attribute list; PASS when any requirement value is listed.

    Anything else, or a solver ``MANUAL_CHECK`` / ``ALERT``, is ``NOT_EVALUABLE``.
    """
    attribute = criterion.attribute
    value = family.attributes[attribute]
    required = governing.required_value
    required_list = list(required) if isinstance(required, list) else [required]
    op = criterion.operator
    req_id = f"{family.oem_sku}::{attribute}::{governing.requirement_id}"
    attr_citation = _catalog_citation(family, attribute, value)

    def not_evaluable(reason: str) -> tuple[CriterionOutcome, str, tuple[ClauseAuditResult, ...]]:
        return CriterionOutcome.NOT_EVALUABLE, reason, ()

    results: tuple[ClauseAuditResult, ...]
    if op in (">=", "<=") or (op == "==" and not isinstance(value, str)):
        claimed = _scalar(value)
        if claimed is None or len(required_list) != 1:
            return not_evaluable(
                f"{op} needs a scalar attribute and a single requirement value; got "
                f"{_format_value(value)} vs {_format_value(required)}"
            )
        results = (
            _solve(
                governing, op, required_list[0], governing.citation, claimed, attr_citation, req_id
            ),
        )
    elif op == "==":
        allowed = [str(v).casefold() for v in required_list]
        results = (
            _solve(
                governing,
                "enum_in",
                allowed,
                governing.citation,
                str(value).casefold(),
                attr_citation,
                req_id,
            ),
        )
    elif op == "contains":
        if not isinstance(value, list) or not all(_scalar(v) is not None for v in value):
            return not_evaluable(f"'contains' needs a list attribute; got {_format_value(value)}")
        options = [str(v).casefold() for v in value]
        results = tuple(
            _solve(
                governing,
                "enum_in",
                options,
                attr_citation,
                str(v).casefold(),
                governing.citation,
                req_id,
            )
            for v in required_list
        )
    else:
        return not_evaluable(f"operator {op!r} is not a catalog criterion operator")

    verdicts = [r.verdict for r in results]
    rationale = "; ".join(r.rationale for r in results)
    if op == "contains" and Verdict.PASS in verdicts:
        return CriterionOutcome.PASS, rationale, results
    if all(v is Verdict.PASS for v in verdicts):
        return CriterionOutcome.PASS, rationale, results
    if all(v is Verdict.FAIL for v in verdicts):
        return CriterionOutcome.FAIL, rationale, results
    return CriterionOutcome.NOT_EVALUABLE, rationale, results


def evaluate_criterion(
    family: OemFamily,
    criterion: OemCriterion,
    governing: Mapping[str, SpecRequirement],
    untrusted: Mapping[str, str],
    catalog_operators: frozenset[str],
) -> CriterionEvaluation | None:
    """One criterion, or None when it is not applicable (category criterion, a J8
    unsupplied key, or no governing requirement for the bridged parameter).

    A key outside the J8 table is reported ``NOT_EVALUABLE`` rather than
    skipped, so a catalog edit can never silently widen a match.
    """
    key = criterion.requirement_parameter
    if key == OEM_CATEGORY_REQUIREMENT_PARAMETER or key in OEM_UNSUPPLIED_REQUIREMENT_PARAMETERS:
        return None
    attribute = criterion.attribute
    verified = family.is_verified(attribute)

    def record(
        outcome: CriterionOutcome,
        reason: str,
        requirement: SpecRequirement | None = None,
        parameter: str | None = None,
        results: tuple[ClauseAuditResult, ...] = (),
    ) -> CriterionEvaluation:
        return CriterionEvaluation(
            attribute=attribute,
            operator=criterion.operator,
            requirement_parameter=key,
            governing_parameter=parameter,
            governing_clause_id=requirement.requirement_id if requirement else None,
            governing_citation=requirement.citation if requirement else None,
            required_value=requirement.required_value if requirement else None,
            attribute_verified=verified,
            attribute_value=family.attributes[attribute] if verified else None,
            outcome=outcome,
            reason=reason,
            solver_results=results,
        )

    bridged = OEM_REQUIREMENT_PARAMETER_BRIDGE.get(key)
    if bridged is None:
        return record(
            CriterionOutcome.NOT_EVALUABLE,
            f"requirement_parameter {key!r} is not in the J8 parameter bridge",
        )
    parameter, bridge_unit = bridged
    requirement = governing.get(parameter)
    if requirement is None:
        return None
    if not verified:
        return record(
            CriterionOutcome.UNVERIFIED,
            f"attribute {attribute!r} has no verified catalog value",
            requirement,
            parameter,
        )
    if requirement.unit != bridge_unit:
        return record(
            CriterionOutcome.NOT_EVALUABLE,
            f"governing unit {requirement.unit!r} is not the J8 bridge unit {bridge_unit!r}",
            requirement,
            parameter,
        )
    if parameter in untrusted:
        return record(
            CriterionOutcome.NOT_EVALUABLE,
            f"governing requirement for {parameter!r} cannot be trusted: {untrusted[parameter]}",
            requirement,
            parameter,
        )
    if (
        criterion.operator not in _CRITERION_OPERATORS
        or criterion.operator not in catalog_operators
    ):
        return record(
            CriterionOutcome.NOT_EVALUABLE,
            f"operator {criterion.operator!r} is not a catalog criterion operator",
            requirement,
            parameter,
        )
    outcome, reason, results = compare_criterion(family, criterion, requirement)
    return record(outcome, reason, requirement, parameter, results)


def evaluate_family(
    family: OemFamily,
    governing: Mapping[str, SpecRequirement],
    untrusted: Mapping[str, str],
    catalog_operators: frozenset[str],
) -> FamilyEvaluation:
    """J8 match type of one same-category family (None = excluded)."""
    evaluated = tuple(
        e
        for c in family.criteria
        if (e := evaluate_criterion(family, c, governing, untrusted, catalog_operators)) is not None
    )

    def attrs(outcome: CriterionOutcome) -> list[str]:
        return [e.attribute for e in evaluated if e.outcome is outcome]

    failed = attrs(CriterionOutcome.FAIL)
    if failed:
        return FamilyEvaluation(
            family, evaluated, None, f"verified criterion failed: {', '.join(failed)}"
        )
    problems: list[str] = []
    unverified = attrs(CriterionOutcome.UNVERIFIED)
    if unverified:
        problems.append(f"unverified catalog attribute(s) {', '.join(unverified)}")
    not_evaluable = attrs(CriterionOutcome.NOT_EVALUABLE)
    if not_evaluable:
        problems.append(f"criteria not evaluable on {', '.join(not_evaluable)}")
    if not evaluated:
        problems.append("no technical criterion could be evaluated")
    if problems:
        return FamilyEvaluation(family, evaluated, OemMatchType.MANUAL_CHECK, "; ".join(problems))
    return FamilyEvaluation(
        family,
        evaluated,
        OemMatchType.ACCEPTABLE_EQUIVALENT,
        f"{len(evaluated)} applicable criteria pass on verified attributes",
    )


def _match_quote(evaluation: FamilyEvaluation) -> str:
    """Public reference title plus the verified catalog values the match used."""
    family = evaluation.family
    used: dict[str, Any] = {}
    for e in evaluation.criteria:
        if e.attribute_verified:
            used.setdefault(e.attribute, e.attribute_value)
    unverified = sorted({e.attribute for e in evaluation.criteria if not e.attribute_verified})
    parts = [family.reference_title or family.description]
    if used:
        parts.append("verified: " + "; ".join(f"{a}={_format_value(v)}" for a, v in used.items()))
    else:
        parts.append("no verified attribute evaluated")
    if unverified:
        parts.append("unverified: " + ", ".join(unverified))
    return " | ".join(parts)


def _source_urls(evaluation: FamilyEvaluation) -> tuple[str, ...]:
    family = evaluation.family
    urls = [family.reference_url] + [
        family.attribute_source_url(e.attribute)
        for e in evaluation.criteria
        if e.attribute_verified
    ]
    return tuple(dict.fromkeys(u for u in urls if u is not None))


def build_equivalent_candidate(
    vendor_id: str, schedule: ScheduleGraph, evaluation: FamilyEvaluation
) -> EquivalentCandidate:
    """The contract J8 ``OemEquivalentMatch`` for one vendor and one matched family."""
    family = evaluation.family
    if evaluation.match_type is OemMatchType.ACCEPTABLE_EQUIVALENT:
        description = family.description
        confidence = OEM_MATCH_CONFIDENCE_ACCEPTABLE
    elif evaluation.match_type is OemMatchType.MANUAL_CHECK:
        description = f"{OEM_MANUAL_CHECK_PREFIX}{evaluation.reason} ({family.description})"
        confidence = OEM_MATCH_CONFIDENCE_MANUAL_CHECK
    else:
        raise ValueError(f"{family.oem_sku} is excluded and has no match")
    requirement_id = forecast_node_key(vendor_id, schedule.vendor_lead_time_node_id)
    match = OemEquivalentMatch(
        original_requirement_id=requirement_id,
        candidate_oem_sku=family.oem_sku,
        candidate_description=description,
        match_confidence=confidence,
        citation=ProvenanceCitation(
            source_type="oem_catalog",
            doc_id=OEM_CATALOG_DOC_ID,
            oem_sku=family.oem_sku,
            section=family.reference_url,
            quote=_match_quote(evaluation),
        ),
    )
    return EquivalentCandidate(
        vendor_id=vendor_id,
        original_requirement_id=requirement_id,
        equipment_category=schedule.vendor_lead_time_equipment_category,
        evaluation=evaluation,
        match=match,
        source_urls=_source_urls(evaluation),
    )


async def resolve_governing_requirements(
    inp: RiskAgentInput, manifest: PackageManifest
) -> tuple[Mapping[str, SpecRequirement], Mapping[str, str], tuple[LabeledLlmCall, ...]]:
    """Governing requirements by parameter, untrusted parameters, and any LLM calls.

    Uses ``inp.governing_requirements`` when given. Otherwise runs the compliance
    agent's public extraction and Spec 1 precedence (``resolve_governing``).
    """
    if inp.governing_requirements is not None:
        governing = dict(inp.governing_requirements)
        mismatched = sorted(k for k, r in governing.items() if r.parameter != k)
        if mismatched:
            raise ValueError(f"governing_requirements keys differ from parameters: {mismatched}")
        untrusted = dict(inp.untrusted_requirement_parameters or {})
        return MappingProxyType(governing), MappingProxyType(untrusted), ()
    evidence = await extract_compliance_evidence(
        ComplianceAgentInput(
            package_id=inp.package_id,
            settings=inp.settings,
            router=inp.router,
            manifest=manifest,
            backend=inp.backend,
            transport=inp.transport,
        )
    )
    governing = {
        p: res.winning_requirement for p, res in resolve_governing(evidence.requirements).items()
    }
    untrusted = untrusted_parameter_reasons(evidence)
    untrusted.update(inp.untrusted_requirement_parameters or {})
    calls = tuple(
        LabeledLlmCall(f"compliance:{c.label}", c.context, c.result) for c in evidence.llm_calls
    )
    return MappingProxyType(governing), MappingProxyType(untrusted), calls


async def find_oem_equivalents(inp: RiskAgentInput, stage: ScheduleRiskStage) -> EquivalentsStage:
    """Stage 2 (contract J8): equivalents for ``stage.ld_exposure_vendors`` only.

    Each family is evaluated once (the evaluation depends only on the catalog
    and the governing requirements) and emitted per LD-exposed vendor.
    Raises ``OemCatalogError`` when an LD-exposed vendor exists and the catalog
    is missing or malformed.
    """
    empty: Mapping[str, Any] = MappingProxyType({})
    vendors = stage.ld_exposure_vendors
    if not vendors:
        return EquivalentsStage((), (), empty, empty, ())
    catalog = load_oem_catalog(inp.resolved_oem_catalog_path)
    category = stage.schedule.vendor_lead_time_equipment_category
    families = candidate_families(catalog, category)
    if not families:
        logger.info("%s: no OEM catalog family in category %r", inp.package_id, category)
        return EquivalentsStage((), (), empty, empty, ())
    governing, untrusted, calls = await resolve_governing_requirements(inp, stage.manifest)
    evaluations = [
        evaluate_family(f, governing, untrusted, catalog.criterion_operators) for f in families
    ]
    candidates = tuple(
        build_equivalent_candidate(v.vendor_id, stage.schedule, e)
        for v in vendors
        for e in evaluations
        if e.match_type is not None
    )
    excluded = tuple(e for e in evaluations if e.match_type is None)
    logger.info(
        "%s: %d OEM equivalent matches for %d LD-exposed vendors (%d families excluded)",
        inp.package_id,
        len(candidates),
        len(vendors),
        len(excluded),
    )
    return EquivalentsStage(candidates, excluded, governing, untrusted, calls)


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


def resolve_manifest(inp: RiskAgentInput) -> PackageManifest:
    """Use the given manifest, or discover ``package_dir`` under the air-gap guard."""
    if inp.manifest is not None:
        return inp.manifest
    assert inp.package_dir is not None
    with enforce_airgap_guard(inp.settings):
        return discover_package(
            inp.package_dir,
            airgap_strict=inp.settings.aegis_airgap_strict,
            package_id=inp.package_id,
        )


async def forecast_schedule_risk(inp: RiskAgentInput) -> ScheduleRiskStage:
    """Stage 1: schedule loading, curated lead-time transcription, per-vendor simulate."""
    manifest = resolve_manifest(inp)
    schedule = load_schedule(manifest.schedule_path, package_id=inp.package_id)

    quote_counts = Counter(q.vendor_id for q in manifest.vendor_quotes)
    llm_calls: list[LabeledLlmCall] = []
    vendor_risks: list[VendorScheduleRisk] = []
    unresolved: list[UnresolvedLeadTime] = []
    for quote in manifest.vendor_quotes:
        if quote_counts[quote.vendor_id] > 1:
            # Two quotes for one vendor: never pick one of the lead times.
            unresolved.append(
                UnresolvedLeadTime(
                    vendor_id=quote.vendor_id,
                    doc_id=quote.doc_id,
                    reason="vendor has more than one quote document",
                    citation=quote.header_citation,
                )
            )
            continue
        context = build_lead_time_context(quote)
        result = await call_structured(
            inp.settings,
            inp.router,
            context,
            _LeadTimeDraft,
            lead_time_draft_fixture,
            evidence_check=_lead_time_evidence_check(_curated_header_lines(context)),
            backend=inp.backend,
            transport=inp.transport,
        )
        llm_calls.append(LabeledLlmCall(f"lead_time:{quote.vendor_id}", context, result))
        claim = convert_lead_time_draft(quote, result)
        if isinstance(claim, UnresolvedLeadTime):
            unresolved.append(claim)
            continue
        try:
            distribution = vendor_distribution(schedule, claim)
        except ValidationError:
            unresolved.append(
                UnresolvedLeadTime(
                    vendor_id=claim.vendor_id,
                    doc_id=claim.doc_id,
                    reason="quoted lead time violates low <= most likely <= high",
                    citation=claim.citation,
                )
            )
            continue
        vendor_risks.append(simulate_vendor(schedule, claim, distribution))

    nodes = tuple(rekey_node(v.vendor_id, n) for v in vendor_risks for n in schedule.nodes)
    forecasts = tuple(f for v in vendor_risks for f in v.forecasts)
    logger.info(
        "%s: %d vendor forecasts, %d LD-exposed, %d unresolved lead times",
        manifest.package_id,
        len(vendor_risks),
        sum(v.ld_class is LdClass.LD_EXPOSURE for v in vendor_risks),
        len(unresolved),
    )
    return ScheduleRiskStage(
        manifest=manifest,
        schedule=schedule,
        nodes=nodes,
        forecasts=forecasts,
        vendor_risks=tuple(vendor_risks),
        unresolved_vendors=tuple(unresolved),
        llm_calls=tuple(llm_calls),
    )


async def run_schedule_and_equivalents(
    inp: RiskAgentInput, *, now: datetime | None = None
) -> RiskAgentResult:
    """Run the agent and assemble the ``ScheduleRiskReport``.

    ``now`` (UTC-aware) fixes ``generated_at`` for reproducible output.
    Raises ``ScheduleDataError`` when the package schedule is missing or invalid,
    and ``OemCatalogError`` when an ``LD_EXPOSURE`` vendor needs the OEM catalog
    and it is missing or malformed.
    """
    stage = await forecast_schedule_risk(inp)
    equivalents = await find_oem_equivalents(inp, stage)
    report = ScheduleRiskReport(
        report_id=f"{inp.package_id}::schedule_risk",
        package_id=inp.package_id,
        nodes=list(stage.nodes),
        forecasts=list(stage.forecasts),
        equivalents=list(equivalents.matches),
        generated_at=now if now is not None else datetime.now(UTC),
    )
    return RiskAgentResult(
        report=report,
        schedule=stage.schedule,
        vendor_risks=stage.vendor_risks,
        unresolved_vendors=stage.unresolved_vendors,
        llm_calls=(*stage.llm_calls, *equivalents.llm_calls),
        equivalent_candidates=equivalents.candidates,
        excluded_families=equivalents.excluded,
        governing_requirements=equivalents.governing_requirements,
    )
