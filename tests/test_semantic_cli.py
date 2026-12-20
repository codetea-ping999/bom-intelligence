from __future__ import annotations

import json
from pathlib import Path

import pytest

from bom_intelligence.cli import main
from bom_intelligence.extractor.ollama import OllamaExtractor
from bom_intelligence.extractor.semantic import (
    SemanticExtractionResult,
    SemanticRequest,
    SemanticResponse,
)
from bom_intelligence.vocabulary import FieldCategory

SUITE = Path(__file__).parent / "fixtures/semantic/cases.json"


def _request_file(tmp_path: Path, label: str) -> Path:
    path = tmp_path / "request.json"
    source = {
        "filename": "example.xlsx",
        "file_sha256": "a" * 64,
        "document_type": "xlsx",
        "sheet": "Parts",
        "cell_range": "A1",
        "original_text": label,
    }
    request = {"request_id": "first-column", "evidence": [{"field": "header", "source": source}]}
    path.write_text(json.dumps(request), encoding="utf-8")
    return path


def _timeout(self: OllamaExtractor, request: SemanticRequest) -> SemanticResponse:
    raise TimeoutError


def test_map_field_prints_reviewable_mapping(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(OllamaExtractor, "extract", _timeout)
    path = _request_file(tmp_path, "part number")
    assert main(["map-field", str(path), "--model", "test-model"]) == 0
    result = SemanticExtractionResult.model_validate_json(capsys.readouterr().out)
    assert result.request_id == "first-column"
    assert result.response.selected is not None
    assert result.response.selected.field is FieldCategory.PART_NUMBER
    assert result.response.selected.evidence[0].source.cell_range == "A1"


def test_map_field_reports_unavailable_model(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(OllamaExtractor, "extract", _timeout)
    path = _request_file(tmp_path, "negotiated milestone alpha")
    assert main(["map-field", str(path), "--model", "test-model"]) == 1
    output = capsys.readouterr()
    assert not output.out
    assert "timeout" in output.err and "first-column" in output.err


def test_map_field_reports_invalid_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "invalid.json"
    path.write_text('{"request_id":"column","evidence":[]}', encoding="utf-8")
    assert main(["map-field", str(path), "--model", "test-model"]) == 1
    output = capsys.readouterr()
    assert not output.out
    assert "evidence" in output.err


def test_evaluate_semantic_preserves_report_on_provider_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(OllamaExtractor, "extract", _timeout)
    output = tmp_path / "reports" / "semantic.json"
    assert main(["evaluate-semantic", str(SUITE), "--model", "test-model", "-o", str(output)]) == 1
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["provider_errors"] > 0
    assert report["deterministic"] and report["assisted"]
    assert "provider errors" in capsys.readouterr().err


def test_evaluate_semantic_prints_report(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def abstain(self: OllamaExtractor, request: SemanticRequest) -> SemanticResponse:
        return SemanticResponse(warnings=("Insufficient evidence",))

    monkeypatch.setattr(OllamaExtractor, "extract", abstain)
    assert main(["evaluate-semantic", str(SUITE), "--model", "test-model"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["provider_errors"] == 0
    assert report["provider_calls"] > 0


def test_map_native_cells_and_shapes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from bom_intelligence.synthetic import build_fixtures

    build_fixtures(tmp_path, ["excel/merged_header.xlsx", "powerpoint/freeform_text.pptx"])
    observed = []

    def abstain(self: OllamaExtractor, request: SemanticRequest) -> SemanticResponse:
        observed.append(request)
        return SemanticResponse()

    monkeypatch.setattr(OllamaExtractor, "extract", abstain)
    spreadsheet = str(tmp_path / "excel/merged_header.xlsx")
    assert (
        main(
            [
                "map-field",
                spreadsheet,
                "--label",
                "BOM!C2",
                "--context",
                "parent header=BOM!C1",
                "--model",
                "test",
            ]
        )
        == 0
    )
    capsys.readouterr()
    first = observed.pop()
    assert [(e.field, e.source.cell_range) for e in first.evidence] == [
        ("label", "C2"),
        ("parent header", "C1"),
    ]
    assert (
        main(
            [
                "map-field",
                str(tmp_path / "powerpoint/freeform_text.pptx"),
                "--label",
                "s1#6",
                "--model",
                "test",
            ]
        )
        == 0
    )
    result = SemanticExtractionResult.model_validate_json(capsys.readouterr().out)
    assert not observed
    assert result.response.selected is not None
    assert result.response.selected.subtype == "delivery"
    assert result.response.selected.evidence[0].source.shape_id == 6
    assert main(["map-field", spreadsheet, "--label", "BOM!A1:C2", "--model", "test"]) == 1
    assert "invalid cell" in capsys.readouterr().err
