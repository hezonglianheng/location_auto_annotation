# encoding: utf8

"""评测任务计划与报告：模型计划、输出路径校验、路由元数据、统计汇总和原子写出。"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from utils.pipeline import file_paths
from utils.agent import sync_cache
from evaluate import data, metrics
from evaluate.evaluate_infer_core import ModelSpec, sanitize_text
from evaluate.evaluate_run_config import _canonical_corpus_type
from evaluate.inference import cache_sidecar_paths


@dataclass(frozen=True)
class ModelPlan:
    model: str
    report_path: Path
    details_path: Path | None
    cache_path: Path | None
    sync_path: Path | None = None


@dataclass
class RunResult:
    model: str
    report_path: Path
    report: dict
    error: str | None = None


def _dedupe(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result = []
    for value in values:
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


def _file_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _file_info(path: str | Path) -> dict:
    path = Path(path)
    return {
        "path": str(path.resolve()),
        "sha256": _file_sha256(path),
        "bytes": path.stat().st_size,
    }


def _build_plans(models: list[str], out_dir: Path, args: argparse.Namespace, run_timestamp: str) -> list[ModelPlan]:
    from annotate.voting import safe_model_stem

    stems: dict[str, str] = {}
    plans = []
    multi_model = len(models) > 1
    for model in models:
        stem = safe_model_stem(model)
        collision_key = stem.lower()
        if collision_key in stems and stems[collision_key] != model:
            raise ValueError(
                f"模型名 {stems[collision_key]!r} 与 {model!r} 清洗后都变成 {stem!r}，"
                "会写同一个报告文件；请改用可区分的配置名"
            )
        stems[collision_key] = model
        report_path = out_dir / f"{stem}_step{args.step}_{run_timestamp}.json"
        details_path = report_path.with_suffix(".details.jsonl") if args.details else None
        cache_path = None
        if args.batch != "off":
            cache_path = file_paths.resolve_cache_path(
                args.batch_cache,
                report_path,
                model_key=stem if args.batch_cache and multi_model else None,
                multi_model=bool(args.batch_cache) and multi_model,
            )
        sync_path = None
        sync_cache_arg = getattr(args, "sync_cache", None)
        if sync_cache_arg:
            sync_path = file_paths.resolve_cache_path(
                sync_cache_arg,
                report_path,
                model_key=stem if multi_model else None,
                multi_model=multi_model,
            )
        plans.append(ModelPlan(model, report_path, details_path, cache_path, sync_path))
    return plans


def _outputs(plans: list[ModelPlan]) -> tuple[list[Path], list[Path]]:
    outputs: list[Path] = []
    sidecars: list[Path] = []
    for plan in plans:
        outputs.append(plan.report_path)
        if plan.details_path is not None:
            outputs.append(plan.details_path)
        if plan.cache_path is not None:
            sidecars.extend(cache_sidecar_paths(plan.cache_path))
            sidecars.append(Path(f"{plan.cache_path}.lock"))
        if plan.sync_path is not None:
            sidecars.extend(sync_cache.sidecar_paths(plan.sync_path))
    return outputs, sidecars


def _validate_paths(input_files: list[Path], plans: list[ModelPlan], overwrite: bool) -> None:
    outputs, sidecars = _outputs(plans)
    file_paths.validate_output_paths(input_files, outputs + sidecars)
    if not overwrite:
        for path in outputs:
            if path.exists():
                raise ValueError(
                    f"输出文件 {path} 已存在（同名输出默认拒绝覆盖）；"
                    "请换 --out-dir，或显式加 --overwrite"
                )
    for path in sidecars:
        if path.exists() and not path.is_file():
            raise ValueError(f"Batch 附属路径不是文件：{path}")


@contextlib.contextmanager
def _exclusive_lock(path: Path):
    """跨进程独占锁：同一份 Batch 缓存同一时间只允许一个评测进程。

    报告占位只能防同名报告；两个进程用不同 --out-dir、却指向同一个
    --batch-cache 时，仍会互相截断/追加缓存。这里用操作系统文件锁（Windows
    msvcrt / POSIX fcntl），进程退出时锁自动释放，不会留下需要手工删除的
    stale lock；锁文件本身保留是正常的。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    locked = False
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                locked = True
            except OSError:
                raise ValueError(
                    f"Batch 缓存 {path} 正被另一个评测进程使用；"
                    "请等它结束后重试，或换一个 --batch-cache"
                ) from None
        else:
            import fcntl

            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError:
                raise ValueError(
                    f"Batch 缓存 {path} 正被另一个评测进程使用；"
                    "请等它结束后重试，或换一个 --batch-cache"
                ) from None
        yield
    finally:
        if locked:
            try:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


def _reserve_outputs(plans: list[ModelPlan], overwrite: bool) -> None:
    """在调用模型前独占创建报告/明细，堵住「exists 检查后才被另一进程抢先」的竞态。

    与 ResultWriter 的做法一致：先拿到空文件，随后用原子替换写入正式内容。
    ``--overwrite`` 时不预创建，保留旧文件直到收尾原子替换。
    """
    if overwrite:
        return
    for plan in plans:
        for path in (plan.report_path, plan.details_path):
            if path is not None:
                with file_paths.open_exclusive(path):
                    pass


def _select(dataset: data.Dataset, offset: int, limit: int | None) -> tuple[list[data.EvalSample], dict]:
    eligible = dataset.samples
    start = min(max(0, offset), len(eligible))
    end = len(eligible) if limit is None else min(start + limit, len(eligible))
    selected = eligible[start:end]
    return selected, {
        "offset": offset,
        "limit": limit,
        "eligible": len(eligible),
        "selected": len(selected),
        "unselected": len(eligible) - len(selected),
    }


SCHEMA_VERSION = 3
REFERENCE_POLICY = (
    "单模型记录取 judgement.same_meaning（必须是真正的 bool）；"
    "多模型投票记录仅在 voting.status=accepted 时取顶层 voting_label 的 same/different；"
    "未采纳、平票、无有效票、discarded、非空间、不通顺、schema/fluent 标签与未判定一律跳过，"
    "不把投票代表记录里可能残留的 judgement 当成参考答案。"
)
EVALUATION_NOTE = (
    "参考答案来自 annotate/ 的既有标注，不是人工金标准；本报告衡量待测模型与参考标注的一致率。"
    "若待测模型同时参与过参考标注/投票，指标会偏乐观。"
)


def _prediction_for(outcome, sample: data.EvalSample) -> dict:
    def missing(message: str, kind: str) -> dict:
        return {
            "same_meaning": None, "label": None, "reason": "", "source": "error",
            "error": message, "error_kind": kind, "features": {}, "schema": {}, "history": [],
        }

    if outcome is None:
        return missing("模型未运行", "model_error")
    request = outcome.plan.sample_to_request.get(sample.key)
    if request is None:
        return missing("没有为该样本生成请求", "missing_result")
    return outcome.predictions.get(request) or missing("没有收到该请求的结果", "missing_result")


def _route_metadata(step: int, corpus_type: str, pipeline: dict | None) -> dict:
    """优先报告实际执行元数据；启动失败时仍注明请求的档位，不伪造 provenance。"""
    metadata = pipeline or {}
    return {
        "step": metadata.get("step", step),
        "mode": metadata.get("graph", "synonym" if step == 0 else "all_in_one" if step < 3 else "pair"),
        "allow_lookup": metadata.get("allow_lookup", step in (2, 4)),
        "corpus_type": _canonical_corpus_type(metadata.get("corpus_type", corpus_type)),
    }


def _sanitize_export(value, cfg: dict):
    """入口错误、统计与逐条中间结果均按相同文本规则递归脱敏。"""
    if isinstance(value, str):
        return sanitize_text(value, cfg)
    if isinstance(value, dict):
        return {key: _sanitize_export(item, cfg) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_export(item, cfg) for item in value]
    return value


_BATCH_EXECUTION_KEYS = (
    "mode", "waves", "items_collected", "items_completed", "items_failed",
    "fallback_items", "cache_hits", "batches", "cache_file", "jobs_file",
    "identity_file", "resume_blocked",
)


def _batch_execution(batch: dict | None) -> dict | None:
    """顶层只保留执行计数；模型 provider/端点等配置已由 model.batch 表示。"""
    if batch is None:
        return None
    return {key: batch.get(key) for key in _BATCH_EXECUTION_KEYS if key in batch}


def _build_report(
    spec: ModelSpec,
    plan: ModelPlan,
    input_info: list[dict],
    dataset: data.Dataset,
    selected: list[data.EvalSample],
    selection: dict,
    outcome,
    error: str | None,
    *,
    step: int,
    corpus_type: str,
    model: dict,
    reproducibility: dict,
    started_at: str,
    finished_at: str,
    elapsed_seconds: float,
) -> dict:
    predictions = {sample.key: _prediction_for(outcome, sample) for sample in selected}
    pairs = [
        (sample.reference_label, predictions[sample.key].get("label"))
        for sample in selected
    ]
    # 模型根本没跑起来时不要构造一份「全错」的指标，否则 accuracy=0.0 会被误读成
    # 模型答错了全部样本；失败原因已由 error / failures_by_reason 说明。
    metric_block = None if error and outcome is None else metrics.compute_metrics(pairs)

    evaluated = sum(1 for item in predictions.values() if item.get("label"))
    failed = len(selected) - evaluated
    failure_reasons = Counter(
        item.get("error_kind") or "unknown"
        for item in predictions.values()
        if not item.get("label")
    )
    sources = Counter(sample.reference_source for sample in selected)
    reference_models = Counter(sample.reference_model or "unknown" for sample in selected)

    if error:
        run_status = "error"
    elif not selected:
        run_status = "no_samples"
    elif failed == 0:
        run_status = "ok"
    elif evaluated:
        run_status = "partial"
    else:
        run_status = "failed"

    pipeline = outcome.pipeline if outcome is not None else None
    prediction_sources = Counter(item.get("source") or "unknown" for item in predictions.values())

    return _sanitize_export({
        "schema_version": SCHEMA_VERSION,
        **_route_metadata(step, corpus_type, pipeline),
        "run_status": run_status,
        "model": model,
        "input": input_info,
        "pipeline": pipeline,
        "reproducibility": reproducibility,
        "agent_stats": outcome.agent_stats if outcome is not None else {},
        "prediction_sources": dict(prediction_sources.most_common()),
        "selection": selection,
        "counts": {
            "records_read": dataset.records_read,
            "eligible": len(dataset.samples),
            "selected": len(selected),
            "evaluated": evaluated,
            "failed": failed,
            "unique_requests": outcome.unique_requests if outcome is not None else 0,
            "skipped": dataset.skipped_total(),
            "duplicates": dataset.duplicates,
        },
        "skipped_by_reason": dict(dataset.skipped.most_common()),
        "reference": {
            "policy": REFERENCE_POLICY,
            "sources": dict(sources.most_common()),
            "models": dict(reference_models.most_common()),
        },
        "metrics": metric_block,
        "failures_by_reason": dict(failure_reasons.most_common()),
        "batch": _batch_execution(outcome.batch if outcome is not None else None),
        "batch_error": outcome.batch_error if outcome is not None else None,
        "sync_cache": outcome.sync_cache if outcome is not None else None,
        "sync_retries": outcome.sync_retries if outcome is not None else 0,
        "model_elapsed_seconds": outcome.elapsed_seconds if outcome is not None else None,
        "run": {
            "started_at": started_at,
            "finished_at": finished_at,
            "elapsed_seconds": elapsed_seconds,
        },
        "outputs": {
            "report": str(plan.report_path),
            "details": str(plan.details_path) if plan.details_path is not None else None,
            "batch_cache": str(plan.cache_path) if plan.cache_path is not None else None,
            "sync_cache": str(plan.sync_path) if plan.sync_path is not None else None,
        },
        "evaluation_note": EVALUATION_NOTE,
        "error": error,
    }, spec.cfg)


def _detail_record(sample: data.EvalSample, prediction: dict, *, route: dict) -> dict:
    label = prediction.get("label")
    correct = None if label is None else label == sample.reference_label
    return {
        **route,
        "input_file": sample.input_file,
        "input_line_no": sample.input_line_no,
        "id": sample.record_id,
        "line_no": sample.line_no,
        "candidate": sample.candidate,
        "sentence_a": sample.sentence_a,
        "sentence_b": sample.sentence_b,
        "focus_word": sample.focus_word,
        "focus_word_b": sample.focus_word_b,
        "reference": sample.reference_label,
        "reference_source": sample.reference_source,
        "reference_model": sample.reference_model,
        "annotation_status": sample.annotation_status,
        "voting_status": sample.voting_status,
        "prediction": label,
        "same_meaning": prediction.get("same_meaning"),
        "source": prediction.get("source") or "unknown",
        "features": prediction.get("features") or {},
        "schema": prediction.get("schema") or {},
        "history": prediction.get("history") or [],
        "correct": correct,
        "status": "ok" if label else "error",
        "reason": prediction.get("reason") or "",
        "error": prediction.get("error"),
        "error_kind": prediction.get("error_kind"),
    }


def _write_details(path: Path, records: list[dict]) -> None:
    with file_paths.atomic_write_text(path) as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def _write_report(path: Path, report: dict) -> None:
    with file_paths.atomic_write_text(path) as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
