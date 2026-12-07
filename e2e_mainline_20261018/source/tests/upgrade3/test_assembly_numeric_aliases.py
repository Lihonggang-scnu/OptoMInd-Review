"""Validated unit-local numeric citation aliases for offline assembly."""

import json
import hashlib
from pathlib import Path
import pytest

from scripts.upgrade3 import full_review_draft as assembly


def catalog():
    return {
        "P0157": {
            "paper_id": "paper-157",
            "doi": "10.1038/s41467-023-42381-5",
            "title": "Canonical 157",
        },
        "P0206": {
            "paper_id": "paper-206",
            "doi": "10.1088/2040-8986/ad5d03",
            "title": "Canonical 206",
        },
    }


def packet(unit="CH03:CH03_U04", mapping=None, identities=None, observed=None):
    if mapping is None:
        mapping = {"157": "P0157", "0157": "P0157"}
    if identities is None:
        identities = {
            "P0157": {
                "paper_id": "paper-157",
                "doi": "10.1038/s41467-023-42381-5",
                "title": "Canonical 157",
            },
        }
    if observed is None:
        observed = ["P157"]
    return {
        "unit": unit,
        "mapping": mapping,
        "origin": "generated_local_aliases",
        "identities": identities,
        "observed_handles": observed,
        "source_path": "UNIT_PACK.json",
        "source_sha256": "pack-sha",
    }


def test_validated_padding_alias_reaches_numbering_and_references():
    identity = assembly.IdentityIndex([catalog()], alias_packets=[packet()])
    assert identity.reference_key("P157") == "P0157"
    assert assembly.scan_citations("正文 [P157]", identity) == (["P0157"], [])
    numeric = assembly.replace_citations_numbered("正文 [P157]", identity, {"P0157": 7})
    assert numeric == "正文 [7]"
    reference = identity.reference("P0157", 7, ["P157"])
    assert reference["handles"] == ["P0157", "P157"]
    assert reference["alias_provenance"][0]["canonical_handle"] == "P0157"


def test_conflicting_padded_map_fails_closed():
    identity = assembly.IdentityIndex([catalog()], alias_packets=[packet(
        mapping={"157": "P0157", "0157": "P0206"},
        identities={"P0157": catalog()["P0157"], "P0206": catalog()["P0206"]},
    )])
    assert identity.reference_key("P157") is None
    assert any(item["code"] == "numeric_alias_map_conflict" for item in identity.alias_conflicts)


def test_existing_namespace_wins_over_numeric_alias_conflict():
    entries = {**catalog(), "P157": {"paper_id": "different", "doi": "10.9999/other"}}
    identity = assembly.IdentityIndex([entries], alias_packets=[packet()])
    assert identity.reference_key("P157") == "P157"
    assert any(item["code"] == "numeric_alias_declared_alias_conflict"
               for item in identity.alias_conflicts)


def test_missing_stable_identity_fails_closed():
    entries = {"P0157": {"title": "Canonical 157"}}
    identity = assembly.IdentityIndex([entries], alias_packets=[packet(
        identities={"P0157": {"title": "Canonical 157"}},
    )])
    assert identity.reference_key("P157") is None
    assert any(item["code"] == "numeric_alias_identity_missing"
               for item in identity.alias_conflicts)


def test_existing_doi_union_controls_alias_canonical():
    entries = {
        "P0999": {
            "paper_id": "paper-157",
            "doi": "10.1038/s41467-023-42381-5",
            "title": "Earlier catalog handle",
        },
        "P0157": catalog()["P0157"],
    }
    identity = assembly.IdentityIndex([entries], alias_packets=[packet()])
    assert identity.reference_key("P0157") == "P0999"
    assert identity.reference_key("P157") == "P0999"
    record = identity.alias_provenance["P157"][0]
    assert record["mapped_handle"] == "P0157"
    assert record["canonical_handle"] == "P0999"


def test_forged_result_alias_does_not_clear_unknown():
    result = {
        "unknown_citations": ["P157"],
        "resolved_identity_aliases": [{
            "raw_handle": "P157",
            "canonical_handle": "P0157",
        }],
    }
    assert assembly._unresolved_citation_problems(result)
    assert "citation_problems:1" in assembly._unit_pending_problem(result)


def test_missing_scoped_identity_fails_closed():
    identity = assembly.IdentityIndex([catalog()], alias_packets=[packet(identities={})])
    assert identity.reference_key("P157") is None
    assert any(item["code"] == "numeric_alias_identity_missing"
               for item in identity.alias_conflicts)


def test_unit_pack_map_is_loaded_without_mutating_author_files(tmp_path: Path):
    unit_root = tmp_path / "units" / "CH03" / "CH03_U04" / "stage"
    attempt = unit_root / "attempt_001"
    attempt.mkdir(parents=True)
    body = "正文 [P157]"
    body_path = attempt / "UNIT_BODY.md"
    body_path.write_text(body, encoding="utf-8")
    pack = {
        "chapter_id": "CH03",
        "unit_id": "CH03_U04",
        "citation_number_map_origin": "generated_local_aliases",
        "citation_number_map": {"157": "P0157", "0157": "P0157"},
        "sources": [{"source_handle": "P0157", **catalog()["P0157"]}],
    }
    (unit_root / "UNIT_PACK.json").write_text(json.dumps(pack), encoding="utf-8")
    result_path = attempt / "UNIT_RESULT.json"
    result_path.write_text(json.dumps({
        "chapter_id": "CH03", "unit_id": "CH03_U04", "mode": "run",
        "complete": True, "body_path": str(body_path), "body_markdown": body,
        "unknown_citations": ["P157"], "citation_problems": [{
            "code": "citation_not_in_unit_sources", "handle": "P157",
        }],
    }), encoding="utf-8")
    arrangement_path = tmp_path / "arrangement.json"
    arrangement_path.write_text(json.dumps({"chapter_id": "CH03", "units": []}), encoding="utf-8")
    job = assembly.Job("CH03", "CH03_U04", arrangement_path, unit_root, None)
    before = result_path.read_bytes(), body_path.read_bytes()
    document = assembly.load_unit_document(job, result_path, {"units": []})
    identity = assembly.IdentityIndex([catalog()], alias_packets=[document.citation_alias_packet])
    assert identity.reference_key("P157") == "P0157"
    assert assembly._unit_pending_problem(
        document.result, {"P157": "P0157"}
    ) == ""
    assert (result_path.read_bytes(), body_path.read_bytes()) == before


def test_unrelated_ancestor_sidecar_is_not_loaded(tmp_path: Path):
    unit_root = tmp_path / "units" / "CH03" / "CH03_U04" / "stage"
    attempt = unit_root / "attempt_001"
    attempt.mkdir(parents=True)
    body_path = attempt / "UNIT_BODY.md"
    body_path.write_text("正文 [P157]", encoding="utf-8")
    result_path = attempt / "UNIT_RESULT.json"
    result_path.write_text(json.dumps({
        "chapter_id": "CH03", "unit_id": "CH03_U04", "complete": True,
        "body_path": str(body_path), "unknown_citations": ["P157"],
    }), encoding="utf-8")
    (tmp_path / "UNIT_PACK.json").write_text(json.dumps({
        "chapter_id": "CH03", "unit_id": "CH03_U04",
        "citation_number_map_origin": "generated_local_aliases",
        "citation_number_map": {"157": "P0157"},
        "sources": [{"source_handle": "P0157", **catalog()["P0157"]}],
    }), encoding="utf-8")
    job = assembly.Job("CH03", "CH03_U04", tmp_path / "arrangement.json", unit_root, None)
    document = assembly.load_unit_document(job, result_path, {"units": []})
    assert document.citation_alias_packet is None


def test_pack_and_input_identity_conflict_fails_closed(tmp_path: Path):
    unit_root = tmp_path / "units" / "CH03" / "CH03_U04" / "stage"
    attempt = unit_root / "attempt_001"
    attempt.mkdir(parents=True)
    body_path = attempt / "UNIT_BODY.md"
    body_path.write_text("正文 [P157]", encoding="utf-8")
    payload = {
        "chapter_id": "CH03", "unit_id": "CH03_U04",
        "citation_number_map_origin": "generated_local_aliases",
        "citation_number_map": {"157": "P0157"},
        "sources": [{"source_handle": "P0157", **catalog()["P0157"]}],
    }
    (unit_root / "UNIT_PACK.json").write_text(json.dumps(payload), encoding="utf-8")
    conflict = dict(payload)
    conflict["sources"] = [{
        "source_handle": "P0157", "paper_id": "different-paper",
        "doi": "10.9999/conflict",
    }]
    (unit_root / "UNIT_INPUT.json").write_text(json.dumps(conflict), encoding="utf-8")
    result_path = attempt / "UNIT_RESULT.json"
    result_path.write_text(json.dumps({
        "chapter_id": "CH03", "unit_id": "CH03_U04", "complete": True,
        "body_path": str(body_path), "unknown_citations": ["P157"],
    }), encoding="utf-8")
    job = assembly.Job("CH03", "CH03_U04", tmp_path / "arrangement.json", unit_root, None)
    document = assembly.load_unit_document(job, result_path, {"units": []})
    identity = assembly.IdentityIndex([catalog()], alias_packets=[document.citation_alias_packet])
    assert identity.reference_key("P157") is None
    assert any(item["code"] == "citation_map_sidecar_identity_conflict"
               for item in identity.alias_conflicts)


@pytest.mark.parametrize("damage", [None, "hash", "outside_attempt", "body", "chapter"])
def test_quality_derivative_uses_only_sealed_same_attempt_provenance(tmp_path: Path, damage):
    stage = tmp_path / "CH03" / "CH03_U04" / "stage"
    attempt = stage / "attempt_001"
    derived = attempt / "quality" / "key" / "assembly_derivative"
    derived.mkdir(parents=True)
    digest = lambda value: hashlib.sha256(json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()
    save = lambda path, value: path.write_text(json.dumps(value), encoding="utf-8")
    body = "正文 [P157]"
    original = {"chapter_id": "CH03", "unit_id": "CH03_U04", "body_markdown": body,
                "complete": True, "body_path": "UNIT_BODY.md", "unknown_citations": ["P157"]}
    origin_path = attempt / "UNIT_RESULT.json"
    save(origin_path, original)
    (attempt / "UNIT_BODY.md").write_text(body, encoding="utf-8")
    body_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
    save(attempt / "RESULT_SEAL.json", {"sha256": digest(original), "body_file_sha256": body_hash})
    save(stage / "UNIT_PACK.json", {
        "chapter_id": "CH03", "unit_id": "CH03_U04",
        "citation_number_map": {"157": "P0157"},
        "citation_number_map_origin": "generated_local_aliases",
        "sources": [{"source_handle": "P0157", **catalog()["P0157"]}],
    })
    derivative = {**original, "generation_kind": "quality_derivative",
                  "original_writer_result": str(origin_path),
                  "original_writer_result_sha256": digest(original)}
    if damage == "hash":
        derivative["original_writer_result_sha256"] = "0" * 64
    if damage == "outside_attempt":
        outside = tmp_path / "other" / "UNIT_RESULT.json"
        outside.parent.mkdir()
        save(outside, original)
        derivative["original_writer_result"] = str(outside)
    if damage == "chapter":
        derivative["chapter_id"] = "CH99"
    save(derived / "UNIT_RESULT.json", derivative)
    (derived / "UNIT_BODY.md").write_text(body, encoding="utf-8")
    save(derived / "RESULT_SEAL.json", {"sha256": digest(derivative), "body_file_sha256": body_hash})
    if damage == "body":
        (attempt / "UNIT_BODY.md").write_text("tampered", encoding="utf-8")
    job = assembly.Job("CH03", "CH03_U04", tmp_path / "arrangement.json", stage, None)
    packet = assembly._load_unit_citation_alias_packet(derived / "UNIT_RESULT.json", job)
    assert packet is not None
    packet["observed_handles"] = ["P157"]
    identity = assembly.IdentityIndex([catalog()], alias_packets=[packet])
    if damage is None:
        assert identity.reference_key("P157") == "P0157"
        assert identity.alias_provenance["P157"][0]["derivative_provenance"]["same_attempt_ancestor"]
    else:
        assert identity.reference_key("P157") is None
        assert identity.alias_conflicts[0]["code"] == "derivative_citation_provenance_invalid"
