"""Bounded scope policy reconciliation; every planner/provider here is fake."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from optomind_research.runtime.upgrade3 import progressive_review_plan as p
from scripts.upgrade3 import progressive_review_plan as cli


V2_PAIR = Path(r"LOCAL_PATH_REDACTED")
V3_AUTHORITY_PAIR = V2_PAIR.parent / "8078590a8b1c479fd1e895f5605193ff264740eed68097b58bb3d591e801bab8"


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def candidate():
    return {"provisional_scope": "Example scope with an unsupported global restriction",
            "provisional_outline": [{"chapter_id": "CH1", "title": "Mechanisms", "purpose": "Explain the supplied mechanism"}],
            "material_theme_inventory": [{"theme": "A supplied theme", "source_handles": ["P0001"]}],
            "cross_chapter_rules": ["Example unsupported global material rule"],
            "grouped_screening_notes": [{"group_name": "Example group", "reason": "Example global rule", "source_handles": ["P0001"]}],
            "supplement_requests": [], "directed_reads": []}


def inputs():
    return {"topic_id": "topic", "research_question": "Explain the example mechanisms and their conditions",
            "original_plan": {"question_en": "Explain the example mechanisms and their conditions", "facets": [{"id": "F1", "must_exclude": []}]},
            "pool_row_count": 1, "candidate_pool": [{"source_handle": "P0001", "finding": "Supplied bounded finding"}],
            "required_behavior": {"read_all_candidates": True, "candidate_pool_is_complete": True, "do_not_force_use": True}}


class Boundary:
    model = "qwen3.5-plus"
    output_tokens = 32768
    thinking_budget = 16384

    def __init__(self, response=None, fail=False):
        self.calls, self.response, self.fail = [], response, fail

    def __call__(self, stage, payload):
        self.calls.append((stage, copy.deepcopy(payload)))
        if stage == "provisional_scope":
            return candidate()
        if stage == "level1_outline":
            return {"shared_scope": "Example scope", "shared_outline": candidate()["provisional_outline"]}
        assert stage == "provisional_authority"
        if self.fail:
            raise RuntimeError("Offline unknown outcome")
        return self.response or {"status": "no_change", "policy_patch": {}, "rationale": "No authority conflict in this controlled fixture"}


def engine(root, boundary, pair=None):
    cfg = p.ProgressivePlannerConfig(topic_id="topic", pool_path=root / "POOL.jsonl", plan_path=root / "PLAN.json",
        output_dir=root / "run", provisional_candidate_from=pair)
    return p.ProgressiveReviewPlanner(cfg, planner=boundary)


def save_pair(root, payload=None, answer=None):
    root.mkdir(parents=True, exist_ok=True)
    payload, answer = payload or inputs(), answer or candidate()
    request = {"schema": "supervisor.request.v1", "messages": p._messages_for("provisional_scope", payload),
        "kwargs": {"model": "qwen3.5-plus", "max_output_tokens": 32768, "thinking_budget": 16384, "thinking": True},
        "profile": {"model": "qwen3.5-plus"}}
    for key in ("messages", "kwargs", "profile"):
        request[key + "_sha256"] = p._authority_digest(request[key])
    result = {"content": json.dumps(answer), "complete": True, "finish_reason": "stop"}
    response = {"schema": "supervisor.response.v1", "request_sha256": p._authority_digest(request),
        "result_sha256": p._authority_digest(result), "result": result}
    p._atomic_json(root / "REQUEST.json", request)
    p._atomic_json(root / "RESPONSE.json", response)
    return root


def test_actual_v2_pair_is_candidate_only_and_reuses_without_full_pool_call(tmp_path):
    if not (V2_PAIR / "RESPONSE.json").is_file():
        pytest.skip("Actual local V2 pair unavailable")
    request = read(V2_PAIR / "REQUEST.json")
    content = request["messages"][-1]["content"]
    original, _ = json.JSONDecoder().raw_decode(content[content.index("{"):])
    boundary = Boundary()
    planner = engine(tmp_path, boundary, V2_PAIR)
    state = {}
    record = planner._provisional_candidate(original, resume=True, state=state)
    assert record["candidate_import"]["quality_acceptance"] is False
    assert record["candidate_import"]["original_messages_sha256"] == request["messages_sha256"]
    assert "provisional_scope" not in state.get("completed_stages", [])
    assert not (planner.config.output_dir / "stages/provisional_scope.json").exists()
    fixed = planner._reconcile_provisional_authority(original, record, resume=True, state=state)
    assert fixed["response"] == json.loads(read(V2_PAIR / "RESPONSE.json")["result"]["content"])
    assert len(fixed["response"]["provisional_outline"]) == 7
    assert [stage for stage, _ in boundary.calls] == ["provisional_authority"]
    assert "candidate_pool" not in boundary.calls[0][1]
    assert len(json.dumps(boundary.calls[0][1])) < len(json.dumps(original)) / 20
    boundary.calls.clear()
    record = planner._provisional_candidate(original, resume=True, state=state)
    assert planner._reconcile_provisional_authority(original, record, resume=True, state=state) == fixed
    assert boundary.calls == []


@pytest.mark.parametrize("change", ["plan", "pool", "settings"])
def test_saved_pair_rejects_changed_plan_pool_or_settings_before_call(tmp_path, change):
    pair = save_pair(tmp_path / "pair")
    current = inputs()
    boundary = Boundary()
    if change == "settings":
        boundary.thinking_budget = 1
    elif change == "plan":
        current["original_plan"]["facets"][0]["must_exclude"] = ["New user restriction"]
    else:
        current["candidate_pool"][0]["finding"] = "Changed scientific material"
    with pytest.raises(p.ProgressivePlanError, match="provisional_candidate_(inputs|settings)_mismatch"):
        engine(tmp_path, boundary, pair)._provisional_candidate(current, resume=True, state={})
    assert boundary.calls == []


@pytest.mark.parametrize("patch", [
    {"unknown": "value"}, {"provisional_outline": []}, {"directed_reads": []},
    {"material_theme_inventory": []},
    {"grouped_screening_notes": [{"group_name": "Example group", "reason": "Changed", "source_handles": []}]},
    {"grouped_screening_notes": [{"group_name": "Example group", "reason": "Changed", "paper_id": "P0999"}]},
])
def test_policy_patch_rejects_unknown_fields_chapters_tasks_themes_and_sources(patch):
    original = candidate()
    with pytest.raises(p.ProgressivePlanError, match="provisional_authority_"):
        p._merge_provisional_authority_patch(original, {"status": "updated", "policy_patch": patch, "rationale": "Example"})
    assert original == candidate()


def test_valid_model_policy_patch_preserves_all_scientific_and_task_fields():
    original = candidate()
    notes = p._provisional_policy_projection(original)["grouped_screening_notes"]
    notes[0]["reason"] = "Judge each source using supplied facts and actual conditions"
    patch = {"provisional_scope": "Example scope from the original user question", "cross_chapter_rules": ["Keep reported conditions"], "grouped_screening_notes": notes}
    fixed = p._merge_provisional_authority_patch(original, {"status": "updated", "policy_patch": patch, "rationale": "Original plan and material policy"})
    assert {k: v for k, v in fixed.items() if k not in patch} == {k: v for k, v in original.items() if k not in patch}
    assert json.dumps(fixed["grouped_screening_notes"][0]["source_handles"]) == json.dumps(original["grouped_screening_notes"][0]["source_handles"])
    assert original == candidate()


def test_authority_request_contains_policy_projection_and_full_base_hash_only(tmp_path):
    original = candidate()
    notes = p._provisional_policy_projection(original)["grouped_screening_notes"]
    notes[0]["reason"] = "Policy text judged using the original question"
    boundary = Boundary(response={"status": "updated", "policy_patch": {"grouped_screening_notes": notes}, "rationale": "Original scope and material policy"})
    planner, state = engine(tmp_path, boundary), {}
    fixed = planner._reconcile_provisional_authority(inputs(), {"response": original}, resume=True, state=state)
    outgoing = boundary.calls[0][1]
    assert outgoing["original_plan"] == inputs()["original_plan"]
    assert outgoing["research_question"] == inputs()["research_question"]
    assert outgoing["candidate_sha256"] == p._authority_digest(original)
    assert outgoing["candidate_policy"] == p._provisional_policy_projection(original)
    rendered = json.dumps(p._messages_for("provisional_authority", outgoing))
    for frozen in ["P0001", "CH1", "A supplied theme", "Explain the supplied mechanism", "source_handles", "provisional_outline", "directed_reads", "material_theme_inventory"]:
        assert frozen not in rendered
    assert set(fixed["response"]) == set(original)
    for field in set(original) - {"grouped_screening_notes"}:
        assert fixed["response"][field] == original[field]
    assert fixed["response"]["grouped_screening_notes"][0]["source_handles"] == ["P0001"]
    changed = copy.deepcopy(original)
    changed["material_theme_inventory"][0]["theme"] = "Changed frozen scientific theme"
    changed_payload = p._provisional_authority_payload(inputs(), {"response": changed})
    assert changed_payload["candidate_policy"] == outgoing["candidate_policy"]
    assert changed_payload["candidate_sha256"] != outgoing["candidate_sha256"]
    boundary.calls.clear()
    assert planner._reconcile_provisional_authority(inputs(), {"response": original}, resume=True, state=state) == fixed
    assert boundary.calls == []


def test_actual_v3_response_cannot_rewrite_local_source_lists():
    if not all((pair / "RESPONSE.json").is_file() for pair in [V2_PAIR, V3_AUTHORITY_PAIR]):
        pytest.skip("Actual local response evidence unavailable")
    original = json.loads(read(V2_PAIR / "RESPONSE.json")["result"]["content"])
    before = copy.deepcopy(original)
    rejected = json.loads(read(V3_AUTHORITY_PAIR / "RESPONSE.json")["result"]["content"])
    with pytest.raises(p.ProgressivePlanError, match="provisional_authority_screening_structure_changed"):
        p._merge_provisional_authority_patch(original, rejected)
    assert original == before


def test_string_screening_notes_allow_policy_replacement_but_keep_shape():
    original = candidate()
    original["grouped_screening_notes"] = ["Example original policy", "Another original policy"]
    patch = {"grouped_screening_notes": ["Use supplied facts and their conditions", "Judge individual relevance later"]}
    fixed = p._merge_provisional_authority_patch(original, {"status": "updated", "policy_patch": patch, "rationale": "Authority policy"})
    assert fixed["grouped_screening_notes"] == patch["grouped_screening_notes"]
    for invalid in [["Missing a group"], [{"reason": "Changed shape"}, "Another original policy"]]:
        with pytest.raises(p.ProgressivePlanError, match="provisional_authority_screening_"):
            p._merge_provisional_authority_patch(original, {"status": "updated", "policy_patch": {"grouped_screening_notes": invalid}, "rationale": "Invalid shape"})


@pytest.mark.parametrize("outcome", ["unknown", "unresolved", "invalid"])
def test_failed_or_unknown_reconciliation_never_retries_or_falls_back(tmp_path, outcome):
    boundary = Boundary(fail=outcome == "unknown", response={"status": "unresolved", "policy_patch": {}, "rationale": "Cannot fix within frozen fields"} if outcome == "unresolved" else {"status": "updated", "policy_patch": {"directed_reads": []}, "rationale": "Invalid patch"} if outcome == "invalid" else None)
    planner = engine(tmp_path, boundary)
    for _ in range(2):
        with pytest.raises((p.ProgressivePlanError, RuntimeError)):
            planner._reconcile_provisional_authority(inputs(), {"response": candidate()}, resume=True, state={})
    assert len(boundary.calls) == 1
    assert not (planner.config.output_dir / "stages/provisional_authority.json").exists()


def test_native_ordering_reconciles_before_tools_and_resume_reuses_model_results(tmp_path, monkeypatch):
    boundary = Boundary()
    planner = engine(tmp_path, boundary)
    p._atomic_json(planner.config.plan_path, inputs()["original_plan"])
    planner.config.pool_path.write_text(json.dumps({"paper_id": "paper-1", "review_planning_B": {"planning_summary": "Supplied finding"}}) + "\n", encoding="utf-8")
    seen = []
    def tools(**kwargs):
        seen.append([stage for stage, _ in boundary.calls])
        return {"status": "not_requested"}
    monkeypatch.setattr(planner, "_tool_cycle", tools)
    planner.run(stop_after="level1")
    assert seen == [["provisional_scope", "provisional_authority"]]
    assert [stage for stage, _ in boundary.calls] == ["provisional_scope", "provisional_authority", "level1_outline"]
    boundary.calls.clear()
    planner.run(resume=True, stop_after="level1")
    assert boundary.calls == []


def test_authority_is_reattached_after_large_pool_without_topic_specific_advice():
    current = inputs()
    current["candidate_pool"][0]["finding"] = "Large supplied material " * 1000
    content = p._messages_for("provisional_scope", current)[-1]["content"]
    tail = json.loads(content.split("【用户范围与材料使用权威】", 1)[1])
    assert tail == {"research_question": current["research_question"], "original_plan": current["original_plan"], "material_use_policy": p.CURRENT_CITATION_RULES}


def test_recovery_preflight_estimates_actual_small_request_and_never_calls(tmp_path, monkeypatch):
    boundary = Boundary()
    planner = engine(tmp_path, boundary)
    cfg = planner.config
    rows = [{"paper_id": "paper-1", "review_planning_B": {"planning_summary": "Supplied finding"}}]
    p._refresh_source_handles(rows)
    current = inputs()
    current["candidate_pool"] = [row["_b_summary"] for row in rows]
    pair = save_pair(tmp_path / "pair", current)
    from dataclasses import replace
    cfg = replace(cfg, provisional_candidate_from=pair)
    monkeypatch.setattr(p, "load_planning_pool", lambda _: copy.deepcopy(rows))
    monkeypatch.setattr(p, "load_original_plan", lambda _: current["original_plan"])
    captured = []
    monkeypatch.setattr(p, "qwen_local_token_counter", lambda _: lambda _, messages: captured.append(messages) or 100)
    args = cli.parser().parse_args(["--pool", str(cfg.pool_path), "--plan", str(cfg.plan_path), "--output-dir", str(cfg.output_dir)])
    result = cli.preflight(cfg, args)
    assert result["first_call_stage"] == "provisional_authority" and result["network_calls"] == 0
    assert "当前任务：provisional_authority" in captured[0][-1]["content"]
    assert result["first_call_messages_sha256"] == p._authority_digest(captured[0])
    assert boundary.calls == []
