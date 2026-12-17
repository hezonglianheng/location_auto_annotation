# encoding: utf8

"""原生 Batch 调度、受理生命周期与缓存恢复校验。

Batch 结果 sidecar 与评测身份 sidecar 共用入口持有的 ``<cache>.lock``。
这里严格保持「受理前可回退同步、受理后只记错误」与「状态未知禁止自动续跑」的
语义，不在异常收尾时偷偷重发请求。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from utils.pipeline import file_paths
from evaluate.evaluate_infer_core import (
    _batch_error_kind,
    _error,
    _notify_progress,
    _record_prediction,
    _request_sample,
    _run_sync,
    _sanitize_batch_cache,
    _sanitize_value,
    ordered_requests,
    sanitize_exception,
    sanitize_text,
)
from evaluate.evaluate_infer_identity import (
    SafeBatchProfile,
    pipeline_private_identity,
    safe_batch_meta,
)
from credentials_manage import credentials

IDENTITY_SCHEMA_VERSION = 3


def cache_identity_path(cache_path: str | Path) -> Path:
    """评测身份文件；与共享 Batch 的 .meta.json（模型身份）分开。"""
    path = Path(cache_path)
    return path.with_suffix(path.suffix + ".evaluate.json")


def cache_sidecar_paths(cache_path: str | Path) -> tuple[Path, Path, Path, Path]:
    """入口输出冲突检查应包含四件套；共用 <cache>.lock，不新增嵌套文件锁。"""
    return (*file_paths.sidecar_paths(cache_path), cache_identity_path(cache_path))


def _write_cache_identity(cache_path, identity):
    """提交前先原子落盘并刷新 guard；不能依赖正常返回或异常收尾才记录。"""
    with file_paths.atomic_write_text(cache_identity_path(cache_path)) as handle:
        handle.write(json.dumps(identity, ensure_ascii=False, indent=2))
        handle.flush()
        os.fsync(handle.fileno())


def _valid_request_keys(keys):
    return (
        isinstance(keys, list) and bool(keys)
        and all(isinstance(key, str) and key for key in keys)
        and len(set(keys)) == len(keys)
    )


def _identity_pipeline(metadata: dict, private_identity: str) -> dict:
    """缓存身份只保留路由、公开指纹和不可见配置摘要，不复制材料快照。"""
    keys = ("step", "graph", "needs", "allow_lookup", "model_key", "corpus_type", "llm", "fingerprint")
    return {
        **{key: metadata.get(key) for key in keys},
        "configuration_fingerprint": private_identity,
    }


def _validate_cache_identity(cache_path, metadata, spec, *, resume, private_identity):
    expected = {
        "schema_version": IDENTITY_SCHEMA_VERSION,
        "cache_path": str(Path(cache_path).resolve()),
        "pipeline": _identity_pipeline(metadata, private_identity),
    }
    if not resume:
        return {**expected, "native_lifecycle": {
            "state": "never_submitted", "accepted_jobs": {}, "pending_keys": [],
        }}
    else:
        path = cache_identity_path(cache_path)
        try:
            actual = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise ValueError("Batch 缓存缺少有效评测身份，拒绝旧版或损坏缓存续跑") from None
        if not isinstance(actual, dict) or actual.get("schema_version") != IDENTITY_SCHEMA_VERSION:
            raise ValueError("Batch 评测身份为旧版或无有效提交生命周期，拒绝不安全缓存续跑")
        if {key: value for key, value in actual.items()
            if key not in ("native_lifecycle", "resume_blocked")} != expected:
            raise ValueError("Batch 缓存路径或评测身份不一致，拒绝续跑；请换一个缓存路径")
        lifecycle = actual.get("native_lifecycle")
        if not isinstance(lifecycle, dict) or set(lifecycle) != {
            "state", "accepted_jobs", "pending_keys",
        }:
            raise ValueError("Batch 缓存提交生命周期身份损坏，拒绝续跑")
        accepted, pending = lifecycle["accepted_jobs"], lifecycle["pending_keys"]
        if (
            not isinstance(accepted, dict)
            or not all(isinstance(job, str) and job and _valid_request_keys(keys)
                       for job, keys in accepted.items())
            or not isinstance(pending, list) or (pending and not _valid_request_keys(pending))
        ):
            raise ValueError("Batch 缓存提交生命周期记录损坏，拒绝续跑")
        state = "submitting" if pending else "accepted" if accepted else "never_submitted"
        if lifecycle["state"] != state:
            raise ValueError("Batch 缓存提交生命周期记录不一致，拒绝续跑")
        if pending or actual.get("resume_blocked"):
            raise ValueError("Batch 建批受理状态未知，禁止自动续跑；请先在供应商控制台确认，避免重复计费")
        # BatchSession 在初始化时可能写文件；在此之前验证其旧模型身份。
        native_meta = file_paths.sidecar_paths(cache_path)[2]
        try:
            actual_model = json.loads(native_meta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise ValueError("Batch 缓存缺少有效模型身份，拒绝续跑") from None
        if actual_model != safe_batch_meta(spec.batch, spec.cfg):
            raise ValueError("Batch 缓存模型身份不一致，拒绝续跑")
        jobs_path = file_paths.sidecar_paths(cache_path)[1]
        recorded = {}
        if jobs_path.exists():
            try:
                jobs = json.loads(jobs_path.read_text(encoding="utf-8"))
                if not isinstance(jobs, list) or not all(
                    isinstance(job, dict) and isinstance(job.get("batch_id"), str)
                    and bool(job["batch_id"]) and _valid_request_keys(job.get("keys"))
                    for job in jobs
                ):
                    raise ValueError("invalid jobs")
                recorded = {job["batch_id"]: sorted(job["keys"]) for job in jobs}
                if len(recorded) != len(jobs):
                    raise ValueError("duplicate jobs")
            except (OSError, ValueError):
                raise ValueError("Batch jobs 记录损坏，拒绝续跑以免重复提交已受理请求") from None
        if recorded != {job: sorted(keys) for job, keys in accepted.items()}:
            raise ValueError("Batch jobs 记录缺失或与持久化受理记录不一致，拒绝续跑以免重复提交")
    return actual


def _run_batch(spec, pipeline, outcome, *, workers, cache_path, poll_seconds,
               timeout_seconds, chunk_size, resume, allow_sync_fallback, log,
               on_progress=None):
    from utils.agent import batch_inference as bi
    private_identity = pipeline_private_identity(outcome.pipeline, spec)
    identity = _validate_cache_identity(
        cache_path, outcome.pipeline, spec, resume=resume, private_identity=private_identity)
    lifecycle = identity["native_lifecycle"]

    def persist_lifecycle():
        lifecycle["state"] = (
            "submitting" if lifecycle["pending_keys"]
            else "accepted" if lifecycle["accepted_jobs"] else "never_submitted"
        )
        _write_cache_identity(cache_path, identity)

    class SubmissionGuard:
        """保留真实 client.run 的分片/回调；整个调用开始前登记可能提交的键。"""

        def __init__(self, client):
            self.client = client

        def __getattr__(self, name):
            return getattr(self.client, name)

        def run(self, items, **kwargs):
            lifecycle["pending_keys"] = sorted({item.key for item in items})
            persist_lifecycle()
            try:
                results = self.client.run(items, **kwargs)
            except bi.BatchUnavailable:
                # 真实 NativeBatchClient.run 串行分片：该异常明确表示本片未提交；
                # 此前片的受理键已由 _job_submitted 单独登记，后续片尚未执行。
                lifecycle["pending_keys"] = []
                persist_lifecycle()
                raise
            except bi.BatchTimeout as exc:
                if exc.job is not None and exc.job.batch_id in lifecycle["accepted_jobs"]:
                    # 已知 job 的 wait/collect 停止了串行 run，余下键确定未提交。
                    lifecycle["pending_keys"] = []
                    persist_lifecycle()
                raise
            except credentials.CredentialError:
                # 凭据在 _headers() 里解析失败：一次 HTTP 都没发出去。这不是「可能已受理」，
                # 若留着 pending_keys，补齐密钥后 --batch-resume 会被永久禁止，还会要求
                # 用户去供应商后台确认一笔从未存在的请求。仅当确实一个 job 都没建过时清理。
                if not getattr(self.client, "batches", 0):
                    lifecycle["pending_keys"] = []
                    persist_lifecycle()
                raise
            if lifecycle["pending_keys"]:
                raise bi.BatchTimeout("原生 Batch 未提供完整受理 job 记录，提交状态未知，禁止重发")
            return results

    class ReplaySession(bi.BatchSession):
        """异常收尾只消费缓存，不登记、扣预算或发送任何新请求。"""
        replay_only = False

        def add(self, agent, content):
            if self.replay_only:
                raise bi.BatchPending(agent.NAME, bi.agent_item_key(agent, content))
            return super().add(agent, content)

        def _append_result(self, key, dumps, error):
            # 共享缓存写入前统一脱敏：成功结果的 reason/error 也能带 URL 或凭据。
            # 成功项必须保持 error=None；空字符串会被 lookup 当成失败。
            clean_error = None if error is None else sanitize_text(error, spec.cfg)
            return super()._append_result(key, _sanitize_value(dumps, spec.cfg), clean_error)

        def _job_submitted(self, job):
            # 先记独立受理账，再写共享 jobs 快照。两次写之间中断时，续跑会因不一致
            # fail closed；绝不把「已受理但 jobs 尚未落盘」误认为从未提交。
            lifecycle["accepted_jobs"][job.batch_id] = sorted(job.keys)
            lifecycle["pending_keys"] = sorted(set(lifecycle["pending_keys"]) - set(job.keys))
            persist_lifecycle()
            super()._job_submitted(job)

    session = ReplaySession(
        SafeBatchProfile(spec.batch, spec.cfg), cache_path=cache_path, poll_seconds=poll_seconds,
        timeout_seconds=timeout_seconds, chunk_size=chunk_size, retry_policy=spec.policy,
        logger=lambda message: log(sanitize_text(message, spec.cfg)),
        sanitize_error=lambda message: sanitize_text(message, spec.cfg),
        resume=resume, strict_native=True,
    )
    if not resume:
        # Session 初始化只重置本地缓存，不发请求；重置完成前不发布 never_submitted。
        persist_lifecycle()
    if session.client is not None:
        session.client = SubmissionGuard(session.client)
    states = [
        {"key": item.key}
        for item in ordered_requests(outcome.plan.requests.values())
    ]
    scopes = {state["key"]: pipeline.agents.new_budget_scope() for state in states}

    def invoke(state):
        key = state["key"]
        with pipeline.agents.use_budget_scope(scopes[key]):
            prediction = pipeline.run(_request_sample(outcome.plan.requests[key]))
        return {"key": key, "prediction": prediction}

    def completed(state):
        _record_prediction(outcome, state["key"], state["prediction"], spec.cfg,
                           on_progress=on_progress)

    try:
        bi.run_waves(states, invoke, session, fallback_workers=workers, on_complete=completed)
    except Exception as exc:
        outcome.batch_error = sanitize_exception(exc, spec.cfg)
        accepted = bool(session.batches or session.jobs or lifecycle["accepted_jobs"])
        uncertain = bool(lifecycle["pending_keys"])
        if uncertain:
            # 这只是补充可读诊断；即使 BaseException/进程中断绕过此分支，
            # 提交前落盘的 submitting guard 也已经禁止自动续跑。
            identity["resume_blocked"] = {
                "reason": "uncertain_acceptance", "request_keys": lifecycle["pending_keys"],
                "error": outcome.batch_error,
            }
            persist_lifecycle()
        # BatchTimeout 包括建批响应丢失的受理不确定状态，永远不能回退。
        if allow_sync_fallback and not accepted and not uncertain and not isinstance(exc, bi.BatchTimeout):
            log(f"原生批量受理前不可用，回退同步执行：{outcome.batch_error[:200]}")
            session.fallback_mode = True
            session.mode = "fallback"
            session.disabled_reason = outcome.batch_error
            before = sum(agent.stats()["requests"] for agent in pipeline.agents.values())
            _run_sync(
                pipeline, outcome, workers=workers, cfg=spec.cfg, session=session, scopes=scopes,
                items=ordered_requests(
                    item for key, item in outcome.plan.requests.items()
                    if key not in outcome.predictions
                ),
                on_progress=on_progress,
            )
            session.fallback_items = sum(agent.stats()["requests"] for agent in pipeline.agents.values()) - before
        else:
            # on_complete 已记录之前完成的逻辑句对。还有一片已落盘但 execute 抛错时，
            # 只回放这些结果，让可完成的句对经过同一 pipeline 正常校验后立即保留。
            session.replay_only = True
            with session.active():
                for state in states:
                    if state["key"] in outcome.predictions:
                        continue
                    try:
                        completed(invoke(state))
                    except bi.BatchPending:
                        pass
    for key in outcome.plan.requests:
        if key not in outcome.predictions:
            outcome.predictions[key] = _error(
                _batch_error_kind(outcome.batch_error) if outcome.batch_error else "batch_missing",
                outcome.batch_error or "批量结果缺失；请使用 --batch-resume 继续收取",
            )
    # 缺失项已补成明确错误；一次性把最终计数告诉进度，不必逐键抖动。
    _notify_progress(on_progress, len(outcome.predictions), len(outcome.plan.requests))
    if not _sanitize_batch_cache(cache_path, spec.cfg):
        log("警告：无法读取 Batch 缓存，错误文本与结果可能尚未脱敏；请检查文件权限")
    outcome.batch = _sanitize_value(session.summary(), spec.cfg)
    outcome.batch["identity_file"] = str(cache_identity_path(cache_path))
    outcome.batch["resume_blocked"] = identity.get("resume_blocked")
