# encoding: utf8

"""BatchSession 的执行/恢复调度与波次重放：原生提交、同步回退、旧批续收、run_waves。

这里的方法通过 mixin 挂在 ``BatchSession`` 上（同一个类对象），状态仍保存在会话实例
的 results/pending/jobs 等字段中；拆出本模块只为把「怎么跑」与「存了什么」分开。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Callable

from annotate import prompt_cache as pc
from utils.agent import sync_cache
from utils.agent.batch_types import (
    BatchItem,
    BatchJob,
    BatchPending,
    BatchTimeout,
    BatchUnavailable,
)

if TYPE_CHECKING:
    from utils.agent.batch_session import BatchSession


class BatchExecutionMixin:
    """会话执行侧：提交原生批、失败回退同步、恢复遗留 job、汇总结果。"""

    # -- 执行 --------------------------------------------------------------
    def execute(self, items: list[BatchItem] | None = None, *, fallback_workers: int = 1) -> int:
        """把一批请求送出去并收结果（原生优先，失败/不支持则同步回退）

        items=None 是图波次（正式标注统一由 run_waves 重放消费）；给了 items 是通用预组装
        提交接口。两者的回退方式不同：图波次把 fallback_mode 置位，下一波重放时缺的项由
        `_invoke_sync` 补（仍经过 agent.run 的业务校验）；直接提交没有下一波，立即用
        `sync_call` 逐条补齐。
        """
        direct = items is not None
        if items is None:
            items = list(self.pending.values())
            self.pending.clear()
        else:
            items = list(items)
        if not items:
            return 0
        self.waves += 1
        for item in items:
            if item.key not in self._seen:
                self._seen.add(item.key)
                self.items_collected += 1
        # 先把上次超时遗留、而本波次又要用的 batch 收掉，避免重复提交
        self._resume_jobs(items)
        todo = [item for item in items if item.key not in self.results]
        if not todo:
            return 0
        # 发送次序：同模型、同 system、同稳定前缀的请求连续提交。原生 Batch 的服务端
        # 执行顺序不受客户端控制，这里只做尽力优化，不据此声称满足同步首问时序；
        # custom_id、lookup/add 键与预算口径都不变。
        todo = [
            item
            for _, item in sorted(
                enumerate(todo),
                key=lambda pair: (
                    pc.warmup_key(
                        self.profile.model_key, pair[1].system_prompt, pair[1].content,
                        self.profile.cache_family,
                    ),
                    pair[0],
                ),
            )
        ]
        # 有只能同步跑的项（deep feature 的工具回合）时，整个波次回退，避免一半批一半同步
        if any(not item.native for item in todo):
            self._enter_fallback("本波次含只能同步执行的请求（deep feature）")
        if self.client is None:
            self._enter_fallback("没有可用的原生批量客户端")
        native = [item for item in todo if item.native and not self.fallback_mode]
        results: dict[str, tuple[dict | None, str | None]] | None = None
        if native and self.client is not None:
            batches_before = self.batches
            try:
                results = self.client.run(
                    native,
                    on_job=self._job_submitted,
                    on_status=self._job_status,
                    on_results=self._append_native_results,
                )
            except BatchTimeout:
                raise
            except BatchUnavailable as exc:
                if self.batches > batches_before:
                    raise BatchTimeout(
                        f"部分 batch 已受理，但后续提交遇到不可用接口：{exc!r}；"
                        "请加 --batch-resume 继续收，避免重复计费",
                    ) from exc
                self._enter_fallback(f"原生批量入口不可用（{exc}）")
            except Exception as exc:  # noqa: BLE001
                if self.batches > batches_before:
                    # 已经受理过至少一个 batch：远端可能还在跑，不能再同步重发。
                    raise BatchTimeout(
                        f"批量提交后发生故障：{exc!r}；已受理的 batch 记录在 {self.jobs_path}，"
                        "请加 --batch-resume 继续收，避免重复计费",
                    ) from exc
                self._enter_fallback(f"原生批量调用失败（{exc!r}）")
        if results is not None:
            retry_keys: list[str] = []
            completed_any = False
            for item in native:
                if item.key not in results:
                    if self.strict_native:
                        self._append_result(item.key, None, "原生批量结果缺少这一项")
                    else:
                        retry_keys.append(item.key)
                    continue
                dumps, error = results[item.key]
                if dumps is not None:
                    completed_any = True
                    continue  # 成功结果已由 on_results 分片落盘
                if self.strict_native:
                    continue  # 失败结果已由 on_results 以 error 落盘
                # 单项失败（限流、过期、批次级失败等）再给同步链路一次机会；
                # 不把失败写进结果缓存，否则续跑会永久复用这个错误。
                retry_keys.append(item.key)
            if retry_keys:
                self._enter_fallback(
                    f"原生批量有 {len(retry_keys)} 项失败或缺失，改走同步补一次"
                )
                self.mode = "mixed" if completed_any else "fallback"
        if not direct:
            # 图波次：把缺的项留给下一波重放时的 _invoke_sync（业务校验仍走 run/_ask）
            if self.fallback_mode:
                self.fallback_items += len([item for item in todo if item.key not in self.results])
            return len(todo)
        fallback = [item for item in todo if item.key not in self.results]
        if fallback:
            # 同一 key 只跑一次：重复提交既多花钱，也可能让 custom_id 撞车
            unique_fallback: dict[str, BatchItem] = {item.key: item for item in fallback}
            self.fallback_items += len(unique_fallback)
            with ThreadPoolExecutor(max_workers=max(1, int(fallback_workers))) as pool:
                futures = {
                    key: pool.submit(item.sync_call)
                    for key, item in unique_fallback.items()
                    if item.sync_call is not None
                }
                for key, _item in unique_fallback.items():
                    future = futures.get(key)
                    if future is None:
                        self._append_result(key, None, "该请求没有同步回退实现")
                        continue
                    dumps, error = future.result()
                    self._append_result(key, dumps, error)
        return len(todo)

    def _enter_fallback(self, reason: str) -> None:
        """切到同步回退：下一波重放不再收集请求，缺项由 _invoke_sync 补"""
        # reason 可能带着供应商的原始异常文本（含回显的密钥），而它会同时进 logger、
        # disabled_reason 与 .summary.json，所以在这里统一洗一遍再保存。
        reason = sync_cache.redact_text(reason)
        if self.strict_native:
            raise RuntimeError(f"--batch native 要求原生批量，但不能继续：{reason}")
        if not self.fallback_mode:
            self.logger(f"警告：{reason}；本波次起回退同步执行")
        self.fallback_mode = True
        self.disabled_reason = reason
        if self.mode == "native":
            self.mode = "fallback"

    def submit_direct(self, items: list[BatchItem], *, fallback_workers: int = 1) -> int:
        """通用预组装条目接口；保留共享 API，正式标注只走 run_waves，不调用此接口。"""
        return self.execute(items, fallback_workers=fallback_workers)

    def _job_submitted(self, job: BatchJob) -> None:
        self.jobs[job.batch_id] = job
        self.batches += 1
        # 这些项已经真的发出去了：预算算过一次；之后若失败改同步重试，应再算一次
        for key in job.keys:
            self._reserved.discard(key)
        self._save_jobs()

    def _job_status(self, job: BatchJob) -> None:
        self.jobs[job.batch_id] = job
        self._save_jobs()

    def _resume_jobs(self, items: list[BatchItem]) -> None:
        """收掉上次留下、仍未终结的 batch（只处理本波次还会用到的 key）"""
        if self.client is None:
            return
        wanted = {item.key for item in items}
        by_key = {item.key: item for item in items}
        for job in list(self.jobs.values()):
            needed = set(job.keys) & wanted
            if not needed:
                continue
            if all(key in self.results for key in needed):
                continue
            # cancelling 不是终态：persisted 状态可能已经过时，必须继续向远端
            # wait/collect，才能在它进入 cancelled/completed 后收到结果。跳过它
            # 会让本地永远停在 cancelling，下次 resume 也拿不到远端已产出的结果。
            # completed/failed/expired/cancelled 都先收一次：expired/partial 也可能
            # 带回了部分成功结果；completed 更要再 GET 一次拿 output_file_id/results。
            try:
                job = self.client.wait(job)
            except BatchTimeout:
                raise
            raw = self.client.collect(job)
            for key, (body, error) in raw.items():
                item = by_key.get(key)
                if item is None or key in self.results:
                    continue
                if body is None:
                    # 失败项不写缓存，留给本轮重新提交/同步回退；strict 才如实记错误
                    if self.strict_native:
                        self._append_result(key, None, error or "恢复的 batch 没有返回这一项")
                    continue
                try:
                    # 这是「收上一次进程已受理的旧批」：token 已记在受理它的那一轮，不能
                    # 再算进本轮新增花费。若旧批其实是本进程提交、只是先超时后补收，
                    # 本轮会少算这部分——宁可少算也不重复计账，账单以供应商为准。
                    self._append_result(key, item.parse_response(body, record_usage=False), None)
                except Exception as exc:  # noqa: BLE001
                    if self.strict_native:
                        self._append_result(key, None, f"批量结果解析失败：{exc!r}")
                    # 非 strict：解析失败的项同样留给同步回退
            if self.strict_native:
                # 终态结果里完全没出现的 key 也要记失败，否则 execute() 会把它
                # 当成待发请求重新提交。
                for key in needed.difference(set(self.results)):
                    self._append_result(key, None, f"batch {job.batch_id} 没有返回这一项")
            self._job_status(job)


def run_waves(
    states: list[dict],
    invoke: Callable[[dict], dict],
    session: "BatchSession",
    *,
    fallback_workers: int = 1,
    max_waves: int = 64,
    on_complete: Callable[[dict], None] | None = None,
) -> list[dict]:
    """按波次重放图，直到所有状态走完

    Args:
        states: 图的初始状态（每个候选一条）
        invoke: 跑一条状态的可调用对象（通常是 graph.invoke 的薄包装）
        session: 批会话
        on_complete: 状态真正走完时的回调（save 节点已经落盘，一般不需要）
        max_waves: 防御上限；每一波都必须有进展，否则抛错而不是死循环

    Returns:
        走完的最终状态列表（顺序可能因完成波次不同而变；落盘顺序由 ResultWriter 重排）
    """
    pending = list(states)
    completed: list[dict] = []
    while pending:
        session.begin_wave()
        remaining: list[dict] = []
        with session.active():
            for state in pending:
                try:
                    final = invoke(state)
                except BatchPending:
                    remaining.append(state)
                else:
                    completed.append(final)
                    if on_complete is not None:
                        on_complete(final)
        if not remaining:
            break
        if not session.pending:
            raise RuntimeError(
                "批处理波次没有收集到任何请求，但仍有状态未走完："
                "通常是 agent 抛了非 BatchPending 的异常，或结果键不稳定"
            )
        session.execute(fallback_workers=fallback_workers)
        pending = remaining
        if session.waves >= max_waves:
            raise RuntimeError(f"批处理超过 {max_waves} 波仍未收敛，停止以免死循环")
    return completed
