from pathlib import Path

import pytest

from bom_intelligence.evaluation.harness import load_gold, location_label
from bom_intelligence.evaluation.semantic import (
    SemanticCase,
    evaluate_semantic,
    load_semantic_cases,
)
from bom_intelligence.extractor.semantic import (
    ProviderIdentity,
    SemanticCandidate,
    SemanticRequest,
    SemanticResponse,
)
from bom_intelligence.vocabulary import FieldCategory

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="module")
def cases() -> list[SemanticCase]:
    return load_semantic_cases(FIXTURES / "semantic" / "cases.json")


class ControlledProvider:
    identity = ProviderIdentity(provider="offline", model="test")

    def __init__(self) -> None:
        self.labels: list[str | None] = []

    def extract(self, request: SemanticRequest) -> SemanticResponse:
        label = request.evidence[0].source.original_text
        self.labels.append(label)
        evidence = request.evidence
        if label == "Prototype" and len(evidence) > 1:
            candidate = SemanticCandidate(
                field=FieldCategory.COST, subtype="prototype", confidence=0.9, evidence=evidence
            )
        elif label == "Production":
            # Right mapping, incomplete provenance: the parent "Cost" header is essential.
            candidate = SemanticCandidate(
                field=FieldCategory.COST,
                subtype="production",
                confidence=0.9,
                evidence=evidence[:1],
            )
        elif label == "Qty":
            # Deliberate false positive.
            candidate = SemanticCandidate(
                field=FieldCategory.COST, subtype="unknown", confidence=0.5, evidence=evidence
            )
        elif label == "Revision 3":
            raise TimeoutError
        else:
            return SemanticResponse()
        return SemanticResponse(selected=candidate)


def test_reads_corpus_and_agrees_with_phase_two_gold(cases: list[SemanticCase]) -> None:
    gold = {doc.path: doc for doc in load_gold(FIXTURES / "gold")}
    assert all(case.request.evidence[0].source.filename in gold for case in cases)
    reference = gold["excel/alias_variation.xlsx"].records[0]
    for case, category, subtype in [
        (cases[1], "cost", reference.cost_type),
        (cases[2], "schedule", reference.milestone_type),
    ]:
        assert (case.field, case.subtype) == (category, subtype)
        assert location_label(case.request.evidence[1].source) == reference.provenance[category]
    assert cases[0].request.evidence[1].source.original_text == (
        gold["excel/clean_table.xlsx"].records[0].part_number
    )
    assert cases[3].request.evidence[0].source.original_text == "Prototype"
    assert cases[3].request.evidence[1].source.original_text == "Cost"
    assert cases[5].request.evidence[0].source.original_text == "納期: 2027/06/30"


def test_metrics_distinguish_abstention_bad_citation_and_failure(cases: list[SemanticCase]) -> None:
    provider = ControlledProvider()
    report = evaluate_semantic(cases, provider)
    assert report["cases"] == 10
    assert report["provider_calls"] == len(provider.labels) == 7
    assert not {"Part No", "量産単価(円)", "納期"}.intersection(provider.labels)
    assert report["provider_errors"] == 1
    assert report["deterministic"]["field_mapping_accuracy"] == {
        "numerator": 3,
        "denominator": 6,
        "rate": 0.5,
    }
    assisted = report["assisted"]
    assert assisted["field_mapping_accuracy"] == {"numerator": 5, "denominator": 6, "rate": 0.8333}
    assert assisted["false_positive_rate"] == {"numerator": 1, "denominator": 4, "rate": 0.25}
    assert assisted["abstention_precision"] == {"numerator": 2, "denominator": 3, "rate": 0.6667}
    assert assisted["abstention_recall"] == {"numerator": 2, "denominator": 4, "rate": 0.5}
    assert assisted["provenance_correctness"] == {"numerator": 4, "denominator": 6, "rate": 0.6667}
    errors = [row["provider_error"] for row in report["details"] if row["provider_error"]]
    assert errors == ["timeout"]


def test_metrics_with_no_negative_cases(cases: list[SemanticCase]) -> None:
    report = evaluate_semantic(cases[:1], ControlledProvider())
    assert report["provider_calls"] == 0
    assert report["assisted"]["false_positive_rate"] == {
        "numerator": 0,
        "denominator": 0,
        "rate": None,
    }
