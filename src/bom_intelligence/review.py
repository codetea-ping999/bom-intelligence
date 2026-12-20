"""Build a queue from finished runs and persist adjudication for later evaluation."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager, nullcontext
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StringConstraints,
    model_serializer,
    model_validator,
)

from bom_intelligence.extractor.semantic import SemanticExtractionResult, SemanticRequest
from bom_intelligence.file_io import write_new_private_text
from bom_intelligence.models.bom import BOMRecord, CostType, ExtractionEvidence, MilestoneType
from bom_intelligence.models.diagnostics import Diagnostic
from bom_intelligence.models.document import DocumentType
from bom_intelligence.pipeline.checkpoint import (
    CHECKPOINT_FILE,
    RunBusyError,
    hold_checkpoint_read_lock,
)
from bom_intelligence.pipeline.contracts import RouteStrategy
from bom_intelligence.pipeline.run import RUN_FILE, DocumentResult, read_results
from bom_intelligence.validator import AssessmentStatus, RecordAssessment
from bom_intelligence.vocabulary import FieldCategory

AUDIT_FILE = "review.sqlite3"
_SHORT = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
_NOTE = Annotated[str, StringConstraints(strip_whitespace=True, max_length=2_000)]
_VALUE = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1_000)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class MappingBundle(_Model):
    request: SemanticRequest
    result: SemanticExtractionResult

    def save(self, output: Path) -> None:
        write_new_private_text(output, self.model_dump_json(indent=2) + "\n")

    @model_validator(mode="after")
    def _verify(self) -> Self:
        if self.request.request_id != self.result.request_id:
            raise ValueError("mapping request and result IDs differ")
        response = self.result.response
        for candidate in (response.selected, *response.alternatives):
            if candidate is not None and any(
                item not in self.request.evidence for item in candidate.evidence
            ):
                raise ValueError("mapping candidate cites evidence outside its request")
        return self


class ReviewItem(_Model):
    run_id: str
    path: str
    document_type: DocumentType
    sha256: str | None
    strategy: RouteStrategy
    diagnostics: tuple[Diagnostic, ...]
    notes: tuple[str, ...] = ()
    record_index: int | None = None
    record: BOMRecord | None = None
    assessment: RecordAssessment | None = None
    mapping: MappingBundle | None = None
    positioned_evidence: tuple[ExtractionEvidence, ...] = ()

    @model_serializer(mode="wrap")
    def _serialize(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        payload: dict[str, Any] = handler(self)
        if not self.positioned_evidence:
            payload.pop("positioned_evidence", None)
        return payload

    @property
    def id(self) -> str:
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()


class Action(StrEnum):
    ACCEPT = "accept"
    CORRECT = "correct"
    REJECT = "reject"
    UNSUPPORTED = "unsupported"
    ABSTAIN = "abstain"


class ValueCorrection(_Model):
    kind: Literal["value"] = "value"
    field: _SHORT
    value: _VALUE


class MappingCorrection(_Model):
    kind: Literal["mapping"] = "mapping"
    field: FieldCategory
    subtype: _SHORT | None = None
    required_evidence: tuple[Annotated[int, Field(strict=True, ge=1)], ...] = ()

    @model_validator(mode="after")
    def _known_subtype(self) -> Self:
        if len(self.required_evidence) != len(set(self.required_evidence)):
            raise ValueError("required evidence indices must be unique")
        if self.subtype is not None:
            values = {
                FieldCategory.COST: {item.value for item in CostType},
                FieldCategory.SCHEDULE: {item.value for item in MilestoneType},
            }
            if self.subtype not in values.get(self.field, set()):
                raise ValueError("subtype does not match the canonical field")
        return self


class ReviewDecision(_Model):
    action: Action
    reviewer: _SHORT | None = None
    note: _NOTE | None = None
    correction: ValueCorrection | MappingCorrection | None = None

    @model_validator(mode="after")
    def _correction_required(self) -> Self:
        if (self.action is Action.CORRECT) != (self.correction is not None):
            raise ValueError("provide a correction only for the Correct action")
        return self


class ReviewEvent(_Model):
    item_id: str
    submitted_at: datetime
    original: ReviewItem
    decision: ReviewDecision
    corrected_record: BOMRecord | None = None

    @model_validator(mode="after")
    def _verify_recorded_decision(self) -> Self:
        if self.item_id != self.original.id:
            raise ValueError("review item ID does not match the original candidate")
        mapping = self.original.mapping
        if self.decision.action is Action.ABSTAIN and mapping is None:
            raise ValueError("expected abstention applies only to semantic mapping reviews")
        correction = self.decision.correction
        if isinstance(correction, ValueCorrection):
            original_record = self.original.record
            if original_record is None or self.corrected_record != _correct_record(
                original_record, correction
            ):
                raise ValueError("corrected record does not match the recorded value correction")
        elif isinstance(correction, MappingCorrection):
            if self.original.record is not None:
                raise ValueError("a record candidate requires a value correction")
            if correction.required_evidence and (
                mapping is None or max(correction.required_evidence) > len(mapping.request.evidence)
            ):
                raise ValueError("required evidence must be selected from the original request")
        if not isinstance(correction, ValueCorrection) and self.corrected_record is not None:
            raise ValueError("a corrected record requires a value correction")
        return self


class AlreadyReviewedError(ValueError):
    """An immutable queue item already has a reviewer decision."""


class ReviewSnapshotError(ValueError):
    """The original queue can no longer be used for a new decision."""


def editable_fields(record: BOMRecord) -> tuple[str, ...]:
    return (
        "part.part_number",
        "part.part_name",
        "part.supplier",
        "part.category",
        *(
            f"costs.{index}.{field}"
            for index in range(len(record.costs))
            for field in ("value", "currency", "cost_type", "unit_basis")
        ),
        *(
            f"schedules.{index}.{field}"
            for index in range(len(record.schedules))
            for field in ("date", "range_start", "range_end", "milestone_type")
        ),
    )


def _correct_record(record: BOMRecord, correction: ValueCorrection) -> BOMRecord:
    if correction.field not in editable_fields(record):
        raise ValueError("select a canonical field from this candidate")
    data = record.model_dump(mode="json")
    section, *keys = correction.field.split(".")
    if section == "part":
        data[section][keys[0]] = correction.value
    else:
        data[section][int(keys[0])][keys[1]] = correction.value
    return BOMRecord.model_validate(data)


def _items(run_id: str, documents: list[DocumentResult]) -> Iterator[ReviewItem]:
    for doc in documents:
        base = ReviewItem(
            run_id=run_id,
            path=doc.path,
            document_type=doc.document_type,
            sha256=doc.sha256,
            strategy=doc.decision.strategy,
            diagnostics=doc.diagnostics,
            notes=doc.extraction_notes,
        )
        if not doc.records:
            yield base.model_copy(update={"positioned_evidence": doc.positioned_evidence})
            continue
        for index, record in enumerate(doc.records):
            assessment = doc.assessments[index] if index < len(doc.assessments) else None
            if assessment is None or assessment.status is not AssessmentStatus.ACCEPT:
                yield base.model_copy(
                    update={"record_index": index, "record": record, "assessment": assessment}
                )


def _mapping_item(
    run_id: str, documents: list[DocumentResult], bundle: MappingBundle
) -> ReviewItem:
    sources = [item.source for item in bundle.request.evidence]
    matching = [
        doc
        for doc in documents
        if all(
            src.file_sha256 == doc.sha256
            and src.document_type == doc.document_type
            and src.filename in {doc.path, Path(doc.path).name}
            for src in sources
        )
    ]
    if len(matching) > 1:
        matching = [doc for doc in matching if all(src.filename == doc.path for src in sources)]
    if len(matching) != 1:
        raise ValueError("mapping evidence must identify exactly one document in this run")
    doc = matching[0]
    return ReviewItem(
        run_id=run_id,
        path=doc.path,
        document_type=doc.document_type,
        sha256=doc.sha256,
        strategy=doc.decision.strategy,
        diagnostics=doc.diagnostics,
        mapping=bundle,
    )


class ReviewQueue:
    """One local review database per extraction run. Decisions are insert-only."""

    def __init__(self, run_dir: Path, mappings: Sequence[MappingBundle] = ()) -> None:
        self.run_dir = run_dir.resolve()
        self.database = self.run_dir / AUDIT_FILE
        manifest_path = self.run_dir / RUN_FILE
        original_manifest = manifest_path.read_bytes()
        manifest = json.loads(original_manifest)
        run_id = manifest.get("run_id") if isinstance(manifest, dict) else None
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("review requires a run ID from a completed analyze run")
        documents = read_results(self.run_dir)
        if manifest_path.read_bytes() != original_manifest:
            raise ValueError("the run changed while loading its review queue; try again")
        self._manifest = original_manifest
        self._checkpointed = (self.run_dir / CHECKPOINT_FILE).exists()
        self.items = {
            item.id: item
            for item in (
                *_items(run_id, documents),
                *(_mapping_item(run_id, documents, mapping) for mapping in mappings),
            )
        }
        try:
            fd = os.open(self.database, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        with self._connect() as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS review_event (
                    item_id TEXT PRIMARY KEY,
                    event TEXT NOT NULL
                )"""
            )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.database)) as db, db:
            yield db

    def decisions(self) -> dict[str, ReviewEvent]:
        with self._connect() as db:
            events = [
                ReviewEvent.model_validate_json(event)
                for (event,) in db.execute("SELECT event FROM review_event ORDER BY rowid")
            ]
        return {event.item_id: event for event in events}

    @contextmanager
    def _current_snapshot(self) -> Iterator[None]:
        checkpoint_exists = (self.run_dir / CHECKPOINT_FILE).exists()
        if self._checkpointed and not checkpoint_exists:
            raise ReviewSnapshotError("the batch files changed; reopen the review queue")
        lock = hold_checkpoint_read_lock(self.run_dir) if checkpoint_exists else nullcontext()
        try:
            with lock:
                manifest_path = self.run_dir / RUN_FILE
                if manifest_path.read_bytes() != self._manifest:
                    raise ReviewSnapshotError("the batch changed; reopen the review queue")
                yield
        except RunBusyError as exc:
            raise ReviewSnapshotError(
                "the batch is running; reopen review after it finishes"
            ) from exc
        except FileNotFoundError as exc:
            raise ReviewSnapshotError("the batch files changed; reopen the review queue") from exc

    def decide(self, item_id: str, decision: ReviewDecision) -> ReviewEvent:
        item = self.items[item_id]
        mapping_selected = item.mapping is not None and item.mapping.result.response.selected
        if decision.action is Action.ACCEPT and item.record is None and not mapping_selected:
            raise ValueError("this item has no proposed value or mapping to accept")
        correction = decision.correction
        corrected_record = None
        if isinstance(correction, ValueCorrection):
            if item.record is None:
                raise ValueError("this item requires a mapping correction")
            corrected_record = _correct_record(item.record, correction)
        elif correction is not None and item.record is not None:
            raise ValueError("this item requires a value correction")
        event = ReviewEvent(
            item_id=item_id,
            original=item,
            decision=decision,
            submitted_at=datetime.now(UTC),
            corrected_record=corrected_record,
        )
        with self._current_snapshot(), self._connect() as db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO review_event (item_id, event) VALUES (?, ?)",
                (item_id, event.model_dump_json()),
            )
            if inserted.rowcount != 1:
                raise AlreadyReviewedError("a decision is already saved for this item")
        return event

    def export(self, output: Path) -> int:
        events = self.decisions()
        write_new_private_text(
            output, "".join(event.model_dump_json() + "\n" for event in events.values())
        )
        return len(events)
