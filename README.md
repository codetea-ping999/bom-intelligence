# bom-intelligence

Explainable BOM document intelligence for heterogeneous Excel, PowerPoint, PDF, and image-based source documents.


![Conceptual BOM Intelligence workflow: source files, routing, evidence validation, and accept/review/reject outcomes](docs/assets/bom-hero.svg)

**From mixed-format documents to traceable records, without making an AI guess the default.**

| Capability | What the baseline PoC provides |
| --- | --- |
| Inspect | Inventory, profile and diagnose heterogeneous office documents and PDFs |
| Extract | Deterministic extraction for recognized tables; optional local OCR, with human confirmation |
| Verify | Canonical records, source evidence checks and explainable accept/review/reject decisions |
| Review | Local browser review queue, resumable batch checkpoints, reproducible reports |

**Try the synthetic workflow first:** Python 3.11+ and `uv` are required. Follow the [quick start](#quick-start) to generate sample documents, analyze them and evaluate results. The baseline does not require a model. Optional field-mapping experiments use an explicitly selected local Ollama model; the batch does not automatically invoke one.

**Maturity:** baseline PoC (v0.1.0). The semantic-provider contract and separate field mapping are available; representative sanitized-document evaluation is still pending. See the [roadmap](ROADMAP.md), [evaluation procedure](docs/representative-evaluation.md), and [security guidance](SECURITY.md).

> **Public repository: synthetic fixtures only.** Never commit actual company documents or confidential derived data. Do not treat this PoC as an untrusted-file sandbox or a production-certified system.

日本語：Excel・PowerPoint・PDF等から、原本の根拠を追跡できるBOM候補を抽出・検証する試作です。まずは合成データによる評価をお試しください。AIは任意の補助であり、確信の持てない候補は確認・却下に振り分けます。

## Why this project exists

Real-world BOM-related documents often contain part numbers, cost information, and schedule/milestone data in inconsistent layouts and formats. Fixed-position macros work only when the input structure is predictable. This project aims to **measure and explain where that assumption breaks**, then apply the simplest reliable extraction strategy for each case.

The intended pipeline is:

```text
Documents
  ↓
Inventory / Scanner
  ↓
Profiler
  ↓
Deterministic Router
  ├─ deterministic parser/extractor
  ├─ semantic AI worker
  ├─ OCR / future adapter
  └─ human review
  ↓
Canonical BOM Schema
  ↓
Validator + Explainable Confidence
  ↓
Accept / Review / Reject
  ↓
Failure & Coverage Report
```

## Core principles

1. **Python first for V1.** Rust is reserved for measured performance bottlenecks; shell is for operational glue.
2. **Input formats may vary; the canonical output contract stays stable.**
3. **Every extracted business value must retain exact source provenance.**
4. **Deterministic logic handles deterministic problems.**
5. **AI is an escalation strategy, not the default parser.**
6. **Uncertainty is surfaced instead of silently guessed away.**
7. **Evaluation comes before architecture claims.**
8. **Parser/model/provider implementations stay replaceable behind interfaces.**
9. **One malformed document must not stop a batch.**
10. **Reports must be reproducible from structured evidence.**

## Current status

**Phase 0-2 implemented** (Gate 2 baseline PoC). The first Phase 3 contract is available in `bom_intelligence.extractor.semantic`. Pass a `SemanticRequest` and a `SemanticExtractor` to `extract_semantic(extractor, request)` to obtain typed mapping candidates with source evidence, request ID, and model identity. The batch pipeline still uses its deterministic extractors.

The batch reopens the source to check the exact locations and raw values cited by each
record. It checks normalized costs and dates against those values and records a decision
and confidence factors for every candidate. A semantic candidate needs independent
corroboration before automatic acceptance. Field mapping through the local model runs
separately from batch extraction.

See:
- [ROADMAP.md](./ROADMAP.md)
- [Master Roadmap Issue #20](https://github.com/codetea-ping999/bom-intelligence/issues/20)
- [Failure codes](./docs/failure-codes.md)

## Quick start

```bash
uv sync
uv run bom fixtures /tmp/bom-fixtures                 # synthetic sample documents
uv run bom scan /tmp/bom-fixtures -o reports/inventory.jsonl --csv reports/inventory.csv
uv run bom profile /tmp/bom-fixtures/excel/merged_header.xlsx
uv run bom analyze /tmp/bom-fixtures -o reports/run   # scan + profile + diagnose + route + extract
uv run bom evaluate reports/run --gold tests/fixtures/gold -o reports/run/metrics.json
uv run bom report reports/run --metrics reports/run/metrics.json   # -> reports/run/report/
```

`bom analyze` writes `inventory.jsonl`, `results.jsonl` (one routed, diagnosed document
per line, including candidate assessments) and `records.jsonl` (accepted canonical BOM
records only). Review and rejected candidates remain visible in `results.jsonl`.
Use `--validation-policy policy.json` with `bom analyze` to set the thresholds.
The defaults are `{"auto_accept_threshold": 0.85, "review_threshold": 0.55}`.
Evidence or normalization errors can reject a record at any score.
`bom report` recomputes every
number from `results.jsonl` and writes `summary.json`, `documents.csv`,
`diagnostics.csv` and `report.md`, including the
"X% deterministic, Y% semantic candidate, Z% OCR/human review" headline.

The inventory rejects file symlinks and other non-regular inputs such as pipes. Keep
input directories stable during a run: scanning and parsing are separate operations,
and these checks do not sandbox untrusted documents or protect against concurrent changes.

Header aliases live in `src/bom_intelligence/data/aliases.json`; pass `--aliases my.json`
to `profile`/`analyze` to use your own.

### Resume a batch

```bash
uv run bom analyze ./input --run-dir ./runs/demo --json-logs
uv run bom resume ./runs/demo --json-logs
uv run bom resume ./runs/demo --retry-failed
uv run bom resume ./runs/demo --retry-file 'costs/new quote.xlsx'
```

Each document outcome is committed to `checkpoints.sqlite3` before the next document
starts. Resume scans the original input folder again, reuses results for unchanged
paths and hashes, processes added or changed files, and removes deleted files from
the exports. An unreadable folder appears as a scan error. Its previous results
stay out of the exports, but their checkpoints remain available for the next resume.
The saved policy and aliases apply to every retry. Start a new run
directory when the tool, relevant dependencies, or configuration change. Custom
Python adapter registries are supported for new runs. Resume restores the built-in
adapters from the saved configuration.

`run.json` contains the run ID, start and completion time, and configuration and
runtime versions. When `completed_at` is null, the batch must finish or resume before
its exports can be treated as a complete set. `run-documents.jsonl` lists the hashes,
strategies, outcomes, diagnostic codes, and processing time for each document.
With `--json-logs`, stderr includes timestamp, run ID, stage and file identifiers
for tracing work. The logs omit evidence and raw document values. Paths may still
identify sensitive inputs, and the checkpoint database and extraction exports can
contain document values. Store the run directory with the same access controls as
its inputs. Git ignores the repository's `reports/` and `runs/` directories.

Use `bom report reports/run --shareable` for aggregate-only sharing. It writes
`summary.json` and `report.md` to a separate `report-shareable/` directory.
See [confidential document handling](SECURITY.md) before working with real data. See also the [representative evaluation procedure](docs/representative-evaluation.md).

### Analyze converted legacy Office files

Inventory lists `.xls` and `.ppt` as their own types. The native profilers read
`.xlsx`, `.xlsm` and `.pptx`. For legacy files, ask the document owner to
produce a macro-free `.xlsx` or `.pptx` in an approved environment with macros
and external content disabled. Keep both files in the batch input directory.

```bash
uv run bom record-conversion input legacy/quote.xls converted/quote.xlsx \
  --tool LibreOffice --tool-version YOUR_VERSION -o quote-conversion.json
uv run bom analyze input --conversion-record quote-conversion.json --run-dir runs/legacy
uv run bom resume runs/legacy
```

Repeat `--conversion-record` for additional pairs. Paths in each record are
relative to the input root. The record stores the tool and version supplied by
the operator, the recording time, and both SHA-256 hashes. Keep these private
records outside the input directory to avoid picking them up in inventory.

The batch verifies both hashes and checks that the converted package has the
expected Office main part and no detected macro parts. Valid converted files
use the usual profiler and validator. Their records retain the original and
converted file identities, with cell and slide locations referring to the
converted file. The original remains unsupported for direct profiling.
The record confirms which files were linked. Verifying that conversion
preserved the business meaning requires review of the converted document.

Missing, changed, or invalid pairs appear in the run manifest and route
available files to human review while the rest of the batch continues.
Resume rechecks the saved pairs. To analyze a new version of a conversion,
record it again to a new JSON file and start a new run directory.

### Analyze PDFs and images

```bash
uv run bom fixtures /tmp/bom-spatial --spatial
uv run bom analyze /tmp/bom-spatial -o runs/spatial --ocr eng
uv run bom evaluate runs/spatial --gold tests/fixtures/spatial-gold -o runs/spatial-metrics.json
uv run bom report runs/spatial --metrics runs/spatial-metrics.json
```

PDFium reads native PDF text and preserves its page positions. A table needs a
single recognized header and aligned BOM rows on each participating page.
The extractor leaves irregular layouts as positioned text for review.
References include the page number, text origin (`pdf_text` or `ocr`), and a
bounding box measured from the top left in fractions of the relevant page.
Native PDF positions use the unrotated page bounds. OCR positions use the
rendered page or original image frame.

Enable OCR by installing Tesseract and the desired language data, then passing
`--ocr eng` or a combination such as `--ocr eng+jpn`. Only image-only pages are
sent to the local engine. With OCR disabled, scanned inputs are routed to OCR
without extraction, and mixed native/image PDFs require page-by-page review.
OCR candidates always require human confirmation. Unclear tables retain the
positioned text available for review and produce no guessed rows.

The standard synthetic evaluation covers a native table, a complex layout, a
scanned PDF, a screenshot, and a deliberately degraded image. With Tesseract
5.5.5, the four expected OCR records matched, all remained in review, and the
degraded image produced no records. The evaluator reports OCR misses, false
positives and field errors separately. Representative sanitized documents
have yet to be evaluated.

### Review a finished run

```bash
uv run bom review reports/run
uv run bom review reports/run --export reports/run/reviewed.jsonl
```

Open the loopback address printed by `bom review`. The queue contains unaccepted
records and documents with no extracted record. Each decision saves the original
candidate, source hash, run ID, correction, UTC timestamp, and optional reviewer
and note. Correct changes one canonical value or field mapping at a time. Review
blocks submissions during a batch run or after its exports change. Restart the
review command after resuming to load the current candidates and saved decisions.

The run keeps decisions in `review.sqlite3`. The JSONL export is for evaluation
curation. Review leaves the machine-generated `records.jsonl` in place.
Both the database and export contain the original evidence and are private
run artifacts.

### Evaluate against prior review decisions

After analyzing the same source files again, compare the new candidates against
the earlier review export.

```bash
uv run bom evaluate-reviewed reports/next-run \
  --decisions reports/run/reviewed.jsonl \
  -o reports/next-run/review-metrics.json
```

The evaluator matches the relative path, source SHA-256, and exact position of
the part identifier. Acceptance checks the full canonical record and cited
locations. A correction checks only the field edited by the reviewer. Rejection
checks whether the same candidate values recur at that source location. Missing
documents, changed source hashes, and items without an unambiguous reference
location are reported as unscored. Document-level and semantic-mapping reviews
remain in the audit export. Semantic-mapping reviews use the evaluation below.

The terminal shows counts by decision type. The optional private report adds
review item IDs and reason codes without copying evidence, reviewer notes, or
field values. These metrics describe just the reviewed candidates. Continue to
use `bom evaluate` for full gold-set coverage and false-positive measurements.

## Review ambiguous BOM fields

Run a field-level review on a cell or a PowerPoint text shape. Known headers use the
vocabulary directly. For an unresolved field, the command sends the selected evidence
to an installed Ollama model on localhost. The output identifies the source locations
and returns a proposed mapping, supported alternatives, or an abstention. These
suggestions are for review and are separate from the batch output in `records.jsonl`.

```bash
uv run bom fixtures /tmp/bom-fixtures
uv run bom map-field /tmp/bom-fixtures/excel/merged_header.xlsx --label 'BOM!C2' --context 'parent header=BOM!C1' --context 'value=BOM!C3' --model qwen2.5:14b
uv run bom map-field /tmp/bom-fixtures/powerpoint/freeform_text.pptx --label 's1#6' --model qwen2.5:14b
uv run bom evaluate-semantic tests/fixtures/semantic/cases.json --model qwen2.5:14b -o reports/semantic.json
```

To add a mapping to an existing run's review queue, write the mapping and its
input evidence with `map-field --review-bundle reports/run/mapping.json`. Then use
`bom review reports/run --mapping reports/run/mapping.json`. The source must
match the filename and hash in the completed run. This also preserves the source
evidence when the mapper abstains.

`map-field` also accepts a JSON-serialized `SemanticRequest`. The evaluation compares
exact vocabulary matching with model-assisted escalation on ten annotated synthetic
cases. Each rate includes its numerator and denominator. Provider failures are counted
separately from decisions to abstain.

The 2026-12-01 synthetic run with Ollama 0.20.5 and `qwen2.5:14b` made five model
calls and reported no provider errors.

| Measure | Vocabulary only | Model-assisted |
| --- | ---: | ---: |
| Correct field and subtype on gold positive cases | 4/6 | 6/6 |
| False positives on gold negative cases | 0/4 | 0/4 |
| Correct abstentions on gold negative cases | 4/4 | 4/4 |
| Selections citing every required source location | 4/4 | 6/6 |

These figures describe the annotated fixtures. Evaluation on a representative
sanitized document set is pending.

### Evaluate reviewed field mappings

In the review queue, **Accept** confirms the mapping and the citations shown
with it. **Correct** sets the expected field. Select any required evidence and
enter the subtype if those should be scored. **Expect abstention** labels a
case where the supplied evidence does not justify a mapping. Ordinary rejection
and unsupported decisions are counted as excluded because they leave the
expected mapping unspecified.

Export the reviewed run and evaluate those decisions against a local model.

```bash
uv run bom evaluate-semantic --review-decisions reports/run/reviewed.jsonl \
  --model qwen2.5:14b -o reports/run/semantic-review-metrics.json
```

For reviewed evidence, the adapter verifies that Ollama has cloud features
disabled and that the selected model is local before sending text. The default
loopback port is 11434. Use `--ollama-port` for a separate local instance.
The terminal report contains aggregate measures and exclusion counts. The
optional private JSON adds normalized predictions and opaque review IDs.
The review export contains source text and stays private.

The [document engine benchmark](docs/document-engine-benchmark.md) compares native extraction with MarkItDown and Docling on the same generated fixtures.

## Development

```bash
uv run ruff check . && uv run ruff format --check . && uv run mypy src && uv run pytest
```

Synthetic fixtures are generated by code (`src/bom_intelligence/synthetic.py`), so no
binary or real documents are committed. Expected outputs live in `tests/fixtures/gold/`
and the tracked metrics in `tests/fixtures/baseline_metrics.json`; a behaviour change
fails the test suite until the gold/baseline is updated on purpose.
Field and provenance accuracy include missing gold records and documents in their
denominators, so an extraction omission cannot make those scores look perfect.
Field accuracy also compares fields whose expected value is empty.

In this evaluation, records are paired by part number within each gold document;
`record_precision` and `record_recall` therefore measure part-number matching, not
complete record correctness. Compare `field_exact_match` and `provenance_accuracy`
separately. `false_positive_rate` is the fraction of predicted records without a
matching gold part number (false positives divided by predictions), not the
false-positive rate over negative cases. Results outside the selected gold documents
are not scored. A metric with no applicable denominator is `null`.
`results_unscored` counts run documents outside the gold set; `gold_missing` counts
gold documents absent from the run. Duplicate document paths are rejected.
Gold provenance accepts the keys `part_number`, `cost`, and `schedule`; unknown
keys and empty locations are rejected so misspelled annotations are not ignored.

## Initial MVP

The first useful PoC should be able to:

- inventory `.xlsx`, `.xlsm`, and `.pptx` document sets
- profile Excel and PowerPoint structures
- classify why fixed-schema/macro-style extraction fails
- extract clean Excel table cases deterministically
- preserve exact source provenance
- evaluate results against synthetic/sanitized reference fixtures
- generate a reproducible failure/coverage report

AI is **not required** for the first analysis PoC.

## Package shape

```text
src/bom_intelligence/
  cli.py
  models/
  scanner/
  profiler/
  extractor/
  analyzer/
  validator/      # source verification and record assessment
  reporting/
  pipeline/       # adapter contracts, router, batch run
  evaluation/     # gold-set harness
tests/
samples/
reports/
```

## Data safety

This is a public repository. **Do not commit real company BOM, cost, schedule, supplier, or other confidential documents/data.** Use synthetic or explicitly sanitized fixtures only.

Scanning, profiling, batch analysis, resume, and reports work without an AI provider. Semantic calls are explicit, use the local Ollama adapter by default, and record provider/model identity. See [SECURITY.md](SECURITY.md) before processing confidential inputs.

## Recommended first implementation order

1. Issue #1 — project foundation and quality gates
2. Issue #2 — canonical BOM schema with provenance
3. Issue #3 — recursive file inventory scanner
4. inspect a small representative local/sanitized document set
5. Issue #4 — Excel profiler
6. Issue #5 — PowerPoint profiler
7. Issue #6 — refine failure taxonomy from observed evidence

The first engineering question is not **which LLM to use**. It is **what document patterns and failure modes actually exist**.
