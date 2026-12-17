# encoding: utf8

"""五档同义判断评测：以 annotate/ 既有标注为参考，逐模型独立报告。

step 0：直接同义判断（默认）；1/2：一次完整标注，禁用/启用查表；
3/4：特征、图式、判定分步标注，禁用/启用查表。语料类型使用配置目录名
（config_files/<目录名>），默认 localization；旧别名（方位词/location/loc、
趋向动词/direction/dir/direction_verb）仍会映射到内置目录，不从文件名推断。

用法：

    python evaluate --step 0 --corpus results/location_annotated.jsonl --models deepseek-flash
    python evaluate --step 3 --corpus results/direction_annotated.jsonl --corpus-type direction --models deepseek-flash qwen3.8-max
    python -m evaluate --step 4 --corpus results/location_annotated.jsonl --print-prompt

原始 SpaCE 句对（context1/context2/judge）先转成评测用 JSONL（样例文件不随仓库
分发，请把下面的路径换成你本地的原始句对文件）：

    python -m evaluate.import_sentence_pairs <原始句对文件>.json \\
        --output results/evaluate/sample_sentence_pairs.jsonl

只补跑某份明细里失败的条（默认同步，可临时调大请求超时）：

    python -m evaluate.rerun --details results/evaluate/<模型名>_step<N>_<时间>.details.jsonl \\
        --timeout-seconds 240

每个模型独立写 ``results/evaluate/<模型名>_step<N>_<YYYYMMDDTHHMMSSZ>.json``；
时间戳为 UTC（ISO 8601 基本格式，精确到秒），同一天可多次运行。默认另写同名
``.details.jsonl`` 逐条预测（``--no-details`` 可关）。模型之间并行、单模型内部
按 ``--workers`` 并发；``--batch auto/native/off`` 与 annotate 同一套语义。
auto 只在原生 Batch **受理前**不可用时回退同步；一旦受理，失败/缺失项只记
错误，不在评测层偷偷同步重发（避免改变口径和重复计费）。

注意：参考答案来自 annotate/ 的既有标注，不是人工金标准；报告里称「与参考标注
的一致率」，不把准确率表述成真实语言能力。待测模型可能参与过参考投票，解读时
应保留这一点。
"""

from __future__ import annotations

import argparse
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from utils.pipeline import file_paths
from annotate.material_paths import annotation_material_paths
from evaluate import data
from evaluate.inference import (
    ModelSpec as ModelSpec,
    actual_mode as actual_mode,
    cache_sidecar_paths as cache_sidecar_paths,
    public_model_info as public_model_info,
    public_reproducibility as public_reproducibility,
    run_model as run_model,
    sanitize_exception as sanitize_exception,
    sanitize_text as sanitize_text,
)
from evaluate.evaluate_run_config import (
    _canonical_corpus_type as _canonical_corpus_type,
    _corpus_type as _corpus_type,
    _fallback_model_info as _fallback_model_info,
    _non_negative_int as _non_negative_int,
    _positive_int as _positive_int,
    _print_prompt as _print_prompt,
    _safe_model_info as _safe_model_info,
    _safe_reproducibility as _safe_reproducibility,
    add_batch_args as add_batch_args,
    build_parser as build_parser,
    build_spec as build_spec,
    model_info as model_info,
    parse_args as parse_args,
    print_numbered as print_numbered,
)
from evaluate.evaluate_run_report import (
    EVALUATION_NOTE as EVALUATION_NOTE,
    REFERENCE_POLICY as REFERENCE_POLICY,
    SCHEMA_VERSION as SCHEMA_VERSION,
    ModelPlan as ModelPlan,
    RunResult as RunResult,
    _BATCH_EXECUTION_KEYS as _BATCH_EXECUTION_KEYS,
    _batch_execution as _batch_execution,
    _build_plans as _build_plans,
    _build_report as _build_report,
    _dedupe as _dedupe,
    _detail_record as _detail_record,
    _exclusive_lock as _exclusive_lock,
    _file_info as _file_info,
    _file_sha256 as _file_sha256,
    _outputs as _outputs,
    _prediction_for as _prediction_for,
    _reserve_outputs as _reserve_outputs,
    _route_metadata as _route_metadata,
    _sanitize_export as _sanitize_export,
    _select as _select,
    _validate_paths as _validate_paths,
    _write_details as _write_details,
    _write_report as _write_report,
)
from evaluate.progress import ProgressManager

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT_DIR = _PROJECT_ROOT / "results" / "evaluate"


def _run_one(
    spec: ModelSpec,
    plan: ModelPlan,
    input_info: list[dict],
    dataset: data.Dataset,
    selected: list[data.EvalSample],
    selection: dict,
    args: argparse.Namespace,
    progress: ProgressManager | None = None,
) -> RunResult:
    tracker = progress.start(spec.key) if progress is not None else None

    def log(message: str) -> None:
        text = f"[{spec.key}] {sanitize_text(message, spec.cfg)}"
        if progress is not None:
            progress.write(text)
        else:
            print(text, flush=True)

    started_wall = time.time()
    started_at = datetime.now().astimezone().isoformat(timespec="seconds")
    outcome = None
    error = None

    def invoke():
        return run_model(
            spec,
            selected,
            step=args.step,
            corpus_type=args.corpus_type,
            workers=args.workers,
            batch_mode=args.batch,
            cache_path=plan.cache_path,
            poll_seconds=args.batch_poll_seconds,
            timeout_seconds=args.batch_timeout_seconds,
            chunk_size=args.batch_chunk_size,
            resume=args.batch_resume,
            sync_cache_path=plan.sync_path,
            sync_resume=bool(getattr(args, "sync_resume", False)),
            log=log,
            on_progress=tracker.update if tracker is not None else None,
        )

    needs_cache_lock = (
        plan.cache_path is not None
        and spec.batch is not None
        and bool(getattr(spec.batch, "enabled", False))
    )
    try:
        if needs_cache_lock:
            with _exclusive_lock(Path(f"{plan.cache_path}.lock")):
                outcome = invoke()
        else:
            outcome = invoke()
    except Exception as exc:  # noqa: BLE001 —— 一个模型失败不能拖垮其他模型
        error = sanitize_exception(exc, spec.cfg)
        log(f"失败：{error[:300]}")
    finally:
        # 进度只覆盖推理阶段；报告构造/明细写出的日志仍走同一个安全写出。
        if tracker is not None:
            tracker.close()

    finished_at = datetime.now().astimezone().isoformat(timespec="seconds")
    pipeline = outcome.pipeline if outcome is not None else None
    try:
        route = _route_metadata(args.step, args.corpus_type, pipeline)
    except Exception as exc:  # noqa: BLE001 —— 路由诊断失败仍要保留错误报告
        error = error or sanitize_exception(exc, spec.cfg)
        route = {
            "step": args.step,
            "mode": "unknown",
            "allow_lookup": args.step in (2, 4),
            "corpus_type": _canonical_corpus_type(args.corpus_type),
        }
    try:
        run_mode = actual_mode(args.batch, outcome)
    except Exception:  # noqa: BLE001 —— actual_mode 只用于诊断字段
        run_mode = None
    model_block = _safe_model_info(spec, batch_mode=args.batch, actual_mode=run_mode)
    reproducibility = _safe_reproducibility(
        spec, pipeline, batch_mode=args.batch, workers=args.workers,
        poll_seconds=args.batch_poll_seconds, timeout_seconds=args.batch_timeout_seconds,
        chunk_size=args.batch_chunk_size, outcome=outcome,
    )
    try:
        report = _build_report(
            spec,
            plan,
            input_info,
            dataset,
            selected,
            selection,
            outcome,
            error,
            step=args.step,
            corpus_type=args.corpus_type,
            model=model_block,
            reproducibility=reproducibility,
            started_at=started_at,
            finished_at=finished_at,
            elapsed_seconds=round(time.time() - started_wall, 3),
        )
    except Exception as exc:  # noqa: BLE001 —— 报告构造失败也要留下可读记录
        error = error or sanitize_exception(exc, spec.cfg)
        report = {
            "schema_version": SCHEMA_VERSION,
            **route,
            "run_status": "error",
            "model": model_block,
            "input": input_info,
            "pipeline": pipeline,
            "reproducibility": reproducibility,
            "agent_stats": outcome.agent_stats if outcome is not None else {},
            "prediction_sources": {},
            "selection": selection,
            "counts": {"selected": len(selected)},
            "metrics": None,
            "outputs": {
                "report": str(plan.report_path),
                "details": str(plan.details_path) if plan.details_path is not None else None,
                "batch_cache": str(plan.cache_path) if plan.cache_path is not None else None,
                "sync_cache": str(plan.sync_path) if plan.sync_path is not None else None,
            },
            "evaluation_note": EVALUATION_NOTE,
            "error": error,
        }

    if plan.details_path is not None:
        try:
            records = [
                _sanitize_export(_detail_record(sample, _prediction_for(outcome, sample), route=route), spec.cfg)
                for sample in selected
            ]
            _write_details(plan.details_path, records)
        except Exception as exc:  # noqa: BLE001 —— 明细写失败仍保留汇总
            report["run_status"] = "error"
            report["error"] = sanitize_exception(exc, spec.cfg)
            report["outputs"]["details"] = None
            error = report["error"]  # 让 CLI 返回非零，而不是只写进报告
            log(f"明细写出失败：{report['error'][:300]}")

    try:
        report = _sanitize_export(report, spec.cfg)
        _write_report(plan.report_path, report)
    except Exception as exc:  # noqa: BLE001
        error = sanitize_exception(exc, spec.cfg)
        log(f"报告写出失败：{error[:300]}")

    return RunResult(model=spec.key, report_path=plan.report_path, report=report, error=error)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    # 所有终端输出（含预览、输入摘要和最终汇总）共用一套安全写出：
    # 下游提前关闭管道时只停止输出，不改变报告和退出码。
    progress = ProgressManager(enabled=getattr(args, "progress", True))

    if args.print_prompt:
        input_files = file_paths.collect_jsonl_inputs(args.corpus)
        dataset = data.collect_samples(input_files)
        selected, _ = _select(dataset, args.offset, args.limit)
        if not selected:
            raise ValueError("没有可评测样本（参考标签、句对或筛选条件不满足），无法预览提示词")
        _print_prompt(args, selected[0], progress.write)
        progress.finalize()
        return 0

    models = _dedupe(args.models or [])
    specs = [build_spec(model, batch_mode=args.batch) for model in models]
    out_dir = Path(args.out_dir) if args.out_dir else DEFAULT_OUT_DIR
    if out_dir.exists() and not out_dir.is_dir():
        raise ValueError(f"--out-dir 不是目录：{out_dir}")
    # UTC 基本格式不含 Windows 文件名禁用的冒号；精确到秒。
    # 只生成一次，确保同次运行的各模型及明细/缓存使用同一时间戳。
    run_timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    plans = _build_plans(models, out_dir, args, run_timestamp)

    output_paths, sidecars = _outputs(plans)
    input_files = file_paths.collect_jsonl_inputs(args.corpus, output_paths=output_paths + sidecars)
    # 同步 sidecar 也会写文件：把评测实际读取的配置表/示例/提示语一并当作只读输入，
    # 防止 --sync-cache 指到它们时被当成缓存清空。报告里的输入清单仍只列语料。
    _validate_paths(
        [*input_files, *annotation_material_paths(args.corpus_type)], plans, args.overwrite)
    _reserve_outputs(plans, args.overwrite)
    dataset = data.collect_samples(input_files)
    selected, selection = _select(dataset, args.offset, args.limit)
    input_info = [_file_info(path) for path in input_files]

    progress.write(
        f"输入 {len(input_files)} 个文件，{dataset.records_read} 条记录；"
        f"可评测 {len(dataset.samples)} 条，选中 {len(selected)} 条，"
        f"跳过 {dataset.skipped_total()} 条"
    )
    if dataset.skipped:
        top = "，".join(f"{reason}={count}" for reason, count in dataset.skipped.most_common(6))
        progress.write(f"  跳过原因：{top}")
    if args.batch == "off" and args.batch_cache:
        progress.write("提示：--batch off 时 --batch-cache 不会使用")

    model_workers = len(specs) if args.model_workers == 0 else min(args.model_workers, len(specs))
    results: list[RunResult] = []
    if model_workers <= 1:
        for spec, plan in zip(specs, plans, strict=False):
            results.append(_run_one(
                spec, plan, input_info, dataset, selected, selection, args, progress))
    else:
        with ThreadPoolExecutor(max_workers=model_workers) as pool:
            futures = {
                pool.submit(
                    _run_one, spec, plan, input_info, dataset, selected, selection, args, progress
                ): (spec, plan)
                for spec, plan in zip(specs, plans, strict=False)
            }
            for future in as_completed(futures):
                spec, plan = futures[future]
                try:
                    results.append(future.result())
                except Exception as exc:  # noqa: BLE001 —— 一个模型的意外不能中断其他模型
                    error = sanitize_exception(exc, spec.cfg)
                    results.append(RunResult(
                        model=spec.key,
                        report_path=plan.report_path,
                        report={"run_status": "error", "error": error},
                        error=error,
                    ))

    by_model = {result.model: result for result in results}
    failed = False
    for model in models:
        result = by_model.get(model)
        if result is None:
            progress.write(f"[{model}] 没有返回结果")
            failed = True
            continue
        report = result.report
        if result.error:
            failed = True
            progress.write(f"[{model}] 失败：{result.error[:300]}；报告 {result.report_path}")
            continue
        status = report.get("run_status")
        metric = report.get("metrics") or {}
        if status == "no_samples":
            progress.write(f"[{model}] 没有可评测样本；报告 {result.report_path}")
            continue
        if status in ("partial", "failed", "error"):
            failed = True
        accuracy = metric.get("accuracy")
        accuracy_text = "null" if accuracy is None else f"{accuracy:.4f}"
        progress.write(
            f"[{model}] {status}：accuracy={accuracy_text} "
            f"({metric.get('correct')}/{metric.get('total')}，失败 {metric.get('failed')})；"
            f"报告 {result.report_path}"
        )
    progress.finalize()
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
