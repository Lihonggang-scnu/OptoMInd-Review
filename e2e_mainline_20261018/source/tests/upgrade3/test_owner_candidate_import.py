"""Strict free import checks for saved owner supervisor responses."""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from optomind_research.runtime.upgrade3 import progressive_review_plan as p


def owner_payload():
    return {
        "topic_id": "topic",
        "call_id": "affected-chapter-revision-CH02",
        "chapter_id": "CH02",
        "chapter": {"chapter_id": "CH02", "title": "Example"},
        "chapter_plan": {"units": []},
        "source_materials": [], "late_material_changes": [], "tool_materials": [],
        "candidate_navigation": {}, "candidate_materials": [],
        "required_behavior": {"return_complete_updated_plan": True},
    }


def saved_owner_pair(tmp_path: Path, *, finish_reason="stop", complete=True):
    payload = owner_payload()
    planner = SimpleNamespace(chapter_model="qwen3.5-plus", output_tokens=32768, thinking_budget=16384)
    request = {
        "schema": "supervisor.request.v1",
        "messages": p._messages_for("affected_chapter_revision", payload),
        "kwargs": {
            "call_id": "progressive-review:affected_chapter_revision:affected-chapter-revision-CH02",
            "model": "qwen3.5-plus", "max_output_tokens": 32768,
            "thinking": True, "thinking_budget": 16384, "stream": True,
        },
        "profile": {},
    }
    for key in ("messages", "kwargs", "profile"):
        request[key + "_sha256"] = p._authority_digest(request[key])
    result = {
        "content": json.dumps({"status": "unresolved", "reason": "saved candidate"}),
        "complete": complete, "finish_reason": finish_reason,
    }
    response = {
        "schema": "supervisor.response.v1", "request_sha256": p._authority_digest(request),
        "result": result, "result_sha256": p._authority_digest(result),
    }
    gate = tmp_path / "gate"
    p._atomic_json(gate / "REQUEST.json", request)
    p._atomic_json(gate / "RESPONSE.json", response)
    manifest = tmp_path / "manifest.json"
    p._atomic_json(manifest, {
        "schema": "optomind.owner_candidate_recovery.v1",
        "candidates": [{
            "chapter_id": "CH02", "gate_path": str(gate),
            "request_sha256": hashlib.sha256((gate / "REQUEST.json").read_bytes()).hexdigest(),
            "response_sha256": hashlib.sha256((gate / "RESPONSE.json").read_bytes()).hexdigest(),
        }],
    })
    return payload, planner, manifest


def test_owner_candidate_exact_import_is_free_and_rejected(tmp_path):
    payload, planner, manifest = saved_owner_pair(tmp_path)
    imported = p._saved_owner_candidate(manifest, payload, chapter_id="CH02", planner=planner)
    assert imported["candidate_import"]["quality_acceptance"] is False
    assert imported["candidate_import"]["physical_calls"] == 0
    assert imported["response"]["status"] == "unresolved"


def test_owner_candidate_accepts_json_key_order_rewrite(tmp_path):
    payload, planner, manifest = saved_owner_pair(tmp_path)
    gate = tmp_path / "gate"
    request = p._read_json(gate / "REQUEST.json")
    prefix = "当前任务：affected_chapter_revision\n"
    delimiter = "\n\n【本轮交付】"
    user = request["messages"][1]["content"]
    body, suffix = user.split(delimiter, 1)
    reordered = json.dumps(json.loads(body[len(prefix):]), ensure_ascii=False,
                           sort_keys=True, separators=(",", ":"))
    request["messages"][1]["content"] = prefix + reordered + delimiter + suffix
    request["messages_sha256"] = p._authority_digest(request["messages"])
    response = p._read_json(gate / "RESPONSE.json")
    response["request_sha256"] = p._authority_digest(request)
    p._atomic_json(gate / "REQUEST.json", request)
    p._atomic_json(gate / "RESPONSE.json", response)
    p._atomic_json(manifest, {
        "schema": "optomind.owner_candidate_recovery.v1",
        "candidates": [{
            "chapter_id": "CH02", "gate_path": str(gate),
            "request_sha256": hashlib.sha256((gate / "REQUEST.json").read_bytes()).hexdigest(),
            "response_sha256": hashlib.sha256((gate / "RESPONSE.json").read_bytes()).hexdigest(),
        }],
    })
    imported = p._saved_owner_candidate(manifest, payload, chapter_id="CH02", planner=planner)
    assert imported["candidate_import"]["message_serialization_difference"] == "json_payload_serialization_only"


def test_owner_candidate_changed_messages_fail_closed(tmp_path):
    payload, planner, manifest = saved_owner_pair(tmp_path)
    payload["topic_id"] = "changed"
    with pytest.raises(p.ProgressivePlanError, match="owner_candidate_messages_mismatch"):
        p._saved_owner_candidate(manifest, payload, chapter_id="CH02", planner=planner)


def test_owner_candidate_manifest_can_leave_other_chapters_unlisted(tmp_path):
    payload, planner, manifest = saved_owner_pair(tmp_path)
    assert p._saved_owner_candidate(manifest, payload, chapter_id="CH03", planner=planner) is None


@pytest.mark.parametrize("kwargs", [{"complete": False}, {"finish_reason": "length"}])
def test_owner_candidate_failed_transport_is_rejected(tmp_path, kwargs):
    payload, planner, _ = saved_owner_pair(tmp_path, **kwargs)
    manifest = tmp_path / "manifest.json"
    # Rebuild the manifest hashes after replacing the saved response.
    gate = tmp_path / "gate"
    response = p._read_json(gate / "RESPONSE.json")
    result = dict(response["result"], **kwargs)
    response["result"] = result
    response["result_sha256"] = p._authority_digest(result)
    p._atomic_json(gate / "RESPONSE.json", response)
    p._atomic_json(manifest, {
        "schema": "optomind.owner_candidate_recovery.v1",
        "candidates": [{
            "chapter_id": "CH02", "gate_path": str(gate),
            "request_sha256": hashlib.sha256((gate / "REQUEST.json").read_bytes()).hexdigest(),
            "response_sha256": hashlib.sha256((gate / "RESPONSE.json").read_bytes()).hexdigest(),
        }],
    })
    with pytest.raises(p.ProgressivePlanError, match="provisional_candidate_response_incomplete"):
        p._saved_owner_candidate(manifest, payload, chapter_id="CH02", planner=planner)
