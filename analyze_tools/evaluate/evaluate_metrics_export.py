#!/usr/bin/env python3
# encoding: utf8
"""evaluate 指标汇总的 per-label 与替换词对 CSV 导出。"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Iterable

if __package__:
    from . import _common as common
    from .evaluate_metrics_models import (
        CountStats,
        RunStats,
        _pct,
        _raw_rate,
        _route_text,
    )
else:
    import _common as common  # type: ignore
    from evaluate_metrics_models import (  # type: ignore
        CountStats,
        RunStats,
        _pct,
        _raw_rate,
        _route_text,
    )

def write_per_label_csv(runs: Iterable[RunStats], path: Path) -> None:
    columns = [
        "编号",
        "模型",
        "文件标签",
        "文件路径",
        "评测路径",
        "参考标签",
        "support",
        "predicted",
        "TP",
        "FP",
        "FN",
        "失败数",
        "精确率",
        "精确率(%)",
        "召回率",
        "召回率(%)",
        "F1",
        "F1(%)",
    ]
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        for run in runs:
            metrics = run.metrics
            for label in common.BINARY_LABELS:
                item = metrics["per_label"][label]
                failed = metrics["failed_by_reference"][label]
                writer.writerow(
                    {
                        "编号": f"{run.index:02d}",
                        "模型": run.model,
                        "文件标签": run.label,
                        "文件路径": str(run.path),
                        "评测路径": _route_text(run.details),
                        "参考标签": label,
                        "support": item["support"],
                        "predicted": item["predicted"],
                        "TP": item["true_positive"],
                        "FP": item["false_positive"],
                        "FN": item["false_negative"],
                        "失败数": failed,
                        "精确率": _raw_rate(item["precision"]),
                        "精确率(%)": _pct(item["precision"]),
                        "召回率": _raw_rate(item["recall"]),
                        "召回率(%)": _pct(item["recall"]),
                        "F1": _raw_rate(item["f1"]),
                        "F1(%)": _pct(item["f1"]),
                    }
                )


def write_pair_csv(runs: Iterable[RunStats], path: Path) -> None:
    columns = [
        "编号",
        "模型",
        "文件标签",
        "文件路径",
        "评测路径",
        "原词",
        "替换词",
        "词对",
        "样本数",
        "成功数",
        "失败数",
        "正确数",
        "错误数",
        "主正确率",
        "主正确率(%)",
        "成功项正确率",
        "成功项正确率(%)",
        "覆盖率",
        "覆盖率(%)",
        "same_样本数",
        "same_成功数",
        "same_失败数",
        "same_正确数",
        "same_错误数",
        "same_主正确率",
        "same_主正确率(%)",
        "same_成功项正确率",
        "same_成功项正确率(%)",
        "same_覆盖率",
        "same_覆盖率(%)",
        "different_样本数",
        "different_成功数",
        "different_失败数",
        "different_正确数",
        "different_错误数",
        "different_主正确率",
        "different_主正确率(%)",
        "different_成功项正确率",
        "different_成功项正确率(%)",
        "different_覆盖率",
        "different_覆盖率(%)",
    ]
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        for run in runs:
            for key in sorted(run.pairs, key=lambda item: (item[0], item[1])):
                item = run.pairs[key]
                row = {
                    "编号": f"{run.index:02d}",
                    "模型": run.model,
                    "文件标签": run.label,
                    "文件路径": str(run.path),
                    "评测路径": _route_text(run.details),
                    "原词": item.word,
                    "替换词": item.replacement,
                    "词对": f"{item.word}→{item.replacement}",
                    "样本数": item.total,
                    "成功数": item.success,
                    "失败数": item.failed,
                    "正确数": item.correct,
                    "错误数": item.wrong,
                    "主正确率": _raw_rate(item.accuracy),
                    "主正确率(%)": _pct(item.accuracy),
                    "成功项正确率": _raw_rate(item.accuracy_on_success),
                    "成功项正确率(%)": _pct(item.accuracy_on_success),
                    "覆盖率": _raw_rate(item.coverage),
                    "覆盖率(%)": _pct(item.coverage),
                }
                for label in common.BINARY_LABELS:
                    stats = item.by_label.get(label, CountStats())
                    row.update(
                        {
                            f"{label}_样本数": stats.total,
                            f"{label}_成功数": stats.success,
                            f"{label}_失败数": stats.failed,
                            f"{label}_正确数": stats.correct,
                            f"{label}_错误数": stats.wrong,
                            f"{label}_主正确率": _raw_rate(stats.accuracy),
                            f"{label}_主正确率(%)": _pct(stats.accuracy),
                            f"{label}_成功项正确率": _raw_rate(
                                stats.accuracy_on_success
                            ),
                            f"{label}_成功项正确率(%)": _pct(
                                stats.accuracy_on_success
                            ),
                            f"{label}_覆盖率": _raw_rate(stats.coverage),
                            f"{label}_覆盖率(%)": _pct(stats.coverage),
                        }
                    )
                writer.writerow(row)
