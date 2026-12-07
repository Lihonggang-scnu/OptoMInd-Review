"""Offline role separation and immutable failed-attempt evidence."""
from dataclasses import replace

import pytest

from optomind_research.runtime.upgrade3 import planning_material_triage as triage
from optomind_research.runtime.upgrade3 import planning_supplement as supplement
from optomind_research.runtime.upgrade3 import progressive_review_plan as planning
from scripts.upgrade3 import progressive_review_plan as cli


def test_cli_and_runtime_separate_triage_from_flash_readers(tmp_path):
    required = ["--pool", "pool", "--plan", "plan", "--output-dir", "out"]
    defaults = cli.parser().parse_args(required)
    assert defaults.material_triage_model == "qwen3.5-plus"
    assert defaults.chapter_model == "qwen3.7-flash"
    overridden = cli.parser().parse_args(required + ["--material-triage-model", "qwen3.7-flash"])
    assert overridden.material_triage_model == "qwen3.7-flash" and overridden.chapter_model == defaults.chapter_model
    cfg = planning.ProgressivePlannerConfig("test", tmp_path / "pool", tmp_path / "plan", tmp_path)
    profile = planning._planning_helper_settings(cfg)
    assert cfg.reader_model == cfg.chapter_model == "qwen3.7-flash"
    assert profile["local_triage"]["model"] == "qwen3.5-plus"
    assert profile["local_triage"]["stream"] is True and profile["local_triage"]["json_mode"] is False
    assert profile["query_refinement"]["model"] == "qwen3.7-flash"
    assert planning._directed_reader_settings(cfg) == planning._directed_reader_settings(
        replace(cfg, material_triage_model="qwen3.7-flash"))


def test_plus_model_has_new_checkpoint_without_mutating_failed_flash(tmp_path, monkeypatch):
    calls = []
    def answer(self, gap, bundle):
        calls.append(self.model)
        if self.model == "qwen3.7-flash":
            raise ValueError("synthetic failure retained")
        return {"decision": "direct_use", "answers_requested_question": True, "usable_content": "A synthetic result"}
    monkeypatch.setattr(triage.QwenLocalTriageJudge, "__call__", answer)
    options = dict(key_file=tmp_path / "never-read.key", budget_ledger_path=tmp_path / "never-opened.sqlite", budget_limit_cny=80)
    gap = triage.LocalGap("open-need", "Explain the available result")
    bundle = triage.LocalReadingBundle(gap)
    root = tmp_path / "cache"
    flash = triage.QwenLocalTriageJudge(**options, model="qwen3.7-flash")
    with pytest.raises(supplement._LocalJudgeCheckpointError):
        supplement._LocalJudgeCheckpoint(flash, root)(gap, bundle)
    original = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    plus = triage.QwenLocalTriageJudge(**options)
    result = supplement._LocalJudgeCheckpoint(plus, root)(gap, bundle)
    assert result["answers_requested_question"] is True
    assert calls == ["qwen3.7-flash", "qwen3.5-plus"]
    assert all(path.read_bytes() == data for path, data in original.items())
    assert len(list(root.glob("*/attempt-*/FAILED.json"))) == 1
    assert len(list(root.glob("*/attempt-*/RESULT.json"))) == 1
    assert not options["budget_ledger_path"].exists()
