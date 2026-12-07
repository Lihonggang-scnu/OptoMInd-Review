"""Candidate attribution is checked before any material acquisition."""
import copy
import json
import pytest
from optomind_research.runtime.upgrade3 import planning_supplement as s
from optomind_research.runtime.upgrade3.module4 import runtime
from test_planning_supplement_attempt_contract import supplement_inputs


def rows():
    return s._candidate_selection_rows([{"title": "Alpha study", "doi": "10.1234/alpha"},
                                        {"title": "Beta study", "doi": "10.1234/beta"}])


def selected(row):
    return {"candidate_id": row["candidate_id"], "title": row["title"], "reason": "Its supplied methods address the gap."}


def test_identity_survives_reordering_and_maps_to_native_positions():
    candidates = rows()
    answer = {"selected_candidates": [selected(candidates[1]), selected(candidates[0])]}
    assert s.decode_candidate_selection(answer, rows=candidates, limit=2)["native_indices"] == [1, 0]
    assert s.decode_candidate_selection(answer, rows=list(reversed(candidates)), limit=2)["native_indices"] == [0, 1]
    assert s._candidate_selection_rows([{"title": "Beta study", "doi": "10.1234/beta"}])[0]["candidate_id"] == candidates[1]["candidate_id"]


@pytest.mark.parametrize("bad,error", [("legacy", "identity_contract_required"), ("unknown", "unknown_identity"),
    ("title", "title_identity_mismatch"), ("duplicate", "duplicate_identity"),
    ("limit", "limit_exceeded"), ("reason", "reason_required")])
def test_invalid_selection_fails_closed(bad, error):
    candidates = rows()
    answer = {"selected_candidates": [selected(candidates[0])]}
    limit = 2
    if bad == "legacy": answer = {"selected_indices": [1, 0], "reason": "An unbound positional explanation"}
    elif bad == "unknown": answer["selected_candidates"][0]["candidate_id"] = "UNKNOWN"
    elif bad == "title": answer["selected_candidates"][0]["title"] = candidates[1]["title"]
    elif bad == "duplicate": answer["selected_candidates"].append(copy.deepcopy(answer["selected_candidates"][0]))
    elif bad == "limit": limit = 0
    elif bad == "reason": answer["selected_candidates"][0]["reason"] = " "
    with pytest.raises(s.PlanningSupplementError, match=error):
        s.decode_candidate_selection(answer, rows=candidates, limit=limit)


def test_typography_only_title_change_preserves_canonical_title():
    candidates = rows()
    answer = {"selected_candidates": [{**selected(candidates[0]), "title": "ＡLPHA   study"}]}
    decoded = s.decode_candidate_selection(answer, rows=candidates, limit=1)
    assert decoded["selected_candidates"][0]["title"] == "Alpha study"
    assert decoded["selected_candidates"][0]["returned_title"] == "ＡLPHA   study"


def test_ambiguous_inputs_fail_before_a_model_call():
    with pytest.raises(s.PlanningSupplementError, match="ambiguous_duplicate_identity"):
        s.candidate_selection_messages(gap={}, candidates=[{"title": "Alpha"}, {"title": "ALPHA"}], limit=1)


def test_additive_annotations_are_preserved_without_accepting_positional_controls():
    candidates = rows()
    answer = {"selected_candidates": [{**selected(candidates[0]), "note": "Read the reported conditions"}],
              "reason": "A complementary selection", "notes": ["Keep the limitations"]}
    decoded = s.decode_candidate_selection(answer, rows=candidates, limit=1)
    assert decoded["native_indices"] == [0]
    assert decoded["selected_candidates"][0]["note"] == answer["selected_candidates"][0]["note"]
    assert decoded["response_annotations"]["reason"] == answer["reason"]
    with pytest.raises(s.PlanningSupplementError, match="identity_contract_required"):
        s.decode_candidate_selection({**answer, "selected_indices": [1]}, rows=candidates, limit=1)


@pytest.mark.parametrize("valid", [False, True])
def test_native_supplement_saves_valid_mapping_before_acquisition(tmp_path, monkeypatch, valid):
    request, root = supplement_inputs(tmp_path / "inputs"), tmp_path / "attempt"
    monkeypatch.setattr(runtime, "GlobalBudgetLedger", lambda **kwargs: object())
    monkeypatch.setattr(runtime, "QwenDirectClient", lambda **kwargs: object())
    calls = []
    def invoke(client, messages, **kwargs):
        calls.append("selector")
        candidate = json.loads(messages[1]["content"])["candidates"][0]
        return {"content": {"selected_candidates": [selected(candidate)]} if valid else
                {"selected_indices": [0], "reason": "Old unbound explanation"}}
    monkeypatch.setattr(runtime, "invoke_client", invoke)
    def acquire(*args, **kwargs):
        calls.append("acquire")
        audit = json.loads((root / "SELECTION.json").read_text())
        assert audit["native_indices"] == [0]
        assert audit["selected_candidates"][0]["title"] == "Synthetic device response"
        raise RuntimeError("Synthetic acquisition boundary")
    def forbidden(*args, **kwargs): pytest.fail("No card or fulfillment model in this fixture")
    options = dict(output_dir=root, gateway=None, acquirer_factory=acquire, card_runner=forbidden,
        fulfillment_judge=forbidden, candidate_selector=s.QwenCandidateSelector(key_file=tmp_path / "never-read.key",
            budget_ledger_path=tmp_path / "never-opened.sqlite", budget_limit_cny=80))
    if valid:
        s.run_planning_supplement(request, **options)
        assert calls == ["selector", "acquire"]
    else:
        with pytest.raises(s.PlanningSupplementError, match="identity_contract_required"):
            s.run_planning_supplement(request, **options)
        assert calls == ["selector"] and not (root / "SELECTION.json").exists()
