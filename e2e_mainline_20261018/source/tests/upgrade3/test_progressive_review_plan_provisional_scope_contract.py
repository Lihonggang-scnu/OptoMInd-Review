"""Structural contract checks for the provisional planning response.

These tests exercise ownership and pool identity only.  They do not judge the
scientific relevance of any record or call a model/provider.
"""

from __future__ import annotations

import pytest

from optomind_research.runtime.upgrade3 import progressive_review_plan as planning


SOURCE_HANDLE_MAP = {
    "P0001": "doi:10.1000/in-pool",
    "P0002": "doi:10.1000/also-in-pool",
}


def _response(*, supplement_owner: str = "CH1", directed_owner: str = "CH2", directed_paper: str = "P0001") -> dict:
    return {
        "provisional_outline": [
            {"chapter_id": "CH1", "title": "Mechanisms"},
            {"chapter_id": "CH2", "title": "Methods"},
        ],
        "grouped_screening_notes": [
            {"group": "theory", "use": "mechanism or boundary explanation"},
            {"group": "review", "use": "background and terminology"},
        ],
        "supplement_requests": [
            {
                "chapter_ids": [supplement_owner],
                "question": "Find a missing comparison",
                "known_papers": [{"paper_id": "outside-pool-paper"}],
                "reviewed_references": [{"paper_id": "outside-pool-review"}],
            }
        ],
        "directed_reads": [
            {"chapter_ids": [directed_owner], "paper_id": directed_paper},
        ],
    }


def _resolved(response: dict) -> dict:
    return planning._resolve_planner_handles(response, SOURCE_HANDLE_MAP)


def test_valid_owners_keep_outside_pool_supplements_and_theory_review_records() -> None:
    response = _resolved(_response())

    planning._validate_provisional_scope_contract(response, SOURCE_HANDLE_MAP)

    supplement = response["supplement_requests"][0]
    assert supplement["known_papers"][0]["paper_id"] == "outside-pool-paper"
    assert supplement["reviewed_references"][0]["paper_id"] == "outside-pool-review"
    assert {row["group"] for row in response["grouped_screening_notes"]} == {"theory", "review"}


@pytest.mark.parametrize("field", ["supplement_requests", "directed_reads"])
def test_unknown_tool_owner_fails_without_remapping_or_dropping(field: str) -> None:
    response = _resolved(_response(**{("supplement_owner" if field == "supplement_requests" else "directed_owner"): "CH9"}))

    with pytest.raises(planning.ProgressivePlanError, match=rf"{field}\[0\]\.chapter_ids_unknown:CH9"):
        planning._validate_provisional_scope_contract(response, SOURCE_HANDLE_MAP)

    assert response[field][0]["chapter_ids"] == ["CH9"]


def test_unknown_directed_source_fails_but_valid_owner_is_preserved() -> None:
    response = _resolved(_response(directed_paper="P0999"))

    with pytest.raises(planning.ProgressivePlanError, match=r"directed_reads\[0\]\.paper_id_not_in_current_pool:P0999"):
        planning._validate_provisional_scope_contract(response, SOURCE_HANDLE_MAP)

    assert response["directed_reads"][0]["chapter_ids"] == ["CH2"]


@pytest.mark.parametrize(
    ("outline", "diagnostic"),
    [
        ([{"chapter_id": ""}], r"provisional_outline\[0\]\.chapter_id_missing"),
        ([{"chapter_id": "CH1"}, {"chapter_id": "CH1"}], r"provisional_outline\[1\]\.chapter_id_duplicate:CH1"),
    ],
)
def test_outline_chapter_ids_must_be_nonempty_and_unique(outline: list[dict[str, str]], diagnostic: str) -> None:
    response = _response()
    response["provisional_outline"] = outline

    with pytest.raises(planning.ProgressivePlanError, match=diagnostic):
        planning._validate_provisional_scope_contract(_resolved(response), SOURCE_HANDLE_MAP)


def test_native_provisional_scope_payload_contains_end_of_payload_contract() -> None:
    messages = planning._messages_for("provisional_scope", {"original_plan": {}, "planning_revision_mode": False})
    content = messages[-1]["content"]
    contract = content.split("【本轮交付】", 1)[1]

    assert "original_plan" in contract
    assert "chapter_ids" in contract
    assert "known_papers" in contract
    assert "reviewed_references" in contract
    assert "candidate_pool" in contract
