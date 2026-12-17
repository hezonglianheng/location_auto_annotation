#!/usr/bin/env python3
# encoding: utf8
"""对比多份 annotate 结果 JSONL，输出两两明细 CSV 与 summary.md。

支持两种正式产物，可任意混比：

- ``python -m annotate --model <配置名>`` 生成的单模型结果（无 ``voting`` 块）；
- ``python -m annotate --models <配置名...>`` 生成的最终投票结果（带 ``voting`` 块），
  以及各模型原始结果 ``<最终文件主名>.models/00_<模型>.jsonl``（与单模型同形）。

对齐口径：唯一键 ``candidate_key``（``句子ID|关注词位置|替换词``）。
``id`` / ``line_no`` / 文件行序都**不参与**对齐：它们会随 ``--offset``、抽样和批次变化。
没有候选的记录（``bad_record`` / ``alter_missed``）合法地没有 key，单独计数，不强行配对。

主比较字段是**最终结论标签**：

- 单模型结果按 ``annotate.voting.ballot_label`` 的同一套口径还原
  （``same`` / ``different`` / ``not_spatial`` / ``not_fluent_*`` / 无结论）；
- 投票结果取 ``voting.winner_label``。``tie`` / ``no_valid_votes`` 记为无结论，
  **不会**退回代表模型继承的 ``judgement.same_meaning``；采纳 ``not_spatial`` 时
  ``judgement.same_meaning`` 也可能是 null，那不是投票共识。

``judgement.same_meaning`` 另列三态矩阵（true/false/未判定）；空值不当作 false，
"三态状态一致率" 与 "双方都给出结论时的一致率" 分开报告。
``voting.status``、准入、复核、两侧图式、句子上下文变化单列；理由只展示，不进一致率。

用法::

    python analyze_tools/annotate/compare_annotate_results.py run_a.jsonl run_b.jsonl
    python analyze_tools/annotate/compare_annotate_results.py \
        results/spatial_pairs/vote.jsonl \
        results/spatial_pairs/vote.models/00_model-a.jsonl \
        results/spatial_pairs/vote.models/01_model-b.jsonl
    python analyze_tools/annotate/compare_annotate_results.py run_a.jsonl run_b.jsonl \
        --output-dir analyze_results/annotate_comparison

退出码：0=每对都有共同 key；1=至少一对没有共同 key（仍写出报告）；
2=输入/输出错误（重复输入、格式不符、损坏 JSON、重复 key、输出目录已存在）。
"""

from __future__ import annotations

import argparse
from datetime import datetime
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Sequence

if __package__:
    from . import _records as records
    from .annotate_compare_core import (
        CHANGE_LABELS,
        DETAIL_COLUMNS,
        _context,
        _changes,
        agreement_text,
        _supports_schema,
        _supports_voting,
        _index_rows,
        Comparison,
        compare_rows,
        PairSummary,
        _record_kind,
        _side_cells,
        _detail_row,
        write_pair_csv,
    )
    from .annotate_compare_report import (
        _md,
        _table,
        _file_label,
        format_matrix_lines,
        _transition_rows,
        _label_value,
        _tri_value,
        _pair_section,
        format_overall_markdown,
        _schema_text,
    )
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import _records as records  # type: ignore
    from annotate_compare_core import (
        CHANGE_LABELS,
        DETAIL_COLUMNS,
        _context,
        _changes,
        agreement_text,
        _supports_schema,
        _supports_voting,
        _index_rows,
        Comparison,
        compare_rows,
        PairSummary,
        _record_kind,
        _side_cells,
        _detail_row,
        write_pair_csv,
    )
    from annotate_compare_report import (
        _md,
        _table,
        _file_label,
        format_matrix_lines,
        _transition_rows,
        _label_value,
        _tri_value,
        _pair_section,
        format_overall_markdown,
        _schema_text,
    )

ROOT_DIR = Path(__file__).resolve().parents[2]
ANALYZE_RESULTS_DIR = ROOT_DIR / "analyze_results"
COMPARISON_DIR_NAME = "compare_annotate_results"
SUMMARY_FILENAME = "summary.md"
DEFAULT_MAX_FILES = 20

__all__ = [
    "ROOT_DIR",
    "ANALYZE_RESULTS_DIR",
    "COMPARISON_DIR_NAME",
    "SUMMARY_FILENAME",
    "DEFAULT_MAX_FILES",
    "CHANGE_LABELS",
    "DETAIL_COLUMNS",
    "_context",
    "_changes",
    "agreement_text",
    "_supports_schema",
    "_supports_voting",
    "_index_rows",
    "Comparison",
    "compare_rows",
    "PairSummary",
    "_record_kind",
    "_side_cells",
    "_detail_row",
    "write_pair_csv",
    "_md",
    "_table",
    "_file_label",
    "format_matrix_lines",
    "_transition_rows",
    "_label_value",
    "_tri_value",
    "_pair_section",
    "format_overall_markdown",
    "_schema_text",
    "_unique_default_output_dir",
    "plan_output_dir",
    "publish_output_dir",
    "_same_file",
    "_input_paths",
    "parse_args",
    "print_terminal_summary",
    "main",
]

def _unique_default_output_dir() -> Path:
    base = ANALYZE_RESULTS_DIR / COMPARISON_DIR_NAME
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    target = base / stamp
    suffix = 1
    while target.exists() or target.is_symlink():
        target = base / f"{stamp}_{suffix:02d}"
        suffix += 1
    return target


def plan_output_dir(value: str | None) -> Path:
    target = Path(value) if value else _unique_default_output_dir()
    if target.exists() or target.is_symlink():
        raise ValueError(f"输出目录已存在：{target}；请换一个新目录或删除旧目录")
    return target


def publish_output_dir(staging: Path, target: Path) -> None:
    """独占创建目标目录；``summary.md`` 最后发布，已有目录绝不覆盖。"""
    os.mkdir(target)
    try:
        for path in sorted(
            staging.iterdir(),
            key=lambda item: (item.name == SUMMARY_FILENAME, item.name),
        ):
            os.replace(path, target / path.name)
        staging.rmdir()
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        raise


def _same_file(left: Path, right: Path) -> bool:
    try:
        if left.resolve() == right.resolve():
            return True
        return left.samefile(right)
    except (FileNotFoundError, OSError, RuntimeError):
        return False


def _input_paths(inputs: Sequence[str], max_files: int) -> list[Path]:
    if len(inputs) < 2:
        raise ValueError("至少需要两份 annotate 结果 JSONL")
    if max_files < 0:
        raise ValueError("--max-files 不能为负数")
    if max_files and len(inputs) > max_files:
        raise ValueError(
            f"输入文件数为 {len(inputs)}，超过 --max-files {max_files}；"
            "请提高上限或分批比较（0 表示不限制）"
        )
    paths: list[Path] = []
    for value in inputs:
        path = Path(value)
        if path.is_dir():
            raise ValueError(
                f"输入是目录：{path}；--models 各模型的原始结果位于 "
                "<最终文件主名>.models/*.jsonl，请逐个传入 JSONL 文件"
            )
        if not path.is_file():
            raise FileNotFoundError(f"找不到输入文件：{path}")
        suffix = path.suffix.lower()
        if suffix == ".csv":
            raise ValueError(
                f"不支持 annotate 配套 CSV：{path}；CSV 只是拍平视图，"
                "缺少 voting 与完整记录，请改用同名 JSONL"
            )
        if path.name.endswith(".summary.json"):
            raise ValueError(
                f"这是运行汇总，不是逐条标注结果：{path}；请传入同名的结果 JSONL"
            )
        if suffix != ".jsonl":
            raise ValueError(f"只支持 annotate 结果 JSONL：{path}")
        for other in paths:
            if _same_file(path, other):
                raise ValueError(f"存在重复输入文件：{other} 与 {path}")
        paths.append(path)
    return paths


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="对比多份 annotate 结果 JSONL（支持 --model 单模型与 --models 投票结果）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("用法::")[-1],
    )
    parser.add_argument(
        "inputs",
        nargs="+",
        metavar="INPUT",
        help="两份或更多 annotate 结果 JSONL；投票汇总与各模型原始结果可混比",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        help=f"输出目录（必须尚不存在；默认 analyze_results/"
        f"{COMPARISON_DIR_NAME}/<时间戳>）",
    )
    parser.add_argument(
        "--max-files",
        type=int,
        default=DEFAULT_MAX_FILES,
        help=f"最多输入文件数（默认 {DEFAULT_MAX_FILES}；0 表示不限制）",
    )
    parser.add_argument(
        "--progress-every",
        type=int,
        default=50_000,
        help="每读取多少条记录打印一次进度（默认 50000；0 关闭）",
    )
    return parser.parse_args(argv)


def print_terminal_summary(
    files: Sequence[records.LoadedFile],
    summaries: Sequence[PairSummary],
    output_dir: Path,
) -> None:
    print(f"已加载 {len(files)} 个文件，完成 {len(summaries)} 对比较")
    print()
    print("| 编号 | 文件 | 类型 | 标注图 | 记录数 | 有候选键 | 无候选 |")
    print("| --- | --- | --- | --- | ---: | ---: | ---: |")
    for item in files:
        print(
            f"| {item.index:02d} | {item.path} | {item.kind} | "
            f"{item.mode or '—'} | {item.total} | {item.keyed} | {item.unkeyed} |"
        )
    print()
    print(
        "| 对比 | 共同 | 结论一致（含未判定） | 有效结论一致 | "
        "仅左 | 仅右 | 明细 CSV |"
    )
    print("| --- | ---: | ---: | ---: | ---: | ---: | --- |")
    for summary in summaries:
        print(
            f"| {summary.left.label} vs {summary.right.label} | "
            f"{summary.common} | {summary.common_agreement_text} | "
            f"{summary.defined_agreement_text} | {summary.only_left} | "
            f"{summary.only_right} | {summary.csv_name} |"
        )
    print()
    print("一致性矩阵（结论一致率，分母=共同 key）:")
    print("\n".join(format_matrix_lines(files, summaries)))
    print()
    print(f"输出目录：{output_dir}")
    print(f"总体报告：{output_dir / SUMMARY_FILENAME}")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        paths = _input_paths(args.inputs, args.max_files)
        target = plan_output_dir(args.output_dir)
        files = [
            records.load_file(
                path,
                index=index,
                label=_file_label(path, index),
                progress_every=max(0, args.progress_every),
            )
            for index, path in enumerate(paths, 1)
        ]
        target.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(
            tempfile.mkdtemp(dir=target.parent, prefix=f".{target.name}.")
        )
        summaries: list[PairSummary] = []
        try:
            pair_total = len(files) * (len(files) - 1) // 2
            pair_no = 0
            for index, left in enumerate(files):
                for right in files[index + 1:]:
                    pair_no += 1
                    comparison = compare_rows(
                        left.rows,
                        right.rows,
                        schema_applicable=left.has_schema and right.has_schema,
                        voting_applicable=(
                            left.is_voting is True and right.is_voting is True
                        ),
                    )
                    csv_name = f"{left.label}__vs__{right.label}.csv"
                    write_pair_csv(comparison, staging / csv_name)
                    summary = PairSummary.from_comparison(
                        left, right, csv_name, comparison
                    )
                    summaries.append(summary)
                    print(
                        f"[{pair_no}/{pair_total}] {left.label} vs {right.label}："
                        f"共同={summary.common}, 相同={summary.same}, "
                        f"不同={summary.different}, "
                        f"结论一致率={summary.common_agreement_text}, "
                        f"有效结论一致率={summary.defined_agreement_text}"
                    )
            (staging / SUMMARY_FILENAME).write_text(
                format_overall_markdown(files, summaries), encoding="utf-8"
            )
            publish_output_dir(staging, target)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
    except (FileNotFoundError, ValueError, OSError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    print_terminal_summary(files, summaries, target)
    if any(summary.common == 0 for summary in summaries):
        print(
            "\n警告：至少一对没有共同 candidate_key；对应一致率为 N/A (0/0)，"
            "报告仍已保存。",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
