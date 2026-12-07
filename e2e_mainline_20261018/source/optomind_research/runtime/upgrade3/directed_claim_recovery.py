"""Explicit recovery of evidence-bound, undispatched directed-reading claims.

This changes claim state only. It never imports a response, changes a task's
scientific contract, releases budget reservations, or invokes a model.
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import subprocess
from typing import Any, Callable, Mapping

from .directed_reading import AdmissionError, DirectedReadingStore, _atomic_json


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _inspect_process(pid: int) -> Mapping[str, Any] | None:
    # Read-only OS metadata; never signal a PID (which may have been reused).
    if os.name != "nt":
        raise AdmissionError("directed_recovery_process_inspection_unavailable")
    script = (f"$p=Get-CimInstance Win32_Process -Filter 'ProcessId = {int(pid)}'; "
              "if($p){@{command_line=$p.CommandLine;started_at=$p.CreationDate.ToUniversalTime().ToString('o')}|ConvertTo-Json -Compress}")
    result = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                            capture_output=True, text=True, check=True, timeout=30)
    return json.loads(result.stdout) if result.stdout.strip() else None


def _old_owner_exited(owner: Mapping[str, Any], inspect: Callable) -> dict[str, Any]:
    current = inspect(int(owner["pid"]))
    if current is None:
        return {"pid": owner["pid"], "identity": "absent"}
    command = str(current.get("command_line") or "").casefold().replace("/", "\\")
    binding = str(owner["binding"]).casefold().replace("/", "\\")
    if not command or not current.get("started_at"):
        raise AdmissionError("directed_recovery_process_identity_unavailable")
    original_start = datetime.fromisoformat(str(owner["started_at"]).replace("Z", "+00:00"))
    current_start = datetime.fromisoformat(str(current["started_at"]).replace("Z", "+00:00"))
    # Launcher timestamps can slightly follow process creation. A different
    # binding or a genuinely newer creation time identifies a reused PID.
    if binding in command and abs((current_start - original_start).total_seconds()) <= 30:
        raise AdmissionError("directed_recovery_owner_still_running")
    if binding in command and current_start <= original_start:
        raise AdmissionError("directed_recovery_owner_identity_ambiguous")
    return {"pid": owner["pid"], "identity": "reused_pid", "current_started_at": current["started_at"]}


def recover_unpaid_directed_claims(
    database_path: str | Path, *, review_id: str, manifest_path: str | Path,
    receipt_dir: str | Path, process_inspector: Callable = _inspect_process,
) -> dict[str, Any]:
    """Validate the complete explicit set before using native release_task.

    A completed receipt is terminal, even if a task has since been claimed by
    another run. Per-task intent plus native task_released events recover an
    interruption between the release and its receipt update.
    """
    manifest_path = Path(manifest_path).resolve()
    digest = _sha(manifest_path)
    receipt_path = Path(receipt_dir) / f"{digest}.json"
    receipt = _read(receipt_path) if receipt_path.is_file() else {
        "schema": "directed.unpaid_claim_recovery.receipt.v1", "manifest_sha256": digest,
        "review_id": review_id, "database_path": str(Path(database_path).resolve()), "tasks": {},
    }
    if receipt.get("review_id") != review_id or receipt.get("database_path") != str(Path(database_path).resolve()):
        raise AdmissionError("directed_recovery_receipt_binding_mismatch")
    if receipt.get("status") == "applied":
        return receipt
    manifest = _read(manifest_path)
    if manifest.get("schema") != "directed.unpaid_claim_recovery.v1" or manifest.get("review_id") != review_id:
        raise AdmissionError("directed_recovery_manifest_invalid")
    owner_path, attestation_path = Path(manifest["owner_record"]), Path(manifest["attestation"])
    if _sha(owner_path) != manifest["owner_record_sha256"] or _sha(attestation_path) != manifest["attestation_sha256"]:
        raise AdmissionError("directed_recovery_evidence_hash_mismatch")
    owner = _read(owner_path)
    if _sha(Path(owner["binding"])) != owner["binding_sha256"]:
        raise AdmissionError("directed_recovery_owner_binding_mismatch")
    if str(owner["binding"]) not in owner.get("argv", []):
        raise AdmissionError("directed_recovery_owner_argv_mismatch")
    owner_status = _old_owner_exited(owner, process_inspector)
    findings = {row["call_id"]: row for row in _read(attestation_path)["findings"]}
    claims = manifest.get("claims")
    if not isinstance(claims, list) or not claims or len({row["task_id"] for row in claims}) != len(claims):
        raise AdmissionError("directed_recovery_claims_invalid")
    store = DirectedReadingStore(database_path)
    forbidden = ("REQUEST_DECISION.json", "INVOCATION.json", "RESPONSE.json", "INVOCATION_ERROR.json")
    for row in claims:
        task_id = row["task_id"]
        task = store.task(task_id)
        if not task or any(task.get(key) != row.get(key) for key in ("task_hash", "source_hash", "canonical_paper_id")) or task["review_id"] != review_id:
            raise AdmissionError("directed_recovery_task_contract_mismatch")
        gate = Path(row["gate"])
        proof = findings.get(row["call_id"], {})
        if any(proof.get(key) != row.get(key) for key in ("gate", "call_id", "request_sha256")):
            raise AdmissionError("directed_recovery_attestation_mismatch")
        if any((gate / name).exists() for name in forbidden) or _sha(gate / "REQUEST.json") != row["request_sha256"]:
            raise AdmissionError("directed_recovery_gate_not_undispatched")
        request = _read(gate / "REQUEST.json")
        profile = request.get("profile", {})
        if (request.get("call_id") != row["call_id"] or not row["call_id"].startswith(f"directed-reading:{review_id}:{task_id}:attempt-")
            or request.get("stage") != "planning-transport:directed_reading"
            or profile.get("binding_sha256") != owner["binding_sha256"]
            or profile.get("source_commit") != owner["source_commit"]
            or proof.get("original_binding_sha256") != owner["binding_sha256"]
            or proof.get("original_source_commit") != owner["source_commit"]):
            raise AdmissionError("directed_recovery_request_owner_mismatch")
        progress = receipt["tasks"].get(task_id)
        if not progress and task["status"] != "running":
            raise AdmissionError("directed_recovery_task_not_running")
        if progress and progress.get("status") != "released":
            with store._connect() as db:
                events = db.execute("SELECT payload_json FROM directed_events WHERE event_id>? AND event_type='task_released' AND review_id=?", (progress["before_event_id"], review_id)).fetchall()
            if any(json.loads(event[0]).get("task_id") == task_id for event in events):
                progress["status"] = "released"
            elif task["status"] != "running":
                raise AdmissionError("directed_recovery_interrupted_state_ambiguous")
        if (not progress or progress.get("status") != "released") and task["updated_at"] != row.get("claim_updated_at"):
            raise AdmissionError("directed_recovery_claim_version_changed")
    receipt["owner_check"] = owner_status
    for row in claims:
        task_id = row["task_id"]
        if receipt["tasks"].get(task_id, {}).get("status") == "released":
            continue
        if task_id not in receipt["tasks"]:
            with store._connect() as db:
                before = db.execute("SELECT COALESCE(MAX(event_id),0) FROM directed_events").fetchone()[0]
            receipt["tasks"][task_id] = {"status": "release_started", "before_event_id": before}
        _atomic_json(receipt_path, receipt)
        store.release_task(task_id, expected_updated_at=row["claim_updated_at"])
        receipt["tasks"][task_id]["status"] = "released"
        _atomic_json(receipt_path, receipt)
    receipt["status"] = "applied"
    _atomic_json(receipt_path, receipt)
    return receipt
