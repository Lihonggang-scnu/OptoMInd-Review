"""Run progressive review planning from the complete, already-read B pool."""
from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
import sys
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from optomind_research.runtime.upgrade3 import progressive_review_plan as planning
from scripts.upgrade3 import outline_strengthening_pipeline as strengthening_pipeline
from scripts.upgrade3.build_local_materials import (
    add_material_acquisition_arguments,
    make_material_acquirer_factory,
    material_parser_mode,
)


def parser():
    p = argparse.ArgumentParser(description="全量 B → 两级备料与规划 → 可写细纲与章节素材包")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--preflight", action="store_true", help="只读预检，不调用模型或检索")
    mode.add_argument("--run", action="store_true", help="运行真实规划与按需工具调用")
    p.add_argument("--pool", type=Path, required=True)
    p.add_argument("--plan", type=Path, required=True)
    p.add_argument("--output-dir", type=Path, required=True)
    p.add_argument("--topic-id", default="progressive-review")
    p.add_argument("--key-file", type=Path)
    p.add_argument("--budget-ledger", type=Path)
    p.add_argument("--budget-limit-cny", type=float)
    p.add_argument("--deep-read-limit", type=int, default=40)
    p.add_argument("--chapter-workers", type=int, default=3)
    p.add_argument("--reader-workers", type=int, default=3)
    p.add_argument("--chapter-model", default=planning.DEFAULT_READER_MODEL)
    p.add_argument("--chapter-details-input-target-tokens", type=int,
                   help="显式设置未完成章节细化的源记录分批输入质量目标（含保守裕量）；默认关闭，不改变模型硬容量")
    p.add_argument("--chapter-batch-candidates-from", type=Path,
                   help="显式保存响应清单；严格匹配原批请求后仅作为身份错误候选，最多一次同模型修复，不重买原请求")
    p.add_argument("--owner-candidates-from", type=Path,
                   help="显式导入严格匹配的 owner REQUEST/RESPONSE；仅作为拒绝候选重验证，失败时不回购原请求")
    p.add_argument("--material-triage-model", default=planning.DEFAULT_TRIAGE_MODEL,
                   help="本地材料判断模型，默认 Plus；独立于章节和精读模型")
    p.add_argument("--timeout-seconds", type=float, default=900)
    p.add_argument("--thinking-budget", type=int, default=planning.DEFAULT_PLANNER_THINKING_BUDGET,
                   help="Thinking allowance for every planner stage; 0 disables thinking")
    p.add_argument("--output-tokens", type=int, default=planning.DEFAULT_PLANNER_OUTPUT_TOKENS,
                   help="Answer allowance for every planner stage")
    p.add_argument("--reader-thinking-budget", type=int, default=planning.DEFAULT_READER_THINKING_BUDGET)
    p.add_argument("--reader-output-tokens", type=int, default=planning.DEFAULT_READER_OUTPUT_TOKENS)
    p.add_argument("--tokenizer", type=Path, default=planning.DEFAULT_TOKENIZER_PATH)
    p.add_argument("--prior-reading", type=Path, action="append", default=[])
    p.add_argument("--local-material-index", type=Path,
                   help="SQLite index built by planning_material_search; enables the local-first triage")
    p.add_argument("--no-external-supplement", action="store_true",
                   help="Triage locally and only emit external requests; never contact a provider")
    p.add_argument("--stop-after", choices=["level1", "level2"], default="")
    p.add_argument("--resume", action="store_true")
    p.add_argument("--recover-unpaid-directed-claims", type=Path,
                   help="显式恢复清单证明未获批准、未发出调用且旧进程已退出的精读 claim；保留原任务与失败记录")
    p.add_argument("--reuse-level2-producer-result", type=Path,
                   help="显式复用合同与输出哈希一致的已完成 level2 工具结果，保留其中 partial/failed 原状态")
    p.add_argument("--reuse-chapters-producer-result", type=Path,
                   help="显式复用合同与输出哈希一致的已完成 chapters 工具结果，保留其中 partial/failed 原状态")
    p.add_argument("--provisional-candidate-from", type=Path,
                   help="明确指定已保存 REQUEST.json/RESPONSE.json 的目录；仅导入兼容的本次候选，仍须原生范围规则协调，不视为质量验收")
    p.add_argument("--supplement-revalidation", type=Path, action="append", default=[],
                   help="显式复用既有补材料重验证 sidecar 的 SUPPLEMENT_INDEX.json；可重复，严格核对原请求、计划与材料池，不重买中断步骤")
    p.add_argument("--outline-strengthening", action=argparse.BooleanOptionalAction, default=True,
                   help="完整规划默认后置任务簇加强；--no-outline-strengthening 显式关闭，阶段停点与预检不会运行")
    p.add_argument("--outline-strengthening-output", type=Path,
                   help="加强恢复目录；默认是规划输出同级的 <output-dir>.outline_strengthening")
    p.add_argument("--retry-unresolved", action="store_true",
                   help="明确重试加强阶段保存的无效回答一次；保留已成功阶段、原尝试与预算记录")
    p.add_argument("--editorial-feedback", type=Path,
                   help="可选的内容编辑意见 JSON，交给已有审阅与章节返修环节")
    p.add_argument(
        "--planning-revision",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="默认启用 M1 材料导航与本地按需回填；--no-planning-revision 使用旧编排，但仍提供完整 A/B 材料",
    )
    p.add_argument(
        "--recover-chapters-from",
        type=Path,
        help="从明确指定的历史输出根恢复兼容的成功章节 owner plan；不扫描历史",
    )
    p.add_argument(
        "--recover-chapter",
        action="append",
        default=[],
        help="限制恢复的章节 ID，可重复传入；省略则按兼容性逐章判断",
    )
    add_material_acquisition_arguments(p, include_shared_budget_options=False)
    p.add_argument("--local-formula-config", type=Path, help="explicit offline CodeFormulaV2 batch profile; enhance a selected paper before directed reading")
    p.add_argument("--local-formula-cache-root", type=Path)
    return p


def budget_snapshot(path):
    if not path or not path.is_file():
        return None
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as db:
        limit = db.execute("SELECT value FROM budget_meta WHERE key='limit_cny'").fetchone()
        actual = float(db.execute("SELECT COALESCE(SUM(actual_cny),0) FROM reservations").fetchone()[0])
        held = float(db.execute("SELECT COALESCE(SUM(amount_cny),0) FROM reservations WHERE status IN ('reserved','uncertain')").fetchone()[0])
    value = float(limit[0]) if limit else None
    return {"limit_cny": value, "actual_cny": actual, "held_cny": held,
            "available_cny": value - actual - held if value is not None else None}


_SAFE_EXCEPTION_TYPE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]{0,79}$")


def _exception_chain(exc):
    """Return bounded exception type names without messages or payloads."""

    names = []
    seen = set()
    current = exc
    while isinstance(current, BaseException) and id(current) not in seen and len(names) < 8:
        seen.add(id(current))
        name = type(current).__name__
        if _SAFE_EXCEPTION_TYPE.fullmatch(name):
            names.append(name)
        current = current.__cause__ or current.__context__
    return names


def _failure_record(exc):
    """Build the small failure envelope shared by stderr and RUN_FAILURE.

    The direct transport already reduces an underlying network exception to a
    class name in ``record['error']``.  It is safe to retain that name as the
    cause hint, while messages, headers, and response bodies stay out of the
    structured additions here.
    """

    record = getattr(exc, "record", {})
    record = record if isinstance(record, dict) else {}
    chain = _exception_chain(exc)
    cause_type = chain[1] if len(chain) > 1 else record.get("cause_type") or record.get("error")
    if not isinstance(cause_type, str) or not _SAFE_EXCEPTION_TYPE.fullmatch(cause_type):
        cause_type = None
    status_code = getattr(exc, "status_code", None)
    if status_code is None:
        status_code = record.get("status_code")
    provider_error_code = record.get("provider_error_code")
    result = {"status": "failed", "error_type": type(exc).__name__, "error": str(exc)}
    if cause_type and cause_type != result["error_type"]:
        result["cause_type"] = cause_type
    if isinstance(status_code, int) and not isinstance(status_code, bool):
        result["status_code"] = status_code
    if isinstance(provider_error_code, str) and provider_error_code:
        result["provider_error_code"] = provider_error_code[:160]
    return result


def _mark_run_state_failed(output_dir, failure):
    """Close the durable run state when the outer CLI catches an exception."""

    path = Path(output_dir) / "RUN_STATE.json"
    if not path.is_file():
        return
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return
    if not isinstance(state, dict):
        return
    current_stage = state.get("current_stage", "")
    state.update({
        "status": "failed",
        "last_error": failure.get("error", ""),
        "last_error_type": failure.get("error_type", ""),
        # Preserve the stage that was active when the provider/validator
        # failed; clearing it makes an unattended resume look falsely idle.
        "current_stage": current_stage,
    })
    for key in ("cause_type", "status_code", "provider_error_code"):
        if key in failure:
            state[key] = failure[key]
    planning._atomic_json(path, state)


def preflight(cfg, args):
    from optomind_research.runtime.upgrade3.module4.runtime import estimated_cost_cny
    rows = planning.load_planning_pool(cfg.pool_path)
    planning._refresh_source_handles(rows)
    plan = planning.load_original_plan(cfg.plan_path)
    payload = {"topic_id": cfg.topic_id, "research_question": plan.get("question_en") or plan.get("question"),
               "original_plan": plan, "pool_row_count": len(rows),
               "candidate_pool": [r["_b_summary"] for r in rows],
               "required_behavior": {"read_all_candidates": True, "candidate_pool_is_complete": True, "do_not_force_use": True}}
    settings = planning._planner_call_settings(None, "provisional_scope", config=cfg)
    first_stage, candidate_import = "provisional_scope", None
    if cfg.provisional_candidate_from:
        record = planning._saved_provisional_candidate(cfg.provisional_candidate_from, payload, settings)
        planning._validate_provisional_scope_contract(planning._resolve_planner_handles(
            planning._stage_response(record), planning._refresh_source_handles(rows)), planning._refresh_source_handles(rows))
        payload = planning._provisional_authority_payload(payload, record)
        # Use the same identity construction as the native once-only stage.
        engine = planning.ProgressiveReviewPlanner(cfg, planner=lambda *_: None)
        payload["call_id"] = "provisional-authority"
        identity = engine._cache_contract("provisional_authority", payload)
        payload["call_id"] = "provisional-authority-" + identity[:40]
        first_stage, candidate_import = "provisional_authority", record["candidate_import"]
    messages = planning._messages_for(first_stage, payload)
    count = planning.qwen_local_token_counter(cfg.tokenizer_path)(b"", messages)
    reserved_input = math.ceil(count * planning.TOKEN_MARGIN_MULTIPLIER) + planning.TOKEN_FRAMING_MARGIN
    total = reserved_input + settings["output_tokens"] + settings["thinking_budget"]
    if total >= 1_000_000:
        raise planning.ProgressivePlanError(f"full_pool_context_too_large:{total}")
    missing = [str(r.get("card_path")) for r in rows if not Path(str(r.get("card_path") or "")).is_file()]
    return {"status": "preflight_only", "network_calls": 0, "paper_count": len(rows),
            "first_call_stage": first_stage, "provisional_candidate_import": candidate_import,
            "first_call_messages_sha256": planning._authority_digest(messages),
            "local_input_token_estimate": count, "input_with_estimation_margin": reserved_input,
            "total_context_with_output_and_thinking": total, "missing_card_paths": missing,
            "first_call_reservation_estimate_cny": estimated_cost_cny({"prompt_tokens": reserved_input,
                "completion_tokens": settings["output_tokens"] + settings["thinking_budget"]}, model=cfg.planner_model, conservative=True),
            "budget": budget_snapshot(args.budget_ledger), "deep_read_limit": cfg.shared_deep_read_budget,
            "planner_model": cfg.planner_model, "reader_model": cfg.reader_model,
            "material_triage_model": cfg.material_triage_model,
            "planning_helper_runtime_config": planning._planning_helper_settings(cfg),
            "planner_runtime_config": settings, "directed_reader_runtime_config": planning._directed_reader_settings(cfg),
            "planner_transport": {"name": planning.PLANNER_TRANSPORT, "stream": planning.PLANNER_STREAM},
            "material_parser_mode": material_parser_mode(args),
            "planning_revision_enabled": cfg.planning_revision_enabled,
            "chapter_material_view": "full_A_B",
            "notes": ["本地分词估算，真实用量以服务返回为准。", "首次调用成本不是完整流程费用。", "各级与章内按具体问题补充，先查本地、再小批外部检索；所有章节共享精读额度。"]}


def post_planning_handoff(cfg, args, plan_result):
    """Reuse the formal strengthening entry and publish a complete-plan pointer.

    ProgressiveReviewPlanner.run remains the planning API. This CLI composes its
    complete packets with run_pipeline; both keep their original stage caches.
    """
    enabled = bool(args.outline_strengthening)
    if args.stop_after:
        return {"outline_strengthening_enabled": enabled,
                "outline_strengthening": {"status": "not_run_stage_stop"}}
    if enabled:
        output = (args.outline_strengthening_output.resolve() if args.outline_strengthening_output else
                  cfg.output_dir.with_name(cfg.output_dir.name + ".outline_strengthening"))
        report = strengthening_pipeline.run_pipeline(argparse.Namespace(
            packet_root=str(cfg.output_dir), output=str(output), run=True,
            profile=strengthening_pipeline.cli.DEFAULT_PROFILE,
            access_profile=strengthening_pipeline.cli.DEFAULT_ACCESS_PROFILE,
            selection_profile=strengthening_pipeline.cli.DEFAULT_SELECTION_PROFILE,
            include_selection_material_index=False,
            on_demand_stream=True, on_demand_request_timeout=1800.0,
            on_demand_stream_overall_timeout=3600.0,
            tokenizer=str(cfg.tokenizer_path), budget_ledger=str(args.budget_ledger.resolve()),
            budget_limit=args.budget_limit_cny, key_file=str(args.key_file.resolve()),
            retry_unresolved=bool(args.retry_unresolved),
        ))
        pointer = strengthening_pipeline._load(Path(report["current_plan"]))
    else:
        # A partial scientific revision can still supply every valid chapter;
        # genuinely missing chapters/tasks must not become a usable handoff.
        base_plan, packets = strengthening_pipeline.load_complete_packets(cfg.output_dir)
        output = cfg.output_dir.with_name(cfg.output_dir.name + ".unstrengthened")
        target = strengthening_pipeline.export_complete_plan(base_plan, packets, output,
            provenance={"status": "original_valid_plan", "groups": [], "outline_strengthening_enabled": False})
        report = {"status": "disabled", "packet_root": str(target.resolve()),
                  "arrangement_not_run": True}
        pointer = strengthening_pipeline._load(output / "CURRENT_PLAN.json")
    pointer.update(planning_status=plan_result.get("status"), outline_strengthening_status=report["status"])
    pointer_path = cfg.output_dir / "CURRENT_PLAN.json"
    strengthening_pipeline._dump(pointer_path, pointer)
    return {"outline_strengthening_enabled": enabled, "outline_strengthening": report,
            "packet_root": pointer["packet_root"], "current_plan": str(pointer_path)}


def main(argv=None, *, regional_client_constructor=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = parser().parse_args(argv)
    if args.chapter_details_input_target_tokens is not None and args.chapter_details_input_target_tokens <= 0:
        parser().error("chapter_details_input_target_must_be_positive")
    try:
        selected_material_parser_mode = material_parser_mode(args)
    except ValueError as exc:
        parser().error(str(exc))
    if not args.planning_revision:
        print("Warning: --no-planning-revision selects legacy orchestration without M1 navigation; chapter planning still receives full A/B material.", file=sys.stderr)
    cfg = planning.ProgressivePlannerConfig(
        topic_id=args.topic_id, pool_path=args.pool.resolve(), plan_path=args.plan.resolve(),
        output_dir=args.output_dir.resolve(), shared_deep_read_budget=args.deep_read_limit,
        chapter_workers=args.chapter_workers, reader_workers=args.reader_workers,
        chapter_model=args.chapter_model,
        chapter_details_input_target_tokens=args.chapter_details_input_target_tokens,
        chapter_batch_candidates_from=args.chapter_batch_candidates_from.resolve() if args.chapter_batch_candidates_from else None,
        owner_candidates_from=args.owner_candidates_from.resolve() if args.owner_candidates_from else None,
        material_triage_model=args.material_triage_model,
        timeout_seconds=args.timeout_seconds, thinking_budget=args.thinking_budget,
        planner_output_tokens=args.output_tokens, tokenizer_path=args.tokenizer.resolve(),
        reader_thinking_budget=args.reader_thinking_budget, chapter_output_tokens=args.reader_output_tokens,
        local_formula_config_path=(args.local_formula_config.resolve() if args.local_formula_config else None),
        planning_revision_enabled=bool(args.planning_revision),
        local_material_index_path=(args.local_material_index.resolve() if args.local_material_index else None),
        recovery_from=(args.recover_chapters_from.resolve() if args.recover_chapters_from else None),
        recovery_chapters=tuple(args.recover_chapter or ()),
        provisional_candidate_from=(args.provisional_candidate_from.resolve() if args.provisional_candidate_from else None),
        supplement_revalidation_paths=tuple(path.resolve() for path in args.supplement_revalidation),
        level2_producer_reuse_manifest=(args.reuse_level2_producer_result.resolve() if args.reuse_level2_producer_result else None),
        chapters_producer_reuse_manifest=(args.reuse_chapters_producer_result.resolve() if args.reuse_chapters_producer_result else None),
    )
    try:
        if not args.run:
            result = preflight(cfg, args)
            result.update(outline_strengthening_enabled=bool(args.outline_strengthening),
                          outline_strengthening={"status": "not_run_preflight"})
            out = cfg.output_dir.parent / (cfg.output_dir.name + ".PREFLIGHT.json")
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        else:
            if not args.key_file or not args.budget_ledger or args.budget_limit_cny is None:
                raise planning.ProgressivePlanError("run_requires_key_file_and_shared_budget")
            if args.recover_unpaid_directed_claims:
                if not args.resume:
                    raise planning.ProgressivePlanError("directed_claim_recovery_requires_resume")
                from optomind_research.runtime.upgrade3.directed_claim_recovery import recover_unpaid_directed_claims
                recover_unpaid_directed_claims(
                    cfg.output_dir / "directed_reading.sqlite", review_id=cfg.topic_id,
                    manifest_path=args.recover_unpaid_directed_claims,
                    receipt_dir=cfg.output_dir / "directed_claim_recovery",
                )
            before = budget_snapshot(args.budget_ledger)
            # Always use the shared acquisition factory.  With no explicit
            # Docling/region flags it is the fast native route; deep layout is
            # only constructed when the caller opts in through those flags.
            acquirer_factory = make_material_acquirer_factory(
                args, regional_client_constructor=regional_client_constructor
            )
            rows = planning.load_planning_pool(cfg.pool_path)
            prior = planning.load_prior_readings(args.prior_reading, rows)
            planner = planning.QwenProgressivePlanner(
                model=cfg.planner_model, key_file=args.key_file, budget_ledger_path=args.budget_ledger,
                budget_limit_cny=args.budget_limit_cny, output_dir=cfg.output_dir,
                tokenizer_path=cfg.tokenizer_path, timeout_seconds=cfg.timeout_seconds,
                thinking_budget=cfg.thinking_budget, output_tokens=cfg.planner_output_tokens,
                chapter_model=cfg.chapter_model,
            )
            supplement = planning.make_planning_supplement_runner(
                cfg,
                key_file=args.key_file,
                budget_ledger_path=args.budget_ledger,
                budget_limit_cny=args.budget_limit_cny,
                local_index_path=(args.local_material_index.resolve() if args.local_material_index else None),
                allow_external=not args.no_external_supplement,
                acquirer_factory=acquirer_factory,
                deadline_seconds=args.deadline_seconds,
                request_timeout_seconds=args.request_timeout_seconds,
            )
            local_formula_enhancer = None
            if args.local_formula_config:
                from optomind_research.runtime.upgrade3.local_formula_materials import make_local_formula_enhancer
                local_formula_enhancer = make_local_formula_enhancer(args.local_formula_config,
                    cache_root=args.local_formula_cache_root or cfg.output_dir / "local_formula_cache")
            reader = planning.make_directed_reading_runner(cfg, key_file=args.key_file, budget_ledger_path=args.budget_ledger, budget_limit_cny=args.budget_limit_cny, prior_readings=prior,
                **({"local_formula_enhancer": local_formula_enhancer} if local_formula_enhancer is not None else {}))
            adaptive = planning.make_retrieval_loop_runner(
                cfg,
                key_file=args.key_file,
                budget_ledger_path=args.budget_ledger,
                budget_limit_cny=args.budget_limit_cny,
                local_index_path=(args.local_material_index.resolve() if args.local_material_index else None),
                allow_external=not args.no_external_supplement,
                supplement_runner=supplement,
                directed_reader=reader,
                prior_readings=prior,
            )
            flow = planning.ProgressiveReviewPlanner(
                cfg, planner=planner, supplement_runner=supplement, directed_reader=reader,
                prior_readings=prior, retrieval_loop_runner=adaptive,
            )
            editorial_feedback = (json.loads(args.editorial_feedback.read_text(encoding="utf-8-sig"))
                                  if args.editorial_feedback else None)
            result = flow.run(resume=args.resume, stop_after=args.stop_after,
                              editorial_feedback=editorial_feedback)
            handoff = post_planning_handoff(cfg, args, result)
            after = budget_snapshot(args.budget_ledger)
            usage = {"budget_before": before, "budget_after": after, "increment_cny": after["actual_cny"] - before["actual_cny"] if before and after else None}
            usage_path = cfg.output_dir / ("CALL_COST" + ("_" + args.stop_after if args.stop_after else "") + ".json")
            usage_path.write_text(json.dumps(usage, ensure_ascii=False, indent=2), encoding="utf-8")
            planning_status = result.get("status")
            strengthening_incomplete = (args.outline_strengthening and not args.stop_after and
                                        handoff["outline_strengthening"]["status"] != "complete")
            result = {"status": "outline_strengthening_partial" if strengthening_incomplete else planning_status,
                      "planning_status": planning_status,
                      "completed_through": result.get("completed_through", "chapter_details" if planning_status == "initial_draft" else "complete"),
                      "planning_revision_enabled": cfg.planning_revision_enabled,
                      "material_parser_mode": selected_material_parser_mode,
                      "chapter_material_view": "full_A_B",
                      "output_dir": str(cfg.output_dir), "chapter_count": len(result.get("chapters") or []),
                      "candidate_screening": {k: v for k, v in (result.get("candidate_screening") or {}).items() if k != "candidate_rows"},
                      "deep_read_budget": result.get("deep_read_budget"), **handoff, **usage}
            strengthening_pipeline._dump(cfg.output_dir / "PLANNING_RUN_REPORT.json", result)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 2 if args.run and not args.stop_after and result.get("status") != "complete" else 0
    except Exception as exc:
        error = _failure_record(exc)
        if cfg.output_dir.is_dir():
            import traceback
            (cfg.output_dir / "RUN_FAILURE.json").write_text(
                json.dumps({**error, "traceback": traceback.format_exc()}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            _mark_run_state_failed(cfg.output_dir, error)
        print(json.dumps(error, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
