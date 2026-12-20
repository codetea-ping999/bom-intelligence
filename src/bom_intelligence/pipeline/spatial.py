"""Adapters for native PDF tables, positioned text, and explicitly enabled OCR."""

from __future__ import annotations

from contextlib import closing

from bom_intelligence.extractor.ocr import OcrError, recognize, tesseract_version
from bom_intelligence.extractor.spatial import (
    PDF_PARSER_VERSION,
    PositionedDocument,
    analyze_positioned,
)
from bom_intelligence.models.bom import BOMRecord, ExtractionEvidence, TextOrigin
from bom_intelligence.models.diagnostics import Diagnostic, FailureCode, Severity, SuggestedStrategy
from bom_intelligence.models.document import DocumentType
from bom_intelligence.pipeline.contracts import DocumentRef, ExtractionResult, RouteStrategy
from bom_intelligence.profiler.common import ProfileBase
from bom_intelligence.profiler.spatial import (
    MAX_WORDS,
    SpatialPage,
    SpatialProfile,
    profile_spatial,
    raster_pages,
)
from bom_intelligence.vocabulary import Vocabulary

SPATIAL_TYPES = frozenset({DocumentType.PDF, DocumentType.IMAGE})


def positioned_pdf(
    document: DocumentRef, profile: SpatialProfile, vocabulary: Vocabulary
) -> tuple[tuple[BOMRecord, ...], tuple[ExtractionEvidence, ...]]:
    if document.sha256 is None or profile.sha256 != document.sha256:
        return (), ()
    source = PositionedDocument(document.relative_path, document.sha256, document.document_type)
    return analyze_positioned(source, profile.pages, vocabulary, PDF_PARSER_VERSION)


class SpatialProfilerAdapter:
    name = "positioned-document-profiler"

    def __init__(self, vocabulary: Vocabulary, *, allow_ocr: bool = False) -> None:
        self.vocabulary = vocabulary
        self.allow_ocr = allow_ocr

    def supports(self, document: DocumentRef) -> bool:
        return document.document_type in SPATIAL_TYPES

    def profile(self, document: DocumentRef) -> SpatialProfile:
        profile = profile_spatial(document.path, document.relative_path, document.document_type)
        if profile.read_error:
            return profile
        native = sum(page.origin is TextOrigin.PDF_TEXT for page in profile.pages)
        if not native:
            layout = "image_only"
        elif native < len(profile.pages):
            layout = "mixed_native_image"
        elif positioned_pdf(document, profile, self.vocabulary)[0]:
            layout = "regular_table"
        else:
            layout = "positioned_text"
        return profile.model_copy(update={"layout_hint": layout})

    def diagnose(self, profile: ProfileBase) -> list[Diagnostic]:
        assert isinstance(profile, SpatialProfile)
        if profile.read_error is not None:
            code, message = profile.read_error.code, profile.read_error.message
            strategy = SuggestedStrategy.UNSUPPORTED
        elif profile.layout_hint == "regular_table":
            return []
        elif profile.layout_hint == "image_only":
            code, message = (
                FailureCode.IMAGE_ONLY,
                "No machine-readable page text; OCR is required.",
            )
            strategy = SuggestedStrategy.OCR
        elif profile.layout_hint == "mixed_native_image":
            code = FailureCode.MIXED_TEXT_IMAGE
            message = "The PDF contains both native text and image-only pages."
            strategy = SuggestedStrategy.OCR if self.allow_ocr else SuggestedStrategy.HUMAN_REVIEW
        else:
            code = FailureCode.FREEFORM_LAYOUT
            message = "Positioned text does not establish an unambiguous BOM table."
            strategy = SuggestedStrategy.SEMANTIC
        return [
            Diagnostic(
                file=profile.file,
                document_type=profile.document_type,
                code=code,
                message=message,
                suggested_strategy=strategy,
                severity=Severity.ERROR,
            )
        ]


class PdfTableExtractor:
    name = "pdf-table"
    strategy = RouteStrategy.DETERMINISTIC_PDF_TABLE

    def __init__(self, vocabulary: Vocabulary) -> None:
        self.vocabulary = vocabulary

    def supports(self, document: DocumentRef) -> bool:
        return document.document_type is DocumentType.PDF

    def extract(self, document: DocumentRef, profile: ProfileBase) -> ExtractionResult:
        assert isinstance(profile, SpatialProfile)
        records, evidence = positioned_pdf(document, profile, self.vocabulary)
        return ExtractionResult(extractor=self.name, records=records, positioned_evidence=evidence)


class OcrTableExtractor:
    name = "tesseract"
    strategy = RouteStrategy.OCR

    def __init__(self, vocabulary: Vocabulary, language: str) -> None:
        self.vocabulary = vocabulary
        self.language = language
        self.parser_version = f"ocr-table/0.1.0 ({tesseract_version()}, {language})"

    def supports(self, document: DocumentRef) -> bool:
        return document.document_type in SPATIAL_TYPES and document.sha256 is not None

    def extract(self, document: DocumentRef, profile: ProfileBase) -> ExtractionResult:
        assert isinstance(profile, SpatialProfile) and document.sha256 is not None
        pages = [page for page in profile.pages if page.origin is TextOrigin.PDF_TEXT]
        word_count = sum(len(page.words) for page in pages)
        image_numbers = frozenset(
            page.number for page in profile.pages if page.origin is not TextOrigin.PDF_TEXT
        )
        try:
            with closing(
                raster_pages(document.path, document.document_type, document.sha256, image_numbers)
            ) as images:
                for number, image in images:
                    with image:
                        words = recognize(image, self.language)
                    word_count += len(words)
                    if word_count > MAX_WORDS:
                        raise OcrError("OCR result exceeds the document word limit")
                    pages.append(SpatialPage(number=number, origin=TextOrigin.OCR, words=words))
        except (OSError, ValueError, RuntimeError):
            code = FailureCode.OCR_UNAVAILABLE
        else:
            code = FailureCode.OCR_UNCERTAIN
        source = PositionedDocument(document.relative_path, document.sha256, document.document_type)
        records, evidence = analyze_positioned(
            source,
            tuple(sorted(pages, key=lambda page: page.number)),
            self.vocabulary,
            self.parser_version,
        )
        if code is FailureCode.OCR_UNAVAILABLE or not records:
            message = (
                "Local OCR did not complete."
                if code is FailureCode.OCR_UNAVAILABLE
                else "OCR did not establish a complete, sufficiently legible BOM table."
            )
            return ExtractionResult(
                extractor=self.name,
                positioned_evidence=evidence,
                review_required=True,
                diagnostics=(
                    Diagnostic(
                        file=document.relative_path,
                        document_type=document.document_type,
                        code=code,
                        severity=Severity.ERROR,
                        message=message,
                        suggested_strategy=SuggestedStrategy.HUMAN_REVIEW,
                    ),
                ),
            )
        return ExtractionResult(extractor=self.name, records=records, positioned_evidence=evidence)
