# encoding: utf8

"""筛选推理运行时：模型调用、缓存、发送预算与并发组批。

这里保存进程内唯一的进度输出锁；多套规则共享同一个预算对象（由调用方注入），
缓存与统计锁挂在筛选器实例上。提示语为空时不导入 langchain，也不发请求。
"""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from utils.agent import sync_cache
from utils.settings import config

from extract.llm_screen import screening_metrics
from extract.llm_screen.screening_contract import BatchExtractionVerdict

_PROGRESS_LOCK = threading.Lock()
"""LLM 批次进度行的输出锁：多套规则、多个筛选线程同时完成批次时，保证整行不交错。

计时/计数仍在各线程内完成；锁只覆盖“累加完成数 + 打印这一行”这一小段，
不包住模型调用，因此不会把并发筛选串行化。
"""


class ScreeningRuntimeMixin:
    """单条筛选器的请求执行、缓存与并发调度。"""

    def _invoke(self, content: str):
        from utils.agent import agents as agent_factory
        agent = self._model()
        attempt_usages: list[dict[str, int]] = []

        def invoke_once():
            result = agent.invoke({"messages": [{"role": "user", "content": content}]})
            # 在检查 structured_response 之前先记账：结构非法但模型确实产出了 token，
            # 这些 token 也必须计入输出吞吐。threading.local 避免并发批之间互相覆盖。
            # 指标提取是附属逻辑，形状异常时不能把一次有效响应判成失败。
            try:
                usage = screening_metrics.usage_from_result(result)
            except Exception:  # noqa: BLE001 —— usage 字段形状不合法时按 missing 处理
                usage = None
            if usage:
                attempt_usages.append(usage)
            return result

        try:
            result = agent_factory.call_with_retry(
                invoke_once,
                policy=self._retry_policy,
            )
        finally:
            # 重试时每次尝试都可能消耗 token；合并所有已返回尝试的 usage，而不是
            # 只保留最后一次。若最后一次在返回前抛错，这里仍会保留此前尝试的用量。
            self._usage_local.last_usage = screening_metrics.merge_usage(*attempt_usages)
        verdict = result.get("structured_response")
        if verdict is None:
            raise RuntimeError("模型没有返回结构化筛选结果（structured_response 为空）")
        return verdict

    def _record_request_locked(self, elapsed_s: float, usage: dict[str, int] | None, *, failed: bool) -> None:
        """记录一次逻辑请求的延迟与 token；调用方必须持有 _stats_lock。"""
        self._latencies.add(elapsed_s)
        if failed:
            self._stats["failed_requests"] += 1
        if usage is None:
            self._stats["usage_missing_requests"] += 1
            self._stats["output_usage_missing_requests"] += 1
            return
        self._stats["usage_reported_requests"] += 1
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            value = usage.get(key)
            if value is not None:
                self._stats[key] += int(value)
        if usage.get("completion_tokens") is None:
            self._stats["output_usage_missing_requests"] += 1
        else:
            self._stats["output_usage_reported_requests"] += 1

    def _ask_batch(self, tasks: list[tuple[int, str, dict, Any, list[str], Any]]) -> list[dict]:
        """发一次批量请求，按 item_id 映射回每条任务；缺项/重复/越界按 error 记

        同时记录本次逻辑请求的 elapsed_s 和 token usage。计时范围包含重试、退避和
        结构化结果解析；失败请求也进入延迟分布。
        """
        started = time.perf_counter()
        self._usage_local.last_usage = None
        try:
            verdict: BatchExtractionVerdict = self._invoke(self._content_batch(tasks))
            items = list(verdict.results)
        except Exception as exc:  # noqa: BLE001 —— 整批失败不带走语料，逐条保留落盘、不进入判定
            elapsed = time.perf_counter() - started
            usage = getattr(self._usage_local, "last_usage", None)
            with self._stats_lock:
                self._stats["failed"] += len(tasks)
                self._stats["error_items"] += len(tasks)
                self._record_request_locked(elapsed, usage, failed=True)
            return [
                {
                    "extractable": None,
                    # 异常文本可能被 SDK 带着请求头/密钥回显；这批结果会直接写进语料，
                    # 所以先脱敏再截断（运行期解析过的密钥由 sync_cache 兜底替换）。
                    "extractable_reason": f"调用失败：{sync_cache.redact_text(repr(exc))}",
                    "source": "error",
                }
                for _ in tasks
            ]

        usage = getattr(self._usage_local, "last_usage", None)
        by_id: dict[int, dict] = {}
        invalid = 0
        for item in items:
            item_id = item.item_id
            if not isinstance(item_id, int) or isinstance(item_id, bool) or not 0 <= item_id < len(tasks) or item_id in by_id:
                invalid += 1
                continue
            by_id[item_id] = {
                "extractable": bool(item.extractable),
                "grammar_semantic": item.grammar_semantic,
                "extractable_reason": item.extractable_reason,
                "grammar_semantic_reason": item.grammar_semantic_reason,
                "source": "llm",
            }
            if item.grammar_semantic is None:
                by_id[item_id]["source"] = "error"
                by_id[item_id]["extractable_reason"] = "模型未给出句法语义判定；" + item.extractable_reason

        missing = [item_id for item_id in range(len(tasks)) if item_id not in by_id]
        # 延迟包含响应解析与 item_id 校验；失败/非法批也进入分布。
        elapsed = time.perf_counter() - started
        if invalid or missing:
            # 重复/越界/缺项都说明这份批量响应不可信：整批转 error、保留落盘、不进入判定，
            # 不能拿“第一个重复 id”的结果去丢弃语料，也不能把可疑结果写进缓存。
            with self._stats_lock:
                self._stats["invalid_items"] += invalid + len(missing)
                self._stats["invalid_batches"] += 1
                self._stats["error_items"] += len(tasks)
                # 非法批不重复计入 failed_requests：request_failure_rate 会把
                # failed_requests 与 invalid_batches 相加，两者口径分开。
                self._record_request_locked(elapsed, usage, failed=False)
            detail = []
            if invalid:
                detail.append(f"重复/越界 item_id {invalid} 条")
            if missing:
                detail.append(f"缺少 item_id {missing}")
            reason = "批量响应不完整（" + "；".join(detail) + "），整批保留落盘、不进入判定"
            return [{"extractable": None, "extractable_reason": reason, "source": "error"} for _ in tasks]

        incomplete = sum(1 for value in by_id.values() if value.get("source") == "error")
        with self._stats_lock:
            if incomplete:
                self._stats["error_items"] += incomplete
            self._record_request_locked(elapsed, usage, failed=False)
        return [by_id[item_id] for item_id in range(len(tasks))]

    def _cache_get(self, key: str) -> dict | None:
        with self._cache_lock:
            hit = self._cache.get(key)
        return dict(hit) if hit is not None else None

    def _cache_put(self, key: str, result: dict) -> None:
        if result.get("source") != "llm":
            return
        limit = max(1, int(config.SCREEN_CACHE_MAX))
        with self._cache_lock:
            if len(self._cache) >= limit:
                self._cache.pop(next(iter(self._cache)))
            self._cache[key] = dict(result)

    def _resolve_tasks(self, tasks: list[tuple[int, str, dict, Any, list[str], Any]]) -> list[dict]:
        """查缓存 → 预占发送额度 → 组批并发请求 → 按任务顺序还原结果

        额度在**请求发出前**按批占用，且多套规则共用一份（见 ScreenItemBudget），
        因此并发时也不会超过 config.SCREEN_MAX_ITEMS。
        """
        if not tasks:
            return []
        with self._schedule_lock:
            keys = [self._task_key(task) for task in tasks]
            first_task: dict[str, tuple[int, str, dict, Any, list[str], Any]] = {}
            pending: list[str] = []
            resolved: dict[str, dict] = {}
            for key, task in zip(keys, tasks, strict=False):
                if key in first_task:
                    continue
                first_task[key] = task
                hit = self._cache_get(key)
                if hit is not None:
                    resolved[key] = hit
                else:
                    pending.append(key)

            cache_hits = sum(1 for key in keys if key in resolved)
            if cache_hits:
                with self._stats_lock:
                    self._stats["cache_hits"] += cache_hits

            allowed_count = self.budget.reserve(len(pending))
            allowed = pending[:allowed_count]
            skipped = pending[allowed_count:]
            if allowed:
                with self._stats_lock:
                    self._stats["items_sent"] += len(allowed)
            if skipped:
                with self._stats_lock:
                    self._stats["limit_skipped"] += len(skipped)
                if not self._limit_warned:
                    self._limit_warned = True
                    print(
                        f"[LLM 筛选] {self.family}：累计发送已达上限 "
                        f"{self.budget.max_items} 条，后续语料不再送 LLM，保留落盘、不进入判定"
                    )

            batches = [allowed[start : start + self.batch_size] for start in range(0, len(allowed), self.batch_size)]
            if self.adaptive_batching and 0 < len(batches) < self.workers:
                # 一轮请求不足时，固定组批会让部分线程空闲，等待少数长请求。
                # 仅在此时均匀拆成一轮非空请求；充足请求保留原分组，避免放大请求开销。
                # allowed 已完成去重/缓存/额度处理，分组不改变发送条数与任务顺序。
                batch_count = min(self.workers, len(allowed))
                size, extra = divmod(len(allowed), batch_count)
                batches = []
                start = 0
                for index in range(batch_count):
                    end = start + size + (index < extra)
                    batches.append(allowed[start:end])
                    start = end
            if batches:
                if self._wall_started is None:
                    self._wall_started = time.perf_counter()
                # 新一轮请求开始后，上一次的结束时间不再代表当前墙钟；清空后
                # 实时 stats() 会用 now 作为终点，避免 requests/s 被算高。
                self._wall_finished = None
                with self._stats_lock:
                    self._stats["requests"] += len(batches)
                    self._stats["batches"] += len(batches)
                batch_inputs = [[first_task[key] for key in batch_keys] for batch_keys in batches]
                total_batches = len(batch_inputs)
                total_items = sum(len(batch) for batch in batch_inputs)
                progress = {"done_batches": 0, "done_items": 0}

                def ask_with_progress(batch_tasks: list[tuple[int, str, dict, Any, list[str], Any]]) -> list[dict]:
                    """跑完一批后打印进度，再原样返回结果

                    进度行只读计数、不改 verdict/缓存/预算；即使 stdout 被关闭、管道断开，
                    或日志流由自定义对象接管后抛出普通异常，也吞掉输出异常，避免日志故障
                    反过来中断筛选。线程池的 map 按输入顺序返回结果，但本包装函数在工作
                    线程里完成一批就打印一批，因此慢批次不会拖住其他已完成批次的可见性。
                    """
                    results = self._ask_batch(batch_tasks)
                    with _PROGRESS_LOCK:
                        progress["done_batches"] += 1
                        progress["done_items"] += len(batch_tasks)
                        with self._stats_lock:
                            items_sent = self._stats["items_sent"]
                            cache_hits_total = self._stats["cache_hits"]
                        try:
                            print(
                                f"[LLM 筛选] {self.family}：批次完成 "
                                f"{progress['done_batches']}/{total_batches}，"
                                f"本轮完成 {progress['done_items']}/{total_items} 条，"
                                f"累计送判（已预占） {items_sent} 条，"
                                f"累计缓存命中 {cache_hits_total} 条",
                                flush=True,
                            )
                        except Exception:  # noqa: BLE001 —— 进度输出是附属产物，不能反过来
                            # 影响筛选结果：管道断开、stdout 已关闭、或被日志适配器接管后抛出
                            # 的普通异常都在这里止住；KeyboardInterrupt/SystemExit 仍会传播。
                            # 下一批仍会尝试打印。
                            pass
                    return results

                with ThreadPoolExecutor(max_workers=min(self.workers, len(batch_inputs))) as pool:
                    batch_results = list(pool.map(ask_with_progress, batch_inputs))
                self._wall_finished = time.perf_counter()
                for batch_keys, results in zip(batches, batch_results, strict=False):
                    for key, result in zip(batch_keys, results, strict=False):
                        resolved[key] = result
                        self._cache_put(key, result)

            if skipped:
                limit_result = {
                    "extractable": None,
                    "extractable_reason": (
                        f"已达 LLM 筛选发送上限 {self.budget.max_items} 条，本条未送模型；"
                        "保留落盘、不进入判定"
                    ),
                    "source": "limit",
                }
                for key in skipped:
                    resolved[key] = dict(limit_result)

            return [resolved[key] for key in keys]

    def stats(self) -> dict:
        with self._stats_lock:
            stats = dict(self._stats)
            latency = self._latencies.summary()
            started = self._wall_started
            if started is None:
                wall_seconds = 0.0
            else:
                finished = self._wall_finished if self._wall_finished is not None else time.perf_counter()
                wall_seconds = max(0.0, finished - started)

        requests = int(stats.get("requests", 0))
        failed_requests = int(stats.get("failed_requests", 0))
        invalid_batches = int(stats.get("invalid_batches", 0))
        error_items = int(stats.get("error_items", 0))
        items_sent = int(stats.get("items_sent", 0))
        reported = int(stats.get("usage_reported_requests", 0))
        missing = int(stats.get("usage_missing_requests", 0))
        output_reported = int(stats.get("output_usage_reported_requests", 0))
        output_missing = int(stats.get("output_usage_missing_requests", 0))
        completion_tokens = int(stats.get("completion_tokens", 0))

        stats["performance"] = {
            "completed_requests": requests,
            "failed_requests": failed_requests,
            "invalid_batches": invalid_batches,
            "error_items": error_items,
            "request_wall_s": round(wall_seconds, 4),
            "requests_per_s": round(requests / wall_seconds, 4) if wall_seconds > 0 else None,
            "prompt_tokens": int(stats.get("prompt_tokens", 0)),
            "output_tokens": completion_tokens,
            "total_tokens": int(stats.get("total_tokens", 0)),
            "output_tokens_per_s": (
                round(completion_tokens / wall_seconds, 4)
                if wall_seconds > 0 and output_reported > 0
                else None
            ),
            "usage_reported_requests": reported,
            "usage_missing_requests": missing,
            "usage_coverage": round(reported / (reported + missing), 4) if reported + missing else None,
            "output_usage_reported_requests": output_reported,
            "output_usage_missing_requests": output_missing,
            "output_usage_coverage": (
                round(output_reported / (output_reported + output_missing), 4)
                if output_reported + output_missing
                else None
            ),
            "request_failure_rate": (
                round((failed_requests + invalid_batches) / requests, 4) if requests else None
            ),
            "invalid_batch_rate": round(invalid_batches / requests, 4) if requests else None,
            "item_error_rate": round(error_items / items_sent, 4) if items_sent else None,
            "elapsed_s": latency,
        }
        stats["enabled"] = self.enabled
        stats["workers"] = self.workers
        stats["batch_size"] = self.batch_size
        stats["adaptive_batching"] = self.adaptive_batching
        stats["budget"] = self.budget.stats()
        stats["limit_reached"] = self._limit_warned
        if self.kind:
            stats["kind"] = self.kind
        if self.prompt_path is not None:
            stats["prompt_file"] = str(self.prompt_path)
        if not self.enabled and self._disabled_reason:
            stats["disabled_reason"] = self._disabled_reason
        return stats
