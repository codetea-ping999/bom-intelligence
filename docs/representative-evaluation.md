# Evaluating a representative document set

This procedure is for an environment approved by the data owner. Keep source files,
annotations, run artifacts and backups on approved storage outside the repository.
Sanitized does not automatically mean public: inspect hidden sheets, formulas and
cached values, metadata, comments, images and embedded content, and obtain the
owner's approval before sharing. See [SECURITY.md](../SECURITY.md). Do not put real
business data in this public repository, issues, PRs or CI.

1. Select a sample covering the formats and layout variations in the intended
   workflow. Record how it was selected and which documents are excluded; a small
   convenience sample cannot establish population-wide accuracy.
2. Independently annotate each document before comparing with extractor output.
   Use one gold JSON file per document, named by appending `.json` to its path
   relative to the input root. For example, `excel/example.xlsx` is represented by
   `gold/excel/example.xlsx.json`. The synthetic example
   [`clean_table.xlsx.json`](../tests/fixtures/gold/excel/clean_table.xlsx.json)
   shows record values and sheet/cell provenance; the
   [`merged_header.xlsx.json`](../tests/fixtures/gold/excel/merged_header.xlsx.json)
   example shows a document routed for review with no automatic records.
3. Record `path`, expected strategy and diagnostic codes, and, when known, the
   layout hint. For each expected automatic record record the part number, expected
   fields and annotated provenance. A missing optional field in gold defaults to
   `null` and is scored as an expected empty value, not as unknown. Provenance is
   scored only for keys actually annotated. Do not copy the extractor's predictions
   as ground truth; ambiguous cases require a documented human decision.
4. Run the deterministic workflow using paths on approved storage (replace the
   placeholders below). The report and JSONL files can contain source values and
   paths; they are private artifacts.

   ```sh
   uv run bom analyze /approved/input -o /approved/run
   uv run bom evaluate /approved/run --gold /approved/gold -o /approved/metrics.json
   uv run bom report /approved/run --metrics /approved/metrics.json
   ```

5. Check that every intended sample document has exactly one gold entry and that
   `documents` and per-document details match the intended cohort. Results outside
   the gold set are not scored. Review missing documents, unknown or unsupported
   formats, the strategy and diagnostics, record matching, field values and source
   locations before interpreting aggregate numbers. Keep the private gold set
   unchanged during a comparison, and record tool version and sample selection.
6. Only share aggregates with the owner's approval; small groups can still be
   identifying. For an aggregate-only report use `bom report /approved/run
   --shareable -o /approved/shareable` with an empty output directory. That report
   excludes per-document output and caller-supplied metrics, so it is not a shareable
   export of the gold evaluation. Apply the owner's retention policy to all copies.

The fixture baseline and any results from this procedure describe their respective
sample sets. Model-assisted evaluation, external providers, and production isolation
need separate approval and validation.
