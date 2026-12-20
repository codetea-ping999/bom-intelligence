# Handling confidential BOM documents

Use synthetic files for development, tests, issues, and demonstrations. A sanitized
fixture may be shared after its owner approves the removal of business data and
identifiers, including hidden sheets, cached values, document properties and
embedded content. Keep real company documents out of this public repository.

## Processing and storage

- Process real documents only in an approved environment. Keep the input, run
  directory, review output, and any backups under the same access controls, on
  approved storage outside the repository.
- Inventory, profiling, batch extraction, resume, and report commands run without
  an AI provider. Only explicit semantic commands send model input. Those commands
  pass the selected evidence, including text and locations, to Ollama at
  `127.0.0.1`. Semantic command output identifies the provider and model.
- For confidential inputs, use the deterministic workflow by default. Before
  using a model, confirm the organization allows it and use a trusted instance
  with cloud features disabled and outbound access restricted. Loopback identifies
  the client connection, and the server's configuration controls onward traffic.
  See [Ollama's local-only configuration](https://docs.ollama.com/faq#how-do-i-disable-ollamas-cloud-features).
- Keep source files and derived artifacts for the period set by the data owner.
  Review and remove the run directory, SQLite checkpoints, JSONL exports, reports,
  and any model or service logs as part of the same retention process.

## What may be shared

Default reports, scan outputs, structured logs, and checkpoint data are for
internal use. Paths, source locations, error messages, review notes, and evidence
can identify a customer or reveal costs or schedules. Structured stage logs are
opt-in and contain file identifiers and diagnostic codes.

Use `bom report RUN_DIR --shareable -o EMPTY_DIR` to generate just the aggregate
JSON and Markdown reports. This export omits per-document results, evidence and
caller-supplied metrics. Check that the audience may receive those aggregate
counts, especially for small batches.

The browser review server binds to loopback. Keep the run and its review SQLite
database, mapping bundles, and exported decisions on approved storage. The review
form can contain original evidence and should be used from the same machine.

## Office input boundaries

- The native readers inspect ZIP metadata before opening package contents. The
  limits are 128 MiB on disk, 256 MiB total expanded size, 64 MiB per entry, and
  4,096 entries. Files outside these limits are routed away from normal extraction.
- Readers require regular files. The inventory skips symbolic links and named
  pipes, so a reference inside the input tree is not treated as source data.
- Office files are parsed as data. Macros and embedded executables remain inert.
  Formula output uses stored values when available. Keep links and external content
  in view during review without opening them from an untrusted document.
- BOM Intelligence only records and verifies the files supplied for a legacy
  conversion. Perform the conversion in an approved environment with macros
  and external content disabled. Keep the original, converted output and
  conversion record under the same access controls and retention policy.
- Archive limits address file expansion. For untrusted sources run the worker
  under an OS or container memory limit and a wall-clock timeout. The current
  CLI does not supply that process isolation or a per-document wall-clock cutoff.

### Threat cases and operational controls

| Threat | Existing boundary | Additional operating control |
|---|---|---|
| A compressed Office package expands to exhaust memory or disk | Archive and entry sizes and counts are checked before parsing. | Run untrusted inputs with OS memory, disk and wall-clock limits; archive metadata checks alone are not a sandbox. |
| A workbook contains macros, embedded executables or external links | Native readers parse the document as data; they do not execute macros or embedded objects. | Do not open or convert untrusted documents in an interactive Office application without disabling macros and external content. |
| A file or directory link points outside the intended input tree | Inventory skips symbolic links and readers require regular files. | Keep the input tree on access-controlled storage; avoid concurrent changes while processing. |
| Source text, paths or error details reveal confidential data | Run artifacts and normal reports are private; the shareable report contains aggregates only. | Review aggregate counts before sharing and delete derived artifacts according to the data owner's policy. |
| A malicious document exploits a parser or consumes excessive CPU | Archive checks and format-specific limits reduce exposure. | Use an isolated, patched execution environment with no unnecessary network access and a wall-clock limit. |

## PDF and image input boundaries

- PDF/image inputs have a 64 MiB file limit. PDF inspection allows 24 pages and
  caps extracted text. OCR is limited to eight raster pages, 12 million pixels
  per raster, and 15 seconds per page.
- The optional OCR path passes raster data on standard input to a local Tesseract
  executable. Keep the executable and installed language data under the same
  trust policy as other local dependencies. PDF and image parsers still require
  OS-level isolation for untrusted inputs.
- Positioned text and bounding boxes are private run evidence. The aggregate
  shareable report omits them.

## Test network boundary

- The test session installs a Python audit hook that rejects non-loopback socket
  connections and DNS lookups. Tests may bind local servers on loopback for
  integration coverage; model-backed tests use fakes and do not contact a provider.
