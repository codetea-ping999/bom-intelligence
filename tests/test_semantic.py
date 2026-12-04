from decimal import Decimal

import pytest

from bom_intelligence.extractor.semantic import (
    ProviderFailureCode,
    ProviderIdentity,
    SemanticCandidate,
    SemanticExtractionError,
    SemanticExtractionResult,
    SemanticRequest,
    SemanticResponse,
    SemanticUsage,
    extract_semantic,
)
from bom_intelligence.models.bom import ExtractionEvidence, SourceReference
from bom_intelligence.models.document import DocumentType
from bom_intelligence.vocabulary import FieldCategory


class FakeExtractor:
    identity = ProviderIdentity(provider="local", model="fixture-v1")

    def __init__(self, response: SemanticResponse | Exception) -> None:
        self.response = response

    def extract(self, request: SemanticRequest) -> SemanticResponse:
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


@pytest.fixture
def request_data() -> SemanticRequest:
    source = SourceReference(
        filename="sample.xlsx",
        file_sha256="a" * 64,
        document_type=DocumentType.XLSX,
        sheet="BOM",
        cell_range="D1",
        original_text="Estimated price",
    )
    return SemanticRequest(
        request_id="sample-row-1", evidence=(ExtractionEvidence(field="header", source=source),)
    )


def test_success_records_provenance_and_usage(request_data: SemanticRequest) -> None:
    selected = SemanticCandidate(
        field=FieldCategory.COST, subtype="estimate", confidence=0.8, evidence=request_data.evidence
    )
    alternative = selected.model_copy(update={"subtype": "production", "confidence": 0.2})
    response = SemanticResponse(
        selected=selected,
        alternatives=(alternative,),
        warnings=("Ambiguous subtype",),
        usage=SemanticUsage(
            input_tokens=20, output_tokens=7, latency_ms=40, cost_usd=Decimal("0.01")
        ),
    )
    provider = FakeExtractor(response)
    result = extract_semantic(provider, request_data)
    assert result.request_id == request_data.request_id
    assert result.identity == provider.identity
    assert result.response == response
    assert SemanticExtractionResult.model_validate_json(result.model_dump_json()) == result
    assert extract_semantic(provider, request_data) == result


def test_abstention_needs_no_usage_estimate(request_data: SemanticRequest) -> None:
    response = SemanticResponse(warnings=("Insufficient evidence",))
    assert extract_semantic(FakeExtractor(response), request_data).response == response


@pytest.mark.parametrize("slot", ["selected", "alternatives"])
def test_rejects_evidence_outside_request(request_data: SemanticRequest, slot: str) -> None:
    altered = request_data.evidence[0].model_copy(update={"field": "unexpected"})
    candidate = SemanticCandidate(field=FieldCategory.COST, confidence=0.7, evidence=(altered,))
    response = (
        SemanticResponse(selected=candidate)
        if slot == "selected"
        else SemanticResponse(alternatives=(candidate,))
    )
    with pytest.raises(SemanticExtractionError) as caught:
        extract_semantic(FakeExtractor(response), request_data)
    assert caught.value.code is ProviderFailureCode.INVALID_RESPONSE


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (TimeoutError(), ProviderFailureCode.TIMEOUT),
        (ConnectionError(), ProviderFailureCode.UNAVAILABLE),
        (RuntimeError("SDK error"), ProviderFailureCode.PROVIDER_ERROR),
    ],
)
def test_normalizes_adapter_failures(
    request_data: SemanticRequest, failure: Exception, code: ProviderFailureCode
) -> None:
    with pytest.raises(SemanticExtractionError) as caught:
        extract_semantic(FakeExtractor(failure), request_data)
    assert caught.value.code is code
    assert caught.value.request_id == request_data.request_id
    assert caught.value.identity == FakeExtractor.identity
    assert caught.value.__cause__ is failure


def test_rejects_malformed_provider_output(request_data: SemanticRequest) -> None:
    class InvalidResponseExtractor:
        identity = FakeExtractor.identity

        def extract(self, request: SemanticRequest) -> SemanticResponse:
            return SemanticResponse.model_validate({"selected": {"field": "made_up"}})

    with pytest.raises(SemanticExtractionError) as caught:
        extract_semantic(InvalidResponseExtractor(), request_data)
    assert caught.value.code is ProviderFailureCode.INVALID_RESPONSE
