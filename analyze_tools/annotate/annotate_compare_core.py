#!/usr/bin/env python3
# encoding: utf8
"""annotate 结果对比的数据模型、核心比较与明细行/CSV 导出。"""

from __future__ import annotations

from collections import Counter
import csv
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

if __package__:
    from . import _records as records
else:
    import _records as records

CHANGE_LABELS = (
    ("label", "最终结论"),
    ("same_meaning", "同义判定字段"),
    ("status", "最终状态"),
    ("schema_a", "a图式"),
    ("schema_b", "b图式"),
    ("admitted", "是否准入"),
    ("review", "需复核"),
    ("context", "句子上下文"),
    ("voting_status", "投票状态"),
)

DETAIL_COLUMNS = [
    "比较结果",
    "candidate_key",
    "变化字段",
    "句子ID",
    "原句",
    "替换句",
    "关注词a",
    "关注词b",
    "左记录类型",
    "右记录类型",
    "左模型",
    "右模型",
    "左标注图",
    "右标注图",
    "左最终结论",
    "右最终结论",
    "左同义判定",
    "右同义判定",
    "左最终状态",
    "右最终状态",
    "左a图式",
    "右a图式",
    "左b图式",
    "右b图式",
    "左是否准入",
    "右是否准入",
    "左需复核",
    "右需复核",
    "左投票状态",
    "右投票状态",
    "左获胜标签",
    "右获胜标签",
    "左获胜模型",
    "右获胜模型",
    "左投票不完整",
    "右投票不完整",
    "左缺票模型",
    "右缺票模型",
    "左无效票模型",
    "右无效票模型",
    "左行号",
    "右行号",
    "左JSONL行号",
    "右JSONL行号",
    "左判定理由",
    "右判定理由",
    "左失败原因",
    "右失败原因",
    "左复核原因",
    "右复核原因",
]


def _context(row: records.RecordRow) -> tuple[str, str, str, str, str]:
    return (
        row.source_file,
        row.sentence_a,
        row.sentence_b,
        row.focus_a,
        row.focus_b,
    )


def _changes(
    left: records.RecordRow,
    right: records.RecordRow,
    *,
    schema_applicable: bool,
    voting_applicable: bool,
) -> dict[str, bool]:
    result = {
        "label": left.label != right.label,
        "same_meaning": left.same_meaning != right.same_meaning,
        "status": left.status != right.status,
        "schema_a": schema_applicable and left.schema_a != right.schema_a,
        "schema_b": schema_applicable and left.schema_b != right.schema_b,
        "admitted": left.admitted != right.admitted,
        "review": left.review_required != right.review_required,
        "context": _context(left) != _context(right),
        "voting_status": voting_applicable
        and left.voting_status_text != right.voting_status_text,
    }
    return result


def agreement_text(same: int, denominator: int) -> str:
    if not denominator:
        return "N/A (0/0)"
    return f"{same / denominator * 100:.2f}% ({same}/{denominator})"

def _supports_schema(rows: Sequence[records.RecordRow]) -> bool:
    modes = {row.mode for row in rows}
    return bool(modes) and modes <= {"pair", "all_in_one"}


def _supports_voting(rows: Sequence[records.RecordRow]) -> bool:
    return bool(rows) and all(row.is_voting for row in rows)


def _index_rows(
    rows: Sequence[records.RecordRow],
) -> dict[str, records.RecordRow]:
    result: dict[str, records.RecordRow] = {}
    for row in rows:
        if row.key is None:
            continue
        if row.key in result:
            raise ValueError(
                f"candidate_key 重复：{row.key!r}；不能按出现顺序配对"
            )
        result[row.key] = row
    return result


@dataclass
class Comparison:
    """一对文件的逐项对比；只保留计数，不保留 N² 份记录。"""

    left_by_key: dict[str, records.RecordRow]
    right_by_key: dict[str, records.RecordRow]
    schema_applicable: bool
    voting_applicable: bool

    def __post_init__(self) -> None:
        self.common_keys = [
            key for key in self.left_by_key if key in self.right_by_key
        ]
        self.only_left_keys = [
            key for key in self.left_by_key if key not in self.right_by_key
        ]
        self.only_right_keys = [
            key for key in self.right_by_key if key not in self.left_by_key
        ]
        self.common = len(self.common_keys)
        self.only_left = len(self.only_left_keys)
        self.only_right = len(self.only_right_keys)
        self.union = self.common + self.only_left + self.only_right

        self.same = 0
        self.different = 0
        self.defined_comparable = 0
        self.defined_same = 0
        self.unresolved = 0
        self.label_transitions: Counter[tuple[str | None, str | None]] = Counter()
        self.same_meaning_matrix: Counter[tuple[bool | None, bool | None]] = Counter()
        self.same_meaning_comparable = 0
        self.same_meaning_same = 0
        self.status_same = 0
        self.status_transitions: Counter[tuple[str, str]] = Counter()
        self.schema_a_comparable = 0
        self.schema_a_same = 0
        self.schema_a_one_side = 0
        self.schema_a_both_empty = 0
        self.schema_b_comparable = 0
        self.schema_b_same = 0
        self.schema_b_one_side = 0
        self.schema_b_both_empty = 0
        self.admitted_comparable = 0
        self.admitted_same = 0
        self.review_comparable = 0
        self.review_same = 0
        self.context_changed = 0
        self.voting_same = 0
        self.voting_comparable = 0
        self.voting_transitions: Counter[tuple[str, str]] = Counter()
        self.changes: Counter[str] = Counter()

        for key in self.common_keys:
            left = self.left_by_key[key]
            right = self.right_by_key[key]

            same_label = left.label == right.label
            self.same += same_label
            self.different += not same_label
            self.label_transitions[(left.label, right.label)] += 1
            if left.label is not None and right.label is not None:
                self.defined_comparable += 1
                self.defined_same += same_label
            else:
                self.unresolved += 1

            meaning = (left.same_meaning, right.same_meaning)
            self.same_meaning_matrix[meaning] += 1
            if left.same_meaning is not None and right.same_meaning is not None:
                self.same_meaning_comparable += 1
                self.same_meaning_same += left.same_meaning == right.same_meaning

            self.status_transitions[(left.status, right.status)] += 1
            self.status_same += left.status == right.status

            if self.schema_applicable:
                for _side, prefix in (("a", "schema_a"), ("b", "schema_b")):
                    left_name = getattr(left, prefix)
                    right_name = getattr(right, prefix)
                    if left_name and right_name:
                        setattr(self, prefix + "_comparable",
                                getattr(self, prefix + "_comparable") + 1)
                        setattr(self, prefix + "_same",
                                getattr(self, prefix + "_same") + (left_name == right_name))
                    elif left_name or right_name:
                        setattr(self, prefix + "_one_side",
                                getattr(self, prefix + "_one_side") + 1)
                    else:
                        setattr(self, prefix + "_both_empty",
                                getattr(self, prefix + "_both_empty") + 1)

            if left.admitted is not None and right.admitted is not None:
                self.admitted_comparable += 1
                self.admitted_same += left.admitted == right.admitted

            if left.review_required is not None and right.review_required is not None:
                self.review_comparable += 1
                self.review_same += left.review_required == right.review_required

            self.context_changed += _context(left) != _context(right)

            if self.voting_applicable:
                voting = (left.voting_status_text, right.voting_status_text)
                self.voting_transitions[voting] += 1
                self.voting_comparable += 1
                self.voting_same += voting[0] == voting[1]

            flags = _changes(
                left,
                right,
                schema_applicable=self.schema_applicable,
                voting_applicable=self.voting_applicable,
            )
            self.changes.update(
                {name: int(changed) for name, changed in flags.items()}
            )


def compare_rows(
    left_rows: Sequence[records.RecordRow],
    right_rows: Sequence[records.RecordRow],
    *,
    schema_applicable: bool | None = None,
    voting_applicable: bool | None = None,
) -> Comparison:
    if schema_applicable is None:
        schema_applicable = _supports_schema(left_rows) and _supports_schema(right_rows)
    if voting_applicable is None:
        voting_applicable = _supports_voting(left_rows) and _supports_voting(right_rows)
    return Comparison(
        left_by_key=_index_rows(left_rows),
        right_by_key=_index_rows(right_rows),
        schema_applicable=schema_applicable,
        voting_applicable=voting_applicable,
    )


@dataclass
class PairSummary:
    """一对比较的轻量汇总，供 summary.md 与终端输出使用。"""

    left: records.LoadedFile
    right: records.LoadedFile
    csv_name: str
    common: int
    union: int
    same: int
    different: int
    defined_comparable: int
    defined_same: int
    unresolved: int
    same_meaning_comparable: int
    same_meaning_same: int
    only_left: int
    only_right: int
    status_same: int
    schema_applicable: bool
    schema_a_comparable: int
    schema_a_same: int
    schema_a_one_side: int
    schema_a_both_empty: int
    schema_b_comparable: int
    schema_b_same: int
    schema_b_one_side: int
    schema_b_both_empty: int
    admitted_comparable: int
    admitted_same: int
    review_comparable: int
    review_same: int
    context_changed: int
    voting_applicable: bool
    voting_comparable: int
    voting_same: int
    changes: Counter[str]
    label_transitions: Counter[tuple[str | None, str | None]]
    same_meaning_matrix: Counter[tuple[bool | None, bool | None]]
    status_transitions: Counter[tuple[str, str]]
    voting_transitions: Counter[tuple[str, str]]

    @classmethod
    def from_comparison(
        cls,
        left: records.LoadedFile,
        right: records.LoadedFile,
        csv_name: str,
        comparison: Comparison,
    ) -> "PairSummary":
        return cls(
            left=left,
            right=right,
            csv_name=csv_name,
            common=comparison.common,
            union=comparison.union,
            same=comparison.same,
            different=comparison.different,
            defined_comparable=comparison.defined_comparable,
            defined_same=comparison.defined_same,
            unresolved=comparison.unresolved,
            same_meaning_comparable=comparison.same_meaning_comparable,
            same_meaning_same=comparison.same_meaning_same,
            only_left=comparison.only_left,
            only_right=comparison.only_right,
            status_same=comparison.status_same,
            schema_applicable=comparison.schema_applicable,
            schema_a_comparable=comparison.schema_a_comparable,
            schema_a_same=comparison.schema_a_same,
            schema_a_one_side=comparison.schema_a_one_side,
            schema_a_both_empty=comparison.schema_a_both_empty,
            schema_b_comparable=comparison.schema_b_comparable,
            schema_b_same=comparison.schema_b_same,
            schema_b_one_side=comparison.schema_b_one_side,
            schema_b_both_empty=comparison.schema_b_both_empty,
            admitted_comparable=comparison.admitted_comparable,
            admitted_same=comparison.admitted_same,
            review_comparable=comparison.review_comparable,
            review_same=comparison.review_same,
            context_changed=comparison.context_changed,
            voting_applicable=comparison.voting_applicable,
            voting_comparable=comparison.voting_comparable,
            voting_same=comparison.voting_same,
            changes=comparison.changes,
            label_transitions=comparison.label_transitions,
            same_meaning_matrix=comparison.same_meaning_matrix,
            status_transitions=comparison.status_transitions,
            voting_transitions=comparison.voting_transitions,
        )

    @property
    def common_agreement_text(self) -> str:
        return agreement_text(self.same, self.common)

    @property
    def defined_agreement_text(self) -> str:
        return agreement_text(self.defined_same, self.defined_comparable)

    @property
    def status_agreement_text(self) -> str:
        return agreement_text(self.status_same, self.common)


def _record_kind(row: records.RecordRow) -> str:
    return "投票汇总" if row.is_voting else "单模型"


def _side_cells(
    prefix: str, row: records.RecordRow
) -> dict[str, str]:
    return {
        f"{prefix}记录类型": _record_kind(row),
        f"{prefix}模型": row.model_name,
        f"{prefix}标注图": row.mode,
        f"{prefix}最终结论": records.label_text(row.label),
        f"{prefix}同义判定": records.boolean_text(row.same_meaning),
        f"{prefix}最终状态": row.status,
        f"{prefix}a图式": row.schema_a,
        f"{prefix}b图式": row.schema_b,
        f"{prefix}是否准入": records.boolean_text(row.admitted),
        f"{prefix}需复核": records.boolean_text(row.review_required),
        f"{prefix}投票状态": row.voting_status_text,
        f"{prefix}获胜标签": row.winner_label_text,
        f"{prefix}获胜模型": row.winner_model_text,
        f"{prefix}投票不完整": row.incomplete_text,
        f"{prefix}缺票模型": row.missing_text,
        f"{prefix}无效票模型": row.invalid_text,
        f"{prefix}行号": row.line_no,
        f"{prefix}JSONL行号": str(row.input_line),
        f"{prefix}判定理由": row.judgement_reason,
        f"{prefix}失败原因": row.status_reason,
        f"{prefix}复核原因": ", ".join(row.reasons),
    }


def _detail_row(
    left: records.RecordRow | None,
    right: records.RecordRow | None,
    *,
    schema_applicable: bool,
    voting_applicable: bool,
) -> dict[str, str]:
    source = left or right
    assert source is not None
    result: dict[str, str] = {
        "candidate_key": source.key or "",
        "变化字段": "",
        "句子ID": source.sentence_id,
        "原句": source.sentence_a,
        "替换句": source.sentence_b,
        "关注词a": source.focus_a,
        "关注词b": source.focus_b,
    }
    if left is not None and right is not None:
        result["比较结果"] = "相同" if left.label == right.label else "不同"
        flags = _changes(
            left,
            right,
            schema_applicable=schema_applicable,
            voting_applicable=voting_applicable,
        )
        result["变化字段"] = ", ".join(
            label for name, label in CHANGE_LABELS if flags[name]
        )
    else:
        result["比较结果"] = "仅左侧" if left is not None else "仅右侧"
    if left is not None:
        result.update(_side_cells("左", left))
    if right is not None:
        result.update(_side_cells("右", right))
    return result


def write_pair_csv(comparison: Comparison, path: Path) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=DETAIL_COLUMNS, lineterminator="\n"
        )
        writer.writeheader()
        for keys in (
            comparison.common_keys,
            comparison.only_left_keys,
            comparison.only_right_keys,
        ):
            for key in keys:
                writer.writerow(
                    _detail_row(
                        comparison.left_by_key.get(key),
                        comparison.right_by_key.get(key),
                        schema_applicable=comparison.schema_applicable,
                        voting_applicable=comparison.voting_applicable,
                    )
                )
