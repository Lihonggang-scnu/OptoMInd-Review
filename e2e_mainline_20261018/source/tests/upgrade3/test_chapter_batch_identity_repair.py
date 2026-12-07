"""Mechanical identity and one-shot recovery checks, without providers or ledgers."""
import copy
import hashlib
import json
from types import SimpleNamespace

import pytest

from optomind_research.runtime.upgrade3 import progressive_review_plan as p


def payload():
    return {"chapter": {"chapter_id": "CH06"}, "chapter_details_batch": {"index": 1, "count": 2},
            "source_materials": [{"source_handle": "P0001", "title": "Study A", "study_summary_A": {"finding": "actual"}}],
            "candidate_materials": [], "new_tool_materials": [], "call_id": "chapter-details-batch:CH06:1:2"}


def record(handle="P0001", title="Study A"):
    return {"response": {"chapter_plan": {"units": [{"paragraph_briefs": [{
        "point": "task", "development": "develop", "source_handles": ["P9999"]}],
        "cases": [{"source_handle": handle, "source_title": title, "finding": "finding", "conditions": "conditions"}]}]}},
        "telemetry": {"finish_reason": "stop"}}


@pytest.mark.parametrize("handle,title,code", [
    ("P9999", "Study A", "unsupplied_case_handle"), ("P0001", "Wrong", "case_title_mismatch"),
    ("P0001", "", "missing_case_title"),
])
def test_case_identity_errors_are_locatable(handle, title, code):
    errors = p._chapter_case_identity_errors(record(handle, title), payload())
    assert errors[0]["pointer"] == "#/chapter_plan/units/0/cases/0"
    assert errors[0]["code"] == code


def test_unicode_and_task_only_paragraph_are_legal():
    package = payload()
    package["source_materials"][0]["title"] = "Ｓｔｕｄｙ  A–B."
    assert p._chapter_case_identity_errors(record(title="study a‐b"), package) == []
    assert p._chapter_details_record_error(record()) == ""


def test_conflicting_actual_identity_is_not_silently_picked():
    package = payload()
    package["candidate_materials"] = [{"source_handle": "P0001", "title": "Other", "study_summary_A": {"finding": "actual"}}]
    assert p._chapter_case_identity_errors(record(), package)[0]["code"] == "conflicting_supplied_identity"


@pytest.mark.parametrize("has_content", [True, False])
def test_nested_candidate_requires_actual_scientific_content(has_content):
    package = payload()
    candidate = {"source_handle": "P0002", "title": "Nested"}
    if has_content:
        candidate["study_summary_A"] = {"finding": "supplied"}
        candidate["review_planning_B"] = {"conditions": "supplied conditions"}
    package["candidate_navigation"] = {"candidate_materials": [candidate]}
    errors = p._chapter_case_identity_errors(record("P0002", "Nested"), package)
    assert bool(errors) is not has_content
    if has_content:
        assert p._chapter_supplied_identities(package)["P0002"][0]["pointer"] == "#/candidate_navigation/candidate_materials/0"


def test_saved_original_free_revalidation_preserves_failed_repair_and_claim(tmp_path):
    package = payload()
    package["candidate_navigation"] = {"candidate_materials": [
        {"source_handle": "P0002", "title": "Nested", "study_summary_A": {"finding": "actual"}}]}
    original = record("P0002", "Nested")
    root = tmp_path / "identity_repairs/base"
    first = {"status": "invalid_candidate", "batch_signature": "base", "messages": p._messages_for("chapter_details", package),
             "record": original, "record_sha256": p._authority_digest(original),
             "diagnostics": [{"pointer": "#/chapter_plan/units/0/cases/0", "code": "unsupplied_case_handle", "source_handle": "P0002"}]}
    for name, value in (("first_attempt.json", first), ("request.json", {"status": "claimed"}),
                        ("result.json", record("P9999", "rejected repair")), ("failure.json", {"status": "failed"})):
        p._atomic_json(root / name, value)
    before = {path.name: path.read_bytes() for path in root.iterdir()}
    planner = RepairPlanner()
    result = p._chapter_batch_record(planner, package, chapter_id="CH06", signature="base", cache_root=tmp_path, manifest_path=None)
    assert planner.calls == [] and result["response"] == original["response"]
    assert all((root / name).read_bytes() == value for name, value in before.items())
    receipt = p._read_json(root / "free_revalidation.json")
    assert receipt["old_diagnostics"] == first["diagnostics"] and receipt["new_diagnostics"] == []
    assert receipt["origin_record_sha256"] == p._authority_digest(original)
    assert receipt["adopted"] == "original_record_only" and receipt["physical_calls"] == 0
    assert p._chapter_batch_record(planner, package, chapter_id="CH06", signature="base", cache_root=tmp_path, manifest_path=None) == result
    assert planner.calls == []


def test_nested_metadata_only_material_does_not_grant_identity():
    package = payload()
    candidate = {"source_handle": "P0002", "title": "Nested",
                 "study_summary_A": {"paper_identity": {"title": "Nested"}},
                 "review_planning_B": {"status": "unread"}}
    package["candidate_navigation"] = {"candidate_materials": [candidate]}
    assert p._chapter_case_identity_errors(record("P0002", "Nested"), package)
    candidate["study_summary_A"]["finding"] = "actual"
    assert p._chapter_case_identity_errors(record("P0002", "Nested"), package) == []


@pytest.mark.parametrize("mode", ["imported", "structure"])
def test_saved_first_without_identity_diagnostics_never_starts_repair(tmp_path, mode):
    package = payload()
    package["candidate_navigation"] = {"candidate_materials": [
        {"source_handle": "P0002", "title": "Nested", "study_summary_A": {"finding": "actual"}}]}
    original = record("P0002", "Nested")
    if mode == "imported":
        original["candidate_import"] = {"kind": "saved_own_candidate_only", "quality_acceptance": False}
    else:
        original["response"]["chapter_plan"]["units"][0].pop("paragraph_briefs")
    root = tmp_path / "identity_repairs/base"
    first = {"status": "invalid_candidate", "batch_signature": "base",
             "messages": p._messages_for("chapter_details", package), "record": original,
             "record_sha256": p._authority_digest(original),
             "diagnostics": [{"pointer": "#/chapter_plan/units/0/cases/0",
                              "code": "unsupplied_case_handle", "source_handle": "P0002"}]}
    p._atomic_json(root / "first_attempt.json", first)
    planner = RepairPlanner()
    with pytest.raises(p.ProgressivePlanError, match="mechanical_failure|structure_invalid"):
        p._chapter_batch_record(planner, package, chapter_id="CH06", signature="base",
                                cache_root=tmp_path, manifest_path=None)
    assert planner.calls == []
    assert not (root / "request.json").exists()


def test_accepted_cache_candidate_can_free_revalidate(tmp_path):
    package = payload()
    package["candidate_navigation"] = {"candidate_materials": [
        {"source_handle": "P0002", "title": "Nested", "study_summary_A": {"finding": "actual"}}]}
    original = record("P0002", "Nested")
    original["candidate_import"] = {"kind": "accepted_batch_cache_candidate", "quality_acceptance": False}
    root = tmp_path / "identity_repairs/base"
    first = {"status": "invalid_candidate", "batch_signature": "base",
             "messages": p._messages_for("chapter_details", package), "record": original,
             "record_sha256": p._authority_digest(original),
             "diagnostics": [{"pointer": "#/chapter_plan/units/0/cases/0",
                              "code": "unsupplied_case_handle", "source_handle": "P0002"}]}
    p._atomic_json(root / "first_attempt.json", first)
    planner = RepairPlanner()
    result = p._chapter_batch_record(planner, package, chapter_id="CH06", signature="base",
                                     cache_root=tmp_path, manifest_path=None)
    assert result["identity_revalidation"]["origin_record_sha256"] == first["record_sha256"]
    assert planner.calls == []


def test_tool_content_and_candidate_material_grant_identity_but_navigation_does_not():
    package = payload()
    package["new_tool_materials"] = [{"status": "failed", "usable_content": "accepted prior content", "sources": [
        {"source_handle": "P0002", "title": "Tool Study"}]}]
    package["candidate_materials"] = [{"source_handle": "P0003", "title": "Candidate", "review_planning_B": {"finding": "actual"}}]
    package["candidate_navigation"] = [{"source_handle": "P9999", "title": "Navigation only"}]
    assert p._chapter_case_identity_errors(record("P0002", "Tool Study"), package) == []
    assert p._chapter_case_identity_errors(record("P0003", "Candidate"), package) == []
    assert p._chapter_case_identity_errors(record("P9999", "Navigation only"), package)[0]["code"] == "unsupplied_case_handle"


class RepairPlanner:
    chapter_model, output_tokens, thinking_budget = "qwen3.5-plus", 32768, 16384
    def __init__(self, invalid_repair=False):
        self.calls, self.invalid_repair = [], invalid_repair

    def __call__(self, stage, package):
        self.calls.append(copy.deepcopy(package))
        if not package.get("chapter_batch_identity_repair") or self.invalid_repair:
            response = record("P9999", "Not supplied")["response"]
        else:
            response = record()["response"]
            response["chapter_plan"]["units"][0]["cases"] = []
            response["chapter_plan"]["deferred_sources"] = [{"source_handle": "P9999", "intended_use": "original task", "reason": "not read in this batch"}]
            response["repair_actions"] = [{"pointer": "/chapter_plan/units/0/cases/0", "action": "deferred",
                                           "target_pointer": "/chapter_plan/deferred_sources/0"}]
        return {"_planner_call": True, "response": response, "telemetry": {"finish_reason": "stop"}}


def test_single_repair_preserves_pending_without_inventing_evidence_and_reuses_result(tmp_path):
    planner = RepairPlanner()
    first = p._chapter_batch_record(planner, payload(), chapter_id="CH06", signature="base", cache_root=tmp_path, manifest_path=None)
    assert len(planner.calls) == 2
    assert first["response"]["chapter_plan"]["deferred_sources"][0]["source_handle"] == "P9999"
    assert first["response"]["chapter_plan"]["units"][0]["cases"] == []
    assert p._chapter_batch_record(planner, payload(), chapter_id="CH06", signature="base", cache_root=tmp_path, manifest_path=None) == first
    assert len(planner.calls) == 2
    assert (tmp_path / "identity_repairs/base/first_attempt.json").is_file()


def test_invalid_repair_and_unknown_claim_do_not_repay_or_publish_success(tmp_path):
    planner = RepairPlanner(invalid_repair=True)
    with pytest.raises(p.ProgressivePlanError, match="chapter_batch_repair_invalid"):
        p._chapter_batch_record(planner, payload(), chapter_id="CH06", signature="base", cache_root=tmp_path, manifest_path=None)
    root = tmp_path / "identity_repairs/base"
    (root / "result.json").unlink()  # simulate interrupted/unknown physical boundary
    with pytest.raises(p.ProgressivePlanError, match="already_claimed_no_result"):
        p._chapter_batch_record(planner, payload(), chapter_id="CH06", signature="base", cache_root=tmp_path, manifest_path=None)
    assert len(planner.calls) == 2
    assert not list(tmp_path.glob("batch_*.json"))


def test_matching_paid_cache_with_bad_identity_repairs_without_base_rebuy(tmp_path, monkeypatch):
    package = payload()

    class CachedPlanner(RepairPlanner):
        def __call__(self, stage, value):
            if value.get("chapter_details_merge"):
                self.calls.append(copy.deepcopy(value))
                return {"_planner_call": True, **record()}
            assert value.get("chapter_batch_identity_repair"), "paid base must not be repurchased"
            return super().__call__(stage, value)

    planner = CachedPlanner()
    signature = p._chapter_details_cache_signature(package, planner=planner)
    p._atomic_json(tmp_path / f"batch_{signature}.json", {"status": "complete", "cache_inputs": signature,
                   "source_handles": ["P0001"], "record": record("P9999", "Unknown")})
    monkeypatch.setattr(p, "_chapter_details_capacity", lambda _planner, value: {"fits": bool(value.get("chapter_details_merge"))})
    monkeypatch.setattr(p, "_chapter_details_adaptive_batches", lambda *args, **kwargs: ([package], [{}]))
    result, meta = p._chapter_details_adaptive_record(planner, package, chapter_id="CH06", cache_root=tmp_path, resume=True)
    assert len(planner.calls) == 2  # one repair, one merge; no base
    assert result["response"]["chapter_plan"]["units"]
    assert (tmp_path / "identity_repairs" / signature / "first_attempt.json").is_file()


def saved_pair(tmp_path):
    planner = RepairPlanner()
    package = payload()
    request = {"schema": "supervisor.request.v1", "messages": p._messages_for("chapter_details", package),
               "kwargs": {"model": "qwen3.5-plus", "max_output_tokens": 32768, "thinking": True,
                          "thinking_budget": 16384, "stream": True}, "profile": {}}
    for key in ("messages", "kwargs", "profile"):
        request[key + "_sha256"] = p._authority_digest(request[key])
    result = {"content": json.dumps(record("P9999")["response"]), "complete": True, "finish_reason": "stop"}
    response = {"schema": "supervisor.response.v1", "request_sha256": p._authority_digest(request),
                "result": result, "result_sha256": p._authority_digest(result)}
    gate = tmp_path / "gate"
    gate.mkdir()
    p._atomic_json(gate / "REQUEST.json", request)
    p._atomic_json(gate / "RESPONSE.json", response)
    row = {"chapter_id": "CH06", "batch_signature": "base", "gate_path": str(gate),
           **{name + "_sha256": hashlib.sha256((gate / (name.upper() + ".json")).read_bytes()).hexdigest() for name in ("request", "response")}}
    manifest = tmp_path / "manifest.json"
    p._atomic_json(manifest, {"schema": "optomind.chapter_batch_candidate_recovery.v1", "candidates": [row]})
    return planner, package, manifest, gate


@pytest.mark.parametrize("change", ["none", "raw", "settings", "messages"])
def test_explicit_pair_candidate_strict_integrity_and_contract(tmp_path, change):
    planner, package, manifest, gate = saved_pair(tmp_path)
    if change == "raw":
        (gate / "RESPONSE.json").write_text("{}")
    if change == "settings":
        planner.output_tokens = 12345
    if change == "messages":
        package["research_question"] = "changed"
    if change != "none":
        with pytest.raises(p.ProgressivePlanError, match="hash_mismatch|settings_mismatch|messages_mismatch"):
            p._saved_chapter_batch_candidate(manifest, package, chapter_id="CH06", signature="base", planner=planner)
    else:
        candidate = p._saved_chapter_batch_candidate(manifest, package, chapter_id="CH06", signature="base", planner=planner)
        assert candidate["candidate_import"]["quality_acceptance"] is False
        assert p._chapter_case_identity_errors(candidate, package)
    assert planner.calls == []
