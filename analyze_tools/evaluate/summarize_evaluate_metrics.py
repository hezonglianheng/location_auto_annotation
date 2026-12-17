#!/usr/bin/env python3
# encoding: utf8

"""统计 evaluate details 的 same/different 分类指标与替换词对正确率。

输入是 ``python -m evaluate`` 写出的 ``<模型>_step<N>_<时间>.details.jsonl``。
本脚本只读 details，不调用模型；每个 details 文件视为一次独立运行，不跨文件
合并同一模型。分类指标复用 ``evaluate.metrics.compute_metrics``，因此失败样本
会计入 ``total`` / ``failed``、对应参考类别的 ``support`` 和 ``false_negative``，
不会被静默排除。

“替换词对”定义为有向的 ``原词 → 替换词``：

- 生产数据优先取 ``focus_word.word`` 与 ``focus_word_b.word``；
- 同一有向词对的不同 ``candidate.group`` / ``source`` 会合并；
- ``上→下`` 与 ``下→上`` 分开统计；
- 两侧关注词不齐时记为“缺替换词对”，不伪造空词对。

用法::

    python analyze_tools/evaluate/summarize_evaluate_metrics.py \
        model-a_step0_20261123.details.jsonl
    python analyze_tools/evaluate/summarize_evaluate_metrics.py \
        model-a_step0_20261123.details.jsonl model-b_step0_20261123.details.jsonl \
        --output-dir analyze_results/evaluate_metrics
    python analyze_tools/evaluate/summarize_evaluate_metrics.py \
        custom.details.jsonl --model my-model --progress-every 0

默认输出到 ``analyze_results/summarize_evaluate_metrics/<时间戳>/``，包含：

- ``summary.md``：中文说明与汇总表；
- ``per_label_metrics.csv``：每个模型、每个参考标签的计数与 P/R/F1；
- ``replacement_pair_accuracy.csv``：每个模型、每个有向替换词对的总体正确率，
  以及按参考标签 ``same`` / ``different`` 拆分的正确率明细。
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

if __package__:
    from . import _common as common
    from . import _details as details_mod
    from .evaluate_metrics_models import (
        CountStats,
        PairStats,
        RunStats,
        _route_text,
        _rate_text,
        _metric_text,
        _raw_rate,
        _pct,
    )
    from .evaluate_metrics_loading import (
        _details_stem,
        report_path_for,
        infer_model_from_filename,
        _report_metrics,
        _load_report_info,
        resolve_models,
        _assign_display_names,
        _compare_report_metrics,
        summarize_run,
    )
    from .evaluate_metrics_report import (
        _run_overview_rows,
        _overall_rows,
        _per_label_rows,
        _pair_summary_rows,
        _pair_names,
        _pair_matrix_rows,
        _pair_label_summary,
        _pair_label_summary_rows,
        _failure_rows,
        format_summary,
    )
    from .evaluate_metrics_export import (
        write_per_label_csv,
        write_pair_csv,
    )
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import _common as common  # type: ignore
    import _details as details_mod  # type: ignore
    from evaluate_metrics_models import (
        CountStats,
        PairStats,
        RunStats,
        _route_text,
        _rate_text,
        _metric_text,
        _raw_rate,
        _pct,
    )
    from evaluate_metrics_loading import (
        _details_stem,
        report_path_for,
        infer_model_from_filename,
        _report_metrics,
        _load_report_info,
        resolve_models,
        _assign_display_names,
        _compare_report_metrics,
        summarize_run,
    )
    from evaluate_metrics_report import (
        _run_overview_rows,
        _overall_rows,
        _per_label_rows,
        _pair_summary_rows,
        _pair_names,
        _pair_matrix_rows,
        _pair_label_summary,
        _pair_label_summary_rows,
        _failure_rows,
        format_summary,
    )
    from evaluate_metrics_export import (
        write_per_label_csv,
        write_pair_csv,
    )

if str(common.ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(common.ROOT_DIR))

from evaluate.metrics import compute_metrics  # noqa: E402

SUMMARY_DIR_NAME = "summarize_evaluate_metrics"
PER_LABEL_FILENAME = "per_label_metrics.csv"
PAIR_FILENAME = "replacement_pair_accuracy.csv"

__all__ = [
    "CountStats",
    "PairStats",
    "RunStats",
    "_route_text",
    "_rate_text",
    "_metric_text",
    "_raw_rate",
    "_pct",
    "_details_stem",
    "report_path_for",
    "infer_model_from_filename",
    "_report_metrics",
    "_load_report_info",
    "resolve_models",
    "_assign_display_names",
    "_compare_report_metrics",
    "summarize_run",
    "_run_overview_rows",
    "_overall_rows",
    "_per_label_rows",
    "_pair_summary_rows",
    "_pair_names",
    "_pair_matrix_rows",
    "_pair_label_summary",
    "_pair_label_summary_rows",
    "_failure_rows",
    "format_summary",
    "write_per_label_csv",
    "write_pair_csv",
    "SUMMARY_DIR_NAME",
    "PER_LABEL_FILENAME",
    "PAIR_FILENAME",
    "compute_metrics",
    "parse_args",
    "_print_terminal",
    "main",
]

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="统计 evaluate details 的 same/different 指标与替换词对正确率",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("用法::")[-1],
    )
    parser.add_argument(
        "inputs",
        nargs="+",
        metavar="INPUT",
        help="一个或多个 evaluate details JSONL（不接受目录）",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        help=f"输出目录（必须尚不存在；默认 analyze_results/"
        f"{SUMMARY_DIR_NAME}/<时间戳>）",
    )
    parser.add_argument(
        "--model",
        help="单文件时显式指定模型名（多文件请依赖同名报告或标准文件名）",
    )
    parser.add_argument(
        "--max-files",
        type=int,
        default=common.DEFAULT_MAX_FILES,
        help=f"最多输入文件数（默认 {common.DEFAULT_MAX_FILES}；0 表示不限制）",
    )
    parser.add_argument(
        "--progress-every",
        type=int,
        default=50_000,
        help="每读取多少条记录打印一次进度（默认 50000；0 关闭）",
    )
    return parser.parse_args(argv)


def _print_terminal(runs: list[RunStats], target: Path) -> None:
    print(f"已分析 {len(runs)} 份 details")
    print()
    print("| 编号 | 模型/运行 | 可评分 | 准确率 | macro F1 | 词对数 | 词对主正确率 |")
    print("| --- | --- | ---: | ---: | ---: | ---: | ---: |")
    for run in runs:
        metrics = run.metrics
        print(
            f"| {run.index:02d} | {run.display_name} | {metrics['total']} | "
            f"{common.agreement_text(metrics['correct'], metrics['total'])} | "
            f"{_rate_text(metrics['macro_f1'])} | {run.pair_count} | "
            f"{common.agreement_text(run.pair_correct, run.pair_total)} |"
        )
    print()
    print(f"输出目录：{target}")
    print(f"总体报告：{target / common.SUMMARY_FILENAME}")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        paths = common.input_paths(
            args.inputs,
            args.max_files,
            minimum=1,
            kind="evaluate details JSONL",
        )
        resolved = resolve_models(paths, args.model)
        target = common.plan_output_dir(args.output_dir, SUMMARY_DIR_NAME)
        runs: list[RunStats] = []
        for index, path in enumerate(paths, 1):
            report_metrics, report_warning, model = resolved[index - 1]
            label = common.file_label(path, index)
            details = details_mod.load_details(
                path,
                index=index,
                label=label,
                progress_every=max(0, args.progress_every),
                allow_unscorable_reference=True,
            )
            runs.append(
                summarize_run(
                    path,
                    index=index,
                    label=label,
                    model=model,
                    details=details,
                    report_metrics=report_metrics,
                    report_warning=report_warning,
                )
            )
        _assign_display_names(runs)

        staging = common.make_staging_dir(target)
        try:
            write_per_label_csv(runs, staging / PER_LABEL_FILENAME)
            write_pair_csv(runs, staging / PAIR_FILENAME)
            (staging / common.SUMMARY_FILENAME).write_text(
                format_summary(runs), encoding="utf-8"
            )
            common.publish_output_dir(staging, target)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
    except (FileNotFoundError, ValueError, OSError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    for run in runs:
        if run.report_warning:
            print(f"警告：{run.display_name}：{run.report_warning}", file=sys.stderr)
    _print_terminal(runs, target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
