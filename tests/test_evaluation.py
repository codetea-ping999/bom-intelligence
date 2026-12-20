from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from bom_intelligence.cli import main
from bom_intelligence.evaluation import evaluate, load_gold
from bom_intelligence.evaluation.harness import record_to_gold
from bom_intelligence.pipeline import DocumentResult, analyze_directory
from bom_intelligence.synthetic import CLEAN_ROWS, FIXTURES

ROOT = Path(__file__).resolve().parent
GOLD = ROOT / "fixtures" / "gold"
BASELINE = ROOT / "fixtures" / "baseline_metrics.json"


@pytest.fixture(scope="module")
def run(
    fixture_dir: Path, tmp_path_factory: pytest.TempPathFactory
) -> tuple[Path, list[DocumentResult]]:
    out = tmp_path_factory.mktemp("eval-run")
    return out, analyze_directory(fixture_dir, out)


def test_gold_covers_every_fixture() -> None:
    gold = load_gold(GOLD)
    assert len(gold) >= 15
    assert {g.path for g in gold} == set(FIXTURES)


def test_gold_rejects_missing_empty_and_duplicate_sets(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="does not exist"):
        load_gold(tmp_path / "missing")
    with pytest.raises(ValueError, match="empty"):
        load_gold(tmp_path)
    example = next(GOLD.rglob("*.json")).read_text(encoding="utf-8")
    (tmp_path / "one.json").write_text(example, encoding="utf-8")
    (tmp_path / "two.json").write_text(example, encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        load_gold(tmp_path)
    doc = load_gold(GOLD)[0]
    with pytest.raises(ValueError, match="duplicate"):
        evaluate([], [doc, doc])


def test_cli_rejects_empty_gold_without_creating_metrics(
    run: tuple[Path, list[DocumentResult]], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    output = tmp_path / "metrics.json"
    assert main(["evaluate", str(run[0]), "--gold", str(tmp_path), "-o", str(output)]) == 2
    assert "gold set is empty" in capsys.readouterr().err
    assert not output.exists()


@pytest.mark.parametrize("provenance", [{"part_numbr": "BOM!A2"}, {"part_number": " "}])
def test_gold_rejects_invalid_provenance(tmp_path: Path, provenance: dict[str, str]) -> None:
    source = GOLD / "excel" / "clean_table.xlsx.json"
    document = json.loads(source.read_text(encoding="utf-8"))
    document["records"][0]["provenance"] = provenance
    (tmp_path / "example.json").write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ValueError, match="provenance"):
        load_gold(tmp_path)


def test_evaluation_reports_unscored_results_and_rejects_duplicates(
    run: tuple[Path, list[DocumentResult]],
) -> None:
    _, results = run
    gold = [doc for doc in load_gold(GOLD) if doc.path == "excel/clean_table.xlsx"]
    metrics = evaluate(results, gold)
    assert metrics["results_unscored"] == len(results) - 1
    assert metrics["gold_missing"] == 0
    missing = evaluate([r for r in results if r.path != gold[0].path], gold)
    assert missing["gold_missing"] == 1
    with pytest.raises(ValueError, match="duplicate"):
        evaluate([results[0], results[0]], gold)


def test_gold_clean_records_match_fixture_source_of_truth() -> None:
    """Gold values are checked against the generator, not against extractor output."""
    gold = {g.path: g for g in load_gold(GOLD)}
    for path in (
        "excel/clean_table.xlsx",
        "excel/shifted_header.xlsx",
        "powerpoint/native_table.pptx",
    ):
        records = gold[path].records
        assert [r.part_number for r in records] == [row[0] for row in CLEAN_ROWS]
        assert [Decimal(r.cost_value or "nan") for r in records] == [
            Decimal(str(row[2])) for row in CLEAN_ROWS
        ]
        assert all(r.cost_value and "E" not in r.cost_value for r in records)
        assert [r.schedule_date for r in records] == [row[3].isoformat() for row in CLEAN_ROWS]


def test_metrics_match_tracked_baseline(run: tuple[Path, list[DocumentResult]]) -> None:
    _, results = run
    metrics = evaluate(results, load_gold(GOLD))
    summary = {k: v for k, v in metrics.items() if k != "details"}
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    assert summary == baseline, "extraction behaviour changed; update gold/baseline deliberately"


def test_assessment_outcomes_exclude_documents_outside_gold(
    run: tuple[Path, list[DocumentResult]],
) -> None:
    _, results = run
    path = "excel/clean_table.xlsx"
    gold = [document for document in load_gold(GOLD) if document.path == path]
    metrics = evaluate(results, gold)

    assert metrics["assessment_outcomes"] == {
        "candidates": len(CLEAN_ROWS),
        "accept": 0,
        "review": len(CLEAN_ROWS),
        "reject": 0,
    }


def test_regression_changes_metric(run: tuple[Path, list[DocumentResult]]) -> None:
    _, results = run
    broken = [
        r.model_copy(update={"records": r.records[1:]}) if r.path == "excel/clean_table.xlsx" else r
        for r in results
    ]
    metrics = evaluate(broken, load_gold(GOLD))
    assert metrics["record_recall"] != 1.0
    assert metrics["document_success_rate"] != 1.0
    assert metrics["field_exact_match"] != 1.0
    assert metrics["provenance_accuracy"] != 1.0


def test_missing_document_counts_against_field_and_provenance_accuracy(
    run: tuple[Path, list[DocumentResult]],
) -> None:
    _, results = run
    gold = [doc for doc in load_gold(GOLD) if doc.path == "excel/clean_table.xlsx"]
    metrics = evaluate([r for r in results if r.path != gold[0].path], gold)
    assert metrics["field_exact_match"] == 0.0
    assert metrics["provenance_accuracy"] == 0.0
    assert metrics["layout_hint_accuracy"] == 0.0


def test_wrong_layout_fails_document(run: tuple[Path, list[DocumentResult]]) -> None:
    _, results = run
    gold = [doc for doc in load_gold(GOLD) if doc.path == "excel/clean_table.xlsx"]
    result = next(r for r in results if r.path == gold[0].path)
    metrics = evaluate([result.model_copy(update={"layout_hint": "wrong"})], gold)
    assert metrics["layout_hint_accuracy"] == 0.0
    assert metrics["document_success_rate"] == 0.0


def test_duplicate_part_numbers_reserve_exact_matches(
    run: tuple[Path, list[DocumentResult]],
) -> None:
    _, results = run
    result = next(r for r in results if r.path == "excel/clean_table.xlsx")
    record = result.records[0]
    other = record.model_copy(
        update={"part": record.part.model_copy(update={"part_name": "other"})}
    )
    gold_record = record_to_gold(record)
    # Gold may specify only part provenance even when the prediction has more.
    gold_record = gold_record.model_copy(
        update={"provenance": {"part_number": gold_record.provenance["part_number"]}}
    )
    gold = next(doc for doc in load_gold(GOLD) if doc.path == result.path)
    gold = gold.model_copy(
        update={"records": (gold_record.model_copy(update={"part_name": "missing"}), gold_record)}
    )
    metrics = evaluate([result.model_copy(update={"records": (record, other)})], [gold])
    assert metrics["field_exact_match_by_field"]["part_name"] == 0.5


def test_partial_provenance_matches_do_not_consume_specific_match(
    run: tuple[Path, list[DocumentResult]],
) -> None:
    _, results = run
    result = next(r for r in results if r.path == "excel/clean_table.xlsx")
    record = result.records[0]
    assert record.part.source is not None
    other_source = record.part.source.model_copy(update={"cell_range": "A99"})
    other = record.model_copy(
        update={"part": record.part.model_copy(update={"source": other_source})}
    )
    gold_record = record_to_gold(record)
    broad = gold_record.model_copy(update={"provenance": {}})
    specific = gold_record.model_copy(
        update={"provenance": {"part_number": gold_record.provenance["part_number"]}}
    )
    gold = next(doc for doc in load_gold(GOLD) if doc.path == result.path)
    gold = gold.model_copy(update={"records": (broad, specific)})
    metrics = evaluate([result.model_copy(update={"records": (record, other)})], [gold])
    assert metrics["provenance_accuracy"] == 1.0
    assert metrics["document_success_rate"] == 1.0


def test_cli_evaluate_and_report(run: tuple[Path, list[DocumentResult]], tmp_path: Path) -> None:
    out, _ = run
    metrics_path = tmp_path / "metrics.json"
    assert main(["evaluate", str(out), "--gold", str(GOLD), "-o", str(metrics_path)]) == 0
    metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
    assert metrics["documents"] == len(FIXTURES)
    assert len(metrics["details"]) == len(FIXTURES)
    report_dir = tmp_path / "report"
    assert main(["report", str(out), "--metrics", str(metrics_path), "-o", str(report_dir)]) == 0
    for name in ("summary.json", "documents.csv", "diagnostics.csv", "report.md"):
        assert (report_dir / name).exists()
