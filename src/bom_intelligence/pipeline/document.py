"""Profile, route, extract, and validate a single source document."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from bom_intelligence.analyzer.diagnose import diagnose_unsupported
from bom_intelligence.models.bom import (
    BOMRecord,
    ExtractionEvidence,
    ExtractionMethod,
    SourceReference,
)
from bom_intelligence.models.conversion import ConversionCheck
from bom_intelligence.models.diagnostics import Diagnostic, FailureCode, Severity, SuggestedStrategy
from bom_intelligence.models.document import DocumentType
from bom_intelligence.pipeline.contracts import (
    AdapterRegistry,
    DocumentRef,
    RouteStrategy,
    StrategyDecision,
)
from bom_intelligence.pipeline.router import route
from bom_intelligence.profiler.common import ProfileBase
from bom_intelligence.profiler.spatial import SpatialProfile
from bom_intelligence.scanner.inventory import InventoryEntry
from bom_intelligence.validator import RecordAssessment, RoutingPolicy, assess_records
from bom_intelligence.validator.office import verify_office_sources
from bom_intelligence.validator.spatial import verify_positioned_sources


class DocumentResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    document_type: DocumentType
    sha256: str | None
    size_bytes: int | None
    duplicate_group: str | None
    profiler: str | None
    profile_kind: str | None
    layout_hint: str | None
    profile_stats: dict[str, int | float]
    diagnostics: tuple[Diagnostic, ...]
    decision: StrategyDecision
    extractor: str | None = None
    extraction_notes: tuple[str, ...] = ()
    records: tuple[BOMRecord, ...] = ()
    assessments: tuple[RecordAssessment, ...] = ()
    conversion: ConversionCheck | None = None
    positioned_evidence: tuple[ExtractionEvidence, ...] = ()

    @property
    def extraction_succeeded(self) -> bool:
        return bool(self.records)


def _internal_error(entry: InventoryEntry, exc: Exception) -> Diagnostic:
    return Diagnostic(
        file=entry.path,
        document_type=entry.document_type,
        code=FailureCode.UNKNOWN,
        severity=Severity.ERROR,
        message=f"internal error: {type(exc).__name__}",
        suggested_strategy=SuggestedStrategy.HUMAN_REVIEW,
    )


def process_document(
    root: Path,
    entry: InventoryEntry,
    registry: AdapterRegistry,
    *,
    policy: RoutingPolicy | None = None,
    on_stage: Callable[[str], None] | None = None,
    conversion: ConversionCheck | None = None,
) -> DocumentResult:
    ref = DocumentRef(
        path=root / entry.path,
        relative_path=entry.path,
        sha256=entry.sha256,
        document_type=entry.document_type,
    )
    base = {
        "path": entry.path,
        "document_type": entry.document_type,
        "sha256": entry.sha256,
        "size_bytes": entry.size_bytes,
        "duplicate_group": entry.duplicate_group,
        "conversion": conversion,
    }
    if conversion is not None and conversion.issues:
        diagnostic = Diagnostic(
            file=entry.path,
            document_type=entry.document_type,
            code=FailureCode.LEGACY_CONVERSION_UNVERIFIED,
            severity=Severity.ERROR,
            message="Legacy conversion could not be verified: "
            + ", ".join(issue.value for issue in conversion.issues),
            suggested_strategy=SuggestedStrategy.HUMAN_REVIEW,
        )
        return DocumentResult(
            **base,
            profiler=None,
            profile_kind=None,
            layout_hint=None,
            profile_stats={},
            diagnostics=(diagnostic,),
            decision=StrategyDecision(
                strategy=RouteStrategy.HUMAN_REVIEW,
                reasons=(diagnostic.code,),
                explanation=diagnostic.message,
            ),
        )
    if entry.error is not None:
        diag = Diagnostic(
            file=entry.path,
            document_type=entry.document_type,
            code=FailureCode.UNREADABLE_FILE,
            severity=Severity.ERROR,
            message=f"{entry.error.code}: {entry.error.message}",
            suggested_strategy=SuggestedStrategy.UNSUPPORTED,
        )
        return DocumentResult(
            **base,
            profiler=None,
            profile_kind=None,
            layout_hint=None,
            profile_stats={},
            diagnostics=(diag,),
            decision=StrategyDecision(
                strategy=RouteStrategy.UNSUPPORTED,
                reasons=(FailureCode.UNREADABLE_FILE,),
                explanation="File could not be read during scan.",
            ),
        )

    profiler = None
    profile: ProfileBase | None = None
    try:
        if on_stage is not None:
            on_stage("profile")
        profiler = registry.profiler_for(ref)
        if profiler is None:
            diagnostics = diagnose_unsupported(entry.path, entry.document_type)
        else:
            profile = profiler.profile(ref)
            diagnostics = profiler.diagnose(profile)
    except Exception as exc:  # keep the batch going
        diagnostics = [_internal_error(entry, exc)]
    if on_stage is not None:
        on_stage("route")
    decision = route(entry.document_type, profile, diagnostics)

    extractor_name: str | None = None
    notes: tuple[str, ...] = ()
    records: tuple[BOMRecord, ...] = ()
    assessments: tuple[RecordAssessment, ...] = ()
    positioned_evidence: tuple[ExtractionEvidence, ...] = ()
    try:
        extractor = registry.extractor_for(ref, decision.strategy)
        if extractor is not None and profile is not None:
            if on_stage is not None:
                on_stage("extract")
            extractor_name = extractor.name
            result = extractor.extract(ref, profile)
            records, notes = result.records, result.notes
            positioned_evidence = result.positioned_evidence
            known = set(diagnostics)
            diagnostics = list(diagnostics) + [d for d in result.diagnostics if d not in known]
            if records and any(r.metadata.method is ExtractionMethod.OCR for r in records):
                diagnostics = [
                    d.model_copy(update={"severity": Severity.INFO})
                    if d.code in {FailureCode.IMAGE_ONLY, FailureCode.MIXED_TEXT_IMAGE}
                    else d
                    for d in diagnostics
                ]
            if result.review_required:
                decision = StrategyDecision(
                    strategy=RouteStrategy.HUMAN_REVIEW,
                    reasons=tuple(dict.fromkeys(diagnostic.code for diagnostic in diagnostics)),
                    explanation="Positioned evidence requires human review.",
                )
    except Exception as exc:  # keep the batch going
        diagnostics = [*diagnostics, _internal_error(entry, exc)]
        notes = ("extractor crashed",)
    if records:
        if on_stage is not None:
            on_stage("validate")
        verified: dict[SourceReference, object]
        try:
            if isinstance(profile, SpatialProfile):
                verified = verify_positioned_sources(ref, profile, positioned_evidence)
            else:
                verified = verify_office_sources(ref, records)
        except Exception as exc:  # results remain available for audit if a reread fails
            diagnostics = [*diagnostics, _internal_error(entry, exc)]
            verified = {}
        assessments = assess_records(records, verified, policy, registry.vocabulary)
        if conversion is not None and entry.path == conversion.record.converted_path:
            records = tuple(
                record.model_copy(
                    update={
                        "metadata": record.metadata.model_copy(
                            update={"conversion": conversion.record}
                        )
                    }
                )
                for record in records
            )
    if conversion is not None:
        linked_path = (
            conversion.record.converted_path
            if entry.path == conversion.record.original_path
            else conversion.record.original_path
        )
        notes += (f"Verified conversion pair: {linked_path}",)
    if (
        not positioned_evidence
        and isinstance(profile, SpatialProfile)
        and entry.sha256 is not None
        and profile.sha256 == entry.sha256
    ):
        positioned_evidence = tuple(
            ExtractionEvidence(
                field="positioned_text",
                source=SourceReference(
                    filename=entry.path,
                    file_sha256=entry.sha256,
                    document_type=entry.document_type,
                    page=page.number,
                    text_origin=page.origin,
                    bbox=word.bbox,
                    original_text=word.text,
                ),
            )
            for page in profile.pages
            for word in page.words
        )

    return DocumentResult(
        **base,
        profiler=None if profiler is None else profiler.name,
        profile_kind=None if profile is None else profile.kind,
        layout_hint=None if profile is None else profile.layout_hint,
        profile_stats={} if profile is None else profile.stats(),
        diagnostics=tuple(diagnostics),
        decision=decision,
        extractor=extractor_name,
        extraction_notes=notes,
        records=records,
        assessments=assessments,
        positioned_evidence=positioned_evidence,
    )
