"""PDF ingestion producing provenance-bearing text/table citations.

Backends:
- Docling (preferred when its model artifacts are cached locally).
- pdfplumber (always-available fallback; also the only backend used when
  ``airgap_strict`` is on and Docling artifacts are not cached).

Conventions:
- ``page_no`` is 1-indexed (human page number, matching Docling).
- ``row_idx`` is 0-indexed.
- ``doc_id`` is the PDF filename stem.
- ``bbox`` is (x0, top, x1, bottom) and is only set when the backend supplies
  coordinates; it is never fabricated.

Design note: ``parse_pdf`` takes ``airgap_strict`` directly instead of an
``AegisSettings`` object to avoid a hard dependency on ``config.py``.
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path

from aegis_procure.contracts import ProvenanceCitation


class DoclingUnavailableError(RuntimeError):
    """Raised when the Docling backend cannot be used (import/model/runtime failure)."""


def _candidate_cache_dirs() -> list[Path]:
    home = Path.home()
    dirs: list[Path] = []
    env_artifacts = os.environ.get("DOCLING_ARTIFACTS_PATH")
    if env_artifacts:
        dirs.append(Path(env_artifacts))
    dirs.append(home / ".cache" / "docling" / "models")
    hf_home = os.environ.get("HF_HOME")
    hub = Path(hf_home) / "hub" if hf_home else home / ".cache" / "huggingface" / "hub"
    if hub.is_dir():
        with contextlib.suppress(OSError):
            dirs.extend(p for p in hub.iterdir() if p.name.startswith("models--docling-project"))
    return dirs


def _docling_artifacts_cached() -> bool:
    """Fast, pure filesystem check for locally cached Docling model artifacts.

    Never touches the network and never imports docling. Returns False when
    uncertain, which routes callers to the pdfplumber fallback.
    """
    try:
        for d in _candidate_cache_dirs():
            if d.is_dir() and any(d.iterdir()):
                return True
    except OSError:
        return False
    return False


_BBox = tuple[float, float, float, float]


def _bbox(raw: _BBox | None) -> _BBox | None:
    if raw is None:
        return None
    x0, y0, x1, y1 = raw
    return (float(x0), float(y0), float(x1), float(y1))


def _parse_with_pdfplumber(path: str | Path) -> list[ProvenanceCitation]:
    import pdfplumber

    p = Path(path)
    doc_id = p.stem
    citations: list[ProvenanceCitation] = []
    with pdfplumber.open(p) as pdf:
        for page_idx, page in enumerate(pdf.pages):
            page_no = page_idx + 1
            text = (page.extract_text() or "").strip()
            if text:
                words = page.extract_words()
                bbox = None
                if words:
                    bbox = _bbox(
                        (
                            min(w["x0"] for w in words),
                            min(w["top"] for w in words),
                            max(w["x1"] for w in words),
                            max(w["bottom"] for w in words),
                        )
                    )
                citations.append(
                    ProvenanceCitation(
                        source_type="pdf_text",
                        doc_id=doc_id,
                        page_no=page_no,
                        quote=text,
                        bbox=bbox,
                    )
                )
            for table in page.find_tables():
                rows = table.rows
                data = table.extract()
                for row_idx, (row, values) in enumerate(zip(rows, data, strict=False)):
                    cell_boxes = row.cells
                    for col_idx, value in enumerate(values):
                        if value is None or not str(value).strip():
                            continue
                        box = cell_boxes[col_idx] if col_idx < len(cell_boxes) else None
                        citations.append(
                            ProvenanceCitation(
                                source_type="pdf_table",
                                doc_id=doc_id,
                                page_no=page_no,
                                row_idx=row_idx,
                                quote=str(value).strip(),
                                bbox=_bbox(box) if box is not None else None,
                            )
                        )
    return citations


def _parse_with_docling(path: str | Path) -> list[ProvenanceCitation]:
    """Best-effort Docling extraction; any failure raises DoclingUnavailableError."""
    try:
        from docling.document_converter import DocumentConverter

        p = Path(path)
        doc_id = p.stem
        result = DocumentConverter().convert(str(p))
        document = result.document
        citations: list[ProvenanceCitation] = []

        for item in document.texts:
            text = (item.text or "").strip()
            if not text or not item.prov:
                continue
            prov = item.prov[0]
            bb = prov.bbox
            citations.append(
                ProvenanceCitation(
                    source_type="pdf_text",
                    doc_id=doc_id,
                    page_no=max(int(prov.page_no), 0),
                    quote=text,
                    bbox=(float(bb.l), float(bb.t), float(bb.r), float(bb.b)),
                )
            )

        for table in document.tables:
            page_no = max(int(table.prov[0].page_no), 0) if table.prov else None
            for cell in table.data.table_cells:
                text = (cell.text or "").strip()
                if not text:
                    continue
                cb = cell.bbox
                citations.append(
                    ProvenanceCitation(
                        source_type="pdf_table",
                        doc_id=doc_id,
                        page_no=page_no,
                        row_idx=max(int(cell.start_row_offset_idx), 0),
                        quote=text,
                        bbox=(
                            (float(cb.l), float(cb.t), float(cb.r), float(cb.b))
                            if cb is not None
                            else None
                        ),
                    )
                )
        return citations
    except Exception as exc:
        raise DoclingUnavailableError(f"Docling backend failed: {exc!r}") from exc


def parse_pdf(path: str | Path, *, airgap_strict: bool = True) -> list[ProvenanceCitation]:
    """Parse a PDF into text/table ProvenanceCitations, never failing on Docling absence."""
    if airgap_strict and not _docling_artifacts_cached():
        return _parse_with_pdfplumber(path)
    try:
        return _parse_with_docling(path)
    except Exception:
        return _parse_with_pdfplumber(path)
