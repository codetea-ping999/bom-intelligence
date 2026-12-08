"""Compare pipeline results against version-controlled gold expectations.

Gold files are JSON, one per fixture, mirroring the fixture path
(``excel/clean_table.xlsx`` -> ``<gold>/excel/clean_table.xlsx.json``).
"""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from bom_intelligence.models.bom import BOMRecord, ExtractionMethod, SourceReference, TextOrigin
from bom_intelligence.pipeline.run import DocumentResult
from bom_intelligence.validator.assessment import AssessmentStatus

RECORD_FIELDS = (
    "part_name",
    "supplier",
    "cost_value",
    "currency",
    "cost_type",
    "schedule_date",
    "schedule_range",
    "milestone_type",
)
PROVENANCE_FIELDS = ("part_number", "cost", "schedule")


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class GoldRecord(_Model):
    part_number: str
    part_name: str | None = None
    supplier: str | None = None
    cost_value: str | None = None
    currency: str | None = None
    cost_type: str | None = None
    schedule_date: str | None = None
    schedule_range: tuple[str, str] | None = None
    milestone_type: str | None = None
    provenance: dict[str, str] = {}


class GoldDocument(_Model):
    path: str
    expected_strategy: str
    expected_codes: tuple[str, ...] = ()
    layout_hint: str | None = None
    records: tuple[GoldRecord, ...] = ()
    text_origin: TextOrigin | None = None


def location_label(source: SourceReference | None) -> str | None:
    """Compact location string used by gold files: ``Sheet!A1`` or ``s1#5@R2C1``."""
    if source is None:
        return None
    if source.sheet is not None:
        return f"{source.sheet}!{source.cell_range}" if source.cell_range else source.sheet
    label = f"s{source.slide}" if source.slide is not None else f"p{source.page}"
    if source.shape_id is not None:
        label += f"#{source.shape_id}"
    if source.table_cell is not None:
        label += f"@{source.table_cell}"
    return label


def record_to_gold(record: BOMRecord) -> GoldRecord:
    cost = record.costs[0] if record.costs else None
    sched = record.schedules[0] if record.schedules else None
    provenance = {
        "part_number": location_label(record.part.source),
        "cost": None if cost is None else location_label(cost.source),
        "schedule": None if sched is None else location_label(sched.source),
    }
    rng = None
    if sched is not None and sched.range_start is not None and sched.range_end is not None:
        rng = (sched.range_start.isoformat(), sched.range_end.isoformat())
    return GoldRecord(
        part_number=record.part.part_number,
        part_name=record.part.part_name,
        supplier=record.part.supplier,
        cost_value=None
        if cost is None or cost.value is None
        else format(cost.value.normalize(), "f"),
        currency=None if cost is None else cost.currency,
        cost_type=None if cost is None else cost.cost_type.value,
        schedule_date=None if sched is None or sched.date is None else sched.date.isoformat(),
        schedule_range=rng,
        milestone_type=None if sched is None else sched.milestone_type.value,
        provenance={k: v for k, v in provenance.items() if v is not None},
    )


def result_to_gold(result: DocumentResult) -> GoldDocument:
    return GoldDocument(
        path=result.path,
        expected_strategy=result.decision.strategy.value,
        expected_codes=tuple(sorted({d.code.value for d in result.diagnostics})),
        layout_hint=result.layout_hint,
        records=tuple(record_to_gold(r) for r in result.records),
    )


def load_gold(gold_dir: Path) -> list[GoldDocument]:
    if not gold_dir.is_dir():
        raise ValueError("gold directory does not exist")
    docs = [
        GoldDocument.model_validate_json(p.read_text(encoding="utf-8"))
        for p in sorted(gold_dir.rglob("*.json"))
    ]
    _validate_gold(docs)
    return sorted(docs, key=lambda d: d.path)


def _validate_gold(gold: list[GoldDocument]) -> None:
    if not gold:
        raise ValueError("gold set is empty")
    if len({doc.path for doc in gold}) != len(gold):
        raise ValueError("gold set has duplicate document paths")
    for doc in gold:
        for record in doc.records:
            if record.provenance.keys() - set(PROVENANCE_FIELDS):
                raise ValueError("gold record has unknown provenance keys")
            if any(not location.strip() for location in record.provenance.values()):
                raise ValueError("gold record has an empty provenance location")


def write_gold(results: list[DocumentResult], gold_dir: Path) -> None:
    for result in results:
        target = gold_dir / f"{result.path}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = result_to_gold(result).model_dump(mode="json")
        target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", "utf-8")


def _ratio(num: int, den: int) -> float | None:
    return None if den == 0 else round(num / den, 4)


def _matches_gold(predicted: GoldRecord, expected: GoldRecord) -> bool:
    return (
        predicted.part_number == expected.part_number
        and all(getattr(predicted, name) == getattr(expected, name) for name in RECORD_FIELDS)
        and all(
            predicted.provenance.get(name) == expected.provenance[name]
            for name in PROVENANCE_FIELDS
            if name in expected.provenance
        )
    )


def evaluate(results: list[DocumentResult], gold: list[GoldDocument]) -> dict[str, object]:
    """Evaluate the full suite and the explicitly annotated OCR cohort separately."""
    metrics = _evaluate(results, gold)
    ocr_gold = [document for document in gold if document.text_origin is TextOrigin.OCR]
    if ocr_gold:
        paths = {document.path for document in ocr_gold}
        ocr_results = []
        for result in results:
            if result.path not in paths:
                continue
            pairs = [
                (record, assessment)
                for record, assessment in zip(result.records, result.assessments, strict=True)
                if record.metadata.method is ExtractionMethod.OCR
            ]
            ocr_results.append(
                result.model_copy(
                    update={
                        "records": tuple(record for record, _ in pairs),
                        "assessments": tuple(assessment for _, assessment in pairs),
                    }
                )
            )
        metrics["ocr"] = {
            key: value
            for key, value in _evaluate(ocr_results, ocr_gold, error_rates=True).items()
            if key != "details"
        }
    return metrics


def _evaluate(
    results: list[DocumentResult], gold: list[GoldDocument], *, error_rates: bool = False
) -> dict[str, object]:
    outcome_counts = {status.value: 0 for status in AssessmentStatus}
    by_path = {r.path: r for r in results}
    _validate_gold(gold)
    if len(by_path) != len(results):
        raise ValueError("results have duplicate document paths")
    gold_paths = {doc.path for doc in gold}
    docs_ok = strategy_ok = codes_ok = layout_ok = layout_total = 0
    expected_records = predicted_records = matched_records = 0
    field_total = field_ok = prov_total = prov_ok = 0
    per_field: dict[str, list[int]] = {f: [0, 0] for f in RECORD_FIELDS}
    details: list[dict[str, object]] = []
    for doc in gold:
        expected_records += len(doc.records)
        for record in doc.records:
            field_total += len(RECORD_FIELDS)
            for name in RECORD_FIELDS:
                per_field[name][1] += 1
            prov_total += sum(name in record.provenance for name in PROVENANCE_FIELDS)
        if doc.layout_hint is not None:
            layout_total += 1
        result = by_path.get(doc.path)
        if result is None:
            details.append({"path": doc.path, "missing": True})
            continue
        for assessment in result.assessments:
            outcome_counts[assessment.status.value] += 1
        predicted = [record_to_gold(r) for r in result.records]
        predicted_codes = tuple(sorted({d.code.value for d in result.diagnostics}))
        s_ok = result.decision.strategy.value == doc.expected_strategy
        c_ok = predicted_codes == tuple(sorted(doc.expected_codes))
        strategy_ok += s_ok
        codes_ok += c_ok
        if doc.layout_hint is not None:
            layout_ok += result.layout_hint == doc.layout_hint
        predicted_records += len(predicted)
        pred_by_pn: dict[str, list[GoldRecord]] = {}
        for item in predicted:
            pred_by_pn.setdefault(item.part_number, []).append(item)
        # Reserve as many exact matches as possible, even with partial provenance.
        matches: list[GoldRecord | None] = [None] * len(doc.records)
        by_number: dict[str, list[int]] = {}
        for index, candidate in enumerate(predicted):
            by_number.setdefault(candidate.part_number, []).append(index)
        gold_to_pred: dict[int, int] = {}
        pred_to_gold: dict[int, int] = {}
        for start in range(len(doc.records)):
            queue = [start]
            seen_gold = {start}
            parent: dict[int, int] = {}
            free: int | None = None
            for gold_index in queue:
                for pred_index in by_number.get(doc.records[gold_index].part_number, []):
                    if pred_index in parent or not _matches_gold(
                        predicted[pred_index], doc.records[gold_index]
                    ):
                        continue
                    parent[pred_index] = gold_index
                    owner = pred_to_gold.get(pred_index)
                    if owner is None:
                        free = pred_index
                        break
                    if owner not in seen_gold:
                        seen_gold.add(owner)
                        queue.append(owner)
                if free is not None:
                    break
            while free is not None:
                gold_index = parent[free]
                previous = gold_to_pred.get(gold_index)
                gold_to_pred[gold_index] = free
                pred_to_gold[free] = gold_index
                free = previous
        for gold_index, pred_index in gold_to_pred.items():
            match = predicted[pred_index]
            matches[gold_index] = match
            pred_by_pn[match.part_number].remove(match)
        doc_records_exact = len(predicted) == len(doc.records)
        for index, g in enumerate(doc.records):
            candidates = pred_by_pn.get(g.part_number, [])
            p = matches[index]
            if p is None and candidates:
                p = candidates.pop(0)
            if p is None:
                doc_records_exact = False
                continue
            matched_records += 1
            for name in RECORD_FIELDS:
                same = getattr(p, name) == getattr(g, name)
                per_field[name][0] += same
                field_ok += same
                doc_records_exact &= same
            for name in PROVENANCE_FIELDS:
                if name in g.provenance:
                    same = p.provenance.get(name) == g.provenance[name]
                    prov_ok += same
                    doc_records_exact &= same
        success = (
            s_ok
            and c_ok
            and doc_records_exact
            and (doc.layout_hint is None or result.layout_hint == doc.layout_hint)
        )
        docs_ok += success
        details.append(
            {
                "path": doc.path,
                "success": success,
                "strategy": result.decision.strategy.value,
                "expected_strategy": doc.expected_strategy,
                "codes": list(predicted_codes),
                "expected_codes": sorted(doc.expected_codes),
                "records": len(predicted),
                "expected_records": len(doc.records),
            }
        )
    false_positives = predicted_records - matched_records
    metrics: dict[str, object] = {
        "documents": len(gold),
        "results_unscored": len(by_path.keys() - gold_paths),
        "gold_missing": len(gold_paths - by_path.keys()),
        "document_success_rate": _ratio(docs_ok, len(gold)),
        "strategy_accuracy": _ratio(strategy_ok, len(gold)),
        "failure_class_accuracy": _ratio(codes_ok, len(gold)),
        "layout_hint_accuracy": _ratio(layout_ok, layout_total),
        "records_expected": expected_records,
        "records_predicted": predicted_records,
        "records_matched": matched_records,
        "record_precision": _ratio(matched_records, predicted_records),
        "record_recall": _ratio(matched_records, expected_records),
        "false_positive_rate": _ratio(false_positives, predicted_records),
        "field_exact_match": _ratio(field_ok, field_total),
        "field_exact_match_by_field": {
            name: _ratio(ok, total) for name, (ok, total) in per_field.items()
        },
        "provenance_accuracy": _ratio(prov_ok, prov_total),
        "assessment_outcomes": {
            "candidates": sum(outcome_counts.values()),
            **outcome_counts,
        },
        "details": details,
    }
    if error_rates:
        metrics["record_miss_rate"] = _ratio(expected_records - matched_records, expected_records)
        metrics["field_error_rate"] = _ratio(field_total - field_ok, field_total)
    return metrics
