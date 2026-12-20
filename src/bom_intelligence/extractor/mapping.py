"""Resolve known headers first; expose semantic mappings as reviewable suggestions."""

import re

from bom_intelligence.extractor.normalize import parse_cost
from bom_intelligence.extractor.semantic import (
    ProviderIdentity,
    SemanticCandidate,
    SemanticExtractionResult,
    SemanticExtractor,
    SemanticRequest,
    SemanticResponse,
    extract_semantic,
)
from bom_intelligence.vocabulary import (
    FieldCategory,
    Vocabulary,
    default_vocabulary,
    normalize_label,
)


def deterministic_candidate(
    request: SemanticRequest, vocabulary: Vocabulary | None = None
) -> SemanticCandidate | None:
    label = request.evidence[0]
    if label.field not in {"label", "header"} or not label.source.original_text:
        return None
    text = label.source.original_text.strip()
    vocabulary = vocabulary or default_vocabulary()
    match = vocabulary.match_header(text)
    # Presentations often put one header and its value in a single text box.
    pair = re.fullmatch(r"([^:：\r\n]+)[:：]([^:：\r\n]+)", text)
    if match is None and pair and pair[2].strip():
        text = pair[1].strip()
        match = vocabulary.match_header(text)
    if match is None:
        return None
    if match.subtype == "unknown" and (
        len(request.evidence) > 1
        or normalize_label(text, keep_parenthesized=True) != normalize_label(text)
    ):
        # Nearby evidence or a parenthetical qualifier can resolve a generic subtype.
        return None
    return SemanticCandidate(
        field=match.category, subtype=match.subtype, confidence=1.0, evidence=(label,)
    )


_PHASE_COST_TYPES = {
    "prototype": "prototype",
    "試作": "prototype",
    "production": "production",
    "massproduction": "production",
    "量産": "production",
}


def deterministic_response(request: SemanticRequest) -> SemanticResponse | None:
    """Return a mapping or a justified abstention; None delegates to the provider."""
    candidate = deterministic_candidate(request)
    if candidate is not None:
        return SemanticResponse(selected=candidate)
    label, *context = request.evidence
    phase = normalize_label(label.source.original_text or "", keep_parenthesized=True)
    if label.field not in {"label", "header"} or phase not in _PHASE_COST_TYPES:
        return None
    if any(item.note and item.note.strip() for item in request.evidence):
        return None
    if len(context) == 1 and context[0].field == "value":
        amount, currency, warnings = parse_cost(context[0].source.original_text)
        if amount is not None and currency and not warnings:
            return SemanticResponse(
                selected=SemanticCandidate(
                    field=FieldCategory.COST,
                    subtype=_PHASE_COST_TYPES[phase],
                    confidence=1.0,
                    evidence=request.evidence,
                )
            )
    # A phase alone fits both cost and schedule. A bare quantity cannot resolve it.
    for item in context:
        text = (item.source.original_text or "").strip()
        if item.field not in {"value", "context", "header", "parent header", "label"}:
            return None
        if text and not re.fullmatch(r"[+-]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?", text):
            return None
    return SemanticResponse(warnings=("A phase needs a field label or unit for context",))


def map_field(extractor: SemanticExtractor, request: SemanticRequest) -> SemanticExtractionResult:
    response = deterministic_response(request)
    if response is None:
        return extract_semantic(extractor, request)
    return SemanticExtractionResult(
        request_id=request.request_id,
        identity=ProviderIdentity(provider="deterministic", model="header-vocabulary"),
        response=response,
    )
