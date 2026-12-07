"""Offline optional upstream-assessment handoff; no active source is edited."""
import hashlib
import importlib.util
import sys
from pathlib import Path

import pytest

from test_docling_native_bridge import _fixture
from optomind_research.runtime.upgrade3.docling_adapter import DoclingCliAdapter
from optomind_research.runtime.upgrade3.material_acquisition import MaterialAcquirer as ActiveAcquirer
from optomind_research.runtime.upgrade3 import material_acquisition as CANDIDATE


RECORD = {"canonical_paper_id": "assessment-fixture", "title": "Native source fixture", "doi": "10.1234/fixture"}
ASSESSMENT = {"provisional_depth": "structured_partial", "identity_basis": "missing_source_identity",
              "identity_check": {"status": "input_attributed"}, "identity_verified": False,
              "known_gaps": [{"kind": "identity", "status": "partial", "reason": "independent source title unavailable"}]}


def _acquirer(tmp_path, monkeypatch):
    monkeypatch.setattr(CANDIDATE.MaterialAcquirer, "_load_default_providers", lambda self: None)
    data, _, _, config = _fixture(tmp_path)
    acquirer = CANDIDATE.MaterialAcquirer(tmp_path / "snapshots", providers={"grobid": None, "docling": DoclingCliAdapter(config)},
        config=CANDIDATE.AcquisitionConfig(cache_root=tmp_path / "acquisition", docling_primary=True,
            docling_enabled=True, rescue_enabled=False),
        transport=lambda *args, **kwargs: pytest.fail("No network permitted"))
    return acquirer, data


def test_same_pdf_partial_new_revision_keeps_original_and_all_body_assets(tmp_path, monkeypatch):
    acquirer, data = _acquirer(tmp_path, monkeypatch)
    original = acquirer.acquire_local(RECORD, pdf_bytes=data)
    assert original.status == "published" and original.material_depth == "fulltext"
    old_manifest = original.snapshot.root / "DOCUMENT_MANIFEST.json"
    old_bytes = old_manifest.read_bytes()
    corrected = acquirer.acquire_local(RECORD, pdf_bytes=data, source_assessment=ASSESSMENT)
    assert corrected.status == "published", corrected.to_dict()
    assert corrected.material_depth == "structured_partial"
    assert corrected.snapshot.content_depth == "structured_partial"
    assert corrected.snapshot.snapshot_id != original.snapshot.snapshot_id
    assert old_manifest.read_bytes() == old_bytes
    claim = corrected.snapshot.manifest["producer_fulltext_claim"]
    assert claim["claimed"] is False
    assert claim["identity_basis"] == "missing_source_identity"
    assert claim["source_assessment"] == ASSESSMENT
    assert ASSESSMENT["known_gaps"][0] in corrected.snapshot.manifest["known_gaps"]
    assert sorted(a["type"] for a in corrected.snapshot.assets) == sorted(a["type"] for a in original.snapshot.assets)
    assert len(corrected.snapshot.assets) >= 2
    texts = [b["text_normalized"] for b in corrected.snapshot.blocks]
    assert "Recognized body text" in texts
    assert any(s["format"] == "pdf" and s["raw_sha256"] == hashlib.sha256(data).hexdigest()
               for s in corrected.snapshot.manifest["source_documents"])
    assert any(s["role"] == "pdf_primary_region_index" for s in corrected.snapshot.manifest["source_documents"])
    again = acquirer.acquire_local(RECORD, pdf_bytes=data, source_assessment=ASSESSMENT)
    assert again.snapshot.snapshot_id == corrected.snapshot.snapshot_id


def test_real_short_abstract_stays_abstract_with_assessment(tmp_path, monkeypatch):
    acquirer, _ = _acquirer(tmp_path, monkeypatch)
    result = acquirer.acquire_local({**RECORD, "abstract": "We demonstrate beam steering."}, source_assessment=ASSESSMENT)
    assert result.status == "published"
    assert result.material_depth == "abstract"
    assert result.snapshot.build_reading_packet()["material_scope"] == "abstract_only"
    assert result.snapshot.manifest["producer_fulltext_claim"]["claimed"] is False


def test_default_local_contract_and_snapshot_identity_unchanged(tmp_path, monkeypatch):
    acquirer, data = _acquirer(tmp_path, monkeypatch)
    first = acquirer.acquire_local(RECORD, pdf_bytes=data)
    second = acquirer.acquire_local(RECORD, pdf_bytes=data)
    assert first.material_depth == second.material_depth == "fulltext"
    assert first.snapshot.snapshot_id == second.snapshot.snapshot_id
    assert "source_assessment" not in first.snapshot.manifest["producer_fulltext_claim"]
    monkeypatch.setattr(ActiveAcquirer, "_load_default_providers", lambda self: None)
    active = ActiveAcquirer(acquirer.output_root, config=acquirer.config, providers=acquirer.providers,
        transport=lambda *args, **kwargs: pytest.fail("No network permitted"))
    assert active.acquire_local(RECORD, pdf_bytes=data).snapshot.snapshot_id == first.snapshot.snapshot_id


@pytest.mark.parametrize("assessment,identity_verified", [
    ({"material_depth": "fulltext", "identity_basis": "input_attributed_projection"}, False),
    ({"material_depth": "structured_partial", "identity_basis": "pdf_source_header", "identity_verified": True,
      "identity_check": {"status": "verified"}}, True),
])
def test_upstream_depth_and_identity_remain_independent(tmp_path, monkeypatch, assessment, identity_verified):
    acquirer, data = _acquirer(tmp_path, monkeypatch)
    result = acquirer.acquire_local(RECORD, pdf_bytes=data, source_assessment=assessment)
    assert result.status == "published"
    assert result.material_depth == "structured_partial"
    assert result.snapshot.manifest["producer_fulltext_claim"]["claimed"] is False
    assert result.artifacts[0].metadata["identity_verified"] is identity_verified
