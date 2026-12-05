"""IFC ingestion: load IFC files and extract deterministic element snapshots.

Limitations:
- Units are not extracted (``BimPropertyValue.unit`` is always ``None``); IFC
  unit resolution requires walking IfcUnitAssignment and is not done here.
- Property values are taken from ``get_psets`` as-is. Values that are not
  str/float/int/bool/None (e.g. entity references, tuples) are stringified.
- ``storey`` is the nearest IfcBuildingStorey found by walking up the spatial
  structure; ``room`` is the nearest IfcSpace; ``container`` is the *direct*
  spatial container's Name (or its GlobalId if unnamed).
"""

from __future__ import annotations

import inspect
import logging
import math
from pathlib import Path
from typing import Any

import ifcopenshell
import ifcopenshell.util.element as ifc_element

from aegis_procure.contracts import (
    BimChangeType,
    BimDiffDelta,
    BimElementSnapshot,
    BimPropertyValue,
)

logger = logging.getLogger(__name__)

_PSET_ID_KEY = "id"  # get_psets adds the pset's entity id under this key


def load_ifc(path: str | Path) -> ifcopenshell.file:
    """Open an IFC file. Raises FileNotFoundError or ValueError (parse failure)."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"IFC file not found: {p}")
    try:
        return ifcopenshell.open(str(p))
    except Exception as exc:
        raise ValueError(f"Failed to parse IFC file {p}: {exc}") from exc


def _label(entity: Any) -> str | None:
    return getattr(entity, "Name", None) or getattr(entity, "GlobalId", None)


def _scalar(value: Any) -> str | float | int | bool | None:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value
    return str(value)


def _spatial_info(element: Any) -> tuple[str | None, str | None, str | None]:
    """Return (storey, container, room) names for the element."""
    container = ifc_element.get_container(element)
    if container is None:
        return None, None, None
    storey_ent = (
        container
        if container.is_a("IfcBuildingStorey")
        else ifc_element.get_container(element, ifc_class="IfcBuildingStorey")
    )
    room_ent = (
        container
        if container.is_a("IfcSpace")
        else ifc_element.get_container(element, ifc_class="IfcSpace")
    )
    return (
        _label(storey_ent) if storey_ent is not None else None,
        _label(container),
        _label(room_ent) if room_ent is not None else None,
    )


def extract_snapshot(
    ifc_file: ifcopenshell.file, element: Any, revision_id: str
) -> BimElementSnapshot:
    """Build a BimElementSnapshot for one IfcProduct-like element."""
    storey, container, room = _spatial_info(element)

    property_sets: dict[str, list[BimPropertyValue]] = {}
    for pset_name, props in ifc_element.get_psets(element, psets_only=True).items():
        property_sets[pset_name] = [
            BimPropertyValue(name=k, value=_scalar(v))
            for k, v in props.items()
            if k != _PSET_ID_KEY
        ]

    quantities: dict[str, float] = {}
    for qto in ifc_element.get_psets(element, qtos_only=True).values():
        for k, v in qto.items():
            if k == _PSET_ID_KEY or isinstance(v, bool):
                continue
            if isinstance(v, (int, float)) and math.isfinite(v):
                quantities[k] = float(v)

    return BimElementSnapshot(
        ifc_guid=element.GlobalId,
        ifc_class=element.is_a(),
        name=getattr(element, "Name", None),
        storey=storey,
        container=container,
        room=room,
        property_sets=property_sets,
        quantities=quantities,
        revision_id=revision_id,
    )


def extract_all_snapshots(
    ifc_file: ifcopenshell.file, revision_id: str
) -> list[BimElementSnapshot]:
    """Snapshot every IfcProduct that has a GlobalId."""
    return [
        extract_snapshot(ifc_file, el, revision_id)
        for el in ifc_file.by_type("IfcProduct")
        if getattr(el, "GlobalId", None)
    ]


def _attempt_ifcdiff(file_a: Any, file_b: Any) -> None:
    """Best-effort IfcDiff run. Never raises and never affects results; the
    deterministic comparison in ``diff_revisions`` is authoritative."""
    try:
        import ifcdiff  # type: ignore[import-not-found]

        cls = ifcdiff.IfcDiff
        params = inspect.signature(cls.__init__).parameters
        kwargs: dict[str, Any] = {}
        if "relationships" in params:
            kwargs["relationships"] = ["property", "type", "container"]
        differ = cls(file_a, file_b, **kwargs)
        differ.diff()
        logger.info(
            "IfcDiff: added=%d deleted=%d changed=%d",
            len(getattr(differ, "added_elements", ()) or ()),
            len(getattr(differ, "deleted_elements", ()) or ()),
            len(getattr(differ, "change_register", ()) or ()),
        )
    except ImportError:
        logger.info("ifcdiff not installed; using deterministic comparison only")
    except Exception as exc:  # IfcDiff must never be fatal
        logger.info("IfcDiff attempt failed (%s); using deterministic comparison", exc)


def _flatten_props(snap: BimElementSnapshot) -> dict[str, Any]:
    return {
        f"{pset}.{prop.name}": prop.value
        for pset, props in snap.property_sets.items()
        for prop in props
    }


def _compare_snapshots(
    old: BimElementSnapshot,
    new: BimElementSnapshot,
    revision_from: str,
    revision_to: str,
) -> BimDiffDelta | None:
    change_types: list[BimChangeType] = []
    old_class = new_class = old_container = new_container = None

    if old.ifc_class != new.ifc_class:
        change_types.append(BimChangeType.TYPE_CHANGED)
        old_class, new_class = old.ifc_class, new.ifc_class
    if old.container != new.container:
        change_types.append(BimChangeType.CONTAINER_CHANGED)
        old_container, new_container = old.container, new.container

    old_props, new_props = _flatten_props(old), _flatten_props(new)
    property_changes = {
        key: (old_props.get(key), new_props.get(key))
        for key in sorted(old_props.keys() | new_props.keys())
        if (key in old_props) != (key in new_props) or old_props.get(key) != new_props.get(key)
    }
    if property_changes:
        change_types.append(BimChangeType.PROPERTY_MODIFIED)

    quantity_changes = {
        key: (old.quantities.get(key, 0.0), new.quantities.get(key, 0.0))
        for key in sorted(old.quantities.keys() | new.quantities.keys())
        if (key in old.quantities) != (key in new.quantities)
        or old.quantities.get(key) != new.quantities.get(key)
    }
    if quantity_changes:
        change_types.append(BimChangeType.QUANTITY_MODIFIED)

    if not change_types:
        return None
    return BimDiffDelta(
        ifc_guid=new.ifc_guid,
        change_types=change_types,
        property_changes=property_changes,
        quantity_changes=quantity_changes,
        old_ifc_class=old_class,
        new_ifc_class=new_class,
        old_container=old_container,
        new_container=new_container,
        revision_from=revision_from,
        revision_to=revision_to,
    )


def diff_revisions(
    file_a_path: str | Path,
    file_b_path: str | Path,
    revision_from: str,
    revision_to: str,
) -> list[BimDiffDelta]:
    """Diff two IFC revisions by GlobalId.

    The deterministic snapshot comparison is authoritative. IfcDiff is
    attempted opportunistically (logged only) and never alters the result.
    A quantity present on only one side is reported with 0.0 on the other.
    """
    file_a = load_ifc(file_a_path)
    file_b = load_ifc(file_b_path)
    _attempt_ifcdiff(file_a, file_b)

    snaps_a = {s.ifc_guid: s for s in extract_all_snapshots(file_a, revision_from)}
    snaps_b = {s.ifc_guid: s for s in extract_all_snapshots(file_b, revision_to)}

    deltas: list[BimDiffDelta] = []
    for guid in sorted(snaps_b.keys() - snaps_a.keys()):
        deltas.append(
            BimDiffDelta(
                ifc_guid=guid,
                change_types=[BimChangeType.ADDED],
                new_ifc_class=snaps_b[guid].ifc_class,
                revision_from=revision_from,
                revision_to=revision_to,
            )
        )
    for guid in sorted(snaps_a.keys() - snaps_b.keys()):
        deltas.append(
            BimDiffDelta(
                ifc_guid=guid,
                change_types=[BimChangeType.DELETED],
                old_ifc_class=snaps_a[guid].ifc_class,
                revision_from=revision_from,
                revision_to=revision_to,
            )
        )
    for guid in sorted(snaps_a.keys() & snaps_b.keys()):
        delta = _compare_snapshots(snaps_a[guid], snaps_b[guid], revision_from, revision_to)
        if delta is not None:
            deltas.append(delta)
    return deltas
