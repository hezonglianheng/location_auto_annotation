#!/usr/bin/env python3
# encoding: utf8
"""extract 判定逐对比较、明细行与单对摘要/样例输出。"""

from __future__ import annotations

import csv
import sys
from pathlib import Path
from typing import Any, Sequence

if __package__:
    from .verdict_compare_common import (
        DETAIL_COLUMNS,
        LOCATIVE_ALIGNS,
        LOCATIVE_COLUMNS,
        _format_strict_counts,
        _ratio_text,
    )
    from .verdict_compare_jsonl import SentenceRecord
    from .verdict_compare_models import (
        Comparison,
        LoadedFile,
        PairSummary,
        VerdictRow,
        pair_summary_from_comparison,
    )
    from .verdict_compare_rows import _bool_cell, _cell, assign_keys
else:
    from verdict_compare_common import (
        DETAIL_COLUMNS,
        LOCATIVE_ALIGNS,
        LOCATIVE_COLUMNS,
        _format_strict_counts,
        _ratio_text,
    )
    from verdict_compare_jsonl import SentenceRecord
    from verdict_compare_models import (
        Comparison,
        LoadedFile,
        PairSummary,
        VerdictRow,
        pair_summary_from_comparison,
    )
    from verdict_compare_rows import _bool_cell, _cell, assign_keys

def compare_rows(
    left: Sequence[VerdictRow],
    right: Sequence[VerdictRow],
    *,
    left_sentences: dict[tuple[str, str, int], SentenceRecord] | None = None,
    right_sentences: dict[tuple[str, str, int], SentenceRecord] | None = None,
    left_strict_available: bool | None = None,
    right_strict_available: bool | None = None,
    keyed: bool = False,
) -> Comparison:
    # 读取器产出的行已经编号；keyed=True 时不再为每一对比较复制整份投影。
    if not keyed:
        left = assign_keys(list(left))
        right = assign_keys(list(right))
    else:
        left = list(left)
        right = list(right)
    left_by_key = {row.key: row for row in left}
    right_by_key = {row.key: row for row in right}
    if len(left_by_key) != len(left) or len(right_by_key) != len(right):
        raise ValueError("存在重复 key；请确认输入行是否经过 assign_keys 处理")
    common_keys = [row.key for row in left if row.key in right_by_key]
    only_left_keys = [row.key for row in left if row.key not in right_by_key]
    only_right_keys = [row.key for row in right if row.key not in left_by_key]
    return Comparison(
        left=list(left),
        right=list(right),
        common_keys=common_keys,
        only_left_keys=only_left_keys,
        only_right_keys=only_right_keys,
        left_by_key=left_by_key,
        right_by_key=right_by_key,
        left_sentences=left_sentences,
        right_sentences=right_sentences,
        left_strict_available=left_strict_available,
        right_strict_available=right_strict_available,
    )
def _md_cell(value: Any) -> str:
    """转义 Markdown 表格单元格：反斜杠、竖线，换行转成 ``<br>``。"""
    text = _cell(value)
    text = text.replace("\\", "\\\\")
    text = text.replace("|", "\\|")
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")
    return text


def _md_row(columns: Sequence[str], row: dict[str, Any]) -> str:
    return "| " + " | ".join(_md_cell(row.get(column, "")) for column in columns) + " |"


def _md_table(
    columns: Sequence[str],
    rows: Sequence[dict[str, Any]],
    aligns: Sequence[str] | None = None,
) -> list[str]:
    align_values = list(aligns) if aligns is not None else ["---"] * len(columns)
    lines = [
        _md_row(columns, {column: column for column in columns}),
        "| " + " | ".join(align_values) + " |",
    ]
    lines.extend(_md_row(columns, row) for row in rows)
    return lines


def _locative_rows(comparison: Comparison) -> list[dict[str, Any]]:
    return [
        {
            "方位词": item["locative"],
            "共同": item.get("common", 0),
            "原始相同": item.get("raw_same", 0),
            "原始不同": item.get("raw_different", 0),
            "严格共同": item.get("strict_common", 0),
            "严格相同": item.get("strict_same", 0),
            "严格不同": item.get("strict_different", 0),
            "有效共同": item.get("effective_common", 0),
            "有效相同": item.get("effective_same", 0),
            "左严格skip": item.get("left_skip", 0),
            "左严格unknown": item.get("left_unknown", 0),
            "右严格skip": item.get("right_skip", 0),
            "右严格unknown": item.get("right_unknown", 0),
            "仅左": item.get("only_left", 0),
            "仅右": item.get("only_right", 0),
        }
        for item in comparison.by_locative
    ]


def format_summary(comparison: Comparison, left_path: Path, right_path: Path) -> str:
    c = comparison
    lines = [
        f"左结果: {left_path}",
        f"右结果: {right_path}",
        "对齐口径: (源文件, 原句, 方位词, 方位词字符偏移, 同 base 序号)；"
        "比较字段: 原始 extractable 三态 + 严格状态（旧五态 + v3 skip/unknown）",
        "",
        f"左侧: 判定={c.left_total} "
        f"(原始 true={c.left_true}, false={c.left_false}, unknown={c.left_unknown})，"
        f"严格={_format_strict_counts(c.left_strict_counts)}，"
        f"完整三元组={c.left_complete}，角色齐全={c.left_roles_complete}，"
        f"必填满足={c.left_required_complete}，不满足={c.left_required_incomplete}，"
        f"未知={c.left_required_unknown}",
        f"右侧: 判定={c.right_total} "
        f"(原始 true={c.right_true}, false={c.right_false}, unknown={c.right_unknown})，"
        f"严格={_format_strict_counts(c.right_strict_counts)}，"
        f"完整三元组={c.right_complete}，角色齐全={c.right_roles_complete}，"
        f"必填满足={c.right_required_complete}，不满足={c.right_required_incomplete}，"
        f"未知={c.right_required_unknown}",
        "",
        f"共同判定项: {c.common}；两侧并集（矩阵分母）: {c.union}",
        f"严格指标可用: {'是' if c.strict_available else '否（缺 strict 列，请重新导出）'}",
    ]
    if c.common:
        common_rate = (c.common_agreement or 0.0) * 100
        union_rate = (c.agreement or 0.0) * 100
        lines.extend(
            [
                f"  相同判断: {c.same}（共同项内 {common_rate:.2f}%）；"
                f"并集口径 {union_rate:.2f}% ({c.same}/{c.union})",
                f"    true→true : {c.matrix[(True, True)]}",
                f"    false→false: {c.matrix[(False, False)]}",
                f"    unknown→unknown: {c.matrix[(None, None)]}",
                f"  不同判断: {c.different}（共同项内 {100 - common_rate:.2f}%）",
                f"    true→false: {c.matrix[(True, False)]}",
                f"    false→true: {c.matrix[(False, True)]}",
                f"    unknown≠bool: {c.different_unknown}",
                f"  其中两侧三元组都完整: {c.common_complete} "
                f"(相同={c.same_complete}, 不同={c.different_complete})",
            ]
        )
    else:
        lines.append("  相同判断: N/A（没有可对齐的判定项）")

    if c.strict_available:
        lines.extend(
            [
                "",
                f"严格逐词状态: 可比较={c.strict_comparable} "
                f"(相同={c.strict_same}, 不同={c.strict_different})；"
                f"并集口径 {_ratio_text(c.strict_same, c.union)}",
                "严格状态转移（非零）:",
            ]
        )
        transitions = [
            f"    {left_state}→{right_state}: {count}"
            for (left_state, right_state), count in sorted(c.strict_matrix.items())
            if count
        ]
        lines.extend(transitions or ["    （无）"])
        lines.extend(
            [
                f"有效判定一致率: {_ratio_text(c.same_effective, c.common_effective, unavailable='N/A (0/0)')}"
                f"（共同有效项={c.common_effective}；error/limit/no_llm/skip/unknown 不进入分母）",
                f"有效判定覆盖率: 左={_ratio_text(c.left_effective, c.left_total, unavailable='N/A')}，"
                f"右={_ratio_text(c.right_effective, c.right_total, unavailable='N/A')}",
            ]
        )
    else:
        lines.append("严格指标: N/A（缺 strict 列，请重新导出）")

    if c.sentence_available:
        lines.extend(
            [
                "",
                f"整句状态: 共同={c.sentence_common} 并集={c.sentence_union} "
                f"相同={c.sentence_same}；一致率 {_ratio_text(c.sentence_same, c.sentence_union)}",
                f"下游准入句集: 双方={c.eligible_both}、仅左={c.eligible_left_only}、"
                f"仅右={c.eligible_right_only}、并集={c.eligible_union}；"
                f"重合率 {_ratio_text(c.eligible_both, c.eligible_union)}",
            ]
        )

    union_text = (
        "N/A (0/0)"
        if not c.union
        else f"{(c.agreement or 0.0) * 100:.2f}% ({c.same}/{c.union})"
    )
    lines.extend(
        [
            "",
            f"仅左侧: {c.only_left} "
            f"(true={c.only_left_true}, false={c.only_left_false}, "
            f"unknown={c.only_left_unknown})",
            f"仅右侧: {c.only_right} "
            f"(true={c.only_right_true}, false={c.only_right_false}, "
            f"unknown={c.only_right_unknown})",
            f"一致率（相同/并集）: {union_text}",
            f"三元组文本变化（共同项）: {c.triple_changed} "
            f"(判定相同={c.triple_changed_same_verdict}, "
            f"判定不同={c.triple_changed_diff_verdict})",
            f"JSONL行号不一致（共同项）: {c.line_mismatch}",
            f"重复 base 组数: 左={c.duplicate_groups_left}, 右={c.duplicate_groups_right}",
            f"  涉及共同项: {c.duplicate_common}；次数不等: {c.duplicate_unequal} 组"
            f"（两侧都有={c.duplicate_unequal_both}）",
            f"  顺序歧义: {c.order_ambiguous_groups} 组/{c.order_ambiguous_common} 项；"
            f"若所有重复 base 组内任意重配对，相同判断总数范围="
            f"[{c.same_min_total}, {c.same_max_total}]（当前={c.same}）",
            "",
            "按方位词（Markdown 表格）:",
        ]
    )
    lines.extend(_md_table(LOCATIVE_COLUMNS, _locative_rows(c), LOCATIVE_ALIGNS))
    return "\n".join(lines)


def _short(value: str, limit: int = 60) -> str:
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _format_example(index: int, left: VerdictRow, right: VerdictRow | None) -> str:
    left_verdict = f"{left.verdict_text}/{left.strict_state_text}"
    triple = " / ".join(part or "∅" for part in left.triple)
    head = (
        f"[{index}] 左行 {left.line_no} / 右行 "
        f"{right.line_no if right else '∅'} | "
        f"{Path(left.source_file).name} | {left.locative}[{left.locative_index}] | "
        f"三元组: {triple}"
    )
    if right is None:
        return f"{head}\n    仅左侧判定: {left_verdict} | 理由: {_short(left.extractable_reason)}"
    right_triple = " / ".join(part or "∅" for part in right.triple)
    return (
        f"{head}\n"
        f"    左: {left_verdict} | {_short(left.extractable_reason)}\n"
        f"    右: {right.verdict_text}/{right.strict_state_text} | "
        f"三元组: {right_triple} | {_short(right.extractable_reason)}"
    )


def format_examples(comparison: Comparison, limit: int) -> str:
    if limit <= 0:
        return ""
    lines = []
    differences = comparison.difference_examples(limit)
    if differences:
        lines.append("\n判定不同样例:")
        lines.extend(
            _format_example(i, left, right)
            for i, (left, right) in enumerate(differences, 1)
        )
    only_left, only_right = comparison.only_examples(limit)
    if only_left:
        lines.append("\n仅左侧样例:")
        lines.extend(
            _format_example(i, row, None) for i, row in enumerate(only_left, 1)
        )
    if only_right:
        lines.append("\n仅右侧样例:")
        lines.extend(
            f"[{i}] 右行 {row.line_no} | {Path(row.source_file).name} | "
            f"{row.locative}[{row.locative_index}] | "
            f"三元组: {' / '.join(part or '∅' for part in row.triple)} | "
            f"判定: {row.verdict_text} | 理由: {_short(row.extractable_reason)}"
            for i, row in enumerate(only_right, 1)
        )
    return "\n".join(lines)

def _detail_row(comparison: Comparison, key: tuple, kind: str) -> dict[str, str]:
    left = comparison.left_by_key.get(key)
    right = comparison.right_by_key.get(key)
    source = left or right
    assert source is not None
    if left and right and left.strict_state and right.strict_state:
        strict_kind = "相同" if left.strict_state == right.strict_state else "不同"
    elif left and right:
        strict_kind = "N/A"
    elif left:
        strict_kind = "仅左侧"
    else:
        strict_kind = "仅右侧"
    return {
        "比较结果": kind,
        "左侧行号": left.line_no if left else "",
        "右侧行号": right.line_no if right else "",
        "源文件": source.source_file,
        "原句": source.sentence,
        "方位词": source.locative,
        "方位词字符偏移": str(source.locative_offset),
        "重复序号": str(key[-1]),
        "左方位词下标": left.locative_index if left else "",
        "右方位词下标": right.locative_index if right else "",
        "左目标物": left.target if left else "",
        "左参照物": left.reference if left else "",
        "左动词": left.verb if left else "",
        "右目标物": right.target if right else "",
        "右参照物": right.reference if right else "",
        "右动词": right.verb if right else "",
        "左判定": left.verdict_text if left else "",
        "右判定": right.verdict_text if right else "",
        "左严格状态": left.strict_state_text if left else "",
        "右严格状态": right.strict_state_text if right else "",
        "严格比较结果": strict_kind,
        "左extractable": _bool_cell(left.verdict) if left else "",
        "左grammar_semantic": _bool_cell(left.grammar_semantic) if left else "",
        "右extractable": _bool_cell(right.verdict) if right else "",
        "右grammar_semantic": _bool_cell(right.grammar_semantic) if right else "",
        "左逐词来源": left.verdict_source if left else "",
        "右逐词来源": right.verdict_source if right else "",
        "左整句状态": left.record_status if left else "",
        "右整句状态": right.record_status if right else "",
        "三元组是否变化": (
            ("是" if left.triple != right.triple else "否") if left and right else ""
        ),
        "左理由": left.extractable_reason if left else "",
        "右理由": right.extractable_reason if right else "",
        "左角色齐全": (
            ""
            if left is None
            else ("true" if left.roles_complete_value else "false")
        ),
        "左必填角色满足": (
            ""
            if left is None or left.required_satisfied is None
            else ("true" if left.required_satisfied else "false")
        ),
        "右角色齐全": (
            ""
            if right is None
            else ("true" if right.roles_complete_value else "false")
        ),
        "右必填角色满足": (
            ""
            if right is None or right.required_satisfied is None
            else ("true" if right.required_satisfied else "false")
        ),
        "左schema版本": left.schema_version if left else "",
        "右schema版本": right.schema_version if right else "",
    }

def pair_csv_name(left: LoadedFile, right: LoadedFile) -> str:
    return f"{left.label}__vs__{right.label}.csv"
def write_pair_csv(comparison: Comparison, path: Path) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=DETAIL_COLUMNS, lineterminator="\n"
        )
        writer.writeheader()
        for key in comparison.common_keys:
            left = comparison.left_by_key[key]
            right = comparison.right_by_key[key]
            kind = "相同" if left.verdict == right.verdict else "不同"
            writer.writerow(_detail_row(comparison, key, kind))
        for key in comparison.only_left_keys:
            writer.writerow(_detail_row(comparison, key, "仅左侧"))
        for key in comparison.only_right_keys:
            writer.writerow(_detail_row(comparison, key, "仅右侧"))


def compare_all_pairs(
    files: Sequence[LoadedFile],
    staging_dir: Path,
    *,
    progress_stream=None,
) -> list[PairSummary]:
    summaries: list[PairSummary] = []
    pair_total = len(files) * (len(files) - 1) // 2
    pair_no = 0
    for index, left in enumerate(files):
        for right in files[index + 1 :]:
            pair_no += 1
            comparison = compare_rows(
                left.rows,
                right.rows,
                left_sentences=left.sentences,
                right_sentences=right.sentences,
                left_strict_available=left.strict_available,
                right_strict_available=right.strict_available,
                keyed=True,
            )
            csv_name = pair_csv_name(left, right)
            write_pair_csv(comparison, staging_dir / csv_name)
            summary = pair_summary_from_comparison(
                left, right, csv_name, comparison
            )
            summaries.append(summary)
            # 及时释放本对的 Comparison（含左右行列表与两张严格状态表），避免下一对
            # 构造期间旧对象仍驻留，抬高多文件比较的峰值内存。
            del comparison
            print(
                f"[{pair_no}/{pair_total}] {left.label} vs {right.label}: "
                f"共同={summary.common}, 并集={summary.union}, "
                f"原始一致率={summary.agreement_text}, "
                f"严格一致率={summary.strict_agreement_text}, "
                f"有效判定={summary.effective_agreement_text}, "
                f"句级={summary.sentence_agreement_text}, "
                f"准入重合={summary.eligibility_overlap_text}",
                file=progress_stream or sys.stdout,
            )
    return summaries
