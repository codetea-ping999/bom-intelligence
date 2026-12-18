from __future__ import annotations

import json
import sys
from http import HTTPStatus
from http.client import HTTPConnection
from pathlib import Path
from shutil import copyfile
from threading import Thread
from urllib.parse import urlencode

import pytest
from pydantic import ValidationError

from bom_intelligence.cli import main
from bom_intelligence.evaluation.reviewed import load_review_events
from bom_intelligence.evaluation.reviewed_semantic import curate_reviewed_semantics
from bom_intelligence.extractor.evidence import request_from_document
from bom_intelligence.extractor.ollama import OllamaExtractor
from bom_intelligence.extractor.semantic import (
    ProviderIdentity,
    SemanticCandidate,
    SemanticExtractionResult,
    SemanticRequest,
    SemanticResponse,
)
from bom_intelligence.pipeline import analyze_directory
from bom_intelligence.review import (
    Action,
    MappingBundle,
    MappingCorrection,
    ReviewDecision,
    ReviewQueue,
)
from bom_intelligence.review_web import ReviewServer
from bom_intelligence.validator import RoutingPolicy
from bom_intelligence.vocabulary import FieldCategory


def _bundle(
    request: SemanticRequest, field: FieldCategory = FieldCategory.SCHEDULE
) -> MappingBundle:
    return MappingBundle(
        request=request,
        result=SemanticExtractionResult(
            request_id=request.request_id,
            identity=ProviderIdentity(provider="fixture", model="old"),
            response=SemanticResponse(
                selected=SemanticCandidate(
                    field=field,
                    confidence=0.8,
                    evidence=request.evidence[:1],
                )
            ),
        ),
    )


@pytest.fixture
def prepared(tmp_path: Path, fixture_dir: Path) -> tuple[Path, list[MappingBundle]]:
    source = tmp_path / "input"
    source.mkdir()
    book = source / "private-name.xlsx"
    copyfile(fixture_dir / "excel/merged_header.xlsx", book)
    run = tmp_path / "run"
    analyze_directory(source, run, policy=RoutingPolicy(auto_accept_threshold=1))
    bundles = [
        _bundle(
            request_from_document(
                book,
                label="BOM!C2",
                context=(("parent header", "BOM!C1"), ("value", "BOM!C3")),
            ),
            FieldCategory.COST,
        ),
        _bundle(
            request_from_document(
                book,
                label="BOM!D2",
                context=(("parent header", "BOM!C1"), ("value", "BOM!D3")),
            )
        ),
        _bundle(request_from_document(book, label="BOM!C2")),
        _bundle(request_from_document(book, label="BOM!D2")),
    ]
    return run, bundles


def test_reviewed_semantic_cli_scores_only_explicit_expectations(
    prepared: tuple[Path, list[MappingBundle]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run, bundles = prepared
    queue = ReviewQueue(run, bundles)
    items = [item for item in queue.items.values() if item.mapping is not None]
    assert [item.mapping for item in items] == bundles
    queue.decide(items[0].id, ReviewDecision(action=Action.ACCEPT))
    queue.decide(
        items[1].id,
        ReviewDecision(
            action=Action.CORRECT,
            reviewer="private reviewer",
            correction=MappingCorrection(field=FieldCategory.COST, required_evidence=(1, 2)),
        ),
    )
    queue.decide(items[2].id, ReviewDecision(action=Action.ABSTAIN))
    queue.decide(items[3].id, ReviewDecision(action=Action.REJECT))
    record = next(item for item in queue.items.values() if item.mapping is None)
    queue.decide(record.id, ReviewDecision(action=Action.UNSUPPORTED))
    export = tmp_path / "reviews.jsonl"
    queue.export(export)
    requests = []

    def respond(self: OllamaExtractor, request: SemanticRequest) -> SemanticResponse:
        assert self.require_local
        requests.append(request.request_id)
        if request.request_id == items[0].id:
            field, subtype = FieldCategory.COST, None
        else:
            field, subtype = FieldCategory.COST, "production"
        return SemanticResponse(
            selected=SemanticCandidate(
                field=field,
                subtype=subtype,
                confidence=0.8,
                evidence=request.evidence[:1],
            )
        )

    monkeypatch.setattr(OllamaExtractor, "extract", respond)
    output = tmp_path / "private-metrics.json"
    assert (
        main(
            [
                "evaluate-semantic",
                "--review-decisions",
                str(export),
                "--model",
                "fixture",
                "--output",
                str(output),
            ]
        )
        == 0
    )
    report = json.loads(output.read_text())
    assert requests == [items[0].id, items[1].id]
    assert report["cases"] == 3
    assert report["excluded_decisions"] == {"no_expected_mapping": 1, "not_mapping": 1}
    assert report["assisted"]["field_mapping_accuracy"]["rate"] == 1
    assert report["assisted"]["abstention_recall"]["denominator"] == 1
    assert report["assisted"]["provenance_correctness"] == {
        "numerator": 1,
        "denominator": 2,
        "rate": 0.5,
    }
    assert report["details"][1]["subtype_scored"] is False
    assert report["details"][1]["provenance_scored"] is True
    if sys.platform != "win32":  # Windows reports no POSIX mode bits
        assert output.stat().st_mode & 0o077 == 0
    assert "details" not in json.loads(capsys.readouterr().out)
    assert all(
        text not in output.read_text() for text in ("private reviewer", "private-name", "BOM!")
    )


def test_review_form_records_only_available_evidence(
    prepared: tuple[Path, list[MappingBundle]],
) -> None:
    run, bundles = prepared
    queue = ReviewQueue(run, bundles)
    selected = next(item for item in queue.items.values() if item.mapping == bundles[1])
    with ReviewServer(queue, 0) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        path = f"/item/{selected.id}"
        fields = {
            "csrf": server.token,
            "action": "correct",
            "field": "cost",
            "value": "production",
            "reviewer": "",
            "note": "",
        }

        def post(evidence: list[str]) -> int:
            connection.request(
                "POST",
                path,
                urlencode({**fields, "required_evidence": evidence}, doseq=True),
                {"Content-Type": "application/x-www-form-urlencoded", "Origin": server.url},
            )
            reply = connection.getresponse()
            reply.read()
            return reply.status

        try:
            connection.request("GET", path)
            html = connection.getresponse().read().decode()
            assert "Expect abstention" in html
            assert html.count('name="required_evidence"') == 3
            assert post(["4"]) == HTTPStatus.BAD_REQUEST
            assert post(["1", "1"]) == HTTPStatus.BAD_REQUEST
            assert post(["1", "2"]) == HTTPStatus.SEE_OTHER
        finally:
            connection.close()
            server.shutdown()
            thread.join(timeout=3)
    correction = queue.decisions()[selected.id].decision.correction
    assert isinstance(correction, MappingCorrection)
    assert correction.required_evidence == (1, 2)
    non_mapping = next(item for item in queue.items.values() if item.mapping is None)
    with pytest.raises(ValidationError, match="only to semantic mapping"):
        queue.decide(non_mapping.id, ReviewDecision(action=Action.ABSTAIN))


def test_older_mapping_correction_matches_field_and_excludes_overlapping_reviews(
    prepared: tuple[Path, list[MappingBundle]],
) -> None:
    run, bundles = prepared
    bundle = bundles[1]
    duplicate = _bundle(bundle.request.model_copy(update={"request_id": "another-run"}))
    queue = ReviewQueue(run, [bundle, duplicate])
    items = [item for item in queue.items.values() if item.mapping is not None]
    correction = ReviewDecision(action=Action.CORRECT, correction=MappingCorrection(field="cost"))
    event = queue.decide(items[0].id, correction)
    serialized = event.model_dump(mode="json")
    del serialized["decision"]["correction"]["required_evidence"]
    old = run / "old.jsonl"
    old.write_text(json.dumps(serialized) + "\n")
    cases, excluded = curate_reviewed_semantics(load_review_events(old))
    assert not excluded
    (case,) = cases
    assert case.field == FieldCategory.COST and not case.match_subtype and not case.provenance_known
    queue.decide(items[1].id, ReviewDecision(action=Action.ABSTAIN))
    cases, excluded = curate_reviewed_semantics(list(queue.decisions().values()))
    assert cases == [] and excluded == {"overlapping_decisions": 2}


@pytest.mark.parametrize(
    ("status", "metadata", "expected"),
    [
        ({"cloud": {"disabled": False}}, {}, ["/api/status"]),
        ({"cloud": {"disabled": True}}, {"remote_host": "remote"}, ["/api/status", "/api/show"]),
    ],
)
def test_review_evidence_is_held_until_ollama_is_verified(
    prepared: tuple[Path, list[MappingBundle]],
    monkeypatch: pytest.MonkeyPatch,
    status: dict[str, object],
    metadata: dict[str, object],
    expected: list[str],
) -> None:
    _, bundles = prepared
    observed = []

    def respond(self: OllamaExtractor, path: str, body: bytes | None = None) -> bytes:
        observed.append(path)
        if body:
            assert json.loads(body) == {"model": "fixture"}
        return json.dumps(status if path == "/api/status" else metadata).encode()

    monkeypatch.setattr(OllamaExtractor, "_request", respond)
    with pytest.raises(RuntimeError, match="review evidence requires"):
        OllamaExtractor(model="fixture", require_local=True).extract(bundles[1].request)
    assert observed == expected
