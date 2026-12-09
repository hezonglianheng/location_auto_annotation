# encoding: utf8
"""输入记录额度：只读取 JSONL 的前 X 条记录。

记录按 JSONL 行计，多个输入文件共用同一个额度；0 或负数表示不限制。
"""

from __future__ import annotations

from typing import Iterable, Iterator, TypeVar

T = TypeVar("T")


class RecordBudget:
    """跨多个输入文件共享的记录额度。

    ``limit <= 0`` 表示不限制。调用方每读取一条记录前调用 :meth:`take`；
    额度耗尽后应在读取下一条之前停止，避免多解析一条记录（例如坏行）。
    """

    def __init__(self, limit: int | None = None):
        value = int(limit or 0)
        self._remaining: int | None = value if value > 0 else None

    @property
    def exhausted(self) -> bool:
        return self._remaining is not None and self._remaining <= 0

    def take(self) -> bool:
        if self._remaining is None:
            return True
        if self._remaining <= 0:
            return False
        self._remaining -= 1
        return True


def iter_with_budget(records: Iterable[T], budget: RecordBudget) -> Iterator[T]:
    """按额度产出记录；额度耗尽时不再从上游读取下一条。"""
    iterator = iter(records)
    while not budget.exhausted:
        try:
            record = next(iterator)
        except StopIteration:
            return
        if not budget.take():
            return
        yield record
