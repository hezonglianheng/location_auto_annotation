#!/usr/bin/env python3
# encoding: utf8

"""对比 extract 模块的方位词筛选结果，输出两两 CSV 与总体一致性矩阵。

只支持 extract 原句；replace 句对请使用
``analyze_tools/replace/compare_replace_pairs.py``，本脚本会拒绝句对 JSONL。

比较对象是 ``results/extract_result`` 下同名的
``location_corpus_with_locative_split_*.screening_verdicts.csv``（或原始 ``.jsonl``）。
一行 CSV / 一个逐词 verdict 表示模型对某个方位词候选的一次判定，其
``(目标物, 参照物, 动词)`` 就是本项目所说的三元组。

比较分三层，全部保留：

1. **原始 extractable 三态**（兼容旧口径）：只看 ``extractable`` 的
   true/false/unknown。这是旧报告里的“一致率”，单看它不能说明下游可用性。
2. **严格逐词状态**：按生产 ``verdict_status`` 口径分成
   ``true / false / error / limit / no_llm``；v3 候选还会产生 ``skip`` 与
   ``unknown``，共七种严格状态。``error``、``limit``、``no_llm``
   **分别独立**，绝不互算相同；只有 ``true`` 与 ``false`` 内部允许包含不同的底层
   字段组合（例如 true 可以由不同理由/来源得到）。严格 true 要求
   ``extractable`` 与合并后的 ``grammar_semantic`` 全为 true，且来源不是
   error/limit/no_llm。``grammar_semantic`` 是原 ``grammatical``/``grammar`` + ``semantic`` /
   ``spatial_coherent`` 的契约合并（任一明确 False 即 False，两者都为 True 才 True）。
   v3 候选按 ``screening.status`` 映射：pass→true、fail→false，
   no_llm/limit/error/skip 各自独立，缺证据记 ``unknown``；skip/unknown 不是有效
   判定，不进入有效判定分母。
3. **整句状态与下游准入**（仅 JSONL）：按 ``screening_status`` 统计整句严格状态
   true/false/error/limit/no_llm，v3 还会出现 skip/unknown，并比较两侧
   “可进入判定工作流”的句集（true 或 no_llm）。CSV 导出会漏掉 ``verdicts=[]`` 的
   no_llm 句，无法还原全量句级指标，因此 CSV 的句级指标记 ``N/A（需 JSONL）``。

新版 CSV 用 ``extractable``、``grammar_semantic``、``逐词判定来源`` 三列复算严格
状态；旧四列组 ``extractable``、``grammatical``、``spatial_coherent``、
``逐词判定来源``，以及旧 v3 四列组 ``extractable``、``grammar``、``semantic``、
``逐词判定来源`` 仍可读，读取时都按共享契约 ``grammar_semantic_value`` 合并。
三组严格列全无时无法反推严格状态：此时仍输出原始 extractable 一致率，严格指标记
``N/A（缺列，请重新导出）``，不把缺列伪装成生产 ``error``；表头有重复列名、列组
混用、或只出现一组的一部分会直接报错。

对齐口径（默认）::

    base = (源文件, 原句, 方位词, 方位词字符偏移)
    key  = base + (同一 base 在该文件中按原始顺序出现的序号,)

字符偏移是方位词在“原句拼接文本”中的起始位置（从 0 开始的 Unicode 字符数），
旧语料可由 token 列表 ``sum(len(token) for token in tokens[:index])`` 得到，v3 直接
取候选的 ``span[0]``。它比 token 下标稳定：不同批次即使重新分词，只要原句文本不变，
同一个方位词的偏移就不变。v3 的 ``candidate.index`` 只作展示列，**不进入**对齐键；
同一 base 的重复出现由末尾序号区分。

``JSONL行号`` **不参与** 对齐：不同批次的结果会因记录增删而整体平移，用它对齐会把
大量相同项误判为“仅单侧”。三元组本身也不参与 key：角色可能为空、grounding 也可能
变化；三元组文本是否变化单独统计，不混进判定翻转。

``screening.verdicts`` 中实际存在的 verdict 若 ``extractable=None``（典型为
limit/error；旧数据里也可能有逐词 ``no_llm`` verdict），表示该方位词没有拿到
true/false 判定。脚本**不再跳过**这些行，而是作为 ``unknown`` 参与对齐、明细和统计；
``unknown`` 不是 ``false``，也不会被当成 ``false``。真实 ``annotate_no_llm`` 记录是
记录级状态、``verdicts=[]``，不产生比较行，也不会计入 ``unknown``。

同一 ``base`` 在一侧重复出现时，按原始顺序第 1 对第 1、第 2 对第 2 配对；若一侧多出
或缺少其中一条，序号配对只能保证确定性，无法消除歧义，因此输出会单独打印“重复 base
组数”和相同判断数可能范围。

输入 2 个或更多文件时，脚本对每一对文件生成一个逐项明细 CSV，并额外写一份
``summary.md``，其中包含每个文件的统计、两两汇总表和一致性矩阵。一致性矩阵的单元格
是 ``一致率（相同/并集）``，分母是两侧 key 的并集
``common + only_left + only_right``，仅单侧项也进入分母；对角线写 ``—``，并集为 0
时写 ``N/A (0/0)``。共同项中三态判定相等（含 ``unknown`` 对 ``unknown``）记为相同。

严格口径另给“有效判定一致率”：分母只算两侧都是严格 true/false 的共同项，
error/limit/no_llm 不进入分母；同时报告有效判定覆盖率，避免只看一个高一致率。
句级另给“整句状态一致率”和“下游准入句集重合率”。

脚本只读输入；差异本身不算失败，返回 0。只有至少一对的并集为 0（两侧都没有判定行）
才返回 1；无法开始比较（少于两个文件、重复输入、格式混合、文件损坏、输出冲突）返回 2。

用法::

    # 不传参数：自动发现 results/extract_result 下全部筛选 CSV
    .venv/bin/python analyze_tools/extract/compare_extract_verdicts.py

    # 只比较最新两份 CSV
    .venv/bin/python analyze_tools/extract/compare_extract_verdicts.py --latest 2

    # 显式指定多个 CSV / JSONL
    .venv/bin/python analyze_tools/extract/compare_extract_verdicts.py \
        results/extract_result/location_corpus_with_locative_split_20261029.screening_verdicts.csv \
        results/extract_result/location_corpus_with_locative_split_20261031.screening_verdicts.csv \
        results/extract_result/location_corpus_with_locative_split_20261103.screening_verdicts.csv

    # 指定输出目录（必须尚不存在）
    .venv/bin/python analyze_tools/extract/compare_extract_verdicts.py \
        --output-dir /tmp/verdict_comparison
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

if __package__:
    from .verdict_compare_common import (
        ROOT_DIR,
        RESULTS_DIR,
        ANALYZE_RESULTS_DIR,
        CSV_GLOB,
        COMPARISON_DIR_NAME,
        SUMMARY_FILENAME,
        FILE_STATS_FILENAME,
        DELTA_STATS_FILENAME,
        WORD_DELTA_STATS_FILENAME,
        DEFAULT_MAX_FILES,
        DATE_RE,
        LABEL_PREFIX_RE,
        CSV_COLUMNS,
        CSV_REQUIRED,
        CSV_STRICT_REQUIRED,
        CSV_LEGACY_STRICT_REQUIRED,
        CSV_V3_STRICT_REQUIRED,
        CSV_STRICT_GROUPS,
        DETAIL_COLUMNS,
        LOCATIVE_COLUMNS,
        LOCATIVE_ALIGNS,
        verdict_text,
        strict_state_text,
        strict_state_label,
        is_effective_state,
        _ratio_text,
        _pct_text,
        _format_strict_counts,
    )
    from .verdict_compare_models import (
        VerdictRow,
        _state_counts,
        _max_cross_pairs,
        Comparison,
        LoadedFile,
        PairSummary,
        pair_summary_from_comparison,
    )
    from .verdict_compare_rows import (
        sentence_text,
        _cell,
        _bool_cell,
        _offset_value,
        _node_word,
        _make_row,
        assign_keys,
        _progress,
        _csv_bool,
        _strict_column_group,
        read_csv_rows,
    )
    from .verdict_compare_jsonl import (
        _jsonl_locative_offset,
        _jsonl_v3_rows,
        _jsonl_verdict_rows,
        SentenceRecord,
        read_jsonl_rows,
    )
    from .verdict_compare_detail import (
        compare_rows,
        _md_cell,
        _md_row,
        _md_table,
        _locative_rows,
        format_summary,
        _short,
        _format_example,
        format_examples,
        _detail_row,
        pair_csv_name,
        write_pair_csv,
        compare_all_pairs,
    )
    from .verdict_compare_stats import (
        FILE_STATS_COLUMNS,
        DELTA_STATS_COLUMNS,
        _delta_metrics,
        _stats_index,
        write_file_stats_csv,
        build_delta_rows,
        _word_union,
        _word_delta_metrics,
        build_word_delta_rows,
        write_delta_stats_csv,
        _stats_block,
        _stage_stats,
        _field_stats,
        _word_stats,
        _value_or_na,
        _word_status,
    )
    from .verdict_compare_candidate_report import (
        format_candidate_stats_sections,
    )
    from .verdict_compare_report import (
        format_rate_matrix,
        format_matrix_lines,
        format_overall_markdown,
        write_overall_markdown,
        print_terminal_summary,
    )
    from .verdict_compare_cli import (
        _same_file,
        latest_two_csv,
        discover_csv_files,
        select_latest_csvs,
        _truncate_utf8,
        _file_label,
        _unique_default_output_dir,
        plan_output_dir,
        make_staging_dir,
        _rename_noreplace,
        publish_output_dir,
        resolve_input_paths,
        load_input_files,
        detect_format,
        load_rows_with_stats,
        load_rows,
    )
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from verdict_compare_common import (
        ROOT_DIR,
        RESULTS_DIR,
        ANALYZE_RESULTS_DIR,
        CSV_GLOB,
        COMPARISON_DIR_NAME,
        SUMMARY_FILENAME,
        FILE_STATS_FILENAME,
        DELTA_STATS_FILENAME,
        WORD_DELTA_STATS_FILENAME,
        DEFAULT_MAX_FILES,
        DATE_RE,
        LABEL_PREFIX_RE,
        CSV_COLUMNS,
        CSV_REQUIRED,
        CSV_STRICT_REQUIRED,
        CSV_LEGACY_STRICT_REQUIRED,
        CSV_V3_STRICT_REQUIRED,
        CSV_STRICT_GROUPS,
        DETAIL_COLUMNS,
        LOCATIVE_COLUMNS,
        LOCATIVE_ALIGNS,
        verdict_text,
        strict_state_text,
        strict_state_label,
        is_effective_state,
        _ratio_text,
        _pct_text,
        _format_strict_counts,
    )
    from verdict_compare_models import (
        VerdictRow,
        _state_counts,
        _max_cross_pairs,
        Comparison,
        LoadedFile,
        PairSummary,
        pair_summary_from_comparison,
    )
    from verdict_compare_rows import (
        sentence_text,
        _cell,
        _bool_cell,
        _offset_value,
        _node_word,
        _make_row,
        assign_keys,
        _progress,
        _csv_bool,
        _strict_column_group,
        read_csv_rows,
    )
    from verdict_compare_jsonl import (
        _jsonl_locative_offset,
        _jsonl_v3_rows,
        _jsonl_verdict_rows,
        SentenceRecord,
        read_jsonl_rows,
    )
    from verdict_compare_detail import (
        compare_rows,
        _md_cell,
        _md_row,
        _md_table,
        _locative_rows,
        format_summary,
        _short,
        _format_example,
        format_examples,
        _detail_row,
        pair_csv_name,
        write_pair_csv,
        compare_all_pairs,
    )
    from verdict_compare_stats import (
        FILE_STATS_COLUMNS,
        DELTA_STATS_COLUMNS,
        _delta_metrics,
        _stats_index,
        write_file_stats_csv,
        build_delta_rows,
        _word_union,
        _word_delta_metrics,
        build_word_delta_rows,
        write_delta_stats_csv,
        _stats_block,
        _stage_stats,
        _field_stats,
        _word_stats,
        _value_or_na,
        _word_status,
    )
    from verdict_compare_candidate_report import (
        format_candidate_stats_sections,
    )
    from verdict_compare_report import (
        format_rate_matrix,
        format_matrix_lines,
        format_overall_markdown,
        write_overall_markdown,
        print_terminal_summary,
    )
    from verdict_compare_cli import (
        _same_file,
        latest_two_csv,
        discover_csv_files,
        select_latest_csvs,
        _truncate_utf8,
        _file_label,
        _unique_default_output_dir,
        plan_output_dir,
        make_staging_dir,
        _rename_noreplace,
        publish_output_dir,
        resolve_input_paths,
        load_input_files,
        detect_format,
        load_rows_with_stats,
        load_rows,
    )

__all__ = [
    "ROOT_DIR",
    "RESULTS_DIR",
    "ANALYZE_RESULTS_DIR",
    "CSV_GLOB",
    "COMPARISON_DIR_NAME",
    "SUMMARY_FILENAME",
    "FILE_STATS_FILENAME",
    "DELTA_STATS_FILENAME",
    "WORD_DELTA_STATS_FILENAME",
    "DEFAULT_MAX_FILES",
    "DATE_RE",
    "LABEL_PREFIX_RE",
    "CSV_COLUMNS",
    "CSV_REQUIRED",
    "CSV_STRICT_REQUIRED",
    "CSV_LEGACY_STRICT_REQUIRED",
    "CSV_V3_STRICT_REQUIRED",
    "CSV_STRICT_GROUPS",
    "DETAIL_COLUMNS",
    "LOCATIVE_COLUMNS",
    "LOCATIVE_ALIGNS",
    "verdict_text",
    "strict_state_text",
    "strict_state_label",
    "is_effective_state",
    "_ratio_text",
    "_pct_text",
    "_format_strict_counts",
    "VerdictRow",
    "_state_counts",
    "_max_cross_pairs",
    "Comparison",
    "LoadedFile",
    "PairSummary",
    "pair_summary_from_comparison",
    "sentence_text",
    "_cell",
    "_bool_cell",
    "_offset_value",
    "_node_word",
    "_make_row",
    "assign_keys",
    "_progress",
    "_csv_bool",
    "_strict_column_group",
    "read_csv_rows",
    "_jsonl_locative_offset",
    "_jsonl_v3_rows",
    "_jsonl_verdict_rows",
    "SentenceRecord",
    "read_jsonl_rows",
    "compare_rows",
    "_md_cell",
    "_md_row",
    "_md_table",
    "_locative_rows",
    "format_summary",
    "_short",
    "_format_example",
    "format_examples",
    "_detail_row",
    "pair_csv_name",
    "write_pair_csv",
    "compare_all_pairs",
    "FILE_STATS_COLUMNS",
    "DELTA_STATS_COLUMNS",
    "_delta_metrics",
    "_stats_index",
    "write_file_stats_csv",
    "build_delta_rows",
    "_word_union",
    "_word_delta_metrics",
    "build_word_delta_rows",
    "write_delta_stats_csv",
    "_stats_block",
    "_stage_stats",
    "_field_stats",
    "_word_stats",
    "_value_or_na",
    "_word_status",
    "format_candidate_stats_sections",
    "format_rate_matrix",
    "format_matrix_lines",
    "format_overall_markdown",
    "write_overall_markdown",
    "print_terminal_summary",
    "_same_file",
    "latest_two_csv",
    "discover_csv_files",
    "select_latest_csvs",
    "_truncate_utf8",
    "_file_label",
    "_unique_default_output_dir",
    "plan_output_dir",
    "make_staging_dir",
    "_rename_noreplace",
    "publish_output_dir",
    "resolve_input_paths",
    "load_input_files",
    "detect_format",
    "load_rows_with_stats",
    "load_rows",
    "parse_args",
    "main",
]

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="对比 extract 原句的筛选判定，输出两两 CSV 和一致性矩阵（不支持 replace）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("用法:")[-1],
    )
    parser.add_argument(
        "inputs",
        nargs="*",
        metavar="INPUT",
        help="两个或更多 .csv/.jsonl 结果文件；省略时自动发现全部筛选 CSV",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        help=f"输出目录（必须尚不存在；默认 analyze_results/"
        f"{COMPARISON_DIR_NAME}/<时间戳>）",
    )
    parser.add_argument(
        "--latest",
        type=int,
        metavar="N",
        help="仅在不传位置参数时使用：只比较最新的 N 份 CSV",
    )
    parser.add_argument(
        "--max-files",
        type=int,
        default=DEFAULT_MAX_FILES,
        help=f"最多加载多少个输入文件（默认 {DEFAULT_MAX_FILES}；0 表示不限制）",
    )
    parser.add_argument(
        "--progress-every",
        type=int,
        default=50_000,
        help="每读取多少行/记录打印一次进度（默认 50000；0 关闭）",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        if args.max_files < 0:
            raise ValueError("--max-files 不能为负数")
        paths, fmt = resolve_input_paths(
            args.inputs, args.latest, args.max_files
        )
        target_dir = plan_output_dir(args.output_dir)
        files = load_input_files(
            paths, fmt, progress_every=max(0, args.progress_every)
        )
        staging_dir = make_staging_dir(target_dir)
        try:
            summaries = compare_all_pairs(files, staging_dir)
            write_file_stats_csv(staging_dir / FILE_STATS_FILENAME, files)
            write_delta_stats_csv(
                staging_dir / DELTA_STATS_FILENAME, build_delta_rows(files)
            )
            write_delta_stats_csv(
                staging_dir / WORD_DELTA_STATS_FILENAME,
                build_word_delta_rows(files),
            )
            write_overall_markdown(
                staging_dir / SUMMARY_FILENAME, files, summaries
            )
            publish_output_dir(staging_dir, target_dir)
        except BaseException:
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise
        print_terminal_summary(files, summaries, target_dir)
    except (FileNotFoundError, ValueError, OSError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    if any(summary.union == 0 for summary in summaries):
        print(
            "\n警告：至少一对两侧都没有判定行，矩阵中对应单元格为 N/A；"
            "其他对比和输出文件仍然有效。",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
