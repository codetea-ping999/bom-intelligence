"""Register and verify externally converted Office files without running a converter."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from hashlib import file_digest
from pathlib import Path
from xml.etree.ElementTree import ParseError, fromstring
from zipfile import BadZipFile, ZipFile
from zlib import error as CompressionError

from bom_intelligence.file_io import open_regular_file, sha256_file
from bom_intelligence.models.conversion import (
    LEGACY_OUTPUTS,
    ConversionCheck,
    ConversionIssue,
    ConversionRecord,
    relative_conversion_path,
)
from bom_intelligence.profiler.common import inspect_office_stream
from bom_intelligence.scanner.inventory import InventoryEntry

_CONTENT_TYPES = "[Content_Types].xml"
_MAX_CONTENT_TYPES_BYTES = 256 * 1024
_MAIN_PARTS = {
    ".xlsx": ("xl/workbook.xml", "spreadsheetml.sheet.main+xml"),
    ".pptx": ("ppt/presentation.xml", "presentationml.presentation.main+xml"),
}
_CONTENT_TYPE_PREFIX = "application/vnd.openxmlformats-officedocument."


def _local_path(root: Path, relative: str) -> Path:
    path = root / relative_conversion_path(relative)
    if path.resolve(strict=True) != path:
        raise ValueError("conversion paths must not traverse a symbolic link")
    return path


def _converted_hash(path: Path) -> str:
    part, content_type = _MAIN_PARTS[path.suffix.lower()]
    with open_regular_file(path) as stream:
        members, error = inspect_office_stream(stream)
        if error is not None:
            raise ValueError(error.message)
        if part not in members or _CONTENT_TYPES not in members:
            raise ValueError("converted package is missing its expected Office main part")
        for member in members:
            normalized = member.casefold()
            if normalized.rsplit("/", 1)[-1].startswith("vbaproject") or normalized.startswith(
                ("xl/macrosheets/", "xl/intlmacrosheets/")
            ):
                raise ValueError("converted package contains a macro part")
        with ZipFile(stream) as archive:
            manifest = archive.getinfo(_CONTENT_TYPES)
            if manifest.file_size > _MAX_CONTENT_TYPES_BYTES:
                raise ValueError("converted package has an oversized content type manifest")
            text = archive.read(manifest).decode("utf-8-sig")
            if "<!DOCTYPE" in text or "<!ENTITY" in text:
                raise ValueError("converted package declares XML entities")
            declarations = fromstring(text)
        types = [child.get("ContentType", "") for child in declarations]
        if any("macro" in value.casefold() or "vba" in value.casefold() for value in types):
            raise ValueError("converted package declares a macro content type")
        if not any(
            child.get("PartName") == f"/{part}"
            and child.get("ContentType") == f"{_CONTENT_TYPE_PREFIX}{content_type}"
            for child in declarations
        ):
            raise ValueError("converted package is not the expected macro-free Office format")
        stream.seek(0)
        return file_digest(stream, "sha256").hexdigest()


def record_conversion(
    root: Path,
    original: str,
    converted: str,
    *,
    tool: str,
    tool_version: str,
) -> ConversionRecord:
    root = root.resolve()
    original_path = _local_path(root, original)
    converted_path = _local_path(root, converted)
    if LEGACY_OUTPUTS.get(original_path.suffix.lower()) != converted_path.suffix.lower():
        raise ValueError("register .xls to .xlsx or .ppt to .pptx conversions")
    try:
        converted_hash = _converted_hash(converted_path)
    except (ParseError, BadZipFile, RuntimeError, CompressionError) as exc:
        raise ValueError("converted Office package could not be verified") from exc
    return ConversionRecord(
        original_path=original,
        original_sha256=sha256_file(original_path),
        converted_path=converted,
        converted_sha256=converted_hash,
        tool=tool,
        tool_version=tool_version,
        recorded_at=datetime.now(UTC),
    )


def ordered_conversions(records: Iterable[ConversionRecord]) -> tuple[ConversionRecord, ...]:
    ordered = tuple(sorted(records, key=lambda record: record.original_path))
    if len({record.original_path for record in ordered}) != len(ordered) or len(
        {record.converted_path for record in ordered}
    ) != len(ordered):
        raise ValueError("each input path may appear in only one conversion record")
    return ordered


def check_conversions(
    root: Path, records: tuple[ConversionRecord, ...], entries: Iterable[InventoryEntry]
) -> tuple[ConversionCheck, ...]:
    if not records:
        return ()
    by_path = {entry.path: entry for entry in entries if not entry.error and entry.sha256}
    checks = []
    for record in records:
        issues = []
        original = by_path.get(record.original_path)
        if original is None:
            issues.append(ConversionIssue.ORIGINAL_UNAVAILABLE)
        elif original.sha256 != record.original_sha256:
            issues.append(ConversionIssue.ORIGINAL_HASH_CHANGED)
        converted = by_path.get(record.converted_path)
        if converted is None:
            issues.append(ConversionIssue.CONVERTED_UNAVAILABLE)
        elif converted.sha256 != record.converted_sha256:
            issues.append(ConversionIssue.CONVERTED_HASH_CHANGED)
        else:
            try:
                path = _local_path(root, record.converted_path)
                if _converted_hash(path) != record.converted_sha256:
                    issues.append(ConversionIssue.CONVERTED_HASH_CHANGED)
            except (OSError, ValueError, ParseError, BadZipFile, RuntimeError, CompressionError):
                issues.append(ConversionIssue.INVALID_OFFICE_PACKAGE)
        checks.append(ConversionCheck(record=record, issues=tuple(issues)))
    return tuple(checks)
