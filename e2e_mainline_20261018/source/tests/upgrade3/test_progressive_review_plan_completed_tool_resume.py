"""Bounded offline checks for the accepted adaptive-tool resume boundary."""
import copy
import socket
from dataclasses import replace
from types import SimpleNamespace

import pytest

from optomind_research.runtime.upgrade3 import progressive_review_plan as p


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError("Tool resume tests are offline")
    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket, "create_connection", denied)


def accepted_cycle(tmp_path, phase="level1", with_source_proof=False, triage_model=p.DEFAULT_TRIAGE_MODEL):
    cfg = p.ProgressivePlannerConfig("T", tmp_path / "pool", tmp_path / "plan", tmp_path,
                                     material_triage_model=triage_model)
    calls = []
    material = {"paper_id": "one", "question_material": [{"finding": "Saved measured result"}]}
    result = {"phase": phase, "status": "complete", "supplement_results": [{"status": "failed"}],
              "directed_results": [{"materials": [material]}],
              "tool_materials_by_chapter": {"CH1": [{"need_id": "N1", "usable_content": "Saved result"}]},
              "retrieval_loop": {"needs": [{"need_id": "N1", "status": "pending", "action": "provider_retry"}]}}
    if with_source_proof:
        result["retrieval_loop"]["needs"][0]["reuse_key"] = "proof"
    def runner(**kwargs):
        calls.append(kwargs)
        return copy.deepcopy(result)
    engine = p.ProgressiveReviewPlanner(cfg, planner=lambda *_: {}, retrieval_loop_runner=runner)
    pool = [{"_paper_id": "one", "_b_summary": {"finding": "Original result"}}]
    args = dict(phase=phase, supplement_requests=[], directed_requests=([] if with_source_proof else [{"paper_id": "one", "questions": ["Measure"]}]),
                pool_rows=pool, plan={"question": "Q"}, prior_directed=None, prior_tool_results=None,
                source_handle_map={"P0001": "one"}, resume=True)
    state = {}
    first = engine._tool_cycle(**args, state=state)
    consumer, key = {"level1": ("level1_outline", "actual_tool_results"),
                     "level2": ("finalize_chapter_scope", "level2_tool_results")}[phase]
    engine._model_stage(consumer, {key: engine._compact_tool_feedback(first)}, resume=False, state=state)
    state["current_stage"] = "chapter_need_analysis"
    return SimpleNamespace(cfg=cfg, engine=engine, runner=runner, state=state, args=args, calls=calls, first=first,
                           path=tmp_path / "stages" / (phase + "_tools.json"))


@pytest.mark.parametrize("phase", ["level1", "level2"])
def test_accepted_tools_restore_exact_material_without_reentering_collector(tmp_path, phase):
    f = accepted_cycle(tmp_path, phase)
    before = f.path.read_bytes()
    saved_inputs = copy.deepcopy(f.state["stage_inputs"])
    saved_contracts = copy.deepcopy(f.state["stage_cache_contracts"])
    # Later phases may grow shared caches and append empty failed attempts.
    p._atomic_json(tmp_path / "DIRECTED_MATERIAL_CACHE.json", {"materials": {"later": {"finding": "Later phase"}}})
    (tmp_path / phase / "retrieval_loop.jsonl").parent.mkdir(parents=True)
    (tmp_path / phase / "retrieval_loop.jsonl").write_text('{"status":"provider_retry"}\n')
    restarted = p.ProgressiveReviewPlanner(f.cfg, planner=lambda *_: pytest.fail("No model call"), retrieval_loop_runner=f.runner)
    restored = restarted._tool_cycle(**f.args, state=f.state)
    assert restored == f.first and len(f.calls) == 1
    assert f.path.read_bytes() == before
    assert f.state["stage_inputs"] == saved_inputs and f.state["stage_cache_contracts"] == saved_contracts
    assert restarted._read_materials["one"] == f.first["directed_results"][0]["materials"][0]
    assert restarted.tool_materials_by_chapter == f.first["tool_materials_by_chapter"]


@pytest.mark.parametrize("change", ["missing", "failed", "unfinished", "unconsumed", "retry", "task", "pool", "reader", "prompt", "external_index"])
def test_unfinished_retry_and_changed_inputs_reenter_collector(tmp_path, monkeypatch, change):
    f = accepted_cycle(tmp_path)
    if change == "missing":
        f.path.unlink()
    elif change == "failed":
        result = copy.deepcopy(f.first); result["status"] = "failed"
        p._atomic_json(f.path, result)
    elif change == "unfinished":
        f.state["current_stage"] = "level1_tools"
        f.state["completed_stages"].remove("level1_outline")
    elif change == "unconsumed":
        f.state["completed_stages"].remove("level1_outline")
    elif change == "retry":
        f.args["directed_requests"][0]["retry_empty_result"] = True
    elif change == "task":
        f.args["directed_requests"][0]["questions"] = ["New required measurement"]
    elif change == "pool":
        f.args["pool_rows"][0]["_b_summary"]["finding"] = "Corrected measurement"
    elif change == "reader":
        f.engine.config = replace(f.cfg, reader_model="new-reader")
    elif change == "prompt":
        original = p._planning_helper_settings
        monkeypatch.setattr(p, "_planning_helper_settings", lambda cfg: {**original(cfg), "prompt_revision": "new"})
    elif change == "external_index":
        f.runner.completed_stage_cache_uses_managed_index = False
    f.engine._tool_cycle(**f.args, state=f.state)
    assert len(f.calls) == 2


def test_completed_consumer_reuses_despite_stale_current_stage(tmp_path):
    f = accepted_cycle(tmp_path)
    f.state["current_stage"] = "level1_tools"
    assert f.engine._tool_cycle(**f.args, state=f.state) == f.first
    assert len(f.calls) == 1


def legacy_flash_cycle(tmp_path):
    f = accepted_cycle(tmp_path, triage_model="qwen3.7-flash")
    # Emulate the original helper profile before JSON/SSE/prompt metadata was
    # recorded. This is fixture creation, never a migration of real outputs.
    profile = f.state["stage_inputs"]["level1_tools"]["planning_helper_runtime_config"]["local_triage"]
    for key in ("json_mode", "stream", "system_prompt_sha256"):
        profile.pop(key)
    f.state["stage_cache_contracts"]["level1_tools"] = f.engine._cache_contract(
        "level1_tools", f.state["stage_inputs"]["level1_tools"])
    f.engine.config = replace(f.cfg, material_triage_model="qwen3.5-plus")
    return f


def test_consumed_flash_tool_stage_remains_historical_after_plus_upgrade(tmp_path):
    f = legacy_flash_cycle(tmp_path)
    original = f.path.read_bytes()
    inputs, contracts = copy.deepcopy(f.state["stage_inputs"]), copy.deepcopy(f.state["stage_cache_contracts"])
    assert f.engine._tool_cycle(**f.args, state=f.state) == f.first
    assert len(f.calls) == 1 and f.path.read_bytes() == original
    assert f.state["stage_inputs"] == inputs and f.state["stage_cache_contracts"] == contracts
    receipt = f.state["stage_reuse_receipts"]["level1_tools"]
    assert receipt["historical_local_triage"]["model"] == "qwen3.7-flash"
    assert receipt["prospective_local_triage"]["model"] == "qwen3.5-plus"
    assert receipt["model_call"] is False and receipt["output_sha256"]


@pytest.mark.parametrize("change", ["source", "capacity", "prompt", "open_stage", "retry", "bad_contract"])
def test_triage_upgrade_does_not_relax_other_native_requirements(tmp_path, monkeypatch, change):
    from optomind_research.runtime.upgrade3 import planning_material_triage as triage
    f = legacy_flash_cycle(tmp_path)
    if change == "source":
        f.args["pool_rows"][0]["_b_summary"]["finding"] = "A corrected source result"
    elif change == "capacity":
        original = p._planning_helper_settings
        def changed(cfg):
            settings = original(cfg)
            settings["local_triage"]["max_output_tokens"] += 1
            return settings
        monkeypatch.setattr(p, "_planning_helper_settings", changed)
    elif change == "prompt":
        monkeypatch.setattr(triage, "TRIAGE_SYSTEM_PROMPT", triage.TRIAGE_SYSTEM_PROMPT + "\nChanged generic instruction.")
    elif change == "open_stage":
        f.state["completed_stages"].remove("level1_outline")
    elif change == "retry":
        f.args["directed_requests"][0]["retry_empty_result"] = True
    elif change == "bad_contract":
        f.state["stage_cache_contracts"]["level1_tools"] = "invalid"
    f.engine._tool_cycle(**f.args, state=f.state)
    assert len(f.calls) == 2
    assert "level1_tools" not in f.state.get("stage_reuse_receipts", {})


def test_missing_display_handle_uses_only_explicit_record_identity(tmp_path):
    f = accepted_cycle(tmp_path)
    saved = copy.deepcopy(f.first)
    material = saved["tool_materials_by_chapter"]["CH1"][0]
    material["sources"] = [{"source_handle": "", "record_identity": {
        "canonical_paper_id": "OpenAlex:W123", "doi": "10.1234/example"}}]
    p._atomic_json(f.path, saved)
    feedback = f.engine._compact_tool_feedback(saved)
    assert feedback["tool_materials_by_chapter"]["CH1"][0]["sources"][0]["source_handle"] == "OpenAlex:W123"
    f.state["stage_inputs"]["level1_outline"]["actual_tool_results"] = copy.deepcopy(feedback)
    f.state["current_stage"] = "level1_tools"
    assert f.engine._tool_cycle(**f.args, state=f.state) == saved
    assert len(f.calls) == 1
    # A changed scientific identity must still invalidate the consumer proof.
    material["sources"][0]["record_identity"]["doi"] = "10.1234/other"
    p._atomic_json(f.path, saved)
    assert not f.engine._accepted_tool_cycle_cache("level1_tools", f.state, f.args["pool_rows"])
    assert p._tool_material_for_prompt({"sources": [{"title": "Unknown"}]})["sources"][0]["source_handle"] == ""


def test_supplement_source_proof_survives_internal_history_but_rejects_source_change(tmp_path):
    f = accepted_cycle(tmp_path, with_source_proof=True)
    snapshot = tmp_path / "snapshot"; snapshot.mkdir()
    reading = snapshot / "READING_VIEW.md"; reading.write_text("Original source")
    f.args["pool_rows"][0]["snapshot_dir"] = str(snapshot)
    # Freeze the effective outer input with the source path included.
    f.state["stage_inputs"]["level1_tools"]["pool_rows"] = copy.deepcopy(f.args["pool_rows"])
    f.state["stage_cache_contracts"]["level1_tools"] = f.engine._cache_contract("level1_tools", f.state["stage_inputs"]["level1_tools"])
    proof = {"contract": {"reuse_key": "proof"}, "state": {"need_id": "N1"},
             "source_fingerprints": {"one": p._supplement_source_fingerprint(f.args["pool_rows"][0])}}
    # A later internal need generation keeps the original proof in history.
    p._atomic_json(tmp_path / "RETRIEVAL_NEED_CACHE.json", {"records": {
        "proof": {**proof, "state": {"need_id": "N1-later"}}, "proof:prior": proof}})
    assert f.engine._tool_cycle(**f.args, state=f.state) == f.first and len(f.calls) == 1
    reading.write_text("Corrected source measurement")
    f.engine._tool_cycle(**f.args, state=f.state)
    assert len(f.calls) == 2


def accepted_chapter_cycle(tmp_path):
    cfg = p.ProgressivePlannerConfig("T", tmp_path / "pool", tmp_path / "plan", tmp_path)
    calls = []
    tool = {"need_id": "N1", "usable_content": "An independent comparison with its conditions.",
            "sources": [{"paper_id": "DOI:10.example/a", "source_handle": "DOI:10.example/a",
                         "title": "A study", "section_path": ["Results"]}]}
    result = {"status": "complete", "tool_materials_by_chapter": {"CH1": [tool]},
              "retrieval_loop": {"needs": []}}
    def runner(**kwargs):
        calls.append(kwargs)
        return copy.deepcopy(result)
    engine = p.ProgressiveReviewPlanner(cfg, planner=lambda *_: pytest.fail("No model call"),
                                      retrieval_loop_runner=runner)
    args = dict(phase="chapters", supplement_requests=[], directed_requests=[{"paper_id": "one", "questions": ["Compare"]}],
                pool_rows=[{"_paper_id": "one", "_b_summary": {"finding": "Original"}}],
                plan={"question": "Q"}, prior_directed=None, prior_tool_results=None,
                source_handle_map={"P0001": "one"}, resume=True)
    state = {}
    first = engine._tool_cycle(**args, state=state)
    delivered = p._tool_material_for_prompt(tool)
    delivered["sources"][0]["source_handle"] = "P0001"
    for chapter_id in ["CH1", "CH2"]:
        p._atomic_json(tmp_path / "stages" / "chapters" / (chapter_id + ".json"), {
            "chapter": {"chapter_id": chapter_id}, "chapter_plan": {"units": [{"point": "A complete task"}]},
            "_chapter_details_input_contract": "saved-effective-contract",
            "_adaptive_input_materials": [delivered] if chapter_id == "CH1" else [],
        })
    state.update(completed_chapters=["CH1", "CH2"], current_stage="chapters_tools")
    return SimpleNamespace(engine=engine, cfg=cfg, state=state, args=args, calls=calls, first=first,
                           packet=tmp_path / "stages" / "chapters" / "CH1.json")


def test_completed_chapter_consumers_reuse_without_collection(tmp_path):
    f = accepted_chapter_cycle(tmp_path)
    before = f.packet.read_bytes()
    assert f.engine._tool_cycle(**f.args, state=f.state) == f.first
    assert len(f.calls) == 1 and f.packet.read_bytes() == before


@pytest.mark.parametrize("change", ["missing_packet", "empty_plan", "content", "identity", "condition", "task", "pool", "reader", "retry"])
def test_chapter_cache_needs_real_consumers_and_current_input_contract(tmp_path, change):
    f = accepted_chapter_cycle(tmp_path)
    packet = p._read_json(f.packet)
    if change == "missing_packet":
        (tmp_path / "stages" / "chapters" / "CH2.json").unlink()
    elif change == "empty_plan":
        packet["chapter_plan"]["units"] = []
    elif change == "content":
        packet["_adaptive_input_materials"][0]["usable_content"] = "A different answer"
    elif change == "identity":
        packet["_adaptive_input_materials"][0]["sources"][0]["paper_id"] = "different-study"
    elif change == "condition":
        packet["_adaptive_input_materials"][0]["sources"][0]["section_path"] = ["Different experiment"]
    elif change == "task":
        f.args["directed_requests"][0]["questions"] = ["New comparison"]
    elif change == "pool":
        f.args["pool_rows"][0]["_b_summary"]["finding"] = "Corrected"
    elif change == "reader":
        f.engine.config = replace(f.cfg, reader_model="different-reader")
    elif change == "retry":
        f.args["directed_requests"][0]["retry_empty_result"] = True
    if change != "missing_packet":
        p._atomic_json(f.packet, packet)
    f.engine._tool_cycle(**f.args, state=f.state)
    assert len(f.calls) == 2
