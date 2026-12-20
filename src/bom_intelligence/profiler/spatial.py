"""Bounded PDF text profiling and raster input for offline OCR."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import closing
from hashlib import sha256
from io import BytesIO
from math import isfinite
from pathlib import Path
from threading import RLock

import pypdfium2 as pdfium  # type: ignore[import-untyped]
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict

from bom_intelligence.file_io import open_regular_file
from bom_intelligence.models.bom import BoundingBox, Confidence, TextOrigin
from bom_intelligence.models.diagnostics import FailureCode
from bom_intelligence.models.document import DocumentType
from bom_intelligence.profiler.common import ProfileBase, ReadError

MAX_SPATIAL_BYTES = 64 * 1024**2
MAX_PAGES = 24
MAX_OCR_PAGES = 8
MAX_PIXELS = 12_000_000
MAX_CHARACTERS = 28_000
MAX_WORDS = 5_000
_PDF_LOCK = RLock()


class SpatialInputError(ValueError):
    def __init__(self, code: FailureCode, message: str) -> None:
        super().__init__(message)
        self.code = code


class Word(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str
    bbox: BoundingBox
    confidence: Confidence | None = None


class SpatialPage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    number: int
    origin: TextOrigin
    words: tuple[Word, ...] = ()


class SpatialProfile(ProfileBase):
    pages: tuple[SpatialPage, ...] = ()
    sha256: str | None = None

    def stats(self) -> dict[str, int | float]:
        return {
            "pages": len(self.pages),
            "native_text_pages": sum(page.origin is TextOrigin.PDF_TEXT for page in self.pages),
            "positioned_words": sum(len(page.words) for page in self.pages),
        }


def _read(path: Path) -> bytes:
    with open_regular_file(path) as stream:
        data = stream.read(MAX_SPATIAL_BYTES + 1)
    if len(data) > MAX_SPATIAL_BYTES:
        raise SpatialInputError(
            FailureCode.RESOURCE_LIMIT, "PDF/image input exceeds the byte limit"
        )
    return data


def _check_count(count: int, limit: int) -> None:
    if count > limit:
        raise SpatialInputError(
            FailureCode.RESOURCE_LIMIT, "PDF/image input exceeds the page limit"
        )
    if count < 1:
        raise SpatialInputError(FailureCode.UNREADABLE_FILE, "Document has no readable pages")


def _check_pixels(width: int | float, height: int | float) -> None:
    if not (0 < width <= MAX_PIXELS and 0 < height <= MAX_PIXELS and width * height <= MAX_PIXELS):
        raise SpatialInputError(FailureCode.RESOURCE_LIMIT, "Image exceeds the raster pixel limit")


def box(left: float, top: float, right: float, bottom: float) -> BoundingBox | None:
    if not all(isfinite(coord) for coord in (left, top, right, bottom)):
        return None
    left, top = max(0.0, left), max(0.0, top)
    right, bottom = min(1.0, right), min(1.0, bottom)
    if left < right and top < bottom:
        return BoundingBox(left=left, top=top, right=right, bottom=bottom)
    return None


def span_box(boxes: list[BoundingBox]) -> BoundingBox:
    return BoundingBox(
        left=min(region.left for region in boxes),
        top=min(region.top for region in boxes),
        right=max(region.right for region in boxes),
        bottom=max(region.bottom for region in boxes),
    )


def _pdf_profile(data: bytes) -> tuple[SpatialPage, ...]:
    result = []
    remaining = MAX_CHARACTERS
    with _PDF_LOCK, closing(pdfium.PdfDocument(data)) as pdf:
        _check_count(len(pdf), MAX_PAGES)
        for index in range(len(pdf)):
            with closing(pdf[index]) as page, closing(page.get_textpage()) as text_page:
                count = text_page.count_chars()
                if count > remaining:
                    raise SpatialInputError(
                        FailureCode.RESOURCE_LIMIT, "PDF text exceeds the limit"
                    )
                remaining -= count
                x0, y0, x1, y1 = page.get_bbox()
                if not (x0 < x1 and y0 < y1):
                    raise SpatialInputError(FailureCode.UNREADABLE_FILE, "Invalid PDF page bounds")
                glyphs: list[tuple[str, BoundingBox | None]] = []
                for offset in range(count):
                    obj = pdfium.raw.FPDFText_GetTextObject(text_page, offset)
                    if obj and pdfium.raw.FPDFTextObj_GetTextRenderMode(obj) in {
                        pdfium.raw.FPDF_TEXTRENDERMODE_INVISIBLE,
                        pdfium.raw.FPDF_TEXTRENDERMODE_CLIP,
                    }:
                        glyphs.append((" ", None))
                        continue
                    code = pdfium.raw.FPDFText_GetUnicode(text_page, offset)
                    char = chr(code) if 0 < code <= 0x10FFFF else " "
                    if not char.isprintable() or char.isspace():
                        glyphs.append((" ", None))
                        continue
                    lft, low, rgt, high = text_page.get_charbox(offset, loose=True)
                    region = box(
                        (lft - x0) / (x1 - x0),
                        (y1 - high) / (y1 - y0),
                        (rgt - x0) / (x1 - x0),
                        (y1 - low) / (y1 - y0),
                    )
                    glyphs.append((char, region))
                words = _join_pdf_glyphs(glyphs)
                result.append(
                    SpatialPage(
                        number=index + 1,
                        origin=TextOrigin.PDF_TEXT if words else TextOrigin.OCR,
                        words=tuple(words),
                    )
                )
    if sum(len(page.words) for page in result) > MAX_WORDS:
        raise SpatialInputError(FailureCode.RESOURCE_LIMIT, "PDF text exceeds the word limit")
    return tuple(result)


def _join_pdf_glyphs(glyphs: list[tuple[str, BoundingBox | None]]) -> list[Word]:
    words: list[Word] = []
    letters: list[str] = []
    regions: list[BoundingBox] = []
    for char, region in [*glyphs, (" ", None)]:
        last = regions[-1] if regions else None
        if last and (
            region is None
            or region.left - last.right > 0.011
            or region.left < last.left - 0.004
            or abs(region.top - last.top) > 0.025
        ):
            words.append(Word(text="".join(letters), bbox=span_box(regions)))
            letters.clear()
            regions.clear()
        if region is not None:
            letters.append(char)
            regions.append(region)
    return words


def profile_spatial(path: Path, label: str, document_type: DocumentType) -> SpatialProfile:
    base = SpatialProfile(kind=document_type.value, file=label, document_type=document_type)
    try:
        data = _read(path)
        if document_type is DocumentType.PDF:
            pages = _pdf_profile(data)
        else:
            with Image.open(BytesIO(data)) as image:
                count = getattr(image, "n_frames", 1)
                _check_count(count, MAX_OCR_PAGES)
                for index in range(count):
                    image.seek(index)
                    _check_pixels(*image.size)
            pages = tuple(SpatialPage(number=i + 1, origin=TextOrigin.OCR) for i in range(count))
        return base.model_copy(update={"pages": pages, "sha256": sha256(data).hexdigest()})
    except SpatialInputError as exc:
        error = ReadError(code=exc.code, message=str(exc))
    except pdfium.PdfiumError:
        error = ReadError(code=FailureCode.UNREADABLE_FILE, message="PDF could not be opened")
    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
        error = ReadError(code=FailureCode.UNREADABLE_FILE, message="PDF/image could not be read")
    return base.model_copy(update={"read_error": error})


def raster_pages(
    path: Path, document_type: DocumentType, expected_sha: str, page_numbers: frozenset[int]
) -> Generator[tuple[int, Image.Image], None, None]:
    """Yield owned raster images. PDFium rendering leaves form drawing disabled."""
    data = _read(path)
    if sha256(data).hexdigest() != expected_sha:
        raise SpatialInputError(FailureCode.UNREADABLE_FILE, "Document changed after inventory")
    _check_count(len(page_numbers), MAX_OCR_PAGES)
    if document_type is DocumentType.PDF:
        with _PDF_LOCK, closing(pdfium.PdfDocument(data)) as pdf:
            _check_count(len(pdf), MAX_PAGES)
            for number in sorted(page_numbers):
                with closing(pdf[number - 1]) as page:
                    width, height = page.get_size()
                    _check_pixels(width * 2 + 1, height * 2 + 1)
                    with closing(page.render(scale=2, may_draw_forms=False)) as bitmap:
                        yield number, bitmap.to_pil().convert("RGB")
    else:
        with Image.open(BytesIO(data)) as image:
            count = getattr(image, "n_frames", 1)
            _check_count(count, MAX_OCR_PAGES)
            for number in sorted(page_numbers):
                image.seek(number - 1)
                _check_pixels(*image.size)
                yield number, image.convert("RGB")
