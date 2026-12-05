"""Contracts for recording operator-supervised legacy Office conversion."""

from __future__ import annotations

from enum import StrEnum
from pathlib import PurePosixPath, PureWindowsPath
from typing import Annotated, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    StringConstraints,
    field_validator,
    model_validator,
)

Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
ToolLabel = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
LEGACY_OUTPUTS = {".xls": ".xlsx", ".ppt": ".pptx"}


def relative_conversion_path(value: str) -> str:
    path = PurePosixPath(value)
    if (
        not path.name
        or path.is_absolute()
        or ".." in path.parts
        or path.as_posix() != value
        or PureWindowsPath(value).drive
        or "\\" in value
        or not value.isprintable()
    ):
        raise ValueError("use a canonical POSIX path relative to the run input directory")
    return value


class ConversionRecord(BaseModel):
    """Operator-reported tool lineage and SHA-256 identities for one converted file."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: Literal[1] = 1
    original_path: str
    original_sha256: Sha256
    converted_path: str
    converted_sha256: Sha256
    tool: ToolLabel
    tool_version: ToolLabel
    recorded_at: AwareDatetime

    @field_validator("original_path", "converted_path")
    @classmethod
    def _relative(cls, value: str) -> str:
        return relative_conversion_path(value)

    @field_validator("tool", "tool_version")
    @classmethod
    def _printable(cls, value: str) -> str:
        if not value.isprintable():
            raise ValueError("tool names and versions must be printable")
        return value

    @model_validator(mode="after")
    def _pair(self) -> Self:
        source = PurePosixPath(self.original_path).suffix.lower()
        target = PurePosixPath(self.converted_path).suffix.lower()
        if LEGACY_OUTPUTS.get(source) != target:
            raise ValueError("register .xls to .xlsx or .ppt to .pptx conversions")
        if self.original_sha256 == self.converted_sha256:
            raise ValueError("conversion output has identical bytes to the original")
        return self


class ConversionIssue(StrEnum):
    ORIGINAL_UNAVAILABLE = "original_unavailable"
    ORIGINAL_HASH_CHANGED = "original_hash_changed"
    CONVERTED_UNAVAILABLE = "converted_unavailable"
    CONVERTED_HASH_CHANGED = "converted_hash_changed"
    INVALID_OFFICE_PACKAGE = "invalid_office_package"


class ConversionCheck(BaseModel):
    """Verification of one declared pair against the current run input."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    record: ConversionRecord
    issues: tuple[ConversionIssue, ...] = ()
