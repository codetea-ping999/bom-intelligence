"""Resolve explicitly selected cells or PowerPoint shapes to source evidence."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from openpyxl import load_workbook

from bom_intelligence.extractor.semantic import SemanticRequest
from bom_intelligence.file_io import open_regular_file
from bom_intelligence.models.bom import ExtractionEvidence, SourceReference
from bom_intelligence.models.document import DocumentType, document_type_for_suffix
from bom_intelligence.profiler.common import inspect_office_stream
from bom_intelligence.profiler.powerpoint import profile_powerpoint


def read_sources(path: Path, name: str, locations: set[str]) -> dict[str, SourceReference]:
    doc_type = document_type_for_suffix(path.suffix)
    if doc_type not in {DocumentType.XLSX, DocumentType.XLSM, DocumentType.PPTX}:
        raise ValueError(f"unsupported source document: {name}")
    with open_regular_file(path) as stream:
        _, problem = inspect_office_stream(stream)
        if problem is not None:
            raise ValueError(f"{name}: {problem.message}")
        sha = hashlib.file_digest(stream, "sha256").hexdigest()
        found: dict[str, SourceReference] = {}
        if doc_type in {DocumentType.XLSX, DocumentType.XLSM}:
            stream.seek(0)
            try:
                workbook = load_workbook(stream, read_only=True, keep_links=False)
            except (KeyError, BadZipFile, ParseError, SyntaxError) as exc:
                raise ValueError(f"unreadable workbook: {name}") from exc
            try:
                for loc in locations:
                    sheet, separator, address = loc.rpartition("!")
                    if (
                        not separator
                        or sheet not in workbook.sheetnames
                        or not re.fullmatch(r"[A-Z]{1,3}[1-9][0-9]{0,6}", address)
                    ):
                        raise ValueError(f"invalid cell in {name}: {loc}")
                    value = workbook[sheet][address].value
                    if value is not None and str(value).strip():
                        found[loc] = SourceReference(
                            filename=name,
                            file_sha256=sha,
                            document_type=doc_type,
                            sheet=sheet,
                            cell_range=address,
                            original_text=str(value),
                        )
            finally:
                workbook.close()
    if doc_type is DocumentType.PPTX:
        profile = profile_powerpoint(path)
        if profile.read_error:
            raise ValueError(f"{name}: {profile.read_error.message}")
        for slide in profile.slides:
            for shape in slide.shapes:
                loc = f"s{slide.number}#{shape.shape_id}"
                if loc in locations and shape.text:
                    found[loc] = SourceReference(
                        filename=name,
                        file_sha256=sha,
                        document_type=DocumentType.PPTX,
                        slide=slide.number,
                        shape_id=shape.shape_id,
                        original_text=shape.text,
                    )
    if missing := locations - found.keys():
        raise ValueError(f"missing evidence in {name}: {sorted(missing)}")
    return found


def request_from_document(
    path: Path,
    *,
    label: str,
    context: Sequence[tuple[str, str]] = (),
) -> SemanticRequest:
    items = [("label", label), *context]
    sources = read_sources(path, path.name, {location for _, location in items})
    return SemanticRequest(
        request_id=f"{path.name}@{label}",
        evidence=tuple(
            ExtractionEvidence(field=role, source=sources[location]) for role, location in items
        ),
    )
