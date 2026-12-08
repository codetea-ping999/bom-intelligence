"""Render a known BOM as machine-readable PDF and as synthetic scans."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

SPATIAL_ROWS = (
    ("Part Number", "Unit Cost (USD)", "SOP"),
    ("P-1001", "18.50", "2027-03-10"),
    ("P-1002", "21.75", "2027-04-14"),
)
_COLUMNS = (65, 270, 460)


def build_spatial_fixtures(root: Path) -> list[Path]:
    from reportlab.pdfgen.canvas import Canvas  # type: ignore[import-untyped]

    root.mkdir(parents=True, exist_ok=True)
    table = root / "native-table.pdf"
    vector = Canvas(str(table), pagesize=(660, 360), invariant=True)
    vector.setFont("Helvetica", 16)
    for row, snippets in enumerate(SPATIAL_ROWS):
        for left, text in zip(_COLUMNS, snippets, strict=True):
            vector.drawString(left, 280 - row * 45, text)
    vector.save()

    layout = root / "complex-layout.pdf"
    vector = Canvas(str(layout), pagesize=(660, 360), invariant=True)
    vector.setFont("Helvetica", 16)
    for left, bottom, text in (
        (65, 300, "Part Number"),
        (320, 230, "P-1001"),
        (70, 150, "Quote"),
        (420, 110, "18.50 USD"),
    ):
        vector.drawString(left, bottom, text)
    vector.save()

    screenshot = root / "screenshot.png"
    scanned = root / "scanned-table.pdf"
    degraded = root / "low-quality.png"
    with Image.new("RGB", (1320, 720), "white") as image:
        draw = ImageDraw.Draw(image)
        font = ImageFont.load_default(size=34)
        for row, snippets in enumerate(SPATIAL_ROWS):
            for left, text in zip(_COLUMNS, snippets, strict=True):
                draw.text((2 * left, 145 + row * 90), text, font=font, fill="black")
        image.save(screenshot, format="PNG")
        image.save(scanned, format="PDF", resolution=144)
        with (
            image.resize((55, 30), Image.Resampling.LANCZOS) as tiny,
            tiny.resize(image.size, Image.Resampling.BILINEAR) as blurred,
            blurred.filter(ImageFilter.GaussianBlur(12)) as low_quality,
        ):
            low_quality.save(degraded, format="PNG")
    return [table, layout, screenshot, scanned, degraded]
