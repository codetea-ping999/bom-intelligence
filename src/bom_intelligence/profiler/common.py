"""Shared profiler types."""

from __future__ import annotations

import zipfile
from typing import BinaryIO

from pydantic import BaseModel, ConfigDict

from bom_intelligence.models.diagnostics import FailureCode
from bom_intelligence.models.document import DocumentType

OLE_MAGIC = bytes.fromhex("D0CF11E0A1B11AE1")
MAX_ARCHIVE_BYTES = 128 * 1024**2
MAX_MEMBER_BYTES = 64 * 1024**2
MAX_EXPANDED_BYTES = 256 * 1024**2
MAX_ARCHIVE_MEMBERS = 4096


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ReadError(_Model):
    """Why a document could not be profiled at all."""

    code: FailureCode
    message: str


class ProfileBase(_Model):
    """Fields every document profile shares, whatever its format."""

    kind: str
    file: str
    document_type: DocumentType
    read_error: ReadError | None = None
    layout_hint: str = "no_bom_content"

    def stats(self) -> dict[str, int | float]:
        """Small numeric summary kept in pipeline results."""
        return {}


class KeywordHit(_Model):
    category: str
    alias: str
    exact: bool
    text: str
    sheet: str | None = None
    cell: str | None = None
    slide: int | None = None
    shape_id: int | None = None


def inspect_office_stream(stream: BinaryIO) -> tuple[list[str], ReadError | None]:
    """Check archive metadata before any parser expands Office package contents."""
    try:
        size = stream.seek(0, 2)
        stream.seek(0)
        if stream.read(8) == OLE_MAGIC:
            return [], ReadError(
                code=FailureCode.PASSWORD_PROTECTED,
                message="OOXML file is an encrypted OLE container (password protected)",
            )
        if size > MAX_ARCHIVE_BYTES:
            return [], _archive_limit("compressed size")
        with zipfile.ZipFile(stream) as archive:
            members = archive.infolist()
            if len(members) > MAX_ARCHIVE_MEMBERS:
                return [], _archive_limit("number of entries")
            if any(member.file_size > MAX_MEMBER_BYTES for member in members):
                return [], _archive_limit("expanded entry size")
            if sum(member.file_size for member in members) > MAX_EXPANDED_BYTES:
                return [], _archive_limit("total expanded size")
            if any(member.flag_bits & 1 for member in members):
                return [], ReadError(
                    code=FailureCode.PASSWORD_PROTECTED,
                    message="Office package has encrypted entries",
                )
            names = [member.filename for member in members]
            if len(set(names)) != len(names):
                return [], ReadError(
                    code=FailureCode.UNREADABLE_FILE,
                    message="Office package contains duplicate entry names",
                )
            return names, None
    except (OSError, UnicodeError, zipfile.BadZipFile):
        return [], ReadError(
            code=FailureCode.UNREADABLE_FILE, message="not a valid OOXML (ZIP) package"
        )
    finally:
        stream.seek(0)


def _archive_limit(reason: str) -> ReadError:
    return ReadError(
        code=FailureCode.RESOURCE_LIMIT, message=f"Office package exceeds {reason} limit"
    )


def clip(text: str, limit: int = 200) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def range_bounds(a1: str) -> tuple[int, int, int, int]:
    """(min_col, min_row, max_col, max_row) for an A1 cell or range."""
    from openpyxl.utils import range_boundaries

    b = range_boundaries(a1)
    min_col, min_row = int(b[0] or 1), int(b[1] or 1)
    max_col, max_row = int(b[2] or min_col), int(b[3] or min_row)
    return min_col, min_row, max_col, max_row


def ranges_intersect(a: str, b: str) -> bool:
    a0, a1, a2, a3 = range_bounds(a)
    b0, b1, b2, b3 = range_bounds(b)
    return a0 <= b2 and b0 <= a2 and a1 <= b3 and b1 <= a3
