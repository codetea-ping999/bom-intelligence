from __future__ import annotations

import json
from pathlib import Path

import pytest
from PIL import Image
from reportlab.pdfgen.canvas import Canvas

from bom_intelligence.cli import main
from bom_intelligence.evaluation import evaluate, load_gold
from bom_intelligence.extractor.ocr import read_ocr_words
from bom_intelligence.models.bom import ExtractionMethod, TextOrigin
from bom_intelligence.models.diagnostics import FailureCode
from bom_intelligence.pipeline import RouteStrategy, read_results, spatial
from bom_intelligence.profiler.spatial import Word
from bom_intelligence.spatial_fixtures import SPATIAL_ROWS
from bom_intelligence.validator import AssessmentStatus


def _ocr_stub(image: Image.Image, language: str) -> tuple[Word, ...]:
    assert language == "eng"
    with image.convert("L") as gray:
        lowest = gray.getextrema()[0]
    confidence = 15 if lowest > 90 else 98
    rows = [
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
    ]
    for line, cells in enumerate(SPATIAL_ROWS):
        for word_no, (left, text) in enumerate(zip((130, 540, 920), cells, strict=True), 1):
            rows.append(
                f"5\t1\t1\t1\t{line + 1}\t{word_no}\t{left}\t{145 + line * 90}\t"
                f"{len(text) * 15}\t34\t{confidence}\t{text}"
            )
    return read_ocr_words("\n".join(rows).encode(), image.width, image.height)


def test_pdf_and_ocr_with_positioned_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inputs = tmp_path / "source"
    assert main(["fixtures", str(inputs), "--spatial"]) == 0
    (inputs / "malformed.pdf").write_bytes(b"%PDF-1.4\nnot a PDF")
    native_run = tmp_path / "without-ocr"
    assert main(["analyze", str(inputs), "-o", str(native_run)]) == 0
    no_ocr = {result.path: result for result in read_results(native_run)}
    assert no_ocr["malformed.pdf"].decision.strategy is RouteStrategy.UNSUPPORTED
    assert no_ocr["screenshot.png"].decision.strategy is RouteStrategy.OCR
    assert not no_ocr["screenshot.png"].records
    assert no_ocr["native-table.pdf"].decision.strategy is RouteStrategy.DETERMINISTIC_PDF_TABLE
    assert no_ocr["complex-layout.pdf"].decision.strategy is RouteStrategy.SPATIAL_SEMANTIC
    assert all(
        item.source.page == 1
        and item.source.bbox
        and item.source.text_origin is TextOrigin.PDF_TEXT
        for item in no_ocr["complex-layout.pdf"].positioned_evidence
    )
    monkeypatch.setattr(spatial, "recognize", _ocr_stub)
    run = tmp_path / "with-ocr"
    assert main(["analyze", str(inputs), "-o", str(run), "--ocr", "eng"]) == 0
    documents = read_results(run)
    by_name = {result.path: result for result in documents}
    native = by_name["native-table.pdf"]
    assert native.records == no_ocr["native-table.pdf"].records
    assert len(native.records) == 2
    for name in ("scanned-table.pdf", "screenshot.png"):
        result = by_name[name]
        assert result.decision.strategy is RouteStrategy.OCR
        assert len(result.records) == 2
        assert all(record.metadata.method is ExtractionMethod.OCR for record in result.records)
        assert all(
            assessment.status is AssessmentStatus.REVIEW for assessment in result.assessments
        )
        for record in result.records:
            source = record.part.source
            assert source and source.page == 1 and source.bbox
            assert source.text_origin is TextOrigin.OCR
            assert 0.07 < source.bbox.left < 0.12
    unsure = by_name["low-quality.png"]
    assert unsure.decision.strategy is RouteStrategy.HUMAN_REVIEW
    assert FailureCode.OCR_UNCERTAIN in {d.code for d in unsure.diagnostics}
    assert unsure.positioned_evidence
    assert not unsure.records
    metrics = evaluate(documents, load_gold(Path(__file__).parent / "fixtures" / "spatial-gold"))
    assert metrics["document_success_rate"] == 1.0
    ocr = metrics["ocr"]
    assert isinstance(ocr, dict) and ocr["record_miss_rate"] == ocr["field_error_rate"] == 0.0
    assert ocr["assessment_outcomes"] == {"candidates": 4, "accept": 0, "review": 4, "reject": 0}

    assert main(["report", str(run)]) == 0
    summary = json.loads((run / "report/summary.json").read_text(encoding="utf-8"))
    assert summary["deterministic"]["records"] == 2
    assert "Records extracted deterministically: 2" in (run / "report/report.md").read_text(
        encoding="utf-8"
    )


def test_pdf_ocr_escalates_only_image_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixtures = tmp_path / "fixtures"
    assert main(["fixtures", str(fixtures), "--spatial"]) == 0
    inputs = tmp_path / "mixed"
    inputs.mkdir()
    pdf = Canvas(str(inputs / "mixed.pdf"), pagesize=(660, 360), invariant=True)
    pdf.setFont("Helvetica", 16)
    for row, cells in enumerate(SPATIAL_ROWS):
        for left, text in zip((65, 270, 460), cells, strict=True):
            pdf.drawString(left, 280 - row * 45, text)
    pdf.showPage()
    pdf.drawImage(str(fixtures / "screenshot.png"), 0, 0, width=660, height=360)
    hidden = pdf.beginText(55, 60)
    hidden.setTextRenderMode(3)
    hidden.textOut("An invisible OCR text layer")
    pdf.drawText(hidden)
    pdf.save()
    calls = []

    def recognize(image: Image.Image, language: str) -> tuple[Word, ...]:
        calls.append(image.size)
        return _ocr_stub(image, language)

    monkeypatch.setattr(spatial, "recognize", recognize)
    run = tmp_path / "run"
    assert main(["analyze", str(inputs), "-o", str(run), "--ocr", "eng"]) == 0
    (result,) = read_results(run)
    assert calls == [(1320, 720)]
    assert result.layout_hint == "mixed_native_image"
    assert len(result.records) == 4
    sources = [row.part.source for row in result.records]
    assert [(src.page, src.text_origin) for src in sources if src] == [
        (1, TextOrigin.PDF_TEXT),
        (1, TextOrigin.PDF_TEXT),
        (2, TextOrigin.OCR),
        (2, TextOrigin.OCR),
    ]
    assert main(["report", str(run), "--shareable"]) == 0
    summary = json.loads((run / "report-shareable/summary.json").read_text(encoding="utf-8"))
    assert summary["deterministic"]["records"] == 2
