"""Durable checkpoints and atomic batch export helpers."""

from __future__ import annotations

import os
import sqlite3
import tempfile
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path

CHECKPOINT_FILE = "checkpoints.sqlite3"


class RunBusyError(ValueError):
    """A concurrent operation holds a lock on the run."""


@contextmanager
def open_checkpoints(directory: Path) -> Iterator[sqlite3.Connection]:
    """Hold a single-writer lock across checkpoint commits and export."""
    path = directory / CHECKPOINT_FILE
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(fd)
    with closing(sqlite3.connect(path, timeout=0)) as db:
        try:
            db.execute("PRAGMA locking_mode = EXCLUSIVE")
            db.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                raise RunBusyError("another process is using this run directory") from exc
            raise
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS run (id INTEGER PRIMARY KEY, manifest TEXT)")
            db.execute(
                """CREATE TABLE IF NOT EXISTS document (
                    path TEXT PRIMARY KEY,
                    sha256 TEXT,
                    result TEXT NOT NULL,
                    duration_ms INTEGER NOT NULL
                )"""
            )
        yield db


@contextmanager
def hold_checkpoint_read_lock(directory: Path) -> Iterator[None]:
    """Keep a completed snapshot from being replaced during a short operation."""
    uri = (directory / CHECKPOINT_FILE).absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db:
        try:
            db.execute("BEGIN")
            db.execute("SELECT id FROM run LIMIT 1").fetchone()
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                raise RunBusyError("another process is using this run directory") from exc
            raise
        yield


def atomic_export(path: Path, write: Callable[[Path], object]) -> None:
    """Keep the previous export readable if writing a replacement fails."""
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    os.close(fd)
    temporary = Path(name)
    try:
        write(temporary)
        with temporary.open("r+b") as handle:
            os.fsync(handle.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
