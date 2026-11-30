"""Resolve known headers first; expose semantic mappings as reviewable suggestions."""

from bom_intelligence.extractor.semantic import (
    ProviderIdentity,
    SemanticCandidate,
    SemanticExtractionResult,
    SemanticExtractor,
    SemanticRequest,
    SemanticResponse,
    extract_semantic,
)
from bom_intelligence.vocabulary import Vocabulary, default_vocabulary, normalize_label


def deterministic_candidate(
    request: SemanticRequest, vocabulary: Vocabulary | None = None
) -> SemanticCandidate | None:
    label = request.evidence[0]
    if label.field not in {"label", "header"} or not label.source.original_text:
        return None
    match = (vocabulary or default_vocabulary()).match_header(label.source.original_text)
    if match is None:
        return None
    text = label.source.original_text
    if match.subtype == "unknown" and (
        len(request.evidence) > 1
        or normalize_label(text, keep_parenthesized=True) != normalize_label(text)
    ):
        # Nearby evidence or a parenthetical qualifier can resolve a generic subtype.
        return None
    return SemanticCandidate(
        field=match.category, subtype=match.subtype, confidence=1.0, evidence=(label,)
    )


def map_field(extractor: SemanticExtractor, request: SemanticRequest) -> SemanticExtractionResult:
    candidate = deterministic_candidate(request)
    if candidate is None:
        return extract_semantic(extractor, request)
    return SemanticExtractionResult(
        request_id=request.request_id,
        identity=ProviderIdentity(provider="deterministic", model="header-vocabulary"),
        response=SemanticResponse(selected=candidate),
    )
