"""Bid accounting: CWICR rate lookup, quantity conversion, price-status classification.

Pure deterministic code. No LLM SDK imports.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Literal, Protocol

from pydantic import Field

from aegis_procure.contracts import FrozenModel, PlugCostAdjustment

PriceStatus = Literal[
    "PRICED", "INCLUDED_ZERO", "BLANK_MISSING", "FOOTNOTE_EXCLUDED", "AMBIGUOUS_TBD"
]


class CwicrRate(FrozenModel):
    cwicr_id: str
    description: str
    unit: str
    unit_cost_usd: float = Field(ge=0)


class CwicrRepository(Protocol):
    def lookup(self, cwicr_id: str) -> CwicrRate | None: ...


class SqliteCwicrRepository:
    """SQLite-backed CWICR repository (test/dev implementation)."""

    SCHEMA = (
        "CREATE TABLE IF NOT EXISTS cwicr_rates ("
        "cwicr_id TEXT PRIMARY KEY, description TEXT NOT NULL, "
        "unit TEXT NOT NULL, unit_cost_usd REAL NOT NULL)"
    )

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(db_path)

    @staticmethod
    def create_schema(conn: sqlite3.Connection) -> None:
        conn.execute(SqliteCwicrRepository.SCHEMA)
        conn.commit()

    def insert_rate(self, rate: CwicrRate) -> None:
        """Create the schema if needed and upsert one rate (test-support helper)."""
        conn = sqlite3.connect(self._db_path)
        try:
            self.create_schema(conn)
            conn.execute(
                "INSERT OR REPLACE INTO cwicr_rates "
                "(cwicr_id, description, unit, unit_cost_usd) VALUES (?, ?, ?, ?)",
                (rate.cwicr_id, rate.description, rate.unit, rate.unit_cost_usd),
            )
            conn.commit()
        finally:
            conn.close()

    def lookup(self, cwicr_id: str) -> CwicrRate | None:
        conn = sqlite3.connect(self._db_path)
        try:
            row = conn.execute(
                "SELECT cwicr_id, description, unit, unit_cost_usd "
                "FROM cwicr_rates WHERE cwicr_id = ?",
                (cwicr_id,),
            ).fetchone()
        except sqlite3.OperationalError:
            return None  # schema not created yet: no rates
        finally:
            conn.close()
        if row is None:
            return None
        return CwicrRate(
            cwicr_id=row[0], description=row[1], unit=row[2], unit_cost_usd=float(row[3])
        )


# "Tons" here is refrigeration tons in the bid-quantity context; this is a separate
# dimension space from compliance_z3's unit table by design.
_QUANTITY_UNIT_FACTORS: dict[tuple[str, str], float] = {
    ("ft", "m"): 0.3048,
    ("Tons", "kW_th"): 3.5168,
}


class IncompatibleUnitError(ValueError):
    """Raised when no conversion exists between two quantity units."""


def convert_quantity(value: float, from_unit: str, to_unit: str) -> float:
    if from_unit == to_unit:
        return value
    factor = _QUANTITY_UNIT_FACTORS.get((from_unit, to_unit))
    if factor is not None:
        return value * factor
    inverse = _QUANTITY_UNIT_FACTORS.get((to_unit, from_unit))
    if inverse is not None:
        return value / inverse
    raise IncompatibleUnitError(f"No conversion from {from_unit!r} to {to_unit!r}")


class RawVendorCell(FrozenModel):
    value_text: str | None
    explicit_zero_included: bool = False
    footnote_text: str | None = None


_AMBIGUOUS_PHRASES = {"tbd", "per site walk"}


def _parse_amount(text: str) -> float | None:
    cleaned = text.strip().replace("$", "").replace(",", "").strip()
    try:
        amount = float(cleaned)
    except ValueError:
        return None
    if amount != amount or amount in (float("inf"), float("-inf")) or amount < 0:
        return None
    return amount


def classify_price_status(cell: RawVendorCell) -> PriceStatus:
    if cell.value_text is None or not cell.value_text.strip():
        return "BLANK_MISSING"
    if cell.footnote_text is not None and cell.footnote_text.strip():
        return "FOOTNOTE_EXCLUDED"
    if cell.value_text.strip().lower() in _AMBIGUOUS_PHRASES:
        return "AMBIGUOUS_TBD"
    amount = _parse_amount(cell.value_text)
    if amount is None:
        # Documented extension: a genuinely unparseable value is itself ambiguous.
        return "AMBIGUOUS_TBD"
    if amount == 0 and cell.explicit_zero_included:
        return "INCLUDED_ZERO"
    return "PRICED"


class RevisionAdjustment(FrozenModel):
    line_id: str
    quoted_quantity: float
    revised_quantity: float
    additional_quantity: float
    unit_price: float
    additional_cost_usd: float


def reconcile_revision_quantity(
    line_id: str, quoted_quantity: float, revised_quantity: float, unit_price: float
) -> RevisionAdjustment:
    """Price only the additional quantity; never re-price the originally quoted amount."""
    if unit_price < 0:
        raise ValueError(f"unit_price must be >= 0, got {unit_price}")
    additional_quantity = max(0.0, revised_quantity - quoted_quantity)
    return RevisionAdjustment(
        line_id=line_id,
        quoted_quantity=quoted_quantity,
        revised_quantity=revised_quantity,
        additional_quantity=additional_quantity,
        unit_price=unit_price,
        additional_cost_usd=additional_quantity * unit_price,
    )


class LandedCostBreakdown(FrozenModel):
    base_quoted_total_usd: float
    plug_cost_total_usd: float
    revision_adjustment_total_usd: float
    true_landed_cost_usd: float
    plug_adjustments: list[PlugCostAdjustment]
    revision_adjustments: list[RevisionAdjustment]


def compute_true_landed_cost(
    base_quoted_total_usd: float,
    plug_adjustments: list[PlugCostAdjustment],
    revision_adjustments: list[RevisionAdjustment],
) -> LandedCostBreakdown:
    plug_total = sum((a.plug_amount_usd for a in plug_adjustments), 0.0)
    revision_total = sum((r.additional_cost_usd for r in revision_adjustments), 0.0)
    return LandedCostBreakdown(
        base_quoted_total_usd=base_quoted_total_usd,
        plug_cost_total_usd=plug_total,
        revision_adjustment_total_usd=revision_total,
        true_landed_cost_usd=base_quoted_total_usd + plug_total + revision_total,
        plug_adjustments=plug_adjustments,
        revision_adjustments=revision_adjustments,
    )
