"""Score previously adjudicated record candidates against another batch export."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from bom_intelligence.file_io import open_regular_file
from bom_intelligence.models.bom import BOMRecord, CostInfo, ScheduleInfo, SourceReference
from bom_intelligence.pipeline.run import DocumentResult
from bom_intelligence.review import Action, ReviewEvent, ValueCorrection

LocationKey = tuple[object, ...]
Outcome = Literal["passed", "failed", "unscored"]


def load_review_events(path: Path) -> list[ReviewEvent]:
    events: list[ReviewEvent] = []
    identifiers: set[str] = set()
    with open_regular_file(path) as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                event = ReviewEvent.model_validate_json(line)
            except ValidationError as exc:
                raise ValueError(f"invalid review decision on line {line_number}") from exc
            if event.item_id in identifiers:
                raise ValueError(f"duplicate review decision on line {line_number}")
            events.append(event)
            identifiers.add(event.item_id)
    if not events:
        raise ValueError("the export contains no review decisions")
    return events


def _location(source: SourceReference | None) -> LocationKey | None:
    if source is None or all(
        value is None for value in (source.cell_range, source.shape_id, source.bbox)
    ):
        return None
    return (
        source.file_sha256,
        source.document_type,
        source.sheet,
        source.slide,
        source.page,
        source.cell_range,
        source.shape_id,
        source.table_cell,
        source.bbox,
    )


def _record_values(record: BOMRecord, *, check_locations: bool) -> tuple[object, ...]:
    locations = _location if check_locations else lambda _: None
    part = record.part
    costs = Counter(
        (item.value, item.currency, item.cost_type, item.unit_basis, locations(item.source))
        for item in record.costs
    )
    schedules = Counter(
        (item.date, item.range_start, item.range_end, item.milestone_type, locations(item.source))
        for item in record.schedules
    )
    return part.part_number, part.part_name, part.supplier, part.category, costs, schedules


def _correction_outcome(
    expected: BOMRecord, rows: Sequence[BOMRecord], correction: ValueCorrection
) -> tuple[Outcome, str]:
    keys = correction.field.split(".")
    if keys[0] == "part":
        if len(rows) != 1:
            return "failed", "record_missing_or_ambiguous"
        expected_value = getattr(expected.part, keys[1])
        actual_value = getattr(rows[0].part, keys[1])
    else:
        want: tuple[CostInfo, ...] | tuple[ScheduleInfo, ...]
        got: tuple[CostInfo, ...] | tuple[ScheduleInfo, ...]
        want = expected.costs if keys[0] == "costs" else expected.schedules
        entry = want[int(keys[1])]
        location = _location(entry.source)
        if location is None:
            return "unscored", "reference_field_has_no_location"
        if len(rows) != 1:
            return "failed", "record_missing_or_ambiguous"
        got = rows[0].costs if keys[0] == "costs" else rows[0].schedules
        candidates = [item for item in got if _location(item.source) == location]
        if len(candidates) != 1:
            return "failed", "corrected_field_missing_or_ambiguous"
        expected_value = getattr(entry, keys[2])
        actual_value = getattr(candidates[0], keys[2])
    if actual_value == expected_value:
        return "passed", "corrected_value_matched"
    return "failed", "corrected_value_differs"


def _anchor(event: ReviewEvent) -> LocationKey | None:
    item = event.original
    if item.sha256 is None or item.record is None:
        return None
    location = _location(item.record.part.source)
    return location if location is not None and location[0] == item.sha256 else None


def _outcome(
    event: ReviewEvent,
    document: DocumentResult | None,
    anchor: LocationKey | None,
    overlapping: bool,
    candidates: Sequence[BOMRecord],
) -> tuple[Outcome, str]:
    item = event.original
    record = item.record
    action = event.decision.action
    if record is None or action is Action.UNSUPPORTED:
        return "unscored", "outside_record_evaluation"
    if anchor is None:
        return "unscored", "reference_record_has_no_location"
    if overlapping:
        return "unscored", "overlapping_review_decisions"
    if document is None:
        return "unscored", "document_missing"
    if document.sha256 != item.sha256:
        return "unscored", "source_hash_changed"
    if action is Action.REJECT:
        original_values = _record_values(record, check_locations=False)
        if any(_record_values(row, check_locations=False) == original_values for row in candidates):
            return "failed", "rejected_candidate_repeated"
        return "passed", "rejected_candidate_not_repeated"
    if action is Action.ACCEPT:
        if len(candidates) != 1:
            return "failed", "record_missing_or_ambiguous"
        if _record_values(candidates[0], check_locations=True) == _record_values(
            record, check_locations=True
        ):
            return "passed", "accepted_record_matched"
        return "failed", "accepted_record_differs"
    correction = event.decision.correction
    assert isinstance(correction, ValueCorrection) and event.corrected_record is not None
    return _correction_outcome(event.corrected_record, candidates, correction)


def evaluate_reviewed(
    results: list[DocumentResult], events: list[ReviewEvent]
) -> dict[str, object]:
    documents = {result.path: result for result in results}
    if len(documents) != len(results):
        raise ValueError("batch results contain duplicate document paths")
    anchors = [_anchor(event) for event in events]
    coverage = Counter(
        (event.original.path, anchor)
        for event, anchor in zip(events, anchors, strict=True)
        if anchor is not None and event.decision.action is not Action.UNSUPPORTED
    )
    predictions: dict[tuple[str, LocationKey], list[BOMRecord]] = defaultdict(list)
    reviewed_paths = {path for path, _ in coverage}
    for path in reviewed_paths.intersection(documents):
        for record in documents[path].records:
            location = _location(record.part.source)
            if location is not None and (path, location) in coverage:
                predictions[(path, location)].append(record)
    totals: Counter[Outcome] = Counter()
    by_action: dict[str, Counter[Outcome]] = {}
    details: list[dict[str, str]] = []
    for event, anchor in zip(events, anchors, strict=True):
        path = event.original.path
        key = (path, anchor) if anchor is not None else None
        outcome, reason = _outcome(
            event,
            documents.get(path),
            anchor,
            key is not None and coverage[key] > 1,
            () if key is None else predictions.get(key, ()),
        )
        action = event.decision.action.value
        totals[outcome] += 1
        by_action.setdefault(action, Counter())[outcome] += 1
        details.append(
            {"item_id": event.item_id, "action": action, "outcome": outcome, "reason": reason}
        )
    return {
        "decisions": len(events),
        "scored": totals["passed"] + totals["failed"],
        "passed": totals["passed"],
        "failed": totals["failed"],
        "unscored": totals["unscored"],
        "by_action": by_action,
        "details": details,
    }
