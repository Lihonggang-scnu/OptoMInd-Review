import hashlib
import json

import pytest

from optomind_research.runtime.upgrade3 import directed_reading as dr
from optomind_research.runtime.upgrade3.directed_claim_recovery import recover_unpaid_directed_claims
from optomind_research.runtime.upgrade3.progressive_review_plan import _directed_task_signature
from test_directed_reading_adapter_contract import fixture, task


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def setup_recovery(tmp_path):
    store = dr.DirectedReadingStore(tmp_path / "store.sqlite")
    store.ensure_review("review", "binding")
    with store._connect() as db:
        for tid in ("one", "two"):
            db.execute("INSERT INTO directed_tasks VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (tid, "review", "paper-" + tid, "task-hash", "[]", "[]", "[]", "source-hash", "running", 1, 1))
    binding = tmp_path / "binding.json"
    binding_sha = write(binding, {"source": "test"})
    owner = {"pid": 123, "started_at": "2026-10-17T07:41:14+00:00", "binding": str(binding),
             "binding_sha256": binding_sha, "source_commit": "commit", "argv": [str(binding)]}
    owner_path = tmp_path / "owner.json"
    owner_sha = write(owner_path, owner)
    findings, claims = [], []
    for tid in ("one", "two"):
        gate = tmp_path / "gates" / tid
        call = f"directed-reading:review:{tid}:attempt-01:hash"
        request_sha = write(gate / "REQUEST.json", {"call_id": call, "stage": "planning-transport:directed_reading",
                            "profile": {"binding_sha256": binding_sha, "source_commit": "commit"}})
        proof = {"gate": str(gate), "call_id": call, "request_sha256": request_sha,
                 "original_binding_sha256": binding_sha, "original_source_commit": "commit"}
        findings.append(proof)
        claims.append({**proof, "task_id": tid, "task_hash": "task-hash", "source_hash": "source-hash", "canonical_paper_id": "paper-" + tid, "claim_updated_at": 1})
    attestation = tmp_path / "attestation.json"
    attestation_sha = write(attestation, {"findings": findings})
    manifest = tmp_path / "manifest.json"
    write(manifest, {"schema": "directed.unpaid_claim_recovery.v1", "review_id": "review",
          "owner_record": str(owner_path), "owner_record_sha256": owner_sha,
          "attestation": str(attestation), "attestation_sha256": attestation_sha, "claims": claims})
    kwargs = dict(database_path=store.path, review_id="review", manifest_path=manifest,
                  receipt_dir=tmp_path / "receipts", process_inspector=lambda pid: None)
    return store, kwargs, owner


def test_release_and_terminal_receipt_do_not_release_new_owner(tmp_path):
    store, kwargs, _ = setup_recovery(tmp_path)
    original = store.task("one")
    receipt = recover_unpaid_directed_claims(**kwargs)
    assert receipt["status"] == "applied"
    after = store.task("one")
    assert {k: v for k, v in original.items() if k not in {"status", "updated_at"}} == {k: v for k, v in after.items() if k not in {"status", "updated_at"}}
    assert after["status"] == "pending"
    with store._connect() as db:
        db.execute("UPDATE directed_tasks SET status='running' WHERE task_id='one'")
    recover_unpaid_directed_claims(**kwargs)
    assert store.task("one")["status"] == "running"


@pytest.mark.parametrize("marker", ["REQUEST_DECISION.json", "INVOCATION.json", "RESPONSE.json", "INVOCATION_ERROR.json"])
def test_any_paid_or_approved_evidence_blocks_entire_set(tmp_path, marker):
    store, kwargs, _ = setup_recovery(tmp_path)
    write(tmp_path / "gates" / "two" / marker, {})
    with pytest.raises(dr.AdmissionError, match="gate_not_undispatched"):
        recover_unpaid_directed_claims(**kwargs)
    assert store.task("one")["status"] == "running"


def test_owner_identity_and_reused_pid(tmp_path):
    store, kwargs, owner = setup_recovery(tmp_path)
    kwargs["process_inspector"] = lambda pid: {"command_line": str(owner["binding"]), "started_at": owner["started_at"]}
    with pytest.raises(dr.AdmissionError, match="owner_still_running"):
        recover_unpaid_directed_claims(**kwargs)
    assert store.task("one")["status"] == "running"
    kwargs["process_inspector"] = lambda pid: {"command_line": "unrelated-program", "started_at": "2026-10-17T08:00:00+00:00"}
    assert recover_unpaid_directed_claims(**kwargs)["owner_check"]["identity"] == "reused_pid"


def test_changed_claim_version_blocks_release(tmp_path):
    store, kwargs, _ = setup_recovery(tmp_path)
    with store._connect() as db:
        db.execute("UPDATE directed_tasks SET updated_at=2 WHERE task_id='two'")
    with pytest.raises(dr.AdmissionError, match="claim_version_changed"):
        recover_unpaid_directed_claims(**kwargs)
    assert store.task("one")["status"] == "running"
    with pytest.raises(dr.AdmissionError, match="claim_version_changed"):
        store.release_task("two", expected_updated_at=1)


def test_interrupted_release_uses_native_event_and_never_releases_reclaimed_task(tmp_path, monkeypatch):
    store, kwargs, _ = setup_recovery(tmp_path)
    native = dr.DirectedReadingStore.release_task
    def interrupted(self, task_id, **options):
        native(self, task_id, **options)
        raise RuntimeError("simulated process interruption after release")
    monkeypatch.setattr(dr.DirectedReadingStore, "release_task", interrupted)
    with pytest.raises(RuntimeError):
        recover_unpaid_directed_claims(**kwargs)
    with store._connect() as db:
        db.execute("UPDATE directed_tasks SET status='running' WHERE task_id='one'")
    monkeypatch.setattr(dr.DirectedReadingStore, "release_task", native)
    recover_unpaid_directed_claims(**kwargs)
    assert store.task("one")["status"] == "running"
    assert store.task("two")["status"] == "pending"


def test_failed_and_unavailable_rows_retain_original_batch_identity(tmp_path, monkeypatch):
    runner, context, calls, _ = fixture(tmp_path, monkeypatch, [])
    original = task()
    def denied(**kwargs):
        raise dr.AdmissionError("running_elsewhere")
    monkeypatch.setattr(dr, "run_directed_reading", denied)
    missing = {**original, "paper_id": "absent"}
    rows = {row["paper_id"]: row for row in runner([original, missing], **context)["results"]}
    assert rows["paper-1"]["reason"] == "running_elsewhere"
    assert rows["paper-1"]["error"] == "AdmissionError"
    assert rows["paper-1"]["task_signature"] == _directed_task_signature(original)
    assert rows["absent"]["task_signature"] == _directed_task_signature(missing)
    assert rows["absent"]["status"] == "unavailable"
    assert calls == []
