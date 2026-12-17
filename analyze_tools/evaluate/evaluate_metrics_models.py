#!/usr/bin/env python3
# encoding: utf8
"""evaluate details 指标汇总的数据模型与展示格式化辅助。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

if __package__:
    from . import _details as details_mod
else:
    import _details as details_mod  # type: ignore

@dataclass
class CountStats:
    """一组可评分样本的计数与正确率。"""

    total: int = 0
    success: int = 0
    failed: int = 0
    correct: int = 0

    @property
    def wrong(self) -> int:
        return self.success - self.correct

    @property
    def accuracy(self) -> float | None:
        return self.correct / self.total if self.total else None

    @property
    def accuracy_on_success(self) -> float | None:
        return self.correct / self.success if self.success else None

    @property
    def coverage(self) -> float | None:
        return self.success / self.total if self.total else None

    def add(self, reference: str, prediction: str | None) -> None:
        self.total += 1
        if prediction is None:
            self.failed += 1
            return
        self.success += 1
        if prediction == reference:
            self.correct += 1

    def merge(self, other: "CountStats") -> None:
        self.total += other.total
        self.success += other.success
        self.failed += other.failed
        self.correct += other.correct


@dataclass
class PairStats:
    """一个有向替换词对在单次运行里的计数。

    ``overall`` 合并全部参考标签；``by_label`` 按参考标签 ``same`` /
    ``different`` 拆分，便于看同一词对在不同参考情况下的表现。
    """

    word: str
    replacement: str
    overall: CountStats = field(default_factory=CountStats)
    by_label: dict[str, CountStats] = field(default_factory=dict)

    def add(self, reference: str, prediction: str | None) -> None:
        self.overall.add(reference, prediction)
        self.by_label.setdefault(reference, CountStats()).add(reference, prediction)

    @property
    def total(self) -> int:
        return self.overall.total

    @property
    def success(self) -> int:
        return self.overall.success

    @property
    def failed(self) -> int:
        return self.overall.failed

    @property
    def correct(self) -> int:
        return self.overall.correct

    @property
    def wrong(self) -> int:
        return self.overall.wrong

    @property
    def accuracy(self) -> float | None:
        return self.overall.accuracy

    @property
    def accuracy_on_success(self) -> float | None:
        return self.overall.accuracy_on_success

    @property
    def coverage(self) -> float | None:
        return self.overall.coverage


@dataclass
class RunStats:
    """一份 evaluate details 的统计结果。"""

    index: int
    path: Path
    label: str
    model: str
    display_name: str
    details: details_mod.LoadedDetails
    metrics: dict[str, Any]
    scorable: int
    unscorable: int
    no_pair_a: int = 0
    no_pair_b: int = 0
    no_pair_both: int = 0
    pairs: dict[tuple[str, str], PairStats] = field(default_factory=dict)
    report_metrics: dict[str, Any] | None = None
    report_warning: str = ""

    @property
    def total_records(self) -> int:
        return len(self.details.rows)

    @property
    def pair_count(self) -> int:
        return len(self.pairs)

    @property
    def pair_total(self) -> int:
        return sum(item.total for item in self.pairs.values())

    @property
    def pair_success(self) -> int:
        return sum(item.success for item in self.pairs.values())

    @property
    def pair_failed(self) -> int:
        return sum(item.failed for item in self.pairs.values())

    @property
    def pair_correct(self) -> int:
        return sum(item.correct for item in self.pairs.values())

    @property
    def pair_wrong(self) -> int:
        return self.pair_success - self.pair_correct

    @property
    def pair_accuracy(self) -> float | None:
        return self.pair_correct / self.pair_total if self.pair_total else None

    @property
    def pair_accuracy_on_success(self) -> float | None:
        return self.pair_correct / self.pair_success if self.pair_success else None

    @property
    def pair_coverage(self) -> float | None:
        return self.pair_success / self.pair_total if self.pair_total else None

    @property
    def pair_macro_accuracy(self) -> float | None:
        values = [
            item.accuracy
            for item in self.pairs.values()
            if item.accuracy is not None
        ]
        return sum(values) / len(values) if values else None

    @property
    def no_pair(self) -> int:
        return self.no_pair_a + self.no_pair_b + self.no_pair_both

    @property
    def wrong(self) -> int:
        return self.metrics["success"] - self.metrics["correct"]
def _route_text(details: details_mod.LoadedDetails) -> str:
    return details.route_text


def _rate_text(value: float | None) -> str:
    return "N/A" if value is None else f"{value * 100:.2f}%"


def _metric_text(value: float | None, numerator: int, denominator: int) -> str:
    if value is None:
        return "N/A (0/0)"
    return f"{value * 100:.2f}% ({numerator}/{denominator})"


def _raw_rate(value: float | None) -> str:
    return "" if value is None else f"{value:.6f}"


def _pct(value: float | None) -> str:
    return "" if value is None else f"{value * 100:.2f}%"
