from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from shutil import copyfile
from zipfile import ZipFile

import pytest

from bom_intelligence.cli import main
from bom_intelligence.file_io import sha256_file
from bom_intelligence.models import BOMRecord, DocumentType, FailureCode
from bom_intelligence.models.conversion import ConversionIssue, ConversionRecord
from bom_intelligence.pipeline import (
    RouteStrategy,
    analyze_directory,
    read_results,
    resume_directory,
)
from bom_intelligence.profiler.common import OLE_MAGIC
from bom_intelligence.scanner import scan_directory
from bom_intelligence.validator import AssessmentStatus


@pytest.mark.parametrize(
    ("original", "converted", "fixture", "document_type"),
    [
        ("quoted.xls", "quoted.xlsx", "excel/alias_variation.xlsx", DocumentType.XLS),
        ("slides.ppt", "slides.pptx", "powerpoint/native_table.pptx", DocumentType.PPT),
    ],
)
def test_recorded_pair_enters_the_existing_pipeline_and_is_rechecked_on_resume(
    tmp_path: Path,
    fixture_dir: Path,
    original: str,
    converted: str,
    fixture: str,
    document_type: DocumentType,
) -> None:
    source = tmp_path / "input"
    source.mkdir()
    legacy = source / original
    modern = source / converted
    legacy.write_bytes(OLE_MAGIC + b"synthetic legacy marker")
    copyfile(fixture_dir / fixture, modern)
    copyfile(fixture_dir / "excel/alias_variation.xlsx", source / "unrelated.xlsx")
    record_path = tmp_path / "conversion.json"
    register = [
        "record-conversion",
        str(source),
        original,
        converted,
        "--tool",
        "Test converter",
        "--tool-version",
        "1.2",
        "-o",
        str(record_path),
    ]
    assert main(register) == 0
    claimed = ConversionRecord.model_validate_json(record_path.read_bytes())
    assert (claimed.original_sha256, claimed.converted_sha256) == (
        sha256_file(legacy),
        sha256_file(modern),
    )
    assert main(register) == 2
    assert ConversionRecord.model_validate_json(record_path.read_bytes()) == claimed
    inventory = {entry.path: entry for entry in scan_directory(source)}
    assert inventory[original].document_type is document_type
    assert not inventory[original].supported

    run = tmp_path / "run"
    assert (
        main(["analyze", str(source), "-o", str(run), "--conversion-record", str(record_path)]) == 0
    )
    outcome = {doc.path: doc for doc in read_results(run)}
    assert outcome[original].decision.strategy is RouteStrategy.UNSUPPORTED
    assert outcome[converted].conversion and not outcome[converted].conversion.issues
    assert outcome[converted].profiler and outcome[converted].records
    for row in outcome[converted].records:
        assert row.metadata.conversion == claimed
        assert row.part.source and row.part.source.file_sha256 == claimed.converted_sha256
    accepted = [
        BOMRecord.from_json(line) for line in (run / "records.jsonl").read_text().splitlines()
    ]
    expected = [
        row
        for row, assessment in zip(
            outcome[converted].records, outcome[converted].assessments, strict=True
        )
        if assessment.status is AssessmentStatus.ACCEPT
    ]
    assert [row for row in accepted if row.metadata.conversion == claimed] == expected
    if document_type is DocumentType.XLS:
        assert expected
    assert "conversion" not in outcome["unrelated.xlsx"].records[0].metadata.model_dump()

    # The source changes independently of the already checkpointed converted bytes.
    legacy.write_bytes(OLE_MAGIC + b"changed after conversion")
    record_path.unlink()
    blocked = {doc.path: doc for doc in resume_directory(run)}
    assert blocked[converted].decision.strategy is RouteStrategy.HUMAN_REVIEW
    assert blocked[converted].diagnostics[0].code is FailureCode.LEGACY_CONVERSION_UNVERIFIED
    assert blocked[converted].conversion and blocked[converted].conversion.issues == (
        ConversionIssue.ORIGINAL_HASH_CHANGED,
    )
    assert not blocked[converted].records
    assert blocked["unrelated.xlsx"].records
    remaining = [
        BOMRecord.from_json(line) for line in (run / "records.jsonl").read_text().splitlines()
    ]
    assert remaining and all(not row.metadata.conversion for row in remaining)

    legacy.unlink()
    modern.unlink()
    resume_directory(run)
    manifest = json.loads((run / "run.json").read_text())
    assert manifest["conversion_checks"][0]["issues"] == [
        "original_unavailable",
        "converted_unavailable",
    ]


def test_forged_record_cannot_register_an_output_with_macro_parts(
    tmp_path: Path, fixture_dir: Path
) -> None:
    source = tmp_path / "input"
    source.mkdir()
    legacy = source / "work.xls"
    modern = source / "work.xlsx"
    legacy.write_bytes(OLE_MAGIC + b"synthetic legacy marker")
    copyfile(fixture_dir / "excel/clean_table.xlsx", modern)
    with ZipFile(modern, "a") as archive:
        archive.writestr("xl/vbaProject.bin", b"synthetic non-executable macro marker")
    record_path = tmp_path / "conversion.json"
    assert (
        main(
            [
                "record-conversion",
                str(source),
                "work.xls",
                "work.xlsx",
                "--tool",
                "Test converter",
                "--tool-version",
                "1.2",
                "-o",
                str(record_path),
            ]
        )
        == 2
    )
    assert not record_path.exists()

    forged = ConversionRecord(
        original_path=legacy.name,
        original_sha256=sha256_file(legacy),
        converted_path=modern.name,
        converted_sha256=sha256_file(modern),
        tool="Test converter",
        tool_version="1.2",
        recorded_at=datetime.now(UTC),
    )
    results = analyze_directory(source, tmp_path / "run", conversion_records=[forged])
    assert all(doc.decision.strategy is RouteStrategy.HUMAN_REVIEW for doc in results)
    assert all(
        doc.conversion and doc.conversion.issues == (ConversionIssue.INVALID_OFFICE_PACKAGE,)
        for doc in results
    )
    assert not any(doc.records for doc in results)
