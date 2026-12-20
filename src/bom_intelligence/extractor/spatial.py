"""Convert aligned page text into the existing row and evidence contracts."""

from __future__ import annotations

import re
from dataclasses import dataclass
from itertools import pairwise

from bom_intelligence.extractor.rows import ColumnSpec, GridCell, GridRow, build_records
from bom_intelligence.models.bom import (
    BOMRecord,
    BoundingBox,
    ExtractionEvidence,
    ExtractionMethod,
    SourceReference,
    TextOrigin,
)
from bom_intelligence.models.document import DocumentType
from bom_intelligence.profiler.spatial import SpatialPage, Word, span_box
from bom_intelligence.vocabulary import AliasMatch, Vocabulary

PDF_PARSER_VERSION = "pdf-table/0.1.0"
MIN_WORD_CONFIDENCE = 0.65
_CELL_GAP = 0.023
_COLUMN_DRIFT = 0.025
_SUPPORTED_COLUMNS = {"part_number", "part_name", "supplier", "cost", "schedule"}
_PART_NUMBER = re.compile(r"(?=.*\d)[\w][\w.+/-]{1,79}\Z")


@dataclass(frozen=True)
class Cell:
    text: str
    bbox: BoundingBox
    confident: bool


def _center(word: Word) -> float:
    return (word.bbox.top + word.bbox.bottom) / 2


def page_lines(page: SpatialPage) -> list[list[Cell]]:
    lines: list[list[Word]] = []
    for word in sorted(page.words, key=_center):
        if lines:
            first = lines[-1][0]
            height = min(first.bbox.bottom - first.bbox.top, word.bbox.bottom - word.bbox.top)
            if abs(_center(word) - _center(first)) <= max(0.004, height * 0.55):
                lines[-1].append(word)
                continue
        lines.append([word])
    result = []
    for line in lines:
        groups: list[list[Word]] = []
        edge = 0.0
        for word in sorted(line, key=lambda token: token.bbox.left):
            if not groups or word.bbox.left - edge >= _CELL_GAP:
                groups.append([])
            groups[-1].append(word)
            edge = max(edge, word.bbox.right)
        result.append(
            [
                Cell(
                    text=" ".join(word.text for word in group),
                    bbox=span_box([word.bbox for word in group]),
                    confident=all(
                        word.confidence is None or word.confidence >= MIN_WORD_CONFIDENCE
                        for word in group
                    ),
                )
                for group in groups
            ]
        )
    return result


def _header(line: list[Cell], vocabulary: Vocabulary) -> list[AliasMatch] | None:
    matches = [vocabulary.match_header(cell.text) for cell in line]
    known = [match for match in matches if match is not None]
    categories = {match.category.value for match in known}
    if (
        len(known) == len(line) == len(categories)
        and "part_number" in categories
        and bool(categories & {"cost", "schedule"})
        and categories <= _SUPPORTED_COLUMNS
        and all(cell.confident for cell in line)
    ):
        return known
    return None


@dataclass(frozen=True)
class PositionedDocument:
    filename: str
    sha256: str
    document_type: DocumentType

    def source(self, page: SpatialPage, cell: Cell) -> SourceReference:
        return SourceReference(
            filename=self.filename,
            file_sha256=self.sha256,
            document_type=self.document_type,
            page=page.number,
            bbox=cell.bbox,
            original_text=cell.text,
            text_origin=page.origin,
        )


def _page_records(
    source: PositionedDocument,
    page: SpatialPage,
    lines: list[list[Cell]],
    vocabulary: Vocabulary,
    parser_version: str,
) -> tuple[BOMRecord, ...] | None:
    headers = [
        (i, aliases) for i, line in enumerate(lines) if (aliases := _header(line, vocabulary))
    ]
    if len(headers) != 1:
        return None
    offset, aliases = headers[0]
    header = lines[offset]
    part_index = next(i for i, alias in enumerate(aliases) if alias.category == "part_number")
    columns = [
        ColumnSpec(
            key=str(i),
            category=alias.category.value,
            subtype=alias.subtype,
            header=GridCell(cell.text, source.source(page, cell)),
        )
        for i, (alias, cell) in enumerate(zip(aliases, header, strict=True))
    ]
    if any(left.bbox.right >= right.bbox.left for left, right in pairwise(header)):
        return None
    rows = []
    for line in lines[offset + 1 :]:
        if (
            len(line) != len(header)
            or not _PART_NUMBER.fullmatch(line[part_index].text)
            or any(
                not cell.confident or abs(cell.bbox.left - expected.bbox.left) > _COLUMN_DRIFT
                for cell, expected in zip(line, header, strict=True)
            )
        ):
            return None
        rows.append(
            GridRow(
                {
                    str(i): GridCell(cell.text, source.source(page, cell))
                    for i, cell in enumerate(line)
                }
            )
        )
    if not rows:
        return None
    method = (
        ExtractionMethod.OCR if page.origin is TextOrigin.OCR else ExtractionMethod.DETERMINISTIC
    )
    records, _ = build_records(
        columns, rows, parser_version=parser_version, file_warnings=[], method=method
    )
    if any(
        not (
            any(cost.value is not None for cost in record.costs)
            or any(
                schedule.date is not None or schedule.range_start is not None
                for schedule in record.schedules
            )
        )
        for record in records
    ):
        return None
    return tuple(records)


def analyze_positioned(
    source: PositionedDocument,
    pages: tuple[SpatialPage, ...],
    vocabulary: Vocabulary,
    parser_version: str,
) -> tuple[tuple[BOMRecord, ...], tuple[ExtractionEvidence, ...]]:
    records: list[BOMRecord] = []
    evidence: list[ExtractionEvidence] = []
    structured = True
    for page in pages:
        lines = page_lines(page)
        evidence.extend(
            ExtractionEvidence(
                field="positioned_text",
                source=source.source(page, cell),
                note=(
                    "OCR region below the word confidence threshold"
                    if page.origin is TextOrigin.OCR and not cell.confident
                    else None
                ),
            )
            for line in lines
            for cell in line
        )
        version = PDF_PARSER_VERSION if page.origin is TextOrigin.PDF_TEXT else parser_version
        page_records = _page_records(source, page, lines, vocabulary, version)
        if page_records is None:
            structured = False
        else:
            records.extend(page_records)
    return (tuple(records) if structured else ()), tuple(evidence)
