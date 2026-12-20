# Document engine benchmark

This records the [Phase 5 comparison](https://github.com/codetea-ping999/bom-intelligence/issues/19)
against the 19 generated fixtures and existing gold JSON from
[Phase 2](https://github.com/codetea-ping999/bom-intelligence/issues/9).
The comparison runs native BOM extraction, MarkItDown 0.1.9 and Docling 2.155.0.
The recorded run uses source revision
[`bbc42c0`](https://github.com/codetea-ping999/bom-intelligence/commit/bbc42c051ae82b4b63af247ae1af568c41613c7a),
Python 3.12, and locally prefetched model files. The per-fixture measurements,
package versions, timings, memory use, and model hashes are in
[document-engine-benchmark.json](document-engine-benchmark.json).

## Decision

Keep the native parser as the primary Office path. Its gold evaluation preserved
all 48 populated-field source locators, including worksheet or shape identity,
and handled the hidden-sheet price as expected. Both converters retained the
expected values in the 18 gold rows and emitted the older, hidden-sheet price
as additional data. Require visibility-aware selection and source-level
traceability before giving any converter responsibility for BOM records.

Docling is the candidate for a targeted fallback evaluation. It preserved
both tables in the multi-table fixture, all three merged cells in the merged
header fixture, and both reference shape boxes. It retained source coordinates
for 39 of 48 gold field references. The available coordinates are weaker than
a named Excel sheet or an original PowerPoint shape ID. It also recovered the
text in the supplemental PDF and image when its models were prefetched.

The follow-up native run recovered the markers in both extension fixtures
using PDF text and local Tesseract 5.5.5. It retained positioned evidence
and routed the one-line examples to spatial review, since they do not
represent complete BOM tables. MarkItDown recovered the PDF marker.

MarkItDown remains a candidate for plain text previews. Its XLSX output
combined both tables in the multi-table fixture and omitted spans. A
readable Markdown table alone cannot establish source traceability or
business-field meaning.

## Measurements

| Gold measurement | Native | MarkItDown | Docling |
| --- | ---: | ---: | ---: |
| Expected part IDs | 18/18 | 18/18 | 18/18 |
| Complete rows | 18/18 | 18/18 | 18/18 |
| Expected values on the source row | 66/66 | 66/66 | 66/66 |
| Exact field source locators | 48/48 | 0/48 | 0/48 |
| Source ordinal and cell coordinates | 48/48 | 0/48 | 39/48 |
| Layout probes | 4/4 | 1/4 | 4/4 |
| PowerPoint text shape boxes | 2/2 | 0/2 | 2/2 |
| Supplementary part IDs in review cases | 2/11 | 11/11 | 11/11 |
| Hidden-sheet price emitted | No | Yes | Yes |
| Initialization (ms) | 234.184 | 441.507 | 1684.363 |
| Gold fixture median (ms) | 4.49 | 7.65 | 2.47 |
| Gold batch conversion (ms) | 101.91 | 173.61 | 2740.33 |
| Gold fixture peak RSS (MiB) | 68.531 | 152.141 | 705.391 |
| Peak RSS including extension probes (MiB) | 72.484 | 152.578 | 1256.422 |
| Denied Python socket operations | 0 | 0 | 0 |
| Installed Python distributions | 13 | 36 | 109 |

The harness tests field values within the row containing the matching part
ID. It normalizes numeric prices, dates and whitespace. Source locators are
graded independently of value recovery. The exact tier requires the native
locator form in the gold data. The coordinate tier checks the original cell
using the sheet ordinal, or checks the slide ordinal and position within its
table. The Docling XLSX adapter reads the source-grid origin and cell offset
from the structured representation. It leaves PowerPoint table offsets
unscored when the original source-cell identity is unclear.

The four layout probes cover a merged header, two side-by-side tables, a
PowerPoint native table, and a full-slide image. The PowerPoint spatial metric
uses known slide coordinates for one freeform value and one grouped value.
Supplementary IDs track text available for review in files where gold expects
no automatic BOM records. The two supplemental extension fixtures use a
valid text PDF and a small printed-text PNG. They have separate results.

The Markdown and JSON reports include setup time, per-fixture conversion
time, peak RSS for the gold run and the extension run, Python package
versions, and SHA-256 hashes of prefetched model files. The reference
Tesseract run also records OCR-specific accuracy separately in
[spatial-evaluation.json](spatial-evaluation.json): 4/4 OCR records matched,
0% record-miss and field-error rates, and all four candidates routed to review.
Engines run serially
in separate processes and reuse a converter within each run. Timing is
descriptive for the recorded machine.

## Reproduce on macOS or Linux

From the checkout root, use separate Python 3.12 environments for each engine.
The installation and optional model download complete before document
processing starts.

```sh
BOM_BENCHMARK_ROOT=$(mktemp -d)
UV_PROJECT_ENVIRONMENT="$BOM_BENCHMARK_ROOT/native" uv sync --locked --no-dev --python 3.12
uv venv --python 3.12 "$BOM_BENCHMARK_ROOT/markitdown"
uv pip install --python "$BOM_BENCHMARK_ROOT/markitdown/bin/python" \
  'markitdown[xlsx,xls,pptx,pdf]==0.1.9' 'markdown-it-py==4.3.0'
uv venv --python 3.12 "$BOM_BENCHMARK_ROOT/docling"
uv pip install --python "$BOM_BENCHMARK_ROOT/docling/bin/python" \
  'docling==2.155.0' 'onnxruntime==1.32.0'

"$BOM_BENCHMARK_ROOT/docling/bin/docling-tools" models download layout rapidocr \
  --output-dir "$BOM_BENCHMARK_ROOT/models"

"$BOM_BENCHMARK_ROOT/native/bin/python" scripts/benchmark_document_engines.py \
  --markitdown-python "$BOM_BENCHMARK_ROOT/markitdown/bin/python" \
  --docling-python "$BOM_BENCHMARK_ROOT/docling/bin/python" \
  --docling-models "$BOM_BENCHMARK_ROOT/models" --native-ocr eng
```

The command writes `reports/engine-benchmark/report.md` and `metrics.json`.
The `--native-ocr eng` option needs Tesseract and its English language data
and applies to the native extension fixtures. The default invocation keeps
native PDF text extraction and routes image-only inputs to review.
Omitting `--docling-models` exercises Office conversion in an isolated empty
model cache. The report then records the missing local assets for the Docling
extension probes. The package lists in `metrics.json` record the resolved
environment for tighter reproduction with `uv pip sync`.

## Offline and enterprise considerations

The benchmark workers set Hugging Face and Transformers offline modes, deny
Python socket operations with an audit hook, and use a temporary model cache.
The recorded run made zero denied socket attempts. This is a Python-level
boundary; deployments that process untrusted input should also apply OS or
container network isolation. MarkItDown uses the local-file API with plugins
disabled. Docling disables remote services and external plugins, and the
optional PDF and image checks use local prefetched assets.
[MarkItDown local-only processing](https://github.com/microsoft/markitdown#security-considerations) and
[Docling offline setup](https://docling-project.github.io/docling/usage/advanced_options/).

Both projects use the MIT license. Enterprise adoption also requires review
of the selected dependency and model licenses, the deployment's egress
controls, and how hidden or embedded data is handled.
[MarkItDown license](https://github.com/microsoft/markitdown/blob/main/LICENSE) and
[Docling license](https://github.com/docling-project/docling/blob/main/LICENSE).
