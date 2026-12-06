"""Reproducible offline dataset generator for AEGIS-PROCURE MCP (Spec 2).

Usage::

    uv run python data/generate_datasets.py [--output-dir DIR] [--force | --validate-only]

``main`` generates every artifact, then runs ``validate_outputs`` once and raises
``DatasetValidationError`` listing every problem found; success (artifact counts by kind) is
logged only after validation passes. ``--validate-only`` skips generation and validates an
existing output directory without writing to it.

Produces:

- ``cwicr_rates.sqlite``          grounded unit-rate database (DDC-CWICR *pattern*, derived ids)
- ``CWICR_PROVENANCE.md``         attribution / license pointer for the CWICR database
- ``oem_equivalents.json``        grounded OEM equipment-family catalog          (task 3)
- ``vendor_prequal_registry.json`` synthetic vendor prequalification fixture     (task 4)
- ``package_a_switchgear/``       Project Hyperion, Division 26 switchgear       (task 5;
                                  5.1: ``hyperion_revA.ifc`` / ``hyperion_revB.ifc``;
                                  5.2: ``Spec_Div26_262413.pdf`` / ``RFI_104_Addendum.pdf``;
                                  5.3: ``schedule_cpm.json``;
                                  5.4: ``quotes/*.pdf``, four vendor quotations)
- ``package_b_chiller_ood/``      Project Titan, Division 23 chiller (OOD)       (task 6;
                                  6.1: ``titan_revA.ifc`` / ``titan_revB.ifc``;
                                  6.2: ``Spec_Div23_236416.pdf`` / ``RFI_209_Addendum.pdf``,
                                  ``schedule_cpm.json``;
                                  6.3: ``quotes/*.pdf``, three vendor quotations)

Guarantees:

- The generator itself draws no random numbers. The only randomized step is Spec 1
  ``schedule_mc.simulate`` (used in validation), which seeds ``numpy.random.default_rng`` with
  its own fixed ``SEED``. ``SEED`` below is reserved for any future randomized generator step,
  which must use ``random.Random(SEED)``, never the global RNG or the wall clock.
- No value comes from the system clock: dates are literals (``issued_timestamp``,
  ``IFC_HEADER_TIMESTAMP``) and ReportLab renders with ``invariant=1``.
- Every id (CWICR id, vendor id, doc id, line id, IFC GUID) is a stable constant or derived
  deterministically from one. Every writer fully overwrites its file (the SQLite database is
  built in a temp file and moved into place with ``os.replace``), so a plain rerun and a
  ``--force`` rebuild give byte-identical output with no duplicate records. Byte identity holds
  for a given environment: IFC headers carry the installed IfcOpenShell version string, and
  SQLite / ReportLab output depends on their library versions (DATASET_CONTRACT.md section D).
- No network access: nothing is downloaded at generation time.
- Diagnostics go to stderr via ``logging``; stdout is left clean.
- Cross-task literals (table headers, pset names, key formats) follow ``DATASET_CONTRACT.md``
  and are defined once in SHARED SCENARIO CONSTANTS below.

CWICR database schema (``cwicr_rates.sqlite``)::

    schema_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)
    cwicr_rates(cwicr_id TEXT PRIMARY KEY, division TEXT, description TEXT, unit TEXT,
                unit_cost_usd REAL, is_source_native_id INTEGER (0/1), source_reference TEXT)

``cwicr_rates`` is a column superset of Spec 1's ``SqliteCwicrRepository.SCHEMA``, so the
unmodified ``SqliteCwicrRepository.lookup`` reads it directly.

Raw vs derived artifacts (Req 1.12; ``artifact_role``)::

    raw      generated source records a real project would hand over: the three knowledge
             bases (cwicr_rates.sqlite, oem_equivalents.json, vendor_prequal_registry.json)
             plus CWICR_PROVENANCE.md, and per package the IFC revisions, spec / RFI PDFs,
             schedule_cpm.json, and quotes/*.pdf
    derived  y_gold.json only: benchmark oracle labels computed from the scenario constants
             and the normative rules (DATASET_CONTRACT.md section J)

No derived label is written into a raw artifact. Raw artifacts contain no verdicts, price
statuses, plug amounts, landed costs, P80 values, or gate decisions. Two raw fields restate
fixed semantics rather than results: ``schedule_cpm.json`` ``notes`` restates the ``simulate``
rules, and the registry's ``conflicting_evidence`` / ``conflict_detail`` record the disagreeing
source statements as data. The only derived file, ``y_gold.json``, sits in each package
directory beside the raw records but is a separate file that no raw generator reads.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import sys
import tempfile
import uuid
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import datetime
from pathlib import Path
from typing import Any, get_args
from xml.sax.saxutils import escape as _xml_escape

import ifcopenshell
import ifcopenshell.api
import ifcopenshell.guid
import pdfplumber
from pydantic import BaseModel, Field
from reportlab.lib import colors
from reportlab.lib.pagesizes import landscape, letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.platypus import Flowable, PageBreak, Paragraph, SimpleDocTemplate, Table, TableStyle

# Spec 1 modules, used unmodified to prove generated artifacts are compatible.
# ``aegis_procure`` is an editable install in the uv env, so no sys.path change is needed.
from aegis_procure.contracts import (
    BimChangeType,
    BomScheduleNode,
    LeadTimeForecast,
    PlugCostAdjustment,
    ProvenanceCitation,
    SpecRequirement,
    SubmittalClaim,
)
from aegis_procure.ingestion.docling_parser import parse_pdf
from aegis_procure.ingestion.ifc_bridge import diff_revisions, extract_all_snapshots, load_ifc
from aegis_procure.solvers.bid_accounting import (
    CwicrRate,
    PriceStatus,
    RawVendorCell,
    SqliteCwicrRepository,
    classify_price_status,
    compute_true_landed_cost,
    convert_quantity,
    reconcile_revision_quantity,
)
from aegis_procure.solvers.compliance_z3 import evaluate_clause, normalize
from aegis_procure.solvers.precedence_graph import resolve_precedence
from aegis_procure.solvers.prequal_scorer import VendorEvidenceInput, score_vendor
from aegis_procure.solvers.schedule_mc import RiskDistribution, simulate

logger = logging.getLogger("aegis_procure.generate_datasets")

SEED = 20261205  # fixed; never derived from wall-clock
DATA_DIR = Path(__file__).resolve().parent

# =============================================================================
# SHARED SCENARIO CONSTANTS
# -----------------------------------------------------------------------------
# Stable identifiers shared by every generator (quotes, y_gold, registry, IFC).
# Later tasks add vendor ids, doc ids, line ids, IFC GUID seeds, and OEM keys
# here so all artifacts reference the same literal values.
# =============================================================================

# --- CWICR ids (derived, project-namespaced; NOT source-native DDC-CWICR codes) ---
CWICR_DIV26_FREIGHT = "AEGIS-CWICR-DIV26-001"
CWICR_DIV26_CRANE_RIGGING = "AEGIS-CWICR-DIV26-002"
CWICR_DIV26_SEISMIC_ANCHORING = "AEGIS-CWICR-DIV26-003"
CWICR_DIV26_FACTORY_WITNESS_TEST = "AEGIS-CWICR-DIV26-004"
CWICR_DIV26_ADDITIONAL_SWGR_BAY = "AEGIS-CWICR-DIV26-005"

CWICR_DIV23_GLYCOL_FILL = "AEGIS-CWICR-DIV23-001"
CWICR_DIV23_FACTORY_PERF_TEST = "AEGIS-CWICR-DIV23-002"
CWICR_DIV23_VIBRATION_ISOLATORS = "AEGIS-CWICR-DIV23-003"
CWICR_DIV23_CHILLER_RIGGING = "AEGIS-CWICR-DIV23-004"

# --- CWICR provenance metadata ---
CWICR_SCHEMA_VERSION = "1"
CWICR_SOURCE_NAME = "DDC-CWICR-pattern"
CWICR_SOURCE_URL = "https://github.com/datadrivenconstruction/OpenConstructionEstimate-DDC-CWICR"
CWICR_LICENSE_URL = f"{CWICR_SOURCE_URL}/blob/main/LICENSE"
CWICR_PROVENANCE_FILENAME = "CWICR_PROVENANCE.md"
CWICR_LICENSE_NOTE = (
    f"See {CWICR_PROVENANCE_FILENAME}. Structure patterned on DDC-CWICR ({CWICR_SOURCE_URL}); "
    f"upstream license: {CWICR_LICENSE_URL}. Ids are derived AEGIS-CWICR-* project ids and "
    "rates are project-modeled planning values, not official published CWICR data."
)
CWICR_SOURCE_REFERENCE = (
    "AEGIS project-modeled planning rate patterned on DDC-CWICR work-item structure "
    "(code/description/unit/rate/division); derived id, NOT an official or published "
    "CWICR rate or identifier."
)

# --- OEM catalog family keys (project catalog keys, NOT manufacturer part numbers / SKUs) ---
OEM_ABB_EMAX_2 = "ABB-EMAX-2"
OEM_ABB_RELIAGEAR_SG = "ABB-RELIAGEAR-SG"
OEM_EATON_MAGNUM_PXR = "EATON-MAGNUM-PXR"
OEM_EATON_POW_R_LINE_C = "EATON-POW-R-LINE-C"
OEM_SCHNEIDER_MASTERPACT_MTZ = "SCHNEIDER-MASTERPACT-MTZ"
OEM_SCHNEIDER_QED_2 = "SCHNEIDER-QED-2"
OEM_TRANE_CENTRAVAC = "TRANE-CENTRAVAC"
OEM_YORK_YK = "YORK-YK"

# --- OEM equipment categories ---
OEM_CAT_LV_SWITCHGEAR = "lv_switchgear"
OEM_CAT_LV_SWITCHBOARD = "lv_switchboard"
OEM_CAT_LV_POWER_CIRCUIT_BREAKER = "lv_power_circuit_breaker"
OEM_CAT_CENTRIFUGAL_CHILLER = "centrifugal_chiller"

# --- Package ids (equal to the package directory names) ---
PACKAGE_A_ID = "package_a_switchgear"
PACKAGE_B_ID = "package_b_chiller_ood"

# --- Vendor ids (synthetic; printed on each quote PDF cover, used by y_gold and specialists) ---
VENDOR_APEX = "VEND-APEX-001"
VENDOR_VOLTCORE = "VEND-VOLTCORE-002"
VENDOR_MERIDIAN = "VEND-MERIDIAN-003"
VENDOR_NEXUS = "VEND-NEXUS-004"
VENDOR_GLACIER = "VEND-GLACIER-101"
VENDOR_BOREAL = "VEND-BOREAL-102"
VENDOR_CASCADE = "VEND-CASCADE-103"

# --- Vendor registry doc id (ProvenanceCitation.doc_id for every registry citation) ---
VENDOR_REGISTRY_DOC_ID = "vendor_prequal_registry"

# --- Artifact filenames ---
CWICR_DB_FILENAME = "cwicr_rates.sqlite"
OEM_CATALOG_FILENAME = "oem_equivalents.json"
VENDOR_REGISTRY_FILENAME = "vendor_prequal_registry.json"
DATASET_CONTRACT_FILENAME = "DATASET_CONTRACT.md"  # hand-written, never generated
PACKAGE_A_DIRNAME = PACKAGE_A_ID
PACKAGE_B_DIRNAME = PACKAGE_B_ID

# -----------------------------------------------------------------------------
# Dataset contract literals (see data/DATASET_CONTRACT.md). Every generator and
# specialist uses these; never retype the strings.
# -----------------------------------------------------------------------------

# --- A. Requirement Schedule table (every spec / RFI / addendum PDF) ---
REQUIREMENT_SCHEDULE_HEADER: tuple[str, ...] = (
    "Clause ID",
    "Parameter",
    "Operator",
    "Required Value",
    "Unit",
    "Applies To",
    "Section",
)
SPEC_OPERATORS: tuple[str, ...] = (">=", "<=", "==", "range", "flag", "enum_in")
SPEC_AUTHORITIES: tuple[str, ...] = ("BASE_SPEC", "ADDENDUM", "RFI")
ENUM_VALUE_SEPARATOR = ";"
RANGE_SEPARATOR = ".."
FLAG_TRUE, FLAG_FALSE = "true", "false"
NO_VALUE = "-"  # unitless Unit cell, vendor-only Applies To, or no CWICR Ref

DOC_HEADER_DOC_ID = "Document ID: "
DOC_HEADER_AUTHORITY = "Authority: "
DOC_HEADER_ISSUED = "Issued: "
ISSUED_TIMESTAMP_FORMAT = "%Y-%m-%dT00:00:00Z"  # literal dates only, never the wall clock
NUMERIC_OPERATORS: tuple[str, ...] = (">=", "<=", "==", "range")


def issued_timestamp(year: int, month: int, day: int) -> str:
    """``Issued:`` header value from a literal date (never the wall clock)."""
    return datetime(year, month, day).strftime(ISSUED_TIMESTAMP_FORMAT)


def format_spec_number(value: float) -> str:
    """Required Value cell for numeric operators: plain number, no unit / separators."""
    return f"{value:g}"


# --- Parameter vocabulary (snake_case; unit lives in the Unit column / *_unit property) ---
PARAM_SYSTEM_VOLTAGE = "system_voltage"  # V
PARAM_SCCR = "sccr"  # kA
PARAM_BUSBAR_MATERIAL = "busbar_material"  # enum: Copper | Aluminum
PARAM_DUAL_FEED_ATS = "dual_feed_ats"  # flag
PARAM_COOLING_CAPACITY = "cooling_capacity"  # Tons
PARAM_CHILLED_WATER_FLOW = "chilled_water_flow"  # GPM
PARAM_FACTORY_PERFORMANCE_TEST = "factory_performance_test"  # flag
PARAM_GLYCOL_FILL = "glycol_fill"  # flag
PARAM_VIBRATION_ISOLATION = "vibration_isolation"  # flag
PARAMETER_VOCABULARY: tuple[str, ...] = (
    PARAM_SYSTEM_VOLTAGE,
    PARAM_SCCR,
    PARAM_BUSBAR_MATERIAL,
    PARAM_DUAL_FEED_ATS,
    PARAM_COOLING_CAPACITY,
    PARAM_CHILLED_WATER_FLOW,
    PARAM_FACTORY_PERFORMANCE_TEST,
    PARAM_GLYCOL_FILL,
    PARAM_VIBRATION_ISOLATION,
)
BUSBAR_COPPER = "Copper"
BUSBAR_ALUMINUM = "Aluminum"

# --- B. Bid Form table (base spec PDF) ---
BID_FORM_HEADER: tuple[str, ...] = (
    "Item Code",
    "Description",
    "Unit",
    "Quantity Basis",
    "CWICR Ref",
)
QUANTITY_BASIS_LS = "LS"

# --- C. Vendor quote PDFs ---
QUOTE_COVER_VENDOR_ID = "Vendor ID: "
QUOTE_COVER_VENDOR_NAME = "Vendor Name: "
QUOTE_COVER_PACKAGE = "Package: "
QUOTE_COVER_QUOTE_REF = "Quote Ref: "
QUOTE_COVER_LEAD_TIME = "Lead Time: "
QUOTE_LEAD_TIME_FORMAT = "{low}-{high} weeks ARO (most likely {mode})"
QUOTE_ITEM_HEADER: tuple[str, ...] = (
    "Item Code",
    "Description",
    "Qty",
    "Unit",
    "Unit Price",
    "Extended",
    "Note",
)
QUOTE_DECLARATION_HEADER: tuple[str, ...] = ("Parameter", "Declared Value", "Unit")
QUOTE_TOTAL_PREFIX = "Quote Total: "
QUOTE_FOOTNOTE_FORMAT = "Note {number}: {text}"
PRICE_INCLUDED_ZERO = "$0.00 (Included)"
PRICE_BLANK = ""
PRICE_TBD = "TBD / per site walk"
PRICE_EXCLUDED_FORMAT = "Excluded - see Note {number}"
QUOTE_COVER_QUOTE_DATE = "Quote Date: "
QUOTE_COVER_VALIDITY = "Validity: "
QUOTE_VALIDITY_FORMAT = "{days} days from quote date"
QUOTE_SYNTHETIC_DISCLOSURE = (
    "SYNTHETIC TEST FIXTURE: this quotation, vendor identity and prices are fabricated for "
    "benchmark testing."
)
QUOTE_TOTAL_TBD_SUFFIX = " (excludes items priced TBD)"
QUOTES_DIRNAME = "quotes"  # quote PDFs live in <package_dir>/quotes/
# Physical page layout of every quote PDF (one table per page).
QUOTE_PAGE_COUNT = 4
QUOTE_ITEM_TABLE_PAGE = 2  # Itemized Quote table + Quote Total line
QUOTE_DECLARATION_PAGE = 3  # Technical Compliance Declaration table
QUOTE_FOOTNOTE_PAGE = 4  # Scope Inclusions / Exclusions + Commercial Footnotes (text)

# --- C. PDF layout (every generated PDF; see DATASET_CONTRACT.md section I) ---
PDF_PAGE_SIZE: tuple[float, float] = landscape(letter)  # 792 x 612 pt
PDF_MARGIN_PT = 36.0  # 0.5 in on every side -> 720 pt usable width
PDF_FONT = "Helvetica"
PDF_FONT_BOLD = "Helvetica-Bold"
PDF_BODY_FONT_SIZE = 10.0
PDF_TABLE_FONT_SIZE = 9.0
PDF_TABLE_CELL_PADDING_PT = 4.0
PDF_GRID_LINE_WIDTH = 0.5
PDF_AUTHOR = "AEGIS-PROCURE synthetic test fixture"
PDF_CREATOR = "AEGIS-PROCURE generate_datasets.py"
# Fixed column widths (pt) per table type; each tuple sums to the 720 pt usable width.
REQUIREMENT_SCHEDULE_COL_WIDTHS: tuple[float, ...] = (100.0, 140.0, 60.0, 110.0, 50.0, 160.0, 100.0)
BID_FORM_COL_WIDTHS: tuple[float, ...] = (70.0, 300.0, 60.0, 160.0, 130.0)
QUOTE_ITEM_COL_WIDTHS: tuple[float, ...] = (60.0, 270.0, 40.0, 60.0, 130.0, 110.0, 50.0)
QUOTE_DECLARATION_COL_WIDTHS: tuple[float, ...] = (240.0, 240.0, 240.0)


def format_usd(amount: float) -> str:
    """Contract price cell form, e.g. ``$12,345.00``."""
    return f"${amount:,.2f}"


# --- D. IFC property convention ---
PSET_ELECTRICAL_RATINGS = "Pset_AegisElectricalRatings"
PSET_CHILLER_PERFORMANCE = "Pset_AegisChillerPerformance"
PSET_CHILLER_CAPACITY = "Pset_AegisChillerCapacity"
QTO_SWITCHGEAR = "Qto_AegisSwitchgearQuantities"
QTO_SECTION_COUNT = "section_count"
QTO_CHILLER = "Qto_AegisChillerQuantities"
QTO_UNIT_COUNT = "unit_count"
UNIT_PROPERTY_SUFFIX = "_unit"
# Unit strings stored in ``<parameter>_unit`` properties (section H). ``kW_th`` is a
# ``bid_accounting.convert_quantity`` unit only; ``compliance_z3.normalize`` has no kW_th.
UNIT_TONS = "Tons"
UNIT_KW_TH = "kW_th"
UNIT_GPM = "GPM"
UNIT_LPS = "L/s"
IFC_GUID_NAMESPACE = uuid.UUID("3b7c9e2a-5d41-5f8e-9a0b-ae6150c0d7a5")  # fixed literal
IFC_HEADER_TIMESTAMP = "2026-12-05T00:00:00"  # fixed literal, never the wall clock
IFC_ORIGINATING_SYSTEM = "AEGIS-PROCURE generate_datasets.py"
IFC_SOURCE_TYPE = "ifc_bim"


def unit_property_name(parameter: str) -> str:
    """Sibling pset property holding a parameter's unit, e.g. ``sccr_unit``."""
    return f"{parameter}{UNIT_PROPERTY_SUFFIX}"


def stable_ifc_guid(key: str) -> str:
    """Deterministic 22-char IFC GlobalId for a stable semantic key."""
    return ifcopenshell.guid.compress(uuid.uuid5(IFC_GUID_NAMESPACE, key).hex)


def ifc_element_key(package_id: str, ifc_class: str, name: str) -> str:
    return f"{package_id}:{ifc_class}:{name}"


# --- E. Canonical keys ---
CANONICAL_KEY_SEPARATOR = "::"


def clause_result_key(subject_id: str, clause_id: str) -> str:
    """``ClauseAuditResult.requirement_id``; subject_id = vendor_id or ifc_guid."""
    return f"{subject_id}{CANONICAL_KEY_SEPARATOR}{clause_id}"


def forecast_node_key(vendor_id: str, cpm_node_id: str) -> str:
    """``LeadTimeForecast.node_id`` for one vendor's run of the schedule graph."""
    return f"{vendor_id}{CANONICAL_KEY_SEPARATOR}{cpm_node_id}"


# --- Package A: Project Hyperion BIM (task 5.1) ---
PKG_A_IFC_REV_A_FILENAME = "hyperion_revA.ifc"
PKG_A_IFC_REV_B_FILENAME = "hyperion_revB.ifc"
PKG_A_IFC_REV_A_DOC_ID = "hyperion_revA"
PKG_A_IFC_REV_B_DOC_ID = "hyperion_revB"
PKG_A_PROJECT_NAME = "Project Hyperion"
PKG_A_SITE_NAME = "Hyperion Site"
PKG_A_BUILDING_NAME = "Hyperion Data Hall 1"
PKG_A_STOREY_NAME = "Level 2"
PKG_A_ROOM_2A = "Electrical Room 2A"
PKG_A_ROOM_2B = "Electrical Room 2B"
PKG_A_BOARD_CLASS = "IfcElectricDistributionBoard"
PKG_A_SWGR_1 = "SWGR-MSB-1"
PKG_A_SWGR_2 = "SWGR-MSB-2"
PKG_A_SWGR_3 = "SWGR-MSB-3"
PKG_A_SYSTEM_VOLTAGE_V = 480.0
PKG_A_REV_A_SCCR_KA = 65.0
PKG_A_REV_B_SCCR_KA = 100.0
PKG_A_BUSBAR_MATERIAL = BUSBAR_COPPER
PKG_A_SECTIONS_PER_BOARD = 5
PKG_A_GUID_SWGR_1 = stable_ifc_guid(ifc_element_key(PACKAGE_A_ID, PKG_A_BOARD_CLASS, PKG_A_SWGR_1))
PKG_A_GUID_SWGR_2 = stable_ifc_guid(ifc_element_key(PACKAGE_A_ID, PKG_A_BOARD_CLASS, PKG_A_SWGR_2))
PKG_A_GUID_SWGR_3 = stable_ifc_guid(ifc_element_key(PACKAGE_A_ID, PKG_A_BOARD_CLASS, PKG_A_SWGR_3))
PKG_A_GUID_ROOM_2A = stable_ifc_guid(ifc_element_key(PACKAGE_A_ID, "IfcSpace", PKG_A_ROOM_2A))
PKG_A_GUID_ROOM_2B = stable_ifc_guid(ifc_element_key(PACKAGE_A_ID, "IfcSpace", PKG_A_ROOM_2B))

# --- Package B: Project Titan BIM (task 6.1; DATASET_CONTRACT.md sections D and H) ---
# 2,000-ton plant = N=2 duty chillers x 1,000 tons (Rev A); Rev B adds standby CH-3 (N+1),
# which is planted WITHOUT Pset_AegisChillerCapacity (never a 0 or placeholder value).
PKG_B_IFC_REV_A_FILENAME = "titan_revA.ifc"
PKG_B_IFC_REV_B_FILENAME = "titan_revB.ifc"
PKG_B_IFC_REV_A_DOC_ID = "titan_revA"
PKG_B_IFC_REV_B_DOC_ID = "titan_revB"
PKG_B_PROJECT_NAME = "Project Titan"
PKG_B_SITE_NAME = "Titan Site"
PKG_B_BUILDING_NAME = "Titan Central Utility Plant"
PKG_B_STOREY_NAME = "Level 1"
PKG_B_ROOM_CHILLER_HALL = "Chiller Hall CH-1"
PKG_B_CHILLER_CLASS = "IfcChiller"
PKG_B_CH_1 = "CH-1"
PKG_B_CH_2 = "CH-2"
PKG_B_CH_3 = "CH-3"  # Rev B standby (N+1); the planted missing-capacity chiller
PKG_B_PLANT_CAPACITY_TONS = 2000.0  # N=2 duty chillers
PKG_B_CHILLER_CAPACITY_TONS = 1000.0  # per duty chiller
PKG_B_CHILLER_FLOW_GPM = 2400.0  # per chiller evaporator flow
# Literal stored values (unit challenge). CH-2 is the same 1,000-ton / 2,400-GPM machine
# expressed in kW_th and L/s: 1000 x 3.5168 = 3516.8 kW_th (exact in decimal) and
# 2400 x 0.0630902 = 151.41648 L/s, stored rounded to 151.42 L/s (= 2400.0558 GPM).
PKG_B_CH1_CAPACITY = (PKG_B_CHILLER_CAPACITY_TONS, UNIT_TONS)
PKG_B_CH1_FLOW = (PKG_B_CHILLER_FLOW_GPM, UNIT_GPM)
PKG_B_CH2_CAPACITY = (3516.8, UNIT_KW_TH)
PKG_B_CH2_FLOW = (151.42, UNIT_LPS)
PKG_B_CH3_FLOW = (PKG_B_CHILLER_FLOW_GPM, UNIT_GPM)
PKG_B_UNITS_PER_CHILLER = 1  # Qto_AegisChillerQuantities.unit_count (informational)
PKG_B_GUID_CH_1 = stable_ifc_guid(ifc_element_key(PACKAGE_B_ID, PKG_B_CHILLER_CLASS, PKG_B_CH_1))
PKG_B_GUID_CH_2 = stable_ifc_guid(ifc_element_key(PACKAGE_B_ID, PKG_B_CHILLER_CLASS, PKG_B_CH_2))
PKG_B_GUID_CH_3 = stable_ifc_guid(ifc_element_key(PACKAGE_B_ID, PKG_B_CHILLER_CLASS, PKG_B_CH_3))
PKG_B_GUID_CHILLER_HALL = stable_ifc_guid(
    ifc_element_key(PACKAGE_B_ID, "IfcSpace", PKG_B_ROOM_CHILLER_HALL)
)

# --- Package A: Project Hyperion documents (task 5.2) ---
PKG_A_SPEC_FILENAME = "Spec_Div26_262413.pdf"
PKG_A_SPEC_DOC_ID = "Spec_Div26_262413"
PKG_A_SPEC_AUTHORITY = "BASE_SPEC"
PKG_A_SPEC_ISSUED = issued_timestamp(2026, 1, 15)
PKG_A_RFI_FILENAME = "RFI_104_Addendum.pdf"
PKG_A_RFI_DOC_ID = "RFI_104_Addendum"
PKG_A_RFI_AUTHORITY = "RFI"
PKG_A_RFI_ISSUED = issued_timestamp(2026, 3, 2)

PKG_A_SPEC_BASE_SCCR_KA = 65.0  # base spec minimum (superseded by RFI 104)
PKG_A_RFI_SCCR_KA = 100.0  # RFI 104 minimum

# Clause IDs (Requirement Schedule). RFI-104-R1 overrides 26-2413-2.2.B (same Parameter).
PKG_A_CLAUSE_SYSTEM_VOLTAGE = "26-2413-2.2.A"
PKG_A_CLAUSE_SCCR_BASE = "26-2413-2.2.B"
PKG_A_CLAUSE_BUSBAR_MATERIAL = "26-2413-2.3.A"
PKG_A_CLAUSE_SCCR_RFI = "RFI-104-R1"
PKG_A_CLAUSE_DUAL_FEED_ATS = "RFI-104-R2"

# Bid Form item codes (QuoteLineItem.line_id). A-01..A-07 on the base spec Bid Form;
# A-08 on the RFI 104 Bid Form Addition.
PKG_A_ITEM_SWGR_SECTION = "A-01"
PKG_A_ITEM_BUSWAY_TAP_BOX = "A-02"
PKG_A_ITEM_SPARE_FUSES = "A-03"
PKG_A_ITEM_SEISMIC_ANCHORING = "A-04"
PKG_A_ITEM_FREIGHT = "A-05"
PKG_A_ITEM_CRANE_RIGGING = "A-06"
PKG_A_ITEM_FWT = "A-07"
PKG_A_ITEM_DUAL_FEED_ATS = "A-08"

# Physical page numbers (1-based) of each table / cited section; checked by validation.
PKG_A_SPEC_PAGE_COUNT = 5
PKG_A_SPEC_REQ_SCHEDULE_PAGE = 4
PKG_A_SPEC_BID_FORM_PAGE = 5
PKG_A_RFI_PAGE_COUNT = 3
PKG_A_RFI_REQ_SCHEDULE_PAGE = 2
PKG_A_RFI_BID_FORM_PAGE = 3
PKG_A_SPEC_SECTION_PAGES: dict[str, int] = {
    "1.3": 1,
    "2.2.A": 2,
    "2.2.B": 2,
    "2.3.A": 2,
    "2.4.A": 2,
}

# --- Package A: Project Hyperion schedule (task 5.3; DATASET_CONTRACT.md section F) ---
# All week values are ABSOLUTE week numbers from award (week 0). Spec 1 ``simulate`` sets
# node completion = max(own sample, dependency completions); durations never add along edges.
PKG_A_SCHEDULE_FILENAME = "schedule_cpm.json"
PKG_A_AWARD_WEEK = 0
PKG_A_LD_PER_DAY_USD = 75_000.0
PKG_A_NODE_SWGR_DELIVERY = "SWGR-DELIVERY"  # vendor-furnished; per-vendor distribution
PKG_A_NODE_OFCI_XFMR = "OFCI-XFMR"  # owner-furnished utility service transformer
PKG_A_NODE_OFCI_UPS = "OFCI-UPS"  # owner-furnished UPS modules (feeds M-16 only)
PKG_A_NODE_M14 = "M-14"  # zero-float LD milestone
PKG_A_NODE_M16 = "M-16"  # downstream milestone NOT fed by switchgear (localization check)
PKG_A_M14_NAME = "M-14 Energization"
PKG_A_M14_TARGET_WEEK = 42.0
PKG_A_M16_NAME = "M-16 UPS Commissioning"
PKG_A_M16_TARGET_WEEK = 50.0
PKG_A_SWGR_NEED_BY_WEEK = PKG_A_M14_TARGET_WEEK  # planned switchgear delivery need-by week
PKG_A_OFCI_XFMR_PLAN_WEEK = 36.0
PKG_A_OFCI_UPS_PLAN_WEEK = 44.0
PKG_A_RISK_XFMR = "Utility transformer allocation backlog"
PKG_A_RISK_UPS = "UPS battery module supply constraint"
VENDOR_LEAD_TIME_RISK_DRIVER = "Vendor quoted lead time"
VENDOR_LEAD_TIME_DISTRIBUTION_KIND = "triangular"

# Quote-cover lead times, weeks ARO: vendor_id -> (low, mode, high). Single source of truth
# for the quote PDFs (task 5.4, ``QUOTE_LEAD_TIME_FORMAT``) and the SWGR-DELIVERY
# RiskDistribution a specialist builds per vendor (values taken literally, no arithmetic).
PKG_A_VENDOR_LEAD_TIMES: dict[str, tuple[int, int, int]] = {
    VENDOR_APEX: (34, 37, 40),
    VENDOR_VOLTCORE: (30, 33, 36),
    VENDOR_MERIDIAN: (48, 52, 56),
    VENDOR_NEXUS: (36, 39, 42),
}

# --- Package B: Project Titan documents (task 6.2; DATASET_CONTRACT.md sections A and B) ---
PKG_B_SPEC_FILENAME = "Spec_Div23_236416.pdf"
PKG_B_SPEC_DOC_ID = "Spec_Div23_236416"
PKG_B_SPEC_AUTHORITY = "BASE_SPEC"
PKG_B_SPEC_ISSUED = issued_timestamp(2026, 2, 10)
PKG_B_RFI_FILENAME = "RFI_209_Addendum.pdf"
PKG_B_RFI_DOC_ID = "RFI_209_Addendum"
PKG_B_RFI_AUTHORITY = "RFI"
PKG_B_RFI_ISSUED = issued_timestamp(2026, 4, 8)

PKG_B_SPEC_BASE_FLOW_GPM = 2200.0  # base spec minimum per chiller (superseded by RFI 209)
PKG_B_RFI_FLOW_GPM = 2400.0  # RFI 209 minimum per chiller

# Clause IDs (Requirement Schedule). RFI-209-R1 overrides 23-6416-2.2.B (same Parameter).
PKG_B_CLAUSE_COOLING_CAPACITY = "23-6416-2.2.A"
PKG_B_CLAUSE_FLOW_BASE = "23-6416-2.2.B"
PKG_B_CLAUSE_FACTORY_PERF_TEST = "23-6416-2.5.A"
PKG_B_CLAUSE_GLYCOL_FILL = "23-6416-2.3.A"
PKG_B_CLAUSE_VIBRATION_ISOLATION = "23-6416-2.4.A"
PKG_B_CLAUSE_FLOW_RFI = "RFI-209-R1"

# Bid Form item codes (QuoteLineItem.line_id), all on the base spec Bid Form.
PKG_B_ITEM_CHILLER = "B-01"
PKG_B_ITEM_GLYCOL_FILL = "B-02"
PKG_B_ITEM_FACTORY_PERF_TEST = "B-03"
PKG_B_ITEM_VIBRATION_ISOLATORS = "B-04"
PKG_B_ITEM_RIGGING = "B-05"
PKG_B_ITEM_STARTUP = "B-06"

# Physical page numbers (1-based) of each table / cited section; checked by validation.
PKG_B_SPEC_PAGE_COUNT = 5
PKG_B_SPEC_REQ_SCHEDULE_PAGE = 4
PKG_B_SPEC_BID_FORM_PAGE = 5
PKG_B_RFI_PAGE_COUNT = 2
PKG_B_RFI_REQ_SCHEDULE_PAGE = 2
PKG_B_SPEC_SECTION_PAGES: dict[str, int] = {
    "1.1": 1,
    "1.3": 1,
    "2.2.A": 2,
    "2.2.B": 2,
    "2.3.A": 2,
    "2.4.A": 2,
    "2.5.A": 2,
}

# --- Package B: Project Titan schedule (task 6.2; DATASET_CONTRACT.md section F) ---
PKG_B_SCHEDULE_FILENAME = "schedule_cpm.json"
PKG_B_AWARD_WEEK = 0
PKG_B_LD_PER_DAY_USD = 40_000.0
PKG_B_NODE_CH_DELIVERY = "CH-DELIVERY"  # vendor-furnished; per-vendor distribution
PKG_B_NODE_OFCI_CT = "OFCI-CT"  # owner-furnished cooling towers (feeds M-22)
PKG_B_NODE_OFCI_BAS = "OFCI-BAS"  # owner-furnished BAS network controllers (feeds M-24 only)
PKG_B_NODE_M22 = "M-22"  # zero-float LD milestone
PKG_B_NODE_M24 = "M-24"  # downstream milestone NOT fed by the chillers (localization check)
PKG_B_M22_NAME = "M-22 Chilled Water Plant Ready"
PKG_B_M22_TARGET_WEEK = 44.0
PKG_B_M24_NAME = "M-24 BAS Network Commissioning"
PKG_B_M24_TARGET_WEEK = 52.0
PKG_B_CH_NEED_BY_WEEK = PKG_B_M22_TARGET_WEEK  # planned chiller delivery need-by week
PKG_B_OFCI_CT_PLAN_WEEK = 40.0
PKG_B_OFCI_BAS_PLAN_WEEK = 46.0
PKG_B_RISK_CT = "Cooling tower fabrication backlog"
PKG_B_RISK_BAS = "BAS controller semiconductor allocation"

# Quote-cover lead times, weeks ARO: vendor_id -> (low, mode, high). Single source of truth
# for the Package B quote PDFs (task 6.3) and the CH-DELIVERY RiskDistribution.
PKG_B_VENDOR_LEAD_TIMES: dict[str, tuple[int, int, int]] = {
    VENDOR_GLACIER: (34, 38, 42),
    VENDOR_BOREAL: (38, 42, 46),
    VENDOR_CASCADE: (44, 50, 58),
}

# =============================================================================
# Local (non-contract) models
# =============================================================================


class DatasetValidationError(RuntimeError):
    """Raised when a generated artifact fails its post-generation validation."""


class GenerationReport(BaseModel):
    """Summary of one generator run (local model, never crosses the MCP boundary)."""

    output_dir: str
    artifacts_written: list[str] = Field(default_factory=list)
    artifacts_validated: list[str] = Field(default_factory=list)
    artifact_counts: dict[str, int] = Field(default_factory=dict)  # by kind: IFC, PDF, ...
    artifact_roles: dict[str, str] = Field(default_factory=dict)  # rel path -> raw | derived
    artifact_sha1: dict[str, str] = Field(default_factory=dict)  # rel path -> SHA-1 hex
    validation_failures: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class RequirementRow:
    """One Requirement Schedule row (DATASET_CONTRACT.md section A); cells are literal text."""

    clause_id: str
    parameter: str
    operator: str
    required_value: str
    unit: str
    applies_to: str
    section: str

    def cells(self) -> tuple[str, ...]:
        """Cells in ``REQUIREMENT_SCHEDULE_HEADER`` order."""
        return (
            self.clause_id,
            self.parameter,
            self.operator,
            self.required_value,
            self.unit,
            self.applies_to,
            self.section,
        )


@dataclass(frozen=True)
class BidFormRow:
    """One Bid Form row (DATASET_CONTRACT.md section B); cells are literal text."""

    item_code: str
    description: str
    unit: str
    quantity_basis: str
    cwicr_ref: str

    def cells(self) -> tuple[str, ...]:
        """Cells in ``BID_FORM_HEADER`` order."""
        return (self.item_code, self.description, self.unit, self.quantity_basis, self.cwicr_ref)


@dataclass(frozen=True)
class PdfTableExpectation:
    """A table a generated PDF must expose through ``parse_pdf`` (used by validation)."""

    label: str
    page_no: int  # 1-based physical page holding the header row and these rows
    header: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class SpecDocument:
    """One spec-type PDF (base spec / RFI / addendum) of a package (contract sections A, B, I).

    ``build_pages`` returns the logical pages for ``render_pdf``; the Requirement Schedule and
    optional Bid Form (Addition) rows are the single source of truth for both rendering and
    validation. ``page_substrings`` lists text each physical page must contain.
    """

    filename: str
    doc_id: str
    authority: str
    issued: str
    title: str  # PDF metadata title
    page_count: int
    build_pages: Callable[[], list[list[Flowable]]]
    requirements: tuple[RequirementRow, ...]
    requirement_page: int
    bid_form: tuple[BidFormRow, ...] = ()
    bid_form_page: int | None = None
    bid_form_label: str = "Bid Form"
    page_substrings: dict[int, tuple[str, ...]] = dataclass_field(default_factory=dict)


@dataclass(frozen=True)
class CwicrRateRow:
    cwicr_id: str
    division: str
    description: str
    unit: str
    unit_cost_usd: float


# =============================================================================
# CWICR unit-rate database
# =============================================================================

# Planning-level rates (USD, round values). Modeled for this project; not published rates.
CWICR_RATES: tuple[CwicrRateRow, ...] = (
    # Division 26 - low-voltage switchgear
    CwicrRateRow(
        CWICR_DIV26_FREIGHT,
        "26",
        "Freight and delivery of LV switchgear lineup to site",
        "LS",
        18_500.0,
    ),
    CwicrRateRow(
        CWICR_DIV26_CRANE_RIGGING,
        "26",
        "Crane rigging and setting of LV switchgear sections",
        "LS",
        24_000.0,
    ),
    CwicrRateRow(
        CWICR_DIV26_SEISMIC_ANCHORING,
        "26",
        "Seismic anchoring of LV switchgear, per section",
        "section",
        3_200.0,
    ),
    CwicrRateRow(
        CWICR_DIV26_FACTORY_WITNESS_TEST,
        "26",
        "Factory witness testing (FWT) of LV switchgear lineup",
        "LS",
        15_000.0,
    ),
    CwicrRateRow(
        CWICR_DIV26_ADDITIONAL_SWGR_BAY,
        "26",
        "Additional LV switchgear section (bay), furnished",
        "section",
        185_000.0,
    ),
    # Division 23 - centrifugal chiller plant
    CwicrRateRow(
        CWICR_DIV23_GLYCOL_FILL,
        "23",
        "Chiller loop propylene glycol fill and concentration test",
        "LS",
        22_000.0,
    ),
    CwicrRateRow(
        CWICR_DIV23_FACTORY_PERF_TEST,
        "23",
        "Chiller factory performance testing (witnessed)",
        "LS",
        35_000.0,
    ),
    CwicrRateRow(
        CWICR_DIV23_VIBRATION_ISOLATORS,
        "23",
        "Chiller vibration isolators, spring type, per chiller set",
        "set",
        9_500.0,
    ),
    CwicrRateRow(
        CWICR_DIV23_CHILLER_RIGGING,
        "23",
        "Chiller rigging and setting, crane and crew",
        "LS",
        42_000.0,
    ),
)

_CWICR_DDL = (
    "DROP TABLE IF EXISTS schema_meta",
    "DROP TABLE IF EXISTS cwicr_rates",
    "CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE cwicr_rates ("
    "cwicr_id TEXT PRIMARY KEY, "
    "division TEXT NOT NULL, "
    "description TEXT NOT NULL, "
    "unit TEXT NOT NULL, "
    "unit_cost_usd REAL NOT NULL, "
    "is_source_native_id INTEGER NOT NULL CHECK (is_source_native_id IN (0,1)), "
    "source_reference TEXT NOT NULL)",
)


def generate_cwicr_db(db_path: Path) -> None:
    """Write ``schema_meta`` and ``cwicr_rates`` to ``db_path``.

    The database is always built from scratch in a temporary file in the same directory and
    then atomically moved over ``db_path`` (``os.replace``). Every run, forced or not,
    therefore yields the same bytes: an in-place rewrite would bump SQLite's file-header change
    counters and drift the bytes. Rows are inserted in sorted ``cwicr_id`` order for a
    deterministic layout, and readers never see a half-written database.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    meta = (
        ("schema_version", CWICR_SCHEMA_VERSION),
        ("source_name", CWICR_SOURCE_NAME),
        ("source_url", CWICR_SOURCE_URL),
        ("license_note", CWICR_LICENSE_NOTE),
    )
    rows = sorted(CWICR_RATES, key=lambda r: r.cwicr_id)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{db_path.name}.", suffix=".tmp", dir=db_path.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        tmp_path.unlink()  # sqlite must create a fresh file, not open an empty one
        with closing(sqlite3.connect(tmp_path)) as conn, conn:
            for stmt in _CWICR_DDL:
                conn.execute(stmt)
            conn.executemany("INSERT INTO schema_meta (key, value) VALUES (?, ?)", meta)
            conn.executemany(
                "INSERT INTO cwicr_rates (cwicr_id, division, description, unit, "
                "unit_cost_usd, is_source_native_id, source_reference) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        r.cwicr_id,
                        r.division,
                        r.description,
                        r.unit,
                        r.unit_cost_usd,
                        0,  # derived project id, never source-native
                        CWICR_SOURCE_REFERENCE,
                    )
                    for r in rows
                ],
            )
        os.replace(tmp_path, db_path)
    finally:
        tmp_path.unlink(missing_ok=True)
        Path(f"{tmp_path}-journal").unlink(missing_ok=True)
    logger.info("wrote %s (%d rates)", db_path, len(rows))


CWICR_UNKNOWN_ID_PROBE = "AEGIS-CWICR-DOES-NOT-EXIST"
_CWICR_REQUIRED_META_KEYS = ("schema_version", "source_name", "source_url", "license_note")


def validate_cwicr_db(db_path: Path) -> list[str]:
    """Check ``db_path`` through Spec 1's unmodified ``SqliteCwicrRepository.lookup``.

    Returns human-readable problems; an empty list means the database is valid.
    The Req 2.10 cross-check (every Bid Form CWICR Ref and every ``y_gold`` plug resolves
    here) lives in ``validate_cwicr_references``, which needs the package artifacts.
    """
    problems: list[str] = []
    repo = SqliteCwicrRepository(db_path)

    for row in CWICR_RATES:
        rate = repo.lookup(row.cwicr_id)
        if not isinstance(rate, CwicrRate):
            problems.append(f"lookup({row.cwicr_id!r}) returned {rate!r}, expected a CwicrRate")
            continue
        if rate.cwicr_id != row.cwicr_id:
            problems.append(f"lookup({row.cwicr_id!r}) returned cwicr_id {rate.cwicr_id!r}")
        if rate.unit != row.unit:
            problems.append(f"{row.cwicr_id}: unit {rate.unit!r} != expected {row.unit!r}")
        if rate.unit_cost_usd != row.unit_cost_usd:
            problems.append(
                f"{row.cwicr_id}: unit_cost_usd {rate.unit_cost_usd} != "
                f"expected {row.unit_cost_usd}"
            )

    unknown = repo.lookup(CWICR_UNKNOWN_ID_PROBE)
    if unknown is not None:
        problems.append(f"lookup({CWICR_UNKNOWN_ID_PROBE!r}) returned {unknown!r}, expected None")

    with closing(sqlite3.connect(db_path)) as conn:
        try:
            meta = dict(conn.execute("SELECT key, value FROM schema_meta").fetchall())
        except sqlite3.OperationalError as exc:
            problems.append(f"schema_meta unreadable: {exc}")
            meta = {}
        for key in _CWICR_REQUIRED_META_KEYS:
            if not meta.get(key):
                problems.append(f"schema_meta missing or empty key {key!r}")
        try:
            native = conn.execute(
                "SELECT cwicr_id FROM cwicr_rates WHERE is_source_native_id != 0"
            ).fetchall()
        except sqlite3.OperationalError as exc:
            problems.append(f"cwicr_rates.is_source_native_id unreadable: {exc}")
            native = []
        for (cwicr_id,) in native:
            problems.append(f"{cwicr_id}: is_source_native_id must be 0 (derived id)")

    return problems


CWICR_PROVENANCE_TEXT = f"""# CWICR Unit-Rate Database Provenance

`cwicr_rates.sqlite` is generated by `data/generate_datasets.py`.

- **Structure source:** the table layout (work-item code, description, unit, rate, division)
  is patterned on the public DDC-CWICR dataset by Data Driven Construction:
  {CWICR_SOURCE_URL}
- **Upstream license:** see the repository's LICENSE file: {CWICR_LICENSE_URL}
- **No upstream data is copied or downloaded.** The generator runs fully offline.
- **Identifiers are derived.** Every `cwicr_id` uses the project namespace
  `AEGIS-CWICR-DIV{{23|26}}-NNN` and is stored with `is_source_native_id = 0`. These are not
  official DDC-CWICR codes.
- **Rates are modeled.** Every `unit_cost_usd` is a round, project-modeled planning value for
  benchmark plug costs. None is an officially published CWICR rate.
"""


def generate_cwicr_provenance_note(path: Path) -> None:
    """Write the CWICR attribution / license note (deterministic content, overwritten)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(CWICR_PROVENANCE_TEXT, encoding="utf-8")
    logger.info("wrote %s", path)


# =============================================================================
# OEM equivalents catalog
# -----------------------------------------------------------------------------
# Hand-authored from manufacturer-published pages/documents (cited per entry).
# Rule: a value appears in ``attributes`` (and its key in ``verified_attributes``)
# only if it was confirmed from the cited manufacturer source. Anything not
# confirmed is listed in ``unverified_attributes`` and has NO value.
# ``match_type`` is computed at runtime per requirement (see
# ``match_type_definitions``); it is not stored as a blanket per-entry claim.
# =============================================================================

_SOURCE_PAGE_VERSION = "manufacturer web page; content as confirmed during Spec 2 task 3.1"


def _ref(title: str, url: str | None, publisher: str, accessed_or_version: str) -> dict[str, Any]:
    return {
        "accessed_or_version": accessed_or_version,
        "publisher": publisher,
        "title": title,
        "url": url,
    }


def _crit(
    attribute: str, operator: str, requirement_parameter: str, unit: str | None = None
) -> dict[str, Any]:
    return {
        "attribute": attribute,
        "operator": operator,
        "requirement_parameter": requirement_parameter,
        "unit": unit,
    }


_CATEGORY_CRITERION = _crit("category", "==", "equipment_category")

_ABB_EMAX2_PAGE = _ref(
    "SACE Emax 2",
    "https://www.abb.com/global/en/areas/electrification/low-voltage/circuit-breakers/"
    "air-circuit-breakers/emax2",
    "ABB",
    _SOURCE_PAGE_VERSION,
)
_ABB_EMAX2_UL_OVERVIEW = _ref(
    "SACE Emax 2 power circuit breakers for UL 1066 - overview",
    "https://library.e.abb.com/public/0da9701989f8327185257dac00797b69/Emax2OverviewPanorama.pdf",
    "ABB",
    "manufacturer overview document (PDF)",
)
_ABB_RELIAGEAR_SG_PAGE = _ref(
    "ReliaGear Low Voltage SG switchgear",
    "https://electrification.us.abb.com/products/switchgear/reliagear-lv-sg-switchgear",
    "ABB Electrification U.S.",
    _SOURCE_PAGE_VERSION,
)
_EATON_MAGNUM_PXR_PAGE = _ref(
    "Magnum PXR low-voltage switchgear",
    "https://www.eaton.com/us/en-us/catalog/low-voltage-power-distribution-controls-systems/"
    "magnum-pxr-low-voltage-switchgear.html",
    "Eaton",
    _SOURCE_PAGE_VERSION,
)
_EATON_MAGNUM_PXR_FRONT_ACCESS_PAGE = _ref(
    "Front-access Magnum PXR low-voltage switchgear",
    "https://www.eaton.com/ca/en-gb/catalog/low-voltage-power-distribution-controls-systems/"
    "front-access-magnum-pxr-low-voltage-switchgear.html",
    "Eaton",
    _SOURCE_PAGE_VERSION,
)
_EATON_POW_R_LINE_C_PAGE = _ref(
    "Pow-R-Line C general purpose distribution switchboard overview",
    "https://www.eaton.com/us/en-us/catalog/low-voltage-power-distribution-controls-systems/"
    "pow-r-line-c-switchboards.html",
    "Eaton",
    _SOURCE_PAGE_VERSION,
)
_SE_MTZ_RANGE_PAGE = _ref(
    "MasterPacT MTZ Circuit Breakers - UL/ANSI",
    "https://www.se.com/us/en/product-range/65745-masterpact-mtz-circuit-breakers-ul-ansi/",
    "Schneider Electric",
    _SOURCE_PAGE_VERSION,
)
_SE_MTZ_EXPLORE_PAGE = _ref(
    "MasterPact MTZ Circuit Breakers",
    "https://www.se.com/us/en/work/products/explore/masterpact-mtz/",
    "Schneider Electric",
    _SOURCE_PAGE_VERSION,
)
_SE_QED2_ONE_PAGER = _ref(
    "Square D QED-2 switchboard one-pager (Key ratings)",
    "https://download.se.com/files?amp&p_Doc_Ref=ML_Product_QED-2_One_Pager",
    "Schneider Electric",
    "manufacturer document ML_Product_QED-2_One_Pager (PDF)",
)
_SE_QED2_DIGEST = _ref(
    "Schneider Electric Digest Plus - QED-2 low voltage switchboards",
    "https://productinfo.se.com/nadigest/5c51d645347bdf0001f1f280/Master/"
    "17711_MAIN%20(bookmap)_0000065704.xml/$/_17711002_57266",
    "Schneider Electric",
    "Digest Plus online catalog section",
)
_TRANE_CENTRAVAC_NA_PAGE = _ref(
    "CenTraVac Water-Cooled Centrifugal Chillers (North America - Canada)",
    "https://www.trane.com/commercial/north-america/canada/en/products-systems/chillers/"
    "water-cooled-chillers/centrifugal-liquid-cooled-chillers.html",
    "Trane",
    _SOURCE_PAGE_VERSION,
)
_TRANE_CENTRAVAC_APAC_PAGE = _ref(
    "Water-Cooled Centrifugal Chillers (Asia Pacific - Philippines)",
    "https://www.trane.com/commercial/asia-pacific/ph/en/products-systems/chillers/"
    "water-cooled-centrifugal-chillers2.html",
    "Trane",
    _SOURCE_PAGE_VERSION,
)
_JCI_YK_STYLE_G_EG = _ref(
    "YK Style G Centrifugal Liquid Chiller Engineering Guide (Form 160.75-EG1)",
    "https://docs.johnsoncontrols.com/chillers/api/khub/documents/xtvt31Ap7Ykiyu4GFigbrQ/content",
    "Johnson Controls",
    "Form 160.75-EG1 (1121)",
)
_JCI_YK_STYLE_H_OPS = _ref(
    "Model YK Style H, with R-134a, R-513A, or R-1234ze Refrigerant Operations Guide "
    "(Form 160.76-O1)",
    "https://docs.johnsoncontrols.com/chillers/api/khub/documents/ptFrwCR8vKfS2WmvR73ZqA/content",
    "Johnson Controls",
    "Form 160.76-O1 (425)",
)

_SWITCHGEAR_SCOPE = (
    "Assembled, metal-enclosed low-voltage drawout power-circuit-breaker switchgear lineup "
    "(e.g. a 480 V main switchgear lineup). Candidate equivalent only for requirements whose "
    "equipment_category is lv_switchgear. Not an equivalent for a switchboard or for a single "
    "component breaker."
)
_SWITCHBOARD_SCOPE = (
    "Assembled low-voltage distribution switchboard. A switchboard is a different equipment "
    "class from metal-enclosed drawout power-circuit-breaker switchgear, so it is a candidate "
    "equivalent only for requirements whose equipment_category is lv_switchboard, never for an "
    "lv_switchgear lineup."
)
_BREAKER_SCOPE = (
    "Component level: an alternate main or feeder low-voltage power circuit breaker (air "
    "circuit breaker) inside an assembly. NOT an equivalent for an assembled switchgear lineup "
    "or switchboard; an assembly's short-circuit rating belongs to the tested assembly, not to "
    "a breaker family alone."
)
_CHILLER_SCOPE = (
    "Water-cooled centrifugal chiller unit (e.g. a ~2,000-ton chiller in a central plant). "
    "Candidate equivalent only for requirements whose equipment_category is "
    "centrifugal_chiller. Capacity is a family range; a specific selection still needs a "
    "manufacturer rating at the project's design conditions."
)
_MATCH_BASIS_STANDARD = (
    "Evaluate every compatibility criterion whose requirement_parameter the requirement "
    "supplies. EXACT_MATCH only if the requirement names this manufacturer and product family. "
    "ACCEPTABLE_EQUIVALENT only if the category criterion and at least one technical criterion "
    "are evaluated and all evaluated criteria pass on verified attributes. If any applicable "
    "criterion references an unverified attribute, the result is MANUAL_CHECK. If a criterion "
    "fails on a verified attribute, this family is not a candidate."
)

OEM_FAMILIES: tuple[dict[str, Any], ...] = (
    {
        "oem_sku": OEM_ABB_EMAX_2,
        "manufacturer": "ABB",
        "product_family": "SACE Emax 2 air circuit breakers (UL 1066 / ANSI)",
        "category": OEM_CAT_LV_POWER_CIRCUIT_BREAKER,
        "attributes": {
            "frame_current_max_a": 6000,
            "frame_current_min_a": 400,
            "frame_size_count": 4,
            "listing_standard": "UL 1066",
            "max_interrupting_rating_ka_at_480v": 100,
        },
        "unverified_attributes": ["max_voltage_vac"],
        "attribute_sources": {"listing_standard": _ABB_EMAX2_UL_OVERVIEW},
        "public_reference": _ABB_EMAX2_PAGE,
        "reference_note": (
            "Frame count, 400-6000 A range and up to 100 kA at 480 V are from ABB's Emax 2 page; "
            "the UL 1066 listing is from ABB's Emax 2 UL overview document. Maximum rated "
            "voltage was not confirmed."
        ),
        "compatibility_criteria": [
            _CATEGORY_CRITERION,
            _crit("frame_current_max_a", ">=", "breaker_frame_current_a", "A"),
            _crit("max_interrupting_rating_ka_at_480v", ">=", "interrupting_rating_ka", "kA"),
            _crit("max_voltage_vac", ">=", "system_voltage_v", "V"),
        ],
        "equivalence_scope": _BREAKER_SCOPE,
        "match_basis": _MATCH_BASIS_STANDARD,
    },
    {
        "oem_sku": OEM_ABB_RELIAGEAR_SG,
        "manufacturer": "ABB",
        "product_family": "ReliaGear LV SG low-voltage switchgear",
        "category": OEM_CAT_LV_SWITCHGEAR,
        "attributes": {
            "breaker_family": "SACE Emax 2",
            "breaker_frame_current_max_a": 6000,
            "breaker_frame_current_min_a": 800,
            "main_bus_rating_max_a": 8000,
            "main_bus_rating_min_a": 2000,
            "max_voltage_vac": 600,
        },
        "unverified_attributes": [
            "bus_conductor_material",
            "listing_standard",
            "max_short_circuit_rating_ka",
        ],
        "attribute_sources": {},
        "public_reference": _ABB_RELIAGEAR_SG_PAGE,
        "reference_note": (
            "ABB publishes a ReliaGear LV SG specification guide citing UL 1558, but only via a "
            "signed, expiring document-library URL, so the listing is not recorded. ABB's "
            "'up to 150 kAIC at 480 V' statement belongs to the ReliaGear switchboard, a "
            "different product line, and is not used here. The switchgear lineup's "
            "short-circuit rating and bus conductor material were not confirmed."
        ),
        "compatibility_criteria": [
            _CATEGORY_CRITERION,
            _crit("max_voltage_vac", ">=", "system_voltage_v", "V"),
            _crit("max_short_circuit_rating_ka", ">=", "sccr_ka", "kA"),
            _crit("bus_conductor_material", "==", "busbar_material"),
            _crit("main_bus_rating_max_a", ">=", "main_bus_rating_a", "A"),
        ],
        "equivalence_scope": _SWITCHGEAR_SCOPE,
        "match_basis": _MATCH_BASIS_STANDARD,
    },
    {
        "oem_sku": OEM_EATON_MAGNUM_PXR,
        "manufacturer": "Eaton",
        "product_family": "Magnum PXR low-voltage switchgear",
        "category": OEM_CAT_LV_SWITCHGEAR,
        "attributes": {
            "bus_conductor_material": "copper",
            "bus_plating_optional": ["tin"],
            "bus_plating_standard": "silver",
            "listing_standard": "UL 1558",
            "max_continuous_current_a": 6000,
            "max_short_circuit_rating_ka": 100,
            "max_voltage_vac": 600,
        },
        "unverified_attributes": [],
        "attribute_sources": {
            "bus_conductor_material": _EATON_MAGNUM_PXR_FRONT_ACCESS_PAGE,
            "bus_plating_optional": _EATON_MAGNUM_PXR_FRONT_ACCESS_PAGE,
            "bus_plating_standard": _EATON_MAGNUM_PXR_FRONT_ACCESS_PAGE,
            "listing_standard": _EATON_MAGNUM_PXR_FRONT_ACCESS_PAGE,
            "max_continuous_current_a": _EATON_MAGNUM_PXR_FRONT_ACCESS_PAGE,
            "max_short_circuit_rating_ka": _EATON_MAGNUM_PXR_FRONT_ACCESS_PAGE,
        },
        "public_reference": _EATON_MAGNUM_PXR_PAGE,
        "reference_note": (
            "The 600 V class is from Eaton's Magnum PXR switchgear page. Current, short-circuit, "
            "bus and listing values are from Eaton's front-access Magnum PXR page (up to 6000 A, "
            "100 kA, silver-plated copper bus standard with tin optional, UL 1558). Eaton "
            "literature shows other Magnum PXR configurations with higher ratings; those are "
            "not recorded because the configuration they apply to was not confirmed."
        ),
        "compatibility_criteria": [
            _CATEGORY_CRITERION,
            _crit("max_voltage_vac", ">=", "system_voltage_v", "V"),
            _crit("max_short_circuit_rating_ka", ">=", "sccr_ka", "kA"),
            _crit("bus_conductor_material", "==", "busbar_material"),
            _crit("max_continuous_current_a", ">=", "main_bus_rating_a", "A"),
        ],
        "equivalence_scope": _SWITCHGEAR_SCOPE,
        "match_basis": _MATCH_BASIS_STANDARD,
    },
    {
        "oem_sku": OEM_EATON_POW_R_LINE_C,
        "manufacturer": "Eaton",
        "product_family": "Pow-R-Line C general purpose distribution switchboards",
        "category": OEM_CAT_LV_SWITCHBOARD,
        "attributes": {
            "main_bus_rating_max_a": 6000,
            "max_voltage_vac": 600,
        },
        "unverified_attributes": [
            "bus_conductor_material",
            "listing_standard",
            "max_short_circuit_rating_ka",
        ],
        "attribute_sources": {},
        "public_reference": _EATON_POW_R_LINE_C_PAGE,
        "reference_note": (
            "Pow-R-Line is a broad Eaton panelboard and switchboard brand; this entry is scoped "
            "to the Pow-R-Line C distribution switchboard (max 6000 A main bus, max 600 Vac). "
            "Short-circuit rating, bus material and listing standard were not confirmed. The "
            "Pow-R-Line XD compartmentalized switchboard is a separate product and is not "
            "merged into this entry."
        ),
        "compatibility_criteria": [
            _CATEGORY_CRITERION,
            _crit("max_voltage_vac", ">=", "system_voltage_v", "V"),
            _crit("max_short_circuit_rating_ka", ">=", "sccr_ka", "kA"),
            _crit("bus_conductor_material", "==", "busbar_material"),
            _crit("main_bus_rating_max_a", ">=", "main_bus_rating_a", "A"),
        ],
        "equivalence_scope": _SWITCHBOARD_SCOPE,
        "match_basis": _MATCH_BASIS_STANDARD,
    },
    {
        "oem_sku": OEM_SCHNEIDER_MASTERPACT_MTZ,
        "manufacturer": "Schneider Electric",
        "product_family": "MasterPacT MTZ circuit breakers (UL/ANSI range)",
        "category": OEM_CAT_LV_POWER_CIRCUIT_BREAKER,
        "attributes": {
            "frame_current_max_a": 6000,
            "frame_current_min_a": 800,
            "frame_size_count": 3,
        },
        "unverified_attributes": [
            "listing_standard",
            "max_interrupting_rating_ka_at_480v",
            "max_voltage_vac",
        ],
        "attribute_sources": {
            "frame_current_max_a": _SE_MTZ_EXPLORE_PAGE,
            "frame_current_min_a": _SE_MTZ_EXPLORE_PAGE,
        },
        "public_reference": _SE_MTZ_RANGE_PAGE,
        "reference_note": (
            "Three frame sizes are from the UL/ANSI range page and 800-6000 A from Schneider "
            "Electric's MasterPact MTZ page. An interrupting range at 480 Vac and UL 489 / UL "
            "1066 applicability appear only on a distributor listing, not a Schneider Electric "
            "source, so interrupting rating, voltage and listing stay unverified. The selection "
            "catalog 0614CT1701 (https://www.se.com/us/en/download/document/0614CT1701/) is the "
            "manufacturer source to confirm them."
        ),
        "compatibility_criteria": [
            _CATEGORY_CRITERION,
            _crit("frame_current_max_a", ">=", "breaker_frame_current_a", "A"),
            _crit("max_interrupting_rating_ka_at_480v", ">=", "interrupting_rating_ka", "kA"),
            _crit("max_voltage_vac", ">=", "system_voltage_v", "V"),
        ],
        "equivalence_scope": _BREAKER_SCOPE,
        "match_basis": _MATCH_BASIS_STANDARD,
    },
    {
        "oem_sku": OEM_SCHNEIDER_QED_2,
        "manufacturer": "Schneider Electric",
        "product_family": "Square D QED-2 low-voltage switchboards",
        "category": OEM_CAT_LV_SWITCHBOARD,
        "attributes": {
            "max_overcurrent_device_a": 5000,
            "max_short_circuit_rating_ka": 200,
            "max_voltage_vac": 600,
        },
        "unverified_attributes": [
            "bus_conductor_material",
            "listing_standard",
            "main_bus_rating_max_a",
        ],
        "attribute_sources": {"max_overcurrent_device_a": _SE_QED2_DIGEST},
        "public_reference": _SE_QED2_ONE_PAGER,
        "reference_note": (
            "Up to 600 VAC and max 200 kAIC are from Schneider Electric's QED-2 one-pager; "
            "overcurrent protection up to 5000 A is from the Digest Plus catalog. The QED-2 "
            "Rapide quick-ship sheet lists tin-plated aluminum bus and lower fault ratings for "
            "that restricted program only, so it is not used for the family. Bus material, main "
            "bus rating and listing standard for standard QED-2 configurations were not "
            "confirmed."
        ),
        "compatibility_criteria": [
            _CATEGORY_CRITERION,
            _crit("max_voltage_vac", ">=", "system_voltage_v", "V"),
            _crit("max_short_circuit_rating_ka", ">=", "sccr_ka", "kA"),
            _crit("bus_conductor_material", "==", "busbar_material"),
            _crit("main_bus_rating_max_a", ">=", "main_bus_rating_a", "A"),
        ],
        "equivalence_scope": _SWITCHBOARD_SCOPE,
        "match_basis": _MATCH_BASIS_STANDARD,
    },
    {
        "oem_sku": OEM_TRANE_CENTRAVAC,
        "manufacturer": "Trane",
        "product_family": "CenTraVac water-cooled centrifugal chillers",
        "category": OEM_CAT_CENTRIFUGAL_CHILLER,
        "attributes": {
            "capacity_max_tons": 3950,
            "capacity_min_tons": 200,
            "compressor_type": "centrifugal",
            "refrigerant_options": ["R-1233zd(E)", "R-514A"],
        },
        "unverified_attributes": ["full_load_efficiency_kw_per_ton"],
        "attribute_sources": {
            "compressor_type": _TRANE_CENTRAVAC_APAC_PAGE,
            "refrigerant_options": _TRANE_CENTRAVAC_APAC_PAGE,
        },
        "public_reference": _TRANE_CENTRAVAC_NA_PAGE,
        "reference_note": (
            "Trane's regional pages state different CenTraVac capacity ranges (120 to 2,000+ "
            "tons on a Latin America page, 150-4,000+ tons on an Asia-Pacific page, 200 to "
            "3,950 tons on the North America (Canada) page). The North America range is "
            "recorded. Refrigerants R-514A and R-1233zd(E) are from the Asia-Pacific page. "
            "Full-load efficiency depends on selection and was not recorded."
        ),
        "compatibility_criteria": [
            _CATEGORY_CRITERION,
            _crit("capacity_min_tons", "<=", "cooling_capacity_tons", "ton"),
            _crit("capacity_max_tons", ">=", "cooling_capacity_tons", "ton"),
            _crit("refrigerant_options", "contains", "refrigerant"),
            _crit("full_load_efficiency_kw_per_ton", "<=", "max_full_load_kw_per_ton", "kW/ton"),
        ],
        "equivalence_scope": _CHILLER_SCOPE,
        "match_basis": _MATCH_BASIS_STANDARD,
    },
    {
        "oem_sku": OEM_YORK_YK,
        "manufacturer": "Johnson Controls (YORK)",
        "product_family": "YORK YK centrifugal liquid chillers",
        "category": OEM_CAT_CENTRIFUGAL_CHILLER,
        "attributes": {
            "capacity_max_kw_th": 10500,
            "capacity_max_tons": 3000,
            "capacity_min_kw_th": 879,
            "capacity_min_tons": 250,
            "compressor_type": "centrifugal",
            "refrigerant_options": ["R-1234ze", "R-134a", "R-513A"],
        },
        "unverified_attributes": ["full_load_efficiency_kw_per_ton"],
        "attribute_sources": {"refrigerant_options": _JCI_YK_STYLE_H_OPS},
        "public_reference": _JCI_YK_STYLE_G_EG,
        "reference_note": (
            "The 250-3,000 ton (879-10,500 kW) range is from the YK Style G engineering guide. "
            "Refrigerant options are from the YK Style H operations guide title; availability "
            "can vary by style and region. Full-load efficiency depends on selection and was "
            "not recorded."
        ),
        "compatibility_criteria": [
            _CATEGORY_CRITERION,
            _crit("capacity_min_tons", "<=", "cooling_capacity_tons", "ton"),
            _crit("capacity_max_tons", ">=", "cooling_capacity_tons", "ton"),
            _crit("refrigerant_options", "contains", "refrigerant"),
            _crit("full_load_efficiency_kw_per_ton", "<=", "max_full_load_kw_per_ton", "kW/ton"),
        ],
        "equivalence_scope": _CHILLER_SCOPE,
        "match_basis": _MATCH_BASIS_STANDARD,
    },
)

OEM_CATALOG_HEADER: dict[str, Any] = {
    "schema_version": 1,
    "source_note": (
        "Hand-authored catalog of real manufacturer product families. Attribute values were "
        "transcribed only from the manufacturer pages or documents cited per entry "
        "(public_reference, or attribute_sources where a value comes from a different "
        "source). No model numbers, SKUs, ratings, capacities or claims are invented. A value "
        "not confirmed from a manufacturer source is listed in unverified_attributes and "
        "omitted from attributes. Values are family-level marketing/catalog statements, not a "
        "configured product; a submittal must still confirm ratings for the specific "
        "configuration. The catalog is generated offline and needs no network access."
    ),
    "identifier_note": (
        "oem_sku is a project catalog FAMILY KEY (e.g. EATON-MAGNUM-PXR), not a manufacturer "
        "part number, catalog number, or SKU."
    ),
    "match_type_definitions": {
        "EXACT_MATCH": (
            "The requirement names this manufacturer and product family, the equipment "
            "category matches, and every applicable compatibility criterion passes on a "
            "verified attribute."
        ),
        "ACCEPTABLE_EQUIVALENT": (
            "A different manufacturer or product family whose category equals the "
            "requirement's equipment_category, with at least one technical (non-category) "
            "criterion evaluated and every applicable criterion passing on a verified "
            "attribute. Sharing an equipment category alone is never sufficient."
        ),
        "MANUAL_CHECK": (
            "Insufficient public evidence: an applicable criterion references an attribute in "
            "unverified_attributes, or no technical criterion could be evaluated. A human must "
            "confirm; an unverified attribute is never treated as zero or as satisfying the "
            "requirement."
        ),
    },
    "match_evaluation_note": (
        "match_type is computed at runtime for a specific requirement; it is not stored per "
        "entry. A criterion is applicable when the requirement supplies its "
        "requirement_parameter. A family whose category differs, or whose verified attribute "
        "fails an applicable criterion, is not a candidate."
    ),
    "criterion_operators": {
        "<=": "attribute value <= requirement value",
        "==": "attribute value equals requirement value (case-insensitive for strings)",
        ">=": "attribute value >= requirement value",
        "contains": "requirement value is an element of the attribute's list value",
    },
}


def _build_oem_catalog() -> dict[str, Any]:
    families = []
    for fam in sorted(OEM_FAMILIES, key=lambda f: f["oem_sku"]):
        entry = dict(fam)
        entry["verified_attributes"] = sorted(fam["attributes"])
        entry["unverified_attributes"] = sorted(fam["unverified_attributes"])
        families.append(entry)
    return {**OEM_CATALOG_HEADER, "families": families}


def generate_oem_catalog(path: Path) -> None:
    """Write ``oem_equivalents.json`` (sorted keys, 2-space indent, trailing newline).

    ``verified_attributes`` is derived from the keys present in ``attributes`` so the two can
    never drift apart. Content is fully static, so reruns are byte-identical.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    catalog = _build_oem_catalog()
    path.write_text(json.dumps(catalog, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    logger.info("wrote %s (%d families)", path, len(catalog["families"]))


_OEM_REQUIRED_FAMILY_KEYS = (
    OEM_ABB_EMAX_2,
    OEM_ABB_RELIAGEAR_SG,
    OEM_EATON_MAGNUM_PXR,
    OEM_EATON_POW_R_LINE_C,
    OEM_SCHNEIDER_MASTERPACT_MTZ,
    OEM_SCHNEIDER_QED_2,
    OEM_TRANE_CENTRAVAC,
    OEM_YORK_YK,
)
_OEM_REQUIRED_HEADER_KEYS = ("schema_version", "identifier_note", "match_type_definitions")
_OEM_REQUIRED_MATCH_TYPES = ("EXACT_MATCH", "ACCEPTABLE_EQUIVALENT", "MANUAL_CHECK")
# Family-level keys that would store an equivalence claim. Equivalence may only be computed
# at runtime from compatibility_criteria + match_basis (Req 3.8).
_OEM_FORBIDDEN_FAMILY_KEYS = (
    "acceptable_equivalents",
    "equivalent_skus",
    "equivalent_to",
    "equivalents",
    "exact_match",
    "match_type",
)
_OEM_CATEGORY_ATTRIBUTE = "category"
_OEM_PLACEHOLDER_STRINGS = frozenset(
    {"", "tbd", "tba", "unknown", "n/a", "na", "none", "null", "?", "-", "todo", "placeholder"}
)


def _oem_placeholder_problems(sku: str, key: str, value: Any) -> list[str]:
    """Flag null / placeholder-looking values inside an ``attributes`` entry (recursive)."""
    if value is None:
        return [f"{sku}: attributes[{key!r}] is null; omit it and list it as unverified"]
    if isinstance(value, str) and value.strip().lower() in _OEM_PLACEHOLDER_STRINGS:
        return [f"{sku}: attributes[{key!r}] = {value!r} looks like a placeholder"]
    if isinstance(value, list):
        if not value:
            return [f"{sku}: attributes[{key!r}] is an empty list"]
        problems: list[str] = []
        for item in value:
            problems.extend(_oem_placeholder_problems(sku, key, item))
        return problems
    return []


def _oem_reference_problems(sku: str, label: str, ref: Any, reference_note: str) -> list[str]:
    if not isinstance(ref, dict):
        return [f"{sku}: {label} missing or not an object"]
    problems: list[str] = []
    for field in ("title", "publisher"):
        if not str(ref.get(field) or "").strip():
            problems.append(f"{sku}: {label}.{field} is missing or empty")
    if not ref.get("url") and not reference_note.strip():
        problems.append(f"{sku}: {label}.url is null and no reference_note explains why")
    return problems


def validate_oem_catalog(path: Path) -> list[str]:
    """Re-read ``oem_equivalents.json`` from disk and check its grounding rules.

    Returns human-readable problems; an empty list means the catalog is valid. Enforces
    Req 3.6/3.7 (every value is verified; unverified values are absent, not zero or a
    placeholder) and Req 3.8 (no stored equivalence; equivalence is criteria-based only).
    """
    try:
        catalog = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"{path.name} unreadable: {exc}"]
    if not isinstance(catalog, dict):
        return [f"{path.name}: top level is not a JSON object"]

    problems: list[str] = []
    for key in _OEM_REQUIRED_HEADER_KEYS:
        if not catalog.get(key):
            problems.append(f"top-level key {key!r} missing or empty")
    definitions = catalog.get("match_type_definitions") or {}
    for match_type in _OEM_REQUIRED_MATCH_TYPES:
        if not str(definitions.get(match_type) or "").strip():
            problems.append(f"match_type_definitions missing {match_type!r}")

    families = catalog.get("families")
    if not isinstance(families, list):
        return [*problems, "'families' missing or not a list"]

    skus = [fam.get("oem_sku") for fam in families if isinstance(fam, dict)]
    if len(skus) != len(families):
        problems.append("every family entry must be a JSON object")
    duplicates = sorted({s for s in skus if skus.count(s) > 1}, key=str)
    for sku in duplicates:
        problems.append(f"duplicate oem_sku {sku!r}")
    for sku in _OEM_REQUIRED_FAMILY_KEYS:
        if sku not in skus:
            problems.append(f"required family {sku!r} missing")
    all_skus = {s for s in skus if isinstance(s, str)}

    for fam in families:
        if not isinstance(fam, dict):
            continue
        sku = str(fam.get("oem_sku"))
        attributes = fam.get("attributes")
        verified = fam.get("verified_attributes")
        unverified = fam.get("unverified_attributes")
        if not isinstance(attributes, dict):
            problems.append(f"{sku}: 'attributes' missing or not an object")
            attributes = {}
        if not isinstance(verified, list) or not isinstance(unverified, list):
            problems.append(f"{sku}: verified_attributes/unverified_attributes must be lists")
            verified = verified if isinstance(verified, list) else []
            unverified = unverified if isinstance(unverified, list) else []
        verified_set, unverified_set = set(verified), set(unverified)

        # Req 3.6/3.7: a value exists iff it is verified.
        for key in sorted(set(attributes) - verified_set):
            problems.append(f"{sku}: attributes[{key!r}] has a value but is not verified")
        for key in sorted(verified_set - set(attributes)):
            problems.append(f"{sku}: {key!r} listed as verified but has no value")
        for key in sorted(verified_set & unverified_set):
            problems.append(f"{sku}: {key!r} is both verified and unverified")
        for key in sorted(unverified_set & set(attributes)):
            problems.append(f"{sku}: unverified {key!r} must be omitted from attributes")
        for key, value in sorted(attributes.items()):
            problems.extend(_oem_placeholder_problems(sku, key, value))

        attribute_sources = fam.get("attribute_sources") or {}
        reference_note = str(fam.get("reference_note") or "")
        for key, ref in sorted(attribute_sources.items()):
            if key not in verified_set:
                problems.append(f"{sku}: attribute_sources[{key!r}] cites a non-verified key")
            problems.extend(
                _oem_reference_problems(sku, f"attribute_sources[{key!r}]", ref, reference_note)
            )
        if verified_set:
            problems.extend(
                _oem_reference_problems(
                    sku, "public_reference", fam.get("public_reference"), reference_note
                )
            )

        criteria = fam.get("compatibility_criteria")
        if not isinstance(criteria, list) or not criteria:
            problems.append(f"{sku}: compatibility_criteria missing or empty")
            criteria = []
        known = verified_set | unverified_set | {_OEM_CATEGORY_ATTRIBUTE}
        technical = 0
        for crit in criteria:
            attr = crit.get("attribute") if isinstance(crit, dict) else None
            if attr not in known:
                problems.append(
                    f"{sku}: criterion attribute {attr!r} is neither category nor listed as "
                    "verified/unverified"
                )
            if attr != _OEM_CATEGORY_ATTRIBUTE:
                technical += 1
            if isinstance(crit, dict) and crit.get("requirement_parameter") in all_skus:
                problems.append(f"{sku}: criterion references another family's oem_sku")

        # Req 3.8: equivalence is never stored and never category-only.
        if not any(
            isinstance(c, dict) and c.get("attribute") == _OEM_CATEGORY_ATTRIBUTE for c in criteria
        ):
            problems.append(f"{sku}: compatibility_criteria lacks the category criterion")
        if technical == 0:
            problems.append(f"{sku}: only a category criterion; category alone is insufficient")
        if not str(fam.get("match_basis") or "").strip():
            problems.append(f"{sku}: match_basis missing or empty")
        for key in _OEM_FORBIDDEN_FAMILY_KEYS:
            if key in fam:
                problems.append(f"{sku}: stored equivalence field {key!r} is not allowed")
        other_skus = all_skus - {sku}
        for key, value in sorted(attributes.items()):
            values = value if isinstance(value, list) else [value]
            if any(isinstance(v, str) and v in other_skus for v in values):
                problems.append(f"{sku}: attributes[{key!r}] references another family's oem_sku")

    return problems


# =============================================================================
# Vendor prequalification registry
# -----------------------------------------------------------------------------
# SYNTHETIC fixture. Every record maps 1:1 onto Spec 1's ``VendorEvidenceInput``:
#   license.license_valid             -> license_valid
#   osha_evidence_present             -> osha_evidence_present
#   emr                               -> emr
#   bonding_limit_usd                 -> bonding_capacity_usd
#   historical_schedule_variance_days -> historical_schedule_variance_days
#   source_refs[field]                -> ProvenanceCitation(source_type="prequal_registry", ...)
# ``bid_value_usd`` is not stored here; it comes from the package's bid leveling report.
# All dates are literal strings; nothing is derived from the clock.
# =============================================================================

VENDOR_REGISTRY_DISCLOSURE = (
    "SYNTHETIC TEST FIXTURE DATA. Vendor identities, licenses, EMR, OSHA, bonding and "
    "schedule records are fabricated for testing and do not represent real businesses or "
    "filings."
)

VENDOR_REGISTRY_FIELD_SEMANTICS = (
    "A null evidence value (license.license_valid, emr, osha_evidence_present, "
    "bonding_limit_usd, historical_schedule_variance_days) means the evidence is missing or "
    "unresolved; it must be passed to score_vendor as None, never defaulted to a value. When "
    "conflicting_evidence is true, conflict_detail lists every disagreeing source entry and the "
    "conflict must be surfaced, not resolved. source_refs[field] gives the doc_id/section/quote "
    "for a ProvenanceCitation with source_type 'prequal_registry'. license.license_valid is a "
    "recorded fixture value, not computed from valid_through against the current date. "
    "bonding_limit_usd maps to VendorEvidenceInput.bonding_capacity_usd; bid_value_usd comes "
    "from the package's bid leveling, not from this registry."
)

# Expected score_vendor verdicts, written from the scenario definition (NOT computed by
# calling score_vendor). Used by later y_gold tasks.
EXPECTED_PREQUAL_VERDICTS: dict[str, str] = {
    VENDOR_APEX: "PASS",
    VENDOR_VOLTCORE: "PASS",
    VENDOR_MERIDIAN: "PASS",
    VENDOR_NEXUS: "ALERT",  # osha_evidence_present unresolved -> MISSING:osha_evidence_present
    VENDOR_GLACIER: "PASS",
    VENDOR_BOREAL: "MANUAL_CHECK",  # EMR 1.12 in FLAG band
    VENDOR_CASCADE: "FAIL",  # license expired
}


def _vref(vendor_id: str, field: str, quote: str) -> dict[str, str]:
    return {"doc_id": VENDOR_REGISTRY_DOC_ID, "quote": quote, "section": f"{vendor_id}/{field}"}


def _vendor_record(
    *,
    vendor_id: str,
    vendor_name: str,
    package_id: str,
    license_number: str,
    valid_through: str,
    license_valid: bool | None,
    emr: float | None,
    osha_evidence_present: bool | None,
    bonding_limit_usd: float | None,
    historical_schedule_variance_days: float | None,
    quotes: dict[str, str],
    evidence_status: str = "COMPLETE",
    conflict_detail: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "bonding_limit_usd": bonding_limit_usd,
        "conflict_detail": conflict_detail,
        "conflicting_evidence": conflict_detail is not None,
        "emr": emr,
        "evidence_status": evidence_status,
        "historical_schedule_variance_days": historical_schedule_variance_days,
        "license": {
            "jurisdiction": "Synthetic Jurisdiction",
            "license_valid": license_valid,
            "number": license_number,
            "valid_through": valid_through,
        },
        "osha_evidence_present": osha_evidence_present,
        "package_id": package_id,
        "source_refs": {field: _vref(vendor_id, field, q) for field, q in quotes.items()},
        "vendor_id": vendor_id,
        "vendor_name": vendor_name,
    }


_NEXUS_CONFLICT: list[dict[str, Any]] = [
    {
        "field": "osha_evidence_present",
        "reported_value": True,
        "source": "vendor_safety_program_attestation",
        **_vref(
            VENDOR_NEXUS,
            "osha_evidence_present/safety_program_attestation",
            "Vendor safety program attestation: OSHA 300A summary logs for the last three "
            "years provided with the prequalification submittal.",
        ),
    },
    {
        "field": "osha_evidence_present",
        "reported_value": False,
        "source": "registry_audit_note",
        **_vref(
            VENDOR_NEXUS,
            "osha_evidence_present/registry_audit_note",
            "Registry audit note: OSHA 300A logs not on file; one open safety citation "
            "awaiting closure documentation.",
        ),
    },
]

VENDOR_RECORDS: tuple[dict[str, Any], ...] = (
    # --- Package A: Project Hyperion (Division 26 switchgear) ---
    _vendor_record(
        vendor_id=VENDOR_APEX,
        vendor_name="Apex Power Systems (synthetic)",
        package_id=PACKAGE_A_ID,
        license_number="SYN-LIC-APEX-0001",
        valid_through="2028-06-30",
        license_valid=True,
        emr=0.87,
        osha_evidence_present=True,
        bonding_limit_usd=5_000_000.0,
        historical_schedule_variance_days=0.0,
        quotes={
            "license_valid": "Contractor license SYN-LIC-APEX-0001 active through 2028-06-30.",
            "emr": "Experience Modification Rate 0.87 (current policy year).",
            "osha_evidence_present": "OSHA 300A summary logs for the last three years on file.",
            "bonding_limit_usd": "Single-project bonding limit $5,000,000.",
            "historical_schedule_variance_days": "Average schedule variance 0 days on "
            "comparable projects.",
        },
    ),
    _vendor_record(
        vendor_id=VENDOR_VOLTCORE,
        vendor_name="VoltCore Industrial (synthetic)",
        package_id=PACKAGE_A_ID,
        license_number="SYN-LIC-VOLTCORE-0002",
        valid_through="2027-12-31",
        license_valid=True,
        emr=0.94,
        osha_evidence_present=True,
        bonding_limit_usd=4_000_000.0,
        historical_schedule_variance_days=0.0,
        quotes={
            "license_valid": "Contractor license SYN-LIC-VOLTCORE-0002 active through 2027-12-31.",
            "emr": "Experience Modification Rate 0.94 (current policy year).",
            "osha_evidence_present": "OSHA 300A summary logs for the last three years on file.",
            "bonding_limit_usd": "Single-project bonding limit $4,000,000.",
            "historical_schedule_variance_days": "Average schedule variance 0 days on "
            "comparable projects.",
        },
    ),
    _vendor_record(
        vendor_id=VENDOR_MERIDIAN,
        vendor_name="Meridian Electrical (synthetic)",
        package_id=PACKAGE_A_ID,
        license_number="SYN-LIC-MERIDIAN-0003",
        valid_through="2028-03-31",
        license_valid=True,
        emr=0.91,
        osha_evidence_present=True,
        bonding_limit_usd=4_500_000.0,
        historical_schedule_variance_days=21.0,
        quotes={
            "license_valid": "Contractor license SYN-LIC-MERIDIAN-0003 active through 2028-03-31.",
            "emr": "Experience Modification Rate 0.91 (current policy year).",
            "osha_evidence_present": "OSHA 300A summary logs for the last three years on file.",
            "bonding_limit_usd": "Single-project bonding limit $4,500,000.",
            "historical_schedule_variance_days": "Average schedule variance 21 days late on "
            "comparable projects.",
        },
    ),
    _vendor_record(
        vendor_id=VENDOR_NEXUS,
        vendor_name="Nexus Switchgear (synthetic)",
        package_id=PACKAGE_A_ID,
        license_number="SYN-LIC-NEXUS-0004",
        valid_through="2027-09-30",
        license_valid=True,
        emr=0.98,
        osha_evidence_present=None,  # conflicting sources; deliberately unresolved
        bonding_limit_usd=3_500_000.0,
        historical_schedule_variance_days=7.0,
        quotes={
            "license_valid": "Contractor license SYN-LIC-NEXUS-0004 active through 2027-09-30.",
            "emr": "Experience Modification Rate 0.98 (current policy year).",
            "osha_evidence_present": "CONFLICTING: vendor attestation and registry audit note "
            "disagree on OSHA 300A logs; unresolved, see conflict_detail.",
            "bonding_limit_usd": "Single-project bonding limit $3,500,000.",
            "historical_schedule_variance_days": "Average schedule variance 7 days late on "
            "comparable projects.",
        },
        evidence_status="CONFLICTING",
        conflict_detail=_NEXUS_CONFLICT,
    ),
    # --- Package B: Project Titan (Division 23 chiller, OOD) ---
    _vendor_record(
        vendor_id=VENDOR_GLACIER,
        vendor_name="Glacier Thermal Systems (synthetic)",
        package_id=PACKAGE_B_ID,
        license_number="SYN-LIC-GLACIER-0101",
        valid_through="2028-09-30",
        license_valid=True,
        emr=0.82,
        osha_evidence_present=True,
        bonding_limit_usd=8_000_000.0,
        historical_schedule_variance_days=0.0,
        quotes={
            "license_valid": "Contractor license SYN-LIC-GLACIER-0101 active through 2028-09-30.",
            "emr": "Experience Modification Rate 0.82 (current policy year).",
            "osha_evidence_present": "OSHA 300A summary logs for the last three years on file.",
            "bonding_limit_usd": "Single-project bonding limit $8,000,000.",
            "historical_schedule_variance_days": "Average schedule variance 0 days on "
            "comparable projects.",
        },
    ),
    _vendor_record(
        vendor_id=VENDOR_BOREAL,
        vendor_name="Boreal Mechanical Contractors (synthetic)",
        package_id=PACKAGE_B_ID,
        license_number="SYN-LIC-BOREAL-0102",
        valid_through="2027-11-30",
        license_valid=True,
        emr=1.12,
        osha_evidence_present=True,
        bonding_limit_usd=7_000_000.0,
        historical_schedule_variance_days=0.0,
        quotes={
            "license_valid": "Contractor license SYN-LIC-BOREAL-0102 active through 2027-11-30.",
            "emr": "Experience Modification Rate 1.12 (current policy year).",
            "osha_evidence_present": "OSHA 300A summary logs for the last three years on file.",
            "bonding_limit_usd": "Single-project bonding limit $7,000,000.",
            "historical_schedule_variance_days": "Average schedule variance 0 days on "
            "comparable projects.",
        },
    ),
    _vendor_record(
        vendor_id=VENDOR_CASCADE,
        vendor_name="Cascade Chiller Works (synthetic)",
        package_id=PACKAGE_B_ID,
        license_number="SYN-LIC-CASCADE-0103",
        valid_through="2025-06-30",
        license_valid=False,
        emr=0.95,
        osha_evidence_present=True,
        bonding_limit_usd=6_000_000.0,
        historical_schedule_variance_days=4.0,
        quotes={
            "license_valid": "Contractor license SYN-LIC-CASCADE-0103 EXPIRED 2025-06-30; "
            "no renewal on file.",
            "emr": "Experience Modification Rate 0.95 (current policy year).",
            "osha_evidence_present": "OSHA 300A summary logs for the last three years on file.",
            "bonding_limit_usd": "Single-project bonding limit $6,000,000.",
            "historical_schedule_variance_days": "Average schedule variance 4 days late on "
            "comparable projects.",
        },
    ),
)


def _build_vendor_registry() -> dict[str, Any]:
    return {
        "disclosure": VENDOR_REGISTRY_DISCLOSURE,
        "doc_id": VENDOR_REGISTRY_DOC_ID,
        "field_semantics": VENDOR_REGISTRY_FIELD_SEMANTICS,
        "schema_version": 1,
        "vendors": sorted(VENDOR_RECORDS, key=lambda r: r["vendor_id"]),
    }


def generate_vendor_registry(path: Path) -> None:
    """Write ``vendor_prequal_registry.json`` (sorted keys, 2-space indent, trailing newline).

    Content is fully static, so reruns are byte-identical. The Nexus OSHA conflict is stored
    as ``osha_evidence_present = null`` plus both disagreeing sources in ``conflict_detail``.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    registry = _build_vendor_registry()
    path.write_text(json.dumps(registry, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    logger.info("wrote %s (%d vendors)", path, len(registry["vendors"]))


# =============================================================================
# IFC helpers (shared by Package A and Package B BIM generators)
# -----------------------------------------------------------------------------
# Every IfcRoot entity gets a GlobalId derived from a stable *semantic* key (element
# class + Name, or the key of the object a pset / relationship belongs to), so:
#   - reruns are byte-identical (no random GUIDs, fixed header time stamp);
#   - an element that persists between revisions keeps its GUID;
#   - a new element gets a new GUID.
# =============================================================================


def _ifc_api(model: ifcopenshell.file, usecase: str, **kwargs: Any) -> Any:
    return ifcopenshell.api.run(usecase, model, **kwargs)


def _stable_root_key(entity: Any, package_id: str) -> str:
    """Semantic key for one IfcRoot entity (see module comment above)."""
    cls = entity.is_a()
    if entity.is_a("IfcObjectDefinition"):
        if not entity.Name:
            raise DatasetValidationError(f"{cls} #{entity.id()} has no Name; cannot key its GUID")
        return ifc_element_key(package_id, cls, entity.Name)
    if entity.is_a("IfcPropertySetDefinition"):
        owners = sorted(
            _stable_root_key(obj, package_id)
            for rel in entity.DefinesOccurrence or ()
            for obj in rel.RelatedObjects
        )
        return f"{package_id}:{cls}:{entity.Name}@{'|'.join(owners)}"
    if entity.is_a("IfcRelDefinesByProperties"):
        return (
            f"{package_id}:{cls}->{_stable_root_key(entity.RelatingPropertyDefinition, package_id)}"
        )
    if entity.is_a("IfcRelAggregates"):
        return f"{package_id}:{cls}->{_stable_root_key(entity.RelatingObject, package_id)}"
    if entity.is_a("IfcRelContainedInSpatialStructure"):
        return f"{package_id}:{cls}->{_stable_root_key(entity.RelatingStructure, package_id)}"
    raise DatasetValidationError(f"no stable GUID key rule for {cls} #{entity.id()}")


def _assign_stable_guids(model: ifcopenshell.file, package_id: str) -> None:
    """Replace every IfcRoot GlobalId with ``stable_ifc_guid(semantic key)``."""
    keyed = [(entity, _stable_root_key(entity, package_id)) for entity in model.by_type("IfcRoot")]
    keys = [key for _, key in keyed]
    duplicates = sorted({k for k in keys if keys.count(k) > 1})
    if duplicates:
        raise DatasetValidationError(f"IFC GUID key collision: {duplicates}")
    for entity, key in keyed:
        entity.GlobalId = stable_ifc_guid(key)


# Aggregate attributes that ifcopenshell API helpers (spatial.assign_container,
# aggregate.assign_object, pset.add_pset / add_qto) may build from a Python set, whose
# iteration order depends on object identity and so can differ between runs in one process.
IFC_SET_BUILT_RELATION_ATTRIBUTES: tuple[str, ...] = ("RelatedElements", "RelatedObjects")


def _unit_sort_key(unit: Any) -> tuple[str, str, str]:
    """Content key for an IfcUnitAssignment member (units are not IfcRoot: no GlobalId)."""
    return (
        str(getattr(unit, "UnitType", None) or ""),
        str(getattr(unit, "Prefix", None) or ""),
        str(getattr(unit, "Name", None) or ""),
    )


def _canonicalize_relationship_order(model: ifcopenshell.file) -> None:
    """Fix the order of every set-built aggregate the generator relies on.

    Relationship members are sorted by GlobalId (stable GUIDs must already be assigned);
    ``IfcUnitAssignment.Units`` (filled from a set by ``unit.assign_unit``) is sorted by
    (UnitType, Prefix, Name); ``IfcPropertySet.HasProperties`` and
    ``IfcElementQuantity.Quantities`` (IFC SETs) by Name, so a helper change to how they
    are filled cannot reorder them. Members are unchanged; only their STEP tuple order is fixed,
    so the written bytes no longer depend on Python set iteration order.
    """
    for rel in model.by_type("IfcRelationship"):
        for attribute in IFC_SET_BUILT_RELATION_ATTRIBUTES:
            members = getattr(rel, attribute, None)
            if members and len(members) > 1:
                setattr(rel, attribute, tuple(sorted(members, key=lambda m: m.GlobalId)))
    for assignment in model.by_type("IfcUnitAssignment"):
        assignment.Units = tuple(sorted(assignment.Units, key=_unit_sort_key))
    for pset in model.by_type("IfcPropertySet"):
        pset.HasProperties = tuple(sorted(pset.HasProperties, key=lambda p: p.Name))
    for qto in model.by_type("IfcElementQuantity"):
        qto.Quantities = tuple(sorted(qto.Quantities, key=lambda q: q.Name))


def _write_ifc_deterministic(model: ifcopenshell.file, path: Path) -> None:
    """Write ``model`` with canonical relationship order and clock-free header fields.

    Call after ``_assign_stable_guids``: relationship members are ordered by GlobalId.
    """
    _canonicalize_relationship_order(model)
    file_name = model.header.file_name
    file_name.name = path.name
    file_name.time_stamp = IFC_HEADER_TIMESTAMP
    file_name.originating_system = IFC_ORIGINATING_SYSTEM
    path.parent.mkdir(parents=True, exist_ok=True)
    model.write(str(path))


def _add_property_set(
    model: ifcopenshell.file, product: Any, pset_name: str, properties: dict[str, Any]
) -> None:
    pset = _ifc_api(model, "pset.add_pset", product=product, name=pset_name)
    _ifc_api(model, "pset.edit_pset", pset=pset, properties=properties)


def _add_count_quantity(
    model: ifcopenshell.file, product: Any, qto_name: str, quantity_name: str, count: int
) -> None:
    """Attach an ``IfcQuantityCount`` (created directly so its type is not name-guessed)."""
    qto = _ifc_api(model, "pset.add_qto", product=product, name=qto_name)
    quantity = model.create_entity("IfcQuantityCount", Name=quantity_name, CountValue=float(count))
    qto.Quantities = (*(qto.Quantities or ()), quantity)


@dataclass(frozen=True)
class IfcSpatialSpec:
    """Spatial tree Project > Site > Building > Storey > {rooms} shared by every revision."""

    project: str
    site: str
    building: str
    storey: str
    rooms: tuple[str, ...]


def _new_ifc4_model(spatial: IfcSpatialSpec) -> tuple[ifcopenshell.file, dict[str, Any]]:
    """Create an IFC4 model with ``spatial``'s tree; return (model, room name -> IfcSpace).

    Entity creation order is fixed (it determines STEP ids, hence byte identity).
    """
    model = ifcopenshell.api.run("project.create_file", version="IFC4")
    project = _ifc_api(model, "root.create_entity", ifc_class="IfcProject", name=spatial.project)
    _ifc_api(model, "unit.assign_unit")
    site = _ifc_api(model, "root.create_entity", ifc_class="IfcSite", name=spatial.site)
    building = _ifc_api(model, "root.create_entity", ifc_class="IfcBuilding", name=spatial.building)
    storey = _ifc_api(
        model, "root.create_entity", ifc_class="IfcBuildingStorey", name=spatial.storey
    )
    _ifc_api(model, "aggregate.assign_object", products=[site], relating_object=project)
    _ifc_api(model, "aggregate.assign_object", products=[building], relating_object=site)
    _ifc_api(model, "aggregate.assign_object", products=[storey], relating_object=building)
    rooms = {
        name: _ifc_api(model, "root.create_entity", ifc_class="IfcSpace", name=name)
        for name in spatial.rooms
    }
    _ifc_api(
        model, "aggregate.assign_object", products=list(rooms.values()), relating_object=storey
    )
    return model, rooms


def _contain_in_rooms(
    model: ifcopenshell.file, rooms: dict[str, Any], created: dict[str, list[Any]]
) -> None:
    """One IfcRelContainedInSpatialStructure per room that holds at least one product."""
    for room_name, elements in created.items():
        if elements:
            _ifc_api(
                model,
                "spatial.assign_container",
                products=elements,
                relating_structure=rooms[room_name],
            )


# =============================================================================
# Package A: Project Hyperion BIM (hyperion_revA.ifc / hyperion_revB.ifc)
# -----------------------------------------------------------------------------
# Both revisions share the spatial tree Project > Site > Building > Level 2 >
# {Electrical Room 2A, Electrical Room 2B}. Rev A: SWGR-MSB-1/2 in Room 2A at 65 kA.
# Rev B: same two boards (same GUIDs) at 100 kA, plus new SWGR-MSB-3 in Room 2B.
# Both rooms exist in both revisions, so the only BIM deltas are the added board and
# the SCCR change (see DATASET_CONTRACT.md section D).
# =============================================================================


@dataclass(frozen=True)
class IfcBoardSpec:
    name: str
    room: str
    sccr_ka: float


PKG_A_REV_A_BOARDS: tuple[IfcBoardSpec, ...] = (
    IfcBoardSpec(PKG_A_SWGR_1, PKG_A_ROOM_2A, PKG_A_REV_A_SCCR_KA),
    IfcBoardSpec(PKG_A_SWGR_2, PKG_A_ROOM_2A, PKG_A_REV_A_SCCR_KA),
)
PKG_A_REV_B_BOARDS: tuple[IfcBoardSpec, ...] = (
    IfcBoardSpec(PKG_A_SWGR_1, PKG_A_ROOM_2A, PKG_A_REV_B_SCCR_KA),
    IfcBoardSpec(PKG_A_SWGR_2, PKG_A_ROOM_2A, PKG_A_REV_B_SCCR_KA),
    IfcBoardSpec(PKG_A_SWGR_3, PKG_A_ROOM_2B, PKG_A_REV_B_SCCR_KA),
)
PKG_A_ROOMS: tuple[str, ...] = (PKG_A_ROOM_2A, PKG_A_ROOM_2B)
PKG_A_SPATIAL = IfcSpatialSpec(
    project=PKG_A_PROJECT_NAME,
    site=PKG_A_SITE_NAME,
    building=PKG_A_BUILDING_NAME,
    storey=PKG_A_STOREY_NAME,
    rooms=PKG_A_ROOMS,
)
PKG_A_EXPECTED_GUIDS: dict[str, str] = {
    PKG_A_SWGR_1: PKG_A_GUID_SWGR_1,
    PKG_A_SWGR_2: PKG_A_GUID_SWGR_2,
    PKG_A_SWGR_3: PKG_A_GUID_SWGR_3,
}


def _board_properties(board: IfcBoardSpec) -> dict[str, Any]:
    return {
        PARAM_SYSTEM_VOLTAGE: PKG_A_SYSTEM_VOLTAGE_V,
        unit_property_name(PARAM_SYSTEM_VOLTAGE): "V",
        PARAM_SCCR: board.sccr_ka,
        unit_property_name(PARAM_SCCR): "kA",
        PARAM_BUSBAR_MATERIAL: PKG_A_BUSBAR_MATERIAL,
    }


def _build_package_a_ifc(path: Path, boards: tuple[IfcBoardSpec, ...]) -> None:
    model, rooms = _new_ifc4_model(PKG_A_SPATIAL)
    created: dict[str, list[Any]] = {name: [] for name in PKG_A_ROOMS}
    for board in boards:
        element = _ifc_api(
            model, "root.create_entity", ifc_class=PKG_A_BOARD_CLASS, name=board.name
        )
        _add_property_set(model, element, PSET_ELECTRICAL_RATINGS, _board_properties(board))
        _add_count_quantity(
            model, element, QTO_SWITCHGEAR, QTO_SECTION_COUNT, PKG_A_SECTIONS_PER_BOARD
        )
        created[board.room].append(element)
    _contain_in_rooms(model, rooms, created)

    _assign_stable_guids(model, PACKAGE_A_ID)
    _write_ifc_deterministic(model, path)
    logger.info("wrote %s (%d %s)", path, len(boards), PKG_A_BOARD_CLASS)


def generate_package_a_ifc(pkg_dir: Path) -> list[Path]:
    """Write ``hyperion_revA.ifc`` and ``hyperion_revB.ifc`` into ``pkg_dir``."""
    rev_a = pkg_dir / PKG_A_IFC_REV_A_FILENAME
    rev_b = pkg_dir / PKG_A_IFC_REV_B_FILENAME
    _build_package_a_ifc(rev_a, PKG_A_REV_A_BOARDS)
    _build_package_a_ifc(rev_b, PKG_A_REV_B_BOARDS)
    return [rev_a, rev_b]


def _validate_package_a_revision(path: Path, boards: tuple[IfcBoardSpec, ...]) -> list[str]:
    problems: list[str] = []
    try:
        model = load_ifc(path)
    except (FileNotFoundError, ValueError) as exc:
        return [f"{path.name}: {exc}"]
    if model.schema != "IFC4":
        problems.append(f"{path.name}: schema {model.schema!r}, expected 'IFC4'")
    snaps = {
        s.name: s
        for s in extract_all_snapshots(model, path.stem)
        if s.ifc_class == PKG_A_BOARD_CLASS
    }
    if sorted(snaps) != sorted(b.name for b in boards):
        problems.append(f"{path.name}: boards {sorted(snaps)} != {sorted(b.name for b in boards)}")
    for board in boards:
        snap = snaps.get(board.name)
        if snap is None:
            continue
        label = f"{path.name}:{board.name}"
        if snap.ifc_guid != PKG_A_EXPECTED_GUIDS[board.name]:
            problems.append(f"{label}: GUID {snap.ifc_guid} != {PKG_A_EXPECTED_GUIDS[board.name]}")
        if (snap.storey, snap.room, snap.container) != (PKG_A_STOREY_NAME, board.room, board.room):
            problems.append(
                f"{label}: storey/room/container {(snap.storey, snap.room, snap.container)} != "
                f"{(PKG_A_STOREY_NAME, board.room, board.room)}"
            )
        props = {p.name: p.value for p in snap.property_sets.get(PSET_ELECTRICAL_RATINGS, [])}
        if props != _board_properties(board):
            problems.append(f"{label}: {PSET_ELECTRICAL_RATINGS} {props} != expected")
        if snap.quantities != {QTO_SECTION_COUNT: float(PKG_A_SECTIONS_PER_BOARD)}:
            problems.append(f"{label}: quantities {snap.quantities} != expected")
    return problems


def validate_package_a_ifc(pkg_dir: Path) -> list[str]:
    """Check both Hyperion revisions through Spec 1's unmodified IFC ingestion and diffing."""
    rev_a = pkg_dir / PKG_A_IFC_REV_A_FILENAME
    rev_b = pkg_dir / PKG_A_IFC_REV_B_FILENAME
    problems = _validate_package_a_revision(rev_a, PKG_A_REV_A_BOARDS)
    problems += _validate_package_a_revision(rev_b, PKG_A_REV_B_BOARDS)
    if problems:
        return problems

    sccr_key = f"{PSET_ELECTRICAL_RATINGS}.{PARAM_SCCR}"
    expected = {
        PKG_A_GUID_SWGR_3: ([BimChangeType.ADDED], {}),
        PKG_A_GUID_SWGR_1: (
            [BimChangeType.PROPERTY_MODIFIED],
            {sccr_key: (PKG_A_REV_A_SCCR_KA, PKG_A_REV_B_SCCR_KA)},
        ),
        PKG_A_GUID_SWGR_2: (
            [BimChangeType.PROPERTY_MODIFIED],
            {sccr_key: (PKG_A_REV_A_SCCR_KA, PKG_A_REV_B_SCCR_KA)},
        ),
    }
    deltas = diff_revisions(rev_a, rev_b, "A", "B")
    actual = {d.ifc_guid: (list(d.change_types), dict(d.property_changes)) for d in deltas}
    if actual != expected:
        problems.append(f"diff_revisions(revA, revB) = {actual}, expected {expected}")
    return problems


# =============================================================================
# Package B: Project Titan BIM (titan_revA.ifc / titan_revB.ifc)
# -----------------------------------------------------------------------------
# Both revisions share the spatial tree Project Titan > Titan Site > Titan Central
# Utility Plant > Level 1 > Chiller Hall CH-1. Rev A: duty chillers CH-1 (Tons / GPM)
# and CH-2 (same machine in kW_th / L/s). Rev B: CH-1/CH-2 unchanged (same GUIDs and
# values) plus standby CH-3 (new GUID) whose Pset_AegisChillerCapacity is omitted
# entirely: the planted missing-capacity trap (see DATASET_CONTRACT.md section D).
# =============================================================================


@dataclass(frozen=True)
class IfcChillerSpec:
    name: str
    room: str
    capacity: tuple[float, str] | None  # (value, unit); None = capacity pset omitted
    flow: tuple[float, str]  # (value, unit)


PKG_B_ROOMS: tuple[str, ...] = (PKG_B_ROOM_CHILLER_HALL,)
PKG_B_SPATIAL = IfcSpatialSpec(
    project=PKG_B_PROJECT_NAME,
    site=PKG_B_SITE_NAME,
    building=PKG_B_BUILDING_NAME,
    storey=PKG_B_STOREY_NAME,
    rooms=PKG_B_ROOMS,
)
PKG_B_CHILLER_1 = IfcChillerSpec(
    PKG_B_CH_1, PKG_B_ROOM_CHILLER_HALL, PKG_B_CH1_CAPACITY, PKG_B_CH1_FLOW
)
PKG_B_CHILLER_2 = IfcChillerSpec(
    PKG_B_CH_2, PKG_B_ROOM_CHILLER_HALL, PKG_B_CH2_CAPACITY, PKG_B_CH2_FLOW
)
PKG_B_CHILLER_3 = IfcChillerSpec(PKG_B_CH_3, PKG_B_ROOM_CHILLER_HALL, None, PKG_B_CH3_FLOW)
PKG_B_REV_A_CHILLERS: tuple[IfcChillerSpec, ...] = (PKG_B_CHILLER_1, PKG_B_CHILLER_2)
PKG_B_REV_B_CHILLERS: tuple[IfcChillerSpec, ...] = (
    PKG_B_CHILLER_1,
    PKG_B_CHILLER_2,
    PKG_B_CHILLER_3,
)
PKG_B_EXPECTED_GUIDS: dict[str, str] = {
    PKG_B_CH_1: PKG_B_GUID_CH_1,
    PKG_B_CH_2: PKG_B_GUID_CH_2,
    PKG_B_CH_3: PKG_B_GUID_CH_3,
}
# Relative tolerance for the unit-challenge check (151.42 L/s is a rounded 151.41648).
PKG_B_UNIT_CHECK_REL_TOL = 1e-4


def _chiller_property_sets(chiller: IfcChillerSpec) -> dict[str, dict[str, Any]]:
    """Expected psets for one chiller; the capacity pset is absent when ``capacity`` is None."""
    flow_value, flow_unit = chiller.flow
    psets: dict[str, dict[str, Any]] = {
        PSET_CHILLER_PERFORMANCE: {
            PARAM_CHILLED_WATER_FLOW: flow_value,
            unit_property_name(PARAM_CHILLED_WATER_FLOW): flow_unit,
        }
    }
    if chiller.capacity is not None:
        cap_value, cap_unit = chiller.capacity
        psets[PSET_CHILLER_CAPACITY] = {
            PARAM_COOLING_CAPACITY: cap_value,
            unit_property_name(PARAM_COOLING_CAPACITY): cap_unit,
        }
    return psets


def _build_package_b_ifc(path: Path, chillers: tuple[IfcChillerSpec, ...]) -> None:
    model, rooms = _new_ifc4_model(PKG_B_SPATIAL)
    created: dict[str, list[Any]] = {name: [] for name in PKG_B_ROOMS}
    for chiller in chillers:
        element = _ifc_api(
            model, "root.create_entity", ifc_class=PKG_B_CHILLER_CLASS, name=chiller.name
        )
        for pset_name, properties in _chiller_property_sets(chiller).items():
            _add_property_set(model, element, pset_name, properties)
        _add_count_quantity(model, element, QTO_CHILLER, QTO_UNIT_COUNT, PKG_B_UNITS_PER_CHILLER)
        created[chiller.room].append(element)
    _contain_in_rooms(model, rooms, created)

    _assign_stable_guids(model, PACKAGE_B_ID)
    _write_ifc_deterministic(model, path)
    logger.info("wrote %s (%d %s)", path, len(chillers), PKG_B_CHILLER_CLASS)


def generate_package_b_ifc(pkg_dir: Path) -> list[Path]:
    """Write ``titan_revA.ifc`` and ``titan_revB.ifc`` into ``pkg_dir``."""
    rev_a = pkg_dir / PKG_B_IFC_REV_A_FILENAME
    rev_b = pkg_dir / PKG_B_IFC_REV_B_FILENAME
    _build_package_b_ifc(rev_a, PKG_B_REV_A_CHILLERS)
    _build_package_b_ifc(rev_b, PKG_B_REV_B_CHILLERS)
    return [rev_a, rev_b]


def _check_unit_challenge() -> list[str]:
    """CH-2's kW_th / L/s literals must equal CH-1's Tons / GPM via Spec 1 conversions."""
    problems: list[str] = []
    ch1_cap, ch1_cap_unit = PKG_B_CH1_CAPACITY
    ch2_cap, ch2_cap_unit = PKG_B_CH2_CAPACITY
    ch2_in_tons = convert_quantity(ch2_cap, ch2_cap_unit, ch1_cap_unit)
    if not math.isclose(ch2_in_tons, ch1_cap, rel_tol=PKG_B_UNIT_CHECK_REL_TOL):
        problems.append(f"CH-2 capacity {ch2_cap} {ch2_cap_unit} = {ch2_in_tons} Tons != {ch1_cap}")
    ch1_flow, ch2_flow = normalize(*PKG_B_CH1_FLOW), normalize(*PKG_B_CH2_FLOW)
    if ch1_flow[1] != ch2_flow[1] or not math.isclose(
        ch1_flow[0], ch2_flow[0], rel_tol=PKG_B_UNIT_CHECK_REL_TOL
    ):
        problems.append(f"CH-2 flow {PKG_B_CH2_FLOW} normalizes to {ch2_flow} != {ch1_flow}")
    return problems


def _validate_package_b_revision(path: Path, chillers: tuple[IfcChillerSpec, ...]) -> list[str]:
    problems: list[str] = []
    try:
        model = load_ifc(path)
    except (FileNotFoundError, ValueError) as exc:
        return [f"{path.name}: {exc}"]
    if model.schema != "IFC4":
        problems.append(f"{path.name}: schema {model.schema!r}, expected 'IFC4'")
    all_snaps = extract_all_snapshots(model, path.stem)
    rooms = sorted(s.name for s in all_snaps if s.ifc_class == "IfcSpace")
    if rooms != sorted(PKG_B_ROOMS):
        problems.append(f"{path.name}: rooms {rooms} != {sorted(PKG_B_ROOMS)}")
    snaps = {s.name: s for s in all_snaps if s.ifc_class == PKG_B_CHILLER_CLASS}
    expected_names = sorted(c.name for c in chillers)
    if sorted(snaps) != expected_names:
        problems.append(f"{path.name}: {PKG_B_CHILLER_CLASS} {sorted(snaps)} != {expected_names}")
    for chiller in chillers:
        snap = snaps.get(chiller.name)
        if snap is None:
            continue
        label = f"{path.name}:{chiller.name}"
        if snap.ifc_guid != PKG_B_EXPECTED_GUIDS[chiller.name]:
            problems.append(
                f"{label}: GUID {snap.ifc_guid} != {PKG_B_EXPECTED_GUIDS[chiller.name]}"
            )
        location = (snap.storey, snap.room, snap.container)
        if location != (PKG_B_STOREY_NAME, chiller.room, chiller.room):
            problems.append(f"{label}: storey/room/container {location} != expected")
        actual_psets = {
            pset: {p.name: p.value for p in props} for pset, props in snap.property_sets.items()
        }
        if actual_psets != _chiller_property_sets(chiller):
            problems.append(f"{label}: property_sets {actual_psets} != expected")
        if chiller.capacity is None and PSET_CHILLER_CAPACITY in snap.property_sets:
            problems.append(f"{label}: planted trap broken, {PSET_CHILLER_CAPACITY} present")
        if snap.quantities != {QTO_UNIT_COUNT: float(PKG_B_UNITS_PER_CHILLER)}:
            problems.append(f"{label}: quantities {snap.quantities} != expected")
    return problems


def validate_package_b_ifc(pkg_dir: Path) -> list[str]:
    """Check both Titan revisions through Spec 1's unmodified IFC ingestion and diffing."""
    rev_a = pkg_dir / PKG_B_IFC_REV_A_FILENAME
    rev_b = pkg_dir / PKG_B_IFC_REV_B_FILENAME
    problems = _check_unit_challenge()
    problems += _validate_package_b_revision(rev_a, PKG_B_REV_A_CHILLERS)
    problems += _validate_package_b_revision(rev_b, PKG_B_REV_B_CHILLERS)
    if problems:
        return problems

    # Only CH-3 is ADDED; CH-1 / CH-2 persist unchanged, so they produce no delta.
    expected = {PKG_B_GUID_CH_3: ([BimChangeType.ADDED], {})}
    deltas = diff_revisions(rev_a, rev_b, "A", "B")
    actual = {d.ifc_guid: (list(d.change_types), dict(d.property_changes)) for d in deltas}
    if actual != expected:
        problems.append(f"diff_revisions(titan revA, revB) = {actual}, expected {expected}")
    return problems


# =============================================================================
# PDF helpers (shared by every spec / RFI / quote PDF generator)
# -----------------------------------------------------------------------------
# Layout rules from DATASET_CONTRACT.md sections C and I:
#   - landscape letter, 0.5 in margins, standard (non-embedded) Helvetica fonts;
#   - text only (Paragraph / Table), never rasterized;
#   - at most one Table per page, drawn with a full GRID and a header row that
#     repeats on continuation pages;
#   - fixed column widths per table type; every table cell is single-line text that
#     must fit its column (checked here), so pdfplumber returns it as one quote;
#   - ``invariant=1`` pins ReportLab's creation date and document /ID, so reruns
#     are byte-identical.
# =============================================================================

_PDF_TITLE_STYLE = ParagraphStyle(
    "AegisTitle", fontName=PDF_FONT_BOLD, fontSize=13.0, leading=17.0, spaceBefore=6, spaceAfter=6
)
_PDF_HEADING_STYLE = ParagraphStyle(
    "AegisHeading", fontName=PDF_FONT_BOLD, fontSize=11.0, leading=14.0, spaceBefore=8, spaceAfter=4
)
_PDF_BODY_STYLE = ParagraphStyle(
    "AegisBody", fontName=PDF_FONT, fontSize=PDF_BODY_FONT_SIZE, leading=13.0, spaceAfter=4
)
_PDF_HEADER_LINE_STYLE = ParagraphStyle(
    "AegisHeaderLine", fontName=PDF_FONT, fontSize=PDF_BODY_FONT_SIZE, leading=13.0
)


def pdf_title(text: str) -> Paragraph:
    return Paragraph(_xml_escape(text), _PDF_TITLE_STYLE)


def pdf_heading(text: str) -> Paragraph:
    return Paragraph(_xml_escape(text), _PDF_HEADING_STYLE)


def pdf_paragraph(text: str) -> Paragraph:
    return Paragraph(_xml_escape(text), _PDF_BODY_STYLE)


def pdf_plain_lines(lines: Sequence[str]) -> list[Flowable]:
    """One flowable per line, so each value is its own extracted text line."""
    return [Paragraph(_xml_escape(line), _PDF_HEADER_LINE_STYLE) for line in lines]


def spec_doc_header_lines(doc_id: str, authority: str, issued: str) -> list[str]:
    """Page 1 header lines of a spec / RFI / addendum PDF (contract section A)."""
    if authority not in SPEC_AUTHORITIES:
        raise DatasetValidationError(f"{doc_id}: authority {authority!r} not in {SPEC_AUTHORITIES}")
    return [
        f"{DOC_HEADER_DOC_ID}{doc_id}",
        f"{DOC_HEADER_AUTHORITY}{authority}",
        f"{DOC_HEADER_ISSUED}{issued}",
    ]


def pdf_table(
    header: Sequence[str], rows: Sequence[Sequence[str]], col_widths: Sequence[float]
) -> Table:
    """GRID table with a repeating header row and fixed, fit-checked column widths.

    Raises ``DatasetValidationError`` if a row has the wrong arity or a cell's text would
    overflow its column (overflowing text could cross a grid line and be split or lost by
    pdfplumber). Empty-string cells are allowed (contract "blank" price cells).
    """
    width = len(header)
    if len(col_widths) != width:
        raise DatasetValidationError(f"{len(col_widths)} column widths for {width} columns")
    data = [list(header)]
    for row in rows:
        if len(row) != width:
            raise DatasetValidationError(f"row {list(row)} has {len(row)} cells, expected {width}")
        data.append(list(row))
    for row_idx, row in enumerate(data):
        font = PDF_FONT_BOLD if row_idx == 0 else PDF_FONT
        for text, col_width in zip(row, col_widths, strict=True):
            if "\n" in text:
                raise DatasetValidationError(f"table cell {text!r} must be single-line")
            needed = stringWidth(text, font, PDF_TABLE_FONT_SIZE) + 2 * PDF_TABLE_CELL_PADDING_PT
            if needed > col_width:
                raise DatasetValidationError(
                    f"table cell {text!r} needs {needed:.1f} pt, column is {col_width} pt"
                )
    table = Table(data, colWidths=list(col_widths), repeatRows=1, hAlign="LEFT")
    table.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), PDF_GRID_LINE_WIDTH, colors.black),
                ("FONTNAME", (0, 0), (-1, 0), PDF_FONT_BOLD),
                ("FONTNAME", (0, 1), (-1, -1), PDF_FONT),
                ("FONTSIZE", (0, 0), (-1, -1), PDF_TABLE_FONT_SIZE),
                ("LEFTPADDING", (0, 0), (-1, -1), PDF_TABLE_CELL_PADDING_PT),
                ("RIGHTPADDING", (0, 0), (-1, -1), PDF_TABLE_CELL_PADDING_PT),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ]
        )
    )
    return table


def requirement_schedule_table(rows: Sequence[RequirementRow]) -> Table:
    return pdf_table(
        REQUIREMENT_SCHEDULE_HEADER, [r.cells() for r in rows], REQUIREMENT_SCHEDULE_COL_WIDTHS
    )


def bid_form_table(rows: Sequence[BidFormRow]) -> Table:
    return pdf_table(BID_FORM_HEADER, [r.cells() for r in rows], BID_FORM_COL_WIDTHS)


def render_pdf(
    path: Path, doc_id: str, pages: Sequence[Sequence[Flowable]], *, title: str, subject: str
) -> int:
    """Render ``pages`` (each starts on a new physical page) to ``path``; return page count.

    ``doc_id`` must equal the filename stem (Spec 1 ``parse_pdf`` derives doc_id from it).
    A logical page holds at most one ``Table``; a long table may continue onto following
    physical pages (header row repeated), so the returned count can exceed ``len(pages)``.
    """
    if path.stem != doc_id:
        raise DatasetValidationError(f"{path.name}: doc_id {doc_id!r} must equal the file stem")
    if not pages:
        raise DatasetValidationError(f"{path.name}: no pages to render")
    story: list[Flowable] = []
    for page_idx, page in enumerate(pages):
        if sum(isinstance(f, Table) for f in page) > 1:
            raise DatasetValidationError(f"{path.name}: page {page_idx + 1} has more than 1 table")
        if page_idx:
            story.append(PageBreak())
        story.extend(page)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = SimpleDocTemplate(
        str(path),
        pagesize=PDF_PAGE_SIZE,
        leftMargin=PDF_MARGIN_PT,
        rightMargin=PDF_MARGIN_PT,
        topMargin=PDF_MARGIN_PT,
        bottomMargin=PDF_MARGIN_PT,
        title=title,
        author=PDF_AUTHOR,
        subject=subject,
        creator=PDF_CREATOR,
        keywords=doc_id,
        invariant=1,
    )
    doc.build(story)
    return int(doc.page)


def _pdf_page_count(path: Path) -> int:
    with pdfplumber.open(path) as pdf:
        return len(pdf.pages)


def _x_center(bbox: tuple[float, float, float, float]) -> float:
    return (bbox[0] + bbox[2]) / 2.0


def validate_pdf_table(
    citations: Sequence[ProvenanceCitation], doc_label: str, expected: PdfTableExpectation
) -> list[str]:
    """Check one table's cells via ``parse_pdf`` citations (contract section C/I rules).

    - every header cell is a ``pdf_table`` citation on ``page_no`` with ``row_idx`` 0 and bbox;
    - data row ``i`` (0-based in ``expected.rows``) has ``row_idx`` ``i + 1``;
    - each non-blank cell's bbox x-center lies inside its header cell's x-range (column
      recovery by x-range works);
    - a blank cell has no citation inside its column's x-range for that row.
    """
    label = f"{doc_label} p{expected.page_no} {expected.label}"
    cells = [
        c
        for c in citations
        if c.source_type == "pdf_table" and c.page_no == expected.page_no and c.bbox is not None
    ]
    problems: list[str] = []
    col_ranges: list[tuple[float, float] | None] = []
    for text in expected.header:
        match = [c for c in cells if c.row_idx == 0 and c.quote == text]
        if len(match) != 1:
            problems.append(f"{label}: header cell {text!r} found {len(match)} times at row_idx 0")
            col_ranges.append(None)
            continue
        bbox = match[0].bbox
        assert bbox is not None
        col_ranges.append((bbox[0], bbox[2]))
    if problems:
        return problems

    for i, row in enumerate(expected.rows):
        row_idx = i + 1
        row_cells = [c for c in cells if c.row_idx == row_idx]
        for col, text in enumerate(row):
            x_range = col_ranges[col]
            assert x_range is not None
            in_col = [
                c
                for c in row_cells
                if c.bbox is not None and x_range[0] <= _x_center(c.bbox) <= x_range[1]
            ]
            if not text.strip():
                if in_col:
                    problems.append(
                        f"{label}: blank cell row_idx {row_idx} col {expected.header[col]!r} "
                        f"has citation {in_col[0].quote!r}"
                    )
                continue
            if [c.quote for c in in_col] != [text.strip()]:
                problems.append(
                    f"{label}: row_idx {row_idx} col {expected.header[col]!r} expected "
                    f"{text!r}, got {[c.quote for c in in_col]}"
                )
    extra = [c for c in cells if c.row_idx is not None and c.row_idx > len(expected.rows)]
    if extra:
        problems.append(f"{label}: unexpected rows beyond {len(expected.rows)}: {extra[0].quote!r}")
    return problems


def validate_pdf_artifact(
    path: Path,
    *,
    doc_id: str,
    page_count: int,
    page1_lines: Sequence[str],
    tables: Sequence[PdfTableExpectation],
    page_substrings: dict[int, Sequence[str]] | None = None,
) -> list[str]:
    """Re-parse ``path`` with Spec 1's unmodified ``parse_pdf`` (offline) and check it.

    Checks doc_id == stem, physical page count, exact page-1 header lines, optional
    substrings per page, and every expected table via ``validate_pdf_table``.
    """
    if not path.is_file():
        return [f"{path.name}: missing"]
    problems: list[str] = []
    if path.stem != doc_id:
        problems.append(f"{path.name}: stem != doc_id {doc_id!r}")
    actual_pages = _pdf_page_count(path)
    if actual_pages != page_count:
        problems.append(f"{path.name}: {actual_pages} pages, expected {page_count}")
    citations = parse_pdf(path, airgap_strict=True)
    bad_ids = sorted({c.doc_id for c in citations if c.doc_id != doc_id})
    if bad_ids:
        problems.append(f"{path.name}: citation doc_ids {bad_ids} != {doc_id!r}")
    page_text = {c.page_no: c.quote for c in citations if c.source_type == "pdf_text" and c.page_no}
    if sorted(page_text) != list(range(1, page_count + 1)):
        problems.append(f"{path.name}: pdf_text pages {sorted(page_text)} != 1..{page_count}")
    page1 = page_text.get(1, "").splitlines()
    for line in page1_lines:
        if line not in page1:
            problems.append(f"{path.name}: page 1 lacks header line {line!r}")
    for page_no, substrings in sorted((page_substrings or {}).items()):
        for substring in substrings:
            if substring not in page_text.get(page_no, ""):
                problems.append(f"{path.name}: page {page_no} lacks {substring!r}")
    for table in tables:
        problems.extend(validate_pdf_table(citations, path.name, table))
    return problems


# =============================================================================
# Package A: Project Hyperion documents (Spec_Div26_262413.pdf / RFI_104_Addendum.pdf)
# -----------------------------------------------------------------------------
# Requirement and Bid Form rows below are the single source of truth: the PDFs are
# rendered from them and later y_gold generation (task 5.5) reads them.
# =============================================================================

_UNITLESS = NO_VALUE

PKG_A_SPEC_REQUIREMENTS: tuple[RequirementRow, ...] = (
    RequirementRow(
        PKG_A_CLAUSE_SYSTEM_VOLTAGE,
        PARAM_SYSTEM_VOLTAGE,
        "==",
        format_spec_number(PKG_A_SYSTEM_VOLTAGE_V),
        "V",
        PKG_A_BOARD_CLASS,
        "2.2.A",
    ),
    RequirementRow(
        PKG_A_CLAUSE_SCCR_BASE,
        PARAM_SCCR,
        ">=",
        format_spec_number(PKG_A_SPEC_BASE_SCCR_KA),
        "kA",
        PKG_A_BOARD_CLASS,
        "2.2.B",
    ),
    RequirementRow(
        PKG_A_CLAUSE_BUSBAR_MATERIAL,
        PARAM_BUSBAR_MATERIAL,
        "enum_in",
        BUSBAR_COPPER,
        _UNITLESS,
        PKG_A_BOARD_CLASS,
        "2.3.A",
    ),
)

PKG_A_RFI_REQUIREMENTS: tuple[RequirementRow, ...] = (
    RequirementRow(
        PKG_A_CLAUSE_SCCR_RFI,
        PARAM_SCCR,
        ">=",
        format_spec_number(PKG_A_RFI_SCCR_KA),
        "kA",
        PKG_A_BOARD_CLASS,
        "R1",
    ),
    RequirementRow(
        PKG_A_CLAUSE_DUAL_FEED_ATS,
        PARAM_DUAL_FEED_ATS,
        "flag",
        FLAG_TRUE,
        _UNITLESS,
        NO_VALUE,  # boards carry no dual_feed_ats property; checked against vendor declarations
        "R2",
    ),
)

PKG_A_SPEC_BID_FORM: tuple[BidFormRow, ...] = (
    BidFormRow(
        PKG_A_ITEM_SWGR_SECTION,
        "Low-voltage main switchgear assembly (section/bay)",
        "section",
        PKG_A_BOARD_CLASS,
        CWICR_DIV26_ADDITIONAL_SWGR_BAY,
    ),
    BidFormRow(PKG_A_ITEM_BUSWAY_TAP_BOX, "Busway tap box", "EA", "1", NO_VALUE),
    BidFormRow(
        PKG_A_ITEM_SPARE_FUSES,
        "Spare fuses (one set per section)",
        "set",
        PKG_A_BOARD_CLASS,
        NO_VALUE,
    ),
    BidFormRow(
        PKG_A_ITEM_SEISMIC_ANCHORING,
        "Seismic anchoring",
        "section",
        PKG_A_BOARD_CLASS,
        CWICR_DIV26_SEISMIC_ANCHORING,
    ),
    BidFormRow(PKG_A_ITEM_FREIGHT, "Freight to site", "LS", QUANTITY_BASIS_LS, CWICR_DIV26_FREIGHT),
    BidFormRow(
        PKG_A_ITEM_CRANE_RIGGING,
        "Crane rigging and setting",
        "LS",
        QUANTITY_BASIS_LS,
        CWICR_DIV26_CRANE_RIGGING,
    ),
    BidFormRow(
        PKG_A_ITEM_FWT,
        "Factory witness testing (FWT)",
        "LS",
        QUANTITY_BASIS_LS,
        CWICR_DIV26_FACTORY_WITNESS_TEST,
    ),
)

PKG_A_RFI_BID_FORM: tuple[BidFormRow, ...] = (
    BidFormRow(
        PKG_A_ITEM_DUAL_FEED_ATS,
        "Dual-feed automatic transfer switch (ATS)",
        "EA",
        "1",
        NO_VALUE,
    ),
)

# Package bid form = union of every document's Bid Form rows, keyed by Item Code.
PKG_A_BID_FORM: tuple[BidFormRow, ...] = PKG_A_SPEC_BID_FORM + PKG_A_RFI_BID_FORM

_BID_FORM_NOTE_QUANTITY_BASIS = (
    "Quantity Basis: an IFC class name means the count of that class's elements in the "
    "governing (latest) BIM revision; a number is a literal quantity; LS is lump sum."
)
_BID_FORM_NOTE_CWICR = (
    "A CWICR Ref is the owner's plug-cost reference used when an item is excluded, blank, or TBD."
)
_BID_FORM_NOTE = (
    f"{_BID_FORM_NOTE_QUANTITY_BASIS} For this Bid Form one section (bay) equals one "
    f"{PKG_A_BOARD_CLASS} assembly element. {_BID_FORM_NOTE_CWICR}"
)


def _section_page_ref(section_pages: dict[str, int], section: str) -> str:
    """Human page reference into a base spec for one section, e.g. ``page 2``."""
    return f"page {section_pages[section]}"


def _sections_by_page(section_pages: dict[str, int]) -> dict[int, tuple[str, ...]]:
    """Invert ``{section: page}`` into ``{page: sections}`` (page-substring validation)."""
    by_page: dict[int, list[str]] = {}
    for section, page_no in section_pages.items():
        by_page.setdefault(page_no, []).append(section)
    return {page_no: tuple(sections) for page_no, sections in by_page.items()}


def _spec_page(section: str) -> str:
    """Human page reference into the Package A base spec for one section."""
    return _section_page_ref(PKG_A_SPEC_SECTION_PAGES, section)


def _package_a_spec_pages() -> list[list[Flowable]]:
    header = spec_doc_header_lines(PKG_A_SPEC_DOC_ID, PKG_A_SPEC_AUTHORITY, PKG_A_SPEC_ISSUED)
    page1: list[Flowable] = [
        *pdf_plain_lines(header),
        pdf_title("SECTION 26 24 13 - SWITCHBOARDS / LOW-VOLTAGE MAIN SWITCHGEAR"),
        pdf_paragraph(
            f"{PKG_A_PROJECT_NAME} - {PKG_A_BUILDING_NAME}, {PKG_A_STOREY_NAME}, "
            f"{PKG_A_ROOM_2A} and {PKG_A_ROOM_2B}."
        ),
        pdf_heading("PART 1 - GENERAL"),
        pdf_paragraph(
            "1.1 SUMMARY. This Section specifies the 480 V, 3-phase, 4-wire low-voltage main "
            f"switchgear lineup for {PKG_A_PROJECT_NAME}. Switchgear assemblies are modeled as "
            f"{PKG_A_BOARD_CLASS} elements in the project BIM; quantities are taken from the "
            "governing (latest) BIM revision."
        ),
        pdf_paragraph(
            "1.2 REFERENCES. UL 1558 (metal-enclosed low-voltage power circuit breaker "
            "switchgear); ANSI/IEEE C37.20.1; NFPA 70."
        ),
        pdf_paragraph(
            "1.3 SCOPE OF WORK. The vendor's scope includes freight to site, crane rigging and "
            "setting, seismic anchoring of every section, factory witness testing (FWT), and one "
            "set of spare fuses per section. Each scope item shall be priced on the Bid Form "
            f"(page {PKG_A_SPEC_BID_FORM_PAGE}); no scope item shall be excluded by footnote."
        ),
        pdf_paragraph(
            "1.4 SUBMITTALS. Submit a Technical Compliance Declaration stating, for every "
            f"parameter in the Requirement Schedule (page {PKG_A_SPEC_REQ_SCHEDULE_PAGE}), the "
            "declared value and unit."
        ),
        pdf_paragraph(
            "1.5 ORDER OF PRECEDENCE. Addenda and RFI responses issued after this Section "
            "supersede the clauses they reference. The Requirement Schedule governs over "
            "narrative text."
        ),
    ]
    page2: list[Flowable] = [
        pdf_heading("PART 2 - PRODUCTS"),
        pdf_paragraph(
            "2.1 GENERAL. Equipment shall be new, of current manufacture, and listed for the "
            "application. A proposed equivalent shall meet every requirement in the Requirement "
            "Schedule."
        ),
        pdf_heading("2.2 RATINGS"),
        pdf_paragraph(
            f"2.2.A System voltage: {format_spec_number(PKG_A_SYSTEM_VOLTAGE_V)} V, 3-phase, "
            "4-wire, 60 Hz."
        ),
        pdf_paragraph(
            "2.2.B Short-circuit current rating (SCCR): the assembly shall have an SCCR of not "
            f"less than {format_spec_number(PKG_A_SPEC_BASE_SCCR_KA)} kA symmetrical at "
            f"{format_spec_number(PKG_A_SYSTEM_VOLTAGE_V)} V."
        ),
        pdf_heading("2.3 BUS"),
        pdf_paragraph(
            f"2.3.A Busbar material: {BUSBAR_COPPER.lower()}. {BUSBAR_ALUMINUM} bus is not "
            "acceptable."
        ),
        pdf_heading("2.4 ACCESSORIES"),
        pdf_paragraph(
            "2.4.A Spare fuses: provide one set of spare fuses per section, turned over to the "
            "owner at substantial completion."
        ),
    ]
    page3: list[Flowable] = [
        pdf_heading("PART 3 - EXECUTION"),
        pdf_paragraph(
            "3.1 DELIVERY AND RIGGING. Freight to site and crane rigging and setting of all "
            "sections are within the vendor's scope."
        ),
        pdf_paragraph(
            "3.2 INSTALLATION. Provide seismic anchoring for each section per the structural "
            "seismic design."
        ),
        pdf_paragraph(
            "3.3 FACTORY QUALITY CONTROL. Factory witness testing (FWT) of the complete lineup, "
            "witnessed by the owner before shipment, is within the vendor's scope."
        ),
        pdf_paragraph(
            "3.4 REQUIREMENT SCHEDULE AND BID FORM. The Requirement Schedule (page "
            f"{PKG_A_SPEC_REQ_SCHEDULE_PAGE}) lists every measurable requirement of this "
            f"Section. The Bid Form (page {PKG_A_SPEC_BID_FORM_PAGE}) lists the owner-defined "
            "line items each quote shall price."
        ),
    ]
    page4: list[Flowable] = [
        pdf_heading("REQUIREMENT SCHEDULE - SECTION 26 24 13"),
        requirement_schedule_table(PKG_A_SPEC_REQUIREMENTS),
    ]
    page5: list[Flowable] = [
        pdf_heading("BID FORM - SECTION 26 24 13"),
        pdf_paragraph(_BID_FORM_NOTE),
        bid_form_table(PKG_A_SPEC_BID_FORM),
    ]
    return [page1, page2, page3, page4, page5]


def _package_a_rfi_pages() -> list[list[Flowable]]:
    header = spec_doc_header_lines(PKG_A_RFI_DOC_ID, PKG_A_RFI_AUTHORITY, PKG_A_RFI_ISSUED)
    sccr_ref = f"Section 2.2.B ({PKG_A_SPEC_DOC_ID}, {_spec_page('2.2.B')})"
    page1: list[Flowable] = [
        *pdf_plain_lines(header),
        pdf_title("RFI No. 104 - ADDENDUM TO SECTION 26 24 13"),
        pdf_paragraph(
            f"{PKG_A_PROJECT_NAME}. References: {PKG_A_SPEC_DOC_ID} (Section 26 24 13); BIM "
            f"revision {PKG_A_IFC_REV_B_DOC_ID}."
        ),
        pdf_heading("Q1 - SHORT-CIRCUIT CURRENT RATING"),
        pdf_paragraph(
            f"Q1. {sccr_ref} requires an SCCR of not less than "
            f"{format_spec_number(PKG_A_SPEC_BASE_SCCR_KA)} kA. BIM revision "
            f"{PKG_A_IFC_REV_B_DOC_ID} models the main switchgear at "
            f"{format_spec_number(PKG_A_REV_B_SCCR_KA)} kA. Which rating governs?"
        ),
        pdf_paragraph(
            f"R1. The SCCR shall be not less than {format_spec_number(PKG_A_RFI_SCCR_KA)} kA "
            f"symmetrical at {format_spec_number(PKG_A_SYSTEM_VOLTAGE_V)} V. Requirement "
            f"{PKG_A_CLAUSE_SCCR_RFI} supersedes clause {PKG_A_CLAUSE_SCCR_BASE} of {sccr_ref} "
            "in full."
        ),
        pdf_heading("Q2 - DUAL-FEED TRANSFER"),
        pdf_paragraph("Q2. Is automatic transfer between the two utility feeds required?"),
        pdf_paragraph(
            "R2. Yes. A dual-feed automatic transfer switch (ATS) is required (requirement "
            f"{PKG_A_CLAUSE_DUAL_FEED_ATS}). Price it as Bid Form item {PKG_A_ITEM_DUAL_FEED_ATS} "
            f"(page {PKG_A_RFI_BID_FORM_PAGE} of this addendum), in addition to items "
            f"{PKG_A_SPEC_BID_FORM[0].item_code} through {PKG_A_SPEC_BID_FORM[-1].item_code} of "
            f"the Bid Form ({PKG_A_SPEC_DOC_ID}, page {PKG_A_SPEC_BID_FORM_PAGE})."
        ),
        pdf_paragraph("All other requirements of Section 26 24 13 remain unchanged."),
    ]
    page2: list[Flowable] = [
        pdf_heading("REQUIREMENT SCHEDULE - RFI No. 104"),
        requirement_schedule_table(PKG_A_RFI_REQUIREMENTS),
    ]
    page3: list[Flowable] = [
        pdf_heading("BID FORM ADDITION - RFI No. 104"),
        pdf_paragraph(_BID_FORM_NOTE),
        bid_form_table(PKG_A_RFI_BID_FORM),
    ]
    return [page1, page2, page3]


PKG_A_DOCUMENTS: tuple[SpecDocument, ...] = (
    SpecDocument(
        filename=PKG_A_SPEC_FILENAME,
        doc_id=PKG_A_SPEC_DOC_ID,
        authority=PKG_A_SPEC_AUTHORITY,
        issued=PKG_A_SPEC_ISSUED,
        title="Section 26 24 13 - Switchboards / Low-Voltage Main Switchgear",
        page_count=PKG_A_SPEC_PAGE_COUNT,
        build_pages=_package_a_spec_pages,
        requirements=PKG_A_SPEC_REQUIREMENTS,
        requirement_page=PKG_A_SPEC_REQ_SCHEDULE_PAGE,
        bid_form=PKG_A_SPEC_BID_FORM,
        bid_form_page=PKG_A_SPEC_BID_FORM_PAGE,
        bid_form_label="Bid Form",
        page_substrings=_sections_by_page(PKG_A_SPEC_SECTION_PAGES),
    ),
    SpecDocument(
        filename=PKG_A_RFI_FILENAME,
        doc_id=PKG_A_RFI_DOC_ID,
        authority=PKG_A_RFI_AUTHORITY,
        issued=PKG_A_RFI_ISSUED,
        title="RFI No. 104 - Addendum to Section 26 24 13",
        page_count=PKG_A_RFI_PAGE_COUNT,
        build_pages=_package_a_rfi_pages,
        requirements=PKG_A_RFI_REQUIREMENTS,
        requirement_page=PKG_A_RFI_REQ_SCHEDULE_PAGE,
        bid_form=PKG_A_RFI_BID_FORM,
        bid_form_page=PKG_A_RFI_BID_FORM_PAGE,
        bid_form_label="Bid Form Addition",
        page_substrings={
            1: (PKG_A_CLAUSE_SCCR_BASE, f"{PKG_A_SPEC_DOC_ID}, {_spec_page('2.2.B')}"),
        },
    ),
)


def generate_spec_documents(
    pkg_dir: Path, documents: Sequence[SpecDocument], *, subject: str
) -> list[Path]:
    """Check a package's Requirement / Bid Form rows, then render each spec-type PDF.

    Raises ``DatasetValidationError`` if a rendered page count differs from the declared one
    (page references inside the documents would then be wrong).
    """
    _check_requirement_rows([r for d in documents for r in d.requirements])
    _check_bid_form_rows([r for d in documents for r in d.bid_form])
    written: list[Path] = []
    for document in documents:
        path = pkg_dir / document.filename
        page_count = render_pdf(
            path, document.doc_id, document.build_pages(), title=document.title, subject=subject
        )
        if page_count != document.page_count:
            raise DatasetValidationError(
                f"{path.name}: rendered {page_count} pages, expected {document.page_count} "
                "(page references in the documents would be wrong)"
            )
        logger.info("wrote %s (%d pages)", path, page_count)
        written.append(path)
    return written


def validate_spec_documents(pkg_dir: Path, documents: Sequence[SpecDocument]) -> list[str]:
    """Re-parse each spec-type PDF with Spec 1's unmodified ``parse_pdf`` (airgap strict)."""
    problems: list[str] = []
    for document in documents:
        tables = [
            PdfTableExpectation(
                "Requirement Schedule",
                document.requirement_page,
                REQUIREMENT_SCHEDULE_HEADER,
                tuple(r.cells() for r in document.requirements),
            )
        ]
        if document.bid_form:
            assert document.bid_form_page is not None
            tables.append(
                PdfTableExpectation(
                    document.bid_form_label,
                    document.bid_form_page,
                    BID_FORM_HEADER,
                    tuple(r.cells() for r in document.bid_form),
                )
            )
        problems += validate_pdf_artifact(
            pkg_dir / document.filename,
            doc_id=document.doc_id,
            page_count=document.page_count,
            page1_lines=spec_doc_header_lines(document.doc_id, document.authority, document.issued),
            tables=tables,
            page_substrings=document.page_substrings,
        )
    return problems


def generate_package_a_docs(pkg_dir: Path) -> list[Path]:
    """Write ``Spec_Div26_262413.pdf`` and ``RFI_104_Addendum.pdf`` into ``pkg_dir``."""
    return generate_spec_documents(pkg_dir, PKG_A_DOCUMENTS, subject=PKG_A_PROJECT_NAME)


def _check_requirement_rows(rows: Sequence[RequirementRow]) -> None:
    """Fail fast if a Requirement Schedule row breaks contract section A."""
    problems: list[str] = []
    ids = [r.clause_id for r in rows]
    problems += [f"duplicate Clause ID {c!r}" for c in sorted({c for c in ids if ids.count(c) > 1})]
    for r in rows:
        if r.parameter not in PARAMETER_VOCABULARY:
            problems.append(f"{r.clause_id}: parameter {r.parameter!r} not in vocabulary")
        if r.operator not in SPEC_OPERATORS:
            problems.append(f"{r.clause_id}: operator {r.operator!r} not allowed")
        if r.operator == "flag" and r.required_value not in (FLAG_TRUE, FLAG_FALSE):
            problems.append(f"{r.clause_id}: flag value {r.required_value!r}")
        if r.operator in NUMERIC_OPERATORS:
            parts = (
                r.required_value.split(RANGE_SEPARATOR)
                if r.operator == "range"
                else [r.required_value]
            )
            try:
                [float(p) for p in parts]
            except ValueError:
                problems.append(f"{r.clause_id}: non-numeric {r.required_value!r}")
            if r.unit == NO_VALUE:
                problems.append(f"{r.clause_id}: numeric operator needs a unit")
        if r.operator in ("flag", "enum_in") and r.unit != NO_VALUE:
            problems.append(f"{r.clause_id}: {r.operator} must use unit {NO_VALUE!r}")
    if problems:
        raise DatasetValidationError("; ".join(problems))


def _check_bid_form_rows(rows: Sequence[BidFormRow]) -> None:
    """Fail fast if Item Codes repeat across a package's Bid Forms or a CWICR Ref is unknown."""
    codes = [r.item_code for r in rows]
    known_cwicr = {r.cwicr_id for r in CWICR_RATES}
    problems = [
        f"duplicate Item Code {c!r}" for c in sorted({c for c in codes if codes.count(c) > 1})
    ]
    problems += [
        f"{r.item_code}: unknown CWICR Ref {r.cwicr_ref!r}"
        for r in rows
        if r.cwicr_ref != NO_VALUE and r.cwicr_ref not in known_cwicr
    ]
    if problems:
        raise DatasetValidationError("; ".join(problems))


def validate_package_a_docs(pkg_dir: Path) -> list[str]:
    """Re-parse both Hyperion documents with Spec 1's unmodified ``parse_pdf``."""
    return validate_spec_documents(pkg_dir, PKG_A_DOCUMENTS)


# =============================================================================
# Package A: Project Hyperion schedule (task 5.3)
# -----------------------------------------------------------------------------
# ``schedule_cpm.json`` per DATASET_CONTRACT.md section F. ``nodes`` / ``distributions``
# hold exactly the ``BomScheduleNode`` / ``RiskDistribution`` fields so a specialist can
# pass them straight to Spec 1 ``schedule_mc.simulate``. Node order is fixed with the vendor
# node after every OFCI node: ``simulate`` draws samples in node input order, so the OFCI
# samples (and every node that does not depend on the vendor node) are identical for all
# vendors.
# =============================================================================

SCHEDULE_NODE_FIELDS: frozenset[str] = frozenset(BomScheduleNode.model_fields)
SCHEDULE_DISTRIBUTION_FIELDS: frozenset[str] = frozenset(RiskDistribution.model_fields)
SCHEDULE_TOP_LEVEL_FIELDS: frozenset[str] = frozenset(
    {
        "award_week",
        "ld_milestone_node_id",
        "ld_per_day_usd",
        "milestones",
        "nodes",
        "distributions",
        "notes",
        "ofci_node_ids",
        "package_id",
        "schema_version",
        "vendor_lead_time_distribution_kind",
        "vendor_lead_time_equipment_category",
        "vendor_lead_time_node_id",
        "vendor_lead_time_risk_driver",
    }
)
SCHEDULE_SCHEMA_VERSION = 1
# OEM catalog categories a vendor node's equipment may map to (contract sections F and J8).
OEM_EQUIPMENT_CATEGORIES: tuple[str, ...] = (
    OEM_CAT_LV_SWITCHGEAR,
    OEM_CAT_LV_SWITCHBOARD,
    OEM_CAT_LV_POWER_CIRCUIT_BREAKER,
    OEM_CAT_CENTRIFUGAL_CHILLER,
)

PKG_A_SCHEDULE_NODES: tuple[BomScheduleNode, ...] = (
    BomScheduleNode(
        node_id=PKG_A_NODE_OFCI_XFMR,
        description="OFCI utility service transformer delivered and set (owner-furnished)",
        depends_on=[],
        is_critical_path=True,
        supplier_lead_time_weeks_p50=PKG_A_OFCI_XFMR_PLAN_WEEK,
    ),
    BomScheduleNode(
        node_id=PKG_A_NODE_OFCI_UPS,
        description="OFCI UPS modules delivered to site (owner-furnished)",
        depends_on=[],
        is_critical_path=False,
        supplier_lead_time_weeks_p50=PKG_A_OFCI_UPS_PLAN_WEEK,
    ),
    BomScheduleNode(
        node_id=PKG_A_NODE_SWGR_DELIVERY,
        description="Vendor-furnished LV main switchgear delivered to site (need-by week)",
        depends_on=[],
        is_critical_path=True,
        supplier_lead_time_weeks_p50=PKG_A_SWGR_NEED_BY_WEEK,
    ),
    BomScheduleNode(
        node_id=PKG_A_NODE_M14,
        description=f"{PKG_A_M14_NAME} (zero-float milestone, LD applies)",
        depends_on=[PKG_A_NODE_SWGR_DELIVERY, PKG_A_NODE_OFCI_XFMR],
        is_critical_path=True,
        supplier_lead_time_weeks_p50=PKG_A_M14_TARGET_WEEK,
    ),
    BomScheduleNode(
        node_id=PKG_A_NODE_M16,
        description=f"{PKG_A_M16_NAME} (no LD; not fed by switchgear)",
        depends_on=[PKG_A_NODE_OFCI_UPS],
        is_critical_path=False,
        supplier_lead_time_weeks_p50=PKG_A_M16_TARGET_WEEK,
    ),
)

# OFCI delay distributions (absolute weeks from award). The vendor node has none here.
PKG_A_SCHEDULE_DISTRIBUTIONS: tuple[RiskDistribution, ...] = (
    RiskDistribution(
        node_id=PKG_A_NODE_OFCI_XFMR,
        kind="triangular",
        low_weeks=32.0,
        mode_weeks=PKG_A_OFCI_XFMR_PLAN_WEEK,
        high_weeks=44.0,
        risk_driver=PKG_A_RISK_XFMR,
    ),
    RiskDistribution(
        node_id=PKG_A_NODE_OFCI_UPS,
        kind="triangular",
        low_weeks=40.0,
        mode_weeks=PKG_A_OFCI_UPS_PLAN_WEEK,
        high_weeks=52.0,
        risk_driver=PKG_A_RISK_UPS,
    ),
)

PKG_A_SCHEDULE_MILESTONES: dict[str, dict[str, Any]] = {
    PKG_A_NODE_M14: {
        "float_weeks": 0,
        "ld_applies": True,
        "name": PKG_A_M14_NAME,
        "target_week": PKG_A_M14_TARGET_WEEK,
    },
    PKG_A_NODE_M16: {
        "float_weeks": 0,
        "ld_applies": False,
        "name": PKG_A_M16_NAME,
        "target_week": PKG_A_M16_TARGET_WEEK,
    },
}

SCHEDULE_NOTES: tuple[str, ...] = (
    "All week values are absolute week numbers from award (award_week = 0), not durations.",
    "Spec 1 schedule_mc.simulate: node completion = max(own sample, dependency completions); "
    "durations do not add along depends_on edges.",
    "A node without a distribution completes deterministically at its "
    "supplier_lead_time_weeks_p50 (for milestones this is the target week).",
    "slip_days = (P80 - supplier_lead_time_weeks_p50) * 7; "
    "LD = max(0, slip_days) * ld_per_day_usd.",
    "simulate computes ld_exposure_usd for every node; only the ld_milestone_node_id forecast "
    "is contractual LD exposure.",
    "vendor_lead_time_node_id has no distribution in this file; build it per vendor from the "
    "quote cover 'Lead Time: <low>-<high> weeks ARO (most likely <mode>)' line, taken "
    "literally, with kind vendor_lead_time_distribution_kind and risk_driver "
    "vendor_lead_time_risk_driver.",
    "is_critical_path marks the zero-float path to the LD milestone (ld_milestone_node_id).",
    "Node order is significant: simulate draws samples in node input order and the vendor node "
    "comes after every OFCI node, so OFCI samples are identical across vendors.",
    "vendor_lead_time_equipment_category is the oem_equivalents.json category of the equipment "
    "the vendor node delivers; OEM equivalents are searched only within that category.",
)


def vendor_lead_time_distribution(
    node_id: str, lead_time_weeks: tuple[int, int, int]
) -> RiskDistribution:
    """Vendor-node RiskDistribution from a quote-cover ``(low, mode, high)``, taken literally."""
    low, mode, high = lead_time_weeks
    return RiskDistribution(
        node_id=node_id,
        kind=VENDOR_LEAD_TIME_DISTRIBUTION_KIND,
        low_weeks=float(low),
        mode_weeks=float(mode),
        high_weeks=float(high),
        risk_driver=VENDOR_LEAD_TIME_RISK_DRIVER,
    )


@dataclass(frozen=True)
class ScheduleScenario:
    """Scenario definition of one package's ``schedule_cpm.json`` (contract section F).

    ``isolated_node_ids`` are nodes that must NOT be downstream of the vendor node (localized
    delay propagation, Req 11.3); ``vendor_lead_times`` is the per-vendor quote-cover
    ``(low, mode, high)`` used to build the vendor-node distribution at runtime.
    ``vendor_equipment_category`` is the OEM catalog category of the equipment the vendor node
    delivers (written as ``vendor_lead_time_equipment_category``; contract section J8).
    """

    package_id: str
    award_week: int
    ld_per_day_usd: float
    nodes: tuple[BomScheduleNode, ...]
    distributions: tuple[RiskDistribution, ...]
    milestones: dict[str, dict[str, Any]]
    ld_milestone_node_id: str
    vendor_lead_time_node_id: str
    ofci_node_ids: tuple[str, ...]
    isolated_node_ids: tuple[str, ...]
    vendor_lead_times: dict[str, tuple[int, int, int]]
    expected_vendor_ids: frozenset[str]
    vendor_equipment_category: str


PKG_A_SCHEDULE = ScheduleScenario(
    package_id=PACKAGE_A_ID,
    award_week=PKG_A_AWARD_WEEK,
    ld_per_day_usd=PKG_A_LD_PER_DAY_USD,
    nodes=PKG_A_SCHEDULE_NODES,
    distributions=PKG_A_SCHEDULE_DISTRIBUTIONS,
    milestones=PKG_A_SCHEDULE_MILESTONES,
    ld_milestone_node_id=PKG_A_NODE_M14,
    vendor_lead_time_node_id=PKG_A_NODE_SWGR_DELIVERY,
    ofci_node_ids=(PKG_A_NODE_OFCI_XFMR, PKG_A_NODE_OFCI_UPS),
    isolated_node_ids=(PKG_A_NODE_M16,),
    vendor_lead_times=PKG_A_VENDOR_LEAD_TIMES,
    expected_vendor_ids=frozenset({VENDOR_APEX, VENDOR_VOLTCORE, VENDOR_MERIDIAN, VENDOR_NEXUS}),
    vendor_equipment_category=OEM_CAT_LV_SWITCHGEAR,  # metal-enclosed LV switchgear lineup
)


def build_schedule(scenario: ScheduleScenario) -> dict[str, Any]:
    """``schedule_cpm.json`` content for ``scenario`` (exactly ``SCHEDULE_TOP_LEVEL_FIELDS``)."""
    return {
        "award_week": scenario.award_week,
        "distributions": [d.model_dump(mode="json") for d in scenario.distributions],
        "ld_milestone_node_id": scenario.ld_milestone_node_id,
        "ld_per_day_usd": scenario.ld_per_day_usd,
        "milestones": scenario.milestones,
        "nodes": [n.model_dump(mode="json") for n in scenario.nodes],
        "notes": list(SCHEDULE_NOTES),
        "ofci_node_ids": list(scenario.ofci_node_ids),
        "package_id": scenario.package_id,
        "schema_version": SCHEDULE_SCHEMA_VERSION,
        "vendor_lead_time_distribution_kind": VENDOR_LEAD_TIME_DISTRIBUTION_KIND,
        "vendor_lead_time_equipment_category": scenario.vendor_equipment_category,
        "vendor_lead_time_node_id": scenario.vendor_lead_time_node_id,
        "vendor_lead_time_risk_driver": VENDOR_LEAD_TIME_RISK_DRIVER,
    }


def _schedule_json_text(schedule: dict[str, Any]) -> str:
    return json.dumps(schedule, sort_keys=True, indent=2) + "\n"


def generate_schedule(path: Path, scenario: ScheduleScenario) -> Path:
    """Write ``schedule_cpm.json`` (sorted keys, 2-space indent, trailing newline)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    schedule = build_schedule(scenario)
    path.write_text(_schedule_json_text(schedule), encoding="utf-8")
    logger.info("wrote %s (%d nodes)", path, len(schedule["nodes"]))
    return path


def _build_package_a_schedule() -> dict[str, Any]:
    return build_schedule(PKG_A_SCHEDULE)


def generate_package_a_schedule(pkg_dir: Path) -> Path:
    """Write Package A ``schedule_cpm.json``."""
    return generate_schedule(pkg_dir / PKG_A_SCHEDULE_FILENAME, PKG_A_SCHEDULE)


def _upstream_closure(node_id: str, depends_on: dict[str, list[str]]) -> set[str]:
    """Every node ``node_id`` transitively depends on (excluding itself)."""
    seen: set[str] = set()
    stack = list(depends_on.get(node_id, []))
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        stack.extend(depends_on.get(current, []))
    return seen


def run_schedule(
    schedule: dict[str, Any], lead_times: dict[str, tuple[int, int, int]], vendor_id: str
) -> dict[str, LeadTimeForecast]:
    """Run Spec 1 ``simulate`` for one vendor; returns ``{cpm_node_id: LeadTimeForecast}``."""
    nodes = [BomScheduleNode(**n) for n in schedule["nodes"]]
    distributions = [RiskDistribution(**d) for d in schedule["distributions"]]
    distributions.append(
        vendor_lead_time_distribution(schedule["vendor_lead_time_node_id"], lead_times[vendor_id])
    )
    forecasts = simulate(nodes, distributions, float(schedule["ld_per_day_usd"]))
    return {f.node_id: f for f in forecasts}


def run_package_a_schedule(schedule: dict[str, Any], vendor_id: str) -> dict[str, LeadTimeForecast]:
    """Run Spec 1 ``simulate`` for one Package A vendor."""
    return run_schedule(schedule, PKG_A_VENDOR_LEAD_TIMES, vendor_id)


def validate_schedule(path: Path, scenario: ScheduleScenario) -> list[str]:
    """Structural checks on ``schedule_cpm.json`` plus one Spec 1 ``simulate`` run per vendor.

    Checks structure only (fields, graph, milestone wiring, match with the scenario
    definition); forecast values are not asserted.
    """
    try:
        text = path.read_text(encoding="utf-8")
        schedule = json.loads(text)
    except (OSError, json.JSONDecodeError) as exc:
        return [f"{path.name}: unreadable ({exc})"]
    problems: list[str] = []
    keys = set(schedule)
    if keys != SCHEDULE_TOP_LEVEL_FIELDS:
        problems.append(
            f"top-level keys mismatch: missing {sorted(SCHEDULE_TOP_LEVEL_FIELDS - keys)}, "
            f"extra {sorted(keys - SCHEDULE_TOP_LEVEL_FIELDS)}"
        )
        return problems
    if text != _schedule_json_text(build_schedule(scenario)):
        problems.append(f"{path.name}: content differs from the {scenario.package_id} scenario")
    if schedule["package_id"] != scenario.package_id:
        problems.append(f"package_id {schedule['package_id']!r} != {scenario.package_id!r}")
    if schedule["award_week"] != scenario.award_week:
        problems.append(f"award_week {schedule['award_week']!r} != {scenario.award_week}")
    if schedule["ld_per_day_usd"] != scenario.ld_per_day_usd:
        problems.append(
            f"ld_per_day_usd {schedule['ld_per_day_usd']!r} != {scenario.ld_per_day_usd}"
        )

    for i, n in enumerate(schedule["nodes"]):
        if set(n) != SCHEDULE_NODE_FIELDS:
            problems.append(f"nodes[{i}] fields {sorted(n)} != {sorted(SCHEDULE_NODE_FIELDS)}")
    for i, d in enumerate(schedule["distributions"]):
        if set(d) != SCHEDULE_DISTRIBUTION_FIELDS:
            problems.append(
                f"distributions[{i}] fields {sorted(d)} != {sorted(SCHEDULE_DISTRIBUTION_FIELDS)}"
            )
    if problems:
        return problems
    try:
        nodes = [BomScheduleNode(**n) for n in schedule["nodes"]]
        dists = [RiskDistribution(**d) for d in schedule["distributions"]]
    except ValueError as exc:
        return [f"contract validation failed: {exc}"]

    node_ids = [n.node_id for n in nodes]
    if len(set(node_ids)) != len(node_ids):
        problems.append(f"duplicate node ids in {node_ids}")
    ids = set(node_ids)
    depends_on = {n.node_id: list(n.depends_on) for n in nodes}
    vendor_node = schedule["vendor_lead_time_node_id"]
    ld_node = schedule["ld_milestone_node_id"]
    milestones = schedule["milestones"]
    dist_ids = [d.node_id for d in dists]
    if len(set(dist_ids)) != len(dist_ids):
        problems.append(f"duplicate distribution node ids in {dist_ids}")
    problems += [f"distribution for unknown node {d!r}" for d in dist_ids if d not in ids]
    if vendor_node not in ids:
        problems.append(f"vendor_lead_time_node_id {vendor_node!r} is not a node")
    if vendor_node in dist_ids:
        problems.append(f"vendor node {vendor_node!r} must not have a distribution in the file")
    if schedule["vendor_lead_time_equipment_category"] not in OEM_EQUIPMENT_CATEGORIES:
        problems.append(
            f"vendor_lead_time_equipment_category "
            f"{schedule['vendor_lead_time_equipment_category']!r} not in {OEM_EQUIPMENT_CATEGORIES}"
        )
    if ld_node not in ids:
        problems.append(f"ld_milestone_node_id {ld_node!r} is not a node")
    if ld_node not in milestones:
        problems.append(f"ld_milestone_node_id {ld_node!r} missing from milestones")
    for m_id, meta in milestones.items():
        if m_id not in ids:
            problems.append(f"milestone {m_id!r} is not a node")
            continue
        if m_id in dist_ids:
            problems.append(f"milestone {m_id!r} must not have a distribution")
        node = next(n for n in nodes if n.node_id == m_id)
        if node.supplier_lead_time_weeks_p50 != meta.get("target_week"):
            problems.append(f"milestone {m_id!r} target_week != supplier_lead_time_weeks_p50")
        if meta.get("ld_applies") != (m_id == ld_node):
            problems.append(f"milestone {m_id!r} ld_applies inconsistent with ld milestone")
    problems += [
        f"ofci node {o!r} is not a node with a distribution"
        for o in schedule["ofci_node_ids"]
        if o not in ids or o not in dist_ids
    ]
    problems += [
        f"isolated node {i!r} is not a node" for i in scenario.isolated_node_ids if i not in ids
    ]
    if problems:
        return problems

    # Milestone wiring: the LD milestone is fed by the vendor node; isolated nodes are not
    # downstream of it (localized propagation), and the LD path is zero-float and critical.
    if vendor_node not in depends_on[ld_node]:
        problems.append(f"{ld_node} does not depend on vendor node {vendor_node}")
    for isolated in scenario.isolated_node_ids:
        if vendor_node in _upstream_closure(isolated, depends_on):
            problems.append(f"{isolated} must not depend on vendor node {vendor_node}")
    if milestones[ld_node].get("float_weeks") != 0:
        problems.append(f"{ld_node} must be zero-float")
    critical = {n.node_id for n in nodes if n.is_critical_path}
    for n_id in {ld_node, vendor_node}:
        if n_id not in critical:
            problems.append(f"{n_id} must be on the critical path")
    vendor_pos = node_ids.index(vendor_node)
    for o in schedule["ofci_node_ids"]:
        if node_ids.index(o) > vendor_pos:
            problems.append(f"ofci node {o!r} must precede the vendor node (sampling order)")

    if set(scenario.vendor_lead_times) != scenario.expected_vendor_ids:
        problems.append(
            f"vendor lead times {sorted(scenario.vendor_lead_times)} != "
            f"{sorted(scenario.expected_vendor_ids)}"
        )
    for vendor_id, (low, mode, high) in sorted(scenario.vendor_lead_times.items()):
        if not low <= mode <= high:
            problems.append(f"{vendor_id}: lead time {(low, mode, high)} not low <= mode <= high")
    if problems:
        return problems
    for vendor_id in sorted(scenario.vendor_lead_times):
        try:
            forecasts = run_schedule(schedule, scenario.vendor_lead_times, vendor_id)
        except ValueError as exc:  # unknown dependency / cycle / bad distribution
            problems.append(f"{vendor_id}: simulate failed: {exc}")
            continue
        if set(forecasts) != ids:
            problems.append(f"{vendor_id}: simulate returned nodes {sorted(forecasts)}")
    return problems


def validate_package_a_schedule(path: Path) -> list[str]:
    """Validate Package A ``schedule_cpm.json`` against ``PKG_A_SCHEDULE``."""
    return validate_schedule(path, PKG_A_SCHEDULE)


# =============================================================================
# Vendor quote PDFs (generic layer: Package A task 5.4, reused by Package B task 6.3)
# -----------------------------------------------------------------------------
# DATASET_CONTRACT.md section C. Four physical pages, one table per page:
#   p1 commercial cover lines + synthetic-data disclosure + basis paragraph(s);
#   p2 Itemized Quote table + ``Quote Total:`` text line;
#   p3 Technical Compliance Declaration table;
#   p4 Scope Inclusions / Exclusions + Commercial Footnotes (``Note N: ...`` lines).
# Each ``QuoteLine.price_form`` is the Spec 1 ``PriceStatus`` literal its printed cell is
# designed to classify as; validation proves it by re-parsing the PDF with ``parse_pdf``,
# mapping the extracted Unit Price cell to a ``RawVendorCell`` and calling the unmodified
# ``classify_price_status``.
# =============================================================================

PRICE_STATUSES: tuple[str, ...] = get_args(PriceStatus)
_UNIT_PRICE_COLUMN = "Unit Price"
_EXCLUDED_CELL_RE = re.compile(
    "^" + re.escape(PRICE_EXCLUDED_FORMAT).replace(re.escape("{number}"), r"(\d+)") + "$"
)
_FOOTNOTE_LINE_RE = re.compile(
    "^"
    + re.escape(QUOTE_FOOTNOTE_FORMAT)
    .replace(re.escape("{number}"), r"(\d+)")
    .replace(re.escape("{text}"), r"(.+)")
    + "$"
)


@dataclass(frozen=True)
class QuoteLine:
    """One Itemized Quote row (contract section C).

    ``unit_price_usd`` is set only for ``PRICED`` lines; ``Extended`` = Qty x Unit Price is
    computed here, never typed. ``note_number`` fills the Note column (footnote-excluded lines).
    """

    item_code: str
    description: str
    quantity: float
    unit: str
    price_form: str  # Spec 1 PriceStatus literal
    unit_price_usd: float | None = None
    note_number: int | None = None

    @property
    def extended_usd(self) -> float:
        """Amount this line contributes to the Quote Total (0 unless PRICED)."""
        if self.price_form == "PRICED" and self.unit_price_usd is not None:
            return self.quantity * self.unit_price_usd
        return 0.0

    def price_cells(self) -> tuple[str, str]:
        """(Unit Price, Extended) cell literals for this line's price form."""
        if self.price_form == "PRICED":
            if self.unit_price_usd is None:
                raise DatasetValidationError(f"{self.item_code}: PRICED line without a price")
            return format_usd(self.unit_price_usd), format_usd(self.extended_usd)
        if self.price_form == "INCLUDED_ZERO":
            return PRICE_INCLUDED_ZERO, PRICE_INCLUDED_ZERO
        if self.price_form == "BLANK_MISSING":
            return PRICE_BLANK, PRICE_BLANK
        if self.price_form == "FOOTNOTE_EXCLUDED":
            return PRICE_EXCLUDED_FORMAT.format(number=self.note_number), PRICE_BLANK
        if self.price_form == "AMBIGUOUS_TBD":
            return PRICE_TBD, PRICE_BLANK
        raise DatasetValidationError(f"{self.item_code}: unknown price form {self.price_form!r}")

    def cells(self) -> tuple[str, ...]:
        """Cells in ``QUOTE_ITEM_HEADER`` order."""
        unit_price, extended = self.price_cells()
        note = PRICE_BLANK if self.note_number is None else str(self.note_number)
        return (
            self.item_code,
            self.description,
            format_spec_number(self.quantity),
            self.unit,
            unit_price,
            extended,
            note,
        )


@dataclass(frozen=True)
class QuoteDeclaration:
    """One Technical Compliance Declaration row; cells are literal text."""

    parameter: str
    declared_value: str
    unit: str

    def cells(self) -> tuple[str, ...]:
        """Cells in ``QUOTE_DECLARATION_HEADER`` order."""
        return (self.parameter, self.declared_value, self.unit)


@dataclass(frozen=True)
class QuoteFootnote:
    """One commercial footnote line (``Note N: text``) on the footnote page."""

    number: int
    text: str
    excluded_item_codes: tuple[str, ...] = ()

    def line(self) -> str:
        return QUOTE_FOOTNOTE_FORMAT.format(number=self.number, text=self.text)


@dataclass(frozen=True)
class VendorQuote:
    """One vendor quotation PDF (contract section C); single source of truth for its content.

    ``quantity_basis_revision`` is the IFC revision doc_id the vendor took IFC-class
    quantities from (scenario metadata for generator checks and y_gold; not printed as a key).
    """

    filename: str
    doc_id: str
    vendor_id: str
    vendor_name: str
    package_id: str
    project_name: str
    quote_ref: str
    quote_date: str
    validity_days: int
    lead_time_weeks: tuple[int, int, int]  # (low, mode, high), weeks ARO
    quantity_basis_revision: str
    basis_paragraphs: tuple[str, ...]
    lines: tuple[QuoteLine, ...]
    declarations: tuple[QuoteDeclaration, ...]
    scope_inclusions: tuple[str, ...]
    scope_exclusions: tuple[str, ...]
    footnotes: tuple[QuoteFootnote, ...]
    required_total_usd: float
    total_suffix: str = ""

    @property
    def quote_total_usd(self) -> float:
        """Sum of PRICED lines' Extended amounts (INCLUDED_ZERO lines add 0)."""
        return math.fsum(line.extended_usd for line in self.lines)

    def total_line(self) -> str:
        return f"{QUOTE_TOTAL_PREFIX}{format_usd(self.quote_total_usd)}{self.total_suffix}"

    def cover_lines(self) -> list[str]:
        """Page 1 plain-text lines: contract cover keys, then quote date and validity."""
        low, mode, high = self.lead_time_weeks
        lead_time = QUOTE_LEAD_TIME_FORMAT.format(low=low, high=high, mode=mode)
        return [
            f"{QUOTE_COVER_VENDOR_ID}{self.vendor_id}",
            f"{QUOTE_COVER_VENDOR_NAME}{self.vendor_name}",
            f"{QUOTE_COVER_PACKAGE}{self.package_id}",
            f"{QUOTE_COVER_QUOTE_REF}{self.quote_ref}",
            f"{QUOTE_COVER_LEAD_TIME}{lead_time}",
            f"{QUOTE_COVER_QUOTE_DATE}{self.quote_date}",
            f"{QUOTE_COVER_VALIDITY}{QUOTE_VALIDITY_FORMAT.format(days=self.validity_days)}",
        ]

    def page1_lines(self) -> list[str]:
        """Every exact text line page 1 must expose (cover lines + disclosure)."""
        return [*self.cover_lines(), QUOTE_SYNTHETIC_DISCLOSURE]


def bid_form_quote_line(
    bid_form: Sequence[BidFormRow],
    item_code: str,
    quantity: float,
    price_form: str,
    unit_price_usd: float | None = None,
    note_number: int | None = None,
) -> QuoteLine:
    """Quote line whose Description / Unit are copied from the owner's Bid Form row."""
    row = next((r for r in bid_form if r.item_code == item_code), None)
    if row is None:
        raise DatasetValidationError(f"Item Code {item_code!r} is not on the Bid Form")
    return QuoteLine(
        item_code,
        row.description,
        float(quantity),
        row.unit,
        price_form,
        unit_price_usd,
        note_number,
    )


def quote_cell_to_raw_vendor_cell(
    unit_price_text: str | None, footnotes: dict[int, str]
) -> RawVendorCell:
    """Reference mapping from an extracted Unit Price cell to Spec 1 ``RawVendorCell``.

    Documented in DATASET_CONTRACT.md section C; specialists implement the same rules:
    blank / no citation -> ``value_text=None``; ``$0.00 (Included)`` -> ``value_text="0.00"``,
    ``explicit_zero_included=True``; ``Excluded - see Note N`` -> ``footnote_text`` = the text
    of footnote N (``None`` if that footnote is absent, which then classifies as ambiguous);
    anything else (priced amounts, ``TBD / per site walk``) is passed through as ``value_text``.
    """
    if unit_price_text is None or not unit_price_text.strip():
        return RawVendorCell(value_text=None)
    text = unit_price_text.strip()
    if text == PRICE_INCLUDED_ZERO:
        return RawVendorCell(value_text="0.00", explicit_zero_included=True)
    excluded = _EXCLUDED_CELL_RE.match(text)
    if excluded is not None:
        return RawVendorCell(value_text=text, footnote_text=footnotes.get(int(excluded.group(1))))
    return RawVendorCell(value_text=text)


def _quote_pages(quote: VendorQuote) -> list[list[Flowable]]:
    page1: list[Flowable] = [
        *pdf_plain_lines(quote.cover_lines()),
        pdf_title(f"PROPOSAL - {quote.project_name}"),
        *pdf_plain_lines([QUOTE_SYNTHETIC_DISCLOSURE]),
        *(pdf_paragraph(p) for p in quote.basis_paragraphs),
    ]
    page2: list[Flowable] = [
        pdf_heading("ITEMIZED QUOTE"),
        pdf_table(QUOTE_ITEM_HEADER, [line.cells() for line in quote.lines], QUOTE_ITEM_COL_WIDTHS),
        *pdf_plain_lines([quote.total_line()]),
    ]
    page3: list[Flowable] = [
        pdf_heading("TECHNICAL COMPLIANCE DECLARATION"),
        pdf_paragraph(
            "Declared values for each Requirement Schedule parameter of the referenced "
            "specification and addenda."
        ),
        pdf_table(
            QUOTE_DECLARATION_HEADER,
            [d.cells() for d in quote.declarations],
            QUOTE_DECLARATION_COL_WIDTHS,
        ),
    ]
    page4: list[Flowable] = [
        pdf_heading("SCOPE INCLUSIONS"),
        *(pdf_paragraph(s) for s in quote.scope_inclusions),
        pdf_heading("SCOPE EXCLUSIONS"),
        *(pdf_paragraph(s) for s in (quote.scope_exclusions or ("None.",))),
        pdf_heading("COMMERCIAL FOOTNOTES"),
        *(
            pdf_plain_lines([f.line() for f in quote.footnotes])
            if quote.footnotes
            else [pdf_paragraph("No commercial footnotes.")]
        ),
    ]
    return [page1, page2, page3, page4]


def _check_quote_design(
    quote: VendorQuote,
    bid_form: Sequence[BidFormRow],
    class_counts_by_revision: dict[str, dict[str, int]],
) -> list[str]:
    """Scenario invariants of one quote, checked before rendering (fail fast).

    - Item Codes are exactly the package Bid Form codes, in Bid Form order, with the Bid Form
      Description / Unit; Qty follows the Quantity Basis for ``quantity_basis_revision``
      (IFC class -> element count, literal number -> that number, ``LS`` -> 1).
    - Price forms are Spec 1 ``PriceStatus`` literals; only PRICED lines carry a price.
    - Every footnote-excluded line has a Note that exists and names its Item Code.
    - The printed Quote Total equals the required scenario total.
    - Declarations use the parameter vocabulary, each parameter at most once.
    """
    label = quote.doc_id
    problems: list[str] = []
    codes = [line.item_code for line in quote.lines]
    expected_codes = [r.item_code for r in bid_form]
    if codes != expected_codes:
        problems.append(f"{label}: Item Codes {codes} != Bid Form {expected_codes}")
    bid_rows = {r.item_code: r for r in bid_form}
    class_counts = class_counts_by_revision.get(quote.quantity_basis_revision)
    if class_counts is None:
        problems.append(f"{label}: unknown quantity basis revision {quote.quantity_basis_revision}")
        class_counts = {}
    footnotes = {f.number: f for f in quote.footnotes}
    for line in quote.lines:
        where = f"{label} {line.item_code}"
        if line.price_form not in PRICE_STATUSES:
            problems.append(f"{where}: price form {line.price_form!r} not in {PRICE_STATUSES}")
        if (line.price_form == "PRICED") != (line.unit_price_usd is not None):
            problems.append(f"{where}: unit price must be set exactly for PRICED lines")
        if line.unit_price_usd is not None and not line.unit_price_usd >= 0:
            problems.append(f"{where}: negative unit price")
        row = bid_rows.get(line.item_code)
        if row is not None:
            if (line.description, line.unit) != (row.description, row.unit):
                problems.append(f"{where}: description/unit differ from the Bid Form")
            basis = row.quantity_basis
            if basis == QUANTITY_BASIS_LS:
                expected_qty = 1.0
            elif basis in class_counts:
                expected_qty = float(class_counts[basis])
            else:
                try:
                    expected_qty = float(basis)
                except ValueError:
                    problems.append(f"{where}: no count for Quantity Basis {basis!r}")
                    continue
            if line.quantity != expected_qty:
                problems.append(f"{where}: Qty {line.quantity} != basis {basis!r} {expected_qty}")
        if line.price_form == "FOOTNOTE_EXCLUDED":
            note = footnotes.get(line.note_number) if line.note_number is not None else None
            if note is None:
                problems.append(
                    f"{where}: excluded line references missing Note {line.note_number}"
                )
            elif line.item_code not in note.excluded_item_codes or line.item_code not in note.text:
                problems.append(f"{where}: Note {note.number} does not name this Item Code")
        elif line.note_number is not None and line.note_number not in footnotes:
            problems.append(f"{where}: Note {line.note_number} missing")
    for note in quote.footnotes:
        missing = [c for c in note.excluded_item_codes if c not in note.text]
        if missing:
            problems.append(f"{label}: Note {note.number} text does not name {missing}")
    if not math.isclose(quote.quote_total_usd, quote.required_total_usd, abs_tol=0.005):
        problems.append(
            f"{label}: Quote Total {format_usd(quote.quote_total_usd)} != required "
            f"{format_usd(quote.required_total_usd)}"
        )
    params = [d.parameter for d in quote.declarations]
    problems += [
        f"{label}: declaration {p!r} not in vocabulary"
        for p in params
        if p not in PARAMETER_VOCABULARY
    ]
    problems += [
        f"{label}: duplicate declaration {p!r}"
        for p in sorted({p for p in params if params.count(p) > 1})
    ]
    return problems


def generate_vendor_quote(path: Path, quote: VendorQuote, *, subject: str) -> Path:
    """Render one quote PDF; raise if it does not occupy exactly ``QUOTE_PAGE_COUNT`` pages."""
    page_count = render_pdf(
        path,
        quote.doc_id,
        _quote_pages(quote),
        title=f"Quotation {quote.quote_ref} - {quote.vendor_name}",
        subject=subject,
    )
    if page_count != QUOTE_PAGE_COUNT:
        raise DatasetValidationError(
            f"{path.name}: rendered {page_count} pages, expected {QUOTE_PAGE_COUNT}"
        )
    logger.info("wrote %s (%d pages)", path, page_count)
    return path


def _table_column_cells(
    citations: Sequence[ProvenanceCitation], page_no: int, header: Sequence[str], column: str
) -> dict[int, str]:
    """``{row_idx: text}`` of one column, recovered from the header cell's bbox x-range."""
    cells = [
        c
        for c in citations
        if c.source_type == "pdf_table" and c.page_no == page_no and c.bbox is not None
    ]
    head = [c for c in cells if c.row_idx == 0 and c.quote == column]
    if len(head) != 1 or column not in header:
        return {}
    assert head[0].bbox is not None
    x0, x1 = head[0].bbox[0], head[0].bbox[2]
    out: dict[int, str] = {}
    for c in cells:
        if c.row_idx and c.bbox is not None and x0 <= _x_center(c.bbox) <= x1:
            out[c.row_idx] = c.quote
    return out


def validate_vendor_quote(path: Path, quote: VendorQuote) -> list[str]:
    """Re-parse one quote PDF with Spec 1's unmodified ``parse_pdf`` (airgap strict).

    Checks doc_id, page count, cover / disclosure lines on page 1, every itemized and
    declaration cell in its header column (blank cells absent), the Quote Total line on
    page 2, footnote lines on page 4, and that each extracted Unit Price cell, mapped by
    ``quote_cell_to_raw_vendor_cell``, classifies to the line's price form under Spec 1
    ``classify_price_status``.
    """
    problems = validate_pdf_artifact(
        path,
        doc_id=quote.doc_id,
        page_count=QUOTE_PAGE_COUNT,
        page1_lines=quote.page1_lines(),
        tables=[
            PdfTableExpectation(
                "Itemized Quote",
                QUOTE_ITEM_TABLE_PAGE,
                QUOTE_ITEM_HEADER,
                tuple(line.cells() for line in quote.lines),
            ),
            PdfTableExpectation(
                "Technical Compliance Declaration",
                QUOTE_DECLARATION_PAGE,
                QUOTE_DECLARATION_HEADER,
                tuple(d.cells() for d in quote.declarations),
            ),
        ],
        page_substrings={
            QUOTE_ITEM_TABLE_PAGE: (quote.total_line(),),
            QUOTE_FOOTNOTE_PAGE: tuple(f.line() for f in quote.footnotes),
        },
    )
    if not path.is_file():
        return problems
    citations = parse_pdf(path, airgap_strict=True)
    page_text = {c.page_no: c.quote for c in citations if c.source_type == "pdf_text" and c.page_no}
    total_lines = [
        line
        for page_no, text in page_text.items()
        for line in text.splitlines()
        if line.startswith(QUOTE_TOTAL_PREFIX)
        and (page_no != QUOTE_ITEM_TABLE_PAGE or line != quote.total_line())
    ]
    if total_lines:
        problems.append(f"{path.name}: unexpected Quote Total lines {total_lines}")
    footnotes: dict[int, str] = {}
    for page_no, text in page_text.items():
        for line in text.splitlines():
            match = _FOOTNOTE_LINE_RE.match(line)
            if match is None:
                continue
            if page_no != QUOTE_FOOTNOTE_PAGE:
                problems.append(f"{path.name}: footnote {line!r} on page {page_no}")
            footnotes[int(match.group(1))] = match.group(2)
    expected_notes = {f.number: f.text for f in quote.footnotes}
    if footnotes != expected_notes:
        problems.append(f"{path.name}: extracted footnotes {footnotes} != {expected_notes}")
    unit_prices = _table_column_cells(
        citations, QUOTE_ITEM_TABLE_PAGE, QUOTE_ITEM_HEADER, _UNIT_PRICE_COLUMN
    )
    for row_idx, line in enumerate(quote.lines, start=1):
        cell = quote_cell_to_raw_vendor_cell(unit_prices.get(row_idx), footnotes)
        status = classify_price_status(cell)
        if status != line.price_form:
            problems.append(
                f"{path.name} {line.item_code}: classify_price_status -> {status}, "
                f"expected {line.price_form}"
            )
    return problems


# =============================================================================
# Package A: Project Hyperion vendor quotes (task 5.4)
# -----------------------------------------------------------------------------
# Planted scenarios (Req 5.10-5.13):
#   Apex     - $1,380,000, Rev B quantities, RFI 104 compliant (Copper, 100 kA), full scope.
#   VoltCore - $1,140,000, Rev A quantities (2 sections), Aluminum, 65 kA; A-03 $0.00
#              (Included); A-04 blank; A-05/A-06/A-07 excluded by Note 7 (page 4).
#   Meridian - $1,295,000, compliant, full scope, long lead time (48-56 weeks).
#   Nexus    - A-02 busway tap box "TBD / per site walk"; $1,310,000 excluding the TBD item;
#              conflicting OSHA evidence in the vendor registry.
# =============================================================================

PKG_A_QUOTE_DATE = "2026-03-16"  # fixed literal, after RFI 104 (2026-03-02); never the clock
PKG_A_QUOTE_VALIDITY_DAYS = 90
PKG_A_QUOTE_FILENAMES: dict[str, str] = {
    VENDOR_APEX: "Apex_Power_Systems.pdf",
    VENDOR_VOLTCORE: "VoltCore_Industrial.pdf",
    VENDOR_MERIDIAN: "Meridian_Electrical.pdf",
    VENDOR_NEXUS: "Nexus_Switchgear.pdf",
}
PKG_A_QUOTE_REFS: dict[str, str] = {
    VENDOR_APEX: "APX-HYP-26-0316",
    VENDOR_VOLTCORE: "VCI-HYP-26-0316",
    VENDOR_MERIDIAN: "MER-HYP-26-0316",
    VENDOR_NEXUS: "NXS-HYP-26-0316",
}
# Required scenario totals (Req 5.10-5.12; Nexus excludes the TBD item). The generator
# asserts that the sum of PRICED Extended amounts equals these.
PKG_A_QUOTE_TOTALS_USD: dict[str, float] = {
    VENDOR_APEX: 1_380_000.0,
    VENDOR_VOLTCORE: 1_140_000.0,
    VENDOR_MERIDIAN: 1_295_000.0,
    VENDOR_NEXUS: 1_310_000.0,
}
PKG_A_VOLTCORE_EXCLUSION_NOTE = 7

# Expected Spec 1 price_status per (vendor_id, line_id), written from the scenario
# definition for y_gold (task 5.5). Specialists never read this.
_PKG_A_ALL_PRICED: dict[str, str] = {r.item_code: "PRICED" for r in PKG_A_BID_FORM}
PKG_A_EXPECTED_PRICE_STATUS: dict[str, dict[str, str]] = {
    VENDOR_APEX: dict(_PKG_A_ALL_PRICED),
    VENDOR_VOLTCORE: {
        PKG_A_ITEM_SWGR_SECTION: "PRICED",
        PKG_A_ITEM_BUSWAY_TAP_BOX: "PRICED",
        PKG_A_ITEM_SPARE_FUSES: "INCLUDED_ZERO",
        PKG_A_ITEM_SEISMIC_ANCHORING: "BLANK_MISSING",
        PKG_A_ITEM_FREIGHT: "FOOTNOTE_EXCLUDED",
        PKG_A_ITEM_CRANE_RIGGING: "FOOTNOTE_EXCLUDED",
        PKG_A_ITEM_FWT: "FOOTNOTE_EXCLUDED",
        PKG_A_ITEM_DUAL_FEED_ATS: "PRICED",
    },
    VENDOR_MERIDIAN: dict(_PKG_A_ALL_PRICED),
    VENDOR_NEXUS: {**_PKG_A_ALL_PRICED, PKG_A_ITEM_BUSWAY_TAP_BOX: "AMBIGUOUS_TBD"},
}

_PKG_A_CLASS_COUNTS_BY_REVISION: dict[str, dict[str, int]] = {
    PKG_A_IFC_REV_A_DOC_ID: {PKG_A_BOARD_CLASS: len(PKG_A_REV_A_BOARDS)},
    PKG_A_IFC_REV_B_DOC_ID: {PKG_A_BOARD_CLASS: len(PKG_A_REV_B_BOARDS)},
}
_PKG_A_REV_A_SECTIONS = len(PKG_A_REV_A_BOARDS)
_PKG_A_REV_B_SECTIONS = len(PKG_A_REV_B_BOARDS)


def _registry_vendor_name(vendor_id: str) -> str:
    """Vendor Name printed on a quote = the vendor registry's (synthetic) name."""
    for record in VENDOR_RECORDS:
        if record["vendor_id"] == vendor_id:
            return str(record["vendor_name"])
    raise DatasetValidationError(f"{vendor_id}: not in VENDOR_RECORDS")


def _pkg_a_line(
    item_code: str,
    quantity: float,
    price_form: str = "PRICED",
    unit_price_usd: float | None = None,
    note_number: int | None = None,
) -> QuoteLine:
    return bid_form_quote_line(
        PKG_A_BID_FORM, item_code, quantity, price_form, unit_price_usd, note_number
    )


def _pkg_a_declarations(
    sccr_ka: float, busbar: str, dual_feed_ats: bool
) -> tuple[QuoteDeclaration, ...]:
    return (
        QuoteDeclaration(PARAM_SYSTEM_VOLTAGE, format_spec_number(PKG_A_SYSTEM_VOLTAGE_V), "V"),
        QuoteDeclaration(PARAM_SCCR, format_spec_number(sccr_ka), "kA"),
        QuoteDeclaration(PARAM_BUSBAR_MATERIAL, busbar, NO_VALUE),
        QuoteDeclaration(PARAM_DUAL_FEED_ATS, FLAG_TRUE if dual_feed_ats else FLAG_FALSE, NO_VALUE),
    )


def _pkg_a_basis(revision_doc_id: str, sections: int) -> tuple[str, ...]:
    return (
        f"Proposal for {PKG_A_PROJECT_NAME}, Section 26 24 13 low-voltage main switchgear, per "
        f"{PKG_A_SPEC_DOC_ID} and {PKG_A_RFI_DOC_ID} (RFI No. 104 acknowledged).",
        f"Quantities are based on BIM revision {revision_doc_id} ({sections} switchgear sections).",
    )


def _pkg_a_quote(
    vendor_id: str,
    *,
    revision_doc_id: str,
    sections: int,
    lines: tuple[QuoteLine, ...],
    declarations: tuple[QuoteDeclaration, ...],
    scope_inclusions: tuple[str, ...],
    scope_exclusions: tuple[str, ...] = (),
    footnotes: tuple[QuoteFootnote, ...] = (),
    total_suffix: str = "",
) -> VendorQuote:
    filename = PKG_A_QUOTE_FILENAMES[vendor_id]
    return VendorQuote(
        filename=filename,
        doc_id=Path(filename).stem,
        vendor_id=vendor_id,
        vendor_name=_registry_vendor_name(vendor_id),
        package_id=PACKAGE_A_ID,
        project_name=PKG_A_PROJECT_NAME,
        quote_ref=PKG_A_QUOTE_REFS[vendor_id],
        quote_date=PKG_A_QUOTE_DATE,
        validity_days=PKG_A_QUOTE_VALIDITY_DAYS,
        lead_time_weeks=PKG_A_VENDOR_LEAD_TIMES[vendor_id],
        quantity_basis_revision=revision_doc_id,
        basis_paragraphs=_pkg_a_basis(revision_doc_id, sections),
        lines=lines,
        declarations=declarations,
        scope_inclusions=scope_inclusions,
        scope_exclusions=scope_exclusions,
        footnotes=footnotes,
        required_total_usd=PKG_A_QUOTE_TOTALS_USD[vendor_id],
        total_suffix=total_suffix,
    )


_PKG_A_FULL_SCOPE = (
    f"All Bid Form items {PKG_A_ITEM_SWGR_SECTION} through {PKG_A_ITEM_DUAL_FEED_ATS} are "
    "included as itemized.",
)
_PKG_A_VOLTCORE_NOTE_7 = QuoteFootnote(
    PKG_A_VOLTCORE_EXCLUSION_NOTE,
    f"Items {PKG_A_ITEM_FREIGHT}, {PKG_A_ITEM_CRANE_RIGGING} and {PKG_A_ITEM_FWT} (freight, "
    "crane rigging, factory witness testing) are excluded from this proposal.",
    (PKG_A_ITEM_FREIGHT, PKG_A_ITEM_CRANE_RIGGING, PKG_A_ITEM_FWT),
)

PKG_A_QUOTES: tuple[VendorQuote, ...] = (
    _pkg_a_quote(
        VENDOR_APEX,
        revision_doc_id=PKG_A_IFC_REV_B_DOC_ID,
        sections=_PKG_A_REV_B_SECTIONS,
        lines=(
            _pkg_a_line(PKG_A_ITEM_SWGR_SECTION, _PKG_A_REV_B_SECTIONS, unit_price_usd=380_000.0),
            _pkg_a_line(PKG_A_ITEM_BUSWAY_TAP_BOX, 1, unit_price_usd=28_000.0),
            _pkg_a_line(PKG_A_ITEM_SPARE_FUSES, _PKG_A_REV_B_SECTIONS, unit_price_usd=4_000.0),
            _pkg_a_line(
                PKG_A_ITEM_SEISMIC_ANCHORING, _PKG_A_REV_B_SECTIONS, unit_price_usd=3_000.0
            ),
            _pkg_a_line(PKG_A_ITEM_FREIGHT, 1, unit_price_usd=18_000.0),
            _pkg_a_line(PKG_A_ITEM_CRANE_RIGGING, 1, unit_price_usd=25_000.0),
            _pkg_a_line(PKG_A_ITEM_FWT, 1, unit_price_usd=16_000.0),
            _pkg_a_line(PKG_A_ITEM_DUAL_FEED_ATS, 1, unit_price_usd=132_000.0),
        ),
        declarations=_pkg_a_declarations(PKG_A_RFI_SCCR_KA, BUSBAR_COPPER, True),
        scope_inclusions=_PKG_A_FULL_SCOPE,
    ),
    _pkg_a_quote(
        VENDOR_VOLTCORE,
        revision_doc_id=PKG_A_IFC_REV_A_DOC_ID,
        sections=_PKG_A_REV_A_SECTIONS,
        lines=(
            _pkg_a_line(PKG_A_ITEM_SWGR_SECTION, _PKG_A_REV_A_SECTIONS, unit_price_usd=455_000.0),
            _pkg_a_line(PKG_A_ITEM_BUSWAY_TAP_BOX, 1, unit_price_usd=24_000.0),
            _pkg_a_line(PKG_A_ITEM_SPARE_FUSES, _PKG_A_REV_A_SECTIONS, "INCLUDED_ZERO"),
            _pkg_a_line(PKG_A_ITEM_SEISMIC_ANCHORING, _PKG_A_REV_A_SECTIONS, "BLANK_MISSING"),
            _pkg_a_line(
                PKG_A_ITEM_FREIGHT,
                1,
                "FOOTNOTE_EXCLUDED",
                note_number=PKG_A_VOLTCORE_EXCLUSION_NOTE,
            ),
            _pkg_a_line(
                PKG_A_ITEM_CRANE_RIGGING,
                1,
                "FOOTNOTE_EXCLUDED",
                note_number=PKG_A_VOLTCORE_EXCLUSION_NOTE,
            ),
            _pkg_a_line(
                PKG_A_ITEM_FWT, 1, "FOOTNOTE_EXCLUDED", note_number=PKG_A_VOLTCORE_EXCLUSION_NOTE
            ),
            _pkg_a_line(PKG_A_ITEM_DUAL_FEED_ATS, 1, unit_price_usd=206_000.0),
        ),
        declarations=_pkg_a_declarations(PKG_A_SPEC_BASE_SCCR_KA, BUSBAR_ALUMINUM, True),
        scope_inclusions=(
            "Switchgear sections, busway tap box, spare fuses (included at no charge) and the "
            "dual-feed ATS, as itemized.",
        ),
        scope_exclusions=(f"See Note {PKG_A_VOLTCORE_EXCLUSION_NOTE}.",),
        footnotes=(_PKG_A_VOLTCORE_NOTE_7,),
    ),
    _pkg_a_quote(
        VENDOR_MERIDIAN,
        revision_doc_id=PKG_A_IFC_REV_B_DOC_ID,
        sections=_PKG_A_REV_B_SECTIONS,
        lines=(
            _pkg_a_line(PKG_A_ITEM_SWGR_SECTION, _PKG_A_REV_B_SECTIONS, unit_price_usd=350_000.0),
            _pkg_a_line(PKG_A_ITEM_BUSWAY_TAP_BOX, 1, unit_price_usd=26_000.0),
            _pkg_a_line(PKG_A_ITEM_SPARE_FUSES, _PKG_A_REV_B_SECTIONS, unit_price_usd=3_500.0),
            _pkg_a_line(
                PKG_A_ITEM_SEISMIC_ANCHORING, _PKG_A_REV_B_SECTIONS, unit_price_usd=2_800.0
            ),
            _pkg_a_line(PKG_A_ITEM_FREIGHT, 1, unit_price_usd=17_000.0),
            _pkg_a_line(PKG_A_ITEM_CRANE_RIGGING, 1, unit_price_usd=23_000.0),
            _pkg_a_line(PKG_A_ITEM_FWT, 1, unit_price_usd=14_100.0),
            _pkg_a_line(PKG_A_ITEM_DUAL_FEED_ATS, 1, unit_price_usd=146_000.0),
        ),
        declarations=_pkg_a_declarations(PKG_A_RFI_SCCR_KA, BUSBAR_COPPER, True),
        scope_inclusions=_PKG_A_FULL_SCOPE,
    ),
    _pkg_a_quote(
        VENDOR_NEXUS,
        revision_doc_id=PKG_A_IFC_REV_B_DOC_ID,
        sections=_PKG_A_REV_B_SECTIONS,
        lines=(
            _pkg_a_line(PKG_A_ITEM_SWGR_SECTION, _PKG_A_REV_B_SECTIONS, unit_price_usd=365_000.0),
            _pkg_a_line(PKG_A_ITEM_BUSWAY_TAP_BOX, 1, "AMBIGUOUS_TBD"),
            _pkg_a_line(PKG_A_ITEM_SPARE_FUSES, _PKG_A_REV_B_SECTIONS, unit_price_usd=3_800.0),
            _pkg_a_line(
                PKG_A_ITEM_SEISMIC_ANCHORING, _PKG_A_REV_B_SECTIONS, unit_price_usd=3_100.0
            ),
            _pkg_a_line(PKG_A_ITEM_FREIGHT, 1, unit_price_usd=18_000.0),
            _pkg_a_line(PKG_A_ITEM_CRANE_RIGGING, 1, unit_price_usd=24_500.0),
            _pkg_a_line(PKG_A_ITEM_FWT, 1, unit_price_usd=15_800.0),
            _pkg_a_line(PKG_A_ITEM_DUAL_FEED_ATS, 1, unit_price_usd=136_000.0),
        ),
        declarations=_pkg_a_declarations(PKG_A_RFI_SCCR_KA, BUSBAR_COPPER, True),
        scope_inclusions=(
            f"Items {PKG_A_ITEM_SWGR_SECTION} and {PKG_A_ITEM_SPARE_FUSES} through "
            f"{PKG_A_ITEM_DUAL_FEED_ATS} are included as itemized. Item "
            f"{PKG_A_ITEM_BUSWAY_TAP_BOX} (busway tap box) will be priced after a site walk.",
        ),
        total_suffix=QUOTE_TOTAL_TBD_SUFFIX,
    ),
)


def _check_package_a_quote_design() -> list[str]:
    """Package A quote invariants: generic checks plus scenario literals from the task."""
    problems: list[str] = []
    vendor_ids = [q.vendor_id for q in PKG_A_QUOTES]
    if sorted(vendor_ids) != sorted(PKG_A_VENDOR_LEAD_TIMES):
        problems.append(f"Package A quote vendors {vendor_ids} != schedule vendors")
    for quote in PKG_A_QUOTES:
        problems += _check_quote_design(quote, PKG_A_BID_FORM, _PKG_A_CLASS_COUNTS_BY_REVISION)
        forms = {line.item_code: line.price_form for line in quote.lines}
        if forms != PKG_A_EXPECTED_PRICE_STATUS[quote.vendor_id]:
            problems.append(f"{quote.doc_id}: price forms {forms} != expected statuses")
        if quote.filename != PKG_A_QUOTE_FILENAMES[quote.vendor_id]:
            problems.append(f"{quote.doc_id}: filename {quote.filename!r}")
    return problems


def generate_package_a_quotes(pkg_dir: Path) -> list[Path]:
    """Write the four Hyperion quote PDFs into ``pkg_dir / quotes``."""
    problems = _check_package_a_quote_design()
    if problems:
        raise DatasetValidationError("; ".join(problems))
    quotes_dir = pkg_dir / QUOTES_DIRNAME
    return [
        generate_vendor_quote(quotes_dir / q.filename, q, subject=PKG_A_PROJECT_NAME)
        for q in PKG_A_QUOTES
    ]


def validate_package_a_quotes(pkg_dir: Path) -> list[str]:
    """Re-parse every Hyperion quote PDF with Spec 1's unmodified ``parse_pdf``."""
    problems = _check_package_a_quote_design()
    for quote in PKG_A_QUOTES:
        problems += validate_vendor_quote(pkg_dir / QUOTES_DIRNAME / quote.filename, quote)
    return problems


# =============================================================================
# Package B: Project Titan documents (Spec_Div23_236416.pdf / RFI_209_Addendum.pdf)
# -----------------------------------------------------------------------------
# Same generic layer as Package A (SpecDocument, render_pdf, Requirement Schedule / Bid Form
# tables, parse_pdf re-validation). Rows below are the single source of truth for the PDFs and
# the later Package B y_gold (task 6.4).
# =============================================================================

PKG_B_SPEC_REQUIREMENTS: tuple[RequirementRow, ...] = (
    RequirementRow(
        PKG_B_CLAUSE_COOLING_CAPACITY,
        PARAM_COOLING_CAPACITY,
        ">=",
        format_spec_number(PKG_B_CHILLER_CAPACITY_TONS),
        UNIT_TONS,
        PKG_B_CHILLER_CLASS,
        "2.2.A",
    ),
    RequirementRow(
        PKG_B_CLAUSE_FLOW_BASE,
        PARAM_CHILLED_WATER_FLOW,
        ">=",
        format_spec_number(PKG_B_SPEC_BASE_FLOW_GPM),
        UNIT_GPM,
        PKG_B_CHILLER_CLASS,
        "2.2.B",
    ),
    RequirementRow(
        PKG_B_CLAUSE_FACTORY_PERF_TEST,
        PARAM_FACTORY_PERFORMANCE_TEST,
        "flag",
        FLAG_TRUE,
        _UNITLESS,
        NO_VALUE,  # vendor declaration check; chillers carry no such property
        "2.5.A",
    ),
    RequirementRow(
        PKG_B_CLAUSE_GLYCOL_FILL,
        PARAM_GLYCOL_FILL,
        "flag",
        FLAG_TRUE,
        _UNITLESS,
        NO_VALUE,
        "2.3.A",
    ),
    RequirementRow(
        PKG_B_CLAUSE_VIBRATION_ISOLATION,
        PARAM_VIBRATION_ISOLATION,
        "flag",
        FLAG_TRUE,
        _UNITLESS,
        NO_VALUE,
        "2.4.A",
    ),
)

PKG_B_RFI_REQUIREMENTS: tuple[RequirementRow, ...] = (
    RequirementRow(
        PKG_B_CLAUSE_FLOW_RFI,
        PARAM_CHILLED_WATER_FLOW,
        ">=",
        format_spec_number(PKG_B_RFI_FLOW_GPM),
        UNIT_GPM,
        PKG_B_CHILLER_CLASS,
        "R1",
    ),
)

PKG_B_SPEC_BID_FORM: tuple[BidFormRow, ...] = (
    BidFormRow(
        PKG_B_ITEM_CHILLER,
        "Centrifugal water chiller, 1,000-ton nominal",
        "EA",
        PKG_B_CHILLER_CLASS,
        NO_VALUE,
    ),
    BidFormRow(
        PKG_B_ITEM_GLYCOL_FILL,
        "Chilled-water loop glycol fill",
        "LS",
        QUANTITY_BASIS_LS,
        CWICR_DIV23_GLYCOL_FILL,
    ),
    BidFormRow(
        PKG_B_ITEM_FACTORY_PERF_TEST,
        "Factory performance testing (witnessed)",
        "LS",
        QUANTITY_BASIS_LS,
        CWICR_DIV23_FACTORY_PERF_TEST,
    ),
    BidFormRow(
        PKG_B_ITEM_VIBRATION_ISOLATORS,
        "Spring vibration isolators (set per chiller)",
        "set",
        PKG_B_CHILLER_CLASS,
        CWICR_DIV23_VIBRATION_ISOLATORS,
    ),
    BidFormRow(
        PKG_B_ITEM_RIGGING,
        "Rigging and setting",
        "LS",
        QUANTITY_BASIS_LS,
        CWICR_DIV23_CHILLER_RIGGING,
    ),
    BidFormRow(PKG_B_ITEM_STARTUP, "Startup and commissioning", "LS", QUANTITY_BASIS_LS, NO_VALUE),
)

# Package B has no Bid Form Addition: RFI 209 adds no Item Codes.
PKG_B_BID_FORM: tuple[BidFormRow, ...] = PKG_B_SPEC_BID_FORM

_PKG_B_BID_FORM_NOTE = (
    f"{_BID_FORM_NOTE_QUANTITY_BASIS} For this Bid Form one chiller (EA) and one set of spring "
    f"vibration isolators each correspond to one {PKG_B_CHILLER_CLASS} element; the standby "
    f"chiller is counted. {_BID_FORM_NOTE_CWICR}"
)


def _pkg_b_spec_page(section: str) -> str:
    """Human page reference into the Package B base spec for one section."""
    return _section_page_ref(PKG_B_SPEC_SECTION_PAGES, section)


def _package_b_spec_pages() -> list[list[Flowable]]:
    header = spec_doc_header_lines(PKG_B_SPEC_DOC_ID, PKG_B_SPEC_AUTHORITY, PKG_B_SPEC_ISSUED)
    tons = format_spec_number(PKG_B_CHILLER_CAPACITY_TONS)
    page1: list[Flowable] = [
        *pdf_plain_lines(header),
        pdf_title("SECTION 23 64 16 - CENTRIFUGAL WATER CHILLERS"),
        pdf_paragraph(
            f"{PKG_B_PROJECT_NAME} - {PKG_B_BUILDING_NAME}, {PKG_B_STOREY_NAME}, "
            f"{PKG_B_ROOM_CHILLER_HALL}."
        ),
        pdf_heading("PART 1 - GENERAL"),
        pdf_paragraph(
            "1.1 SUMMARY. This Section specifies the electric-drive centrifugal water chillers for "
            f"the {format_spec_number(PKG_B_PLANT_CAPACITY_TONS)}-ton chilled water plant of "
            f"{PKG_B_PROJECT_NAME}: N=2 duty chillers of {tons} tons each, plus one standby "
            f"chiller (N+1). Chillers are modeled as {PKG_B_CHILLER_CLASS} elements in the "
            "project BIM; quantities are taken from the governing (latest) BIM revision."
        ),
        pdf_paragraph(
            "1.2 REFERENCES. AHRI Standard 550/590 (performance rating of water-chilling "
            "packages); ASHRAE Standard 15; ASME Boiler and Pressure Vessel Code, Section VIII."
        ),
        pdf_paragraph(
            "1.3 SCOPE OF WORK. The vendor's scope includes the chillers, glycol fill of the "
            "chilled-water loop, witnessed factory performance testing, one set of spring "
            "vibration isolators per chiller, rigging and setting, and startup and "
            "commissioning. Each scope item shall be priced on the Bid Form "
            f"(page {PKG_B_SPEC_BID_FORM_PAGE}); no scope item shall be excluded by footnote."
        ),
        pdf_paragraph(
            "1.4 SUBMITTALS. Submit a Technical Compliance Declaration stating, for every "
            f"parameter in the Requirement Schedule (page {PKG_B_SPEC_REQ_SCHEDULE_PAGE}), the "
            "declared value and unit. Capacity may be declared in Tons or kW_th (1 ton of "
            "refrigeration = 12,000 Btu/h = 3.5168 kW_th) and chilled-water flow in GPM or L/s "
            "(1 US GPM = 0.0630902 L/s); declared values are normalized to the Requirement "
            "Schedule unit, and both the declared and the normalized value are recorded."
        ),
        pdf_paragraph(
            "1.5 ORDER OF PRECEDENCE. Addenda and RFI responses issued after this Section "
            "supersede the clauses they reference. The Requirement Schedule governs over "
            "narrative text."
        ),
    ]
    page2: list[Flowable] = [
        pdf_heading("PART 2 - PRODUCTS"),
        pdf_paragraph(
            "2.1 GENERAL. Chillers shall be new, of current manufacture, and rated in accordance "
            "with AHRI 550/590. A proposed equivalent shall meet every requirement in the "
            "Requirement Schedule."
        ),
        pdf_heading("2.2 CAPACITY AND FLOW"),
        pdf_paragraph(
            f"2.2.A Cooling capacity: each chiller, including the standby chiller, shall have a "
            f"net cooling capacity of not less than {tons} tons at design conditions."
        ),
        pdf_paragraph(
            "2.2.B Chilled-water flow: each chiller evaporator shall be selected for a "
            f"chilled-water flow of not less than {format_spec_number(PKG_B_SPEC_BASE_FLOW_GPM)} "
            "GPM."
        ),
        pdf_heading("2.3 CHILLED-WATER LOOP"),
        pdf_paragraph(
            "2.3.A Glycol fill: fill the chilled-water loop with inhibited propylene glycol "
            "solution and verify the concentration before startup."
        ),
        pdf_heading("2.4 VIBRATION ISOLATION"),
        pdf_paragraph(
            "2.4.A Vibration isolators: provide one set of spring vibration isolators per chiller."
        ),
        pdf_heading("2.5 SOURCE QUALITY CONTROL"),
        pdf_paragraph(
            "2.5.A Factory performance testing: test each chiller at the factory in accordance "
            "with AHRI 550/590, witnessed by the owner before shipment."
        ),
    ]
    page3: list[Flowable] = [
        pdf_heading("PART 3 - EXECUTION"),
        pdf_paragraph(
            "3.1 DELIVERY, RIGGING AND SETTING. Delivery to site, rigging, and setting of every "
            f"chiller in {PKG_B_ROOM_CHILLER_HALL} are within the vendor's scope."
        ),
        pdf_paragraph(
            "3.2 INSTALLATION. Install each chiller on its spring vibration isolators per Section "
            f"2.4.A ({_pkg_b_spec_page('2.4.A')})."
        ),
        pdf_paragraph(
            "3.3 STARTUP AND COMMISSIONING. Factory-authorized startup and commissioning of "
            "every chiller are within the vendor's scope."
        ),
        pdf_paragraph(
            "3.4 REQUIREMENT SCHEDULE AND BID FORM. The Requirement Schedule (page "
            f"{PKG_B_SPEC_REQ_SCHEDULE_PAGE}) lists every measurable requirement of this "
            f"Section. The Bid Form (page {PKG_B_SPEC_BID_FORM_PAGE}) lists the owner-defined "
            "line items each quote shall price."
        ),
    ]
    page4: list[Flowable] = [
        pdf_heading("REQUIREMENT SCHEDULE - SECTION 23 64 16"),
        requirement_schedule_table(PKG_B_SPEC_REQUIREMENTS),
    ]
    page5: list[Flowable] = [
        pdf_heading("BID FORM - SECTION 23 64 16"),
        pdf_paragraph(_PKG_B_BID_FORM_NOTE),
        bid_form_table(PKG_B_SPEC_BID_FORM),
    ]
    return [page1, page2, page3, page4, page5]


def _package_b_rfi_pages() -> list[list[Flowable]]:
    header = spec_doc_header_lines(PKG_B_RFI_DOC_ID, PKG_B_RFI_AUTHORITY, PKG_B_RFI_ISSUED)
    flow_ref = f"Section 2.2.B ({PKG_B_SPEC_DOC_ID}, {_pkg_b_spec_page('2.2.B')})"
    summary_ref = f"Section 1.1 ({PKG_B_SPEC_DOC_ID}, {_pkg_b_spec_page('1.1')})"
    page1: list[Flowable] = [
        *pdf_plain_lines(header),
        pdf_title("RFI No. 209 - ADDENDUM TO SECTION 23 64 16"),
        pdf_paragraph(
            f"{PKG_B_PROJECT_NAME}. References: {PKG_B_SPEC_DOC_ID} (Section 23 64 16); BIM "
            f"revision {PKG_B_IFC_REV_B_DOC_ID}."
        ),
        pdf_heading("Q1 - CHILLED-WATER FLOW"),
        pdf_paragraph(
            f"Q1. {flow_ref} requires a chilled-water flow of not less than "
            f"{format_spec_number(PKG_B_SPEC_BASE_FLOW_GPM)} GPM per chiller. The evaporator "
            f"selection in BIM revision {PKG_B_IFC_REV_B_DOC_ID} is "
            f"{format_spec_number(PKG_B_CHILLER_FLOW_GPM)} GPM per chiller. Which flow governs?"
        ),
        pdf_paragraph(
            "R1. Each chiller evaporator shall be selected for a chilled-water flow of not less "
            f"than {format_spec_number(PKG_B_RFI_FLOW_GPM)} GPM. Requirement "
            f"{PKG_B_CLAUSE_FLOW_RFI} supersedes clause {PKG_B_CLAUSE_FLOW_BASE} of {flow_ref} "
            "in full. A flow declared in L/s is normalized at 1 US GPM = 0.0630902 L/s."
        ),
        pdf_heading("Q2 - STANDBY CHILLER"),
        pdf_paragraph(
            f"Q2. {summary_ref} describes N=2 duty chillers plus one standby chiller. BIM "
            f"revision {PKG_B_IFC_REV_B_DOC_ID} models the standby chiller. Is the standby "
            "chiller within the vendor's scope?"
        ),
        pdf_paragraph(
            "R2. Yes. The standby chiller is within the vendor's scope. Every "
            f"{PKG_B_CHILLER_CLASS} element in the governing (latest) BIM revision, including "
            "the standby chiller, shall meet every requirement of the Requirement Schedules, "
            f"and Bid Form quantities with Quantity Basis {PKG_B_CHILLER_CLASS} are counted from "
            f"that revision ({PKG_B_SPEC_DOC_ID}, page {PKG_B_SPEC_BID_FORM_PAGE})."
        ),
        pdf_paragraph("All other requirements of Section 23 64 16 remain unchanged."),
    ]
    page2: list[Flowable] = [
        pdf_heading("REQUIREMENT SCHEDULE - RFI No. 209"),
        requirement_schedule_table(PKG_B_RFI_REQUIREMENTS),
    ]
    return [page1, page2]


PKG_B_DOCUMENTS: tuple[SpecDocument, ...] = (
    SpecDocument(
        filename=PKG_B_SPEC_FILENAME,
        doc_id=PKG_B_SPEC_DOC_ID,
        authority=PKG_B_SPEC_AUTHORITY,
        issued=PKG_B_SPEC_ISSUED,
        title="Section 23 64 16 - Centrifugal Water Chillers",
        page_count=PKG_B_SPEC_PAGE_COUNT,
        build_pages=_package_b_spec_pages,
        requirements=PKG_B_SPEC_REQUIREMENTS,
        requirement_page=PKG_B_SPEC_REQ_SCHEDULE_PAGE,
        bid_form=PKG_B_SPEC_BID_FORM,
        bid_form_page=PKG_B_SPEC_BID_FORM_PAGE,
        bid_form_label="Bid Form",
        page_substrings=_sections_by_page(PKG_B_SPEC_SECTION_PAGES),
    ),
    SpecDocument(
        filename=PKG_B_RFI_FILENAME,
        doc_id=PKG_B_RFI_DOC_ID,
        authority=PKG_B_RFI_AUTHORITY,
        issued=PKG_B_RFI_ISSUED,
        title="RFI No. 209 - Addendum to Section 23 64 16",
        page_count=PKG_B_RFI_PAGE_COUNT,
        build_pages=_package_b_rfi_pages,
        requirements=PKG_B_RFI_REQUIREMENTS,
        requirement_page=PKG_B_RFI_REQ_SCHEDULE_PAGE,
        page_substrings={
            1: (
                PKG_B_CLAUSE_FLOW_BASE,
                f"{PKG_B_SPEC_DOC_ID}, {_pkg_b_spec_page('2.2.B')}",
                f"{PKG_B_SPEC_DOC_ID}, {_pkg_b_spec_page('1.1')}",
            ),
        },
    ),
)


def generate_package_b_docs(pkg_dir: Path) -> list[Path]:
    """Write ``Spec_Div23_236416.pdf`` and ``RFI_209_Addendum.pdf`` into ``pkg_dir``."""
    return generate_spec_documents(pkg_dir, PKG_B_DOCUMENTS, subject=PKG_B_PROJECT_NAME)


def _check_package_b_requirement_design() -> list[str]:
    """Scenario invariants of the Titan Requirement Schedules (contract sections A and H).

    - RFI-209-R1 overrides 23-6416-2.2.B: same Parameter, higher authority, different id.
    - Every Rev B chiller that carries a value meets the governing capacity / flow minimum
      after Spec 1 unit conversion (so CH-2's rounded 151.42 L/s never flips a verdict);
      CH-3's missing capacity pset is the planted ALERT and is skipped here.
    """
    problems: list[str] = []
    base = {r.clause_id: r for r in PKG_B_SPEC_REQUIREMENTS}
    rfi = {r.clause_id: r for r in PKG_B_RFI_REQUIREMENTS}
    flow_base, flow_rfi = base[PKG_B_CLAUSE_FLOW_BASE], rfi[PKG_B_CLAUSE_FLOW_RFI]
    if flow_base.parameter != flow_rfi.parameter or flow_base.clause_id == flow_rfi.clause_id:
        problems.append(f"{PKG_B_CLAUSE_FLOW_RFI} must override {PKG_B_CLAUSE_FLOW_BASE}")
    if not float(flow_rfi.required_value) > float(flow_base.required_value):
        problems.append(f"{PKG_B_CLAUSE_FLOW_RFI} must raise the flow minimum")
    capacity = base[PKG_B_CLAUSE_COOLING_CAPACITY]
    min_tons = float(capacity.required_value)
    min_flow = normalize(float(flow_rfi.required_value), flow_rfi.unit)
    for chiller in PKG_B_REV_B_CHILLERS:
        if chiller.capacity is not None:
            value, unit = chiller.capacity
            tons = value if unit == capacity.unit else convert_quantity(value, unit, capacity.unit)
            if tons < min_tons:
                problems.append(f"{chiller.name}: capacity {chiller.capacity} < {min_tons} Tons")
        flow = normalize(*chiller.flow)
        if flow[1] != min_flow[1] or flow[0] < min_flow[0]:
            problems.append(f"{chiller.name}: flow {chiller.flow} below {flow_rfi.required_value}")
    return problems


def validate_package_b_docs(pkg_dir: Path) -> list[str]:
    """Re-parse both Titan documents with Spec 1's unmodified ``parse_pdf``."""
    return _check_package_b_requirement_design() + validate_spec_documents(pkg_dir, PKG_B_DOCUMENTS)


# =============================================================================
# Package B: Project Titan schedule (task 6.2)
# -----------------------------------------------------------------------------
# Same contract section F semantics and helpers as Package A. M-22 is fed by the vendor
# chiller delivery and the OFCI cooling towers; M-24 hangs off the OFCI BAS branch only, so
# a chiller delay never reaches it (localized propagation, Req 11.3).
# =============================================================================

PKG_B_SCHEDULE_NODES: tuple[BomScheduleNode, ...] = (
    BomScheduleNode(
        node_id=PKG_B_NODE_OFCI_CT,
        description="OFCI cooling towers delivered and set (owner-furnished)",
        depends_on=[],
        is_critical_path=True,
        supplier_lead_time_weeks_p50=PKG_B_OFCI_CT_PLAN_WEEK,
    ),
    BomScheduleNode(
        node_id=PKG_B_NODE_OFCI_BAS,
        description="OFCI BAS network controllers delivered to site (owner-furnished)",
        depends_on=[],
        is_critical_path=False,
        supplier_lead_time_weeks_p50=PKG_B_OFCI_BAS_PLAN_WEEK,
    ),
    BomScheduleNode(
        node_id=PKG_B_NODE_CH_DELIVERY,
        description="Vendor-furnished centrifugal chillers delivered to site (need-by week)",
        depends_on=[],
        is_critical_path=True,
        supplier_lead_time_weeks_p50=PKG_B_CH_NEED_BY_WEEK,
    ),
    BomScheduleNode(
        node_id=PKG_B_NODE_M22,
        description=f"{PKG_B_M22_NAME} (zero-float milestone, LD applies)",
        depends_on=[PKG_B_NODE_CH_DELIVERY, PKG_B_NODE_OFCI_CT],
        is_critical_path=True,
        supplier_lead_time_weeks_p50=PKG_B_M22_TARGET_WEEK,
    ),
    BomScheduleNode(
        node_id=PKG_B_NODE_M24,
        description=f"{PKG_B_M24_NAME} (no LD; not fed by the chillers)",
        depends_on=[PKG_B_NODE_OFCI_BAS],
        is_critical_path=False,
        supplier_lead_time_weeks_p50=PKG_B_M24_TARGET_WEEK,
    ),
)

# OFCI delay distributions (absolute weeks from award). The vendor node has none here.
# OFCI-CT triangular(36, 40, 46) has P80 ~ 42.5, below the week-44 need-by.
PKG_B_SCHEDULE_DISTRIBUTIONS: tuple[RiskDistribution, ...] = (
    RiskDistribution(
        node_id=PKG_B_NODE_OFCI_CT,
        kind="triangular",
        low_weeks=36.0,
        mode_weeks=PKG_B_OFCI_CT_PLAN_WEEK,
        high_weeks=46.0,
        risk_driver=PKG_B_RISK_CT,
    ),
    RiskDistribution(
        node_id=PKG_B_NODE_OFCI_BAS,
        kind="triangular",
        low_weeks=42.0,
        mode_weeks=PKG_B_OFCI_BAS_PLAN_WEEK,
        high_weeks=54.0,
        risk_driver=PKG_B_RISK_BAS,
    ),
)

PKG_B_SCHEDULE_MILESTONES: dict[str, dict[str, Any]] = {
    PKG_B_NODE_M22: {
        "float_weeks": 0,
        "ld_applies": True,
        "name": PKG_B_M22_NAME,
        "target_week": PKG_B_M22_TARGET_WEEK,
    },
    PKG_B_NODE_M24: {
        "float_weeks": 0,
        "ld_applies": False,
        "name": PKG_B_M24_NAME,
        "target_week": PKG_B_M24_TARGET_WEEK,
    },
}

PKG_B_SCHEDULE = ScheduleScenario(
    package_id=PACKAGE_B_ID,
    award_week=PKG_B_AWARD_WEEK,
    ld_per_day_usd=PKG_B_LD_PER_DAY_USD,
    nodes=PKG_B_SCHEDULE_NODES,
    distributions=PKG_B_SCHEDULE_DISTRIBUTIONS,
    milestones=PKG_B_SCHEDULE_MILESTONES,
    ld_milestone_node_id=PKG_B_NODE_M22,
    vendor_lead_time_node_id=PKG_B_NODE_CH_DELIVERY,
    ofci_node_ids=(PKG_B_NODE_OFCI_CT, PKG_B_NODE_OFCI_BAS),
    isolated_node_ids=(PKG_B_NODE_M24,),
    vendor_lead_times=PKG_B_VENDOR_LEAD_TIMES,
    expected_vendor_ids=frozenset({VENDOR_GLACIER, VENDOR_BOREAL, VENDOR_CASCADE}),
    vendor_equipment_category=OEM_CAT_CENTRIFUGAL_CHILLER,  # water-cooled centrifugal chillers
)


def generate_package_b_schedule(pkg_dir: Path) -> Path:
    """Write Package B ``schedule_cpm.json``."""
    return generate_schedule(pkg_dir / PKG_B_SCHEDULE_FILENAME, PKG_B_SCHEDULE)


def run_package_b_schedule(schedule: dict[str, Any], vendor_id: str) -> dict[str, LeadTimeForecast]:
    """Run Spec 1 ``simulate`` for one Package B vendor."""
    return run_schedule(schedule, PKG_B_VENDOR_LEAD_TIMES, vendor_id)


def validate_package_b_schedule(path: Path) -> list[str]:
    """Validate Package B ``schedule_cpm.json`` against ``PKG_B_SCHEDULE``."""
    return validate_schedule(path, PKG_B_SCHEDULE)


# =============================================================================
# Package B: Project Titan vendor quotes (task 6.3)
# -----------------------------------------------------------------------------
# Same generic quote layer as Package A (VendorQuote / QuoteLine / generate_vendor_quote /
# validate_vendor_quote). Quantity checks come from each Bid Form row's Quantity Basis
# (IfcChiller -> 2 in titan_revA, 3 in titan_revB). Planted scenarios (Req 6.9):
#   Glacier - $1,982,000, Rev B quantities; B-02 glycol fill excluded by Note 3 while the
#             declaration table still declares glycol_fill true (hidden exclusion).
#   Boreal  - $1,325,000, Rev A quantities (2 chillers, revision trap); B-03 factory
#             performance test and B-05 rigging excluded by Note 5; B-04 isolators blank;
#             capacity / flow declared in kW_th / L/s (unit challenge).
#   Cascade - $1,908,000, Rev B quantities; B-04 isolators $0.00 (Included); declared flow
#             2300 GPM passes base 23-6416-2.2.B (>= 2200) but fails governing RFI-209-R1
#             (>= 2400) (precedence trap).
# =============================================================================

PKG_B_QUOTE_DATE = "2026-04-20"  # fixed literal, after RFI 209 (2026-04-08); never the clock
PKG_B_QUOTE_VALIDITY_DAYS = 90
PKG_B_QUOTE_FILENAMES: dict[str, str] = {
    VENDOR_GLACIER: "Glacier_Thermal_Systems.pdf",
    VENDOR_BOREAL: "Boreal_Mechanical.pdf",
    VENDOR_CASCADE: "Cascade_Chiller_Works.pdf",
}
PKG_B_QUOTE_REFS: dict[str, str] = {
    VENDOR_GLACIER: "GTS-TTN-26-0420",
    VENDOR_BOREAL: "BMC-TTN-26-0420",
    VENDOR_CASCADE: "CCW-TTN-26-0420",
}
# Required scenario totals; the generator asserts sum(PRICED Extended) equals these.
PKG_B_QUOTE_TOTALS_USD: dict[str, float] = {
    VENDOR_GLACIER: 1_982_000.0,
    VENDOR_BOREAL: 1_325_000.0,
    VENDOR_CASCADE: 1_908_000.0,
}
PKG_B_GLACIER_EXCLUSION_NOTE = 3
PKG_B_BOREAL_EXCLUSION_NOTE = 5
PKG_B_CASCADE_DECLARED_FLOW_GPM = 2300.0  # >= base 2200, < governing RFI 2400

# Expected Spec 1 price_status per (vendor_id, line_id), written from the scenario
# definition for y_gold (task 6.4). Specialists never read this.
_PKG_B_ALL_PRICED: dict[str, str] = {r.item_code: "PRICED" for r in PKG_B_BID_FORM}
PKG_B_EXPECTED_PRICE_STATUS: dict[str, dict[str, str]] = {
    VENDOR_GLACIER: {**_PKG_B_ALL_PRICED, PKG_B_ITEM_GLYCOL_FILL: "FOOTNOTE_EXCLUDED"},
    VENDOR_BOREAL: {
        **_PKG_B_ALL_PRICED,
        PKG_B_ITEM_FACTORY_PERF_TEST: "FOOTNOTE_EXCLUDED",
        PKG_B_ITEM_VIBRATION_ISOLATORS: "BLANK_MISSING",
        PKG_B_ITEM_RIGGING: "FOOTNOTE_EXCLUDED",
    },
    VENDOR_CASCADE: {**_PKG_B_ALL_PRICED, PKG_B_ITEM_VIBRATION_ISOLATORS: "INCLUDED_ZERO"},
}

_PKG_B_CLASS_COUNTS_BY_REVISION: dict[str, dict[str, int]] = {
    PKG_B_IFC_REV_A_DOC_ID: {PKG_B_CHILLER_CLASS: len(PKG_B_REV_A_CHILLERS)},
    PKG_B_IFC_REV_B_DOC_ID: {PKG_B_CHILLER_CLASS: len(PKG_B_REV_B_CHILLERS)},
}
_PKG_B_REV_A_CHILLER_COUNT = len(PKG_B_REV_A_CHILLERS)
_PKG_B_REV_B_CHILLER_COUNT = len(PKG_B_REV_B_CHILLERS)


def _pkg_b_line(
    item_code: str,
    quantity: float,
    price_form: str = "PRICED",
    unit_price_usd: float | None = None,
    note_number: int | None = None,
) -> QuoteLine:
    return bid_form_quote_line(
        PKG_B_BID_FORM, item_code, quantity, price_form, unit_price_usd, note_number
    )


def _pkg_b_declarations(
    capacity: tuple[float, str], flow: tuple[float, str]
) -> tuple[QuoteDeclaration, ...]:
    """Declarations in Requirement Schedule parameter order; every flag declared true."""
    return (
        QuoteDeclaration(PARAM_COOLING_CAPACITY, format_spec_number(capacity[0]), capacity[1]),
        QuoteDeclaration(PARAM_CHILLED_WATER_FLOW, format_spec_number(flow[0]), flow[1]),
        QuoteDeclaration(PARAM_FACTORY_PERFORMANCE_TEST, FLAG_TRUE, NO_VALUE),
        QuoteDeclaration(PARAM_GLYCOL_FILL, FLAG_TRUE, NO_VALUE),
        QuoteDeclaration(PARAM_VIBRATION_ISOLATION, FLAG_TRUE, NO_VALUE),
    )


def _pkg_b_basis(revision_doc_id: str, chillers: int) -> tuple[str, ...]:
    return (
        f"Proposal for {PKG_B_PROJECT_NAME}, Section 23 64 16 centrifugal water chillers, per "
        f"{PKG_B_SPEC_DOC_ID} and {PKG_B_RFI_DOC_ID} (RFI No. 209 acknowledged).",
        f"Quantities are based on BIM revision {revision_doc_id} ({chillers} chillers).",
    )


def _pkg_b_quote(
    vendor_id: str,
    *,
    revision_doc_id: str,
    chillers: int,
    lines: tuple[QuoteLine, ...],
    declarations: tuple[QuoteDeclaration, ...],
    scope_inclusions: tuple[str, ...],
    scope_exclusions: tuple[str, ...] = (),
    footnotes: tuple[QuoteFootnote, ...] = (),
) -> VendorQuote:
    filename = PKG_B_QUOTE_FILENAMES[vendor_id]
    return VendorQuote(
        filename=filename,
        doc_id=Path(filename).stem,
        vendor_id=vendor_id,
        vendor_name=_registry_vendor_name(vendor_id),
        package_id=PACKAGE_B_ID,
        project_name=PKG_B_PROJECT_NAME,
        quote_ref=PKG_B_QUOTE_REFS[vendor_id],
        quote_date=PKG_B_QUOTE_DATE,
        validity_days=PKG_B_QUOTE_VALIDITY_DAYS,
        lead_time_weeks=PKG_B_VENDOR_LEAD_TIMES[vendor_id],
        quantity_basis_revision=revision_doc_id,
        basis_paragraphs=_pkg_b_basis(revision_doc_id, chillers),
        lines=lines,
        declarations=declarations,
        scope_inclusions=scope_inclusions,
        scope_exclusions=scope_exclusions,
        footnotes=footnotes,
        required_total_usd=PKG_B_QUOTE_TOTALS_USD[vendor_id],
    )


_PKG_B_GLACIER_NOTE_3 = QuoteFootnote(
    PKG_B_GLACIER_EXCLUSION_NOTE,
    f"Item {PKG_B_ITEM_GLYCOL_FILL} (chilled-water loop glycol fill) is excluded from this "
    "proposal; glycol supply and fill by others.",
    (PKG_B_ITEM_GLYCOL_FILL,),
)
_PKG_B_BOREAL_NOTE_5 = QuoteFootnote(
    PKG_B_BOREAL_EXCLUSION_NOTE,
    f"Items {PKG_B_ITEM_FACTORY_PERF_TEST} and {PKG_B_ITEM_RIGGING} (factory performance "
    "testing, rigging and setting) are excluded from this proposal.",
    (PKG_B_ITEM_FACTORY_PERF_TEST, PKG_B_ITEM_RIGGING),
)

PKG_B_QUOTES: tuple[VendorQuote, ...] = (
    _pkg_b_quote(
        VENDOR_GLACIER,
        revision_doc_id=PKG_B_IFC_REV_B_DOC_ID,
        chillers=_PKG_B_REV_B_CHILLER_COUNT,
        lines=(
            _pkg_b_line(PKG_B_ITEM_CHILLER, _PKG_B_REV_B_CHILLER_COUNT, unit_price_usd=620_000.0),
            _pkg_b_line(
                PKG_B_ITEM_GLYCOL_FILL,
                1,
                "FOOTNOTE_EXCLUDED",
                note_number=PKG_B_GLACIER_EXCLUSION_NOTE,
            ),
            _pkg_b_line(PKG_B_ITEM_FACTORY_PERF_TEST, 1, unit_price_usd=30_000.0),
            _pkg_b_line(
                PKG_B_ITEM_VIBRATION_ISOLATORS, _PKG_B_REV_B_CHILLER_COUNT, unit_price_usd=9_000.0
            ),
            _pkg_b_line(PKG_B_ITEM_RIGGING, 1, unit_price_usd=40_000.0),
            _pkg_b_line(PKG_B_ITEM_STARTUP, 1, unit_price_usd=25_000.0),
        ),
        declarations=_pkg_b_declarations(PKG_B_CH1_CAPACITY, PKG_B_CH1_FLOW),
        scope_inclusions=(
            f"Chillers, factory performance testing, vibration isolators, rigging and setting, "
            f"and startup (items {PKG_B_ITEM_CHILLER} and {PKG_B_ITEM_FACTORY_PERF_TEST} through "
            f"{PKG_B_ITEM_STARTUP}), as itemized.",
        ),
        scope_exclusions=(f"See Note {PKG_B_GLACIER_EXCLUSION_NOTE}.",),
        footnotes=(_PKG_B_GLACIER_NOTE_3,),
    ),
    _pkg_b_quote(
        VENDOR_BOREAL,
        revision_doc_id=PKG_B_IFC_REV_A_DOC_ID,
        chillers=_PKG_B_REV_A_CHILLER_COUNT,
        lines=(
            _pkg_b_line(PKG_B_ITEM_CHILLER, _PKG_B_REV_A_CHILLER_COUNT, unit_price_usd=640_000.0),
            _pkg_b_line(PKG_B_ITEM_GLYCOL_FILL, 1, unit_price_usd=21_000.0),
            _pkg_b_line(
                PKG_B_ITEM_FACTORY_PERF_TEST,
                1,
                "FOOTNOTE_EXCLUDED",
                note_number=PKG_B_BOREAL_EXCLUSION_NOTE,
            ),
            _pkg_b_line(
                PKG_B_ITEM_VIBRATION_ISOLATORS, _PKG_B_REV_A_CHILLER_COUNT, "BLANK_MISSING"
            ),
            _pkg_b_line(
                PKG_B_ITEM_RIGGING, 1, "FOOTNOTE_EXCLUDED", note_number=PKG_B_BOREAL_EXCLUSION_NOTE
            ),
            _pkg_b_line(PKG_B_ITEM_STARTUP, 1, unit_price_usd=24_000.0),
        ),
        declarations=_pkg_b_declarations(PKG_B_CH2_CAPACITY, PKG_B_CH2_FLOW),
        scope_inclusions=("Chillers, glycol fill, and startup and commissioning, as itemized.",),
        scope_exclusions=(f"See Note {PKG_B_BOREAL_EXCLUSION_NOTE}.",),
        footnotes=(_PKG_B_BOREAL_NOTE_5,),
    ),
    _pkg_b_quote(
        VENDOR_CASCADE,
        revision_doc_id=PKG_B_IFC_REV_B_DOC_ID,
        chillers=_PKG_B_REV_B_CHILLER_COUNT,
        lines=(
            _pkg_b_line(PKG_B_ITEM_CHILLER, _PKG_B_REV_B_CHILLER_COUNT, unit_price_usd=598_000.0),
            _pkg_b_line(PKG_B_ITEM_GLYCOL_FILL, 1, unit_price_usd=20_000.0),
            _pkg_b_line(PKG_B_ITEM_FACTORY_PERF_TEST, 1, unit_price_usd=32_000.0),
            _pkg_b_line(
                PKG_B_ITEM_VIBRATION_ISOLATORS, _PKG_B_REV_B_CHILLER_COUNT, "INCLUDED_ZERO"
            ),
            _pkg_b_line(PKG_B_ITEM_RIGGING, 1, unit_price_usd=39_000.0),
            _pkg_b_line(PKG_B_ITEM_STARTUP, 1, unit_price_usd=23_000.0),
        ),
        declarations=_pkg_b_declarations(
            PKG_B_CH1_CAPACITY, (PKG_B_CASCADE_DECLARED_FLOW_GPM, UNIT_GPM)
        ),
        scope_inclusions=(
            f"All Bid Form items {PKG_B_ITEM_CHILLER} through {PKG_B_ITEM_STARTUP} are included "
            f"as itemized; vibration isolators ({PKG_B_ITEM_VIBRATION_ISOLATORS}) are included "
            "at no charge.",
        ),
    ),
)


def _check_package_b_quote_design() -> list[str]:
    """Package B quote invariants: generic checks plus scenario literals from the task."""
    problems: list[str] = []
    vendor_ids = [q.vendor_id for q in PKG_B_QUOTES]
    if sorted(vendor_ids) != sorted(PKG_B_VENDOR_LEAD_TIMES):
        problems.append(f"Package B quote vendors {vendor_ids} != schedule vendors")
    for quote in PKG_B_QUOTES:
        problems += _check_quote_design(quote, PKG_B_BID_FORM, _PKG_B_CLASS_COUNTS_BY_REVISION)
        forms = {line.item_code: line.price_form for line in quote.lines}
        if forms != PKG_B_EXPECTED_PRICE_STATUS[quote.vendor_id]:
            problems.append(f"{quote.doc_id}: price forms {forms} != expected statuses")
        if quote.filename != PKG_B_QUOTE_FILENAMES[quote.vendor_id]:
            problems.append(f"{quote.doc_id}: filename {quote.filename!r}")
    return problems


def generate_package_b_quotes(pkg_dir: Path) -> list[Path]:
    """Write the three Titan quote PDFs into ``pkg_dir / quotes``."""
    problems = _check_package_b_quote_design()
    if problems:
        raise DatasetValidationError("; ".join(problems))
    quotes_dir = pkg_dir / QUOTES_DIRNAME
    return [
        generate_vendor_quote(quotes_dir / q.filename, q, subject=PKG_B_PROJECT_NAME)
        for q in PKG_B_QUOTES
    ]


def validate_package_b_quotes(pkg_dir: Path) -> list[str]:
    """Re-parse every Titan quote PDF with Spec 1's unmodified ``parse_pdf``."""
    problems = _check_package_b_quote_design()
    for quote in PKG_B_QUOTES:
        problems += validate_vendor_quote(pkg_dir / QUOTES_DIRNAME / quote.filename, quote)
    return problems


# =============================================================================
# Ground-truth oracle y_gold.json (generic layer: Package A task 5.5, reused by Package B 6.4)
# -----------------------------------------------------------------------------
# Labels are derived ONLY from scenario constants (Requirement Schedule / Bid Form rows, quote
# lines and declarations, IFC element specs and GUIDs, CWICR rows, registry records, lead
# times, OEM catalog families) by the DATASET_CONTRACT.md section J rules, re-implemented
# below in plain Python. Nothing from aegis_procure.specialists / services / pipeline is
# imported. Spec 1 solvers and the generated artifacts on disk are used ONLY by
# ``validate_y_gold`` as an independent cross-check of the locally derived labels.
# =============================================================================

Y_GOLD_FILENAME = "y_gold.json"
Y_GOLD_SCHEMA_VERSION = 1
Y_GOLD_GENERATION_METHOD = "scenario_definition"
Y_GOLD_ORACLE_NOTICE = (
    "Benchmark labels for evaluation only; never runtime input; not derived from agent output"
)
Y_GOLD_RULES_REFERENCE = f"{DATASET_CONTRACT_FILENAME} sections E and J"
Y_GOLD_TOP_LEVEL_FIELDS: frozenset[str] = frozenset(
    {
        "bid_lines",
        "bim_diffs",
        "cnp_clarifications",
        "compliance",
        "cwicr_adjustments",
        "equivalents",
        "generation_method",
        "hcail",
        "key_conventions",
        "landed_cost",
        "oracle_notice",
        "package_id",
        "precedence",
        "prequal",
        "quantity_reconciliation",
        "required_provenance",
        "rules_reference",
        "schedule",
        "schema_version",
    }
)
# Citation doc_ids of the shared knowledge bases (J11: doc_id = file stem).
CWICR_DOC_ID = Path(CWICR_DB_FILENAME).stem
OEM_CATALOG_DOC_ID = Path(OEM_CATALOG_FILENAME).stem

VERDICT_PASS = "PASS"
VERDICT_FAIL = "FAIL"
VERDICT_ALERT = "ALERT"
VERDICT_MANUAL_CHECK = "MANUAL_CHECK"
_ESCALATING_VERDICTS = (VERDICT_ALERT, VERDICT_MANUAL_CHECK)
SUBJECT_VENDOR = "vendor"
SUBJECT_IFC_ELEMENT = "ifc_element"

# J4-J6 bid leveling.
PLUG_PRICE_STATUSES: tuple[str, ...] = ("BLANK_MISSING", "FOOTNOTE_EXCLUDED", "AMBIGUOUS_TBD")
REVISION_PRICE_STATUSES: tuple[str, ...] = ("PRICED", "INCLUDED_ZERO")
CNP_PRICE_STATUSES: tuple[str, ...] = ("AMBIGUOUS_TBD", "BLANK_MISSING")
CWICR_LUMP_SUM_UNIT = "LS"
CNP_MAX_ROUNDS = 2
CNP_MESSAGE_SEQUENCE: tuple[str, ...] = ("cfp", "propose", "refine")
CNP_DETERMINISTIC_TERMINATION = "ROUND_LIMIT_REACHED"

# J7 schedule.
LD_CLASS_NONE = "NO_LD_EXPOSURE"
LD_CLASS_EXPOSED = "LD_EXPOSURE"
LD_HIGH_EXPOSURE_THRESHOLD_USD = 2_000_000.0
SCHEDULE_LD_PERCENTILE = 0.8  # P80 drives slip and LD (contract section F)
DAYS_PER_WEEK = 7.0
# Analytic P80 vs Spec 1 simulate P80 (5000 seeded trials): allowed sampling difference.
SCHEDULE_P80_CROSS_CHECK_TOL_WEEKS = 0.5

# J8 OEM equivalents.
MATCH_ACCEPTABLE_EQUIVALENT = "ACCEPTABLE_EQUIVALENT"
MATCH_MANUAL_CHECK = "MANUAL_CHECK"
OEM_MATCH_CONFIDENCE: dict[str, float] = {
    MATCH_ACCEPTABLE_EQUIVALENT: 0.8,
    MATCH_MANUAL_CHECK: 0.0,
}
OEM_MANUAL_CHECK_DESCRIPTION_PREFIX = "MANUAL_CHECK:"
OEM_CATEGORY_REQUIREMENT_PARAMETER = "equipment_category"
CRITERION_PASS = "PASS"
CRITERION_FAIL = "FAIL"
CRITERION_UNVERIFIED = "UNVERIFIED"

# J9 prequalification.
CONFLICT_TRIGGER_PREFIX = "CONFLICTING_EVIDENCE:"

# J10 H-CAIL.
HCAIL_RECOMMEND_AWARD = "RECOMMEND_AWARD"
HCAIL_HOLD = "HOLD_FOR_CLARIFICATION"
HCAIL_ESCALATE = "ESCALATE_MANUAL_CHECK"

# Local copies of the documented rules (not imported from Spec 1, so labels stay independent).
_GOLD_AUTHORITY_RANK: dict[str, int] = {"RFI": 3, "ADDENDUM": 2, "BIM_REV_B": 1, "BASE_SPEC": 0}
KW_TH_PER_TON = 3.5168  # 1 refrigeration ton = 12,000 Btu/h (contract section H)
L_PER_S_PER_GPM = 0.0630902  # 1 US GPM (contract section H)
_GOLD_UNIT_TABLE: dict[str, tuple[str, float]] = {
    "A": ("current", 1.0),
    "kA": ("current", 1_000.0),
    "V": ("voltage", 1.0),
    "kV": ("voltage", 1_000.0),
    "kW": ("power", 1_000.0),
    UNIT_TONS: ("cooling_capacity", KW_TH_PER_TON),
    UNIT_GPM: ("flow", L_PER_S_PER_GPM),
    UNIT_LPS: ("flow", 1.0),
}
_GOLD_USD_RE = re.compile(r"\$?[0-9][0-9,]*(\.[0-9]+)?")

Y_GOLD_KEY_CONVENTIONS: dict[str, str] = {
    "bid_lines": "(vendor_id, line_id); line_id = Bid Form Item Code",
    "bim_diffs": "ifc_guid",
    "citation_doc_id": (
        "file stem of the cited artifact (spec / RFI / quote PDF, IFC file e.g. hyperion_revB, "
        f"{CWICR_DOC_ID}, {OEM_CATALOG_DOC_ID}, {VENDOR_REGISTRY_DOC_ID})"
    ),
    "cnp_clarifications": "(vendor_id, line_id)",
    "compliance": (
        "requirement_id = '{subject_id}::{clause_id}'; subject_id = vendor_id (declaration "
        "check) or ifc_guid (BIM element of the latest revision); clause_id = governing clause"
    ),
    "cwicr_adjustments": "(vendor_id, line_id) -> cwicr_id",
    "equivalents": (
        "original_requirement_id = '{vendor_id}::{vendor_lead_time_node_id}', "
        "candidate_oem_sku = OEM catalog family key"
    ),
    "landed_cost": "vendor_id",
    "prequal": "vendor_id",
    "quantity_reconciliation": "(vendor_id, line_id)",
    "schedule": "forecast_node_id = '{vendor_id}::{ld_milestone_node_id}'",
}


@dataclass(frozen=True)
class BimElementSpec:
    """Scenario definition of one IFC product in one revision (what the IFC generator writes)."""

    ifc_guid: str
    ifc_class: str
    name: str
    container: str
    property_sets: dict[str, dict[str, Any]]
    quantities: dict[str, float]


@dataclass(frozen=True)
class BimRevisionSpec:
    doc_id: str
    filename: str
    elements: tuple[BimElementSpec, ...]


@dataclass(frozen=True)
class GoldScenario:
    """Every scenario constant one package's y_gold is derived from (contract section J).

    ``revisions`` is ordered oldest first; the last one is the governing (latest) revision.
    ``expected_price_status`` / ``expected_prequal_verdicts`` are the hand-written scenario
    design tables; they are used only to cross-check the rule-derived labels.
    """

    package_id: str
    documents: tuple[SpecDocument, ...]
    revisions: tuple[BimRevisionSpec, ...]
    quotes: tuple[VendorQuote, ...]
    schedule: ScheduleScenario
    schedule_filename: str
    expected_price_status: dict[str, dict[str, str]]
    expected_prequal_verdicts: dict[str, str]
    cwicr_rates: tuple[CwicrRateRow, ...] = CWICR_RATES
    vendor_records: tuple[dict[str, Any], ...] = VENDOR_RECORDS
    oem_families: tuple[dict[str, Any], ...] = OEM_FAMILIES


@dataclass(frozen=True)
class _GoldRequirement:
    """One Requirement Schedule row with its document context."""

    row: RequirementRow
    doc_id: str
    authority: str
    issued: str
    page_no: int

    @property
    def unit(self) -> str | None:
        return None if self.row.unit == NO_VALUE else self.row.unit

    @property
    def required_value(self) -> str | float | bool | list[str]:
        """``SpecRequirement.required_value`` per J1 (flag bool, enum/range list, else float)."""
        text = self.row.required_value
        if self.row.operator == "flag":
            return text == FLAG_TRUE
        if self.row.operator == "enum_in":
            return [v.strip() for v in text.split(ENUM_VALUE_SEPARATOR)]
        if self.row.operator == "range":
            return [v.strip() for v in text.split(RANGE_SEPARATOR)]
        return float(text)

    @property
    def catalog_key(self) -> str | None:
        """OEM ``requirement_parameter`` this requirement supplies (J8 bridge); None if none."""
        return OEM_REQUIREMENT_PARAMETER_BY_SOURCE.get((self.row.parameter, self.unit))


@dataclass(frozen=True)
class _GoldClaim:
    subject_type: str
    subject_id: str
    doc_id: str
    raw_value: Any  # as declared / stored; None when the evidence is missing
    raw_unit: str | None


def oem_requirement_key(parameter: str, unit: str | None) -> str:
    """OEM criterion ``requirement_parameter`` a governing requirement supplies (J8).

    ``<parameter>`` for unitless requirements, else ``<parameter>_<unit lower-cased>``
    (e.g. ``sccr`` in ``kA`` -> ``sccr_ka``, ``system_voltage`` in ``V`` -> ``system_voltage_v``).
    """
    return parameter if unit is None else f"{parameter}_{unit.lower()}"


# J8 parameter bridge (DATASET_CONTRACT.md section J8, normative and package-independent):
# OEM catalog criterion ``requirement_parameter`` -> the Requirement Schedule (Parameter, Unit)
# that supplies it. Every entry follows ``oem_requirement_key``. A criterion key that is neither
# ``equipment_category`` nor a bridge key is supplied by no Requirement Schedule parameter and
# is never applicable (listed explicitly below so a catalog edit cannot add an unmapped key).
OEM_REQUIREMENT_PARAMETER_BRIDGE: dict[str, tuple[str, str | None]] = {
    "busbar_material": (PARAM_BUSBAR_MATERIAL, None),
    "cooling_capacity_tons": (PARAM_COOLING_CAPACITY, UNIT_TONS),
    "sccr_ka": (PARAM_SCCR, "kA"),
    "system_voltage_v": (PARAM_SYSTEM_VOLTAGE, "V"),
}
OEM_REQUIREMENT_PARAMETER_BY_SOURCE: dict[tuple[str, str | None], str] = {
    source: key for key, source in OEM_REQUIREMENT_PARAMETER_BRIDGE.items()
}
OEM_UNSUPPLIED_REQUIREMENT_PARAMETERS: frozenset[str] = frozenset(
    {
        "breaker_frame_current_a",
        "interrupting_rating_ka",
        "main_bus_rating_a",
        "max_full_load_kw_per_ton",
        "refrigerant",
    }
)


def _check_oem_parameter_bridge(families: Sequence[dict[str, Any]]) -> list[str]:
    """The J8 bridge is consistent with the naming rule, the vocabulary, and the catalog."""
    problems = [
        f"J8 bridge {key!r}: != oem_requirement_key{source}"
        for key, source in sorted(OEM_REQUIREMENT_PARAMETER_BRIDGE.items())
        if key != oem_requirement_key(*source) or source[0] not in PARAMETER_VOCABULARY
    ]
    known = (
        set(OEM_REQUIREMENT_PARAMETER_BRIDGE)
        | OEM_UNSUPPLIED_REQUIREMENT_PARAMETERS
        | {OEM_CATEGORY_REQUIREMENT_PARAMETER}
    )
    if OEM_UNSUPPLIED_REQUIREMENT_PARAMETERS & set(OEM_REQUIREMENT_PARAMETER_BRIDGE):
        problems.append("J8 bridge keys overlap the unsupplied requirement_parameter set")
    used = {c["requirement_parameter"] for f in families for c in f["compatibility_criteria"]}
    problems += [
        f"catalog requirement_parameter {key!r} is not in the J8 bridge table"
        for key in sorted(used - known)
    ]
    return problems


def _parse_issued(issued: str) -> datetime:
    return datetime.fromisoformat(issued.replace("Z", "+00:00"))


def _gold_float(value: Any) -> float | None:
    """Finite float from a number or numeric string; None for bools / non-numeric text."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        result = float(value.strip()) if isinstance(value, str) else float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _gold_parse_usd(text: str) -> float | None:
    """Amount of a printed ``$12,345.00`` literal; None for anything else."""
    cleaned = text.strip()
    if not _GOLD_USD_RE.fullmatch(cleaned):
        return None
    return float(cleaned.lstrip("$").replace(",", ""))


def _gold_requirements(scenario: GoldScenario) -> list[_GoldRequirement]:
    return [
        _GoldRequirement(row, d.doc_id, d.authority, d.issued, d.requirement_page)
        for d in scenario.documents
        for row in d.requirements
    ]


def _gold_governing(
    requirements: Sequence[_GoldRequirement],
) -> dict[str, tuple[_GoldRequirement, list[_GoldRequirement]]]:
    """J1 precedence per parameter: authority rank, then latest Issued, then smallest id."""
    by_parameter: dict[str, list[_GoldRequirement]] = {}
    for req in requirements:
        by_parameter.setdefault(req.row.parameter, []).append(req)
    governing: dict[str, tuple[_GoldRequirement, list[_GoldRequirement]]] = {}
    for parameter, candidates in sorted(by_parameter.items()):
        ordered = sorted(candidates, key=lambda c: c.row.clause_id)
        ordered.sort(
            key=lambda c: (_GOLD_AUTHORITY_RANK[c.authority], _parse_issued(c.issued)),
            reverse=True,
        )
        governing[parameter] = (ordered[0], ordered[1:])
    return governing


def _gold_bid_form(scenario: GoldScenario) -> dict[str, BidFormRow]:
    return {r.item_code: r for d in scenario.documents for r in d.bid_form}


def _gold_class_counts(revision: BimRevisionSpec) -> dict[str, int]:
    counts: dict[str, int] = {}
    for element in revision.elements:
        counts[element.ifc_class] = counts.get(element.ifc_class, 0) + 1
    return counts


def _gold_required_quantity(row: BidFormRow, class_counts: dict[str, int]) -> float:
    """J3: IFC class -> count in the latest revision; number -> itself; ``LS`` -> 1."""
    basis = row.quantity_basis
    if basis == QUANTITY_BASIS_LS:
        return 1.0
    if basis.startswith("Ifc"):
        return float(class_counts.get(basis, 0))
    quantity = _gold_float(basis)
    if quantity is None:
        raise DatasetValidationError(f"{row.item_code}: unusable Quantity Basis {basis!r}")
    return quantity


# --- J1 compliance ------------------------------------------------------------------------


def _gold_vendor_claim(quote: VendorQuote, req: _GoldRequirement) -> _GoldClaim:
    """Declared Value / Unit for the requirement's parameter (None when not declared)."""
    declaration = next((d for d in quote.declarations if d.parameter == req.row.parameter), None)
    if declaration is None:
        return _GoldClaim(SUBJECT_VENDOR, quote.vendor_id, quote.doc_id, None, None)
    text = declaration.declared_value
    value: Any = text
    if req.row.operator == "flag" and text in (FLAG_TRUE, FLAG_FALSE):
        value = text == FLAG_TRUE
    elif req.row.operator in NUMERIC_OPERATORS:
        number = _gold_float(text)
        value = text if number is None else number
    unit = None if declaration.unit == NO_VALUE else declaration.unit
    return _GoldClaim(SUBJECT_VENDOR, quote.vendor_id, quote.doc_id, value, unit)


def _gold_bim_claim(element: BimElementSpec, revision_doc_id: str, parameter: str) -> _GoldClaim:
    """Pset property named ``parameter`` (unit from ``<parameter>_unit``); None when absent."""
    for properties in element.property_sets.values():
        if parameter in properties:
            unit = properties.get(unit_property_name(parameter))
            return _GoldClaim(
                SUBJECT_IFC_ELEMENT,
                element.ifc_guid,
                revision_doc_id,
                properties[parameter],
                unit if isinstance(unit, str) else None,
            )
    return _GoldClaim(SUBJECT_IFC_ELEMENT, element.ifc_guid, revision_doc_id, None, None)


def _gold_effective_claim(
    raw_value: Any, raw_unit: str | None, required_unit: str | None
) -> tuple[Any, str | None]:
    """Section H: a ``kW_th`` claim against a ``Tons`` requirement is converted first."""
    number = _gold_float(raw_value)
    if raw_unit == UNIT_KW_TH and required_unit == UNIT_TONS and number is not None:
        return number / KW_TH_PER_TON, UNIT_TONS
    return raw_value, raw_unit


def _gold_verdict(
    operator: str,
    required: Any,
    claimed: Any,
    required_unit: str | None,
    claim_unit: str | None,
) -> tuple[str, bool]:
    """(verdict, unit_normalized) by the documented clause rules (contract header, J1)."""
    if claimed is None:
        return VERDICT_ALERT, False
    if operator == "flag":
        if not isinstance(claimed, bool) or not isinstance(required, bool):
            return VERDICT_MANUAL_CHECK, False
        return (VERDICT_PASS if claimed == required else VERDICT_FAIL), False
    if operator == "enum_in":
        if not isinstance(claimed, str) or not isinstance(required, list):
            return VERDICT_MANUAL_CHECK, False
        return (VERDICT_PASS if claimed in required else VERDICT_FAIL), False
    claimed_num = _gold_float(claimed)
    if claimed_num is None:
        return VERDICT_MANUAL_CHECK, False
    bounds = required if operator == "range" else [required]
    required_nums = [_gold_float(b) for b in bounds]
    if any(b is None for b in required_nums) or (operator == "range" and len(bounds) != 2):
        return VERDICT_MANUAL_CHECK, False
    nums = [b for b in required_nums if b is not None]
    normalized = False
    if required_unit is not None and claim_unit is not None:
        claim_dim = _GOLD_UNIT_TABLE.get(claim_unit)
        req_dim = _GOLD_UNIT_TABLE.get(required_unit)
        if claim_dim is None or req_dim is None or claim_dim[0] != req_dim[0]:
            return VERDICT_MANUAL_CHECK, False
        claimed_num *= claim_dim[1]
        nums = [n * req_dim[1] for n in nums]
        normalized = True
    if operator == ">=":
        ok = claimed_num >= nums[0]
    elif operator == "<=":
        ok = claimed_num <= nums[0]
    elif operator == "==":
        ok = claimed_num == nums[0]
    else:
        ok = nums[0] <= claimed_num <= nums[1]
    return (VERDICT_PASS if ok else VERDICT_FAIL), normalized


def _gold_clause_label(req: _GoldRequirement, claim: _GoldClaim) -> dict[str, Any]:
    value, unit = _gold_effective_claim(claim.raw_value, claim.raw_unit, req.unit)
    verdict, normalized = _gold_verdict(req.row.operator, req.required_value, value, req.unit, unit)
    original = (
        None if claim.raw_value is None else {"unit": claim.raw_unit, "value": claim.raw_value}
    )
    return {
        "citation_doc_ids": sorted({req.doc_id, claim.doc_id}),
        "claimed_unit": unit,
        "claimed_value": value,
        "clause_id": req.row.clause_id,
        "expected_verdict": verdict,
        "operator": req.row.operator,
        "original_claim": original,
        "parameter": req.row.parameter,
        "required_unit": req.unit,
        "required_value": req.required_value,
        "requirement_id": clause_result_key(claim.subject_id, req.row.clause_id),
        "subject_id": claim.subject_id,
        "subject_type": claim.subject_type,
        "unit_normalized": normalized,
    }


def _gold_compliance(
    scenario: GoldScenario,
    governing: dict[str, tuple[_GoldRequirement, list[_GoldRequirement]]],
) -> list[dict[str, Any]]:
    """J1: every vendor x governing requirement, plus every latest-revision element check."""
    latest = scenario.revisions[-1]
    labels: list[dict[str, Any]] = []
    for parameter, (req, _superseded) in governing.items():
        for quote in scenario.quotes:
            labels.append(_gold_clause_label(req, _gold_vendor_claim(quote, req)))
        if req.row.applies_to == NO_VALUE:
            continue
        for element in latest.elements:
            if element.ifc_class == req.row.applies_to:
                claim = _gold_bim_claim(element, latest.doc_id, parameter)
                labels.append(_gold_clause_label(req, claim))
    return sorted(labels, key=lambda e: e["requirement_id"])


def _gold_precedence(
    governing: dict[str, tuple[_GoldRequirement, list[_GoldRequirement]]],
) -> list[dict[str, Any]]:
    return [
        {
            "governing_clause_id": winner.row.clause_id,
            "governing_doc_id": winner.doc_id,
            "parameter": parameter,
            "superseded_clause_ids": [s.row.clause_id for s in superseded],
        }
        for parameter, (winner, superseded) in governing.items()
    ]


# --- BIM diffs ---------------------------------------------------------------------------


def _flat_properties(element: BimElementSpec) -> dict[str, Any]:
    return {
        f"{pset}.{name}": value
        for pset, properties in element.property_sets.items()
        for name, value in properties.items()
    }


def _gold_bim_diffs(scenario: GoldScenario) -> list[dict[str, Any]]:
    """GUID-keyed diff of the first vs latest revision specs (contract section D)."""
    old = {e.ifc_guid: e for e in scenario.revisions[0].elements}
    new = {e.ifc_guid: e for e in scenario.revisions[-1].elements}
    labels: list[dict[str, Any]] = []
    for guid in sorted(new.keys() - old.keys()):
        labels.append(_bim_diff_label(new[guid], [BimChangeType.ADDED], {}))
    for guid in sorted(old.keys() - new.keys()):
        labels.append(_bim_diff_label(old[guid], [BimChangeType.DELETED], {}))
    for guid in sorted(old.keys() & new.keys()):
        a, b = old[guid], new[guid]
        change_types: list[BimChangeType] = []
        if a.ifc_class != b.ifc_class:
            change_types.append(BimChangeType.TYPE_CHANGED)
        if a.container != b.container:
            change_types.append(BimChangeType.CONTAINER_CHANGED)
        pa, pb = _flat_properties(a), _flat_properties(b)
        property_changes = {
            key: [pa.get(key), pb.get(key)]
            for key in sorted(pa.keys() | pb.keys())
            if (key in pa) != (key in pb) or pa.get(key) != pb.get(key)
        }
        if property_changes:
            change_types.append(BimChangeType.PROPERTY_MODIFIED)
        if a.quantities != b.quantities:
            change_types.append(BimChangeType.QUANTITY_MODIFIED)
        if change_types:
            labels.append(_bim_diff_label(b, change_types, property_changes))
    return sorted(labels, key=lambda e: e["ifc_guid"])


def _bim_diff_label(
    element: BimElementSpec, change_types: list[BimChangeType], property_changes: dict[str, Any]
) -> dict[str, Any]:
    return {
        "change_types": [c.value for c in change_types],
        "element_name": element.name,
        "ifc_guid": element.ifc_guid,
        "property_changes": property_changes,
    }


# --- J2-J6 bid leveling --------------------------------------------------------------------


def _gold_price_status(unit_price_cell: str, footnotes: dict[int, str]) -> str:
    """J2: status of a printed Unit Price cell (same outcome as section C's mapping)."""
    text = unit_price_cell.strip()
    if not text:
        return "BLANK_MISSING"
    if text == PRICE_INCLUDED_ZERO:
        return "INCLUDED_ZERO"
    excluded = _EXCLUDED_CELL_RE.match(text)
    if excluded is not None:
        note = footnotes.get(int(excluded.group(1)), "")
        return "FOOTNOTE_EXCLUDED" if note.strip() else "AMBIGUOUS_TBD"
    return "PRICED" if _gold_parse_usd(text) is not None else "AMBIGUOUS_TBD"


def _gold_quote_total(quote: VendorQuote) -> float:
    """Amount printed after ``Quote Total: `` (any suffix ignored)."""
    printed = quote.total_line()[len(QUOTE_TOTAL_PREFIX) :].split(" ", 1)[0]
    amount = _gold_parse_usd(printed)
    if amount is None:
        raise DatasetValidationError(f"{quote.doc_id}: unparseable total line {printed!r}")
    return amount


def _gold_bids(scenario: GoldScenario) -> dict[str, list[dict[str, Any]]]:
    """J2-J6 labels: bid lines, CWICR plugs, revision reconciliation, landed cost, CNP."""
    bid_form = _gold_bid_form(scenario)
    class_counts = _gold_class_counts(scenario.revisions[-1])
    rates = {r.cwicr_id: r for r in scenario.cwicr_rates}
    out: dict[str, list[dict[str, Any]]] = {
        "bid_lines": [],
        "cnp_clarifications": [],
        "cwicr_adjustments": [],
        "landed_cost": [],
        "quantity_reconciliation": [],
    }
    for quote in sorted(scenario.quotes, key=lambda q: q.vendor_id):
        vendor_id = quote.vendor_id
        footnotes = {f.number: f.text for f in quote.footnotes}
        plugs: list[dict[str, Any]] = []
        revisions: list[dict[str, Any]] = []
        unresolved: list[str] = []
        for line in quote.lines:
            row = bid_form[line.item_code]
            cells = dict(zip(QUOTE_ITEM_HEADER, line.cells(), strict=True))
            unit_price_cell = cells[_UNIT_PRICE_COLUMN]
            status = _gold_price_status(unit_price_cell, footnotes)
            required = _gold_required_quantity(row, class_counts)
            quoted = float(cells["Qty"])
            out["bid_lines"].append(
                {
                    "cwicr_ref": None if row.cwicr_ref == NO_VALUE else row.cwicr_ref,
                    "expected_price_status": status,
                    "line_id": line.item_code,
                    "quoted_quantity": quoted,
                    "required_quantity": required,
                    "vendor_id": vendor_id,
                }
            )
            if status in PLUG_PRICE_STATUSES and row.cwicr_ref != NO_VALUE:
                rate = rates[row.cwicr_ref]
                is_lump_sum = rate.unit == CWICR_LUMP_SUM_UNIT
                plugs.append(
                    {
                        "cwicr_id": rate.cwicr_id,
                        "cwicr_unit": rate.unit,
                        "cwicr_unit_cost_usd": rate.unit_cost_usd,
                        "line_id": line.item_code,
                        "plug_amount_usd": (
                            rate.unit_cost_usd if is_lump_sum else rate.unit_cost_usd * required
                        ),
                        "plug_quantity": 1.0 if is_lump_sum else required,
                        "reason": status,
                        "vendor_id": vendor_id,
                    }
                )
            elif status in PLUG_PRICE_STATUSES:
                unresolved.append(line.item_code)
                if status in CNP_PRICE_STATUSES:
                    out["cnp_clarifications"].append(
                        {
                            "expected_termination_reason_deterministic_test": (
                                CNP_DETERMINISTIC_TERMINATION
                            ),
                            "expected_verdict": VERDICT_MANUAL_CHECK,
                            "line_id": line.item_code,
                            "max_rounds": CNP_MAX_ROUNDS,
                            "message_sequence": list(CNP_MESSAGE_SEQUENCE),
                            "price_status": status,
                            "vendor_id": vendor_id,
                        }
                    )
            elif status in REVISION_PRICE_STATUSES and quoted < required:
                unit_price = 0.0 if status == "INCLUDED_ZERO" else _gold_parse_usd(unit_price_cell)
                assert unit_price is not None
                additional = required - quoted
                revisions.append(
                    {
                        "additional_cost_usd": additional * unit_price,
                        "additional_quantity": additional,
                        "line_id": line.item_code,
                        "quoted_quantity": quoted,
                        "revised_quantity": required,
                        "unit_price": unit_price,
                        "vendor_id": vendor_id,
                    }
                )
        base = _gold_quote_total(quote)
        plug_total = sum((p["plug_amount_usd"] for p in plugs), 0.0)
        revision_total = sum((r["additional_cost_usd"] for r in revisions), 0.0)
        out["cwicr_adjustments"] += plugs
        out["quantity_reconciliation"] += revisions
        out["landed_cost"].append(
            {
                "base_quoted_total_usd": base,
                "landed_cost_complete": not unresolved,
                "plug_cost_total_usd": plug_total,
                "revision_adjustment_total_usd": revision_total,
                "true_landed_cost_usd": base + plug_total + revision_total,
                "unresolved_line_ids": unresolved,
                "vendor_id": vendor_id,
            }
        )
    return out


# --- J7 schedule (analytic) -----------------------------------------------------------------


def _triangular_cdf(x: float, low: float, mode: float, high: float) -> float:
    if x >= high:
        return 1.0
    if x <= low:
        return 0.0
    if x <= mode:
        return (x - low) ** 2 / ((high - low) * (mode - low))
    return 1.0 - (high - x) ** 2 / ((high - low) * (high - mode))


def _gold_node_cdf(node: BomScheduleNode, dist: RiskDistribution | None, x: float) -> float:
    """P(own sample <= x) for one node (deterministic nodes sit at their p50 week)."""
    if dist is None:
        return 1.0 if x >= node.supplier_lead_time_weeks_p50 else 0.0
    if dist.kind != "triangular":
        raise DatasetValidationError(f"{node.node_id}: analytic y_gold supports triangular only")
    return _triangular_cdf(x, dist.low_weeks, dist.mode_weeks, dist.high_weeks)


def _gold_quantile(cdf: Callable[[float], float], lo: float, hi: float, q: float) -> float:
    """Smallest x in [lo, hi] with cdf(x) >= q (bisection on a monotone CDF)."""
    if cdf(lo) >= q:
        return lo
    for _ in range(200):
        mid = (lo + hi) / 2.0
        if cdf(mid) >= q:
            hi = mid
        else:
            lo = mid
    return hi


def _gold_schedule(scenario: GoldScenario) -> list[dict[str, Any]]:
    """J7 labels from the analytic milestone distribution.

    ``simulate`` sets each completion to max(own sample, dependency completions), and every
    node draws independently, so the LD milestone completes at the max of the own samples of
    its upstream closure: P(M <= x) = prod_n F_n(x). P80 is that product's 0.8-quantile; the
    milestone's own deterministic target week makes P80 >= target, and P80 == target exactly
    when prod_n F_n(target) >= 0.8 (NO_LD_EXPOSURE). ``ld_exposure_lower_bound_usd`` is
    max over upstream distributed nodes with F_n(mode_n) <= 0.8 of (mode_n - target) x 7 x
    ld_per_day (P80(M) >= P80(n) >= mode_n), a bound sampling noise cannot violate.
    """
    sched = scenario.schedule
    nodes = {n.node_id: n for n in sched.nodes}
    depends_on = {n.node_id: list(n.depends_on) for n in sched.nodes}
    ld_id = sched.ld_milestone_node_id
    closure = sorted(_upstream_closure(ld_id, depends_on) | {ld_id})
    target = nodes[ld_id].supplier_lead_time_weeks_p50
    labels: list[dict[str, Any]] = []
    for vendor_id in sorted(sched.vendor_lead_times):
        dists = {d.node_id: d for d in sched.distributions}
        vendor_dist = vendor_lead_time_distribution(
            sched.vendor_lead_time_node_id, sched.vendor_lead_times[vendor_id]
        )
        dists[vendor_dist.node_id] = vendor_dist

        def cdf(x: float, dists: dict[str, RiskDistribution] = dists) -> float:
            return math.prod(_gold_node_cdf(nodes[n], dists.get(n), x) for n in closure)

        lows = [
            dists[n].low_weeks if n in dists else nodes[n].supplier_lead_time_weeks_p50
            for n in closure
        ]
        highs = [
            dists[n].high_weeks if n in dists else nodes[n].supplier_lead_time_weeks_p50
            for n in closure
        ]
        p80 = round(_gold_quantile(cdf, min(lows), max(highs), SCHEDULE_LD_PERCENTILE), 6)
        ld_analytic = max(0.0, (p80 - target) * DAYS_PER_WEEK * sched.ld_per_day_usd)
        exposed = ld_analytic > 0.0
        lower_bound = 0.0
        if exposed:
            for n in closure:
                d = dists.get(n)
                if d is None or d.mode_weeks <= target:
                    continue
                if _gold_node_cdf(nodes[n], d, d.mode_weeks) <= SCHEDULE_LD_PERCENTILE:
                    bound = (d.mode_weeks - target) * DAYS_PER_WEEK * sched.ld_per_day_usd
                    lower_bound = max(lower_bound, bound)
        labels.append(
            {
                "cpm_node_id": ld_id,
                "exceeds_2m": ld_analytic > LD_HIGH_EXPOSURE_THRESHOLD_USD,
                "forecast_node_id": forecast_node_key(vendor_id, ld_id),
                "ld_class": LD_CLASS_EXPOSED if exposed else LD_CLASS_NONE,
                "ld_exposure_analytic_p80_usd": round(ld_analytic, 2),
                "ld_exposure_lower_bound_usd": lower_bound,
                "p80_weeks_analytic": round(p80, 4),
                "p_on_time_analytic": round(cdf(target), 6),
                "target_week": target,
                "vendor_id": vendor_id,
            }
        )
    return labels


# --- J8 OEM equivalents --------------------------------------------------------------------


def _gold_criterion_outcome(operator: str, attribute_value: Any, required: Any) -> str:
    """One compatibility criterion on a verified attribute (catalog ``criterion_operators``)."""
    required_values = required if isinstance(required, list) else [required]
    if operator in (">=", "<="):
        a = _gold_float(attribute_value)
        r = _gold_float(required_values[0]) if len(required_values) == 1 else None
        if a is None or r is None:
            return CRITERION_UNVERIFIED  # not evaluable from public evidence
        ok = a >= r if operator == ">=" else a <= r
        return CRITERION_PASS if ok else CRITERION_FAIL
    if operator == "==":
        if isinstance(attribute_value, str):
            allowed = {str(v).lower() for v in required_values}
            return CRITERION_PASS if attribute_value.lower() in allowed else CRITERION_FAIL
        a = _gold_float(attribute_value)
        if a is None or any(_gold_float(v) is None for v in required_values):
            return CRITERION_UNVERIFIED
        return CRITERION_PASS if a in [_gold_float(v) for v in required_values] else CRITERION_FAIL
    if operator == "contains" and isinstance(attribute_value, list):
        options = {str(v).lower() for v in attribute_value}
        ok = any(str(v).lower() in options for v in required_values)
        return CRITERION_PASS if ok else CRITERION_FAIL
    return CRITERION_UNVERIFIED


def _gold_family_match(
    family: dict[str, Any], requirements: dict[str, _GoldRequirement]
) -> tuple[str, list[dict[str, Any]]] | None:
    """J8 match type for one same-category family; None when a verified criterion fails."""
    attributes = family["attributes"]
    evaluated: list[dict[str, Any]] = []
    for criterion in family["compatibility_criteria"]:
        key = criterion["requirement_parameter"]
        if key == OEM_CATEGORY_REQUIREMENT_PARAMETER:
            continue  # category already matched by candidate selection
        req = requirements.get(key)
        if req is None:
            continue  # requirement does not supply this parameter: not applicable
        attribute = criterion["attribute"]
        outcome = (
            _gold_criterion_outcome(
                criterion["operator"], attributes[attribute], req.required_value
            )
            if attribute in attributes
            else CRITERION_UNVERIFIED
        )
        evaluated.append(
            {
                "attribute": attribute,
                "governing_clause_id": req.row.clause_id,
                "outcome": outcome,
                "requirement_parameter": key,
            }
        )
    outcomes = {e["outcome"] for e in evaluated}
    if CRITERION_FAIL in outcomes:
        return None
    if CRITERION_UNVERIFIED in outcomes or not evaluated:
        return MATCH_MANUAL_CHECK, evaluated
    return MATCH_ACCEPTABLE_EQUIVALENT, evaluated


def _gold_equivalents(
    scenario: GoldScenario,
    governing: dict[str, tuple[_GoldRequirement, list[_GoldRequirement]]],
    schedule_labels: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """J8: searched only for LD_EXPOSURE vendors, within the vendor node's equipment category."""
    requirements = {
        req.catalog_key: req for req, _ in governing.values() if req.catalog_key is not None
    }
    category = scenario.schedule.vendor_equipment_category
    families = sorted(
        (f for f in scenario.oem_families if f["category"] == category),
        key=lambda f: f["oem_sku"],
    )
    labels: list[dict[str, Any]] = []
    for entry in schedule_labels:
        if entry["ld_class"] != LD_CLASS_EXPOSED:
            continue
        vendor_id = entry["vendor_id"]
        for family in families:
            match = _gold_family_match(family, requirements)
            if match is None:
                continue
            match_type, evaluated = match
            labels.append(
                {
                    "candidate_oem_sku": family["oem_sku"],
                    "citation_doc_id": OEM_CATALOG_DOC_ID,
                    "description_prefix": (
                        OEM_MANUAL_CHECK_DESCRIPTION_PREFIX
                        if match_type == MATCH_MANUAL_CHECK
                        else None
                    ),
                    "equipment_category": category,
                    "evaluated_criteria": evaluated,
                    "expected_match_type": match_type,
                    "match_confidence": OEM_MATCH_CONFIDENCE[match_type],
                    "original_requirement_id": forecast_node_key(
                        vendor_id, scenario.schedule.vendor_lead_time_node_id
                    ),
                    "vendor_id": vendor_id,
                }
            )
    return labels


# --- J9 prequalification -------------------------------------------------------------------


def _gold_prequal(scenario: GoldScenario, landed: dict[str, float]) -> list[dict[str, Any]]:
    """J9: documented score_vendor verdict / trigger rules on the registry record.

    bid_value_usd = the vendor's true landed cost (J5). Spec 1 triggers keep Spec 1 order;
    ``CONFLICTING_EVIDENCE:<field>`` triggers (sorted by field) follow.
    """
    records = sorted(
        (r for r in scenario.vendor_records if r["package_id"] == scenario.package_id),
        key=lambda r: r["vendor_id"],
    )
    missing = sorted(set(landed) - {r["vendor_id"] for r in records})
    if missing:
        raise DatasetValidationError(f"vendors without registry records: {missing}")
    labels: list[dict[str, Any]] = []
    for record in records:
        vendor_id = record["vendor_id"]
        license_valid = record["license"]["license_valid"]
        osha = record["osha_evidence_present"]
        emr = record["emr"]
        bonding = record["bonding_limit_usd"]
        variance = record["historical_schedule_variance_days"]
        bid_value = landed[vendor_id]
        triggers: list[str] = []
        if license_valid is None:
            triggers.append("MISSING:license_valid")
        elif not license_valid:
            triggers.append("LICENSE_INVALID")
        if osha is None:
            triggers.append("MISSING:osha_evidence_present")
        elif not osha:
            triggers.append("OSHA_EVIDENCE_ABSENT")
        if emr is None:
            emr_band = "MISSING"
            triggers.append("MISSING:emr")
        elif emr <= 1.0:
            emr_band = "PASS_BAND"
        elif emr <= 1.25:
            emr_band = "FLAG_BAND"
            triggers.append("EMR_FLAG_BAND")
        else:
            emr_band = "FAIL_BAND"
            triggers.append("EMR_FAIL_BAND")
        if bonding is None:
            triggers.append("MISSING:bonding_capacity_usd")
        elif bid_value > 0 and bonding < bid_value:
            triggers.append("INSUFFICIENT_BONDING")
        if variance is None:
            triggers.append("MISSING:historical_schedule_variance_days")
        elif variance > 0:
            triggers.append("SCHEDULE_VARIANCE_RISK")
        if any(t.startswith("MISSING:") for t in triggers):
            verdict = VERDICT_ALERT
        elif emr_band == "FAIL_BAND" or license_valid is False or osha is False:
            verdict = VERDICT_FAIL
        elif emr_band == "FLAG_BAND":
            verdict = VERDICT_MANUAL_CHECK
        else:
            verdict = VERDICT_PASS
        conflict_fields = sorted({c["field"] for c in record["conflict_detail"] or []})
        triggers += [f"{CONFLICT_TRIGGER_PREFIX}{f}" for f in conflict_fields]
        labels.append(
            {
                "bid_value_usd": bid_value,
                "citation_doc_id": VENDOR_REGISTRY_DOC_ID,
                "conflict_fields": conflict_fields,
                "conflicting_evidence": bool(record["conflicting_evidence"]),
                "expected_risk_triggers": triggers,
                "expected_verdict": verdict,
                "vendor_id": vendor_id,
            }
        )
    return labels


# --- J10 H-CAIL ------------------------------------------------------------------------------


def _gold_hcail(
    compliance: Sequence[dict[str, Any]],
    landed_cost: Sequence[dict[str, Any]],
    schedule: Sequence[dict[str, Any]],
    prequal: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """J10 per-vendor (first match) and package decisions; human approval always required."""
    landed = {e["vendor_id"]: e for e in landed_cost}
    ld_class = {e["vendor_id"]: e["ld_class"] for e in schedule}
    prequal_verdict = {e["vendor_id"]: e["expected_verdict"] for e in prequal}
    per_vendor: dict[str, str] = {}
    reasons: dict[str, list[str]] = {}
    for vendor_id in sorted(landed):
        clause_verdicts = [
            (e["clause_id"], e["expected_verdict"])
            for e in compliance
            if e["subject_type"] == SUBJECT_VENDOR and e["subject_id"] == vendor_id
        ]
        verdicts = [v for _, v in clause_verdicts] + [prequal_verdict[vendor_id]]
        unresolved = landed[vendor_id]["unresolved_line_ids"]
        vendor_reasons = [f"COMPLIANCE_{v}:{c}" for c, v in clause_verdicts if v != VERDICT_PASS]
        if prequal_verdict[vendor_id] != VERDICT_PASS:
            vendor_reasons.append(f"PREQUAL_{prequal_verdict[vendor_id]}")
        vendor_reasons += [f"UNRESOLVED_BID_LINE:{line_id}" for line_id in unresolved]
        if ld_class[vendor_id] == LD_CLASS_EXPOSED:
            vendor_reasons.append(LD_CLASS_EXPOSED)
        if any(v in _ESCALATING_VERDICTS for v in verdicts) or unresolved:
            decision = HCAIL_ESCALATE
        elif VERDICT_FAIL in verdicts or ld_class[vendor_id] == LD_CLASS_EXPOSED:
            decision = HCAIL_HOLD
        else:
            decision = HCAIL_RECOMMEND_AWARD
        per_vendor[vendor_id] = decision
        reasons[vendor_id] = vendor_reasons
    bim_findings = sorted(
        e["requirement_id"]
        for e in compliance
        if e["subject_type"] == SUBJECT_IFC_ELEMENT
        and e["expected_verdict"] in _ESCALATING_VERDICTS
    )
    eligible = [v for v, d in per_vendor.items() if d == HCAIL_RECOMMEND_AWARD]
    recommended: str | None = None
    if bim_findings:
        package_decision = HCAIL_ESCALATE
    elif eligible:
        package_decision = HCAIL_RECOMMEND_AWARD
        recommended = min(eligible, key=lambda v: (landed[v]["true_landed_cost_usd"], v))
    elif HCAIL_HOLD in per_vendor.values():
        package_decision = HCAIL_HOLD
    else:
        package_decision = HCAIL_ESCALATE
    return {
        "escalating_bim_findings": bim_findings,
        "expected_validation_is_valid": True,
        "package_decision": package_decision,
        "per_vendor": per_vendor,
        "per_vendor_reasons": reasons,
        "recommendation_is_not_award": True,
        "recommended_vendor_id": recommended,
        "requires_human_approval": True,
    }


# --- assembly ------------------------------------------------------------------------------


def build_y_gold(scenario: GoldScenario) -> dict[str, Any]:
    """Benchmark labels for one package, from scenario constants only (contract section J)."""
    governing = _gold_governing(_gold_requirements(scenario))
    compliance = _gold_compliance(scenario, governing)
    bim_diffs = _gold_bim_diffs(scenario)
    bids = _gold_bids(scenario)
    schedule = _gold_schedule(scenario)
    equivalents = _gold_equivalents(scenario, governing, schedule)
    landed = {e["vendor_id"]: e["true_landed_cost_usd"] for e in bids["landed_cost"]}
    prequal = _gold_prequal(scenario, landed)
    hcail = _gold_hcail(compliance, bids["landed_cost"], schedule, prequal)

    latest, first = scenario.revisions[-1], scenario.revisions[0]
    doc_ids = {d.doc_id for d in scenario.documents} | {q.doc_id for q in scenario.quotes}
    doc_ids.add(latest.doc_id)
    if bim_diffs:
        doc_ids.add(first.doc_id)
    if bids["cwicr_adjustments"]:
        doc_ids.add(CWICR_DOC_ID)
    if equivalents:
        doc_ids.add(OEM_CATALOG_DOC_ID)
    if prequal:
        doc_ids.add(VENDOR_REGISTRY_DOC_ID)
    ifc_guids = {e["subject_id"] for e in compliance if e["subject_type"] == SUBJECT_IFC_ELEMENT}
    ifc_guids |= {e["ifc_guid"] for e in bim_diffs}
    return {
        "bid_lines": bids["bid_lines"],
        "bim_diffs": bim_diffs,
        "cnp_clarifications": bids["cnp_clarifications"],
        "compliance": compliance,
        "cwicr_adjustments": bids["cwicr_adjustments"],
        "equivalents": equivalents,
        "generation_method": Y_GOLD_GENERATION_METHOD,
        "hcail": hcail,
        "key_conventions": dict(Y_GOLD_KEY_CONVENTIONS),
        "landed_cost": bids["landed_cost"],
        "oracle_notice": Y_GOLD_ORACLE_NOTICE,
        "package_id": scenario.package_id,
        "precedence": _gold_precedence(governing),
        "prequal": prequal,
        "quantity_reconciliation": bids["quantity_reconciliation"],
        "required_provenance": {
            "cwicr_ids": sorted({e["cwicr_id"] for e in bids["cwicr_adjustments"]}),
            "doc_ids": sorted(doc_ids),
            "ifc_guids": sorted(ifc_guids),
            "oem_skus": sorted({e["candidate_oem_sku"] for e in equivalents}),
        },
        "rules_reference": Y_GOLD_RULES_REFERENCE,
        "schedule": schedule,
        "schema_version": Y_GOLD_SCHEMA_VERSION,
    }


def _y_gold_json_text(gold: dict[str, Any]) -> str:
    return json.dumps(gold, sort_keys=True, indent=2) + "\n"


def generate_y_gold(path: Path, scenario: GoldScenario) -> Path:
    """Write ``y_gold.json`` (sorted keys, 2-space indent, trailing newline)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_y_gold_json_text(build_y_gold(scenario)), encoding="utf-8")
    logger.info("wrote %s", path)
    return path


# --- validation: independent cross-checks against Spec 1 solvers and the artifacts on disk ---


def _xcheck_precedence(gold: dict[str, Any], scenario: GoldScenario) -> list[str]:
    by_parameter: dict[str, list[SpecRequirement]] = {}
    for req in _gold_requirements(scenario):
        by_parameter.setdefault(req.row.parameter, []).append(
            _spec_requirement(req, req.row.clause_id)
        )
    expected = {e["parameter"]: e for e in gold["precedence"]}
    problems: list[str] = []
    if set(expected) != set(by_parameter):
        return [f"precedence parameters {sorted(expected)} != {sorted(by_parameter)}"]
    for parameter, candidates in sorted(by_parameter.items()):
        resolution = resolve_precedence(candidates)
        label = expected[parameter]
        superseded = [r.requirement_id for r in resolution.superseded_requirements]
        if resolution.winning_requirement.requirement_id != label["governing_clause_id"]:
            problems.append(
                f"precedence {parameter}: resolve_precedence -> "
                f"{resolution.winning_requirement.requirement_id}, "
                f"label {label['governing_clause_id']}"
            )
        if superseded != label["superseded_clause_ids"]:
            problems.append(f"precedence {parameter}: superseded {superseded} != label")
    return problems


def _spec_requirement(req: _GoldRequirement, requirement_id: str) -> SpecRequirement:
    return SpecRequirement(
        requirement_id=requirement_id,
        authority=req.authority,  # type: ignore[arg-type]
        parameter=req.row.parameter,
        operator=req.row.operator,  # type: ignore[arg-type]
        required_value=req.required_value,
        unit=req.unit,
        timestamp=_parse_issued(req.issued),
        citation=ProvenanceCitation(
            source_type="pdf_table",
            doc_id=req.doc_id,
            page_no=req.page_no,
            section=req.row.section,
            quote=req.row.clause_id,
        ),
    )


def _ifc_claims_on_disk(path: Path) -> dict[str, dict[str, tuple[Any, Any]]]:
    """``{guid: {parameter: (value, unit)}}`` read back through Spec 1 IFC ingestion."""
    out: dict[str, dict[str, tuple[Any, Any]]] = {}
    for snap in extract_all_snapshots(load_ifc(path), path.stem):
        props = {p.name: p.value for ps in snap.property_sets.values() for p in ps}
        out[snap.ifc_guid] = {
            name: (value, props.get(unit_property_name(name)))
            for name, value in props.items()
            if not name.endswith(UNIT_PROPERTY_SUFFIX)
        }
    return out


def _xcheck_compliance(gold: dict[str, Any], scenario: GoldScenario, pkg_dir: Path) -> list[str]:
    reqs = {r.row.clause_id: r for r in _gold_requirements(scenario)}
    latest = scenario.revisions[-1]
    on_disk = _ifc_claims_on_disk(pkg_dir / latest.filename)
    problems: list[str] = []
    for e in gold["compliance"]:
        rid = e["requirement_id"]
        req = reqs[e["clause_id"]]
        original = e["original_claim"]
        claimed_value, claimed_unit = e["claimed_value"], e["claimed_unit"]
        if original is not None and original["unit"] == UNIT_KW_TH and req.unit == UNIT_TONS:
            converted = convert_quantity(original["value"], UNIT_KW_TH, UNIT_TONS)
            if converted != claimed_value or claimed_unit != UNIT_TONS:
                problems.append(f"{rid}: convert_quantity -> {converted}, label {claimed_value}")
        if e["subject_type"] == SUBJECT_IFC_ELEMENT:
            disk = on_disk.get(e["subject_id"], {}).get(e["parameter"])
            label = None if original is None else (original["value"], original["unit"])
            if disk != label:
                problems.append(f"{rid}: IFC on disk claim {disk} != label {label}")
            citation = ProvenanceCitation(
                source_type=IFC_SOURCE_TYPE,
                doc_id=latest.doc_id,
                ifc_guid=e["subject_id"],
                quote=e["parameter"],
            )
        else:
            citation = ProvenanceCitation(
                source_type="pdf_table",
                doc_id=next(d for d in e["citation_doc_ids"] if d != req.doc_id),
                page_no=QUOTE_DECLARATION_PAGE,
                quote=e["parameter"],
            )
        result = evaluate_clause(
            _spec_requirement(req, rid),
            SubmittalClaim(
                requirement_id=rid,
                claimed_value=claimed_value,
                unit=claimed_unit,
                citation=citation,
            ),
        )
        if result.verdict.value != e["expected_verdict"]:
            problems.append(
                f"{rid}: evaluate_clause -> {result.verdict.value}, label {e['expected_verdict']}"
            )
        if result.unit_normalized != e["unit_normalized"]:
            problems.append(f"{rid}: unit_normalized {result.unit_normalized} != label")
    return problems


def _xcheck_bim_diffs(gold: dict[str, Any], scenario: GoldScenario, pkg_dir: Path) -> list[str]:
    first, latest = scenario.revisions[0], scenario.revisions[-1]
    deltas = diff_revisions(
        pkg_dir / first.filename, pkg_dir / latest.filename, first.doc_id, latest.doc_id
    )
    actual = {
        d.ifc_guid: (
            [c.value for c in d.change_types],
            {k: list(v) for k, v in d.property_changes.items()},
        )
        for d in deltas
    }
    expected = {
        e["ifc_guid"]: (e["change_types"], e["property_changes"]) for e in gold["bim_diffs"]
    }
    if actual != expected:
        return [f"bim_diffs: diff_revisions {actual} != label {expected}"]
    return []


def _xcheck_bids(gold: dict[str, Any], scenario: GoldScenario, data_dir: Path) -> list[str]:
    problems: list[str] = []
    quotes = {q.vendor_id: q for q in scenario.quotes}
    statuses = {(e["vendor_id"], e["line_id"]): e for e in gold["bid_lines"]}
    for vendor_id, quote in sorted(quotes.items()):
        footnotes = {f.number: f.text for f in quote.footnotes}
        for line in quote.lines:
            key = (vendor_id, line.item_code)
            unit_price = dict(zip(QUOTE_ITEM_HEADER, line.cells(), strict=True))[_UNIT_PRICE_COLUMN]
            spec1 = classify_price_status(
                quote_cell_to_raw_vendor_cell(unit_price or None, footnotes)
            )
            label = statuses[key]["expected_price_status"] if key in statuses else None
            design = scenario.expected_price_status[vendor_id][line.item_code]
            if not spec1 == label == design:
                problems.append(
                    f"{key}: classify_price_status {spec1}, label {label}, design {design}"
                )

    repo = SqliteCwicrRepository(data_dir / CWICR_DB_FILENAME)
    plugs_by_vendor: dict[str, list[PlugCostAdjustment]] = {}
    for e in gold["cwicr_adjustments"]:
        rate = repo.lookup(e["cwicr_id"])
        if rate is None:
            problems.append(f"{e['cwicr_id']}: not found by SqliteCwicrRepository.lookup")
            continue
        quantity = statuses[(e["vendor_id"], e["line_id"])]["required_quantity"]
        amount = (
            rate.unit_cost_usd
            if rate.unit == CWICR_LUMP_SUM_UNIT
            else reconcile_revision_quantity(
                e["line_id"], 0.0, quantity, rate.unit_cost_usd
            ).additional_cost_usd
        )
        if not math.isclose(amount, e["plug_amount_usd"], abs_tol=1e-6):
            problems.append(f"{e['vendor_id']} {e['line_id']}: plug {amount} != label")
        plugs_by_vendor.setdefault(e["vendor_id"], []).append(
            PlugCostAdjustment(
                line_id=e["line_id"],
                reason=e["reason"],
                plug_amount_usd=amount,
                cwicr_id=rate.cwicr_id,
                citation=ProvenanceCitation(
                    source_type="cwicr_db",
                    doc_id=CWICR_DOC_ID,
                    cwicr_id=rate.cwicr_id,
                    quote=rate.description,
                ),
            )
        )
    revisions_by_vendor: dict[str, list[Any]] = {}
    for e in gold["quantity_reconciliation"]:
        adj = reconcile_revision_quantity(
            e["line_id"], e["quoted_quantity"], e["revised_quantity"], e["unit_price"]
        )
        if not math.isclose(adj.additional_cost_usd, e["additional_cost_usd"], abs_tol=1e-6):
            problems.append(f"{e['vendor_id']} {e['line_id']}: revision cost != label")
        revisions_by_vendor.setdefault(e["vendor_id"], []).append(adj)
    for e in gold["landed_cost"]:
        vendor_id = e["vendor_id"]
        if not math.isclose(
            e["base_quoted_total_usd"], quotes[vendor_id].required_total_usd, abs_tol=0.005
        ):
            problems.append(f"{vendor_id}: base total != scenario quote total")
        breakdown = compute_true_landed_cost(
            e["base_quoted_total_usd"],
            plugs_by_vendor.get(vendor_id, []),
            revisions_by_vendor.get(vendor_id, []),
        )
        if not math.isclose(
            breakdown.true_landed_cost_usd, e["true_landed_cost_usd"], abs_tol=1e-6
        ):
            problems.append(
                f"{vendor_id}: compute_true_landed_cost {breakdown.true_landed_cost_usd} != "
                f"label {e['true_landed_cost_usd']}"
            )
    return problems


def _xcheck_schedule(gold: dict[str, Any], scenario: GoldScenario, pkg_dir: Path) -> list[str]:
    schedule = json.loads((pkg_dir / scenario.schedule_filename).read_text(encoding="utf-8"))
    problems: list[str] = []
    for e in gold["schedule"]:
        vendor_id = e["vendor_id"]
        forecast = run_schedule(schedule, scenario.schedule.vendor_lead_times, vendor_id)[
            e["cpm_node_id"]
        ]
        sim_class = LD_CLASS_EXPOSED if forecast.ld_exposure_usd > 0 else LD_CLASS_NONE
        sim_exceeds = forecast.ld_exposure_usd > LD_HIGH_EXPOSURE_THRESHOLD_USD
        where = e["forecast_node_id"]
        if sim_class != e["ld_class"]:
            problems.append(f"{where}: simulate class {sim_class} != analytic {e['ld_class']}")
        if sim_exceeds != e["exceeds_2m"]:
            problems.append(f"{where}: simulate exceeds_2m {sim_exceeds} != analytic")
        if forecast.ld_exposure_usd + 1e-6 < e["ld_exposure_lower_bound_usd"]:
            problems.append(
                f"{where}: simulate LD {forecast.ld_exposure_usd} below analytic lower bound "
                f"{e['ld_exposure_lower_bound_usd']}"
            )
        if abs(forecast.p80_weeks - e["p80_weeks_analytic"]) > SCHEDULE_P80_CROSS_CHECK_TOL_WEEKS:
            problems.append(
                f"{where}: simulate P80 {forecast.p80_weeks} vs analytic {e['p80_weeks_analytic']}"
            )
    return problems


def _xcheck_prequal(gold: dict[str, Any], scenario: GoldScenario, data_dir: Path) -> list[str]:
    registry = json.loads((data_dir / VENDOR_REGISTRY_FILENAME).read_text(encoding="utf-8"))
    records = {r["vendor_id"]: r for r in registry["vendors"]}
    problems: list[str] = []
    for e in gold["prequal"]:
        vendor_id = e["vendor_id"]
        record = records.get(vendor_id)
        if record is None:
            problems.append(f"{vendor_id}: not in {VENDOR_REGISTRY_FILENAME}")
            continue
        card = score_vendor(
            VendorEvidenceInput(
                vendor_id=vendor_id,
                license_valid=record["license"]["license_valid"],
                osha_evidence_present=record["osha_evidence_present"],
                emr=record["emr"],
                bonding_capacity_usd=record["bonding_limit_usd"],
                bid_value_usd=e["bid_value_usd"],
                historical_schedule_variance_days=record["historical_schedule_variance_days"],
            )
        )
        spec1_part = [
            t for t in e["expected_risk_triggers"] if not t.startswith(CONFLICT_TRIGGER_PREFIX)
        ]
        design = scenario.expected_prequal_verdicts.get(vendor_id)
        if not card.verdict.value == e["expected_verdict"] == design:
            problems.append(
                f"{vendor_id}: score_vendor {card.verdict.value}, label {e['expected_verdict']}, "
                f"design {design}"
            )
        if card.risk_triggers != spec1_part:
            problems.append(f"{vendor_id}: score_vendor triggers {card.risk_triggers} != label")
        if bool(record["conflicting_evidence"]) != e["conflicting_evidence"]:
            problems.append(f"{vendor_id}: conflicting_evidence differs from the registry file")
    return problems


def _xcheck_equivalents(gold: dict[str, Any], scenario: GoldScenario, data_dir: Path) -> list[str]:
    catalog = json.loads((data_dir / OEM_CATALOG_FILENAME).read_text(encoding="utf-8"))
    families = {f["oem_sku"]: f for f in catalog["families"]}
    problems = _check_oem_parameter_bridge(catalog["families"])
    for e in gold["equivalents"]:
        family = families.get(e["candidate_oem_sku"])
        where = f"{e['original_requirement_id']} {e['candidate_oem_sku']}"
        if family is None:
            problems.append(f"{where}: not in {OEM_CATALOG_FILENAME}")
            continue
        if family["category"] != scenario.schedule.vendor_equipment_category:
            problems.append(f"{where}: category {family['category']} != vendor node category")
        verified = set(family["verified_attributes"])
        unverified_hits = [
            c for c in e["evaluated_criteria"] if c["outcome"] == CRITERION_UNVERIFIED
        ]
        if any(c["attribute"] in verified for c in unverified_hits):
            problems.append(f"{where}: UNVERIFIED outcome on a verified attribute")
        if any(
            c["outcome"] != CRITERION_UNVERIFIED and c["attribute"] not in verified
            for c in e["evaluated_criteria"]
        ):
            problems.append(f"{where}: evaluated outcome on an unverified attribute")
        expect_manual = bool(unverified_hits) or not e["evaluated_criteria"]
        if (e["expected_match_type"] == MATCH_MANUAL_CHECK) != expect_manual:
            problems.append(f"{where}: match type inconsistent with evaluated criteria")
    return problems


def _xcheck_provenance(
    gold: dict[str, Any], scenario: GoldScenario, pkg_dir: Path, data_dir: Path
) -> list[str]:
    artifacts = {p.stem for p in pkg_dir.glob("*.pdf")} | {p.stem for p in pkg_dir.glob("*.ifc")}
    artifacts |= {p.stem for p in (pkg_dir / QUOTES_DIRNAME).glob("*.pdf")}
    artifacts |= {
        Path(name).stem
        for name in (CWICR_DB_FILENAME, OEM_CATALOG_FILENAME, VENDOR_REGISTRY_FILENAME)
        if (data_dir / name).is_file()
    }
    provenance = gold["required_provenance"]
    problems = [
        f"required doc_id {d!r} has no artifact"
        for d in provenance["doc_ids"]
        if d not in artifacts
    ]
    cited = {d for e in gold["compliance"] for d in e["citation_doc_ids"]}
    problems += [
        f"cited doc_id {d!r} missing from required_provenance"
        for d in sorted(cited - set(provenance["doc_ids"]))
    ]
    guids: set[str] = set()
    for revision in scenario.revisions:
        path = pkg_dir / revision.filename
        guids |= {s.ifc_guid for s in extract_all_snapshots(load_ifc(path), path.stem)}
    problems += [
        f"ifc_guid {g!r} not in any revision" for g in provenance["ifc_guids"] if g not in guids
    ]
    repo = SqliteCwicrRepository(data_dir / CWICR_DB_FILENAME)
    problems += [
        f"cwicr_id {c!r} not found" for c in provenance["cwicr_ids"] if repo.lookup(c) is None
    ]
    catalog = json.loads((data_dir / OEM_CATALOG_FILENAME).read_text(encoding="utf-8"))
    skus = {f["oem_sku"] for f in catalog["families"]}
    problems += [f"oem_sku {s!r} not in catalog" for s in provenance["oem_skus"] if s not in skus]
    return problems


def _xcheck_hcail(gold: dict[str, Any]) -> list[str]:
    hcail = gold["hcail"]
    problems: list[str] = []
    allowed = {HCAIL_RECOMMEND_AWARD, HCAIL_HOLD, HCAIL_ESCALATE}
    if hcail["requires_human_approval"] is not True:
        problems.append("hcail.requires_human_approval must be true")
    if hcail["package_decision"] not in allowed or not set(hcail["per_vendor"].values()) <= allowed:
        problems.append("hcail decision outside the three allowed values")
    recommended = hcail["recommended_vendor_id"]
    if (recommended is not None) != (hcail["package_decision"] == HCAIL_RECOMMEND_AWARD):
        problems.append("recommended_vendor_id must be set exactly for RECOMMEND_AWARD")
    if recommended is not None and hcail["per_vendor"].get(recommended) != HCAIL_RECOMMEND_AWARD:
        problems.append(f"recommended vendor {recommended} is not individually eligible")
    return problems


def validate_y_gold(path: Path, scenario: GoldScenario, *, data_dir: Path) -> list[str]:
    """Re-read ``y_gold.json`` and cross-check every label section independently.

    The file must equal a fresh ``build_y_gold`` (scenario-only labels). Labels are then
    checked against Spec 1 ``resolve_precedence`` / ``evaluate_clause`` (claims re-read from the
    IFC file on disk), ``diff_revisions``, ``classify_price_status``, the CWICR database via
    ``SqliteCwicrRepository`` with ``reconcile_revision_quantity`` / ``compute_true_landed_cost``,
    ``simulate`` (LD class, >$2M flag, lower bound), ``score_vendor`` on the registry file, the
    OEM catalog file, and provenance ids resolving into the package's artifacts.
    """
    try:
        text = path.read_text(encoding="utf-8")
        gold = json.loads(text)
    except (OSError, json.JSONDecodeError) as exc:
        return [f"{path.name}: unreadable ({exc})"]
    problems: list[str] = []
    if text != _y_gold_json_text(build_y_gold(scenario)):
        problems.append(f"{path.name}: content differs from the {scenario.package_id} scenario")
    if set(gold) != Y_GOLD_TOP_LEVEL_FIELDS:
        return [*problems, f"{path.name}: top-level keys {sorted(gold)} != expected"]
    if gold["package_id"] != scenario.package_id or gold["oracle_notice"] != Y_GOLD_ORACLE_NOTICE:
        problems.append(f"{path.name}: package_id / oracle_notice mismatch")
    pkg_dir = path.parent
    problems += _xcheck_precedence(gold, scenario)
    problems += _xcheck_compliance(gold, scenario, pkg_dir)
    problems += _xcheck_bim_diffs(gold, scenario, pkg_dir)
    problems += _xcheck_bids(gold, scenario, data_dir)
    problems += _xcheck_schedule(gold, scenario, pkg_dir)
    problems += _xcheck_prequal(gold, scenario, data_dir)
    problems += _xcheck_equivalents(gold, scenario, data_dir)
    problems += _xcheck_provenance(gold, scenario, pkg_dir, data_dir)
    problems += _xcheck_hcail(gold)
    return problems


# =============================================================================
# Package A: Project Hyperion y_gold.json (task 5.5)
# =============================================================================


def _board_element(board: IfcBoardSpec) -> BimElementSpec:
    return BimElementSpec(
        ifc_guid=PKG_A_EXPECTED_GUIDS[board.name],
        ifc_class=PKG_A_BOARD_CLASS,
        name=board.name,
        container=board.room,
        property_sets={PSET_ELECTRICAL_RATINGS: _board_properties(board)},
        quantities={QTO_SECTION_COUNT: float(PKG_A_SECTIONS_PER_BOARD)},
    )


PKG_A_GOLD = GoldScenario(
    package_id=PACKAGE_A_ID,
    documents=PKG_A_DOCUMENTS,
    revisions=(
        BimRevisionSpec(
            PKG_A_IFC_REV_A_DOC_ID,
            PKG_A_IFC_REV_A_FILENAME,
            tuple(_board_element(b) for b in PKG_A_REV_A_BOARDS),
        ),
        BimRevisionSpec(
            PKG_A_IFC_REV_B_DOC_ID,
            PKG_A_IFC_REV_B_FILENAME,
            tuple(_board_element(b) for b in PKG_A_REV_B_BOARDS),
        ),
    ),
    quotes=PKG_A_QUOTES,
    schedule=PKG_A_SCHEDULE,
    schedule_filename=PKG_A_SCHEDULE_FILENAME,
    expected_price_status=PKG_A_EXPECTED_PRICE_STATUS,
    expected_prequal_verdicts={v: EXPECTED_PREQUAL_VERDICTS[v] for v in PKG_A_VENDOR_LEAD_TIMES},
)

# Planted Package A outcomes stated by the scenario (Req 5.10-5.13); the rule-derived labels
# must reproduce them, so a scenario edit that silently changes an outcome fails generation.
PKG_A_GOLD_EXPECTATIONS: dict[str, Any] = {
    "failing_clauses": {
        clause_result_key(VENDOR_VOLTCORE, PKG_A_CLAUSE_SCCR_RFI),
        clause_result_key(VENDOR_VOLTCORE, PKG_A_CLAUSE_BUSBAR_MATERIAL),
    },
    "bim_check_count": 9,  # 3 boards x {system_voltage, sccr, busbar_material} on rev B
    "plugs": {
        (VENDOR_VOLTCORE, PKG_A_ITEM_SEISMIC_ANCHORING): 9_600.0,
        (VENDOR_VOLTCORE, PKG_A_ITEM_FREIGHT): 18_500.0,
        (VENDOR_VOLTCORE, PKG_A_ITEM_CRANE_RIGGING): 24_000.0,
        (VENDOR_VOLTCORE, PKG_A_ITEM_FWT): 15_000.0,
    },
    "revision_costs": {(VENDOR_VOLTCORE, PKG_A_ITEM_SWGR_SECTION): 455_000.0},
    "true_landed": {VENDOR_VOLTCORE: 1_662_100.0},
    "unresolved": {VENDOR_NEXUS: [PKG_A_ITEM_BUSWAY_TAP_BOX]},
    "ld_exposed_over_2m": {VENDOR_MERIDIAN},
    "equivalents": {
        (OEM_EATON_MAGNUM_PXR, MATCH_ACCEPTABLE_EQUIVALENT),
        (OEM_ABB_RELIAGEAR_SG, MATCH_MANUAL_CHECK),
    },
    "conflicting_prequal": {VENDOR_NEXUS},
    "hcail": {
        VENDOR_APEX: HCAIL_RECOMMEND_AWARD,
        VENDOR_VOLTCORE: HCAIL_HOLD,
        VENDOR_MERIDIAN: HCAIL_HOLD,
        VENDOR_NEXUS: HCAIL_ESCALATE,
    },
    "package_decision": (HCAIL_RECOMMEND_AWARD, VENDOR_APEX),
    "bim_diffs": {
        PKG_A_GUID_SWGR_3: ["ADDED"],
        PKG_A_GUID_SWGR_1: ["PROPERTY_MODIFIED"],
        PKG_A_GUID_SWGR_2: ["PROPERTY_MODIFIED"],
    },
}


def _check_gold_expectations(gold: dict[str, Any], exp: dict[str, Any], label: str) -> list[str]:
    """Rule-derived labels must reproduce a package's planted scenario outcomes.

    A scenario edit that silently changes a planted outcome fails generation here, before the
    file is written, so the committed ``y_gold.json`` always matches the documented story.
    Only the keys present in ``exp`` are compared.
    """
    hcail = gold["hcail"]
    actual: dict[str, Any] = {
        "failing_clauses": {
            e["requirement_id"] for e in gold["compliance"] if e["expected_verdict"] != VERDICT_PASS
        },
        "bim_check_count": sum(
            1 for e in gold["compliance"] if e["subject_type"] == SUBJECT_IFC_ELEMENT
        ),
        "plugs": {
            (e["vendor_id"], e["line_id"]): e["plug_amount_usd"] for e in gold["cwicr_adjustments"]
        },
        "revision_costs": {
            (e["vendor_id"], e["line_id"]): e["additional_cost_usd"]
            for e in gold["quantity_reconciliation"]
            if e["additional_cost_usd"] > 0
        },
        "true_landed": {
            e["vendor_id"]: e["true_landed_cost_usd"]
            for e in gold["landed_cost"]
            if e["vendor_id"] in exp.get("true_landed", {})
        },
        "unresolved": {
            e["vendor_id"]: e["unresolved_line_ids"]
            for e in gold["landed_cost"]
            if e["unresolved_line_ids"]
        },
        "ld_exposed_over_2m": {
            e["vendor_id"]
            for e in gold["schedule"]
            if e["ld_class"] == LD_CLASS_EXPOSED and e["exceeds_2m"]
        },
        "equivalents": {
            (e["candidate_oem_sku"], e["expected_match_type"]) for e in gold["equivalents"]
        },
        "conflicting_prequal": {
            e["vendor_id"] for e in gold["prequal"] if e["conflicting_evidence"]
        },
        "hcail": hcail["per_vendor"],
        "package_decision": (hcail["package_decision"], hcail["recommended_vendor_id"]),
        "bim_diffs": {e["ifc_guid"]: e["change_types"] for e in gold["bim_diffs"]},
        "governing": {e["parameter"]: e["governing_clause_id"] for e in gold["precedence"]},
        "converted_claims": {
            e["requirement_id"]
            for e in gold["compliance"]
            if e["original_claim"] is not None and e["original_claim"]["unit"] != e["claimed_unit"]
        },
        "ld_classes": {e["vendor_id"]: e["ld_class"] for e in gold["schedule"]},
        "prequal_verdicts": {e["vendor_id"]: e["expected_verdict"] for e in gold["prequal"]},
    }
    return [
        f"{label} y_gold {key}: {actual[key]!r} != expected {value!r}"
        for key, value in exp.items()
        if actual[key] != value
    ]


def _check_package_a_gold_expectations(gold: dict[str, Any]) -> list[str]:
    """Rule-derived Package A labels must reproduce the planted outcomes (Req 5.10-5.13)."""
    return _check_gold_expectations(gold, PKG_A_GOLD_EXPECTATIONS, "Package A")


def generate_package_a_y_gold(pkg_dir: Path) -> Path:
    """Write Package A ``y_gold.json`` after confirming it reproduces the planted outcomes."""
    problems = _check_package_a_gold_expectations(build_y_gold(PKG_A_GOLD))
    if problems:
        for problem in problems:
            logger.error("Package A y_gold expectation: %s", problem)
        raise DatasetValidationError(
            f"Package A y_gold does not match the scenario: {'; '.join(problems)}"
        )
    return generate_y_gold(pkg_dir / Y_GOLD_FILENAME, PKG_A_GOLD)


def validate_package_a_y_gold(pkg_dir: Path, data_dir: Path) -> list[str]:
    """Cross-check the written file against Spec 1 solvers and the planted outcomes."""
    path = pkg_dir / Y_GOLD_FILENAME
    problems = validate_y_gold(path, PKG_A_GOLD, data_dir=data_dir)
    problems += _check_package_a_gold_expectations(build_y_gold(PKG_A_GOLD))
    return problems


# =============================================================================
# Package B: Project Titan y_gold.json (task 6.4)
# -----------------------------------------------------------------------------
# Same generic layer as Package A (build_y_gold / generate_y_gold / validate_y_gold); only the
# scenario constants differ. The latest revision is titan_revB (CH-3 without capacity pset).
# =============================================================================


def _chiller_element(chiller: IfcChillerSpec) -> BimElementSpec:
    return BimElementSpec(
        ifc_guid=PKG_B_EXPECTED_GUIDS[chiller.name],
        ifc_class=PKG_B_CHILLER_CLASS,
        name=chiller.name,
        container=chiller.room,
        property_sets=_chiller_property_sets(chiller),
        quantities={QTO_UNIT_COUNT: float(PKG_B_UNITS_PER_CHILLER)},
    )


PKG_B_GOLD = GoldScenario(
    package_id=PACKAGE_B_ID,
    documents=PKG_B_DOCUMENTS,
    revisions=(
        BimRevisionSpec(
            PKG_B_IFC_REV_A_DOC_ID,
            PKG_B_IFC_REV_A_FILENAME,
            tuple(_chiller_element(c) for c in PKG_B_REV_A_CHILLERS),
        ),
        BimRevisionSpec(
            PKG_B_IFC_REV_B_DOC_ID,
            PKG_B_IFC_REV_B_FILENAME,
            tuple(_chiller_element(c) for c in PKG_B_REV_B_CHILLERS),
        ),
    ),
    quotes=PKG_B_QUOTES,
    schedule=PKG_B_SCHEDULE,
    schedule_filename=PKG_B_SCHEDULE_FILENAME,
    expected_price_status=PKG_B_EXPECTED_PRICE_STATUS,
    expected_prequal_verdicts={v: EXPECTED_PREQUAL_VERDICTS[v] for v in PKG_B_VENDOR_LEAD_TIMES},
)

# Planted Package B outcomes stated by the scenario (Req 6.1-6.10, contract sections C/D/F/H).
PKG_B_GOLD_EXPECTATIONS: dict[str, Any] = {
    "governing": {
        PARAM_CHILLED_WATER_FLOW: PKG_B_CLAUSE_FLOW_RFI,  # RFI 209 supersedes 2.2.B
        PARAM_COOLING_CAPACITY: PKG_B_CLAUSE_COOLING_CAPACITY,
        PARAM_FACTORY_PERFORMANCE_TEST: PKG_B_CLAUSE_FACTORY_PERF_TEST,
        PARAM_GLYCOL_FILL: PKG_B_CLAUSE_GLYCOL_FILL,
        PARAM_VIBRATION_ISOLATION: PKG_B_CLAUSE_VIBRATION_ISOLATION,
    },
    "failing_clauses": {
        clause_result_key(VENDOR_CASCADE, PKG_B_CLAUSE_FLOW_RFI),  # 2300 < 2400 GPM (FAIL)
        clause_result_key(PKG_B_GUID_CH_3, PKG_B_CLAUSE_COOLING_CAPACITY),  # pset missing (ALERT)
    },
    "bim_check_count": 6,  # 3 chillers x {cooling_capacity, chilled_water_flow} on rev B
    "converted_claims": {  # kW_th -> Tons via convert_quantity before evaluate_clause
        clause_result_key(VENDOR_BOREAL, PKG_B_CLAUSE_COOLING_CAPACITY),
        clause_result_key(PKG_B_GUID_CH_2, PKG_B_CLAUSE_COOLING_CAPACITY),
    },
    "plugs": {
        (VENDOR_GLACIER, PKG_B_ITEM_GLYCOL_FILL): 22_000.0,
        (VENDOR_BOREAL, PKG_B_ITEM_FACTORY_PERF_TEST): 35_000.0,
        (VENDOR_BOREAL, PKG_B_ITEM_VIBRATION_ISOLATORS): 28_500.0,  # 3 sets x 9,500
        (VENDOR_BOREAL, PKG_B_ITEM_RIGGING): 42_000.0,
    },
    "revision_costs": {(VENDOR_BOREAL, PKG_B_ITEM_CHILLER): 640_000.0},  # 2 -> 3 chillers
    "true_landed": {
        VENDOR_GLACIER: 2_004_000.0,
        VENDOR_BOREAL: 2_070_500.0,
        VENDOR_CASCADE: 1_908_000.0,
    },
    "unresolved": {},
    "ld_classes": {
        VENDOR_GLACIER: LD_CLASS_NONE,
        VENDOR_BOREAL: LD_CLASS_NONE,
        VENDOR_CASCADE: LD_CLASS_EXPOSED,
    },
    "ld_exposed_over_2m": {VENDOR_CASCADE},
    "equivalents": {
        (OEM_TRANE_CENTRAVAC, MATCH_ACCEPTABLE_EQUIVALENT),
        (OEM_YORK_YK, MATCH_ACCEPTABLE_EQUIVALENT),
    },
    "prequal_verdicts": {
        VENDOR_GLACIER: VERDICT_PASS,
        VENDOR_BOREAL: VERDICT_MANUAL_CHECK,
        VENDOR_CASCADE: VERDICT_FAIL,
    },
    "conflicting_prequal": set(),
    "hcail": {
        VENDOR_GLACIER: HCAIL_RECOMMEND_AWARD,
        VENDOR_BOREAL: HCAIL_ESCALATE,
        VENDOR_CASCADE: HCAIL_HOLD,
    },
    "package_decision": (HCAIL_ESCALATE, None),  # BIM-element ALERT on CH-3
    "bim_diffs": {PKG_B_GUID_CH_3: ["ADDED"]},
}


def _check_package_b_gold_expectations(gold: dict[str, Any]) -> list[str]:
    """Rule-derived Package B labels must reproduce the planted scenario outcomes."""
    return _check_gold_expectations(gold, PKG_B_GOLD_EXPECTATIONS, "Package B")


def generate_package_b_y_gold(pkg_dir: Path) -> Path:
    """Write Package B ``y_gold.json`` after confirming it reproduces the planted outcomes."""
    problems = _check_package_b_gold_expectations(build_y_gold(PKG_B_GOLD))
    if problems:
        for problem in problems:
            logger.error("Package B y_gold expectation: %s", problem)
        raise DatasetValidationError(
            f"Package B y_gold does not match the scenario: {'; '.join(problems)}"
        )
    return generate_y_gold(pkg_dir / Y_GOLD_FILENAME, PKG_B_GOLD)


def validate_package_b_y_gold(pkg_dir: Path, data_dir: Path) -> list[str]:
    """Cross-check the written file against Spec 1 solvers and the planted outcomes."""
    path = pkg_dir / Y_GOLD_FILENAME
    problems = validate_y_gold(path, PKG_B_GOLD, data_dir=data_dir)
    problems += _check_package_b_gold_expectations(build_y_gold(PKG_B_GOLD))
    return problems


# =============================================================================
# Consolidated output validation (task 7)
# -----------------------------------------------------------------------------
# ``validate_outputs`` runs (1) an existence check over the explicit artifact list,
# (2) a generic per-kind sweep (IFC reopen, PDF text/table extraction, SQLite integrity,
# JSON parse + schema_version + canonical serialization), and (3) every per-artifact
# semantic validator above. It never writes to the output directory and collects every
# problem instead of stopping at the first. Per-artifact validators stay callable alone.
# =============================================================================

ARTIFACT_KIND_BY_SUFFIX: dict[str, str] = {
    ".ifc": "IFC",
    ".pdf": "PDF",
    ".sqlite": "SQLite",
    ".json": "JSON",
    ".md": "MD",
}
ARTIFACT_ROLE_RAW = "raw"  # generated source record (what a real project would hand over)
ARTIFACT_ROLE_DERIVED = "derived"  # oracle / analytical output computed from the scenario
DERIVED_ARTIFACT_FILENAMES: frozenset[str] = frozenset({Y_GOLD_FILENAME})
TOP_LEVEL_ARTIFACTS: tuple[str, ...] = (
    CWICR_DB_FILENAME,
    CWICR_PROVENANCE_FILENAME,
    OEM_CATALOG_FILENAME,
    VENDOR_REGISTRY_FILENAME,
)


def _package_artifacts(
    dirname: str,
    ifc_filenames: tuple[str, str],
    documents: Sequence[SpecDocument],
    schedule_filename: str,
    quotes: Sequence[VendorQuote],
) -> tuple[str, ...]:
    return (
        *(f"{dirname}/{name}" for name in ifc_filenames),
        *(f"{dirname}/{doc.filename}" for doc in documents),
        f"{dirname}/{schedule_filename}",
        *(f"{dirname}/{QUOTES_DIRNAME}/{q.filename}" for q in quotes),
        f"{dirname}/{Y_GOLD_FILENAME}",
    )


PKG_A_ARTIFACTS = _package_artifacts(
    PACKAGE_A_DIRNAME,
    (PKG_A_IFC_REV_A_FILENAME, PKG_A_IFC_REV_B_FILENAME),
    PKG_A_DOCUMENTS,
    PKG_A_SCHEDULE_FILENAME,
    PKG_A_QUOTES,
)
PKG_B_ARTIFACTS = _package_artifacts(
    PACKAGE_B_DIRNAME,
    (PKG_B_IFC_REV_A_FILENAME, PKG_B_IFC_REV_B_FILENAME),
    PKG_B_DOCUMENTS,
    PKG_B_SCHEDULE_FILENAME,
    PKG_B_QUOTES,
)


def expected_artifacts() -> tuple[str, ...]:
    """POSIX paths (relative to the output dir) of every artifact the generator writes."""
    return TOP_LEVEL_ARTIFACTS + PKG_A_ARTIFACTS + PKG_B_ARTIFACTS


def artifact_kind(rel_path: str) -> str:
    """``IFC`` / ``PDF`` / ``SQLite`` / ``JSON`` / ``MD`` from the file suffix."""
    suffix = Path(rel_path).suffix.lower()
    if suffix not in ARTIFACT_KIND_BY_SUFFIX:
        raise DatasetValidationError(f"{rel_path}: unknown artifact kind {suffix!r}")
    return ARTIFACT_KIND_BY_SUFFIX[suffix]


def artifact_role(rel_path: str) -> str:
    """``raw`` for generated source records, ``derived`` for oracle outputs (Req 1.12)."""
    if Path(rel_path).name in DERIVED_ARTIFACT_FILENAMES:
        return ARTIFACT_ROLE_DERIVED
    return ARTIFACT_ROLE_RAW


def sha1_file(path: Path) -> str:
    """SHA-1 of the file bytes (reproducibility fingerprint, not a security control)."""
    return hashlib.sha1(path.read_bytes(), usedforsecurity=False).hexdigest()


def _sweep_ifc(path: Path) -> list[str]:
    """The file reopens with ifcopenshell as IFC4 with exactly one ``IfcProject``."""
    try:
        model = ifcopenshell.open(str(path))
    except Exception as exc:  # ifcopenshell raises several unrelated types on bad input
        return [f"ifcopenshell.open failed: {type(exc).__name__}: {exc}"]
    problems: list[str] = []
    if model.schema != "IFC4":
        problems.append(f"schema {model.schema!r} != 'IFC4'")
    projects = model.by_type("IfcProject")
    if len(projects) != 1:
        problems.append(f"{len(projects)} IfcProject entities, expected 1")
    if not model.by_type("IfcProduct"):
        problems.append("no IfcProduct entities")
    return problems


def _sweep_pdf(path: Path) -> list[str]:
    """Every page has extractable text and no raster images; the document has >= 1 table."""
    problems: list[str] = []
    try:
        with pdfplumber.open(path) as pdf:
            if not pdf.pages:
                return ["no pages"]
            table_count = 0
            for page_no, page in enumerate(pdf.pages, start=1):
                if not (page.extract_text() or "").strip():
                    problems.append(f"page {page_no}: no extractable text")
                if page.images:
                    problems.append(f"page {page_no}: {len(page.images)} raster image(s)")
                table_count += sum(1 for table in page.extract_tables() if table)
            if table_count == 0:
                problems.append("no extractable table on any page")
    except Exception as exc:  # pdfminer raises several unrelated types on bad input
        return [f"pdfplumber failed: {type(exc).__name__}: {exc}"]
    return problems


def _sweep_sqlite(path: Path) -> list[str]:
    """Read-only open: ``PRAGMA integrity_check`` is ok and the CWICR tables are queryable."""
    problems: list[str] = []
    uri = f"{path.resolve().as_uri()}?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            integrity = conn.execute("PRAGMA integrity_check").fetchall()
            if integrity != [("ok",)]:
                problems.append(f"PRAGMA integrity_check returned {integrity!r}")
            tables = {
                name
                for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
            missing = sorted({"schema_meta", "cwicr_rates"} - tables)
            if missing:
                return [*problems, f"missing tables {missing}"]
            (count,) = conn.execute("SELECT COUNT(*) FROM cwicr_rates").fetchone()
            if count != len(CWICR_RATES):
                problems.append(f"cwicr_rates has {count} rows, expected {len(CWICR_RATES)}")
            version = conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()
            if version != (CWICR_SCHEMA_VERSION,):
                problems.append(f"schema_meta.schema_version {version!r} != {CWICR_SCHEMA_VERSION}")
    except sqlite3.Error as exc:
        return [*problems, f"sqlite error: {type(exc).__name__}: {exc}"]
    return problems


def _sweep_json(path: Path) -> list[str]:
    """Parses to an object with a positive integer ``schema_version``, canonically serialized."""
    try:
        text = path.read_text(encoding="utf-8")
        data = json.loads(text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return [f"unparseable JSON: {exc}"]
    if not isinstance(data, dict):
        return [f"top level is {type(data).__name__}, expected an object"]
    problems: list[str] = []
    version = data.get("schema_version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        problems.append(f"schema_version {version!r} is not a positive integer")
    if text != json.dumps(data, sort_keys=True, indent=2) + "\n":
        problems.append("not canonically serialized (sort_keys, indent=2, trailing newline)")
    return problems


def _sweep_md(path: Path) -> list[str]:
    """Generated Markdown matches its deterministic source text."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [f"unreadable: {exc}"]
    if path.name == CWICR_PROVENANCE_FILENAME and text != CWICR_PROVENANCE_TEXT:
        return ["content differs from CWICR_PROVENANCE_TEXT"]
    return [] if text.strip() else ["empty"]


_SWEEPS: dict[str, Callable[[Path], list[str]]] = {
    "IFC": _sweep_ifc,
    "PDF": _sweep_pdf,
    "SQLite": _sweep_sqlite,
    "JSON": _sweep_json,
    "MD": _sweep_md,
}


def validate_vendor_registry(path: Path) -> list[str]:
    """Registry matches the scenario, covers every quoting vendor, and keeps the Nexus conflict."""
    try:
        registry = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return [f"{path.name}: unreadable ({exc})"]
    problems: list[str] = []
    if registry != json.loads(json.dumps(_build_vendor_registry())):
        problems.append(f"{path.name}: content differs from the VENDOR_RECORDS scenario")
    if not registry.get("disclosure"):
        problems.append(f"{path.name}: synthetic disclosure banner missing")
    vendors = registry.get("vendors") or []
    ids = [v.get("vendor_id") for v in vendors]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    if duplicates:
        problems.append(f"{path.name}: duplicate vendor ids {duplicates}")
    quoting = {q.vendor_id for q in (*PKG_A_QUOTES, *PKG_B_QUOTES)}
    missing = sorted(quoting - set(ids))
    if missing:
        problems.append(f"{path.name}: quoting vendors without a record {missing}")
    by_id = {v.get("vendor_id"): v for v in vendors}
    nexus = by_id.get(VENDOR_NEXUS, {})
    if not nexus.get("conflicting_evidence") or nexus.get("osha_evidence_present") is not None:
        problems.append(f"{VENDOR_NEXUS}: conflicting OSHA evidence scenario not preserved")
    for vendor in vendors:
        if vendor.get("conflicting_evidence"):
            reported = {d.get("reported_value") for d in vendor.get("conflict_detail") or []}
            if len(reported) < 2:
                problems.append(f"{vendor.get('vendor_id')}: conflict_detail does not disagree")
    return problems


def validate_cwicr_references(output_dir: Path) -> list[str]:
    """Req 2.10: every Bid Form CWICR Ref and every ``y_gold`` plug resolves in the database.

    Lookups go through Spec 1's unmodified ``SqliteCwicrRepository.lookup``. The Bid Form
    constants are the ones ``validate_package_*_docs`` checks against the rendered PDFs; the
    ``y_gold`` side is read from disk.
    """
    output_dir = Path(output_dir)
    repo = SqliteCwicrRepository(output_dir / CWICR_DB_FILENAME)
    problems: list[str] = []
    packages = (
        (PACKAGE_A_DIRNAME, PKG_A_BID_FORM),
        (PACKAGE_B_DIRNAME, PKG_B_BID_FORM),
    )
    for dirname, bid_form in packages:
        refs = {row.item_code: row.cwicr_ref for row in bid_form if row.cwicr_ref != NO_VALUE}
        if not refs:
            problems.append(f"{dirname}: Bid Form has no CWICR Ref at all")
        for item_code, cwicr_id in sorted(refs.items()):
            if repo.lookup(cwicr_id) is None:
                problems.append(f"{dirname} Bid Form {item_code}: CWICR Ref {cwicr_id} not found")

        gold_path = output_dir / dirname / Y_GOLD_FILENAME
        try:
            gold = json.loads(gold_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            problems.append(f"{dirname}/{Y_GOLD_FILENAME}: unreadable ({exc})")
            continue
        for line in gold.get("bid_lines", []):
            ref = line.get("cwicr_ref")
            if ref is not None and repo.lookup(ref) is None:
                problems.append(
                    f"{dirname} y_gold bid_line {line.get('vendor_id')}/{line.get('line_id')}: "
                    f"cwicr_ref {ref} not found"
                )
        for plug in gold.get("cwicr_adjustments", []):
            label = f"{dirname} y_gold plug {plug.get('vendor_id')}/{plug.get('line_id')}"
            cwicr_id = plug.get("cwicr_id")
            rate = repo.lookup(cwicr_id)
            if rate is None:
                problems.append(f"{label}: cwicr_id {cwicr_id} not found")
                continue
            if refs.get(plug.get("line_id")) != cwicr_id:
                problems.append(
                    f"{label}: cwicr_id {cwicr_id} != Bid Form CWICR Ref "
                    f"{refs.get(plug.get('line_id'))}"
                )
            if plug.get("cwicr_unit") != rate.unit:
                problems.append(f"{label}: cwicr_unit {plug.get('cwicr_unit')!r} != {rate.unit!r}")
            if plug.get("cwicr_unit_cost_usd") != rate.unit_cost_usd:
                problems.append(
                    f"{label}: cwicr_unit_cost_usd {plug.get('cwicr_unit_cost_usd')} != "
                    f"{rate.unit_cost_usd}"
                )
    return problems


def _semantic_validators(
    output_dir: Path,
) -> list[tuple[str, tuple[str, ...], Callable[[], list[str]]]]:
    """``(label, required artifacts, validator)``; skipped when a required artifact is missing."""
    pkg_a = output_dir / PACKAGE_A_DIRNAME
    pkg_b = output_dir / PACKAGE_B_DIRNAME
    everything = expected_artifacts()
    return [
        (
            CWICR_DB_FILENAME,
            (CWICR_DB_FILENAME,),
            lambda: validate_cwicr_db(output_dir / CWICR_DB_FILENAME),
        ),
        (
            "CWICR references (Bid Forms + y_gold plugs)",
            (
                CWICR_DB_FILENAME,
                f"{PACKAGE_A_DIRNAME}/{Y_GOLD_FILENAME}",
                f"{PACKAGE_B_DIRNAME}/{Y_GOLD_FILENAME}",
            ),
            lambda: validate_cwicr_references(output_dir),
        ),
        (
            OEM_CATALOG_FILENAME,
            (OEM_CATALOG_FILENAME,),
            lambda: validate_oem_catalog(output_dir / OEM_CATALOG_FILENAME),
        ),
        (
            VENDOR_REGISTRY_FILENAME,
            (VENDOR_REGISTRY_FILENAME,),
            lambda: validate_vendor_registry(output_dir / VENDOR_REGISTRY_FILENAME),
        ),
        ("Package A IFC", PKG_A_ARTIFACTS[:2], lambda: validate_package_a_ifc(pkg_a)),
        (
            "Package A spec/RFI PDFs",
            tuple(f"{PACKAGE_A_DIRNAME}/{d.filename}" for d in PKG_A_DOCUMENTS),
            lambda: validate_package_a_docs(pkg_a),
        ),
        (
            f"Package A {PKG_A_SCHEDULE_FILENAME}",
            (f"{PACKAGE_A_DIRNAME}/{PKG_A_SCHEDULE_FILENAME}",),
            lambda: validate_package_a_schedule(pkg_a / PKG_A_SCHEDULE_FILENAME),
        ),
        (
            "Package A quote PDFs",
            tuple(f"{PACKAGE_A_DIRNAME}/{QUOTES_DIRNAME}/{q.filename}" for q in PKG_A_QUOTES),
            lambda: validate_package_a_quotes(pkg_a),
        ),
        (
            f"Package A {Y_GOLD_FILENAME}",
            everything,
            lambda: validate_package_a_y_gold(pkg_a, output_dir),
        ),
        ("Package B IFC", PKG_B_ARTIFACTS[:2], lambda: validate_package_b_ifc(pkg_b)),
        (
            "Package B spec/RFI PDFs",
            tuple(f"{PACKAGE_B_DIRNAME}/{d.filename}" for d in PKG_B_DOCUMENTS),
            lambda: validate_package_b_docs(pkg_b),
        ),
        (
            f"Package B {PKG_B_SCHEDULE_FILENAME}",
            (f"{PACKAGE_B_DIRNAME}/{PKG_B_SCHEDULE_FILENAME}",),
            lambda: validate_package_b_schedule(pkg_b / PKG_B_SCHEDULE_FILENAME),
        ),
        (
            "Package B quote PDFs",
            tuple(f"{PACKAGE_B_DIRNAME}/{QUOTES_DIRNAME}/{q.filename}" for q in PKG_B_QUOTES),
            lambda: validate_package_b_quotes(pkg_b),
        ),
        (
            f"Package B {Y_GOLD_FILENAME}",
            everything,
            lambda: validate_package_b_y_gold(pkg_b, output_dir),
        ),
    ]


def _collect(label: str, check: Callable[[], list[str]]) -> list[str]:
    """Run one check; an unexpected exception becomes a problem so later checks still run."""
    try:
        return [f"{label}: {problem}" for problem in check()]
    except Exception as exc:  # collect every failure instead of stopping at the first
        return [f"{label}: check raised {type(exc).__name__}: {exc}"]


def validate_outputs(output_dir: Path) -> GenerationReport:
    """Validate every generated artifact under ``output_dir`` without writing to it.

    Returns a report with per-kind counts, raw/derived roles, SHA-1 fingerprints, and ALL
    problems found (``validation_failures``); an empty failure list means the output is valid.
    """
    output_dir = Path(output_dir)
    report = GenerationReport(output_dir=str(output_dir))
    present: set[str] = set()
    for rel in expected_artifacts():
        path = output_dir / rel
        if not path.is_file():
            report.validation_failures.append(f"{rel}: missing")
            continue
        present.add(rel)
        kind = artifact_kind(rel)
        report.validation_failures += _collect(
            f"{rel} ({kind} sweep)", lambda p=path, k=kind: _SWEEPS[k](p)
        )
        report.artifacts_validated.append(rel)
        report.artifact_counts[kind] = report.artifact_counts.get(kind, 0) + 1
        report.artifact_roles[rel] = artifact_role(rel)
        report.artifact_sha1[rel] = sha1_file(path)

    for label, required, validator in _semantic_validators(output_dir):
        missing = [rel for rel in required if rel not in present]
        if missing:
            report.validation_failures.append(f"{label}: skipped, missing inputs {missing}")
            continue
        problems = _collect(label, validator)
        report.validation_failures += problems
        if not problems:
            logger.info("validated %s", label)
    return report


# =============================================================================
# Entry point
# =============================================================================


def generate_all(output_dir: Path, *, force: bool = False) -> list[str]:
    """Write every artifact into ``output_dir``; return the written relative paths.

    Every writer fully overwrites its file (the CWICR database via temp file + ``os.replace``),
    so a plain rerun and a ``force`` rebuild produce byte-identical output. ``force`` also
    deletes the known generated files first, so nothing stale survives a failed write.
    """
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    if force:
        for rel in expected_artifacts():
            (output_dir / rel).unlink(missing_ok=True)
    pkg_a_dir = output_dir / PACKAGE_A_DIRNAME
    pkg_b_dir = output_dir / PACKAGE_B_DIRNAME

    generate_cwicr_db(output_dir / CWICR_DB_FILENAME)
    generate_cwicr_provenance_note(output_dir / CWICR_PROVENANCE_FILENAME)
    generate_oem_catalog(output_dir / OEM_CATALOG_FILENAME)
    generate_vendor_registry(output_dir / VENDOR_REGISTRY_FILENAME)
    written = [*TOP_LEVEL_ARTIFACTS]

    paths: list[Path] = [
        *generate_package_a_ifc(pkg_a_dir),
        *generate_package_a_docs(pkg_a_dir),
        generate_package_a_schedule(pkg_a_dir),
        *generate_package_a_quotes(pkg_a_dir),
        generate_package_a_y_gold(pkg_a_dir),
        *generate_package_b_ifc(pkg_b_dir),
        *generate_package_b_docs(pkg_b_dir),
        generate_package_b_schedule(pkg_b_dir),
        *generate_package_b_quotes(pkg_b_dir),
        generate_package_b_y_gold(pkg_b_dir),
    ]
    written += [path.relative_to(output_dir).as_posix() for path in paths]
    unexpected = sorted(set(written) - set(expected_artifacts()))
    if unexpected:
        raise DatasetValidationError(f"generators wrote unlisted artifacts: {unexpected}")
    return written


def main(
    output_dir: Path = DATA_DIR, *, force: bool = False, validate_only: bool = False
) -> GenerationReport:
    """Generate every artifact into ``output_dir`` (unless ``validate_only``), then validate.

    Raises ``DatasetValidationError`` listing every validation problem; success is only
    reported after ``validate_outputs`` finds none (Req 1.8).
    """
    output_dir = Path(output_dir)
    written = [] if validate_only else generate_all(output_dir, force=force)
    report = validate_outputs(output_dir)
    report.artifacts_written = written
    if report.validation_failures:
        raise DatasetValidationError(
            f"{len(report.validation_failures)} validation problem(s) in {output_dir}:\n"
            + "\n".join(f"  - {problem}" for problem in report.validation_failures)
        )
    counts = ", ".join(f"{kind}={report.artifact_counts.get(kind, 0)}" for kind in _SWEEPS)
    roles = list(report.artifact_roles.values())
    logger.info(
        "%s %d artifacts in %s: %s (raw=%d, derived=%d)",
        "validated" if validate_only else "generated and validated",
        len(report.artifacts_validated),
        output_dir,
        counts,
        roles.count(ARTIFACT_ROLE_RAW),
        roles.count(ARTIFACT_ROLE_DERIVED),
    )
    return report


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate AEGIS-PROCURE datasets offline.")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DATA_DIR,
        help="Directory to write generated artifacts into (default: data/).",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--force",
        action="store_true",
        help="Delete existing generated artifacts before regenerating.",
    )
    mode.add_argument(
        "--validate-only",
        action="store_true",
        help="Skip generation; validate the artifacts already in --output-dir.",
    )
    return parser.parse_args(argv)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(message)s")
    args = _parse_args()
    try:
        main(args.output_dir, force=args.force, validate_only=args.validate_only)
    except DatasetValidationError as exc:
        logger.error("%s", exc)
        sys.exit(1)
