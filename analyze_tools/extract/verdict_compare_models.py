#!/usr/bin/env python3
# encoding: utf8
"""extract 判定对比的数据模型、成对比较统计与轻量摘要。"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

if __package__:
    from .verdict_compare_common import (
        _ratio_text,
        is_effective_state,
        strict_state_text,
        verdict_text,
    )
else:
    from verdict_compare_common import (
        _ratio_text,
        is_effective_state,
        strict_state_text,
        verdict_text,
    )

@dataclass(frozen=True)
class VerdictRow:
    """一个可比较的逐方位词判定投影。

    ``verdict`` 是三态：``True`` / ``False`` / ``None``（unknown，没拿到判定）。
    """

    key: tuple[str, str, str, int, int]
    base: tuple[str, str, str, int]
    line_no: str
    source_file: str
    sentence: str
    locative: str
    locative_index: str
    locative_offset: int
    target: str
    reference: str
    verb: str
    verdict: bool | None
    extractable_reason: str
    status: str
    grammar_semantic: bool | None = None
    verdict_source: str = ""
    record_status: str = ""
    strict_state: str | None = None
    strict_available: bool = False
    roles: dict[str, str] | None = None
    requirements: dict[str, bool] | None = None
    requirements_source: str = ""
    roles_complete: bool | None = None
    required_complete: bool | None = None
    schema_version: str = ""
    # v3 候选级字段；旧记录的这些字段保持空串/None。
    candidate_index: str = ""
    token_index: str = ""
    role_status: str = ""
    lexeme_status: str = ""
    screening_status: str = ""
    candidate_error_stage: str = ""
    candidate_error_reason: str = ""
    migration_incomplete: bool | None = None

    @property
    def triple(self) -> tuple[str, str, str]:
        return (self.target, self.reference, self.verb)

    @property
    def raw_state(self) -> str:
        return verdict_text(self.verdict)

    @property
    def strict_state_text(self) -> str:
        return strict_state_text(self.strict_state)

    @property
    def effective(self) -> bool:
        return is_effective_state(self.strict_state)

    @property
    def complete(self) -> bool:
        """目标物、参照物、动词三者都不为空。"""
        return bool(self.target and self.reference and self.verb)

    @property
    def roles_complete_value(self) -> bool:
        """三项角色齐全；无记录时按三项文本计算。"""
        if self.roles_complete is not None:
            return self.roles_complete
        return self.complete

    @property
    def required_satisfied(self) -> bool | None:
        """满足该规则显式 requirements；旧 CSV/无 candidate 时为 None。"""
        return self.required_complete

    @property
    def verdict_text(self) -> str:
        return verdict_text(self.verdict)


def _state_counts(rows: Sequence[VerdictRow]) -> tuple[int, int, int]:
    """返回 (true, false, unknown) 三态计数。"""
    true_count = sum(1 for row in rows if row.verdict is True)
    false_count = sum(1 for row in rows if row.verdict is False)
    return true_count, false_count, len(rows) - true_count - false_count


def _max_cross_pairs(
    left_counts: tuple[int, int, int], right_counts: tuple[int, int, int]
) -> int:
    """最多能配出多少对不同状态的 pair（小型三态最大流）。"""
    source, sink = 0, 7
    size = 8
    capacity = [[0] * size for _ in range(size)]
    for state, count in enumerate(left_counts):
        capacity[source][1 + state] = count
    for left_state in range(3):
        for right_state in range(3):
            if left_state != right_state:
                capacity[1 + left_state][4 + right_state] = 10**9
    for state, count in enumerate(right_counts):
        capacity[4 + state][sink] = count

    total = 0
    while True:
        parent = [-1] * size
        parent[source] = source
        queue = [source]
        for node in queue:
            for nxt in range(size):
                if parent[nxt] == -1 and capacity[node][nxt] > 0:
                    parent[nxt] = node
                    queue.append(nxt)
                    if nxt == sink:
                        break
            if parent[sink] != -1:
                break
        if parent[sink] == -1:
            return total
        amount = 10**9
        node = sink
        while node != source:
            prev = parent[node]
            amount = min(amount, capacity[prev][node])
            node = prev
        node = sink
        while node != source:
            prev = parent[node]
            capacity[prev][node] -= amount
            capacity[node][prev] += amount
            node = prev
        total += amount


@dataclass(frozen=True)
class SentenceRecord:
    """一条原句的整句状态；用于句级统计和下游准入比较。"""

    status: str
    eligible: bool


@dataclass
class Comparison:
    left: list[VerdictRow]
    right: list[VerdictRow]
    common_keys: list[tuple]
    only_left_keys: list[tuple]
    only_right_keys: list[tuple]
    left_by_key: dict[tuple, VerdictRow]
    right_by_key: dict[tuple, VerdictRow]
    left_sentences: dict[tuple[str, str, int], SentenceRecord] | None = None
    right_sentences: dict[tuple[str, str, int], SentenceRecord] | None = None
    left_strict_available: bool | None = None
    right_strict_available: bool | None = None

    def __post_init__(self) -> None:
        self.left_total = len(self.left)
        self.right_total = len(self.right)
        self.left_true, self.left_false, self.left_unknown = _state_counts(self.left)
        self.right_true, self.right_false, self.right_unknown = _state_counts(self.right)
        self.left_complete = sum(row.complete for row in self.left)
        self.right_complete = sum(row.complete for row in self.right)
        self.left_roles_complete = sum(row.roles_complete_value for row in self.left)
        self.right_roles_complete = sum(row.roles_complete_value for row in self.right)
        self.left_required_complete = sum(
            row.required_satisfied is True for row in self.left
        )
        self.right_required_complete = sum(
            row.required_satisfied is True for row in self.right
        )
        self.left_required_incomplete = sum(
            row.required_satisfied is False for row in self.left
        )
        self.right_required_incomplete = sum(
            row.required_satisfied is False for row in self.right
        )
        self.left_required_unknown = sum(
            row.required_satisfied is None for row in self.left
        )
        self.right_required_unknown = sum(
            row.required_satisfied is None for row in self.right
        )

        self.common = len(self.common_keys)
        self.only_left = len(self.only_left_keys)
        self.only_right = len(self.only_right_keys)
        # 一致性矩阵的分母：两侧 key 的并集。仅单侧项也进入分母。
        self.union = self.common + self.only_left + self.only_right

        # ---- 第一层：原始 extractable 三态（兼容旧口径） ----
        self.matrix: Counter[tuple[bool | None, bool | None]] = Counter()
        self.same = 0
        self.different = 0
        self.common_complete = 0
        self.same_complete = 0
        self.different_complete = 0
        self.triple_changed = 0
        self.triple_changed_same_verdict = 0
        self.triple_changed_diff_verdict = 0
        self.line_mismatch = 0

        # ---- 第二层：逐词严格状态（旧五态 + v3 skip/unknown） ----
        # 文件级可用性优先由读取器给出：空的旧版 CSV 没有行，不能靠 all([])
        # 误判成“严格可用”。直接调用 compare_rows 时没有文件级标志，才退回逐行检查。
        left_strict = (
            self.left_strict_available
            if self.left_strict_available is not None
            else all(row.strict_available for row in self.left)
        )
        right_strict = (
            self.right_strict_available
            if self.right_strict_available is not None
            else all(row.strict_available for row in self.right)
        )
        self.strict_available = bool(left_strict and right_strict)
        self.strict_matrix: Counter[tuple[str, str]] = Counter()
        self.strict_comparable = 0
        self.strict_same = 0
        self.strict_different = 0
        self.common_effective = 0
        self.same_effective = 0
        self.left_strict_counts = Counter(
            row.strict_state for row in self.left if row.strict_state
        )
        self.right_strict_counts = Counter(
            row.strict_state for row in self.right if row.strict_state
        )

        for key in self.common_keys:
            left = self.left_by_key[key]
            right = self.right_by_key[key]
            pair = (left.verdict, right.verdict)
            self.matrix[pair] += 1
            is_same = left.verdict == right.verdict
            if is_same:
                self.same += 1
            else:
                self.different += 1
            if left.complete and right.complete:
                self.common_complete += 1
                if is_same:
                    self.same_complete += 1
                else:
                    self.different_complete += 1
            if left.triple != right.triple:
                self.triple_changed += 1
                if is_same:
                    self.triple_changed_same_verdict += 1
                else:
                    self.triple_changed_diff_verdict += 1
            if left.line_no != right.line_no:
                self.line_mismatch += 1

            if left.strict_state and right.strict_state:
                self.strict_comparable += 1
                self.strict_matrix[(left.strict_state, right.strict_state)] += 1
                if left.strict_state == right.strict_state:
                    self.strict_same += 1
                else:
                    self.strict_different += 1
            if left.effective and right.effective:
                self.common_effective += 1
                if left.strict_state == right.strict_state:
                    self.same_effective += 1

        self.only_left_strict_counts = Counter(
            self.left_by_key[key].strict_state
            for key in self.only_left_keys
            if self.left_by_key[key].strict_state
        )
        self.only_right_strict_counts = Counter(
            self.right_by_key[key].strict_state
            for key in self.only_right_keys
            if self.right_by_key[key].strict_state
        )
        self.left_effective = sum(row.effective for row in self.left)
        self.right_effective = sum(row.effective for row in self.right)

        self.only_left_true, self.only_left_false, self.only_left_unknown = _state_counts(
            [self.left_by_key[key] for key in self.only_left_keys]
        )
        self.only_right_true, self.only_right_false, self.only_right_unknown = (
            _state_counts([self.right_by_key[key] for key in self.only_right_keys])
        )

        self.common_unknown = sum(
            1
            for key in self.common_keys
            if self.left_by_key[key].verdict is None
            or self.right_by_key[key].verdict is None
        )
        self.same_unknown = self.matrix[(None, None)]
        self.different_unknown = self.common_unknown - self.same_unknown

        left_by_base: dict[tuple[str, str, str, int], list[VerdictRow]] = {}
        for row in self.left:
            left_by_base.setdefault(row.base, []).append(row)
        right_by_base: dict[tuple[str, str, str, int], list[VerdictRow]] = {}
        for row in self.right:
            right_by_base.setdefault(row.base, []).append(row)
        self.duplicate_groups_left = sum(
            1 for rows in left_by_base.values() if len(rows) > 1
        )
        self.duplicate_groups_right = sum(
            1 for rows in right_by_base.values() if len(rows) > 1
        )

        # 重复 base 的配对歧义：序号配对是确定性的，但一侧多出/缺少一条时无法知道
        # 究竟对应哪一条。这里把受影响的共同项和 same 的可能范围都量化出来。
        self.duplicate_common = 0
        self.duplicate_unequal = 0
        self.duplicate_unequal_both = 0
        self.order_ambiguous_groups = 0
        self.order_ambiguous_common = 0
        self.same_in_duplicate_base = 0
        duplicate_same_min = 0
        duplicate_same_max = 0
        for base in set(left_by_base) | set(right_by_base):
            left_rows = left_by_base.get(base, [])
            right_rows = right_by_base.get(base, [])
            if len(left_rows) <= 1 and len(right_rows) <= 1:
                continue
            if len(left_rows) != len(right_rows):
                self.duplicate_unequal += 1
            if left_rows and right_rows:
                paired = min(len(left_rows), len(right_rows))
                self.duplicate_common += paired
                self.same_in_duplicate_base += sum(
                    left_rows[i].verdict == right_rows[i].verdict
                    for i in range(paired)
                )
                left_counts = _state_counts(left_rows)
                right_counts = _state_counts(right_rows)
                duplicate_same_max += min(
                    paired,
                    sum(
                        min(a, b)
                        for a, b in zip(left_counts, right_counts, strict=True)
                    ),
                )
                cross_possible = _max_cross_pairs(left_counts, right_counts)
                duplicate_same_min += paired - min(paired, cross_possible)
                if len(left_rows) != len(right_rows):
                    self.duplicate_unequal_both += 1
            if left_rows and right_rows and len(left_rows) == len(right_rows):
                left_order = [row.verdict for row in left_rows]
                right_order = [row.verdict for row in right_rows]
                if (
                    Counter(left_order) == Counter(right_order)
                    and left_order != right_order
                ):
                    self.order_ambiguous_groups += 1
                    self.order_ambiguous_common += len(left_order)
        self.same_min_total = (
            self.same - self.same_in_duplicate_base + duplicate_same_min
        )
        self.same_max_total = (
            self.same - self.same_in_duplicate_base + duplicate_same_max
        )

        # ---- 第三层：整句状态与下游准入（仅 JSONL） ----
        self.sentence_available = (
            self.left_sentences is not None and self.right_sentences is not None
        )
        self.sentence_matrix: Counter[tuple[str, str]] = Counter()
        self.sentence_common = 0
        self.sentence_only_left = 0
        self.sentence_only_right = 0
        self.sentence_union = 0
        self.sentence_same = 0
        self.sentence_left_counts: Counter[str] = Counter()
        self.sentence_right_counts: Counter[str] = Counter()
        self.eligible_left = 0
        self.eligible_right = 0
        self.eligible_both = 0
        self.eligible_left_only = 0
        self.eligible_right_only = 0
        self.eligible_union = 0
        if self.sentence_available:
            left_sentences = self.left_sentences or {}
            right_sentences = self.right_sentences or {}
            left_keys = set(left_sentences)
            right_keys = set(right_sentences)
            common_sentences = left_keys & right_keys
            self.sentence_common = len(common_sentences)
            self.sentence_only_left = len(left_keys - right_keys)
            self.sentence_only_right = len(right_keys - left_keys)
            self.sentence_union = len(left_keys | right_keys)
            for key in common_sentences:
                left_status = left_sentences[key].status
                right_status = right_sentences[key].status
                self.sentence_matrix[(left_status, right_status)] += 1
                if left_status == right_status:
                    self.sentence_same += 1
            self.sentence_left_counts = Counter(
                value.status for value in left_sentences.values()
            )
            self.sentence_right_counts = Counter(
                value.status for value in right_sentences.values()
            )
            eligible_left_keys = {
                key for key, value in left_sentences.items() if value.eligible
            }
            eligible_right_keys = {
                key for key, value in right_sentences.items() if value.eligible
            }
            self.eligible_left = len(eligible_left_keys)
            self.eligible_right = len(eligible_right_keys)
            self.eligible_both = len(eligible_left_keys & eligible_right_keys)
            self.eligible_left_only = len(eligible_left_keys - eligible_right_keys)
            self.eligible_right_only = len(eligible_right_keys - eligible_left_keys)
            self.eligible_union = len(eligible_left_keys | eligible_right_keys)

        self.by_locative = self._by_locative()

    @property
    def agreement(self) -> float | None:
        """原始 extractable：相同 / 两侧并集；仅单侧项也进入分母。"""
        return self.same / self.union if self.union else None

    @property
    def common_agreement(self) -> float | None:
        """原始 extractable：相同 / 共同项，仅用于对照。"""
        return self.same / self.common if self.common else None

    @property
    def strict_agreement(self) -> float | None:
        """严格状态：相同 / 两侧并集；error/limit/no_llm/skip/unknown 也参与分母。"""
        if not self.strict_available:
            return None
        return self.strict_same / self.union if self.union else None

    @property
    def strict_common_agreement(self) -> float | None:
        """严格状态：相同 / 可比较共同项。"""
        if not self.strict_available or not self.strict_comparable:
            return None
        return self.strict_same / self.strict_comparable

    @property
    def effective_agreement(self) -> float | None:
        """有效判定：两侧都为严格 true/false 的共同项内，状态相同的比例。"""
        return self.same_effective / self.common_effective if self.common_effective else None

    @property
    def left_effective_coverage(self) -> float | None:
        return self.left_effective / self.left_total if self.left_total else None

    @property
    def right_effective_coverage(self) -> float | None:
        return self.right_effective / self.right_total if self.right_total else None

    @property
    def sentence_agreement(self) -> float | None:
        if not self.sentence_available:
            return None
        return self.sentence_same / self.sentence_union if self.sentence_union else None

    @property
    def eligibility_overlap(self) -> float | None:
        if not self.sentence_available:
            return None
        return self.eligible_both / self.eligible_union if self.eligible_union else None

    def _by_locative(self) -> list[dict[str, Any]]:
        stats: dict[str, Counter[str]] = {}
        for key in self.common_keys:
            left = self.left_by_key[key]
            right = self.right_by_key[key]
            item = stats.setdefault(left.locative, Counter())
            item["common"] += 1
            if left.verdict == right.verdict:
                item["same"] += 1
                item["raw_same"] += 1
            else:
                item["different"] += 1
                item["raw_different"] += 1
            if left.verdict is True and right.verdict is False:
                item["tf"] += 1
            elif left.verdict is False and right.verdict is True:
                item["ft"] += 1
            if left.verdict is None and right.verdict is None:
                item["uu"] += 1
            elif left.verdict is None or right.verdict is None:
                item["udiff"] += 1
            if left.strict_state and right.strict_state:
                item["strict_common"] += 1
                if left.strict_state == right.strict_state:
                    item["strict_same"] += 1
                else:
                    item["strict_different"] += 1
            if left.strict_state == "skip":
                item["left_skip"] += 1
            elif left.strict_state == "unknown":
                item["left_unknown"] += 1
            if right.strict_state == "skip":
                item["right_skip"] += 1
            elif right.strict_state == "unknown":
                item["right_unknown"] += 1
            if left.effective and right.effective:
                item["effective_common"] += 1
                if left.strict_state == right.strict_state:
                    item["effective_same"] += 1
        for key in self.only_left_keys:
            item = stats.setdefault(self.left_by_key[key].locative, Counter())
            item["only_left"] += 1
        for key in self.only_right_keys:
            item = stats.setdefault(self.right_by_key[key].locative, Counter())
            item["only_right"] += 1
        rows = []
        for locative, counter in stats.items():
            rows.append({"locative": locative, **counter})
        rows.sort(key=lambda item: (-item.get("common", 0), item["locative"]))
        return rows

    def difference_examples(self, limit: int) -> list[tuple[VerdictRow, VerdictRow]]:
        if limit <= 0:
            return []
        examples = []
        for key in self.common_keys:
            left = self.left_by_key[key]
            right = self.right_by_key[key]
            if left.verdict != right.verdict:
                examples.append((left, right))
                if len(examples) >= limit:
                    break
        return examples

    def only_examples(
        self, limit: int
    ) -> tuple[list[VerdictRow], list[VerdictRow]]:
        if limit <= 0:
            return [], []
        return (
            [self.left_by_key[key] for key in self.only_left_keys[:limit]],
            [self.right_by_key[key] for key in self.only_right_keys[:limit]],
        )


@dataclass
class LoadedFile:
    """一次运行中已加载的输入文件。"""

    index: int
    path: Path
    fmt: str
    label: str
    rows: list[VerdictRow]
    strict_available: bool = False
    sentences: dict[tuple[str, str, int], SentenceRecord] | None = None
    stats: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        self.strict_counts: Counter[str] = Counter(
            row.strict_state for row in self.rows if row.strict_state
        )
        self.sentence_status_counts: Counter[str] = Counter(
            value.status for value in (self.sentences or {}).values()
        )
        self.sentence_eligible_count = sum(
            1 for value in (self.sentences or {}).values() if value.eligible
        )

    @property
    def total(self) -> int:
        return len(self.rows)

    @property
    def true_count(self) -> int:
        return sum(1 for row in self.rows if row.verdict is True)

    @property
    def false_count(self) -> int:
        return sum(1 for row in self.rows if row.verdict is False)

    @property
    def unknown_count(self) -> int:
        return self.total - self.true_count - self.false_count

    @property
    def effective_count(self) -> int:
        return sum(row.effective for row in self.rows)

    @property
    def complete_count(self) -> int:
        return sum(row.complete for row in self.rows)

    @property
    def roles_complete_count(self) -> int:
        """三项角色文本齐全的判定数（旧口径）。"""
        return sum(row.roles_complete_value for row in self.rows)

    @property
    def required_complete_count(self) -> int:
        """满足显式/推导 requirements 的判定数。"""
        return sum(row.required_satisfied is True for row in self.rows)

    @property
    def required_incomplete_count(self) -> int:
        return sum(row.required_satisfied is False for row in self.rows)

    @property
    def required_unknown_count(self) -> int:
        return sum(row.required_satisfied is None for row in self.rows)

    @property
    def duplicate_groups(self) -> int:
        return sum(
            1 for count in Counter(row.base for row in self.rows).values() if count > 1
        )

    def strict_count(self, state: str) -> int:
        return self.strict_counts.get(state, 0)

    @property
    def sentence_total(self) -> int:
        return len(self.sentences) if self.sentences is not None else 0


@dataclass
class PairSummary:
    """一对比较的轻量汇总；不持有 Comparison，避免 N 文件时累积 O(N^2) 内存。"""

    left: LoadedFile
    right: LoadedFile
    csv_name: str
    common: int
    union: int
    same: int
    different: int
    only_left: int
    only_right: int
    triple_changed: int
    duplicate_unequal_both: int
    order_ambiguous_groups: int
    order_ambiguous_common: int
    same_min_total: int
    same_max_total: int
    strict_available: bool
    strict_same: int
    strict_different: int
    strict_comparable: int
    strict_transitions: dict[tuple[str, str], int]
    common_effective: int
    same_effective: int
    sentence_available: bool
    sentence_common: int
    sentence_union: int
    sentence_same: int
    eligible_both: int
    eligible_union: int
    eligible_left_only: int
    eligible_right_only: int

    @property
    def agreement(self) -> float | None:
        return self.same / self.union if self.union else None

    @property
    def agreement_text(self) -> str:
        """原始 extractable 一致率（兼容旧报告的名字）。"""
        return _ratio_text(self.same, self.union)

    @property
    def strict_agreement(self) -> float | None:
        if not self.strict_available:
            return None
        return self.strict_same / self.union if self.union else None

    @property
    def strict_agreement_text(self) -> str:
        if not self.strict_available:
            return "N/A（缺列，请重新导出）"
        return _ratio_text(self.strict_same, self.union)

    @property
    def effective_agreement(self) -> float | None:
        if not self.common_effective:
            return None
        return self.same_effective / self.common_effective

    @property
    def effective_agreement_text(self) -> str:
        if not self.strict_available:
            return "N/A（缺列，请重新导出）"
        if not self.common_effective:
            return "N/A (0/0)"
        return f"{self.effective_agreement * 100:.2f}% ({self.same_effective}/{self.common_effective})"

    @property
    def sentence_agreement(self) -> float | None:
        if not self.sentence_available or not self.sentence_union:
            return None
        return self.sentence_same / self.sentence_union

    @property
    def sentence_agreement_text(self) -> str:
        if not self.sentence_available:
            return "N/A（需 JSONL）"
        return _ratio_text(self.sentence_same, self.sentence_union)

    @property
    def eligibility_overlap(self) -> float | None:
        if not self.sentence_available or not self.eligible_union:
            return None
        return self.eligible_both / self.eligible_union

    @property
    def eligibility_overlap_text(self) -> str:
        if not self.sentence_available:
            return "N/A（需 JSONL）"
        return _ratio_text(self.eligible_both, self.eligible_union)


def pair_summary_from_comparison(
    left: LoadedFile, right: LoadedFile, csv_name: str, comparison: Comparison
) -> PairSummary:
    return PairSummary(
        left=left,
        right=right,
        csv_name=csv_name,
        common=comparison.common,
        union=comparison.union,
        same=comparison.same,
        different=comparison.different,
        only_left=comparison.only_left,
        only_right=comparison.only_right,
        triple_changed=comparison.triple_changed,
        duplicate_unequal_both=comparison.duplicate_unequal_both,
        order_ambiguous_groups=comparison.order_ambiguous_groups,
        order_ambiguous_common=comparison.order_ambiguous_common,
        same_min_total=comparison.same_min_total,
        same_max_total=comparison.same_max_total,
        strict_available=comparison.strict_available,
        strict_same=comparison.strict_same,
        strict_different=comparison.strict_different,
        strict_comparable=comparison.strict_comparable,
        strict_transitions=dict(comparison.strict_matrix),
        common_effective=comparison.common_effective,
        same_effective=comparison.same_effective,
        sentence_available=comparison.sentence_available,
        sentence_common=comparison.sentence_common,
        sentence_union=comparison.sentence_union,
        sentence_same=comparison.sentence_same,
        eligible_both=comparison.eligible_both,
        eligible_union=comparison.eligible_union,
        eligible_left_only=comparison.eligible_left_only,
        eligible_right_only=comparison.eligible_right_only,
    )
