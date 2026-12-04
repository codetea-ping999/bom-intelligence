from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from bom_intelligence.models.bom import (
    CostType,
    ExtractionMethod,
    MilestoneType,
    SourceReference,
)
from bom_intelligence.pipeline import default_registry, process_document
from bom_intelligence.pipeline.contracts import DocumentRef
from bom_intelligence.scanner import scan_directory
from bom_intelligence.validator import AssessmentStatus, FindingCode, RoutingPolicy, assess_record
from bom_intelligence.validator.office import verify_office_sources


def test_policy_uses_source_values_and_ignores_model_confidence(fixture_dir: Path) -> None:
    entry = next(e for e in scan_directory(fixture_dir) if e.path == "excel/alias_variation.xlsx")
    result = process_document(fixture_dir, entry, default_registry())
    record = result.records[0]
    reference = DocumentRef(
        path=fixture_dir / entry.path,
        relative_path=entry.path,
        sha256=entry.sha256,
        document_type=entry.document_type,
    )
    verified = verify_office_sources(reference, result.records)
    assert result.assessments[0].status is AssessmentStatus.ACCEPT

    assessed = assess_record(
        record,
        verified_values=verified,
        policy=RoutingPolicy(auto_accept_threshold=1, review_threshold=0.98),
    )
    assert assessed.status is AssessmentStatus.REJECT

    semantic = record.model_copy(
        update={
            "metadata": record.metadata.model_copy(
                update={"method": ExtractionMethod.SEMANTIC, "confidence": 1.0}
            )
        }
    )
    assert (
        assess_record(
            semantic,
            verified_values=verified,
            policy=RoutingPolicy(auto_accept_threshold=0, review_threshold=0),
        ).status
        is AssessmentStatus.REVIEW
    )

    cost = record.costs[0]
    altered = record.model_copy(
        update={"costs": (cost.model_copy(update={"value": Decimal("999999")}),)}
    )
    assessment = assess_record(altered, verified_values=verified)
    assert assessment.status is AssessmentStatus.REJECT
    assert FindingCode.INVALID_NORMALIZATION in {f.code for f in assessment.findings}

    source = cost.source
    assert source is not None
    missing = SourceReference.model_validate({**source.model_dump(), "sheet": "Does not exist"})
    metadata = record.metadata.model_copy(
        update={
            "evidence": tuple(
                item.model_copy(update={"source": missing}) if item.source == source else item
                for item in record.metadata.evidence
            )
        }
    )
    invented = record.model_copy(
        update={"costs": (cost.model_copy(update={"source": missing}),), "metadata": metadata}
    )
    assessment = assess_record(
        invented, verified_values=verify_office_sources(reference, (invented,))
    )
    assert assessment.status is AssessmentStatus.REJECT
    assert FindingCode.UNGROUNDED_VALUE in {f.code for f in assessment.findings}


def test_thresholds_must_be_ordered() -> None:
    with pytest.raises(ValidationError, match="review_threshold"):
        RoutingPolicy(auto_accept_threshold=0.4, review_threshold=0.5)


def test_subtypes_and_units_must_be_grounded_in_source_headers(fixture_dir: Path) -> None:
    entry = next(e for e in scan_directory(fixture_dir) if e.path == "excel/alias_variation.xlsx")
    result = process_document(fixture_dir, entry, default_registry())
    (record,) = (result.records[0],)
    reference = DocumentRef(
        path=fixture_dir / entry.path,
        relative_path=entry.path,
        sha256=entry.sha256,
        document_type=entry.document_type,
    )
    verified = verify_office_sources(reference, result.records)
    assert assess_record(record, verified_values=verified).status is AssessmentStatus.ACCEPT

    changes = (
        (
            "cost_type",
            record.model_copy(
                update={
                    "costs": (record.costs[0].model_copy(update={"cost_type": CostType.PROTOTYPE}),)
                }
            ),
        ),
        (
            "unit_basis",
            record.model_copy(
                update={
                    "costs": (record.costs[0].model_copy(update={"unit_basis": "per thousand"}),)
                }
            ),
        ),
        (
            "milestone_type",
            record.model_copy(
                update={
                    "schedules": (
                        record.schedules[0].model_copy(
                            update={"milestone_type": MilestoneType.PROTOTYPE}
                        ),
                    )
                }
            ),
        ),
    )
    for field, candidate in changes:
        assessment = assess_record(candidate, verified_values=verified)
        assert assessment.status is AssessmentStatus.REJECT
        assert any(
            finding.code is FindingCode.INVALID_NORMALIZATION and finding.field == field
            for finding in assessment.findings
        )
