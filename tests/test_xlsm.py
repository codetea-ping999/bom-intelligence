"""Exercise the MVP XLSM path with an inert, synthetic VBA marker."""

from pathlib import Path
from zipfile import ZipFile

import pytest

from bom_intelligence.models import DocumentType
from bom_intelligence.pipeline import RouteStrategy, analyze_directory
from bom_intelligence.profiler.excel import profile_excel
from bom_intelligence.scanner import scan_directory


def test_xlsm_inventory_profile_and_extraction(
    fixture_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = fixture_dir / "excel" / "clean_table.xlsx"
    root = tmp_path / "input"
    root.mkdir()
    target = root / "synthetic.xlsm"
    with ZipFile(source) as original, ZipFile(target, "w") as output:
        for item in original.infolist():
            data = original.read(item.filename)
            if item.filename == "[Content_Types].xml":
                data = data.replace(
                    b"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
                    b"application/vnd.ms-excel.sheet.macroEnabled.main+xml",
                )
            output.writestr(item, data)
        output.writestr("xl/vbaProject.bin", b"inert synthetic marker; not executable VBA")
    original_bytes = target.read_bytes()

    def no_subprocess(*_args: object, **_kwargs: object) -> None:
        pytest.fail("profiling or extraction attempted to launch a process")

    def fake_git(args: list[str], **_kwargs: object) -> str:
        assert args[0] == "git" and args[-2:] == ["rev-parse", "HEAD"]
        return "synthetic-revision"

    monkeypatch.setattr("subprocess.check_output", fake_git)
    monkeypatch.setattr("subprocess.Popen", no_subprocess)
    (entry,) = scan_directory(root)
    assert entry.document_type is DocumentType.XLSM and entry.supported
    profile = profile_excel(target)
    assert profile.read_error is None and profile.has_vba
    (result,) = analyze_directory(root, tmp_path / "run")
    assert result.decision.strategy is RouteStrategy.DETERMINISTIC_EXCEL
    assert [record.part.part_number for record in result.records] == [
        "SYN-1001",
        "SYN-1002",
        "SYN-1003",
    ]
    assert result.records[0].part.source is not None
    assert result.records[0].part.source.filename == "synthetic.xlsm"
    assert result.records[0].part.source.cell_range == "A2"
    assert target.read_bytes() == original_bytes
