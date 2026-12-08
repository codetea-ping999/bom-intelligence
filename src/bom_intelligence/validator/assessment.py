"""Evidence-grounded record validation and deterministic review routing.

Confidence is calculated from extraction evidence and validation signals. Provider
self-reported confidence is intentionally not an input to this module.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from bom_intelligence.extractor.normalize import parse_cost, parse_schedule
from bom_intelligence.models.bom import (
    BOMRecord,
    Confidence,
    CostType,
    ExtractionEvidence,
    ExtractionMethod,
    MilestoneType,
    SourceReference,
    TextOrigin,
)
from bom_intelligence.vocabulary import (
    FieldCategory,
    Vocabulary,
    default_vocabulary,
)


class FindingCode(StrEnum):
    MISSING_PROVENANCE = "missing_provenance"
    UNGROUNDED_VALUE = "ungrounded_value"
    NEGATIVE_COST = "negative_cost"
    UNKNOWN_CURRENCY = "unknown_currency"
    AMBIGUOUS_ALTERNATIVES = "ambiguous_alternatives"
    INVALID_NORMALIZATION = "invalid_normalization"
    UNRESOLVED_VALUE = "unresolved_value"
    CONFLICTING_VALUES = "conflicting_values"
    UNCORROBORATED_SEMANTIC = "uncorroborated_semantic"
    OCR_REVIEW_REQUIRED = "ocr_review_required"


class FindingSeverity(StrEnum):
    WARNING = "warning"
    BLOCK = "block"


class AssessmentStatus(StrEnum):
    ACCEPT = "accept"
    REVIEW = "review"
    REJECT = "reject"


class ValidationFinding(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code: FindingCode
    severity: FindingSeverity
    field: str
    message: str


class ConfidenceFactors(BaseModel):
    """Auditable confidence components, each in the range 0..1."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    header_match: Confidence
    candidate_separation: Confidence
    provenance_completeness: Confidence
    extraction_reliability: Confidence
    validator_health: Confidence
    strategy_agreement: Confidence

    @property
    def score(self) -> float:
        # Fixed, documented weights make scoring reproducible. Model confidence
        # is deliberately excluded; semantic extraction receives a conservative
        # reliability prior instead.
        return round(
            0.20 * self.header_match
            + 0.15 * self.candidate_separation
            + 0.25 * self.provenance_completeness
            + 0.15 * self.extraction_reliability
            + 0.15 * self.validator_health
            + 0.10 * self.strategy_agreement,
            4,
        )


class RoutingPolicy(BaseModel):
    """Configurable thresholds; these are defaults, not business truth."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    auto_accept_threshold: Confidence = 0.85
    review_threshold: Confidence = 0.55

    @model_validator(mode="after")
    def _ordered_thresholds(self) -> Self:
        if self.review_threshold > self.auto_accept_threshold:
            raise ValueError("review_threshold must not exceed auto_accept_threshold")
        return self


class RecordAssessment(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    status: AssessmentStatus
    confidence: Confidence
    factors: ConfidenceFactors
    findings: tuple[ValidationFinding, ...] = ()


def _source_is_grounded(
    source: SourceReference | None,
    raw_value: str,
    values: Mapping[SourceReference, object],
) -> bool:
    if source is None:
        return False
    text = source.original_text
    return (
        source in values
        and text is not None
        and text.strip() == raw_value.strip() == str(values[source]).strip()
    )


def _matching_evidence_source(
    field: str, raw_value: str | None, evidence: tuple[ExtractionEvidence, ...]
) -> SourceReference | None:
    if raw_value is None:
        return None
    return next(
        (
            item.source
            for item in evidence
            if item.field == field
            and item.note != "header alias match"
            and item.source.original_text is not None
            and item.source.original_text.strip() == raw_value.strip()
        ),
        None,
    )


def _header_subtype(
    field: str,
    source: SourceReference | None,
    evidence: tuple[ExtractionEvidence, ...],
    verified_values: Mapping[SourceReference, object],
    vocabulary: Vocabulary,
) -> str | None:
    if source is None:
        return None
    try:
        category = FieldCategory(field)
    except ValueError:
        return None
    for item in evidence:
        if (
            item.field != field
            or item.note != "header alias match"
            or item.source not in verified_values
            or not _same_column(item.source, source)
        ):
            continue
        matches = vocabulary.find_keywords(str(verified_values[item.source]))
        if match := next((match for match in matches if match.category is category), None):
            return match.subtype
    return None


def assess_record(
    record: BOMRecord,
    *,
    verified_values: Mapping[SourceReference, object],
    alternative_count: int = 0,
    strategy_agreement: Annotated[float, Field(ge=0, le=1)] | None = None,
    policy: RoutingPolicy | None = None,
    conflicting_fields: Sequence[str] = (),
    vocabulary: Vocabulary | None = None,
) -> RecordAssessment:
    """Validate a candidate and route it using evidence-derived confidence.

    ``metadata.confidence`` is not read here, so a semantic provider cannot
    approve its own output by returning a high score.
    """
    if alternative_count < 0 or (
        strategy_agreement is not None and not 0 <= strategy_agreement <= 1
    ):
        raise ValueError("invalid alternative count or strategy agreement")
    policy = policy or RoutingPolicy()
    vocabulary = vocabulary or default_vocabulary()
    findings: list[ValidationFinding] = []
    evidence = record.metadata.evidence
    expected_values: list[tuple[str, SourceReference | None, str]] = [
        ("part_number", record.part.source, record.part.part_number)
    ]
    expected_values.extend(
        (field, _matching_evidence_source(field, value, evidence), value)
        for field, value in (
            ("part_name", record.part.part_name),
            ("supplier", record.part.supplier),
            ("category", record.part.category),
        )
        if value is not None
    )
    expected_values.extend(("cost", cost.source, cost.original_text) for cost in record.costs)
    expected_values.extend(
        ("schedule", schedule.source, schedule.original_text) for schedule in record.schedules
    )

    grounded = 0
    for field, source, raw_value in expected_values:
        if source is None:
            findings.append(
                ValidationFinding(
                    code=FindingCode.MISSING_PROVENANCE,
                    severity=FindingSeverity.BLOCK,
                    field=field,
                    message="The extracted value has no source location.",
                )
            )
        elif any(
            item.source == source and item.field == field and item.note != "header alias match"
            for item in evidence
        ) and _source_is_grounded(source, raw_value, verified_values):
            grounded += 1
        else:
            findings.append(
                ValidationFinding(
                    code=FindingCode.UNGROUNDED_VALUE,
                    severity=FindingSeverity.BLOCK,
                    field=field,
                    message="The value does not match cited source evidence.",
                )
            )

    def add(code: FindingCode, field: str, message: str, *, block: bool = False) -> None:
        severity = FindingSeverity.BLOCK if block else FindingSeverity.WARNING
        findings.append(
            ValidationFinding(code=code, severity=severity, field=field, message=message)
        )

    for cost in record.costs:
        if cost.value is None:
            add(FindingCode.UNRESOLVED_VALUE, "cost", "The cost has no normalized numeric value.")
        if cost.source is not None and cost.source in verified_values:
            assert cost.source is not None
            headers = [
                str(verified_values[item.source])
                for item in evidence
                if item.field == "cost"
                and item.note == "header alias match"
                and item.source in verified_values
                and _same_column(item.source, cost.source)
            ]
            value, currency, _ = parse_cost(verified_values[cost.source], " ".join(headers))
            if (value, currency) != (cost.value, cost.currency):
                add(
                    FindingCode.INVALID_NORMALIZATION,
                    "cost",
                    "The normalized cost or currency does not match the source.",
                    block=True,
                )
            subtype = _header_subtype("cost", cost.source, evidence, verified_values, vocabulary)
            try:
                expected_type = CostType(subtype or "unknown")
            except ValueError:
                expected_type = CostType.UNKNOWN
            if cost.cost_type is not expected_type:
                add(
                    FindingCode.INVALID_NORMALIZATION,
                    "cost_type",
                    "The cost type does not match the source header.",
                    block=True,
                )
            if cost.unit_basis is not None:
                basis = unicodedata.normalize("NFKC", cost.unit_basis).strip()
                meaningful_tokens = (
                    token.casefold()
                    for token in basis.split()
                    if token.casefold() not in {"per", "by", "in", "of", "at"}
                )
                has_unit_token = any(
                    any(char.isalpha() for char in token) for token in meaningful_tokens
                )
                basis_pattern = re.compile(
                    r"(?<!\w)" + r"\s+".join(re.escape(part) for part in basis.split()) + r"(?!\w)",
                    re.IGNORECASE,
                )
                unit_sources = [verified_values[cost.source]]
                unit_sources.extend(
                    verified_values[item.source]
                    for item in evidence
                    if item.field == "cost"
                    and item.note == "header alias match"
                    and item.source in verified_values
                    and _same_column(item.source, cost.source)
                )
                if (
                    not basis
                    or not has_unit_token
                    or not any(
                        basis_pattern.search(unicodedata.normalize("NFKC", str(text)))
                        for text in unit_sources
                    )
                ):
                    add(
                        FindingCode.INVALID_NORMALIZATION,
                        "unit_basis",
                        "The cost unit basis is not present in source evidence.",
                        block=True,
                    )
        if cost.value is not None and cost.value < 0:
            findings.append(
                ValidationFinding(
                    code=FindingCode.NEGATIVE_COST,
                    severity=FindingSeverity.WARNING,
                    field="cost",
                    message="Negative cost requires human review.",
                )
            )
        if cost.value is not None and cost.currency is None:
            findings.append(
                ValidationFinding(
                    code=FindingCode.UNKNOWN_CURRENCY,
                    severity=FindingSeverity.WARNING,
                    field="currency",
                    message="A normalized cost has no unambiguous currency.",
                )
            )

    for schedule in record.schedules:
        if schedule.date is None and schedule.range_start is None:
            add(FindingCode.UNRESOLVED_VALUE, "schedule", "The schedule has no normalized date.")
        if schedule.source is not None and schedule.source in verified_values:
            assert schedule.source is not None
            date, date_range, _ = parse_schedule(verified_values[schedule.source])
            if (date, *(date_range or (None, None))) != (
                schedule.date,
                schedule.range_start,
                schedule.range_end,
            ):
                add(
                    FindingCode.INVALID_NORMALIZATION,
                    "schedule",
                    "The normalized schedule does not match the source.",
                    block=True,
                )
            subtype = _header_subtype(
                "schedule", schedule.source, evidence, verified_values, vocabulary
            )
            try:
                expected_milestone = MilestoneType(subtype or "unknown")
            except ValueError:
                expected_milestone = MilestoneType.UNKNOWN
            if schedule.milestone_type is not expected_milestone:
                add(
                    FindingCode.INVALID_NORMALIZATION,
                    "milestone_type",
                    "The milestone type does not match the source header.",
                    block=True,
                )
    for field in conflicting_fields:
        add(FindingCode.CONFLICTING_VALUES, field, "The same part has incompatible values.")
    if record.metadata.method is ExtractionMethod.SEMANTIC and strategy_agreement != 1.0:
        add(
            FindingCode.UNCORROBORATED_SEMANTIC,
            "mapping",
            "Semantic extraction requires independent corroboration for automatic acceptance.",
        )

    if record.metadata.method is ExtractionMethod.OCR or any(
        item.source.text_origin is TextOrigin.OCR for item in evidence
    ):
        add(FindingCode.OCR_REVIEW_REQUIRED, "text", "OCR values require human confirmation.")

    if alternative_count:
        findings.append(
            ValidationFinding(
                code=FindingCode.AMBIGUOUS_ALTERNATIVES,
                severity=FindingSeverity.WARNING,
                field="mapping",
                message=f"{alternative_count} competing mapping candidate(s) remain.",
            )
        )

    total = len(expected_values)
    provenance = grounded / total if total else 0.0
    warning_count = sum(f.severity is FindingSeverity.WARNING for f in findings)
    block_count = sum(f.severity is FindingSeverity.BLOCK for f in findings)
    factors = ConfidenceFactors(
        header_match=(
            1.0
            if any(
                item.note == "header alias match"
                and item.source in verified_values
                and item.source.original_text == str(verified_values[item.source]).strip()
                for item in evidence
            )
            else 0.6
        ),
        candidate_separation=1.0 / (1.0 + alternative_count),
        provenance_completeness=provenance,
        extraction_reliability={
            ExtractionMethod.DETERMINISTIC: 0.95,
            ExtractionMethod.SEMANTIC: 0.65,
            ExtractionMethod.OCR: 0.50,
            ExtractionMethod.HUMAN: 0.80,
        }[record.metadata.method],
        validator_health=max(0.0, 1.0 - 0.2 * warning_count - 0.5 * block_count),
        strategy_agreement=0.5 if strategy_agreement is None else strategy_agreement,
    )
    score = factors.score
    if block_count or score < policy.review_threshold:
        status = AssessmentStatus.REJECT
    elif not warning_count and score >= policy.auto_accept_threshold:
        status = AssessmentStatus.ACCEPT
    else:
        status = AssessmentStatus.REVIEW
    return RecordAssessment(
        status=status,
        confidence=score,
        factors=factors,
        findings=tuple(findings),
    )


def _same_column(header: SourceReference, value: SourceReference) -> bool:
    if header.bbox is not None and value.bbox is not None:
        return (
            header.page == value.page
            and header.text_origin is value.text_origin
            and abs(header.bbox.left - value.bbox.left) <= 0.025
        )
    if header.sheet is not None and header.sheet == value.sheet:
        return bool(
            header.cell_range
            and value.cell_range
            and header.cell_range.rstrip("0123456789") == value.cell_range.rstrip("0123456789")
        )
    return bool(
        header.slide == value.slide
        and header.shape_id == value.shape_id
        and header.table_cell
        and value.table_cell
        and header.table_cell.partition("C")[2] == value.table_cell.partition("C")[2]
    )


def assess_records(
    records: Sequence[BOMRecord],
    verified_values: Mapping[SourceReference, object],
    policy: RoutingPolicy | None = None,
    vocabulary: Vocabulary | None = None,
) -> tuple[RecordAssessment, ...]:
    """Check conflicts within one source document and keep assessments in record order."""
    by_part: dict[str, dict[tuple[str, ...], set[object]]] = defaultdict(lambda: defaultdict(set))
    for record in records:
        values = by_part[record.part.part_number]
        for field in ("part_name", "supplier", "category"):
            if value := getattr(record.part, field):
                values[(field,)].add(value)
        for cost in record.costs:
            if cost.value is not None:
                values[("cost", cost.cost_type)].add((cost.value, cost.currency, cost.unit_basis))
        for schedule in record.schedules:
            if schedule.date or schedule.range_start:
                values[("schedule", schedule.milestone_type)].add(
                    (schedule.date, schedule.range_start, schedule.range_end)
                )

    return tuple(
        assess_record(
            record,
            verified_values=verified_values,
            policy=policy,
            vocabulary=vocabulary,
            conflicting_fields=sorted(
                {
                    key[0]
                    for key, values in by_part[record.part.part_number].items()
                    if len(values) > 1
                }
            ),
        )
        for record in records
    )
