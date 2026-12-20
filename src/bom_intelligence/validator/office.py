"""Read the Office cells cited by record candidates independently of extraction."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from typing import BinaryIO

from openpyxl import load_workbook
from pptx import Presentation
from pptx.shapes.graphfrm import GraphicFrame

from bom_intelligence.file_io import open_regular_file
from bom_intelligence.models.bom import BOMRecord, SourceReference
from bom_intelligence.models.document import DocumentType
from bom_intelligence.pipeline.contracts import DocumentRef
from bom_intelligence.profiler.common import inspect_office_stream
from bom_intelligence.profiler.powerpoint import _walk


def _excel(stream: BinaryIO, refs: set[SourceReference]) -> dict[SourceReference, object]:
    found: dict[SourceReference, object] = {}
    missing: dict[SourceReference, tuple[str, str]] = {}
    workbook = load_workbook(stream, data_only=True, keep_links=False)
    try:
        for ref in refs:
            sheet, cell = ref.sheet, ref.cell_range
            if (
                sheet not in workbook.sheetnames
                or not cell
                or not re.fullmatch(r"[A-Z]{1,3}[1-9][0-9]{0,6}", cell)
            ):
                continue
            assert sheet is not None
            value = workbook[sheet][cell].value
            if value is None:
                missing[ref] = (sheet, cell)
            else:
                found[ref] = value
    finally:
        workbook.close()
    if missing:
        stream.seek(0)
        workbook = load_workbook(stream, data_only=False, keep_links=False)
        try:
            for ref, (sheet, cell) in missing.items():
                entry = workbook[sheet][cell]
                if entry.data_type == "f":
                    found[ref] = entry.value
        finally:
            workbook.close()
    return found


def _powerpoint(stream: BinaryIO, refs: set[SourceReference]) -> dict[SourceReference, object]:
    found: dict[SourceReference, object] = {}
    presentation = Presentation(stream)
    shapes = {
        (number, shape.shape_id): shape
        for number, slide in enumerate(presentation.slides, 1)
        for shape, _ in _walk(slide.shapes)
    }
    for ref in refs:
        if ref.slide is None or ref.shape_id is None:
            continue
        shape = shapes.get((ref.slide, ref.shape_id))
        if shape is None:
            continue
        if ref.table_cell is None and shape.has_text_frame:
            found[ref] = shape.text_frame.text  # type: ignore[attr-defined]
        elif isinstance(shape, GraphicFrame) and shape.has_table and ref.table_cell:
            row, col = map(int, ref.table_cell[1:].split("C"))
            if row <= len(shape.table.rows) and col <= len(shape.table.columns):
                found[ref] = shape.table.cell(row - 1, col - 1).text
    return found


def verify_office_sources(
    document: DocumentRef, records: Iterable[BOMRecord]
) -> dict[SourceReference, object]:
    """Resolve only references to the scanned document and its exact content hash."""
    readers = {
        DocumentType.XLSX: _excel,
        DocumentType.XLSM: _excel,
        DocumentType.PPTX: _powerpoint,
    }
    reader = readers.get(document.document_type)
    if reader is None or document.sha256 is None:
        return {}
    refs = {
        item.source
        for record in records
        for item in record.metadata.evidence
        if item.source.filename == document.relative_path
        and item.source.file_sha256 == document.sha256
        and item.source.document_type == document.document_type
    }
    if not refs:
        return {}
    with open_regular_file(document.path) as stream:
        _, problem = inspect_office_stream(stream)
        if problem is not None:
            return {}
        before = hashlib.file_digest(stream, "sha256").hexdigest()
        if before != document.sha256:
            return {}
        stream.seek(0)
        values = reader(stream, refs)
        stream.seek(0)
        after = hashlib.file_digest(stream, "sha256").hexdigest()
    return values if before == after else {}
