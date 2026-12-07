"""Deterministic current-material adapter to the tested legacy unit writer.

No GUIDE conversion, planning model, manuscript seed, source clipping, or
previous-body context. Preview is offline. Live calls use the current writer
and its transport/budget checks; assembly is the existing production assembler.
"""
from __future__ import annotations

from collections import defaultdict, deque
from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
from typing import Any, Mapping

from . import review_unit_writer as writer
from .fullbody_contracts import (_chapter_rows, _source_records, fullbody_task_catalog,
                                 register_tool_source_identities)
from .module4.runtime import invoke_client, model_pricing, recover_qwen_stream
from .portable_paths import portable_component
from .writer_candidates import _output_lock
from .writer_candidates_contracts import CandidateError, _handles

SCHEMA = "optomind.legacy_unit_route.v1"
AUTHOR_CANDIDATE_SCHEMA = "optomind.paid_author_candidate_recovery.v1"


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode()).hexdigest()


def _read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _load_author_candidate_manifest(manifest: str | Path, full_keys: list[str]) -> dict[str, Any]:
    """Load an explicit, immutable paid-author candidate list.

    The manifest is deliberately separate from ordinary cache recovery. Every
    selected unit must be named, and each source attempt is checked against the
    current request plus one complete, byte-hashed SSE stream before any body
    result is derived. A recovered candidate is never a final assembly input.
    """
    source = Path(manifest).expanduser().resolve()
    try:
        raw_bytes = source.read_bytes()
        data = json.loads(raw_bytes.decode("utf-8-sig"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise CandidateError("legacy_author_candidate_manifest_invalid") from exc
    if not isinstance(data, Mapping) or data.get("schema") != AUTHOR_CANDIDATE_SCHEMA:
        raise CandidateError("legacy_author_candidate_manifest_schema_invalid")
    candidates = data.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise CandidateError("legacy_author_candidate_manifest_empty")
    allowed = set(full_keys)
    entries: dict[str, dict[str, Any]] = {}
    required = ("chapter_id", "unit_id", "attempt_path", "request_sha256", "transport_sha256",
                "response_sha256")
    for index, item in enumerate(candidates):
        if not isinstance(item, Mapping) or any(not isinstance(item.get(key), str) or not item[key].strip()
                                                for key in required):
            raise CandidateError(f"legacy_author_candidate_entry_invalid:{index}")
        chapter_id, unit_id = item["chapter_id"].strip(), item["unit_id"].strip()
        key = f"{chapter_id}:{unit_id}"
        if key not in allowed:
            raise CandidateError("legacy_author_candidate_unit_not_found:" + key)
        if key in entries:
            raise CandidateError("legacy_author_candidate_duplicate:" + key)
        attempt = Path(item["attempt_path"]).expanduser()
        if not attempt.is_absolute():
            attempt = (source.parent / attempt).resolve()
        else:
            attempt = attempt.resolve()
        entry = deepcopy(dict(item))
        entry["attempt_path"] = str(attempt)
        if item.get("transport_path"):
            transport = Path(item["transport_path"]).expanduser()
            if not transport.is_absolute():
                transport = (source.parent / transport).resolve()
            else:
                transport = transport.resolve()
            entry["transport_path"] = str(transport)
        entries[key] = entry
    return {"schema": AUTHOR_CANDIDATE_SCHEMA, "path": str(source),
            "sha256": _file_sha256(source), "entries": entries}


def _candidate_request(profile: Mapping[str, Any], messages: list[Mapping[str, Any]]) -> dict[str, Any]:
    return {"profile": deepcopy(dict(profile)), "messages_sha256": _hash(messages)}


def _validate_author_candidate_source(entry: Mapping[str, Any], expected_request: Mapping[str, Any]) -> tuple[dict[str, Any], Path, dict[str, Any]]:
    """Read one exact source SSE and return its complete recovered response."""
    attempt = Path(str(entry["attempt_path"])).expanduser().resolve()
    request_path = attempt / "REQUEST.json"
    if not request_path.is_file() or _file_sha256(request_path) != entry["request_sha256"]:
        raise CandidateError("legacy_author_candidate_request_hash_mismatch")
    try:
        request = _read(request_path)
    except (OSError, ValueError, TypeError) as exc:
        raise CandidateError("legacy_author_candidate_request_invalid") from exc
    if request != expected_request or entry.get("messages_sha256") not in (None, expected_request["messages_sha256"]):
        raise CandidateError("legacy_author_candidate_request_identity_mismatch")
    streams = sorted((attempt / "transport").glob("*.sse.*"))
    if entry.get("transport_path"):
        stream_path = Path(str(entry["transport_path"])).expanduser().resolve()
        if stream_path not in streams:
            raise CandidateError("legacy_author_candidate_transport_path_mismatch")
    elif len(streams) == 1:
        stream_path = streams[0]
    else:
        raise CandidateError("legacy_author_candidate_transport_ambiguous")
    if _file_sha256(stream_path) != entry["transport_sha256"]:
        raise CandidateError("legacy_author_candidate_transport_hash_mismatch")
    try:
        raw = recover_qwen_stream(stream_path)
    except Exception as exc:
        raise CandidateError("legacy_author_candidate_transport_unrecoverable") from exc
    if not isinstance(raw, Mapping) or raw.get("complete") is not True or raw.get("finish_reason") != "stop":
        raise CandidateError("legacy_author_candidate_response_incomplete")
    if not isinstance(raw.get("content"), str) or not raw["content"].strip():
        raise CandidateError("legacy_author_candidate_response_content_missing")
    returned_model = raw.get("returned_model") or raw.get("model")
    if returned_model and returned_model != expected_request["profile"]["model"]:
        raise CandidateError("legacy_author_candidate_returned_model_mismatch")
    requested_model = raw.get("requested_model")
    if requested_model and requested_model != expected_request["profile"]["model"]:
        raise CandidateError("legacy_author_candidate_requested_model_mismatch")
    if _hash(raw) != entry["response_sha256"]:
        raise CandidateError("legacy_author_candidate_response_hash_mismatch")
    return dict(raw), stream_path, request


def _candidate_result_seal(result: Mapping[str, Any], attempt: Path) -> dict[str, str]:
    body_name = str(result.get("body_path") or "UNIT_BODY.md")
    body_path = attempt / body_name
    if not body_path.is_file():
        raise CandidateError("legacy_author_candidate_body_missing")
    return {"sha256": _hash(result), "body_file_sha256": _file_sha256(body_path)}


def _recover_author_candidate(view, payload, profile, messages, attempt_stage, language, estimate,
                              entry: Mapping[str, Any], manifest_sha256: str):
    """Derive a candidate-only result from a paid source stream without a provider call."""
    expected = _candidate_request(profile, messages)
    raw, stream_path, _ = _validate_author_candidate_source(entry, expected)
    import_key = _hash({"manifest_sha256": manifest_sha256, "unit": entry["chapter_id"] + ":" + entry["unit_id"],
                        "request_sha256": entry["request_sha256"], "transport_sha256": entry["transport_sha256"]})
    target = attempt_stage / "author_candidate_recovery" / import_key
    metadata_path = target / "CANDIDATE_IMPORT.json"
    if target.exists():
        try:
            metadata = _read(metadata_path)
            result = _read(target / "UNIT_RESULT.json")
            seal = _read(target / "RESULT_SEAL.json")
        except (OSError, ValueError, TypeError) as exc:
            raise CandidateError("legacy_author_candidate_recovery_integrity_failure") from exc
        if (metadata.get("manifest_sha256") != manifest_sha256 or metadata.get("request_sha256") != entry["request_sha256"]
                or metadata.get("transport_sha256") != entry["transport_sha256"]
                or not result.get("candidate_only") or result.get("scientific_acceptance") is not False
                or seal != _candidate_result_seal(result, target)):
            raise CandidateError("legacy_author_candidate_recovery_integrity_failure")
        return target, result, metadata
    target.mkdir(parents=True, exist_ok=False)
    _write(target / "REQUEST.json", expected)
    _write(target / "MESSAGES.json", messages)
    _write(target / "PROFILE.json", profile)
    _write(target / "RAW_RESPONSE.json", raw)
    metadata = {"schema": AUTHOR_CANDIDATE_SCHEMA, "manifest_sha256": manifest_sha256,
                "source_attempt_path": str(Path(entry["attempt_path"]).resolve()),
                "source_request_sha256": _file_sha256(Path(entry["attempt_path"]) / "REQUEST.json"),
                "request_sha256": entry["request_sha256"], "messages_sha256": expected["messages_sha256"],
                "transport_path": str(stream_path), "transport_sha256": entry["transport_sha256"],
                "response_sha256": entry["response_sha256"],
                "source_decision": entry.get("source_decision", "unreviewed_author_candidate"),
                "candidate_only": True, "scientific_acceptance": False}
    _write(metadata_path, metadata)
    result = _parse_raw(view, payload, profile, target, language, estimate, token_counter=None,
                        mode="recovered_author_candidate")
    result.update(candidate_only=True, scientific_acceptance=False,
                  author_candidate_recovery=deepcopy(metadata))
    _write(target / "UNIT_RESULT.json", result)
    _write(target / "RESULT_SEAL.json", _candidate_result_seal(result, target))
    return target, result, metadata


def _quality_body_ready_for_article(row: Mapping[str, Any]) -> bool:
    """A finalized diagnostic may retain problems while its body is usable."""
    quality = row.get("quality") or {}
    if (quality.get("status") not in {"pending", "assessed_pending_human_review", "assessed_with_pending"}
            or not isinstance(quality.get("body_markdown"), str) or not quality["body_markdown"].strip()
            or not quality.get("output_dir")):
        return False
    target = Path(quality["output_dir"])
    try:
        saved = _read(target / "QUALITY_RESULT.json")
        seal = _read(target / "RESULT_SEAL.json")
        body = (target / "QUALITY_BODY.md").read_bytes()
        return (saved.get("status") == quality["status"] and saved.get("body_markdown") == quality["body_markdown"]
                and body == quality["body_markdown"].encode("utf-8")
                and seal.get("result_sha256") == _hash(saved)
                and seal.get("body_sha256") == hashlib.sha256(body).hexdigest())
    except (OSError, ValueError, TypeError):
        return False


def _candidate_quality_body_ready(row: Mapping[str, Any]) -> bool:
    """Allow a recovered author body downstream only after native QC is usable.

    Material-limited findings remain valid diagnostics.  Missing, partial, or
    unverified task evidence still leaves the imported author response as a
    candidate until the existing completion/post-check path resolves it.
    """
    quality = row.get("quality") or {}
    if quality.get("status") not in {"assessed_pending_human_review", "assessed_with_pending"}:
        return False
    reports = quality.get("assessments") or []
    if not reports or not isinstance(reports[-1], Mapping):
        return False
    report = reports[-1].get("report") or {}
    tasks = report.get("tasks") or []
    if not isinstance(tasks, list):
        return False
    if any((task.get("effective_status") or task.get("status")) in {"missing", "partial", "unverified"}
           for task in tasks if isinstance(task, Mapping)):
        return False
    return _quality_body_ready_for_article(row)


def _chapter_responsibilities(chapters, aliases, chapter_id, unit_id):
    """Project actual outline duties and task uses, never the material pool."""
    outline, uses = [], defaultdict(list)
    current_handles = set()
    for position, chapter in enumerate(chapters, 1):
        frame = chapter.get("chapter_frame") or {}
        chapter_row = {"chapter_id": chapter["chapter_id"], "position": position,
            "chapter_frame": {key: deepcopy(frame[key]) for key in (
                "chapter_title", "title", "chapter_purpose", "chapter_scope", "chapter_argument",
                "chapter_thesis", "reader_objective") if key in frame}, "units": []}
        for unit in chapter["units"]:
            paragraphs, tables = unit.get("paragraph_tasks") or [], unit.get("table_tasks") or []
            if chapter["chapter_id"] == chapter_id and unit["unit_id"] == unit_id:
                current_handles = {aliases.get(handle, handle) for handle in _handles([paragraphs, tables])}
            chapter_row["units"].append({"unit_id": unit["unit_id"], "focus": deepcopy(unit.get("focus", "")),
                "paragraph_tasks": [{"paragraph_id": task.get("paragraph_id"), "point": deepcopy(task.get("point", "")),
                    **({"source_brief_points": [deepcopy(detail.get("point", ""))
                       for detail in task["source_brief_details"]]} if task.get("source_brief_details") else {})}
                    for task in paragraphs],
                "table_tasks": [{"table_id": task.get("table_id"), "purpose": deepcopy(task.get("purpose", ""))}
                    for task in tables]})
            for kind, tasks, id_field in (("paragraph", paragraphs, "paragraph_id"), ("table", tables, "table_id")):
                for task in tasks:
                    parts = [task] if kind == "paragraph" else task.get("row_tasks") or []
                    for part in parts:
                        actual_uses = part.get("source_uses") or []
                        # Older explicit source lists still establish a task use,
                        # without inventing a role or an interpretation for it.
                        if not actual_uses:
                            actual_uses = [{"source_handle": handle} for handle in _handles(part)]
                        for use in actual_uses:
                            for handle in _handles(use):
                                canonical = aliases.get(handle, handle)
                                uses[canonical].append({"chapter_id": chapter["chapter_id"], "unit_id": unit["unit_id"],
                                    "task_id": task.get(id_field), "kind": kind,
                                    "point": deepcopy(task.get("point") if kind == "paragraph" else task.get("purpose")),
                                    **({"row_content": deepcopy(part.get("content", ""))} if kind == "table" else {}),
                                    "source_use": deepcopy(use)})
        outline.append(chapter_row)
    return {"schema_version": "optomind.chapter_responsibilities.v1", "current_chapter_id": chapter_id,
        "current_unit_id": unit_id, "chapter_outline": outline,
        "shared_source_uses": [{"source_handle": handle, "uses": uses[handle]} for handle in sorted(current_handles)
            if any(row["chapter_id"] != chapter_id for row in uses[handle])]}


def build_unit_views(book: Mapping[str, Any], *, body_version: str = writer.DEFAULT_BODY_VERSION) -> list[writer.UnitWritingView]:
    """Keep chapter snapshots verbatim, with canonical identity and closure.

    Multiple snapshots of one source are retained in full, never overwritten
    by a book-level merged record. Only explicitly corroborated aliases from
    the existing fullbody identity validator are accepted.
    """
    if body_version not in writer.BODY_VERSIONS:
        raise CandidateError("legacy_unknown_body_version:" + str(body_version))
    book = register_tool_source_identities(book)
    chapters = _chapter_rows(book)
    if book.get("expected_chapter_ids") is not None and book["expected_chapter_ids"] != [c["chapter_id"] for c in chapters]:
        raise CandidateError("legacy_expected_chapter_sequence_mismatch")
    fullbody_task_catalog(book)  # Validate all unit/task IDs before any output.
    _, _, aliases = _source_records(chapters)
    if "source_aliases" in book and book["source_aliases"] != aliases:
        raise CandidateError("legacy_source_alias_map_mismatch")
    views = []
    for chapter in chapters:
        grouped = defaultdict(list)
        for original in chapter["sources"]:
            handle = original["source_handle"]
            grouped[aliases.get(handle, handle)].append(original)
        catalog = {}
        for handle, originals in grouped.items():
            material = deepcopy(originals[0])
            declared = [alias for alias, canonical in aliases.items() if canonical == handle]
            material["source_handle"] = handle
            material["aliases"] = declared
            # Exact originals remain inspectable even when identity fields need
            # normalization for the existing writer's alias validator.
            if len(originals) > 1:
                material["audit_complete_original_records"] = deepcopy(originals)
            elif material != originals[0]:
                material["original_source_identity"] = {key: deepcopy(originals[0][key])
                    for key in ("source_handle", "aliases") if key in originals[0]}
                material["original_source_identity_missing_fields"] = [key for key in
                    ("source_handle", "aliases") if key not in originals[0]]
            catalog[handle] = material
        writer._explicit_source_aliases(catalog)
        units = chapter["units"]
        for position, unit in enumerate(units, 1):
            tools = deepcopy(writer._unit_relevant_chapter_tool_materials(
                chapter.get("chapter_tool_materials") or [], unit["unit_id"]))
            task_handles = set(_handles(unit))
            pending = deque(_handles([unit, tools]))
            selected = []
            seen = set()
            while pending:
                supplied = pending.popleft()
                handle = aliases.get(supplied, supplied)
                if handle in seen:
                    continue
                if handle not in catalog:
                    if supplied not in task_handles and any(tool.get("source_identity_diagnostics") for tool in tools):
                        # Unidentified tool records retain their full text and
                        # diagnostics, but cannot borrow an unrelated catalog ID.
                        continue
                    raise CandidateError("legacy_unit_source_missing:" + chapter["chapter_id"]
                                         + ":" + unit["unit_id"] + ":" + supplied)
                seen.add(handle)
                selected.append(handle)
                pending.extend(_handles(catalog[handle]))
            views.append(writer.UnitWritingView(
                chapter_id=chapter["chapter_id"], unit_id=unit["unit_id"],
                focus=unit.get("focus", ""), unit_index=position, unit_count=len(units),
                sibling_units=[{"unit_id": sibling["unit_id"], "point": sibling.get("focus", "")}
                               for sibling in units if sibling["unit_id"] != unit["unit_id"]],
                chapter_frame=deepcopy(chapter.get("chapter_frame") or {}),
                other_chapters=deepcopy(chapter.get("other_chapters") or []),
                paragraph_tasks=deepcopy(unit.get("paragraph_tasks") or []),
                table_tasks=deepcopy(unit.get("table_tasks") or []),
                materials=[deepcopy(catalog[handle]) for handle in selected],
                sources={handle: deepcopy(catalog[handle]) for handle in selected},
                unit_notes=deepcopy(unit.get("unit_notes") or ""),
                owner_unit_context=deepcopy(unit.get("owner_unit_context") or {}),
                chapter_tool_materials=tools,
                body_version=body_version,
                chapter_responsibilities=(_chapter_responsibilities(chapters, aliases, chapter["chapter_id"], unit["unit_id"])
                    if body_version == "chapter_coherence" else {}),
            ))
    return views


def build_legacy_payload(view: writer.UnitWritingView, *, language: str = "zh") -> dict[str, Any]:
    payload = writer.unit_payload(view, language=language, planning_revision=True)
    # The legacy projection knows a fixed set of task keys. Preserve today's
    # complete scientific fields (including future additions) without rewriting.
    payload["paragraph_tasks"] = deepcopy(view.paragraph_tasks)
    payload["table_tasks"] = deepcopy(view.table_tasks)
    return payload


def _profile(model: str, output_tokens: int, thinking_budget: int) -> dict[str, Any]:
    if model != "qwen3.5-plus":
        raise CandidateError("legacy_route_requires_explicit_qwen3.5-plus")
    pricing = model_pricing(model)
    if output_tokens < 64 or thinking_budget < 0 or output_tokens + thinking_budget > pricing["max_output_tokens"]:
        raise CandidateError("legacy_invalid_output_capacity")
    return {"model": model, "max_output_tokens": output_tokens,
            "thinking": bool(thinking_budget), "thinking_budget": thinking_budget,
            "json_mode": False, "timeout_seconds": 1800.0,
            "prompt_token_multiplier": 1.12, "prompt_token_framing_margin": 8192,
            "stream": True, "stream_overall_timeout_seconds": 3600.0}


def _code_hash() -> str:
    root = Path(__file__).parent
    return _hash({name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in
                  ("legacy_unit_route.py", "review_unit_writer.py", "fullbody_contracts.py",
                   "writer_candidates_contracts.py", "module4/runtime.py")})


class _CaptureClient:
    """Persist a response before parsing; uncertain errors never trigger retry."""
    def __init__(self, client: Any, attempt: Path, call_id: str):
        self.client, self.attempt, self.call_id = client, attempt, call_id
        self.invocations = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self.client, name)

    def __call__(self, messages, **kwargs):
        self.invocations += 1
        kwargs.pop("call_id", None)  # Capture owns the persistent request ID.
        try:
            response = invoke_client(self.client, messages, call_id=self.call_id, **kwargs)
        except Exception as exc:
            record = getattr(exc, "record", None)
            if isinstance(record, Mapping):
                record = {**record, "complete": False}
                exc.record = record
            _write(self.attempt / "ERROR.json", {"type": type(exc).__name__,
                   "error": str(exc), "record": record})
            if isinstance(record, Mapping) and record.get("content"):
                _write(self.attempt / "RAW_RESPONSE.json", record)
            raise
        _write(self.attempt / "RAW_RESPONSE.json", response)
        return response


def _parse_raw(view, payload, profile, attempt, language, estimate, client=None, *, token_counter=None, mode="live"):
    if client is None:
        raw = _read(attempt / "RAW_RESPONSE.json")
        returned_model = raw.get("returned_model") or raw.get("model")
        if returned_model and returned_model != profile["model"]:
            raise CandidateError("legacy_recovered_model_mismatch")
        client = lambda messages, **kwargs: deepcopy(raw)
        client.prompt_token_counter = token_counter
    result = writer.run_unit_writing(
        view, client=client, model=profile["model"], payload=payload, language=language,
        planning_revision=True, output_tokens=profile["max_output_tokens"],
        thinking_budget=profile["thinking_budget"], thinking=profile["thinking"])
    complete = (bool(result.get("complete")) and bool(result.get("body_markdown", "").strip())
                and result.get("finish_reason") == "stop")
    saved = writer.write_unit_output(
        view, result["body_markdown"], attempt, model=profile["model"], language=language,
        mode="fake" if mode == "injected" else "run", used_messages=result["messages"], estimate=estimate,
        usage=result.get("usage"), response_path=str(attempt / "RAW_RESPONSE.json"),
        finish_reason=result.get("finish_reason", ""), complete=complete,
        partial_error=result.get("partial_error", ""), issues=result.get("issues", []),
        citation_diagnostics=result, effective_request=result.get("effective_request"),
        cap_pressure=result.get("cap_pressure"))
    saved["execution_mode"] = mode
    # Keep the seal and assembler local to this attempt after moving a tree.
    body_path = Path(saved["body_path"])
    saved["body_path"] = body_path.name
    saved["raw_response"] = "RAW_RESPONSE.json"
    _write(attempt / "UNIT_RESULT.json", saved)
    _write(attempt / "RESULT_SEAL.json", {"sha256": _hash(saved),
           "body_file_sha256": hashlib.sha256(body_path.read_bytes()).hexdigest()})
    return saved


def _recover_cached_handle_format(view, result, attempt, *, messages, estimate, language, model, mode):
    """Repair silently lost explicit identities in a new sealed derivative.

    Keep accepted old bodies with no lost identities unchanged. A cached writer
    that spelled known paper handles only as prose must not lose its references
    merely because a newer parser is used. Original result/body/raw stay intact.
    """
    body, repairs = writer._repair_unbracketed_source_handles(
        result["body_markdown"], writer._known_unit_handles(view))
    lost = {row["source_handle"] for row in repairs} - set(writer.citations_in(result["body_markdown"]))
    if not lost:
        return attempt, result, None
    recovery = attempt / "format_derivatives" / _hash({
        "original_result_sha256": _hash(result), "body_markdown": body})
    result_path = recovery / "UNIT_RESULT.json"
    if result_path.exists():
        fixed = _read(result_path)
        seal = _read(recovery / "RESULT_SEAL.json")
        if seal.get("sha256") != _hash(fixed) or seal.get("body_file_sha256") != hashlib.sha256(
                (recovery / fixed["body_path"]).read_bytes()).hexdigest():
            raise CandidateError("legacy_format_derivative_integrity_failure")
    else:
        fixed = writer.write_unit_output(view, result["body_markdown"], recovery,
            model=model, language=language, mode="fake" if mode == "injected" else "run",
            used_messages=messages, estimate=estimate, usage=result.get("usage"),
            response_path=str(attempt / "RAW_RESPONSE.json"),
            finish_reason=result.get("finish_reason", ""), complete=result.get("complete", False),
            issues=result.get("issues", []), citation_diagnostics=result,
            effective_request=result.get("effective_request"), cap_pressure=result.get("cap_pressure"))
        body_path = Path(fixed["body_path"])
        fixed.update(body_path=body_path.name, generation_kind="format_derivative",
            original_writer_result=str(attempt / "UNIT_RESULT.json"),
            original_writer_result_sha256=_hash(result), scientific_acceptance=False)
        _write(result_path, fixed)
        _write(recovery / "RESULT_SEAL.json", {"sha256": _hash(fixed),
            "body_file_sha256": hashlib.sha256(body_path.read_bytes()).hexdigest()})
    return recovery, fixed, {"original_attempt": str(attempt), "format_derivative": str(recovery),
        "restored_source_handles": sorted(lost), "model_calls": 0}


def run_legacy_units(book: Mapping[str, Any], *, output_dir: str | Path,
                     model: str = "qwen3.5-plus", output_tokens: int = 32768,
                     thinking_budget: int = 8192, budget_limit: float = 30.0,
                     run: bool = False, retry_failed: bool = False,
                     client_factory=None, token_counter=None, quality_control: bool = False,
                     only_units: list[str] | None = None, article_edit: bool = False,
                     reparse_saved: bool = False, body_version: str = writer.DEFAULT_BODY_VERSION,
                     author_candidate_manifest: str | Path | None = None) -> dict[str, Any]:
    """Preview all units or resume exact requests; never silently re-charge.

    An injected factory is an offline testing seam. Production callers must use
    the existing live factory with a dedicated persistent bounded ledger.
    """
    output = Path(output_dir).resolve()
    with _output_lock(output):
        return _run(book, output=output, model=model, output_tokens=output_tokens,
                    thinking_budget=thinking_budget, budget_limit=budget_limit, run=run,
                    retry_failed=retry_failed, client_factory=client_factory,
                    token_counter=token_counter, quality_control=quality_control, only_units=only_units,
                    article_edit=article_edit, reparse_saved=reparse_saved, body_version=body_version,
                    author_candidate_manifest=author_candidate_manifest)


def _run(book, *, output, model, output_tokens, thinking_budget, budget_limit,
         run, retry_failed, client_factory, token_counter, quality_control=False, only_units=None,
         article_edit=False, reparse_saved=False, body_version=writer.DEFAULT_BODY_VERSION,
         author_candidate_manifest=None):
    if isinstance(budget_limit, bool) or not math.isfinite(budget_limit) or budget_limit <= 0:
        raise CandidateError("legacy_budget_must_be_finite_positive")
    profile = _profile(model, output_tokens, thinking_budget)
    views = build_unit_views(book, body_version=body_version)
    full_keys = [f"{view.chapter_id}:{view.unit_id}" for view in views]
    candidate_manifest = (_load_author_candidate_manifest(author_candidate_manifest, full_keys)
                          if author_candidate_manifest is not None else None)
    requested_keys = list(dict.fromkeys(only_units)) if only_units else full_keys
    if any(key not in full_keys for key in requested_keys):
        raise CandidateError("legacy_selected_unit_not_found:" + ",".join(key for key in requested_keys if key not in full_keys))
    if candidate_manifest:
        # The manifest is an explicit subset overlay.  A full-book resume may
        # name only the paid author candidates while the remaining units use
        # their ordinary cache/provider path.  When a subset is selected,
        # every manifest entry must be in that subset so a saved candidate can
        # never be applied to an unselected unit by accident.
        outside_selection = [key for key in candidate_manifest["entries"] if key not in requested_keys]
        if outside_selection:
            raise CandidateError("legacy_author_candidate_unit_not_selected:" + ",".join(sorted(outside_selection)))
    identity = {"schema_version": SCHEMA, "book_sha256": _hash(book), "profile": profile,
                "budget_limit": budget_limit,
                "prompt_sha256": _hash(writer.load_writer_prompt(planning_revision=True))}
    if body_version != "baseline":
        identity.update(body_version=body_version,
            prompt_sha256=_hash(writer.load_writer_prompt(planning_revision=True) + writer.CHAPTER_COHERENCE_INSTRUCTIONS))
    if candidate_manifest:
        identity.update(author_candidate_recovery=True,
                        author_candidate_manifest_sha256=candidate_manifest["sha256"])
    binding = output / "RUN_IDENTITY.json"
    if binding.exists():
        existing_identity = _read(binding)
        if {key: value for key, value in existing_identity.items() if key != "code_sha256"} != identity:
            raise CandidateError("legacy_output_identity_changed:use_a_new_output_directory")
        # Preserve historical stage keys, whose original identity included code.
        identity = existing_identity
    else:
        _write(binding, identity)
    provenance = output / "CODE_PROVENANCE.json"
    current_code = _code_hash()
    original_code = (_read(provenance).get("generation_code_sha256") if provenance.is_file()
                     else identity.get("code_sha256") or current_code)
    _write(provenance, {"current_code_sha256": current_code,
            "generation_code_sha256": original_code,
            "generation_identity_sha256": _hash(identity)})
    _write(output / "FULL_BODY_INPUT.json", book)
    if candidate_manifest:
        _write(output / "AUTHOR_CANDIDATE_RECOVERY.json", {
            "schema": AUTHOR_CANDIDATE_SCHEMA,
            "manifest_path": candidate_manifest["path"],
            "manifest_sha256": candidate_manifest["sha256"],
            "units": sorted(candidate_manifest["entries"]),
            "candidate_only": True,
            "scientific_acceptance": False,
        })
    registered_book = register_tool_source_identities(book)
    if registered_book != book:
        _write(output / "REGISTERED_FULL_BODY_INPUT.json", registered_book)
    mode = getattr(client_factory, "execution_mode", "injected" if client_factory else "preview")
    execution_path = output / "EXECUTION_MODE.json"
    if not run and execution_path.exists():
        mode = _read(execution_path)["mode"]
    if run:
        if client_factory is None:
            raise CandidateError("legacy_run_requires_client_factory")
        execution_path = output / "EXECUTION_MODE.json"
        if execution_path.exists() and _read(execution_path) != {"mode": mode}:
            raise CandidateError("legacy_execution_mode_changed:use_a_new_output_directory")
        _write(execution_path, {"mode": mode})
    prepared = []
    for view in views:
        chapter = next(c for c in book["chapters"] if c["chapter_id"] == view.chapter_id)
        language = chapter.get("language") or book.get("language") or "zh"
        payload = build_legacy_payload(view, language=language)
        messages = writer.unit_messages(view, payload=payload, language=language, planning_revision=True)
        estimate = writer.estimate_unit_cost(messages, model=model, output_tokens=output_tokens,
                                              thinking_budget=thinking_budget, token_counter=token_counter)
        unit_root = output / "units" / portable_component(view.chapter_id) / portable_component(view.unit_id)
        key = _hash({"identity": identity, "messages": messages})
        stage = unit_root / key
        writer.write_unit_input(view, messages, stage, estimate=estimate, language=language)
        _write(stage / "UNIT_PACK.json", payload)
        prepared.append((view, payload, messages, estimate, stage, language))
    report = {"schema_version": SCHEMA, "execution_mode": mode, "original_units": len(views),
              "model": model, "budget_limit_cny": budget_limit,
              "estimated_all_units_cny": sum(row[3]["estimated_cost_cny"] for row in prepared),
              "material_preserved": True, "previous_body_context": False,
              "model_calls": 0, "units": [], "assembly": {}, "scientific_review_status": "not_run",
              "author_candidate_recovery": []}
    report.update(body_version=body_version, effective_settings={"body_version": body_version,
                  "quality_control": bool(quality_control), "article_edit": bool(article_edit),
                  "model": model, "thinking_budget": thinking_budget, "output_tokens": output_tokens},
                  quality_control=bool(quality_control), reparse_saved=bool(reparse_saved),
                  author_candidate_recovery_enabled=bool(candidate_manifest), requested_units=requested_keys,
                  requested_unit_count=len(requested_keys), full_unit_count=len(views),
                  estimated_requested_units_cny=sum(e["estimated_cost_cny"] for v, p, m, e, s, l in prepared
                      if f"{v.chapter_id}:{v.unit_id}" in requested_keys))
    report["estimated_all_units_within_budget"] = report["estimated_all_units_cny"] <= budget_limit
    report["capacity_blocked_units"] = [f"{v.chapter_id}:{v.unit_id}" for v, p, m, e, s, l in prepared
                                       if e["input_capacity"]["exceeds_capacity"]]
    _write(output / "PREFLIGHT.json", report)
    jobs = []
    stop_new_calls = False
    for view, payload, messages, estimate, stage, language in prepared:
        row = {"chapter_id": view.chapter_id, "unit_id": view.unit_id,
               "messages_path": str(stage / "UNIT_MESSAGES.json"), "estimate": estimate,
               "status": "planned", "cache_hit": False}
        report["units"].append(row)
        if f"{view.chapter_id}:{view.unit_id}" not in requested_keys:
            row["status"] = "not_selected"
            continue
        if estimate["input_capacity"]["exceeds_capacity"]:
            row["status"] = "capacity_blocked"
            continue
        candidate_entry = candidate_manifest["entries"].get(f"{view.chapter_id}:{view.unit_id}") if candidate_manifest else None
        if candidate_entry is not None:
            candidate_attempt, candidate_result, candidate_meta = _recover_author_candidate(
                view, payload, profile, messages, stage, language, estimate, candidate_entry,
                candidate_manifest["sha256"])
            chosen = (candidate_attempt, candidate_result)
            latest_partial = chosen
            row.update(status="candidate_quality_only", cache_hit=True, candidate_only=True,
                       candidate_import=str(candidate_attempt), source_decision=candidate_meta.get("source_decision"))
            report.setdefault("author_candidate_recovery", []).append({
                "chapter_id": view.chapter_id, "unit_id": view.unit_id,
                "candidate_import": str(candidate_attempt),
                "source_attempt_path": candidate_meta.get("source_attempt_path"),
                "source_decision": candidate_meta.get("source_decision"),
                "request_sha256": candidate_meta.get("request_sha256"),
                "transport_sha256": candidate_meta.get("transport_sha256"),
                "response_sha256": candidate_meta.get("response_sha256"),
                "model_calls": 0,
            })
            attempts = []
        else:
            attempts = sorted(stage.glob("attempt_*"))
        if candidate_entry is None:
            chosen = None
            latest_partial = None
        for attempt in reversed(attempts):
            result_path = attempt / "UNIT_RESULT.json"
            if not (attempt / "RAW_RESPONSE.json").exists() and (not result_path.exists() or not (attempt / "RESULT_SEAL.json").exists()):
                streams = sorted((attempt / "transport").glob("*.sse.*"))
                if streams:
                    if len(streams) != 1:
                        raise CandidateError("legacy_ambiguous_raw_stream:" + str(attempt))
                    request = _read(attempt / "REQUEST.json")
                    if request != {"profile": profile, "messages_sha256": _hash(messages)}:
                        raise CandidateError("legacy_raw_request_identity_mismatch")
                    _write(attempt / "RAW_RESPONSE.json", recover_qwen_stream(streams[0]))
            if (not result_path.exists() or not (attempt / "RESULT_SEAL.json").exists()) and (attempt / "RAW_RESPONSE.json").exists():
                try:
                    _parse_raw(view, payload, profile, attempt, language, estimate, token_counter=token_counter, mode=mode)
                except Exception as exc:
                    row["recovery_error"] = type(exc).__name__ + ":" + str(exc)
            if result_path.exists():
                result = _read(result_path)
                seal = attempt / "RESULT_SEAL.json"
                # Old seals store absolute paths. Resolve only the known local
                # body filename so migration cannot import another run's body.
                body_name = "UNIT_BODY.simulated.md" if result.get("simulated") else "UNIT_BODY.md"
                stored_body = Path(result.get("body_path", ""))
                body_path = attempt / body_name
                if (not seal.exists() or _read(seal).get("sha256") != _hash(result)
                        or stored_body.name != body_name or not body_path.is_file()
                        or _read(seal).get("body_file_sha256") != hashlib.sha256(body_path.read_bytes()).hexdigest()):
                    raise CandidateError("legacy_cached_result_integrity_failure:" + str(attempt))
                if latest_partial is None:
                    latest_partial = (attempt, result)
                if result.get("complete"):
                    chosen = (attempt, result)
                    break
        if candidate_entry is None:
            if chosen:
                row.update(status="complete", cache_hit=True)
            elif attempts and not retry_failed:
                row.update(status="pending_retry_approval", attempt_dir=str(attempts[-1]))
                chosen = latest_partial
            elif run and stop_new_calls:
                row["status"] = "not_started"
                chosen = latest_partial
            elif run:
                attempt = stage / f"attempt_{len(attempts) + 1:03d}"
                attempt.mkdir(parents=True, exist_ok=False)
                _write(attempt / "REQUEST.json", {"profile": profile, "messages_sha256": _hash(messages)})
                writer.write_unit_input(view, messages, attempt, estimate=estimate, language=language)
                captured = None
                try:
                    client = client_factory("writer", attempt, deepcopy(profile))
                    if getattr(client, "max_retries", 0) != 0:
                        raise CandidateError("legacy_automatic_paid_retries_forbidden")
                    for field in ("model", "max_output_tokens", "thinking", "thinking_budget"):
                        if hasattr(client, field) and getattr(client, field) != profile[field]:
                            raise CandidateError("legacy_client_profile_mismatch:" + field)
                    captured = _CaptureClient(client, attempt, stage.name[:16] + "-" + attempt.name)
                    result = _parse_raw(view, payload, profile, attempt, language, estimate, captured,
                                        token_counter=token_counter, mode=mode)
                    row["status"] = "complete" if result.get("complete") else "pending_retry_approval"
                    chosen = (attempt, result)
                    report["model_calls"] += captured.invocations
                except Exception as exc:
                    report["model_calls"] += captured.invocations if captured is not None else 0
                    row.update(status="blocked", error=type(exc).__name__ + ":" + str(exc))
                    _write(attempt / "RUN_ERROR.json", {"error": row["error"]})
                    # Stop new calls, but keep scanning later exact caches. A
                    # failed replacement must not discard earlier usable prose.
                    stop_new_calls = True
                    chosen = latest_partial
                    row["failed_attempt_dir"] = str(attempt)
                    report.setdefault("stopped_after", f"{view.chapter_id}:{view.unit_id}")
                    _write(output / "RUN_REPORT.json", report)
        if chosen:
            attempt, result = chosen
            attempt, result, format_recovery = _recover_cached_handle_format(
                view, result, attempt, messages=messages, estimate=estimate,
                language=language, model=model, mode=mode)
            if result.get("author_candidate_recovery"):
                # Formatting derivatives remain candidate-only; they must not
                # become an assembly input merely because a citation handle was
                # normalized on the derived copy.
                result.update(candidate_only=True, scientific_acceptance=False)
                _write(attempt / "UNIT_RESULT.json", result)
                _write(attempt / "RESULT_SEAL.json", _candidate_result_seal(result, attempt))
            if format_recovery:
                row["format_recovery"] = format_recovery
            row["attempt_dir"] = str(attempt)
            row["pending_problems"] = [*result.get("issues", []), *result.get("citation_problems", [])]
            assembly_attempt = attempt
            candidate_quality_ready = False
            if quality_control and result.get("complete"):
                from .unit_realization import run_unit_quality
                quality = run_unit_quality(view, payload=payload, existing_body=result["body_markdown"],
                    output_dir=attempt / "quality", client_factory=client_factory, run=run,
                    token_counter=token_counter, language=language, writer_profile=profile,
                    reparse_saved=reparse_saved, retry_failed=retry_failed)
                row["quality"] = quality
                report["model_calls"] += quality["model_calls"]
                row["pending_problems"].extend(quality["pending_problems"])
                report["scientific_review_status"] = "model_assessed_pending_human_review"
                if quality["status"] != "planned":
                    from .unit_realization import retained_original_issues
                    retained, resolved = retained_original_issues(view, result.get("issues", []), quality)
                    effective_issues = [*retained, *quality["pending_problems"]]
                    expected_issues = deepcopy(effective_issues)
                    for issue in writer._table_consumption_report(quality["body_markdown"], bool(view.table_tasks))["issues"]:
                        if issue not in expected_issues:
                            expected_issues.append(issue)
                    quality_root = Path(quality["output_dir"])
                    derivative = quality_root / "assembly_derivative"
                    if (derivative / "UNIT_RESULT.json").exists():
                        previous = _read(derivative / "UNIT_RESULT.json")
                        previous_seal = _read(derivative / "RESULT_SEAL.json")
                        if (previous_seal["sha256"] != _hash(previous) or previous_seal["body_file_sha256"] !=
                                hashlib.sha256((derivative / previous["body_path"]).read_bytes()).hexdigest()):
                            raise CandidateError("legacy_quality_derivative_integrity_failure")
                        if (previous.get("body_markdown") != quality["body_markdown"] or
                                previous.get("issues") != expected_issues):
                            # Keep the old sealed derivative; choose a new
                            # current-body/result version after local reparse.
                            derivative = quality_root / "assembly_derivatives" / _hash({
                                "original_result_sha256": _hash(result),
                                "body_markdown": quality["body_markdown"], "issues": expected_issues})
                    if (derivative / "UNIT_RESULT.json").exists():
                        derived = _read(derivative / "UNIT_RESULT.json")
                        seal = _read(derivative / "RESULT_SEAL.json")
                        body_path = derivative / derived["body_path"]
                        if (seal["sha256"] != _hash(derived) or
                                seal["body_file_sha256"] != hashlib.sha256(body_path.read_bytes()).hexdigest()):
                            raise CandidateError("legacy_quality_derivative_integrity_failure")
                    else:
                        derived = writer.write_unit_output(view, quality["body_markdown"], derivative,
                            model=model, language=language, mode="fake" if mode == "injected" else "run",
                            used_messages=messages, estimate=estimate, complete=result["complete"],
                            finish_reason=result["finish_reason"],
                            issues=effective_issues)
                        body_path = Path(derived["body_path"])
                        derived.update(body_path=body_path.name, generation_kind="quality_derivative",
                            original_writer_result=str(attempt / "UNIT_RESULT.json"),
                            original_writer_result_sha256=_hash(result),
                            resolved_original_issues=resolved,
                            original_writer_citation_provenance={key: deepcopy(result[key]) for key in
                                ("numeric_citation_repairs", "unbracketed_source_handle_repairs",
                                 "citation_mapping_diagnostics", "citation_number_map_origin") if key in result},
                            quality_result=str(Path(quality["output_dir"]) / "QUALITY_RESULT.json"),
                            scientific_acceptance=False)
                        _write(derivative / "UNIT_RESULT.json", derived)
                        _write(derivative / "RESULT_SEAL.json", {"sha256": _hash(derived),
                            "body_file_sha256": hashlib.sha256(body_path.read_bytes()).hexdigest()})
                    assembly_attempt = derivative
                    row["resolved_original_issues"] = resolved
                    row["pending_problems"] = [*derived.get("issues", []), *derived.get("citation_problems", [])]
                    if result.get("candidate_only"):
                        # The paid author response remains a candidate.  Only a
                        # sealed native quality result may promote its derived
                        # body to the ordinary downstream handoff.
                        candidate_quality_ready = (_candidate_quality_body_ready(row)
                                                   and (derivative / "UNIT_RESULT.json").is_file())
                        row.update(candidate_quality_ready=candidate_quality_ready)
                        if candidate_quality_ready:
                            row["status"] = "complete"
                        else:
                            row["status"] = "candidate_quality_only"
            elif quality_control:
                row["quality"] = {"status": "skipped_incomplete_original", "model_calls": 0}
            if result.get("body_markdown", "").strip() and (
                    not result.get("candidate_only") or candidate_quality_ready):
                jobs.append({"chapter_id": view.chapter_id, "unit_id": view.unit_id,
                             "output": str(assembly_attempt), "arrangement": ""})
        _write(output / "RUN_REPORT.json", report)
    recorded_ids = {(row["chapter_id"], row["unit_id"]) for row in report["units"]}
    for view in views:
        if (view.chapter_id, view.unit_id) not in recorded_ids:
            report["units"].append({"chapter_id": view.chapter_id, "unit_id": view.unit_id, "status": "not_started"})
    report["complete_units"] = sum(row["status"] == "complete" for row in report["units"])
    report["missing_units"] = [f"{v.chapter_id}:{v.unit_id}" for v in views
                               if not any(j["chapter_id"] == v.chapter_id and j["unit_id"] == v.unit_id for j in jobs)]
    # Never reuse a preexisting assembly after an input/profile change. The
    # output root is identity-bound above, and only this run's results enter.
    if jobs and mode != "injected":
        batch = output / "batch"
        manifest = {"review_title": "文献综述", "chapters": []}
        for chapter in book["chapters"]:
            catalog = {}
            for view in views:
                if view.chapter_id == chapter["chapter_id"]:
                    catalog.update(view.sources)
            frame = chapter.get("chapter_frame") or {}
            arrangement = {"chapter_id": chapter["chapter_id"], "units": deepcopy(chapter["units"]),
                           "chapter_argument": frame.get("chapter_argument", ""),
                           "title": frame.get("chapter_title") or frame.get("title") or chapter["chapter_id"],
                           "source_catalog": catalog}
            path = batch / portable_component(chapter["chapter_id"]) / "CHAPTER_ARRANGEMENT.json"
            _write(path, arrangement)
            manifest["chapters"].append({"chapter_id": chapter["chapter_id"], "arrangement_path": str(path)})
            for job in jobs:
                if job["chapter_id"] == chapter["chapter_id"]:
                    job["arrangement"] = str(path)
        # Include unavailable jobs explicitly. The assembler's fallback paths
        # belong to an old historical default directory and must never be used.
        all_jobs = list(jobs)
        for view, payload, messages, estimate, stage, language in prepared:
            if not any(j["chapter_id"] == view.chapter_id and j["unit_id"] == view.unit_id for j in jobs):
                arrangement = next(c["arrangement_path"] for c in manifest["chapters"] if c["chapter_id"] == view.chapter_id)
                all_jobs.append({"chapter_id": view.chapter_id, "unit_id": view.unit_id,
                                 "output": str(stage / "not_written"), "arrangement": arrangement})
        _write(batch / "BATCH_JOBS.json", all_jobs)
        _write(batch / "MANIFEST.json", manifest)
        from .review_delivery import _assemble
        assembly_batch, assembly_manifest = batch, batch / "MANIFEST.json"
        if report["missing_units"]:
            # The existing assembler refuses missing units even in partial
            # mode. Filter by chapter+unit identity, then restore original
            # accounting and a visible restricted-draft label, as the existing
            # delivery wrapper does (without its globally-unique-unit-ID assumption).
            assembly_batch = output / "batch_filtered"
            filtered_manifest = {**manifest, "chapters": []}
            keep = {(job["chapter_id"], job["unit_id"]) for job in jobs}
            filtered_jobs = []
            for chapter in manifest["chapters"]:
                arrangement = _read(Path(chapter["arrangement_path"]))
                arrangement["units"] = [unit for unit in arrangement["units"]
                    if (chapter["chapter_id"], unit["unit_id"]) in keep]
                path = assembly_batch / portable_component(chapter["chapter_id"]) / "CHAPTER_ARRANGEMENT.json"
                _write(path, arrangement)
                filtered_manifest["chapters"].append({**chapter, "arrangement_path": str(path)})
                filtered_jobs.extend({**job, "arrangement": str(path)} for job in jobs
                                     if job["chapter_id"] == chapter["chapter_id"])
            assembly_manifest = assembly_batch / "MANIFEST.json"
            _write(assembly_manifest, filtered_manifest)
            _write(assembly_batch / "BATCH_JOBS.json", filtered_jobs)
        report["assembly"] = _assemble(assembly_batch, assembly_manifest, output / "assembled", allow_partial=False)
        if not report["assembly"]:
            raise CandidateError("legacy_assembly_failed:inspect_saved_unit_results")
        if report["missing_units"]:
            from scripts.upgrade3 import full_review_draft as draft
            summary = report["assembly"]
            summary.update(status="partial_check", original_units=len(views), expected_units=len(views),
                           manifest_units=len(views), missing_units=report["missing_units"], problems_resolved=False)
            summary.setdefault("pending_problems", []).extend(
                {"unit_id": key, "code": "missing_unit"} for key in report["missing_units"])
            _write(output / "assembled" / "ASSEMBLY_SUMMARY.json", summary)
            (output / "assembled" / "RUN_REPORT.md").write_text(draft._report_markdown(summary), encoding="utf-8")
            for filename in ("REVIEW_DRAFT.md", "REVIEW_DRAFT_HANDLES.md"):
                path = output / "assembled" / filename
                content = path.read_text(encoding="utf-8")
                banner = ("RESTRICTED PARTIAL DRAFT: " + str(len(jobs)) + "/" + str(len(views))
                          + " planned units. Missing: " + ", ".join(report["missing_units"]) + ".\n\n")
                path.write_text(banner + content, encoding="utf-8")
    report["generation_complete"] = report["complete_units"] == len(views)
    report["requested_generation_complete"] = report["complete_units"] == len(requested_keys)
    report["assembly_complete"] = bool(report["assembly"] and
        report["assembly"].get("loaded_units") == len(views) and
        not report["assembly"].get("pending_problems"))
    structural_pending = any(row.get("pending_problems") for row in report["units"])
    report["status"] = ("simulated" if report["generation_complete"] and mode == "injected" else
                        "restricted_draft" if report["generation_complete"] and structural_pending else
                        "written_pending_review" if report["generation_complete"] else
                        "preview" if not run else "pending")
    if article_edit:
        if set(requested_keys) != set(full_keys):
            report["article_edit"] = {"status": "skipped_selected_subset", "model_calls": 0}
        elif (not report["generation_complete"] or not report["assembly"] or
                report["assembly"].get("status") != "complete" or
                report["assembly"].get("loaded_units") != len(views) or
                report["assembly"].get("missing_units") or report["assembly"].get("errors")):
            report["article_edit"] = {"status": "skipped_incomplete_book", "model_calls": 0}
        elif quality_control and any(not _quality_body_ready_for_article(row) for row in report["units"]):
            report["article_edit"] = {"status": "skipped_quality_pending", "model_calls": 0}
        else:
            from .article_text_editor import run_text_edit_stage, load_editor_prompt, TextEditError
            roles = [{"chapter_id": chapter["chapter_id"],
                      "title": (chapter.get("chapter_frame") or {}).get("chapter_title") or chapter["chapter_id"],
                      "role": (chapter.get("chapter_frame") or {}).get("chapter_argument", "")}
                     for chapter in book["chapters"]]
            try:
                article_draft = output / "assembled" / "REVIEW_DRAFT_HANDLES.md"
                article_profile = _profile("qwen3.5-plus", 24576, 16384)
                catalogs = [_read(output / "assembled" / "REFERENCES.json")]
                article_key = _hash({"draft_sha256": hashlib.sha256(article_draft.read_bytes()).hexdigest(),
                    "roles": roles, "profile": article_profile, "catalogs": catalogs,
                    "prompt": load_editor_prompt()})
                article = run_text_edit_stage(draft_path=article_draft,
                    chapter_roles=roles, out_dir=output / "article_edit" / article_key, client_factory=client_factory,
                    run=run, token_counter=token_counter, profile=article_profile,
                    identity_catalogs=catalogs, retry_failed=retry_failed)
            except TextEditError as exc:
                article = {"status": "pending", "model_calls": 0,
                           "pending_problems": [{"code": "article_edit_failed", "error": str(exc)}]}
            report["article_edit"] = article
            report["model_calls"] += article["model_calls"]
            if article["status"] == "pending" and report["status"] == "written_pending_review":
                report["status"] = "restricted_draft"
    if hasattr(client_factory, "ledger_snapshot"):
        report["ledger"] = client_factory.ledger_snapshot()
        if report["ledger"]:
            report["unsettled_budget_holds"] = sum(row["status"] in {"reserved", "uncertain"}
                for row in report["ledger"].get("reservations", []))
    _write(output / "RUN_REPORT.json", report)
    return report
