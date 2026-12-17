# encoding: utf8

"""行/v3 候选的筛选执行与结果落盘：补判、汇总、裁剪与统计分桶。

筛选器实例持有统计与模型状态；本模块只负责把逐词判定写回记录、重算行级状态，
并在 true 时按不可提取位置裁剪 match_tree 与前序 grounding 块。
"""

from collections.abc import Callable
from typing import Any

from extract.records import (
    extractable_reason,
    grammar_semantic_value,
    normalize_screening_reasons,
)

from extract.llm_screen.screening_contract import (
    SCREENING_ERROR,
    SCREENING_FALSE,
    SCREENING_LIMIT,
    SCREENING_NO_LLM,
    SCREENING_SKIP,
    SCREENING_TRUE,
    _prune_tree,
    _sentence_text,
    _status_from_verdicts,
    _target_nodes,
    annotate_no_llm,
    verdict_passes,
    verdict_status,
)


class ScreeningRecordsMixin:
    """单条筛选器的记录级筛选、补判与统计分桶。"""

    def _note_record_status(self, status: str) -> None:
        key = {
            SCREENING_TRUE: "true_records",
            SCREENING_FALSE: "false_records",
            SCREENING_ERROR: "error_records",
            SCREENING_LIMIT: "limit_records",
            SCREENING_NO_LLM: "no_llm_records",
            SCREENING_SKIP: "skip_records",
        }.get(status)
        if key:
            with self._stats_lock:
                self._stats[key] += 1

    def note_candidate_row(self, statuses: list[str]) -> None:
        """记录一条 v3 记录按候选筛选后的计数（每条记录调用一次）。

        候选级与句级分开：``extractable/not_extractable`` 按候选累加；
        ``true_records`` 等六个句级分桶按整句汇总状态只加一次。分桶优先级复用
        ``records.SUMMARY_PRIORITY``，且六个分桶之和恒等于 ``records``：
        skip（候选全部未送筛）单独成桶，不伪装成 pass/fail。
        """
        from extract import records as record_schema

        keys = {
            SCREENING_TRUE: "true_records",
            SCREENING_FALSE: "false_records",
            SCREENING_ERROR: "error_records",
            SCREENING_LIMIT: "limit_records",
            SCREENING_NO_LLM: "no_llm_records",
            SCREENING_SKIP: "skip_records",
        }
        summary = next(
            (status for status in record_schema.SUMMARY_PRIORITY if status in statuses),
            SCREENING_SKIP,
        )
        key = keys[{"pass": SCREENING_TRUE, "fail": SCREENING_FALSE}.get(summary, summary)]
        with self._stats_lock:
            self._stats["records"] += 1
            self._stats["targets"] += len(statuses)
            self._stats["extractable"] += statuses.count("pass")
            self._stats["not_extractable"] += statuses.count("fail")
            self._stats[key] += 1

    def screen_items(self, items: list[dict]) -> list[dict]:
        """筛选已明确定位的句子/词/三元组，替换阶段也复用同一批处理、缓存与预算。

        不再按原始词表找目标：规则允许换入词表之外的词形，但仍需检查该替换词。
        """
        if not items:
            return []
        if not self.enabled:
            return [
                {"index": item["target"].get("index"), "word": item["target"].get("word"),
                 "extractable": None, "grammar_semantic": None,
                 "source": "no_llm", "extractable_reason": self.disabled_reason}
                for item in items
            ]
        tasks = [
            (i, item["sentence"], item["target"], item.get("tree") or [],
             item.get("filter_methods") or [], item.get("grounding"))
            for i, item in enumerate(items)
        ]
        return [
            {"index": item["target"].get("index"), "word": item["target"].get("word"), **result}
            for item, result in zip(items, self._resolve_tasks(tasks), strict=False)
        ]

    def _finalize_record(self, row: dict, verdicts: list[dict]) -> str:
        """按逐词结果重算一条记录的行级状态，并在 true 时裁掉 false 节点。

        ``screen_rows`` 与 ``rescreen_rows`` 共用这一处，避免补判入口和主流程对
        source/status/extractable 的口径分叉。
        """
        true_indices = {v["index"] for v in verdicts if verdict_passes(v)}
        false_indices = {v["index"] for v in verdicts if verdict_status(v) == SCREENING_FALSE}
        # 判不出来（调用失败）保留落盘、不进入判定；裁剪 false 父节点时要把它当作要保留的
        # 后代，不能因为父节点被删就把它一起带走。
        unknown_indices = {v["index"] for v in verdicts if verdict_status(v) not in (SCREENING_TRUE, SCREENING_FALSE)}
        sources = {v.get("source") for v in verdicts}
        if sources == {"llm"}:
            source = "llm"
        elif "llm" in sources:
            source = "mixed"
        else:
            source = next(iter(sources), "error")
        aggregate = True if true_indices else False if false_indices and len(false_indices) == len(verdicts) else None
        status = _status_from_verdicts(verdicts, aggregate)
        row["screening"] = {
            "kind": self.kind,
            "source": source,
            "status": status,
            "extractable": aggregate if status in (SCREENING_TRUE, SCREENING_FALSE) else None,
            "verdicts": verdicts,
        }
        # 只有可判定为 true 的记录才需要裁掉其中被判 false 的词；false/error/limit
        # 整条已不会进入判定工作流，保留原始 match_tree 便于复核。
        if status == SCREENING_TRUE and false_indices:
            row["match_tree"] = _prune_tree(
                row.get("match_tree") or [], false_indices, true_indices | unknown_indices
            )
            try:
                from extract.role_extract import (
                    direction_grounding,
                    localization_grounding,
                )

                # 两类语料各有一个前序整理块；不存在的块会被模块内的形状检查直接跳过。
                localization_grounding.prune_candidates(
                    row, false_indices, true_indices | unknown_indices
                )
                direction_grounding.prune_candidates(
                    row, false_indices, true_indices | unknown_indices
                )
            except Exception as exc:  # noqa: BLE001 —— 整理块缺失/形状异常不影响筛选主流程，
                # 但不能静默：树已按 false 裁过、grounding 没裁会留下两边不一致的证据。
                # 记到该条 screening 块里，事后可查，且不打断整批筛选。
                row["screening"]["prune_error"] = repr(exc)
        self._note_record_status(status)
        return status

    def screen_rows(self, rows: list[dict]) -> list[dict]:
        """对一批命中记录逐词筛选，返回**与输入等长**的记录（false 也保留）

        提示语为空/未启用时给每条补 no_llm 标注后原样返回；启用时每条记录新增
        ``screening.status``（true/false/error/limit/no_llm），供落盘与判定工作流准入。
        """
        if not rows:
            return rows
        if not self.enabled:
            with self._stats_lock:
                self._stats["records"] += len(rows)
            annotate_no_llm(rows, kind=self.kind, reason=self._disabled_reason or None)
            for _ in rows:
                self._note_record_status(SCREENING_NO_LLM)
            return rows
        with self._stats_lock:
            self._stats["records"] += len(rows)

        tasks: list[tuple[int, str, dict, Any, list[str], Any]] = []
        for row_index, row in enumerate(rows):
            sentence = _sentence_text(row)
            tree = row.get("match_tree") or []
            methods = list(row.get("filter_methods") or [])
            # v3 投影统一使用通用 grounding 块；历史记录兼容两种旧块键。
            grounding = (
                row.get("grounding")
                or row.get("direction_grounding")
                or row.get("localization_grounding")
            )
            targets = _target_nodes(row, self._vocab)
            if not targets:
                reason = (
                    f"{self._vocab_error}，未送 LLM"
                    if self._vocab_error and not self._vocab
                    else "前序步骤没有提取到属于本词表的目标词，未送 LLM"
                )
                row["screening"] = {
                    "kind": self.kind,
                    "source": "no_target",
                    "status": SCREENING_ERROR,
                    "extractable": None,
                    "verdicts": [],
                    "extractable_reason": reason,
                }
                self._note_record_status(SCREENING_ERROR)
                continue
            for target in targets:
                tasks.append((row_index, sentence, target, tree, methods, grounding))

        with self._stats_lock:
            self._stats["targets"] += len(tasks)

        results = self._resolve_tasks(tasks)
        by_row: dict[int, list[dict]] = {}
        for task, result in zip(tasks, results, strict=False):
            row_index, _, target, _, _, _ = task
            verdict = {
                "index": target.get("index"),
                "word": target.get("word"),
                **result,
            }
            by_row.setdefault(row_index, []).append(verdict)
            with self._stats_lock:
                if verdict_passes(verdict):
                    self._stats["extractable"] += 1
                elif verdict_status(verdict) == SCREENING_FALSE:
                    self._stats["not_extractable"] += 1

        kept: list[dict] = []
        for row_index, row in enumerate(rows):
            verdicts = by_row.get(row_index)
            if not verdicts:
                # 没有目标词（或这一行没进任务）：保留，避免因取词失败丢语料
                kept.append(row)
                continue
            self._finalize_record(row, verdicts)
            kept.append(row)
        return kept

    def rescreen_rows(
        self,
        rows: list[dict],
        retry_verdict: Callable[[dict], bool],
    ) -> tuple[list[dict], dict[str, int]]:
        """只重判 ``retry_verdict`` 选中的已有 verdict，并重算整行状态。

        与 ``screen_rows`` 的区别：
        - 目标不是从 match_tree 重新推导全部目标词，而是**逐条复用原 verdict 的
          index/word**；因此 mixed 记录里已经成功的 llm verdict 不会被重跑；
        - 同行未选中的 verdict 只统一筛选理由键，保留原判定；
        - 只对真正重判过的行调用 ``_finalize_record``，其余行不动。

        该入口只供显式补判程序使用；筛选器未启用时直接报错，避免把未判记录
        静默降级成 no_llm。
        """
        if not self.enabled:
            raise RuntimeError(f"筛选器未启用，不能补判：{self.disabled_reason or '未知原因'}")
        if not rows:
            return rows, {
                "rows_rescreened": 0,
                "verdicts_retried": 0,
                "verdicts_updated": 0,
                "unmappable_verdicts": 0,
            }

        with self._stats_lock:
            self._stats["records"] += len(rows)

        tasks: list[tuple[int, str, dict, Any, list[str], Any]] = []
        slots: list[tuple[int, int]] = []
        retried_rows: set[int] = set()
        unmappable = 0
        for row_index, row in enumerate(rows):
            block = row.get("screening")
            if not isinstance(block, dict):
                continue
            verdicts = block.get("verdicts")
            if not isinstance(verdicts, list):
                continue
            sentence = _sentence_text(row)
            tree = row.get("match_tree") or []
            methods = list(row.get("filter_methods") or [])
            grounding = (
                row.get("grounding")
                or row.get("direction_grounding")
                or row.get("localization_grounding")
            )
            for verdict_index, verdict in enumerate(verdicts):
                if not isinstance(verdict, dict) or not retry_verdict(verdict):
                    continue
                index = verdict.get("index")
                word = verdict.get("word")
                if (
                    not isinstance(index, int)
                    or isinstance(index, bool)
                    or not isinstance(word, str)
                    or not word
                ):
                    unmappable += 1
                    continue
                tasks.append(
                    (
                        len(tasks),
                        sentence,
                        {"index": index, "word": word},
                        tree,
                        methods,
                        grounding,
                    )
                )
                slots.append((row_index, verdict_index))
                retried_rows.add(row_index)

        with self._stats_lock:
            self._stats["targets"] += len(tasks)

        results = self._resolve_tasks(tasks)
        updated = 0
        for row_index in retried_rows:
            row = rows[row_index]
            row["screening"] = normalize_screening_reasons(row["screening"])
        for (row_index, verdict_index), result in zip(slots, results, strict=False):
            verdicts = rows[row_index]["screening"]["verdicts"]
            old = verdicts[verdict_index]
            history = old.get("retry_history")
            if not isinstance(history, list):
                history = []
            if result.get("source") == "llm":
                new_verdict = {
                    "index": old.get("index"),
                    "word": old.get("word"),
                    **result,
                }
                if history:
                    new_verdict["retry_history"] = history
                verdicts[verdict_index] = new_verdict
                updated += 1
            else:
                # 重试再次失败时保留原来的目标错误 verdict，不把原错误身份
                # 覆盖成 timeout/5xx，否则下一次补判就再也选不到这条记录。
                history.append(
                    {
                        "source": result.get("source"),
                        "extractable_reason": extractable_reason(result),
                        "extractable": result.get("extractable"),
                        "grammar_semantic": grammar_semantic_value(result),
                    }
                )
                old["retry_history"] = history
                new_verdict = old
            with self._stats_lock:
                if verdict_passes(new_verdict):
                    self._stats["extractable"] += 1
                elif verdict_status(new_verdict) == SCREENING_FALSE:
                    self._stats["not_extractable"] += 1

        for row_index in sorted(retried_rows):
            self._finalize_record(
                rows[row_index], rows[row_index]["screening"]["verdicts"]
            )

        return rows, {
            "rows_rescreened": len(retried_rows),
            "verdicts_retried": len(tasks),
            "verdicts_updated": updated,
            "unmappable_verdicts": unmappable,
        }
