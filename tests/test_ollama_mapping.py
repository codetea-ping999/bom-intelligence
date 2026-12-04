import json
from unittest.mock import MagicMock

import pytest

from bom_intelligence.extractor.mapping import map_field
from bom_intelligence.extractor.ollama import OllamaExtractor
from bom_intelligence.extractor.semantic import (
    ProviderFailureCode,
    SemanticExtractionError,
    SemanticRequest,
    SemanticUsage,
)
from bom_intelligence.models.bom import ExtractionEvidence, SourceReference
from bom_intelligence.models.document import DocumentType
from bom_intelligence.vocabulary import FieldCategory


def request_for(*texts: str) -> SemanticRequest:
    evidence = []
    for index, text in enumerate(texts, 1):
        source = SourceReference(
            filename="parts.pptx",
            document_type=DocumentType.PPTX,
            file_sha256="d" * 64,
            slide=2,
            shape_id=index,
            original_text=text,
        )
        evidence.append(
            ExtractionEvidence(field="header" if index == 1 else "context", source=source)
        )
    return SemanticRequest(request_id="slide-2", evidence=tuple(evidence))


@pytest.fixture
def http(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    http = MagicMock()
    http.return_value.getresponse.return_value.status = 200
    monkeypatch.setattr("bom_intelligence.extractor.ollama.HTTPConnection", http)
    return http


def reply(http: MagicMock, content: str, *, done: bool = True) -> None:
    envelope = {
        "done": done,
        "message": {"role": "assistant", "content": content},
        "prompt_eval_count": 16,
        "eval_count": 9,
        "total_duration": 43_000_000,
    }
    http.return_value.getresponse.return_value.read.return_value = json.dumps(envelope).encode()


def test_contextual_mapping_round_trips_source_ids(http: MagicMock) -> None:
    request = request_for("価格", "量産用")
    reply(
        http,
        json.dumps(
            {
                "selected": {
                    "concept": "cost.production",
                    "confidence": 0.8,
                    "evidence_ids": [1, 2],
                },
                "alternatives": [
                    {"concept": "cost.unknown", "confidence": 0.2, "evidence_ids": [1]}
                ],
            }
        ),
    )

    result = map_field(OllamaExtractor("fixture", port=22001, timeout=3.0), request)

    http.assert_called_once_with("127.0.0.1", 22001, timeout=3.0)
    method, path, body, headers = http.return_value.request.call_args.args
    assert (method, path, headers["Content-Type"]) == ("POST", "/api/chat", "application/json")
    payload = json.loads(body)
    assert payload["model"] == "fixture"
    assert payload["stream"] is False
    assert payload["format"]["$defs"]["_Choice"]["properties"]["evidence_ids"]["items"]["enum"] == [
        1,
        2,
    ]
    assert set(payload["format"]["required"]) == {"selected", "alternatives"}
    system, user = payload["messages"]
    assert (system["role"], user["role"]) == ("system", "user")
    assert [
        (item["id"], item["source"]["shape_id"], item["source"]["original_text"])
        for item in json.loads(user["content"])
    ] == [(1, 1, "価格"), (2, 2, "量産用")]

    assert result.request_id == request.request_id
    assert (result.identity.provider, result.identity.model) == ("ollama", "fixture")
    selected = result.response.selected
    assert selected is not None
    assert (selected.field, selected.subtype, selected.evidence) == (
        FieldCategory.COST,
        "production",
        request.evidence,
    )
    (alternative,) = result.response.alternatives
    assert alternative.subtype == "unknown" and alternative.evidence == request.evidence[:1]
    assert result.response.usage == SemanticUsage(input_tokens=16, output_tokens=9, latency_ms=43)
    http.return_value.close.assert_called_once()


def test_model_abstains(http: MagicMock) -> None:
    reply(http, json.dumps({"selected": None, "alternatives": []}))
    result = map_field(OllamaExtractor("test"), request_for("工場地図"))
    assert result.response.selected is None and not result.response.alternatives
    assert result.response.warnings


def test_blank_source_abstains_offline(http: MagicMock) -> None:
    result = map_field(OllamaExtractor("test"), request_for(" "))
    assert result.response.selected is None and result.response.warnings
    http.assert_not_called()


@pytest.mark.parametrize(
    ("label", "category", "subtype"),
    [
        ("量産価格", FieldCategory.COST, "production"),
        ("納期", FieldCategory.SCHEDULE, "delivery"),
        ("品番", FieldCategory.PART_NUMBER, None),
        ("出図日：2028年4月2日", FieldCategory.SCHEDULE, "drawing"),
        ("Part No: BR-2", FieldCategory.PART_NUMBER, None),
    ],
)
def test_known_headers_bypass_model(
    http: MagicMock, label: str, category: FieldCategory, subtype: str | None
) -> None:
    request = request_for(label, "部品表")
    result = map_field(OllamaExtractor("test"), request)
    http.assert_not_called()
    selected = result.response.selected
    assert selected is not None
    assert (selected.field, selected.subtype, selected.evidence) == (
        category,
        subtype,
        request.evidence[:1],
    )
    assert result.identity.provider == "deterministic"


@pytest.mark.parametrize(
    ("content", "done"),
    [
        ("not json", True),
        (json.dumps({"selected": None, "alternatives": []}), False),
        (
            json.dumps(
                {
                    "selected": None,
                    "alternatives": [{"concept": "supplier", "confidence": 1, "evidence_ids": [2]}],
                }
            ),
            True,
        ),
        (
            json.dumps(
                {
                    "selected": {"concept": "supplier", "confidence": 1, "evidence_ids": [0]},
                    "alternatives": [],
                }
            ),
            True,
        ),
        (
            json.dumps(
                {
                    "selected": {
                        "concept": "supplier",
                        "confidence": 1,
                        "evidence_ids": [1],
                        "value": "invented",
                    },
                    "alternatives": [],
                }
            ),
            True,
        ),
    ],
    ids=["malformed", "incomplete", "unknown-alternative-source", "zero-source", "invented-value"],
)
def test_invalid_model_response(http: MagicMock, content: str, done: bool) -> None:
    reply(http, content, done=done)
    request = request_for("発注管理コード")
    with pytest.raises(SemanticExtractionError) as caught:
        map_field(OllamaExtractor("test"), request)
    assert caught.value.code == ProviderFailureCode.INVALID_RESPONSE
    assert caught.value.request_id == request.request_id
    http.return_value.close.assert_called_once()


@pytest.mark.parametrize(
    ("status", "code"),
    [(503, ProviderFailureCode.UNAVAILABLE), (404, ProviderFailureCode.PROVIDER_ERROR)],
)
def test_http_error(http: MagicMock, status: int, code: ProviderFailureCode) -> None:
    http.return_value.getresponse.return_value.status = status
    with pytest.raises(SemanticExtractionError) as caught:
        map_field(OllamaExtractor("absent"), request_for("出荷見込み日"))
    assert caught.value.code == code
    assert caught.value.identity.model == "absent"
    http.return_value.close.assert_called_once()


def test_inline_context_can_disambiguate_generic_label(http: MagicMock) -> None:
    request = request_for("価格（試作用）")
    reply(
        http,
        json.dumps(
            {
                "selected": {"concept": "cost.prototype", "confidence": 0.9, "evidence_ids": [1]},
                "alternatives": [],
            }
        ),
    )
    result = map_field(OllamaExtractor("test"), request)
    selected = result.response.selected
    assert selected is not None and selected.subtype == "prototype"
    assert selected.evidence == request.evidence
    assert result.identity.provider == "ollama"


def test_generic_label_alone_keeps_coarse_mapping(http: MagicMock) -> None:
    result = map_field(OllamaExtractor("test"), request_for("価格"))
    selected = result.response.selected
    assert selected is not None and selected.field == FieldCategory.COST
    assert selected.subtype == "unknown" and result.identity.provider == "deterministic"
    http.assert_not_called()


@pytest.mark.parametrize("texts", [("Mass production",), ("試作", "1,500.25"), ("量産", "")])
def test_phase_without_field_context_abstains(http: MagicMock, texts: tuple[str, ...]) -> None:
    result = map_field(OllamaExtractor("test"), request_for(*texts))
    http.assert_not_called()
    assert result.response.selected is None
    assert result.response.warnings


@pytest.mark.parametrize("context", ["USD 40", "出荷日", "2027.06.30"])
def test_phase_with_context_reaches_provider(http: MagicMock, context: str) -> None:
    reply(http, json.dumps({"selected": None, "alternatives": []}))
    result = map_field(OllamaExtractor("test"), request_for("量産", context))
    http.assert_called_once()
    assert result.identity.provider == "ollama"


@pytest.mark.parametrize(
    ("phase", "price", "subtype"),
    [
        ("Mass production", "USD 40", "production"),
        ("試作", "¥1,550", "prototype"),
    ],
)
def test_phase_and_currency_value_identify_cost(
    http: MagicMock, phase: str, price: str, subtype: str
) -> None:
    original = request_for(phase, price)
    label, amount = original.evidence
    request = SemanticRequest(
        request_id="currency",
        evidence=(label, ExtractionEvidence(field="value", source=amount.source)),
    )
    result = map_field(OllamaExtractor("test"), request)
    http.assert_not_called()
    selected = result.response.selected
    assert selected is not None
    assert (selected.field, selected.subtype, selected.evidence) == (
        FieldCategory.COST,
        subtype,
        request.evidence,
    )
