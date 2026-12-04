"""Open regular source files without following a symlink or blocking on a pipe."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import file_digest
from io import BufferedReader
from pathlib import Path


class NotRegularFileError(OSError):
    """The source is a symlink, device, pipe, or other non-regular input."""


@contextmanager
def open_regular_file(path: Path) -> Iterator[BufferedReader]:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise NotRegularFileError("source must be a regular file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags | getattr(os, "O_BINARY", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise NotRegularFileError("source must be a regular file")
        stream = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with stream:
        yield stream


def sha256_file(path: Path) -> str:
    with open_regular_file(path) as handle:
        return file_digest(handle, "sha256").hexdigest()


def write_new_private_text(path: Path, text: str) -> None:
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
