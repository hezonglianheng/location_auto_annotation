# encoding: utf8

"""五档评测共用的同步/严格 Batch 编排、去重、身份校验和脱敏。

业务判断只在 evaluate.annotation 及已有 annotate 节点中执行。这里不渲染旧
evaluate 模板，不读取参考标注，也不在原生 Batch 受理后同步补发。
缓存锁由入口持有（<cache>.lock）；新增身份文件同属该锁保护的 sidecar 集合。

实现按职责拆在 evaluate_infer_core（请求/脱敏/同步）、evaluate_infer_identity
（身份与公开摘要）和 evaluate_infer_batch（原生 Batch 调度与续跑校验）；
本模块保留统一公开入口、pipeline 材料指纹与单模型总编排。
"""

from __future__ import annotations

import hashlib
import time
from pathlib import Path
from typing import Callable

from utils.agent import retry
from utils.agent import sync_cache
from utils import prompt_reading
from evaluate import evaluate_infer_batch
from evaluate import evaluate_infer_core
from evaluate import evaluate_infer_identity
from evaluate.data import EvalSample

from evaluate.evaluate_infer_core import (
    ModelOutcome as ModelOutcome,
    ModelSpec as ModelSpec,
    RequestPlan as RequestPlan,
    RequestSpec as RequestSpec,
    _batch_error_kind as _batch_error_kind,
    _canonical as _canonical,
    _digest as _digest,
    _error as _error,
    _focus_word as _focus_word,
    _json as _json,
    _notify_progress as _notify_progress,
    _record_prediction as _record_prediction,
    _request_sample as _request_sample,
    _run_sync as _run_sync,
    _sanitize_batch_cache as _sanitize_batch_cache,
    _sanitize_value as _sanitize_value,
    _sha256 as _sha256,
    ordered_requests as ordered_requests,
    prepare_requests as prepare_requests,
    redact_url as redact_url,
    sanitize_exception as sanitize_exception,
    sanitize_text as sanitize_text,
)
from evaluate.evaluate_infer_identity import (
    SafeBatchProfile as SafeBatchProfile,
    _SAFE_GENERATION_PATHS as _SAFE_GENERATION_PATHS,
    _batch_profile_identity as _batch_profile_identity,
    _flatten_generation as _flatten_generation,
    _scalar as _scalar,
    _sync_structured_output as _sync_structured_output,
    actual_mode as actual_mode,
    pipeline_private_identity as pipeline_private_identity,
    private_model_identity as private_model_identity,
    public_generation as public_generation,
    public_model_info as public_model_info,
    public_reproducibility as public_reproducibility,
    public_request_policy as public_request_policy,
    safe_batch_meta as safe_batch_meta,
    sync_model_identity as sync_model_identity,
)
from evaluate.evaluate_infer_batch import (
    IDENTITY_SCHEMA_VERSION as IDENTITY_SCHEMA_VERSION,
    _identity_pipeline as _identity_pipeline,
    _run_batch as _run_batch,
    _validate_cache_identity as _validate_cache_identity,
    _valid_request_keys as _valid_request_keys,
    _write_cache_identity as _write_cache_identity,
    cache_identity_path as cache_identity_path,
    cache_sidecar_paths as cache_sidecar_paths,
)

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PROMPT_DIR = _PROJECT_ROOT / "system_prompt" / "evaluate"
"""仅保留资源路径兼容常量；新推理路径不读取此目录。"""


def pipeline_provenance(pipeline, spec: ModelSpec) -> dict:
    """实验结果材料与公开路由摘要；模型/请求配置只走固定公开字段。

    这里保留提示语、模板、配置表、示例、输出 schema 和实现文件的版本/哈希，
    让外部知道复现依赖哪些材料；实际模型配置不在这份材料快照中出现。
    """
    from utils.agent import batch_inference as bi
    from evaluate import annotation

    agents = {}
    for name, agent in pipeline.agents.items():
        config = {}
        for attr in ("feature_classes", "feature_keys", "table", "schema_table", "judge_table"):
            if hasattr(agent, attr):
                table_name = (
                    "schema_table" if name == "schema" else "judge_table"
                ) if attr == "table" else attr
                path = (getattr(agent, "table_paths", {}) or {}).get(table_name)
                if path is None:
                    path = getattr(agent, "feature_table_path" if attr == "feature_keys" else "table_path", "")
                config[attr] = {"path": path, "sha256": _digest(getattr(agent, attr))}
        groups = getattr(agent, "example_groups", None)
        examples = {}
        if groups is not None:
            stages = groups if isinstance(groups, dict) else {name: groups}
            examples = {stage: {"groups": len(items), "sha256": _digest(items)}
                        for stage, items in stages.items()}
        agents[name] = {
            "class": f"{type(agent).__module__}.{type(agent).__qualname__}",
            "name": agent.NAME,
            "model_key": agent.model_key,
            "corpus_type": agent.corpus_type,
            "system_prompt": {"sha256": _sha256(agent.system_prompt)},
            "templates": {
                prompt: {"path": agent.prompt_paths.get(prompt, ""), "sha256": _sha256(text)}
                for prompt, text in agent.prompts.items()
            },
            "config": config,
            "examples": examples,
            "class_prompts_sha256": _digest(getattr(agent, "class_prompts", [])),
            "output_schema": {"sha256": _digest(agent.response_model().model_json_schema())},
            "policy": {
                "allow_structured_retry": agent.allow_structured_retry,
                "max_requests": agent.max_requests,
                "batch_max_requests": getattr(agent.batch_budget, "max_requests", None),
                "deep": getattr(agent, "deep", False),
                "supports_batch": agent.supports_batch(),
                "llm": agent.llm,
            },
        }
    # 除提示语文件外，user message 和本地解析还受这些共享实现影响；版本变化宁可拒绝续跑。
    modules = (annotation, annotation.sa, annotation.sg, annotation.st, annotation.tables,
               annotation.pe, annotation.sa.agent_factory, bi, retry, prompt_reading,
               evaluate_infer_core, evaluate_infer_identity, evaluate_infer_batch)
    implementation = {
        module.__name__: hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest()
        for module in modules
    }
    implementation[__name__] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    materials = {
        "agents": agents,
        "implementation": implementation,
        "native_output_policy": {"tool_name": bi.TOOL_NAME, "strict_native": True},
    }
    metadata = _sanitize_value({**pipeline.metadata(), "materials": materials}, spec.cfg)
    return {**metadata, "fingerprint": _digest(metadata)}


def run_model(
    spec: ModelSpec,
    samples: list[EvalSample],
    *,
    step: int,
    corpus_type: str,
    workers: int,
    batch_mode: str,
    cache_path: str | Path | None,
    poll_seconds: float,
    timeout_seconds: float,
    chunk_size: int,
    resume: bool,
    sync_cache_path: str | Path | None = None,
    sync_resume: bool = False,
    log: Callable[[str], None] = print,
    on_progress: Callable[[int, int], None] | None = None,
) -> ModelOutcome:
    """每个模型独立 pipeline；五档同步/Batch 共用 Task 1 的完整业务节点。

    ``on_progress(done, total)`` 只报告去重后的逻辑请求进度；它是附属输出，
    回调异常不影响推理。Batch 的提交/轮询不是句对完成，只有拿到最终预测
    （含明确错误）才推进。
    """
    from evaluate.annotation import build_pipeline

    started = time.perf_counter()
    if batch_mode not in ("off", "auto", "native"):
        raise ValueError(f"非法 batch_mode {batch_mode!r}")
    pipeline = build_pipeline(step, spec.key, corpus_type, llm=True, policy=spec.policy)
    plan = prepare_requests(samples, pipeline)
    outcome = ModelOutcome(plan=plan, predictions={}, unique_requests=len(plan.requests),
                           pipeline=pipeline_provenance(pipeline, spec))
    total_requests = len(plan.requests)
    _notify_progress(on_progress, 0, total_requests)
    use_batch = batch_mode in ("auto", "native") and spec.batch is not None and spec.batch.enabled
    if batch_mode == "native" and not use_batch:
        description = spec.batch.describe() if spec.batch is not None else "没有批处理配置"
        raise RuntimeError(sanitize_text(f"--batch native 不可用：{description}", spec.cfg))
    if resume and not use_batch:
        raise ValueError("Batch 续跑需要启用的原生批处理配置")

    sync_store = None
    if sync_cache_path is not None:
        sync_store = sync_cache.SyncResultStore(
            sync_cache_path,
            sync_model_identity(spec, pipeline.agents),
            resume=sync_resume,
            logger=lambda message: log(sanitize_text(message, spec.cfg)),
            # 成功回复也可能在 reason 里回显 URL/凭据；与 Batch sidecar 同口径，
            # 先脱敏再落盘，而不是等结果进入报告时才处理。
            sanitize=lambda value: _sanitize_value(value, spec.cfg),
        )
        for agent in pipeline.agents.values():
            agent.sync_store = sync_store
        outcome.sync_cache = sync_store.summary()
    try:
        if use_batch:
            if cache_path is None:
                raise ValueError("批处理需要 cache_path")
            _run_batch(
                spec,
                pipeline,
                outcome,
                workers=workers,
                cache_path=cache_path,
                poll_seconds=poll_seconds,
                timeout_seconds=timeout_seconds,
                chunk_size=chunk_size,
                resume=resume,
                allow_sync_fallback=batch_mode == "auto",
                log=log,
                on_progress=on_progress,
            )
        else:
            if batch_mode != "off" and plan.requests:
                description = spec.batch.describe() if spec.batch is not None else "当前模型没有原生批量入口"
                log(sanitize_text(f"批处理：{description}（回退同步执行）", spec.cfg))
            _run_sync(pipeline, outcome, workers=workers, cfg=spec.cfg,
                      on_progress=on_progress)
    finally:
        if sync_store is not None:
            outcome.sync_cache = sync_store.summary()
            sync_store.close()

    # 所有路径（成功、回退、Batch 缺失补错）都在这里给最终绝对值。
    _notify_progress(on_progress, len(outcome.predictions), total_requests)

    outcome.agent_stats = _sanitize_value(
        {name: agent.stats() for name, agent in pipeline.agents.items()}, spec.cfg)
    outcome.sync_retries = sum(stats.get("retries", 0) for stats in outcome.agent_stats.values())
    outcome.elapsed_seconds = round(time.perf_counter() - started, 3)
    return outcome
