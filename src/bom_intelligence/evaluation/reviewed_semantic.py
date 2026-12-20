"""Curate private semantic evaluation cases from explicit reviewer decisions."""

from collections import Counter
from collections.abc import Sequence

from bom_intelligence.evaluation.semantic import SemanticCase
from bom_intelligence.review import Action, MappingCorrection, ReviewEvent


def curate_reviewed_semantics(
    events: Sequence[ReviewEvent],
) -> tuple[list[SemanticCase], Counter[str]]:
    candidates: list[SemanticCase] = []
    excluded: Counter[str] = Counter()
    for event in events:
        bundle = event.original.mapping
        if bundle is None:
            excluded["not_mapping"] += 1
            continue
        decision = event.decision
        selected = bundle.result.response.selected
        if decision.action is Action.ACCEPT and selected is not None:
            field, subtype, required = selected.field, selected.subtype, selected.evidence
        elif decision.action is Action.CORRECT and isinstance(
            decision.correction, MappingCorrection
        ):
            correction = decision.correction
            field, subtype = correction.field, correction.subtype
            required = tuple(
                bundle.request.evidence[index - 1] for index in correction.required_evidence
            )
        elif decision.action is Action.ABSTAIN:
            field, subtype, required = None, None, ()
        else:
            # Rejection only disapproves the proposal. It does not specify the expected mapping.
            excluded["no_expected_mapping"] += 1
            continue

        candidates.append(
            SemanticCase(
                request=bundle.request.model_copy(update={"request_id": event.item_id}),
                field=field,
                subtype=subtype,
                required=frozenset(),
                required_evidence=required,
                provenance_known=bool(required),
                match_subtype=decision.action is not Action.CORRECT or subtype is not None,
            )
        )
    overlaps = Counter(case.request.evidence for case in candidates)
    cases = [case for case in candidates if overlaps[case.request.evidence] == 1]
    if len(cases) < len(candidates):
        excluded["overlapping_decisions"] += len(candidates) - len(cases)
    return cases, excluded
