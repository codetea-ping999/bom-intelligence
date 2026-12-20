"""Regression checks for the confidential-file processing boundary."""

import os
import socket
from pathlib import Path
from shutil import copyfile
from zipfile import ZipFile

import pytest

from bom_intelligence.cli import main
from bom_intelligence.extractor.ollama import OllamaExtractor
from bom_intelligence.models.diagnostics import (
    Diagnostic,
    FailureCode,
    Location,
    Observation,
    Severity,
    SuggestedStrategy,
)
from bom_intelligence.pipeline import DocumentResult, analyze_directory
from bom_intelligence.profiler import common, excel, powerpoint
from bom_intelligence.scanner import scan_directory


def test_external_network_access_is_blocked_in_tests() -> None:
    with pytest.raises(PermissionError, match="network egress is disabled"):
        socket.create_connection(("203.0.113.1", 443), timeout=0.01)


def test_over_limit_office_archive_stops_before_parser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(common, "MAX_MEMBER_BYTES", 100)

    def unexpected_parser(*_args: object, **_kwargs: object) -> None:
        pytest.fail("Office parser was called for an over-limit package")

    monkeypatch.setattr(excel, "load_workbook", unexpected_parser)
    monkeypatch.setattr(powerpoint, "Presentation", unexpected_parser)
    for name in ("large.xlsx", "large.pptx"):
        with ZipFile(tmp_path / name, "w") as archive:
            archive.writestr("payload.xml", b"x" * 101)

    results = analyze_directory(tmp_path, tmp_path / "run")
    assert len(results) == 2
    assert all(result.diagnostics[0].code is FailureCode.RESOURCE_LIMIT for result in results)
    assert all(not result.records for result in results)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires POSIX file types")
def test_inventory_does_not_read_links_or_pipes(tmp_path: Path) -> None:
    root = tmp_path / "input"
    root.mkdir()
    outside = tmp_path / "outside.xlsx"
    outside.write_bytes(b"not in the input tree")
    (root / "external.xlsx").symlink_to(outside)
    os.mkfifo(root / "pipe.xlsx")

    results = scan_directory(root)
    assert [result.path for result in results] == ["external.xlsx", "pipe.xlsx"]
    assert all(not result.supported and result.sha256 is None for result in results)
    assert all(result.error and result.error.code == "NON_REGULAR_INPUT" for result in results)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires POSIX file types")
@pytest.mark.parametrize("extension", ["xlsx", "pptx"])
def test_direct_profile_rejects_links_and_pipes_before_parser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extension: str
) -> None:
    def unexpected_parser(*_args: object, **_kwargs: object) -> None:
        pytest.fail("Office parser was called for a non-regular input")

    monkeypatch.setattr(excel, "load_workbook", unexpected_parser)
    monkeypatch.setattr(powerpoint, "Presentation", unexpected_parser)
    outside = tmp_path / f"outside.{extension}"
    outside.write_bytes(b"private")
    linked = tmp_path / f"linked.{extension}"
    linked.symlink_to(outside)
    pipe = tmp_path / f"pipe.{extension}"
    os.mkfifo(pipe)
    profile = excel.profile_excel if extension == "xlsx" else powerpoint.profile_powerpoint
    for path in (linked, pipe):
        result = profile(path)
        assert result.read_error is not None
        assert result.read_error.code is FailureCode.UNREADABLE_FILE


def test_shareable_report_exports_only_aggregate_statistics(
    tmp_path: Path, fixture_dir: Path
) -> None:
    source = tmp_path / "confidential-input"
    source.mkdir()
    copyfile(fixture_dir / "excel/clean_table.xlsx", source / "SecretCustomer.xlsx")
    run = tmp_path / "run"
    analyze_directory(source, run)
    private = run / "report"
    assert main(["report", str(run)]) == 0
    assert "SecretCustomer" in (private / "documents.csv").read_text(encoding="utf-8-sig")
    assert main(["report", str(run), "--shareable", "-o", str(private)]) == 2

    results = run / "results.jsonl"
    doc = DocumentResult.model_validate_json(results.read_text(encoding="utf-8"))
    diagnostic = Diagnostic(
        file=doc.path,
        document_type=doc.document_type,
        code=FailureCode.UNKNOWN,
        severity=Severity.WARNING,
        message="SecretError",
        suggested_strategy=SuggestedStrategy.HUMAN_REVIEW,
        evidence=(Observation(location=Location(sheet="SecretSheet"), text="SecretEvidence"),),
    )
    doc = doc.model_copy(update={"layout_hint": "SecretLayout", "diagnostics": (diagnostic,)})
    results.write_text(doc.model_dump_json() + "\n", encoding="utf-8")
    assert main(["report", str(run), "--shareable"]) == 0
    shared = run / "report-shareable"
    assert {path.name for path in shared.iterdir()} == {"summary.json", "report.md"}
    summary = (shared / "summary.json").read_text(encoding="utf-8")
    assert '"other": 1' in summary
    for path in shared.iterdir():
        content = path.read_text(encoding="utf-8")
        assert "Secret" not in content
        assert "Representative examples" not in content
    assert main(["report", str(run), "--shareable", "--metrics", str(results)]) == 2


@pytest.mark.parametrize("tag", ["fixture:cloud", "fixture:24b-cloud", "fixture-cloud:latest"])
def test_reject_known_ollama_cloud_tags(tag: str) -> None:
    with pytest.raises(ValueError, match="locally installed"):
        OllamaExtractor(tag)
