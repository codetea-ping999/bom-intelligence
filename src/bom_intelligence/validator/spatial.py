"""Ground native values in the profiled file and OCR values in its raster evidence."""

from __future__ import annotations

from bom_intelligence.extractor.spatial import PositionedDocument, page_lines
from bom_intelligence.models.bom import ExtractionEvidence, SourceReference, TextOrigin
from bom_intelligence.pipeline.contracts import DocumentRef
from bom_intelligence.profiler.spatial import SpatialProfile


def verify_positioned_sources(
    document: DocumentRef,
    profile: SpatialProfile,
    evidence: tuple[ExtractionEvidence, ...],
) -> dict[SourceReference, object]:
    if not document.sha256 or profile.sha256 != document.sha256:
        return {}
    source = PositionedDocument(document.relative_path, document.sha256, document.document_type)
    values: dict[SourceReference, object] = {
        source.source(page, cell): cell.text
        for page in profile.pages
        if page.origin is TextOrigin.PDF_TEXT
        for line in page_lines(page)
        for cell in line
    }
    image_pages = {page.number for page in profile.pages if page.origin is TextOrigin.OCR}
    values.update(
        (ref, ref.original_text)
        for entry in evidence
        if (ref := entry.source).text_origin is TextOrigin.OCR
        and ref.page in image_pages
        and ref.file_sha256 == document.sha256
        and ref.filename == document.relative_path
        and ref.document_type is document.document_type
    )
    return values
