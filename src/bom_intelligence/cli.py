"""Command-line entrypoint (``bom``)."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from bom_intelligence import __version__

if TYPE_CHECKING:
    from bom_intelligence.pipeline import DocumentResult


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
    elif doc_type in {DocumentType.PDF, DocumentType.IMAGE}:
        from bom_intelligence.file_io import sha256_file
        from bom_intelligence.pipeline.contracts import DocumentRef
        from bom_intelligence.pipeline.spatial import SpatialProfilerAdapter
        from bom_intelligence.vocabulary import default_vocabulary

        adapter = SpatialProfilerAdapter(vocab or default_vocabulary())
        try:
            digest = sha256_file(path)
        except OSError as exc:
            print(f"profile: {exc}", file=sys.stderr)
            return 2
        profile = adapter.profile(
            DocumentRef(path=path, relative_path=path.name, sha256=digest, document_type=doc_type)
        )
        payload = {
            "profile": profile.model_dump(mode="json"),
            "diagnostics": [d.model_dump(mode="json") for d in adapter.diagnose(profile)],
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

    output = Path(args.output)
    if args.spatial:
        from bom_intelligence.spatial_fixtures import build_spatial_fixtures

        try:
            paths = build_spatial_fixtures(output)
        except ImportError as exc:
            print(f"fixtures: install the development dependencies ({exc})", file=sys.stderr)
            return 2
    else:
        paths = build_fixtures(output)
    print(f"wrote {len(paths)} synthetic fixtures to {args.output}")
    return 0


def _cmd_record_conversion(args: argparse.Namespace) -> int:
    from bom_intelligence.conversion import record_conversion
    from bom_intelligence.file_io import write_new_private_text

    try:
        record = record_conversion(
            args.root,
            args.original,
            args.converted,
            tool=args.tool,
            tool_version=args.tool_version,
        )
        write_new_private_text(args.output, record.model_dump_json(indent=2) + "\n")
    except (OSError, ValueError) as exc:
        print(f"record-conversion: {exc}", file=sys.stderr)
        return 2
    print(f"recorded conversion -> {args.output}")
    return 0


def _cmd_analyze(args: argparse.Namespace) -> int:
    from bom_intelligence.models.conversion import ConversionRecord
    from bom_intelligence.pipeline import analyze_directory
    from bom_intelligence.validator import RoutingPolicy
    from bom_intelligence.vocabulary import Vocabulary

    try:
        vocab = Vocabulary.load(Path(args.aliases)) if args.aliases else None
        policy = (
            RoutingPolicy.model_validate_json(Path(args.validation_policy).read_bytes())
            if args.validation_policy
            else RoutingPolicy()
        )
        results = analyze_directory(
            Path(args.root),
            Path(args.output_dir),
            policy=policy,
            vocabulary=vocab,
            event_sink=_log_run_event if args.json_logs else None,
            conversion_records=(
                ConversionRecord.model_validate_json(path.read_bytes())
                for path in args.conversion_record
            ),
            ocr_language=args.ocr,
        )
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"analyze: {exc}", file=sys.stderr)
        return 2
    _print_run_summary("analyzed", args.output_dir, results)
    return 0


def _cmd_resume(args: argparse.Namespace) -> int:
    from bom_intelligence.pipeline import resume_directory

    try:
        results = resume_directory(
            Path(args.run_dir),
            retry_failed=args.retry_failed,
            retry_files=args.retry_file,
            event_sink=_log_run_event if args.json_logs else None,
        )
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"resume: {exc}", file=sys.stderr)
        return 2
    _print_run_summary("resumed", args.run_dir, results)
    return 0


def _log_run_event(event: dict[str, object]) -> None:
    print(json.dumps(event), file=sys.stderr, flush=True)


def _print_run_summary(action: str, output_dir: str, results: list[DocumentResult]) -> None:
    from bom_intelligence.validator import AssessmentStatus

    strategies = Counter(r.decision.strategy.value for r in results)
    candidates = sum(len(r.records) for r in results)
    accepted = sum(
        assessment.status is AssessmentStatus.ACCEPT
        for result in results
        for assessment in result.assessments
    )
    print(
        f"{action} {len(results)} documents; {candidates} candidates; {accepted} accepted; "
        + ", ".join(f"{k}={v}" for k, v in sorted(strategies.items()))
        + f" -> {output_dir}"
    )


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


def _cmd_evaluate_reviewed(args: argparse.Namespace) -> int:
    from pydantic import ValidationError

    from bom_intelligence.evaluation.reviewed import evaluate_reviewed, load_review_events
    from bom_intelligence.file_io import write_new_private_text
    from bom_intelligence.pipeline import read_results

    try:
        metrics = evaluate_reviewed(
            read_results(args.results_dir), load_review_events(args.decisions)
        )
        if args.output:
            write_new_private_text(args.output, json.dumps(metrics, indent=2) + "\n")
    except ValidationError:
        print("evaluate-reviewed: invalid batch results", file=sys.stderr)
        return 2
    except (OSError, ValueError) as exc:
        print(f"evaluate-reviewed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({key: value for key, value in metrics.items() if key != "details"}, indent=2))
    return 0


def _cmd_semantic(args: argparse.Namespace) -> int:
    from bom_intelligence.extractor.mapping import map_field
    from bom_intelligence.extractor.ollama import OllamaExtractor
    from bom_intelligence.extractor.semantic import SemanticExtractionError, SemanticRequest

    try:
        reviewed = args.command == "evaluate-semantic" and args.review_decisions is not None
        extractor = OllamaExtractor(
            model=args.model, port=getattr(args, "ollama_port", 11434), require_local=reviewed
        )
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
            result = map_field(extractor, request)
            if args.review_bundle:
                from bom_intelligence.review import MappingBundle

                MappingBundle(request=request, result=result).save(args.review_bundle)
            print(result.model_dump_json(indent=2))
            return 0

        from bom_intelligence.evaluation.semantic import evaluate_semantic, load_semantic_cases

        source = args.review_decisions if reviewed else args.suite
        if args.output and args.output.resolve() == source.resolve():
            raise ValueError("the report path must differ from the input suite")
        excluded: dict[str, int] = {}
        if reviewed:
            from bom_intelligence.evaluation.reviewed import load_review_events
            from bom_intelligence.evaluation.reviewed_semantic import curate_reviewed_semantics

            cases, excluded = curate_reviewed_semantics(load_review_events(source))
            if not cases:
                raise ValueError(f"no scorable mapping decisions ({json.dumps(excluded)})")
        else:
            cases = load_semantic_cases(source)
        report = evaluate_semantic(cases, extractor, include_locations=not reviewed)
        if reviewed:
            report["excluded_decisions"] = dict(excluded)
        text = json.dumps(report, ensure_ascii=False, indent=2)
        if reviewed:
            if args.output:
                from bom_intelligence.file_io import write_new_private_text

                write_new_private_text(args.output, text + "\n")
            summary = {key: value for key, value in report.items() if key != "details"}
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        elif args.output:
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
    output = (
        Path(args.output)
        if args.output
        else results_dir / ("report-shareable" if args.shareable else "report")
    )
    try:
        if args.shareable and args.metrics:
            raise ValueError("--shareable and --metrics cannot be used together")
        metrics = (
            json.loads(Path(args.metrics).read_text(encoding="utf-8")) if args.metrics else None
        )
        summary = write_report(read_results(results_dir), output, metrics, shareable=args.shareable)
    except (OSError, ValueError) as exc:
        print(f"report: {exc}", file=sys.stderr)
        return 2
    print(f"{summary['headline']} -> {output / 'report.md'}")
    return 0


def _cmd_review(args: argparse.Namespace) -> int:
    from bom_intelligence.review import MappingBundle, ReviewQueue

    try:
        mappings = [MappingBundle.model_validate_json(path.read_bytes()) for path in args.mapping]
        queue = ReviewQueue(args.run_dir, mappings)
        if args.export:
            print(f"exported {queue.export(args.export)} review decisions")
            return 0

        from bom_intelligence.review_web import ReviewServer

        with ReviewServer(queue, args.port) as server:
            print(f"BOM review queue: {server.url}", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"review: {exc}", file=sys.stderr)
        return 2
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

    profile = sub.add_parser("profile", help="profile one Office, PDF, or image file")
    profile.add_argument("file")
    profile.add_argument("--output", "-o", help="write JSON here instead of stdout")
    profile.add_argument("--aliases", help="custom alias JSON (see data/aliases.json)")
    profile.set_defaults(func=_cmd_profile)

    fixtures = sub.add_parser("fixtures", help="generate synthetic fixture documents")
    fixtures.add_argument("output", help="directory to write fixtures into")
    fixtures.add_argument(
        "--spatial", action="store_true", help="generate the PDF/image evaluation set"
    )
    fixtures.set_defaults(func=_cmd_fixtures)
    conversion = sub.add_parser(
        "record-conversion", help="record an existing legacy Office conversion (read-only inputs)"
    )
    conversion.add_argument("root", type=Path, help="batch input directory")
    conversion.add_argument("original", help="original .xls or .ppt, relative to root")
    conversion.add_argument("converted", help="converted .xlsx or .pptx, relative to root")
    conversion.add_argument("--tool", required=True, help="name of the conversion tool used")
    conversion.add_argument("--tool-version", required=True, help="version of that conversion tool")
    conversion.add_argument(
        "--output", "-o", required=True, type=Path, help="new private JSON file"
    )
    conversion.set_defaults(func=_cmd_record_conversion)
    analyze = sub.add_parser(
        "analyze", help="scan, profile, diagnose, route and extract a directory"
    )
    analyze.add_argument("root")
    analyze.add_argument(
        "--output-dir", "--run-dir", "-o", default="reports/run", help="results directory"
    )
    analyze.add_argument("--aliases", help="custom alias JSON")
    analyze.add_argument(
        "--validation-policy", help="JSON file with review and acceptance thresholds"
    )
    analyze.add_argument("--json-logs", action="store_true", help="write stage events to stderr")
    analyze.add_argument(
        "--ocr", metavar="LANGUAGE", help="enable local Tesseract for image-only pages, e.g. eng"
    )
    analyze.add_argument(
        "--conversion-record",
        type=Path,
        action="append",
        default=[],
        help="previously recorded legacy Office conversion, repeat for additional pairs",
    )
    analyze.set_defaults(func=_cmd_analyze)

    resume = sub.add_parser("resume", help="continue a run and reuse unchanged document outcomes")
    resume.add_argument("run_dir")
    resume.add_argument("--retry-failed", action="store_true", help="retry documents with errors")
    resume.add_argument(
        "--retry-file",
        action="append",
        default=[],
        metavar="RELATIVE_PATH",
        help="reprocess a specific input path, repeatable",
    )
    resume.add_argument("--json-logs", action="store_true", help="write stage events to stderr")
    resume.set_defaults(func=_cmd_resume)

    evaluate = sub.add_parser("evaluate", help="compare analyze results with a gold set")
    evaluate.add_argument("results_dir")
    evaluate.add_argument("--gold", default="tests/fixtures/gold", help="gold JSON directory")
    evaluate.add_argument("--output", "-o", help="write full metrics JSON here")
    evaluate.set_defaults(func=_cmd_evaluate)

    reviewed = sub.add_parser(
        "evaluate-reviewed", help="measure extraction against prior record review decisions"
    )
    reviewed.add_argument("results_dir", type=Path)
    reviewed.add_argument(
        "--decisions", required=True, type=Path, help="private review JSONL export"
    )
    reviewed.add_argument("--output", "-o", type=Path, help="write a new private metrics JSON file")
    reviewed.set_defaults(func=_cmd_evaluate_reviewed)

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
    field.add_argument(
        "--review-bundle", type=Path, help="save the request and result to a new private JSON file"
    )
    field.set_defaults(func=_cmd_semantic)

    semantic_eval = sub.add_parser(
        "evaluate-semantic", help="compare deterministic and assisted field mappings"
    )
    semantic_inputs = semantic_eval.add_mutually_exclusive_group(required=True)
    semantic_inputs.add_argument(
        "suite", nargs="?", type=Path, help="synthetic semantic evaluation suite JSON"
    )
    semantic_inputs.add_argument(
        "--review-decisions", type=Path, help="private mapping-review JSONL export"
    )
    semantic_eval.add_argument(
        "--model", required=True, help="local Ollama model for ambiguous fields"
    )
    semantic_eval.add_argument(
        "--ollama-port", type=int, default=11434, help="Ollama loopback port"
    )
    semantic_eval.add_argument("--output", "-o", type=Path, help="write the JSON report here")
    semantic_eval.set_defaults(func=_cmd_semantic)

    report = sub.add_parser("report", help="failure/complexity report from analyze results")
    report.add_argument("results_dir")
    report.add_argument("--metrics", help="metrics JSON from 'bom evaluate'")
    report.add_argument("--shareable", action="store_true", help="export aggregate statistics only")
    report.add_argument("--output", "-o", help="report directory (default: <results>/report)")
    report.set_defaults(func=_cmd_report)

    review = sub.add_parser("review", help="open the local review queue or export decisions")
    review.add_argument("run_dir", type=Path)
    review.add_argument("--mapping", type=Path, action="append", default=[], help="mapping bundle")
    mode = review.add_mutually_exclusive_group()
    mode.add_argument("--port", type=int, default=0, help="loopback port (default: automatic)")
    mode.add_argument("--export", type=Path, help="export audit events to a new JSONL file")
    review.set_defaults(func=_cmd_review)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    try:
        result: int = args.func(args)
    except KeyboardInterrupt:
        if args.command not in {"analyze", "resume"}:
            raise
        print("batch interrupted; use 'bom resume' to continue a saved run", file=sys.stderr)
        return 130
    return result


if __name__ == "__main__":
    raise SystemExit(main())
