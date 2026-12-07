"""Offline saved-judgment parsing and interrupted-attempt sidecar recovery."""
import copy
import hashlib
import json
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from optomind_research.runtime.upgrade3 import planning_supplement as s
from optomind_research.runtime.upgrade3 import progressive_review_plan as planning
from optomind_research.runtime.upgrade3 import planning_retrieval_loop as retrieval
from optomind_research.runtime.upgrade3.module4 import runtime


N = Path(r"LOCAL_PATH_REDACTED")
GATE = N / "supervision/calls/3d4bb9b091bb377b3afeb3d0a1b4df6ba09a543eeb9406878d7c0f01e27c1fd6"
ATTEMPT = N / "stages/07_progressive_review_plan_min600_handoff/level1/external/N42686d593308580c72e9-c0bc78adf613880f/round_1/supplements/GAP02/attempt-lo9i3vu6"
SU1 = "SU01_search_candidate_cd26f2739a"
SU2 = "SU02_search_candidate_0cd96414bf"


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def practical():
    return {"status": "partial", "material_usefulness": "supporting", "useful_material": "A supplied result under its explicit condition",
            "auxiliary_material": "A supplied mechanism", "remaining_gap": "An unmatched comparison condition", "outline_action": "Use the result with that boundary"}


def actual_content():
    if not (GATE / "RESPONSE.json").is_file():
        pytest.skip("Actual local judgment unavailable")
    return read(GATE / "RESPONSE.json")["result"]["content"]


def hashes(root):
    return {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in root.rglob("*") if path.is_file() and "judgment_revalidations" not in path.parts}


@pytest.mark.parametrize("wrap", [lambda v: v, lambda v: json.dumps(v), lambda v: "```json\n" + json.dumps(v) + "\n```"])
def test_ordinary_json_and_legal_fences_keep_all_fields(wrap):
    original = practical()
    assert s._decode_fulfillment_judgment_content(wrap(original)) == original


def test_actual_truncated_reasoning_prefix_recovers_exact_complete_tail():
    content = actual_content()
    expected = json.loads(content.split("</think>", 1)[1])
    decoded = s._decode_fulfillment_judgment_content(content)
    assert decoded == expected and decoded["status"] == "partial"
    normalized = s._validate_fulfillment_judgment(decoded)
    assert all(normalized[key] == value for key, value in expected.items())


@pytest.mark.parametrize("bad", [
    lambda v: json.dumps(v) + "\n</think>\n" + json.dumps(v),
    lambda v: "truncated reasoning\n</think>\n" + json.dumps(v) + "\n" + json.dumps(v),
    lambda v: "reason\n</think>\nmore reason\n</think>\n" + json.dumps(v),
    lambda v: '"quoted </think> in ordinary prose"\n' + json.dumps(v),
])
def test_multiple_or_nonboundary_candidates_are_rejected(bad):
    with pytest.raises(s.PlanningSupplementError):
        s._decode_fulfillment_judgment_content(bad(practical()))


@pytest.mark.parametrize("change", ["missing", "type", "status", "unknown"])
def test_recovered_tail_requires_complete_contract_without_defaults(change):
    value = practical()
    if change == "missing":
        value.pop("auxiliary_material")
    elif change == "type":
        value["remaining_gap"] = []
    elif change == "status":
        value["status"] = "complete"
    else:
        value["invented"] = "extra"
    with pytest.raises(s.PlanningSupplementError, match="judge_recovered_response_contract_invalid"):
        s._decode_fulfillment_judgment_content('truncated {\n</think>\n' + json.dumps(value))


def test_literal_reasoning_tag_inside_json_is_content_not_boundary():
    value = practical()
    value["useful_material"] = "A source literally quotes </think> here\nand on a line: \n</think>\n"
    assert s._decode_fulfillment_judgment_content(json.dumps(value)) == value


def test_live_adapter_uses_shared_parser_once_with_fake_provider(tmp_path, monkeypatch):
    content, calls = actual_content(), []
    class Client:
        def __init__(self, **kwargs):
            pass
        def complete(self, messages, **kwargs):
            calls.append(kwargs)
            return {"content": content}
    monkeypatch.setattr(runtime, "QwenDirectClient", Client)
    monkeypatch.setattr(runtime, "GlobalBudgetLedger", lambda **kwargs: object())
    judge = s.QwenFulfillmentJudge(key_file=tmp_path / "never-read.key", budget_ledger_path=tmp_path / "never-created.sqlite", budget_limit_cny=80)
    result = judge(gap={"gap_id": "example"}, snapshot=None, reading_text="Supplied test material", card={}, source_unit={"output_dir": str(tmp_path), "source_unit_id": "example"}, plan={})
    assert result == json.loads(content.split("</think>", 1)[1]) and len(calls) == 1
    assert not (tmp_path / "never-created.sqlite").exists()


def test_actual_interrupted_copy_recovers_sidecar_and_retains_all_pending_work(tmp_path, monkeypatch):
    if not ATTEMPT.is_dir():
        pytest.skip("Actual interrupted supplement unavailable")
    root = tmp_path / "interrupted-copy"
    shutil.copytree(ATTEMPT, root)
    before = hashes(root)
    calls = []
    def forbidden(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("Paid/acquisition work forbidden during revalidation")
    monkeypatch.setattr(runtime, "QwenDirectClient", forbidden)
    monkeypatch.setattr(runtime, "GlobalBudgetLedger", forbidden)
    monkeypatch.setattr(s, "run_planning_supplement", forbidden)
    monkeypatch.setattr(s, "run_qwen_fulfillment_judge", forbidden)
    with pytest.raises(s.PlanningSupplementError, match="revalidation_run_artifacts_missing"):
        s.revalidate_planning_supplement_judgments(root)
    result = s.revalidate_planning_supplement_judgments(root, allow_interrupted=True)
    index = read(Path(result["index_path"]))
    rows = {row["source_unit_id"]: row for row in index["source_units"]}
    expected = json.loads(actual_content().split("</think>", 1)[1])
    assert all(rows[SU1]["fulfillment_judgment"][key] == value for key, value in expected.items())
    assert rows[SU1]["status"] == "partial"
    assert rows[SU2]["status"] == "interrupted" and rows[SU2]["completion_status"] == "card_ready_judge_not_saved"
    assert SU2 in result["incomplete_source_units"]
    assert len(result["unprocessed_selected_candidates"]) == 1
    assert result["unprocessed_selected_candidates"][0]["status"] == "selected_not_started"
    assert index["selected_search_candidate_count"] == 3 and len(index["source_units"]) == 2
    assert result["execution_status"] == "interrupted_revalidated" and result["status"] == "partial"
    assert result["source_artifacts"]["request_sha256"] == before["REQUEST.json"]
    assert result["source_artifacts"]["base_pool_sha256"] == before["BASE_PLANNING_POOL.jsonl"]
    assert result["source_artifacts"]["plan_source_audit"] == read(root / "PLAN_SOURCE_AUDIT.json")
    assert not (root / "SUPPLEMENT_INDEX.json").exists() and not (root / "PLANNING_POOL.jsonl").exists()
    pool = [json.loads(line) for line in Path(result["derived_pool_path"]).read_text(encoding="utf-8").splitlines()]
    recovered = [material for row in pool for material in row.get("supplement_gap_materials") or []
                 if material.get("gap_id") == "GAP02" and material.get("useful_material") == expected["useful_material"]]
    assert len(recovered) == 1
    assert all(recovered[0][key] == value for key, value in expected.items())
    assert index["fulfillment_judgment"]["useful_material"] == [expected["useful_material"]]
    assert index["fulfillment_judgment"]["auxiliary_material"] == [expected["auxiliary_material"]]
    outer_rows = planning._merge_supplement_pool_updates(planning.load_planning_pool(root / "BASE_PLANNING_POOL.jsonl"), {"supplement_results": [result]})
    assert expected["useful_material"] in json.dumps(outer_rows, ensure_ascii=False)
    assert expected["auxiliary_material"] in json.dumps(outer_rows, ensure_ascii=False)
    assert hashes(root) == before and calls == []
    # Repeating local revalidation is free and still cannot erase the old failure.
    again = s.revalidate_planning_supplement_judgments(root, allow_interrupted=True)
    assert again["status"] == "partial" and hashes(root) == before and calls == []


def test_completed_fixture_keeps_existing_revalidation_backup_contract(tmp_path):
    if not ATTEMPT.is_dir():
        pytest.skip("Actual saved artifacts unavailable")
    root = tmp_path / "completed-fixture"
    shutil.copytree(ATTEMPT, root)
    units = [read(path) for path in sorted((root / "source_units").glob("*/SOURCE_UNIT.json"))]
    original = {"request_id": "controlled-completed-index-fixture", "source_units": units, "fulfillment_judgment": {"status": "unjudgeable"}}
    s._write_json(root / "SUPPLEMENT_INDEX.json", original)
    old_bytes = (root / "SUPPLEMENT_INDEX.json").read_bytes()
    result = s.revalidate_planning_supplement_judgments(root)
    backup = Path(result["audit_path"]).parent / "PREVIOUS_SUPPLEMENT_INDEX.json"
    assert backup.read_bytes() == old_bytes
    assert read(root / "SUPPLEMENT_INDEX.json")["source_units"][0]["status"] == "partial"
    assert result["derived_pool_path"] == str(root / "PLANNING_POOL.jsonl")


def consumer_fixture(tmp_path):
    if not ATTEMPT.is_dir():
        pytest.skip("Actual interrupted supplement unavailable")
    output = tmp_path / "run"
    saved = output / "level1/external/old-source-binding/round_1/supplements/GAP02/attempt-saved"
    shutil.copytree(ATTEMPT, saved)
    recovery = s.revalidate_planning_supplement_judgments(saved, allow_interrupted=True)
    request = read(saved / "REQUEST.json")
    cfg = planning.ProgressivePlannerConfig(topic_id=request["topic_id"], pool_path=saved / "BASE_PLANNING_POOL.jsonl",
        plan_path=Path(request["plan_path"]), output_dir=output, supplement_revalidation_paths=(Path(recovery["index_path"]),))
    gap = {key: request[key] for key in ["gap_id", "gap_question", "success_criteria", "required_outputs", "reusable_material", "still_missing", "targeted_queries", "reuse_plan_facet_ids", "known_papers", "reviewed_references"]}
    gap["chapter_ids"] = ["owner-example"]
    return cfg, gap, planning.load_planning_pool(cfg.pool_path), recovery


def test_native_consumer_actual_copy_reaches_pool_and_feedback_without_callbacks(tmp_path, monkeypatch):
    cfg, gap, pool, recovery = consumer_fixture(tmp_path)
    original_handles = {row["_paper_id"]: row["_source_handle"] for row in pool}
    calls = []
    def forbidden(*args, **kwargs):
        calls.append("forbidden")
        raise AssertionError("Recovery cannot repurchase a provider, selection, card or attempt")
    monkeypatch.setattr(s, "run_qwen_fulfillment_judge", forbidden)
    monkeypatch.setattr(s, "QwenCandidateSelector", forbidden)
    monkeypatch.setattr(s, "run_planning_supplement", forbidden)
    monkeypatch.setattr(s, "allocate_supplement_attempt", forbidden)
    monkeypatch.setattr(runtime, "QwenDirectClient", forbidden)
    runner = planning.make_planning_supplement_runner(cfg, key_file=tmp_path / "missing.key", budget_ledger_path=tmp_path / "never.sqlite", budget_limit_cny=80)
    result = runner([gap], phase="level1", output_dir=cfg.output_dir / "level1/external/new-source-binding/round_1", pool_rows=pool, skip_local_triage=True)
    item = result["results"][0]
    expected = json.loads(actual_content().split("</think>", 1)[1])
    assert item["status"] == "partial" and item["execution_status"] == "interrupted_revalidated"
    assert SU2 in item["incomplete_source_units"] and len(item["unprocessed_selected_candidates"]) == 1
    assert item["fulfillment_judgment"]["useful_material"] == [expected["useful_material"]]
    merged = planning._merge_supplement_pool_updates(pool, {"supplement_results": [result]})
    assert {row["_paper_id"]: row["_source_handle"] for row in merged if row["_paper_id"] in original_handles} == original_handles
    feedback = planning.ProgressiveReviewPlanner._compact_tool_feedback({"supplement_results": [result]})
    assert expected["useful_material"] in json.dumps(merged, ensure_ascii=False)
    rendered = json.dumps(feedback, ensure_ascii=False)
    assert all(value in rendered for value in [expected["useful_material"], expected["remaining_gap"], "card_ready_judge_not_saved", "selected_not_started", "interrupted_revalidated"])
    assert calls == [] and not (tmp_path / "never.sqlite").exists()
    # Explicit recovery routes do not change any existing scientific contract.
    old = planning.ProgressiveReviewPlanner(replace(cfg, supplement_revalidation_paths=()), planner=lambda *_: None)
    new = planning.ProgressiveReviewPlanner(cfg, planner=lambda *_: None)
    for stage in ["provisional_scope", "provisional_authority", "level1_outline", "level1_tools"]:
        assert old._cache_contract(stage, {"research_question": "Stable question"}) == new._cache_contract(stage, {"research_question": "Stable question"})


@pytest.mark.parametrize("change", ["plan", "sidecar", "missing_sidecar"])
def test_native_consumer_rejects_mismatch_or_missing_recovery_before_new_attempt(tmp_path, monkeypatch, change):
    cfg, gap, pool, recovery = consumer_fixture(tmp_path)
    if change == "plan":
        plan = tmp_path / "changed-plan.json"
        plan.write_bytes(cfg.plan_path.read_bytes() + b"\n")
        cfg = replace(cfg, plan_path=plan)
    elif change == "sidecar":
        path = Path(recovery["index_path"])
        index = read(path)
        index["incomplete_source_units"] = []
        s._write_json(path, index)
    else:
        cfg = replace(cfg, supplement_revalidation_paths=())
    calls = []
    def forbidden(*args, **kwargs):
        calls.append("forbidden")
        raise AssertionError("Should have blocked before fresh allocation/provider setup")
    monkeypatch.setattr(s, "allocate_supplement_attempt", forbidden)
    monkeypatch.setattr(s, "run_qwen_fulfillment_judge", forbidden)
    runner = planning.make_planning_supplement_runner(cfg, key_file=tmp_path / "missing.key", budget_ledger_path=tmp_path / "never.sqlite", budget_limit_cny=80)
    with pytest.raises(planning.ProgressivePlanError, match="supplement_revalidation_|saved_interrupted_supplement_"):
        runner([gap], phase="level1", output_dir=cfg.output_dir / "level1/external/new-source-binding/round_1", pool_rows=pool, skip_local_triage=True)
    assert calls == []


@pytest.mark.parametrize("change", ["question", "queries", "pool"])
def test_same_routing_id_new_science_uses_fresh_path_without_replaying_old_sidecar(tmp_path, monkeypatch, change):
    cfg, gap, pool, recovery = consumer_fixture(tmp_path)
    if change == "question":
        gap["gap_question"] += " A distinct scientific subquestion"
    elif change == "queries":
        gap["targeted_queries"] = [{"facet_id": "F1", "query_type": "keyword", "query_text": "distinct scientific query direction"}]
    else:
        pool[0]["new_material_field"] = "Changed base material"
    calls = []
    monkeypatch.setattr(s, "run_qwen_fulfillment_judge", lambda **kwargs: object())
    def fresh(request_path, **kwargs):
        calls.append(read(request_path))
        return {"status": "partial", "output_dir": str(kwargs["output_dir"])}
    monkeypatch.setattr(s, "run_planning_supplement", fresh)
    runner = planning.make_planning_supplement_runner(cfg, key_file=tmp_path / "missing.key", budget_ledger_path=tmp_path / "never.sqlite", budget_limit_cny=80)
    result = runner([gap], phase="level1", output_dir=cfg.output_dir / "level1/external/new-scientific-request/round_1", pool_rows=pool, skip_local_triage=True)
    assert len(calls) == 1 and calls[0]["request_id"] == read(ATTEMPT / "REQUEST.json")["request_id"]
    assert not result["results"][0].get("replayed_saved_attempt")


def test_actual_gap01_journal_replays_without_touching_any_callback(tmp_path):
    # ATTEMPT belongs to level1/external/<need>/round_1/supplements/<gap>/attempt.
    source = N / "stages/07_progressive_review_plan_min600_handoff/level1/retrieval_loop.jsonl"
    if not source.is_file():
        pytest.skip("Actual native journal unavailable")
    entries = [json.loads(line) for line in source.read_text(encoding="utf-8").splitlines() if line.strip()]
    saved = next(entry for entry in entries if entry.get("external_status") is not None)
    signature = json.loads(saved["need_signature"])
    signature["owners"] = tuple(saved["owners"])
    need = retrieval.InformationNeed(**signature)
    journal = tmp_path / "retrieval_loop.jsonl"
    shutil.copyfile(source, journal)
    before = journal.read_bytes()
    calls = []
    def forbidden(*args, **kwargs):
        calls.append("callback")
        raise AssertionError("Completed native journal entry should replay")
    result = retrieval.run_retrieval_loop([need], retrieval.LoopConfig(index_path=tmp_path / "unused.sqlite", journal_path=journal, max_rounds=1),
        local_triage=forbidden, local_search=forbidden, external_closure=forbidden, refine_queries=forbidden, resume=True)
    assert saved["usable_content"] in result["needs"][0]["usable_content"]
    assert journal.read_bytes() == before and calls == []


V5_ATTEMPT = ATTEMPT.parents[4] / "N42686d593308580c72e9-9323fed5893f88ce/round_1/supplements/GAP02/attempt-ye2w8xi3"
V5_SIDECAR = ATTEMPT / "judgment_revalidations/run-20261017T045745Z-27229a83/SUPPLEMENT_INDEX.json"


def v5_fixture(tmp_path):
    if not V5_SIDECAR.is_file() or not (V5_ATTEMPT / "BASE_PLANNING_POOL.jsonl").is_file():
        pytest.skip("Actual V5 three-way pools unavailable")
    base = tmp_path / "current-base.jsonl"
    shutil.copyfile(V5_ATTEMPT / "BASE_PLANNING_POOL.jsonl", base)
    request = read(V5_ATTEMPT / "REQUEST.json")
    cfg = planning.ProgressivePlannerConfig(topic_id=request["topic_id"], pool_path=base,
        plan_path=Path(request["plan_path"]), output_dir=tmp_path / "run", supplement_revalidation_paths=(V5_SIDECAR,))
    gap = {key: request[key] for key in ["gap_id", "gap_question", "success_criteria", "required_outputs", "reusable_material", "still_missing", "targeted_queries", "reuse_plan_facet_ids", "known_papers", "reviewed_references"]}
    gap["chapter_ids"] = ["owner-example"]
    return cfg, gap, planning.load_planning_pool(base)


def test_actual_v5_three_way_copy_reaches_outer_pool_without_repurchase(tmp_path, monkeypatch):
    cfg, gap, pool = v5_fixture(tmp_path)
    index = read(V5_SIDECAR)
    originals = [ATTEMPT / "BASE_PLANNING_POOL.jsonl", cfg.pool_path, V5_SIDECAR, Path(index["derived_pool_path"])]
    before_hashes = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in originals}
    handles = {row["_paper_id"]: row["_source_handle"] for row in pool}
    public_before = {row["_paper_id"]: {key: value for key, value in row.items() if not key.startswith("_")} for row in copy.deepcopy(pool)}
    calls = []
    def forbidden(*args, **kwargs):
        calls.append("paid callback")
        raise AssertionError("Saved three-way recovery must precede new paid work")
    for name in ["run_qwen_fulfillment_judge", "QwenCandidateSelector", "run_planning_supplement", "allocate_supplement_attempt"]:
        monkeypatch.setattr(s, name, forbidden)
    monkeypatch.setattr(runtime, "QwenDirectClient", forbidden)
    runner = planning.make_planning_supplement_runner(cfg, key_file=tmp_path / "missing.key", budget_ledger_path=tmp_path / "never.sqlite", budget_limit_cny=80)
    phase = cfg.output_dir / "level1/external/current-binding/round_1"
    result = runner([gap], phase="level1", output_dir=phase, pool_rows=pool, skip_local_triage=True)
    item = result["results"][0]
    receipt = read(Path(item["revalidation_rebase_receipt"]))
    assert item["status"] == "partial" and item["fulfillment_judgment"] == index["fulfillment_judgment"]
    for key in ["source_units", "incomplete_source_units", "unprocessed_selected_candidates"]:
        assert item[key] == index[key]
    merged = planning._merge_supplement_pool_updates(copy.deepcopy(pool), {"supplement_results": [result]})
    merged_by_id = {row["_paper_id"]: row for row in merged}
    old_rows = {planning._canonical_paper_id(row): row for row in s._load_pool(ATTEMPT / "BASE_PLANNING_POOL.jsonl")[1]}
    saved_rows = {planning._canonical_paper_id(row): row for row in s._load_pool(Path(index["derived_pool_path"]))[1]}
    delta_ids = [key for key, value in saved_rows.items() if value != old_rows.get(key)]
    assert len(delta_ids) == 1 and len(receipt["other_gap_append_paper_ids"]) == 2
    for paper_id in receipt["other_gap_append_paper_ids"]:
        assert {key: value for key, value in merged_by_id[paper_id].items() if not key.startswith("_")} == public_before[paper_id]
    for paper_id in delta_ids:
        for key in ["supplement_gap_materials", "supplement_attempts"]:
            assert merged_by_id[paper_id][key] == saved_rows[paper_id][key]
    assert {row["_paper_id"]: row["_source_handle"] for row in merged} == handles and len(handles) == 550
    assert all(merged_by_id[paper_id]["planning_view"] == row["planning_view"] for paper_id, row in public_before.items())
    feedback = planning.ProgressiveReviewPlanner._compact_tool_feedback({"supplement_results": [result]})
    assert "card_ready_judge_not_saved" in json.dumps(feedback) and "selected_not_started" in json.dumps(feedback)
    again = runner([gap], phase="level1", output_dir=phase, pool_rows=pool, skip_local_triage=True)
    assert again["results"][0] == item and calls == [] and not (tmp_path / "never.sqlite").exists()
    assert {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in originals} == before_hashes
    bad = copy.deepcopy(result)
    bad["results"][0]["revalidated_attempt_deltas"] = {}
    with pytest.raises(planning.ProgressivePlanError, match="rebase_receipt_invalid"):
        planning._merge_supplement_pool_updates(copy.deepcopy(pool), {"supplement_results": [bad]})
    s._write_json(tmp_path / "V5_COPY_RECOVERY_EVIDENCE.json", {"status": item["status"], "working_pool_description": "548 base + GAP01 added 2 = 550 working pool", "existing_identity_count": len(handles), "existing_handles_preserved": True,
        "other_gap_append_paper_ids": receipt["other_gap_append_paper_ids"], "sidecar_delta_paper_ids": delta_ids,
        "delta_fields_preserved_in_outer_pool": ["supplement_gap_materials", "supplement_attempts"],
        "incomplete_source_units": item["incomplete_source_units"], "unprocessed_selected_candidates": item["unprocessed_selected_candidates"],
        "original_artifact_hashes_unchanged": True, "paid_callbacks": calls, "resume_new_calls": 0,
        "rebase_receipt": item["revalidation_rebase_receipt"]})


def test_v5_compatible_interruption_guard_and_narrow_material_boundary(tmp_path):
    cfg, gap, pool = v5_fixture(tmp_path)
    old_base = ATTEMPT / "BASE_PLANNING_POOL.jsonl"
    assert planning._supplement_recovery_base_compatibility(old_base, cfg.pool_path, "GAP02") is not None
    saved = cfg.output_dir / "level1/external/old/round_1/supplements/GAP02/attempt-saved"
    saved.mkdir(parents=True)
    for name in ["REQUEST.json", "BASE_PLANNING_POOL.jsonl", "SEARCH_HITS.jsonl"]:
        shutil.copyfile(ATTEMPT / name, saved / name)
    request = read(V5_ATTEMPT / "REQUEST.json")
    with pytest.raises(planning.ProgressivePlanError, match="saved_interrupted_supplement_requires_explicit_revalidation"):
        planning._revalidated_supplement_result(replace(cfg, supplement_revalidation_paths=()), request, cfg.pool_path, cfg.output_dir)
    for change in ["current_gap", "missing_gap", "edit_old_note", "source", "identity"]:
        rows = copy.deepcopy(s._load_pool(cfg.pool_path)[1])
        if change in {"current_gap", "missing_gap"}:
            rows[0].setdefault("supplement_gap_materials", []).append({"gap_id": "GAP02" if change == "current_gap" else "", "useful_material": "changed"})
        elif change == "edit_old_note":
            target = next(row for row in rows if row.get("supplement_gap_materials"))
            target["supplement_gap_materials"][0]["useful_material"] = "Changed existing material"
        elif change == "source":
            rows[0]["card_path"] = "changed scientific source"
        else:
            rows.reverse()
        changed_path = tmp_path / (change + ".jsonl")
        s._write_jsonl(changed_path, rows)
        assert planning._supplement_recovery_base_compatibility(old_base, changed_path, "GAP02") is None
    changed_request = {**request, "gap_question": request["gap_question"] + " A new scientific question"}
    assert planning._revalidated_supplement_result(cfg, changed_request, cfg.pool_path, cfg.output_dir) is None
