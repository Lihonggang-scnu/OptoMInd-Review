import copy

import pytest

from optomind_research.runtime.upgrade3.progressive_review_plan import ProgressiveReviewPlanner


@pytest.mark.parametrize("status", ["excluded", "not_relevant"])
def test_explicit_no_owner_exclusion_survives_coordinator_merge(status):
    proposals = {"chapter_proposals": [{"chapter_id": "CH1", "source_ids": ["good"],
                                         "substantive_threads": [{"point": "Compare mechanisms"}]}]}
    response = {"chapters": [{"chapter_id": "CH1", "source_ids": ["bad", "new"],
                               "source_handles": ["P0002", "P0003"]}]}
    route = {"source_handle": "P0002", "route_status": status, "chapter_ids": [],
             "reason": "Different research question"}
    before = copy.deepcopy((proposals, response, route))
    rows = ProgressiveReviewPlanner._harmonized_chapters(
        response, proposals, source_routing=[route], source_handle_map={"P0002": "bad"})
    assert rows[0]["source_ids"] == ["good", "new"]
    assert rows[0]["source_handles"] == ["P0003"]
    assert rows[0]["substantive_threads"] == proposals["chapter_proposals"][0]["substantive_threads"]
    assert len(rows[0]["routing_exclusion_diagnostics"]) == 2
    assert rows[0]["routing_exclusion_diagnostics"][0]["route"] == route
    assert (proposals, response, route) == before


@pytest.mark.parametrize("route", [
    {"source_handle": "P0002", "route_status": "assigned", "chapter_ids": ["CH2"]},
    {"source_handle": "P0002", "route_status": "excluded", "chapter_ids": ["CH2"]},
    {"source_handle": "P0002", "route_status": "pending", "chapter_ids": []},
])
def test_valid_reassignment_or_pending_source_is_not_a_global_exclusion(route):
    rows = ProgressiveReviewPlanner._harmonized_chapters(
        {"chapters": [{"chapter_id": "CH1", "source_ids": ["two"], "source_handles": ["P0002"]}]},
        {"chapter_proposals": [{"chapter_id": "CH1", "source_ids": ["one"]}]},
        source_routing=[route], source_handle_map={"P0002": "two"})
    assert rows[0]["source_ids"] == ["one", "two"]
    assert rows[0]["source_handles"] == ["P0002"]
    assert "routing_exclusion_diagnostics" not in rows[0]
