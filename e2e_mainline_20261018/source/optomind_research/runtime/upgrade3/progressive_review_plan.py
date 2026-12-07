"""Progressive, tool-connected planning for evidence-led review writing.

The planner reads the complete B pool before proposing a scope, runs planning
tools during both planning levels, and produces a coordinated outline plus
self-contained chapter packets. All collaborators are injectable so the full
workflow can be exercised without model or network calls.
"""

from __future__ import annotations

import json
import hashlib
import math
import os
import re
import sqlite3
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .chapter_arrangement import (
    distinct_tool_material_sources,
    merge_tool_supplement_entry,
    resolve_tool_materials,
    tool_supplement_entry,
)
from .module4.runtime import QwenTransportError
from .planning_material_triage import DEFAULT_TRIAGE_MODEL


SCHEMA_VERSION = "optomind.progressive_review_plan.v1"
DEFAULT_PLANNER_MODEL = "qwen3.5-plus"
DEFAULT_READER_MODEL = "qwen3.7-flash"
DEFAULT_PLANNER_THINKING_BUDGET = 16_384
DEFAULT_PLANNER_OUTPUT_TOKENS = 32_768
DEFAULT_READER_THINKING_BUDGET = 8_192
DEFAULT_READER_OUTPUT_TOKENS = 20_000
# Long planner calls use the mature module4 SSE reader.  Keep this transport
# choice out of scientific cache contracts: it changes delivery mechanics, not
# the model, prompt, material, or effective token allowances.
PLANNER_STREAM = True
PLANNER_TRANSPORT = "module4_sse"
QUERY_REFINEMENT_THINKING_BUDGET = 4_096
QUERY_REFINEMENT_OUTPUT_TOKENS = 4_096
DEFAULT_POOL_PATH = Path("outputs/planning_support/20260923/practical_refresh/supplement_live/PLANNING_POOL.jsonl")
DEFAULT_PLAN_PATH = Path("outputs/upgrade3/CROSSDOMAIN_REWORK/X1_microbiome_ICI/PLAN.json")
DEFAULT_BUDGET_LEDGER = Path("outputs/review_blueprint/20260922_phase1/budget.sqlite")
DEFAULT_TOKENIZER_PATH = Path("data/tokenizers/qwen3_5_9b/tokenizer.json")
MAX_INPUT_TOKENS = 991_808
TOKEN_MARGIN_MULTIPLIER = 1.12
TOKEN_FRAMING_MARGIN = 8_192
SOURCE_ROUTING_BATCH_SIZE = 60
SOURCE_ROUTING_WORKERS = 3
CASE_GROUP_ROUTE_BATCH_SIZE = 96

# This policy is owned by the local planner contract.  Model responses may
# describe editorial changes, but they cannot replace the citation policy used
# by writer packets and the final handoff.
CURRENT_CITATION_RULES = {
    "direct_source": "cite the supplied source_handle and bibliographic identity; the local packet maps it to paper_id",
    "review_reported_original": "keep the reporting review in source metadata; cite the resolved original study normally, with equal substantive use and no mandatory weaker wording or repeated review label",
    "scope": "preserve the actual reported findings and conditions; full-text access is not a prerequisite for using a sufficient abstract or expert review account",
}

PROJECT_ROOT = Path(__file__).resolve().parents[3]


class ProgressivePlanError(ValueError):
    """Invalid planner inputs, response, or resume state."""


@dataclass(frozen=True)
class ProgressivePlannerConfig:
    topic_id: str
    pool_path: Path
    plan_path: Path
    output_dir: Path
    shared_deep_read_budget: int = 40
    chapter_workers: int = 4
    reader_workers: int = 4
    planner_model: str = DEFAULT_PLANNER_MODEL
    chapter_model: str = DEFAULT_READER_MODEL
    reader_model: str = DEFAULT_READER_MODEL
    material_triage_model: str = DEFAULT_TRIAGE_MODEL
    timeout_seconds: float = 900.0
    thinking_budget: int = DEFAULT_PLANNER_THINKING_BUDGET
    planner_output_tokens: int = DEFAULT_PLANNER_OUTPUT_TOKENS
    # Historical API name: chapter_output_tokens configures the directed reader,
    # while every planner stage uses planner_output_tokens without reductions.
    chapter_output_tokens: int = DEFAULT_READER_OUTPUT_TOKENS
    tokenizer_path: Path = DEFAULT_TOKENIZER_PATH
    # M1 navigation and revision orchestration are enabled by default.
    # Explicit legacy mode still supplies complete A/B chapter material.
    planning_revision_enabled: bool = True
    local_material_index_path: Path | None = None
    planning_revision_candidate_limit: int = 12
    planning_revision_passages_per_paper: int = 2
    planning_revision_passage_chars: int = 1200
    # Optional, explicit one-shot recovery source.  This is never discovered
    # from history: callers name the exact prior output root to use.
    recovery_from: Path | None = None
    recovery_chapters: tuple[str, ...] = ()
    reader_thinking_budget: int = DEFAULT_READER_THINKING_BUDGET
    local_formula_config_path: Path | None = None
    # Explicit saved request/response pair, imported only as an editable candidate.
    provisional_candidate_from: Path | None = None
    # Operational recovery paths never enter scientific planner/tool contracts.
    supplement_revalidation_paths: tuple[Path, ...] = ()
    level2_producer_reuse_manifest: Path | None = None
    chapters_producer_reuse_manifest: Path | None = None
    # Optional source-batch quality target; provider capacity is unchanged.
    chapter_details_input_target_tokens: int | None = None
    chapter_batch_candidates_from: Path | None = None
    # Explicit saved owner response import.  This is a strict, free candidate
    # revalidation path; it never supplies an implicit fallback call.
    owner_candidates_from: Path | None = None


def _json_default(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return value.to_dict()
    return str(value)


def _atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, default=_json_default) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    os.replace(temporary, path)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ProgressivePlanError(f"json_unreadable:{path.name}") from exc


def _safe_id(value: Any, fallback: str = "item") -> str:
    normalized = re.sub(r"[^A-Za-z0-9_-]+", "_", str(value or "")).strip("_-")
    return normalized[:80] or fallback


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _material_content_signature(value: Any) -> str:
    """Stable local signature for the material a downstream task consumes."""

    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, default=_json_default, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


_MATERIAL_CONTENT_FIELDS = (
    "study_summary_A", "review_planning_B", "deep_read_material",
    "local_passages", "supplement_gap_material", "supplement_gap_materials",
    "supplement_material", "supplement_materials", "tool_materials", "tool_supplement_materials",
    "deep_read_materials", "local_passages_variants", "usable_content", "material",
    "material_identity_conflict",
)


def _material_content(value: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return only content a chapter role can use as evidence."""

    if not isinstance(value, Mapping):
        return {}
    return {key: value[key] for key in _MATERIAL_CONTENT_FIELDS if key in value and value[key] not in (None, "", [], {})}


def _saved_card_identity_conflict(source: Mapping[str, Any], card: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Legacy cards may omit identity; explicit contradictory identity is never borrowed."""
    identities = [card, *[card[key] for key in ("paper_identity", "record_identity")
                          if isinstance(card.get(key), Mapping)]]
    # A/B cards sometimes store their own paper identity in the direct A/B
    # container. Never recurse into examples/references describing other studies.
    for key in ("general_understanding", "review_planning"):
        container = card.get(key)
        if isinstance(container, Mapping):
            identities.extend(container[name] for name in ("paper_identity", "record_identity")
                              if isinstance(container.get(name), Mapping))
    return next((identity for identity in identities if _owner_identity_conflict(source, identity)), None)


def _refresh_local_material_snapshots(records: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Reload card/tool snapshots before case work, without trusting its text.

    Case grouping can point at a source, but only the local card or explicitly
    saved tool material is authoritative.  The caller keeps the pre-case
    records separately so this refresh can be compared as a real content delta.
    """

    refreshed = json.loads(json.dumps(records, ensure_ascii=False, default=_json_default))
    for record in refreshed:
        for source in record.get("source_materials") or []:
            if not isinstance(source, dict):
                continue
            path = Path(str(source.get("card_path") or ""))
            if not path.is_file():
                continue
            try:
                card = _read_json(path)
            except ProgressivePlanError:
                continue
            if not isinstance(card, Mapping):
                continue
            conflict = _saved_card_identity_conflict(source, card)
            if conflict is not None:
                # Quarantine only the incompatible card channel. Independently
                # sourced deep/supplement material remains available.
                source["study_summary_A"] = {}
                source["review_planning_B"] = {}
                source["material_identity_conflict"] = True
                source["material_identity_conflicts"] = [{
                    "channel": "saved_card", "reason": "source_identity_conflict",
                    "card_identity": {k: conflict.get(k) for k in ("paper_id", "canonical_paper_id", "doi", "title") if conflict.get(k)},
                }]
                for key in ("deep_read_material", "supplement_gap_material", "supplement_material", "material"):
                    independent = source.get(key)
                    if isinstance(independent, Mapping) and _saved_card_identity_conflict(source, independent) is not None:
                        source.pop(key, None)
                if _owner_material_has_content({**source, "material_identity_conflict": False}):
                    source.pop("material_identity_conflict", None)
                continue
            previously_conflicted = bool(source.get("material_identity_conflict") or source.get("material_identity_conflicts"))
            source.pop("material_identity_conflict", None)
            source.pop("material_identity_conflicts", None)
            if previously_conflicted:
                source["study_summary_A"] = {}
                source["review_planning_B"] = {}
            a = card.get("general_understanding")
            b = card.get("review_planning")
            if isinstance(a, Mapping) and a:
                source["study_summary_A"] = dict(a)
            if isinstance(b, Mapping) and b:
                source["review_planning_B"] = dict(b)
    return refreshed


_RECOVERY_COMPATIBILITY_FIELDS = (
    "topic_id", "research_question", "chapter", "chapter_plan",
    "candidate_materials", "candidate_navigation",
)


def _owner_cache_projection(value: Any, *, _scientific: bool = False) -> Any:
    """Compare owner-consumed values, excluding only known storage metadata.

    Scientific A/B content, conditions, task text and study dates remain exact.
    This is deliberately scoped to owner/recovery inputs, not every stage.
    """

    operational = {
        "card_path", "reading_path", "snapshot_path", "raw_response_path", "result_path",
        "output_path", "output_dir", "cache_path", "fetched_at", "retrieved_at",
        "saved_at", "generated_at", "created_at", "updated_at",
        "owner_material_resolution",
    }
    scientific = {
        "study_summary_A", "review_planning_B", "conditions", "finding", "findings",
        "content", "question_material", "paragraph_briefs", "required_outputs",
    }
    if isinstance(value, Mapping):
        return {
            key: _owner_cache_projection(child, _scientific=_scientific or key in scientific)
            for key, child in value.items()
            if _scientific or key not in operational
        }
    if isinstance(value, (list, tuple)):
        return [_owner_cache_projection(child, _scientific=_scientific) for child in value]
    return value


def _owner_success_record(path: Path) -> dict[str, Any] | None:
    """Read only validated, provenance-bearing successful owner records."""

    if not path.is_file():
        return None
    try:
        value = _read_json(path)
    except ProgressivePlanError:
        return None
    if (isinstance(value, Mapping) and value.get("status") == "complete"
            and value.get("owner_status") in {"updated", "no_change"}
            and isinstance(value.get("cache_inputs"), Mapping)
            and isinstance(value.get("updated_plan"), Mapping)):
        return dict(value)
    return None


def _recovery_outline_projection(outline: Any) -> Any:
    """Normalize accepted outline shapes without dropping global constraints."""

    if isinstance(outline, list):
        return {"chapters": _outline_chapter_rows(outline)}
    if isinstance(outline, Mapping):
        result = dict(outline)
        if "chapters" in result or "sections" in result:
            result.pop("sections", None)
            result["chapters"] = _outline_chapter_rows(outline)
        elif "shared_outline" in result:
            nested = _recovery_outline_projection(result.pop("shared_outline"))
            if not result:
                return nested
            result["shared_outline"] = nested
        return result
    return None


def _recovery_pool_material(handle: str, row: Mapping[str, Any]) -> dict[str, Any]:
    """Build the current pool's authoritative A/B view for one handle."""

    card = _card_for_candidate(row)
    identity = card.get("paper_identity") if isinstance(card.get("paper_identity"), Mapping) else {}
    a = card.get("general_understanding") if isinstance(card.get("general_understanding"), Mapping) else {}
    b = card.get("review_planning") if isinstance(card.get("review_planning"), Mapping) else {}
    planning = row.get("planning_view") if isinstance(row.get("planning_view"), Mapping) else {}
    return {
        "source_handle": handle,
        "paper_id": _text(row.get("_paper_id") or _canonical_paper_id(row)),
        "card_path": _text(row.get("card_path")),
        "title": _text(identity.get("title") or row.get("title")),
        "doi": _text(identity.get("doi") or row.get("doi")),
        "year": _text(identity.get("year") or row.get("year")),
        "material_depth": _text((row.get("_b_summary") or {}).get("declared_content_depth")),
        "study_summary_A": dict(a),
        "review_planning_B": dict(b),
        "supplement_gap_material": row.get("supplement_gap_material") or {},
        "supplement_gap_materials": row.get("supplement_gap_materials") or [],
        "deep_read_material": row.get("deep_read_material") or {},
        "local_passages": row.get("local_passages") or {},
        "planning_view": dict(planning),
    }


def _refresh_owner_packet_materials(
    packet: dict[str, Any],
    *,
    pool_rows: Sequence[Mapping[str, Any]],
    deep_material_by_paper: Mapping[str, Mapping[str, Any]] | None = None,
) -> None:
    """Refresh only existing material rows, including duplicated candidate views."""

    for key in ("source_materials", "candidate_materials"):
        if key not in packet:
            continue
        packet[key], _ = _resolve_owner_source_materials(
            source_materials=packet.get(key) or [], chapter_plan={}, pool_rows=pool_rows,
            deep_material_by_paper=deep_material_by_paper,
        )
    navigation = packet.get("candidate_navigation")
    if isinstance(navigation, Mapping) and "candidate_materials" in navigation:
        navigation = dict(navigation)
        navigation["candidate_materials"], _ = _resolve_owner_source_materials(
            source_materials=navigation.get("candidate_materials") or [], chapter_plan={}, pool_rows=pool_rows,
            deep_material_by_paper=deep_material_by_paper,
        )
        packet["candidate_navigation"] = navigation


def _owner_consumed_material(value: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize supplement aliases while retaining conflicting consumed text."""

    content = _material_content(value)
    if "deep_read_material" in content:
        content["deep_read_material"] = _compact_reading_material(content["deep_read_material"])
    for canonical, alias in (("supplement_gap_material", "supplement_material"),
                              ("supplement_gap_materials", "supplement_materials")):
        if value.get(alias) in (None, "", [], {}):
            continue
        if canonical not in content:
            content[canonical] = value[alias]
        elif _owner_cache_projection(content[canonical]) != _owner_cache_projection(value[alias]):
            content[alias] = value[alias]
    return content


def _recovery_material_matches(source: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
    """Require the same identity and consumed content before importing a row."""

    for key in ("source_handle", "paper_id", "doi", "title", "year"):
        source_value = _text(source.get(key))
        current_value = _text(current.get(key))
        if source_value and current_value and source_value != current_value:
            return False
    return _owner_cache_projection(_owner_consumed_material(source)) == _owner_cache_projection(_owner_consumed_material(current))


def _strip_recovery_case_suggestions(value: Any) -> Any:
    """Keep the successful plan's scientific content without pending proposals."""

    if isinstance(value, Mapping):
        return {
            key: _strip_recovery_case_suggestions(child)
            for key, child in value.items()
            if key != "case_suggestions"
        }
    if isinstance(value, list):
        return [_strip_recovery_case_suggestions(child) for child in value]
    return value


def _recovery_compare_value(key: str, value: Any) -> Any:
    """Ignore historical pending proposals and material-list bookkeeping."""

    normalized = _strip_recovery_case_suggestions(value)
    if key == "chapter" and isinstance(normalized, Mapping):
        normalized = {
            name: child for name, child in normalized.items()
            if name not in {"source_ids", "source_handles", "excluded_source_ids", "excluded_source_handles", "source_exclusion_notes"}
        }
    return _owner_cache_projection(normalized)


def recover_compatible_chapter_details(
    records: Sequence[Mapping[str, Any]],
    *,
    recovery_root: str | Path,
    current_pool: Sequence[Mapping[str, Any]] = (),
    shared_outline: Any = None,
    output_root: str | Path | None = None,
    chapter_ids: Sequence[str] = (),
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Seed the current in-memory baseline from explicitly named good revisions.

    The source revision's original ``cache_inputs`` are compared with the
    current chapter packet.  Only the source handles used by its updated plan
    are considered.  A missing current row may be restored from the source
    cache only after the current pool proves the same identity and consumed
    material; the restored row comes from current inputs, never stale content.
    The full historical pool and pending case suggestions are never copied.
    """

    source_root = Path(recovery_root).resolve()
    selected = {_text(item) for item in chapter_ids if _text(item)}
    pool_by_handle = {
        _text(row.get("_source_handle")): row
        for row in current_pool
        if isinstance(row, Mapping) and _text(row.get("_source_handle"))
    }
    current_root = Path(output_root).resolve() if output_root else None
    result: list[dict[str, Any]] = []
    report: dict[str, Any] = {
        "status": "complete",
        "source_root": str(source_root),
        "chapters": {},
    }
    for original in records:
        packet = json.loads(json.dumps(original, ensure_ascii=False, default=_json_default))
        chapter = packet.get("chapter") if isinstance(packet.get("chapter"), Mapping) else {}
        chapter_id = _text(chapter.get("chapter_id"))
        if selected and chapter_id not in selected:
            result.append(packet)
            continue
        # Existing packet snapshots cannot overrule explicitly corrected pool
        # material even when every historical required handle is already there.
        _refresh_owner_packet_materials(packet, pool_rows=current_pool)
        entry: dict[str, Any] = {"status": "skipped", "chapter_id": chapter_id}
        revision_root = source_root / "stages" / "affected_chapter_revision"
        revision_path = revision_root / f"{_safe_id(chapter_id)}.json"
        success_path = revision_root / "successful" / revision_path.name
        revision = _owner_success_record(revision_path) if chapter_id else None
        if revision is None and chapter_id:
            revision = _owner_success_record(success_path)
            if revision is not None:
                revision_path = success_path
        if revision is None:
            entry["reason"] = ("source_revision_not_successful" if revision_path.is_file() or success_path.is_file()
                               else "source_successful_revision_missing")
            report["chapters"][chapter_id or "unknown"] = entry
            result.append(packet)
            continue
        cache = revision["cache_inputs"]
        updated = revision["updated_plan"]
        # First reconstruct the same compatible seed. A current owner success
        # is replayed by its own input-aware cache below, never by merely
        # skipping recovery and leaving the coarse chapter plan in its place.
        mismatch = []
        if any(_text(value) and _text(value) != chapter_id for value in
               (revision.get("chapter_id"), updated.get("chapter_id"))):
            mismatch.append("chapter_ownership")
        for key in _RECOVERY_COMPATIBILITY_FIELDS:
            if _recovery_compare_value(key, cache.get(key)) != _recovery_compare_value(key, packet.get(key)):
                mismatch.append(key)
        source_chapter_path = source_root / "stages" / "chapters" / f"{_safe_id(chapter_id)}.json"
        source_packet: Mapping[str, Any] = {}
        if shared_outline is None or not source_chapter_path.is_file():
            mismatch.append("shared_outline_unavailable")
        else:
            try:
                loaded_source_packet = _read_json(source_chapter_path)
                source_packet = loaded_source_packet if isinstance(loaded_source_packet, Mapping) else {}
            except ProgressivePlanError:
                source_packet = {}
            source_outline = _recovery_outline_projection(source_packet.get("shared_outline"))
            current_outline = _recovery_outline_projection(packet.get("shared_outline"))
            expected_outline = _recovery_outline_projection(shared_outline)
            if source_outline is None or current_outline is None or expected_outline is None:
                mismatch.append("shared_outline_unavailable")
            elif source_outline != current_outline or current_outline != expected_outline:
                mismatch.append("shared_outline")
            outline_ids = {_text(row.get("chapter_id") or row.get("id"))
                           for row in _outline_chapter_rows(shared_outline)}
            if outline_ids and chapter_id not in outline_ids:
                mismatch.append("chapter_ownership")
        if mismatch:
            entry["reason"] = "compatibility_mismatch"
            entry["fields"] = mismatch
            report["chapters"][chapter_id] = entry
            result.append(packet)
            continue
        source_materials = {
            _text(row.get("source_handle")): dict(row)
            for row in cache.get("source_materials") or []
            if isinstance(row, Mapping) and _text(row.get("source_handle"))
        }
        # Some successful revision caches carried a compact material subset.
        # The source chapter detail is the same-run original baseline for any
        # required handle omitted from that compact cache; it is still checked
        # against the current packet before the historical row is used.
        for row in source_packet.get("source_materials") or []:
            if isinstance(row, Mapping) and _text(row.get("source_handle")):
                source_materials.setdefault(_text(row.get("source_handle")), dict(row))
        current_materials = {
            _text(row.get("source_handle")): dict(row)
            for row in packet.get("source_materials") or []
            if isinstance(row, Mapping) and _text(row.get("source_handle"))
        }
        recovered_plan = _strip_recovery_case_suggestions(updated)
        required_handles, required_papers = _source_keys_in_value(recovered_plan)
        source_by_paper = {
            _text(row.get("paper_id")): handle
            for handle, row in source_materials.items()
            if _text(row.get("paper_id"))
        }
        by_paper = {
            _text(row.get("paper_id")): handle
            for handle, row in current_materials.items()
            if _text(row.get("paper_id"))
        }
        unresolved_papers = sorted(paper for paper in required_papers if paper not in source_by_paper)
        required_handles.update(source_by_paper[paper] for paper in required_papers if paper in source_by_paper)
        required_handles.update(by_paper[paper] for paper in required_papers if paper in by_paper)
        if unresolved_papers:
            entry["reason"] = "required_material_unavailable"
            entry["paper_ids"] = unresolved_papers
            report["chapters"][chapter_id] = entry
            result.append(packet)
            continue
        material_mismatch = None
        for handle in sorted(required_handles):
            source_row = source_materials.get(handle)
            current_row = current_materials.get(handle)
            if current_row is None and source_row is not None:
                current_handle = by_paper.get(_text(source_row.get("paper_id")))
                current_row = current_materials.get(current_handle) if current_handle else None
            if source_row is None:
                material_mismatch = ("required_material_unavailable", handle)
                break
            if current_row is not None and not _recovery_material_matches(source_row, current_row):
                material_mismatch = ("required_material_identity_or_content_mismatch", handle)
                break
        if material_mismatch:
            entry["reason"], entry["handle"] = material_mismatch
            report["chapters"][chapter_id] = entry
            result.append(packet)
            continue
        missing = sorted(handle for handle in required_handles if handle not in current_materials)
        restored: list[str] = []
        for handle in missing:
            source_row = source_materials.get(handle)
            pool_row = pool_by_handle.get(handle)
            if source_row is None or pool_row is None:
                entry["reason"] = "required_material_unavailable"
                entry["handles"] = missing
                report["chapters"][chapter_id] = entry
                result.append(packet)
                break
            current_row = _recovery_pool_material(handle, pool_row)
            if not _recovery_material_matches(source_row, current_row):
                entry["reason"] = "required_material_identity_or_content_mismatch"
                entry["handle"] = handle
                report["chapters"][chapter_id] = entry
                result.append(packet)
                break
            current_materials[handle] = current_row
            restored.append(handle)
        else:
            packet["source_materials"] = [
                current_materials.get(_text(row.get("source_handle")), dict(row))
                for row in packet.get("source_materials") or []
                if isinstance(row, Mapping)
            ]
            packet["source_materials"].extend(current_materials[handle] for handle in restored)
            packet["chapter_plan"] = recovered_plan
            packet["chapter_recovery"] = {
                "source_root": str(source_root),
                "source_revision": str(revision_path),
                "restored_materials": restored,
                "owner_status": revision.get("owner_status"),
            }
            entry.update({"status": "recovered", "restored_materials": restored,
                          "paragraph_briefs": sum(len(unit.get("paragraph_briefs") or []) for unit in updated.get("units") or [] if isinstance(unit, Mapping))})
            report["chapters"][chapter_id] = entry
            if current_root is not None:
                _atomic_json(current_root / "stages" / "recovered_chapters" / f"{_safe_id(chapter_id)}.json", packet)
            result.append(packet)
    recovered = [item for item in report["chapters"].values() if item.get("status") == "recovered"]
    report["recovered_chapters"] = len(recovered)
    return result, report


def load_original_plan(path: str | Path) -> dict[str, Any]:
    raw = _read_json(Path(path))
    if not isinstance(raw, Mapping):
        raise ProgressivePlanError("plan_must_be_object")
    if isinstance(raw.get("plan"), Mapping):
        if str(raw.get("status") or "").casefold() != "ok":
            raise ProgressivePlanError("plan_wrapper_status_not_ok")
        plan = dict(raw["plan"])
    else:
        plan = dict(raw)
    if not _text(plan.get("question_en") or plan.get("question")):
        raise ProgressivePlanError("plan_question_missing")
    if not isinstance(plan.get("facets"), list) or not plan["facets"]:
        raise ProgressivePlanError("plan_facets_missing")
    return plan


def _canonical_paper_id(row: Mapping[str, Any]) -> str:
    planning = row.get("planning_view") if isinstance(row.get("planning_view"), Mapping) else {}
    identity = planning.get("paper_identity") if isinstance(planning.get("paper_identity"), Mapping) else {}
    return _text(identity.get("canonical_paper_id") or row.get("paper_id") or row.get("canonical_paper_id"))


def _compact_b_record(row: Mapping[str, Any]) -> dict[str, Any]:
    planning = row.get("planning_view") if isinstance(row.get("planning_view"), Mapping) else {}
    identity = planning.get("paper_identity") if isinstance(planning.get("paper_identity"), Mapping) else {}
    return {
        "source_handle": _text(row.get("_source_handle")),
        "title": _text(identity.get("title") or row.get("title")),
        "doi": _text(identity.get("doi") or row.get("doi")),
        "year": _text(identity.get("year") or row.get("year")),
        "material_scope": _text(planning.get("material_scope") or row.get("material_scope")),
        "declared_content_depth": _text(planning.get("declared_content_depth") or row.get("material_depth_label")),
        "planning_summary": planning.get("planning_summary") or "",
        "facet_contributions": planning.get("facet_contributions") or [],
        "scope_interpretation_cautions": planning.get("scope_interpretation_cautions") or [],
        "broader_review_uses": planning.get("broader_review_uses") or [],
        "root_review_note": dict(row.get("root_review_note") or {}),
        "supplement_material_status": _text(row.get("supplement_material_status") or row.get("supplement_status")),
        "supplement_gap_material": row.get("supplement_gap_material") or {},
    }



def _compact_original_plan(plan: Mapping[str, Any]) -> dict[str, Any]:
    """Carry the user's intent, without the search execution/corpus payload."""
    result = {key: plan[key] for key in (
        "question", "question_en", "research_object", "scope", "shared_scope",
        "criteria", "additional_constraints", "ambiguity",
    ) if key in plan}
    result["facets"] = [
        {key: facet[key] for key in ("id", "facet_id", "ask", "question", "scope", "filters", "must_exclude")
         if key in facet}
        for facet in plan.get("facets") or [] if isinstance(facet, Mapping)
    ]
    return result


def _review_guidance(
    level1_outline: Mapping[str, Any], harmonized: Mapping[str, Any],
    improvement: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Keep scope and argument distinct, including legacy missing arguments."""
    improvement = improvement or {}
    scope = next((value for value in (
        improvement.get("finalized_shared_scope"), improvement.get("final_shared_scope"),
        harmonized.get("shared_scope"), level1_outline.get("shared_scope"),
    ) if isinstance(value, Mapping) and value or isinstance(value, str) and value.strip()), {})
    result = {"shared_scope": dict(scope) if isinstance(scope, Mapping) else {"statement": scope.strip()},
              "review_argument": "", "review_argument_status": "missing", "review_argument_source": "missing"}
    for source, value, status in (
        ("whole_plan_improvement", improvement.get("finalized_review_argument"), "calibrated"),
        ("whole_plan_improvement", improvement.get("review_argument"), "calibrated"),
        ("harmonized_scope", harmonized.get("review_argument"), "carried_forward_uncalibrated"),
        ("level1_outline", level1_outline.get("review_argument"), "carried_forward_uncalibrated"),
    ):
        if isinstance(value, Mapping) and value or isinstance(value, str) and value.strip():
            argument = json.dumps(value, ensure_ascii=False, sort_keys=True, default=_json_default) if isinstance(value, Mapping) else value.strip()
            result.update(review_argument=argument, review_argument_status=status, review_argument_source=source)
            break
    return result


def _material_theme_snapshot(
    pool_rows: Sequence[Mapping[str, Any]], deep_materials: Mapping[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Snapshot actual planning content, excluding paths and routing metadata."""
    output = {}
    for row in pool_rows:
        paper_id = _text(row.get("_paper_id") or _canonical_paper_id(row))
        b = row.get("_b_summary") or _compact_b_record(row)
        content = {"review_planning_B": {key: b[key] for key in (
            "planning_summary", "facet_contributions", "scope_interpretation_cautions", "broader_review_uses",
        ) if b.get(key)}, **_material_content(row)}
        deep = (deep_materials or {}).get(paper_id)
        if deep:
            content["deep_read_material"] = _compact_reading_material(deep)
        output[paper_id] = _owner_cache_projection(content)
    return output


def _refresh_material_theme_inventory(
    inventory: Sequence[Any], baseline: Mapping[str, Any], pool_rows: Sequence[Mapping[str, Any]],
    deep_materials: Mapping[str, Any] | None = None,
) -> list[Any]:
    """Append compact, attributed deltas to the existing semantic inventory.

    This is a navigation update, not another planner or a replacement for the
    complete evidence delivered to the affected chapter owner.
    """
    updated = [dict(item) if isinstance(item, Mapping) else item for item in inventory
               if not (isinstance(item, Mapping) and item.get("inventory_origin") == "material_update")]
    current = _material_theme_snapshot(pool_rows, deep_materials)
    for row in pool_rows:
        paper_id = _text(row.get("_paper_id") or _canonical_paper_id(row))
        material = current.get(paper_id) or {}
        if material == baseline.get(paper_id) or not _owner_material_has_content(material):
            continue
        excerpt = json.dumps(material, ensure_ascii=False, sort_keys=True, default=_json_default)
        updated.append({
            "inventory_origin": "material_update", "source_handle": _text(row.get("_source_handle")),
            "paper_id": paper_id, "change": "updated" if paper_id in baseline else "new",
            "material_excerpt": excerpt[:1800], "excerpt_truncated": len(excerpt) > 1800,
            "content_signature": _material_content_signature(material),
        })
    return updated


def _finalize_source_materials(
    inventory: Sequence[Any], pool_rows: Sequence[Mapping[str, Any]],
    deep_materials: Mapping[str, Mapping[str, Any]],
    tool_results: Sequence[Mapping[str, Any]], directed_requests: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Supply complete source-bound material for changed and attempted sources.

    Inventory excerpts remain navigation. An unsuccessful new reading cannot
    erase independently available A/B or accepted earlier reading material.
    """
    by_id = {_text(row.get("_paper_id") or _canonical_paper_id(row)): _text(row.get("_source_handle"))
             for row in pool_rows}
    handles = {_text(row.get("source_handle")) for row in inventory
               if isinstance(row, Mapping) and row.get("inventory_origin") == "material_update"}
    for request in directed_requests:
        handle = by_id.get(_text(request.get("paper_id"))) or _text(request.get("source_handle"))
        if handle:
            handles.add(handle)
    handles.discard("")
    tools = [row for result in tool_results for rows in (result.get("tool_materials_by_chapter") or {}).values()
             for row in rows if isinstance(row, Mapping)]
    sources, _ = _resolve_owner_source_materials(
        source_materials=[], chapter_plan={"source_handles": sorted(handles)},
        pool_rows=pool_rows, deep_material_by_paper=deep_materials, tool_materials=tools,
    )
    return [_case_selection_material_row(row) for row in sources]


def _attach_late_route_materials(
    records: Sequence[Mapping[str, Any]], routing: Mapping[str, Any], pool_rows: Sequence[Mapping[str, Any]],
    deep_materials: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Give newly routed material to its owner before final coordination."""
    routes = [row for row in routing.get("late_source_routes") or []
              if isinstance(row, Mapping) and row.get("route_status") == "assigned"]
    materials = {row["source_handle"]: row for row in _case_selection_material_rows(
        [_text(row.get("source_handle")) for row in routes], records, pool_rows, deep_materials)}
    output = json.loads(json.dumps(records, ensure_ascii=False, default=_json_default))
    for packet in output:
        chapter = packet.get("chapter") or {}
        chapter_id = _text(chapter.get("chapter_id"))
        sources = list(packet.get("source_materials") or [])
        existing = {_text(row.get("source_handle")) for row in sources if isinstance(row, Mapping)}
        for route in routes:
            handle = _text(route.get("source_handle"))
            material = materials.get(handle) or {}
            if chapter_id not in (route.get("chapter_ids") or []) or handle in existing or not _owner_material_has_content(material):
                continue
            sources.append(dict(material))
            existing.add(handle)
            for key, value in (("source_handles", handle), ("source_ids", _text(material.get("paper_id")))):
                if value:
                    chapter[key] = list(dict.fromkeys([*_source_values(chapter.get(key)), value]))
        packet["source_materials"] = sources
    return output

def _chapter_material_changes(
    detail_records: Sequence[Mapping[str, Any]], baseline_detail_records: Sequence[Mapping[str, Any]] | None,
    case_response: Mapping[str, Any] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Compare actual consumed content, preserving the existing late detector."""
    case_response = case_response or {}
    by_chapter_material: dict[str, list[dict[str, Any]]] = {}
    source_materials_by_chapter: dict[str, dict[str, dict[str, Any]]] = {}
    for record in detail_records:
        chapter = record.get("chapter") if isinstance(record.get("chapter"), Mapping) else {}
        chapter_id = _text(chapter.get("chapter_id"))
        if not chapter_id:
            continue
        source_materials_by_chapter[chapter_id] = {
            _text(item.get("source_handle")): dict(item)
            for item in (record.get("source_materials") or [])
            if isinstance(item, Mapping) and _text(item.get("source_handle"))
        }
    baseline_materials_by_chapter: dict[str, dict[str, dict[str, Any]]] = {}
    for record in (baseline_detail_records or detail_records):
        chapter = record.get("chapter") if isinstance(record.get("chapter"), Mapping) else {}
        chapter_id = _text(chapter.get("chapter_id"))
        if not chapter_id:
            continue
        baseline_materials_by_chapter[chapter_id] = {
            _text(item.get("source_handle")): dict(item)
            for item in (record.get("source_materials") or [])
            if isinstance(item, Mapping) and _text(item.get("source_handle"))
        }
    # Compare actual material regardless of whether the case editor chose
    # to mention it. Its labels and repeated contribution text are not a
    # gate on a chapter owner's access to changed content.
    case_notes: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for addition in case_response.get("additions") or []:
        if not isinstance(addition, Mapping):
            continue
        unit_key = _text(addition.get("unit_key"))
        chapter_id = unit_key.split(":", 1)[0] if ":" in unit_key else _text(addition.get("chapter_id"))
        for study in addition.get("studies") or []:
            if isinstance(study, Mapping):
                case_notes.setdefault((chapter_id, _text(study.get("source_handle"))), []).append(dict(study))
    for chapter_id, current_sources in source_materials_by_chapter.items():
        prior_sources = baseline_materials_by_chapter.get(chapter_id, {})
        for handle, current_source in current_sources.items():
            current_content = _owner_consumed_material(current_source)
            prior_content = _owner_consumed_material(prior_sources.get(handle) or {})
            if _owner_cache_projection(current_content) == _owner_cache_projection(prior_content):
                continue
            by_chapter_material.setdefault(chapter_id, []).append({
                "source_handle": handle,
                "studies": case_notes.get((chapter_id, handle), []),
                "source_materials": [dict(current_source)],
                "previous_material": prior_content,
                "content_signature": _material_content_signature(current_content),
            })

    return by_chapter_material


def load_planning_pool(path: str | Path) -> list[dict[str, Any]]:
    source = Path(path)
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    try:
        with source.open("r", encoding="utf-8-sig") as handle:
            for line_number, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                try:
                    raw = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ProgressivePlanError(f"pool_jsonl_invalid:{line_number}") from exc
                if not isinstance(raw, Mapping):
                    raise ProgressivePlanError(f"pool_row_not_object:{line_number}")
                row = dict(raw)
                paper_id = _canonical_paper_id(row)
                if not paper_id:
                    raise ProgressivePlanError(f"pool_paper_id_missing:{line_number}")
                if paper_id in seen:
                    raise ProgressivePlanError(f"pool_duplicate_paper_id:{paper_id}")
                seen.add(paper_id)
                row["_paper_id"] = paper_id
                row["_source_handle"] = f"P{len(rows) + 1:04d}"
                row["_b_summary"] = _compact_b_record(row)
                rows.append(row)
    except OSError as exc:
        raise ProgressivePlanError("pool_unreadable") from exc
    if not rows:
        raise ProgressivePlanError("pool_empty")
    return rows


def _refresh_source_handles(rows: list[dict[str, Any]]) -> dict[str, str]:
    handle_to_id: dict[str, str] = {}
    for index, row in enumerate(rows, start=1):
        paper_id = _canonical_paper_id(row)
        if not paper_id:
            continue
        row["_paper_id"] = paper_id
        handle = _text(row.get("_source_handle")) or f"P{index:04d}"
        row["_source_handle"] = handle
        row["_b_summary"] = _compact_b_record(row)
        handle_to_id[handle] = paper_id
    return handle_to_id


_SOURCE_ALIAS_KEYS = ("source_handle", "handle", "paper_id", "canonical_paper_id")
_EXCLUDED_SOURCE_RE = re.compile(r"^(P\d{4,})(?:\s*[:：]\s*(.*))?$")


def _source_alias_items(value: Any) -> list[tuple[str, str]]:
    if not isinstance(value, Mapping):
        return []
    return [
        (key, normalized)
        for key in _SOURCE_ALIAS_KEYS
        if (normalized := _text(value.get(key)))
    ]


def _resolve_source_handle(value: Any, handle_to_id: Mapping[str, str]) -> str:
    aliases = _source_alias_items(value)
    if aliases:
        # _source_values intentionally supplies no map. Preserve its historical
        # first-alias behavior there; strict identity comparison belongs at the
        # mapped planner/exclusion edge.
        if not handle_to_id:
            return aliases[0][1]
        resolved = [
            (key, raw, str(handle_to_id.get(raw, raw)))
            for key, raw in aliases
        ]
        canonical_id = resolved[0][2]
        if any(item[2] != canonical_id for item in resolved[1:]):
            raise ProgressivePlanError("source_handle_alias_conflict")
        return canonical_id
    if isinstance(value, Mapping):
        return ""
    normalized = _text(value)
    return str(handle_to_id.get(normalized, normalized))


def _source_values(value: Any) -> list[str]:
    if isinstance(value, (str, Mapping)):
        value = [value]
    return list(dict.fromkeys(handle for item in (value or []) if (handle := _resolve_source_handle(item, {}))))


def _merge_source_exclusion_notes(existing: Any, additions: Sequence[Any]) -> list[Any]:
    if isinstance(existing, list):
        notes = list(existing)
    elif existing:
        notes = [existing]
    else:
        notes = []
    for note in additions:
        if note not in notes:
            notes.append(note)
    return notes


def _normalize_exclusion_entries(
    value: Any,
    handle_to_id: Mapping[str, str],
    known_handles: set[str] | None = None,
) -> tuple[list[str], list[Any]]:
    """Resolve only explicit exclusion forms; retain notes and fail closed."""

    items = [value] if isinstance(value, (str, Mapping)) else list(value or [])
    known = set(known_handles or set(handle_to_id))
    reverse = {str(paper_id): handle for handle, paper_id in handle_to_id.items()}
    handles: list[str] = []
    notes: list[Any] = []
    for item in items:
        aliases = _source_alias_items(item)
        if aliases:
            canonical_id = _resolve_source_handle(item, handle_to_id)
            preferred = next(
                (raw for key, raw in aliases if key in {"source_handle", "handle"} and raw in known),
                reverse.get(canonical_id, ""),
            ) or canonical_id
            if preferred not in known:
                raise ProgressivePlanError(f"unknown_excluded_source_handle:{preferred[:80]}")
            handles.append(preferred)
            notes.append(dict(item))
            continue
        raw = _text(item)
        if not raw:
            continue
        if raw in reverse:
            handles.append(reverse[raw])
            continue
        match = _EXCLUDED_SOURCE_RE.fullmatch(raw)
        if not match:
            raise ProgressivePlanError(f"unknown_excluded_source_handle:{raw[:80]}")
        handle, reason = match.group(1), match.group(2)
        if handle not in known:
            raise ProgressivePlanError(f"unknown_excluded_source_handle:{handle}")
        handles.append(handle)
        if reason is not None:
            notes.append(raw)
    return list(dict.fromkeys(handles)), notes

def _resolve_planner_handles(value: Mapping[str, Any], handle_to_id: Mapping[str, str]) -> dict[str, Any]:
    """Translate short prompt handles back to canonical IDs at the local edge."""

    result = json.loads(json.dumps(value, ensure_ascii=False, default=_json_default))
    for key in ("chapter_proposals", "chapters", "harmonized_chapters"):
        for row in result.get(key) or []:
            if not isinstance(row, Mapping):
                continue
            source_values = _source_values(row.get("source_handles") or row.get("source_ids") or row.get("paper_ids"))
            row["source_ids"] = list(dict.fromkeys(_resolve_source_handle(item, handle_to_id) for item in source_values if _text(item)))
            excluded = row.get("excluded_source_handles") or row.get("excluded_source_ids") or []
            if isinstance(excluded, (str, Mapping)):
                excluded = [excluded]
            if excluded:
                excluded_handles, exclusion_notes = _normalize_exclusion_entries(
                    excluded, handle_to_id, set(handle_to_id),
                )
                if exclusion_notes:
                    row["source_exclusion_notes"] = _merge_source_exclusion_notes(
                        row.get("source_exclusion_notes"), exclusion_notes,
                    )
                row["excluded_source_handles"] = excluded_handles
                row["excluded_source_ids"] = list(dict.fromkeys(
                    _resolve_source_handle(item, handle_to_id)
                    for item in excluded_handles if _text(item)
                ))
            if row.get("directed_reads") or row.get("supplement_requests"):
                row.update(_resolve_planner_handles(row, handle_to_id))
    for key in ("directed_reads",):
        for row in result.get(key) or []:
            if isinstance(row, Mapping):
                raw_id = (row.get("source_handle") or row.get("paper_id")
                          or row.get("canonical_paper_id") or row.get("handle"))
                row["paper_id"] = _resolve_source_handle(raw_id, handle_to_id)
    for row in result.get("supplement_requests") or []:
        if not isinstance(row, Mapping):
            continue
        row["known_papers"] = [dict(item) if isinstance(item, Mapping) else {"paper_id": _resolve_source_handle(item, handle_to_id)}
                               for item in row.get("known_papers") or []]
        for candidate in row.get("known_papers") or []:
            if isinstance(candidate, Mapping):
                raw_id = candidate.get("canonical_paper_id") or candidate.get("paper_id") or candidate.get("source_handle")
                candidate["paper_id"] = _resolve_source_handle(raw_id, handle_to_id)
    return result


def _validate_provisional_scope_contract(
    response: Mapping[str, Any], source_handle_map: Mapping[str, str],
) -> None:
    """Reject provisional tool requests that cannot reach a declared owner.

    This is deliberately structural.  It does not judge source relevance or
    scientific content, and it leaves supplement discovery references free to
    identify material outside the current pool.  The response has already been
    persisted by ``_model_stage`` before this check runs, so a rejection keeps
    the paid response available for review and resume.
    """

    diagnostics: list[str] = []
    outline = response.get("provisional_outline")
    outline_rows = _outline_chapter_rows(outline or [])
    declared_ids: list[str] = []
    seen_ids: set[str] = set()
    if not outline_rows:
        diagnostics.append("provisional_outline_missing_or_empty")
    for index, row in enumerate(outline_rows):
        chapter_id = _text(row.get("chapter_id") or row.get("id")) if isinstance(row, Mapping) else ""
        if not chapter_id:
            diagnostics.append(f"provisional_outline[{index}].chapter_id_missing")
            continue
        if chapter_id in seen_ids:
            diagnostics.append(f"provisional_outline[{index}].chapter_id_duplicate:{chapter_id}")
            continue
        seen_ids.add(chapter_id)
        declared_ids.append(chapter_id)
    valid_chapters = set(declared_ids)
    pool_ids = {_text(value) for value in source_handle_map.values() if _text(value)}

    for field in ("supplement_requests", "directed_reads"):
        rows = response.get(field)
        if rows is None:
            continue
        if not isinstance(rows, list):
            diagnostics.append(f"{field}_must_be_array")
            continue
        for index, row in enumerate(rows):
            if not isinstance(row, Mapping):
                diagnostics.append(f"{field}[{index}].entry_must_be_object")
                continue
            owners = row.get("chapter_ids") or row.get("assigned_chapters") or []
            if isinstance(owners, str):
                owners = [owners]
            if row.get("chapter_id"):
                owners = [*owners, row.get("chapter_id")] if isinstance(owners, list) else [row.get("chapter_id")]
            if not isinstance(owners, list) or not owners:
                diagnostics.append(f"{field}[{index}].chapter_ids_missing")
            else:
                for owner in owners:
                    owner_id = _text(owner)
                    if not owner_id:
                        diagnostics.append(f"{field}[{index}].chapter_ids_empty")
                    elif owner_id not in valid_chapters:
                        diagnostics.append(f"{field}[{index}].chapter_ids_unknown:{owner_id}")
            if field == "directed_reads":
                source_value = _text(
                    row.get("paper_id") or row.get("source_handle")
                    or row.get("canonical_paper_id") or row.get("handle")
                )
                if not source_value:
                    diagnostics.append(f"directed_reads[{index}].paper_id_missing")
                elif _resolve_source_handle(source_value, source_handle_map) not in pool_ids:
                    diagnostics.append(f"directed_reads[{index}].paper_id_not_in_current_pool:{source_value}")
    if diagnostics:
        raise ProgressivePlanError("provisional_scope_contract_invalid:" + ";".join(diagnostics))


_SCOPE_POLICY_FIELDS = {"provisional_scope", "cross_chapter_rules", "grouped_screening_notes"}
_SCREENING_POLICY_TEXT_FIELDS = {"group", "group_name", "reason", "use", "note"}


def _authority_digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(",", ":"), allow_nan=False, default=_json_default).encode("utf-8")).hexdigest()


def _saved_planner_candidate_pair(directory: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Verify the existing supervisor pair; approval is deliberately not inferred."""
    directory = Path(directory).resolve()
    request = _read_json(directory / "REQUEST.json")
    response = _read_json(directory / "RESPONSE.json")
    if (not isinstance(request, Mapping) or request.get("schema") != "supervisor.request.v1"
            or not isinstance(response, Mapping) or response.get("schema") != "supervisor.response.v1"
            or response.get("request_sha256") != _authority_digest(request)
            or response.get("result_sha256") != _authority_digest(response.get("result"))):
        raise ProgressivePlanError("provisional_candidate_pair_integrity_invalid")
    for key in ("messages", "kwargs", "profile"):
        if request.get(key + "_sha256") != _authority_digest(request.get(key)):
            raise ProgressivePlanError("provisional_candidate_request_integrity_invalid:" + key)
    raw = response.get("result")
    if not isinstance(raw, Mapping) or raw.get("complete") is not True or raw.get("finish_reason") != "stop":
        raise ProgressivePlanError("provisional_candidate_response_incomplete")
    return dict(request), dict(response)


def _saved_provisional_candidate(
    directory: Path, payload: Mapping[str, Any], settings: Mapping[str, Any],
) -> dict[str, Any]:
    """Import an exact saved own call as candidate evidence, never as approval."""
    directory = Path(directory).resolve()
    request, response = _saved_planner_candidate_pair(directory)
    messages = request.get("messages")
    if (not isinstance(messages, list) or len(messages) != 2
            or messages[0].get("role") != "system" or messages[1].get("role") != "user"):
        raise ProgressivePlanError("provisional_candidate_messages_invalid")
    content = messages[1].get("content") or ""
    prefix = "当前任务：provisional_scope\n"
    if not content.startswith(prefix):
        raise ProgressivePlanError("provisional_candidate_stage_mismatch")
    try:
        original_payload, _ = json.JSONDecoder().raw_decode(content[len(prefix):])
    except (ValueError, TypeError) as exc:
        raise ProgressivePlanError("provisional_candidate_payload_invalid") from exc
    # Deliberately exact: pool membership, every supplied scientific field,
    # original plan and topic must all remain identical for this explicit reuse.
    if original_payload != payload:
        raise ProgressivePlanError("provisional_candidate_inputs_mismatch")
    kwargs = request.get("kwargs") or {}
    expected = {"model": settings["model"], "max_output_tokens": settings["output_tokens"],
                "thinking_budget": settings["thinking_budget"], "thinking": bool(settings["thinking_budget"])}
    if any(kwargs.get(key) != value for key, value in expected.items()):
        raise ProgressivePlanError("provisional_candidate_settings_mismatch")
    raw = response.get("result")
    if not isinstance(raw, Mapping) or raw.get("complete") is not True or raw.get("finish_reason") != "stop":
        raise ProgressivePlanError("provisional_candidate_response_incomplete")
    candidate, telemetry = _parse_planner_response(raw)
    return {"response": candidate, "telemetry": telemetry,
            "candidate_import": {"kind": "saved_own_candidate_only", "quality_acceptance": False,
                "request_path": str(directory / "REQUEST.json"), "response_path": str(directory / "RESPONSE.json"),
                "request_sha256": _authority_digest(request), "response_sha256": _authority_digest(response),
                "original_messages_sha256": request["messages_sha256"],
                "original_settings": expected, "inputs_sha256": _authority_digest(payload)}}


def _provisional_policy_projection(candidate: Mapping[str, Any]) -> dict[str, Any]:
    """Expose editable policy text only; scientific/source records stay local."""
    projection = {key: candidate[key] for key in sorted(_SCOPE_POLICY_FIELDS) if key in candidate}
    if isinstance(projection.get("grouped_screening_notes"), list):
        projection["grouped_screening_notes"] = [
            {key: value for key, value in row.items() if key in _SCREENING_POLICY_TEXT_FIELDS and isinstance(value, str)}
            if isinstance(row, Mapping) else row
            for row in projection["grouped_screening_notes"]
        ]
    return json.loads(json.dumps(projection, default=_json_default))


def _provisional_authority_payload(
    inputs: Mapping[str, Any], candidate_record: Mapping[str, Any],
) -> dict[str, Any]:
    candidate = _stage_response(candidate_record)
    return {"topic_id": inputs.get("topic_id"), "research_question": inputs.get("research_question"),
            "original_plan": inputs.get("original_plan"), "material_use_policy": dict(CURRENT_CITATION_RULES),
            "candidate_policy": _provisional_policy_projection(candidate), "candidate_sha256": _authority_digest(candidate),
            "original_inputs_sha256": _authority_digest(inputs),
            "editable_policy_fields": sorted(_SCOPE_POLICY_FIELDS)}


def _merge_provisional_authority_patch(
    candidate: Mapping[str, Any], record: Mapping[str, Any],
) -> dict[str, Any]:
    """Apply only model-authored policy fields; no scientific/source rewrites."""
    telemetry = record.get("telemetry") or {}
    if telemetry.get("complete") is False or telemetry.get("finish_reason") in {"length", "max_tokens"}:
        raise ProgressivePlanError("provisional_authority_response_incomplete")
    response = _stage_response(record)
    if set(response) - {"status", "policy_patch", "rationale"}:
        raise ProgressivePlanError("provisional_authority_unknown_output_fields")
    status, patch = response.get("status"), response.get("policy_patch")
    if status not in {"updated", "no_change"}:
        raise ProgressivePlanError("provisional_authority_unresolved")
    if not isinstance(patch, Mapping) or not _text(response.get("rationale")):
        raise ProgressivePlanError("provisional_authority_patch_invalid")
    if set(patch) - _SCOPE_POLICY_FIELDS or set(patch) - set(candidate):
        raise ProgressivePlanError("provisional_authority_unknown_patch_fields")
    if (status == "no_change" and patch) or (status == "updated" and not patch):
        raise ProgressivePlanError("provisional_authority_status_patch_mismatch")
    policy = _provisional_policy_projection(candidate)
    merged = json.loads(json.dumps(candidate, default=_json_default))
    for key, value in patch.items():
        if type(value) is not type(candidate[key]):
            raise ProgressivePlanError("provisional_authority_policy_type_changed:" + key)
        if key == "cross_chapter_rules" and (not isinstance(value, list) or any(not isinstance(row, str) for row in value)):
            raise ProgressivePlanError("provisional_authority_cross_chapter_rules_invalid")
        if key == "grouped_screening_notes":
            old = policy[key]
            if not isinstance(value, list) or len(value) != len(old):
                raise ProgressivePlanError("provisional_authority_screening_groups_changed")
            restored = []
            for index, (before, after) in enumerate(zip(old, value)):
                if isinstance(before, str) and isinstance(after, str):
                    restored.append(after)
                    continue
                if not isinstance(before, Mapping) or not isinstance(after, Mapping) or set(before) != set(after):
                    raise ProgressivePlanError("provisional_authority_screening_structure_changed")
                if any(not isinstance(after[field], str) for field in after):
                    raise ProgressivePlanError("provisional_authority_screening_policy_text_invalid")
                # Only the local base knows the frozen keys/source arrays. The
                # model never receives or echoes them, even unchanged.
                row = dict(merged[key][index])
                row.update(after)
                restored.append(row)
            merged[key] = restored
        else:
            merged[key] = json.loads(json.dumps(value, default=_json_default))
    return merged


def _planner_scope_copy(value: Mapping[str, Any], paper_to_handle: Mapping[str, str]) -> dict[str, Any]:
    """Send editorial content; full route inventories stay in the local pool."""
    result = json.loads(json.dumps(value, ensure_ascii=False, default=_json_default))
    for key in ("chapter_proposals", "chapters", "harmonized_chapters"):
        for row in result.get(key) or []:
            if not isinstance(row, Mapping):
                continue
            ids = row.get("source_ids") or row.get("paper_ids") or []
            handles = row.get("source_handles") or [paper_to_handle.get(_text(item), _text(item)) for item in ids]
            row["available_source_count"] = len(set(_source_values(handles)))
            row.pop("source_handles", None)
            excluded = row.get("excluded_source_ids") or row.get("excluded_source_handles") or []
            if isinstance(excluded, str):
                excluded = [excluded]
            if excluded:
                row["excluded_source_handles"] = list(dict.fromkeys(paper_to_handle.get(_text(item), _text(item)) for item in excluded if _text(item)))
            row.pop("source_ids", None)
            row.pop("paper_ids", None)
            row.pop("excluded_source_ids", None)
    return result


def _outline_chapter_rows(outline: Any) -> list[dict[str, Any]]:
    """Read ordinary or mildly nested ordered outline shapes."""
    if isinstance(outline, Mapping):
        candidates = outline.get("chapters") or outline.get("sections") or []
        if not candidates and isinstance(outline.get("shared_outline"), (Mapping, list)):
            return _outline_chapter_rows(outline.get("shared_outline"))
    elif isinstance(outline, list):
        candidates = outline
    else:
        candidates = []
    output: list[dict[str, Any]] = []
    for item in candidates:
        if not isinstance(item, Mapping):
            continue
        if isinstance(item.get("chapter_proposals"), Mapping):
            nested = dict(item["chapter_proposals"])
            nested.setdefault("chapter_id", item.get("chapter_id") or item.get("id"))
            output.append(nested)
        elif isinstance(item.get("chapter_proposals"), list):
            output.extend(dict(row) for row in item["chapter_proposals"] if isinstance(row, Mapping))
        else:
            output.append(dict(item))
    return output


def _compact_routing_outline(outline: Any) -> list[dict[str, str]]:
    return [
        {
            "chapter_id": _text(row.get("chapter_id") or row.get("id")),
            "title": _text(row.get("title") or row.get("chapter_title")),
            "focus": _text(row.get("focus") or row.get("purpose") or row.get("scope") or row.get("question")),
        }
        for row in _outline_chapter_rows(outline)
        if _text(row.get("chapter_id") or row.get("id"))
    ]


def _normalize_proposal_response(response: Mapping[str, Any]) -> dict[str, Any]:
    """Accept the expected chapter list and the observed nested outline wrapper."""
    output = json.loads(json.dumps(response, ensure_ascii=False, default=_json_default))
    rows = output.get("chapter_proposals")
    if isinstance(rows, Mapping):
        rows = [dict(rows)]
    if not isinstance(rows, list):
        rows = []
    if not rows:
        outline = output.get("shared_outline")
        rows = _outline_chapter_rows(outline)
    normalized: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        nested = row.get("chapter_proposals")
        if isinstance(nested, Mapping):
            item = {**dict(nested), **{key: value for key, value in row.items() if key != "chapter_proposals"}}
        else:
            item = dict(row)
        nested_rows = item.get("proposals")
        if nested_rows and not _text(item.get("chapter_id")):
            normalized.extend(dict(child) for child in nested_rows if isinstance(child, Mapping))
        else:
            normalized.append(item)
    output["chapter_proposals"] = normalized
    return output


def _merge_supplement_pool_updates(pool_rows: list[dict[str, Any]], tool_result: Mapping[str, Any], *, preserve_current_material: bool = False) -> list[dict[str, Any]]:
    """Add supplement discoveries and merge their upgraded planning material into B."""

    by_id = {str(row.get("_paper_id")): row for row in pool_rows}
    changed = False
    groups: list[Mapping[str, Any]] = []
    pending: list[Any] = list(tool_result.get("supplement_results") or [])
    pending.extend(tool_result.get("results") or [])
    while pending:
        group = pending.pop(0)
        if not isinstance(group, Mapping):
            continue
        groups.append(group)
        pending.extend(group.get("results") or [])
    candidate_rows: list[Mapping[str, Any]] = []
    for group in groups:
        if group.get("revalidation_rebase_receipt"):
            receipt = _read_json(Path(group["revalidation_rebase_receipt"]))
            pool_path = Path(str(group.get("derived_pool_path") or ""))
            sidecar_path = Path(str(receipt.get("sidecar_path") or ""))
            if (not pool_path.is_file() or not sidecar_path.is_file()
                    or receipt.get("rebased_pool_path") != str(pool_path)
                    or receipt.get("rebased_pool_sha256") != hashlib.sha256(pool_path.read_bytes()).hexdigest()
                    or receipt.get("sidecar_sha256") != hashlib.sha256(sidecar_path.read_bytes()).hexdigest()
                    or receipt.get("attempt_deltas_sha256") != _authority_digest(group.get("revalidated_attempt_deltas") or {})
                    or any(receipt.get(key) is not False for key in ("model_call", "network_call", "card_call", "acquisition_call"))):
                raise ProgressivePlanError("supplement_revalidation_rebase_receipt_invalid")
        candidate_rows.extend(row for row in (group.get("candidate_rows") or []) if isinstance(row, Mapping))
        derived_path = Path(str(group.get("derived_pool_path") or ""))
        if derived_path.is_file():
            try:
                with derived_path.open("r", encoding="utf-8-sig") as handle:
                    candidate_rows.extend(row for line in handle if line.strip() for row in [json.loads(line)] if isinstance(row, Mapping))
            except (OSError, UnicodeError, json.JSONDecodeError):
                continue
    for raw in candidate_rows:
        row = dict(raw)
        paper_id = _canonical_paper_id(row)
        if not paper_id:
            continue
        if paper_id in by_id:
            current = by_id[paper_id]
            incoming_unit = _text(row.get("supplement_source_unit_id"))
            current_unit = _text(current.get("supplement_source_unit_id"))
            incoming_version = int(row.get("supplement_version") or 0)
            current_version = int(current.get("supplement_version") or 0)
            # Each supplement's derived pool also contains unchanged base rows.
            # Do not let a later gap's copy of the base card replace an upgraded
            # card that was returned by an earlier gap.
            incoming_is_upgrade = bool(
                (incoming_unit and (not current_unit or incoming_version > current_version))
                or (isinstance(row.get("supplement_gap_material"), Mapping) and row.get("supplement_gap_material") and not current_unit)
            )
            if incoming_is_upgrade:
                for key in ("card_path", "planning_view", "material_depth_label", "supplement_version", "prior_card_path", "prior_source_unit_ids", "prior_supplement_gap_materials"):
                    if key in row and (not preserve_current_material or key not in {"card_path", "planning_view", "material_depth_label"}):
                        current[key] = row[key]
                if incoming_unit:
                    current["supplement_source_unit_id"] = incoming_unit
            material = row.get("supplement_gap_material")
            prior = current.get("supplement_gap_material")
            # A gap label is an owner/routing label, not a material identity.
            # Complementary changed-output and retry material must coexist;
            # stale derived base rows may add history but cannot reset active B.
            material_rows = [*(current.get("supplement_gap_materials") or []),
                             *(current.get("prior_supplement_gap_materials") or []), prior,
                             *(row.get("supplement_gap_materials") or []),
                             *(row.get("prior_supplement_gap_materials") or []), material]
            distinct = {_material_content_signature(item): dict(item) for item in material_rows
                        if isinstance(item, Mapping) and item}
            if distinct:
                current["supplement_gap_materials"] = list(distinct.values())
            if isinstance(material, Mapping) and material and ((incoming_is_upgrade and not preserve_current_material) or not prior):
                current["supplement_gap_material"] = dict(material)
                current["supplement_material_status"] = row.get("supplement_material_status") or row.get("supplement_status") or "ready"
            if not current_unit and incoming_unit:
                current["supplement_source_unit_id"] = incoming_unit
        else:
            row["_paper_id"] = paper_id
            row["_source_handle"] = ""
            row["_b_summary"] = {}
            history = [*(row.get("supplement_gap_materials") or []),
                       *(row.get("prior_supplement_gap_materials") or []), row.get("supplement_gap_material")]
            distinct = {_material_content_signature(item): dict(item) for item in history if isinstance(item, Mapping) and item}
            if distinct:
                row["supplement_gap_materials"] = list(distinct.values())
            pool_rows.append(row)
            by_id[paper_id] = row
        changed = True
    if changed:
        _refresh_source_handles(pool_rows)
    # Only explicit, locally rebased recovery carries this provenance delta.
    # Normal supplement merges retain their existing material semantics.
    for group in groups:
        if group.get("revalidation_rebase_receipt"):
            for paper_id, attempts in (group.get("revalidated_attempt_deltas") or {}).items():
                if paper_id in by_id:
                    existing = list(by_id[paper_id].get("supplement_attempts") or [])
                    by_id[paper_id]["supplement_attempts"] = existing + [item for item in attempts if item not in existing]
    return pool_rows


def qwen_local_token_counter(tokenizer_path: str | Path = DEFAULT_TOKENIZER_PATH) -> Callable[[bytes, Sequence[Mapping[str, Any]]], int]:
    """Return a local Qwen-family tokenizer counter without downloading assets."""

    path = Path(tokenizer_path)
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    if not path.is_file():
        raise ProgressivePlanError(f"local_tokenizer_missing:{path}")
    try:
        from tokenizers import Tokenizer
    except ImportError as exc:
        raise ProgressivePlanError("tokenizers_package_missing") from exc

    local = threading.local()

    def count(_request_bytes: bytes, messages: Sequence[Mapping[str, Any]]) -> int:
        tokenizer = getattr(local, "tokenizer", None)
        if tokenizer is None:
            tokenizer = Tokenizer.from_file(str(path))
            local.tokenizer = tokenizer
        text = "\n".join(
            f"{_text(message.get('role'))}\n{_text(message.get('content'))}"
            for message in messages
            if isinstance(message, Mapping)
        )
        return len(tokenizer.encode(text).ids)

    return count


def _planner_instructions(stage: str, *, planning_revision: bool = False, chapter_details_mode: str = "") -> str:
    common = (
        "你是学术综述规划编辑。目标是形成有论证主线的长篇综述，规划内容用中文撰写，论文原题和专名可保留原文；不要写成问答清单。"
        "\n\n本规划链只规划综述正文中需要实质展开的知识与分析。全篇开场、向读者宣告综述范围与文章组织、摘要，以及收束全文的最终总结，由正文完成后的独立模块负责，不作为本链路的章节或单元任务；也不要将这些职责换名为“背景”“概述”等章节继续规划。理解后续分析所必需的背景、概念、理论教学、机制、方法比较，以及具有具体问题与分析的未来研究方向，仍属于正文，应按解释需要充分展开。每章应有明确的知识问题或分析任务，不能仅以引入全文或总结全文为目的。本链路仍须确定研究范围、组织视角和章节分工，但这些规划信息不等于需要写成一个入口章节。上述职责归属适用于本链路所有阶段。\n\n"
        "章节组织和比较尺度由研究问题、学科语境与现有材料决定，不预设任何单一研究范式为所有主题的共同模板；理论、概念、方法论和设计研究也应按其实际论证结构组织。"
        "以用户研究问题为中心，提出贯穿全文的组织视角和综合判断，再让不同来源承担解释、比较、例证、背景或发展等职责；不要按论文逐篇复述，也不要让某个局部缺口取代全篇主线。综合判断必须由材料中的联系、差异或演进支撑。"
        "根据研究问题和材料本身判断相关性；材料中的推荐语可能夸大用途，应以来源实际的研究对象或材料、研究设置、方法、比较、结果或论证、验证方式和边界为准。"
        "保留每个来源真实的研究类型、对象、设置、条件、方法、结果和限制。综述的综合、假设或方案不是已观察到的结果。"
        "相关时，综述中报告的原始研究与直接来源享有同等实质使用权。保留报告综述的来源元数据；原始研究身份已解析时，写作者可以直接引用原始研究，不因材料来自专家综述就要求逐句降格或反复标注‘综述转述’，也不要声称读过原始全文或重新获取它。"
        "保留每个报告综述自己的 R# 命名空间；有 source_handle 就使用它，否则原样保留 supplied paper_id 或 reference。短 handle 到规范身份的映射由本地程序完成。证据足够时使用广泛材料，但不要为了凑数量硬塞来源。"
        "区分关联与因果证据、机制或解释、迁移或应用、验证和不确定性；不要把相关关系、作者提出的解释或同一组材料内的支持误写成因果机制、跨设置迁移或独立验证。"
        "有限补充检索没有找到匹配研究，不等于该研究不存在，也不等于整个领域缺乏相关研究或不存在更优路线；未被满足的需求只约束本次可写的结论范围，不得升级为领域层面的缺失判断，也不应让同一缺口反复主导多个章节。只描述现有材料支持的范围，并纠正前面规划中的过度表述。路由摘要与原始 interpretation_limits 冲突时，以原始限制为准。综述题名中的对象或应用也不自动成为其中每项研究的对象和设置。"
        "研究条件必须进入 substantive_point、thesis、synthesis 和 transition 本身；决定含义的研究对象与研究设置随主张、案例和展开关系一起陈述，而不是全部堆进独立的 limitation 字段；不能靠单独的 limitation 字段修补前文过度断言，也不要求每句都填条件表或给所有判断统一加“可能”。对不同对象、设置或比较尺度的材料，保留其不可直接等同之处，不把它们排成脱离条件的效果排名。"
        "章节标题也用中文。Return JSON only."
    )
    stage_specific = {
        "provisional_scope": (
            "Read every item in candidate_pool. It is the complete B pool, not a sample. Screen all items semantically and "
            "build a source-informed theme inventory from the evidence summaries before drafting the provisional scope. "
            "材料充分时追求充分覆盖：背景、具体案例、比较与研究发展材料都得到安排（材料池规模见 pool_row_count）；这是覆盖质量目标，不是计数门槛，绝不为数量塞入无关论文，也不因池小而放弃覆盖。 "
            "Propose a provisional shared scope, central thesis, chapter outline, cross-chapter boundaries, and concise tool "
            "requests. Do not rely on a small prefix or require a per-paper rejection explanation; grouped non-use reasons are fine. "
            "Return keys: review_title, central_question, provisional_scope, material_theme_inventory, provisional_outline "
            "(chapters with chapter_id/title/purpose/question), cross_chapter_rules, grouped_screening_notes, supplement_requests, "
            "directed_reads. Every source request must name source_handle; gaps use gap_id. supplement_requests entries need gap_id, gap_question, "
            "success_criteria, chapter_ids, intended_use (background/mechanism/comparison/quantification/application_outcome/study_design), targeted_queries, optional reuse_plan_facet_ids, known_papers, reviewed_references. targeted_queries are 1-2 compact English keyword queries (object + specific relation) or self-contained English semantic statements, never generic questions without the domain object. "
            "directed_reads entries need paper_id, chapter_ids, questions, required_outputs, knowledge_gap, and a reason."
        ),
        "provisional_authority": (
            "这是已有规划候选的有界范围与材料使用规则协调，不重新规划、不重读材料池，也不核验个别来源。"
            "candidate_policy 只展示你可编辑的政策文字；完整科学候选、章节、主题、取材任务与来源清单由本地程序保留，"
            "不在本请求中展示。不得推测未显示内容、检查来源与主题的一致性或更改来源归组。"
            "对照原研究问题、完整 original_plan 和 material_use_policy，自行检查候选的全局范围、"
            "跨章规则及分组不使用说明。只有用户明确设定的范围可以成为全篇硬性限制；"
            "材料的参数分布、研究类型、来源形式或获取深度不自动授予全篇排除权。"
            "按已提供事实及其实际条件决定可用内容，不从未读材料补造信息，也不按获取标签否定已提供事实。"
            "可依据研究问题保留局部相关性判断；个别来源的用途与可用事实留给后续原生路由读取实际材料判断。"
            "仅修复与上述权威冲突的政策文字，保留已有合理范围与条件边界。"
            "只能修改 provisional_scope、cross_chapter_rules、grouped_screening_notes。"
            "分组数量、顺序和可见字段保持不变，仅可改各组的政策说明文字；未展示的冻结键由程序原样接回。"
            "不得输出来源键、来源编号或任何未展示字段。若修复必须触及未展示内容，返回 unresolved。"
            "返回 {status: updated|no_change|unresolved, policy_patch: {仅实际修改的允许字段}, rationale: 简短依据}。"
            "无冲突时 no_change 且 policy_patch 为空；不能用占位内容或整份重写回答。"
        ),
        "level1_outline": (
            "Finalize the first shared outline using the provisional scope and the actual level-1 supplement and directed "
            "reading results. Explain how successful, partial, failed, or unavailable tool outputs changed chapter scope. "
            "Adapt where evidence is missing; do not request the same missing item repeatedly. Return shared_scope, "
            "shared_outline (ordered chapters), review_argument, source_selection_principles, and unresolved_limits."
        ),
        "source_routing": (
            "本次 candidate_batch 是完整 B 池按顺序分批后的一个批次，不是抽样。逐篇阅读本批次每一篇的 B 规划卡，"
            "将每篇都路由到 L1 共享提纲中适合的章节。判断时检查论文实际研究类型、对象、条件、材料深度与范围解释提醒；"
            "不要只依据宽泛或夸大的用途推荐语。A 卡留给后续章节细化。一个来源可进入多个章节；确实不相关时 chapter_ids 为空并简短说明。"
            "每篇必须返回 source_handle、paper_title、chapter_ids、specific_usable_material。specific_usable_material 用中文写约"
            "80–150 字，指出具体可用事实或比较角度及其在本综述中的用途；不相关来源只需简短解释。不得只挑少数种子文献，"
            "也不得为了覆盖率强行安排无关材料。返回包含 source_routes 数组的 JSON 对象，每个输入 source_handle 恰好出现一次，不增造编号。"
        ),
        "chapter_proposals": (
            "当前调用只负责 chapter 指定的一章；shared_level1_outline 用来理解全篇分工。只返回该章的提案。"
            "source_routing 已由程序完整保留，不要重复抄写全量 source_handles；只在具体案例、比较或排除项中引用必要编号。"
            "把输出集中于论述结构、研究差异、衔接和有价值的缺口。"
            "Use the complete source_routing ledger, which covers every source in the full B pool. Do not discard routed sources "
            "merely because they were not deep-read; the route ledger contains the source-specific A/B facts needed for broad planning. "
            "The L1 outline is an initial direction, not a binding template: correct its thesis, scope, chapter titles or emphasis where "
            "the full routed evidence shows an overclaim, missing context, or better organizing logic, while retaining chapter_id values "
            "where possible so tool requests remain attached. Preserve the broad set of useful source handles assigned by routing; do not "
            "collapse chapters to a few deep-read seed papers. When material supports it, plan a full-length review with broad coverage "
            "across background, concrete cases, comparisons, and developments (the pool size is in candidate_pool_row_count); this is a "
            "coverage aspiration, never a count gate or reason to include irrelevant sources, nor a reason to shrink to a few core papers. "
            "Draft a substantive proposal for each "
            "chapter, including relevant source handles, chapter boundaries, ordered themes, concrete cases/comparisons, "
            "cross-paper synthesis, conditions and limitations, transition logic, and any genuinely necessary tool needs. "
            "Do not silently drop a routed source: when an individual source is genuinely out of scope, name it in "
            "excluded_source_handles with a concise reason; otherwise retain it as writer-available material. "
            "Return chapter_proposals (each with chapter_id, title, purpose, scope, optional excluded_source_handles, substantive_threads, "
            "supplement_requests, directed_reads) and screened_sources with non-use reasons. A source may support multiple "
            "chapters when its evidence actually does so."
        ),
        "harmonize_scope": (
            "论文的完整章节分配由本地程序继承，不要在输出中重抄各章 source_handles/source_ids 清单；"
            "只输出必要的具体研究引用、明确排除项和结构调整。"
            "Act as the central review editor. Reconcile chapter proposals before detailed expansion. Set one shared scope, "
            "ordered outline, chapter boundaries, concepts, terminology, and transitions. Remove overlap and resolve "
            "contradictions between proposals while preserving their broad useful source assignments; do not replace routed literature "
            "with only deep-read seeds. Remove a routed source only when it is explicitly named in excluded_source_handles with a reason; "
            "otherwise inherit it into the coordinated chapter source list. Merge and deduplicate supplement gaps and directed-read tasks by source_handle "
            "while preserving all distinct questions and chapter_ids. Preserve valuable level-1 tool results and do not "
            "reacquire review-reported original full texts. Return shared_outline, chapters (with chapter_id and coordinated "
            "scope), supplement_requests, directed_reads, and harmonization_notes."
        ),
        "finalize_chapter_scope": (
            "本地程序保留此前的论文分配，输出不必重复完整编号清单；集中改好结构与论述任务。"
            "这一阶段只确定每章的范围与主要论述线索，每章约300–600字；具体段落、案例组与大量引用留给下一步章节细化。"
            "Finalize the coordinated chapter scopes after reviewing actual level-2 supplement and directed-reading returns, "
            "including failures, partial results, newly added sources, and upgraded planning material. Update source assignments "
            "and unit emphasis where evidence warrants. Keep the already harmonized boundaries and shared transitions coherent. "
            "Retain routed assignments unless explicitly naming a source_handle in excluded_source_handles with a concise reason. "
            "A failed or rejected reading attempt does not invalidate independently supplied material from that source; "
            "keep each claim with the source and conditions that actually support it. "
            "Any new global exclusion of an evidence type, parameter range, or material form requires an explicit basis in the user-defined scope. "
            "Do not issue new tool requests or repeat missing-material demands. Return shared_outline, chapters (chapter_id, "
            "title, purpose, scope, substantive_threads), and final_scope_notes."
        ),
        "chapter_details": (
            "Prepare this chapter's writer-ready plan from the coordinated shared scope and supplied A/B/deep materials. "
            "The chapter object is your only writing assignment. The shared_outline is a map of OTHER chapters as well, "
            "not a list to reproduce as this chapter's units. Keep this chapter within its purpose and scope; briefly signpost "
            "topics owned by other chapters instead of developing them again. Treat the outline as an editorial "
            "assignment, not a factual source: correct factual or terminology mistakes using the supplied A/B and reading material. "
            "Develop the chapter across the supplied collection, not only a few deeply read examples. Organize useful studies "
            "into concrete case and comparison groups attached to the actual content units; identify what each group contributes. "
            "The writer should receive enough selected cases, contrasts and background sources for a substantial review chapter. "
            "Do not do new research. Return a chapter_plan with a clear thesis, reader objective, ordered substantive units, "
            "specific cases and paper references, cross-paper synthesis, conditions and limitations, and transitions. Every "
            "unit must state (1) its substantive point, (2) the ordered development, (3) concrete studies or cases with "
            "source_handle only (the local program supplies bibliographic identity) together with the research object and "
            "setting that determine what the finding means, (4) what findings agree or conflict and why, (5) evidence "
            "conditions and limits kept with the claims they qualify rather than parked in a separate list, and (6) its "
            "transition. Within each substantial unit, provide paragraph_briefs: an ordered list of "
            "paragraph tasks, each with its specific point, development (the actual comparison or reasoning), and source_handles. "
            "A unit may span several distinct paragraphs; do not reduce a rich theme to 'introduce, discuss, summarize'. "
            "Let useful distinctions in the material determine the number of paragraphs, not a fixed quota. "
            "Keep direct-source references distinct from review-reported references."
        ),
        "chapter_need_analysis": (
            "Inspect each finalized chapter scope for concrete unresolved evidence needs that would materially improve its writer plan. "
            "Use the supplied source-specific material, not source identifiers alone, to decide what is actually missing. Return only high-value, chapter-owned supplement_requests and directed_reads; keep each question narrow and attach chapter_ids. Each supplement needs gap_id, gap_question, success_criteria, intended_use (background/mechanism/comparison/quantification/application_outcome/study_design) and 1-2 targeted_queries (query_type keyword or question, query_text in English). State the domain object and specific relation in every query. Prioritize the few gaps that change the argument or supply a missing comparison; avoid demands for every desirable detail. "
            "Do not repeat a settled level-1 or level-2 request, and return empty arrays when the supplied material is sufficient."
        ),
        "whole_plan_improvement": (
            "Make one light whole-plan improvement pass. Calibrate the supplied review_argument against the actual "
            "material and chapter plans, keeping it distinct from shared_scope (coverage and exclusions). Return a "
            "complete finalized_review_argument, preserving the argument when supported and qualifying or correcting "
            "it when necessary. Do not substitute a scope statement for an argument. Identify only high-value changes to flow, duplication, scope "
            "consistency, terminology, and transitions. Coordinate by actual content: for each important concept, "
            "mechanism or method, say which chapter is its primary place of explanation and what a re-appearance in "
            "another chapter adds for the reader. Judge duplication by explanatory role, not by sentence similarity or "
            "repeated citations: the same paper may legitimately support several chapters with different uses, so do not "
            "remove or reassign content merely because a source or a phrasing recurs. A locally unmet retrieval need only "
            "bounds what the affected chapter can currently conclude; it must not become a field-level absence claim in "
            "any chapter. Do not replace chapter evidence, invent citations, demand new "
            "research, or reopen settled tool gaps. Return concise improvement_notes, cross_chapter_adjustments, "
            "updated_chapter_plans only for small scalar fields such as thesis, title, or reader objective, and small "
            "shared_outline_adjustments. Do not return full chapter plans or units: if unit structure needs revision, "
            "return a concise chapter-level feedback item naming the chapter and the reason, so a separate full chapter "
            "revision can use the complete evidence. Identify every edit by chapter_id and describe the actual replacement "
            "or development needed; the chapter reviser will implement it. When shared guidance changes, optionally return complete finalized_shared_scope and "
            "finalized_harmonization_notes replacements. Do not return or invent citation policy; the program's current "
            "citation_rules remain authoritative."
        ),
        "affected_chapter_revision": (
            "Turn the supplied whole-plan improvement notes into concrete writer-plan edits for the named chapters. "
            "Use the supplied source_materials (the chapter's cited A/B evidence) and related tool_materials to correct "
            "factual, study-type, citation, condition, or limitation mistakes. Treat chapter_feedback as an editorial "
            "request, not as evidence; do not repeat an unsupported claim from it. Return a complete replacement plan "
            "including every existing substantive unit, even when only one unit needs correction. "
            "For broad units that still leave the writer to invent the argument, add ordered paragraph_briefs with point, "
            "development and source_handles. Use the supplied studies to give a concrete comparison, mechanism or example "
            "for each paragraph task, rather than just listing topics. Existing material can support a richer explanation "
            "without new research. Do not let one unanswered retrieval need dominate the review's whole intellectual framing. "
            "Preserve each chapter's evidence, source handles, conditions and limitations, and change only the requested "
            "flow, duplication, scope, terminology, or transition issue. Return chapter_updates, with one item per target "
            "containing chapter_id and a complete updated_plan. Do not add sources, invent findings, or return notes without "
            "an updated_plan."
        ),
        "case_groups": (
            "为已经协调好的写作单元挑选可用文献案例。source_materials 提供本批每篇候选来源的实际材料"
            "（A 概括、B 综述规划，以及已有的精读、补充或本地片段）；阅读全部 source_routing 与 source_materials，"
            "再对照 unit_catalog，挑选材料确实支持本单元的对象、结果、条件或有用对照。"
            "整篇长综述以约150–200篇具有明确用途的独立文献为目标（不是每章或每批的目标，已有案例计入覆盖）；"
            "这是质量目标不是数量门槛：不重复添加已有来源，不为数量塞入无关文献，也不把“只用少数核心论文”当统一规则。"
            "只为具体单元补材料，不改章节结构。"
            "对照已有 cases/supporting_studies 的具体贡献，新论文需补充不同结果、条件、方法、发展阶段或有用对照；仅重复相同概括时留在备选池，additions可为空。"
            "每篇写约30–60字说明这篇材料能帮助本单元解释什么，可以提出拟议综合；"
            "这段文字是具体写作用途，不是论文结果；论文的方法、结果与结论必须来自随附的 A/B、精读或补充材料。"
            "推荐用途不能把类比、方案或其他对象的结果说成本问题的直接实证；material_available 为假的来源没有实际内容，不得凭编号编造用途。"
            "当前调用只负责一个 chapter_id；完整 source_routing 可能已按章节截取，不能据此虚构遗漏来源。"
            "返回 JSON 对象：additions 数组，每项 unit_key、studies 数组（source_handle、contribution）。"
        ),
    }
    stage_text = stage_specific[stage]
    if stage == "chapter_details" and chapter_details_mode == "batch":
        stage_text = (
            "只依据本请求实际提供的材料，以 chapter_plan 字段提交本批局部证据和任务提案，不生成完整章，也不为未提供材料的职责补造案例、数值或结论。"
            "提纲仅列出的来源编号不等于已读证据，保留本批有用发现、条件及原来源绑定。"
            "案例填写 source_handle 及所供原题 source_title，题名仅辅助身份核对，不据题名补推事实。"
        )
    elif stage == "chapter_details" and chapter_details_mode == "merge":
        stage_text = (
            "把各批局部提案整合为完整章节，保留发现、条件、案例与原来源，去重并建立跨批关系。"
            "不得为整章完整性补造未提供研究、数值或因果解释，编号与所供题名对应不变。"
        )
    if planning_revision and stage == "case_groups":
        stage_text = stage_text.replace(
            "每篇写约30–60字说明这篇材料能帮助本单元解释什么，可以提出拟议综合；",
            "每篇写 contribution：约30–60字说明这篇材料能帮助本单元解释什么（具体写作用途），可以提出拟议综合；",
        )
    if planning_revision:
        stage_text = stage_text.replace("跨研究比较和衔接", "有材料依据的论证关系和衔接")
        stage_text = stage_text.replace("what findings agree or conflict and why", "material-supported relations, conditions or limits")
        stage_text = stage_text.replace("finding or argument, comparison, mechanism or example", "finding or argument, mechanism, concept, development or example")
        stage_text = stage_text.replace("a concrete comparison, mechanism or example", "a concrete argument, mechanism, concept or example")
        stage_text = stage_text.replace(
            "Preserve each chapter's evidence, source handles, conditions and limitations, and change only the requested "
            "flow, duplication, scope, terminology, or transition issue.",
            "Preserve each chapter's evidence, source handles, conditions and limitations; where the supplied material shows "
            "that the thesis, scope, terminology, judgment, or unit structure needs correction, implement that owner-level update "
            "instead of treating a short scalar replacement as authoritative.",
        )
        role_directives = {
            "chapter_details": (
                "章节负责人在掌握 A/B/精读材料后建立有材料依据的科学认识、thesis、reader_objective 和具体展开关系。"
                "决定含义的研究对象与研究设置随主张、案例和展开关系一起陈述；limitations 只收尚未随判断说明的剩余边界，"
                "不把条件全堆进去，不逐句填条件表，也不给所有判断统一加“可能”。"
                "工具未回答的需求只约束当前可写结论，不得写成领域缺失或不存在更优路线，也不让同一缺口主导本章结构。"
                "不要求每个单元都比较研究结果，也不要求每次比较都解释 why；材料若只支持概念关系、方法前提、机制、发展、背景、"
                "例证或边界，就按该实际功能组织。只有材料确有可比对象和依据时才比较，并明确比较尺度；没有依据时不得补造差异原因。"
                "相互独立的维度可以并存；除非材料明确支持，不把它们写成互斥且穷尽的二分路径。"
            ),
            "affected_chapter_revision": (
                "章节负责人可以依据 supplied source_materials 和 late material 修正原有 thesis、reader_objective、判断和单位结构；"
                "这些更新必须同时保留原判断与新增材料的边界，不把编辑意见或单一标签当作证据。按材料实际功能组织，不强制比较或解释差异原因。"
                "决定含义的对象与设置随修正后的主张一起保留；未被满足的需求仍只约束可写结论，不升级为领域判断。"
                "相互独立的维度可以并存；除非材料明确支持，不把它们写成互斥且穷尽的二分路径。"
                "案例选择由后续 case_groups 依据随附的实际材料直接补入正文计划；本阶段不接收或采纳 case_suggestions。"
            ),
            "whole_plan_improvement": (
                "全局协调只检查范围、章节分工、衔接和材料影响；对重要概念、机制或方法写明主讲章与再现章各自增加的解释，"
                "按解释职责判断重复——允许同一论文跨章按不同用途复用，不按句子相似或引用重复删内容。"
                "发现实质 thesis/判断变化时输出具体 chapter feedback 交章节负责人落实，协调结论要落到必要章节的更新，不是只列一张建议表；"
                "不要用短 scalar 或 chapter_argument 直接替代章节科学认识。跨章调整保持有界。"
            ),
            "case_groups": (
                "案例扩展只做选材：阅读所附 source_materials 的实际材料，返回来源指针、单元归属和具体写作用途（contribution）；"
                "contribution 只说明该来源在本单元承担的解释、比较、背景或例证职责，不是论文结果。具体科学内容由随附的 A/B、精读或补充材料提供，"
                "本阶段直接把已选案例追加到正文计划，不再等待后续负责人确认。"
            ),
        }
        directive = role_directives.get(stage, (
            "本模式只在显式 opt-in 时启用。章节负责人建立有材料依据的认识；其他角色只能执行其职责并回传具体问题。"
        ))
        stage_text += "\n\n【章节论证模式】" + directive
    if stage == "provisional_authority":
        return stage_text + "\n用中文说明依据，只返回要求的 JSON。"
    return common + "\n\n" + stage_text


def _compact_reading_material(raw: Any) -> Any:
    """Keep extracted content once and only the bibliography it actually uses."""
    if not isinstance(raw, Mapping):
        return raw
    result = dict(raw)
    questions = result.get("question_material")
    if questions:
        result.pop("content", None)
        result.pop("open_questions", None)
    used: set[str] = set()
    def visit(value: Any) -> None:
        if isinstance(value, Mapping):
            for key, item in value.items():
                if key == "reference_ids" and isinstance(item, list):
                    used.update(str(ref) for ref in item)
                else:
                    visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)
    visit(questions or result.get("content") or {})
    if isinstance(result.get("references"), list):
        result["references"] = [ref for ref in result["references"] if isinstance(ref, Mapping) and str(ref.get("reference_id")) in used]
    return result


def _candidate_card_material(candidate: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Return the saved A, B and identity-facing material for one candidate.

    Candidate navigation is allowed to expose a source that was not selected by
    the current chapter.  Reading the existing card here keeps that operation
    local and preserves the same A/B distinction used by the regular chapter
    payload.
    """

    card = _card_for_candidate(candidate)
    a = card.get("general_understanding") if isinstance(card.get("general_understanding"), Mapping) else {}
    b = card.get("review_planning") if isinstance(card.get("review_planning"), Mapping) else {}
    planning = candidate.get("planning_view") if isinstance(candidate.get("planning_view"), Mapping) else {}
    identity = planning.get("paper_identity") if isinstance(planning.get("paper_identity"), Mapping) else {}
    source_identity = {**dict(identity), **{key: candidate[key] for key in ("paper_id", "canonical_paper_id", "doi") if candidate.get(key)}}
    if candidate.get("_paper_id"):
        source_identity["paper_id"] = candidate["_paper_id"]
    conflict = _saved_card_identity_conflict(source_identity, card)
    if conflict is not None:
        a, b = {}, {}
    return dict(a), dict(b), {
        **({"material_identity_conflict": True,
            "material_identity_conflicts": [{"channel": "saved_card", "reason": "source_identity_conflict",
                "card_identity": {k: conflict.get(k) for k in ("paper_id", "canonical_paper_id", "doi", "title") if conflict.get(k)}}]}
           if conflict is not None else {}),
        "title": _text(identity.get("title") or candidate.get("title")),
        "doi": _text(identity.get("doi") or candidate.get("doi")),
        "year": _text(identity.get("year") or candidate.get("year")),
        "material_depth": _text(
            (candidate.get("_b_summary") or {}).get("declared_content_depth")
            if isinstance(candidate.get("_b_summary"), Mapping)
            else planning.get("declared_content_depth")
        ),
    }


def build_local_material_payload(
    candidate: Mapping[str, Any],
    *,
    index: Any | None = None,
    index_path: str | Path | None = None,
    question: str = "",
    hits: Sequence[Any] = (),
    deep_material: Mapping[str, Any] | None = None,
    passages_per_paper: int = 2,
    passage_chars: int = 1200,
) -> dict[str, Any]:
    """Build a bounded, local-only material record for a candidate source.

    The record deliberately contains the saved A/B card and any focused local
    passages supplied by ``PlanningMaterialIndex``.  A caller may also pass a
    previously saved directed-reading result as ``deep_material``.  This is an
    input-construction helper: it never contacts a provider and never upgrades
    an abstract/card into full text.
    """

    a, b, identity = _candidate_card_material(candidate)
    paper_id = _text(candidate.get("_paper_id") or _canonical_paper_id(candidate))
    source_handle = _text(candidate.get("_source_handle"))
    material: dict[str, Any] = {
        "source_handle": source_handle,
        "paper_id": paper_id,
        "title": identity["title"],
        "doi": identity["doi"],
        "year": identity["year"],
        "material_depth": identity["material_depth"],
        "study_summary_A": a,
        "review_planning_B": b,
        "external_calls": 0,
        **{key: identity[key] for key in ("material_identity_conflict", "material_identity_conflicts") if key in identity},
    }
    # Supplement results are persisted on pool rows under the gap-specific
    # names. Keep them in candidate fallback payloads so a selected source
    # does not lose the only substantive material it has.
    if candidate.get("supplement_gap_material"):
        material["supplement_gap_material"] = candidate.get("supplement_gap_material")
        material["supplement_material"] = candidate.get("supplement_gap_material")
    if candidate.get("supplement_gap_materials"):
        material["supplement_gap_materials"] = candidate.get("supplement_gap_materials")
        material["supplement_materials"] = candidate.get("supplement_gap_materials")
    if deep_material and _saved_card_identity_conflict(_candidate_identity(candidate), deep_material) is None:
        material["deep_read_material"] = _compact_reading_material(deep_material)

    bounded_hits: list[dict[str, Any]] = []
    for raw in list(hits)[: max(0, int(passages_per_paper))]:
        if hasattr(raw, "to_dict") and callable(raw.to_dict):
            row = dict(raw.to_dict())
        elif isinstance(raw, Mapping):
            row = dict(raw)
        else:
            continue
        if _text(row.get("paper_id")) and _text(row.get("paper_id")) != paper_id:
            continue
        text = _text(row.get("text"))
        if passage_chars > 0 and len(text) > passage_chars:
            text = text[:passage_chars].rstrip() + "…"
        row["text"] = text
        if isinstance(row.get("best_sentence"), str) and passage_chars > 0:
            row["best_sentence"] = row["best_sentence"][:passage_chars]
        bounded_hits.append(row)
    if bounded_hits:
        material["local_passages"] = {
            "reading_mode": "focused_local_search",
            "question": question,
            "passages": bounded_hits,
            "external_calls": 0,
        }
    if deep_material and isinstance(material.get("deep_read_material"), Mapping):
        material["deep_read_material"] = {
            **dict(material["deep_read_material"]),
            "reading_mode": "focused_local_search",
        }
    if material.get("material_identity_conflict") and _owner_material_has_content({**material, "material_identity_conflict": False}):
        # The card channel was removed above; its diagnostic cannot disqualify
        # independently supplied, compatible reading/supplement content.
        material.pop("material_identity_conflict", None)
    return material


def build_candidate_navigation(
    *,
    chapter: Mapping[str, Any],
    candidates: Mapping[str, Mapping[str, Any]] | Sequence[Mapping[str, Any]],
    source_routes: Sequence[Mapping[str, Any]] = (),
    research_question: str = "",
    index_path: str | Path | None = None,
    candidate_limit: int = 12,
    passages_per_paper: int = 2,
    passage_chars: int = 1200,
    deep_material_by_paper: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Expose bounded candidate navigation and local material access.

    The chapter model receives identities and reasons for the candidates that
    are relevant to this chapter, including relevant sources outside its old
    ``source_ids``.  Only top local hits receive passage content; the complete
    pool is retained by the program and remains reachable through the recorded
    local index and candidate handles.
    """

    if isinstance(candidates, Mapping):
        rows = [row for row in candidates.values() if isinstance(row, Mapping)]
    else:
        rows = [row for row in candidates if isinstance(row, Mapping)]
    by_id = {_text(row.get("_paper_id") or _canonical_paper_id(row)): row for row in rows if _text(row.get("_paper_id") or _canonical_paper_id(row))}
    by_handle = {_text(row.get("_source_handle")): row for row in rows if _text(row.get("_source_handle"))}
    chapter_id = _text(chapter.get("chapter_id") or chapter.get("id"))
    source_ids: set[str] = set()
    for key in ("source_ids", "paper_ids", "source_handles"):
        values = chapter.get(key) or []
        if isinstance(values, str):
            values = [values]
        if isinstance(values, Sequence):
            source_ids.update(_text(value) for value in values if _text(value))
    assigned_ids = {
        _text(row.get("_paper_id") or _canonical_paper_id(row))
        for row in rows
        if _text(row.get("_paper_id") or _canonical_paper_id(row)) in source_ids
        or _text(row.get("_source_handle")) in source_ids
    }
    route_by_handle: dict[str, dict[str, Any]] = {}
    for raw in source_routes:
        if not isinstance(raw, Mapping):
            continue
        handle = _text(raw.get("source_handle") or raw.get("source_id"))
        if handle and handle not in route_by_handle:
            route_by_handle[handle] = dict(raw)
    route_ids: set[str] = set()
    for handle, route in route_by_handle.items():
        chapter_ids = route.get("chapter_ids") or []
        if isinstance(chapter_ids, str):
            chapter_ids = [chapter_ids]
        if chapter_id and chapter_id in {_text(item) for item in chapter_ids} and handle in by_handle:
            route_ids.add(_text(by_handle[handle].get("_paper_id") or _canonical_paper_id(by_handle[handle])))

    parts = [research_question, _text(chapter.get("title")), _text(chapter.get("purpose")), _text(chapter.get("scope"))]
    for key in ("substantive_threads", "themes", "focus", "material_questions"):
        value = chapter.get(key)
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            parts.extend(_text(item.get("point") if isinstance(item, Mapping) else item) for item in value)
        elif value:
            parts.append(_text(value))
    question = " ".join(item for item in parts if item).strip()[:1200]

    hits_by_paper: dict[str, list[Any]] = {}
    card_matches: dict[str, dict[str, Any]] = {}
    search_meta: dict[str, Any] = {"status": "not_requested", "external_calls": 0}
    if index_path:
        try:
            from .planning_material_search import PlanningMaterialIndex, paper_context, search

            with PlanningMaterialIndex(Path(index_path), readonly=True) as index:
                result = search(
                    index,
                    question or _text(chapter_id),
                    top_papers=max(1, int(candidate_limit) * 2),
                    passages_per_paper=max(1, int(passages_per_paper)),
                )
                for hit in result.hits:
                    hits_by_paper.setdefault(_text(hit.paper_id), []).append(hit)
                contexts = paper_context(index, list(hits_by_paper))
                search_meta = {
                    "status": "matched" if result.found else "empty",
                    "question": result.question,
                    "candidate_papers": result.candidate_papers,
                    "matched_papers": result.matched_papers,
                    "index_papers": result.index_papers,
                    "index_segments": result.index_segments,
                    "not_matched_reason": result.not_matched_reason,
                    "paper_contexts": [item.to_dict() for item in contexts],
                    "external_calls": 0,
                }
        except Exception as exc:
            # A missing or stale local index should be visible to the caller,
            # but it must not turn the optional path into an external search.
            search_meta = {"status": "unavailable", "error": type(exc).__name__, "external_calls": 0}

    # A planner run may have saved A/B cards before a SQLite index exists.
    # Reuse those cards as a bounded lexical navigation pass so an unassigned
    # tail source remains discoverable without a network call.  Card matches are
    # never represented as deep/full-text passages.
    if not hits_by_paper:
        try:
            from .planning_material_search import tokenize

            query_tokens = set(tokenize(question))
            for paper_id, candidate in by_id.items():
                a, b, _identity = _candidate_card_material(candidate)
                card_tokens = set(tokenize(json.dumps({"A": a, "B": b}, ensure_ascii=False, default=_json_default)))
                matched = sorted(query_tokens & card_tokens)
                if matched:
                    card_matches[paper_id] = {
                        "score": len(matched) / max(1, len(query_tokens)),
                        "match_terms": matched,
                    }
            if card_matches:
                search_meta = {
                    "status": "card_fallback",
                    "question": question,
                    "candidate_papers": len(card_matches),
                    "matched_papers": len(card_matches),
                    "index_papers": 0,
                    "index_segments": 0,
                    "external_calls": 0,
                }
        except Exception as exc:
            search_meta = {"status": "card_fallback_unavailable", "error": type(exc).__name__, "external_calls": 0}

    hit_order = sorted(
        hits_by_paper,
        key=lambda paper_id: max(
            float(getattr(hit, "score", 0.0) if not isinstance(hit, Mapping) else hit.get("score") or 0.0)
            for hit in hits_by_paper[paper_id]
        ),
        reverse=True,
    )
    card_order = sorted(card_matches, key=lambda paper_id: (-float(card_matches[paper_id]["score"]), paper_id))
    selected_ids: list[str] = []
    for paper_id in [*sorted(assigned_ids), *sorted(route_ids), *hit_order, *card_order]:
        if paper_id and paper_id in by_id and paper_id not in selected_ids:
            selected_ids.append(paper_id)
    limit = max(1, int(candidate_limit))
    # Always retain local-search hits, even if the assigned list is long.  This
    # is what makes a relevant tail candidate reachable without stuffing the
    # entire pool into the prompt.
    must_keep = [paper_id for paper_id in [*hit_order, *card_order] if paper_id in selected_ids]
    keep_ids = list(dict.fromkeys([*must_keep, *selected_ids]))[:limit]

    navigation: list[dict[str, Any]] = []
    candidate_materials: list[dict[str, Any]] = []
    for paper_id in keep_ids:
        candidate = by_id.get(paper_id)
        if not candidate:
            continue
        handle = _text(candidate.get("_source_handle"))
        route = route_by_handle.get(handle, {})
        route_chapters = route.get("chapter_ids") or []
        if isinstance(route_chapters, str):
            route_chapters = [route_chapters]
        a, b, identity = _candidate_card_material(candidate)
        hit_rows = hits_by_paper.get(paper_id, [])
        card_match = card_matches.get(paper_id) or {}
        navigation.append({
            "source_handle": handle,
            "paper_id": paper_id,
            "title": identity["title"],
            "doi": identity["doi"],
            "year": identity["year"],
            "material_depth": identity["material_depth"],
            "assignment": {
                "selected_in_chapter": paper_id in assigned_ids,
                "routed_to_chapter": paper_id in route_ids,
                "routed_chapter_ids": [_text(item) for item in route_chapters if _text(item)],
                "route_status": _text(route.get("route_status")),
            },
            "material_available": {
                "A": bool(a),
                "B": bool(b),
                "deep": bool((deep_material_by_paper or {}).get(paper_id)),
                "passages": bool(hit_rows),
                "local_index": bool(index_path),
            },
            "retrieval": {
                "source": "local_search" if (hit_rows or card_match) else ("chapter_assignment" if paper_id in assigned_ids else "source_routing"),
                "match_terms": sorted({
                    *[term for hit in hit_rows for term in (getattr(hit, "match_terms", ()) if not isinstance(hit, Mapping) else hit.get("match_terms") or [])],
                    *[str(term) for term in card_match.get("match_terms") or []],
                }),
                "score": max(
                    [float(getattr(hit, "score", 0.0) if not isinstance(hit, Mapping) else hit.get("score") or 0.0) for hit in hit_rows]
                    + [float(card_match.get("score") or 0.0), 0.0]
                ),
            },
        })
        if (hit_rows or card_match) and paper_id not in assigned_ids:
            candidate_materials.append(build_local_material_payload(
                candidate,
                hits=hit_rows,
                question=question,
                deep_material=(deep_material_by_paper or {}).get(paper_id),
                passages_per_paper=passages_per_paper,
                passage_chars=passage_chars,
            ))

    unassigned = [row for row in navigation if not row["assignment"]["selected_in_chapter"]]
    return {
        "chapter_id": chapter_id,
        "query": question,
        "candidate_count": len(rows),
        "returned_count": len(navigation),
        "unassigned_relevant_count": len(unassigned),
        "candidates": navigation,
        "candidate_materials": candidate_materials,
        "source_handles": [row["source_handle"] for row in navigation if row.get("source_handle")],
        "omitted_candidate_count": max(0, len(rows) - len(navigation)),
        "local_search": search_meta,
        "access_contract": {
            "material_fields": ["study_summary_A", "review_planning_B", "local_passages", "deep_read_material"],
            "external_calls": 0,
            "unassigned_material_is_optional": True,
        },
    }


def _route_coordinator_adjustments(
    improvement: Mapping[str, Any], chapter_ids: Sequence[str],
) -> dict[str, Any]:
    """Bind model-provided primary/reappearance feedback to its actual owners.

    The coordinator also returns concept-level entries without ``chapter_id``.
    Preserve their words and route only to declared chapter identifiers; the
    provider response remains untouched and no scientific advice is invented.
    """
    output = dict(improvement)
    raw = improvement.get("cross_chapter_adjustments")
    if isinstance(raw, Mapping):
        raw = [({**dict(value), "chapter_id": key} if isinstance(value, Mapping)
                else {"chapter_id": key, "adjustment": value}) for key, value in raw.items()]
    if not isinstance(raw, (list, tuple)):
        return output
    known = list(dict.fromkeys(_text(item) for item in chapter_ids if _text(item)))
    routed = []
    for item in raw:
        if not isinstance(item, Mapping) or _text(item.get("chapter_id") or item.get("id")):
            routed.append(dict(item) if isinstance(item, Mapping) else item)
            continue
        rendered = json.dumps(item, ensure_ascii=False, default=_json_default)
        targets = [chapter_id for chapter_id in known
                   if re.search(r"(?<![A-Za-z0-9_])" + re.escape(chapter_id) + r"(?![A-Za-z0-9_])", rendered)]
        routed.extend([{**dict(item), "chapter_id": chapter_id} for chapter_id in targets]
                      or [dict(item)])
    output["cross_chapter_adjustments"] = routed
    return output


def _share_exact_review_materials(payload: Mapping[str, Any]) -> tuple[dict[str, Any], int]:
    """Share exact repeated context within a coordinator request, without trimming.

    Keep the first complete value in place. Later identical large values use
    an in-request JSON Pointer; paper identity alone never establishes equality.
    Chapters, materials and cached packets themselves remain unchanged.
    """
    seen: dict[str, str] = {}
    references = 0

    def visit(value: Any, pointer: str) -> Any:
        nonlocal references
        if isinstance(value, (Mapping, list, tuple, str)):
            encoded = json.dumps(value, ensure_ascii=False, sort_keys=True,
                                 separators=(",", ":"), default=_json_default)
            if len(encoded) >= 2000:
                if encoded in seen:
                    references += 1
                    return {"$ref": seen[encoded]}
                seen[encoded] = pointer
        if isinstance(value, Mapping):
            return {key: visit(child, pointer + "/" + str(key).replace("~", "~0").replace("/", "~1"))
                    for key, child in value.items()}
        if isinstance(value, (list, tuple)):
            return [visit(child, pointer + "/" + str(index)) for index, child in enumerate(value)]
        return value

    return visit(payload, "#"), references


def _messages_for(stage: str, payload: Mapping[str, Any]) -> list[dict[str, str]]:
    # The global coordinator may see the same full card/answer in several
    # chapters and tool histories. Share exact copies, never scientific fields.
    material_reference_note = ""
    if stage in {"whole_plan_improvement", "finalize_chapter_scope"}:
        payload, shared_count = _share_exact_review_materials(payload)
        if shared_count:
            material_reference_note = (
                "\n材料共享说明：{\"$ref\":\"#/...\"} 指向本请求JSON内首次出现的完整内容，"
                "按JSON Pointer展开阅读（~1表示/，~0表示~），不是缺失材料或外部文件。"
                "引用位置沿用原章节和用途；相同内容共享不代表不同论文身份合并。\n"
            )
    rendered_payload = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=_json_default)
    planning_revision = bool(payload.get("planning_revision_mode"))
    chapter_details_mode = ""
    if stage == "chapter_details":
        if payload.get("chapter_details_merge"):
            chapter_details_mode = "merge"
        elif payload.get("chapter_details_batch"):
            chapter_details_mode = "batch"
    # BODY case additions use one formal contract in both modes.  The
    # contribution is a writing purpose; attached source material remains the
    # authority for scientific facts.
    case_field = "contribution"
    task_output = {
        "chapter_need_analysis": (
            '本轮只做取材任务规划，不生成或复述综述大纲。只返回 {"supplement_requests": [...], "directed_reads": [...]}。'
            "每项必须说明它具体解决哪个章节问题；已有材料能写好则返回空数组。不要返回 chapters、source_ids、论文清单或已有综述正文。"
        ),
        "case_groups": f'本轮只返回 {{"additions": [{{"unit_key": "...", "studies": [{{"source_handle": "...", "{case_field}": "..."}}]}}]}}，不复述输入。',
        "source_routing": '本轮只返回 {"source_routes": [...]}，逐篇给出 source_handle、chapter_ids、specific_usable_material，不重写大纲。',
        "chapter_details": '本轮只返回 {"chapter_plan": {...}}：thesis、reader_objective、units。每个实质单元包含 paragraph_briefs（逐段的point、development、source_handles）、案例对象（source_handle、finding、conditions，含决定含义的研究对象与设置；条件随所属判断陈述，不整体堆入 limitations）、跨研究比较和衔接。不能只列论文编号，也不能用一个宽泛展开句代替逐段任务。不要返回输入的 source_materials 或论文库存清单。',
        "affected_chapter_revision": '只返回 {"chapter_updates": [{"chapter_id": "...", "updated_plan": {...}}]}。updated_plan是完整章节，保留有效论述与案例，并落实反馈。各实质单元给出paragraph_briefs，每段写清point、development、source_handles，让写作者无需重新发明论证。',
        "provisional_scope": (
            '本轮只返回本阶段要求的JSON对象。原研究问题与 original_plan 的用户范围是权威；不要把候选材料池的参数区间、研究对象或证据类型占比，变成用户未指定的全篇硬性排除。'
            '仍可依据单篇材料与研究问题的真实关系作局部相关性判断，并在 grouped_screening_notes 中说明分组的不使用理由；理论、模拟、方法和实验材料按其实际解释、比较或边界用途保留并标明证据边界。'
            'provisional_outline 中每个 chapter_id 必须非空且唯一。supplement_requests 与 directed_reads 的 chapter_ids 必须非空，且每个 ID 都必须出现在 provisional_outline；不得猜测、映射或静默删除未知 owner。'
            'directed_reads 的 paper_id 必须指向 candidate_pool 中已有的来源；supplement_requests 的 known_papers 与 reviewed_references 可以保留池外论文用于发现或背景，不因此拒绝。'
        ),
        "provisional_authority": (
            '只返回 {"status":"updated|no_change|unresolved","policy_patch":{仅实际修改的允许字段},"rationale":"依据"}。'
            '仅协调 candidate_policy 中可见的政策文字；分组数量、顺序、字段及类型保持不变，不输出来源键或编号。'
            '不要返回完整候选，也不要推断或重组未展示内容。'
        ),
    }.get(stage, "请用中文撰写本阶段要求的内容，只返回本阶段的JSON结果，不照抄输入字段。")
    if planning_revision and stage == "chapter_details":
        task_output = '本轮只返回 {"chapter_plan": {...}}：thesis、reader_objective、units。每个实质单元包含 paragraph_briefs（逐段的point、development、source_handles）、案例对象（source_handle、finding、conditions，含决定含义的研究对象与设置；条件随所属判断陈述，不整体堆入 limitations）、论证关系和衔接；按材料实际功能组织，不强制比较或解释差异原因。不能只列论文编号，也不能用一个宽泛展开句代替逐段任务。不要返回输入的 source_materials 或论文库存清单。'
    if planning_revision and stage == "affected_chapter_revision":
        task_output = (
            '本轮只返回 {"status":"updated"或"no_change", "chapter_updates":[{"chapter_id":"...", "updated_plan":{...}}], '
            '"unit_id_remap":{"new_unit_id":["old_unit_id"]}}。updated_plan 是完整章节计划；'
            '若材料和任务无需改变，明确返回 status=no_change 并可复用完整原计划。若拆分或合并单元，所有新单元必须有稳定 unit_id，'
            '并提供显式 unit_id_remap，不能按列表位置猜测对应关系。不要返回只有说明没有 updated_plan 的成功结果。'
        )
    if chapter_details_mode:
        task_output = (
            '本轮只返回 {"chapter_plan": {...}}：thesis、reader_objective、units，范围按当前批次或合成职责执行；'
            '单元包含 paragraph_briefs（point、development、source_handles）与案例（source_handle、source_title、finding、conditions）。'
            'source_title 只使用所供原题，不补造身份或科学事实，不返回输入材料清单。'
        )
        if chapter_details_mode == "merge":
            task_output += ("各批 deferred_sources 是未读任务而非证据，依据各批实际供材来源并集处理，"
                            "保留仍未解决的关联；若完整章节仍必须依赖未读材料则返回 status=unresolved，不补造完成。")
            if payload.get("chapter_merge_finalization"):
                task_output += (
                    "依据实际完整材料与各批提案，处理保存候选中的未决项，返回新的完整章节计划。"
                    "已供应的材料不沿用早批未读标记；局部可明确边界的未知，不等同于整章未完成。"
                    "保留有用任务、条件与来源绑定；关键论述仍缺材料时如实 unresolved，"
                    "不得仅改状态、编造事实或删除有价值任务来通过。"
                )
    system = _planner_instructions(stage, planning_revision=planning_revision, chapter_details_mode=chapter_details_mode)
    system += (
        "\n\n跨领域范围约束：用户研究问题或原研究问题未设定的研究类型、证据形式、研究设置或参数区间，不应仅因成熟度或材料便利而被全篇硬性排除。"
        "理论、模拟、方法和实验材料应按其实际解释或比较用途参与并标明证据边界，同时仍可剔除与研究问题真实无关的来源。"
    )
    repair = payload.get("contract_repair")
    if stage == "affected_chapter_revision" and isinstance(repair, Mapping) and repair.get("version") == 2:
        repair_task = (
            "本次只修复被拒回答的输出合同。chapter_plan 是唯一可编辑的当前完整计划，"
            "chapter_plan.units 是当前单元；chapter_background 及 rejected_responses 仅为完整背景/失败历史，"
            "其中 substantive_threads 不是当前单元，不能把背景章壳或失败回答作为 updated_plan。"
            "保留当前各单元的知识职责、顺序、有效内容、案例和材料边界，不为符合格式减少知识。"
            "保留原有单元ID；原单元没有ID时不要求补ID，不能把新赋ID当作原有ID或编造旧ID映射，"
            "本次不拆合、不替换单元身份。仅依据原材料和原反馈修复交付，不引入新证据。"
            "返回完整 updated_plan，必须有 units 数组及各单元实际内容；"
            "不能把 substantive_threads 机械改名后冒充当前 units，不用空字段或类型示例冒充内容。"
            "无法忠实返回完整结果时明确 unresolved；材料和任务无需变化时可如实 no_change。"
        )
        repair_task += f"当前计划有 {repair.get('current_unit_count')} 个单元，输出 units 保持该数量和知识职责；下面的数组元素仅表示类型。"
        system += "\n\n【当前唯一任务与编辑对象】" + repair_task
        task_output = repair_task + "\n输出结构（仅字段和类型，不是待填科学答案）：" + json.dumps(
            repair.get("output_schema") or {}, ensure_ascii=False, separators=(",", ":"))
    identity_repair = payload.get("chapter_batch_identity_repair")
    if stage == "chapter_details" and isinstance(identity_repair, Mapping):
        repair_task = (
            "本次仅修复本批候选的机器身份合同错误，依据完整原供材料重新核对相关案例的 finding、conditions 及来源绑定，不能只换题名。"
            "保留有效内容与章节任务；本批未供材料的案例可以转为 chapter_plan.deferred_sources："
            "每项含 source_handle、intended_use、reason，明确本批未读，不保留未证实 finding，后续合成仍须按真实材料处理。"
            "返回完整本批 chapter_plan，并返回 repair_actions 数组，对每条 diagnostics.pointer 给出 "
            "{pointer,action:rechecked|rebound|deferred,target_pointer}，target_pointer 指向本次 chapter_plan 中实际案例或 deferred_sources 项；"
            "不可静默删除错误项，不引入新证据；无法忠实修复时返回 status=unresolved。"
        )
        system += "\n\n【当前接口修复】" + repair_task
        task_output = repair_task
    authority_tail = ""
    if stage in {"provisional_scope", "provisional_authority"}:
        # Restore the actual authority after the potentially very large pool,
        # rather than only pointing back to its distant field name.
        authority_tail = "\n\n【用户范围与材料使用权威】" + json.dumps({
            "research_question": payload.get("research_question"),
            "original_plan": payload.get("original_plan"),
            "material_use_policy": dict(CURRENT_CITATION_RULES),
        }, ensure_ascii=False, separators=(",", ":"), default=_json_default)
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": "当前任务：" + stage + "\n" + material_reference_note + rendered_payload + "\n\n【本轮交付】" + task_output + authority_tail},
    ]


def _planner_call_settings(planner: Any, stage: str, *, config: Any = None) -> dict[str, Any]:
    """Use the same effective allowances for calls, context estimates and caches.

    Stage selection only changes the model. Budget flags apply to every planner
    stage, including routing, chapter batches, cases and owner revisions.
    """
    model_field = "chapter_model" if stage in {"chapter_details", "case_groups"} else "model"
    config_model_field = "chapter_model" if model_field == "chapter_model" else "planner_model"
    default_model = DEFAULT_READER_MODEL if model_field == "chapter_model" else DEFAULT_PLANNER_MODEL
    model = getattr(planner, model_field, getattr(config, config_model_field, default_model))
    output = int(getattr(planner, "output_tokens", getattr(config, "planner_output_tokens", DEFAULT_PLANNER_OUTPUT_TOKENS)))
    thinking = int(getattr(planner, "thinking_budget", getattr(config, "thinking_budget", DEFAULT_PLANNER_THINKING_BUDGET)))
    if thinking < 0:
        raise ProgressivePlanError("thinking_budget_must_be_nonnegative")
    return {"model": model, "output_tokens": max(64, output), "thinking_budget": thinking}


_LEVEL1_TOOL_NEED_ID_SUFFIX = re.compile(r"^(?P<base>N[^-]+)-(?P<suffix>[0-9a-f]{16,})$")
_LEVEL1_TOOL_MATERIAL_KEYS = {
    "source_units", "usable_content", "useful_material", "auxiliary_material",
    "question_material", "materials", "source_materials", "candidate_rows", "material",
    "evidence", "citation_anchors", "findings", "finding", "conditions", "limitations",
    "answer", "limits",
}


def _level1_tool_need_id_projection(value: Any) -> Any:
    """Drop only the run-derived suffix from a tool need id.

    Need ids are orchestration metadata.  This helper is deliberately called
    only below ``actual_tool_results``; scientific ids and task payloads keep
    their exact values.
    """
    if not isinstance(value, str):
        return value
    match = _LEVEL1_TOOL_NEED_ID_SUFFIX.fullmatch(value)
    return match.group("base") if match else value


def _level1_tool_feedback_has_material(value: Any) -> bool:
    """Recognize retained tool material without treating paths/status as evidence."""
    if isinstance(value, Mapping):
        for key, item in value.items():
            if str(key) in _LEVEL1_TOOL_MATERIAL_KEYS and item not in (None, "", [], {}):
                return True
        status = str(value.get("status") or "").casefold()
        # A completed scientific result must remain a compatibility boundary
        # even when its material is represented by a separate consumer field.
        # Wrapper records with nested ``results`` use process status only and
        # are intentionally judged by their nested records instead.
        if status in {"fulfilled", "answered", "partial", "supporting"}:
            return True
        if (status in {"complete", "completed"}
                and "results" not in value
                and any(key in value for key in (
                    "gap_id", "gap_question", "answer", "finding", "findings",
                    "conditions", "evidence", "citation_anchors", "material",
                ))):
            return True
        return any(_level1_tool_feedback_has_material(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_level1_tool_feedback_has_material(item) for item in value)
    return False


def _level1_tool_feedback_projection(
    payload: Mapping[str, Any],
    *,
    stage: str = "level1_outline",
    feedback_key: str = "actual_tool_results",
) -> tuple[dict[str, Any], dict[str, int]] | None:
    """Project retry bookkeeping for the narrow outline/scope cache seam.

    The projection is intentionally limited to explicit tool feedback.  It
    normalizes run-derived need-id suffixes, removes exact duplicate source
    rows in tool material, and omits attempts which contain no material.  The
    original payload and all attempts remain persisted; this projection is
    only a proof that the saved model input is unchanged.  ``stage`` and
    ``feedback_key`` are explicit so the same proof can serve the harmonized
    scope input without treating arbitrary payload fields as retry metadata.
    """
    if stage not in {"level1_outline", "harmonized_scope"} or not feedback_key:
        return None
    actual = payload.get(feedback_key) if isinstance(payload, Mapping) else None
    if not isinstance(actual, Mapping):
        return None

    projected = json.loads(json.dumps(payload, ensure_ascii=False, default=_json_default))
    stats = {
        "normalized_need_ids": 0,
        "deduplicated_source_rows": 0,
        "ignored_material_free_attempts": 0,
    }

    def normalize_tool_value(value: Any) -> Any:
        if isinstance(value, Mapping):
            normalized: dict[str, Any] = {}
            for key, item in value.items():
                if str(key) == "need_id":
                    replacement = _level1_tool_need_id_projection(item)
                    if replacement != item:
                        stats["normalized_need_ids"] += 1
                    item = replacement
                normalized[str(key)] = normalize_tool_value(item)
            return normalized
        if isinstance(value, list):
            return [normalize_tool_value(item) for item in value]
        return value

    tool_results = normalize_tool_value(actual)
    supplement_results = tool_results.get("supplement_results")
    if isinstance(supplement_results, list):
        retained = [item for item in supplement_results if _level1_tool_feedback_has_material(item)]
        stats["ignored_material_free_attempts"] = len(supplement_results) - len(retained)
        tool_results["supplement_results"] = retained

    by_chapter = tool_results.get("tool_materials_by_chapter")
    if isinstance(by_chapter, Mapping):
        for chapter, rows in list(by_chapter.items()):
            if not isinstance(rows, list):
                continue
            normalized_rows: list[Any] = []
            for row in rows:
                if isinstance(row, Mapping) and isinstance(row.get("sources"), list):
                    row = dict(row)
                    sources: list[Any] = []
                    seen_sources: set[str] = set()
                    for source in row["sources"]:
                        source_key = json.dumps(source, ensure_ascii=False, sort_keys=True,
                                                separators=(",", ":"), default=_json_default)
                        if source_key in seen_sources:
                            stats["deduplicated_source_rows"] += 1
                            continue
                        seen_sources.add(source_key)
                        sources.append(source)
                    row["sources"] = sources
                normalized_rows.append(row)
            by_chapter[chapter] = normalized_rows

    projected[feedback_key] = tool_results
    return projected, stats


def _directed_reader_settings(config: ProgressivePlannerConfig) -> dict[str, Any]:
    from .directed_reading import directed_reader_runtime_config

    settings = directed_reader_runtime_config(model=config.reader_model,
        max_output_tokens=config.chapter_output_tokens, thinking_budget=config.reader_thinking_budget)
    if config.local_formula_config_path is not None:
        from .local_formula_materials import local_formula_profile_hash
        settings["local_formula_config_sha256"] = local_formula_profile_hash(config.local_formula_config_path)
    return settings


def _planning_helper_settings(config: ProgressivePlannerConfig) -> dict[str, Any]:
    from .planning_supplement import planning_helper_runtime_config

    settings = planning_helper_runtime_config()
    settings["local_triage"].update(model=config.material_triage_model,
        json_mode=config.material_triage_model == "qwen3.7-flash",
        stream=config.material_triage_model != "qwen3.7-flash")
    settings["query_refinement"] = {"model": config.reader_model, "thinking": True,
        "thinking_budget": QUERY_REFINEMENT_THINKING_BUDGET,
        "max_output_tokens": QUERY_REFINEMENT_OUTPUT_TOKENS}
    return settings


def _directed_material_runtime_compatible(material: Mapping[str, Any], config: ProgressivePlannerConfig,
                                          explicit_prior_ids: set[str] | None = None) -> bool:
    # Explicit prior-reading inputs are deliberate historical material reuse,
    # separately labeled by the caller; automatic caches require exact limits.
    return (material.get("runtime_config") == _directed_reader_settings(config)
            or _text(material.get("paper_id")) in (explicit_prior_ids or set()))


def _chapter_details_capacity(
    planner: Any,
    payload: Mapping[str, Any],
    *,
    max_input: int = MAX_INPUT_TOKENS,
    max_total: int = 1_000_000,
) -> dict[str, Any] | None:
    """Estimate a complete chapter-details request using the live planner settings.

    The ordinary injected test planners do not need a tokenizer.  They keep
    the legacy call path, while the real ``QwenProgressivePlanner`` exposes
    the same counter/output settings used by its provider preflight.
    """

    counter = getattr(planner, "counter", None)
    if not callable(counter):
        return None
    settings = _planner_call_settings(planner, "chapter_details")
    output_tokens = settings["output_tokens"]
    thinking_tokens = settings["thinking_budget"]
    messages = _messages_for("chapter_details", payload)
    local_tokens = int(counter(b"", messages))
    estimated_input = int(math.ceil(local_tokens * TOKEN_MARGIN_MULTIPLIER) + TOKEN_FRAMING_MARGIN)
    total_context = estimated_input + output_tokens + thinking_tokens
    return {
        "message_tokens": local_tokens,
        "estimated_input": estimated_input,
        "output_tokens": output_tokens,
        "thinking_tokens": thinking_tokens,
        "total_context": total_context,
        "input_ok": estimated_input <= int(max_input),
        "total_ok": total_context < int(max_total),
        "fits": estimated_input <= int(max_input) and total_context < int(max_total),
    }


def _chapter_details_weight(counter: Callable[..., int], row: Mapping[str, Any]) -> int:
    encoded = json.dumps(row, ensure_ascii=False, separators=(",", ":"), default=_json_default)
    return max(1, int(counter(b"", [{"role": "user", "content": encoded}])))


def _chapter_details_partitions(
    rows: Sequence[Mapping[str, Any]], weights: Sequence[int], count: int,
) -> list[list[dict[str, Any]]]:
    """Split ordered source rows into near-equal weighted complete-record batches."""

    target_count = max(1, min(int(count), len(rows)))
    total = sum(int(weight) for weight in weights)
    prefix = [0]
    for weight in weights:
        prefix.append(prefix[-1] + int(weight))
    output: list[list[dict[str, Any]]] = []
    start = 0
    for index in range(target_count):
        remaining_rows = len(rows) - start
        remaining_parts = target_count - index
        if remaining_rows <= 0:
            break
        if remaining_parts == 1:
            end = len(rows)
        else:
            target = total * (index + 1) / target_count
            end = start + 1
            best = abs(prefix[end] - target)
            for candidate in range(start + 1, len(rows) - (remaining_parts - 1) + 1):
                difference = abs(prefix[candidate] - target)
                if difference < best:
                    end, best = candidate, difference
        output.append([dict(row) for row in rows[start:end]])
        start = end
    if start < len(rows):
        output[-1].extend(dict(row) for row in rows[start:])
    return output


def _chapter_details_batch_payload(
    payload: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    *,
    index: int,
    count: int,
) -> dict[str, Any]:
    """Make one complete-record payload without dropping candidate material."""

    batch = json.loads(json.dumps(dict(payload), ensure_ascii=False, default=_json_default))
    batch_rows = [dict(row) for row in rows]
    batch["source_materials"] = batch_rows
    handles = {_text(row.get("source_handle")) for row in batch_rows if _text(row.get("source_handle"))}
    all_source_handles = {
        _text(row.get("source_handle"))
        for row in (payload.get("source_materials") or [])
        if isinstance(row, Mapping) and _text(row.get("source_handle"))
    }
    candidates = []
    for candidate in payload.get("candidate_materials") or []:
        if not isinstance(candidate, Mapping):
            continue
        handle = _text(candidate.get("source_handle"))
        if handle in handles or (index == 1 and (not handle or handle not in all_source_handles)):
            candidates.append(dict(candidate))
    batch["candidate_materials"] = candidates
    batch["chapter_details_batch"] = {
        "index": index,
        "count": count,
        "source_handles": sorted(handles),
        "complete_source_records": True,
        "not_full_chapter": count > 1,
    }
    return batch


def _chapter_details_adaptive_batches(
    planner: Any,
    payload: Mapping[str, Any],
    *,
    chapter_id: str = "chapter",
    input_target_tokens: int | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build dynamic source batches and exact-check every complete request."""

    counter = getattr(planner, "counter", None)
    if input_target_tokens is not None and int(input_target_tokens) <= 0:
        raise ProgressivePlanError("chapter_details_input_target_must_be_positive")
    if not callable(counter):
        raise ProgressivePlanError("chapter_details_capacity_counter_unavailable")
    rows = [dict(row) for row in payload.get("source_materials") or [] if isinstance(row, Mapping)]
    if not rows:
        raise ProgressivePlanError("chapter_details_fixed_context_exceeds_capacity")
    weights = [_chapter_details_weight(counter, row) for row in rows]
    base = _chapter_details_batch_payload(payload, [], index=1, count=1)
    base_capacity = _chapter_details_capacity(planner, base)
    if base_capacity is None or not base_capacity["fits"]:
        # A fixed envelope with no source records cannot be made smaller by
        # partitioning.  Stop before any paid request.
        raise ProgressivePlanError("chapter_details_fixed_context_exceeds_capacity")
    if input_target_tokens is not None and base_capacity["estimated_input"] > int(input_target_tokens):
        raise ProgressivePlanError("chapter_details_fixed_context_exceeds_quality_target")
    input_limit = min(MAX_INPUT_TOKENS, 999_999 - base_capacity["output_tokens"] - base_capacity["thinking_tokens"])
    if input_target_tokens is not None:
        input_limit = min(input_limit, int(input_target_tokens))
    available = max(1, int((input_limit - TOKEN_FRAMING_MARGIN) / TOKEN_MARGIN_MULTIPLIER) - base_capacity["message_tokens"])
    initial_count = max(2, math.ceil(sum(weights) / available))
    initial_count = min(initial_count, len(rows))
    for count in range(initial_count, len(rows) + 1):
        partitions = _chapter_details_partitions(rows, weights, count)
        packages = [
            _chapter_details_batch_payload(payload, part, index=index, count=len(partitions))
            for index, part in enumerate(partitions, start=1)
        ]
        for index, package in enumerate(packages, start=1):
            package["call_id"] = f"chapter-details-batch:{_safe_id(chapter_id)}:{index}:{len(packages)}"
        estimates = [_chapter_details_capacity(planner, package) for package in packages]
        if input_target_tokens is not None:
            for estimate in estimates:
                if estimate is not None:
                    estimate.update(quality_target_input_tokens=int(input_target_tokens),
                                    quality_target_met=estimate["estimated_input"] <= int(input_target_tokens))
        if all(estimate is not None and estimate["fits"] and estimate.get("quality_target_met", True) for estimate in estimates):
            return packages, [dict(estimate) for estimate in estimates if estimate is not None]
        for part, estimate in zip(partitions, estimates):
            if len(part) == 1 and estimate is not None:
                if not estimate["fits"]:
                    raise ProgressivePlanError("chapter_details_source_record_exceeds_capacity")
                if not estimate.get("quality_target_met", True):
                    raise ProgressivePlanError("chapter_details_source_record_exceeds_quality_target")
    raise ProgressivePlanError("chapter_details_source_batches_exceed_capacity")


def _chapter_details_cache_signature(payload: Mapping[str, Any], *, planner: Any = None) -> str:
    clean = dict(payload)
    clean.pop("call_id", None)
    settings = _planner_call_settings(planner, "chapter_details")
    messages = _messages_for("chapter_details", clean)
    return _material_content_signature({
        "contract": "chapter_details.batch.v2",
        "model": settings["model"],
        "output_tokens": settings["output_tokens"],
        "thinking_tokens": settings["thinking_budget"],
        "messages": messages,
    })


def _chapter_details_record_error(record: Any) -> str:
    """Check the adaptive output envelope, not its scientific completeness.

    A successful provider response is not necessarily a successful chapter.
    Keep this check off the ordinary unsplit path, and apply it to saved
    records as well as new responses so an old empty merge cannot resume.
    """

    if not isinstance(record, Mapping) or not isinstance(record.get("response"), Mapping):
        return "missing_chapter_plan"
    response = record["response"]
    plan = response.get("chapter_plan", response)
    if not isinstance(plan, Mapping) or not plan:
        return "missing_chapter_plan"
    telemetry = record.get("telemetry") if isinstance(record.get("telemetry"), Mapping) else {}
    for value in (record, response, plan, telemetry):
        status = _text(value.get("status")).casefold()
        if status in {"failed", "error", "partial", "unresolved", "incomplete", "blocked", "cancelled", "canceled"}:
            return "response_status:" + status
        if value.get("complete") is False:
            return "incomplete_response"
        if _text(value.get("finish_reason")).casefold() in {"length", "max_tokens", "max_output_tokens", "content_filter", "error"}:
            return "incomplete_response"
    units = _chapter_units(plan)
    if not units or any(not isinstance(unit, Mapping) for unit in units):
        return "missing_substantive_units"

    def has_content(value: Any) -> bool:
        if isinstance(value, str):
            return bool(value.strip())
        if isinstance(value, Mapping):
            return any(has_content(child) for key, child in value.items() if key not in {
                "unit_id", "id", "title", "source_handle", "source_handles", "source_ids", "paper_id", "paper_ids",
            })
        if isinstance(value, list):
            return any(has_content(child) for child in value)
        return False

    # Identifiers, headings and source inventories alone do not constitute a
    # substantive chapter.  This is a minimum content gate, not a quota or a
    # new semantic judge of whether the supplied findings are sufficient.
    if not any(has_content(unit.get(key)) for unit in units for key in (
        "substantive_point", "point", "claim", "development", "ordered_development", "paragraph_briefs",
    )):
        return "missing_substantive_units"
    return ""


def _chapter_case_title_key(value: Any) -> str:
    value = unicodedata.normalize("NFKC", _text(value)).translate(str.maketrans("‐‑‒–—−", "------"))
    return " ".join(value.split()).casefold().rstrip(".。")


def _chapter_supplied_identities(payload: Mapping[str, Any]) -> dict[str, list[dict[str, str]]]:
    """Only actual material records grant evidence identity, never task references."""
    identities: dict[str, list[dict[str, str]]] = {}

    def add(row: Any, pointer: str) -> None:
        if not isinstance(row, Mapping):
            return
        handle, title = _text(row.get("source_handle")), _text(row.get("title"))
        if handle and title:
            identities.setdefault(handle, []).append({"title": title, "pointer": pointer})

    channels = [(field, payload.get(field) or []) for field in ("source_materials", "candidate_materials")]
    navigation = payload.get("candidate_navigation")
    if isinstance(navigation, Mapping):
        channels.append(("candidate_navigation/candidate_materials", navigation.get("candidate_materials") or []))
    def has_actual_material(row: Mapping[str, Any]) -> bool:
        """Use the owner material gate while retaining legacy field aliases."""
        if _owner_material_has_content(row):
            return True
        aliases = {}
        if row.get("planning_material") not in (None, "", [], {}):
            aliases["review_planning_B"] = row.get("planning_material")
        if row.get("finding") not in (None, "", [], {}):
            aliases["usable_content"] = row.get("finding")
        return bool(aliases) and _owner_material_has_content({**dict(row), **aliases})

    for field, rows in channels:
        for index, row in enumerate(rows):
            if isinstance(row, Mapping) and has_actual_material(row):
                add(row, f"#/{field}/{index}")
    for index, tool in enumerate(payload.get("new_tool_materials") or []):
        # A failed later attempt can still carry valid earlier accepted content.
        if isinstance(tool, Mapping) and tool.get("usable_content"):
            for source_index, row in enumerate(tool.get("sources") or []):
                add(row, f"#/new_tool_materials/{index}/sources/{source_index}")
    return identities


def _chapter_case_identity_errors(record: Mapping[str, Any], payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    identities = _chapter_supplied_identities(payload)
    plan = _stage_response(record)
    plan = plan.get("chapter_plan", plan)
    errors = []
    for unit_index, unit in enumerate(_chapter_units(plan)):
        if not isinstance(unit, Mapping):
            continue
        for case_index, case in enumerate(unit.get("cases") or []):
            pointer = f"#/chapter_plan/units/{unit_index}/cases/{case_index}"
            if not isinstance(case, Mapping):
                errors.append({"pointer": pointer, "code": "case_not_object"})
                continue
            handle, title = _text(case.get("source_handle")), _text(case.get("source_title"))
            supplied = identities.get(handle, [])
            keys = {_chapter_case_title_key(row["title"]) for row in supplied}
            code = ("missing_case_handle" if not handle else "unsupplied_case_handle" if not supplied
                    else "conflicting_supplied_identity" if len(keys) != 1 else "missing_case_title" if not title
                    else "case_title_mismatch" if _chapter_case_title_key(title) not in keys else "")
            if code:
                errors.append({"pointer": pointer, "code": code, "source_handle": handle,
                               "supplied_identity": supplied})
    return errors


def _saved_chapter_batch_candidate(manifest_path: Path | None, package: Mapping[str, Any], *,
                                   chapter_id: str, signature: str, planner: Any) -> dict[str, Any] | None:
    if manifest_path is None:
        return None
    manifest = _read_json(manifest_path)
    if not isinstance(manifest, Mapping) or manifest.get("schema") != "optomind.chapter_batch_candidate_recovery.v1":
        raise ProgressivePlanError("chapter_batch_candidate_manifest_invalid")
    rows = [row for row in manifest.get("candidates", []) if isinstance(row, Mapping)
            and row.get("chapter_id") == chapter_id and row.get("batch_signature") == signature]
    if not rows:
        return None
    if len(rows) != 1:
        raise ProgressivePlanError("chapter_batch_candidate_manifest_conflict")
    row = rows[0]
    directory = Path(row["gate_path"]).resolve()
    for name, field in (("REQUEST.json", "request_sha256"), ("RESPONSE.json", "response_sha256")):
        if hashlib.sha256((directory / name).read_bytes()).hexdigest() != row.get(field):
            raise ProgressivePlanError("chapter_batch_candidate_file_hash_mismatch:" + name)
    request, response = _saved_planner_candidate_pair(directory)
    if request.get("messages") != _messages_for("chapter_details", package):
        raise ProgressivePlanError("chapter_batch_candidate_messages_mismatch")
    settings = _planner_call_settings(planner, "chapter_details")
    expected = {"model": settings["model"], "max_output_tokens": settings["output_tokens"],
                "thinking_budget": settings["thinking_budget"], "thinking": bool(settings["thinking_budget"]),
                "stream": PLANNER_STREAM}
    if any((request.get("kwargs") or {}).get(key) != value for key, value in expected.items()):
        raise ProgressivePlanError("chapter_batch_candidate_settings_mismatch")
    parsed, telemetry = _parse_planner_response(response["result"])
    return {"response": parsed, "telemetry": telemetry, "candidate_import": {
        "kind": "saved_own_candidate_only", "quality_acceptance": False, "gate_path": str(directory),
        "request_sha256": row["request_sha256"], "response_sha256": row["response_sha256"],
        "batch_signature": signature}}


def _json_structure_equal(left: Any, right: Any) -> bool:
    """Compare parsed JSON while ignoring object key order only."""
    if isinstance(left, Mapping) or isinstance(right, Mapping):
        if not isinstance(left, Mapping) or not isinstance(right, Mapping) or set(left) != set(right):
            return False
        return all(_json_structure_equal(left[key], right[key]) for key in left)
    if isinstance(left, list) or isinstance(right, list):
        return (isinstance(left, list) and isinstance(right, list)
                and len(left) == len(right)
                and all(_json_structure_equal(a, b) for a, b in zip(left, right)))
    if type(left) is not type(right):
        return False
    return left == right


def _owner_candidate_messages_match(
    saved_messages: Any, expected_messages: Sequence[Mapping[str, Any]], payload: Mapping[str, Any],
) -> tuple[bool, str]:
    """Allow only JSON payload serialization differences in an owner request."""
    if (not isinstance(saved_messages, list) or len(saved_messages) != 2
            or not isinstance(expected_messages, list) or len(expected_messages) != 2):
        return False, ""
    for saved, expected in zip(saved_messages, expected_messages):
        if (not isinstance(saved, Mapping) or not isinstance(expected, Mapping)
                or set(saved) != set(expected)
                or saved.get("role") != expected.get("role")
                or saved.get("role") not in {"system", "user"}):
            return False, ""
    if saved_messages[0].get("content") != expected_messages[0].get("content"):
        return False, ""
    saved_user = saved_messages[1].get("content")
    expected_user = expected_messages[1].get("content")
    if not isinstance(saved_user, str) or not isinstance(expected_user, str):
        return False, ""
    if saved_user == expected_user:
        return True, "none"
    prefix = "当前任务：affected_chapter_revision\n"
    payload_text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=_json_default)
    if not expected_user.startswith(prefix + payload_text):
        return False, ""
    suffix = expected_user[len(prefix) + len(payload_text):]
    if not saved_user.startswith(prefix) or not saved_user.endswith(suffix):
        return False, ""
    saved_payload_text = saved_user[len(prefix):len(saved_user) - len(suffix)] if suffix else saved_user[len(prefix):]
    try:
        saved_payload = json.loads(saved_payload_text)
    except (TypeError, ValueError):
        return False, ""
    if not _json_structure_equal(saved_payload, payload):
        return False, ""
    return True, "json_payload_serialization_only"


def _saved_owner_candidate(
    manifest_path: Path | None, payload: Mapping[str, Any], *, chapter_id: str,
    planner: Any,
) -> dict[str, Any] | None:
    """Strictly import one saved owner response as rejected candidate evidence.

    The manifest names the exact supervisor pair.  All request identity and
    effective call settings are re-derived from the current owner payload so a
    stale pair cannot turn into a paid fallback call.
    """
    if manifest_path is None:
        return None
    manifest = _read_json(manifest_path)
    if (not isinstance(manifest, Mapping)
            or manifest.get("schema") != "optomind.owner_candidate_recovery.v1"):
        raise ProgressivePlanError("owner_candidate_manifest_invalid")
    rows = [row for row in manifest.get("candidates", [])
            if isinstance(row, Mapping) and row.get("chapter_id") == chapter_id]
    if not rows:
        # A manifest may cover one interrupted owner while other chapters
        # proceed through their ordinary cache/provider path.  Once a row is
        # selected, every mismatch below remains fail-closed.
        return None
    if len(rows) != 1:
        raise ProgressivePlanError("owner_candidate_manifest_conflict")
    row = rows[0]
    try:
        directory = Path(row["gate_path"]).resolve()
        request_file_hash = hashlib.sha256((directory / "REQUEST.json").read_bytes()).hexdigest()
        response_file_hash = hashlib.sha256((directory / "RESPONSE.json").read_bytes()).hexdigest()
    except (KeyError, OSError, TypeError) as exc:
        raise ProgressivePlanError("owner_candidate_file_unreadable") from exc
    if request_file_hash != row.get("request_sha256"):
        raise ProgressivePlanError("owner_candidate_file_hash_mismatch:REQUEST.json")
    if response_file_hash != row.get("response_sha256"):
        raise ProgressivePlanError("owner_candidate_file_hash_mismatch:RESPONSE.json")
    request, response = _saved_planner_candidate_pair(directory)
    messages_match, serialization_difference = _owner_candidate_messages_match(
        request.get("messages"), _messages_for("affected_chapter_revision", payload), payload)
    if not messages_match:
        raise ProgressivePlanError("owner_candidate_messages_mismatch")
    settings = _planner_call_settings(planner, "affected_chapter_revision")
    identity = payload.get("call_id")
    if not identity:
        chapter = payload.get("chapter") if isinstance(payload.get("chapter"), Mapping) else {}
        identity = chapter.get("chapter_id") or chapter_id
    expected_call_id = "progressive-review:affected_chapter_revision:" + _safe_id(identity)
    expected = {
        "model": settings["model"], "max_output_tokens": settings["output_tokens"],
        "thinking_budget": settings["thinking_budget"], "thinking": bool(settings["thinking_budget"]),
        "stream": PLANNER_STREAM, "call_id": expected_call_id,
    }
    kwargs = request.get("kwargs") or {}
    if any(kwargs.get(key) != value for key, value in expected.items()):
        raise ProgressivePlanError("owner_candidate_settings_mismatch")
    parsed, telemetry = _parse_planner_response(response["result"])
    return {
        "response": parsed,
        "telemetry": telemetry,
        "candidate_import": {
            "kind": "saved_owner_candidate_only",
            "quality_acceptance": False,
            "physical_calls": 0,
            "gate_path": str(directory),
            "request_file_sha256": request_file_hash,
            "response_file_sha256": response_file_hash,
            "request_sha256": _authority_digest(request),
            "response_sha256": _authority_digest(response),
            "original_messages_sha256": request["messages_sha256"],
            "original_settings": expected,
            "inputs_sha256": _authority_digest(payload),
            "message_serialization_difference": serialization_difference,
        },
    }


def _chapter_batch_repair_payload(package: Mapping[str, Any], record: Mapping[str, Any],
                                   diagnostics: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    return {**package, "call_id": "chapter-batch-identity-repair",
            "chapter_batch_identity_repair": {"version": 1, "candidate": json.loads(json.dumps(
                _stage_response(record), ensure_ascii=False, sort_keys=True, default=_json_default)),
                                             "diagnostics": list(diagnostics)}}


def _chapter_batch_repair_actions_error(record: Mapping[str, Any], diagnostics: Sequence[Mapping[str, Any]]) -> str:
    response = _stage_response(record)
    actions = response.get("repair_actions")
    if not isinstance(actions, list):
        return "missing_repair_actions"
    def pointer(value: Any) -> str:
        value = _text(value)
        return "#" + value if value.startswith("/") else value

    required = {pointer(row["pointer"]) for row in diagnostics}
    if len(actions) != len(required) or {pointer(row.get("pointer")) for row in actions if isinstance(row, Mapping)} != required:
        return "repair_actions_diagnostic_coverage"
    for row in actions:
        target = pointer(row.get("target_pointer"))
        action = row.get("action")
        pattern = (r"#/chapter_plan/deferred_sources/\d+" if action == "deferred"
                   else r"#/chapter_plan/units/\d+/cases/\d+" if action in {"rechecked", "rebound"} else "")
        if not pattern or not re.fullmatch(pattern, target):
            return "repair_action_target_invalid"
        value: Any = response
        try:
            for part in target[2:].split("/"):
                value = value[int(part)] if isinstance(value, list) else value[part]
        except (KeyError, IndexError, TypeError, ValueError):
            return "repair_action_target_missing"
        if not isinstance(value, Mapping):
            return "repair_action_target_not_object"
        if action == "deferred":
            original = next(item for item in diagnostics if pointer(item["pointer"]) == pointer(row["pointer"]))
            if (value.get("source_handle") != original.get("source_handle")
                    or not all(_text(value.get(key)) for key in ("source_handle", "intended_use", "reason"))
                    or any(value.get(key) for key in ("finding", "conditions"))):
                return "repair_action_deferred_invalid"
    return ""


def _chapter_batch_record(planner: Any, package: Mapping[str, Any], *, chapter_id: str,
                          signature: str, cache_root: Path, manifest_path: Path | None,
                          cached_candidate: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Retain a failed candidate and claim at most one repair, never rebuy a base."""
    repair_root = cache_root / "identity_repairs" / signature
    first_path = repair_root / "first_attempt.json"
    if first_path.is_file():
        first = _read_json(first_path)
        if (first.get("batch_signature") != signature or first.get("messages") != _messages_for("chapter_details", package)
                or first.get("record_sha256") != _authority_digest(first.get("record"))):
            raise ProgressivePlanError("chapter_batch_saved_candidate_contract_mismatch")
        record = first["record"]
        diagnostics = _chapter_case_identity_errors(record, package)
        structure_error = _chapter_details_record_error(record)
        # The original provider answer can have failed only because an actual
        # material channel was omitted by an older registry. Never adopt an
        # imported supervisor-rejected candidate or its rejected repair here.
        imported_rejection = (record.get("candidate_import") or {}).get("kind") == "saved_own_candidate_only"
        if not diagnostics and imported_rejection:
            raise ProgressivePlanError("chapter_batch_import_has_no_mechanical_failure")
        if not diagnostics and structure_error:
            raise ProgressivePlanError("chapter_batch_saved_candidate_structure_invalid:" + structure_error)
        if not diagnostics and not structure_error:
            receipt = {"schema": "optomind.chapter_batch.free_identity_revalidation.v1",
                       "batch_signature": signature, "origin_path": str(first_path),
                       "origin_file_sha256": hashlib.sha256(first_path.read_bytes()).hexdigest(),
                       "origin_record_sha256": first["record_sha256"],
                       "messages_sha256": _authority_digest(first["messages"]),
                       "old_diagnostics": first.get("diagnostics") or [], "new_diagnostics": diagnostics,
                       "structure_error": "", "physical_calls": 0,
                       "adopted": "original_record_only", "repair_claim_and_result_unchanged": True}
            receipt_path = repair_root / "free_revalidation.json"
            if receipt_path.is_file():
                if _read_json(receipt_path) != receipt:
                    raise ProgressivePlanError("chapter_batch_free_revalidation_receipt_mismatch")
            else:
                _atomic_json(receipt_path, receipt)
            return {**record, "identity_revalidation": {"receipt_path": str(receipt_path),
                                                       "origin_record_sha256": first["record_sha256"]}}
        if not diagnostics:
            raise ProgressivePlanError("chapter_batch_repair_without_identity_diagnostics")
    else:
        record = dict(cached_candidate) if cached_candidate is not None else _saved_chapter_batch_candidate(
            manifest_path, package, chapter_id=chapter_id, signature=signature, planner=planner)
        if record is None:
            prior_failure = cache_root / "failed_seams" / f"batch_{signature}.json"
            if prior_failure.is_file() and _read_json(prior_failure).get("error_type") == "SupervisionError":
                raise ProgressivePlanError("chapter_batch_prior_supervision_failure_requires_explicit_candidate")
            record = _call_record(planner, "chapter_details", package)
        diagnostics = _chapter_case_identity_errors(record, package)
        if not diagnostics:
            # Rejected imported candidates must never be silently promoted.
            if record.get("candidate_import"):
                raise ProgressivePlanError("chapter_batch_import_has_no_mechanical_failure")
            return record
        repair_root.mkdir(parents=True, exist_ok=True)
        _atomic_json(first_path, {"status": "invalid_candidate", "batch_signature": signature,
                                 "messages": _messages_for("chapter_details", package),
                                 "record": record, "record_sha256": _authority_digest(record), "diagnostics": diagnostics})
    diagnostics = _chapter_case_identity_errors(record, package)
    if not diagnostics:
        raise ProgressivePlanError("chapter_batch_repair_without_identity_diagnostics")
    repair_payload = _chapter_batch_repair_payload(package, record, diagnostics)
    repair_payload["call_id"] = f"chapter-batch-identity-repair:{chapter_id}:{signature}"
    repair_signature = _chapter_details_cache_signature(repair_payload, planner=planner)
    claim, result, failure = [repair_root / name for name in ("request.json", "result.json", "failure.json")]
    claimed = False
    try:
        with claim.open("x", encoding="utf-8") as stream:
            json.dump({"status": "in_flight_or_unknown", "batch_signature": signature,
                       "repair_signature": repair_signature, "payload": repair_payload}, stream,
                      ensure_ascii=False, indent=2, default=_json_default)
            stream.flush()
            os.fsync(stream.fileno())
        claimed = True
    except FileExistsError:
        if _read_json(claim).get("repair_signature") != repair_signature:
            raise ProgressivePlanError("chapter_batch_repair_claim_contract_mismatch")
    if claimed:
        try:
            repaired = _call_record(planner, "chapter_details", repair_payload)
            _atomic_json(result, repaired)
        except Exception as exc:
            _atomic_json(failure, {"status": "failed_or_unknown", "error": type(exc).__name__, "detail": str(exc)})
            raise
    if not result.is_file():
        raise ProgressivePlanError("chapter_batch_repair_already_claimed_no_result")
    repaired = _read_json(result)
    error = _chapter_details_record_error(repaired)
    identities = _chapter_case_identity_errors(repaired, package)
    actions_error = _chapter_batch_repair_actions_error(repaired, diagnostics)
    if error or identities or actions_error:
        raise ProgressivePlanError("chapter_batch_repair_invalid:" + json.dumps(
            {"error": error, "identities": identities, "actions": actions_error}, ensure_ascii=False))
    return {**repaired, "identity_repair": {"candidate_path": str(first_path), "request_path": str(claim),
                                          "result_path": str(result), "repair_signature": repair_signature}}


def _chapter_details_failed_seam(
    cache_root: Path,
    *,
    seam: str,
    signature: str,
    chapter_id: str,
    error: Exception,
    successful_batches: Sequence[Mapping[str, Any]],
    record: Mapping[str, Any] | None = None,
    **details: Any,
) -> None:
    """Save the last failed attempt separately from every successful cache."""

    _atomic_json(cache_root / "failed_seams" / f"{seam}_{signature}.json", {
        "status": "failed",
        "seam": seam,
        "chapter_id": chapter_id,
        "cache_inputs": signature,
        "error": str(error),
        "error_type": type(error).__name__,
        "successful_batches": [dict(batch) for batch in successful_batches],
        **({"record": dict(record)} if record is not None else {}),
        **details,
    })


def _chapter_merge_batch_contract(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Return only the stable successful-batch contract used by a merge."""

    fields = ("batch_index", "source_count", "source_handles", "supplied_source_handles")
    return [{field: row.get(field) for field in fields} for row in rows if isinstance(row, Mapping)]


def _chapter_saved_unresolved_merge(
    cache_root: Path,
    *,
    chapter_id: str,
    merge_signature: str,
    batch_meta: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Load only the exact native unresolved merge candidate for same-Plus recovery."""

    path = cache_root / "failed_seams" / f"merge_{merge_signature}.json"
    if not path.is_file():
        return None
    saved = _read_json(path)
    # A same-signature failure is an evidence boundary.  Only the one known
    # native unresolved seam can enter same-Plus recovery; silently falling
    # through for a malformed, transport, capacity, or other failure would
    # repurchase the original merge on resume.
    invalid = "chapter_details_saved_merge_failure_invalid_no_automatic_rebuy"
    if not isinstance(saved, Mapping) or saved.get("status") != "failed" or saved.get("seam") != "merge":
        raise ProgressivePlanError(invalid)
    if saved.get("chapter_id") != chapter_id or saved.get("cache_inputs") != merge_signature:
        raise ProgressivePlanError(invalid)
    if saved.get("error") != "chapter_details_merge_response_status:unresolved":
        raise ProgressivePlanError(invalid)
    record = saved.get("record")
    if not isinstance(record, Mapping) or _chapter_details_record_error(record) != "response_status:unresolved":
        raise ProgressivePlanError(invalid)
    telemetry = record.get("telemetry")
    if not isinstance(telemetry, Mapping):
        raise ProgressivePlanError(invalid)
    if telemetry.get("complete") is False:
        raise ProgressivePlanError(invalid)
    if _text(telemetry.get("finish_reason")).casefold() in {
        "length", "max_tokens", "max_output_tokens", "content_filter", "filter", "error",
    }:
        raise ProgressivePlanError(invalid)
    if _chapter_merge_batch_contract(saved.get("successful_batches") or []) != _chapter_merge_batch_contract(batch_meta):
        raise ProgressivePlanError(invalid)
    return dict(record), dict(saved)


def _chapter_merge_finalization_materials(
    payload: Mapping[str, Any],
    *,
    partial_plans: Sequence[Mapping[str, Any]],
    unresolved_record: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any] | None, set[str]]:
    """Select original full rows by handles in plans/candidate, never by batch inventory."""

    # Read handles from the actual candidate and chapter-plan structures.  The
    # wrapper's batch inventories are bookkeeping and must not select material.
    plan_values = [row.get("chapter_plan") for row in partial_plans if isinstance(row, Mapping)]
    handles = _owner_referenced_source_handles(unresolved_record, plan_values)
    source_rows: list[dict[str, Any]] = []
    candidate_rows = [
        json.loads(json.dumps(dict(row), ensure_ascii=False, default=_json_default))
        for row in payload.get("candidate_materials") or [] if isinstance(row, Mapping)
    ]

    def append_unique(target: list[dict[str, Any]], row: Any) -> None:
        if not isinstance(row, Mapping):
            return
        handle = _text(row.get("source_handle"))
        if not handle or handle not in handles:
            return
        copied = json.loads(json.dumps(dict(row), ensure_ascii=False, default=_json_default))
        if not any(item == copied for item in target):
            target.append(copied)

    for row in payload.get("source_materials") or []:
        append_unique(source_rows, row)
    navigation = payload.get("candidate_navigation")
    navigation_copy = json.loads(json.dumps(dict(navigation), ensure_ascii=False, default=_json_default)) \
        if isinstance(navigation, Mapping) else None
    # Candidate navigation is already the bounded original chapter boundary;
    # keep its identities, counts, and full material rows intact.
    return source_rows, candidate_rows, navigation_copy, handles


def _chapter_merge_finalization_payload(
    payload: Mapping[str, Any],
    merge_payload: Mapping[str, Any],
    *,
    chapter_id: str,
    merge_signature: str,
    batch_records: Sequence[Mapping[str, Any]],
    batch_meta: Sequence[Mapping[str, Any]],
    unresolved_record: Mapping[str, Any],
    saved_failure: Mapping[str, Any],
) -> dict[str, Any]:
    partial_plans = []
    for index, (batch, record) in enumerate(zip(batch_meta, batch_records), start=1):
        response = _stage_response(record)
        plan = response.get("chapter_plan") if isinstance(response.get("chapter_plan"), Mapping) else response
        partial_plans.append({
            "batch_index": index,
            "source_handles": list(batch.get("source_handles") or []),
            "supplied_source_handles": list(batch.get("supplied_source_handles") or []),
            "chapter_plan": json.loads(json.dumps(dict(plan), ensure_ascii=False, sort_keys=True, default=_json_default)),
        })
    source_rows, candidate_rows, navigation, handles = _chapter_merge_finalization_materials(
        payload, partial_plans=partial_plans, unresolved_record=unresolved_record)
    final_payload = json.loads(json.dumps(dict(payload), ensure_ascii=False, default=_json_default))
    final_payload["source_materials"] = source_rows
    final_payload["candidate_materials"] = candidate_rows
    if navigation is not None:
        final_payload["candidate_navigation"] = navigation
    final_payload["chapter_detail_batches"] = partial_plans
    final_payload["chapter_details_merge"] = {
        **dict(merge_payload.get("chapter_details_merge") or {}),
        "same_plus_finalization": True,
        "original_merge_signature": merge_signature,
        "original_merge_scope": {
            "chapter_id": chapter_id,
            "chapter": json.loads(json.dumps(payload.get("chapter") or {}, ensure_ascii=False, default=_json_default)),
            "research_question": payload.get("research_question", ""),
        },
        "finalization_instruction": (
            "Reconcile the earlier partial pending/deferred flags against the actual supplied materials. "
            "Retain useful tasks, conditions, and source bindings from every partial plan and the saved "
            "unresolved candidate. Leave a point unresolved when the supplied material genuinely cannot "
            "support it; completion of chapter planning is distinct from eliminating every source uncertainty, "
            "so local bounded optional uncertainty may remain explicit. If an essential substantive task "
            "still cannot be planned, preserve it as unresolved; do not force completion, invent evidence, "
            "or replace source identity."
        ),
    }
    final_payload["chapter_merge_finalization"] = {
        "version": 1,
        "original_merge_signature": merge_signature,
        "original_merge_scope": json.loads(json.dumps({
            "chapter_id": chapter_id,
            "chapter": payload.get("chapter") or {},
            "chapter_details_merge": merge_payload.get("chapter_details_merge") or {},
        }, ensure_ascii=False, default=_json_default)),
        "partial_chapter_plans": {"$ref": "#/chapter_detail_batches"},
        "failed_merge_candidate": json.loads(json.dumps(_stage_response(unresolved_record), ensure_ascii=False, default=_json_default)),
        "machine_status_diagnostic": {
            "saved_error": saved_failure.get("error"),
            "saved_error_type": saved_failure.get("error_type"),
            "saved_status": saved_failure.get("status"),
            "record_error": _chapter_details_record_error(unresolved_record),
            "successful_batch_count": len(saved_failure.get("successful_batches") or []),
        },
        "source_handles_derived_structurally": sorted(handles),
    }
    final_payload["call_id"] = f"chapter-details-merge-finalize:{_safe_id(chapter_id)}:{merge_signature[:12]}"
    return final_payload


def _chapter_details_merge_finalizer(
    planner: Any,
    final_payload: Mapping[str, Any],
    *,
    payload: Mapping[str, Any],
    chapter_id: str,
    merge_signature: str,
    cache_root: Path,
    merge_cache: Path,
    capacity: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run at most one changed-input same-Plus finalizer for a saved unresolved merge."""

    final_root = cache_root / "merge_finalization" / merge_signature
    request_path, result_path, failure_path = [final_root / name for name in ("request.json", "result.json", "failure.json")]
    final_signature = _chapter_details_cache_signature(final_payload, planner=planner)
    request = {
        "status": "in_flight_or_unknown",
        "chapter_id": chapter_id,
        "original_merge_signature": merge_signature,
        "finalization_signature": final_signature,
        "payload_sha256": _authority_digest(final_payload),
        "payload": json.loads(json.dumps(dict(final_payload), ensure_ascii=False, default=_json_default)),
        "capacity": dict(capacity),
    }
    if result_path.is_file():
        saved = _read_json(result_path)
        if (not isinstance(saved, Mapping) or saved.get("original_merge_signature") != merge_signature
                or saved.get("finalization_signature") != final_signature):
            raise ProgressivePlanError("chapter_details_merge_finalization_result_contract_mismatch")
        if saved.get("status") != "complete":
            raise ProgressivePlanError("chapter_details_merge_finalization_invalid_no_rebuy")
        record = saved.get("record")
        if (not isinstance(record, Mapping) or _chapter_details_record_error(record)
                or _chapter_case_identity_errors(record, payload)):
            raise ProgressivePlanError("chapter_details_merge_finalization_invalid_no_rebuy")
        return dict(record), {"path": str(final_root), "reused": True, "signature": final_signature,
                              "capacity": dict(capacity)}
    if failure_path.is_file():
        raise ProgressivePlanError("chapter_details_merge_finalization_unknown_no_rebuy")
    if request_path.is_file():
        saved_request = _read_json(request_path)
        if (not isinstance(saved_request, Mapping)
                or saved_request.get("original_merge_signature") != merge_signature
                or saved_request.get("finalization_signature") != final_signature
                or saved_request.get("payload_sha256") != request["payload_sha256"]):
            raise ProgressivePlanError("chapter_details_merge_finalization_claim_contract_mismatch")
        raise ProgressivePlanError("chapter_details_merge_finalization_already_claimed_no_result")
    final_root.mkdir(parents=True, exist_ok=True)
    try:
        with request_path.open("x", encoding="utf-8") as stream:
            json.dump(request, stream, ensure_ascii=False, indent=2, sort_keys=True, default=_json_default)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        raise ProgressivePlanError("chapter_details_merge_finalization_already_claimed_no_result")
    try:
        record = _call_record(planner, "chapter_details", final_payload)
    except Exception as exc:
        _atomic_json(failure_path, {"status": "failed_or_unknown", "original_merge_signature": merge_signature,
                                    "error": type(exc).__name__, "detail": str(exc)})
        raise
    error = _chapter_details_record_error(record)
    identities = _chapter_case_identity_errors(record, payload)
    if error or identities:
        _atomic_json(result_path, {"status": "invalid_result", "original_merge_signature": merge_signature,
                                   "finalization_signature": final_signature, "error": error,
                                   "identities": identities, "record": record})
        raise ProgressivePlanError("chapter_details_merge_finalization_invalid_no_rebuy")
    _atomic_json(result_path, {"status": "complete", "original_merge_signature": merge_signature,
                               "finalization_signature": final_signature, "record": record})
    _atomic_json(merge_cache, {"status": "complete", "cache_inputs": merge_signature,
                               "chapter_id": chapter_id, "record": record,
                               "finalization": {"path": str(final_root), "signature": final_signature}})
    return record, {"path": str(final_root), "reused": False, "signature": final_signature,
                    "capacity": dict(capacity)}


def _chapter_details_adaptive_record(
    planner: Any,
    payload: Mapping[str, Any],
    *,
    chapter_id: str,
    cache_root: Path,
    resume: bool,
    input_target_tokens: int | None = None,
    candidate_manifest: Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Call normal chapter_details directly or use cached adaptive batches."""

    if input_target_tokens is not None and int(input_target_tokens) <= 0:
        raise ProgressivePlanError("chapter_details_input_target_must_be_positive")
    capacity = _chapter_details_capacity(planner, payload)
    if capacity is None and input_target_tokens is not None:
        raise ProgressivePlanError("chapter_details_capacity_counter_unavailable")
    if capacity is None or (capacity["fits"] and (input_target_tokens is None or capacity["estimated_input"] <= int(input_target_tokens))):
        return _call_record(planner, "chapter_details", payload), None

    packages, estimates = _chapter_details_adaptive_batches(
        planner, payload, chapter_id=chapter_id, input_target_tokens=input_target_tokens)
    cache_root.mkdir(parents=True, exist_ok=True)
    batch_records: list[dict[str, Any]] = []
    batch_meta: list[dict[str, Any]] = []
    for index, (package, estimate) in enumerate(zip(packages, estimates), start=1):
        signature = _chapter_details_cache_signature(package, planner=planner)
        cache_path = cache_root / f"batch_{signature}.json"
        cached: Mapping[str, Any] | None = None
        invalid_cached: Mapping[str, Any] | None = None
        if resume and cache_path.is_file():
            try:
                candidate = _read_json(cache_path)
                if (
                    isinstance(candidate, Mapping)
                    and candidate.get("status") == "complete"
                    and candidate.get("cache_inputs") == signature
                    and list(candidate.get("source_handles") or []) == [
                        _text(row.get("source_handle")) for row in package.get("source_materials") or []
                    ]
                    and not _chapter_details_record_error(candidate.get("record"))
                ):
                    if _chapter_case_identity_errors(candidate.get("record") or {}, package):
                        invalid_cached = {**candidate["record"], "candidate_import": {
                            "kind": "accepted_batch_cache_candidate", "cache_path": str(cache_path),
                            "cache_inputs": signature, "quality_acceptance": False}}
                    else:
                        cached = candidate
            except ProgressivePlanError:
                cached = None
        if cached is None:
            record = None
            try:
                record = _chapter_batch_record(planner, package, chapter_id=chapter_id, signature=signature,
                                               cache_root=cache_root, manifest_path=candidate_manifest,
                                               cached_candidate=invalid_cached)
                error = _chapter_details_record_error(record)
                if error:
                    raise ProgressivePlanError("chapter_details_batch_" + error)
            except Exception as exc:
                _chapter_details_failed_seam(
                    cache_root, seam="batch", signature=signature, chapter_id=chapter_id,
                    error=exc, record=record, successful_batches=batch_meta,
                    batch_index=index, batch_count=len(packages), estimate=estimate,
                    source_handles=[_text(row.get("source_handle")) for row in package.get("source_materials") or []],
                )
                raise
            _atomic_json(cache_path, {
                "status": "complete",
                "cache_inputs": signature,
                "chapter_id": chapter_id,
                "batch_index": index,
                "batch_count": len(packages),
                "source_handles": [_text(row.get("source_handle")) for row in package.get("source_materials") or []],
                "record": record,
            })
        else:
            record = dict(cached.get("record") or {})
        batch_records.append(record)
        batch_meta.append({
            "batch_index": index,
            "source_count": len(package.get("source_materials") or []),
            "source_handles": [_text(row.get("source_handle")) for row in package.get("source_materials") or []],
            "supplied_source_handles": sorted(_chapter_supplied_identities(package)),
            "estimate": estimate,
            "cache_path": str(cache_path),
            "reused": cached is not None,
        })

    merge_payload = json.loads(json.dumps(dict(payload), ensure_ascii=False, default=_json_default))
    merge_payload["source_materials"] = []
    merge_payload["candidate_materials"] = []
    chapter_batches = []
    for index, (batch, record) in enumerate(zip(batch_meta, batch_records), start=1):
        response = _stage_response(record)
        chapter_plan = response.get("chapter_plan") if isinstance(response.get("chapter_plan"), Mapping) else response
        chapter_plan = json.loads(json.dumps(dict(chapter_plan), ensure_ascii=False, sort_keys=True, default=_json_default))
        chapter_batches.append({
            "batch_index": index,
            "source_handles": batch["source_handles"],
            "supplied_source_handles": batch["supplied_source_handles"],
            "chapter_plan": dict(chapter_plan),
        })
    merge_payload["chapter_detail_batches"] = chapter_batches
    merge_payload["chapter_details_merge"] = {
        "batch_count": len(batch_records),
        "same_output_contract": "chapter_plan with thesis, reader_objective, units",
        "preserve_all_batch_units_and_source_handles": True,
        "do_not_invent_evidence": True,
    }
    merge_signature = _chapter_details_cache_signature(merge_payload, planner=planner)
    merge_payload["call_id"] = f"chapter-details-merge:{_safe_id(chapter_id)}:{merge_signature[:12]}"
    merge_capacity = _chapter_details_capacity(planner, merge_payload)
    if merge_capacity is None or not merge_capacity["fits"]:
        error = ProgressivePlanError("chapter_details_merge_context_preflight_exceeded")
        _chapter_details_failed_seam(
            cache_root, seam="merge", signature=merge_signature, chapter_id=chapter_id,
            error=error, successful_batches=batch_meta, estimate=merge_capacity,
        )
        raise error
    merge_cache = cache_root / f"merge_{merge_signature}.json"
    cached_merge: Mapping[str, Any] | None = None
    invalid_merge = False
    if resume and merge_cache.is_file():
        try:
            candidate = _read_json(merge_cache)
            if (
                isinstance(candidate, Mapping)
                and candidate.get("status") == "complete"
                and candidate.get("cache_inputs") == merge_signature
                and not _chapter_details_record_error(candidate.get("record"))
            ):
                if _chapter_case_identity_errors(candidate.get("record") or {}, payload):
                    invalid_merge = True
                else:
                    cached_merge = candidate
        except ProgressivePlanError:
            cached_merge = None
    if invalid_merge:
        raise ProgressivePlanError("chapter_details_saved_merge_identity_invalid_no_automatic_rebuy")
    merge_finalization_meta: dict[str, Any] | None = None
    if cached_merge is None:
        saved_unresolved = _chapter_saved_unresolved_merge(
            cache_root, chapter_id=chapter_id, merge_signature=merge_signature, batch_meta=batch_meta,
        ) if resume else None
        if saved_unresolved is not None:
            unresolved_record, saved_failure = saved_unresolved
            final_payload = _chapter_merge_finalization_payload(
                payload, merge_payload, chapter_id=chapter_id, merge_signature=merge_signature,
                batch_records=batch_records, batch_meta=batch_meta, unresolved_record=unresolved_record,
                saved_failure=saved_failure,
            )
            final_capacity = _chapter_details_capacity(planner, final_payload)
            if final_capacity is None or not final_capacity["fits"]:
                raise ProgressivePlanError("chapter_details_merge_finalization_context_preflight_exceeded")
            merged_record, merge_finalization_meta = _chapter_details_merge_finalizer(
                planner, final_payload, payload=payload, chapter_id=chapter_id,
                merge_signature=merge_signature, cache_root=cache_root, merge_cache=merge_cache,
                capacity=final_capacity,
            )
            if not merge_cache.is_file():
                _atomic_json(merge_cache, {
                    "status": "complete", "cache_inputs": merge_signature,
                    "chapter_id": chapter_id, "record": merged_record,
                    "finalization": merge_finalization_meta,
                })
        else:
            merged_record = None
            try:
                merged_record = _call_record(planner, "chapter_details", merge_payload)
                error = _chapter_details_record_error(merged_record)
                if error:
                    raise ProgressivePlanError("chapter_details_merge_" + error)
                identity_errors = _chapter_case_identity_errors(merged_record, payload)
                if identity_errors:
                    raise ProgressivePlanError("chapter_details_merge_case_identity:" + json.dumps(identity_errors, ensure_ascii=False))
            except Exception as exc:
                _chapter_details_failed_seam(
                    cache_root, seam="merge", signature=merge_signature, chapter_id=chapter_id,
                    error=exc, record=merged_record, successful_batches=batch_meta, estimate=merge_capacity,
                )
                raise
            _atomic_json(merge_cache, {
                "status": "complete",
                "cache_inputs": merge_signature,
                "chapter_id": chapter_id,
                "record": merged_record,
            })
    else:
        merged_record = dict(cached_merge.get("record") or {})
    meta = {
        "mode": "adaptive_source_batches",
        "initial_capacity": capacity,
        "batch_count": len(batch_records),
        "batches": batch_meta,
        "merge_estimate": merge_capacity,
        "merge_cache_path": str(merge_cache),
        "merge_reused": cached_merge is not None,
        **({"merge_finalization": merge_finalization_meta} if merge_finalization_meta else {}),
        **({"source_batch_quality_target_tokens": int(input_target_tokens),
            "merge_quality_target_met": merge_capacity["estimated_input"] <= int(input_target_tokens),
            "provider_capacity_unchanged": True} if input_target_tokens is not None else {}),
    }
    return merged_record, meta


def _load_planner_json(content: str) -> Any:
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        if not content.rstrip().endswith(("}", "]")):
            raise
        from json_repair import repair_json
        return repair_json(content, return_objects=True)


def _parse_planner_response(raw: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    if isinstance(raw, Mapping) and "response" in raw and raw.get("_planner_call") is True:
        return dict(raw["response"]), dict(raw.get("telemetry") or {})
    if isinstance(raw, Mapping) and "content" in raw and isinstance(raw.get("content"), str):
        content = str(raw.get("content") or "").strip()
        if content.startswith("```"):
            content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.IGNORECASE)
        try:
            parsed = _load_planner_json(content)
        except json.JSONDecodeError as exc:
            raise ProgressivePlanError("planner_response_invalid_json") from exc
        if not isinstance(parsed, Mapping):
            raise ProgressivePlanError("planner_response_must_be_object")
        telemetry = {
            key: raw.get(key)
            for key in ("usage", "requested_model", "returned_model", "finish_reason", "complete", "call_id", "elapsed_seconds", "effective_request", "cap_pressure")
            if key in raw
        }
        return dict(parsed), telemetry
    if isinstance(raw, Mapping):
        return dict(raw), {}
    if isinstance(raw, str):
        content = raw.strip()
        if content.startswith("```"):
            content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.IGNORECASE)
        try:
            parsed = _load_planner_json(content)
        except json.JSONDecodeError as exc:
            raise ProgressivePlanError("planner_response_invalid_json") from exc
        if isinstance(parsed, Mapping):
            return dict(parsed), {}
    raise ProgressivePlanError("planner_response_must_be_json_object")


class QwenProgressivePlanner:
    """Thin live adapter for the direct Model Studio Qwen client."""

    def __init__(
        self,
        *,
        model: str,
        key_file: str | Path,
        budget_ledger_path: str | Path,
        budget_limit_cny: float | None,
        output_dir: str | Path,
        tokenizer_path: str | Path = DEFAULT_TOKENIZER_PATH,
        timeout_seconds: float = 900.0,
        thinking_budget: int = DEFAULT_PLANNER_THINKING_BUDGET,
        output_tokens: int = DEFAULT_PLANNER_OUTPUT_TOKENS,
        chapter_model: str = DEFAULT_READER_MODEL,
    ):
        from .module4.runtime import GlobalBudgetLedger, QwenDirectClient

        self.ledger = GlobalBudgetLedger(path=Path(budget_ledger_path), limit_cny=budget_limit_cny)
        self.counter = qwen_local_token_counter(tokenizer_path)
        self.model = model
        self.output_dir = Path(output_dir)
        self.key_file = Path(key_file)
        self.timeout_seconds = timeout_seconds
        self.output_tokens = output_tokens
        self.thinking_budget = thinking_budget
        self.chapter_model = chapter_model

    def __call__(self, stage: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        from .module4.runtime import invoke_client
        from .module4.runtime import QwenDirectClient

        messages = _messages_for(stage, payload)
        settings = _planner_call_settings(self, stage)
        call_model = settings["model"]
        output_tokens = settings["output_tokens"]
        call_thinking_budget = settings["thinking_budget"]
        estimated_input = int(self.counter(b"", messages) * TOKEN_MARGIN_MULTIPLIER + 0.999999) + TOKEN_FRAMING_MARGIN
        total_context_estimate = estimated_input + output_tokens + (call_thinking_budget if call_thinking_budget else 0)
        if estimated_input > MAX_INPUT_TOKENS or total_context_estimate >= 1_000_000:
            raise ProgressivePlanError(
                f"planner_context_preflight_exceeded:{stage}:input={estimated_input}:output={output_tokens}:thinking={call_thinking_budget}"
            )
        chapter = payload.get("chapter") if isinstance(payload.get("chapter"), Mapping) else {}
        identity = payload.get("call_id") or chapter.get("chapter_id") or payload.get("topic_id") or "global"
        call_id = "progressive-review:" + _safe_id(stage) + ":" + _safe_id(identity)
        client = QwenDirectClient(
            model=call_model,
            key_file=self.key_file,
            max_retries=1,
            timeout_seconds=self.timeout_seconds,
            max_output_tokens=output_tokens,
            thinking=bool(call_thinking_budget),
            thinking_budget=call_thinking_budget,
            json_mode=False,
            budget_ledger=self.ledger,
            raw_response_dir=self.output_dir / "raw_responses" / _safe_id(call_id) / _material_content_signature({"settings": settings, "messages": messages}),
            prompt_token_counter=self.counter,
            prompt_token_multiplier=TOKEN_MARGIN_MULTIPLIER,
            prompt_token_framing_margin=TOKEN_FRAMING_MARGIN,
        )
        raw = invoke_client(
            client,
            messages,
            model=call_model,
            max_output_tokens=output_tokens,
            thinking=bool(call_thinking_budget),
            thinking_budget=call_thinking_budget,
            stream=PLANNER_STREAM,
            call_id=call_id,
        )
        response, telemetry = _parse_planner_response(raw)
        # Transport is operational provenance.  It is deliberately recorded
        # beside the effective profile rather than added to ``settings``;
        # ``settings`` participates in scientific stage cache contracts.
        telemetry["runtime_config"] = {
            **settings,
            "thinking": bool(call_thinking_budget),
            "stream": PLANNER_STREAM,
        }
        telemetry["transport"] = {"name": PLANNER_TRANSPORT, "stream": PLANNER_STREAM}
        telemetry["prompt_estimation"] = {
            "tokenizer": "data/tokenizers/qwen3_5_9b/tokenizer.json",
            "multiplier": TOKEN_MARGIN_MULTIPLIER,
            "framing_margin": TOKEN_FRAMING_MARGIN,
            "hosted_token_count_is_approximate": True,
        }
        return {"_planner_call": True, "response": response, "telemetry": telemetry}


def _call_record(planner: Callable[[str, Mapping[str, Any]], Any], stage: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    response, telemetry = _parse_planner_response(planner(stage, payload))
    return {"response": response, "telemetry": telemetry}


def _owner_contract_repair_payload(
    revision_payload: Mapping[str, Any],
    first_response: Mapping[str, Any],
    diagnostics: Sequence[str],
    previous_repair: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Separate the actual editable plan from full historical chapter context."""

    def schema(value: Any) -> Any:
        if isinstance(value, Mapping):
            return {str(key): schema(child) for key, child in value.items()}
        if isinstance(value, (list, tuple)):
            if value and all(isinstance(child, Mapping) for child in value):
                return [{str(key): schema(child) for row in value for key, child in row.items()}]
            return [schema(value[0])] if value else "array"
        if isinstance(value, bool):
            return "boolean"
        if isinstance(value, (int, float)):
            return "number"
        return "null" if value is None else "string"

    rejected = [{"origin": "original_owner", "response": dict(first_response)}]
    if previous_repair is not None:
        rejected.append({"origin": "contract_repair_v1", "response": dict(previous_repair)})
    issues = list(diagnostics)
    returned_plan = _owner_response_plan(previous_repair if previous_repair is not None else first_response) or {}
    if not isinstance(returned_plan.get("units"), list):
        issues.append("updated_plan.units_missing: editable units are only #/chapter_plan/units; chapter_background and rejected_responses are not current plans")
    return {
        **revision_payload,
        "chapter": {"chapter_id": revision_payload.get("chapter_id")},
        "chapter_background": revision_payload.get("chapter") or {},
        "contract_repair": {
            "version": 2, "scope": "output_structure_only",
            "editable_plan_pointer": "#/chapter_plan",
            "editable_units_pointer": "#/chapter_plan/units",
            "current_unit_count": len((revision_payload.get("chapter_plan") or {}).get("units") or []),
            "rejected_responses": rejected,
            "diagnostics": issues,
            "output_schema": {
                "status": "updated | no_change | unresolved",
                "chapter_updates": [{"chapter_id": "string", "updated_plan": schema(revision_payload.get("chapter_plan") or {})}],
            },
        },
    }


def _stage_response(record: Mapping[str, Any]) -> dict[str, Any]:
    response = record.get("response") if isinstance(record.get("response"), Mapping) else record
    return dict(response)


def _seed_owner_unit_ids(
    chapter_plan: Mapping[str, Any],
    arrangement: Mapping[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Seed existing units with their arrangement IDs before owner revision.

    Older packets commonly omit IDs from the plan while the arrangement has
    stable IDs.  Seeding those known IDs gives an owner an explicit baseline;
    it does not infer identity for a newly split or merged unit.
    """

    seeded = json.loads(json.dumps(dict(chapter_plan), ensure_ascii=False, default=_json_default))
    units = seeded.get("units")
    if not isinstance(units, list):
        return seeded, []
    arranged_units = [item for item in arrangement.get("units") or () if isinstance(item, Mapping)]
    arranged_ids = [_text(item.get("unit_id") or item.get("id")) for item in arranged_units]
    has_explicit_relations = bool(_owner_unit_id_remap(arrangement)) or any(
        "source_briefs" in task for item in arranged_units
        for task in item.get("paragraph_tasks") or () if isinstance(task, Mapping)
    )
    def paragraph_ids(unit: Mapping[str, Any], key: str) -> set[str]:
        return {_text(item.get("paragraph_id")) for item in unit.get(key) or ()
                if isinstance(item, Mapping) and _text(item.get("paragraph_id"))}

    arranged_refs = []
    for item in arranged_units:
        refs: set[str] = set()
        for task in item.get("paragraph_tasks") or ():
            if not isinstance(task, Mapping):
                continue
            references = task.get("source_briefs") or [task.get("paragraph_id")]
            if isinstance(references, (str, Mapping)):
                references = [references]
            for ref in references:
                refs.add(_text(ref.get("paragraph_id") or ref.get("id")) if isinstance(ref, Mapping) else _text(ref))
        arranged_refs.append(refs)
    existing_ids: list[str] = []
    for index, unit in enumerate(units):
        if not isinstance(unit, Mapping):
            continue
        row = dict(unit)
        unit_id = _text(row.get("unit_id") or row.get("id"))
        if not unit_id:
            original_refs = paragraph_ids(row, "paragraph_briefs")
            matches = [arranged_id for arranged_id, refs in zip(arranged_ids, arranged_refs)
                       if arranged_id and original_refs and original_refs == refs]
            if len(matches) == 1:
                unit_id = matches[0]
            elif not original_refs and not has_explicit_relations and index < len(arranged_ids):
                # Compatibility only when neither side supplied a relationship.
                unit_id = arranged_ids[index]
            if unit_id:
                row["unit_id"] = unit_id
        if unit_id:
            existing_ids.append(unit_id)
        units[index] = row
    seeded["units"] = units
    return seeded, existing_ids


def build_arrangement_issue_revision_payload(
    *,
    chapter: Mapping[str, Any],
    chapter_plan: Mapping[str, Any],
    source_materials: Sequence[Mapping[str, Any]],
    arrangement: Mapping[str, Any],
    topic_id: str = "",
    research_question: str = "",
    candidate_navigation: Mapping[str, Any] | None = None,
    candidate_materials: Sequence[Mapping[str, Any]] = (),
    tool_materials: Sequence[Mapping[str, Any]] = (),
    feedback_materials: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Build the existing chapter-owner input from arrangement feedback.

    The arrangement result remains an expression artifact.  Its issue list is
    converted into the same ``affected_chapter_revision`` payload used by the
    post-case planner, so a caller can rebuild the current task before asking
    arrangement or writing to proceed again.
    """

    chapter_id = _text(chapter.get("chapter_id") or chapter.get("id"))
    seeded_plan, existing_unit_ids = _seed_owner_unit_ids(chapter_plan, arrangement)
    issues = []
    for raw in arrangement.get("issues") or ():
        if not isinstance(raw, Mapping):
            continue
        issue = dict(raw)
        issue.setdefault("chapter_id", chapter_id)
        handles = issue.get("source_handles")
        if isinstance(handles, str):
            issue["source_handles"] = [handles]
        issues.append(issue)
    return {
        "topic_id": _text(topic_id),
        "research_question": _text(research_question),
        "planning_revision_mode": True,
        "call_id": f"arrangement-issue-revision-{_safe_id(chapter_id)}",
        "chapter_id": chapter_id,
        "chapter": dict(chapter),
        "chapter_plan": seeded_plan,
        "chapter_feedback": issues,
        "arrangement_issues": issues,
        "source_materials": [dict(item) for item in source_materials if isinstance(item, Mapping)],
        "candidate_navigation": dict(candidate_navigation or {}),
        "candidate_materials": [dict(item) for item in candidate_materials if isinstance(item, Mapping)],
        "tool_materials": [dict(item) for item in tool_materials if isinstance(item, Mapping)],
        "feedback_materials": [dict(item) for item in feedback_materials if isinstance(item, Mapping)],
        "unit_identity_contract": {
            "existing_unit_ids": existing_unit_ids,
            "new_unit_requires_explicit_unit_id": True,
            "split_or_merge_requires_unit_id_remap": True,
            "unit_id_remap_shape": "{new_unit_id: [old_unit_id, ...]}",
        },
        "required_behavior": {
            "return_complete_updated_plan": True,
            "review_original_and_incremental_material_together": True,
            "preserve_source_handles_and_limits": True,
            "treat_arrangement_issue_as_owner_request": True,
            "allow_no_material_change": True,
            "do_not_add_evidence": True,
        },
    }


def _feedback_action(issue: Mapping[str, Any]) -> str:
    """Normalize the small action vocabulary accepted by the feedback CLI."""

    raw = _text(issue.get("action") or issue.get("route") or issue.get("kind")).casefold()
    compact = raw.replace("-", "_").replace(" ", "_")
    if compact in {"local_backfill", "local_material_backfill", "backfill", "local"}:
        return "local_backfill"
    if compact in {"directed_read", "directed_reading", "deep_read", "deep_reading"}:
        return "directed_read"
    if compact in {"supplement", "supplement_read", "external_supplement", "retrieval"}:
        return "supplement"
    if compact in {"chapter_owner", "owner", "affected_chapter_revision", "chapter_revision", "omit", "exclude", "drop", ""}:
        return "chapter_owner"
    return compact


def _feedback_signature(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, default=_json_default, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:24]


def _merge_feedback_source_materials(
    packet: Mapping[str, Any],
    incoming: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], bool]:
    """Merge authoritative local/tool material by handle without copying claims."""

    rows: dict[str, dict[str, Any]] = {
        _text(item.get("source_handle")): dict(item)
        for item in (packet.get("source_materials") or ())
        if isinstance(item, Mapping) and _text(item.get("source_handle"))
    }
    before = _feedback_signature({key: _material_content(value) for key, value in rows.items()})
    for raw in incoming:
        if not isinstance(raw, Mapping):
            continue
        handle = _text(raw.get("source_handle"))
        if not handle:
            continue
        current = rows.get(handle, {})
        if current and _owner_identity_conflict(current, raw):
            rows[handle] = {**current, "material_identity_conflict": True,
                            "conflicting_materials": [dict(raw)]}
            continue
        # A returned row is authoritative only for the fields it actually
        # supplied.  Old cases/findings are never copied into a new unit here.
        rows[handle] = {**current, **dict(raw)}
    after = _feedback_signature({key: _material_content(value) for key, value in rows.items()})
    return list(rows.values()), before != after


def _owner_unit_id_remap(value: Mapping[str, Any] | None) -> dict[str, list[str]]:
    """Read an explicit owner supplied new-unit -> old-unit map."""

    if not isinstance(value, Mapping):
        return {}
    raw = value.get("unit_id_remap") or value.get("unit_remap") or value.get("unit_id_mapping")
    if not isinstance(raw, Mapping):
        return {}
    output: dict[str, list[str]] = {}
    for new_id, old_ids in raw.items():
        key = _text(new_id)
        if not key:
            continue
        if isinstance(old_ids, str):
            old_ids = [old_ids]
        if isinstance(old_ids, Sequence):
            output[key] = list(dict.fromkeys(_text(item) for item in old_ids if _text(item)))
    return output


def _validate_owner_plan_update(
    old_plan: Mapping[str, Any],
    updated_plan: Mapping[str, Any],
    source_materials: Sequence[Mapping[str, Any]],
    *,
    owner_response: Mapping[str, Any] | None = None,
) -> tuple[dict[str, list[str]], list[str]]:
    """Validate structural changes without guessing identity by list position."""

    errors: list[str] = []
    old_units = [item for item in (old_plan.get("units") or ()) if isinstance(item, Mapping)]
    new_units = [item for item in (updated_plan.get("units") or ()) if isinstance(item, Mapping)]
    old_ids = [_text(item.get("unit_id") or item.get("id")) for item in old_units]
    new_ids = [_text(item.get("unit_id") or item.get("id")) for item in new_units]
    old_ids = [item for item in old_ids if item]
    new_ids = [item for item in new_ids if item]
    remap = _owner_unit_id_remap(owner_response) or _owner_unit_id_remap(updated_plan)
    if len(new_ids) != len(set(new_ids)):
        errors.append("updated_plan_duplicate_unit_ids")
    structural_change = len(old_units) != len(new_units) or (old_ids and set(old_ids) != set(new_ids))
    if structural_change:
        if len(new_ids) != len(new_units) or not remap:
            errors.append("structural_unit_change_requires_explicit_unit_ids_and_remap")
        else:
            allowed_old = set(old_ids)
            if not allowed_old:
                errors.append("structural_unit_change_old_units_missing_stable_ids")
            for new_id, old_refs in remap.items():
                if new_id not in set(new_ids) or any(old_id not in allowed_old for old_id in old_refs):
                    errors.append("unit_id_remap_references_unknown_unit")
            if any(new_id not in remap for new_id in set(new_ids) - allowed_old):
                errors.append("unit_id_remap_missing_new_unit")
            mapped_old = {old_id for old_refs in remap.values() for old_id in old_refs}
            if allowed_old - set(new_ids) - mapped_old:
                errors.append("unit_id_remap_missing_previous_unit")
    available = {
        _text(item.get("source_handle")) for item in source_materials
        if isinstance(item, Mapping) and _owner_material_has_content(item)
        and not item.get("material_identity_conflict")
    }
    for unit in new_units:
        handles = _owner_referenced_source_handles(unit)
        missing = sorted(handle for handle in handles if re.fullmatch(r"P\d{3,}", handle) and handle not in available)
        if missing:
            errors.append("updated_unit_sources_unavailable:" + ",".join(missing))
    return remap, list(dict.fromkeys(errors))


def _owner_referenced_source_handles(*values: Any) -> set[str]:
    """Collect explicit source handles from owner inputs, without reading prose."""

    handles: set[str] = set()

    def visit(value: Any) -> None:
        if isinstance(value, Mapping):
            for key, child in value.items():
                if key == "source_handle":
                    handle = _text(child)
                    if handle:
                        handles.add(handle)
                elif key == "source_handles":
                    items = [child] if isinstance(child, str) else child
                    if isinstance(items, Sequence) and not isinstance(items, (str, bytes)):
                        handles.update(_text(item) for item in items if _text(item))
                visit(child)
        elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            for child in value:
                visit(child)

    for value in values:
        visit(value)
    return {handle for handle in handles if handle}


def _owner_material_has_content(row: Mapping[str, Any]) -> bool:
    """Recognize supplied study substance, not identity, status or proposed use.

    This is a presence check, not a quality score. Review-derived findings have
    exactly the same admission path as the original paper's saved A/B.
    """
    from .practical_materials import has_practical_content
    if row.get("material_identity_conflict") or _owner_identity_conflict(row, row):
        return False
    aliases = {
        "usable_content": "content", "summary": "explanation", "summary_text": "explanation",
        "planning_summary": "explanation", "work_summary": "explanation",
        "key_findings": "finding", "findings": "finding", "key_finding": "finding",
        "approach": "details", "mechanisms": "details", "mechanism": "details",
        "contribution_and_limits": "details", "facet_contribution": "details",
        "scope": "details", "problem": "details", "methods": "details",
        "body_markdown": "content", "plain_text": "text",
    }
    ignored = {"sources", "source_identity_map", "paper_identity", "references", "bibliography",
               "source_handles", "title", "doi", "paper_id", "source_handle", "year",
               "proposed_use", "intended_use", "question", "read_focus", "still_missing",
               "interpretation_limits", "limits", "remaining_points", "use_in_review"}
    def normalize(value: Any) -> Any:
        if isinstance(value, Mapping):
            return {aliases.get(str(k), str(k)): normalize(v) for k, v in value.items() if k not in ignored}
        if isinstance(value, (list, tuple)):
            return [normalize(v) for v in value]
        return value
    for key in ("study_summary_A", "review_planning_B", "deep_read_material", "local_passages",
                "supplement_gap_material", "supplement_gap_materials", "supplement_material", "supplement_materials",
                "tool_supplement_materials", "tool_materials", "material", "usable_content",
                "deep_read_materials", "local_passages_variants"):
        value = row.get(key)
        if isinstance(value, str):
            if value.strip():
                return True
        elif has_practical_content(normalize(value)):
            return True
    return False


def _owner_identity_conflict(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    identities = [{_text(row.get(key)) for key in ("paper_id", "canonical_paper_id") if _text(row.get(key))}
                  for row in (left, right)]
    if any(len(ids) > 1 for ids in identities) or (identities[0] and identities[1] and identities[0] != identities[1]):
        return True
    dois = [re.sub(r"^https?://(?:dx\.)?doi\.org/", "", _text(row.get("doi")).casefold())
            for row in (left, right)]
    return bool(dois[0] and dois[1] and dois[0] != dois[1])


def _resolve_owner_source_materials(
    *,
    source_materials: Sequence[Mapping[str, Any]],
    chapter_plan: Mapping[str, Any],
    chapter_feedback: Sequence[Mapping[str, Any]] = (),
    candidate_navigation: Mapping[str, Any] | None = None,
    candidate_materials: Sequence[Mapping[str, Any]] = (),
    pool_rows: Sequence[Mapping[str, Any]] = (),
    deep_material_by_paper: Mapping[str, Mapping[str, Any]] | None = None,
    tool_materials: Sequence[Mapping[str, Any]] = (),
    feedback_materials: Sequence[Mapping[str, Any]] = (),
    late_material_changes: Sequence[Mapping[str, Any]] = (),
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Close only selected sources from actual supplied channels, preserving provenance."""
    rows: dict[str, dict[str, Any]] = {}
    for item in source_materials:
        if isinstance(item, Mapping) and _text(item.get("source_handle")):
            # Keep the first authoritative identity. Duplicate records must go
            # through the same conflict/combination checks as candidate rows.
            rows.setdefault(_text(item.get("source_handle")), dict(item))
    referenced = _owner_referenced_source_handles(chapter_plan, chapter_feedback)
    report: dict[str, Any] = {"requested_handles": sorted(referenced), "resolved_from_current_pool": [],
                             "already_present": sorted(referenced & rows.keys()), "unresolved": []}
    candidates: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    def offer(channel: str, item: Mapping[str, Any], *, include_record: bool = True) -> None:
        handle = _text(item.get("source_handle"))
        if handle and include_record:
            normalized = dict(item)
            if not normalized.get("paper_id") and normalized.get("canonical_paper_id"):
                normalized["paper_id"] = normalized["canonical_paper_id"]
            candidates.setdefault(handle, []).append((channel, normalized))
        # A supplied original study can live inside a review record. Its own
        # content and identity travel together; parent identity or A/B are not
        # borrowed to manufacture material for an identity-only bibliography.
        for key in ("sources", "source_materials", "candidate_materials", "tool_supplement_materials"):
            nested = item.get(key) or []
            if isinstance(nested, Sequence) and not isinstance(nested, (str, bytes, Mapping)):
                for child in nested:
                    if isinstance(child, Mapping):
                        offer(f"{channel}.{key}", child)
    for item in source_materials:
        if isinstance(item, Mapping): offer("source_materials", item)
    for item in candidate_materials:
        if isinstance(item, Mapping): offer("candidate_materials", item)
    for item in (candidate_navigation or {}).get("candidate_materials") or []:
        if isinstance(item, Mapping): offer("candidate_navigation", item)
    for item in feedback_materials:
        if isinstance(item, Mapping): offer("feedback_materials", item)
    # Late source changes are an actual owner input channel.  The envelope
    # itself may be identity/status metadata; offer() must recurse to its
    # nested source rows so the same substantive-content and identity gates
    # decide what can be adopted.
    for item in late_material_changes:
        if isinstance(item, Mapping): offer("late_material_changes", item)
    for item in tool_materials:
        if isinstance(item, Mapping):
            # Full original records nested in a tool response have the same
            # adoption path as originals inside a source or navigation record.
            # Resolve the tool narrative itself through its existing identity
            # resolver below rather than attributing it to its container handle.
            offer("tool_materials", item, include_record=False)
    for raw in pool_rows:
        if not isinstance(raw, Mapping): continue
        if _text(raw.get("_source_handle")) not in referenced | rows.keys():
            continue
        pid = _text(raw.get("_paper_id") or _canonical_paper_id(raw))
        local = build_local_material_payload(raw, deep_material=(deep_material_by_paper or {}).get(pid))
        for key in ("local_passages", "deep_read_material"):
            if raw.get(key): local[key] = raw[key]
        offer("current_pool", local)
    tool_identity_rows = {handle: dict(item) for handle, item in rows.items()}
    for handle, values in candidates.items():
        for _, item in values:
            known = tool_identity_rows.get(handle)
            if known is None:
                tool_identity_rows[handle] = dict(item)
            elif not _owner_identity_conflict(known, item):
                tool_identity_rows[handle] = {**dict(item), **known}
    resolved_tools = resolve_tool_materials({
        "source_materials": list(tool_identity_rows.values()), "tool_materials": list(tool_materials),
    })
    for tool in resolved_tools:
        if not isinstance(tool, Mapping): continue
        for identity in tool.get("sources") or []:
            if not isinstance(identity, Mapping): continue
            # A tool narrative is reusable with its cited identity, without
            # pretending the original study has its own downloaded A/B card.
            if not any(_text(identity.get(k)) for k in ("paper_id", "doi", "title")): continue
            offer("tool_materials", {**dict(identity), "tool_materials": [dict(tool)]})

    def merge_material_fields(current: Mapping[str, Any], incoming: Mapping[str, Any],
                              *, prefer_incoming: bool) -> dict[str, Any]:
        merged = dict(current)
        for key, value in incoming.items():
            if key not in merged or merged[key] in (None, "", [], {}):
                merged[key] = value
        # Preserve intact, distinct material values, including their conditions.
        # Singular fields remain compatible with existing consumers; plural
        # fields carry complementary snapshots instead of silently losing them.
        families = (
            (("study_summary_A",), ("study_summary_A_variants",)),
            (("review_planning_B",), ("review_planning_B_variants",)),
            (("deep_read_material",), ("deep_read_materials",)),
            (("local_passages",), ("local_passages_variants",)),
            (("supplement_gap_material", "supplement_material"),
             ("supplement_materials", "supplement_gap_materials")),
        )
        ordered = (current, incoming)
        for singulars, plurals in families:
            material_rows = ordered
            if prefer_incoming and any(incoming.get(key) for key in (*singulars, *plurals)):
                # A current-pool refresh is an authoritative corrected snapshot,
                # not another complementary offer. Superseded content must not
                # be revived as a same-study variant (including stale aliases).
                material_rows = (incoming,)
                for key in (*singulars, *plurals):
                    merged.pop(key, None)
            values: list[Any] = []
            signatures: set[str] = set()
            for row in material_rows:
                parts = [row.get(key) for key in singulars]
                for key in plurals:
                    parts.extend(row.get(key) or [])
                for value in parts:
                    if value in (None, "", [], {}):
                        continue
                    signature = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
                    if signature not in signatures:
                        signatures.add(signature)
                        values.append(value)
            if not values:
                continue
            primary = next((key for key in singulars if merged.get(key) or incoming.get(key)), singulars[-1])
            merged[primary] = values[0]
            if len(values) > 1 or any(key in merged for key in plurals):
                merged[plurals[0]] = values[1:]
                # Existing consumers also accept the gap-prefixed alias. Keep
                # both aliases complete when both are present in a record.
                for key in plurals[1:]:
                    if key in merged:
                        merged[key] = values[1:]
        for key in ("tool_materials", "tool_supplement_materials"):
            if key not in current and key not in incoming:
                continue
            values = []
            signatures = set()
            for row in ordered:
                for value in row.get(key) or []:
                    signature = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
                    if signature not in signatures:
                        signatures.add(signature)
                        values.append(value)
            merged[key] = values
        return merged

    for handle in sorted(referenced | rows.keys()):
        current = rows.get(handle, {})
        channels = []
        conflict = False
        for channel, incoming in candidates.get(handle, []):
            if incoming.get("material_identity_conflict") or _owner_identity_conflict(current, incoming):
                report["unresolved"].append({"source_handle": handle, "reason": "source_identity_conflict",
                    "current_identity": {k: current.get(k) for k in ("paper_id", "doi", "title")},
                    "incoming_identity": {k: incoming.get(k) for k in ("paper_id", "doi", "title")}, "channel": channel})
                conflict = True
                continue
            if not _owner_material_has_content(incoming):
                continue
            # Current substantive snapshots supersede older content only after
            # identity agreement; empty cards never erase usable review material.
            current = merge_material_fields(current, incoming, prefer_incoming=channel == "current_pool")
            channels.append(channel)
        if current:
            if conflict: current["material_identity_conflict"] = True
            rows[handle] = current
        if handle in referenced and not conflict and not _owner_material_has_content(current):
            report["unresolved"].append({"source_handle": handle, "reason": "study_material_missing"})
        elif handle not in report["already_present"] and _owner_material_has_content(current) and not conflict:
            report["resolved_from_current_pool"].append({"source_handle": handle, "paper_id": current.get("paper_id"),
                                                       "material_channels": channels})
    return list(rows.values()), report


def _close_owner_response_materials(payload: Mapping[str, Any], response: Mapping[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Adoption may use any material the owner actually received, never its invented findings."""
    return _resolve_owner_source_materials(
        source_materials=payload.get("source_materials") or [],
        chapter_plan=_owner_response_plan(response) or payload.get("chapter_plan") or {},
        candidate_materials=payload.get("candidate_materials") or [],
        candidate_navigation=payload.get("candidate_navigation") or {},
        tool_materials=payload.get("tool_materials") or [],
        feedback_materials=payload.get("feedback_materials") or [],
        late_material_changes=payload.get("late_material_changes") or [],
    )


def _owner_projected_material_resolution(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Report only material channels present in the final owner request."""
    _, report = _resolve_owner_source_materials(
        source_materials=payload.get("source_materials") or [],
        chapter_plan=payload.get("chapter_plan") if isinstance(payload.get("chapter_plan"), Mapping) else {},
        chapter_feedback=payload.get("chapter_feedback") or [],
        candidate_navigation=payload.get("candidate_navigation") if isinstance(payload.get("candidate_navigation"), Mapping) else {},
        candidate_materials=payload.get("candidate_materials") or [],
        tool_materials=payload.get("tool_materials") or [],
        late_material_changes=payload.get("late_material_changes") or [],
    )
    # No pool rows are supplied here by design.  The resolver's historical
    # field name is retained for compatibility, while any candidate/tool/
    # late-channel resolutions are exposed under their truthful provenance.
    resolved = list(report.get("resolved_from_current_pool") or [])
    report["resolved_from_current_pool"] = [
        row for row in resolved
        if "current_pool" in (row.get("material_channels") or [])
    ]
    report["resolved_from_supplied_channels"] = [
        row for row in resolved
        if "current_pool" not in (row.get("material_channels") or [])
    ]
    return report


def _owner_response_plan(response: Mapping[str, Any]) -> dict[str, Any] | None:
    """Extract one complete plan from the supported owner response shapes."""

    for entry in ProgressiveReviewPlanner._improvement_entries(response):
        candidate = ProgressiveReviewPlanner._improvement_plan(entry)
        if isinstance(candidate, Mapping) and candidate:
            return dict(candidate)
    candidate = response.get("updated_plan")
    return dict(candidate) if isinstance(candidate, Mapping) and candidate else None


def _classify_owner_response(
    old_plan: Mapping[str, Any],
    response: Mapping[str, Any],
    source_materials: Sequence[Mapping[str, Any]],
    *,
    expected_chapter_id: str = "",
) -> tuple[str, dict[str, Any] | None, dict[str, list[str]], list[str]]:
    """Validate owner output before a caller treats a provider call as complete."""

    response_status = _text(response.get("status") or response.get("revision_status")).casefold()
    remap: dict[str, list[str]] = {}
    errors: list[str] = []
    updated_plan = _owner_response_plan(response)
    if expected_chapter_id:
        owned_entries = [entry for entry in ProgressiveReviewPlanner._improvement_entries(response)
                         if isinstance(ProgressiveReviewPlanner._improvement_plan(entry), Mapping)]
        returned_ids = {_text(entry.get("chapter_id") or entry.get("id")) for entry in owned_entries}
        returned_ids.update(_text(value) for value in
                            (response.get("chapter_id"), (updated_plan or {}).get("chapter_id")))
        if any(value and value != expected_chapter_id for value in returned_ids):
            return "unresolved", None, remap, ["owner_response_chapter_mismatch"]
    if response_status in {"failed", "error", "partial", "unresolved", "incomplete"}:
        return "unresolved", None, remap, ["owner_response_status:" + response_status]
    if updated_plan is not None:
        remap, errors = _validate_owner_plan_update(
            old_plan, updated_plan, source_materials, owner_response=response,
        )
        if errors:
            return "unresolved", None, remap, errors
        if response_status in {"no_change", "unchanged", "no-change", "reused"}:
            return "no_change", updated_plan, remap, []
        return "updated", updated_plan, remap, []
    if response_status in {"no_change", "unchanged", "no-change", "reused"}:
        return "no_change", dict(old_plan), remap, []
    return "unresolved", None, remap, ["owner_response_missing_complete_plan"]


def _canonicalize_feedback_materials(
    packet: Mapping[str, Any],
    incoming: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Attach local handles to raw supplement/deep material before owner use."""

    rows = [dict(item) for item in (packet.get("source_materials") or ()) if isinstance(item, Mapping)]
    rows.extend(dict(item) for item in (packet.get("candidate_materials") or ()) if isinstance(item, Mapping))
    rows.extend({**dict(item), "source_handle": handle} for handle, item in
                (packet.get("source_identity_map") or {}).items() if isinstance(item, Mapping))
    by_paper = {
        _text(item.get("paper_id") or item.get("canonical_paper_id")): _text(item.get("source_handle"))
        for item in rows
        if _text(item.get("paper_id") or item.get("canonical_paper_id")) and _text(item.get("source_handle"))
    }
    used = {
        int(match.group(1))
        for match in (re.fullmatch(r"P(\d+)", _text(item.get("source_handle"))) for item in rows)
        if match
    }
    next_number = max(used or {0}) + 1
    output: list[dict[str, Any]] = []
    for raw in incoming:
        if not isinstance(raw, Mapping):
            continue
        row = dict(raw)
        identity = row.get("record_identity") if isinstance(row.get("record_identity"), Mapping) else {}
        paper_id = _text(row.get("paper_id") or row.get("canonical_paper_id") or identity.get("paper_id") or identity.get("canonical_paper_id"))
        handle = by_paper.get(paper_id, "") or _text(row.get("source_handle"))
        if not handle and paper_id:
            handle = f"P{next_number:04d}"
            next_number += 1
            by_paper[paper_id] = handle
        if handle:
            row["source_handle"] = handle
        if paper_id and not _text(row.get("paper_id")):
            row["paper_id"] = paper_id
        output.append(row)
    return output


def run_feedback_loop(
    *,
    packet_path: str | Path,
    arrangement_path: str | Path,
    arrangement: Mapping[str, Any],
    owner_planner: Callable[[str, Mapping[str, Any]], Any],
    arrangement_runner: Callable[[Mapping[str, Any], Mapping[str, Any], Path], Mapping[str, Any]],
    writer_runner: Callable[[Mapping[str, Any], Mapping[str, Any], Path], Mapping[str, Any]],
    output_dir: str | Path,
    feedback_runner: Callable[[Sequence[Mapping[str, Any]], Mapping[str, Any], Path], Mapping[str, Any]] | None = None,
    resume: bool = True,
    execution_context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Consume one arrangement feedback envelope and rebuild downstream inputs.

    The callbacks are the existing arrangement and writer entry points supplied
    by the CLI; this function only sequences them and persists the authoritative
    owner plan.  Empty feedback reuses the current packet and downstream
    artifacts without issuing a new model call.
    """

    packet_file = Path(packet_path)
    arrangement_file = Path(arrangement_path)
    packet = _read_json(packet_file)
    if not isinstance(packet, Mapping):
        raise ProgressivePlanError("feedback_packet_must_be_object")
    arrangement_value = dict(arrangement)
    issues = [dict(item) for item in (arrangement_value.get("issues") or ()) if isinstance(item, Mapping)]

    def pending_arrangement(value: Mapping[str, Any]) -> dict[str, Any]:
        # Consume the existing validator's verdict, not unit count as proof of
        # completion. Legacy callbacks that omit validation remain compatible;
        # a supplied verdict must affirm success and contain no contrary signal.
        validation = value.get("validation")
        status = _text(validation.get("status")).casefold() if isinstance(validation, Mapping) else ""
        incomplete = not value.get("units")
        if "validation" in value:
            incomplete = incomplete or not isinstance(validation, Mapping) or (
                validation.get("ok") is False
                or validation.get("contract_ok") is False
                or validation.get("needs_arrangement") is True
                or bool(validation.get("errors"))
                or bool(validation.get("sources_never_mentioned") or validation.get("missing_sources"))
                or (bool(status) and status != "arranged")
                or not (validation.get("ok") is True or status == "arranged")
            )
        if not incomplete:
            return {}
        return {
            "status": "partial",
            "pending_arrangement": True,
            "arrangement_status": status or "partial",
            "arrangement_validation": validation,
            "writer": "",
        }

    original_pending = pending_arrangement(arrangement_value) if "validation" in arrangement_value else {}
    if not issues:
        return {
            "status": "reused",
            "updated_packet": str(packet_file),
            "arrangement": str(arrangement_file),
            "writer": "",
            "issues": [],
            **original_pending,
        }
    target_dir = Path(output_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    active_path = target_dir / "FEEDBACK_ACTIVE.json"
    previous_pointer: Mapping[str, Any] = {}
    if active_path.is_file():
        try:
            loaded_pointer = _read_json(active_path)
            if isinstance(loaded_pointer, Mapping):
                previous_pointer = loaded_pointer
        except ProgressivePlanError:
            previous_pointer = {}
    # Probe only local card/A/B content before deciding whether to call a tool
    # runner.  This keeps identical retries from repeating paid actions while
    # still invalidating the cache when a same-handle card changed.
    probe_packet = dict(packet)
    previous_artifact = Path(str(previous_pointer.get("artifact_dir") or ""))
    previous_packet_path = previous_artifact / "UPDATED_WRITER_PACKET.json"
    if previous_packet_path.is_file():
        try:
            previous_packet = _read_json(previous_packet_path)
        except ProgressivePlanError:
            previous_packet = {}
        if isinstance(previous_packet, Mapping):
            merged_previous, _ = _merge_feedback_source_materials(probe_packet, previous_packet.get("source_materials") or [])
            probe_packet["source_materials"] = merged_previous
            if isinstance(previous_packet.get("tool_materials"), list):
                probe_packet["tool_materials"] = list(previous_packet.get("tool_materials") or [])
            if isinstance(previous_packet.get("feedback_materials"), list):
                probe_packet["feedback_materials"] = list(previous_packet.get("feedback_materials") or [])
    probe_sources = [dict(item) for item in (probe_packet.get("source_materials") or ()) if isinstance(item, Mapping)]
    if probe_sources:
        refreshed_probe = _refresh_local_material_snapshots([{"source_materials": probe_sources}])[0]
        probe_packet["source_materials"] = refreshed_probe.get("source_materials") or probe_sources
    # Downstream packets always serialize these optional lists, while the
    # original packet may omit them.  Treat absent and empty as the same probe
    # input so a completed no-tool run can resume without a duplicate call.
    for optional_key in ("tool_materials", "feedback_materials"):
        if not probe_packet.get(optional_key):
            probe_packet.pop(optional_key, None)
    owner_issues = [item for item in issues if _feedback_action(item) == "chapter_owner"]
    action_issues = [item for item in issues if _feedback_action(item) != "chapter_owner"]
    resume_signature = _feedback_signature({
        "packet": probe_packet,
        "issues": issues,
        "execution_context": dict(execution_context or {}),
    })
    # Keep this probe identity separate from the downstream artifact identity.
    # A completed run must be reusable when its local inputs are unchanged;
    # changing a saved card changes this probe and therefore reopens the loop.
    resume_probe_signature = resume_signature
    previous_status = _text(previous_pointer.get("status")).casefold()
    reusable_statuses = {"complete", "completed", "updated", "updated_material", "reused", "no_change"}
    if resume and previous_pointer.get("resume_signature") == resume_signature and (
        previous_status in reusable_statuses or previous_pointer.get("pending_arrangement") is True
    ):
        previous_dir = Path(str(previous_pointer.get("artifact_dir") or ""))
        cached_outputs = (
            previous_dir / "UPDATED_WRITER_PACKET.json",
            previous_dir / "CHAPTER_ARRANGEMENT.json",
            previous_dir / "WRITTEN_RESULT.json",
        )
        if cached_outputs[0].is_file() and cached_outputs[1].is_file():
            cached_arrangement = _read_json(cached_outputs[1])
            pending = pending_arrangement(cached_arrangement) if isinstance(cached_arrangement, Mapping) else {
                "status": "partial", "pending_arrangement": True,
                "arrangement_status": "invalid_arrangement", "arrangement_validation": None, "writer": "",
            }
            if pending:
                # Older completed pointers may have been written after an
                # invalid arrangement. Keep their artifacts, but never reuse
                # that pointer as completed or restart paid callbacks just to
                # report its existing pending work.
                if _read_json(active_path) != previous_pointer:
                    raise ProgressivePlanError("feedback_result_stale_active_artifact")
                _atomic_json(active_path, {**dict(previous_pointer), **pending})
                return {
                    **pending,
                    "updated_packet": str(cached_outputs[0]),
                    "arrangement": str(cached_outputs[1]),
                    "issues": issues,
                    "owner_status": previous_pointer.get("owner_status") or "",
                    "input_signature": previous_pointer.get("input_signature") or resume_signature,
                    "resume_signature": resume_signature,
                    "reuse_reason": "identical_feedback_pending_arrangement",
                }
        if all(path.is_file() for path in cached_outputs):
            return {
                "status": "reused",
                "updated_packet": str(cached_outputs[0]),
                "arrangement": str(cached_outputs[1]),
                "writer": str(cached_outputs[2]),
                "issues": issues,
                "input_signature": previous_pointer.get("input_signature") or resume_signature,
                "resume_signature": resume_signature,
                "reuse_reason": "identical_feedback_and_material_inputs",
            }
        if previous_status in {"reused", "no_change"} or (
            previous_pointer.get("pending_arrangement") is True and original_pending
        ):
            if original_pending:
                if _read_json(active_path) != previous_pointer:
                    raise ProgressivePlanError("feedback_result_stale_active_artifact")
                _atomic_json(active_path, {**dict(previous_pointer), **original_pending})
            return {
                "status": "reused",
                "updated_packet": str(packet_file),
                "arrangement": str(arrangement_file),
                "writer": "",
                "issues": issues,
                "resume_signature": resume_signature,
                "reuse_reason": "owner_no_change_and_material_inputs_unchanged",
                **original_pending,
            }
    _atomic_json(active_path, {
        "resume_signature": resume_signature,
        "status": "in_progress",
        "artifact_dir": str(target_dir / (resume_signature + ".staging")),
    })
    staging_dir = target_dir / (resume_signature + ".staging")
    staging_dir.mkdir(parents=True, exist_ok=True)
    working_packet = dict(packet)
    action_result: dict[str, Any] = {}
    material_changed = False
    tool_materials: list[dict[str, Any]] = []
    feedback_materials: list[dict[str, Any]] = []
    if action_issues:
        if feedback_runner is None:
            _atomic_json(active_path, {
                "resume_signature": resume_probe_signature,
                "status": "partial",
                "artifact_dir": str(staging_dir),
                "unhandled_actions": [_feedback_action(item) for item in action_issues],
            })
            return {
                "status": "partial",
                "updated_packet": str(packet_file),
                "arrangement": str(arrangement_file),
                "writer": "",
                "issues": issues,
                "unhandled_actions": [_feedback_action(item) for item in action_issues],
            }
        raw_action_result = feedback_runner(action_issues, packet, staging_dir)
        action_result = dict(raw_action_result or {}) if isinstance(raw_action_result, Mapping) else {
            "status": "partial", "error": "feedback_runner_return_not_object",
        }
        incoming = _canonicalize_feedback_materials(
            working_packet, action_result.get("source_materials") or (),
        )
        merged_sources, material_changed = _merge_feedback_source_materials(working_packet, incoming)
        if incoming:
            working_packet["source_materials"] = merged_sources
        tool_materials = _canonicalize_feedback_materials(
            working_packet, action_result.get("tool_materials") or (),
        )
        feedback_materials = _canonicalize_feedback_materials(
            working_packet, action_result.get("feedback_materials") or (),
        )
        before_tool_materials = packet.get("tool_materials") or []
        before_feedback_materials = packet.get("feedback_materials") or []
        if tool_materials:
            working_packet["tool_materials"] = [
                *[dict(item) for item in (working_packet.get("tool_materials") or ()) if isinstance(item, Mapping)],
                *tool_materials,
            ]
        if feedback_materials:
            working_packet["feedback_materials"] = [
                *[dict(item) for item in (working_packet.get("feedback_materials") or ()) if isinstance(item, Mapping)],
                *feedback_materials,
            ]
        material_changed = material_changed or _feedback_signature({
            "tool_materials": before_tool_materials,
            "feedback_materials": before_feedback_materials,
        }) != _feedback_signature({
            "tool_materials": working_packet.get("tool_materials") or [],
            "feedback_materials": working_packet.get("feedback_materials") or [],
        })
        owner_issues.extend(dict(item) for item in (action_result.get("owner_feedback") or ()) if isinstance(item, Mapping))
        if material_changed and not owner_issues:
            owner_issues.append({
                "action": "chapter_owner",
                "problem": "Review the updated local material for this chapter and retain or revise the plan with its actual conditions and limits.",
                "source_handles": [
                    _text(item.get("source_handle")) for item in incoming
                    if _text(item.get("source_handle"))
                ],
            })
    if not owner_issues:
        unresolved_actions = bool(
            action_issues and (
                action_result.get("status") not in {"fulfilled", "complete", "completed", "reused", "local_material_ready"}
                or action_result.get("unmet_actions")
            )
        )
        _atomic_json(active_path, {
            "resume_signature": resume_probe_signature,
            "status": "partial" if unresolved_actions else "reused",
            "artifact_dir": str(staging_dir),
            **(original_pending if not unresolved_actions else {}),
        })
        return {
            "status": "partial" if unresolved_actions else "reused",
            "updated_packet": str(packet_file),
            "arrangement": str(arrangement_file),
            "writer": "",
            "issues": issues,
            "action_result": action_result,
            **original_pending,
        }
    chapter = working_packet.get("chapter") if isinstance(working_packet.get("chapter"), Mapping) else {}
    chapter_plan = working_packet.get("chapter_plan") if isinstance(working_packet.get("chapter_plan"), Mapping) else {}
    # The signature includes fresh local/tool material, so a same-handle card
    # change invalidates a previous loop even when the thesis is unchanged.
    input_signature = _feedback_signature({
        "packet": working_packet,
        "issues": owner_issues,
        "actions": action_issues,
        "action_status": action_result.get("status"),
        "material_changed": material_changed,
        "tool_materials": tool_materials,
        "feedback_materials": feedback_materials,
        "execution_context": dict(execution_context or {}),
    })
    artifact_dir = target_dir / input_signature
    artifact_dir.mkdir(parents=True, exist_ok=True)
    outputs = (
        artifact_dir / "UPDATED_WRITER_PACKET.json",
        artifact_dir / "CHAPTER_ARRANGEMENT.json",
        artifact_dir / "WRITTEN_RESULT.json",
    )
    _atomic_json(active_path, {
        "resume_signature": resume_probe_signature,
        "input_signature": input_signature,
        "artifact_dir": str(artifact_dir),
        "status": "in_progress",
    })

    def assert_active() -> None:
        current = _read_json(active_path)
        if not isinstance(current, Mapping) or current.get("input_signature") != input_signature or current.get("artifact_dir") != str(artifact_dir):
            raise ProgressivePlanError("feedback_result_stale_active_artifact")

    config = ProgressivePlannerConfig(
        topic_id="feedback-loop",
        pool_path=packet_file,
        plan_path=packet_file,
        output_dir=artifact_dir,
        planning_revision_enabled=True,
        shared_deep_read_budget=0,
        chapter_workers=1,
    )
    planner = ProgressiveReviewPlanner(config, planner=owner_planner)
    owner_result = planner.revise_from_arrangement_issues(
        chapter=chapter,
        chapter_plan=chapter_plan,
        source_materials=working_packet.get("source_materials") or [],
        arrangement={**arrangement_value, "issues": owner_issues},
        research_question=_text(working_packet.get("research_question")),
        candidate_navigation=working_packet.get("candidate_navigation") if isinstance(working_packet.get("candidate_navigation"), Mapping) else None,
        candidate_materials=working_packet.get("candidate_materials") or [],
        tool_materials=working_packet.get("tool_materials") or tool_materials,
        feedback_materials=working_packet.get("feedback_materials") or feedback_materials,
    )
    updated_plan = owner_result.get("updated_plan")
    owner_status = _text(owner_result.get("status"))
    if not isinstance(updated_plan, Mapping):
        assert_active()
        _atomic_json(active_path, {
            "input_signature": input_signature, "status": "partial",
            "resume_signature": resume_probe_signature, "artifact_dir": str(artifact_dir),
            "owner_status": owner_status, "structural_errors": owner_result.get("structural_errors") or [],
        })
        return {
            "status": "partial",
            "updated_packet": str(packet_file),
            "arrangement": str(arrangement_file),
            "writer": "",
            "issues": issues,
            "owner_status": owner_status or "unresolved",
            "owner_payload": owner_result.get("owner_payload") or {},
            "structural_errors": owner_result.get("structural_errors") or [],
            "action_result": action_result,
        }
    unresolved_actions = bool(
        action_issues and (
            action_result.get("status") not in {"fulfilled", "complete", "completed", "reused", "local_material_ready"}
            or action_result.get("unmet_actions")
        )
    )
    if owner_status == "no_change" and not material_changed:
        assert_active()
        status = "partial" if unresolved_actions else "reused"
        _atomic_json(active_path, {"input_signature": input_signature, "resume_signature": resume_probe_signature,
                                  "artifact_dir": str(artifact_dir), "status": status, "owner_status": "no_change",
                                  **(original_pending if not unresolved_actions else {})})
        return {
            "status": status,
            "updated_packet": str(packet_file),
            "arrangement": str(arrangement_file),
            "writer": "",
            "issues": issues,
            "owner_status": "no_change",
            "action_result": action_result,
            **original_pending,
        }
    assert_active()
    updated_packet = dict(working_packet)
    updated_packet["chapter_plan"] = dict(updated_plan)
    adopted = (owner_result.get("rebuild_arrangement_input") or {}).get("source_materials")
    if adopted is not None:
        updated_packet["source_materials"] = adopted
        identity_map = dict(updated_packet.get("source_identity_map") or {})
        for material in adopted:
            if material.get("source_handle"):
                identity_map[material["source_handle"]] = {**identity_map.get(material["source_handle"], {}),
                    **{k: material.get(k) for k in ("paper_id", "title", "doi", "year") if material.get(k)}}
        updated_packet["source_identity_map"] = identity_map
    updated_packet["feedback_issues"] = [dict(item) for item in issues]
    updated_packet["feedback_action_result"] = action_result
    updated_packet["feedback_materials"] = feedback_materials
    updated_packet["unit_id_remap"] = owner_result.get("unit_id_remap") or {}
    updated_packet_path = artifact_dir / "UPDATED_WRITER_PACKET.json"
    _atomic_json(updated_packet_path, updated_packet)
    assert_active()
    rebuilt_arrangement = dict(arrangement_runner(updated_packet, {**arrangement_value, "issues": owner_issues}, artifact_dir))
    rebuilt_arrangement_path = artifact_dir / "CHAPTER_ARRANGEMENT.json"
    _atomic_json(rebuilt_arrangement_path, rebuilt_arrangement)
    pending = pending_arrangement(rebuilt_arrangement)
    if pending:
        assert_active()
        # Adopted material is already persisted in the updated packet. Match
        # the next local probe so unchanged pending work does not repeat paid
        # callbacks, including when the owner adopted a supplied candidate.
        pending_probe = dict(probe_packet)
        pending_sources, _ = _merge_feedback_source_materials(pending_probe, updated_packet.get("source_materials") or [])
        if pending_sources:
            pending_probe["source_materials"] = _refresh_local_material_snapshots(
                [{"source_materials": pending_sources}])[0].get("source_materials") or pending_sources
        for key in ("tool_materials", "feedback_materials"):
            if updated_packet.get(key): pending_probe[key] = updated_packet[key]
            else: pending_probe.pop(key, None)
        resume_probe_signature = _feedback_signature({"packet": pending_probe, "issues": issues,
                                                    "execution_context": dict(execution_context or {})})
        _atomic_json(active_path, {"input_signature": input_signature, "resume_signature": resume_probe_signature,
                                  "artifact_dir": str(artifact_dir), "owner_status": owner_status, **pending})
        return {
            **pending,
            "updated_packet": str(updated_packet_path),
            "arrangement": str(rebuilt_arrangement_path),
            "issues": issues,
            "owner_status": owner_status,
            "action_result": action_result,
            "input_signature": input_signature,
            "resume_signature": resume_probe_signature,
        }
    assert_active()
    written = dict(writer_runner(updated_packet, rebuilt_arrangement, artifact_dir))
    writer_path = artifact_dir / "WRITTEN_RESULT.json"
    _atomic_json(writer_path, written)
    body = written.get("body_markdown")
    if isinstance(body, str):
        assert_active()
        (artifact_dir / "WRITTEN_BODY.md").write_text(body.rstrip() + "\n", encoding="utf-8")
    # Consume the REAL writer result shape: a body being present never means
    # the problem is resolved.  An explicit incomplete flag, a length cutoff,
    # new writer-issued issues, or a partial multi-unit dispatch all keep the
    # run partial and surface the pending work in the final report.
    written_issues = [
        dict(item) for item in (written.get("issues") or [])
        if isinstance(item, Mapping)
    ]
    writer_complete = written.get("complete")
    writer_completion = _text(written.get("completion_status"))
    pending_units = [
        _text(item) for item in (written.get("affected_units") or [])
        if _text(item)
    ] if _text(written.get("status")).casefold() == "partial" else []
    unresolved_writer = (
        writer_complete is False
        or writer_completion in {"partial_length", "partial", "unresolved"}
        or bool(written_issues)
        or bool(pending_units)
    )
    final_status = "partial" if (
        action_result.get("status") in {"partial", "unmet", "failed", "external_research_required"}
        or _text(written.get("status")).casefold() in {"partial", "unresolved", "failed"}
        or unresolved_writer
        or (not isinstance(written.get("body_markdown"), str) and not written.get("body_path"))
    ) else ("updated_material" if material_changed and owner_status == "no_change" else owner_status or "updated")
    # Candidate adoption adds real rows to the persisted packet. The next
    # replay probes those same rows; fingerprint that material-complete input
    # now so an identical request does not require a second owner call.
    completed_probe = dict(probe_packet)
    completed_sources, _ = _merge_feedback_source_materials(completed_probe, updated_packet.get("source_materials") or [])
    if completed_sources:
        completed_probe["source_materials"] = _refresh_local_material_snapshots(
            [{"source_materials": completed_sources}])[0].get("source_materials") or completed_sources
    for key in ("tool_materials", "feedback_materials"):
        if updated_packet.get(key): completed_probe[key] = updated_packet[key]
        else: completed_probe.pop(key, None)
    resume_probe_signature = _feedback_signature({"packet": completed_probe, "issues": issues,
                                                "execution_context": dict(execution_context or {})})
    assert_active()
    _atomic_json(active_path, {"input_signature": input_signature, "resume_signature": resume_probe_signature, "artifact_dir": str(artifact_dir), "status": final_status, "owner_status": owner_status})
    return {
        "status": final_status,
        "updated_packet": str(updated_packet_path),
        "arrangement": str(rebuilt_arrangement_path),
        "writer": str(writer_path),
        "issues": [dict(item) for item in issues if isinstance(item, Mapping)],
        # Honest bookkeeping from the real writer result, for the caller's
        # final report; empty lists mean nothing is pending.
        "writer_complete": None if writer_complete is None else bool(writer_complete),
        "writer_completion": writer_completion,
        "writer_issues": written_issues,
        "pending_units": pending_units,
        "owner_payload": owner_result.get("owner_payload") or {},
        "action_result": action_result,
        "input_signature": input_signature,
        "resume_signature": resume_probe_signature,
        "unit_id_remap": owner_result.get("unit_id_remap") or {},
    }


def _directed_chapter_ids(task: Mapping[str, Any] | None) -> list[str]:
    task = task if isinstance(task, Mapping) else {}
    owners = task.get("chapter_ids") or task.get("assigned_chapters") or []
    if isinstance(owners, str):
        owners = [owners]
    if task.get("chapter_id"):
        owners = [*owners, task["chapter_id"]]
    return list(dict.fromkeys(_text(value) for value in owners if _text(value)))


def _merge_directed_tasks(tasks: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for raw in tasks:
        paper_id = _text(raw.get("paper_id") or raw.get("canonical_paper_id"))
        if not paper_id:
            continue
        requirements = _directed_task_requirements(raw)
        task_key = paper_id + ":" + _directed_task_signature(raw)
        raw = {**dict(raw), **requirements}
        row = merged.setdefault(task_key, {
            "paper_id": paper_id,
            "chapter_ids": [],
            "questions": [],
            "required_outputs": [],
            "knowledge_gaps": [],
            "reasons": [],
            "priority": raw.get("priority", 0),
        })
        if raw.get("retry_empty_result") is True:
            row["retry_empty_result"] = True
        if raw.get("round_specs") and not row.get("round_specs"):
            row["round_specs"] = [dict(spec) for spec in raw["round_specs"] if isinstance(spec, Mapping)]
        row["chapter_ids"] = list(dict.fromkeys([*row["chapter_ids"], *_directed_chapter_ids(raw)]))
        for key in ("focus", "section"):
            value = _text(raw.get(key))
            if value:
                row[key] = value
        for key in ("questions", "required_outputs"):
            values = raw.get(key) or ((raw.get("question") or raw.get("focus")) if key == "questions" else None) or []
            if isinstance(values, (str, Mapping)):
                values = [values]
            if isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
                existing = {json.dumps(item, ensure_ascii=False, sort_keys=True, default=_json_default) for item in row[key]}
                for item in values:
                    normalized = dict(item) if isinstance(item, Mapping) else ({("question" if key == "questions" else "description"): str(item)} if _text(item) else None)
                    if normalized is not None:
                        encoded = json.dumps(normalized, ensure_ascii=False, sort_keys=True, default=_json_default)
                        if encoded not in existing:
                            row[key].append(normalized)
                            existing.add(encoded)
        for key, value in (("knowledge_gaps", raw.get("knowledge_gap")), ("reasons", raw.get("reason") or raw.get("expected_information_gain"))):
            if _text(value) and _text(value) not in row[key]:
                row[key].append(_text(value))
        for key in ("knowledge_gaps", "reasons"):
            values = raw.get(key) or []
            if isinstance(values, str):
                values = [values]
            row[key] = list(dict.fromkeys([*row[key], *[_text(value) for value in values if _text(value)]]))
        try:
            row["priority"] = max(float(row.get("priority") or 0), float(raw.get("priority") or 0))
        except (TypeError, ValueError):
            pass
    return list(merged.values())


def _normalize_gaps(gaps: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    from .planning_material_triage import normalize_intended_use

    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, raw in enumerate(gaps, start=1):
        gap_id = _safe_id(raw.get("gap_id") or raw.get("id"), f"gap_{index:02d}")
        if gap_id in seen:
            continue
        seen.add(gap_id)
        question = _text(raw.get("gap_question") or raw.get("question"))
        if not question:
            continue
        queries = []
        raw_queries = raw.get("targeted_queries") or raw.get("queries") or []
        if isinstance(raw_queries, str):
            raw_queries = [raw_queries]
        for item in raw_queries:
            if isinstance(item, Mapping):
                query = _text(item.get("query_text") or item.get("query") or item.get("text"))
                kind = _text(item.get("query_type") or item.get("type") or "keyword").casefold()
                facet_id = _text(item.get("facet_id") or "F1")
            else:
                query = _text(item)
                kind = "keyword"
                facet_id = "F1"
            if query and kind in {"keyword", "question"}:
                queries.append({"query_text": query, "query_type": kind, "facet_id": facet_id})
        raw_criteria = raw.get("success_criteria") or []
        if isinstance(raw_criteria, str):
            raw_criteria = [raw_criteria]
        reuse_facets = raw.get("reuse_plan_facet_ids") or raw.get("optional_reuse_plan_facet_ids") or []
        if isinstance(reuse_facets, str):
            reuse_facets = [reuse_facets]
        criteria = [str(x).strip() for x in raw_criteria if _text(x)]
        round_specs = [dict(item) for item in (raw.get("round_specs") or ()) if isinstance(item, Mapping)]
        if not round_specs and queries:
            round_specs = [{"round": 1, "targeted_queries": queries[:3]}]
        normalized.append({
            "gap_id": gap_id,
            "gap_question": question,
            "success_criteria": criteria,
            "required_outputs": _supplement_requirement_rows(raw.get("required_outputs")),
            "targeted_queries": queries[:3],
            "round_specs": round_specs or ([{"round": 1, "targeted_queries": queries[:3]}] if queries else []),
            "reuse_plan_facet_ids": list(dict.fromkeys(_text(x) for x in reuse_facets if _text(x)))[:3],
            "known_papers": [dict(x) if isinstance(x, Mapping) else {"paper_id": str(x)} for x in (raw.get("known_papers") or []) if isinstance(x, Mapping) or _text(x)],
            "reviewed_references": [dict(x) for x in (raw.get("reviewed_references") or []) if isinstance(x, Mapping)],
            "chapter_ids": _directed_chapter_ids(raw),
            "priority": raw.get("priority", 0),
            **{key: raw[key] for key in ("intended_use", "user_scope", "required_concepts", "known_paper_handles", "comparison_object", "need_id", "retry_empty_result") if key in raw},
        })
        if not normalized[-1]["success_criteria"]:
            normalized[-1]["success_criteria"] = ["Return directly relevant evidence or state why the gap remains unresolved."]
        if "intended_use" in normalized[-1]:
            # A mixed label describes one task, not an unsupported tool route.
            # Quantitative and application-oriented reading retains the more capable reader.
            uses = {
                normalize_intended_use(use)
                for use in re.split(r"[^a-z_]+", _text(raw.get("intended_use")).casefold())
            }
            normalized[-1]["intended_use"] = next((use for use in (
                "quantification", "application_outcome", "comparison", "mechanism", "study_design", "background"
            ) if use in uses), "mechanism")
    return normalized


def _all_directed_ids(record: Mapping[str, Any]) -> set[str]:
    output: set[str] = {_text(value) for value in record.get("consumed_paper_ids") or []}
    for item in record.get("directed_results") or []:
        if isinstance(item, Mapping):
            for paper_id in item.get("consumed_paper_ids", item.get("attempted_paper_ids") or []):
                output.add(_text(paper_id))
    return {item for item in output if item}


def _directed_task_requirements(task: Mapping[str, Any] | None) -> dict[str, Any]:
    """Normalize the scientific request fields used to decide read reuse."""

    task = task if isinstance(task, Mapping) else {}
    focus = _text(task.get("focus"))
    section = _text(task.get("section"))
    gaps = task.get("knowledge_gaps") or task.get("knowledge_gap") or task.get("reasons") or task.get("reason") or []
    if isinstance(gaps, str):
        gaps = [gaps]
    gaps = sorted({_text(value) for value in gaps if _text(value)})
    raw_outputs = task.get("required_outputs") or []
    if isinstance(raw_outputs, (str, Mapping)):
        raw_outputs = [raw_outputs]
    outputs: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_outputs, start=1):
        item = dict(raw) if isinstance(raw, Mapping) else {"description": _text(raw)}
        outputs.append({
            "output_id": _text(item.get("output_id") or item.get("id")) or f"O{index:02d}",
            "output_type": _text(item.get("output_type") or item.get("type") or "practical_material"),
            "description": _text(item.get("description") or item.get("purpose") or item.get("required_output")),
        })
    explicit_outputs = bool(outputs)
    output_ids = [row["output_id"] for row in outputs]
    raw_questions = task.get("questions") or []
    if not raw_questions and task.get("question"):
        raw_questions = [task.get("question")]
    if not raw_questions and focus:
        raw_questions = [{"question": focus}]
    if isinstance(raw_questions, (str, Mapping)):
        raw_questions = [raw_questions]
    questions: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_questions, start=1):
        item = dict(raw) if isinstance(raw, Mapping) else {"question": _text(raw)}
        question = _text(item.get("question") or item.get("ask") or item.get("what_to_extract"))
        purpose = _text(item.get("purpose") or item.get("use") or item.get("required_output") or question)
        output_ids = item.get("required_output_ids") or item.get("output_ids") or []
        if isinstance(output_ids, str):
            output_ids = [output_ids]
        output_ids = [_text(value) for value in output_ids if _text(value)]
        if not output_ids:
            if explicit_outputs:
                output_ids = [outputs[min(index - 1, len(outputs) - 1)]["output_id"]]
            else:
                output_id = f"O{index:02d}"
                outputs.append({
                    "output_id": output_id,
                    "output_type": "practical_material",
                    "description": _text(item.get("purpose") or item.get("required_output") or question),
                })
                output_ids.append(output_id)
        if section:
            section_note = f"Reading position: {section}"
            if section_note not in purpose:
                purpose = f"{section_note}; {purpose}" if purpose else section_note
        question_row = {
            "question_id": _text(item.get("question_id") or item.get("id")) or f"Q{index:02d}",
            "question": question,
            "purpose": purpose,
            "gap_key": _text(item.get("gap_key") or item.get("knowledge_gap")) or "; ".join(gaps),
            "required_output_ids": sorted(set(output_ids)),
        }
        questions.append(question_row)
    if not questions:
        question = _text(task.get("knowledge_gap") or task.get("reason") or "Extract the paper's evidence relevant to the coordinated review scope.")
        if not outputs:
            outputs = [{"output_id": "O01", "output_type": "practical_material", "description": "Source-based findings, conditions, methods and limits useful to the review."}]
        purpose = "Supply a concrete, attributed case for the coordinated review."
        if section:
            section_note = f"Reading position: {section}"
            purpose = f"{section_note}; {purpose}" if section_note not in purpose else purpose
        questions = [{
            "question_id": "Q01", "question": question,
            "purpose": purpose,
            "gap_key": "; ".join(gaps),
            "required_output_ids": sorted(row["output_id"] for row in outputs),
        }]
    normalized = {
        "questions": questions,
        "required_outputs": outputs,
        "knowledge_gaps": sorted({_text(value) for value in gaps if _text(value)}),
    }
    if focus:
        normalized["focus"] = focus
    if section:
        normalized["section"] = section
    return normalized


def _directed_task_signature(task: Mapping[str, Any] | None) -> str:
    return _material_content_signature(_directed_task_requirements(task))


def _material_task_signature(material: Mapping[str, Any] | None) -> str:
    if not isinstance(material, Mapping):
        return ""
    for key in ("_progressive_task_signature", "progressive_task_signature", "task_signature"):
        signature = _text(material.get(key))
        if signature:
            return signature
    provenance = material.get("output_provenance") if isinstance(material.get("output_provenance"), Mapping) else {}
    return _text(provenance.get("task_signature"))


def _directed_material_compatible(task: Mapping[str, Any], material: Mapping[str, Any] | None) -> bool:
    """Return true only for an explicitly task-bound prior reading.

    Older paper-only artifacts remain useful context, but they are not proof
    that the current question or required output was answered.
    """

    expected = _directed_task_signature(task)
    actual = _material_task_signature(material)
    # A cached task-bound response with no current answer is incomplete.  It
    # remains useful history, but must not suppress a later explicit retry.
    return bool(expected and actual and expected == actual and _directed_material_status(task, material) == "fulfilled")


def _directed_material_status(task: Mapping[str, Any], material: Mapping[str, Any] | None) -> str:
    """Classify only the current answer, never a question row or retained history."""
    from .directed_reading import practical_result_status

    if not isinstance(material, Mapping):
        return "unmet"
    current = dict(material)
    if "current_question_material" in material:
        rows = _material_current_question_rows(material)
        current["question_material"] = rows
        current["content"] = {
            **(dict(material["content"]) if isinstance(material.get("content"), Mapping) else {}),
            "question_material": rows,
        }
    return practical_result_status(current, _directed_task_requirements(task)["questions"])


def _directed_material_remaining_points(material: Mapping[str, Any] | None) -> str:
    """Preserve the unresolved points already recorded by a partial reading."""

    if not isinstance(material, Mapping):
        return ""
    values: list[str] = []

    def add(value: Any) -> None:
        if isinstance(value, Mapping):
            for key in ("remaining_points", "remaining_gap", "open_questions", "still_missing"):
                if key in value:
                    add(value.get(key))
            return
        if isinstance(value, (list, tuple)):
            for item in value:
                add(item)
            return
        text = _text(value)
        if text and text not in values:
            values.append(text)

    rows = _material_current_question_rows(material)
    if not rows:
        rows = _material_question_rows(material)
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        for key in ("remaining_points", "remaining_gap", "open_questions"):
            add(row.get(key))
    content = material.get("content") if isinstance(material.get("content"), Mapping) else {}
    for source in (material, content):
        for key in ("remaining_points", "remaining_gap", "open_questions", "still_missing"):
            add(source.get(key))
    return "; ".join(values)


def _directed_material_partial_reuse_compatible(
    task: Mapping[str, Any],
    material: Mapping[str, Any] | None,
    *,
    candidate: Mapping[str, Any],
    config: ProgressivePlannerConfig,
    explicit_prior_ids: set[str] | None = None,
) -> bool:
    """Allow only a useful, source-proven partial result to resume unchanged.

    Fulfillment remains governed by ``_directed_material_compatible``.  This
    helper only prevents an identical partial from being sent to the reader
    again; its unresolved points remain visible to the retrieval loop.
    """

    if not isinstance(material, Mapping):
        return False
    expected = _directed_task_signature(task)
    actual = _material_task_signature(material)
    if not expected or expected != actual:
        return False
    if not _directed_material_runtime_compatible(material, config, explicit_prior_ids):
        return False
    if _directed_material_status(task, material) != "partial":
        return False
    return _prior_read_source_compatible(candidate, material)


def _directed_material_partial_reuse_result(
    task: Mapping[str, Any], material: Mapping[str, Any],
) -> dict[str, Any]:
    """Project retained partial material into the external-closure contract."""

    paper_id = _text(material.get("paper_id") or material.get("canonical_paper_id") or task.get("paper_id"))
    return {
        "status": "partial",
        "materials": [dict(material)],
        "consumed_paper_ids": [paper_id] if paper_id else [],
        "attempted_paper_ids": [],
        "task_signature": _directed_task_signature(task),
        "task_reused": True,
        "reused": True,
        "partial_reused": True,
        "network_call": False,
        "still_missing": _directed_material_remaining_points(material),
    }


def _material_question_rows(material: Mapping[str, Any] | None) -> list[Any]:
    if not isinstance(material, Mapping):
        return []
    rows = material.get("question_material")
    if not isinstance(rows, list):
        content = material.get("content") if isinstance(material.get("content"), Mapping) else {}
        rows = content.get("question_material")
    return list(rows) if isinstance(rows, list) else []


def _material_current_question_rows(material: Mapping[str, Any] | None) -> list[Any]:
    """Return rows for the current request, excluding retained history."""

    if not isinstance(material, Mapping):
        return []
    rows = material.get("current_question_material")
    if isinstance(rows, list):
        return list(rows)
    return _material_question_rows(material)


def _unique_question_rows(rows: Sequence[Any]) -> list[Any]:
    output: list[Any] = []
    seen: set[str] = set()
    for row in rows:
        key = json.dumps(row, ensure_ascii=False, sort_keys=True, default=_json_default)
        if key not in seen:
            seen.add(key)
            output.append(row)
    return output


def _decorate_directed_material(
    material: Mapping[str, Any],
    *,
    task: Mapping[str, Any],
    prior_material: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Bind a returned reading to its request and retain legacy question output."""

    output = dict(material)
    current_identity = {**(dict(material["paper_identity"]) if isinstance(material.get("paper_identity"), Mapping) else {}),
                        **{key: material[key] for key in ("paper_id", "canonical_paper_id", "doi") if material.get(key)}}
    if prior_material and _saved_card_identity_conflict(current_identity, prior_material) is not None:
        prior_material = None  # Do not splice another paper's answer into history.
    if prior_material and _prior_read_source_hash(material) and _prior_read_source_hash(material) != _prior_read_source_hash(prior_material):
        # Earlier artifacts stay intact on disk. Do not rebind superseded
        # findings or reference numbers to corrected current source content.
        output["prior_reading_compatibility"] = "source_changed_or_unverified"
        prior_material = None
    output["_progressive_task_signature"] = _directed_task_signature(task)
    output["_progressive_task_requirements"] = _directed_task_requirements(task)
    if prior_material:
        # Re-entering an earlier task can restore it from the reader store
        # while the paper-level cache holds a later partial task. Keep their
        # shared history, but never duplicate the current answer as history.
        # This makes both same-task and cross-task replay idempotent.
        current_questions = _material_current_question_rows(material)
        current_keys = {json.dumps(row, ensure_ascii=False, sort_keys=True, default=_json_default)
                        for row in current_questions}
        prior_questions = [row for row in _material_question_rows(prior_material)
                           if json.dumps(row, ensure_ascii=False, sort_keys=True, default=_json_default) not in current_keys]
        if prior_questions:
            # Keep the complete reading history in the field consumed by
            # material compaction and chapter payload construction.  The
            # current rows remain separate so fulfillment of the new request
            # never succeeds merely because an older answer was retained.
            output["prior_question_material"] = _unique_question_rows(prior_questions)
            output["current_question_material"] = current_questions
            output["question_material"] = _unique_question_rows([
                *prior_questions, *_material_question_rows(material), *current_questions,
            ])
    if "current_question_material" not in output:
        current_questions = _material_question_rows(material)
        if current_questions:
            output["current_question_material"] = current_questions
    return output


def _blocked_directed_ids(record: Mapping[str, Any]) -> set[str]:
    output: set[str] = set()
    for item in record.get("directed_results") or []:
        if isinstance(item, Mapping):
            output.update(_text(value) for value in item.get("blocked_paper_ids") or [])
    return {item for item in output if item}


class ProgressiveReviewPlanner:
    def __init__(
        self,
        config: ProgressivePlannerConfig,
        *,
        planner: Callable[[str, Mapping[str, Any]], Any],
        supplement_runner: Callable[..., Mapping[str, Any]] | None = None,
        directed_reader: Callable[..., Mapping[str, Any]] | None = None,
        prior_readings: Sequence[Mapping[str, Any]] = (),
        tool_materials_by_chapter: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        retrieval_loop_runner: Callable[..., Mapping[str, Any]] | None = None,
    ):
        if not _text(config.topic_id):
            raise ProgressivePlanError("topic_id_required")
        if config.shared_deep_read_budget < 0:
            raise ProgressivePlanError("shared_deep_read_budget_must_be_nonnegative")
        self.config = config
        self.planner = planner
        self.supplement_runner = supplement_runner
        self.directed_reader = directed_reader
        self.prior_readings = [dict(row) for row in prior_readings if isinstance(row, Mapping)]
        # Material gathered by the shared retrieval queue (work orders 03/04) is
        # handed to the chapter expansion of the chapter it was gathered for.
        self.tool_materials_by_chapter = {
            str(key): [dict(item) for item in value if isinstance(item, Mapping)]
            for key, value in (tool_materials_by_chapter or {}).items()
        }
        # The CLI supplies the production adaptive queue.  Keeping this
        # injectable preserves the offline planner fixtures and makes the
        # queue boundary observable without contacting a provider.
        self.retrieval_loop_runner = retrieval_loop_runner
        self._read_materials: dict[str, dict[str, Any]] = {}

    def _cache_contract(self, stage: str, payload: Any) -> str:
        """Fingerprint effective input and live prompt/settings, not storage locations.

        The explicit metadata allowlist deliberately retains scientific dates,
        years, durations and conditions. Unknown fields remain conservative.
        """
        metadata = {"card_path", "output_dir", "output_path", "pool_path", "plan_path",
                    "created_at", "updated_at", "generated_at", "retrieved_at",
                    "cache_path", "raw_response_path", "result_path", "reading_path", "snapshot_path",
                    "fetched_at", "saved_at", "telemetry", "reused_from"}
        # Material envelopes retain operational paths/timestamps. Protect their
        # substantive children, rather than treating an entire envelope as science.
        scientific_fields = {"study_summary_A", "review_planning_B", "B_review_planning",
                             "conditions", "finding", "findings", "content", "question_material",
                             "paragraph_briefs", "required_outputs"}

        def project(value: Any, scientific: bool = False) -> Any:
            if isinstance(value, Mapping):
                return {str(key): project(item, scientific or key in scientific_fields)
                        for key, item in sorted(value.items(), key=lambda row: str(row[0]))
                        if scientific or key not in metadata}
            if isinstance(value, (list, tuple)):
                return [project(item, scientific) for item in value]
            return value

        stage = {"harmonized_scope": "harmonize_scope"}.get(stage, stage)
        payload = project(payload)
        settings = _planner_call_settings(self.planner, stage, config=self.config)
        contract = {"version": 1, "stage": stage,
                    # Tool orchestration has no planner prompt of its own; its
                    # complete outer arguments are the compatibility boundary.
                    "messages": payload if stage.endswith("_tools") else _messages_for(stage, payload if isinstance(payload, Mapping) else {"inputs": payload}),
                    **settings}
        return hashlib.sha256(json.dumps(contract, ensure_ascii=False, sort_keys=True, default=_json_default).encode("utf-8")).hexdigest()

    def _model_stage(self, name: str, payload: Mapping[str, Any], *, resume: bool, state: dict[str, Any]) -> Any:
        # Use one frozen payload for the actual call and its persisted provenance.
        payload = json.loads(json.dumps(payload, default=_json_default))
        stage = {"harmonized_scope": "harmonize_scope"}.get(name, name)
        return self._stage(name, lambda: _call_record(self.planner, stage, payload),
                           resume=resume, state=state, cache_inputs=payload)

    def _provisional_candidate(self, payload: Mapping[str, Any], *, resume: bool, state: dict[str, Any]) -> dict[str, Any]:
        if not self.config.provisional_candidate_from:
            return self._model_stage("provisional_scope", payload, resume=resume, state=state)
        record = _saved_provisional_candidate(self.config.provisional_candidate_from, payload,
            _planner_call_settings(self.planner, "provisional_scope", config=self.config))
        path = self.config.output_dir / "stages" / "provisional_candidate_import.json"
        if path.is_file():
            if _read_json(path) != record:
                raise ProgressivePlanError("provisional_candidate_import_changed")
        else:
            _atomic_json(path, record)
        # This does not mark provisional_scope complete or overwrite its cache.
        state["provisional_candidate_import"] = {**record["candidate_import"], "record_path": str(path)}
        _atomic_json(self.config.output_dir / "RUN_STATE.json", state)
        return record

    def _reconcile_provisional_authority(
        self, inputs: Mapping[str, Any], candidate_record: Mapping[str, Any], *, resume: bool, state: dict[str, Any],
    ) -> dict[str, Any]:
        full_candidate = _stage_response(candidate_record)
        payload = _provisional_authority_payload(inputs, candidate_record)
        payload["call_id"] = "provisional-authority"
        identity = self._cache_contract("provisional_authority", payload)
        payload["call_id"] = "provisional-authority-" + identity[:40]
        contract = self._cache_contract("provisional_authority", payload)
        root = self.config.output_dir / "stages" / "provisional_authority" / contract
        claim_path, result_path, failure_path = (root / name for name in ("request.json", "result.json", "failure.json"))

        def reconcile_once() -> dict[str, Any]:
            root.mkdir(parents=True, exist_ok=True)
            claim = {"schema": "provisional_authority.request.v1", "cache_contract": contract,
                     "status": "in_flight_or_unknown", "payload": payload}
            claimed = False
            try:
                # As in owner contract repair, a durable claim precedes any
                # paid call. Missing/failed/unknown outcomes never repurchase.
                with claim_path.open("x", encoding="utf-8") as stream:
                    json.dump(claim, stream, ensure_ascii=False, indent=2, default=_json_default)
                    stream.flush()
                    os.fsync(stream.fileno())
                claimed = True
            except FileExistsError:
                if _read_json(claim_path) != claim:
                    raise ProgressivePlanError("provisional_authority_claim_invalid")
            if claimed:
                try:
                    record = _call_record(self.planner, "provisional_authority", payload)
                    _atomic_json(result_path, {"cache_contract": contract, "record": record,
                                             "record_sha256": _authority_digest(record)})
                except Exception as exc:
                    _atomic_json(failure_path, {"status": "failed_or_unknown", "error": type(exc).__name__})
                    raise
            if not result_path.is_file():
                raise ProgressivePlanError("provisional_authority_in_flight_or_unknown")
            result = _read_json(result_path)
            record = result.get("record") if isinstance(result, Mapping) else None
            if (not isinstance(record, Mapping) or result.get("cache_contract") != contract
                    or result.get("record_sha256") != _authority_digest(record)):
                raise ProgressivePlanError("provisional_authority_result_invalid")
            candidate = _merge_provisional_authority_patch(full_candidate, record)
            return {"response": candidate, "telemetry": dict(record.get("telemetry") or {}),
                    "authority_reconciliation": {"candidate_sha256": payload["candidate_sha256"],
                        "original_inputs_sha256": payload["original_inputs_sha256"],
                        "cache_contract": contract, "request_path": str(claim_path), "result_path": str(result_path),
                        "policy_patch": _stage_response(record),
                        "candidate_import": candidate_record.get("candidate_import"),
                        "frozen_fields_preserved": True}}

        return self._stage("provisional_authority", reconcile_once, resume=resume, state=state, cache_inputs=payload)

    def _reuse_level1_outline_tool_feedback(
        self,
        *,
        path: Path,
        contract: str,
        frozen_inputs: Any,
        state: dict[str, Any],
        stage: str = "level1_outline",
        feedback_key: str = "actual_tool_results",
    ) -> Any | None:
        """Reuse a model stage when only retry bookkeeping changed in tool feedback.

        The saved contract is recomputed from its original input with the live
        prompt/model/token settings.  A prompt or runtime change therefore
        rejects this path before the narrow projection is considered.
        """
        if not isinstance(frozen_inputs, Mapping):
            return None
        prior_inputs = (state.get("stage_inputs") or {}).get(stage)
        if not isinstance(prior_inputs, Mapping):
            return None
        saved_contract = (state.get("stage_cache_contracts") or {}).get(stage)
        if not saved_contract or self._cache_contract(stage, prior_inputs) != saved_contract:
            return None
        prior_projection = _level1_tool_feedback_projection(
            prior_inputs, stage=stage, feedback_key=feedback_key,
        )
        current_projection = _level1_tool_feedback_projection(
            frozen_inputs, stage=stage, feedback_key=feedback_key,
        )
        if prior_projection is None or current_projection is None:
            return None
        if prior_projection[0] != current_projection[0]:
            return None
        try:
            result = _read_json(path)
        except ProgressivePlanError:
            return None
        if not isinstance(result, Mapping):
            return None
        old_projected, old_stats = prior_projection
        new_projected, new_stats = current_projection
        receipts = dict(state.get("stage_reuse_receipts") or {})
        receipts[stage] = {
            "mode": stage + "_tool_feedback_compatible",
            "stage": stage,
            "feedback_key": feedback_key,
            "model_call": False,
            "old_contract": saved_contract,
            "current_contract": contract,
            "old_input_sha256": hashlib.sha256(
                json.dumps(prior_inputs, ensure_ascii=False, sort_keys=True,
                           default=_json_default, separators=(",", ":")).encode("utf-8")
            ).hexdigest(),
            "current_input_sha256": hashlib.sha256(
                json.dumps(frozen_inputs, ensure_ascii=False, sort_keys=True,
                           default=_json_default, separators=(",", ":")).encode("utf-8")
            ).hexdigest(),
            "projected_input_sha256": hashlib.sha256(
                json.dumps(old_projected, ensure_ascii=False, sort_keys=True,
                           default=_json_default, separators=(",", ":")).encode("utf-8")
            ).hexdigest(),
            "current_projected_input_sha256": hashlib.sha256(
                json.dumps(new_projected, ensure_ascii=False, sort_keys=True,
                           default=_json_default, separators=(",", ":")).encode("utf-8")
            ).hexdigest(),
            "projection_changes": {"old": old_stats, "current": new_stats},
            "original_stage_input_preserved": True,
            "original_stage_contract_preserved": True,
        }
        state["stage_reuse_receipts"] = receipts
        _atomic_json(self.config.output_dir / "RUN_STATE.json", state)
        return result

    def _stage(self, name: str, fn: Callable[[], Any], *, resume: bool, state: dict[str, Any], cache_inputs: Any = None) -> Any:
        path = self.config.output_dir / "stages" / (name + ".json")
        # Snapshot before invoking a callable which may mutate its inputs.
        frozen_inputs = json.loads(json.dumps(cache_inputs, default=_json_default)) if cache_inputs is not None else None
        contract = self._cache_contract(name, frozen_inputs) if frozen_inputs is not None else None
        if resume and path.is_file() and contract is not None:
            if (state.get("stage_cache_contracts") or {}).get(name) == contract:
                return _read_json(path)
            feedback_key = {
                "level1_outline": "actual_tool_results",
                "harmonized_scope": "level1_tool_results",
            }.get(name)
            if feedback_key:
                reused = self._reuse_level1_outline_tool_feedback(
                    path=path, contract=contract, frozen_inputs=frozen_inputs, state=state,
                    stage=name, feedback_key=feedback_key,
                )
                if reused is not None:
                    return reused
        state.update({"status": "in_progress", "current_stage": name})
        _atomic_json(self.config.output_dir / "RUN_STATE.json", state)
        result = fn()
        _atomic_json(path, result)
        if cache_inputs is not None:
            stage_inputs = dict(state.get("stage_inputs") or {})
            stage_inputs[name] = frozen_inputs
            state["stage_inputs"] = stage_inputs
        contracts = dict(state.get("stage_cache_contracts") or {})
        if contract is None:
            contracts.pop(name, None)
        else:
            contracts[name] = contract
        state["stage_cache_contracts"] = contracts
        completed = list(state.get("completed_stages") or [])
        if name not in completed:
            completed.append(name)
        state.update({"status": "in_progress", "current_stage": "", "completed_stages": completed})
        _atomic_json(self.config.output_dir / "RUN_STATE.json", state)
        return result

    def revise_from_arrangement_issues(
        self,
        *,
        chapter: Mapping[str, Any],
        chapter_plan: Mapping[str, Any],
        source_materials: Sequence[Mapping[str, Any]],
        arrangement: Mapping[str, Any],
        research_question: str = "",
        candidate_navigation: Mapping[str, Any] | None = None,
        candidate_materials: Sequence[Mapping[str, Any]] = (),
        tool_materials: Sequence[Mapping[str, Any]] = (),
        feedback_materials: Sequence[Mapping[str, Any]] = (),
        pool_rows: Sequence[Mapping[str, Any]] = (),
    ) -> dict[str, Any]:
        """Consume arrangement issues through the existing chapter-owner role.

        Empty feedback reuses the current plan.  Non-empty feedback invokes
        ``affected_chapter_revision`` and returns the rebuilt plan together
        with the exact owner payload for the next arrangement/writing step.
        """

        owner_source_materials, owner_material_resolution = _resolve_owner_source_materials(
            source_materials=source_materials,
            chapter_plan=chapter_plan,
            chapter_feedback=arrangement.get("issues") or (),
            candidate_navigation=candidate_navigation,
            candidate_materials=candidate_materials,
            pool_rows=pool_rows,
            deep_material_by_paper=self._read_materials,
            tool_materials=tool_materials, feedback_materials=feedback_materials,
        )
        payload = build_arrangement_issue_revision_payload(
            chapter=chapter,
            chapter_plan=chapter_plan,
            source_materials=owner_source_materials,
            arrangement=arrangement,
            topic_id=self.config.topic_id,
            research_question=research_question,
            candidate_navigation=candidate_navigation,
            candidate_materials=candidate_materials,
            tool_materials=tool_materials,
            feedback_materials=feedback_materials,
        )
        payload["owner_material_resolution"] = owner_material_resolution
        issues = payload["arrangement_issues"]
        if not issues:
            return {
                "status": "reused",
                "issues": [],
                "owner_payload": payload,
                "updated_plan": dict(chapter_plan),
                "unit_id_remap": {},
                "rebuild_arrangement_input": {"chapter": dict(chapter), "chapter_plan": dict(chapter_plan),
                                               "source_materials": [dict(item) for item in owner_source_materials if isinstance(item, Mapping)]},
            }
        record = _call_record(self.planner, "affected_chapter_revision", payload)
        response = _stage_response(record)
        owner_input_plan = payload.get("chapter_plan") if isinstance(payload.get("chapter_plan"), Mapping) else chapter_plan
        adopted_materials, adoption_resolution = _close_owner_response_materials(payload, response)
        status, updated_plan, unit_id_remap, structural_errors = _classify_owner_response(
            owner_input_plan, response, adopted_materials,
        )
        if status in {"updated", "no_change"}:
            owner_source_materials = adopted_materials
        return {
            "adoption_material_resolution": adoption_resolution,
            "status": status,
            "issues": issues,
            "owner_payload": payload,
            "owner_response": response,
            "updated_plan": updated_plan,
            "unit_id_remap": unit_id_remap,
            "structural_errors": structural_errors,
            "rebuild_arrangement_input": {
                "chapter": dict(chapter),
                "chapter_plan": updated_plan if updated_plan is not None else dict(chapter_plan),
                "source_materials": [dict(item) for item in owner_source_materials if isinstance(item, Mapping)],
            },
        }

    def _propose_chapters(self, *, topic: str, outline: Mapping[str, Any],
                          routing: Mapping[str, Any], resume: bool) -> dict[str, Any]:
        """Plan chapter content separately; the local route ledger keeps the bibliography."""
        chapters = _outline_chapter_rows(outline.get("shared_outline"))
        root = self.config.output_dir / "stages" / "chapter_proposals"
        root.mkdir(parents=True, exist_ok=True)

        def propose(chapter: Mapping[str, Any]) -> dict[str, Any]:
            chapter_id = _text(chapter.get("chapter_id") or chapter.get("id"))
            path = root / (_safe_id(chapter_id) + ".json")
            routes = [row for row in routing["source_routes"] if chapter_id in (row.get("chapter_ids") or [])]
            material = [{key: row[key] for key in (
                "question", "usable_content", "still_missing", "conditions", "limits", "source_handles"
            ) if key in row} for row in self.tool_materials_by_chapter.get(chapter_id, [])]
            payload = {
                "call_id": "chapter-proposal-" + chapter_id,
                "topic_id": self.config.topic_id, "research_question": topic,
                "chapter": dict(chapter), "shared_level1_outline": outline,
                "source_routing": routes, "chapter_tool_materials": material,
                "candidate_pool_row_count": routing.get("pool_sources"),
            }
            contract = self._cache_contract("chapter_proposals", payload)
            if resume and path.is_file():
                cached = _read_json(path)
                if isinstance(cached, Mapping) and cached.get("cache_contract") == contract:
                    return cached
            record = _call_record(self.planner, "chapter_proposals", payload)
            response = _normalize_proposal_response(_stage_response(record))
            rows = [row for row in response.get("chapter_proposals", [])
                    if isinstance(row, Mapping) and _text(row.get("chapter_id") or row.get("id")) == chapter_id]
            if not rows:
                raise ProgressivePlanError("chapter_proposal_missing:" + chapter_id)
            result = {"response": {"chapter_proposals": rows}, "telemetry": record.get("telemetry") or {}}
            result["cache_contract"] = contract
            _atomic_json(path, result)
            return result

        with ThreadPoolExecutor(max_workers=max(1, self.config.chapter_workers)) as executor:
            records = list(executor.map(propose, chapters))
        return {"response": {"chapter_proposals": [row for record in records
                    for row in _stage_response(record).get("chapter_proposals", [])]},
                "telemetry": {"chapter_calls": [record.get("telemetry") or {} for record in records]}}

    def _route_sources(
        self,
        pool_rows: Sequence[Mapping[str, Any]],
        *,
        shared_outline: Any,
        resume: bool,
        state: dict[str, Any],
        cache_namespace: str = "source_routing",
    ) -> dict[str, Any]:
        """Semantically route every full-pool source in bounded cached batches."""
        route_root = self.config.output_dir / "stages" / cache_namespace
        route_root.mkdir(parents=True, exist_ok=True)
        chapters = _outline_chapter_rows(shared_outline)
        chapter_ids = [_text(row.get("chapter_id") or row.get("id")) for row in chapters]
        chapter_ids = [item for item in chapter_ids if item]
        if pool_rows and not chapter_ids:
            # A nonempty source batch without any real chapter owner is a
            # supervisor/input failure.  Stop before creating a paid route or
            # its structural repair; callers with packet chapters can supply
            # the bounded fallback outline explicitly.
            raise ProgressivePlanError("source_routing_chapter_map_unavailable")
        batches = [list(pool_rows[index:index + SOURCE_ROUTING_BATCH_SIZE]) for index in range(0, len(pool_rows), SOURCE_ROUTING_BATCH_SIZE)]
        state.update({"status": "in_progress", "current_stage": "source_routing", "source_routing_batches": len(batches)})
        _atomic_json(self.config.output_dir / "RUN_STATE.json", state)
        stop_event = threading.Event()
        transport_failures: list[QwenTransportError] = []

        def route_batch(index: int, rows: Sequence[Mapping[str, Any]]) -> tuple[int, dict[str, Any]]:
            if stop_event.is_set():
                raise ProgressivePlanError("source_routing_cancelled")
            batch_id = f"batch_{index + 1:03d}"
            cache_path = route_root / f"{batch_id}.json"
            candidate_batch = []
            for row in rows:
                note = row.get("_b_summary", {}).get("root_review_note")
                if isinstance(note, Mapping):
                    note = {key: value for key, value in note.items() if key != "paper_id"}
                candidate_batch.append({
                    "source_handle": _text(row.get("_source_handle")),
                    "paper_title": _text((row.get("_b_summary") or {}).get("title")),
                    "doi": _text((row.get("_b_summary") or {}).get("doi")),
                    "year": _text((row.get("_b_summary") or {}).get("year")),
                    "material_scope": _text((row.get("_b_summary") or {}).get("material_scope")),
                    "material_depth": _text((row.get("_b_summary") or {}).get("declared_content_depth")),
                    "B_review_planning": {
                        key: value for key, value in (row.get("_b_summary") or {}).items()
                        if key != "root_review_note"
                    },
                    "curator_note": note or {},
                    "supplement_material": row.get("supplement_gap_material") or {},
                    "other_supplement_materials": row.get("supplement_gap_materials") or [],
                })
            expected_handles = [row["source_handle"] for row in candidate_batch]
            valid_chapters = set(chapter_ids)

            def normalize_routes(candidates: Sequence[Mapping[str, Any]], raw_routes: Any) -> list[dict[str, Any]]:
                by_handle: dict[str, Mapping[str, Any]] = {}
                if isinstance(raw_routes, list):
                    for route in raw_routes:
                        if isinstance(route, Mapping):
                            handle = _text(route.get("source_handle") or route.get("source_id"))
                            if handle and handle not in by_handle:
                                by_handle[handle] = route
                output_routes = []
                for candidate in candidates:
                    handle = candidate["source_handle"]
                    route = by_handle.get(handle, {})
                    raw_chapters = route.get("chapter_ids") or []
                    if isinstance(raw_chapters, str):
                        raw_chapters = [raw_chapters]
                    assigned = list(dict.fromkeys(
                        _text(value.get("chapter_id") or value.get("id")) if isinstance(value, Mapping) else _text(value)
                        for value in raw_chapters
                    ))
                    assigned = [chapter_id for chapter_id in assigned if chapter_id and (not valid_chapters or chapter_id in valid_chapters)]
                    useful = _text(route.get("specific_usable_material") or route.get("usable_material") or route.get("substantive_use") or route.get("use"))
                    reason = _text(route.get("reason") or route.get("non_use_reason"))
                    if route and not assigned:
                        reason = reason or useful or "当前共享提纲下无明确章节用途。"
                    output_routes.append({
                        "source_handle": handle,
                        "paper_title": candidate["paper_title"],
                        "chapter_ids": assigned,
                        "specific_usable_material": useful,
                        "route_status": "assigned" if assigned else ("not_relevant" if route else "route_result_missing"),
                        "reason": reason,
                    })
                return output_routes

            def failed_routes(candidates: Sequence[Mapping[str, Any]], reason: str) -> list[dict[str, Any]]:
                return [{
                    "source_handle": row["source_handle"],
                    "paper_title": row["paper_title"],
                    "chapter_ids": [],
                    "specific_usable_material": "",
                    "route_status": "route_call_failed",
                    "reason": reason,
                } for row in candidates]

            def route_payload(candidates: Sequence[Mapping[str, Any]], *, repair_attempt: int = 0) -> dict[str, Any]:
                suffix = f"-repair-{repair_attempt:03d}" if repair_attempt else ""
                payload = {
                    "call_id": f"{cache_namespace.replace('_', '-')}-{batch_id}-of-{len(batches):03d}{suffix}",
                    "topic_id": self.config.topic_id,
                    "research_question": _text(state.get("topic")),
                    "shared_outline": _compact_routing_outline(shared_outline),
                    "complete_pool_size": len(pool_rows),
                    "batch_index": index + 1,
                    "batch_count": len(batches),
                    "candidate_batch": [dict(row) for row in candidates],
                    "chapter_ids": chapter_ids,
                    "output_contract": {
                        "array_key": "source_routes",
                        "one_row_per_source_handle": True,
                        "route_every_input": True,
                        "target_chinese_characters_per_useful_source": "80-150",
                        "do_not_invent_sources": True,
                    },
                }
                if repair_attempt:
                    payload["repair_for_batch"] = batch_id
                    payload["repair_attempt"] = repair_attempt
                    payload["route_only_supplied_handles"] = True
                return payload

            contract = self._cache_contract("source_routing", route_payload(candidate_batch))

            def invoke(candidates: Sequence[Mapping[str, Any]], *, repair_attempt: int = 0) -> tuple[list[dict[str, Any]], dict[str, Any]]:
                if stop_event.is_set():
                    raise ProgressivePlanError("source_routing_cancelled")
                payload = route_payload(candidates, repair_attempt=repair_attempt)
                try:
                    record = _call_record(self.planner, "source_routing", payload)
                    response = _stage_response(record)
                    raw_routes = response.get("source_routes") or response.get("routes") or []
                    return normalize_routes(candidates, raw_routes), dict(record.get("telemetry") or {})
                except QwenTransportError as exc:
                    stop_event.set()
                    transport_failures.append(exc)
                    raise
                except Exception as exc:
                    return failed_routes(candidates, type(exc).__name__), {"error": type(exc).__name__}

            def pending_from_cache(cached: Mapping[str, Any]) -> tuple[list[dict[str, Any]], set[str]]:
                attempted = {
                    _text(handle) for handle in (cached.get("repair_attempted_handles") or []) if _text(handle)
                }
                by_handle = {
                    _text(route.get("source_handle")): route
                    for route in (cached.get("source_routes") or [])
                    if isinstance(route, Mapping) and _text(route.get("source_handle"))
                }
                pending = []
                for candidate in candidate_batch:
                    handle = candidate["source_handle"]
                    route = by_handle.get(handle) or {}
                    status = _text(route.get("route_status"))
                    if status in {"assigned", "not_relevant"} or handle in attempted:
                        continue
                    pending.append(candidate)
                return pending, attempted

            def repair_cached(cached: Mapping[str, Any], pending: Sequence[Mapping[str, Any]], attempted: set[str]) -> dict[str, Any]:
                repaired, telemetry = invoke(pending, repair_attempt=1)
                by_handle = {
                    _text(route.get("source_handle")): dict(route)
                    for route in (cached.get("source_routes") or [])
                    if isinstance(route, Mapping) and _text(route.get("source_handle"))
                }
                for route in repaired:
                    by_handle[route["source_handle"]] = route
                merged_routes = [by_handle[handle] for handle in expected_handles if handle in by_handle]
                saved = dict(cached)
                saved["source_handles"] = expected_handles
                saved["source_routes"] = merged_routes
                saved["repair_attempted_handles"] = sorted(attempted | {row["source_handle"] for row in pending})
                saved["repair_telemetry"] = telemetry
                _atomic_json(cache_path, saved)
                return saved

            if resume and cache_path.is_file():
                try:
                    cached = _read_json(cache_path)
                    if isinstance(cached, Mapping) and cached.get("cache_contract") == contract:
                        pending, attempted = pending_from_cache(cached)
                        if not pending:
                            return index, dict(cached)
                        return index, repair_cached(cached, pending, attempted)
                except ProgressivePlanError:
                    pass

            output_routes, telemetry = invoke(candidate_batch)
            saved = {
                "cache_contract": contract,
                "batch_id": batch_id,
                "batch_index": index + 1,
                "batch_count": len(batches),
                "source_handles": expected_handles,
                "source_routes": output_routes,
                "telemetry": telemetry,
            }
            pending, attempted = pending_from_cache(saved)
            if pending:
                saved = repair_cached(saved, pending, attempted)
            _atomic_json(cache_path, saved)
            return index, saved

        indexed: dict[int, dict[str, Any]] = {}
        executor = ThreadPoolExecutor(max_workers=min(SOURCE_ROUTING_WORKERS, max(1, self.config.chapter_workers)))
        futures = []
        try:
            futures = [executor.submit(route_batch, index, batch) for index, batch in enumerate(batches)]
            for future in as_completed(futures):
                try:
                    index, record = future.result()
                except Exception:
                    stop_event.set()
                    for pending in futures:
                        pending.cancel()
                    if transport_failures:
                        raise transport_failures[0]
                    raise
                indexed[index] = record
        finally:
            if stop_event.is_set():
                executor.shutdown(wait=False, cancel_futures=True)
            else:
                executor.shutdown(wait=True)
        ordered_batches = [indexed[index] for index in range(len(batches))]
        routes = [route for batch in ordered_batches for route in batch.get("source_routes") or []]
        state["completed_stages"] = list(dict.fromkeys([*(state.get("completed_stages") or []), "source_routing"]))
        state.update({"status": "in_progress", "current_stage": ""})
        _atomic_json(self.config.output_dir / "RUN_STATE.json", state)
        return {
            "pool_sources": len(pool_rows),
            "batch_size": SOURCE_ROUTING_BATCH_SIZE,
            "batch_count": len(batches),
            "routed_sources": len(routes),
            "assigned_sources": sum(bool(row.get("chapter_ids")) for row in routes),
            "batches": ordered_batches,
            "source_routes": routes,
        }

    def _route_late_sources(
        self,
        routing: Mapping[str, Any],
        pool_rows: Sequence[Mapping[str, Any]],
        *,
        detail_records: Sequence[Mapping[str, Any]],
        tool_results: Sequence[Mapping[str, Any]],
        shared_outline: Any,
        resume: bool,
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """Give only newly admitted sources a final, chapter-scoped opportunity.

        Ownership is context, not mandatory case selection. Identity-only rows
        remain visible but cannot supply invented research material. Unknown
        ownership reuses the existing router in an independent incremental cache.
        """
        existing = {_text(row.get("source_handle")) for row in routing.get("source_routes") or []
                    if isinstance(row, Mapping)}
        # Owner-admitted tool-only studies need not have their own pool card.
        # Accept only their resolved packet identity, never an unbound handle.
        candidates = list(pool_rows)
        candidate_handles = {_text(row.get("_source_handle")) for row in candidates}
        pool_identities = {_text(row.get("_source_handle")): {
            "paper_id": _text(row.get("_paper_id") or _canonical_paper_id(row)),
            "doi": _text((row.get("_b_summary") or {}).get("doi") or row.get("doi")),
        } for row in pool_rows}
        conflicts: set[str] = set()
        packet_identities: dict[str, Mapping[str, Any]] = {}
        for record in detail_records:
            identity_map = record.get("source_identity_map") or {}
            for material in record.get("source_materials") or []:
                if not isinstance(material, Mapping):
                    continue
                handle = _text(material.get("source_handle"))
                identity = identity_map.get(handle) or {}
                previous = packet_identities.get(handle)
                if (material.get("material_identity_conflict")
                        or _owner_identity_conflict(material, identity)
                        or _owner_identity_conflict(material, pool_identities.get(handle) or {})
                        or (previous and _owner_identity_conflict(previous, material))):
                    conflicts.add(handle)
                packet_identities.setdefault(handle, material)
                if (not handle or handle in candidate_handles or not identity
                        or not _text(identity.get("paper_id") or identity.get("doi"))):
                    continue
                candidates.append({"_source_handle": handle,
                    "_paper_id": _text(identity.get("paper_id")),
                    "_b_summary": {key: identity.get(key) for key in ("title", "doi", "year")},
                    "supplement_gap_material": dict(material)})
                candidate_handles.add(handle)
        late = [row for row in candidates if _text(row.get("_source_handle"))
                and _text(row.get("_source_handle")) not in existing]
        if not late:
            return dict(routing)
        chapters = [dict(record.get("chapter") or {}) for record in detail_records]
        valid_chapters = {_text(row.get("chapter_id") or row.get("id")) for row in chapters}
        valid_chapters.discard("")
        for result in tool_results:
            chapters = _attach_chapter_candidate_sources(chapters, pool_rows, result)
        chapters = _attach_chapter_candidate_sources(chapters, pool_rows, {
            "tool_materials_by_chapter": self.tool_materials_by_chapter,
        })
        owners: dict[str, list[str]] = {}
        paper_to_handle = {_text(row.get("_paper_id")): _text(row.get("_source_handle")) for row in pool_rows}
        for chapter in chapters:
            chapter_id = _text(chapter.get("chapter_id") or chapter.get("id"))
            handles, papers = _source_keys_in_value(chapter)
            handles.update(paper_to_handle[paper] for paper in papers if paper in paper_to_handle)
            for handle in handles:
                if chapter_id in valid_chapters:
                    owners.setdefault(handle, []).append(chapter_id)
        for record in detail_records:
            chapter_id = _text((record.get("chapter") or {}).get("chapter_id"))
            # Candidate navigation can contain the entire pool. Only adopted
            # source material and selected plan handles establish ownership.
            handles, papers = _source_keys_in_value(record.get("chapter_plan") or {})
            handles.update(_text(row.get("source_handle")) for row in record.get("source_materials") or []
                           if isinstance(row, Mapping))
            handles.update(paper_to_handle[paper] for paper in papers if paper in paper_to_handle)
            for handle in handles:
                if handle and chapter_id in valid_chapters:
                    owners.setdefault(handle, []).append(chapter_id)
        routing_outline = shared_outline
        if not any(_text(row.get("chapter_id") or row.get("id"))
                   for row in _outline_chapter_rows(shared_outline)):
            # Late routing may receive an empty supervisor outline after the
            # actual chapter packets already exist.  Reuse only their generic
            # chapter map; source material and scientific routing content stay
            # in the candidate batch and are not synthesized here.
            fallback_outline: list[dict[str, Any]] = []
            seen_chapters: set[str] = set()
            generic_fields = (
                "chapter_id", "id", "title", "chapter_title", "purpose", "scope",
                "question", "focus", "transition", "transition_logic",
                "conditions_and_limitations", "coordinated_scope",
            )
            for record in detail_records:
                chapter = record.get("chapter") if isinstance(record, Mapping) else None
                if not isinstance(chapter, Mapping):
                    continue
                chapter_id = _text(chapter.get("chapter_id") or chapter.get("id"))
                if not chapter_id or chapter_id in seen_chapters:
                    continue
                seen_chapters.add(chapter_id)
                fallback_outline.append({key: chapter[key] for key in generic_fields if key in chapter})
            if fallback_outline:
                routing_outline = fallback_outline
        material_by_handle = {row["source_handle"]: row for row in _case_selection_material_rows(
            [_text(row.get("_source_handle")) for row in late], detail_records, pool_rows, self._read_materials)}
        added: dict[str, dict[str, Any]] = {}
        unknown: list[dict[str, Any]] = []
        for candidate in late:
            handle = _text(candidate.get("_source_handle"))
            material = material_by_handle.get(handle) or {}
            chapter_ids = list(dict.fromkeys(owners.get(handle) or []))
            base = {
                "source_handle": handle,
                "paper_title": _text(material.get("title") or (candidate.get("_b_summary") or {}).get("title")),
                "chapter_ids": [],
                "specific_usable_material": "",
                "interpretation_limits": (candidate.get("_b_summary") or {}).get("scope_interpretation_cautions") or [],
            }
            if handle in conflicts:
                added[handle] = {**base, "route_status": "late_identity_conflict",
                                 "reason": "Conflicting late-source identities require resolution.",
                                 "known_chapter_ids": chapter_ids}
            elif not _owner_material_has_content(material):
                added[handle] = {**base, "route_status": "late_material_unavailable",
                                 "reason": "Late identity retained; substantive study material is unavailable.",
                                 "known_chapter_ids": chapter_ids}
            elif chapter_ids:
                content = {key: value for key, value in material.items()
                           if key in {"study_summary_A", "review_planning_B", "supplement_gap_material",
                                      "supplement_gap_materials", "supplement_material", "supplement_materials",
                                      "tool_supplement_materials", "tool_materials", "usable_content", "material",
                                      "local_passages", "deep_read_material"}}
                added[handle] = {**base, "chapter_ids": chapter_ids, "route_status": "assigned",
                                 "specific_usable_material": json.dumps(content, ensure_ascii=False, default=_json_default)[:4000],
                                 "reason": "Known chapter/use context for a late source."}
            else:
                # Route the exact material that case selection will receive,
                # including review-derived content without requiring own A/B.
                unknown.append({**dict(candidate), "supplement_gap_material": material})
        if unknown:
            increment = self._route_sources(unknown, shared_outline=routing_outline,
                resume=resume, state=state, cache_namespace="late_source_routing")
            for route in increment["source_routes"]:
                handle = _text(route.get("source_handle"))
                added[handle] = {**dict(route), "interpretation_limits":
                    next((row.get("_b_summary") or {}).get("scope_interpretation_cautions") or []
                         for row in unknown if _text(row.get("_source_handle")) == handle)}
        result = dict(routing)
        result["late_source_routes"] = [added[_text(row.get("_source_handle"))] for row in late]
        result["source_routes"] = [*(routing.get("source_routes") or []), *result["late_source_routes"]]
        result["pool_sources"] = len(pool_rows)
        result["late_packet_sources"] = len(candidates) - len(pool_rows)
        result["routed_sources"] = len(result["source_routes"])
        result["assigned_sources"] = sum(bool(row.get("chapter_ids")) for row in result["source_routes"])
        _atomic_json(self.config.output_dir / "stages" / "source_routing_summary.json", result)
        return result

    def _accepted_tool_cycle_cache(
        self, name: str, state: Mapping[str, Any], pool_rows: Sequence[Mapping[str, Any]],
    ) -> bool:
        """Reuse compatible tool material already consumed by a completed planner stage."""
        consumer = {
            "level1_tools": ("level1_outline", "actual_tool_results"),
            "level2_tools": ("finalize_chapter_scope", "level2_tool_results"),
        }.get(name)
        completed = state.get("completed_stages") or []
        chapter_consumers = name == "chapters_tools"
        if (name not in completed or not (consumer or chapter_consumers)
                or (consumer and consumer[0] not in completed)):
            return False
        path = self.config.output_dir / "stages" / (name + ".json")
        consumer_path = self.config.output_dir / "stages" / (consumer[0] + ".json") if consumer else None
        if not path.is_file() or (consumer_path and not consumer_path.is_file()):
            return False
        try:
            result = _read_json(path)
            if not isinstance(result, Mapping) or result.get("status") not in {"complete", "not_requested"}:
                return False
            if chapter_consumers:
                # Chapter details are cached per packet, not as one model stage.
                # Prove every completed chapter received its actual tool content;
                # _stage still checks live requests, sources and runtime settings.
                chapter_ids = state.get("completed_chapters") or []
                materials = result.get("tool_materials_by_chapter") or {}
                if not chapter_ids or not isinstance(materials, Mapping):
                    return False
                if any(rows and chapter_id not in chapter_ids for chapter_id, rows in materials.items()):
                    return False

                def content_key(material: Mapping[str, Any]) -> str:
                    material = dict(material)
                    sources = []
                    for source in material.get("sources") or []:
                        source = dict(source)
                        stable_id = _text(source.get("paper_id") or source.get("canonical_paper_id"))
                        # A local handle may be rebound after pool augmentation.
                        # Require the same stable identity and every other field.
                        if stable_id and not re.fullmatch(r"P\d+", stable_id):
                            source.pop("source_handle", None)
                        sources.append(source)
                    material["sources"] = sources
                    return json.dumps(material, ensure_ascii=False, sort_keys=True, default=_json_default)

                for chapter_id in chapter_ids:
                    packet_path = self.config.output_dir / "stages" / "chapters" / (_safe_id(chapter_id) + ".json")
                    if not packet_path.is_file():
                        return False
                    packet = _read_json(packet_path)
                    if (not packet.get("_chapter_details_input_contract")
                            or _text((packet.get("chapter") or {}).get("chapter_id")) != chapter_id
                            or not (packet.get("chapter_plan") or {}).get("units")):
                        return False
                    delivered = packet.get("_adaptive_input_materials") or []
                    for row in materials.get(chapter_id, []):
                        expected = _tool_material_for_prompt(row)
                        matches = [item for item in delivered if item.get("need_id") == expected.get("need_id")
                                   and content_key(item) == content_key(expected)]
                        if len(matches) != 1:
                            return False
            else:
                inputs = (state.get("stage_inputs") or {}).get(consumer[0]) or {}
                feedback = self._compact_tool_feedback(result)
                if inputs.get(consumer[1]) != feedback:
                    old = _level1_tool_feedback_projection(inputs, stage=consumer[0], feedback_key=consumer[1])
                    new = _level1_tool_feedback_projection({**inputs, consumer[1]: feedback}, stage=consumer[0], feedback_key=consumer[1])
                    if old is None or new is None or old[0] != new[0]:
                        return False
            # The collector already stores source proofs for supplement reads.
            # Check those proofs without importing later phase material/index
            # generations into the earlier phase's effective input.
            needs = (result.get("retrieval_loop") or {}).get("needs") or []
            supplement_needs = [need for need in needs if isinstance(need, Mapping) and need.get("reuse_key")]
            if not supplement_needs:
                return True
            cache = _read_json(self.config.output_dir / "RETRIEVAL_NEED_CACHE.json")
            records = (cache.get("records") or {}).values()
            current = {_text(row.get("_paper_id") or _canonical_paper_id(row)): row for row in pool_rows}
            for need in supplement_needs:
                proofs = [row for row in records if isinstance(row, Mapping)
                          and (row.get("contract") or {}).get("reuse_key") == need["reuse_key"]
                          and (row.get("state") or {}).get("need_id") == need.get("need_id")
                          and isinstance(row.get("source_fingerprints"), Mapping)]
                if not any(all(paper_id not in current or _supplement_source_fingerprint(current[paper_id]) == signature
                               for paper_id, signature in row["source_fingerprints"].items()) for row in proofs):
                    return False
            return True
        except (ProgressivePlanError, AttributeError, TypeError):
            return False

    def _reuse_consumed_triage_upgrade(
        self, name: str, current_inputs: Mapping[str, Any], state: dict[str, Any],
    ) -> Any | None:
        """Historical output only; caller already proved its completed consumer.

        Do not migrate saved contracts or apply this to unfinished tool work.
        Only the prospective Flash-to-Plus triage configuration may differ.
        All other inputs still pass the existing native cache contract.
        """
        from .planning_material_triage import LEGACY_FLASH_TRIAGE_PROMPT_SHA256

        if name not in {"level1_tools", "level2_tools"}:
            return None
        prior = (state.get("stage_inputs") or {}).get(name)
        saved_contract = (state.get("stage_cache_contracts") or {}).get(name)
        if not isinstance(prior, Mapping) or not saved_contract or self._cache_contract(name, prior) != saved_contract:
            return None
        old = (prior.get("planning_helper_runtime_config") or {}).get("local_triage")
        new = (current_inputs.get("planning_helper_runtime_config") or {}).get("local_triage")
        if not isinstance(old, Mapping) or not isinstance(new, Mapping):
            return None
        if (old.get("model") != "qwen3.7-flash" or new.get("model") != "qwen3.5-plus"
                or old.get("json_mode", True) is not True or old.get("stream", False) is not False
                or new.get("json_mode") is not False or new.get("stream") is not True):
            return None
        old_prompt = old.get("system_prompt_sha256", LEGACY_FLASH_TRIAGE_PROMPT_SHA256)
        if old_prompt != new.get("system_prompt_sha256"):
            return None
        prospective = {"model", "json_mode", "stream", "system_prompt_sha256"}
        if ({key: value for key, value in old.items() if key not in prospective}
                != {key: value for key, value in new.items() if key not in prospective}):
            return None
        comparison = json.loads(json.dumps(current_inputs, default=_json_default))
        comparison["planning_helper_runtime_config"]["local_triage"] = dict(old)
        if self._cache_contract(name, comparison) != saved_contract:
            return None
        path = self.config.output_dir / "stages" / (name + ".json")
        result = _read_json(path)
        receipts = dict(state.get("stage_reuse_receipts") or {})
        receipts[name] = {
            "mode": "completed_consumer_historical_triage", "stage": name, "model_call": False,
            "old_contract": saved_contract, "current_contract": self._cache_contract(name, current_inputs),
            "old_input_sha256": _authority_digest(prior), "current_input_sha256": _authority_digest(current_inputs),
            "comparison_input_sha256": _authority_digest(comparison),
            "output_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "historical_local_triage": dict(old), "prospective_local_triage": dict(new),
            "verified_system_prompt_sha256": old_prompt,
            "original_stage_input_preserved": True, "original_stage_contract_preserved": True,
        }
        state["stage_reuse_receipts"] = receipts
        _atomic_json(self.config.output_dir / "RUN_STATE.json", state)
        return result

    def _explicit_tool_producer_reuse(
        self, name: str, inputs: Mapping[str, Any], state: dict[str, Any],
    ) -> bool:
        if name == "level2_tools":
            manifest_path = self.config.level2_producer_reuse_manifest
            schemas = {"progressive.level2_producer_reuse.v1", "progressive.tool_producer_reuse.v1"}
        elif name == "chapters_tools":
            manifest_path = self.config.chapters_producer_reuse_manifest
            schemas = {"progressive.tool_producer_reuse.v1"}
        else:
            return False
        if manifest_path is None:
            return False
        manifest = _read_json(manifest_path)
        original_inputs = (state.get("stage_inputs") or {}).get(name)
        contract = (state.get("stage_cache_contracts") or {}).get(name)
        path = self.config.output_dir / "stages" / (name + ".json")
        if (manifest.get("schema") not in schemas
                or manifest.get("topic_id") != self.config.topic_id
                or manifest.get("stage") != name or name not in (state.get("completed_stages") or [])
                or not isinstance(original_inputs, Mapping) or not path.is_file()
                or manifest.get("input_sha256") != _authority_digest(original_inputs)
                or manifest.get("cache_contract") != contract
                or self._cache_contract(name, original_inputs) != contract
                or self._cache_contract(name, inputs) != contract
                or manifest.get("output_sha256") != hashlib.sha256(path.read_bytes()).hexdigest()):
            raise ProgressivePlanError("tool_producer_reuse_contract_mismatch")
        result = _read_json(path)
        if not isinstance(result, Mapping) or result.get("status") != "complete":
            raise ProgressivePlanError("tool_producer_reuse_not_complete")
        receipts = dict(state.get("stage_reuse_receipts") or {})
        receipts[name] = {"mode": "explicit_completed_producer", "model_call": False,
                          "manifest_sha256": hashlib.sha256(Path(manifest_path).read_bytes()).hexdigest(),
                          "input_sha256": manifest["input_sha256"], "cache_contract": contract,
                          "output_sha256": manifest["output_sha256"],
                          "original_stage_input_preserved": True, "original_stage_contract_preserved": True}
        state["stage_reuse_receipts"] = receipts
        _atomic_json(self.config.output_dir / "RUN_STATE.json", state)
        return True

    def _tool_cycle(
        self,
        *,
        phase: str,
        supplement_requests: Sequence[Mapping[str, Any]],
        directed_requests: Sequence[Mapping[str, Any]],
        pool_rows: Sequence[Mapping[str, Any]],
        plan: Mapping[str, Any],
        prior_directed: Mapping[str, Any] | None,
        prior_tool_results: Mapping[str, Any] | None,
        source_handle_map: Mapping[str, str],
        resume: bool,
        state: dict[str, Any],
    ) -> dict[str, Any]:
        name = phase.lower() + "_tools"
        cycle_inputs = {
            "phase": phase, "topic_id": self.config.topic_id,
            "supplement_requests": _normalize_gaps(supplement_requests),
            "directed_requests": _merge_directed_tasks(directed_requests),
            "pool_rows": list(pool_rows), "plan": dict(plan),
            "prior_directed": dict(prior_directed or {}),
            "prior_tool_results": dict(prior_tool_results or {}),
            "source_handle_map": dict(source_handle_map),
            "prior_readings": self.prior_readings,
            "directed_source_materials": {str(row.get("_paper_id") or _canonical_paper_id(row)): _directed_source_state(row)
                                          for row in pool_rows if isinstance(row, Mapping)
                                          and _text(row.get("_paper_id") or _canonical_paper_id(row)) in
                                          {_text(task.get("paper_id")) for task in directed_requests}},
            "shared_deep_read_budget": self.config.shared_deep_read_budget,
            "reader_model": self.config.reader_model,
            "directed_reader_runtime_config": _directed_reader_settings(self.config),
            "planning_helper_runtime_config": _planning_helper_settings(self.config),
            "adaptive_queue": self.retrieval_loop_runner is not None,
        }

        if self.retrieval_loop_runner is not None:
            def run_adaptive_cycle() -> dict[str, Any]:
                result = self.retrieval_loop_runner(
                    phase=phase,
                    supplement_requests=_normalize_gaps(supplement_requests),
                    directed_requests=_merge_directed_tasks(directed_requests),
                    pool_rows=pool_rows,
                    plan=plan,
                    prior_tool_results=dict(prior_tool_results or {}),
                    prior_directed=dict(prior_directed or {}),
                    source_handle_map=dict(source_handle_map),
                    resume=resume,
                    output_dir=self.config.output_dir / phase.lower(),
                )
                if not isinstance(result, Mapping):
                    raise ProgressivePlanError("retrieval_loop_runner_return_not_object")
                return dict(result)

            retry_requested = any(
                request.get("retry_empty_result") is True
                for request in [*supplement_requests, *directed_requests] if isinstance(request, Mapping)
            )
            reuse_producer = bool(resume and not retry_requested
                                  and self._explicit_tool_producer_reuse(name, cycle_inputs, state))
            reuse_accepted = (
                resume and not retry_requested
                and getattr(self.retrieval_loop_runner, "completed_stage_cache_uses_managed_index", True)
                and (reuse_producer or self._accepted_tool_cycle_cache(name, state, pool_rows))
            )
            historical = self._reuse_consumed_triage_upgrade(name, cycle_inputs, state) if reuse_accepted and not reuse_producer else None
            result = historical if historical is not None else self._stage(
                # Completed consumers fix the accepted tool boundary. Unfinished
                # phases and explicit retries still use the collector's journals;
                # _stage additionally requires the live effective-input contract.
                name, run_adaptive_cycle, resume=reuse_accepted, state=state,
                cache_inputs=cycle_inputs,
            )
            for chapter_id, rows in (result.get("tool_materials_by_chapter") or {}).items():
                existing = self.tool_materials_by_chapter.setdefault(str(chapter_id), [])
                for row in rows:
                    if isinstance(row, Mapping):
                        # Each collector row is the cumulative current view
                        # of this exact need. Its prior attempts remain in the
                        # journal; do not keep an obsolete gap/failure active
                        # beside the recovered answer in chapter messages.
                        need_id = _text(row.get("need_id"))
                        if need_id:
                            existing[:] = [item for item in existing if _text(item.get("need_id")) != need_id]
                        seen = {json.dumps(item, ensure_ascii=False, sort_keys=True, default=_json_default) for item in existing}
                        encoded = json.dumps(row, ensure_ascii=False, sort_keys=True, default=_json_default)
                        if encoded not in seen:
                            existing.append(dict(row))
                            seen.add(encoded)
            # Keep the adaptive queue's paid readings in the same local store
            # the legacy branch uses, so later phases and packet construction
            # see them without a second retrieval.
            for group in result.get("directed_results") or []:
                if isinstance(group, Mapping):
                    for material in group.get("materials") or []:
                        if isinstance(material, Mapping) and _text(material.get("paper_id")):
                            self._read_materials[_text(material.get("paper_id"))] = dict(material)
            return result

        def run_cycle() -> dict[str, Any]:
            gaps = _normalize_gaps(supplement_requests)
            merged = _merge_directed_tasks(directed_requests)
            pool_by_id = {str(row.get("_paper_id")): dict(row) for row in pool_rows}
            already_read = _all_directed_ids(prior_directed or {})
            blocked_no_reacquire = _blocked_directed_ids(prior_directed or {})
            explicit_prior_ids = {_text(row.get("paper_id")) for row in self.prior_readings if _text(row.get("paper_id"))}
            already_read.update(explicit_prior_ids)
            prior_material_by_id: dict[str, dict[str, Any]] = {}
            for row in self.prior_readings:
                paper_id = _text(row.get("paper_id"))
                if paper_id:
                    prior_material_by_id[paper_id] = dict(row)
                    self._read_materials.setdefault(paper_id, dict(row))
            if prior_directed:
                for result in prior_directed.get("directed_results") or []:
                    if isinstance(result, Mapping):
                        for material in result.get("materials") or []:
                            if isinstance(material, Mapping) and _text(material.get("paper_id")):
                                paper_id = _text(material.get("paper_id"))
                                prior_material_by_id[paper_id] = dict(material)
                                self._read_materials[paper_id] = dict(material)
            available = max(0, int(self.config.shared_deep_read_budget) - len(already_read))
            reused: list[dict[str, Any]] = []
            reused_materials: list[dict[str, Any]] = []
            existing_candidates: list[dict[str, Any]] = []
            new_candidates: list[dict[str, Any]] = []
            for task in merged:
                paper_id = task["paper_id"]
                prior_material = prior_material_by_id.get(paper_id) or self._read_materials.get(paper_id)
                if paper_id in blocked_no_reacquire:
                    reused.append({**task, "status": "review_reported_source_no_reacquire", "material": {}})
                elif prior_material is not None and _directed_material_runtime_compatible(prior_material, self.config, explicit_prior_ids) and _directed_material_compatible(task, prior_material) and _prior_read_source_compatible(pool_by_id.get(paper_id, {}), prior_material):
                    reused.append({**task, "status": "reused_prior_deep_read", "material": dict(prior_material)})
                    reused_materials.append(dict(prior_material))
                elif paper_id in already_read:
                    # A changed request for an already-read paper is eligible
                    # for one new task; it does not consume another unique
                    # paper slot. Legacy paper-only material remains context,
                    # never proof that this task was fulfilled.
                    existing_candidates.append({**task, "_prior_material": dict(prior_material or {})})
                else:
                    new_candidates.append(task)
            existing_candidates.sort(key=lambda row: (-float(row.get("priority") or 0), row["paper_id"]))
            new_candidates.sort(key=lambda row: (-float(row.get("priority") or 0), row["paper_id"]))
            selected_new_ids = set(list(dict.fromkeys(row["paper_id"] for row in new_candidates))[:available])
            selected = [*existing_candidates, *[row for row in new_candidates if row["paper_id"] in selected_new_ids]]
            deferred = [{**row, "status": "deferred_global_deep_read_budget"} for row in new_candidates if row["paper_id"] not in selected_new_ids]

            context = {
                "phase": phase,
                "output_dir": self.config.output_dir / phase.lower(),
                "topic_id": self.config.topic_id,
                "plan": dict(plan),
                "pool_rows": pool_rows,
                "pool_by_id": pool_by_id,
                "shared_deep_read_budget": self.config.shared_deep_read_budget,
                "remaining_deep_read_budget": available,
                "prior_readings": self.prior_readings,
                "prior_tool_results": dict(prior_tool_results or {}),
                "source_handle_map": dict(source_handle_map),
            }
            supplement_future = None
            directed_future = None
            with ThreadPoolExecutor(max_workers=2) as executor:
                if gaps and self.supplement_runner is not None:
                    supplement_future = executor.submit(self.supplement_runner, gaps, **context)
                if selected and self.directed_reader is not None:
                    directed_future = executor.submit(self.directed_reader, selected, **context)
                supplement_result = self._collect_tool_result(supplement_future, "supplement_runner_unavailable", gaps)
                directed_result = self._collect_tool_result(directed_future, "directed_reader_unavailable", selected)
            consumed = {_text(item) for item in directed_result.get("consumed_paper_ids") or [] if _text(item)}
            selected_by_signature = {(_text(task.get("paper_id")), _directed_task_signature(task)): task for task in selected}
            selected_by_id: dict[str, list[Mapping[str, Any]]] = {}
            for task in selected:
                selected_by_id.setdefault(_text(task.get("paper_id")), []).append(task)
            decorated_materials: list[dict[str, Any]] = []
            for result in directed_result.get("materials") or []:
                if isinstance(result, Mapping) and _text(result.get("paper_id")):
                    paper_id = _text(result.get("paper_id"))
                    task = selected_by_signature.get((paper_id, _material_task_signature(result)))
                    candidates = selected_by_id.get(paper_id, [])
                    if task is None and len(candidates) == 1:
                        task = candidates[0]
                    if task is not None:
                        result = _decorate_directed_material(
                            result, task=task, prior_material=task.get("_prior_material"),
                        )
                    decorated = dict(result)
                    decorated.setdefault("runtime_config", _directed_reader_settings(self.config))
                    decorated_materials.append(decorated)
                    self._read_materials[paper_id] = decorated
            decorated_materials = [*reused_materials, *decorated_materials]
            directed_result = {**directed_result, "materials": decorated_materials}
            consumed.update(_text(item.get("paper_id")) for item in reused_materials if _text(item.get("paper_id")))
            directed_result = {
                **directed_result,
                "consumed_paper_ids": sorted(consumed),
                "blocked_paper_ids": sorted(_text(item) for item in directed_result.get("blocked_paper_ids") or [] if _text(item)),
                "reused_prior_tasks": reused,
                "deferred_tasks": deferred,
                "requested_unique_papers": len({row["paper_id"] for row in merged}),
                "selected_unique_papers": len({row["paper_id"] for row in selected}),
                "shared_budget_remaining": max(
                    0,
                    available - len({paper_id for paper_id in consumed if paper_id not in already_read}),
                ),
            }
            return {
                "phase": phase,
                "supplement_requests": gaps,
                "directed_requests": merged,
                "supplement_results": [supplement_result] if supplement_result else [],
                "directed_results": [directed_result] if directed_result else [],
                "consumed_paper_ids": sorted(consumed),
                "budget_deferred_tasks": deferred,
            }

        return self._stage(name, run_cycle, resume=resume, state=state, cache_inputs=cycle_inputs)

    @staticmethod
    def _collect_tool_result(future: Any, absent_reason: str, requested: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        if not requested:
            return {"status": "not_requested", "results": []}
        if future is None:
            return {"status": "unavailable", "reason": absent_reason, "results": []}
        try:
            result = future.result()
        except Exception as exc:
            return {"status": "failed", "error": type(exc).__name__, "results": []}
        if not isinstance(result, Mapping):
            return {"status": "failed", "error": "tool_return_not_object", "results": []}
        return dict(result)

    def run(
        self,
        *,
        resume: bool = False,
        stop_after: str = "",
        editorial_feedback: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if stop_after not in {"", "level1", "level2"}:
            raise ProgressivePlanError("stop_after_must_be_level1_or_level2")
        root = self.config.output_dir.resolve()
        if root.exists() and any(root.iterdir()) and not resume:
            raise ProgressivePlanError("output_directory_exists_use_resume")
        root.mkdir(parents=True, exist_ok=True)
        pool_rows = load_planning_pool(self.config.pool_path)
        plan = load_original_plan(self.config.plan_path)
        topic = _text(plan.get("question_en") or plan.get("question"))
        editorial_feedback = dict(editorial_feedback or {}) if isinstance(editorial_feedback, Mapping) else {}
        source_handle_map = _refresh_source_handles(pool_rows)
        paper_to_handle = {paper_id: handle for handle, paper_id in source_handle_map.items()}
        b_pool = [dict(row["_b_summary"]) for row in pool_rows]
        candidate_by_id = {str(row["_paper_id"]): row for row in pool_rows}
        initial_material_snapshot = _material_theme_snapshot(pool_rows)
        state_path = root / "RUN_STATE.json"
        if resume and state_path.is_file():
            state = dict(_read_json(state_path))
            if str(state.get("topic_id") or "") != self.config.topic_id:
                raise ProgressivePlanError("resume_topic_id_mismatch")
            if bool(state.get("planning_revision_enabled", False)) != bool(self.config.planning_revision_enabled):
                raise ProgressivePlanError("resume_planning_revision_mode_mismatch")
        else:
            state = {
                "schema_version": SCHEMA_VERSION,
                "topic_id": self.config.topic_id,
                "topic": topic,
                "pool_path": str(self.config.pool_path.resolve()),
                "plan_path": str(self.config.plan_path.resolve()),
                "pool_rows": len(pool_rows),
                "shared_deep_read_budget": self.config.shared_deep_read_budget,
                "planning_revision_enabled": bool(self.config.planning_revision_enabled),
                "completed_stages": [],
                "status": "in_progress",
            }
            _atomic_json(state_path, state)

        provisional_inputs = {
                "topic_id": self.config.topic_id,
                "research_question": topic,
                "original_plan": plan,
                "pool_row_count": len(b_pool),
                "candidate_pool": b_pool,
                "required_behavior": {"read_all_candidates": True, "candidate_pool_is_complete": True, "do_not_force_use": True},
            }
        provisional_record = self._provisional_candidate(provisional_inputs, resume=resume, state=state)
        provisional = _stage_response(provisional_record)
        provisional = _resolve_planner_handles(provisional, source_handle_map)
        _validate_provisional_scope_contract(provisional, source_handle_map)
        authority_record = self._reconcile_provisional_authority(
            provisional_inputs, provisional_record, resume=resume, state=state)
        provisional = _resolve_planner_handles(_stage_response(authority_record), source_handle_map)
        _validate_provisional_scope_contract(provisional, source_handle_map)
        initial_theme_inventory = provisional.get("material_theme_inventory") or provisional.get("theme_inventory") or []

        def refresh_themes(*tool_results: Mapping[str, Any], routes: Mapping[str, Any] | None = None) -> list[Any]:
            inventory = _refresh_material_theme_inventory(initial_theme_inventory, initial_material_snapshot, pool_rows, self._read_materials)
            known_chapters = _outline_chapter_rows(provisional.get("provisional_outline") or [])
            for result in tool_results:
                known_chapters = _attach_chapter_candidate_sources(known_chapters, pool_rows, result)
            owners: dict[str, set[str]] = {}
            for chapter in known_chapters:
                for handle in chapter.get("source_handles") or []:
                    owners.setdefault(handle, set()).add(_text(chapter.get("chapter_id")))
            for route in (routes or {}).get("source_routes") or []:
                for chapter_id in route.get("chapter_ids") or []:
                    owners.setdefault(_text(route.get("source_handle")), set()).add(_text(chapter_id))
            for item in inventory:
                if isinstance(item, dict) and item.get("inventory_origin") == "material_update":
                    item["chapter_ids"] = sorted(owners.get(item["source_handle"]) or [])
            provisional["material_theme_inventory"] = inventory
            _atomic_json(root / "stages" / "material_theme_inventory.json", {"material_theme_inventory": inventory})
            return inventory

        level1_tool_result = self._tool_cycle(
            phase="level1",
            supplement_requests=provisional.get("supplement_requests") or [],
            directed_requests=provisional.get("directed_reads") or [],
            pool_rows=pool_rows,
            plan=plan,
            prior_directed=None,
            prior_tool_results=None,
            source_handle_map=source_handle_map,
            resume=resume,
            state=state,
        )
        pool_rows = _merge_supplement_pool_updates(pool_rows, level1_tool_result)
        source_handle_map = _refresh_source_handles(pool_rows)
        self._bind_tool_material_source_handles(pool_rows)
        paper_to_handle = {paper_id: handle for handle, paper_id in source_handle_map.items()}
        b_pool = [dict(row["_b_summary"]) for row in pool_rows]
        candidate_by_id = {str(row["_paper_id"]): row for row in pool_rows}
        refresh_themes(level1_tool_result)
        level1_outline_record = self._model_stage("level1_outline", {
                "topic_id": self.config.topic_id,
                "research_question": topic,
                "provisional_scope": provisional,
                "original_plan": _compact_original_plan(plan),
                "material_theme_inventory": provisional["material_theme_inventory"],
                "actual_tool_results": self._compact_tool_feedback(level1_tool_result),
                "full_b_pool_was_semantically_screened": len(b_pool),
                "unavailable_and_failed_tools_are_scope_feedback": True,
            }, resume=resume, state=state)
        level1_outline = _stage_response(level1_outline_record)
        if stop_after == "level1":
            partial = self._partial_result(topic, plan, provisional, level1_outline, level1_tool_result, "level1")
            _atomic_json(root / "PROGRESSIVE_REVIEW_PLAN.partial.json", partial)
            (root / "PROGRESSIVE_REVIEW_PLAN.partial.md").write_text(render_plan_markdown(partial), encoding="utf-8", newline="\n")
            state.update({"status": "stopped_after_level1", "current_stage": "", "output": str(root / "PROGRESSIVE_REVIEW_PLAN.partial.json")})
            _atomic_json(state_path, state)
            return partial

        state["topic"] = topic
        routing = self._route_sources(pool_rows, shared_outline=level1_outline.get("shared_outline"), resume=resume, state=state)
        limits_by_handle = {row["_source_handle"]: row["_b_summary"].get("scope_interpretation_cautions") or [] for row in pool_rows}
        for route in routing["source_routes"]:
            route["interpretation_limits"] = limits_by_handle.get(route.get("source_handle"), [])
        _atomic_json(root / "stages" / "source_routing_summary.json", routing)
        proposals_record = self._stage(
            "chapter_proposals",
            lambda: self._propose_chapters(topic=topic, outline=level1_outline, routing=routing, resume=resume),
            resume=resume,
            state=state,
            cache_inputs={"topic_id": self.config.topic_id, "research_question": topic,
                          "outline": level1_outline, "routing": routing,
                          "chapter_tool_materials": self.tool_materials_by_chapter},
        )
        proposals = self._attach_routed_sources(_normalize_proposal_response(_stage_response(proposals_record)), routing["source_routes"], level1_outline.get("shared_outline"), source_handle_map)
        proposals = _resolve_planner_handles(proposals, source_handle_map)
        harmonize_record = self._model_stage("harmonized_scope", {
                "topic_id": self.config.topic_id,
                "research_question": topic,
                "shared_level1_outline": level1_outline,
                "chapter_proposals": _planner_scope_copy(proposals, paper_to_handle),
                "source_routing": routing["source_routes"],
                "level1_tool_results": self._compact_tool_feedback(level1_tool_result),
                "global_unique_deep_read_budget": self.config.shared_deep_read_budget,
            }, resume=resume, state=state)
        harmonized = _resolve_planner_handles(_stage_response(harmonize_record), source_handle_map)
        harmonized["chapters"] = self._harmonized_chapters(
            harmonized, proposals, source_routing=routing["source_routes"], source_handle_map=source_handle_map)
        level2_tool_result = self._tool_cycle(
            phase="level2",
            supplement_requests=harmonized.get("supplement_requests") or [],
            directed_requests=harmonized.get("directed_reads") or [],
            pool_rows=pool_rows,
            plan=plan,
            prior_directed=level1_tool_result,
            prior_tool_results=level1_tool_result,
            source_handle_map=source_handle_map,
            resume=resume,
            state=state,
        )
        pool_rows = _merge_supplement_pool_updates(pool_rows, level2_tool_result)
        source_handle_map = _refresh_source_handles(pool_rows)
        self._bind_tool_material_source_handles(pool_rows)
        paper_to_handle = {paper_id: handle for handle, paper_id in source_handle_map.items()}
        candidate_by_id = {str(row["_paper_id"]): row for row in pool_rows}
        refresh_themes(level1_tool_result, level2_tool_result, routes=routing)
        final_scope_record = self._model_stage("finalize_chapter_scope", {
                "topic_id": self.config.topic_id,
                "research_question": topic,
                **_review_guidance(level1_outline, harmonized),
                "material_theme_inventory": provisional["material_theme_inventory"],
                "harmonized_shared_outline": harmonized.get("shared_outline") or level1_outline.get("shared_outline") or {},
                "harmonized_chapters": (
                    _planner_scope_copy(harmonized, paper_to_handle).get("chapters")
                    or _planner_scope_copy(harmonized, paper_to_handle).get("harmonized_chapters")
                    or _planner_scope_copy(proposals, paper_to_handle).get("chapter_proposals")
                    or []
                ),
                "level2_tool_results": self._compact_tool_feedback(level2_tool_result),
                "new_and_upgraded_sources": _finalize_source_materials(
                    provisional["material_theme_inventory"], pool_rows, self._read_materials,
                    [level1_tool_result, level2_tool_result],
                    [*(provisional.get("directed_reads") or []), *(harmonized.get("directed_reads") or [])],
                ),
                "do_not_issue_more_tool_requests": True,
            }, resume=resume, state=state)
        final_scope = _resolve_planner_handles(_stage_response(final_scope_record), source_handle_map)
        harmonized = {
            **harmonized,
            "shared_outline": final_scope.get("shared_outline") or harmonized.get("shared_outline"),
            "final_scope_notes": final_scope.get("final_scope_notes") or [],
            **{key: final_scope[key] for key in ("shared_scope", "review_argument") if final_scope.get(key)},
        }
        chapters = self._harmonized_chapters(
            final_scope, {"chapter_proposals": harmonized.get("chapters") or proposals.get("chapter_proposals") or []},
            source_routing=routing["source_routes"], source_handle_map=source_handle_map)
        if stop_after == "level2":
            partial = self._partial_result(topic, plan, provisional, level1_outline, level1_tool_result, "level2", harmonized=harmonized, level2_tools=level2_tool_result)
            _atomic_json(root / "PROGRESSIVE_REVIEW_PLAN.partial.json", partial)
            (root / "PROGRESSIVE_REVIEW_PLAN.partial.md").write_text(render_plan_markdown(partial), encoding="utf-8", newline="\n")
            state.update({"status": "stopped_after_level2", "current_stage": "", "output": str(root / "PROGRESSIVE_REVIEW_PLAN.partial.json")})
            _atomic_json(state_path, state)
            return partial

        chapter_gaps, chapter_directed = _chapter_retrieval_requests(chapters)
        if self.retrieval_loop_runner is not None:
            chapter_needs_record = self._model_stage("chapter_need_analysis", {
                    "topic_id": self.config.topic_id,
                    "research_question": topic,
                    "shared_outline": harmonized.get("shared_outline") or level1_outline.get("shared_outline") or {},
                    "chapters": [{key: row.get(key) for key in ("chapter_id", "title", "purpose", "scope", "substantive_threads")}
                                 for row in chapters],
                    "available_material": [{key: row.get(key) for key in ("source_handle", "chapter_ids", "specific_usable_material", "interpretation_limits")}
                                           for row in routing["source_routes"] if row.get("chapter_ids")],
                    "level1_tool_results": self._compact_tool_feedback(level1_tool_result),
                    "level2_tool_results": self._compact_tool_feedback(level2_tool_result),
                    "required_behavior": {"bounded_questions": True, "preserve_chapter_ids": True},
                }, resume=resume, state=state)
            chapter_needs = _resolve_planner_handles(_stage_response(chapter_needs_record), source_handle_map)
            raw_chapter_gaps = chapter_needs.get("supplement_requests") or chapter_needs.get("retrieval_gaps") or []
            raw_chapter_directed = chapter_needs.get("directed_reads") or chapter_needs.get("directed_read_requests") or []
            chapter_gaps.extend(_normalize_gaps([
                {
                    **dict(item),
                    "chapter_ids": list(dict.fromkeys([
                        *([item.get("chapter_id")] if item.get("chapter_id") else []),
                        *(([item.get("chapter_ids")] if isinstance(item.get("chapter_ids"), str) else list(item.get("chapter_ids") or []))),
                    ])),
                }
                for item in raw_chapter_gaps if isinstance(item, Mapping)
            ]))
            chapter_directed.extend(_merge_directed_tasks([
                {
                    **dict(item),
                    "chapter_ids": list(dict.fromkeys([
                        *([item.get("chapter_id")] if item.get("chapter_id") else []),
                        *(([item.get("chapter_ids")] if isinstance(item.get("chapter_ids"), str) else list(item.get("chapter_ids") or []))),
                    ])),
                }
                for item in raw_chapter_directed if isinstance(item, Mapping)
            ]))
        chapter_tool_result: dict[str, Any] = {"phase": "chapters", "supplement_results": [], "directed_results": []}
        if chapter_gaps or chapter_directed:
            chapter_tool_result = self._tool_cycle(
                phase="chapters",
                supplement_requests=chapter_gaps,
                directed_requests=chapter_directed,
                pool_rows=pool_rows,
                plan=plan,
                prior_directed=level2_tool_result,
                prior_tool_results=level2_tool_result,
                source_handle_map=source_handle_map,
                resume=resume,
                state=state,
            )
            pool_rows = _merge_supplement_pool_updates(pool_rows, chapter_tool_result)
            source_handle_map = _refresh_source_handles(pool_rows)
            candidate_by_id = {str(row.get("_paper_id")): row for row in pool_rows}
            self._bind_tool_material_source_handles(pool_rows)
            chapters = _attach_chapter_candidate_sources(chapters, pool_rows, chapter_tool_result)

        refresh_themes(level1_tool_result, level2_tool_result, chapter_tool_result, routes=routing)
        detail_records = self._chapter_details(
            chapters=chapters,
            shared_outline=harmonized.get("shared_outline") or level1_outline.get("shared_outline") or {},
            topic=topic,
            candidates=candidate_by_id,
            level1_tools=level1_tool_result,
            level2_tools=level2_tool_result,
            chapter_tools=chapter_tool_result,
            resume=resume,
            state=state,
            tool_materials_by_chapter=self.tool_materials_by_chapter,
            candidate_pool=pool_rows,
        )
        if self.config.recovery_from:
            detail_records, recovery_report = recover_compatible_chapter_details(
                detail_records,
                recovery_root=self.config.recovery_from,
                current_pool=pool_rows,
                shared_outline=harmonized.get("shared_outline") or level1_outline.get("shared_outline") or {},
                output_root=root,
                chapter_ids=self.config.recovery_chapters,
            )
            _atomic_json(root / "stages" / "chapter_recovery.json", recovery_report)
        # Late sources must reach the existing coordinator and their owner
        # before formal case attachment in either planning mode.
        baseline_detail_records = json.loads(json.dumps(detail_records, ensure_ascii=False, default=_json_default))
        routing = self._route_late_sources(
            routing, pool_rows, detail_records=detail_records,
            tool_results=[level2_tool_result, chapter_tool_result],
            shared_outline=harmonized.get("shared_outline") or level1_outline.get("shared_outline") or {},
            resume=resume, state=state,
        )
        detail_records = _attach_late_route_materials(detail_records, routing, pool_rows, self._read_materials)
        refresh_themes(level1_tool_result, level2_tool_result, chapter_tool_result, routes=routing)
        late_material_changes = _chapter_material_changes(detail_records, baseline_detail_records)
        whole_review_chapters = []
        for row in detail_records:
            chapter = row.get("chapter") if isinstance(row.get("chapter"), Mapping) else {}
            chapter_id = _text(chapter.get("chapter_id"))
            chapter_tool_materials = [
                _tool_material_for_prompt(item)
                for item in self.tool_materials_by_chapter.get(chapter_id, [])
                if isinstance(item, Mapping)
            ]
            whole_review_chapters.append({
                "chapter_id": chapter_id,
                "title": _text(chapter.get("title")),
                "scope": chapter.get("scope"),
                "chapter_plan": row.get("chapter_plan"),
                # The whole-plan pass gets only the A/B for handles actually
                # cited by this chapter, rather than the full routed pool.
                "source_materials": _chapter_review_source_materials(row),
                "tool_materials": chapter_tool_materials,
                "late_material_changes": late_material_changes.get(chapter_id, []),
            })
        whole_record = ({"response": {}}
                        if self.config.planning_revision_enabled else self._stage(
            "whole_plan_improvement",
            lambda: _call_record(self.planner, "whole_plan_improvement", {
                "topic_id": self.config.topic_id,
                "research_question": topic,
                "shared_outline": harmonized.get("shared_outline") or level1_outline.get("shared_outline") or {},
                "chapters": whole_review_chapters,
                "late_material_changes": late_material_changes,
                **_review_guidance(level1_outline, harmonized),
                "original_plan": _compact_original_plan(plan),
                "material_theme_inventory": provisional["material_theme_inventory"],
                "tool_results_summary": self._compact_tool_feedback({"level1": level1_tool_result, "level2": level2_tool_result, "chapters": chapter_tool_result}),
                "editorial_feedback": editorial_feedback,
                "citation_rules": dict(CURRENT_CITATION_RULES),
                "do_not_invent_evidence": True,
            }),
            resume=resume,
            state=state,
            cache_inputs={
                "chapters": whole_review_chapters,
                "late_material_changes": late_material_changes,
                **_review_guidance(level1_outline, harmonized),
                "original_plan": _compact_original_plan(plan),
                "material_theme_inventory": provisional["material_theme_inventory"],
                "tool_results_summary": self._compact_tool_feedback({"level1": level1_tool_result, "level2": level2_tool_result, "chapters": chapter_tool_result}),
                "editorial_feedback": editorial_feedback,
                "citation_rules": dict(CURRENT_CITATION_RULES),
            },
        ))
        improvement = _route_coordinator_adjustments(
            _stage_response(whole_record),
            [_text((row.get("chapter") or {}).get("chapter_id")) for row in detail_records],
        )
        improvement["late_material_changes"] = late_material_changes
        # The light whole-plan pass often returns useful prose adjustments but
        # leaves the chapter rewrite implicit.  Give named affected chapters a
        # bounded second call so those adjustments reach the writer packet as
        # concrete plans instead of remaining telemetry.
        editorial_feedback_entries = self._editorial_feedback_entries(editorial_feedback)
        affected_ids = list(dict.fromkeys([
            *self._affected_chapter_ids(improvement),
            *late_material_changes,
            *[_text(item.get("chapter_id")) for item in editorial_feedback_entries if _text(item.get("chapter_id"))],
        ]))
        concrete_ids = self._concrete_improvement_ids(improvement)
        editorial_ids = {_text(item.get("chapter_id")) for item in editorial_feedback_entries if _text(item.get("chapter_id"))}
        revision_ids = [chapter_id for chapter_id in affected_ids
                        if chapter_id not in concrete_ids or chapter_id in editorial_ids or chapter_id in late_material_changes]
        if revision_ids and not self.config.planning_revision_enabled:
            detail_by_id = {
                _text((row.get("chapter") or {}).get("chapter_id")): row
                for row in detail_records
                if isinstance(row, Mapping) and isinstance(row.get("chapter"), Mapping)
            }
            revision_root = root / "stages" / "affected_chapter_revision"
            revision_root.mkdir(parents=True, exist_ok=True)
            state.update({"status": "in_progress", "current_stage": "affected_chapter_revision"})
            _atomic_json(root / "RUN_STATE.json", state)
            common_revision_payload = {
                "topic_id": self.config.topic_id,
                "research_question": topic,
                **_review_guidance(level1_outline, harmonized, improvement),
                "improvement_notes": improvement.get("improvement_notes") or [],
                "cross_chapter_adjustments": improvement.get("cross_chapter_adjustments") or [],
                "editorial_feedback": editorial_feedback,
                "citation_rules": dict(CURRENT_CITATION_RULES),
                "required_behavior": {
                    "return_complete_updated_plan": True,
                    "preserve_source_handles_and_limits": True,
                    "do_not_add_evidence": True,
                },
            }
            if self.config.planning_revision_enabled:
                common_revision_payload["planning_revision_mode"] = True
            feedback_by_chapter: dict[str, list[dict[str, Any]]] = {}
            for item in self._improvement_entries(improvement):
                chapter_id = _text(item.get("chapter_id") or item.get("id"))
                if chapter_id:
                    feedback_by_chapter.setdefault(chapter_id, []).append(dict(item))
            for item in editorial_feedback_entries:
                chapter_id = _text(item.get("chapter_id"))
                if chapter_id:
                    feedback_by_chapter.setdefault(chapter_id, []).append(dict(item))
            review_chapter_by_id = {
                _text(item.get("chapter_id")): item
                for item in whole_review_chapters
                if _text(item.get("chapter_id"))
            }
            revision_inputs = {
                chapter_id: {
                    **common_revision_payload,
                    "call_id": f"affected-chapter-revision-{_safe_id(chapter_id)}",
                    "chapter_id": chapter_id,
                    "chapter": (detail_by_id.get(chapter_id) or {}).get("chapter") or {},
                    "chapter_plan": (detail_by_id.get(chapter_id) or {}).get("chapter_plan") or {},
                    "chapter_feedback": feedback_by_chapter.get(chapter_id) or [],
                    "late_material_changes": late_material_changes.get(chapter_id, []),
                    "editorial_feedback_for_chapter": [
                        dict(item) for item in editorial_feedback_entries
                        if _text(item.get("chapter_id")) == chapter_id
                    ],
                    "source_materials": (review_chapter_by_id.get(chapter_id) or {}).get("source_materials") or [],
                    "tool_materials": (review_chapter_by_id.get(chapter_id) or {}).get("tool_materials") or [],
                    **({
                        "candidate_navigation": (detail_by_id.get(chapter_id) or {}).get("candidate_navigation") or {},
                        "candidate_materials": (detail_by_id.get(chapter_id) or {}).get("candidate_materials") or [],
                    } if self.config.planning_revision_enabled else {}),
                    "affected_chapter": {
                        "chapter_id": chapter_id,
                        "chapter": (detail_by_id.get(chapter_id) or {}).get("chapter") or {},
                        "chapter_plan": (detail_by_id.get(chapter_id) or {}).get("chapter_plan") or {},
                    },
                }
                for chapter_id in revision_ids
                if chapter_id in detail_by_id
            }

            def revise_one(item: tuple[int, tuple[str, Mapping[str, Any]]]) -> tuple[int, dict[str, Any]]:
                index, (chapter_id, revision_payload) = item
                cache_path = revision_root / f"{_safe_id(chapter_id)}.json"
                contract = self._cache_contract("affected_chapter_revision", revision_payload)
                if resume and cache_path.is_file():
                    try:
                        cached = _read_json(cache_path)
                        if (
                            isinstance(cached, Mapping)
                            and cached.get("status") == "complete"
                            and cached.get("cache_inputs") == revision_payload
                            and cached.get("cache_contract") == contract
                        ):
                            return index, dict(cached)
                    except ProgressivePlanError:
                        pass
                try:
                    record = _call_record(self.planner, "affected_chapter_revision", revision_payload)
                    response = _stage_response(record)
                    saved = {
                        "chapter_id": chapter_id,
                        "status": "complete",
                        "response": response,
                        "telemetry": record.get("telemetry") or {},
                        "cache_inputs": dict(revision_payload),
                    }
                except Exception as exc:
                    saved = {
                        "chapter_id": chapter_id,
                        "status": "failed",
                        "error": type(exc).__name__,
                        "error_detail": str(exc)[:1000],
                        "cache_inputs": dict(revision_payload),
                    }
                saved["cache_contract"] = contract
                _atomic_json(cache_path, saved)
                return index, saved

            indexed_revisions: dict[int, dict[str, Any]] = {}
            revision_items = list(revision_inputs.items())
            with ThreadPoolExecutor(max_workers=max(1, self.config.chapter_workers)) as executor:
                futures = [executor.submit(revise_one, (index, item)) for index, item in enumerate(revision_items)]
                for future in as_completed(futures):
                    index, result = future.result()
                    indexed_revisions[index] = result
            revision_records = [indexed_revisions[index] for index in range(len(revision_items))]
            revision_response = {
                "chapter_updates": [
                    {
                        **dict(entry),
                        "chapter_id": entry.get("chapter_id") or record.get("chapter_id"),
                        "_complete_chapter_revision": True,
                    }
                    for record in revision_records
                    if record.get("status") == "complete"
                    for entry in self._improvement_entries(record.get("response") or {})
                    if isinstance(entry, Mapping)
                ],
                "chapter_revision_results": revision_records,
            }
            _atomic_json(root / "stages" / "affected_chapter_revision.json", {
                "response": revision_response,
                "chapter_ids": revision_ids,
                "cache_inputs": revision_inputs,
            })
            completed = list(state.get("completed_stages") or [])
            if "affected_chapter_revision" not in completed:
                completed.append("affected_chapter_revision")
            state.update({"completed_stages": completed, "current_stage": "", "status": "in_progress"})
            _atomic_json(root / "RUN_STATE.json", state)
            revision_entries = self._improvement_entries(revision_response)
            if revision_entries:
                improvement = dict(improvement)
                existing_updates = improvement.get("chapter_updates")
                if isinstance(existing_updates, Mapping):
                    existing_updates = [
                        ({**dict(value), "chapter_id": chapter_id} if isinstance(value, Mapping) else {"chapter_id": chapter_id, "adjustment": value})
                        for chapter_id, value in existing_updates.items()
                    ]
                elif not isinstance(existing_updates, list):
                    existing_updates = []
                improvement["chapter_updates"] = [*existing_updates, *revision_entries]
        detail_records = self._apply_improvements(detail_records, improvement)

        # BODY keeps the successful historical order: complete the global
        # coordination and owner-revision pass before case enrichment.  Case
        # selection is the final source/use append and must not trigger a
        # second BODY rewrite that can archive selected studies.
        if self.config.planning_revision_enabled:
            detail_records, improvement, _ = self._post_case_review(
                root=root,
                topic=topic,
                harmonized=harmonized,
                level1_outline=level1_outline,
                detail_records=detail_records,
                baseline_detail_records=baseline_detail_records,
                case_record={"response": {}},
                level1_tool_result=level1_tool_result,
                level2_tool_result=level2_tool_result,
                chapter_tool_result=chapter_tool_result,
                editorial_feedback=editorial_feedback,
                original_plan=plan,
                material_theme_inventory=provisional.get("material_theme_inventory") or provisional.get("theme_inventory") or [],
                pool_rows=pool_rows,
                resume=resume,
                state=state,
            )

        # Case enrichment is chapter-scoped because the full source-routing
        # ledger can be much larger than a single model context.  Every chapter
        # still gets a call, but each call receives only its bounded unit slice
        # and the routes relevant to that chapter.
        routing = self._route_late_sources(
            routing, pool_rows, detail_records=detail_records,
            tool_results=[level2_tool_result, chapter_tool_result],
            shared_outline=harmonized.get("shared_outline") or level1_outline.get("shared_outline") or {},
            resume=resume, state=state,
        )
        # A fresh process can reuse legacy tool-stage records without
        # executing the reader callback that populated _read_materials. Keep
        # those already-returned readings available to the case consumer too;
        # current in-memory readings take precedence over restored history.
        case_read_materials = {
            _text(row.get("paper_id")): dict(row)
            for row in [
                *self.prior_readings,
                *self._result_paper_materials(level1_tool_result),
                *self._result_paper_materials(level2_tool_result),
                *self._result_paper_materials(chapter_tool_result),
                *self._read_materials.values(),
            ]
            if isinstance(row, Mapping) and _text(row.get("paper_id"))
        }
        case_catalog = _case_unit_catalog(detail_records)
        chapter_ids = list(dict.fromkeys(
            _text((record.get("chapter") or {}).get("chapter_id"))
            for record in detail_records
            if isinstance(record, Mapping) and _text((record.get("chapter") or {}).get("chapter_id"))
        ))

        def run_case_groups() -> dict[str, Any]:
            case_root = self.config.output_dir / "stages" / "case_groups"
            case_root.mkdir(parents=True, exist_ok=True)
            chapter_results: list[dict[str, Any]] = []
            all_additions: list[dict[str, Any]] = []

            def merge_additions(additions: Sequence[Mapping[str, Any]]) -> None:
                """Merge batch responses without dropping distinct studies for one unit."""
                by_unit = {
                    _text(item.get("unit_key")): item
                    for item in all_additions
                    if isinstance(item, Mapping) and _text(item.get("unit_key"))
                }
                for raw in additions:
                    if not isinstance(raw, Mapping):
                        continue
                    item = dict(raw)
                    unit_key = _text(item.get("unit_key"))
                    if not unit_key:
                        continue
                    previous = by_unit.get(unit_key)
                    if previous is None:
                        all_additions.append(item)
                        by_unit[unit_key] = item
                        continue
                    existing_studies = previous.setdefault("studies", [])
                    seen_studies = {
                        (
                            "source",
                            _text(study.get("source_handle")) or _text(study.get("paper_id"))
                        ) if (_text(study.get("source_handle")) or _text(study.get("paper_id"))) else (
                            "raw",
                            json.dumps(dict(study), ensure_ascii=False, sort_keys=True, default=_json_default),
                        )
                        for study in existing_studies if isinstance(study, Mapping)
                    }
                    for study in item.get("studies") or []:
                        if not isinstance(study, Mapping):
                            continue
                        source_key = _text(study.get("source_handle")) or _text(study.get("paper_id"))
                        key = (
                            ("source", source_key)
                            if source_key else
                            ("raw", json.dumps(dict(study), ensure_ascii=False, sort_keys=True, default=_json_default))
                        )
                        if key not in seen_studies:
                            existing_studies.append(dict(study))
                            seen_studies.add(key)

            for chapter_id in chapter_ids:
                unit_rows = [row for row in case_catalog if row.get("chapter_id") == chapter_id]
                relevant_routes = [
                    {
                        key: route.get(key)
                        for key in ("source_handle", "paper_title", "chapter_ids", "specific_usable_material", "interpretation_limits")
                        if key in route
                    }
                    for route in routing["source_routes"]
                    if isinstance(route, Mapping) and chapter_id in (route.get("chapter_ids") or [])
                ]
                route_batches = [
                    relevant_routes[index:index + CASE_GROUP_ROUTE_BATCH_SIZE]
                    for index in range(0, len(relevant_routes), CASE_GROUP_ROUTE_BATCH_SIZE)
                ] or [[]]
                chapter_additions: list[dict[str, Any]] = []
                chapter_errors: list[str] = []
                chapter_telemetry: list[dict[str, Any]] = []
                route_handles = [_text(route.get("source_handle")) for route in relevant_routes]

                def update_unit_catalog(additions: Sequence[Mapping[str, Any]]) -> None:
                    """Carry accepted case sources into later batches for this chapter."""
                    by_key = {
                        _text(row.get("unit_key")): row
                        for row in unit_rows
                        if isinstance(row, Mapping) and _text(row.get("unit_key"))
                    }
                    for addition in additions:
                        target = by_key.get(_text(addition.get("unit_key"))) if isinstance(addition, Mapping) else None
                        if not isinstance(target, dict):
                            continue
                        unit = target.get("unit")
                        if not isinstance(unit, dict):
                            unit = {}
                            target["unit"] = unit
                        handles = [
                            _text(value) for value in (unit.get("source_handles") or []) if _text(value)
                        ]
                        prior_key = "supporting_studies"
                        prior_studies = unit.setdefault(prior_key, [])
                        for study in addition.get("studies") or []:
                            if not isinstance(study, Mapping):
                                continue
                            handle = _text(study.get("source_handle"))
                            if handle and handle not in handles:
                                handles.append(handle)
                            if handle and not any(_text(item.get("source_handle")) == handle for item in prior_studies):
                                prior_studies.append(dict(study))
                        if handles:
                            unit["source_handles"] = list(dict.fromkeys(handles))

                for batch_index, route_batch in enumerate(route_batches, start=1):
                    batch_id = f"{_safe_id(chapter_id)}__batch_{batch_index:03d}_of_{len(route_batches):03d}"
                    cache_path = case_root / f"{batch_id}.json"
                    batch_handles = [_text(route.get("source_handle")) for route in route_batch]
                    batch_unit_rows = [
                        {**dict(row), "unit": dict(row.get("unit") or {})}
                        for row in unit_rows
                    ]
                    unit_source_signature = [
                        {
                            "unit_key": _text(row.get("unit_key")),
                            "source_handles": [
                                _text(value)
                                for value in ((row.get("unit") or {}).get("source_handles") or [])
                                if _text(value)
                            ],
                        }
                        for row in batch_unit_rows
                    ]
                    batch_material_rows = _case_selection_material_rows(
                        batch_handles, detail_records, pool_rows, case_read_materials)
                    material_signature = hashlib.sha256(json.dumps(
                        batch_material_rows, ensure_ascii=False, sort_keys=True, default=_json_default
                    ).encode("utf-8")).hexdigest()[:16]
                    # The batch consumes the unit TASKS (points, briefs,
                    # cases) and the prompt contract, not just the handle
                    # list: a changed task or contract must not reuse an old
                    # answer.
                    task_signature = _case_unit_task_signature(batch_unit_rows, context={
                        "topic_id": self.config.topic_id,
                        "research_question": topic,
                        "source_routing": route_batch,
                        "source_routing_total": len(relevant_routes),
                        "batch_count": len(route_batches),
                        "pool_sources": len(pool_rows),
                        "review_sources_in_unit_catalog": len(set(re.findall(r"\bP\d{4,}\b", json.dumps(case_catalog, ensure_ascii=False)))),
                        "planning_revision_mode": self.config.planning_revision_enabled,
                    })
                    payload = {
                        "call_id": f"case-groups-{_safe_id(chapter_id)}-batch-{batch_index:03d}-of-{len(route_batches):03d}",
                        "topic_id": self.config.topic_id,
                        "research_question": topic,
                        "chapter_id": chapter_id,
                        "unit_catalog": batch_unit_rows,
                        "source_routing": route_batch,
                        "source_routing_total": len(relevant_routes),
                        "source_routing_batch_index": batch_index,
                        "source_routing_batch_count": len(route_batches),
                        "review_sources_in_unit_catalog": len(set(re.findall(r"\bP\d{4,}\b", json.dumps(case_catalog, ensure_ascii=False)))),
                        "pool_sources": len(pool_rows),
                        "breadth_rule": {
                            "goal": "整篇综述对主题、背景、发展与代表案例的充分覆盖",
                            "basis": "当前材料池规模与各单元实际材料",
                            "not_a_quota": "不为数量塞入无关文献，也不把只用少数核心论文当统一规则",
                        },
                        "output_contract": {
                            "chapter_id": chapter_id,
                            "bounded_unit_count": len(unit_rows),
                            "bounded_route_count": len(route_batch),
                            "total_relevant_route_count": len(relevant_routes),
                            "batch_index": batch_index,
                            "batch_count": len(route_batches),
                            "one_addition_per_relevant_unit": True,
                        },
                    }
                    # Selection support: the real material of exactly this
                    # batch's routed candidates, so the case model judges from
                    # content instead of inventing experiments for handles.
                    if batch_material_rows:
                        payload["source_materials"] = batch_material_rows
                    if self.config.planning_revision_enabled:
                        payload["planning_revision_mode"] = True
                    input_contract = self._cache_contract("case_groups", payload)
                    cached: Mapping[str, Any] | None = None
                    if resume and cache_path.is_file():
                        try:
                            candidate = _read_json(cache_path)
                            if (
                                isinstance(candidate, Mapping)
                                and candidate.get("status") == "complete"
                                and _text(candidate.get("chapter_id")) == chapter_id
                                and int(candidate.get("batch_index") or 0) == batch_index
                                and list(candidate.get("route_handles") or []) == batch_handles
                                and list(candidate.get("unit_source_signature") or []) == unit_source_signature
                                and _text(candidate.get("input_contract")) == input_contract
                                and _text(candidate.get("prompt_contract")) == CASE_GROUPS_PROMPT_CONTRACT
                            ):
                                cached = candidate
                            elif (
                                isinstance(candidate, Mapping)
                                and candidate.get("status") == "failed"
                                and _text(candidate.get("error")) == "SupervisionError"
                                and _text(candidate.get("chapter_id")) == chapter_id
                                and int(candidate.get("batch_index") or 0) == batch_index
                                and int(candidate.get("batch_count") or 0) == len(route_batches)
                                and list(candidate.get("route_handles") or []) == batch_handles
                                and list(candidate.get("unit_source_signature") or []) == unit_source_signature
                                and _text(candidate.get("input_contract")) == input_contract
                                and _text(candidate.get("prompt_contract")) == CASE_GROUPS_PROMPT_CONTRACT
                            ):
                                # A supervisor-rejected paid response is a
                                # durable partial boundary on resume. Keep its
                                # failure and raw gate evidence intact; an
                                # explicit fresh run may still retry it, but an
                                # ordinary cache resume must not repurchase the
                                # same rejected scientific batch.
                                chapter_errors.append("SupervisionError")
                                continue
                        except (ProgressivePlanError, TypeError, ValueError):
                            cached = None
                    if cached is not None:
                        additions = [
                            dict(item) for item in cached.get("additions") or []
                            if isinstance(item, Mapping) and _text(item.get("unit_key")).startswith(chapter_id + ":")
                        ]
                        chapter_additions.extend(additions)
                        chapter_telemetry.append(dict(cached.get("telemetry") or {}))
                        update_unit_catalog(additions)
                        merge_additions(additions)
                        continue

                    try:
                        response_record = _call_record(self.planner, "case_groups", payload)
                        response = _stage_response(response_record)
                        additions = [
                            dict(item) for item in response.get("additions") or []
                            if isinstance(item, Mapping) and _text(item.get("unit_key")).startswith(chapter_id + ":")
                        ]
                        _atomic_json(cache_path, {
                            "status": "complete",
                            "chapter_id": chapter_id,
                            "batch_index": batch_index,
                            "batch_count": len(route_batches),
                            "route_handles": batch_handles,
                            "unit_source_signature": unit_source_signature,
                            "material_signature": material_signature,
                            "task_signature": task_signature,
                            "prompt_contract": CASE_GROUPS_PROMPT_CONTRACT,
                            "input_contract": input_contract,
                            "additions": additions,
                            "telemetry": response_record.get("telemetry") or {},
                        })
                        chapter_additions.extend(additions)
                        chapter_telemetry.append(response_record.get("telemetry") or {})
                        update_unit_catalog(additions)
                        merge_additions(additions)
                    except Exception as exc:
                        error = type(exc).__name__
                        chapter_errors.append(error)
                        _atomic_json(cache_path, {
                            "status": "failed",
                            "chapter_id": chapter_id,
                            "batch_index": batch_index,
                            "batch_count": len(route_batches),
                            "route_handles": batch_handles,
                            "unit_source_signature": unit_source_signature,
                            "material_signature": material_signature,
                            "task_signature": task_signature,
                            "prompt_contract": CASE_GROUPS_PROMPT_CONTRACT,
                            "input_contract": input_contract,
                            "error": error,
                        })
                result = {
                    "chapter_id": chapter_id,
                    "additions": chapter_additions,
                    "route_count": len(relevant_routes),
                    "route_batches": len(route_batches),
                    "processed_route_handles": route_handles,
                    "telemetry": chapter_telemetry[0] if len(chapter_telemetry) == 1 else chapter_telemetry,
                }
                if chapter_errors:
                    result["errors"] = chapter_errors
                    result["error"] = chapter_errors[0]
                chapter_results.append(result)
            return {
                "additions": all_additions,
                "chapter_results": chapter_results,
                "bounded_per_chapter": True,
                "status": "partial" if any(item.get("error") for item in chapter_results) else "complete",
            }

        case_record = self._stage(
            # Batch caches inside run_case_groups decide which successful calls
            # can be reused.  The stage wrapper must execute the collector on
            # resume so failed batches get retried without repeating successes.
            "case_groups", run_case_groups, resume=False, state=state,
            cache_inputs={
                "unit_catalog": case_catalog,
                "chapter_ids": chapter_ids,
                "source_routing": [
                    {
                        key: route.get(key)
                        for key in ("source_handle", "chapter_ids", "specific_usable_material", "interpretation_limits")
                        if key in route
                    }
                    for route in routing["source_routes"]
                    if isinstance(route, Mapping) and _text(route.get("source_handle"))
                ],
            },
        )
        baseline_detail_records = detail_records
        detail_records = _attach_case_groups(
            detail_records, _stage_response(case_record),
            planning_revision=self.config.planning_revision_enabled,
            body_case_additions=self.config.planning_revision_enabled,
            candidate_rows=pool_rows,
            read_materials=case_read_materials,
        )
        plan_output = self._assemble_final(
            topic=topic,
            plan=plan,
            pool_rows=pool_rows,
            provisional=provisional,
            level1_outline=level1_outline,
            harmonized=harmonized,
            chapters=chapters,
            chapter_records=detail_records,
            level1_tools=level1_tool_result,
            level2_tools=level2_tool_result,
            improvement=improvement,
            chapter_tools=chapter_tool_result,
        )
        plan_output["case_enrichment"] = _stage_response(case_record)
        if plan_output["case_enrichment"].get("status") in {"partial", "not_run_budget"}:
            plan_output["status"] = "initial_draft"
        self._write_final_outputs(plan_output)
        state.update({"status": plan_output["status"], "current_stage": "", "output": str(root / "DETAILED_REVIEW_PLAN.json"), "completed_chapters": len(detail_records)})
        _atomic_json(state_path, state)
        return plan_output

    @staticmethod
    def _compact_tool_feedback(value: Mapping[str, Any]) -> dict[str, Any]:
        def compact(result: Any) -> Any:
            if not isinstance(result, Mapping):
                return result
            keys = (
                "status", "error", "reason", "phase", "gap_id", "gap_question", "substantive_gap_status",
                "fulfillment_judgment", "source_units", "citation_anchors", "materials", "papers",
                 "consumed_paper_ids", "reused_prior_tasks", "deferred_tasks", "requested_unique_papers",
                 "selected_unique_papers", "shared_budget_remaining", "results", "output_dir", "outcome",
                 "local_triage", "retrieval_loop", "owner_content", "tool_materials_by_chapter",
                 "chapter_ids", "question", "usable_content", "useful_material", "auxiliary_material",
                 "remaining_gap", "still_missing", "limitations", "outline_action", "derived_pool_path",
                 "execution_status", "incomplete_source_units", "unprocessed_selected_candidates", "replayed_saved_attempt",
            )
            out = {key: result[key] for key in keys if key in result}
            if isinstance(result.get("materials"), list):
                out["materials"] = [_compact_reading_material(row) for row in result["materials"]]
                # Per-paper results repeat the same complete reading artifacts.
                out["results"] = [{key: row[key] for key in ("paper_id", "status", "reason", "error") if key in row}
                                  for row in result.get("results") or [] if isinstance(row, Mapping)]
            elif isinstance(result.get("results"), list):
                out["results"] = [compact(row) for row in result["results"]]
            if isinstance(result.get("source_units"), list):
                out["source_units"] = [{key: row[key] for key in ("source_unit_id", "record_identity", "material_depth", "status", "completion_status", "fulfillment_judgment")
                                        if key in row and (key not in {"source_unit_id", "completion_status"} or row.get("completion_status"))}
                                       for row in result["source_units"] if isinstance(row, Mapping)]
            return out
        output: dict[str, Any] = {}
        for key in ("supplement_results", "directed_results"):
            raw = value.get(key)
            if isinstance(raw, list):
                output[key] = [compact(item) for item in raw]
        if "phase" in value:
            output["phase"] = value["phase"]
        if "consumed_paper_ids" in value:
            output["consumed_paper_ids"] = list(value.get("consumed_paper_ids") or [])
        if "status" in value:
            output["status"] = value["status"]
        # Local-only answers do not occur in either provider-result array.
        # Reuse the source-bound writer projection, not the lookup passages,
        # complete pool, or attempt journal, for the next outline consumer.
        materials = value.get("tool_materials_by_chapter")
        if isinstance(materials, Mapping):
            output["tool_materials_by_chapter"] = {
                str(chapter_id): [_tool_material_for_prompt(row) for row in rows if isinstance(row, Mapping)]
                for chapter_id, rows in materials.items() if isinstance(rows, (list, tuple))
            }
        loop = value.get("retrieval_loop")
        if isinstance(loop, Mapping):
            output["retrieval_loop"] = {"needs": [
                {key: row[key] for key in ("need_id", "status", "action", "still_missing") if key in row}
                for row in loop.get("needs") or [] if isinstance(row, Mapping)
            ]}
        for key in ("level1", "level2", "chapters", "chapter_tools"):
            if isinstance(value.get(key), Mapping):
                output[key] = ProgressiveReviewPlanner._compact_tool_feedback(value[key])
        return output

    def _post_case_review(
        self,
        *,
        root: Path,
        topic: str,
        harmonized: Mapping[str, Any],
        level1_outline: Mapping[str, Any],
        detail_records: Sequence[Mapping[str, Any]],
        baseline_detail_records: Sequence[Mapping[str, Any]] | None = None,
        case_record: Mapping[str, Any],
        level1_tool_result: Mapping[str, Any],
        level2_tool_result: Mapping[str, Any],
        chapter_tool_result: Mapping[str, Any],
        editorial_feedback: Mapping[str, Any],
        original_plan: Mapping[str, Any] | None = None,
        material_theme_inventory: Sequence[Mapping[str, Any]] | Sequence[str] = (),
        pool_rows: Sequence[Mapping[str, Any]] = (),
        resume: bool,
        state: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], dict[str, Any], list[dict[str, Any]]]:
        """Run the opt-in global/revision pass before case enrichment.

        The ordinary mode keeps its historical order.  This narrow path gives
        late material to the same whole-plan and chapter-owner roles before
        case enrichment, then returns updated plans for final arrangement; it
        does not create a second planner or a writer-side scientific authority.
        """

        case_response = _stage_response(case_record)
        # Refresh authoritative local cards before case work.  The case model
        # contributes pointers and uses; it cannot author or overwrite A/B.
        detail_records = _refresh_local_material_snapshots(detail_records)
        for record in detail_records:
            _refresh_owner_packet_materials(
                record, pool_rows=pool_rows, deep_material_by_paper=self._read_materials,
            )
        by_chapter_material = _chapter_material_changes(detail_records, baseline_detail_records, case_response)

        whole_review_chapters: list[dict[str, Any]] = []
        for row in detail_records:
            chapter = row.get("chapter") if isinstance(row.get("chapter"), Mapping) else {}
            chapter_id = _text(chapter.get("chapter_id"))
            whole_review_chapters.append({
                "chapter_id": chapter_id,
                "title": _text(chapter.get("title")),
                "scope": chapter.get("scope"),
                "chapter_plan": row.get("chapter_plan"),
                "source_materials": _chapter_review_source_materials(row),
                "tool_materials": [
                    _tool_material_for_prompt(item)
                    for item in self.tool_materials_by_chapter.get(chapter_id, [])
                    if isinstance(item, Mapping)
                ],
                "late_material_changes": by_chapter_material.get(chapter_id, []),
            })
        whole_inputs = {
            "chapters": whole_review_chapters,
            "original_plan": _compact_original_plan(original_plan or {}),
            **_review_guidance(level1_outline, harmonized),
            "material_theme_inventory": [
                dict(item) if isinstance(item, Mapping) else _text(item)
                for item in (material_theme_inventory or ())
            ],
            "useful_unassigned_navigation": [
                {
                    key: item.get(key)
                    for key in ("source_handle", "paper_id", "title", "material_depth", "assignment", "material_available", "retrieval")
                    if key in item
                }
                for row in detail_records
                for item in ((row.get("candidate_navigation") or {}).get("candidates") or ())
                if isinstance(item, Mapping) and not bool((item.get("assignment") or {}).get("selected_in_chapter"))
            ],
            # Same paper serving several chapters is legitimate when the uses
            # differ; the coordinator sees the actual overlap and judges by
            # role instead of mechanically de-duplicating citations.
            "cross_chapter_source_uses": _cross_chapter_source_uses(detail_records),
            "tool_results_summary": self._compact_tool_feedback({"level1": level1_tool_result, "level2": level2_tool_result, "chapters": chapter_tool_result}),
            "tool_feedback_scope": {
                "unanswered_need_means": "当前池未取得该内容，仅约束受影响章节本次可写结论；不构成领域缺失或不存在更优路线的证据",
            },
            "editorial_feedback": editorial_feedback,
            "citation_rules": dict(CURRENT_CITATION_RULES),
            "late_material_changes": by_chapter_material,
            "planning_revision_mode": True,
        }
        whole_record = self._stage(
            "whole_plan_improvement",
            lambda: _call_record(self.planner, "whole_plan_improvement", {
                "topic_id": self.config.topic_id,
                "research_question": topic,
                "shared_outline": harmonized.get("shared_outline") or level1_outline.get("shared_outline") or {},
                **whole_inputs,
                "do_not_invent_evidence": True,
                "required_behavior": {
                    "review_late_material_content": True,
                    "ordinary_or_supplement_label_does_not_skip_review": True,
                    "return_only_bounded_cross_chapter_changes": True,
                },
            }),
            resume=resume,
            state=state,
            cache_inputs=whole_inputs,
        )
        improvement = _stage_response(whole_record)
        improvement = _route_coordinator_adjustments(
            improvement,
            [_text((row.get("chapter") or {}).get("chapter_id")) for row in detail_records],
        )
        improvement["late_material_changes"] = by_chapter_material
        improvement["material_theme_inventory"] = whole_inputs["material_theme_inventory"]
        # In the opt-in path the whole-plan response is feedback for the
        # chapter owner.  Keeping its scalar suggestions in ``improvement``
        # is useful for the audit packet, but applying them before the owner
        # returns a complete plan would let a failed/no-change owner call
        # silently rewrite the authoritative chapter.
        global_feedback_entries = self._improvement_entries(improvement)
        if global_feedback_entries:
            improvement["owner_revision_feedback"] = [dict(item) for item in global_feedback_entries]
        editorial_entries = self._editorial_feedback_entries(editorial_feedback)
        # Pending case suggestions are a new use of a paper for this chapter,
        # even when the underlying A/B material is unchanged; the owner must
        # judge the proposal against the real content.
        case_suggestions_by_chapter: dict[str, list[dict[str, Any]]] = {}
        for record in detail_records:
            chapter = record.get("chapter") if isinstance(record.get("chapter"), Mapping) else {}
            chapter_id = _text(chapter.get("chapter_id"))
            if not chapter_id:
                continue
            for index, unit in enumerate(_chapter_units(record.get("chapter_plan") or {})):
                if not isinstance(unit, Mapping):
                    continue
                pending = [dict(item) for item in (unit.get("case_suggestions") or [])
                           if isinstance(item, Mapping)]
                if pending:
                    case_suggestions_by_chapter.setdefault(chapter_id, []).append({
                        "unit_key": f"{chapter_id}:{index + 1}",
                        "unit_point": _text(unit.get("substantive_point") or unit.get("point")),
                        "studies": pending,
                    })
        affected_ids = list(dict.fromkeys([
            *self._affected_chapter_ids(improvement),
            *by_chapter_material,
            *case_suggestions_by_chapter,
            *[_text(item.get("chapter_id")) for item in editorial_entries if _text(item.get("chapter_id"))],
        ]))
        # In the opt-in path every affected chapter is returned to its owner.
        # A short scalar replacement is still a scientific change when it
        # touches thesis/scope; late material is never bypassed by a label.
        revision_ids = affected_ids
        reviewed_chapter_ids: set[str] = set()

        if revision_ids:
            detail_by_id = {
                _text((row.get("chapter") or {}).get("chapter_id")): row
                for row in detail_records
                if isinstance(row, Mapping) and isinstance(row.get("chapter"), Mapping)
            }
            revision_root = root / "stages" / "affected_chapter_revision"
            revision_root.mkdir(parents=True, exist_ok=True)
            state.update({"status": "in_progress", "current_stage": "affected_chapter_revision"})
            _atomic_json(root / "RUN_STATE.json", state)
            feedback_by_chapter: dict[str, list[dict[str, Any]]] = {}
            for item in self._improvement_entries(improvement):
                chapter_id = _text(item.get("chapter_id") or item.get("id"))
                if chapter_id:
                    feedback_by_chapter.setdefault(chapter_id, []).append(dict(item))
            for item in editorial_entries:
                chapter_id = _text(item.get("chapter_id"))
                if chapter_id:
                    feedback_by_chapter.setdefault(chapter_id, []).append(dict(item))
            review_chapter_by_id = {
                _text(item.get("chapter_id")): item
                for item in whole_review_chapters
                if _text(item.get("chapter_id"))
            }
            owner_source_materials_by_chapter: dict[str, list[dict[str, Any]]] = {}
            owner_material_resolution_by_chapter: dict[str, dict[str, Any]] = {}
            for chapter_id in revision_ids:
                record = detail_by_id.get(chapter_id) or {}
                owner_sources, resolution = _resolve_owner_source_materials(
                    source_materials=record.get("source_materials") or [],
                    chapter_plan=record.get("chapter_plan") if isinstance(record.get("chapter_plan"), Mapping) else {},
                    chapter_feedback=[
                        *(feedback_by_chapter.get(chapter_id) or []),
                        *(case_suggestions_by_chapter.get(chapter_id) or []),
                    ],
                    candidate_navigation=record.get("candidate_navigation") if isinstance(record.get("candidate_navigation"), Mapping) else {},
                    candidate_materials=record.get("candidate_materials") or [],
                    pool_rows=pool_rows,
                    deep_material_by_paper=self._read_materials,
                )
                owner_source_materials_by_chapter[chapter_id] = owner_sources
                owner_material_resolution_by_chapter[chapter_id] = resolution
                # Keep the resolved material in the authoritative in-memory
                # packet so a successful owner revision reaches downstream
                # arrangement/writing inputs.
                record["source_materials"] = owner_sources
            revision_inputs = {
                chapter_id: {
                    "topic_id": self.config.topic_id,
                    "research_question": topic,
                    "planning_revision_mode": True,
                    **_review_guidance(level1_outline, harmonized, improvement),
                    "call_id": f"affected-chapter-revision-{_safe_id(chapter_id)}",
                    "chapter_id": chapter_id,
                    "chapter": (detail_by_id.get(chapter_id) or {}).get("chapter") or {},
                    "chapter_plan": _seed_owner_unit_ids(
                        (detail_by_id.get(chapter_id) or {}).get("chapter_plan") or {}, {}
                    )[0],
                    "chapter_feedback": feedback_by_chapter.get(chapter_id) or [],
                    "editorial_feedback_for_chapter": [
                        dict(item) for item in editorial_entries
                        if _text(item.get("chapter_id")) == chapter_id
                    ],
                    # Case-layer selection proposals: uses the owner should
                    # adopt as concrete cases from the real material, or
                    # reject.  A proposal is never the paper's own finding.
                    "case_suggestions": case_suggestions_by_chapter.get(chapter_id) or [],
                    # The owner reviews the plan against the material it must
                    # correct, including compacted paid deep reads; the
                    # whole-plan coordinator keeps its compact shape.
                    "source_materials": _chapter_review_source_materials(
                        {"chapter_plan": {
                            "plan": (detail_by_id.get(chapter_id) or {}).get("chapter_plan") or {},
                            "selected_feedback": feedback_by_chapter.get(chapter_id) or [],
                            "case_suggestions": case_suggestions_by_chapter.get(chapter_id) or [],
                         }, "source_materials": owner_source_materials_by_chapter.get(chapter_id) or []},
                        include_deep_read=True),
                    "owner_material_resolution": {},
                    "late_material_changes": by_chapter_material.get(chapter_id, []),
                    "tool_materials": (review_chapter_by_id.get(chapter_id) or {}).get("tool_materials") or [],
                    "candidate_navigation": (detail_by_id.get(chapter_id) or {}).get("candidate_navigation") or {},
                    "candidate_materials": (detail_by_id.get(chapter_id) or {}).get("candidate_materials") or [],
                    "unit_identity_contract": {
                        "existing_unit_ids": _seed_owner_unit_ids(
                            (detail_by_id.get(chapter_id) or {}).get("chapter_plan") or {}, {}
                        )[1],
                        "new_unit_requires_explicit_unit_id": True,
                        "split_or_merge_requires_unit_id_remap": True,
                        "unit_id_remap_shape": "{new_unit_id: [old_unit_id, ...]}",
                    },
                    "required_behavior": {
                        "return_complete_updated_plan": True,
                        "review_original_and_incremental_material_together": True,
                        "preserve_source_handles_and_limits": True,
                        "allow_no_material_change": True,
                        "do_not_add_evidence": True,
                    },
                }
                for chapter_id in revision_ids
                if chapter_id in detail_by_id
            }
            # Keep the pool-backed preprojection for audit, but never send it
            # as owner metadata: it can mention identity-only pool rows that
            # were omitted from the final projected source channels.
            _atomic_json(revision_root / "owner_material_resolution_preprojection.json", {
                "schema": "optomind.owner_material_resolution_preprojection.v1",
                "chapters": owner_material_resolution_by_chapter,
            })
            for payload in revision_inputs.values():
                payload["owner_material_resolution"] = _owner_projected_material_resolution(payload)


            def revise_one(item: tuple[int, tuple[str, Mapping[str, Any]]]) -> tuple[int, dict[str, Any]]:
                index, (chapter_id, revision_payload) = item
                cache_path = revision_root / f"{_safe_id(chapter_id)}.json"
                success_path = revision_root / "successful" / cache_path.name
                projection = _owner_cache_projection(revision_payload)
                owner_contract = self._cache_contract("affected_chapter_revision", projection)
                compatible_success = None
                for path in (cache_path, success_path):
                    cached = _owner_success_record(path)
                    if (cached is None or _text(cached.get("chapter_id")) != chapter_id
                            or cached.get("owner_cache_contract") != owner_contract
                            or _owner_cache_projection(cached["cache_inputs"]) != projection):
                        continue
                    cached_materials, _ = _close_owner_response_materials(revision_payload, {"updated_plan": cached["updated_plan"]})
                    status, _, _, errors = _classify_owner_response(
                        revision_payload.get("chapter_plan") or {},
                        {"status": cached["owner_status"], "updated_plan": cached["updated_plan"],
                         "unit_id_remap": cached.get("unit_id_remap") or {}},
                        cached_materials, expected_chapter_id=chapter_id,
                    )
                    if status in {"updated", "no_change"} and not errors:
                        compatible_success = {**cached, "source_materials": cached_materials}
                        # Preserve this validated success separately before a
                        # later attempt can replace the latest-attempt record.
                        if path == cache_path:
                            _atomic_json(success_path, cached)
                        elif cache_path.is_file():
                            try:
                                latest_attempt = _read_json(cache_path)
                            except ProgressivePlanError:
                                latest_attempt = {}
                            if (isinstance(latest_attempt, Mapping)
                                    and latest_attempt.get("status") in {"failed", "partial"}
                                    and _owner_cache_projection(latest_attempt.get("cache_inputs")) == projection):
                                compatible_success["retained_compatible_success"] = True
                                compatible_success["latest_attempt_status"] = latest_attempt["status"]
                                compatible_success["latest_attempt_error"] = latest_attempt.get("error") or latest_attempt.get("structural_errors")
                        break
                if resume and compatible_success is not None:
                    return index, compatible_success

                def classify_record(record: Mapping[str, Any]) -> dict[str, Any]:
                    response = _stage_response(record)
                    adopted_materials, adoption_resolution = _close_owner_response_materials(revision_payload, response)
                    owner_status, updated_plan, unit_id_remap, structural_errors = _classify_owner_response(
                        revision_payload.get("chapter_plan") or {},
                        response,
                        adopted_materials,
                        expected_chapter_id=chapter_id,
                    )
                    return {
                        "chapter_id": chapter_id,
                        "status": "complete" if owner_status in {"updated", "no_change"} else "partial",
                        "owner_status": owner_status,
                        "source_materials": adopted_materials if owner_status in {"updated", "no_change"} else [],
                        "adoption_material_resolution": adoption_resolution,
                        "response": response,
                        "updated_plan": updated_plan,
                        "unit_id_remap": unit_id_remap,
                        "structural_errors": structural_errors,
                        "telemetry": record.get("telemetry") or {},
                        **({"candidate_import": dict(record["candidate_import"])}
                           if isinstance(record.get("candidate_import"), Mapping) else {}),
                        "cache_inputs": dict(revision_payload),
                    }

                # A paid, returned JSON with this exact original contract is
                # already an answer. Reuse it before buying any new base call.
                # Repair provenance stays outside the original cache contract.
                repair_root = revision_root / "contract_repairs" / _safe_id(chapter_id) / owner_contract
                first_path = repair_root / "first_attempt.json"
                existing_claim = next((path for path in [repair_root / "request.json", *sorted((repair_root / "v2").glob("*/request.json"))]
                                       if path.is_file()), None)
                saved = None
                for prior_path in (first_path, cache_path):
                    if not prior_path.is_file():
                        continue
                    try:
                        prior = _read_json(prior_path)
                    except ProgressivePlanError:
                        if prior_path == first_path:
                            break
                        prior = {}
                    if (isinstance(prior, Mapping) and prior.get("status") == "partial"
                            and prior.get("chapter_id") == chapter_id
                            and prior.get("owner_cache_contract") == owner_contract
                            and _owner_cache_projection(prior.get("cache_inputs")) == projection
                            and isinstance(prior.get("response"), Mapping)):
                        saved = classify_record(prior)
                        break
                    if prior_path == first_path:
                        break
                if ((saved is None and first_path.is_file())
                        or (existing_claim is not None and (saved is None or not first_path.is_file()))):
                    # Never repurchase a base answer to replace missing or
                    # unreadable provenance for an already claimed repair.
                    saved = {"chapter_id": chapter_id, "status": "partial", "owner_status": "unresolved",
                             "cache_inputs": dict(revision_payload),
                             "structural_errors": ["owner_contract_repair_original_response_unavailable"],
                             "contract_repair": {"status": "in_flight_or_unknown",
                                                 "request_path": str(existing_claim or repair_root / "request.json")}}
                try:
                    if saved is None:
                        imported = _saved_owner_candidate(
                            self.config.owner_candidates_from, revision_payload,
                            chapter_id=chapter_id, planner=self.planner,
                        )
                        if imported is not None:
                            saved = classify_record(imported)
                            import_meta = dict(imported.get("candidate_import") or {})
                            receipt_path = revision_root / "candidate_imports" / (
                                _safe_id(chapter_id) + ".json")
                            _atomic_json(receipt_path, {
                                "schema": "optomind.owner_candidate_import_receipt.v1",
                                "chapter_id": chapter_id,
                                "status": "rejected_candidate",
                                "quality_acceptance": False,
                                "physical_calls": 0,
                                "candidate_import": import_meta,
                                "structural_errors": list(saved.get("structural_errors") or []),
                            })
                            saved["candidate_import"] = {
                                **import_meta, "receipt_path": str(receipt_path),
                            }
                            # A clean imported answer is still only a rejected
                            # candidate.  Preserve it for review; do not turn
                            # the explicit import into quality acceptance.
                            if not saved.get("structural_errors"):
                                saved.update(
                                    status="partial", owner_status="unresolved",
                                    source_materials=[],
                                    structural_errors=["owner_candidate_import_requires_review"],
                                )
                        else:
                            saved = classify_record(_call_record(
                                self.planner, "affected_chapter_revision", revision_payload))
                except Exception as exc:
                    saved = {
                        "chapter_id": chapter_id,
                        "status": "failed",
                        "owner_status": "unresolved",
                        "error": type(exc).__name__,
                        "error_detail": str(exc)[:1000],
                        "cache_inputs": dict(revision_payload),
                    }

                # Only repair a complete returned JSON rejected by the output,
                # ID or supplied-source contract. Provider errors and explicit
                # unresolved/partial answers are not a request to try again.
                errors = saved.get("structural_errors") or []
                repairable = saved.get("status") == "partial" and errors and all(
                    error in {
                        "owner_response_missing_complete_plan", "owner_response_chapter_mismatch",
                        "updated_plan_duplicate_unit_ids",
                        "structural_unit_change_requires_explicit_unit_ids_and_remap",
                        "structural_unit_change_old_units_missing_stable_ids",
                        "unit_id_remap_references_unknown_unit", "unit_id_remap_missing_new_unit",
                        "unit_id_remap_missing_previous_unit",
                    } or error.startswith("updated_unit_sources_unavailable:") for error in errors
                )
                if repairable:
                    repair_root.mkdir(parents=True, exist_ok=True)
                    # Shared immutable base evidence predates all repair versions.
                    if not first_path.is_file():
                        _atomic_json(first_path, {**saved, "owner_cache_contract": owner_contract,
                                                 "cache_projection": projection})
                    first_attempt = _read_json(first_path)
                    legacy_request = repair_root / "request.json"
                    legacy_result = repair_root / "result.json"
                    previous_repair = None
                    diagnostics = list(first_attempt.get("structural_errors") or [])
                    allow_v2 = not legacy_request.is_file()
                    legacy_meta = {"version": 1, "status": "in_flight_or_unknown",
                                   "owner_cache_contract": owner_contract,
                                   "first_attempt_path": str(first_path), "request_path": str(legacy_request),
                                   "result_path": str(legacy_result)}
                    if legacy_result.is_file():
                        try:
                            legacy_record = _read_json(legacy_result)
                            if not isinstance(legacy_record, Mapping) or not isinstance(legacy_record.get("response"), Mapping):
                                raise ProgressivePlanError("owner_contract_repair_invalid_saved_record")
                            legacy_saved = classify_record(legacy_record)
                            saved = legacy_saved
                            legacy_meta["status"] = saved["status"]
                            # A completed, rejected structural answer is new
                            # evidence for v2; an unknown charge is never retried.
                            allow_v2 = saved["status"] == "partial" and all(
                                not error.startswith("owner_response_status:")
                                for error in saved.get("structural_errors") or []
                            )
                            previous_repair = legacy_record["response"]
                            diagnostics.extend(saved.get("structural_errors") or [])
                        except (ProgressivePlanError, TypeError, ValueError, KeyError) as exc:
                            allow_v2 = False
                            legacy_meta.update(status="invalid_saved_result", error=type(exc).__name__)
                    if not allow_v2:
                        saved["contract_repair"] = legacy_meta
                    else:
                        repair_payload = _owner_contract_repair_payload(
                            revision_payload, first_attempt["response"], list(dict.fromkeys(diagnostics)), previous_repair)
                        # Derive a unique call identity first, then fingerprint
                        # its final messages and effective model/capacity using
                        # the existing compatibility projection. No hash cycle.
                        repair_payload["call_id"] = "owner-contract-repair-v2"
                        identity = self._cache_contract("affected_chapter_revision", repair_payload)
                        repair_payload["call_id"] = f"owner-repair-v2-{_safe_id(chapter_id)[:12]}-{identity[:40]}"
                        repair_contract = self._cache_contract("affected_chapter_revision", repair_payload)
                        version_root = repair_root / "v2" / repair_contract
                        version_root.mkdir(parents=True, exist_ok=True)
                        claim_path = version_root / "request.json"
                        result_path = version_root / "result.json"
                        failure_path = version_root / "failure.json"
                        repair_meta = {"version": 2, "owner_cache_contract": owner_contract,
                                       "repair_cache_contract": repair_contract,
                                       "first_attempt_path": str(first_path), "request_path": str(claim_path),
                                       "result_path": str(result_path), "failure_path": str(failure_path),
                                       "call_id": repair_payload["call_id"]}
                        if previous_repair is not None:
                            repair_meta["previous_repair"] = legacy_meta
                        claimed = False
                        try:
                            # The old version's claim is never changed. Each
                            # compatible v2 request also has one durable claim.
                            with claim_path.open("x", encoding="utf-8") as stream:
                                json.dump({**repair_meta, "status": "in_flight_or_unknown",
                                           "payload": repair_payload}, stream, ensure_ascii=False,
                                          indent=2, default=_json_default)
                                stream.flush()
                                os.fsync(stream.fileno())
                            claimed = True
                        except FileExistsError:
                            pass
                        if claimed:
                            try:
                                repair_record = _call_record(self.planner, "affected_chapter_revision", repair_payload)
                                _atomic_json(result_path, repair_record)
                            except Exception as exc:
                                _atomic_json(failure_path, {**repair_meta, "status": "failed_or_unknown",
                                    "error": type(exc).__name__, "error_detail": str(exc)[:1000]})
                        repair_meta["status"] = "in_flight_or_unknown"
                        if result_path.is_file():
                            try:
                                repair_record = _read_json(result_path)
                                if not isinstance(repair_record, Mapping) or not isinstance(repair_record.get("response"), Mapping):
                                    raise ProgressivePlanError("owner_contract_repair_invalid_saved_record")
                                saved = classify_record(repair_record)
                                old_units = (revision_payload.get("chapter_plan") or {}).get("units") or []
                                old_ids = [_text(unit.get("unit_id") or unit.get("id"))
                                           for unit in old_units if isinstance(unit, Mapping)]
                                if saved["status"] == "complete":
                                    content_error = _chapter_details_record_error({
                                        "response": {"chapter_plan": saved["updated_plan"]},
                                        "telemetry": repair_record.get("telemetry") or {},
                                    })
                                    if saved["updated_plan"] == repair_payload["contract_repair"]["output_schema"]["chapter_updates"][0]["updated_plan"]:
                                        content_error = "returned_type_schema"
                                    if any(old_id not in set(old_ids) for old_refs in (saved.get("unit_id_remap") or {}).values()
                                           for old_id in old_refs):
                                        content_error = "unknown_old_unit_identity"
                                    if content_error:
                                        saved.update(status="partial", owner_status="unresolved", updated_plan=None,
                                                     source_materials=[], structural_errors=["owner_contract_repair:" + content_error])
                                repair_meta["status"] = saved["status"]
                            except (ProgressivePlanError, TypeError, ValueError, KeyError) as exc:
                                repair_meta.update(status="invalid_saved_result", error=type(exc).__name__)
                        elif failure_path.is_file():
                            repair_meta["status"] = "failed_or_unknown"
                        saved["contract_repair"] = repair_meta
                saved["cache_projection"] = projection
                saved["cache_signature"] = _material_content_signature(projection)
                saved["owner_cache_contract"] = owner_contract
                if cache_path.is_file():
                    try:
                        previous_attempt = _read_json(cache_path)
                    except ProgressivePlanError:
                        previous_attempt = None
                    if isinstance(previous_attempt, Mapping):
                        # Keep prior attempts, including legacy successes whose
                        # prompt/model provenance cannot justify implicit reuse.
                        history_path = revision_root / "history" / _safe_id(chapter_id) / (
                            _material_content_signature(previous_attempt) + ".json")
                        _atomic_json(history_path, previous_attempt)
                        if _owner_success_record(cache_path) is not None and not success_path.is_file():
                            _atomic_json(success_path, previous_attempt)
                _atomic_json(cache_path, saved)
                if saved.get("status") == "complete":
                    _atomic_json(success_path, saved)
                elif compatible_success is not None:
                    retained = dict(compatible_success)
                    retained["retained_compatible_success"] = True
                    retained["latest_attempt_status"] = saved.get("status")
                    retained["latest_attempt_error"] = saved.get("error") or saved.get("structural_errors")
                    return index, retained
                return index, saved

            revision_items = list(revision_inputs.items())
            indexed: dict[int, dict[str, Any]] = {}
            with ThreadPoolExecutor(max_workers=max(1, self.config.chapter_workers)) as executor:
                futures = [executor.submit(revise_one, (index, item)) for index, item in enumerate(revision_items)]
                for future in as_completed(futures):
                    index, result = future.result()
                    indexed[index] = result
            revision_records = [indexed[index] for index in range(len(revision_items))]
            reviewed_chapter_ids.update(
                str(item.get("chapter_id"))
                for item in revision_records
                if item.get("status") == "complete"
            )
            for owner_record in revision_records:
                if owner_record.get("status") == "complete" and owner_record.get("source_materials") is not None:
                    packet = detail_by_id.get(_text(owner_record.get("chapter_id")))
                    if packet is not None:
                        packet["source_materials"] = owner_record["source_materials"]
                        identity_map = dict(packet.get("source_identity_map") or {})
                        for material in packet["source_materials"]:
                            if material.get("source_handle"):
                                identity_map[material["source_handle"]] = {
                                    **identity_map.get(material["source_handle"], {}),
                                    **{k: material.get(k) for k in ("paper_id", "title", "doi", "year") if material.get(k)},
                                }
                        packet["source_identity_map"] = identity_map
            revision_entries = [
                {"chapter_id": record.get("chapter_id"), "updated_plan": record["updated_plan"],
                 "unit_id_remap": record.get("unit_id_remap") or {}, "_complete_chapter_revision": True}
                for record in revision_records
                if record.get("status") == "complete" and isinstance(record.get("updated_plan"), Mapping)
            ]
            revision_response = {"chapter_updates": revision_entries, "chapter_revision_results": revision_records}
            _atomic_json(root / "stages" / "affected_chapter_revision.json", {
                "response": revision_response, "chapter_ids": revision_ids, "cache_inputs": revision_inputs,
            })
            improvement["chapter_updates"] = [dict(item) for item in revision_entries]
            improvement["chapter_revision_results"] = [dict(item) for item in revision_records]
            improvement["owner_revision_attempt_failures"] = [
                str(item.get("chapter_id")) for item in revision_records
                if item.get("latest_attempt_status") in {"failed", "partial"}
                or item.get("status") in {"failed", "partial"}
            ]
            improvement["owner_revision_unresolved"] = [
                str(item.get("chapter_id"))
                for item in revision_records
                if item.get("owner_status") not in {"updated", "no_change"}
            ]

        # Only a successful owner response can update the plan in this mode.
        # Whole-plan scalar entries remain visible as feedback above, while
        # explicit editorial acceptance can be handled by a caller before it
        # reaches this apply step.  This prevents failed/no-change owner
        # revisions from falling back to the original global suggestion.
        if self.config.planning_revision_enabled:
            apply_improvement = {
                "chapter_updates": [
                    dict(item) for item in (improvement.get("chapter_updates") or [])
                    if isinstance(item, Mapping) and item.get("_complete_chapter_revision") is True
                ],
            }
        else:
            apply_improvement = improvement
        final_records = self._apply_improvements(detail_records, apply_improvement)
        # A completed owner review has judged every pending case suggestion:
        # adopted ones live in the owner's plan, rejected ones are simply not
        # there.  The proposals move to a packet-level audit trail so they do
        # not re-trigger the owner and never read as established content.
        final_records = _archive_reviewed_case_suggestions(final_records, reviewed_chapter_ids)
        return final_records, improvement, whole_review_chapters

    @staticmethod
    def _attach_routed_sources(
        proposals: Mapping[str, Any],
        source_routes: Sequence[Mapping[str, Any]],
        shared_outline: Any,
        handle_to_id: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Make every semantically routed source survive chapter proposal editing."""
        result = json.loads(json.dumps(proposals, ensure_ascii=False, default=_json_default))
        rows = result.get("chapter_proposals") or []
        if isinstance(rows, Mapping):
            rows = [dict(rows)]
        if not isinstance(rows, list):
            rows = []
        route_handles: dict[str, list[str]] = {}
        for route in source_routes:
            if not isinstance(route, Mapping):
                continue
            handle = _text(route.get("source_handle"))
            for chapter_id in route.get("chapter_ids") or []:
                chapter_id = _text(chapter_id)
                if handle and chapter_id:
                    route_handles.setdefault(chapter_id, []).append(handle)
        existing_by_id = {
            _text(row.get("chapter_id") or row.get("id")): dict(row)
            for row in rows if isinstance(row, Mapping) and _text(row.get("chapter_id") or row.get("id"))
        }
        for chapter in _outline_chapter_rows(shared_outline):
            chapter_id = _text(chapter.get("chapter_id") or chapter.get("id"))
            if chapter_id and chapter_id not in existing_by_id:
                existing_by_id[chapter_id] = {
                    "chapter_id": chapter_id,
                    "title": _text(chapter.get("title") or chapter.get("chapter_title") or chapter_id),
                    "purpose": _text(chapter.get("purpose") or chapter.get("scope")),
                    "proposal_completion_note": "Expanded from the full-pool source-routing ledger.",
                }
        output_rows: list[dict[str, Any]] = []
        for chapter_id, row in existing_by_id.items():
            existing_handles = row.get("source_handles") or []
            if isinstance(existing_handles, str):
                existing_handles = [existing_handles]
            routed = route_handles.get(chapter_id, [])
            excluded_rows = row.get("excluded_source_handles") or []
            identity_map = handle_to_id or {}
            route_handle_set = {
                handle for handles in route_handles.values() for handle in handles
            }
            known_handles = set(identity_map) | route_handle_set
            excluded_handles, exclusion_notes = _normalize_exclusion_entries(
                excluded_rows, identity_map, known_handles,
            )
            if exclusion_notes:
                row["source_exclusion_notes"] = _merge_source_exclusion_notes(
                    row.get("source_exclusion_notes"), exclusion_notes,
                )
            row["excluded_source_handles"] = excluded_handles
            excluded = set(excluded_handles)
            row["source_handles"] = [handle for handle in dict.fromkeys([*[_text(item) for item in existing_handles if _text(item)], *routed]) if handle not in excluded]
            output_rows.append(row)
        result["chapter_proposals"] = output_rows
        return result

    @staticmethod
    def _harmonized_chapters(
        harmonized: Mapping[str, Any], proposals: Mapping[str, Any], *,
        source_routing: Sequence[Mapping[str, Any]] = (), source_handle_map: Mapping[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        # A short coordinator seed list is not authority to silently reverse
        # an explicit no-owner source-routing exclusion. Keep its original
        # reason visible; all other sources can still be reassigned freely.
        blocked: dict[str, Mapping[str, Any]] = {}
        for route in source_routing:
            if (not isinstance(route, Mapping) or route.get("chapter_ids")
                    or _text(route.get("route_status")).casefold() not in {"excluded", "not_relevant"}):
                continue
            for key in ("source_handle", "paper_id", "canonical_paper_id"):
                token = _text(route.get(key))
                if token:
                    blocked[token] = route
                    stable = _text((source_handle_map or {}).get(token))
                    if stable:
                        blocked[stable] = route
        proposal_rows = proposals.get("chapter_proposals") or proposals.get("chapters") or []
        source_rows = harmonized.get("chapters") or harmonized.get("harmonized_chapters") or []
        by_id = {str(row.get("chapter_id") or ""): dict(row) for row in source_rows if isinstance(row, Mapping)}
        output: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in proposal_rows:
            if not isinstance(raw, Mapping):
                continue
            proposal = dict(raw)
            chapter_id = _text(proposal.get("chapter_id") or proposal.get("id"))
            if not chapter_id or chapter_id in seen:
                continue
            seen.add(chapter_id)
            shared = by_id.get(chapter_id)
            if shared:
                merged = {**proposal, **shared}
                proposal_sources = proposal.get("source_ids") or proposal.get("paper_ids") or []
                shared_sources = shared.get("source_ids") or shared.get("paper_ids") or []
                merged["source_ids"] = list(dict.fromkeys(
                    [_text(item) for item in [*proposal_sources, *shared_sources] if _text(item)]
                ))
                proposal_handles = proposal.get("source_handles") or []
                shared_handles = shared.get("source_handles") or []
                merged["source_handles"] = list(dict.fromkeys(
                    [_text(item) for item in [*proposal_handles, *shared_handles] if _text(item)]
                ))
            else:
                merged = proposal
            excluded_ids = set(_source_values(merged.get("excluded_source_ids")))
            excluded_handles = set(_source_values(merged.get("excluded_source_handles")))
            merged["source_ids"] = [item for item in merged.get("source_ids") or [] if item not in excluded_ids]
            merged["source_handles"] = [item for item in merged.get("source_handles") or [] if item not in excluded_handles]
            merged["chapter_id"] = chapter_id
            merged["title"] = _text(merged.get("title") or merged.get("chapter_title") or chapter_id)
            merged["source_ids"] = list(dict.fromkeys(_text(x) for x in (merged.get("source_ids") or merged.get("paper_ids") or []) if _text(x)))
            diagnostics = list(merged.get("routing_exclusion_diagnostics") or [])
            for field in ("source_ids", "source_handles", "paper_ids"):
                values = merged.get(field)
                if not isinstance(values, list):
                    continue
                for item in values:
                    if _text(item) in blocked:
                        note = {"field": field, "value": item, "route": dict(blocked[_text(item)])}
                        if note not in diagnostics:
                            diagnostics.append(note)
                merged[field] = [item for item in values if _text(item) not in blocked]
            if diagnostics:
                merged["routing_exclusion_diagnostics"] = diagnostics
            output.append(merged)
        if not output:
            raise ProgressivePlanError("chapter_proposals_empty")
        return output

    @staticmethod
    def _result_paper_materials(tool_result: Mapping[str, Any]) -> list[dict[str, Any]]:
        papers: list[dict[str, Any]] = []
        seen: set[str] = set()
        for key in ("supplement_results", "directed_results"):
            pending = list(tool_result.get(key) or [])
            while pending:
                group = pending.pop(0)
                if not isinstance(group, Mapping):
                    continue
                for item in group.get("materials") or group.get("papers") or []:
                    if isinstance(item, Mapping):
                        paper_id = _text(item.get("paper_id") or item.get("canonical_paper_id"))
                        if paper_id and paper_id in seen:
                            continue
                        if paper_id:
                            seen.add(paper_id)
                        papers.append(dict(item))
                pending.extend(group.get("results") or [])
        return papers

    def _chapter_details(
        self,
        *,
        chapters: Sequence[Mapping[str, Any]],
        shared_outline: Any,
        topic: str,
        candidates: Mapping[str, Mapping[str, Any]],
        level1_tools: Mapping[str, Any],
        level2_tools: Mapping[str, Any],
        resume: bool,
        state: dict[str, Any],
        chapter_tools: Mapping[str, Any] | None = None,
        tool_materials_by_chapter: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        candidate_pool: Sequence[Mapping[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        root = self.config.output_dir / "stages" / "chapters"
        root.mkdir(parents=True, exist_ok=True)
        routing_path = self.config.output_dir / "stages" / "source_routing_summary.json"
        routing_rows = (_read_json(routing_path).get("source_routes") or []) if routing_path.is_file() else []
        route_by_handle = {row.get("source_handle"): row for row in routing_rows}
        l1_materials = self._result_paper_materials(level1_tools)
        l2_materials = self._result_paper_materials(level2_tools)
        # Chapter-phase directed reads are real paid readings for this
        # chapter's own sources; harvesting only level1/level2 left them out of
        # every packet's deep_read_material.
        chapter_phase_materials = self._result_paper_materials(chapter_tools or {})
        all_materials = {str(row.get("paper_id")): row for row in [*l1_materials, *l2_materials, *chapter_phase_materials] if _text(row.get("paper_id"))}
        for row in self.prior_readings:
            if _text(row.get("paper_id")):
                all_materials.setdefault(_text(row.get("paper_id")), dict(row))
        for paper_id, row in self._read_materials.items():
            all_materials.setdefault(paper_id, row)

        def nested_supplement_groups(groups: Any):
            pending = list(groups or [])
            while pending:
                group = pending.pop(0)
                if not isinstance(group, Mapping):
                    continue
                pending.extend(group.get("results") or [])
                if group.get("gap_id") or group.get("fulfillment_judgment") or any(
                    group.get(key) for key in ("error", "reason", "usable_content", "useful_material",
                                              "remaining_gap", "still_missing")
                ) or _text(group.get("status")) in {"partial", "failed", "unmet", "unjudgeable"}:
                    yield group

        def chapter_payload(chapter: Mapping[str, Any], index: int) -> tuple[str, dict[str, Any]]:
            chapter_id = _text(chapter.get("chapter_id"))
            source_ids = chapter.get("source_ids") or []
            if isinstance(source_ids, str):
                source_ids = [source_ids]
            source_materials = []
            for source_id in source_ids:
                candidate = candidates.get(str(source_id))
                if candidate is None:
                    material = all_materials.get(str(source_id))
                    if material:
                        source_materials.append({"paper_id": str(source_id), "source_role": "supplement_or_deep_read", "material": material})
                    continue
                material = build_local_material_payload(
                    candidate, deep_material=all_materials.get(str(source_id)),
                )
                material["card_path"] = _text(candidate.get("card_path"))
                # Keep the legacy pool summary fallback for identity-compatible
                # cards only; a mismatched card must not regain its old text.
                if not material.get("review_planning_B") and not material.get("material_identity_conflicts"):
                    planning = candidate.get("planning_view") if isinstance(candidate.get("planning_view"), Mapping) else {}
                    material["review_planning_B"] = {
                        "planning_summary": planning.get("planning_summary"),
                        "facet_contributions": planning.get("facet_contributions"),
                        "scope_interpretation_cautions": planning.get("scope_interpretation_cautions"),
                    }
                source_materials.append(material)
            related_ids = set(str(item) for item in source_ids)
            related_tools = []
            for result in (level1_tools, level2_tools, chapter_tools or {}):
                for group in nested_supplement_groups(result.get("supplement_results")):
                    chapters_for_gap = set(str(item) for item in group.get("chapter_ids") or [])
                    if chapters_for_gap and chapter_id not in chapters_for_gap:
                        continue
                    judgment = group.get("fulfillment_judgment")
                    if isinstance(judgment, Mapping):
                        judgment = {
                            key: judgment[key]
                            for key in (
                                "status", "outcome", "substantive_gap_status", "material_ready",
                                "useful_material", "remaining_gap", "outline_action", "evidence", "limitations",
                            )
                            if key in judgment
                        }
                    related_tools.append({
                        "gap_id": _text(group.get("gap_id")),
                        "chapter_ids": list(group.get("chapter_ids") or []),
                        "status": _text(group.get("status")),
                        "substantive_gap_status": _text(group.get("substantive_gap_status")),
                        "outcome": _text(group.get("outcome")),
                        "fulfillment_judgment": judgment if isinstance(judgment, Mapping) else {},
                        **{key: group[key] for key in ("gap_question", "question", "error", "reason",
                            "usable_content", "useful_material", "auxiliary_material", "remaining_gap",
                            "still_missing", "limitations", "outline_action", "output_dir", "derived_pool_path")
                           if key in group},
                    })
                for group in result.get("directed_results") or []:
                    if not isinstance(group, Mapping):
                        continue
                    for material in group.get("materials") or []:
                        if isinstance(material, Mapping) and _text(material.get("paper_id")) in related_ids:
                            related_tools.append({"paper_id": _text(material.get("paper_id")), "material": dict(material)})
            payload = {
                "topic_id": self.config.topic_id,
                "research_question": topic,
                "shared_outline": shared_outline,
                "chapter": dict(chapter),
                "position": {"index": index + 1, "count": len(chapters)},
                "next_chapter_title": _text(chapters[index + 1].get("title")) if index + 1 < len(chapters) else "",
                "previous_chapter_title": _text(chapters[index - 1].get("title")) if index > 0 else "",
                "source_materials": source_materials,
                "relevant_tool_feedback": related_tools,
                "citation_rules": dict(CURRENT_CITATION_RULES),
            }
            if self.config.planning_revision_enabled:
                navigation = build_candidate_navigation(
                    chapter=chapter,
                    candidates=candidate_pool or candidates,
                    source_routes=routing_rows,
                    research_question=topic,
                    index_path=self.config.local_material_index_path,
                    candidate_limit=self.config.planning_revision_candidate_limit,
                    passages_per_paper=self.config.planning_revision_passages_per_paper,
                    passage_chars=self.config.planning_revision_passage_chars,
                    deep_material_by_paper=all_materials,
                )
                payload["candidate_navigation"] = navigation
                payload["candidate_materials"] = list(navigation.get("candidate_materials") or [])
            return chapter_id, payload

        def build_one(item: tuple[int, Mapping[str, Any]]) -> tuple[int, dict[str, Any]]:
            index, chapter = item
            chapter_id, payload = chapter_payload(chapter, index)
            cached = root / (_safe_id(chapter_id) + ".json")
            def projected_source(item: Mapping[str, Any]) -> dict[str, Any]:
                route = route_by_handle.get(item.get("source_handle"))
                # The chapter owner's research understanding comes from the
                # real A/B material of its assigned sources.  The routing
                # note stays available as separate selection advice and
                # never replaces the source's own account.
                row = {
                    "source_handle": item.get("source_handle"),
                    "title": item.get("title"),
                    "material_depth": item.get("material_depth"),
                    "study_summary_A": item.get("study_summary_A") or {},
                    "planning_material": item.get("review_planning_B"),
                    "supplement_material": item.get("supplement_gap_material") or {},
                    "supplement_materials": [
                        dict(supplement) for supplement in (item.get("supplement_gap_materials") or [])
                        if isinstance(supplement, Mapping)
                    ],
                    "deep_read_material": _compact_reading_material(item.get("deep_read_material") or {}),
                }
                if isinstance(route, Mapping) and route:
                    row["routing_note"] = {
                        key: route[key]
                        for key in ("chapter_ids", "specific_usable_material", "interpretation_limits", "reason")
                        if key in route
                    }
                return row

            model_payload = {**payload, "source_materials": [
                projected_source(item)
                for item in payload["source_materials"]
            ], "relevant_tool_feedback": [item for item in payload["relevant_tool_feedback"] if not item.get("material")]}
            model_payload["chapter"] = {key: value for key, value in chapter.items()
                                        if key not in {"source_ids", "paper_ids", "source_handles"}}
            if self.config.planning_revision_enabled:
                model_payload["candidate_navigation"] = payload.get("candidate_navigation") or {}
                model_payload["candidate_materials"] = payload.get("candidate_materials") or []
                model_payload["planning_revision_mode"] = True
                # An unanswered retrieval need bounds what this chapter may
                # currently conclude; it is never evidence that the field
                # lacks the research.  Stated next to the tool feedback it
                # qualifies, so the owner reads it as scope, not as absence.
                model_payload["tool_feedback_scope"] = {
                    "unanswered_need_means": "当前池未取得该内容，仅约束本次可写结论；不构成领域缺失或不存在更优路线的证据",
                }
                model_payload["required_behavior"] = {
                    "inspect_relevant_unassigned_candidates": True,
                    "use_candidate_materials_when_relevant": True,
                    "do_not_treat_local_passages_as_deep_read": True,
                    "do_not_force_use": True,
                }
            # Work order 05: material gathered by the shared retrieval queue for
            # this chapter must be part of the chapter's own input, so the plan
            # can change because of it instead of only gaining a citation.
            chapter_tool_materials = [
                _tool_material_for_prompt(item)
                for item in (tool_materials_by_chapter or {}).get(_text(chapter.get("chapter_id")), [])
            ]
            if chapter_tool_materials:
                model_payload["new_tool_materials"] = chapter_tool_materials
                model_payload["required_behavior"] = {
                    **(model_payload.get("required_behavior") or {}),
                    "use_new_tool_materials": True,
                    "state_what_changed": True,
                    "keep_conditions_and_limits": True,
                    "do_not_only_append_citations": True,
                }
            # Cache the model's assigned/candidate projections separately, not
            # the expanded handoff list (which appends candidate rows below).
            # The contract also covers task/scope, prompt and model settings.
            input_contract = self._cache_contract("chapter_details", model_payload)
            cached_packet = dict(_read_json(cached)) if resume and cached.is_file() else {}
            cached_plan = cached_packet.get("chapter_plan")
            if (cached_packet.get("_chapter_details_input_contract") == input_contract
                    and isinstance(cached_plan, Mapping) and cached_plan.get("units")):
                chapter_plan = dict(cached_plan)
                adaptive_meta = cached_packet.get("chapter_details_adaptive")
                record = {"telemetry": cached_packet.get("planner_telemetry") or {}}
            else:
                batch_cache_root = root / f"{_safe_id(chapter_id)}_details_batches"
                record, adaptive_meta = _chapter_details_adaptive_record(
                    self.planner,
                    model_payload,
                    chapter_id=chapter_id,
                    cache_root=batch_cache_root,
                    resume=resume,
                    input_target_tokens=self.config.chapter_details_input_target_tokens,
                    candidate_manifest=self.config.chapter_batch_candidates_from,
                )
                response = _stage_response(record)
                chapter_plan = response.get("chapter_plan") if isinstance(response.get("chapter_plan"), Mapping) else response
                if adaptive_meta and isinstance(chapter_plan, Mapping):
                    chapter_plan = _chapter_plan_with_arrangement_units(chapter_plan)
            packet_source_materials = [dict(item) for item in payload["source_materials"]]
            existing_handles = {_text(item.get("source_handle")) for item in packet_source_materials}
            for item in payload.get("candidate_materials") or []:
                if not isinstance(item, Mapping):
                    continue
                handle = _text(item.get("source_handle"))
                if handle and handle not in existing_handles:
                    packet_source_materials.append({**dict(item), "source_role": "candidate_navigation"})
                    existing_handles.add(handle)
            packet = {
                "schema_version": SCHEMA_VERSION,
                "topic_id": self.config.topic_id,
                "research_question": topic,
                "shared_outline": shared_outline,
                "chapter": dict(chapter),
                "position": payload["position"],
                "adjacent_chapters": {"previous": payload["previous_chapter_title"], "next": payload["next_chapter_title"]},
                "chapter_plan": dict(chapter_plan),
                "source_materials": packet_source_materials,
                "source_identity_map": {
                    _text(item.get("source_handle")): {
                        "paper_id": _text(item.get("paper_id")),
                        "title": _text(item.get("title")),
                        "doi": _text(item.get("doi")),
                        "year": _text(item.get("year")),
                    }
                    for item in packet_source_materials
                    if _text(item.get("source_handle"))
                },
                "relevant_tool_feedback": payload["relevant_tool_feedback"],
                **({
                    "candidate_navigation": payload.get("candidate_navigation") or {},
                    "candidate_materials": payload.get("candidate_materials") or [],
                } if self.config.planning_revision_enabled else {}),
                "citation_namespace_rule": dict(CURRENT_CITATION_RULES),
                "writer_handoff": {
                    "research_already_done": True,
                    "do_not_research_again": True,
                    "cite_only_supplied_source_handles": True,
                    "preserve_study_types_conditions_and_limitations": True,
                    "write_connected_review_prose_not_question_answer_blocks": True,
                },
                "planner_telemetry": record.get("telemetry") or {},
                "_adaptive_input_materials": chapter_tool_materials,
                "_chapter_details_input_contract": input_contract,
                **({"chapter_details_adaptive": adaptive_meta} if adaptive_meta else {}),
            }
            _atomic_json(cached, packet)
            md = render_writer_packet_markdown(packet)
            (cached.with_suffix(".md")).write_text(md, encoding="utf-8", newline="\n")
            return index, packet

        indexed: dict[int, dict[str, Any]] = {}
        with ThreadPoolExecutor(max_workers=max(1, self.config.chapter_workers)) as executor:
            futures = [executor.submit(build_one, (index, chapter)) for index, chapter in enumerate(chapters)]
            for future in as_completed(futures):
                index, packet = future.result()
                indexed[index] = packet
        records = [indexed[index] for index in sorted(indexed)]
        state["completed_chapters"] = [str(packet.get("chapter", {}).get("chapter_id")) for packet in records]
        _atomic_json(self.config.output_dir / "RUN_STATE.json", state)
        return records

    @staticmethod
    def _partial_result(topic: str, plan: Mapping[str, Any], provisional: Mapping[str, Any], level1_outline: Mapping[str, Any], level1_tools: Mapping[str, Any], level: str, *, harmonized: Mapping[str, Any] | None = None, level2_tools: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "status": "partial",
            "completed_through": level,
            "research_question": topic,
            "review_title": _text(provisional.get("review_title") or topic),
            "original_plan": dict(plan),
            "provisional_scope": dict(provisional),
            **_review_guidance(level1_outline, harmonized or {}),
            "material_theme_inventory": provisional.get("material_theme_inventory") or [],
            "shared_outline": (harmonized or {}).get("shared_outline") or level1_outline.get("shared_outline") or {},
            "level1_tool_results": level1_tools,
            "level2_tool_results": dict(level2_tools or {}),
        }

    @staticmethod
    def _source_index(chapters: Sequence[Mapping[str, Any]], pool_rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        assigned: dict[str, list[str]] = {}
        for chapter in chapters:
            for paper_id in chapter.get("source_ids") or []:
                assigned.setdefault(str(paper_id), []).append(_text(chapter.get("chapter_id")))
        b_by_id = {str(row.get("_paper_id")): row.get("_b_summary") or {} for row in pool_rows}
        return {
            paper_id: {
                "paper_id": paper_id,
                "title": _text((b_by_id.get(paper_id) or {}).get("title")),
                "chapter_ids": list(dict.fromkeys(chapter_ids)),
                "selected": bool(chapter_ids),
                "selection_status": "assigned_to_chapter" if chapter_ids else "screened_not_selected",
            }
            for paper_id, chapter_ids in {**{key: assigned.get(key, []) for key in b_by_id}, **{key: value for key, value in assigned.items() if key not in b_by_id}}.items()
        }

    @staticmethod
    def _source_identity_map(pool_rows: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
        """Keep the compact planner handles connected to canonical identities."""
        output: dict[str, dict[str, Any]] = {}
        for row in pool_rows:
            handle = _text(row.get("_source_handle"))
            paper_id = _text(row.get("_paper_id") or _canonical_paper_id(row))
            if not handle or not paper_id:
                continue
            planning = row.get("planning_view") if isinstance(row.get("planning_view"), Mapping) else {}
            identity = planning.get("paper_identity") if isinstance(planning.get("paper_identity"), Mapping) else {}
            output[handle] = {
                "source_handle": handle,
                "paper_id": paper_id,
                "title": _text(identity.get("title") or row.get("title")),
                "doi": _text(identity.get("doi") or row.get("doi")),
                "year": _text(identity.get("year") or row.get("year")),
                "card_path": _text(row.get("card_path")),
            }
        return output

    @staticmethod
    def _improvement_entries(improvement: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Normalize the several model response shapes used for chapter edits."""
        entries: list[dict[str, Any]] = []
        for key in ("updated_chapter_plans", "chapter_updates", "affected_chapters", "cross_chapter_adjustments", "chapter_feedback"):
            raw = improvement.get(key)
            if isinstance(raw, Mapping):
                raw = [
                    ({**dict(value), "chapter_id": key_id} if isinstance(value, Mapping) else {"chapter_id": key_id, "adjustment": value})
                    for key_id, value in raw.items()
                ]
            if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
                continue
            for item in raw:
                if isinstance(item, Mapping):
                    entries.append(dict(item))
        return entries

    @staticmethod
    def _improvement_plan(item: Mapping[str, Any]) -> Mapping[str, Any] | None:
        """Return a chapter plan payload, including direct plan-shaped entries."""
        for key in ("chapter_plan", "updated_plan", "updated_chapter_plan", "changes"):
            plan = item.get(key)
            if isinstance(plan, Mapping):
                return plan
        if any(key in item for key in ("units", "substantive_units", "ordered_substantive_units")):
            return item
        return None

    @staticmethod
    def _contains_unit_structure(value: Mapping[str, Any]) -> bool:
        """Unit lists require a complete chapter rewrite, never a shallow patch."""
        if value.get("_complete_chapter_revision") is True:
            return False
        if any(key in value for key in ("units", "substantive_units", "ordered_substantive_units")):
            return True
        target_paths = value.get("target_paths") or []
        if isinstance(target_paths, str):
            target_paths = [target_paths]
        if any(
            ".units" in _text(path)
            or "units[" in _text(path)
            or _text(path).endswith("units")
            for path in target_paths
        ):
            return True
        for key in ("chapter_plan", "updated_plan", "updated_chapter_plan", "changes"):
            nested = value.get(key)
            if isinstance(nested, Mapping) and ProgressiveReviewPlanner._contains_unit_structure(nested):
                return True
        return False

    @staticmethod
    def _editorial_feedback_entries(feedback: Mapping[str, Any] | None) -> list[dict[str, Any]]:
        """Normalize chapter-scoped human/editorial corrections for revision."""
        if not isinstance(feedback, Mapping):
            return []
        entries: list[dict[str, Any]] = []

        def add(raw: Any, chapter_hint: str = "") -> None:
            if isinstance(raw, Mapping):
                item = dict(raw)
                chapter_id = _text(item.get("chapter_id") or item.get("id") or chapter_hint)
                if chapter_id:
                    item["chapter_id"] = chapter_id
                    entries.append(item)
                return
            if isinstance(raw, str) and chapter_hint:
                entries.append({"chapter_id": chapter_hint, "feedback": raw})
                return
            if isinstance(raw, list):
                for item in raw:
                    add(item, chapter_hint)

        for key in ("edits", "chapter_updates", "updated_chapter_plans"):
            raw = feedback.get(key)
            if isinstance(raw, Mapping):
                for chapter_id, value in raw.items():
                    add(value, _text(chapter_id))
            else:
                add(raw)
        for key in ("chapters", "chapter_feedback"):
            raw = feedback.get(key)
            if isinstance(raw, Mapping):
                for chapter_id, value in raw.items():
                    if isinstance(value, list):
                        for item in value:
                            add(item, _text(chapter_id))
                    else:
                        add(value, _text(chapter_id))
            else:
                add(raw)
        if feedback.get("chapter_id"):
            add(feedback)
        seen: set[str] = set()
        output: list[dict[str, Any]] = []
        for item in entries:
            encoded = json.dumps(item, ensure_ascii=False, sort_keys=True, default=_json_default)
            if encoded not in seen:
                output.append(item)
                seen.add(encoded)
        return output

    @classmethod
    def _affected_chapter_ids(cls, improvement: Mapping[str, Any]) -> list[str]:
        ids: list[str] = []
        for key in ("affected_chapter_ids", "chapter_ids"):
            values = improvement.get(key) or []
            if isinstance(values, str):
                values = [values]
            if isinstance(values, Sequence):
                ids.extend(_text(value) for value in values if _text(value))
        for item in cls._improvement_entries(improvement):
            chapter_id = _text(item.get("chapter_id") or item.get("id"))
            if chapter_id:
                ids.append(chapter_id)
            nested = item.get("chapter_ids") or item.get("affected_chapter_ids") or []
            if isinstance(nested, str):
                nested = [nested]
            if isinstance(nested, Sequence):
                ids.extend(_text(value) for value in nested if _text(value))
        return list(dict.fromkeys(ids))

    @classmethod
    def _concrete_improvement_ids(cls, improvement: Mapping[str, Any]) -> set[str]:
        concrete: set[str] = set()
        requires_revision: set[str] = set()
        for item in cls._improvement_entries(improvement):
            chapter_id = _text(item.get("chapter_id") or item.get("id"))
            plan = cls._improvement_plan(item)
            if not chapter_id:
                continue
            if cls._contains_unit_structure(item):
                requires_revision.add(chapter_id)
            elif isinstance(plan, Mapping) and plan:
                concrete.add(chapter_id)
        return concrete - requires_revision

    @classmethod
    def _apply_improvements(cls, chapters: Sequence[Mapping[str, Any]], improvement: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Apply only concrete whole-plan edits targeted to a known chapter."""
        edits: dict[str, tuple[Mapping[str, Any], bool]] = {}
        for item in cls._improvement_entries(improvement):
            chapter_id = _text(item.get("chapter_id"))
            patch = item.get("changes")
            plan = cls._improvement_plan(item)
            # A unit list is a complete chapter structure.  The corresponding
            # entry remains feedback for affected_chapter_revision and must not
            # replace the existing units during this light pass.
            if chapter_id and isinstance(plan, Mapping) and not cls._contains_unit_structure(item):
                edits[chapter_id] = (plan, isinstance(patch, Mapping) and plan is patch)
        output: list[dict[str, Any]] = []
        for row in chapters:
            packet = dict(row)
            chapter = packet.get("chapter") if isinstance(packet.get("chapter"), Mapping) else {}
            chapter_id = _text(chapter.get("chapter_id"))
            if chapter_id in edits:
                plan, is_patch = edits[chapter_id]
                existing = packet.get("chapter_plan") if isinstance(packet.get("chapter_plan"), Mapping) else {}
                packet["chapter_plan"] = {**dict(existing), **dict(plan)}
                packet["whole_plan_edit_applied"] = True
            output.append(packet)
        return output

    def _bind_tool_material_source_handles(self, pool_rows: Sequence[Mapping[str, Any]]) -> None:
        """Resolve supplement identities to program-managed pool handles."""
        by_paper = {_text(row.get("_paper_id")): _text(row.get("_source_handle"))
                    for row in pool_rows if _text(row.get("_paper_id")) and _text(row.get("_source_handle"))}
        by_unit = {_text(row.get("supplement_source_unit_id")): row
                   for row in pool_rows if _text(row.get("supplement_source_unit_id")) and _text(row.get("_source_handle"))}
        for rows in self.tool_materials_by_chapter.values():
            for material in rows:
                if not isinstance(material, Mapping):
                    continue
                sources = material.get("sources")
                if not isinstance(sources, list):
                    continue
                for source in sources:
                    if not isinstance(source, dict):
                        continue
                    identity = source.get("record_identity") if isinstance(source.get("record_identity"), Mapping) else {}
                    for key in ("paper_id", "canonical_paper_id", "title", "doi", "year"):
                        if not source.get(key) and identity.get(key):
                            source[key] = identity[key]
                    current = _text(source.get("source_handle"))
                    paper_id = _text(source.get("paper_id") or source.get("canonical_paper_id"))
                    unit_id = _text(source.get("source_unit_id") or source.get("supplement_source_unit_id"))
                    unit = by_unit.get(unit_id) or {}
                    # Unit provenance cannot override a contradictory stable ID.
                    unit_handle = (_text(unit.get("_source_handle"))
                                   if not paper_id or paper_id == _text(unit.get("_paper_id")) else "")
                    # Unknown historical P labels remain unsafe even before the
                    # current pool has allocated that label. Preserve the source
                    # under its stable identity until normal registration.
                    source["source_handle"] = by_paper.get(paper_id) or unit_handle or paper_id
                    if unit_handle and not paper_id:
                        source["paper_id"] = _text(unit.get("_paper_id"))
                    if not source["source_handle"] and current:
                        # Membership alone cannot establish which run minted a
                        # handle-only source. Keep the unresolved label visible.
                        source["unresolved_source_handle"] = current

    def _assemble_final(self, *, topic: str, plan: Mapping[str, Any], pool_rows: Sequence[Mapping[str, Any]], provisional: Mapping[str, Any], level1_outline: Mapping[str, Any], harmonized: Mapping[str, Any], chapters: Sequence[Mapping[str, Any]], chapter_records: Sequence[Mapping[str, Any]], level1_tools: Mapping[str, Any], level2_tools: Mapping[str, Any], improvement: Mapping[str, Any], chapter_tools: Mapping[str, Any] | None = None) -> dict[str, Any]:
        # Writer handoff follows the final chapter plans, not superseded proposal text.
        chapter_records = json.loads(json.dumps(chapter_records, ensure_ascii=False, default=_json_default))
        all_tool_materials = [
            item for rows in self.tool_materials_by_chapter.values()
            for item in rows if isinstance(item, Mapping)
        ]
        if all_tool_materials:
            chapter_records = merge_tool_materials_into_packets(chapter_records, all_tool_materials)
        identity_map = self._source_identity_map(pool_rows)
        for packet in chapter_records:
            packet_map = dict(packet.get("source_identity_map") or {})
            for source in [*(packet.get("source_materials") or []),
                           *[source for item in packet.get("tool_materials") or []
                             for source in (item.get("sources") or []) if isinstance(source, Mapping)]]:
                if not isinstance(source, Mapping):
                    continue
                handle = _text(source.get("source_handle"))
                if not handle:
                    continue
                packet_map.setdefault(handle, {
                    "source_handle": handle,
                    "paper_id": _text(source.get("paper_id")),
                    "title": _text(source.get("title")),
                    "doi": _text(source.get("doi")),
                    "year": _text(source.get("year")),
                })
                if handle in identity_map:
                    packet_map[handle] = dict(identity_map[handle])
            packet["source_identity_map"] = packet_map
        shared_outline = []
        for packet in chapter_records:
            packet.pop("_adaptive_input_materials", None)
            detail = packet.get("chapter_plan") or {}
            chapter = packet["chapter"]
            chapter["title"] = detail.get("title") or chapter.get("title")
            chapter["purpose"] = detail.get("reader_objective") or chapter.get("purpose")
            chapter["scope"] = detail.get("thesis") or chapter.get("scope")
            chapter["substantive_threads"] = [unit.get("substantive_point") or unit.get("point") for unit in _chapter_units(detail) if isinstance(unit, Mapping)]
            shared_outline.append({key: chapter.get(key) for key in ("chapter_id", "title", "purpose", "scope")})
        for packet in chapter_records:
            packet["shared_outline"] = shared_outline
        source_index = self._source_index(chapters, pool_rows)
        unique_selected = {paper_id for row in source_index.values() if row.get("selected") for paper_id in [row.get("paper_id")]}
        all_deep_ids = list(dict.fromkeys([*_all_directed_ids(level1_tools), *_all_directed_ids(level2_tools), *_all_directed_ids(chapter_tools or {})]))
        guidance = _review_guidance(level1_outline, harmonized, improvement)
        material_themes = improvement.get("material_theme_inventory") or provisional.get("material_theme_inventory") or []
        finalized_notes = improvement.get("finalized_harmonization_notes")
        if finalized_notes is None:
            finalized_notes = improvement.get("harmonization_notes")
        if finalized_notes is None:
            finalized_notes = harmonized.get("harmonization_notes") or []
        if isinstance(finalized_notes, (str, bytes)):
            finalized_notes = [str(finalized_notes)]
        elif not isinstance(finalized_notes, list):
            finalized_notes = list(finalized_notes or []) if isinstance(finalized_notes, Sequence) else [finalized_notes]
        for packet in chapter_records:
            # The current program contract is authoritative even when an old
            # cached packet carries stale editorial instructions.
            packet["citation_namespace_rule"] = dict(CURRENT_CITATION_RULES)
            packet.update(guidance)
        final = {
            "schema_version": SCHEMA_VERSION,
            "status": "complete",
            "topic_id": self.config.topic_id,
            "research_question": topic,
            "review_title": _text(provisional.get("review_title") or harmonized.get("review_title") or plan.get("review_title") or topic),
            "original_plan": dict(plan),
            "provisional_scope": dict(provisional),
            **guidance,
            "material_theme_inventory": material_themes,
            "shared_outline": shared_outline,
            "harmonization_notes": finalized_notes,
            "citation_rules": dict(CURRENT_CITATION_RULES),
            "chapters": [dict(row) for row in chapter_records],
            "candidate_screening": {
                "pool_rows_read": len(pool_rows),
                "unique_sources_assigned": len(unique_selected),
                "candidate_rows": list(source_index.values()),
                "reference_count_is_not_a_gate": True,
            },
            "source_identity_map": self._source_identity_map(pool_rows),
            "planning_tool_results": {"level1": level1_tools, "level2": level2_tools, "chapters": dict(chapter_tools or {})},
            "deep_read_budget": {
                "configured_unique_paper_limit": self.config.shared_deep_read_budget,
                "unique_papers_consumed": len(set(all_deep_ids)),
                "paper_ids": all_deep_ids,
            },
            "whole_plan_improvement": dict(improvement),
            "writer_packets": [
                {
                    "chapter_id": _text(row.get("chapter", {}).get("chapter_id")),
                    "json_path": f"writer_packets/{_safe_id(row.get('chapter', {}).get('chapter_id'))}.json",
                    "markdown_path": f"writer_packets/{_safe_id(row.get('chapter', {}).get('chapter_id'))}.md",
                    "source_material_count": len(row.get("source_materials") or []),
                }
                for row in chapter_records
            ],
        }
        unresolved_owner = [
            _text(item) for item in (improvement.get("owner_revision_unresolved") or []) if _text(item)
        ]
        if unresolved_owner:
            final["status"] = "partial"
            final["owner_revision_unresolved"] = list(dict.fromkeys(unresolved_owner))
        return final

    def _write_final_outputs(self, plan_output: Mapping[str, Any]) -> None:
        root = self.config.output_dir
        packets = plan_output.get("chapters") or []
        packet_root = root / "writer_packets"
        packet_root.mkdir(parents=True, exist_ok=True)
        for packet in packets:
            packet["chapter_plan"] = _supply_local_citation_identity(packet.get("chapter_plan") or {}, packet.get("source_identity_map") or {})
            chapter_id = _safe_id((packet.get("chapter") or {}).get("chapter_id"))
            _atomic_json(packet_root / f"{chapter_id}.json", packet)
            (packet_root / f"{chapter_id}.md").write_text(render_writer_packet_markdown(packet), encoding="utf-8", newline="\n")
        _atomic_json(root / "DETAILED_REVIEW_PLAN.json", plan_output)
        (root / "DETAILED_REVIEW_PLAN.md").write_text(render_plan_markdown(plan_output), encoding="utf-8", newline="\n")


def _chapter_units(plan: Mapping[str, Any]) -> list[Any]:
    return next((plan[key] for key in ("units", "substantive_units", "ordered_substantive_units") if isinstance(plan.get(key), list)), [])


def _chapter_plan_with_arrangement_units(plan: Mapping[str, Any]) -> dict[str, Any]:
    """Keep the adaptive packet consumable by arrangement without editing content."""

    output = json.loads(json.dumps(dict(plan), ensure_ascii=False, default=_json_default))
    if not isinstance(output.get("units"), list) and isinstance(output.get("substantive_units"), list):
        output["units"] = list(output["substantive_units"])
    return output


def _unit_study_records(value: Any) -> list[dict[str, Any]]:
    """Read study entries across the planner's different case field names.

    Pending case-layer suggestions (``case_suggestions``) are proposals, not
    established studies, so they are excluded from study records; the owner
    review decides which of them become concrete cases.
    """
    studies: list[dict[str, Any]] = []
    if isinstance(value, Mapping):
        if value.get("source_handle") or value.get("paper_id"):
            studies.append(dict(value))
        else:
            for key, child in value.items():
                if key == "case_suggestions":
                    continue
                studies.extend(_unit_study_records(child))
    elif isinstance(value, list):
        for child in value:
            studies.extend(_unit_study_records(child))
    elif isinstance(value, str) and re.fullmatch(r"P\d{4,}", value.strip()):
        studies.append({"source_handle": value.strip()})
    return studies


def _case_unit_catalog(records: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    catalog: list[dict[str, Any]] = []
    for record in records:
        chapter = record.get("chapter") if isinstance(record.get("chapter"), Mapping) else {}
        chapter_id = _text(chapter.get("chapter_id"))
        units = _chapter_units(record.get("chapter_plan") or {})
        for index, unit in enumerate(units):
            if not isinstance(unit, Mapping):
                unit = {"point": _text(unit)}
            compact = {
                key: unit[key] for key in (
                    "unit_id", "title", "point", "substantive_point", "question", "evidence_need",
                    "comparison", "conditions", "limits", "source_handles", "cases", "supporting_studies", "paragraph_briefs",
                ) if key in unit
            }
            compact.pop("supporting_studies", None)
            compact["cases"] = _unit_study_records(unit)
            compact["source_handles"] = list(dict.fromkeys([
                *(unit.get("source_handles") or []),
                *[_text(case.get("source_handle")) for case in compact["cases"] if case.get("source_handle")],
            ]))
            catalog.append({"unit_key": f"{chapter_id}:{index + 1}", "chapter_id": chapter_id,
                            "chapter_title": _text(chapter.get("title")), "unit": compact})
    return catalog


# Bump when the case_groups material, prompt or output contract changes, so a cached
# batch answered under an older contract is not reused silently.
CASE_GROUPS_PROMPT_CONTRACT = "case_groups.review_v2_05_full_material_records"


def _case_unit_task_signature(
    batch_unit_rows: Sequence[Mapping[str, Any]], *, context: Mapping[str, Any] | None = None,
) -> str:
    """Content signature of the unit tasks a case batch actually consumes.

    Covers points, briefs, cases and every other unit field the payload
    sends — a task edit under the same source list must invalidate a cached
    batch answer.
    """

    return hashlib.sha256(json.dumps(
        {"units": list(batch_unit_rows), "context": dict(context or {})},
        ensure_ascii=False, sort_keys=True, default=_json_default
    ).encode("utf-8")).hexdigest()[:16]


def _case_selection_material_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Project material fields without truncating scientific text.

    Case batches are bounded by whole source records. The live planner rejects
    an oversized request at its context preflight instead of deleting evidence.
    """

    compact = {
        key: row.get(key)
        for key in (
            "source_handle", "paper_id", "title", "doi", "year", "material_depth",
            "study_summary_A", "review_planning_B", "supplement_gap_material",
            "supplement_gap_materials", "supplement_material", "supplement_materials",
            "tool_supplement_materials", "tool_materials", "usable_content", "material", "local_passages",
        )
        if row.get(key) not in (None, "", [], {})
    }
    if row.get("deep_read_material"):
        compact["deep_read_material"] = _compact_reading_material(row.get("deep_read_material"))
    compact["material_available"] = _owner_material_has_content(row)
    return compact


def _case_material_rows(
    handles: Sequence[str],
    records: Sequence[Mapping[str, Any]],
    pool_rows: Sequence[Mapping[str, Any]],
    read_materials: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Resolve existing, unclipped case material for selection and attachment.

    The case layer used to see only handles and thin routing notes, which let
    it invent experiments for papers it had never read.  Selection support now
    reuses the same material the chapter owner sees: packet source rows first,
    then bounded local card material from the pool.  Unresolved handles stay
    as explicitly unavailable candidates — nothing is fetched here.
    """

    rows_by_handle: dict[str, Mapping[str, Any]] = {}
    for record in records:
        for source in record.get("source_materials") or ():
            if isinstance(source, Mapping):
                handle = _text(source.get("source_handle"))
                if handle and handle not in rows_by_handle:
                    rows_by_handle[handle] = source
    candidate_by_handle = {
        _text(row.get("_source_handle")): row
        for row in pool_rows
        if isinstance(row, Mapping) and _text(row.get("_source_handle"))
    }
    output: list[dict[str, Any]] = []
    for raw in handles:
        handle = _text(raw)
        if not handle:
            continue
        row = rows_by_handle.get(handle)
        if row is None or not _owner_material_has_content(row):
            candidate = candidate_by_handle.get(handle)
            if candidate is not None:
                paper_id = _text(candidate.get("_paper_id") or _canonical_paper_id(candidate))
                current = build_local_material_payload(
                    candidate,
                    deep_material=read_materials.get(paper_id),
                )
                # A thin packet identity must not shadow the same study's
                # actual material. Never graft a different/unknown identity
                # onto this handle, and leave substantive packets untouched.
                same_identity = row is None or any(
                    _text(left) and _text(left).casefold() == _text(right).casefold()
                    for left, right in (
                        (row.get("paper_id") or row.get("canonical_paper_id"), current.get("paper_id")),
                        (row.get("doi"), current.get("doi")),
                    )
                )
                if (row is None or (same_identity and not row.get("material_identity_conflict")
                        and not _owner_identity_conflict(row, current))):
                    row = current
        if row is None:
            output.append({"source_handle": handle, "material_available": False})
            continue
        output.append(dict(row))
    return output


def _case_selection_material_rows(
    handles: Sequence[str],
    records: Sequence[Mapping[str, Any]],
    pool_rows: Sequence[Mapping[str, Any]],
    read_materials: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Bound selection inputs without truncating the formal writer handoff."""

    return [_case_selection_material_row(row) for row in _case_material_rows(
        handles, records, pool_rows, read_materials)]


def _proposed_use_text(study: Mapping[str, Any]) -> str:
    """The selection layer's proposed use, from either field name."""

    return _text(study.get("proposed_use") or study.get("contribution"))


def _existing_study_texts(unit: Mapping[str, Any]) -> set[tuple[str, str]]:
    texts: set[tuple[str, str]] = set()
    for record in _unit_study_records(unit):
        handle = _text(record.get("source_handle"))
        text = _text(
            record.get("contribution")
            or record.get("macro_contribution")
            or record.get("finding")
            or record.get("use")
        )
        if handle and text:
            texts.add((handle, text))
    return texts


def _cross_chapter_source_uses(records: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Which cited sources serve more than one chapter, and where.

    Given to the whole-plan coordinator so cross-chapter placement is judged
    from actual use, not from citation counting: a handle listed here is a
    fact about the plan, not an instruction to remove it.
    """

    def adopted_content(value: Any) -> Any:
        if isinstance(value, Mapping):
            return {key: adopted_content(child) for key, child in value.items()
                    if key not in {"case_suggestions", "case_suggestions_reviewed"}}
        if isinstance(value, (list, tuple)):
            return [adopted_content(child) for child in value]
        return value

    chapters_by_handle: dict[str, list[str]] = {}
    for record in records:
        chapter = record.get("chapter") if isinstance(record.get("chapter"), Mapping) else {}
        chapter_id = _text(chapter.get("chapter_id"))
        if not chapter_id:
            continue
        handles, _paper_ids = _source_keys_in_value(adopted_content(record.get("chapter_plan") or {}))
        for handle in sorted(handles):
            owners = chapters_by_handle.setdefault(handle, [])
            if chapter_id not in owners:
                owners.append(chapter_id)
    return [
        {"source_handle": handle, "chapter_ids": owners}
        for handle, owners in sorted(chapters_by_handle.items())
        if len(owners) > 1
    ]


def _archive_reviewed_case_suggestions(
    records: Sequence[Mapping[str, Any]],
    reviewed_chapter_ids: set[str],
) -> list[dict[str, Any]]:
    """Move owner-reviewed case suggestions out of the plan, keep them for audit.

    Chapters whose revision completed have had every pending proposal judged.
    Their ``case_suggestions`` leave the unit (so arrangement and later runs do
    not treat them as pending or as content) and land in the packet-level
    ``case_suggestions_reviewed`` trail.  Chapters whose revision did not
    complete keep their pending suggestions for the next run.
    """

    output: list[dict[str, Any]] = []
    for record in records:
        chapter = record.get("chapter") if isinstance(record.get("chapter"), Mapping) else {}
        chapter_id = _text(chapter.get("chapter_id"))
        if chapter_id not in reviewed_chapter_ids:
            output.append(dict(record))
            continue
        plan = record.get("chapter_plan") if isinstance(record.get("chapter_plan"), Mapping) else {}
        archived = [
            dict(item) for item in (record.get("case_suggestions_reviewed") or [])
            if isinstance(item, Mapping)
        ]
        units = _chapter_units(plan)
        pending: list[tuple[int, list[dict[str, Any]]]] = []
        for index, unit in enumerate(units):
            if isinstance(unit, Mapping) and unit.get("case_suggestions"):
                studies = [dict(item) for item in unit.get("case_suggestions") or []
                           if isinstance(item, Mapping)]
                pending.append((index, studies))
        if not pending:
            output.append(dict(record))
            continue
        plan_copy = json.loads(json.dumps(dict(plan), ensure_ascii=False, default=_json_default))
        copied_units = _chapter_units(plan_copy)
        for index, studies in pending:
            unit = copied_units[index]
            if isinstance(unit, Mapping):
                unit.pop("case_suggestions", None)
        for index, studies in pending:
            archived.append({"unit_key": f"{chapter_id}:{index + 1}", "studies": studies})
        row = dict(record)
        row["chapter_plan"] = plan_copy
        row["case_suggestions_reviewed"] = archived
        output.append(row)
    return output


def _chapter_retrieval_requests(chapters: Sequence[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract bounded chapter-scoped requests before chapter writing."""
    gaps: list[dict[str, Any]] = []
    directed: list[dict[str, Any]] = []
    for chapter in chapters:
        if not isinstance(chapter, Mapping):
            continue
        chapter_id = _text(chapter.get("chapter_id") or chapter.get("id"))
        if not chapter_id:
            continue
        for raw in chapter.get("supplement_requests") or chapter.get("retrieval_gaps") or ():
            if not isinstance(raw, Mapping):
                continue
            row = dict(raw)
            row["chapter_ids"] = list(dict.fromkeys([chapter_id, *[str(item) for item in row.get("chapter_ids") or () if str(item).strip()]]))
            row.setdefault("gap_id", f"{chapter_id}:gap:{len(gaps) + 1}")
            gaps.append(row)
        for raw in chapter.get("directed_reads") or ():
            if not isinstance(raw, Mapping):
                continue
            row = dict(raw)
            row["chapter_ids"] = list(dict.fromkeys([chapter_id, *[str(item) for item in row.get("chapter_ids") or () if str(item).strip()]]))
            directed.append(row)
        raw_questions = chapter.get("knowledge_gaps") or chapter.get("open_questions") or chapter.get("missing_evidence") or ()
        if isinstance(raw_questions, str):
            raw_questions = [raw_questions]
        for question in raw_questions:
            text = _text(question)
            if not text:
                continue
            gaps.append({
                "gap_id": f"{chapter_id}:question:{len(gaps) + 1}",
                "gap_question": text,
                "chapter_ids": [chapter_id],
                "targeted_queries": [{"query_text": text, "query_type": "question"}],
            })
    return gaps, directed


def _attach_chapter_candidate_sources(
    chapters: Sequence[Mapping[str, Any]],
    pool_rows: Sequence[Mapping[str, Any]],
    tool_result: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Add successful chapter-owned supplement candidates to their chapter only."""
    owners_by_paper: dict[str, set[str]] = {}

    def add_handle(handle: Any, chapter_ids: Sequence[Any]) -> None:
        normalized_handle = _text(handle)
        if not normalized_handle:
            return
        owners = {_text(value) for value in chapter_ids if _text(value)}
        if normalized_handle and owners:
            owners_by_paper.setdefault(normalized_handle, set()).update(owners)

    def add_handles(handles: Any, chapter_ids: Sequence[Any]) -> None:
        if isinstance(handles, (str, bytes)):
            handles = [handles]
        for handle in handles or ():
            if isinstance(handle, Mapping):
                handle = handle.get("source_handle") or handle.get("paper_id") or handle.get("canonical_paper_id")
            add_handle(handle, chapter_ids)

    pending: list[Any] = list(tool_result.get("supplement_results") or [])
    pending.extend(tool_result.get("results") or [])
    while pending:
        group = pending.pop(0)
        if not isinstance(group, Mapping):
            continue
        owners = {_text(value) for value in (group.get("chapter_ids") or []) if _text(value)}
        for raw in group.get("candidate_rows") or []:
            if not isinstance(raw, Mapping):
                continue
            paper_id = _canonical_paper_id(raw)
            if paper_id and owners:
                owners_by_paper.setdefault(paper_id, set()).update(owners)
        pending.extend(group.get("results") or [])

    # Production adaptive retrieval records ownership outside candidate_rows:
    # needs carry owner chapters and new_handles, while owner_content repeats
    # the resolved handles under each chapter.  Read both shapes so a derived
    # pool can add its actual new papers to the owning chapter.
    retrieval_loop = tool_result.get("retrieval_loop") if isinstance(tool_result.get("retrieval_loop"), Mapping) else {}
    for need in retrieval_loop.get("needs") or []:
        if not isinstance(need, Mapping):
            continue
        owners = need.get("owners") or need.get("chapter_ids") or []
        add_handles(need.get("new_handles") or need.get("source_handles") or [], owners)
    owner_content = retrieval_loop.get("owner_content") or {}
    if isinstance(owner_content, Mapping):
        for need_content in owner_content.values():
            if not isinstance(need_content, Mapping):
                continue
            for chapter_id, content in need_content.items():
                if not isinstance(content, Mapping):
                    continue
                add_handles(content.get("handles") or content.get("new_handles") or [], [chapter_id])

    # Some cached loop results expose the same ownership only through the
    # chapter material writer packet.  It is already chapter-scoped, so those
    # handles are safe to associate with that chapter.
    for chapter_id, materials in (tool_result.get("tool_materials_by_chapter") or {}).items():
        for material in materials or []:
            if isinstance(material, Mapping):
                add_handles(
                    material.get("sources") or material.get("source_handles") or [],
                    [chapter_id],
                )
    rows_by_paper = {
        _text(row.get("_paper_id")): row
        for row in pool_rows
        if _text(row.get("_paper_id"))
    }
    rows_by_handle = {
        _text(row.get("_source_handle")): row
        for row in pool_rows
        if _text(row.get("_source_handle"))
    }
    # Normalize production handles and paper IDs into the same key space.
    normalized_owner_map: dict[str, set[str]] = {}
    for raw_key, owners in owners_by_paper.items():
        row = rows_by_paper.get(raw_key) or rows_by_handle.get(raw_key)
        canonical = _text(row.get("_paper_id")) if row is not None else raw_key
        if canonical:
            normalized_owner_map.setdefault(canonical, set()).update(owners)
    owners_by_paper = normalized_owner_map
    output: list[dict[str, Any]] = []
    for raw in chapters:
        chapter = dict(raw)
        chapter_id = _text(chapter.get("chapter_id") or chapter.get("id"))
        if not chapter_id:
            output.append(chapter)
            continue
        existing_ids = chapter.get("source_ids") or chapter.get("paper_ids") or []
        if isinstance(existing_ids, str):
            existing_ids = [existing_ids]
        existing_handles = chapter.get("source_handles") or []
        if isinstance(existing_handles, str):
            existing_handles = [existing_handles]
        for paper_id, owners in owners_by_paper.items():
            if chapter_id not in owners:
                continue
            row = rows_by_paper.get(paper_id)
            if row is None:
                continue
            existing_ids = [*existing_ids, paper_id]
            handle = _text(row.get("_source_handle"))
            if handle:
                existing_handles = [*existing_handles, handle]
        chapter["source_ids"] = list(dict.fromkeys(_text(value) for value in existing_ids if _text(value)))
        chapter["source_handles"] = list(dict.fromkeys(_text(value) for value in existing_handles if _text(value)))
        output.append(chapter)
    return output


def _attach_case_groups(
    records: Sequence[Mapping[str, Any]],
    response: Mapping[str, Any],
    *,
    planning_revision: bool = False,
    body_case_additions: bool = False,
    candidate_rows: Sequence[Mapping[str, Any]] = (),
    read_materials: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Consume the case layer's response into the chapter records.

    Old mode keeps the established contract: accepted studies land directly in
    ``supporting_studies`` with their contribution text.  In planning-revision
    mode the BODY path sets ``body_case_additions=True`` after owner revision,
    restoring the established direct-append behavior.  The contribution is
    retained as writing use and the actual A/B/deep material is attached to the
    packet.  A handle with no material anywhere is not promoted to a case and
    nothing is fabricated.
    """

    result = json.loads(json.dumps(records, ensure_ascii=False, default=_json_default))
    selected_handles = list(dict.fromkeys(
        _text(study.get("source_handle"))
        for addition in response.get("additions") or [] if isinstance(addition, Mapping)
        for study in addition.get("studies") or [] if isinstance(study, Mapping)
        if _text(study.get("source_handle"))
    ))
    # Reuse the same identity-aware material resolution as case selection.
    # Selection and the writer both retain the full existing
    # reading, including useful partial or review-reported original material.
    all_sources = {
        _text(source.get("source_handle")): source
        for source in _case_material_rows(selected_handles, result, candidate_rows, read_materials or {})
        if source.get("paper_id") or _owner_material_has_content(source)
    }
    destinations = {f"{record['chapter']['chapter_id']}:{i + 1}": (record, unit)
                    for record in result for i, unit in enumerate(_chapter_units(record.get("chapter_plan") or {})) if isinstance(unit, dict)}
    for addition in response.get("additions") or []:
        destination = destinations.get(addition.get("unit_key"))
        if not destination:
            continue
        record, unit = destination
        if planning_revision and not body_case_additions:
            suggestions = unit.setdefault("case_suggestions", [])
            suggested_seen = {
                (_text(item.get("source_handle")), _text(item.get("proposed_use")))
                for item in suggestions if isinstance(item, Mapping)
            }
            established = _existing_study_texts(unit)
            packet_handles = {item.get("source_handle") for item in record.get("source_materials") or []}
            for study in addition.get("studies") or []:
                if not isinstance(study, Mapping):
                    continue
                handle = _text(study.get("source_handle"))
                proposed_use = _proposed_use_text(study)
                if not handle:
                    continue
                key = (handle, proposed_use)
                if key in suggested_seen or key in established:
                    # An exactly repeated use is not a new use; a distinct
                    # proposal for the same paper still reaches the owner.
                    continue
                source = all_sources.get(handle)
                suggestion = {
                    "source_handle": handle,
                    "proposed_use": proposed_use,
                    "material_available": source is not None and _owner_material_has_content(source),
                }
                if study.get("paper_id"):
                    suggestion["paper_id"] = _text(study.get("paper_id"))
                suggestions.append(suggestion)
                suggested_seen.add(key)
                if source is not None and handle not in packet_handles:
                    record["source_materials"].append(source); packet_handles.add(handle)
                    record.setdefault("source_identity_map", {})[handle] = {key2: source.get(key2) for key2 in ("paper_id", "title", "doi", "year")}
                    record["chapter"].setdefault("source_ids", []).append(source.get("paper_id"))
            continue
        studies = unit.setdefault("supporting_studies", [])
        # A source may already support a paragraph and still have a distinct
        # case use in the same unit.  Deduplicate only against established
        # case fields, rather than treating every paragraph source as an
        # existing case.
        existing_case_fields = {
            key: unit.get(key) or []
            for key in ("supporting_studies", "concrete_studies", "cases_and_sources", "cases_and_references")
        }
        existing = {
            _text(item.get("source_handle"))
            for item in _unit_study_records(existing_case_fields)
            if _text(item.get("source_handle"))
        }
        packet_handles = {item.get("source_handle") for item in record.get("source_materials") or []}
        for study in addition.get("studies") or []:
            if not isinstance(study, Mapping):
                continue
            handle = study.get("source_handle")
            source = all_sources.get(handle)
            current = next((item for item in record.get("source_materials") or []
                            if item.get("source_handle") == handle), None)
            if current is not None:
                if _owner_material_has_content(current):
                    # The same study may carry chapter-specific questions,
                    # conditions or limits. Never replace that context with
                    # another chapter's first source row.
                    source = current
                elif source is not None:
                    resolved, _ = _resolve_owner_source_materials(
                        source_materials=[current], chapter_plan={"source_handles": [handle]},
                        candidate_materials=[source],
                    )
                    source = resolved[0] if resolved else None
            if not source or not _owner_material_has_content(source) or handle in existing:
                continue
            stored_study = dict(study)
            # Old mode consumes contribution through the established
            # arrangement contract. Accept a proposed_use response from a
            # stale/cache-backed caller without dropping its case text.
            if not _text(stored_study.get("contribution")) and _text(stored_study.get("proposed_use")):
                stored_study["contribution"] = _text(stored_study.get("proposed_use"))
            studies.append(stored_study); existing.add(handle)
            if handle in packet_handles:
                record["source_materials"] = [
                    source if item.get("source_handle") == handle else item
                    for item in record["source_materials"]
                ]
            else:
                record.setdefault("source_materials", []).append(source); packet_handles.add(handle)
            record.setdefault("source_identity_map", {})[handle] = {
                key: source.get(key) for key in ("paper_id", "title", "doi", "year")
            }
            source_ids = record["chapter"].setdefault("source_ids", [])
            if source.get("paper_id") and source["paper_id"] not in source_ids:
                source_ids.append(source["paper_id"])
    return result


def _card_for_candidate(candidate: Mapping[str, Any]) -> dict[str, Any]:
    path = Path(str(candidate.get("card_path") or ""))
    if not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    return dict(value) if isinstance(value, Mapping) else {}


def _supply_local_citation_identity(value: Any, identity_map: Mapping[str, Any]) -> Any:
    if isinstance(value, list):
        return [_supply_local_citation_identity(item, identity_map) for item in value]
    if not isinstance(value, Mapping):
        return value
    result = {key: _supply_local_citation_identity(item, identity_map) for key, item in value.items()}
    handle = _text(result.get("source_handle") or result.get("reference_handle"))
    if handle and handle not in identity_map:
        handle = next((key for key, row in identity_map.items() if row.get("paper_id") == handle), handle)
    if handle in identity_map:
        if "source_handle" in result:
            result["source_handle"] = handle
        result["paper_id"] = identity_map[handle]["paper_id"]
    return result


def _write_jsonl(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        "".join(json.dumps(dict(row), ensure_ascii=False, separators=(",", ":"), default=_json_default) + "\n" for row in rows),
        encoding="utf-8",
        newline="\n",
    )
    os.replace(temporary, path)


def _snapshot_for_candidate(candidate: Mapping[str, Any]) -> Path | None:
    """Find an already-acquired snapshot through card, batch, or source-unit metadata."""
    card_path = Path(str(candidate.get("card_path") or ""))
    if not card_path.is_file():
        return None
    card = _card_for_candidate(candidate)
    material = card.get("material") if isinstance(card.get("material"), Mapping) else {}
    desired_id = _text(material.get("snapshot_id") or card.get("snapshot_id"))
    paper_id = _text(candidate.get("_paper_id") or _canonical_paper_id(candidate))
    declared_value = _text(candidate.get("snapshot_dir") or candidate.get("snapshot_path"))
    if declared_value:
        declared = Path(declared_value)
        if not declared.is_dir():
            return None
        declared_id = _snapshot_id(declared)
        if desired_id and declared_id and declared_id != desired_id:
            return None
        return declared.resolve()
    for parent in [card_path.parent, *card_path.parents]:
        source_unit_path = parent / "SOURCE_UNIT.json"
        if source_unit_path.is_file():
            try:
                unit = _read_json(source_unit_path)
            except ProgressivePlanError:
                unit = {}
            if isinstance(unit, Mapping):
                snapshot = Path(str(unit.get("snapshot_path") or ""))
                if not snapshot.is_absolute():
                    snapshot = source_unit_path.parent / snapshot
                if snapshot.is_dir() and (not desired_id or _snapshot_id(snapshot) in {"", desired_id}):
                    return snapshot.resolve()
        batch_path = parent / "BATCH_STATE.json"
        if batch_path.is_file():
            try:
                batch = _read_json(batch_path)
            except ProgressivePlanError:
                batch = {}
            items = batch.get("items") if isinstance(batch, Mapping) else {}
            if isinstance(items, Mapping):
                for item in items.values():
                    if not isinstance(item, Mapping):
                        continue
                    if paper_id and _text(item.get("paper_id")) != paper_id:
                        continue
                    snapshot = Path(str(item.get("snapshot_dir") or ""))
                    if not snapshot.is_absolute():
                        snapshot = batch_path.parent / snapshot
                    if not snapshot.is_dir():
                        continue
                    snapshot_id = _snapshot_id(snapshot)
                    if desired_id and snapshot_id and snapshot_id != desired_id:
                        continue
                    return snapshot.resolve()
    return None


def _snapshot_id(snapshot_dir: Path) -> str:
    for name in ("manifest.json", "SNAPSHOT_MANIFEST.json", "snapshot.json"):
        path = snapshot_dir / name
        if not path.is_file():
            continue
        try:
            payload = _read_json(path)
        except ProgressivePlanError:
            continue
        if isinstance(payload, Mapping):
            nested = payload.get("snapshot") if isinstance(payload.get("snapshot"), Mapping) else {}
            return _text(payload.get("snapshot_id") or nested.get("snapshot_id"))
    return ""


def _planning_index_file_sha(path: Path) -> str:
    """Hash one local material file without loading it into the prompt."""

    if not path.is_file():
        return ""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _planning_index_snapshot_fingerprint(snapshot: Path | None) -> dict[str, str]:
    if snapshot is None or not snapshot.is_dir():
        return {"path": "", "snapshot_id": "", "content_sha256": ""}
    files = ("manifest.json", "SNAPSHOT_MANIFEST.json", "snapshot.json")
    manifest = next((snapshot / name for name in files if (snapshot / name).is_file()), None)
    if manifest is None:
        manifest = next((snapshot / name for name in ("DOCUMENT_BLOCKS.jsonl", "READING_VIEW.md")
                         if (snapshot / name).is_file()), None)
    return {
        "path": str(snapshot.resolve()),
        "snapshot_id": _snapshot_id(snapshot),
        "content_sha256": _planning_index_file_sha(manifest) if manifest else "",
    }


def _supplement_material_rows(row: Mapping[str, Any]) -> list[dict[str, Any]]:
    values: list[Mapping[str, Any]] = []
    singular = row.get("supplement_gap_material")
    if isinstance(singular, Mapping) and singular:
        values.append(singular)
    for item in row.get("supplement_gap_materials") or ():
        if isinstance(item, Mapping) and item:
            values.append(item)
    output: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in values:
        key = json.dumps(dict(item), ensure_ascii=False, sort_keys=True, default=_json_default)
        if key in seen:
            continue
        seen.add(key)
        output.append(dict(item))
    return output


def _supplement_overlay_card(row: Mapping[str, Any], original: Path,
                             supplements: Sequence[Mapping[str, Any]], destination: Path) -> None:
    """Expose saved supporting review material through the existing card index.

    Supplement responses are already persisted on the pool row, but the search
    index only knows the card/snapshot/directed-reading channels.  A versioned
    local overlay keeps the original card untouched and lets ``build_index``
    index the saved supporting text through its normal card segments.
    """

    payload: dict[str, Any] = {}
    source_identity = _candidate_identity(row)
    original_is_compatible = True
    if original.is_file():
        try:
            loaded = _read_json(original)
        except (OSError, UnicodeError, ValueError):
            loaded = {}
        if isinstance(loaded, Mapping):
            # A supplement overlay may preserve a compatible card, but it
            # must never repair an identity mismatch by overwriting the
            # card's identity with the pool row.  Independent supplement
            # material remains eligible below.
            original_is_compatible = _saved_card_identity_conflict(source_identity, loaded) is None
            if original_is_compatible:
                payload = dict(loaded)
    identity = row.get("planning_view") if isinstance(row.get("planning_view"), Mapping) else {}
    paper_identity = identity.get("paper_identity") if isinstance(identity.get("paper_identity"), Mapping) else {}
    payload.setdefault("paper_identity", dict(paper_identity))
    if not isinstance(payload.get("paper_identity"), Mapping):
        payload["paper_identity"] = {}
    payload["paper_identity"] = {
        **dict(payload["paper_identity"]),
        "canonical_paper_id": _text(row.get("_paper_id") or _canonical_paper_id(row)),
        "title": _text(paper_identity.get("title") or row.get("title")),
        "doi": _text(paper_identity.get("doi") or row.get("doi")),
        "year": _text(paper_identity.get("year") or row.get("year")),
    }
    if not isinstance(payload.get("material"), Mapping):
        payload["material"] = {
            "declared_content_depth": _text(
                (row.get("_b_summary") or {}).get("declared_content_depth")
                if isinstance(row.get("_b_summary"), Mapping) else ""
            ) or _text(identity.get("declared_content_depth")),
            "material_scope": _text(identity.get("material_scope")),
        }
    review = payload.get("review_planning") if isinstance(payload.get("review_planning"), Mapping) else {}
    review = dict(review)
    entries = [dict(item) for item in review.get("broader_review_uses") or () if isinstance(item, Mapping)]
    existing_materials = {
        _text(item.get("material")) for item in entries if isinstance(item, Mapping) and _text(item.get("material"))
    }
    for item in supplements:
        material_parts = [
            _text(item.get(key)) for key in ("useful_material", "auxiliary_material", "evidence", "limitations")
            if _text(item.get(key))
        ]
        material = "\n".join(dict.fromkeys(material_parts)).strip()
        if not material or material in existing_materials:
            continue
        purpose = _text(item.get("outline_action") or item.get("remaining_gap"))
        entries.append({
            "connection_to_review": _text(item.get("gap_id")) or "saved supporting review material",
            "material": material,
            "purpose": purpose,
        })
        existing_materials.add(material)
    review["broader_review_uses"] = entries
    payload["review_planning"] = review
    if not payload.get("planning_view") and isinstance(identity, Mapping):
        payload["planning_view"] = dict(identity)
    destination.parent.mkdir(parents=True, exist_ok=True)
    _atomic_json(destination, payload)


def _prepare_default_planning_index_inputs(
    pool_rows: Sequence[Mapping[str, Any]], source_root: Path, *, write_overlays: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], tuple[Path, ...], tuple[Path, ...],
           dict[str, str], dict[str, str], str]:
    """Normalize pool rows and collect the roots consumed by ``build_index``."""

    normalized: list[dict[str, Any]] = []
    identities: dict[str, dict[str, Any]] = {}
    snapshot_roots: set[Path] = set()
    directed_roots: set[Path] = set()
    snapshot_paths: dict[str, str] = {}
    directed_paths: dict[str, str] = {}
    fingerprint_rows: list[dict[str, Any]] = []
    for position, raw in enumerate(pool_rows, start=1):
        if not isinstance(raw, Mapping):
            raise ProgressivePlanError("local_index_pool_row_not_object")
        row = dict(raw)
        paper_id = _text(row.get("_paper_id") or _canonical_paper_id(row) or row.get("paper_id"))
        if not paper_id:
            raise ProgressivePlanError("local_index_pool_identity_missing")
        handle = _text(row.get("_source_handle")) or f"P{position:04d}"
        row["paper_id"] = paper_id
        row["_paper_id"] = paper_id
        row["_source_handle"] = handle
        row["_b_summary"] = row.get("_b_summary") or _compact_b_record(row)
        original_card = Path(str(row.get("card_path") or ""))
        # The pool row's declared snapshot is authoritative when present.
        # Only fall back to SOURCE_UNIT/BATCH_STATE metadata when the row has
        # no usable declaration; never let a broad root silently select an
        # older same-paper snapshot.
        declared_value = _text(row.get("snapshot_dir") or row.get("snapshot_path"))
        declared_snapshot = Path(declared_value)
        snapshot = (declared_snapshot.resolve() if declared_value and declared_snapshot.is_dir()
                    else _snapshot_for_candidate(row))
        snapshot_fingerprint = _planning_index_snapshot_fingerprint(snapshot)
        snapshot_paths[paper_id] = str(snapshot) if snapshot is not None else ""
        if snapshot is not None:
            snapshot_roots.add(snapshot.parent.parent)
        direct = Path(str(row.get("directed_reading_path") or ""))
        directed_paths[paper_id] = str(direct.resolve()) if direct.is_file() else ""
        if direct.is_file():
            directed_roots.add(direct.parent.parent)
        supplements = _supplement_material_rows(row)
        card_path = original_card
        original_card_payload = _card_for_candidate(row) if original_card.is_file() else {}
        card_identity_conflict = bool(
            original_card_payload and _saved_card_identity_conflict(_candidate_identity(row), original_card_payload) is not None
        )
        if card_identity_conflict:
            # Keep the source identity in the pool row, but quarantine the
            # contradictory card channel.  Snapshot/direct/supplement
            # channels are independent and remain usable.
            card_path = Path("")
            row["card_path"] = ""
        if supplements:
            card_key = hashlib.sha256(paper_id.encode("utf-8")).hexdigest()[:32]
            card_path = source_root / "cards" / f"{card_key}.json"
            if write_overlays:
                _supplement_overlay_card(row, original_card, supplements, card_path)
            row["card_path"] = str(card_path)
        compact = row.get("_b_summary") if isinstance(row.get("_b_summary"), Mapping) else _compact_b_record(row)
        planning = row.get("planning_view") if isinstance(row.get("planning_view"), Mapping) else {}
        identity = planning.get("paper_identity") if isinstance(planning.get("paper_identity"), Mapping) else {}
        identities[handle] = {
            "paper_id": paper_id,
            "card_path": str(card_path) if str(card_path) not in {"", "."} else "",
            "title": _text(identity.get("title") or compact.get("title") or row.get("title")),
            "doi": _text(identity.get("doi") or compact.get("doi") or row.get("doi")),
            "year": _text(identity.get("year") or compact.get("year") or row.get("year")),
        }
        normalized.append(row)
        fingerprint_rows.append({
            "paper_id": paper_id,
            "source_handle": handle,
            "card_sha256": _planning_index_file_sha(original_card),
            "snapshot": {
                "path": snapshot_fingerprint.get("path", ""),
                "snapshot_id": snapshot_fingerprint.get("snapshot_id", ""),
                "content_sha256": snapshot_fingerprint.get("content_sha256", ""),
            },
            # Pool summaries and generated routing paths are not indexed
            # evidence.  The card/snapshot/direct-reading hashes plus the
            # stable supplement material fingerprint describe what the index
            # actually searches and remain stable across phase output dirs.
            "supplement": _supplement_material_fingerprints(row),
            "directed_reading_path": str(direct.resolve()) if direct.is_file() else "",
            "directed_reading_sha256": _planning_index_file_sha(direct),
            "card_identity_conflict": card_identity_conflict,
        })
    signature = hashlib.sha256(json.dumps(
        fingerprint_rows, ensure_ascii=False, sort_keys=True, default=_json_default
    ).encode("utf-8")).hexdigest()
    return (normalized, identities, tuple(sorted(snapshot_roots, key=str)),
            tuple(sorted(directed_roots, key=str)), snapshot_paths, directed_paths, signature)


def _default_planning_index_meta_path(index_path: Path) -> Path:
    return index_path.with_name(index_path.name + ".meta.json")


def _default_planning_index_failure_path(index_path: Path) -> Path:
    return index_path.with_name(index_path.name + ".FAILURE.json")


def _archive_default_planning_index(index_path: Path, meta_path: Path) -> None:
    existing = [Path(str(index_path) + suffix) for suffix in ("", "-wal", "-shm", "-journal")]
    if not any(path.exists() for path in existing) and not meta_path.is_file():
        return
    archive_root = index_path.parent / "planning_material_index_history"
    archive_root.mkdir(parents=True, exist_ok=True)
    old_signature = ""
    if meta_path.is_file():
        try:
            metadata = _read_json(meta_path)
        except (OSError, UnicodeError, ValueError):
            metadata = {}
        if isinstance(metadata, Mapping):
            old_signature = _text(metadata.get("source_signature"))[:16]
    label = old_signature or str(time.time_ns())
    archive_base = archive_root / f"{index_path.stem}.{label}{index_path.suffix}"
    if any(Path(str(archive_base) + suffix).exists() for suffix in ("", "-wal", "-shm", "-journal")):
        archive_base = archive_root / f"{index_path.stem}.{label}.{time.time_ns()}{index_path.suffix}"
    for suffix in ("", "-wal", "-shm", "-journal"):
        source = Path(str(index_path) + suffix)
        if source.exists():
            os.replace(source, Path(str(archive_base) + suffix))
    if meta_path.is_file():
        os.replace(meta_path, archive_root / (archive_base.name + ".meta.json"))


def _move_sqlite_bundle(source: Path, target: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        path = Path(str(source) + suffix)
        if path.exists():
            os.replace(path, Path(str(target) + suffix))


def _remove_sqlite_bundle(path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            Path(str(path) + suffix).unlink(missing_ok=True)
        except OSError:
            pass


def _ensure_default_planning_material_index(
    config: ProgressivePlannerConfig,
    pool_rows: Sequence[Mapping[str, Any]],
    *,
    index_path: str | Path | None = None,
) -> Path:
    """Create/update the managed default local index without touching user indexes."""

    if index_path is not None:
        return Path(index_path)
    target = config.output_dir / "planning_material_index.sqlite"
    metadata_path = _default_planning_index_meta_path(target)
    rows = [dict(row) for row in pool_rows if isinstance(row, Mapping)]
    if not rows:
        _archive_default_planning_index(target, metadata_path)
        return target
    source_root = config.output_dir / "planning_material_index_sources"
    # The signature is computed while preparing the versioned local source
    # files.  Build failures are recorded and raised; they must not become an
    # apparently empty local index followed by a paid external search.
    source_root.mkdir(parents=True, exist_ok=True)
    failure_path = _default_planning_index_failure_path(target)
    try:
        normalized, identities, snapshot_roots, directed_roots, snapshot_paths, directed_paths, signature = _prepare_default_planning_index_inputs(
            rows, source_root, write_overlays=False
        )
        version_root = source_root / signature
        version_root.mkdir(parents=True, exist_ok=True)
        # Recreate supplement overlays under the stable version directory.  This is
        # a generated source projection; original cards and snapshots are untouched.
        normalized, identities, snapshot_roots, directed_roots, snapshot_paths, directed_paths, signature = _prepare_default_planning_index_inputs(
            rows, version_root, write_overlays=True
        )
    except Exception as exc:
        try:
            _atomic_json(failure_path, {
                "status": "failed",
                "schema_version": "optomind.progressive_review_plan.default_local_index.v1",
                "source_signature": "",
                "error_type": type(exc).__name__,
                "error": str(exc)[:1000],
            })
        except OSError:
            pass
        raise ProgressivePlanError("default_planning_material_index_failed:" + type(exc).__name__) from exc
    pool_path = version_root / "POOL.jsonl"
    identity_path = version_root / "IDENTITIES.json"
    if not pool_path.is_file():
        _write_jsonl(pool_path, normalized)
    if not identity_path.is_file():
        _atomic_json(identity_path, {"source_identity_map": identities})

    from .planning_material_search import PlanningMaterialIndex, SearchIndexConfig, build_index

    if target.is_file() and metadata_path.is_file():
        try:
            existing_meta = _read_json(metadata_path)
            # This is the program-managed default index.  A cache hit must
            # still enter the write path once when a v2 database is restored:
            # v2 FTS rows lack the v3 non-ASCII anchors, so a read-only counts
            # check would silently return an index that cannot serve those
            # queries.  Explicit user indexes returned above are never opened.
            with PlanningMaterialIndex(target) as existing_index:
                existing_index.counts()
            if isinstance(existing_meta, Mapping) and existing_meta.get("source_signature") == signature:
                return target
        except Exception:
            pass

    temporary = target.with_name(f".{target.name}.{signature[:16]}.{time.time_ns()}.tmp")
    try:
        report = build_index(SearchIndexConfig(
            topic_id=config.topic_id,
            index_path=temporary,
            pool_path=pool_path,
            identity_map_path=identity_path,
            snapshot_roots=snapshot_roots,
            directed_roots=directed_roots,
            snapshot_paths=snapshot_paths,
            directed_paths=directed_paths,
        ))
        _archive_default_planning_index(target, metadata_path)
        _move_sqlite_bundle(temporary, target)
        _atomic_json(metadata_path, {
            "status": "ready",
            "schema_version": "optomind.progressive_review_plan.default_local_index.v1",
            "source_signature": signature,
            "source_root": str(version_root.resolve()),
            "pool_rows": len(normalized),
            "build_report": report.to_dict() if hasattr(report, "to_dict") else report,
        })
        try:
            failure_path.unlink(missing_ok=True)
        except OSError:
            pass
        return target
    except Exception as exc:
        _remove_sqlite_bundle(temporary)
        try:
            _atomic_json(failure_path, {
                "status": "failed",
                "schema_version": "optomind.progressive_review_plan.default_local_index.v1",
                "source_signature": signature,
                "error_type": type(exc).__name__,
                "error": str(exc)[:1000],
            })
        except OSError:
            pass
        raise ProgressivePlanError("default_planning_material_index_failed:" + type(exc).__name__) from exc


def _candidate_identity(candidate: Mapping[str, Any]) -> dict[str, Any]:
    planning = candidate.get("planning_view") if isinstance(candidate.get("planning_view"), Mapping) else {}
    identity = planning.get("paper_identity") if isinstance(planning.get("paper_identity"), Mapping) else {}
    return {**dict(identity), **{key: candidate[key] for key in ("paper_id", "canonical_paper_id", "doi", "title") if candidate.get(key)},
            "paper_id": _text(candidate.get("_paper_id") or _canonical_paper_id(candidate))}


def _directed_source_state(
    candidate: Mapping[str, Any],
    *,
    include_unprojected: bool = False,
) -> dict[str, Any]:
    """Current readable content, independent of directories and snapshot names."""
    from .directed_reading import sha256_value
    from .practical_materials import load_practical_material

    identity = _candidate_identity(candidate)
    result = {"paper_identity": identity, "source_hash": ""}
    card = _card_for_candidate(candidate)
    if _saved_card_identity_conflict(identity, card) is not None:
        return {**result, "material_identity_conflict": True}
    snapshot = _snapshot_for_candidate(candidate)
    if snapshot is None:
        return result
    for name in ("manifest.json", "SNAPSHOT_MANIFEST.json", "snapshot.json"):
        path = snapshot / name
        if path.is_file():
            try:
                manifest = _read_json(path)
            except ProgressivePlanError:
                continue
            if isinstance(manifest, Mapping) and _saved_card_identity_conflict(identity, manifest) is not None:
                return {**result, "material_identity_conflict": True}
    try:
        result["source_hash"] = sha256_value(load_practical_material(snapshot, formula_view=True))
        if include_unprojected:
            # A formula display conversion is a derived prompt view.  Keep the
            # old raw-view hash available only for the explicit compatibility
            # check; the normal source state and need signature remain stable.
            result["unprojected_source_hash"] = sha256_value(
                load_practical_material(snapshot, formula_view=False)
            )
    except (OSError, UnicodeError, ValueError):
        pass
    return result


def _prior_read_source_hash(material: Mapping[str, Any]) -> str:
    """Recover legacy practical content proof from its already-saved prompt."""
    from .directed_reading import sha256_value

    digest = _text(material.get("source_hash"))
    if digest:
        return digest
    origin = _text(material.get("reused_from"))
    if not origin:
        return ""
    prompt_path = Path(origin).parent / "PROMPT.json"
    if not prompt_path.is_file():
        return ""
    try:
        prompt = _read_json(prompt_path)
        for row in prompt.get("messages") or []:
            if row.get("role") != "user":
                continue
            payload = json.loads(row.get("content") or "{}")
            if isinstance(payload, Mapping) and "source_material" in payload and "optional_bibliography" in payload:
                return sha256_value({"body": payload["source_material"], "references": payload["optional_bibliography"]})
    except (ProgressivePlanError, TypeError, ValueError, AttributeError):
        pass
    return ""


def _prior_read_source_compatible(candidate: Mapping[str, Any], material: Mapping[str, Any]) -> bool:
    identity = _candidate_identity(candidate)
    if _saved_card_identity_conflict(identity, material) is not None:
        return False
    # A review-derived account remains usable without its own snapshot, but
    # its presence alone is not proof that an earlier task answer is unchanged.
    current = _directed_source_state(candidate, include_unprojected=True)
    if current.get("material_identity_conflict"):
        return False
    previous = _prior_read_source_hash(material)
    if previous and current["source_hash"] and previous == current["source_hash"]:
        return True
    # Permit only the known derived-view migration.  The current projected
    # hash must differ, while the exact raw-view hash must equal the saved
    # proof. Missing old proof, changed source material, and failed reads do
    # not enter this path.
    return bool(
        previous
        and current.get("source_hash")
        and current.get("unprojected_source_hash")
        and previous != current["source_hash"]
        and previous == current["unprojected_source_hash"]
    )


def load_prior_readings(paths: Sequence[str | Path], pool_rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Load explicitly supplied practical reading outputs that match this pool."""
    pool_by_id = {str(row.get("_paper_id") or _canonical_paper_id(row)): row for row in pool_rows}
    candidates: list[Path] = []
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            candidates.extend(path.rglob("DIRECTED_READING.json"))
        elif path.is_file():
            candidates.append(path)
    output: dict[str, dict[str, Any]] = {}
    for path in candidates:
        try:
            raw = _read_json(path)
        except ProgressivePlanError:
            continue
        if not isinstance(raw, Mapping):
            continue
        artifact = raw.get("output") if isinstance(raw.get("output"), Mapping) else raw
        identity = artifact.get("paper_identity") if isinstance(artifact.get("paper_identity"), Mapping) else {}
        paper_id = _text(artifact.get("paper_id") or artifact.get("canonical_paper_id") or identity.get("canonical_paper_id"))
        if paper_id not in pool_by_id:
            continue
        pool = pool_by_id[paper_id]
        if _saved_card_identity_conflict(_candidate_identity(pool), artifact) is not None:
            continue
        planning = pool.get("planning_view") if isinstance(pool.get("planning_view"), Mapping) else {}
        pool_identity = planning.get("paper_identity") if isinstance(planning.get("paper_identity"), Mapping) else {}
        expected_title = _text(pool_identity.get("title") or pool.get("title"))
        actual_title = _text(identity.get("title") or artifact.get("paper_title") or artifact.get("title"))
        if expected_title and actual_title and expected_title.casefold() != actual_title.casefold():
            continue
        value = dict(artifact)
        value["paper_id"] = paper_id
        value.setdefault("paper_title", expected_title)
        value["reused_from"] = str(path.resolve())
        source_hash = _prior_read_source_hash(value)
        if source_hash:
            value["source_hash"] = source_hash
        input_path = path.parent / "INPUT.json"
        if not _material_task_signature(value) and input_path.is_file():
            try:
                saved_input = _read_json(input_path)
            except ProgressivePlanError:
                saved_input = {}
            saved_task = saved_input.get("task") if isinstance(saved_input, Mapping) else None
            if (isinstance(saved_task, Mapping) and saved_task.get("questions") and saved_task.get("required_outputs")
                    and _text(saved_input.get("paper_id")) == paper_id
                    and saved_input.get("task_id") == value.get("task_id")):
                value["_progressive_task_signature"] = _directed_task_signature({
                    **dict(saved_task), "knowledge_gaps": saved_task.get("gap_keys") or [],
                })
        output[paper_id] = value
    return list(output.values())


def _supplement_recovery_base_compatibility(old_path: Path, current_path: Path, gap_id: str) -> dict[str, Any] | None:
    """Allow only unchanged material plus append-only notes for other gaps."""
    from .planning_supplement import _load_pool

    old_bytes, old_rows = _load_pool(old_path)
    current_bytes, current_rows = _load_pool(current_path)
    if [_canonical_paper_id(row) for row in old_rows] != [_canonical_paper_id(row) for row in current_rows]:
        return None
    changed = []
    for old, current in zip(old_rows, current_rows):
        if old == current:
            continue
        if ({key: value for key, value in old.items() if key != "supplement_gap_materials"}
                != {key: value for key, value in current.items() if key != "supplement_gap_materials"}):
            return None
        before, after = old.get("supplement_gap_materials", []), current.get("supplement_gap_materials", [])
        if (not isinstance(before, list) or not isinstance(after, list) or len(after) <= len(before)
                or after[:len(before)] != before
                or any(not isinstance(item, Mapping) or not _text(item.get("gap_id"))
                       or _text(item.get("gap_id")) == gap_id for item in after[len(before):])):
            return None
        changed.append(_canonical_paper_id(old))
    return {"original_base_sha256": hashlib.sha256(old_bytes).hexdigest(),
            "current_base_sha256": hashlib.sha256(current_bytes).hexdigest(), "other_gap_append_paper_ids": changed}


def _rebase_revalidated_supplement_pool(
    config: ProgressivePlannerConfig, original_base: Path, base_path: Path, derived: Path,
    sidecar: Path, compatibility: Mapping[str, Any],
) -> tuple[Path, Path, dict[str, Any]]:
    """Merge only the saved sidecar's three-way delta into the current base."""
    from .planning_supplement import _load_pool

    _, old_rows = _load_pool(original_base)
    _, saved_rows = _load_pool(derived)
    old_by_id = {_canonical_paper_id(row): row for row in old_rows}
    if [_canonical_paper_id(row) for row in saved_rows[:len(old_rows)]] != list(old_by_id):
        raise ProgressivePlanError("supplement_revalidation_derived_identity_changed")
    delta = [row for row in saved_rows if old_by_id.get(_canonical_paper_id(row)) != row]
    current = load_planning_pool(base_path)
    current_by_id = {row["_paper_id"]: row for row in current}
    handles = {row["_paper_id"]: row["_source_handle"] for row in current}
    attempts = {}
    for row in delta:
        paper_id = _canonical_paper_id(row)
        before = old_by_id.get(paper_id, {})
        now = current_by_id.get(paper_id)
        if before and any(before.get(key) != row.get(key) for key in (set(before) | set(row)) - {"supplement_gap_materials", "supplement_attempts"}):
            raise ProgressivePlanError("supplement_revalidation_rebase_unsupported_delta:" + paper_id)
        # An unrelated note append may coexist; any overlapping changed field
        # must still equal the saved base (or the already-applied delta).
        for key in set(before) | set(row):
            if before.get(key) != row.get(key) and now is not None and now.get(key) not in (before.get(key), row.get(key)):
                raise ProgressivePlanError("supplement_revalidation_rebase_conflict:" + paper_id + ":" + key)
        if "supplement_attempts" in row:
            if not isinstance(row["supplement_attempts"], list):
                raise ProgressivePlanError("supplement_revalidation_attempts_invalid")
            attempts[paper_id] = row["supplement_attempts"]
    _merge_supplement_pool_updates(current, {"supplement_results": [{"candidate_rows": delta}]}, preserve_current_material=True)
    for paper_id, values in attempts.items():
        target = next(row for row in current if row["_paper_id"] == paper_id)
        previous = list(target.get("supplement_attempts") or [])
        target["supplement_attempts"] = previous + [item for item in values if item not in previous]
    if {row["_paper_id"]: row["_source_handle"] for row in current if row["_paper_id"] in handles} != handles:
        raise ProgressivePlanError("supplement_revalidation_rebase_handles_changed")
    identity = {**compatibility, "sidecar_sha256": hashlib.sha256(sidecar.read_bytes()).hexdigest(),
                "saved_derived_pool_sha256": hashlib.sha256(derived.read_bytes()).hexdigest()}
    root = config.output_dir / "supplement_rebases" / _authority_digest(identity)
    rebased, receipt = root / "PLANNING_POOL.jsonl", root / "REBASE_RECEIPT.json"
    _write_jsonl(rebased, [{key: value for key, value in row.items() if not key.startswith("_")} for row in current])
    _atomic_json(receipt, {**identity, "sidecar_path": str(sidecar), "original_base_path": str(original_base),
        "current_base_path": str(base_path), "saved_derived_pool_path": str(derived), "rebased_pool_path": str(rebased),
        "rebased_pool_sha256": hashlib.sha256(rebased.read_bytes()).hexdigest(),
        "attempt_deltas_sha256": _authority_digest(attempts),
        "delta_paper_ids": [_canonical_paper_id(row) for row in delta], "existing_identity_count": len(handles),
        "existing_handles_preserved": True, "model_call": False, "network_call": False, "card_call": False, "acquisition_call": False})
    return rebased, receipt, attempts


def _revalidated_supplement_result(
    config: ProgressivePlannerConfig, request: Mapping[str, Any], base_path: Path, phase_root: Path,
) -> dict[str, Any] | None:
    """Adopt an explicitly named local sidecar or block repurchasing saved work."""
    from .planning_supplement import PlanningSupplementRequest, _load_plan

    def semantic_request(value: Mapping[str, Any]) -> dict[str, Any]:
        normalized = PlanningSupplementRequest.from_mapping(value).to_dict()
        # Storage routes are independently checked by base/plan contracts below.
        # New code/source bindings are not scientific differences.
        normalized.pop("base_pool_path", None)
        normalized.pop("plan_path", None)
        return normalized

    gap_id = _safe_id(request.get("gap_id"))
    recovered = []
    for sidecar in config.supplement_revalidation_paths:
        sidecar = Path(sidecar).resolve()
        if sidecar.name != "SUPPLEMENT_INDEX.json" or sidecar.parent.parent.name != "judgment_revalidations":
            raise ProgressivePlanError("supplement_revalidation_sidecar_path_invalid")
        index = _read_json(sidecar)
        if not isinstance(index, Mapping):
            raise ProgressivePlanError("supplement_revalidation_index_invalid")
        if index.get("gap_id") != request.get("gap_id") or index.get("topic_id") != config.topic_id:
            continue
        attempt = sidecar.parent.parent.parent
        original_request_path = attempt / "REQUEST.json"
        saved_request = _read_json(original_request_path)
        if not isinstance(saved_request, Mapping):
            raise ProgressivePlanError("supplement_revalidation_request_invalid")
        source = index.get("revalidation_source") or {}
        original_base = attempt / "BASE_PLANNING_POOL.jsonl"
        if (source.get("request_sha256") != hashlib.sha256(original_request_path.read_bytes()).hexdigest()
                or source.get("base_pool_sha256") != hashlib.sha256(original_base.read_bytes()).hexdigest()):
            raise ProgressivePlanError("supplement_revalidation_base_or_request_hash_mismatch")
        if semantic_request(saved_request) != semantic_request(request):
            # New scientific work may share a routing ID. It cannot adopt this
            # sidecar, but an old ID must not permanently forbid a new question,
            # query direction or changed material pool.
            continue
        compatibility = _supplement_recovery_base_compatibility(original_base, base_path, gap_id)
        if compatibility is None:
            continue
        saved_plan_audit = _read_json(attempt / "PLAN_SOURCE_AUDIT.json")
        _, current_plan_report = _load_plan(config.plan_path)
        current_plan_audit = current_plan_report.get("source_audit") or {}
        if (not saved_plan_audit.get("source_sha256") or source.get("plan_source_audit") != saved_plan_audit
                or current_plan_audit.get("source_sha256") != saved_plan_audit.get("source_sha256")):
            raise ProgressivePlanError("supplement_revalidation_plan_mismatch")
        history = index.get("revalidation_history") or []
        audit_path = attempt / str(history[-1].get("audit_path") or "") if history else Path()
        if not audit_path.is_file() or audit_path.resolve().parent != sidecar.parent:
            raise ProgressivePlanError("supplement_revalidation_audit_missing")
        audit = _read_json(audit_path)
        derived = Path(str(index.get("derived_pool_path") or ""))
        if (not derived.is_file() or derived.resolve().parent != sidecar.parent
                or audit.get("source_artifacts") != source
                or audit.get("index_content_sha256") != _authority_digest(index)
                or audit.get("current_pool_sha256") != hashlib.sha256(derived.read_bytes()).hexdigest()
                or any(audit.get(key) is not False for key in ("model_call", "network_call", "card_call", "acquisition_call"))):
            raise ProgressivePlanError("supplement_revalidation_sidecar_integrity_invalid")
        judgment = index.get("fulfillment_judgment") or {}
        if judgment.get("status") not in {"fulfilled", "partial", "unmet", "unjudgeable"}:
            raise ProgressivePlanError("supplement_revalidation_judgment_invalid")
        rebase = {}
        if compatibility["original_base_sha256"] != compatibility["current_base_sha256"]:
            derived, receipt, attempts = _rebase_revalidated_supplement_pool(config, original_base, base_path, derived, sidecar, compatibility)
            rebase = {"revalidation_rebase_receipt": str(receipt), "revalidated_attempt_deltas": attempts}
        recovered.append({"status": judgment["status"], "outcome": judgment.get("outcome"),
            "execution_status": index.get("execution_status"), "fulfillment_judgment": judgment,
            "substantive_gap_status": index.get("substantive_gap_status"), "material_ready": index.get("material_ready"),
            "source_units": index.get("source_units") or [], "citation_anchors": index.get("citation_anchors") or [],
            "derived_pool_path": str(derived), "output_dir": str(attempt), "revalidation_sidecar": str(sidecar),
            "incomplete_source_units": index.get("incomplete_source_units") or [],
            "unprocessed_selected_candidates": index.get("unprocessed_selected_candidates") or [],
            "replayed_saved_attempt": True, "network_call": False, "model_call": False, "card_call": False, "acquisition_call": False, **rebase})
    if len(recovered) > 1:
        raise ProgressivePlanError("supplement_revalidation_multiple_matching_sidecars")
    if recovered:
        return recovered[0]
    # Only this run's named gap attempts are inspected. Their existence is an
    # interruption boundary, not authorization for another search/selection.
    paths = set(config.output_dir.glob("**/supplements/" + gap_id + "/attempt-*/REQUEST.json"))
    paths.update((phase_root / "supplements" / gap_id).glob("attempt-*/REQUEST.json"))
    for path in paths:
        if ((path.parent / "SUPPLEMENT_INDEX.json").is_file() or not (
                (path.parent / "SEARCH_HITS.jsonl").is_file()
                or any((path.parent / "source_units").glob("*/SOURCE_UNIT.json")))):
            continue
        saved = _read_json(path)
        old_base = path.parent / "BASE_PLANNING_POOL.jsonl"
        if (isinstance(saved, Mapping) and semantic_request(saved) == semantic_request(request)
                and old_base.is_file() and _supplement_recovery_base_compatibility(old_base, base_path, gap_id) is not None):
            raise ProgressivePlanError("saved_interrupted_supplement_requires_explicit_revalidation:" + str(path.parent))
    return None


def make_planning_supplement_runner(
    config: ProgressivePlannerConfig,
    *,
    key_file: str | Path,
    budget_ledger_path: str | Path,
    budget_limit_cny: float,
    local_index_path: str | Path | None = None,
    allow_external: bool = True,
    acquirer_factory: Callable[[Path], Any] | None = None,
    deadline_seconds: float | None = None,
    request_timeout_seconds: float | None = None,
) -> Callable[..., Mapping[str, Any]]:
    """Build a callable adapter over the existing practical supplement path.

    Work order 02 makes this local-first: every gap is triaged against the
    already-registered local material before any provider is contacted.  A gap
    whose local material is insufficient keeps its external request for work
    order 03 instead of silently triggering a retrieval here.
    """
    def run(gaps: Sequence[Mapping[str, Any]], **context: Any) -> Mapping[str, Any]:
        if not gaps:
            return {"status": "not_requested", "results": []}
        from .material_acquisition import AcquisitionConfig, MaterialAcquirer
        from .paper_reading_card import run_paper_reading_card
        from .planning_supplement import (
            CompositeS2OpenAlexGateway, QwenCandidateSelector, run_gap_local_triage,
            run_planning_supplement, run_qwen_fulfillment_judge, allocate_supplement_attempt,
        )
        from .planning_material_triage import QwenLocalTriageJudge
        from ...s2_intelligence_gateway import S2IntelligenceGateway, S2Transport
        from tools.academic_backends.openalex_backend import OpenAlexBackend

        phase_root = Path(context.get("output_dir") or config.output_dir / str(context.get("phase") or "tools"))
        inputs_root = phase_root / "tool_inputs"
        base_path = inputs_root / "MERGED_PLANNING_POOL.jsonl"
        input_rows = []
        for row in context.get("pool_rows") or []:
            if isinstance(row, Mapping):
                input_rows.append({key: value for key, value in row.items() if not key.startswith("_")})
        _write_jsonl(base_path, input_rows)
        index_path = Path(local_index_path) if local_index_path else (
            config.output_dir / "planning_material_index.sqlite"
        )
        if local_index_path is None and not context.get("skip_local_triage"):
            index_path = _ensure_default_planning_material_index(
                config, context.get("pool_rows") or (), index_path=None
            )
        local_judge = QwenLocalTriageJudge(
            key_file=key_file, budget_ledger_path=budget_ledger_path,
            budget_limit_cny=float(budget_limit_cny), model=config.material_triage_model,
            timeout_seconds=config.timeout_seconds,
            raw_response_dir=phase_root / "_llm_response_cache",
        ) if Path(key_file).is_file() else None
        user_scope = _text((context.get("plan") or {}).get("research_question") or (context.get("plan") or {}).get("question_en") or (context.get("plan") or {}).get("question")) or _text(config.topic_id)
        local_triage: list[dict[str, Any]] = []
        remaining: list[Mapping[str, Any]] = []
        if context.get("skip_local_triage"):
            remaining = list(gaps)
        else:
            for gap in gaps:
                if not index_path.is_file():
                    remaining.append(gap)
                    continue
                gap_id = _safe_id(gap.get("gap_id") or f"gap_{len(local_triage) + 1:02d}")
                try:
                    triage = run_gap_local_triage(
                        {**dict(gap), "gap_id": gap_id},
                        index_path=index_path,
                        user_scope=user_scope,
                        judge=local_judge,
                        output_dir=phase_root / "local_triage" / gap_id,
                        read_local=True,
                        source_handle_map=context.get("source_handle_map") or {},
                        cache_dir=config.output_dir / "local_lookup",
                        retry_failed=gap.get("retry_empty_result") is True,
                    )
                except Exception as exc:  # local triage failure must not hide the gap
                    local_triage.append({"gap_id": gap_id, "decision": "triage_failed", "error": type(exc).__name__})
                    remaining.append(gap)
                    continue
                local_triage.append(triage)
                if triage.get("decision") == "external_research" and not triage.get("provider_failed"):
                    remaining.append(gap)
        if not remaining:
            return {"status": "local_triage_failed" if any(row.get("provider_failed") for row in local_triage) else "local_material_ready",
                    "results": [], "local_triage": local_triage}
        if not allow_external:
            return {
                "status": "external_research_required",
                "results": [],
                "local_triage": local_triage,
                "pending_gaps": [str(gap.get("gap_id") or "") for gap in remaining],
            }
        live_dependencies = None

        def reuse_material(*, record: Mapping[str, Any], pool_rows: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
            paper_id = _text(record.get("canonical_paper_id") or record.get("paper_id"))
            candidate = next((row for row in pool_rows if _text(row.get("paper_id") or row.get("_paper_id")) == paper_id), None)
            if candidate is None:
                # Search providers may identify a paper with a different
                # provider handle (for example OpenAlex vs CorpusId).  The
                # supplement identity audit already treats a unique DOI as a
                # verified match; use that same stable identity here so an
                # existing local snapshot/card is reused instead of fetched
                # again.  Keep this fallback deliberately narrow: DOI only,
                # and only when there is exactly one pool match.
                from .material_acquisition import normalize_doi

                record_doi = normalize_doi(record.get("doi"))
                if record_doi:
                    doi_matches = []
                    for row in pool_rows:
                        view = row.get("planning_view") if isinstance(row.get("planning_view"), Mapping) else {}
                        identity = view.get("paper_identity") if isinstance(view.get("paper_identity"), Mapping) else {}
                        row_doi = normalize_doi(row.get("doi") or identity.get("doi"))
                        if row_doi == record_doi:
                            doi_matches.append(row)
                    if len(doi_matches) == 1:
                        candidate = doi_matches[0]
            if not isinstance(candidate, Mapping):
                return None
            snapshot = _snapshot_for_candidate(candidate)
            card_path = Path(str(candidate.get("card_path") or ""))
            card = _card_for_candidate(candidate) if card_path.is_file() else {}
            if snapshot is None and not card:
                return None
            return {
                "snapshot": snapshot,
                "card": card,
                "card_path": str(card_path) if card_path.is_file() else "",
                "material_depth": _text((candidate.get("_b_summary") or {}).get("declared_content_depth")) or "fulltext",
            }

        def default_acquirer_factory(material_root: Path):
            return MaterialAcquirer(material_root, config=AcquisitionConfig(cache_root=material_root / "cache"))

        results: list[dict[str, Any]] = []
        for gap in remaining:
            gap_id = _safe_id(gap.get("gap_id") or f"gap_{len(results) + 1:02d}")
            request_path = inputs_root / gap_id / "REQUEST.json"
            request = {
                "schema_version": "optomind.planning_supplement.request.v1",
                "request_id": f"progressive-{_safe_id(config.topic_id)}-{_safe_id(context.get('phase'))}-{gap_id}",
                "topic_id": config.topic_id,
                "gap_id": gap_id,
                "gap_question": _text(gap.get("gap_question") or gap.get("question")) or "Resolve a scope-relevant literature gap.",
                "success_criteria": list(gap.get("success_criteria") or []) + [
                    _supplement_requirement_text(item) for item in _supplement_requirement_rows(gap.get("required_outputs"))
                    if _supplement_requirement_text(item) not in (gap.get("success_criteria") or [])
                ] or ["Return directly relevant material or clearly state what remains unresolved."],
                "required_outputs": _supplement_requirement_rows(gap.get("required_outputs")),
                "reusable_material": _text(gap.get("reusable_material")),
                "still_missing": _text(gap.get("still_missing")),
                "base_pool_path": str(base_path.resolve()),
                "plan_path": str(config.plan_path.resolve()),
                "targeted_queries": [dict(item) for item in gap.get("targeted_queries") or [] if isinstance(item, Mapping)],
                "reuse_plan_facet_ids": list(gap.get("reuse_plan_facet_ids") or []),
                "known_papers": [dict(item) for item in gap.get("known_papers") or [] if isinstance(item, Mapping)],
                "reviewed_references": [dict(item) for item in gap.get("reviewed_references") or [] if isinstance(item, Mapping)],
                "limits": {"max_candidates": 12, "max_acquisitions": 3, "per_query_limit": 12},
            }
            _atomic_json(request_path, request)
            restored = _revalidated_supplement_result(config, request, base_path, phase_root)
            if restored is not None:
                results.append({**restored, "gap_id": gap_id, "chapter_ids": list(gap.get("chapter_ids") or []),
                    "gap_question": request["gap_question"], "required_outputs": request["required_outputs"]})
                continue
            if live_dependencies is None:
                judge = run_qwen_fulfillment_judge(key_file=key_file, budget_ledger_path=budget_ledger_path,
                    budget_limit_cny=budget_limit_cny)
                selector = QwenCandidateSelector(key_file=key_file, budget_ledger_path=budget_ledger_path,
                    budget_limit_cny=float(budget_limit_cny)) if Path(key_file).is_file() else None
                s2_transport = S2Transport(timeout_seconds=float(request_timeout_seconds)) if request_timeout_seconds is not None else None
                gateway = CompositeS2OpenAlexGateway(S2IntelligenceGateway(transport=s2_transport),
                    OpenAlexBackend(timeout_seconds=float(request_timeout_seconds) if request_timeout_seconds is not None else 30.0))
                live_dependencies = (judge, selector, gateway)
            judge, selector, gateway = live_dependencies
            output_dir = allocate_supplement_attempt(phase_root / "supplements" / gap_id)
            try:
                discovery_deadline = None
                if deadline_seconds is not None:
                    discovery_deadline = time.monotonic() + max(
                        1.0, float(deadline_seconds)
                    )
                result = run_planning_supplement(
                    request_path,
                    output_dir=output_dir,
                    gateway=gateway,
                    acquirer_factory=acquirer_factory or default_acquirer_factory,
                    card_runner=run_paper_reading_card,
                    fulfillment_judge=judge,
                    card_options={
                        "key_file": str(key_file),
                        "budget_ledger_path": str(budget_ledger_path),
                        "budget_limit_cny": float(budget_limit_cny),
                    },
                    candidate_selector=selector,
                    reuse_material=reuse_material,
                    discovery_deadline=discovery_deadline,
                )
                returned_dir = Path(str(result.get("output_dir") or output_dir))
                index_path = returned_dir / "SUPPLEMENT_INDEX.json"
                index = _read_json(index_path) if index_path.is_file() else {}
                results.append({
                    **dict(result),
                    "gap_id": gap_id,
                    "chapter_ids": list(gap.get("chapter_ids") or []),
                    "gap_question": request["gap_question"],
                    "required_outputs": request["required_outputs"],
                    "output_dir": str(returned_dir),
                    "fulfillment_judgment": index.get("fulfillment_judgment") or result.get("fulfillment_judgment") or {},
                    "source_units": index.get("source_units") or (result.get("source_units") if isinstance(result.get("source_units"), list) else []),
                    "citation_anchors": index.get("citation_anchors") if isinstance(index, Mapping) else [],
                    "substantive_gap_status": index.get("substantive_gap_status") or result.get("substantive_gap_status"),
                    "status": result.get("status") or "completed",
                })
            except Exception as exc:
                results.append({"gap_id": gap_id, "chapter_ids": list(gap.get("chapter_ids") or []),
                                "gap_question": request["gap_question"], "required_outputs": request["required_outputs"],
                                "status": "failed", "error": type(exc).__name__, "reason": str(exc),
                                "output_dir": str(output_dir), "still_missing": request["gap_question"]})
        return {
            "status": "completed" if any(row.get("status") not in {"failed", "error"} for row in results) else "failed",
            "results": results,
            "local_triage": local_triage,
            "external_gap_ids": [str(gap.get("gap_id") or "") for gap in remaining],
        }
    return run


def _extend_planning_material_index(index_path: Path, rows: Sequence[Mapping[str, Any]], root: Path, topic_id: str) -> None:
    """Make newly acquired cards/body text available to the very next need."""
    if not rows or not index_path.is_file():
        return
    from .planning_material_search import SearchIndexConfig, PlanningMaterialIndex, build_index
    root.mkdir(parents=True, exist_ok=True)
    pool_path = root / "POOL_DELTA.jsonl"
    pool_path.write_text("\n".join(json.dumps(dict(row), ensure_ascii=False, default=_json_default) for row in rows) + "\n", encoding="utf-8")
    identity = {}
    snapshot_roots = set()
    directed_roots = set()
    snapshot_paths: dict[str, str] = {}
    directed_paths: dict[str, str] = {}
    with PlanningMaterialIndex(index_path, readonly=True) as old_index:
        existing = {row["paper_id"]: dict(row) for row in old_index.papers()}
    for row in rows:
        paper_id = _text(row.get("_paper_id") or _canonical_paper_id(row))
        handle = _text(row.get("_source_handle"))
        if not paper_id or not handle:
            continue
        compact = row.get("_b_summary") or _compact_b_record(row)
        identity[handle] = {"paper_id": paper_id, "card_path": row.get("card_path"),
                            **{key: compact.get(key) for key in ("title", "doi", "year")}}
        snapshot = _snapshot_for_candidate(row)
        old = existing.get(paper_id) or {}
        declared_snapshot_value = _text(row.get("snapshot_dir") or row.get("snapshot_path"))
        if snapshot is None and not declared_snapshot_value and old.get("snapshot_path"):
            prior_path = Path(old["snapshot_path"])
            snapshot = prior_path if prior_path.is_dir() else None
        snapshot_paths[paper_id] = str(snapshot.resolve()) if snapshot is not None else ""
        if snapshot:
            snapshot_roots.add(snapshot.parent.parent)
        direct = Path(str(row.get("directed_reading_path") or ""))
        if not direct.is_file() and old.get("directed_reading_path"):
            prior_direct = Path(old["directed_reading_path"])
            direct = prior_direct if prior_direct.is_file() else Path("")
        directed_paths[paper_id] = str(direct.resolve()) if direct.is_file() else ""
        if direct.is_file():
            directed_roots.add(direct.parent.parent)
    if not identity:
        return
    identity_path = root / "IDENTITIES.json"
    _atomic_json(identity_path, {"source_identity_map": identity})
    build_index(SearchIndexConfig(topic_id=topic_id, index_path=index_path, pool_path=pool_path,
                                  identity_map_path=identity_path, snapshot_roots=tuple(snapshot_roots),
                                  directed_roots=tuple(directed_roots), snapshot_paths=snapshot_paths,
                                  directed_paths=directed_paths))
    with PlanningMaterialIndex(index_path) as index:
        for row in rows:
            materials = row.get("supplement_gap_materials") or [row.get("supplement_gap_material")]
            segments = [{"segment_kind": "directed_content", "section_path": ["Supplementary question reading"],
                         "text": json.dumps(item, ensure_ascii=False), "ordinal": i}
                        for i, item in enumerate(materials) if item]
            if segments:
                index.add_segments(_text(row.get("_paper_id") or _canonical_paper_id(row)), segments)
        index.commit()
        index.record_term_document_frequency()


def _supplement_requirement_rows(value: Any) -> list[Any]:
    if isinstance(value, (str, Mapping)):
        return [value] if value else []
    return list(value or [])


def _supplement_requirement_text(value: Any) -> str:
    if isinstance(value, Mapping):
        return _text(value.get("description") or value.get("requirement") or value.get("output_type")) or json.dumps(
            {key: item for key, item in value.items() if key not in {"output_id", "question_id"}},
            ensure_ascii=False, sort_keys=True,
        )
    return _text(value)


def _supplement_contract_value(value: Any) -> Any:
    """Normalize semantic contract fields, excluding output routing labels."""
    if isinstance(value, Mapping):
        return {key: _supplement_contract_value(item) for key, item in sorted(value.items())
                if key not in {"output_id", "question_id", "required_output_ids"}}
    if isinstance(value, (list, tuple)):
        return sorted({_supplement_contract_token(item) for item in value if item not in (None, "")})
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def _supplement_contract_token(value: Any) -> str:
    return json.dumps(_supplement_contract_value(value), ensure_ascii=False, sort_keys=True)


def _supplement_need_contract(request: Mapping[str, Any], need: Any) -> dict[str, Any]:
    research = _supplement_contract_value({
        "question": need.question, "user_scope": need.user_scope, "intended_use": need.intended_use,
        "comparison_object": need.comparison_object, "required_concepts": need.required_concepts,
    })
    acceptance = {key: _supplement_contract_value(request.get(key) or [])
                  for key in ("success_criteria", "required_outputs")}
    encoded = json.dumps({"research": research, "acceptance": acceptance}, ensure_ascii=False, sort_keys=True)
    return {"research": research, "acceptance": acceptance,
            "research_key": hashlib.sha256(json.dumps(research, sort_keys=True).encode()).hexdigest(),
            "reuse_key": hashlib.sha256(encoded.encode()).hexdigest()}


def _supplement_source_fingerprint(row: Mapping[str, Any]) -> str:
    card = _card_for_candidate(row)
    planning = row.get("planning_view") if isinstance(row.get("planning_view"), Mapping) else {}
    # Identity and paths are not scientific changes, and our own supplement
    # notes are additive. Compare the current source A/B actually available.
    material = {
        "A": card.get("general_understanding") or {},
        "B": card.get("review_planning") or {},
        "planning": {key: value for key, value in planning.items() if key != "paper_identity"},
    }
    declared_snapshot = Path(str(row.get("snapshot_dir") or row.get("snapshot_path") or ""))
    snapshot = declared_snapshot if declared_snapshot.is_dir() else _snapshot_for_candidate(row)
    snapshot_fingerprint = _planning_index_snapshot_fingerprint(snapshot)
    material["snapshot"] = {
        "snapshot_id": snapshot_fingerprint.get("snapshot_id", ""),
        "content_sha256": snapshot_fingerprint.get("content_sha256", ""),
    }
    direct = Path(str(row.get("directed_reading_path") or ""))
    material["directed_reading_sha256"] = _planning_index_file_sha(direct)
    return _material_content_signature(_owner_cache_projection(material))


def _supplement_material_fingerprints(row: Mapping[str, Any]) -> dict[str, Any]:
    active = row.get("supplement_gap_material")
    materials = [active, *(row.get("supplement_gap_materials") or []), *(row.get("prior_supplement_gap_materials") or [])]
    return {
        "source_unit_id": _text(row.get("supplement_source_unit_id")),
        "active": _material_content_signature(_owner_cache_projection(active)) if isinstance(active, Mapping) and active else "",
        "materials": sorted({_material_content_signature(_owner_cache_projection(item)) for item in materials
                             if isinstance(item, Mapping) and item}),
    }


def _supplement_used_papers(state: Mapping[str, Any]) -> set[str]:
    papers: set[str] = set()
    pending = [state.get("local_triage") or {}, *(state.get("external_results") or [])]
    while pending:
        item = pending.pop()
        if isinstance(item, Mapping):
            identity = item.get("record_identity") if isinstance(item.get("record_identity"), Mapping) else item
            paper_id = _text(identity.get("canonical_paper_id") or identity.get("paper_id"))
            if paper_id:
                papers.add(paper_id)
            for key in ("results", "source_units", "sources", "passages"):
                if isinstance(item.get(key), list):
                    pending.extend(item[key])
            if isinstance(item.get("writer_material"), Mapping):
                pending.append(item["writer_material"])
    return papers


def _supplement_answered(state: Mapping[str, Any]) -> bool:
    return isinstance(state, Mapping) and state.get("status") == "answered" and bool(_text(state.get("usable_content"))) and not _text(state.get("still_missing"))


def _preserve_prior_still_missing_on_empty_failure(
    result: Mapping[str, Any] | None,
    prior: Mapping[str, Any] | None,
    question: Any,
) -> dict[str, Any]:
    """Keep a concrete prior gap when a new local attempt found no material.

    A changed lookup/index identity can replay an older partial state under a
    new need id.  Local triage conventionally falls back to the broad need
    question for an empty/unjudgeable result; that fallback must not erase a
    more specific unresolved point from the prior partial.  Explicit new
    content or an explicit new remaining point stays authoritative.
    """

    current = dict(result) if isinstance(result, Mapping) else {}
    previous_missing = _text((prior or {}).get("still_missing")) if isinstance(prior, Mapping) else ""
    current_missing = _text(current.get("still_missing"))
    question_text = _text(question)
    if not previous_missing or previous_missing == question_text:
        return current
    useful = any(_text(current.get(key)) for key in (
        "usable_content", "useful_material", "auxiliary_material", "reusable_material",
    ))
    status = _text(current.get("status") or current.get("decision")).casefold()
    failure_like = bool(current.get("provider_failed")) or status in {
        "failed", "provider_failed", "provider_error", "unjudgeable", "unassessed",
        "unmet", "empty", "external_research", "needs_external", "partial",
    }
    if not useful and failure_like and (not current_missing or current_missing == question_text):
        current["still_missing"] = previous_missing
    return current


def _local_writer_context(local: Mapping[str, Any], *, omit_gap_limit: bool = False) -> dict[str, Any]:
    raw = local.get("writer_material") if isinstance(local, Mapping) else None
    writer = dict(raw) if isinstance(raw, Mapping) else {}
    if omit_gap_limit:
        from .planning_material_triage import WRITER_MATERIAL_SCHEMA
        missing = _text(local.get("still_missing"))
        if missing and writer.get("schema_version") == WRITER_MATERIAL_SCHEMA:
            # build_writer_material mirrors its task gap in limits. That is
            # not a source limitation; preserve every other limitation.
            writer["limits"] = [item for item in writer.get("limits") or [] if item != missing]
    return writer


def _supplement_bind_results(results: Sequence[Mapping[str, Any]], owners: Sequence[str]) -> list[dict[str, Any]]:
    output = []
    for raw in results:
        row = dict(raw)
        row["chapter_ids"] = list(owners)
        if isinstance(row.get("results"), list):
            row["results"] = _supplement_bind_results(row["results"], owners)
        output.append(row)
    return output


def make_retrieval_loop_runner(
    config: ProgressivePlannerConfig,
    *,
    key_file: str | Path | None = None,
    budget_ledger_path: str | Path | None = None,
    budget_limit_cny: float | None = None,
    local_index_path: str | Path | None = None,
    allow_external: bool = True,
    supplement_runner: Callable[..., Mapping[str, Any]] | None = None,
    directed_reader: Callable[..., Mapping[str, Any]] | None = None,
    prior_readings: Sequence[Mapping[str, Any]] = (),
) -> Callable[..., Mapping[str, Any]]:
    """Adapt planner requests to the shared bounded retrieval queue.

    The queue owns the local-first decision and round bounds.  The existing
    supplement and directed-reading adapters remain the only provider-facing
    closures, which keeps the 581-card pool and the cumulative deep-read
    ledger intact while allowing the same narrow request at every level.
    """

    read_cache_path = config.output_dir / "DIRECTED_MATERIAL_CACHE.json"
    read_cache = _read_json(read_cache_path) if read_cache_path.is_file() else {}
    read_materials = dict(read_cache.get("materials") or {})
    read_task_signatures = dict(read_cache.get("task_signatures") or {})
    consumed_ids = set(read_cache.get("consumed_paper_ids") or [])
    explicit_prior_ids = {_text(item.get("paper_id")) for item in prior_readings if _text(item.get("paper_id"))}
    reader_settings = _directed_reader_settings(config)
    helper_settings = _planning_helper_settings(config)
    for item in prior_readings:
        paper_id = _text(item.get("paper_id"))
        if paper_id:
            read_materials[paper_id] = dict(item)
            signature = _material_task_signature(item)
            if signature:
                read_task_signatures[paper_id] = signature
            consumed_ids.add(paper_id)

    def run(*, phase: str, supplement_requests: Sequence[Mapping[str, Any]] = (),
            directed_requests: Sequence[Mapping[str, Any]] = (), pool_rows: Sequence[Mapping[str, Any]] = (),
            plan: Mapping[str, Any] | None = None, prior_tool_results: Mapping[str, Any] | None = None,
            prior_directed: Mapping[str, Any] | None = None, source_handle_map: Mapping[str, str] | None = None,
            resume: bool = True, output_dir: str | Path | None = None, **_: Any) -> Mapping[str, Any]:
        from .planning_retrieval_loop import (
            InformationNeed, LoopConfig, RetrievalJournal, _is_scientific_attempt,
            _need_signature, _signature_matches, need_id_for, needs_from_planner_gap_rows,
            run_retrieval_loop,
        )

        root = Path(output_dir or config.output_dir / str(phase).lower())
        root.mkdir(parents=True, exist_ok=True)
        topic = _text((plan or {}).get("research_question") or (plan or {}).get("question_en") or (plan or {}).get("question") or config.topic_id)
        gaps = [_normalize_gaps([row])[0] for row in supplement_requests if isinstance(row, Mapping)]
        tasks = [
            {**dict(task), "_progressive_task_signature": _directed_task_signature(task)}
            for task in _merge_directed_tasks(directed_requests)
        ]
        # A query plan may supply an explicitly linked facet when the gap itself
        # has no query. Do not borrow unrelated facets or invent domain terms.
        for request in gaps:
            if not request.get("targeted_queries") and request.get("reuse_plan_facet_ids"):
                ids = set(request["reuse_plan_facet_ids"])
                linked = []
                for facet in (plan or {}).get("facets") or ():
                    if isinstance(facet, Mapping) and facet.get("id") in ids:
                        for key, kind in (("keyword_queries", "keyword"), ("question_queries", "question")):
                            linked.extend({"query_text": text, "query_type": kind, "facet_id": facet["id"]}
                                          for text in facet.get(key) or [] if _text(text))
                request["targeted_queries"] = linked[:3]
        for request in gaps:
            for row in request.get("known_papers") or []:
                if isinstance(row, dict) and not (row.get("canonical_paper_id") or row.get("paper_id")):
                    paper_id = _text((source_handle_map or {}).get(_text(row.get("source_handle"))))
                    if paper_id:
                        row["paper_id"] = paper_id
            nominated = {_text(row.get("canonical_paper_id") or row.get("paper_id"))
                         for row in request.get("known_papers") or [] if isinstance(row, Mapping)}
            for handle in request.get("known_paper_handles") or []:
                paper_id = _text((source_handle_map or {}).get(_text(handle)))
                if paper_id and paper_id not in nominated:
                    request["known_papers"].append({"paper_id": paper_id})
                    nominated.add(paper_id)
        journal_path = root / "retrieval_loop.jsonl"

        def persisted_supplement_results(state: Mapping[str, Any]) -> list[Mapping[str, Any]]:
            """Unwrap saved closure/journal envelopes to their real pool rows."""

            found: list[Mapping[str, Any]] = []
            pending: list[Any] = [state.get("external_results") or [], state.get("supplement_results") or []]
            for attempt in state.get("attempts") or () if isinstance(state.get("attempts"), list) else ():
                if isinstance(attempt, Mapping):
                    pending.append(attempt.get("external_result"))
                    pending.append(attempt.get("external_results"))
            seen: set[int] = set()
            while pending:
                value = pending.pop()
                if isinstance(value, list):
                    pending.extend(value)
                    continue
                if not isinstance(value, Mapping):
                    continue
                marker = id(value)
                if marker in seen:
                    continue
                seen.add(marker)
                raw = value.get("raw_result")
                if isinstance(raw, Mapping):
                    pending.append(raw)
                nested = value.get("external_result")
                if isinstance(nested, Mapping):
                    pending.append(nested)
                nested = value.get("external_results")
                if isinstance(nested, list):
                    pending.extend(nested)
                nested = value.get("results")
                if isinstance(nested, list):
                    pending.extend(nested)
                # Keep envelopes that the pool merger understands. Their
                # nested ``results`` are traversed by this same helper.
                if any(key in value for key in ("derived_pool_path", "candidate_rows", "results")):
                    found.append(value)
            return found

        def current_journal_supplement_results() -> list[Mapping[str, Any]]:
            """Read only saved supplement artifacts belonging to this phase root.

            The journal may carry an older need id after a local-index rebuild.
            Its saved source rows are still valid inputs for the new local index,
            while the old need state remains subject to the current contract.
            Restricting derived pools to this run root prevents a foreign history
            directory from silently adding material or changing a paid request.
            """

            if not resume or not journal_path.is_file():
                return []
            root_resolved = root.resolve()
            found: list[Mapping[str, Any]] = []
            seen_results: set[str] = set()
            for line in journal_path.read_text(encoding="utf-8-sig").splitlines():
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except (UnicodeError, json.JSONDecodeError):
                    continue
                if not isinstance(entry, Mapping):
                    continue
                for result in persisted_supplement_results(entry):
                    derived_value = _text(result.get("derived_pool_path"))
                    candidate_rows = result.get("candidate_rows")
                    if derived_value:
                        derived = Path(derived_value)
                        if not derived.is_absolute():
                            derived = root / derived
                        try:
                            derived.resolve().relative_to(root_resolved)
                        except ValueError:
                            continue
                        if not derived.is_file():
                            continue
                    elif not isinstance(candidate_rows, list) or not candidate_rows:
                        continue
                    result_key = derived_value or _material_content_signature(candidate_rows)
                    if result_key in seen_results:
                        continue
                    seen_results.add(result_key)
                    found.append(result)
            return found

        journal_persisted = current_journal_supplement_results()
        index_path = Path(local_index_path) if local_index_path else config.output_dir / "planning_material_index.sqlite"
        needs = needs_from_planner_gap_rows(gaps, intended_use="mechanism", user_scope=topic)
        cache_path = config.output_dir / "RETRIEVAL_NEED_CACHE.json"
        saved_cache = _read_json(cache_path) if cache_path.is_file() else {}
        cache_records = dict(saved_cache.get("records") or {}) if saved_cache.get("schema_version") == "optomind.retrieval_need_cache.v1" else {}
        cache_records = {key: row for key, row in cache_records.items() if isinstance(row, Mapping)
                         and isinstance(row.get("state"), Mapping) and isinstance(row.get("contract"), Mapping)
                         and isinstance(row.get("source_fingerprints"), Mapping)}
        # A prior phase may have persisted fulfilled supplement material in
        # the retrieval cache while the caller still passes the original
        # pool.  Include those durable rows when preparing the managed index;
        # this keeps its generation stable across phase restarts without
        # changing the caller's pool object.
        index_rows = [dict(row) for row in pool_rows if isinstance(row, Mapping)]
        prior_persisted = persisted_supplement_results(prior_tool_results or {})
        if prior_persisted:
            _merge_supplement_pool_updates(index_rows, {"supplement_results": prior_persisted}, preserve_current_material=True)
        if journal_persisted:
            _merge_supplement_pool_updates(index_rows, {"supplement_results": journal_persisted}, preserve_current_material=True)
        for cached in cache_records.values():
            state = cached.get("state") if isinstance(cached, Mapping) else {}
            persisted = persisted_supplement_results(state) if isinstance(state, Mapping) else []
            if persisted:
                _merge_supplement_pool_updates(index_rows, {"supplement_results": persisted}, preserve_current_material=True)
        # Prepare the managed default index before deriving cache/need
        # identities.  Otherwise the first phase fingerprints an absent
        # index and the next phase fingerprints the newly-built index, which
        # forces duplicate retrieval despite unchanged material.
        if local_index_path is None and (gaps or tasks):
            index_path = _ensure_default_planning_material_index(config, index_rows, index_path=None)
        # Conservative generation guard for journal replay. The durable judge
        # cache below fingerprints actual material, so WAL checkpoint/stat-only
        # changes may re-inspect but cannot repay identical model inputs.
        local_index_generation = []
        if local_index_path is None:
            # The managed index is atomically rebuilt from a content
            # signature.  SQLite opens may update mtime/WAL metadata even
            # when no source changed, so use that stable signature for cache
            # compatibility instead of filesystem timestamps.
            managed_meta_path = _default_planning_index_meta_path(index_path)
            try:
                managed_meta = _read_json(managed_meta_path) if managed_meta_path.is_file() else {}
            except ProgressivePlanError:
                managed_meta = {}
            source_signature = _text(managed_meta.get("source_signature")) if isinstance(managed_meta, Mapping) else ""
            if source_signature:
                local_index_generation.append(["managed_source_signature", source_signature])
        else:
            for path in (index_path, Path(str(index_path) + "-wal")):
                if path.is_file():
                    stat = path.stat()
                    if path != index_path and stat.st_size == 0:
                        continue  # read-only SQLite can create an empty WAL
                    local_index_generation.append([str(path.resolve()), stat.st_ino, stat.st_size, stat.st_mtime_ns])
        kind_by_id: dict[str, str] = {}
        request_by_id: dict[str, Mapping[str, Any]] = {}
        contract_by_id: dict[str, dict[str, Any]] = {}
        inherited_by_id: dict[str, list[Mapping[str, Any]]] = {}
        cached_answer_by_id: dict[str, Mapping[str, Any]] = {}
        current_sources = {_text(row.get("_paper_id") or _canonical_paper_id(row)): row
                           for row in pool_rows if isinstance(row, Mapping)}

        def lookup_compatible(cached: Mapping[str, Any], nominations: list[str]) -> bool:
            if cached.get("local_nominations", nominations) != nominations:
                return False
            if cached.get("local_index_generation", local_index_generation) == local_index_generation:
                return True
            # A managed index may legitimately gain an unrelated pool row.
            # Source compatibility is checked separately for each cached
            # answer, so this generation-only change must not force a paid
            # retrieval for the already-used papers. Explicit user indexes
            # retain their strict filesystem generation contract.
            return local_index_path is None and bool(local_index_generation) and bool(cached.get("local_index_generation"))

        def source_compatible(cached: Mapping[str, Any]) -> bool:
            # A conservative index-generation change requires a fresh look but
            # cannot discard earlier useful material from compatible sources.
            fingerprints = cached.get("source_fingerprints")
            if not isinstance(fingerprints, Mapping) or not all(
                paper_id not in current_sources or _supplement_source_fingerprint(current_sources[paper_id]) == signature
                for paper_id, signature in fingerprints.items()
            ):
                return False
            for paper_id, old in (cached.get("supplement_fingerprints") or {}).items():
                current = current_sources.get(paper_id)
                if not current or not any(key in current for key in ("supplement_gap_material", "supplement_gap_materials", "supplement_source_unit_id")):
                    # A caller may still supply its unchanged original pool;
                    # absence of our additive output is not a source correction.
                    continue
                fresh = _supplement_material_fingerprints(current)
                if old.get("source_unit_id") == fresh["source_unit_id"] and old.get("active") != fresh["active"]:
                    return False
                if not set(old.get("materials") or []) <= set(fresh["materials"]):
                    return False
            return True

        for need, request in zip(needs, gaps):
            contract = _supplement_need_contract(request, need)
            contract["runtime_config"] = helper_settings
            contract["reuse_key"] = hashlib.sha256(json.dumps(
                {"research": contract["research"], "acceptance": contract["acceptance"],
                 "runtime_config": helper_settings}, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
            need.success_criteria = tuple(sorted(set(
                _supplement_contract_token(item) for item in
                [*(request.get("success_criteria") or []), *(request.get("required_outputs") or [])]
            )))
            related = [row for row in cache_records.values() if isinstance(row, Mapping)
                       and isinstance(row.get("contract"), Mapping)
                       and row["contract"].get("research") == contract["research"]
                       and row["contract"].get("research_key") == contract["research_key"]]
            nominations = sorted({_text(row.get("canonical_paper_id") or row.get("paper_id"))
                                  for row in request.get("known_papers") or [] if isinstance(row, Mapping)
                                  and _text(row.get("canonical_paper_id") or row.get("paper_id"))})
            used_ids = {paper_id for row in related for paper_id in (row.get("source_fingerprints") or {})}
            used_ids.update(_text(row.get("canonical_paper_id") or row.get("paper_id"))
                            for row in request.get("known_papers") or [] if isinstance(row, Mapping))
            source_context = {paper_id: {
                "source": _supplement_source_fingerprint(current_sources[paper_id]),
                "supplement": _supplement_material_fingerprints(current_sources[paper_id]),
            } for paper_id in sorted(used_ids) if paper_id in current_sources}
            effective_sources = dict(source_context)
            if local_index_generation or nominations:
                effective_sources["local_lookup"] = {"index_generation": local_index_generation, "nominations": nominations}
            need.need_id = "N" + contract["reuse_key"][:20] + (
                "-" + _material_content_signature(effective_sources) if effective_sources else "")
            contract_by_id[need.need_id] = contract
            kind_by_id[need.need_id] = "supplement"
            inherited = [row for row in related if source_compatible(row)]
            inherited_by_id[need.need_id] = inherited
            exact = cache_records.get(contract["reuse_key"]) or {}
            if exact.get("contract") == contract and source_compatible(exact) and lookup_compatible(exact, nominations) and _supplement_answered(exact.get("state") or {}):
                cached_answer_by_id[need.need_id] = exact["state"]
            covered = {key: set() for key in ("success_criteria", "required_outputs")}
            for row in inherited:
                if ((row.get("contract") or {}).get("runtime_config") == helper_settings
                        and lookup_compatible(row, nominations) and _supplement_answered(row.get("state") or {})):
                    for key in covered:
                        covered[key].update((row.get("contract") or {}).get("acceptance", {}).get(key) or [])
            delta = dict(request)
            for key in covered:
                delta[key] = [item for item in request.get(key) or []
                              if _supplement_contract_token(item) not in covered[key]]
            delta["local_acceptance_delta"] = any(len(delta[key]) != len(request.get(key) or []) for key in covered)
            # Only prior answered requirements may be removed. Partial prose
            # stays available but never supplies completion by its shape.
            delta["reusable_material"] = "\n\n".join(dict.fromkeys(
                _text(row.get("state", {}).get("usable_content")) for row in inherited
                if _text(row.get("state", {}).get("usable_content"))))
            if inherited and not any(delta[key] for key in covered):
                answered_states = [row["state"] for row in inherited
                                   if (row.get("contract") or {}).get("runtime_config") == helper_settings
                                   and lookup_compatible(row, nominations) and _supplement_answered(row.get("state") or {})]
                if answered_states:
                    cached_answer_by_id[need.need_id] = {
                        **dict(answered_states[0]), "status": "answered", "still_missing": "",
                        "usable_content": "\n\n".join(dict.fromkeys(row["usable_content"] for row in answered_states)),
                    }
            delta["still_missing"] = "; ".join(dict.fromkeys(
                _text(row.get("state", {}).get("still_missing")) for row in inherited
                if not _supplement_answered(row.get("state") or {}) and _text(row.get("state", {}).get("still_missing"))))
            request_by_id[need.need_id] = delta
        for task in tasks:
            paper_id = _text(task.get("paper_id"))
            questions = [
                _text(item.get("question") if isinstance(item, Mapping) else item)
                for item in task.get("questions") or ()
            ]
            question = "; ".join(item for item in questions if item) or "; ".join(task.get("knowledge_gaps") or task.get("reasons") or [])
            if not question:
                continue
            need_id = _text(task.get("need_id")) or need_id_for(question + (" || " + paper_id if paper_id else "") + " || " + _directed_task_signature(task))
            current_source = current_sources.get(paper_id)
            if current_source is not None:
                need_id += "-" + _material_content_signature(_directed_source_state(current_source))
            # Journal replay is also a cache: changing reader capacity must not
            # restore a lower-budget completion before reaching the reader.
            need_id += "-" + _material_content_signature(reader_settings)
            round_specs = tuple(task.get("round_specs") or ())
            need = InformationNeed(
                need_id=need_id,
                question=question,
                owners=tuple(_text(item) for item in task.get("chapter_ids") or () if _text(item)),
                intended_use="study_design",
                kind="directed",
                user_scope=topic,
                success_criteria=tuple(_text(item) for item in task.get("required_outputs") or () if _text(item)),
                concepts=tuple(_text(item) for item in task.get("concepts") or () if _text(item)),
                round_specs=tuple(dict(item) for item in round_specs if isinstance(item, Mapping)),
                existing_handles=tuple(_text(item) for item in task.get("existing_handles") or () if _text(item)),
            )
            needs.append(need)
            kind_by_id[need_id] = "directed"
            request_by_id[need_id] = task

        if not needs:
            return {"phase": phase, "status": "not_requested", "supplement_results": [], "directed_results": [],
                    "retrieval_loop": {"needs": []}, "tool_materials_by_chapter": {}}

        index_path = Path(local_index_path) if local_index_path else config.output_dir / "planning_material_index.sqlite"
        judge = None
        if (key_file and (local_index_path is not None or Path(key_file).is_file()) and budget_ledger_path
                and budget_limit_cny is not None):
            from .planning_material_triage import QwenLocalTriageJudge
            judge = QwenLocalTriageJudge(
                key_file=key_file, budget_ledger_path=budget_ledger_path,
                budget_limit_cny=float(budget_limit_cny), model=config.material_triage_model,
                timeout_seconds=config.timeout_seconds,
                raw_response_dir=root / "_llm_response_cache",
            )
        working_pool = [dict(row) for row in pool_rows]
        if prior_persisted:
            _merge_supplement_pool_updates(working_pool, {"supplement_results": prior_persisted}, preserve_current_material=True)
        if journal_persisted:
            _merge_supplement_pool_updates(working_pool, {"supplement_results": journal_persisted}, preserve_current_material=True)
        for inherited in inherited_by_id.values():
            for cached in inherited:
                cached_state = cached.get("state") if isinstance(cached, Mapping) else {}
                _merge_supplement_pool_updates(
                    working_pool,
                    {"supplement_results": persisted_supplement_results(cached_state) if isinstance(cached_state, Mapping) else []},
                    preserve_current_material=True,
                )
        if resume and journal_path.is_file():
            for line in journal_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                entry = json.loads(line)
                if _text(entry.get("need_id")) not in request_by_id:
                    continue
                recovered = entry.get("external_results") or [entry.get("external_result")]
                for result in recovered:
                    if isinstance(result, Mapping):
                        _merge_supplement_pool_updates(working_pool, {"supplement_results": [result]}, preserve_current_material=True)
        if local_index_path is None:
            index_path = _ensure_default_planning_material_index(config, working_pool, index_path=None)
            # The current phase may add a newly fulfilled supplement after
            # the preflight index generation used to construct its need id.
            # Cache the final managed source signature so the next phase can
            # recognize and reuse that saved response without a new call.
            try:
                managed_meta = _read_json(_default_planning_index_meta_path(index_path))
            except ProgressivePlanError:
                managed_meta = {}
            final_signature = _text(managed_meta.get("source_signature")) if isinstance(managed_meta, Mapping) else ""
            local_index_generation = [["managed_source_signature", final_signature]] if final_signature else []
        local_results: dict[str, Mapping[str, Any]] = {}
        external_results: dict[str, list[Mapping[str, Any]]] = {}
        explicit_retry_consumed: set[str] = set()
        local_retry_consumed: set[str] = set()
        pool_by_id = {str(row.get("_paper_id")): dict(row) for row in working_pool if isinstance(row, Mapping)}
        paper_to_handle = {str(value): str(key) for key, value in (source_handle_map or {}).items()}

        # The adaptive queue below remains sequential because its journal,
        # owner bindings and supplement pool are stateful. Directed reading
        # is independent per task, and the reader adapter already owns a
        # bounded executor. Prefetch those tasks once, then let the loop
        # consume the projected rows in its original need order.
        prefetched_directed: dict[tuple[str, str], dict[str, Any]] = {}
        prefetch_journal = RetrievalJournal(
            journal_path if resume else Path(journal_path).with_suffix(".fresh.jsonl")
        )

        def directed_prefetch_key(request: Mapping[str, Any]) -> tuple[str, str]:
            return (_text(request.get("paper_id") or request.get("canonical_paper_id")),
                    _directed_task_signature(request))

        def directed_journal_is_terminal(need: Any) -> bool:
            """Avoid starting a batch for a saved terminal need on resume."""

            if not resume:
                return False
            signature = _need_signature(need)
            entries = [
                entry for entry in prefetch_journal.entries_for(need.need_id)
                if isinstance(entry, Mapping)
                and _is_scientific_attempt(entry)
                and _signature_matches(entry.get("need_signature"), signature)
            ]
            if not entries:
                return False
            latest = entries[-1]
            status = _text(latest.get("status")).casefold()
            action = _text(latest.get("action")).casefold()
            round_index = int(latest.get("round") or 0)
            return (
                status == "answered"
                or action == "stop"
                or status.startswith("stopped")
                or (status == "partial" and round_index >= 3)
            )

        def slice_prefetched_directed_result(
            raw: Mapping[str, Any], request: Mapping[str, Any],
            batch_keys: Sequence[tuple[str, str]],
        ) -> dict[str, Any]:
            """Project one batch row back to the loop's one-need contract."""

            paper_id, task_signature = directed_prefetch_key(request)
            rows = [
                dict(row) for row in raw.get("results") or ()
                if isinstance(row, Mapping)
                and _text(row.get("paper_id")) == paper_id
                and (
                    _text(row.get("task_signature")) == task_signature
                    or _material_task_signature(row.get("material")) == task_signature
                )
            ]
            if not rows:
                same_paper = [
                    dict(row) for row in raw.get("results") or ()
                    if isinstance(row, Mapping) and _text(row.get("paper_id")) == paper_id
                ]
                if len(batch_keys) == 1 and len(same_paper) == 1:
                    rows = same_paper
            materials = [
                dict(row.get("material")) for row in rows
                if isinstance(row.get("material"), Mapping)
            ]
            if not materials:
                materials = [
                    dict(material) for material in raw.get("materials") or ()
                    if isinstance(material, Mapping)
                    and _text(material.get("paper_id") or material.get("canonical_paper_id")) == paper_id
                    and _material_task_signature(material) == task_signature
                ]
            if not rows and not materials and len(batch_keys) == 1:
                # A provider-level failure without per-task rows is still
                # attributable when this batch contained one task.
                projected = dict(raw)
                projected["task_signature"] = task_signature
                projected["results"] = []
                projected["materials"] = []
                projected["consumed_paper_ids"] = [
                    paper_id for item in raw.get("consumed_paper_ids") or ()
                    if _text(item) == paper_id
                ]
                projected["attempted_paper_ids"] = [
                    paper_id for item in raw.get("attempted_paper_ids") or ()
                    if _text(item) == paper_id
                ]
                return projected
            if not rows and not materials:
                return {
                    "status": "failed", "provider_failed": True,
                    "error": "directed_batch_result_missing_task",
                    "task_signature": task_signature,
                    "results": [{"paper_id": paper_id, "task_signature": task_signature,
                                  "status": "failed", "error": "directed_batch_result_missing_task"}],
                    "materials": [], "consumed_paper_ids": [],
                    "attempted_paper_ids": [],
                }
            row = rows[0] if rows else {}
            status = _text(row.get("status") or raw.get("status")) or "unmet"
            projected = dict(raw)
            projected.update({
                "status": status,
                "task_signature": task_signature,
                "results": rows,
                "materials": materials,
                "consumed_paper_ids": [
                    paper_id for item in raw.get("consumed_paper_ids") or ()
                    if _text(item) == paper_id
                ],
                "attempted_paper_ids": [
                    paper_id for item in raw.get("attempted_paper_ids") or ()
                    if _text(item) == paper_id
                ],
                "failed_paper_ids": [
                    paper_id for item in raw.get("failed_paper_ids") or ()
                    if _text(item) == paper_id
                ],
            })
            if row.get("error"):
                projected["error"] = _text(row.get("error"))
            if status.casefold() in {"failed", "provider_failed", "provider_error"}:
                projected["provider_failed"] = True
            return projected

        def prefetch_directed_tasks() -> None:
            if directed_reader is None or not needs:
                return
            candidates: list[tuple[Any, Mapping[str, Any], tuple[str, str]]] = []
            seen: set[tuple[str, str]] = set()
            for need in needs:
                if kind_by_id.get(need.need_id) != "directed":
                    continue
                request = request_by_id.get(need.need_id)
                if not isinstance(request, Mapping):
                    continue
                key = directed_prefetch_key(request)
                if not key[0] or key in seen:
                    continue
                seen.add(key)
                retry_requested = request.get("retry_empty_result") is True
                prior_material = read_materials.get(key[0])
                prior_signature = read_task_signatures.get(key[0]) or _material_task_signature(prior_material)
                if (
                    not retry_requested
                    and prior_material is not None
                    and prior_signature == key[1]
                    and _directed_material_runtime_compatible(prior_material, config, explicit_prior_ids)
                    and _directed_material_compatible(request, prior_material)
                    and _prior_read_source_compatible(pool_by_id.get(key[0], {}), prior_material)
                ):
                    continue
                if (
                    not retry_requested
                    and _directed_material_partial_reuse_compatible(
                        request, prior_material,
                        candidate=pool_by_id.get(key[0], {}),
                        config=config,
                        explicit_prior_ids=explicit_prior_ids,
                    )
                ):
                    # A useful partial is already source- and task-bound.
                    # Leave it for the sequential closure to project with its
                    # original remaining points; do not send it to the reader.
                    continue
                if not retry_requested and directed_journal_is_terminal(need):
                    continue
                candidates.append((need, request, key))
            if not candidates:
                return

            # Reserve only the unique paper slots that the existing
            # sequential closure could consume. Every task for a selected
            # paper stays in the batch, so same-paper questions remain
            # independent without spending a second paper slot.
            planned_consumed = set(consumed_ids)
            selected: list[Mapping[str, Any]] = []
            selected_keys: list[tuple[str, str]] = []
            for _need, request, key in candidates:
                if key[0] not in planned_consumed:
                    if len(planned_consumed) >= int(config.shared_deep_read_budget):
                        continue
                    planned_consumed.add(key[0])
                selected.append(dict(request))
                selected_keys.append(key)
            if not selected:
                return
            context = {
                "phase": phase,
                # Keep the same phase/round shape as the sequential closure;
                # the directed reader adds its own task-specific leaf.
                "output_dir": root / "external" / "directed_prefetch" / "round_1",
                "topic_id": config.topic_id,
                "plan": dict(plan or {}),
                "pool_rows": working_pool,
                "pool_by_id": pool_by_id,
                "source_handle_map": dict(source_handle_map or {}),
                "prior_tool_results": dict(prior_tool_results or {}),
                "prior_directed": dict(prior_directed or {}),
                "prior_readings": list(prior_readings),
                "shared_deep_read_budget": config.shared_deep_read_budget,
                "remaining_deep_read_budget": max(0, int(config.shared_deep_read_budget) - len(consumed_ids)),
                "skip_local_triage": True,
            }
            try:
                raw = directed_reader(selected, **context)
                if not isinstance(raw, Mapping):
                    raise ProgressivePlanError("directed_prefetch_return_not_object")
                # Physical reads have already taken their paper slots. Make
                # them visible to supplement closures before the sequential
                # loop starts, not only when each later directed need is folded.
                consumed_ids.update(_text(item) for item in raw.get("consumed_paper_ids") or () if _text(item))
                for request, key in zip(selected, selected_keys):
                    prefetched_directed[key] = slice_prefetched_directed_result(raw, request, selected_keys)
            except Exception as exc:
                error = type(exc).__name__
                for request, key in zip(selected, selected_keys):
                    prefetched_directed[key] = {
                        "status": "failed", "provider_failed": True, "error": error,
                        "task_signature": key[1],
                        "results": [{"paper_id": key[0], "task_signature": key[1],
                                     "status": "failed", "error": error}],
                        "materials": [], "consumed_paper_ids": [],
                        "attempted_paper_ids": [key[0]],
                    }

        def retain_local_context(need_id: str, result: Mapping[str, Any]) -> dict[str, Any]:
            result = dict(result)
            if need_id in request_by_id and "still_missing" in result:
                request_by_id[need_id] = {
                    **dict(request_by_id.get(need_id) or {}),
                    "still_missing": _text(result.get("still_missing")),
                }
            retained = _text((request_by_id.get(need_id) or {}).get("reusable_material"))
            if retained:
                result["usable_content"] = "\n\n".join(dict.fromkeys(
                    text for text in (retained, _text(result.get("usable_content"))) if text))
                contexts = [_local_writer_context(cached["state"].get("local_triage") or {}, omit_gap_limit=True)
                            for cached in inherited_by_id.get(need_id, [])
                            if _text(cached["state"].get("usable_content"))]
                writer = _local_writer_context(result)
                for key in ("sources", "conditions", "limits", "allowed_use"):
                    combined = {}
                    for context in [*contexts, writer]:
                        for item in context.get(key) or []:
                            combined[json.dumps(item, ensure_ascii=False, sort_keys=True, default=_json_default)] = item
                    if combined:
                        writer[key] = list(combined.values())
                if writer:
                    result["writer_material"] = writer
            local_results[need_id] = result
            return result

        def local_triage(*, gap: Any, round_index: int) -> Mapping[str, Any]:
            from .planning_supplement import run_gap_local_triage
            cached = cached_answer_by_id.get(gap.gap_id)
            if cached:
                result = {**dict(cached.get("local_triage") or {}), "decision": "direct_use",
                          "usable_content": cached["usable_content"], "still_missing": "",
                          "answers_requested_question": True, "reused_answer": True,
                          "writer_material": _local_writer_context(cached.get("local_triage") or {}, omit_gap_limit=True)}
                return retain_local_context(gap.gap_id, result)
            if kind_by_id.get(gap.gap_id) == "directed":
                return {"decision": "external_research", "usable_content": "", "still_missing": gap.question,
                        "external_ask": "Read the nominated paper for this task."}
            prior = request_by_id.get(gap.gap_id) or {}
            pending_criteria = [*(prior.get("success_criteria") or []), *(prior.get("required_outputs") or [])]
            gap_row = {
                "gap_id": gap.gap_id, "gap_question": gap.question, "question": gap.question,
                "intended_use": gap.intended_use, "user_scope": gap.user_scope,
                "success_criteria": ([_supplement_requirement_text(item) for item in pending_criteria]
                    if prior.get("local_acceptance_delta") else list(gap.success_criteria)),
                "chapter_ids": list(gap.chapter_ids),
                "targeted_queries": [{"query_text": item, "query_type": "keyword"} for item in gap.concepts],
                "required_concepts": list(gap.required_concepts),
                "known_paper_handles": list(prior.get("known_paper_handles") or gap.existing_handles),
                "known_papers": list(prior.get("known_papers") or []),
                "reusable_material": _text(prior.get("reusable_material")) if prior.get("local_acceptance_delta") else "",
            }
            if not index_path.is_file():
                result = {"gap_id": gap.gap_id, "decision": "external_research", "usable_content": "",
                          "still_missing": gap.question, "external_ask": gap.question}
                prior = request_by_id.get(gap.gap_id) or {}
                result["usable_content"] = _text(prior.get("reusable_material"))
                result["still_missing"] = _text(prior.get("still_missing")) or "; ".join(_supplement_requirement_text(item) for item in
                    [*(prior.get("success_criteria") or []), *(prior.get("required_outputs") or [])]) or gap.question
                return retain_local_context(gap.gap_id, result)
            kwargs = {
                "index_path": index_path, "user_scope": topic, "judge": judge,
                "output_dir": root / "local_triage" / _safe_id(gap.gap_id), "read_local": True,
                "source_handle_map": dict(source_handle_map or {}),
                "cache_dir": config.output_dir / "local_lookup",
                "retry_failed": prior.get("retry_empty_result") is True and gap.gap_id not in local_retry_consumed,
            }
            if kwargs["retry_failed"]:
                local_retry_consumed.add(gap.gap_id)
            import inspect
            parameters = inspect.signature(run_gap_local_triage).parameters
            if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
                kwargs = {key: value for key, value in kwargs.items() if key in parameters}
            result = run_gap_local_triage(gap_row, **kwargs)
            result = _preserve_prior_still_missing_on_empty_failure(result, prior, gap.question)
            # Keep the current judgment authoritative for completion while
            # inherited prose retains its own source and scientific context.
            return retain_local_context(gap.gap_id, result)

        def refine_queries(need: Any, round_index: int, previous_queries: Sequence[Mapping[str, Any]],
                           usable_content: str, still_missing: str) -> list[dict[str, Any]]:
            if need.kind == "directed" or not allow_external or not key_file or not budget_ledger_path or budget_limit_cny is None:
                return []
            from .module4.runtime import GlobalBudgetLedger, QwenDirectClient, invoke_client
            from .planning_material_triage import QwenLocalTriageJudge
            client = QwenDirectClient(model=config.reader_model, key_file=key_file,
                                      budget_ledger=GlobalBudgetLedger(limit_cny=budget_limit_cny, path=Path(budget_ledger_path)),
                                      max_output_tokens=QUERY_REFINEMENT_OUTPUT_TOKENS, thinking=True, thinking_budget=QUERY_REFINEMENT_THINKING_BUDGET,
                                      json_mode=config.reader_model == "qwen3.7-flash", max_retries=0,
                                      timeout_seconds=config.timeout_seconds, raw_response_dir=root / "query_refinements")
            response = invoke_client(client, [
                {"role": "system", "content": "你为综述的一个具体缺口改写检索式。根据已经找到的内容和仍缺的问题，换一个有希望的窄方向。只返回至多2条英语查询：keyword用研究对象或材料+具体关系，question用包含对象、关系和必要设置的完整语义陈述。不要把缺口说明整段拼进查询，不重复已查过的方向，不用没有研究对象的通用问句。保持综述主题与实际比较、方法或条件；找不到某种证据时不偷换对象。若现有材料足够调整写法或再查价值小，返回空列表。JSON {targeted_queries:[{query_type:keyword或question,query_text:...}],reason:...}。"},
                {"role": "user", "content": json.dumps({"review_scope": need.user_scope, "question": need.question,
                     "previous_queries": previous_queries, "useful_material": usable_content,
                     "still_missing": still_missing, "next_round": round_index}, ensure_ascii=False)},
            ], model=config.reader_model, max_output_tokens=QUERY_REFINEMENT_OUTPUT_TOKENS, thinking=True, thinking_budget=QUERY_REFINEMENT_THINKING_BUDGET,
               call_id=f"query-refinement:{need.need_id}:{round_index}")
            decoded = QwenLocalTriageJudge._decode(response.get("content"))
            return [dict(item) for item in decoded.get("targeted_queries") or [] if isinstance(item, Mapping)][:2]

        def external_closure(*, need: Any, round_index: int, queries: Sequence[Mapping[str, Any]], spec: Mapping[str, Any], **budget_context: Any) -> Mapping[str, Any]:
            request = dict(request_by_id.get(need.need_id) or {})
            # An explicit retry authorizes one new attempt, not a retry per round.
            request["retry_empty_result"] = request.get("retry_empty_result") is True and need.need_id not in explicit_retry_consumed
            if request["retry_empty_result"]:
                explicit_retry_consumed.add(need.need_id)
            context = {
                "phase": phase, "output_dir": root / "external" / _safe_id(need.need_id) / f"round_{round_index}",
                "topic_id": config.topic_id, "plan": dict(plan or {}), "pool_rows": working_pool,
                "pool_by_id": pool_by_id, "source_handle_map": dict(source_handle_map or {}),
                "prior_tool_results": dict(prior_tool_results or {}), "prior_directed": dict(prior_directed or {}),
                "shared_deep_read_budget": config.shared_deep_read_budget,
                "skip_local_triage": True,
            }
            if kind_by_id.get(need.need_id) == "supplement":
                if supplement_runner is None or not allow_external:
                    return {"status": "unmet", "usable_content": "",
                            "still_missing": _text(request.get("still_missing")) or need.question}
                request["targeted_queries"] = [dict(item) for item in queries if isinstance(item, Mapping)]
                plan_facets = [_text(item.get("id")) for item in (plan or {}).get("facets") or ()
                               if isinstance(item, Mapping) and _text(item.get("id"))]
                requested_facets = [item for item in request.get("reuse_plan_facet_ids") or [] if item in plan_facets]
                original_facets = [_text(item.get("facet_id")) for item in request_by_id.get(need.need_id, {}).get("targeted_queries") or []
                                   if isinstance(item, Mapping) and _text(item.get("facet_id"))]
                routing_facet = next(iter(requested_facets or original_facets or plan_facets), "F1")
                for query in request["targeted_queries"]:
                    if not _text(query.get("facet_id")):
                        query["facet_id"] = routing_facet
                raw = dict(supplement_runner([request], **context))
                before = {str(row.get("_paper_id")): json.dumps(row, ensure_ascii=False, sort_keys=True, default=_json_default) for row in working_pool}
                _merge_supplement_pool_updates(working_pool, {"supplement_results": [raw]})
                pool_by_id.update({str(row.get("_paper_id")): row for row in working_pool})
                changed = [row for row in working_pool if before.get(str(row.get("_paper_id"))) != json.dumps(row, ensure_ascii=False, sort_keys=True, default=_json_default)]
                _extend_planning_material_index(index_path, changed, root / "index_updates" / _safe_id(need.need_id) / str(round_index), config.topic_id)
                external_results.setdefault(need.need_id, []).append(raw)
                from .practical_materials import has_practical_content
                groups: list[Mapping[str, Any]] = []
                pending = [raw]
                while pending:
                    group = pending.pop(0)
                    if not isinstance(group, Mapping):
                        continue
                    groups.append(group)
                    pending.extend(group.get("results") or [])
                def content_aliases(value: Any) -> Any:
                    if isinstance(value, Mapping):
                        return {({"summary": "explanation", "mechanisms": "details"}.get(key, key)): content_aliases(item)
                                for key, item in value.items()}
                    if isinstance(value, (list, tuple)):
                        return [content_aliases(item) for item in value]
                    return value

                useful_values: list[str] = []
                statuses: set[str] = set()
                remaining_values: list[str] = []
                failure_errors: list[str] = []
                for group in groups:
                    judgment = group.get("fulfillment_judgment")
                    observations = [group, judgment] if isinstance(judgment, Mapping) else [group]
                    for item in observations:
                        item_status = _text(item.get("substantive_gap_status") or item.get("status")).casefold()
                        if item_status in {"fulfilled", "partial", "unmet", "failed", "provider_error", "provider_failed", "unjudgeable", "unassessed"}:
                            statuses.add(item_status)
                        for key in ("usable_content", "useful_material", "auxiliary_material"):
                            value = item.get(key)
                            if value and has_practical_content({"useful_material": content_aliases(value)}):
                                useful_values.append(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False))
                        remaining_values.extend(_text(item.get(key)) for key in ("remaining_gap", "still_missing") if _text(item.get(key)))
                        if item_status in {"failed", "provider_error", "provider_failed"} or item.get("provider_failed") or item.get("outcome") in {
                            "retryable_provider_outage", "provider_access_error", "acquisition_or_judgment_failed"
                        }:
                            failure_errors.append(_text(item.get("error") or item.get("reason") or "provider_failed"))
                useful = "\n\n".join(dict.fromkeys(useful_values))
                remaining = "; ".join(dict.fromkeys(remaining_values))
                # A fulfilled child cannot close another unresolved child, nor
                # can a nonempty artifact/identifier substitute for an answer.
                answered = bool(useful) and statuses == {"fulfilled"} and not remaining
                status = "fulfilled" if answered else "partial" if useful else "failed" if failure_errors else "unmet"
                if status != "fulfilled" and not remaining:
                    remaining = _text(request.get("still_missing")) or need.question
                return {"status": status, "usable_content": useful, "still_missing": remaining,
                        "new_handles": [], "raw_result": raw, "provider_failed": bool(failure_errors and not useful),
                        "error": "; ".join(dict.fromkeys(failure_errors))}
            # External retrieval can be disabled while reading an already
            # downloaded paper remains available under the shared read budget.
            if directed_reader is None:
                return {"status": "unmet", "usable_content": "",
                        "still_missing": _text(request.get("still_missing")) or need.question}
            paper_id = _text(request.get("paper_id"))
            task_signature = _directed_task_signature(request)
            prior_material = read_materials.get(paper_id)
            prior_signature = read_task_signatures.get(paper_id) or _material_task_signature(prior_material)
            if not request["retry_empty_result"] and prior_material is not None and prior_signature and prior_signature == task_signature \
                    and _directed_material_runtime_compatible(prior_material, config, explicit_prior_ids) \
                    and _directed_material_compatible(request, prior_material) \
                    and _prior_read_source_compatible(pool_by_id.get(paper_id, {}), prior_material):
                raw = {"status": "reused_prior_deep_read", "materials": [dict(prior_material)],
                       "consumed_paper_ids": [paper_id], "task_reused": True}
            elif (
                not request["retry_empty_result"]
                and _directed_material_partial_reuse_compatible(
                    request, prior_material,
                    candidate=pool_by_id.get(paper_id, {}),
                    config=config,
                    explicit_prior_ids=explicit_prior_ids,
                )
            ):
                raw = _directed_material_partial_reuse_result(request, prior_material)
            elif paper_id not in consumed_ids and len(consumed_ids) >= config.shared_deep_read_budget:
                return {"status": "unmet", "usable_content": "",
                        "still_missing": _text(request.get("still_missing")) or need.question,
                        "outcome": "shared_deep_read_budget_exhausted"}
            else:
                prefetched = prefetched_directed.pop((paper_id, task_signature), None)
                if prefetched is not None:
                    raw = dict(prefetched)
                else:
                    raw = dict(directed_reader([request], **context))
                consumed_ids.update(raw.get("consumed_paper_ids") or [])
                decorated_materials: list[dict[str, Any]] = []
                for item in raw.get("materials") or []:
                    if isinstance(item, Mapping) and _text(item.get("paper_id")):
                        decorated = _decorate_directed_material(
                            item, task=request, prior_material=prior_material,
                        )
                        decorated.setdefault("runtime_config", reader_settings)
                        item_paper_id = _text(item.get("paper_id"))
                        read_materials[item_paper_id] = decorated
                        read_task_signatures[item_paper_id] = task_signature
                        decorated_materials.append(decorated)
                raw["materials"] = decorated_materials
                _atomic_json(read_cache_path, {
                    "materials": read_materials,
                    "task_signatures": read_task_signatures,
                    "consumed_paper_ids": sorted(consumed_ids),
                })
            external_results.setdefault(need.need_id, []).append(raw)
            materials = raw.get("materials") or []
            material_statuses = [_directed_material_status(request, item) for item in materials if isinstance(item, Mapping)]
            useful = " ".join(
                json.dumps({
                    **(dict(item["content"]) if isinstance(item.get("content"), Mapping) else {}),
                    "question_material": _material_current_question_rows(item),
                    "plain_text": _text(item.get("plain_text")),
                }, ensure_ascii=False, sort_keys=True)
                for item in materials
                if isinstance(item, Mapping) and _directed_material_status(request, item) != "unmet"
            )
            status = "fulfilled" if "fulfilled" in material_statuses else "partial" if useful else "unmet"
            raw_status = _text(raw.get("status")).casefold()
            provider_failed = bool(raw.get("provider_failed")) or raw_status in {"failed", "provider_failed", "provider_error"}
            if provider_failed and not useful:
                status = "failed"
            added = [_text(item.get("paper_id")) for item in materials if isinstance(item, Mapping) and _text(item.get("paper_id"))]
            still_missing = ""
            if status != "fulfilled":
                still_missing = _text(raw.get("still_missing")) if raw.get("partial_reused") else ""
                still_missing = still_missing or _text(request.get("still_missing")) or need.question
            return {"status": status, "still_missing": still_missing,
                    "usable_content": useful, "new_handles": added, "raw_result": raw,
                     "consumed_paper_ids": list(raw.get("consumed_paper_ids") or []),
                     "provider_failed": provider_failed and not useful,
                     "error": _text(raw.get("error") or raw.get("reason")) if provider_failed and not useful else ""}

        # Perform independent directed reads before the stateful loop starts.
        # The loop still consumes one projected row at a time, preserving its
        # journal, owner, cache, and budget bookkeeping order.
        prefetch_directed_tasks()
        loop_config = LoopConfig(
            index_path=index_path, journal_path=root / "retrieval_loop.jsonl",
            max_rounds=3, max_empty_rounds=2, max_queries_per_round=3,
            shared_deep_read_budget=config.shared_deep_read_budget,
        )
        loop_result = run_retrieval_loop(
            needs, loop_config, local_triage=local_triage, external_closure=external_closure,
            resume=resume, refine_queries=refine_queries, prior_consumed_paper_ids=sorted(consumed_ids),
            retry_need_ids=[need_id for need_id, request in request_by_id.items()
                            if request.get("retry_empty_result") is True and need_id not in cached_answer_by_id],
        )
        if local_index_path is None:
            # External closure can add a real supplement after preflight.
            # Publish the managed index source signature for that final pool
            # before writing the retrieval cache, so a later phase recognizes
            # the same saved material instead of treating the rebuilt index as
            # a new lookup contract.
            index_path = _ensure_default_planning_material_index(config, working_pool, index_path=None)
            try:
                managed_meta = _read_json(_default_planning_index_meta_path(index_path))
            except ProgressivePlanError:
                managed_meta = {}
            final_signature = _text(managed_meta.get("source_signature")) if isinstance(managed_meta, Mapping) else ""
            local_index_generation = [["managed_source_signature", final_signature]] if final_signature else []
        materials_by_chapter: dict[str, list[dict[str, Any]]] = {}
        supplement_results: list[dict[str, Any]] = []
        returned_supplement_signatures: set[str] = set()

        def append_returned_supplement_results(results: Sequence[Mapping[str, Any]]) -> None:
            """Keep saved material visible to the outer pool merger.

            A journal result can belong to an older need contract after the
            managed local index is rebuilt.  Returning its saved result lets
            the outer planner retain the real derived pool, while the current
            retrieval loop remains the only source of need status and owner
            bindings.  Do not copy the old need id into the current state.
            """

            for result in results:
                if not isinstance(result, Mapping):
                    continue
                item = dict(result)
                signature = _material_content_signature(item)
                if signature in returned_supplement_signatures:
                    continue
                returned_supplement_signatures.add(signature)
                supplement_results.append(item)

        # The journal replay above is intentionally used before need-id
        # derivation for local indexing.  Preserve the same saved envelopes in
        # the runner result so the outer planner's merger sees the material as
        # well.  This does not mark an old need answered or bind it to a new
        # owner; it only exposes the immutable source result for pool merging.
        if journal_persisted:
            append_returned_supplement_results(journal_persisted)
        directed_results: list[dict[str, Any]] = []
        for need_state in loop_result.get("needs") or []:
            need_id = _text(need_state.get("need_id"))
            need_info = need_state.get("need") if isinstance(need_state.get("need"), Mapping) else {}
            owners = [_text(item) for item in need_info.get("owners") or need_state.get("owners") or () if _text(item)]
            local = need_state.get("local_triage") if isinstance(need_state.get("local_triage"), Mapping) else local_results.get(need_id, {})
            restored = [entry for entry in need_state.get("external_results") or [] if isinstance(entry, Mapping)]
            delivered = ([*restored, *external_results.get(need_id, [])] if kind_by_id.get(need_id) == "supplement"
                         else restored or external_results.get(need_id, []))
            raw_results = [dict(item) for item in delivered if isinstance(item, Mapping)]
            if kind_by_id.get(need_id) == "supplement":
                prior_raw = [result for cached in inherited_by_id.get(need_id, [])
                             for result in cached.get("state", {}).get("external_results") or [] if isinstance(result, Mapping)]
                unique = {}
                for result in _supplement_bind_results([*prior_raw, *raw_results], owners):
                    unique[json.dumps(result, ensure_ascii=False, sort_keys=True, default=_json_default)] = result
                raw_results = list(unique.values())
                need_state["external_results"] = raw_results
                contract = contract_by_id[need_id]
                key = contract["reuse_key"]
                previous = cache_records.get(key) or {}
                bindings = list(previous.get("owner_bindings") or [])
                binding = {"phase": phase, "owners": owners}
                if binding not in bindings:
                    bindings.append(binding)
                fingerprints = {
                    paper_id: _supplement_source_fingerprint(current_sources.get(paper_id) or pool_by_id[paper_id])
                    for paper_id in _supplement_used_papers(need_state)
                    if paper_id in current_sources or paper_id in pool_by_id
                }
                if previous and previous.get("source_fingerprints") != fingerprints:
                    history_key = key + ":prior:" + _material_content_signature(previous)
                    cache_records.setdefault(history_key, previous)
                supplement_fingerprints = {paper_id: _supplement_material_fingerprints(pool_by_id[paper_id])
                                           for paper_id in fingerprints if paper_id in pool_by_id}
                cache_records[key] = {"contract": contract, "state": dict(need_state),
                                      "source_fingerprints": fingerprints, "supplement_fingerprints": supplement_fingerprints,
                                      "owner_bindings": bindings,
                                      "local_index_generation": local_index_generation,
                                      "local_nominations": sorted({_text(row.get("canonical_paper_id") or row.get("paper_id"))
                                          for row in request_by_id.get(need_id, {}).get("known_papers") or [] if isinstance(row, Mapping)
                                          and _text(row.get("canonical_paper_id") or row.get("paper_id"))})}
                need_state["reuse_key"] = key
                need_state["reused_answer"] = need_id in cached_answer_by_id
            raw = raw_results[-1] if raw_results else {}
            if raw_results:
                if kind_by_id.get(need_id) == "supplement":
                    append_returned_supplement_results(raw_results)
                else:
                    directed_results.extend(raw_results)
            usable = _text(need_state.get("usable_content") or local.get("usable_content"))
            writer = _local_writer_context(local, omit_gap_limit=_supplement_answered(need_state))
            sources = writer.get("sources") if isinstance(writer.get("sources"), list) else local.get("passages") or []
            if raw_results and kind_by_id.get(need_id) == "directed":
                directed_materials = [
                    item for result in raw_results for item in (result.get("materials") or [])
                    if isinstance(item, Mapping) and _text(item.get("paper_id"))
                ]
                sources = [
                    {"paper_id": _text(item.get("paper_id")),
                     "source_handle": paper_to_handle.get(_text(item.get("paper_id"))),
                     "title": _text(item.get("title") or item.get("paper_title"))}
                    for item in directed_materials
                ] or sources
            if raw_results and kind_by_id.get(need_id) == "supplement":
                pending = list(raw_results)
                collected_sources: list[Mapping[str, Any]] = []
                collected_values: list[str] = []
                while pending:
                    group = pending.pop(0)
                    if not isinstance(group, Mapping):
                        continue
                    pending.extend(group.get("results") or [])
                    judgment = group.get("fulfillment_judgment") if isinstance(group.get("fulfillment_judgment"), Mapping) else {}
                    values = judgment.get("useful_material") or judgment.get("auxiliary_material") or []
                    if isinstance(values, str):
                        values = [values]
                    if isinstance(values, (list, tuple)):
                        collected_values.extend(str(item) for item in values if str(item).strip())
                    collected_sources.extend(item for item in group.get("source_units") or () if isinstance(item, Mapping))
                if not usable:
                    usable = " ".join(dict.fromkeys(collected_values))
                sources = [*sources, *[{**dict(item.get("record_identity") or {}), **dict(item)} for item in collected_sources]]
            if usable or writer:
                material = dict(writer)
                material.update({"need_id": need_id, "chapter_ids": owners, "question": _text(need_info.get("question")),
                                 "decision": _text(need_state.get("action") or local.get("decision")),
                                 "usable_content": usable,
                                 # A completed closure explicitly clears this field. Do not
                                 # revive the earlier local lookup's unresolved question.
                                 "still_missing": _text(need_state["still_missing"] if "still_missing" in need_state
                                                        else local.get("still_missing")),
                                 "sources": [dict(item) for item in sources if isinstance(item, Mapping)]})
                for owner in owners:
                    materials_by_chapter.setdefault(owner, []).append(dict(material))
        if contract_by_id:
            _atomic_json(cache_path, {"schema_version": "optomind.retrieval_need_cache.v1", "records": cache_records})
        return {
            "phase": phase, "status": "complete", "retrieval_loop": loop_result,
            "supplement_results": supplement_results, "directed_results": directed_results,
            "tool_materials_by_chapter": materials_by_chapter,
            "consumed_paper_ids": sorted(consumed_ids),
        }
    # Explicit external indexes retain the collector's strict generation check.
    run.completed_stage_cache_uses_managed_index = local_index_path is None
    return run


def make_directed_reading_runner(
    config: ProgressivePlannerConfig,
    *,
    key_file: str | Path,
    budget_ledger_path: str | Path,
    budget_limit_cny: float,
    prior_readings: Sequence[Mapping[str, Any]] = (),
    local_formula_enhancer: Callable[..., Any] | None = None,
) -> Callable[..., Mapping[str, Any]]:
    """Build a callable adapter over existing snapshots and DirectedReadingStore."""
    def run(tasks: Sequence[Mapping[str, Any]], **context: Any) -> Mapping[str, Any]:
        if not tasks:
            return {"status": "not_requested", "materials": [], "consumed_paper_ids": [], "attempted_paper_ids": []}
        from .directed_reading import AdmissionError, DirectedReadingStore, build_directed_request, run_directed_reading

        phase_root = Path(context.get("output_dir") or config.output_dir / str(context.get("phase") or "tools"))
        store = DirectedReadingStore(config.output_dir / "directed_reading.sqlite", core_cap=max(1, config.shared_deep_read_budget))
        plan = context.get("plan") if isinstance(context.get("plan"), Mapping) else {}
        topic = _text(plan.get("research_question") or plan.get("review_title") or plan.get("question_en") or plan.get("question") or config.topic_id)
        topic_binding = "progressive-review:" + config.topic_id
        pool_by_id = context.get("pool_by_id") if isinstance(context.get("pool_by_id"), Mapping) else {}
        results: list[dict[str, Any]] = []
        prior_by_id = {str(row.get("paper_id")): dict(row) for row in prior_readings if isinstance(row, Mapping) and _text(row.get("paper_id"))}

        def normalize_question_rows(task: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
            normalized = _directed_task_requirements(task)
            questions = []
            for row in normalized["questions"]:
                question = dict(row)
                gap_key = ""
                for raw in task.get("questions") or ():
                    if isinstance(raw, Mapping) and _text(raw.get("question")) == row["question"]:
                        gap_key = _text(raw.get("gap_key") or raw.get("knowledge_gap"))
                        break
                question["gap_key"] = gap_key or "; ".join(normalized["knowledge_gaps"])
                questions.append(question)
            outputs = [dict(row) for row in normalized["required_outputs"]]
            return questions, outputs

        def read_one(task: Mapping[str, Any]) -> dict[str, Any]:
            paper_id = _text(task.get("paper_id"))
            candidate = pool_by_id.get(paper_id)
            if not isinstance(candidate, Mapping):
                return {"paper_id": paper_id, "status": "unavailable", "reason": "paper_not_in_current_pool"}
            questions, outputs = normalize_question_rows(task)
            signature_task = {
                **dict(task), "questions": questions, "required_outputs": outputs,
                "knowledge_gaps": task.get("knowledge_gaps") or task.get("knowledge_gap")
                or task.get("reasons") or task.get("reason") or [],
            }
            task_signature = _directed_task_signature(signature_task)
            reused = prior_by_id.get(paper_id)
            source_identity = _candidate_identity(candidate)
            if reused and _saved_card_identity_conflict(source_identity, reused) is not None:
                reused = None  # Different-paper text is not history for this source.
            current_source = _directed_source_state(candidate)
            if current_source.get("material_identity_conflict"):
                return {"paper_id": paper_id, "status": "unavailable", "reason": "source_identity_conflict"}
            if reused and local_formula_enhancer is None and _directed_material_compatible(signature_task, reused) and _prior_read_source_compatible(candidate, reused):
                return {
                    "paper_id": paper_id,
                    "status": "reused_prior_deep_read",
                    "material": _decorate_directed_material(reused, task=signature_task),
                }
            if candidate.get("root_review_note"):
                retained = {**dict(reused), "current_question_material": [],
                            "prior_reading_compatibility": "review_account_unverified"} if reused else {}
                return {"paper_id": paper_id, "status": "review_reported_no_reacquire",
                        "reason": "Use the attributed account already supplied by its source review.",
                        "blocked_paper_id": paper_id, **({"material": retained} if retained else {})}
            snapshot = _snapshot_for_candidate(candidate)
            if snapshot is None:
                retained = {**dict(reused), "prior_question_material": _material_question_rows(reused),
                            "current_question_material": [], "prior_reading_compatibility": "current_snapshot_unavailable"} if reused else {}
                return {"paper_id": paper_id, "status": "partial" if retained else "unavailable",
                        "reason": "existing_snapshot_not_found", **({"material": retained} if retained else {})}
            card = _card_for_candidate(candidate)
            formula_enhancement_path = None
            if local_formula_enhancer is not None:
                try:
                    formula_enhancement_path = local_formula_enhancer(snapshot_dir=snapshot,
                        output_dir=phase_root / "local_formula" / _safe_id(paper_id))
                except Exception as exc:
                    return {"paper_id": paper_id, "status": "unavailable", "reason": "local_formula_enhancement_failed",
                            "error": f"{type(exc).__name__}:{exc}", "ordinary_snapshot_path": str(snapshot)}
            identity = card.get("paper_identity") if isinstance(card.get("paper_identity"), Mapping) else {}
            a_summary = card.get("general_understanding") if isinstance(card.get("general_understanding"), Mapping) else {}
            planning = candidate.get("planning_view") if isinstance(candidate.get("planning_view"), Mapping) else {}
            planning_identity = planning.get("paper_identity") if isinstance(planning.get("paper_identity"), Mapping) else {}
            title = _text(identity.get("title") or planning_identity.get("title") or candidate.get("title"))
            chapter_ids = _directed_chapter_ids(task)
            chapter_title = " / ".join(_text(item) for item in chapter_ids) or "Coordinated review"
            kind = _text(identity.get("paper_kind") or a_summary.get("paper_kind") or a_summary.get("study_type") or candidate.get("paper_kind") or "study")
            scope = _text((card.get("material") or {}).get("material_scope") if isinstance(card.get("material"), Mapping) else "") or planning.get("material_scope")
            nomination = {
                "canonical_paper_id": paper_id,
                "title": title,
                "doi": _text(source_identity.get("doi")),
                "paper_kind": kind,
                "material_scope": scope,
                "snapshot_dir": str(snapshot),
                "plan_path": str(config.plan_path),
                "nomination_reason": _text(task.get("reason") or task.get("knowledge_gap") or "Needed to resolve a specific coordinated review question."),
                "expected_information_gain": "Provides paper-specific findings, conditions, and limits for the requested comparison.",
                "core_justification": "The coordinated outline names this source for a specific evidence need.",
                "knowledge_gap": "; ".join(_text(item) for item in (task.get("knowledge_gaps") or [task.get("knowledge_gap") or task.get("reason") or "The coordinated outline identifies an unresolved evidence question."]) if _text(item)),
                "required_outputs": [row["output_id"] for row in outputs],
                "questions": questions,
                "approve_core": True,
                "substantive_review": "review" in kind.casefold() or "meta-analysis" in kind.casefold(),
                "metadata": {"chapter_ids": chapter_ids, "request_origin": str(context.get("phase") or "progressive_review"),
                             **({"section": _text(task.get("section"))} if _text(task.get("section")) else {})},
            }
            request = build_directed_request(
                review_id=config.topic_id,
                topic=topic,
                chapter={"chapter_id": "coordinated_scope", "title": chapter_title},
                questions=questions,
                required_outputs=outputs,
                candidates=[nomination],
                topic_binding=topic_binding,
            )
            admission = store.admit_candidates(config.topic_id, topic_binding, [nomination], topic_hash=config.topic_id)
            if not admission or admission[0].get("admission_status") != "approved_core":
                return {"paper_id": paper_id, "status": "unavailable", "reason": "directed_read_not_admitted", "admission": admission}
            task_payload = {"questions": questions, "required_outputs": outputs, "gap_keys": sorted(set(_directed_task_requirements(task)["knowledge_gaps"]) | {_text(row.get("gap_key")) for row in questions if _text(row.get("gap_key"))})}
            output_dir = phase_root / "directed" / _safe_id(paper_id)
            try:
                result = run_directed_reading(
                    request=request,
                    paper=nomination,
                    snapshot_dir=snapshot,
                    formula_enhancement_path=formula_enhancement_path,
                    output_dir=output_dir,
                    store=store,
                    task=task_payload,
                    key_file=key_file,
                    budget_ledger_path=budget_ledger_path,
                    budget_limit_cny=budget_limit_cny,
                    model=config.reader_model,
                    max_output_tokens=config.chapter_output_tokens,
                    thinking_budget=config.reader_thinking_budget,
                    retry_empty_result=task.get("retry_empty_result") is True or context.get("retry_empty_result") is True,
                )
                artifact = result.get("output") if isinstance(result.get("output"), Mapping) else {}
                if local_formula_enhancer is not None:
                    artifact = {**dict(artifact), "runtime_config": _directed_reader_settings(config)}
                material = _decorate_directed_material(artifact, task=signature_task, prior_material=reused)
                return {**dict(artifact), "paper_id": paper_id, "status": _directed_material_status(signature_task, artifact), "output_dir": str(result.get("output_dir") or output_dir), "material": material, "task_signature": task_signature, "reused": bool(result.get("reused")), "network_call": bool(result.get("network_call"))}
            except Exception as exc:
                return {"paper_id": paper_id, "status": "failed", "error": type(exc).__name__,
                        **({"reason": str(exc)} if isinstance(exc, AdmissionError) else {})}

        def read_identified(task: Mapping[str, Any]) -> dict[str, Any]:
            # Batch slicing uses the original request identity on every branch,
            # including admission failures and unavailable local snapshots.
            try:
                result = read_one(task)
            except Exception as exc:
                result = {"paper_id": _text(task.get("paper_id")), "status": "failed",
                          "error": type(exc).__name__,
                          **({"reason": str(exc)} if isinstance(exc, AdmissionError) else {})}
            return {**result, "task_signature": _directed_task_signature(task)}

        with ThreadPoolExecutor(max_workers=max(1, config.reader_workers)) as executor:
            futures = [executor.submit(read_identified, task) for task in tasks]
            for future in as_completed(futures):
                results.append(future.result())
        results.sort(key=lambda row: _text(row.get("paper_id")))
        attempted = sorted({_text(row.get("paper_id")) for row in results if _text(row.get("paper_id"))})
        consumed = sorted({_text(row.get("paper_id")) for row in results if row.get("status") in {"fulfilled", "partial", "unmet", "failed", "reused_prior_deep_read"} and _text(row.get("paper_id"))})
        blocked = [_text(row.get("blocked_paper_id")) for row in results if _text(row.get("blocked_paper_id"))]
        materials = [dict(row.get("material") or {}) for row in results if isinstance(row.get("material"), Mapping) and row.get("material")]
        failed_rows = [row for row in results if _text(row.get("status")).casefold() in {"failed", "provider_failed", "provider_error"}]
        has_useful = any(row.get("status") in {"fulfilled", "partial", "reused_prior_deep_read"} for row in results)
        aggregate_status = "fulfilled" if all(row.get("status") in {"fulfilled", "reused_prior_deep_read"} for row in results) else "partial" if has_useful else "unmet"
        provider_failed = bool(failed_rows and not has_useful)
        if provider_failed:
            aggregate_status = "failed"
        return {"status": aggregate_status, "provider_failed": provider_failed,
                "failed_paper_ids": sorted({_text(row.get("paper_id")) for row in failed_rows if _text(row.get("paper_id"))}),
                "results": results, "materials": materials, "consumed_paper_ids": consumed,
                "attempted_paper_ids": attempted, "blocked_paper_ids": blocked}
    return run


def _tool_material_keys(item: Mapping[str, Any]) -> list[str]:
    """One dedupe key per source handle inside a writer-material item."""

    sources = item.get("sources")
    handles: list[str] = []
    if isinstance(sources, (list, tuple)):
        for source in sources:
            if isinstance(source, Mapping) and _text(source.get("source_handle")):
                handles.append(_text(source["source_handle"]))
    if not handles and _text(item.get("source_handle")):
        handles.append(_text(item["source_handle"]))
    need = _text(item.get("need_id"))
    return [need + "|" + handle for handle in handles] or [need + "|"]


def _tool_material_for_prompt(item: Mapping[str, Any]) -> dict[str, Any]:
    """Compact a writer-material record for the chapter-details model input."""

    sources = []
    for source in item.get("sources") or ():
        if not isinstance(source, Mapping):
            continue
        # A saved collector row can omit the display handle before the pool
        # binder runs. Use only this record's explicit identity; never invent
        # a local P label. All identity and scientific fields remain compared.
        identity = source.get("record_identity")
        identity = identity if isinstance(identity, Mapping) else {}
        handle = (source.get("source_handle") or identity.get("source_handle")
                  or identity.get("canonical_paper_id") or identity.get("paper_id")
                  or source.get("canonical_paper_id") or source.get("paper_id"))
        sources.append({
            "source_handle": _text(handle),
            **({key: source[key] for key in ("paper_id", "canonical_paper_id", "doi", "record_identity",
                                            "unresolved_source_handle", "identity_status") if source.get(key)}),
            "title": _text(source.get("title")),
            "year": _text(source.get("year")),
            "reading_role": _text(source.get("reading_role")),
            "material_depth": _text(source.get("material_depth")),
            "section_path": list(source.get("section_path") or []),
        })
    result = {
        "need_id": _text(item.get("need_id")),
        "question": _text(item.get("question")),
        "intended_use": _text(item.get("intended_use")),
        "decision": _text(item.get("decision")),
        "usable_content": _text(item.get("usable_content")),
        "conditions": list(item.get("conditions") or []),
        "limits": list(item.get("limits") or []),
        "still_missing": _text(item.get("still_missing")),
        "sources": sources,
        "allowed_use": list(item.get("allowed_use") or []),
    }

    if item.get("provider_failed"):
        result.update({key: item[key] for key in ("status", "provider_failed", "error", "failure_stage") if key in item})
    return result


def _source_keys_in_value(value: Any) -> tuple[set[str], set[str]]:
    """Collect source handles and paper IDs actually cited by a chapter plan."""
    handles: set[str] = set()
    paper_ids: set[str] = set()

    def add(target: set[str], raw: Any) -> None:
        if isinstance(raw, Mapping):
            raw = raw.get("source_handle") or raw.get("reference_handle") or raw.get("paper_id") or raw.get("canonical_paper_id")
        if isinstance(raw, (list, tuple, set)):
            for item in raw:
                add(target, item)
            return
        text = _text(raw)
        if text:
            target.add(text)

    def visit(node: Any) -> None:
        if isinstance(node, Mapping):
            for key, child in node.items():
                if key in {"source_handle", "reference_handle", "source_handles", "reference_handles"}:
                    add(handles, child)
                elif key in {"source_id", "source_ids", "paper_id", "paper_ids", "canonical_paper_id"}:
                    add(paper_ids, child)
                visit(child)
        elif isinstance(node, (list, tuple)):
            for child in node:
                visit(child)
        elif isinstance(node, str):
            handles.update(re.findall(r"\bP\d{4,}\b", node))

    visit(value)
    return handles, paper_ids


def _chapter_review_source_materials(
    packet: Mapping[str, Any],
    *,
    include_deep_read: bool = False,
) -> list[dict[str, Any]]:
    """Compact only the A/B material for sources cited by this chapter.

    The whole-plan coordinator gets the compact shape (no deep reads): its job
    is cross-chapter placement, not re-reading every paper.  A chapter owner's
    revision call passes ``include_deep_read=True`` so late paid readings are
    reviewed together with the plan they must correct.
    """
    raw_materials = [item for item in packet.get("source_materials") or [] if isinstance(item, Mapping)]
    handles, paper_ids = _source_keys_in_value(packet.get("chapter_plan") or {})
    by_paper = {
        _text((item.get("paper_id"))): _text(item.get("source_handle"))
        for item in raw_materials
        if _text(item.get("paper_id")) and _text(item.get("source_handle"))
    }
    available_handles = {_text(item.get("source_handle")) for item in raw_materials if _text(item.get("source_handle"))}
    used_handles = handles | {by_paper[paper_id] for paper_id in paper_ids if paper_id in by_paper}
    used_handles.update(paper_id for paper_id in paper_ids if paper_id in available_handles)
    output: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_materials:
        handle = _text(item.get("source_handle"))
        if not handle or handle not in used_handles or handle in seen:
            continue
        seen.add(handle)
        row = {
            key: item[key]
            for key in (
                "source_handle", "paper_id", "title", "doi", "year", "material_depth",
                "study_summary_A", "review_planning_B", "supplement_gap_material",
                "supplement_gap_materials", "supplement_material", "supplement_materials",
                "local_passages", "tool_materials", "tool_supplement_materials", "material_identity_conflict",
            )
            if key in item
        }
        if include_deep_read and item.get("deep_read_material"):
            row["deep_read_material"] = _compact_reading_material(item.get("deep_read_material"))
        output.append(row)
    return output


def merge_tool_materials_into_packets(
    packets: Sequence[Mapping[str, Any]],
    tool_materials: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Attach new tool-returned material to the writer packets that should use it.

    Work order 05: material found by the shared queue has to reach the writing
    input, not just the planner's own summary.  A material item carries the
    chapter and unit it was gathered for; the packet keeps every item under the
    program-managed handle so the writer can cite it, and the packet records
    which questions are still open.

    Work order review-v2/01: an item attaches to a single source only when its
    COMPLETE source set is one distinct identity that resolves to a handle
    present in the chapter's own ``source_materials``; it is then merged into
    that source's ``tool_supplement_materials`` so the writing side consumes it
    through the per-source catalog instead of an unread packet top-level list.
    Items citing further sources that never resolved to a handle (paper_id or
    DOI only), several sources, or an unknown handle stay at the chapter level
    with their source set intact; a multi-source synthesis is never folded
    into one paper's record.  ``need_id`` groups rounds of one information
    need: fully identical duplicates fold, a clear update replaces the earlier
    round, complementary content for the same need survives.
    """

    by_chapter: dict[str, list[dict[str, Any]]] = {}
    unassigned: list[dict[str, Any]] = []
    for raw in tool_materials:
        if not isinstance(raw, Mapping):
            continue
        item = dict(raw)
        if isinstance(item.get("chapter_ids"), (list, tuple)):
            targets = [_text(value) for value in item["chapter_ids"] if _text(value)]
        else:
            targets = [_text(item.get("chapter_id"))] if _text(item.get("chapter_id")) else []
        for target in targets:
            by_chapter.setdefault(target, []).append(item)
        if not targets:
            unassigned.append(item)

    def item_handles(item: Mapping[str, Any]) -> list[str]:
        handles: list[str] = []
        for source in item.get("sources") or ():
            if isinstance(source, Mapping):
                handle = _text(source.get("source_handle"))
                if handle and handle not in handles:
                    handles.append(handle)
        return handles

    merged: list[dict[str, Any]] = []
    for packet in packets:
        row = dict(packet)
        chapter = row.get("chapter") if isinstance(row.get("chapter"), Mapping) else {}
        chapter_id = _text(row.get("chapter_id") or chapter.get("chapter_id") or chapter.get("id"))
        additions = resolve_tool_materials({**row,
            "tool_materials": [*by_chapter.get(chapter_id, []), *unassigned]})
        if additions:
            source_rows = [
                dict(item) if isinstance(item, Mapping) else item
                for item in (row.get("source_materials") or [])
            ]
            source_by_handle = {
                _text(item.get("source_handle")): item
                for item in source_rows
                if isinstance(item, Mapping) and _text(item.get("source_handle"))
            }
            existing = [item for item in (row.get("tool_materials") or []) if isinstance(item, Mapping)]
            seen = {key for item in existing for key in _tool_material_keys(item)}
            attached_any = False
            for item in additions:
                handles = item_handles(item)
                identities = distinct_tool_material_sources(item)
                if len(identities) == 1 and len(handles) == 1 and handles[0] in source_by_handle and not _text(item.get("unit_key")):
                    target = source_by_handle[handles[0]]
                    target["tool_supplement_materials"] = merge_tool_supplement_entry(
                        target.get("tool_supplement_materials") or [], tool_supplement_entry(item))
                    attached_any = True
                    continue
                keys = _tool_material_keys(item)
                if all(key in seen for key in keys):
                    continue
                seen.update(keys)
                existing.append(item)
            if attached_any or existing != list(row.get("tool_materials") or []):
                row["source_materials"] = source_rows
                row["tool_materials"] = [dict(item) for item in existing]
                row["tool_material_count"] = len(existing)
                row["open_questions"] = list(dict.fromkeys(
                    [*(row.get("open_questions") or []),
                     *[_text(entry.get("still_missing"))
                       for source in source_rows if isinstance(source, Mapping)
                       for entry in (source.get("tool_supplement_materials") or [])
                       if isinstance(entry, Mapping) and _text(entry.get("still_missing"))],
                     *[_text(item.get("still_missing")) for item in existing if _text(item.get("still_missing"))]]
                ))
        merged.append(row)
    return merged


def _render_json_block(value: Any) -> str:
    return "```json\n" + json.dumps(value, ensure_ascii=False, indent=2, default=_json_default) + "\n```"


def render_writer_packet_markdown(packet: Mapping[str, Any]) -> str:
    chapter = packet.get("chapter") if isinstance(packet.get("chapter"), Mapping) else {}
    plan = packet.get("chapter_plan") if isinstance(packet.get("chapter_plan"), Mapping) else {}
    lines = [f"# {_text(chapter.get('title') or chapter.get('chapter_id'))}", "", f"**Review question:** {_text(packet.get('research_question'))}", "", "## Placement in the shared outline", ""]
    lines.extend(_render_readable(packet.get("shared_outline"), level=3, label="Shared outline"))
    lines.extend(_render_readable(packet.get("adjacent_chapters"), level=3, label="Adjacent chapters"))
    lines.extend(["", "## Writer-ready chapter plan", ""])
    lines.extend(_render_readable(plan, level=3))
    lines.extend(["", "## Supplied source material", ""])
    for row in packet.get("source_materials") or []:
        if not isinstance(row, Mapping):
            continue
        title = _text(row.get("title") or row.get("paper_id"))
        lines.extend([f"### {title}", "", f"- Source handle: `{_text(row.get('source_handle'))}`", f"- Paper ID: `{_text(row.get('paper_id'))}`"])
        if row.get("doi"):
            lines.append(f"- DOI: {_text(row.get('doi'))}")
        for key, label in (
            ("material_depth", "Available material depth"),
            ("study_summary_A", "Paper understanding from A"),
            ("review_planning_B", "Review-planning account from B"),
            ("supplement_gap_material", "Supplement material"),
            ("supplement_gap_materials", "Other supplement material"),
            ("local_passages", "Focused local passages"),
            ("deep_read_material", "Directed-reading material"),
        ):
            if row.get(key):
                lines.append("")
                lines.extend(_render_readable(row[key], level=4, label=label))
        lines.append("")
    lines.extend(["## Citation and scope rules", ""])
    lines.extend(_render_readable(packet.get("citation_namespace_rule") or packet.get("writer_handoff") or {}, level=3))
    return "\n".join(lines).rstrip() + "\n"


_FIELD_LABELS_ZH = {
    "title": "标题", "purpose": "本节作用", "scope": "范围", "thesis": "本章主张",
    "reader_objective": "读者应理解", "units": "论述单元", "subsections": "子节",
    "sections": "章节", "substantive_threads": "论证线索", "point": "核心观点",
    "substantive_point": "核心观点", "ordered_development": "展开顺序",
    "development": "展开方式", "cases": "具体研究与案例", "case": "案例",
    "paper_references": "论文依据", "references": "参考材料", "cross_paper_synthesis": "跨论文综合",
    "synthesis": "跨论文综合", "conditions": "适用条件", "evidence_conditions": "证据条件",
    "limitations": "边界与限制", "limits": "边界与限制", "transition": "承接下一节",
    "transitions": "章节衔接", "chapter_id": "章节编号", "review_title": "综述标题",
    "central_question": "中心问题", "central_thesis": "中心论点", "central_argument": "中心论证",
    "review_argument": "综述论证", "shared_scope": "共同范围", "shared_outline": "共同提纲",
    "material_theme_inventory": "材料主题", "unresolved_limits": "尚存限制",
    "source_handles": "来源", "source_handle": "来源编号", "paper_id": "论文编号",
    "bibliography": "文献信息", "finding": "研究发现", "method": "方法",
    "population": "研究对象", "model": "研究模型", "outcome": "研究结果",
    "comparison": "比较", "evidence_type": "证据类型", "review_reported": "综述转述的原始研究",
    "reason": "说明", "notes": "说明", "harmonization_notes": "统筹说明",
}


def _readable_label(key: str) -> str:
    if key in _FIELD_LABELS_ZH:
        return _FIELD_LABELS_ZH[key]
    return re.sub(r"[_-]+", " ", key).strip().capitalize()


def _render_readable(value: Any, *, level: int = 3, label: str = "") -> list[str]:
    """Render nested plan fields as headings and prose instead of JSON dumps."""
    if value is None or value == "" or value == [] or value == {}:
        return []
    label_text = _readable_label(label) if label else ""
    indent = "  " * max(0, level - 3)
    if isinstance(value, Mapping):
        data = dict(value)
        own_title = _text(data.get("title") or data.get("name") or data.get("label"))
        lines: list[str] = []
        if own_title:
            lines.append("#" * min(6, max(3, level)) + " " + own_title)
        elif label_text:
            lines.append("#" * min(6, max(3, level)) + " " + label_text)
        elif level == 3:
            lines.append("### 规划内容")
        for key, item in data.items():
            if key in {"title", "name", "label"} or item is None or item == "" or item == [] or item == {}:
                continue
            rendered = _render_readable(item, level=min(6, level + 1), label=str(key))
            lines.extend(rendered)
        return lines
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        items = list(value)
        if not items:
            return []
        lines: list[str] = []
        if label_text:
            lines.append("#" * min(6, max(3, level)) + " " + label_text)
        for index, item in enumerate(items, start=1):
            if isinstance(item, Mapping):
                title = _text(item.get("title") or item.get("name") or item.get("unit_title") or item.get("chapter_id"))
                if title:
                    lines.append(f"{indent}- **{title}**")
                    body = {key: child for key, child in item.items() if key not in {"title", "name", "unit_title", "chapter_id"} and child not in (None, "", [], {})}
                    for key, child in body.items():
                        lines.extend(_render_readable(child, level=min(6, level + 1), label=str(key)))
                else:
                    lines.append(f"{indent}- **{index}.**")
                    lines.extend(_render_readable(item, level=min(6, level + 1)))
            elif isinstance(item, (list, tuple)):
                lines.extend(_render_readable(item, level=min(6, level + 1)))
            else:
                lines.append(f"{indent}- {_text(item)}")
        return lines
    text = _text(value)
    if not text:
        return []
    if label_text:
        return [f"{indent}- **{label_text}:** {text}"]
    return [f"{indent}{text}"]


def render_plan_markdown(plan: Mapping[str, Any]) -> str:
    provisional = plan.get("provisional_scope") if isinstance(plan.get("provisional_scope"), Mapping) else {}
    title = _text(plan.get("review_title") or provisional.get("review_title") or plan.get("research_question") or "综述规划")
    lines = [f"# {title}", "", f"**研究问题：** {_text(plan.get('research_question'))}", f"**状态：** {_text(plan.get('status'))}", f"**规划阶段：** {_text(plan.get('completed_through') or '详细规划')}", ""]
    scope = plan.get("shared_scope") or plan.get("provisional_scope") or {}
    lines.extend(["## 综述范围与论证主线", ""])
    lines.extend(_render_readable(scope, level=3))
    lines.extend(["", "## 共同提纲", ""])
    outline = plan.get("shared_outline") or {}
    lines.extend(_render_readable(outline, level=3))
    lines.extend(["", "## 章节写作计划", ""])
    for row in plan.get("chapters") or []:
        if not isinstance(row, Mapping):
            continue
        chapter = row.get("chapter") if isinstance(row.get("chapter"), Mapping) else {}
        chapter_title = _text(chapter.get("title") or chapter.get("chapter_id") or "章节")
        lines.extend([f"### {chapter_title}", ""])
        for key in ("purpose", "scope", "substantive_threads"):
            if chapter.get(key):
                lines.extend(_render_readable(chapter[key], level=4, label=key))
        lines.extend(_render_readable(row.get("chapter_plan"), level=4, label="chapter_plan"))
        lines.append("")
    lines.extend(["## 写作材料包", ""])
    for row in plan.get("writer_packets") or []:
        if isinstance(row, Mapping):
            lines.append(f"- **{_text(row.get('chapter_id'))}:** {_text(row.get('source_material_count'))} 篇已整理来源；文件：`{_text(row.get('markdown_path'))}`")
    if plan.get("candidate_screening"):
        screening = plan["candidate_screening"]
        lines.extend(["", "## 材料覆盖", "", f"已读取完整 B 池，共 {screening.get('pool_rows_read', 0)} 条；其中 {screening.get('unique_sources_assigned', 0)} 篇至少分配到一章。未分配材料仍保留在 JSON 筛选记录中，文献数量不作为硬性门槛。"])
    if plan.get("whole_plan_improvement"):
        lines.extend(["", "## 全篇统筹调整", ""])
        lines.extend(_render_readable(plan["whole_plan_improvement"], level=3))
    if plan.get("deep_read_budget"):
        lines.extend(["", "## 定向精读", ""])
        lines.extend(_render_readable(plan["deep_read_budget"], level=3))
    return "\n".join(lines).rstrip() + "\n"


__all__ = [
    "SCHEMA_VERSION", "ProgressivePlanError", "ProgressivePlannerConfig", "ProgressiveReviewPlanner",
    "QwenProgressivePlanner", "load_original_plan", "load_planning_pool", "load_prior_readings", "qwen_local_token_counter",
    "make_planning_supplement_runner", "make_retrieval_loop_runner", "make_directed_reading_runner",
    "render_plan_markdown", "render_writer_packet_markdown",
]
