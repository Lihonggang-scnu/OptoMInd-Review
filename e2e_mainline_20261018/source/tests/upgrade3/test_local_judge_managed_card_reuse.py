"""Managed generation changes cannot repay an identical successful local read."""
from dataclasses import replace
from pathlib import Path
import json
import pytest
from optomind_research.runtime.upgrade3 import planning_material_triage as t
from optomind_research.runtime.upgrade3 import planning_supplement as s


def fixture(tmp_path, monkeypatch, old_outcome="success"):
    cards = tmp_path / "planning_material_index_sources"
    old_card, new_card = [cards / (letter * 64) / "cards" / "same.json" for letter in ("a", "b")]
    for path in (old_card, new_card):
        path.parent.mkdir(parents=True)
        path.write_text('{"finding":"The same measured result"}')
    calls, outcome = [], [old_outcome]
    result = {"decision": "direct_use", "answers_requested_question": True,
              "usable_content": "The supplied result answers this question."}
    def invoke(self, gap, bundle):
        calls.append(gap.gap_id)
        if outcome[0] == "failed": raise ValueError("preserved failure")
        if outcome[0] == "interrupted": raise KeyboardInterrupt()
        return dict(result)
    monkeypatch.setattr(t.QwenLocalTriageJudge, "__call__", invoke)
    judge = t.QwenLocalTriageJudge(key_file=tmp_path / "never-read.key",
        budget_ledger_path=tmp_path / "never-opened.sqlite", budget_limit_cny=80)
    gap = t.LocalGap("old-namespace", "What does this measurement establish?", success_criteria=("Retain the measured setting",))
    passage = t.LocalReadingPassage("P1", "stable-paper", "A study", "2026", "", "direct_evidence",
        "The same source passage", "The same source passage", ("Results",), "fulltext", str(tmp_path / "snapshot"), str(old_card), False)
    bundle = t.LocalReadingBundle(gap, passages=[passage], search_found=True)
    cache = tmp_path / "local_lookup"
    checkpoint = s._LocalJudgeCheckpoint(judge, cache)
    if old_outcome == "success": checkpoint(gap, bundle)
    elif old_outcome == "failed":
        with pytest.raises(s._LocalJudgeCheckpointError): checkpoint(gap, bundle)
    else:
        with pytest.raises(KeyboardInterrupt): checkpoint(gap, bundle)
    outcome[0] = "success"
    new_gap = replace(gap, gap_id="new-namespace")
    new_bundle = replace(bundle, gap=new_gap, passages=[replace(passage, card_path=str(new_card))])
    return judge, new_gap, new_bundle, cache, calls, new_card, result


def test_native_success_alias_preserves_original_and_interrupted_attempts(tmp_path, monkeypatch):
    judge, gap, bundle, cache, calls, _, result = fixture(tmp_path, monkeypatch)
    original = {path: path.read_bytes() for path in cache.rglob("*") if path.is_file()}
    checkpoint = s._LocalJudgeCheckpoint(judge, cache)
    assert checkpoint(gap, bundle) == result and calls == ["old-namespace"]
    assert checkpoint.last_call_count == checkpoint.model_calls == 0
    assert all(path.read_bytes() == data for path, data in original.items())
    receipts = list(cache.glob("*/reuse/*.json"))
    assert len(receipts) == 1
    receipt = json.loads(receipts[0].read_text())
    assert receipt["current_gap_id"] == "new-namespace" and receipt["model_calls"] == 0
    assert receipt["relocated_cards"][0]["sha256"]
    # A current request-only interrupted attempt must not be overwritten or
    # mistaken for the source of the successful historical result.
    interrupted = receipts[0].parents[1] / "attempt-unpaid"
    interrupted.mkdir(); (interrupted / "REQUEST.json").write_text('{"preserve":"unpaid"}')
    before = (interrupted / "REQUEST.json").read_bytes()
    assert s._LocalJudgeCheckpoint(judge, cache)(gap, bundle) == result
    assert (interrupted / "REQUEST.json").read_bytes() == before
    assert not (interrupted / "RESULT.json").exists()


@pytest.mark.parametrize("change", ["question", "acceptance", "card_bytes", "model", "capacity", "prompt", "reading_path", "source_identity"])
def test_semantic_or_source_change_cannot_use_alias(tmp_path, monkeypatch, change):
    judge, gap, bundle, cache, calls, card, _ = fixture(tmp_path, monkeypatch)
    if change == "question": gap = replace(gap, question="A genuinely different question")
    elif change == "acceptance": gap = replace(gap, success_criteria=("A different requirement",))
    elif change == "card_bytes": card.write_text('{"finding":"A corrected measured result"}')
    elif change == "model": judge.model = "qwen3.7-flash"
    elif change == "capacity": judge.max_output_tokens += 1
    elif change == "prompt": monkeypatch.setattr(t, "TRIAGE_SYSTEM_PROMPT", t.TRIAGE_SYSTEM_PROMPT + "\nChanged instruction")
    elif change == "reading_path": bundle.passages[0] = replace(bundle.passages[0], reading_path="a different snapshot")
    elif change == "source_identity": bundle.passages[0] = replace(bundle.passages[0], paper_id="different-paper")
    s._LocalJudgeCheckpoint(judge, cache)(gap, bundle)
    assert calls == ["old-namespace", "new-namespace"]
    assert not list(cache.glob("*/reuse/*.json"))


@pytest.mark.parametrize("old_outcome", ["failed", "interrupted"])
def test_failure_or_request_only_is_never_a_success_alias(tmp_path, monkeypatch, old_outcome):
    judge, gap, bundle, cache, calls, _, _ = fixture(tmp_path, monkeypatch, old_outcome)
    original = {path: path.read_bytes() for path in cache.rglob("*") if path.is_file()}
    s._LocalJudgeCheckpoint(judge, cache)(gap, bundle)
    assert calls == ["old-namespace", "new-namespace"]
    assert not list(cache.glob("*/reuse/*.json"))
    assert all(path.read_bytes() == data for path, data in original.items())


@pytest.mark.parametrize("path", [None, "", "ordinary-card.json"])
def test_blank_or_unmanaged_card_path_keeps_normal_cache_miss(tmp_path, monkeypatch, path):
    judge, gap, bundle, cache, calls, _, _ = fixture(tmp_path, monkeypatch)
    bundle.passages[0] = replace(bundle.passages[0], card_path=path)
    s._LocalJudgeCheckpoint(judge, cache)(gap, bundle)
    assert calls == ["old-namespace", "new-namespace"]
    assert not list(cache.glob("*/reuse/*.json"))
