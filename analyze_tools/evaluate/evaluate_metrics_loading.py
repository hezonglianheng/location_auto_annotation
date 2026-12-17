#!/usr/bin/env python3
# encoding: utf8
"""evaluate details 的模型名解析、同名报告核对与单次运行汇总。"""

from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
import re
import sys
from typing import Any

if __package__:
    from . import _common as common
    from . import _details as details_mod
    from .evaluate_metrics_models import PairStats, RunStats
else:
    import _common as common  # type: ignore
    import _details as details_mod  # type: ignore
    from evaluate_metrics_models import PairStats, RunStats  # type: ignore

if str(common.ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(common.ROOT_DIR))

from evaluate.metrics import compute_metrics  # noqa: E402

def _details_stem(path: Path) -> str:
    name = path.name
    lower = name.lower()
    if lower.endswith(".details.jsonl"):
        return name[: -len(".details.jsonl")]
    if lower.endswith(".jsonl"):
        return name[: -len(".jsonl")]
    return name


def report_path_for(path: Path) -> Path:
    """返回 details 对应的同名 JSON 报告路径（不保证存在）。"""
    return path.with_name(_details_stem(path) + ".json")


def infer_model_from_filename(path: Path) -> str:
    # 贪婪匹配到最后一个 ``_step<N>_``，避免模型名本身含 ``_step1_`` 时被截断。
    match = re.match(r"^(.+)_step\d+_", _details_stem(path))
    return match.group(1) if match else ""


def _report_metrics(report: dict[str, Any]) -> dict[str, Any] | None:
    if report.get("kind") == "evaluate_rerun":
        total = report.get("total")
        if isinstance(total, dict) and isinstance(total.get("metrics"), dict):
            return total["metrics"]
        return None
    metrics = report.get("metrics")
    return metrics if isinstance(metrics, dict) else None


def _load_report_info(path: Path) -> tuple[Path | None, str, dict[str, Any] | None, str]:
    report_path = report_path_for(path)
    if not report_path.is_file():
        return None, "", None, ""
    try:
        text = report_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        return (
            report_path,
            "",
            None,
            f"同名报告无法读取，已忽略其模型名和指标：{report_path}：{exc}",
        )
    try:
        report = json.loads(text)
    except json.JSONDecodeError as exc:
        return (
            report_path,
            "",
            None,
            f"同名报告不是合法 JSON，已忽略其模型名和指标：{report_path}：{exc}",
        )
    if not isinstance(report, dict):
        return (
            report_path,
            "",
            None,
            f"同名报告必须是 JSON 对象，已忽略其模型名和指标：{report_path}",
        )
    model = report.get("model")
    model_name = ""
    if isinstance(model, dict):
        value = model.get("config_key")
        if isinstance(value, str):
            model_name = value.strip()
    return report_path, model_name, _report_metrics(report), ""


def resolve_models(
    paths: list[Path], explicit_model: str | None
) -> list[tuple[dict[str, Any] | None, str, str]]:
    """确定每个 details 的模型名。

    单文件 ``--model`` 优先；未提供时依次使用同名报告 ``model.config_key``、
    标准文件名前缀。多文件时不允许 ``--model``，避免把同一个名字贴到多份运行上。
    同名报告损坏或无法读取只影响辅助命名/核对，不阻断 ``--model`` 或文件名回退。
    """
    if explicit_model is not None and len(paths) != 1:
        raise ValueError("--model 只能与单个 details 文件一起使用；多文件请依赖同名报告或标准文件名")
    explicit = explicit_model.strip() if explicit_model is not None else None
    if explicit_model is not None and not explicit:
        raise ValueError("--model 不能为空")

    resolved: list[tuple[dict[str, Any] | None, str, str]] = []
    missing: list[Path] = []
    for path in paths:
        _, report_model, report_metrics, report_warning = _load_report_info(path)
        if explicit is not None:
            if report_model and report_model != explicit:
                raise ValueError(
                    f"{path} 的同名报告模型是 {report_model!r}，"
                    f"与 --model {explicit!r} 不一致"
                )
            model = explicit
        else:
            model = report_model or infer_model_from_filename(path)
        if not model:
            missing.append(path)
        resolved.append((report_metrics, report_warning, model))

    if missing:
        names = "、".join(str(path) for path in missing)
        raise ValueError(
            f"无法确定模型名：{names}；请使用标准文件名、保留同名 JSON 报告，"
            "或对单个文件显式传入 --model"
        )
    return resolved


def _assign_display_names(runs: list[RunStats]) -> None:
    counts = Counter(run.model for run in runs)
    for run in runs:
        run.display_name = (
            run.model
            if counts[run.model] == 1
            else f"{run.model} [{run.label}]"
        )


def _compare_report_metrics(run: RunStats) -> str:
    report_metrics = run.report_metrics
    if not report_metrics:
        return ""
    keys = ("total", "success", "failed", "correct")
    mismatches = []
    for key in keys:
        expected = report_metrics.get(key)
        actual = run.metrics.get(key)
        if expected != actual:
            mismatches.append(f"{key} 报告={expected!r}，details={actual!r}")
    if not mismatches:
        return ""
    return "同名报告指标与按 details 重算不一致；本报告以 details 为准（" + "；".join(mismatches) + "）"


def summarize_run(
    path: Path,
    *,
    index: int,
    label: str,
    model: str,
    details: details_mod.LoadedDetails,
    report_metrics: dict[str, Any] | None,
    report_warning: str,
) -> RunStats:
    metric_pairs: list[tuple[str, str | None]] = []
    pairs: dict[tuple[str, str], PairStats] = {}
    unscorable = 0
    no_pair_a = no_pair_b = no_pair_both = 0

    for row in details.rows:
        if row.reference not in common.BINARY_LABELS:
            unscorable += 1
            continue
        metric_pairs.append((row.reference, row.prediction))

        word = row.focus_a.strip()
        replacement = row.focus_b.strip()
        if not word and not replacement:
            no_pair_both += 1
            continue
        if not word:
            no_pair_a += 1
            continue
        if not replacement:
            no_pair_b += 1
            continue

        item = pairs.setdefault(
            (word, replacement), PairStats(word=word, replacement=replacement)
        )
        item.add(row.reference, row.prediction)

    metrics = compute_metrics(metric_pairs)
    run = RunStats(
        index=index,
        path=path,
        label=label,
        model=model,
        display_name=model,
        details=details,
        metrics=metrics,
        scorable=metrics["total"],
        unscorable=unscorable,
        no_pair_a=no_pair_a,
        no_pair_b=no_pair_b,
        no_pair_both=no_pair_both,
        pairs=pairs,
        report_metrics=report_metrics,
    )
    warnings = [report_warning] if report_warning else []
    metrics_warning = _compare_report_metrics(run)
    if metrics_warning:
        warnings.append(metrics_warning)
    run.report_warning = "；".join(warnings)
    return run
