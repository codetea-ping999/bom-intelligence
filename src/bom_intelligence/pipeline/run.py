"""Run batches with durable per-document checkpoints and atomic file exports."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import platform
import sqlite3
import subprocess
import time
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from bom_intelligence import __version__
from bom_intelligence.conversion import check_conversions, ordered_conversions
from bom_intelligence.extractor.excel import PARSER_VERSION as EXCEL_VERSION
from bom_intelligence.extractor.ocr import tesseract_version, validate_language
from bom_intelligence.extractor.powerpoint import PARSER_VERSION as POWERPOINT_VERSION
from bom_intelligence.extractor.spatial import PDF_PARSER_VERSION
from bom_intelligence.models.conversion import ConversionCheck, ConversionRecord
from bom_intelligence.models.diagnostics import FailureCode, Severity
from bom_intelligence.pipeline.adapters import default_registry
from bom_intelligence.pipeline.checkpoint import CHECKPOINT_FILE, atomic_export, open_checkpoints
from bom_intelligence.pipeline.contracts import AdapterRegistry, RouteStrategy, StrategyDecision
from bom_intelligence.pipeline.document import DocumentResult as DocumentResult
from bom_intelligence.pipeline.document import _internal_error
from bom_intelligence.pipeline.document import process_document as process_document
from bom_intelligence.scanner.inventory import (
    DIRECTORY_UNREADABLE,
    InventoryEntry,
    scan_directory,
    write_inventory_jsonl,
)
from bom_intelligence.validator import AssessmentStatus, RoutingPolicy
from bom_intelligence.vocabulary import FieldCategory, Vocabulary, default_vocabulary

RESULTS_FILE = "results.jsonl"
RECORDS_FILE = "records.jsonl"
INVENTORY_FILE = "inventory.jsonl"
RUN_FILE = "run.json"
RUN_DOCUMENTS_FILE = "run-documents.jsonl"


class RunEventSink(Protocol):
    def __call__(self, event: dict[str, object], /) -> None: ...


class _RunConfiguration(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    input_root: str
    policy: RoutingPolicy
    aliases: tuple[tuple[str, FieldCategory, str, str | None], ...]
    resumable: bool
    profilers: tuple[str, ...]
    extractors: tuple[str, ...]
    conversion_records: tuple[ConversionRecord, ...] = ()
    ocr_language: str | None = None


class _Runtime(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    tool_version: str
    source_sha256: str
    git_commit: str | None
    python: str
    dependency_versions: dict[str, str]
    parser_versions: dict[str, str]


class _RunManifest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str
    started_at: dt.datetime
    runtime: _Runtime
    configuration: _RunConfiguration


@dataclass(frozen=True)
class _CompletedDocument:
    result: DocumentResult
    duration_ms: int
    reused: bool


def analyze_directory(
    root: Path,
    output_dir: Path,
    registry: AdapterRegistry | None = None,
    *,
    policy: RoutingPolicy | None = None,
    vocabulary: Vocabulary | None = None,
    event_sink: RunEventSink | None = None,
    conversion_records: Iterable[ConversionRecord] = (),
    ocr_language: str | None = None,
) -> list[DocumentResult]:
    root = root.resolve()
    if not root.is_dir():
        raise NotADirectoryError(str(root))
    output_dir = output_dir.resolve()
    if output_dir == root:
        raise ValueError("run directory must differ from the input directory")
    resumable = registry is None
    if registry is not None and vocabulary is not None:
        raise ValueError("set custom vocabulary on the supplied adapter registry")
    if ocr_language is not None:
        if registry is not None:
            raise ValueError("configure OCR on the supplied adapter registry")
        validate_language(ocr_language)
    vocabulary = vocabulary or default_vocabulary()
    registry = registry or default_registry(vocabulary, ocr_language=ocr_language)
    configuration = _RunConfiguration(
        input_root=str(root),
        policy=policy or RoutingPolicy(),
        aliases=tuple((key, *entry) for key, entry in vocabulary.entries.items())
        if resumable
        else (),
        resumable=resumable,
        profilers=tuple(adapter.name for adapter in registry.profilers),
        extractors=tuple(adapter.name for adapter in registry.extractors),
        conversion_records=ordered_conversions(conversion_records),
        ocr_language=ocr_language,
    )
    runtime = _runtime_for(ocr_language)
    output_dir.mkdir(parents=True, exist_ok=True)
    with open_checkpoints(output_dir) as db:
        previous = _load_manifest(db)
        if previous is None:
            manifest = _RunManifest(
                run_id=uuid4().hex,
                started_at=dt.datetime.now(dt.UTC),
                runtime=runtime,
                configuration=configuration,
            )
            with db:
                db.execute("INSERT INTO run VALUES (1, ?)", (manifest.model_dump_json(),))
        else:
            manifest = previous
            if not configuration.resumable or configuration != manifest.configuration:
                raise ValueError(
                    "run configuration differs or uses custom adapters; use a new directory"
                )
            _check_runtime(manifest, runtime)
        return _execute_run(db, output_dir, manifest, registry, event_sink=event_sink)


def resume_directory(
    output_dir: Path,
    *,
    retry_failed: bool = False,
    retry_files: Iterable[str] = (),
    event_sink: RunEventSink | None = None,
) -> list[DocumentResult]:
    """Resume with the original aliases and policy, even if their source files moved."""
    output_dir = output_dir.resolve()
    if not (output_dir / CHECKPOINT_FILE).is_file():
        raise ValueError("run has no checkpoints; start it with 'bom analyze'")
    with open_checkpoints(output_dir) as db:
        manifest = _load_manifest(db)
        if manifest is None or not manifest.configuration.resumable:
            raise ValueError("run cannot be resumed with the built-in adapters")
        ocr_language = manifest.configuration.ocr_language
        _check_runtime(manifest, _runtime_for(ocr_language))
        vocabulary = Vocabulary(
            {
                key: (category, alias, subtype)
                for key, category, alias, subtype in manifest.configuration.aliases
            }
        )
        return _execute_run(
            db,
            output_dir,
            manifest,
            default_registry(vocabulary, ocr_language=ocr_language),
            retry_failed=retry_failed,
            retry_files=frozenset(retry_files),
            event_sink=event_sink,
        )


def _current_runtime() -> _Runtime:
    package = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    for path in sorted(package.rglob("*.py")):
        digest.update(path.relative_to(package).as_posix().encode())
        digest.update(b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    commit = None
    checkout = package.parents[1]
    if (checkout / ".git").exists():
        with suppress(OSError, subprocess.SubprocessError):
            commit = subprocess.check_output(
                ["git", "-C", str(checkout), "rev-parse", "HEAD"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2,
            ).strip()
    return _Runtime(
        tool_version=__version__,
        source_sha256=digest.hexdigest(),
        git_commit=commit,
        python=platform.python_version(),
        dependency_versions={
            name: version(name)
            for name in ("openpyxl", "pydantic", "python-pptx", "pypdfium2", "pillow")
        },
        parser_versions={
            "excel-table": EXCEL_VERSION,
            "ppt-table": POWERPOINT_VERSION,
            "pdf-table": PDF_PARSER_VERSION,
        },
    )


def _runtime_for(ocr_language: str | None) -> _Runtime:
    runtime = _current_runtime()
    if ocr_language is None:
        return runtime
    return runtime.model_copy(
        update={
            "dependency_versions": {**runtime.dependency_versions, "tesseract": tesseract_version()}
        }
    )


def _load_manifest(db: sqlite3.Connection) -> _RunManifest | None:
    row = db.execute("SELECT manifest FROM run WHERE id = 1").fetchone()
    return None if row is None else _RunManifest.model_validate_json(row[0])


def _check_runtime(manifest: _RunManifest, current: _Runtime) -> None:
    if manifest.runtime.model_dump(exclude={"git_commit"}) != current.model_dump(
        exclude={"git_commit"}
    ):
        raise ValueError("tool or runtime version differs from the saved run; use a new directory")


def _execute_run(
    db: sqlite3.Connection,
    output_dir: Path,
    manifest: _RunManifest,
    registry: AdapterRegistry,
    *,
    retry_failed: bool = False,
    retry_files: frozenset[str] = frozenset(),
    event_sink: RunEventSink | None = None,
) -> list[DocumentResult]:
    def emit(stage: str, event: str, **fields: object) -> None:
        if event_sink is not None:
            event_sink(
                {
                    "timestamp": dt.datetime.now(dt.UTC).isoformat(),
                    "run_id": manifest.run_id,
                    "stage": stage,
                    "event": event,
                    **fields,
                }
            )

    started = time.monotonic()
    root = Path(manifest.configuration.input_root)
    emit("scan", "started")
    entries = scan_directory(root, exclude=output_dir)
    missing_retry_paths = retry_files - {entry.path for entry in entries}
    if missing_retry_paths:
        raise ValueError("retry paths must match entries in the input inventory")
    conversions = check_conversions(root, manifest.configuration.conversion_records, entries)
    conversion_by_path = {
        path: check
        for check in conversions
        for path in (check.record.original_path, check.record.converted_path)
    }
    emit("scan", "completed", documents=len(entries))
    _export_manifest(output_dir, manifest, len(entries), conversions, completed_at=None)
    documents = []
    for entry in entries:
        documents.append(
            _process_entry(
                db,
                root,
                entry,
                registry,
                manifest.configuration.policy,
                emit,
                retry_failed=retry_failed,
                retry_file=entry.path in retry_files,
                conversion=conversion_by_path.get(entry.path),
            )
        )

    active_paths = {entry.path for entry in entries}
    # An unreadable subtree cannot confirm that its previous files were deleted.
    unreadable_prefixes = tuple(
        entry.path.removeprefix("./")
        for entry in entries
        if entry.error is not None and entry.error.code == DIRECTORY_UNREADABLE
    )
    stale_paths = [
        (path,)
        for (path,) in db.execute("SELECT path FROM document")
        if path not in active_paths and not path.startswith(unreadable_prefixes)
    ]
    with db:
        db.executemany("DELETE FROM document WHERE path = ?", stale_paths)
    results = [completed.result for completed in documents]
    atomic_export(output_dir / INVENTORY_FILE, lambda path: write_inventory_jsonl(entries, path))
    write_results(results, output_dir)
    _write_run_documents(output_dir, documents)
    _export_manifest(
        output_dir, manifest, len(entries), conversions, completed_at=dt.datetime.now(dt.UTC)
    )
    emit("export", "completed", documents=len(results), duration_ms=_elapsed_ms(started))
    return results


class _EmitEvent(Protocol):
    def __call__(self, stage: str, event: str, **fields: object) -> None: ...


def _process_entry(
    db: sqlite3.Connection,
    root: Path,
    entry: InventoryEntry,
    registry: AdapterRegistry,
    policy: RoutingPolicy,
    emit: _EmitEvent,
    *,
    retry_failed: bool,
    retry_file: bool,
    conversion: ConversionCheck | None,
) -> _CompletedDocument:
    def on_stage(stage: str) -> None:
        emit(stage, "started", path=entry.path, sha256=entry.sha256)

    on_stage("document")
    completed = _checkpoint_document(
        db,
        root,
        entry,
        registry,
        policy,
        retry_failed=retry_failed,
        retry_file=retry_file,
        on_stage=on_stage,
        conversion=conversion,
    )
    emit(
        "document",
        "reused" if completed.reused else "completed",
        path=entry.path,
        sha256=entry.sha256,
        strategy=completed.result.decision.strategy,
        outcome=_outcome(completed.result),
        duration_ms=completed.duration_ms,
        codes=[diagnostic.code for diagnostic in completed.result.diagnostics],
    )
    return completed


def _checkpoint_document(
    db: sqlite3.Connection,
    root: Path,
    entry: InventoryEntry,
    registry: AdapterRegistry,
    policy: RoutingPolicy,
    *,
    retry_failed: bool,
    retry_file: bool,
    on_stage: Callable[[str], None],
    conversion: ConversionCheck | None,
) -> _CompletedDocument:
    cached = db.execute(
        "SELECT sha256, result, duration_ms FROM document WHERE path = ?", (entry.path,)
    ).fetchone()
    if (
        not retry_file
        and entry.error is None
        and entry.sha256 is not None
        and cached is not None
        and cached[0] == entry.sha256
    ):
        result = DocumentResult.model_validate_json(cached[1])
        if result.conversion == conversion and not (retry_failed and _outcome(result) == "failed"):
            result = result.model_copy(update={"duplicate_group": entry.duplicate_group})
            return _CompletedDocument(result, cached[2], reused=True)
    started = time.monotonic()
    try:
        result = process_document(
            root, entry, registry, policy=policy, on_stage=on_stage, conversion=conversion
        )
    except Exception as exc:
        result = DocumentResult(
            path=entry.path,
            document_type=entry.document_type,
            sha256=entry.sha256,
            size_bytes=entry.size_bytes,
            duplicate_group=entry.duplicate_group,
            profiler=None,
            profile_kind=None,
            layout_hint=None,
            profile_stats={},
            diagnostics=(_internal_error(entry, exc),),
            conversion=conversion,
            decision=StrategyDecision(
                strategy=RouteStrategy.HUMAN_REVIEW,
                reasons=(FailureCode.UNKNOWN,),
                explanation="Unexpected failure during document processing.",
            ),
        )
    duration = _elapsed_ms(started)
    with db:
        db.execute(
            "INSERT OR REPLACE INTO document VALUES (?, ?, ?, ?)",
            (entry.path, entry.sha256, result.model_dump_json(), duration),
        )
    return _CompletedDocument(result, duration, reused=False)


def _elapsed_ms(started: float) -> int:
    return round((time.monotonic() - started) * 1000)


def _outcome(result: DocumentResult) -> str:
    if any(diagnostic.severity is Severity.ERROR for diagnostic in result.diagnostics):
        return "failed"
    if any(assessment.status is AssessmentStatus.ACCEPT for assessment in result.assessments):
        return "accepted"
    if result.decision.strategy is RouteStrategy.UNSUPPORTED:
        return "unsupported"
    return "review"


def _export_manifest(
    directory: Path,
    manifest: _RunManifest,
    count: int,
    conversions: tuple[ConversionCheck, ...],
    *,
    completed_at: dt.datetime | None,
) -> None:
    payload = {
        **manifest.model_dump(mode="json"),
        "tool_version": manifest.runtime.tool_version,
        "documents": count,
        "completed_at": None if completed_at is None else completed_at.isoformat(),
    }
    if conversions:
        payload["conversion_checks"] = [check.model_dump(mode="json") for check in conversions]
    atomic_export(
        directory / RUN_FILE,
        lambda path: path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8"),
    )


def _write_run_documents(output_dir: Path, documents: list[_CompletedDocument]) -> None:
    def write(path: Path) -> None:
        with path.open("w", encoding="utf-8", newline="\n") as handle:
            for document in documents:
                result = document.result
                payload = {
                    "path": result.path,
                    "sha256": result.sha256,
                    "strategy": result.decision.strategy,
                    "outcome": _outcome(result),
                    "profiler": result.profiler,
                    "extractor": result.extractor,
                    "parser_versions": sorted({r.metadata.parser_version for r in result.records}),
                    "diagnostic_codes": [diagnostic.code for diagnostic in result.diagnostics],
                    "duration_ms": document.duration_ms,
                    "reused": document.reused,
                }
                handle.write(json.dumps(payload) + "\n")

    atomic_export(output_dir / RUN_DOCUMENTS_FILE, write)


def write_results(results: Iterable[DocumentResult], output_dir: Path) -> None:
    documents = list(results)

    def write_candidates(path: Path) -> None:
        with path.open("w", encoding="utf-8", newline="\n") as handle:
            for result in documents:
                handle.write(result.model_dump_json() + "\n")

    def write_accepted(path: Path) -> None:
        with path.open("w", encoding="utf-8", newline="\n") as handle:
            for result in documents:
                for record, assessment in zip(result.records, result.assessments, strict=True):
                    if assessment.status is AssessmentStatus.ACCEPT:
                        handle.write(record.model_dump_json() + "\n")

    atomic_export(output_dir / RESULTS_FILE, write_candidates)
    atomic_export(output_dir / RECORDS_FILE, write_accepted)


def read_results(output_dir: Path) -> list[DocumentResult]:
    manifest_path = output_dir / RUN_FILE
    original_manifest = _manifest_bytes(manifest_path)
    if original_manifest is not None:
        manifest = json.loads(original_manifest)
        if "completed_at" in manifest and manifest["completed_at"] is None:
            raise ValueError("run exports are incomplete; finish the batch with 'bom resume'")
    with (output_dir / RESULTS_FILE).open(encoding="utf-8") as handle:
        documents = [DocumentResult.model_validate_json(line) for line in handle if line.strip()]
    if _manifest_bytes(manifest_path) != original_manifest:
        raise ValueError("run exports changed while reading them; retry after the batch stops")
    return documents


def _manifest_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None
