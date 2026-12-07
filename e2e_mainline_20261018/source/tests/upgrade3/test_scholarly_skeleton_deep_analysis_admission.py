from __future__ import annotations

import pytest

from optomind_research.runtime.upgrade3 import scholarly_skeleton as skeleton


def _selection(monkeypatch, count: int, config=None, *, same_cluster=False):
    paper_ids = [f"paper-{index:04d}" for index in range(count)]
    monkeypatch.setattr(
        skeleton,
        "_paper_dimensions",
        lambda paper, *_args: {f"facet:{paper}"},
    )
    domain_index = {
        paper: {"F1": {"class": "IN_DOMAIN", "semantic_relevance": 1.0}}
        for paper in paper_ids
    }
    clusters = {paper: (0 if same_cluster else index) for index, paper in enumerate(paper_ids)}
    return skeleton.build_two_tier_selection(
        {}, {}, {}, {}, {}, {}, paper_ids, domain_index, config or {}, clusters=clusters
    )


def test_formal_config_and_direct_defaults_use_minimum_600(monkeypatch):
    stopping = skeleton.load_config()["pools"]["portfolio_stopping"]
    assert stopping["min_size"] == 600
    assert stopping["max_size"] == 1000

    result = _selection(monkeypatch, 650)
    assert len(result["deep_analysis_corpus"]) >= 600
    assert result["deep_analysis_target_shortfall"] == 0
    assert result["effective_min_size"] == 600
    assert result["effective_max_size"] == 1000
    assert len(result["deep_analysis_corpus"]) == len(set(result["deep_analysis_corpus"]))
    assert set(result["priority_portfolio"]) <= set(result["deep_analysis_corpus"])


def test_legacy_max_400_cannot_block_the_hard_floor(monkeypatch):
    result = _selection(
        monkeypatch,
        650,
        {"pools": {"portfolio_stopping": {
            "min_size": 8,
            "max_size": 400,
            "min_marginal_gain": 0,
            "stop_gain_fraction_of_first": 0,
        }}},
    )
    assert result["configured_min_size"] == 8
    assert result["configured_max_size"] == 400
    assert result["effective_min_size"] == 600
    assert result["effective_max_size"] >= 600
    assert len(result["deep_analysis_corpus"]) >= 600
    assert result["stopped_because"] == "max_size_reached"


def test_gain_stop_is_allowed_only_after_the_floor(monkeypatch):
    result = _selection(
        monkeypatch,
        650,
        {
            "portfolio": {"paper_value_weight": 0},
            "pools": {"portfolio_stopping": {"min_size": 600, "max_size": 1000}},
        },
        same_cluster=True,
    )
    assert len(result["deep_analysis_corpus"]) == 600
    assert result["stopped_because"] == "gain_below_floor"
    assert result["deep_analysis_target_shortfall"] == 0


@pytest.mark.parametrize(
    ("count", "reason", "shortfall"),
    [(0, "empty_pool", 600), (120, "candidate_pool_exhausted", 480)],
)
def test_insufficient_pool_records_target_shortfall(monkeypatch, count, reason, shortfall):
    result = _selection(monkeypatch, count)
    assert result["stopped_because"] == reason
    assert len(result["deep_analysis_corpus"]) == count
    assert result["eligible_candidates"] == count
    assert result["deep_analysis_target_shortfall"] == shortfall
    assert result["deep_analysis_target_met"] is False
