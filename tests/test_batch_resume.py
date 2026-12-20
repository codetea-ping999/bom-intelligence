import json
from collections.abc import Iterator
from pathlib import Path
from shutil import copyfile
from typing import Any

import pytest

from bom_intelligence.cli import main
from bom_intelligence.pipeline import analyze_directory, read_results, resume_directory
from bom_intelligence.pipeline import run as batch
from bom_intelligence.pipeline.checkpoint import hold_checkpoint_read_lock, open_checkpoints
from bom_intelligence.scanner import inventory
from bom_intelligence.validator import RoutingPolicy


def _read_events(directory: Path) -> dict[str, dict[str, Any]]:
    lines = (directory / "run-documents.jsonl").read_text(encoding="utf-8").splitlines()
    return {row["path"]: row for line in lines if (row := json.loads(line))}


def test_resume_after_stop_and_retry_only_failed_document(
    fixture_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    output = source / "run"
    copyfile(fixture_dir / "excel/clean_table.xlsx", source / "a-good.xlsx")
    (source / "b-broken.xlsx").write_bytes(b"this is not a workbook")
    copyfile(fixture_dir / "excel/clean_table.xlsx", source / "c-good.xlsx")

    original = batch.process_document
    visited = []

    def process(*args: Any, **kwargs: Any) -> batch.DocumentResult:
        path = args[1].path
        visited.append(path)
        if path == "b-broken.xlsx" and len(visited) == 2:
            raise KeyboardInterrupt
        return original(*args, **kwargs)

    monkeypatch.setattr(batch, "process_document", process)
    assert main(["analyze", str(source), "--run-dir", str(output)]) == 130
    assert "bom resume" in capsys.readouterr().err
    manifest_path = output / "run.json"
    start = json.loads(manifest_path.read_text())
    assert start["completed_at"] is None
    assert visited == ["a-good.xlsx", "b-broken.xlsx"]
    with pytest.raises(ValueError, match="exports are incomplete"):
        read_results(output)
    assert main(["report", str(output)]) == 2

    logs: list[dict[str, object]] = []
    results = resume_directory(output, event_sink=logs.append)
    assert visited[2:] == ["b-broken.xlsx", "c-good.xlsx"]
    assert [r.path for r in results] == ["a-good.xlsx", "b-broken.xlsx", "c-good.xlsx"]
    assert [bool(r.records) for r in results] == [True, False, True]
    assert read_results(output) == results
    events = _read_events(output)
    assert events["a-good.xlsx"]["reused"] is True
    assert events["b-broken.xlsx"]["outcome"] == "failed"
    assert events["c-good.xlsx"]["reused"] is False
    assert all(event["run_id"] == start["run_id"] for event in logs)
    assert {"scan", "document", "profile", "route", "extract", "validate", "export"} <= {
        event["stage"] for event in logs
    }
    serialized_logs = json.dumps(logs)
    assert "this is not a workbook" not in serialized_logs
    assert "original_text" not in serialized_logs
    assert all(event["sha256"] for event in logs if "path" in event)

    visited.clear()
    resume_directory(output, retry_failed=True)
    assert visited == ["b-broken.xlsx"]
    visited.clear()
    resume_directory(output, retry_files=["c-good.xlsx"])
    assert visited == ["c-good.xlsx"]
    with pytest.raises(ValueError, match="retry paths"):
        resume_directory(output, retry_files=["missing.xlsx"])

    visited.clear()
    (source / "b-broken.xlsx").unlink()
    (source / "c-good.xlsx").unlink()
    copyfile(fixture_dir / "excel/clean_table.xlsx", source / "new.xlsx")
    last = resume_directory(output)
    assert visited == ["new.xlsx"]
    assert [r.path for r in last] == ["a-good.xlsx", "new.xlsx"]
    assert last[0].duplicate_group == last[1].duplicate_group
    visited.clear()
    copyfile(fixture_dir / "excel/alias_variation.xlsx", source / "a-good.xlsx")
    edited = resume_directory(output)
    assert visited == ["a-good.xlsx"]
    assert edited[0].sha256 != last[0].sha256
    assert edited[0].duplicate_group is None
    assert edited[1].duplicate_group is None
    finish = json.loads(manifest_path.read_text())
    assert finish["run_id"] == start["run_id"]
    assert finish["started_at"] == start["started_at"]
    assert finish["completed_at"]


def test_cli_uses_original_configuration_and_refuses_concurrent_writer(
    fixture_dir: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    output = tmp_path / "run"
    policy = tmp_path / "policy.json"
    policy.write_text('{"auto_accept_threshold": 0.95}', encoding="utf-8")
    assert (
        main(
            [
                "analyze",
                str(fixture_dir),
                "--run-dir",
                str(output),
                "--validation-policy",
                str(policy),
                "--json-logs",
            ]
        )
        == 0
    )
    original_output = capsys.readouterr()
    assert json.loads(original_output.err.splitlines()[0])["stage"] == "scan"
    initial = (output / "results.jsonl").read_bytes()
    policy.unlink()

    assert main(["resume", str(output)]) == 0
    assert (output / "results.jsonl").read_bytes() == initial
    assert all(row["reused"] for row in _read_events(output).values())
    with pytest.raises(ValueError, match="configuration differs"):
        analyze_directory(fixture_dir, output, policy=RoutingPolicy())
    with open_checkpoints(output), pytest.raises(ValueError, match="another process"):
        resume_directory(output)
    with hold_checkpoint_read_lock(output), pytest.raises(ValueError, match="another process"):
        resume_directory(output)
    assert (output / "results.jsonl").read_bytes() == initial


def test_resume_keeps_checkpoints_for_temporarily_unreadable_subtree(
    fixture_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    locked = source / "locked"
    locked.mkdir(parents=True)
    (source / "locked-other").mkdir()
    workbook = fixture_dir / "excel/clean_table.xlsx"
    copyfile(workbook, locked / "retained.xlsx")
    removed = source / "locked-other/deleted.xlsx"
    copyfile(workbook, removed)
    output = tmp_path / "run"
    analyze_directory(source, output)
    removed.unlink()

    original_walk = inventory._iter_files

    def temporarily_unreadable(
        root: Path, errors: list[OSError], exclude: Path | None = None
    ) -> Iterator[Path]:
        errors.append(PermissionError(13, "Permission denied", locked))
        for path in original_walk(root, errors, exclude):
            if locked not in path.parents:
                yield path

    with monkeypatch.context() as patch:
        patch.setattr(inventory, "_iter_files", temporarily_unreadable)
        assert [result.path for result in resume_directory(output)] == ["locked/"]
        assert _read_events(output)["locked/"]["outcome"] == "failed"
    with open_checkpoints(output) as db:
        assert db.execute("SELECT path FROM document ORDER BY path").fetchall() == [
            ("locked/",),
            ("locked/retained.xlsx",),
        ]

    assert [result.path for result in resume_directory(output)] == ["locked/retained.xlsx"]
    assert _read_events(output)["locked/retained.xlsx"]["reused"] is True


def test_resume_refuses_changed_runtime(
    fixture_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "run"
    analyze_directory(fixture_dir, output)
    current = batch._current_runtime()
    monkeypatch.setattr(
        batch, "_current_runtime", lambda: current.model_copy(update={"source_sha256": "changed"})
    )
    with pytest.raises(ValueError, match="version differs"):
        resume_directory(output)


def test_read_results_rejects_exports_replaced_while_open(
    fixture_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    workbook = source / "original.xlsx"
    copyfile(fixture_dir / "excel/clean_table.xlsx", workbook)
    output = tmp_path / "run"
    analyze_directory(source, output)
    original = batch._manifest_bytes
    reads = 0

    def update_during_read(path: Path) -> bytes | None:
        nonlocal reads
        reads += 1
        if reads == 2:
            copyfile(fixture_dir / "excel/alias_variation.xlsx", workbook)
            assert resume_directory(output)
        return original(path)

    monkeypatch.setattr(batch, "_manifest_bytes", update_during_read)
    with pytest.raises(ValueError, match="changed while reading"):
        read_results(output)
    assert read_results(output)
