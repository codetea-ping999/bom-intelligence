"""Compare native BOM handling with local document converters on synthetic gold fixtures."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import statistics
import subprocess
import sys
import tempfile
from decimal import Decimal
from pathlib import Path
from typing import Any

from document_engine_worker import benchmark_position

from bom_intelligence.evaluation import GoldDocument, GoldRecord, evaluate, load_gold
from bom_intelligence.extractor.normalize import parse_cost, parse_schedule
from bom_intelligence.pipeline.run import DocumentResult
from bom_intelligence.synthetic import build_fixtures

ROOT = Path(__file__).resolve().parents[1]
PART = re.compile(r"(?<![\w-])SYN-\d+(?![\w-])", re.IGNORECASE)
LAYOUT_REFERENCES = {
    "excel/merged_header.xlsx": {"merged_cells": 3},
    "excel/multiple_tables.xlsx": {"table_count": 2},
    "powerpoint/native_table.pptx": {"table_count": 1},
    "powerpoint/image_heavy.pptx": {"pictures": 1},
}
SPATIAL_REFERENCES = {
    "powerpoint/freeform_text.pptx": ("SYN-3001", [2743200, 457200, 1828800, 365760]),
    "powerpoint/grouped_shapes.pptx": ("SYN-5001", [2743200, 457200, 1828800, 365760]),
}
EXTRA_TEXT_REFERENCES = {
    "excel/merged_header.xlsx": {"SYN-1001", "SYN-1002", "SYN-1003"},
    "excel/multiple_tables.xlsx": {"SYN-1001", "SYN-1002", "SYN-1003", "SYN-9001", "SYN-9002"},
    "excel/no_header.xlsx": {"SYN-4001"},
    **{path: {text} for path, (text, _) in SPATIAL_REFERENCES.items()},
}
EXTENSION_REFERENCES = {
    "extension/readable.pdf": "SYN-7701",
    "extension/text.png": "SYN-7702",
}


def _write_extension_fixtures(root: Path) -> None:
    """Two small supplemental probes, kept out of the #9 denominator."""
    from PIL import Image, ImageDraw, ImageFont

    extra = root / "extension"
    extra.mkdir()
    stream = b"BT /F1 24 Tf 40 100 Td (SYN-7701) Tj ET\n"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 160] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"endstream",
    ]
    body = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, value in enumerate(objects, 1):
        offsets.append(len(body))
        body.extend(f"{number} 0 obj\n".encode() + value + b"\nendobj\n")
    xref_at = len(body)
    body.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for offset in offsets:
        body.extend(f"{offset:010d} 00000 n \n".encode())
    body.extend(f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF\n".encode())
    (extra / "readable.pdf").write_bytes(body)
    picture = Image.new("RGB", (640, 220), "white")
    ImageDraw.Draw(picture).text(
        (40, 65), "SYN-7702", font=ImageFont.load_default(size=54), fill="black"
    )
    picture.save(extra / "text.png")


def _part_ids(text: str) -> set[str]:
    return {match.upper() for match in PART.findall(text)}


def _text_key(text: str) -> str:
    return " ".join(text.casefold().split())


def _field_matches(field: str, text: str, value: str) -> bool:
    if field == "cost":
        parsed, _, _ = parse_cost(text)
        return parsed == Decimal(value)
    if field == "schedule":
        # Spreadsheet converters may represent a date as a midnight timestamp.
        candidate = text.removesuffix(" 00:00:00").removesuffix("T00:00:00")
        parsed_date, _, _ = parse_schedule(candidate)
        return parsed_date is not None and parsed_date.isoformat() == value
    return _text_key(text) == _text_key(value)


def _probe_record(record: GoldRecord, rows: list[list[dict[str, str]]]) -> dict[str, Any]:
    expected = {
        key: value
        for key, value in (
            ("part_number", record.part_number),
            ("part_name", record.part_name),
            ("supplier", record.supplier),
            ("cost", record.cost_value),
            ("schedule", record.schedule_date),
        )
        if value is not None
    }
    candidates = [
        row
        for row in rows
        if any(_field_matches("part_number", cell["text"], record.part_number) for cell in row)
    ]
    # Keep all matches in one source row. A value elsewhere on the page is not
    # evidence for this part.
    matches = [
        {
            field: [cell for cell in row if _field_matches(field, cell["text"], value)]
            for field, value in expected.items()
        }
        for row in candidates
    ]
    best = max(matches, key=lambda row: sum(bool(cells) for cells in row.values()), default={})
    location_fields = {k: v for k, v in record.provenance.items() if k in expected}
    return {
        "part": record.part_number,
        "row_recovered": bool(candidates),
        "complete_row": len(best) == len(expected) and all(best.values()),
        "required_fields": len(expected),
        "row_fields_found": sum(bool(cells) for cells in best.values()),
        "locations_expected": len(location_fields),
        "exact_locations": sum(
            any(cell.get("exact") == label for cell in best.get(field, []))
            for field, label in location_fields.items()
        ),
        "position_matches": sum(
            any(
                cell.get("position") is not None and cell["position"] == benchmark_position(label)
                for cell in best.get(field, [])
            )
            for field, label in location_fields.items()
        ),
    }


def _score_document(doc: GoldDocument, outcome: dict[str, Any]) -> dict[str, Any]:
    rows = outcome.get("rows", [])
    parts = _part_ids(outcome.get("text", ""))
    expected_ids = {record.part_number for record in doc.records}
    extra = EXTRA_TEXT_REFERENCES.get(doc.path, set())
    layouts = {
        key: {"expected": expected, "observed": outcome.get("layouts", {}).get(key)}
        for key, expected in LAYOUT_REFERENCES.get(doc.path, {}).items()
    }
    spatial = SPATIAL_REFERENCES.get(doc.path)
    has_spatial_anchor = None
    if spatial is not None:
        anchor, bbox = spatial
        has_spatial_anchor = any(
            anchor in _part_ids(shape["text"]) and shape["page"] == 1 and shape["bbox"] == bbox
            for shape in outcome.get("spatial", [])
        )
    hidden_row_visible = doc.path == "excel/hidden_content.xlsx" and any(
        any(_field_matches("part_number", cell["text"], "SYN-1001") for cell in row)
        and any(_field_matches("cost", cell["text"], "999") for cell in row)
        for row in rows
    )
    return {
        "path": doc.path,
        "fixture_strategy": doc.expected_strategy,
        "status": outcome["status"],
        "error_type": outcome.get("type"),
        "ms": outcome["ms"],
        "gold_ids_recovered": len(expected_ids & parts),
        "gold_ids_expected": len(expected_ids),
        "extra_ids_recovered": sorted(extra & parts),
        "extra_ids_expected": sorted(extra),
        "structural_probes": layouts,
        "spatial_anchor_located": has_spatial_anchor,
        "hidden_sheet_price_emitted": hidden_row_visible,
        "records": [_probe_record(record, rows) for record in doc.records],
    }


def _summarize(raw: dict[str, Any], gold: list[GoldDocument]) -> dict[str, Any]:
    results = raw["documents"]
    docs = [_score_document(doc, results[doc.path]) for doc in gold]
    records = [record for doc in docs for record in doc["records"]]
    structural = [probe for doc in docs for probe in doc["structural_probes"].values()]
    times = [doc["ms"] for doc in docs]
    result = {key: value for key, value in raw.items() if key != "documents"}
    result.update(
        {
            "milliseconds_total": round(sum(times), 2),
            "fixture_median_ms": round(statistics.median(times), 2),
            "gold_part_ids": [
                sum(doc["gold_ids_recovered"] for doc in docs),
                sum(doc["gold_ids_expected"] for doc in docs),
            ],
            "extra_part_ids": [
                sum(len(doc["extra_ids_recovered"]) for doc in docs),
                sum(len(doc["extra_ids_expected"]) for doc in docs),
            ],
            "rows_with_part": [sum(record["row_recovered"] for record in records), len(records)],
            "complete_gold_rows": [sum(record["complete_row"] for record in records), len(records)],
            "fields_in_same_row": [
                sum(record["row_fields_found"] for record in records),
                sum(record["required_fields"] for record in records),
            ],
            "exact_provenance": [
                sum(record["exact_locations"] for record in records),
                sum(record["locations_expected"] for record in records),
            ],
            "coordinate_provenance": [
                sum(record["position_matches"] for record in records),
                sum(record["locations_expected"] for record in records),
            ],
            "structural_probes": [
                sum(p["expected"] == p["observed"] for p in structural),
                len(structural),
            ],
            "spatial_anchors": [
                sum(doc["spatial_anchor_located"] is True for doc in docs),
                len(SPATIAL_REFERENCES),
            ],
            "hidden_sheet_price_emitted": any(doc["hidden_sheet_price_emitted"] for doc in docs),
            "extension_probes": {
                path: {
                    "expected": text,
                    "found": text in _part_ids(results[path].get("text", "")),
                    "status": results[path]["status"],
                    "error_type": results[path].get("type"),
                    "text_origins": results[path].get("text_origins", []),
                    "ocr_engine": results[path].get("ocr_engine"),
                }
                for path, text in EXTENSION_REFERENCES.items()
            },
            "documents": docs,
        }
    )
    native_results = [
        DocumentResult.model_validate(outcome["native_result"])
        for doc in gold
        if "native_result" in (outcome := results[doc.path])
    ]
    if native_results:
        result["native_bom_evaluation"] = evaluate(native_results, gold)
    return result


def _run(
    interpreter: Path,
    engine: str,
    fixtures: Path,
    result: Path,
    models: Path | None,
    native_ocr: str | None,
) -> dict[str, Any]:
    environment = {
        key: os.environ[key]
        for key in ("HOME", "PATH", "LANG", "LC_ALL", "TMPDIR")
        if key in os.environ
    }
    environment["HF_HOME"] = str(result.parent / "hf-cache")
    environment["XDG_CACHE_HOME"] = str(result.parent / "xdg-cache")
    environment["HF_HUB_DISABLE_IMPLICIT_TOKEN"] = "1"
    environment["HF_HUB_DISABLE_TELEMETRY"] = "1"
    if engine == "docling" and models:
        environment["BOM_BENCHMARK_DOCLING_MODELS"] = str(models)
    if engine == "native" and native_ocr:
        environment["BOM_BENCHMARK_NATIVE_OCR"] = native_ocr
        if "TESSDATA_PREFIX" in os.environ:
            environment["TESSDATA_PREFIX"] = os.environ["TESSDATA_PREFIX"]
    subprocess.run(
        [
            str(interpreter),
            str(Path(__file__).with_name("document_engine_worker.py")),
            engine,
            str(fixtures),
            str(result),
        ],
        check=True,
        env=environment,
        stdout=subprocess.DEVNULL,
        timeout=240,
    )
    return json.loads(result.read_text(encoding="utf-8"))


def _markdown(report: dict[str, Any]) -> str:
    rows = [
        ("Gold part IDs recovered", "gold_part_ids"),
        ("Gold rows with all expected values", "complete_gold_rows"),
        ("Expected values found on the source row", "fields_in_same_row"),
        ("Exact source locators", "exact_provenance"),
        ("Explicit sheet ordinal/cell coordinates", "coordinate_provenance"),
        ("Structural probes passed", "structural_probes"),
        ("Freeform/grouped spatial anchors", "spatial_anchors"),
        ("Supplementary part IDs recovered", "extra_part_ids"),
    ]
    stats = report["engines"]
    engines = ["native", "markitdown", "docling"]
    lines = [
        "# Document engine comparison",
        "",
        f"Measured on {report['platform']} with "
        f"{report['gold_documents']} synthetic gold documents.",
        f"Source base revision {report['base_revision'] or 'unavailable'}.",
        "See metrics.json for per-fixture results, versions, and installed packages.",
        "",
        "| Measurement | Native | MarkItDown | Docling |",
        "| --- | ---: | ---: | ---: |",
    ]
    for label, field in rows:
        lines.append(
            "| "
            + label
            + " | "
            + " | ".join("/".join(map(str, stats[engine][field])) for engine in engines)
            + " |"
        )
    counts = [
        ("Hidden-sheet price emitted", "hidden_sheet_price_emitted"),
        ("Initialization (ms)", "setup_ms"),
        ("Gold fixture median (ms)", "fixture_median_ms"),
        ("Gold batch conversion (ms)", "milliseconds_total"),
        ("Gold fixtures peak RSS (MiB)", "gold_peak_rss_mib"),
        ("Peak RSS including extension probes (MiB)", "peak_rss_mib"),
        ("Denied Python socket operations", "network_attempts"),
    ]
    for label, field in counts:
        lines.append(
            "| "
            + label
            + " | "
            + " | ".join(str(stats[engine][field]) for engine in engines)
            + " |"
        )
    lines.append(
        "| Installed Python distributions | "
        + " | ".join(str(len(stats[engine]["packages"])) for engine in engines)
        + " |"
    )
    lines.extend(
        [
            "",
            "## Supplemental extension probes",
            "",
            "| Fixture | Native | MarkItDown | Docling |",
            "| --- | --- | --- | --- |",
        ]
    )
    for path in EXTENSION_REFERENCES:
        values = [stats[engine]["extension_probes"][path] for engine in engines]
        lines.append(
            "| "
            + path
            + " | "
            + " | ".join(
                f"{value['status']} / text {'found' if value['found'] else 'missing'}"
                for value in values
            )
            + " |"
        )
    lines.extend(["", "See docs/document-engine-benchmark.md for the scoring rules and decision."])
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--markitdown-python", required=True, type=Path)
    parser.add_argument("--docling-python", required=True, type=Path)
    parser.add_argument(
        "--docling-models",
        type=Path,
        help="local Docling checkpoints for the extension probes",
    )
    parser.add_argument("--native-ocr", help="local Tesseract language for native extension probes")
    parser.add_argument("--output", type=Path, default=ROOT / "reports" / "engine-benchmark")
    args = parser.parse_args()
    models = args.docling_models.resolve() if args.docling_models else None
    if models is not None and not models.is_dir():
        parser.error("--docling-models must be an existing directory")
    try:
        revision = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, stderr=subprocess.DEVNULL
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        revision = None
    gold = load_gold(ROOT / "tests" / "fixtures" / "gold")
    report: dict[str, Any] = {
        "format_version": 1,
        "base_revision": revision,
        "platform": platform.platform(),
        "gold_documents": len(gold),
        "engines": {},
    }
    with tempfile.TemporaryDirectory(prefix="bom-engines-") as work:
        work_dir = Path(work)
        fixtures = work_dir / "fixtures"
        paths = build_fixtures(fixtures, names=[doc.path for doc in gold])
        if {path.relative_to(fixtures).as_posix() for path in paths} != {doc.path for doc in gold}:
            raise ValueError("Generated fixtures do not exactly match the gold paths")
        _write_extension_fixtures(fixtures)
        for name in ("native", "markitdown", "docling"):
            interpreter = getattr(args, f"{name}_python").absolute()
            print(f"measuring {name}", file=sys.stderr, flush=True)
            raw = _run(
                interpreter,
                name,
                fixtures,
                work_dir / f"{name}.json",
                models,
                args.native_ocr,
            )
            report["engines"][name] = _summarize(raw, gold)
    if models is not None:
        model_digests = {}
        for artifact in sorted(models.rglob("*")):
            if artifact.is_file() and artifact.suffix in {
                ".onnx",
                ".safetensors",
                ".bin",
                ".pt",
                ".pth",
            }:
                with artifact.open("rb") as file:
                    digest = hashlib.file_digest(file, "sha256").hexdigest()
                model_digests[artifact.relative_to(models).as_posix()] = digest
        report["docling_model_sha256"] = model_digests
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "metrics.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (args.output / "report.md").write_text(_markdown(report), encoding="utf-8")


if __name__ == "__main__":
    main()
