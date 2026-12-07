"""Bounded, offline controls for multi-envelope author transport recovery."""

import json

import pytest

from optomind_research.runtime.upgrade3 import review_unit_writer as writer


class Replay:
    """A local response replay; it cannot make a provider call."""

    def __init__(self, response):
        self.response = response
        self.calls = 0

    def __call__(self, messages, **kwargs):
        self.calls += 1
        return self.response


def view():
    materials = [
        {"source_handle": "P0001", "title": "First source"},
        {"source_handle": "P0002", "title": "Second source"},
    ]
    return writer.UnitWritingView(
        chapter_id="CH",
        unit_id="U",
        focus="A bounded comparison",
        unit_index=1,
        unit_count=1,
        sibling_units=[],
        chapter_frame={},
        other_chapters=[],
        paragraph_tasks=[{
            "paragraph_id": "P1",
            "point": "Compare the supplied evidence",
            "development": "Keep source identity explicit",
            "source_uses": [
                {"source_handle": "P0001", "role": "case", "use": "context"},
                {"source_handle": "P0002", "role": "comparison", "use": "contrast"},
            ],
        }],
        table_tasks=[],
        materials=materials,
        sources={item["source_handle"]: item for item in materials},
    )


def envelope(body, **extra):
    value = {"body_markdown": body, "issues": []}
    value.update(extra)
    return value


def fenced(value, marker="```"):
    return marker + "json\n" + json.dumps(value, ensure_ascii=False, indent=2) + "\n" + marker


def response(content):
    return {"content": content, "complete": True, "finish_reason": "stop", "usage": {}}


def test_final_complete_envelope_is_selected_and_persisted_as_provenance(tmp_path):
    first = envelope("Initial finding [P0001].")
    final = envelope("Initial finding [P0001].\n\nExpanded comparison [P0002].")
    replay = Replay(response(fenced(first) + "\n\nRevision note.\n\n" + fenced(final)))

    result = writer.run_unit_writing(
        view(), client=replay, model="offline-synthetic", output_tokens=128, thinking=False,
    )

    assert replay.calls == 1
    assert result["body_markdown"] == final["body_markdown"]
    assert result["issues"] == []
    recovery = [item for item in result["output_normalization"]
                if item.get("code") == "author_multi_envelope_recovered"]
    assert len(recovery) == 1
    assert recovery[0]["candidate_count"] == 2
    assert recovery[0]["selected_index"] == 1
    assert recovery[0]["prior_source_handles"] == ["P0001"]
    assert recovery[0]["selected_source_handles"] == ["P0001", "P0002"]

    report = writer.write_unit_output(
        view(), result["body_markdown"], tmp_path,
        model="offline-synthetic", language="en", mode="run",
        used_messages=result["messages"], estimate={},
        finish_reason=result["finish_reason"], complete=result["complete"],
        issues=result["issues"], citation_diagnostics=result,
    )
    saved = json.loads((tmp_path / "UNIT_RESULT.json").read_text(encoding="utf-8"))
    assert report["body_markdown"] == final["body_markdown"]
    assert any(item.get("code") == "author_multi_envelope_recovered"
               for item in saved["output_normalization"])
    assert saved["issues"] == []


def test_single_json_envelope_and_plain_markdown_remain_unchanged():
    single = envelope("One envelope [P0001].")
    single_result = writer.run_unit_writing(
        view(), client=Replay(response(fenced(single))),
        model="offline-synthetic", output_tokens=128, thinking=False,
    )
    assert single_result["body_markdown"] == single["body_markdown"]
    assert not any(item.get("code") == "author_multi_envelope_recovered"
                   for item in single_result["output_normalization"])

    plain = "Plain Markdown [P0001]."
    plain_result = writer.run_unit_writing(
        view(), client=Replay(response(plain)),
        model="offline-synthetic", output_tokens=128, thinking=False,
    )
    assert plain_result["body_markdown"] == plain
    assert plain_result["output_normalization"] == []


@pytest.mark.parametrize("content", [
    lambda first, final: fenced(first) + "\n\n" + fenced(final) + "\ntrailing prose",
    lambda first, final: fenced(first) + "\n\n```json\n{" +
        '"body_markdown": "unfinished", "issues": []}',
])
def test_trailing_or_unclosed_revision_fails_closed(content):
    first = envelope("Initial finding [P0001].")
    final = envelope("Expanded finding [P0001] with more detail.")
    with pytest.raises(writer.UnitWritingError, match="ambiguous_multi_author_json_envelope"):
        writer.run_unit_writing(
            view(), client=Replay(response(content(first, final))),
            model="offline-synthetic", output_tokens=128, thinking=False,
        )


def test_lost_prior_handle_or_shorter_final_fails_closed():
    first = envelope("Initial finding [P0001] and comparison [P0002].")
    lost_handle = envelope("Expanded discussion [P0001] omits the earlier comparison source.")
    with pytest.raises(writer.UnitWritingError, match="ambiguous_multi_author_json_envelope"):
        writer.run_unit_writing(
            view(), client=Replay(response(fenced(first) + "\n\n" + fenced(lost_handle))),
            model="offline-synthetic", output_tokens=128, thinking=False,
        )

    shorter = envelope("Short [P0001].")
    with pytest.raises(writer.UnitWritingError, match="ambiguous_multi_author_json_envelope"):
        writer.run_unit_writing(
            view(), client=Replay(response(fenced(first) + "\n\n" + fenced(shorter))),
            model="offline-synthetic", output_tokens=128, thinking=False,
        )


def test_non_author_or_ambiguous_envelopes_are_not_recovered():
    first = envelope("Initial finding [P0001].")
    completion = envelope("Expanded finding [P0001].", status="appended")
    with pytest.raises(writer.UnitWritingError, match="ambiguous_multi_author_json_envelope"):
        writer.run_unit_writing(
            view(), client=Replay(response(fenced(first) + "\n\n" + fenced(completion))),
            model="offline-synthetic", output_tokens=128, thinking=False,
        )

    bad_issues = {"body_markdown": "Expanded finding [P0001].", "issues": "not-a-list"}
    with pytest.raises(writer.UnitWritingError, match="ambiguous_multi_author_json_envelope"):
        writer.run_unit_writing(
            view(), client=Replay(response(fenced(first) + "\n\n" + fenced(bad_issues))),
            model="offline-synthetic", output_tokens=128, thinking=False,
        )
