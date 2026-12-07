"""Focused offline checks for the exact paid-response facet typo alias."""

import copy

import pytest

from optomind_research.runtime.upgrade3 import paper_reading_card as card


def _response():
    return {"content": {
        "general_understanding": {
            "paper_kind": "empirical",
            "research_scope": "Measured optical imaging scope.",
            "work_summary": "The paper measures an optical imaging method.",
            "problem_or_question": "How does the measured method behave?",
            "approach": "The authors measure the method under stated conditions.",
            "key_findings": [{"finding": "The measured method produces a result.", "conditions": "Measured setup."}],
            "contribution_and_limits": [{"contribution": "It supplies a measured example.", "limits": "Measured setup only."}],
        },
        "review_planning": {
            "planning_summary": "Use the measured example for review planning.",
            "topic_handles": ["optical imaging"],
            "facet_contributions": [{
                "facet_id": "F2",
                "conrection": "The measured contribution is retained verbatim.",
                "possible_uses": "Use it for the F2 comparison.",
                "boundaries": "Measured setup only.",
            }],
            "broader_review_uses": [],
            "scope_interpretation_cautions": [],
        },
    }}


def _input():
    return {"review_plan": {"facets": [{"id": "F2"}]}}


def test_exact_conrection_alias_normalizes_and_preserves_raw():
    raw = _response()
    before = copy.deepcopy(raw)

    normalized = card.validate_card_output(raw, _input())

    assert raw == before
    assert normalized["review_planning"]["facet_contributions"] == [{
        "facet_id": "F2",
        "contribution": "The measured contribution is retained verbatim.",
        "possible_uses": "Use it for the F2 comparison.",
        "boundaries": "Measured setup only.",
    }]
    diagnostic = next(
        item for item in normalized["normalization_diagnostics"]
        if item.get("reason") == "facet_contribution_field_alias"
    )
    assert diagnostic["source_key"] == "conrection"
    assert diagnostic["canonical_key"] == "contribution"
    assert diagnostic["canonical_present"] is False
    assert diagnostic["raw_artifact"] == "RAW_RESPONSE.json"
    assert diagnostic["raw_value_sha256"] == card._sha(
        before["content"]["review_planning"]["facet_contributions"][0]["conrection"]
    )


def test_conrection_alias_without_content_still_fails():
    raw = _response()
    raw["content"]["review_planning"]["facet_contributions"][0]["conrection"] = ""

    with pytest.raises(card.CardOutputError, match="conrection_alias_invalid:F2"):
        card.validate_card_output(raw, _input())


def test_conrection_alias_conflict_with_canonical_value_fails_closed():
    raw = _response()
    row = raw["content"]["review_planning"]["facet_contributions"][0]
    row["contribution"] = "A different canonical contribution."

    with pytest.raises(card.CardOutputError, match="contribution_alias_conflict:F2"):
        card.validate_card_output(raw, _input())
