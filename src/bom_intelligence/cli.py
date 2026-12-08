"""Command-line entrypoint (``bom``)."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

from bom_intelligence import __version__


def _cmd_scan(args: argparse.Namespace) -> int:
    from bom_intelligence.scanner import (
        scan_directory,
        write_inventory_csv,
        write_inventory_jsonl,
    )

    entries = scan_directory(Path(args.root))
    write_inventory_jsonl(entries, Path(args.output))
    if args.csv:
        write_inventory_csv(entries, Path(args.csv))
    types = Counter(e.document_type.value for e in entries)
    dups = sum(1 for e in entries if e.duplicate_group)
    errors = sum(1 for e in entries if e.error)
    print(
        f"scanned {len(entries)} files "
        f"({', '.join(f'{k}={v}' for k, v in sorted(types.items()))}); "
        f"{dups} in duplicate groups; {errors} unreadable -> {args.output}"
    )
    return 0


def _cmd_profile(args: argparse.Namespace) -> int:
    from bom_intelligence.analyzer import diagnose_excel, diagnose_powerpoint
    from bom_intelligence.models import DocumentType, document_type_for_suffix
    from bom_intelligence.profiler import profile_excel, profile_powerpoint
    from bom_intelligence.vocabulary import Vocabulary

    path = Path(args.file)
    vocab = Vocabulary.load(Path(args.aliases)) if args.aliases else None
    doc_type = document_type_for_suffix(path.suffix)
    if doc_type in (DocumentType.XLSX, DocumentType.XLSM):
        excel = profile_excel(path, vocabulary=vocab)
        payload = {
            "profile": excel.model_dump(mode="json"),
            "diagnostics": [d.model_dump(mode="json") for d in diagnose_excel(excel)],
        }
    elif doc_type is DocumentType.PPTX:
        ppt = profile_powerpoint(path, vocabulary=vocab)
        payload = {
            "profile": ppt.model_dump(mode="json"),
            "diagnostics": [d.model_dump(mode="json") for d in diagnose_powerpoint(ppt)],
        }
    else:
        print(f"no profiler for {doc_type.value} files", file=sys.stderr)
        return 2
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.output:
        Path(args.output).write_text(text + "\n", encoding="utf-8")
    else:
        print(text)
    return 0


def _cmd_fixtures(args: argparse.Namespace) -> int:
    from bom_intelligence.synthetic import build_fixtures

    paths = build_fixtures(Path(args.output))
    print(f"wrote {len(paths)} synthetic fixtures to {args.output}")
    return 0


def _cmd_analyze(args: argparse.Namespace) -> int:
    from bom_intelligence.pipeline import analyze_directory, default_registry
    from bom_intelligence.vocabulary import Vocabulary

    vocab = Vocabulary.load(Path(args.aliases)) if args.aliases else None
    results = analyze_directory(Path(args.root), Path(args.output_dir), default_registry(vocab))
    strategies = Counter(r.decision.strategy.value for r in results)
    records = sum(len(r.records) for r in results)
    print(
        f"analyzed {len(results)} documents; {records} records; "
        + ", ".join(f"{k}={v}" for k, v in sorted(strategies.items()))
        + f" -> {args.output_dir}"
    )
    return 0


def _cmd_evaluate(args: argparse.Namespace) -> int:
    from bom_intelligence.evaluation import evaluate, load_gold
    from bom_intelligence.pipeline import read_results

    try:
        metrics = evaluate(read_results(Path(args.results_dir)), load_gold(Path(args.gold)))
    except (OSError, ValueError) as exc:
        print(f"evaluate: {exc}", file=sys.stderr)
        return 2
    text = json.dumps(metrics, ensure_ascii=False, indent=2)
    if args.output:
        Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        Path(args.output).write_text(text + "\n", encoding="utf-8")
    summary = {k: v for k, v in metrics.items() if k != "details"}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _cmd_semantic(args: argparse.Namespace) -> int:
    from bom_intelligence.extractor.mapping import map_field
    from bom_intelligence.extractor.ollama import OllamaExtractor
    from bom_intelligence.extractor.semantic import SemanticExtractionError, SemanticRequest

    try:
        extractor = OllamaExtractor(model=args.model)
        if args.command == "map-field":
            if args.request.suffix.lower() == ".json":
                if args.label or args.context:
                    raise ValueError("supply label and context inside the JSON request")
                request = SemanticRequest.model_validate_json(args.request.read_bytes())
            else:
                from bom_intelligence.extractor.evidence import request_from_document

                if not args.label:
                    raise ValueError("Office documents require --label SHEET!CELL or sSLIDE#SHAPE")
                context = []
                for entry in args.context:
                    role, sep, location = entry.partition("=")
                    if not sep or not role.strip() or not location:
                        raise ValueError("--context expects ROLE=LOCATION")
                    context.append((role.strip(), location))
                request = request_from_document(args.request, label=args.label, context=context)
            print(map_field(extractor, request).model_dump_json(indent=2))
            return 0

        from bom_intelligence.evaluation.semantic import evaluate_semantic, load_semantic_cases

        if args.output and args.output.resolve() == args.suite.resolve():
            raise ValueError("the report path must differ from the input suite")
        cases = load_semantic_cases(args.suite)
        report = evaluate_semantic(cases, extractor)
        text = json.dumps(report, ensure_ascii=False, indent=2)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(text + "\n", encoding="utf-8")
        else:
            print(text)
        if report["provider_errors"]:
            print(
                "semantic evaluation encountered provider errors; see report details",
                file=sys.stderr,
            )
            return 1
    except (OSError, ValueError, SemanticExtractionError) as exc:
        print(f"{args.command}: {exc}", file=sys.stderr)
        return 1
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    from bom_intelligence.pipeline import read_results
    from bom_intelligence.reporting import write_report

    results_dir = Path(args.results_dir)
    metrics = None
    if args.metrics:
        metrics = json.loads(Path(args.metrics).read_text(encoding="utf-8"))
    output = Path(args.output) if args.output else results_dir / "report"
    summary = write_report(read_results(results_dir), output, metrics)
    print(f"{summary['headline']} -> {output / 'report.md'}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bom",
        description="Explainable BOM document intelligence.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    scan = sub.add_parser("scan", help="inventory a directory of documents (read-only)")
    scan.add_argument("root", help="directory to scan recursively")
    scan.add_argument("--output", "-o", default="reports/inventory.jsonl", help="JSONL output")
    scan.add_argument("--csv", help="optional CSV output for spreadsheet analysis")
    scan.set_defaults(func=_cmd_scan)

    profile = sub.add_parser("profile", help="profile one Excel/PowerPoint file")
    profile.add_argument("file")
    profile.add_argument("--output", "-o", help="write JSON here instead of stdout")
    profile.add_argument("--aliases", help="custom alias JSON (see data/aliases.json)")
    profile.set_defaults(func=_cmd_profile)

    fixtures = sub.add_parser("fixtures", help="generate synthetic fixture documents")
    fixtures.add_argument("output", help="directory to write fixtures into")
    fixtures.set_defaults(func=_cmd_fixtures)
    analyze = sub.add_parser(
        "analyze", help="scan, profile, diagnose, route and extract a directory"
    )
    analyze.add_argument("root")
    analyze.add_argument("--output-dir", "-o", default="reports/run", help="results directory")
    analyze.add_argument("--aliases", help="custom alias JSON")
    analyze.set_defaults(func=_cmd_analyze)

    evaluate = sub.add_parser("evaluate", help="compare analyze results with a gold set")
    evaluate.add_argument("results_dir")
    evaluate.add_argument("--gold", default="tests/fixtures/gold", help="gold JSON directory")
    evaluate.add_argument("--output", "-o", help="write full metrics JSON here")
    evaluate.set_defaults(func=_cmd_evaluate)

    field = sub.add_parser("map-field", help="suggest a field mapping for human review")
    field.add_argument("request", type=Path, help="Office document or a semantic request JSON")
    field.add_argument("--label", help="target Excel cell or PowerPoint shape")
    field.add_argument(
        "--context",
        action="append",
        default=[],
        metavar="ROLE=LOCATION",
        help="supporting cell or shape, repeatable",
    )
    field.add_argument("--model", required=True, help="local Ollama model for ambiguous fields")
    field.set_defaults(func=_cmd_semantic)

    semantic_eval = sub.add_parser(
        "evaluate-semantic", help="compare deterministic and assisted field mappings"
    )
    semantic_eval.add_argument("suite", type=Path, help="semantic evaluation suite JSON")
    semantic_eval.add_argument(
        "--model", required=True, help="local Ollama model for ambiguous fields"
    )
    semantic_eval.add_argument("--output", "-o", type=Path, help="write the JSON report here")
    semantic_eval.set_defaults(func=_cmd_semantic)

    report = sub.add_parser("report", help="failure/complexity report from analyze results")
    report.add_argument("results_dir")
    report.add_argument("--metrics", help="metrics JSON from 'bom evaluate'")
    report.add_argument("--output", "-o", help="report directory (default: <results>/report)")
    report.set_defaults(func=_cmd_report)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    result: int = args.func(args)
    return result


if __name__ == "__main__":
    raise SystemExit(main())
