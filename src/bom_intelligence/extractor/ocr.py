"""Offline Tesseract adapter. Images travel to the local executable on stdin."""

from __future__ import annotations

import re
import shutil
import subprocess
from io import BytesIO

from PIL import Image

from bom_intelligence.profiler.spatial import MAX_WORDS, Word, box

_TSV_LIMIT = 3 * 1024**2
_LANGUAGE = re.compile(r"[a-zA-Z0-9_]+(?:\+[a-zA-Z0-9_]+){0,7}\Z")


class OcrError(ValueError):
    """The local engine is missing or failed to recognize a page."""


def validate_language(language: str) -> str:
    if len(language) > 80 or not _LANGUAGE.fullmatch(language):
        raise ValueError("OCR language must be a Tesseract code such as eng or eng+jpn")
    return language


def tesseract_version() -> str:
    path = shutil.which("tesseract")
    if path is not None:
        try:
            result = subprocess.run([path, "--version"], capture_output=True, timeout=3, check=True)
            return result.stdout.decode("utf-8", errors="replace").splitlines()[0][:160]
        except (OSError, subprocess.SubprocessError, IndexError):
            pass
    return "unavailable"


def read_ocr_words(output: bytes, width: int, height: int) -> tuple[Word, ...]:
    if len(output) > _TSV_LIMIT:
        raise OcrError("OCR result exceeds the evidence limit")
    try:
        lines = output.decode("utf-8").splitlines()
        if not lines or not lines[0].startswith("level\tpage_num\t"):
            raise ValueError("unexpected TSV header")
        words = []
        for line in lines[1:]:
            columns = line.split("\t", 11)
            if len(columns) != 12 or columns[0] != "5":
                continue
            text = columns[11].strip()
            if not text or not text.isprintable():
                continue
            left, top, size_x, size_y = map(int, columns[6:10])
            confidence = float(columns[10]) / 100
            region = box(
                left / width, top / height, (left + size_x) / width, (top + size_y) / height
            )
            if region is not None and 0 <= confidence <= 1:
                words.append(Word(text=text, bbox=region, confidence=confidence))
            if len(words) > MAX_WORDS:
                raise OcrError("OCR result exceeds the word limit")
    except (UnicodeError, ValueError) as exc:
        if isinstance(exc, OcrError):
            raise
        raise OcrError("Tesseract returned invalid word evidence") from exc
    return tuple(words)


def recognize(image: Image.Image, language: str) -> tuple[Word, ...]:
    path = shutil.which("tesseract")
    if path is None:
        raise OcrError("Local Tesseract is unavailable")
    with BytesIO() as png:
        image.save(png, format="PNG")
        try:
            result = subprocess.run(
                [path, "stdin", "stdout", "-l", validate_language(language), "--psm", "6", "tsv"],
                input=png.getvalue(),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise OcrError("Local Tesseract failed or timed out") from exc
    return read_ocr_words(result.stdout, image.width, image.height)
