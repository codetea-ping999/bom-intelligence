"""Scoring regressions for the engine comparison, with no optional engines."""

from __future__ import annotations

import importlib
import importlib.util
import sys
from pathlib import Path

from bom_intelligence.evaluation import GoldRecord


def test_measurement_requires_values_on_the_part_row(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    benchmark = importlib.import_module("benchmark_document_engines")
    record = GoldRecord(part_number="SYN-1001", cost_value="12", schedule_date="2027-04-01")
    rows = [
        [{"text": "SYN-1001"}, {"text": "12.00"}],
        [{"text": "SYN-1002"}, {"text": "2027-04-01"}],
    ]
    score = benchmark._probe_record(record, rows)
    assert score["row_recovered"]
    assert score["row_fields_found"] == 2
    assert not score["complete_row"]


def test_coordinate_evidence_does_not_claim_exact_location(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    benchmark = importlib.import_module("benchmark_document_engines")
    record = GoldRecord(part_number="SYN-1001", provenance={"part_number": "BOM!C6"})
    rows = [[{"text": "SYN-1001", "position": "sheet:1!C6"}]]
    score = benchmark._probe_record(record, rows)
    assert score["position_matches"] == 1
    assert score["exact_locations"] == 0


def test_worker_imports_without_posix_resource_module(monkeypatch):
    path = Path(__file__).resolve().parents[1] / "scripts" / "document_engine_worker.py"
    spec = importlib.util.spec_from_file_location("worker_without_resource", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "resource", None)
    spec.loader.exec_module(module)
    assert module.resource is None
