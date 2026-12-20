"""Provider-neutral contract for mapping one ambiguous BOM field from compact evidence."""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Protocol

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, ValidationError

from bom_intelligence.models.bom import Confidence, ExtractionEvidence, NonEmptyStr
from bom_intelligence.vocabulary import FieldCategory


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


Evidence = Annotated[tuple[ExtractionEvidence, ...], Field(min_length=1)]


class SemanticRequest(_Model):
    """A caller-supplied correlation ID and the evidence for one ambiguous field."""

    request_id: NonEmptyStr
    evidence: Evidence


class ProviderIdentity(_Model):
    provider: NonEmptyStr
    model: NonEmptyStr


class SemanticCandidate(_Model):
    field: FieldCategory
    subtype: NonEmptyStr | None = None
    confidence: Confidence
    evidence: Evidence


class SemanticUsage(_Model):
    input_tokens: NonNegativeInt | None = None
    output_tokens: NonNegativeInt | None = None
    latency_ms: NonNegativeInt | None = None
    cost_usd: Annotated[Decimal, Field(ge=0, allow_inf_nan=False)] | None = None


class SemanticResponse(_Model):
    """A provider may abstain while returning alternatives and warnings."""

    selected: SemanticCandidate | None = None
    alternatives: tuple[SemanticCandidate, ...] = ()
    warnings: tuple[str, ...] = ()
    usage: SemanticUsage | None = None


class SemanticExtractionResult(_Model):
    request_id: NonEmptyStr
    identity: ProviderIdentity
    response: SemanticResponse


class SemanticExtractor(Protocol):
    @property
    def identity(self) -> ProviderIdentity: ...

    def extract(self, request: SemanticRequest) -> SemanticResponse: ...


class ProviderFailureCode(StrEnum):
    TIMEOUT = "timeout"
    UNAVAILABLE = "unavailable"
    INVALID_RESPONSE = "invalid_response"
    PROVIDER_ERROR = "provider_error"


class InvalidSemanticResponse(ValueError):
    """An adapter returned a syntactically valid but unsupported mapping."""


class SemanticExtractionError(Exception):
    def __init__(
        self, code: ProviderFailureCode, request_id: str, identity: ProviderIdentity
    ) -> None:
        self.code = code
        self.request_id = request_id
        self.identity = identity
        super().__init__(f"{identity.provider}/{identity.model} ({request_id}): {code.value}")


def extract_semantic(
    extractor: SemanticExtractor, request: SemanticRequest
) -> SemanticExtractionResult:
    """Record the request and model, validate cited evidence and normalize adapter failures."""
    identity = extractor.identity
    try:
        response = SemanticResponse.model_validate(extractor.extract(request))
    except TimeoutError as exc:
        raise SemanticExtractionError(
            ProviderFailureCode.TIMEOUT, request.request_id, identity
        ) from exc
    except ConnectionError as exc:
        raise SemanticExtractionError(
            ProviderFailureCode.UNAVAILABLE, request.request_id, identity
        ) from exc
    except (ValidationError, InvalidSemanticResponse) as exc:
        raise SemanticExtractionError(
            ProviderFailureCode.INVALID_RESPONSE, request.request_id, identity
        ) from exc
    except Exception as exc:
        raise SemanticExtractionError(
            ProviderFailureCode.PROVIDER_ERROR, request.request_id, identity
        ) from exc

    candidates = response.alternatives
    if response.selected is not None:
        candidates = (response.selected, *candidates)
    for candidate in candidates:
        if any(item not in request.evidence for item in candidate.evidence):
            raise SemanticExtractionError(
                ProviderFailureCode.INVALID_RESPONSE, request.request_id, identity
            )
    return SemanticExtractionResult(
        request_id=request.request_id, identity=identity, response=response
    )
