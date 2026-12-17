#!/usr/bin/env python3
# encoding: utf8
"""extract 候选统计的 CSV 导出、基准差异计算与统计块读取辅助。"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any, Sequence

if __package__:
    from .candidate_stats import flatten_stats, format_pp_delta
    from .verdict_compare_models import LoadedFile
else:
    from candidate_stats import flatten_stats, format_pp_delta
    from verdict_compare_models import LoadedFile

FILE_STATS_COLUMNS = [
    "文件编号",
    "文件标签",
    "文件路径",
    "scope",
    "word",
    "metric",
    "count",
    "denominator",
    "pct",
]
DELTA_STATS_COLUMNS = [
    "基准文件",
    "对比文件",
    "scope",
    "word",
    "metric",
    "基准数量",
    "当前数量",
    "数量差",
    "基准占比",
    "当前占比",
    "百分点差",
]


def _delta_metrics(files: Sequence[LoadedFile], scope: str) -> list[str]:
    """从 flatten 结果收集指定 scope 的完整 metric 集合。"""
    metrics: set[str] = set()
    for item in files:
        if not isinstance(item.stats, dict):
            continue
        for row in flatten_stats(item.stats):
            if row["scope"] == scope:
                metrics.add(row["metric"])
    return sorted(metrics)


def _stats_index(stats: dict[str, Any] | None) -> dict[tuple[str, str, str], dict[str, Any]]:
    if not isinstance(stats, dict):
        return {}
    return {
        (row["scope"], row["word"], row["metric"]): row
        for row in flatten_stats(stats)
    }


def write_file_stats_csv(path: Path, files: Sequence[LoadedFile]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=FILE_STATS_COLUMNS, lineterminator="\n"
        )
        writer.writeheader()
        for item in files:
            if not isinstance(item.stats, dict):
                continue
            for row in flatten_stats(item.stats):
                writer.writerow(
                    {
                        "文件编号": item.index,
                        "文件标签": item.label,
                        "文件路径": str(item.path),
                        **row,
                    }
                )


def build_delta_rows(files: Sequence[LoadedFile]) -> list[dict[str, Any]]:
    """每个文件相对第一个文件的 overall 数量差与百分点差（未舍入比较）。"""
    if len(files) < 2 or not isinstance(files[0].stats, dict):
        return []
    base_index = _stats_index(files[0].stats)
    metrics = _delta_metrics(files, "overall")
    rows: list[dict[str, Any]] = []
    for item in files[1:]:
        if not isinstance(item.stats, dict):
            continue
        current_index = _stats_index(item.stats)
        for metric in metrics:
            base = base_index.get(("overall", "", metric))
            current = current_index.get(("overall", "", metric))
            if base is None and current is None:
                continue
            base = base or {
                "count": 0,
                "denominator": 0,
                "pct": "N/A",
            }
            current = current or {
                "count": 0,
                "denominator": 0,
                "pct": "N/A",
            }
            count_delta = int(current["count"]) - int(base["count"])
            base_rate = (
                base["count"] / base["denominator"] if base["denominator"] else None
            )
            current_rate = (
                current["count"] / current["denominator"]
                if current["denominator"]
                else None
            )
            pp_delta = (
                None
                if base_rate is None or current_rate is None
                else current_rate - base_rate
            )
            rows.append(
                {
                    "基准文件": files[0].label,
                    "对比文件": item.label,
                    "scope": "overall",
                    "word": "",
                    "metric": metric,
                    "基准数量": int(base["count"]),
                    "当前数量": int(current["count"]),
                    "数量差": count_delta,
                    "基准占比": base["pct"],
                    "当前占比": current["pct"],
                    "百分点差": format_pp_delta(pp_delta),
                }
            )
    return rows


def _word_union(files: Sequence[LoadedFile]) -> list[str]:
    words: set[str] = set()
    for item in files:
        if isinstance(item.stats, dict):
            words.update((item.stats.get("by_word") or {}).keys())
    return sorted(words)


def _word_delta_metrics(files: Sequence[LoadedFile]) -> list[str]:
    return _delta_metrics(files, "word")


def build_word_delta_rows(files: Sequence[LoadedFile]) -> list[dict[str, Any]]:
    """每个词相对第一个文件的全部 by_word 指标数量差与百分点差。"""
    if len(files) < 2 or not isinstance(files[0].stats, dict):
        return []
    base_index = _stats_index(files[0].stats)
    metrics = _word_delta_metrics(files)
    words = _word_union(files)
    rows: list[dict[str, Any]] = []
    for item in files[1:]:
        if not isinstance(item.stats, dict):
            continue
        current_index = _stats_index(item.stats)
        for word in words:
            for metric in metrics:
                base = base_index.get(("word", word, metric))
                current = current_index.get(("word", word, metric))
                if base is None and current is None:
                    continue
                base = base or {
                    "count": 0,
                    "denominator": 0,
                    "pct": "N/A",
                }
                current = current or {
                    "count": 0,
                    "denominator": 0,
                    "pct": "N/A",
                }
                count_delta = int(current["count"]) - int(base["count"])
                base_rate = (
                    base["count"] / base["denominator"]
                    if base["denominator"]
                    else None
                )
                current_rate = (
                    current["count"] / current["denominator"]
                    if current["denominator"]
                    else None
                )
                pp_delta = (
                    None
                    if base_rate is None or current_rate is None
                    else current_rate - base_rate
                )
                rows.append(
                    {
                        "基准文件": files[0].label,
                        "对比文件": item.label,
                        "scope": "word",
                        "word": word,
                        "metric": metric,
                        "基准数量": int(base["count"]),
                        "当前数量": int(current["count"]),
                        "数量差": count_delta,
                        "基准占比": base["pct"],
                        "当前占比": current["pct"],
                        "百分点差": format_pp_delta(pp_delta),
                    }
                )
    return rows


def write_delta_stats_csv(path: Path, rows: Sequence[dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=DELTA_STATS_COLUMNS, lineterminator="\n"
        )
        writer.writeheader()
        writer.writerows(rows)


def _stats_block(item: LoadedFile) -> dict[str, Any]:
    if isinstance(item.stats, dict):
        return item.stats.get("overall") or {}
    return {}


def _stage_stats(item: LoadedFile, name: str) -> dict[str, Any]:
    stages = _stats_block(item).get("stages") or {}
    return stages.get(name) or {}


def _field_stats(item: LoadedFile, name: str) -> dict[str, Any]:
    fields = _stats_block(item).get("screening_fields") or {}
    return fields.get(name) or {}


def _word_stats(item: LoadedFile, word: str) -> dict[str, Any]:
    if not isinstance(item.stats, dict):
        return {}
    by_word = item.stats.get("by_word") or {}
    return by_word.get(word) or {}


def _value_or_na(value: Any) -> Any:
    return "N/A" if value is None else value


def _word_status(base: LoadedFile, current: LoadedFile, word: str, index: int) -> str:
    base_has = bool(_word_stats(base, word))
    current_has = bool(_word_stats(current, word))
    if index == 0:
        return "基准" if base_has else "基准无"
    if not base_has and current_has:
        return "新增"
    if base_has and not current_has:
        return "消失"
    if base_has and current_has:
        return "持续"
    return "未出现"
