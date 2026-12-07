"""Readiness must reject repeated titles without imposing text-length rules."""
from types import SimpleNamespace

import pytest

from optomind_research.runtime.upgrade3 import paper_reading_batch as batch


@pytest.mark.parametrize("texts,expected", [
    (["Roadmap on Electromagnetic Metamaterials", " roadmap  on electromagnetic metamaterials. ", "ROADMAP ON ELECTROMAGNETIC METAMATERIALS"], "insufficient_material"),
    (["Roadmap on Electromagnetic Metamaterials", "We demonstrate beam steering."], "ready"),
    (["Roadmap on Electromagnetic Metamaterials", "E = mc^2"], "ready"),
])
def test_title_only_readiness(tmp_path, monkeypatch, texts, expected):
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    plan = tmp_path / "plan.json"
    plan.write_text("{}", encoding="utf-8")
    packet = {"material_scope": "abstract_only", "paper_identity": {"title": "Roadmap on Electromagnetic Metamaterials"},
              "observations": [{"text": text} for text in texts]}
    monkeypatch.setattr(batch, "PreparedSnapshotProvider", lambda path: SimpleNamespace(
        load=lambda: SimpleNamespace(build_reading_packet=lambda: packet)))
    assert batch._snapshot_material_state({"snapshot_dir": str(snapshot), "plan_path": str(plan)}) == expected
