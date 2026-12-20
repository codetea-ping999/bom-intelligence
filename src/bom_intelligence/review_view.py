"""HTML views for local BOM review. All document and reviewer data is escaped."""

from html import escape

from bom_intelligence.extractor.semantic import SemanticCandidate
from bom_intelligence.models.bom import ExtractionEvidence, SourceReference
from bom_intelligence.review import MappingBundle, ReviewEvent, ReviewItem, editable_fields
from bom_intelligence.vocabulary import FieldCategory

_STYLE = """
:root {color-scheme: light; color: #172724; background: #f0f4f2; font: 1rem/1.55 system-ui;}
* {box-sizing: border-box;}
body {max-width: 68rem; padding: 1rem; margin: auto;}
main {background: white; border: 1px solid #c7d6cf; padding: clamp(1rem, 4vw, 2.75rem);}
h1, h2, h3 {line-height: 1.22; overflow-wrap: anywhere;}
h1 {font-size: clamp(1.65rem, 5vw, 2.35rem); margin: 0 0 .85rem;}
h2 {font-size: 1.24rem; margin: 1.7rem 0 .5rem;}
h3 {font-size: 1rem; margin: 1.25rem 0 .5rem;}
p, li, dd {overflow-wrap: anywhere;}
nav {margin-bottom: .9rem;}
a {color: #065d4d; text-underline-offset: .15em;}
:focus-visible {outline: 3px solid #985500; outline-offset: 2px;}
.meta, small {color: #3c534b;}
.queue {list-style: none; padding: 0; margin: .5rem 0;}
.queue li {padding: .7rem 0; border-top: 1px solid #c7d6cf;}
.queue small {display: block;}
.split {display: grid; grid-template-columns: minmax(0, 1.2fr) minmax(0, 1fr); gap: 1.2rem;}
.split section {min-width: 0;}
pre {padding: .7rem; background: #eef4f0; border-left: 3px solid #62957f;
     white-space: pre-wrap; overflow-wrap: anywhere; font-size: .86rem;}
dl {margin: .75rem 0;}
dt {font-weight: 650;}
dd {margin: 0 0 .5rem;}
label {display: block; margin-top: .6rem;}
input, textarea, select {display: block; width: 100%; max-width: 36rem; font: inherit;
                        border: 1px solid #62766e; border-radius: .25rem; padding: .35rem;}
.evidence-choice {display: flex; align-items: baseline; gap: .5rem;}
.evidence-choice input {width: auto; flex: none;}
button {margin-top: 1rem; color: white; background: #065d4d; border: 1px solid #065d4d;
        border-radius: .25rem; font: inherit; font-weight: 650; padding: .45rem .85rem;}
fieldset {margin-top: 1rem; padding: .75rem; border: 1px solid #b4c5bc;}
.error {color: #8d2919; border-left: 3px solid #8d2919; padding: .25rem .75rem;}
@media (max-width: 48rem) {.split {grid-template-columns: minmax(0, 1fr);}}
"""


def page(title: str, content: str) -> str:
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{escape(title)} | BOM Intelligence</title><style>{_STYLE}</style>"
        f"</head><body><main>{content}</main></body></html>"
    )


def _name(item: ReviewItem) -> str:
    if item.record is not None:
        return f"{item.path} · {item.record.part.part_number}"
    if item.mapping is not None:
        return f"{item.path} · {item.mapping.request.request_id}"
    return item.path


def queue_page(items: list[ReviewItem], decisions: dict[str, ReviewEvent], offset: int) -> str:
    page_size = 50
    pending = sum(item.id not in decisions for item in items)
    rows = []
    for item in items[offset : offset + page_size]:
        event = decisions.get(item.id)
        status = "Pending" if event is None else event.decision.action.value.capitalize()
        rows.append(
            f'<li><a href="/item/{item.id}">{escape(_name(item))}</a>'
            f"<small>{status} · {escape(item.document_type.value)} · "
            f"{escape(item.strategy.value.replace('_', ' '))}</small></li>"
        )
    links = []
    if offset:
        links.append(f'<a href="/?offset={max(offset - page_size, 0)}">Previous page</a>')
    if offset + page_size < len(items):
        links.append(f'<a href="/?offset={offset + page_size}">Next page</a>')
    pagination = f'<nav aria-label="Queue pages">{" · ".join(links)}</nav>' if links else ""
    content = '<ul class="queue">' + "".join(rows) + "</ul>"
    if not rows:
        content = "<p>There are no candidates awaiting review in this run.</p>"
    return page(
        "Review queue",
        f'<h1>Review queue</h1><p class="meta">{pending} pending · '
        f"{len(items) - pending} reviewed</p>{content}{pagination}",
    )


def _location(source: SourceReference) -> str:
    bbox = source.bbox
    parts = (
        source.sheet,
        source.cell_range,
        f"slide {source.slide}" if source.slide is not None else None,
        f"page {source.page}" if source.page is not None else None,
        f"shape {source.shape_id}" if source.shape_id is not None else None,
        source.table_cell,
        source.text_origin.value if source.text_origin else None,
        f"box ({bbox.left:.3f}, {bbox.top:.3f}, {bbox.right:.3f}, {bbox.bottom:.3f})"
        if bbox
        else None,
    )
    return " · ".join(value for value in parts if value) or "document"


def _evidence(item: ReviewItem) -> str:
    evidence: tuple[ExtractionEvidence, ...] = item.positioned_evidence
    if item.record is not None:
        evidence = item.record.metadata.evidence
    elif item.mapping is not None:
        evidence = item.mapping.request.evidence
    rows = [
        f"<dt>{f'{index}. ' if item.mapping is not None else ''}"
        f"{escape(e.field)} · {escape(_location(e.source))}</dt>"
        f"<dd><pre>{escape(e.source.original_text or 'No text recorded')}</pre></dd>"
        for index, e in enumerate(evidence, start=1)
    ]
    rows += [
        f"<dt>{escape(d.code.value)} · {escape(e.location.label())}</dt>"
        f"<dd><pre>{escape(e.text or 'No text recorded')}</pre></dd>"
        for d in item.diagnostics
        for e in (*d.evidence, *d.candidates)
    ]
    return "<dl>" + "".join(rows) + "</dl>" if rows else "<p>No evidence text was extracted.</p>"


def _candidate(item: ReviewItem) -> str:
    if item.record is not None:
        payload = item.record.model_dump_json(
            indent=2,
            exclude={
                "metadata": True,
                "part": {"source"},
                "costs": {"__all__": {"source"}},
                "schedules": {"__all__": {"source"}},
            },
        )
        return f"<p>{escape(item.record.metadata.method.value)}</p><pre>{escape(payload)}</pre>"
    if item.mapping is None:
        return "<p>No record or mapping has been proposed.</p>"
    mapping = item.mapping.result
    response = mapping.response
    selected = response.selected
    lines = [f"<p>{escape(mapping.identity.provider)} · {escape(mapping.identity.model)}</p>"]
    if selected is None:
        lines.append("<p>The mapper abstained.</p>")
    else:
        lines.append("<h3>Proposed field</h3>" + _mapping_choice(selected, item.mapping))
    if response.alternatives:
        alternatives = "".join(
            _mapping_choice(choice, item.mapping) for choice in response.alternatives
        )
        lines.append(f"<h3>Alternatives</h3>{alternatives}")
    return "".join(lines)


def _mapping_choice(choice: SemanticCandidate, bundle: MappingBundle) -> str:
    kind = f" · {escape(choice.subtype)}" if choice.subtype else ""
    cited = ", ".join(
        str(index)
        for index, e in enumerate(bundle.request.evidence, start=1)
        if e in choice.evidence
    )
    return (
        f"<p>{escape(choice.field.value)}{kind} · score {choice.confidence:.2f}"
        f" · Evidence {cited}</p>"
    )


def _findings(item: ReviewItem) -> str:
    warnings = [f"{d.code.value}: {d.message}" for d in item.diagnostics]
    warnings += list(item.notes)
    if item.record is not None:
        warnings += list(item.record.metadata.warnings)
    if item.mapping is not None:
        warnings += list(item.mapping.result.response.warnings)
    assessment = item.assessment
    factors = ""
    if assessment is not None:
        warnings += [f"{finding.field}: {finding.message}" for finding in assessment.findings]
        factors = (
            f"<p>{escape(assessment.status.value.capitalize())} · score "
            f"{assessment.confidence:.2f}</p><dl>"
            + "".join(
                f"<dt>{escape(name.replace('_', ' '))}</dt><dd>{value:.2f}</dd>"
                for name, value in assessment.factors.model_dump().items()
            )
            + "</dl>"
        )
    listing = "<ul>" + "".join(f"<li>{escape(text)}</li>" for text in warnings) + "</ul>"
    return factors + (listing if warnings else "<p>No warnings recorded.</p>")


def _form(item: ReviewItem, token: str) -> str:
    can_accept = item.record is not None or (
        item.mapping is not None and item.mapping.result.response.selected is not None
    )
    accept = '<option value="accept">Accept</option>' if can_accept else ""
    fields = editable_fields(item.record) if item.record is not None else tuple(FieldCategory)
    options = "".join(
        f'<option value="{escape(field)}">{escape(field)}</option>' for field in fields
    )
    value_label = "Corrected value" if item.record is not None else "Canonical subtype (optional)"
    abstain = '<option value="abstain">Expect abstention</option>' if item.mapping else ""
    citations = ""
    if item.mapping is not None:
        citations = "<p>Required evidence for the corrected mapping (optional)</p>" + "".join(
            '<label class="evidence-choice">'
            f'<input type="checkbox" name="required_evidence" value="{index}">'
            f"<span>{index}. {escape(e.field)} · {escape(_location(e.source))}</span></label>"
            for index, e in enumerate(item.mapping.request.evidence, start=1)
        )
    return f"""
    <form method="post" action="/item/{item.id}">
    <input type="hidden" name="csrf" value="{escape(token)}">
    <label for="action">Action</label><select id="action" name="action" required>
      <option value="">Choose an action</option>{accept}<option value="correct">Correct</option>
      {abstain}<option value="reject">Reject</option>
      <option value="unsupported">Mark unsupported</option>
    </select>
    <fieldset><legend>Correction details</legend>
      <label for="field">Canonical field</label><select id="field" name="field">
        <option value="">Choose a field</option>{options}</select>
      <label for="value">{value_label}</label><input id="value" name="value" maxlength="1000">
      {citations}
    </fieldset>
    <label for="reviewer">Reviewer (optional)</label>
    <input id="reviewer" name="reviewer" maxlength="200">
    <label for="note">Note (optional)</label>
    <textarea id="note" name="note" maxlength="2000"></textarea>
    <button>Save decision</button></form>"""


def item_page(
    item: ReviewItem, event: ReviewEvent | None, token: str, *, error: str | None = None
) -> str:
    warning = f'<p class="error" role="alert">{escape(error)}</p>' if error else ""
    if event is None:
        decision = _form(item, token)
    else:
        decision = (
            f"<p>Saved · {escape(event.decision.action.value.capitalize())} · "
            f"{escape(event.submitted_at.isoformat())}</p>"
            f"<pre>{escape(event.decision.model_dump_json(indent=2))}</pre>"
        )
    return page(
        "Review candidate",
        f'<nav aria-label="Review"><a href="/">Back to queue</a></nav>'
        f"<h1>{escape(_name(item))}</h1>"
        f'<p class="meta">{escape(item.document_type.value)} · '
        f"{escape(item.strategy.value.replace('_', ' '))}</p>"
        f'<div class="split"><section><h2>Source evidence</h2>{_evidence(item)}</section>'
        f"<section><h2>Proposed candidate</h2>{_candidate(item)}</section></div>"
        f"<section><h2>Confidence and warnings</h2>{_findings(item)}</section>"
        f"<section><h2>Review decision</h2>{warning}{decision}</section>",
    )
