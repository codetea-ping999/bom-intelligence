from __future__ import annotations

import json
import re
import stat
import sys
from datetime import UTC, datetime
from decimal import Decimal
from http import HTTPStatus
from http.client import HTTPConnection
from pathlib import Path
from shutil import copyfile
from threading import Thread
from urllib.parse import urlencode

import pytest
from pydantic import ValidationError

from bom_intelligence.cli import main
from bom_intelligence.evaluation.reviewed import evaluate_reviewed, load_review_events
from bom_intelligence.extractor.semantic import (
    ProviderIdentity,
    SemanticCandidate,
    SemanticExtractionResult,
    SemanticRequest,
    SemanticResponse,
)
from bom_intelligence.pipeline import analyze_directory, read_results, resume_directory
from bom_intelligence.pipeline.checkpoint import open_checkpoints
from bom_intelligence.review import (
    Action,
    AlreadyReviewedError,
    MappingBundle,
    MappingCorrection,
    ReviewDecision,
    ReviewEvent,
    ReviewQueue,
    ReviewSnapshotError,
    ValueCorrection,
)
from bom_intelligence.review_web import ReviewServer
from bom_intelligence.validator import RoutingPolicy
from bom_intelligence.vocabulary import FieldCategory


@pytest.fixture
def completed_run(tmp_path: Path, fixture_dir: Path) -> Path:
    source = tmp_path / "input"
    source.mkdir()
    copyfile(fixture_dir / "excel/clean_table.xlsx", source / "Review & test.xlsx")
    output = tmp_path / "run"
    analyze_directory(source, output, policy=RoutingPolicy(auto_accept_threshold=1))
    return output


def test_review_actions_audit_and_export(completed_run: Path) -> None:
    run = completed_run
    candidates = run / "results.jsonl"
    accepted = run / "records.jsonl"
    before = (candidates.read_bytes(), accepted.read_bytes())
    queue = ReviewQueue(run)
    first, second, third = queue.items.values()
    with pytest.raises(ValidationError):
        queue.decide(
            first.id,
            ReviewDecision(
                action=Action.CORRECT,
                correction=ValueCorrection(field="costs.0.value", value="text"),
            ),
        )
    assert not queue.decisions()
    event = queue.decide(
        first.id,
        ReviewDecision(
            action=Action.CORRECT,
            reviewer="qa",
            note="checked against the source",
            correction=ValueCorrection(field="part.part_number", value="Corrected P-100"),
        ),
    )
    assert event.corrected_record is not None
    assert event.corrected_record.part.part_number == "Corrected P-100"
    assert event.original.record != event.corrected_record
    assert event.original.sha256 and event.original.run_id and event.submitted_at.tzinfo
    queue.decide(second.id, ReviewDecision(action=Action.ACCEPT))
    queue.decide(third.id, ReviewDecision(action=Action.REJECT))
    with pytest.raises(AlreadyReviewedError):
        ReviewQueue(run).decide(first.id, ReviewDecision(action=Action.REJECT))
    assert (candidates.read_bytes(), accepted.read_bytes()) == before

    export = run / "reviewed.jsonl"
    assert main(["review", str(run), "--export", str(export)]) == 0
    lines = [ReviewEvent.model_validate_json(line) for line in export.read_bytes().splitlines()]
    assert [line.decision.action for line in lines] == [
        Action.CORRECT,
        Action.ACCEPT,
        Action.REJECT,
    ]
    assert lines[0] == event
    assert main(["review", str(run), "--export", str(export)]) == 2


def test_review_saves_only_against_current_completed_batch(
    completed_run: Path, fixture_dir: Path
) -> None:
    queue = ReviewQueue(completed_run)
    first, second, _ = queue.items.values()
    decision = ReviewDecision(action=Action.ACCEPT)
    saved = queue.decide(first.id, decision)

    with open_checkpoints(completed_run), pytest.raises(ReviewSnapshotError, match="running"):
        queue.decide(second.id, decision)
    assert queue.decisions() == {first.id: saved}

    copyfile(
        fixture_dir / "excel/alias_variation.xlsx",
        completed_run.parent / "input" / "Review & test.xlsx",
    )
    resume_directory(completed_run)
    with pytest.raises(ReviewSnapshotError, match="changed"):
        queue.decide(second.id, decision)
    refreshed = ReviewQueue(completed_run)
    assert first.id not in refreshed.items
    assert refreshed.decisions() == {first.id: saved}
    current = next(iter(refreshed.items.values()))
    fresh_decision = refreshed.decide(current.id, decision)
    assert fresh_decision.original.sha256 != saved.original.sha256


def test_evaluate_reviewed_cli_uses_original_locations(completed_run: Path) -> None:
    queue = ReviewQueue(completed_run)
    first, second, third = queue.items.values()
    queue.decide(
        first.id,
        ReviewDecision(
            action=Action.CORRECT,
            correction=ValueCorrection(field="part.part_number", value="verified-id"),
            reviewer="private reviewer",
        ),
    )
    queue.decide(second.id, ReviewDecision(action=Action.ACCEPT))
    queue.decide(third.id, ReviewDecision(action=Action.REJECT))
    export = completed_run / "reviews.jsonl"
    queue.export(export)

    baseline = completed_run / "baseline.json"
    args = ["evaluate-reviewed", str(completed_run), "--decisions", str(export)]
    assert main([*args, "-o", str(baseline)]) == 0
    report = json.loads(baseline.read_text())
    assert report["by_action"] == {
        "correct": {"failed": 1},
        "accept": {"passed": 1},
        "reject": {"failed": 1},
    }
    assert main([*args, "-o", str(baseline)]) == 2
    assert "private reviewer" not in baseline.read_text()
    assert "verified-id" not in baseline.read_text()
    if sys.platform != "win32":  # Windows reports no POSIX mode bits
        assert not stat.S_IMODE(baseline.stat().st_mode) & 0o077

    (doc,) = read_results(completed_run)
    corrected = doc.records[0].model_copy(
        update={"part": doc.records[0].part.model_copy(update={"part_number": "verified-id"})}
    )
    next_run = doc.model_copy(update={"records": (doc.records[1], corrected), "assessments": ()})
    events = load_review_events(export)
    updated = evaluate_reviewed([next_run], events)
    assert updated["passed"] == 3
    assert updated["failed"] == 0
    changed_input = next_run.model_copy(update={"sha256": "f" * 64})
    cross_hash = evaluate_reviewed([changed_input], events)
    assert cross_hash["scored"] == 0
    assert cross_hash["unscored"] == 3


def test_reviewed_correction_matches_the_specific_cost_source(completed_run: Path) -> None:
    (doc,) = read_results(completed_run)
    first = next(iter(ReviewQueue(completed_run).items.values()))
    record = doc.records[0]
    (initial,) = record.costs
    assert initial.source is not None
    additional = initial.model_copy(
        update={"source": initial.source.model_copy(update={"cell_range": "F2"})}
    )
    reference = record.model_copy(update={"costs": (initial, additional)})
    item = first.model_copy(update={"record": reference})
    value = Decimal("112")
    reviewed_cost = additional.model_copy(update={"value": value})
    reviewed_record = reference.model_copy(update={"costs": (initial, reviewed_cost)})
    event = ReviewEvent(
        item_id=item.id,
        submitted_at=datetime.now(UTC),
        original=item,
        decision=ReviewDecision(
            action=Action.CORRECT, correction=ValueCorrection(field="costs.1.value", value="112")
        ),
        corrected_record=reviewed_record,
    )
    reordered = reference.model_copy(
        update={"costs": (reviewed_cost, initial.model_copy(update={"value": Decimal("99")}))}
    )
    changed = doc.model_copy(update={"records": (reordered,)})
    assert evaluate_reviewed([changed], [event])["passed"] == 1
    tampered = event.model_dump(mode="json")
    tampered["corrected_record"]["costs"][1]["value"] = "999"
    export = completed_run / "tampered.jsonl"
    export.write_text(json.dumps(tampered) + "\n")
    with pytest.raises(ValueError, match="invalid review decision on line 1"):
        load_review_events(export)


def test_mapping_bundle_keeps_source_and_alternatives(completed_run: Path) -> None:
    first = next(iter(ReviewQueue(completed_run).items.values()))
    assert first.record is not None
    evidence = first.record.metadata.evidence[:1]
    request = SemanticRequest(request_id="ambiguous-label", evidence=evidence)
    choice = SemanticCandidate(field=FieldCategory.COST, confidence=0.61, evidence=evidence)
    result = SemanticExtractionResult(
        request_id=request.request_id,
        identity=ProviderIdentity(provider="ollama", model="fixture"),
        response=SemanticResponse(alternatives=(choice,)),
    )
    path = completed_run / "mapping.json"
    MappingBundle(request=request, result=result).save(path)
    queue = ReviewQueue(completed_run, [MappingBundle.model_validate_json(path.read_bytes())])
    item = next(item for item in queue.items.values() if item.mapping is not None)
    assert item.mapping is not None
    assert item.mapping.request.evidence == evidence
    assert item.mapping.result.response.alternatives == (choice,)
    with pytest.raises(ValueError, match="no proposed"):
        queue.decide(item.id, ReviewDecision(action=Action.ACCEPT))
    event = queue.decide(
        item.id,
        ReviewDecision(
            action=Action.CORRECT,
            correction=MappingCorrection(field=FieldCategory.COST, subtype="production"),
        ),
    )
    assert event.original.mapping == item.mapping
    assert event.decision.correction == MappingCorrection(
        field=FieldCategory.COST, subtype="production"
    )


def test_http_review_posts_and_displays_saved_decision(completed_run: Path) -> None:
    queue = ReviewQueue(completed_run)
    item = next(iter(queue.items.values()))
    with ReviewServer(queue, 0) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        path = f"/item/{item.id}"
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=3)

        def post(token: str) -> tuple[int, str]:
            connection.request(
                "POST",
                path,
                urlencode({"csrf": token, "action": "unsupported"}),
                {"Content-Type": "application/x-www-form-urlencoded", "Origin": server.url},
            )
            reply = connection.getresponse()
            return reply.status, reply.read().decode()

        try:
            connection.request("GET", path, headers={"Host": "unexpected.test"})
            denied = connection.getresponse()
            assert denied.status == HTTPStatus.FORBIDDEN
            denied.read()
            connection.request("GET", path)
            reply = connection.getresponse()
            assert reply.status == HTTPStatus.OK
            html = reply.read().decode()
            assert reply.getheader("Cache-Control") == "no-store"
            assert reply.getheader("Referrer-Policy") == "same-origin"
            assert "Review &amp; test.xlsx" in html
            assert "Source evidence" in html and "Confidence and warnings" in html
            token = re.search(r'name="csrf" value="([^"]+)"', html)
            assert token is not None
            assert post("forged")[0] == HTTPStatus.FORBIDDEN
            assert post(token[1])[0] == HTTPStatus.SEE_OTHER
            assert post(token[1])[0] == HTTPStatus.CONFLICT
            connection.request("GET", path)
            assert "Saved · Unsupported" in connection.getresponse().read().decode()
            resume_directory(completed_run)
            status, body = post(token[1])
            assert status == HTTPStatus.CONFLICT and "Review needs to be reopened" in body
        finally:
            connection.close()
            server.shutdown()
            thread.join(timeout=3)
