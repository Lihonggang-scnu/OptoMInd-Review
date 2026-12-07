"""WO-01: real adaptive cache/recovery paths with model/tokenizer boundaries faked."""

from __future__ import annotations

import copy
import json

import pytest

from optomind_research.runtime.upgrade3 import progressive_review_plan as planning


class BoundaryCounter:
    def __call__(self, _encoding, messages):
        content = messages[-1]["content"]
        if "当前任务：chapter_details\n" in content:
            content = content.split("当前任务：chapter_details\n", 1)[1].split("\n\n【本轮交付】", 1)[0]
        value = json.loads(content)
        if "source_handle" in value:
            return 150_000
        return 100_000 + 150_000 * len(value.get("source_materials") or [])


_DEFAULT = object()


class BoundaryPlanner:
    counter = BoundaryCounter()
    output_tokens = 16_000

    def __init__(self, *, merge=_DEFAULT, batches=None):
        self.merge = merge
        self.batches = batches or {}
        self.calls = []

    def __call__(self, stage, payload):
        self.calls.append((stage, copy.deepcopy(dict(payload))))
        is_merge = "chapter_detail_batches" in payload
        result = self.merge if is_merge else self.batches.get(payload.get("chapter_details_batch", {}).get("index"), _DEFAULT)
        if isinstance(result, Exception):
            raise result
        if result is _DEFAULT:
            handles = ([handle for batch in payload["chapter_detail_batches"] for handle in batch["source_handles"]]
                       if is_merge else [row["source_handle"] for row in payload["source_materials"]])
            result = {"chapter_plan": {
                "thesis": "Supplied findings", "reader_objective": "Explain the findings",
                "source_handles": handles,
                "units": [{"substantive_point": "Describe supplied findings", "source_handles": handles,
                           "paragraph_briefs": [{"point": "Explain the finding", "development": "Keep its conditions",
                                                  "source_handles": handles}]}],
            }}
        if result.get("_planner_call"):
            return copy.deepcopy(result)
        return {"_planner_call": True, "response": copy.deepcopy(result), "telemetry": {"finish_reason": "stop"}}


def _payload(count=6):
    return {"topic_id": "batch-contract", "research_question": "Supplied question",
            "chapter": {"chapter_id": "CH01", "title": "Supplied chapter"},
            "source_materials": [{"source_handle": f"P{index:04d}", "study_summary_A": {"finding": "A"},
                                  "planning_material": {"finding": "B"}} for index in range(count)],
            "candidate_materials": []}


def _run(planner, root, *, resume=False, payload=None):
    return planning._chapter_details_adaptive_record(
        planner, payload or _payload(), chapter_id="CH01", cache_root=root, resume=resume,
    )


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("invalid", [
    {}, {"chapter_plan": {}}, {"chapter_plan": {"thesis": "Only a heading"}},
    {"chapter_plan": {"units": []}}, {"chapter_plan": {"units": [{}]}},
    {"chapter_plan": {"units": [{"unit_id": "U1", "source_handles": ["P0000"]}]}},
    {"status": "failed", "chapter_plan": {"units": [{"substantive_point": "Unfinished"}]}},
    {"chapter_plan": {"status": "partial", "units": [{"substantive_point": "Unfinished"}]}},
    {"_planner_call": True, "response": {"chapter_plan": {"units": [{"substantive_point": "Cut off"}]}},
     "telemetry": {"complete": False}},
    {"_planner_call": True, "response": {"chapter_plan": {"units": [{"substantive_point": "Cut off"}]}},
     "telemetry": {"finish_reason": "length"}},
])
def test_invalid_merge_persists_failed_seam_and_blocks_automatic_rebuy(tmp_path, invalid):
    with pytest.raises(planning.ProgressivePlanError, match="chapter_details_merge_"):
        _run(BoundaryPlanner(merge=invalid), tmp_path)

    batches = list(tmp_path.glob("batch_*.json"))
    assert len(batches) == 2
    assert all(_read(path)["status"] == "complete" for path in batches)
    assert not list(tmp_path.glob("merge_*.json"))
    failure = _read(next((tmp_path / "failed_seams").glob("merge_*.json")))
    assert failure["status"] == "failed"
    assert failure["seam"] == "merge"
    assert len(failure["successful_batches"]) == 2
    assert failure["record"]["response"] == (invalid["response"] if invalid.get("_planner_call") else invalid)

    resumed = BoundaryPlanner()
    with pytest.raises(planning.ProgressivePlanError, match="saved_merge_failure_invalid_no_automatic_rebuy"):
        _run(resumed, tmp_path, resume=True)
    assert resumed.calls == []
    assert not list(tmp_path.glob("merge_*.json"))


def test_transport_failure_records_batch_seam_and_resumes_only_missing_work(tmp_path):
    with pytest.raises(RuntimeError, match="Interrupted batch"):
        _run(BoundaryPlanner(batches={2: RuntimeError("Interrupted batch")}), tmp_path)

    first_path = next(tmp_path.glob("batch_*.json"))
    first_bytes = first_path.read_bytes()
    failure = _read(next((tmp_path / "failed_seams").glob("batch_*.json")))
    assert failure["status"] == "failed"
    assert failure["batch_index"] == 2
    assert failure["error"] == "Interrupted batch"
    assert failure["error_type"] == "RuntimeError"
    assert len(failure["successful_batches"]) == 1
    assert not list(tmp_path.glob("merge_*.json"))

    resumed = BoundaryPlanner()
    _record, meta = _run(resumed, tmp_path, resume=True)
    assert len(resumed.calls) == 2
    assert resumed.calls[0][1]["chapter_details_batch"]["index"] == 2
    assert meta["batches"][0]["reused"] is True
    assert first_path.read_bytes() == first_bytes


def test_failed_batch_response_is_not_cached_as_complete_or_sent_to_merge(tmp_path):
    planner = BoundaryPlanner(batches={2: {"status": "failed", "chapter_plan": {"units": []}}})
    with pytest.raises(planning.ProgressivePlanError, match="chapter_details_batch_"):
        _run(planner, tmp_path)
    assert len(planner.calls) == 2
    assert len(list(tmp_path.glob("batch_*.json"))) == 1
    failure = _read(next((tmp_path / "failed_seams").glob("batch_*.json")))
    assert failure["record"]["response"]["status"] == "failed"
    assert failure["batch_index"] == 2


def test_merge_transport_failure_keeps_batches_and_records_recovery_seam(tmp_path):
    with pytest.raises(RuntimeError, match="Interrupted merge"):
        _run(BoundaryPlanner(merge=RuntimeError("Interrupted merge")), tmp_path)
    failure = _read(next((tmp_path / "failed_seams").glob("merge_*.json")))
    assert failure["error_type"] == "RuntimeError"
    assert len(failure["successful_batches"]) == 2
    assert not list(tmp_path.glob("merge_*.json"))
    resumed = BoundaryPlanner()
    with pytest.raises(planning.ProgressivePlanError, match="saved_merge_failure_invalid_no_automatic_rebuy"):
        _run(resumed, tmp_path, resume=True)
    assert resumed.calls == []


def test_merge_capacity_failure_keeps_batches_without_calling_merge(tmp_path):
    class HighMergeCounter(BoundaryCounter):
        def __call__(self, encoding, messages):
            if '"chapter_detail_batches":' in messages[-1]["content"]:
                return 1_000_000
            return super().__call__(encoding, messages)

    planner = BoundaryPlanner()
    planner.counter = HighMergeCounter()
    with pytest.raises(planning.ProgressivePlanError, match="merge_context_preflight_exceeded"):
        _run(planner, tmp_path)
    assert len(planner.calls) == 2
    failure = _read(next((tmp_path / "failed_seams").glob("merge_*.json")))
    assert failure["estimate"]["fits"] is False
    assert len(failure["successful_batches"]) == 2
    resumed = BoundaryPlanner()
    with pytest.raises(planning.ProgressivePlanError, match="saved_merge_failure_invalid_no_automatic_rebuy"):
        _run(resumed, tmp_path, resume=True)
    assert resumed.calls == []


def test_supported_substantive_units_alias_reuses_valid_cache(tmp_path):
    alias = {"chapter_plan": {"substantive_units": [{"substantive_point": "Supplied finding"}]}}
    _run(BoundaryPlanner(merge=alias, batches={1: alias, 2: alias}), tmp_path)
    resumed = BoundaryPlanner()
    record, meta = _run(resumed, tmp_path, resume=True)
    assert resumed.calls == []
    assert meta["merge_reused"] is True
    assert record["response"] == alias


@pytest.mark.parametrize("seam", ["batch", "merge"])
def test_failed_forced_attempt_does_not_overwrite_compatible_success(tmp_path, seam):
    _run(BoundaryPlanner(), tmp_path)
    saved = {path: path.read_bytes() for path in tmp_path.glob("*.json")}
    invalid = {"chapter_plan": {"units": []}}
    planner = BoundaryPlanner(merge=invalid) if seam == "merge" else BoundaryPlanner(batches={2: invalid})
    with pytest.raises(planning.ProgressivePlanError, match=f"chapter_details_{seam}_"):
        _run(planner, tmp_path)
    assert all(path.read_bytes() == content for path, content in saved.items())
    assert _read(next((tmp_path / "failed_seams").glob(f"{seam}_*.json")))["status"] == "failed"
    resumed = BoundaryPlanner()
    _record, meta = _run(resumed, tmp_path, resume=True)
    assert resumed.calls == []
    assert meta["merge_reused"] is True


@pytest.mark.parametrize("seam", ["batch", "merge"])
def test_legacy_complete_cache_with_empty_units_is_revalidated(tmp_path, seam):
    _run(BoundaryPlanner(), tmp_path)
    path = next(tmp_path.glob(f"{seam}_*.json"))
    invalid = _read(path)
    invalid["record"]["response"]["chapter_plan"]["units"] = []
    path.write_text(json.dumps(invalid), encoding="utf-8")
    resumed = BoundaryPlanner()
    _run(resumed, tmp_path, resume=True)
    assert len(resumed.calls) == 1
    assert bool(resumed.calls[0][1].get("chapter_detail_batches")) == (seam == "merge")
    assert _read(path)["record"]["response"]["chapter_plan"]["units"]


def test_unsplit_path_retains_original_response_and_creates_no_batch_cache(tmp_path):
    planner = BoundaryPlanner(batches={None: {"chapter_plan": {"units": []}}})
    payload = _payload(count=1)
    before = copy.deepcopy(payload)
    record, meta = _run(planner, tmp_path / "not_created", payload=payload)
    assert record["response"] == {"chapter_plan": {"units": []}}
    assert meta is None
    assert planner.calls == [("chapter_details", before)]
    assert payload == before
    assert not (tmp_path / "not_created").exists()


def test_real_chapter_writer_preserves_prior_packet_when_adaptive_merge_fails(tmp_path):
    config = planning.ProgressivePlannerConfig(
        topic_id="batch-contract", pool_path=tmp_path / "unused_pool.jsonl", plan_path=tmp_path / "unused_plan.json",
        output_dir=tmp_path / "run", chapter_workers=1,
    )
    planner = planning.ProgressiveReviewPlanner(config, planner=BoundaryPlanner())
    candidates = {f"paper-{index}": {"_source_handle": f"P{index:04d}", "_paper_id": f"paper-{index}",
                                    "planning_view": {"paper_identity": {"canonical_paper_id": f"paper-{index}"},
                                                      "planning_summary": "Supplied finding"}}
                  for index in range(6)}
    kwargs = {"chapters": [{"chapter_id": "CH01", "title": "Supplied chapter", "source_ids": list(candidates)}],
              "shared_outline": {}, "topic": "Supplied question", "candidates": candidates,
              "level1_tools": {}, "level2_tools": {}, "resume": False, "state": {}}
    planner._chapter_details(**kwargs)
    packet_path = config.output_dir / "stages" / "chapters" / "CH01.json"
    before = packet_path.read_bytes()
    planner.planner = BoundaryPlanner(merge={"chapter_plan": {"units": []}})
    with pytest.raises(planning.ProgressivePlanError, match="chapter_details_merge_"):
        planner._chapter_details(**kwargs)
    assert packet_path.read_bytes() == before
    failure = next((packet_path.parent / "CH01_details_batches" / "failed_seams").glob("merge_*.json"))
    assert _read(failure)["status"] == "failed"


def _unresolved_merge_response():
    return {
        "status": "unresolved",
        "chapter_plan": {
            "thesis": "partial thesis",
            "reader_objective": "partial objective",
            "units": [{
                "substantive_point": "retain the measured condition",
                "source_handles": ["P0001"],
                "cases": [{"source_handle": "P0001", "source_title": "Nested Study",
                           "finding": "saved finding", "conditions": "saved conditions"}],
            }],
            "deferred_sources": [{"source_handle": "P0001", "intended_use": "condition",
                                  "reason": "saved unresolved task"}],
        },
    }


def _payload_with_nested_finalization_material():
    value = _payload(count=2)
    nested = {"source_handle": "P0001", "title": "Nested Study", "finding": "full finding",
              "conditions": "full conditions", "study_summary_A": {"finding": "full A"}}
    omitted = {"source_handle": "P9000", "title": "Unselected Study", "finding": "do not include"}
    value["candidate_materials"] = [nested, omitted]
    value["candidate_navigation"] = {
        "candidates": [
            {"source_handle": "P0001", "title": "Nested Study", "assignment": {"selected": False}},
            {"source_handle": "P9000", "title": "Unselected Study", "assignment": {"selected": False}},
        ],
        "candidate_materials": [nested, omitted],
        "source_handles": ["P0001", "P9000"],
        "local_search": {"status": "matched", "external_calls": 0},
    }
    value["new_tool_materials"] = [{
        "gap_id": "gap-1", "status": "partial", "usable_content": "keep all tool content",
        "sources": [nested, omitted], "multi_source": {"source_count": 2},
    }]
    return value


@pytest.mark.parametrize("mutation", ["wrong_error", "truncated_telemetry"])
def test_same_signature_invalid_saved_unresolved_merge_never_rebuys(tmp_path, mutation):
    original = _payload_with_nested_finalization_material()
    first = BoundaryPlanner(merge=_unresolved_merge_response())
    first.counter = AdaptiveFinalizerCounter()
    with pytest.raises(planning.ProgressivePlanError, match="merge_response_status:unresolved"):
        _run(first, tmp_path, payload=original)
    failure_path = next((tmp_path / "failed_seams").glob("merge_*.json"))
    failure = _read(failure_path)
    if mutation == "wrong_error":
        failure["error"] = "chapter_details_merge_transport_unknown"
    else:
        failure["record"]["telemetry"] = {"complete": False, "finish_reason": "length"}
    failure_path.write_text(json.dumps(failure), encoding="utf-8")

    resumed = SamePlusPlanner()
    with pytest.raises(planning.ProgressivePlanError, match="saved_merge_failure_invalid_no_automatic_rebuy"):
        _run(resumed, tmp_path, resume=True, payload=original)
    assert resumed.calls == []


class SamePlusPlanner(BoundaryPlanner):
    def __init__(self, *, mode="success"):
        super().__init__()
        self.counter = AdaptiveFinalizerCounter()
        self.mode = mode
        self.finalizer_payload = None

    def __call__(self, stage, payload):
        if payload.get("chapter_merge_finalization"):
            self.finalizer_payload = copy.deepcopy(dict(payload))
            if self.mode == "unknown":
                self.calls.append((stage, copy.deepcopy(dict(payload))))
                raise RuntimeError("finalizer interrupted")
            if self.mode == "invalid":
                self.calls.append((stage, copy.deepcopy(dict(payload))))
                return {"_planner_call": True, "response": _unresolved_merge_response(),
                        "telemetry": {"finish_reason": "stop"}}
        return super().__call__(stage, payload)


class AdaptiveFinalizerCounter(BoundaryCounter):
    """Make the fixture adaptive while keeping the finalizer comfortably in budget."""

    def __call__(self, encoding, messages):
        content = messages[-1]["content"]
        if "当前任务：chapter_details\n" in content:
            content = content.split("当前任务：chapter_details\n", 1)[1].split("\n\n【本轮交付】", 1)[0]
        value = json.loads(content)
        if value.get("chapter_merge_finalization") or value.get("chapter_detail_batches") or value.get("chapter_details_batch"):
            return 100_000
        if len(value.get("source_materials") or []) > 1:
            return 900_000
        return 100_000


def test_saved_unresolved_merge_uses_one_same_plus_call_and_cached_resume(tmp_path):
    original = _payload_with_nested_finalization_material()
    first = BoundaryPlanner(merge=_unresolved_merge_response())
    first.counter = AdaptiveFinalizerCounter()
    with pytest.raises(planning.ProgressivePlanError, match="merge_response_status:unresolved"):
        _run(first, tmp_path, payload=original)
    failure_path = next((tmp_path / "failed_seams").glob("merge_*.json"))
    failure_bytes = failure_path.read_bytes()
    failure = _read(failure_path)

    resumed = SamePlusPlanner()
    result, meta = _run(resumed, tmp_path, resume=True, payload=original)
    assert len(resumed.calls) == 1 and resumed.finalizer_payload is not None
    assert resumed.calls[0][1]["chapter_merge_finalization"]["version"] == 1
    assert meta["merge_finalization"]["reused"] is False
    assert meta["merge_finalization"]["capacity"]["fits"] is True
    final_payload = resumed.finalizer_payload
    assert final_payload["chapter_merge_finalization"]["failed_merge_candidate"] == planning._stage_response(failure["record"])
    assert final_payload["chapter_merge_finalization"]["partial_chapter_plans"] == {"$ref": "#/chapter_detail_batches"}
    assert final_payload["chapter_details_merge"]["same_plus_finalization"] is True
    assert final_payload["new_tool_materials"] == original["new_tool_materials"]
    assert final_payload["candidate_navigation"] == original["candidate_navigation"]
    assert final_payload["candidate_navigation"]["candidate_materials"][0]["conditions"] == "full conditions"
    assert [row["source_handle"] for row in final_payload["source_materials"]] == ["P0000", "P0001"]
    request = _read(tmp_path / "merge_finalization" / failure_path.stem.removeprefix("merge_") / "request.json")
    assert request["payload_sha256"] == planning._authority_digest(request["payload"])
    assert request["payload"] == final_payload
    assert failure_path.read_bytes() == failure_bytes
    assert result["response"]["chapter_plan"]["units"]

    cached = BoundaryPlanner()
    cached.counter = AdaptiveFinalizerCounter()
    second, cached_meta = _run(cached, tmp_path, resume=True, payload=original)
    assert cached.calls == [] and cached_meta["merge_reused"] is True
    assert second == result


@pytest.mark.parametrize("mode", ["invalid", "unknown"])
def test_same_plus_invalid_or_unknown_finalizer_never_rebuys(tmp_path, mode):
    original = _payload_with_nested_finalization_material()
    first = BoundaryPlanner(merge=_unresolved_merge_response())
    first.counter = AdaptiveFinalizerCounter()
    with pytest.raises(planning.ProgressivePlanError, match="merge_response_status:unresolved"):
        _run(first, tmp_path, payload=original)
    planner = SamePlusPlanner(mode=mode)
    expected = "invalid_no_rebuy" if mode == "invalid" else "finalization_unknown_no_rebuy"
    first_error = RuntimeError if mode == "unknown" else planning.ProgressivePlanError
    with pytest.raises(first_error, match=("finalizer interrupted" if mode == "unknown" else expected)):
        _run(planner, tmp_path, resume=True, payload=original)
    assert len(planner.calls) == 1
    resumed = SamePlusPlanner(mode="success")
    with pytest.raises(planning.ProgressivePlanError, match=expected):
        _run(resumed, tmp_path, resume=True, payload=original)
    assert resumed.calls == []
