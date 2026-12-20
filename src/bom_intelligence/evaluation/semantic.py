"""Field-level benchmark on the synthetic Office corpus used by the extraction gold suite.

Score the selected field and subtype together. The expected assignments are independent
annotations. The model sees the original label and supporting cells or shapes only.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import BaseModel, ConfigDict, TypeAdapter

from bom_intelligence.evaluation.harness import location_label
from bom_intelligence.extractor.evidence import read_sources
from bom_intelligence.extractor.mapping import deterministic_response
from bom_intelligence.extractor.semantic import (
    SemanticCandidate,
    SemanticExtractionError,
    SemanticExtractor,
    SemanticRequest,
    extract_semantic,
)
from bom_intelligence.models.bom import ExtractionEvidence
from bom_intelligence.synthetic import FIXTURES, build_fixtures
from bom_intelligence.vocabulary import FieldCategory


class _Annotation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    document: str
    locations: list[str]
    roles: list[str]
    field: FieldCategory | None = None
    subtype: str | None = None
    required: list[str] = []


@dataclass(frozen=True)
class SemanticCase:
    request: SemanticRequest
    field: FieldCategory | None
    subtype: str | None
    required: frozenset[str]
    required_evidence: tuple[ExtractionEvidence, ...] = ()
    provenance_known: bool = True
    match_subtype: bool = True


def load_semantic_cases(suite: Path) -> list[SemanticCase]:
    annotations = TypeAdapter(list[_Annotation]).validate_json(suite.read_bytes())
    if not annotations or len({a.id for a in annotations}) != len(annotations):
        raise ValueError("expected a nonempty suite with unique case IDs")
    by_document: dict[str, set[str]] = {}
    for a in annotations:
        if a.document not in FIXTURES or not a.document.endswith((".xlsx", ".pptx")):
            raise ValueError(f"unknown synthetic Office fixture: {a.document}")
        if not a.roles or a.roles[0] != "label" or len(a.locations) != len(a.roles):
            raise ValueError(f"missing label or mismatched locations and roles: {a.id}")
        if (a.field is None and (a.subtype or a.required)) or (
            a.field is not None and (not a.required or not set(a.required) <= set(a.locations))
        ):
            raise ValueError(f"inconsistent gold annotation: {a.id}")
        by_document.setdefault(a.document, set()).update(a.locations)

    with TemporaryDirectory() as directory:
        root = Path(directory)
        build_fixtures(root, list(by_document))
        sources = {
            name: read_sources(root / name, name, locations)
            for name, locations in by_document.items()
        }
    return [
        SemanticCase(
            request=SemanticRequest(
                request_id=a.id,
                evidence=tuple(
                    ExtractionEvidence(field=role, source=sources[a.document][loc])
                    for loc, role in zip(a.locations, a.roles, strict=True)
                ),
            ),
            field=a.field,
            subtype=a.subtype,
            required=frozenset(a.required),
        )
        for a in annotations
    ]


def _metric(numerator: int, denominator: int) -> dict[str, int | float | None]:
    return {
        "numerator": numerator,
        "denominator": denominator,
        "rate": round(numerator / denominator, 4) if denominator else None,
    }


@dataclass
class _Scores:
    positives: int = 0
    negatives: int = 0
    correct: int = 0
    false_positives: int = 0
    abstentions: int = 0
    correct_abstentions: int = 0
    provenance_correct: int = 0
    provenance_predictions: int = 0

    def observe(self, case: SemanticCase, choice: SemanticCandidate | None, failed: bool) -> None:
        self.positives += case.field is not None
        self.negatives += case.field is None
        if failed:
            return
        if choice is None:
            self.abstentions += 1
            self.correct_abstentions += case.field is None
            return
        self.false_positives += case.field is None
        self.correct += choice.field == case.field and (
            not case.match_subtype or choice.subtype == case.subtype
        )
        if case.provenance_known:
            self.provenance_predictions += 1
            if case.required_evidence:
                self.provenance_correct += all(
                    item in choice.evidence for item in case.required_evidence
                )
            else:
                citations = {location_label(item.source) for item in choice.evidence}
                self.provenance_correct += bool(case.required) and case.required.issubset(citations)

    def metrics(self) -> dict[str, object]:
        """Use gold positives for accuracy, gold negatives for FPR and abstention recall."""
        return {
            "field_mapping_accuracy": _metric(self.correct, self.positives),
            "false_positive_rate": _metric(self.false_positives, self.negatives),
            "abstention_precision": _metric(self.correct_abstentions, self.abstentions),
            "abstention_recall": _metric(self.correct_abstentions, self.negatives),
            "provenance_correctness": _metric(self.provenance_correct, self.provenance_predictions),
        }


def _prediction(
    choice: SemanticCandidate | None, *, include_locations: bool
) -> dict[str, object] | None:
    if choice is None:
        return None
    prediction: dict[str, object] = {
        "field": choice.field.value,
        "subtype": choice.subtype,
    }
    if include_locations:
        prediction["cited"] = [location_label(e.source) for e in choice.evidence]
    return prediction


def evaluate_semantic(
    cases: Sequence[SemanticCase], extractor: SemanticExtractor, *, include_locations: bool = True
) -> dict[str, object]:
    """Compare exact header matching with escalation. Count provider errors independently."""
    baseline, assisted = _Scores(), _Scores()
    details: list[dict[str, object]] = []
    calls = errors = 0
    for case in cases:
        rule = deterministic_response(case.request)
        initial = rule.selected if rule else None
        selected = initial
        error = None
        if rule is None:
            calls += 1
            try:
                selected = extract_semantic(extractor, case.request).response.selected
            except SemanticExtractionError as exc:
                error = exc.code.value
                errors += 1
        baseline.observe(case, initial, False)
        assisted.observe(case, selected, error is not None)
        detail: dict[str, object] = {
            "id": case.request.request_id,
            "expected_field": case.field,
            "expected_subtype": case.subtype,
            "deterministic": _prediction(initial, include_locations=include_locations),
            "assisted": _prediction(selected, include_locations=include_locations),
            "provider_error": error,
        }
        if include_locations:
            detail.update(
                document=case.request.evidence[0].source.filename,
                required_citations=sorted(case.required),
            )
        else:
            detail["subtype_scored"] = case.field is not None and case.match_subtype
            detail["provenance_scored"] = case.provenance_known
        details.append(detail)
    return {
        "cases": len(cases),
        "provider": extractor.identity.model_dump(mode="json"),
        "metric_definitions": {
            "field_mapping_accuracy": (
                "Correct field and any required subtype selections / gold positive cases"
            ),
            "false_positive_rate": "Selections on gold negative cases / gold negative cases",
            "abstention_precision": "Correct abstentions / all explicit abstentions",
            "abstention_recall": "Correct abstentions / gold negative cases",
            "provenance_correctness": (
                "Selections citing every required source / selections with provenance scored"
            ),
        },
        "provider_calls": calls,
        "provider_errors": errors,
        "deterministic": baseline.metrics(),
        "assisted": assisted.metrics(),
        "details": details,
    }
