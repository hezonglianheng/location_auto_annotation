# encoding: utf8

"""LLM 标注的批量推理入口：provider 原生 Batch API + 明确的同步回退。

为什么单独一层：
    七个 agent 的同步链路已经很长（消息构造、缓存、预算、重试、结构化输出），把
    provider 的「上传 JSONL → 建 batch → 轮询 → 下载结果」塞进各个 agent 里，会让
    每一处都各写一份协议细节。本模块只负责**把一批已经拼好的请求送出去、再把结果按
    稳定 ID 收回来**，业务提示语与结果校验仍留在 spatial_agents。

两种模式，口径必须分清：
    native      原生 Batch API，按 profile.protocol 分两套：
                openai     上传 JSONL（`/files`）→ 建批 → 从结果文件下载；
                openrouter 内联 requests 数组 → 结果直接随 `GET /batches/{id}` 返回。
    fallback    没有原生入口、或原生入口提交失败时，用有界线程池逐条跑现有同步调用。
                它**不是**批量推理，只在汇总里如实记成 fallback，不能拿它冒充原生批处理。

如何与 langgraph 配合（波次执行，不改图的语义）：
    原生 Batch 是异步长任务，不能让一个图节点阻塞等待。所以按「波次」重放同一张图：
    第一次重放会在第一个需要模型的节点处抛出 BatchPending，收集这一波所有待发请求；
    整批提交并收齐结果后，从初始状态重新重放——已拿到的结果由 BatchSession 直接回放，
    图会走到下一个需要模型的节点，再收集下一波。闸门、查表、路由仍由原图决定，
    批处理层不复制一套阶段判断，因此不会出现「批处理口径与图口径」两套逻辑。

    代价是纯规则步骤会按波次重复执行（毫秒级、无副作用）；换来的是图怎么改，批处理
    都不用跟着改。save 节点只在状态真正走完时触发，不会重复落盘。

结果缓存与恢复：
    每条结果按 (agent 名, system prompt, 完整 user message, 输出 schema 指纹) 的哈希写进
    sidecar `.batch-cache.jsonl`。schema 指纹进键，是为了让结构化输出模型变化后旧结果
    （尤其是旧 schema 被后端拒绝的失败项）不再被 `--batch-resume` 回放；同一 schema
    的缓存仍可跨进程复用。
    同一次运行里它是跨波次的回放来源；加 `--batch-resume` 时也跨进程复用。
    batch 提交后另写 `.batch-jobs.json`：轮询超时不会丢 batch ID，下次可先收旧批，
    避免「不知道上次有没有受理」时重复提交、重复计费。

不做的事：
    - 不把 LangChain 的 `.batch()` 或「一次 prompt 多条 item」称作原生 Batch API；
    - 不在 worker 里补算 LTP（句法证据由 spatial_tools.prepare_syntax 一次准备）；
    - 不改查表优先级、闸门放行政策、结果 ID/CSV 与投票规则。

模块拆分（本文件保留为兼容门面，公开 API/常量/异常类型身份不变）：
    batch_types.py    异常、常量、请求键、BatchItem/BatchJob 数据模型与响应解析
    batch_profile.py  BatchProfile、配置解析、匿名/loopback 与缓存家族判定
    batch_client.py   NativeBatchClient、匿名会话、重试/恢复与两套协议收结果
    batch_session.py  BatchSession 状态、预算预留、侧车持久化与汇总
    batch_runner.py   BatchExecutionMixin 执行/回退/旧批恢复与 run_waves 波次调度
"""

from __future__ import annotations

from annotate import prompt_cache
from annotate import token_usage
from credentials_manage import credentials as credentials
from credentials_manage import model_config as model_config
from utils.agent import agents
from utils.agent import retry as retry
from utils.agent import sync_cache as sync_cache
from utils.agent import temperature_policy
from utils.pipeline.file_paths import resolve_cache_path as resolve_cache_path
from utils.pipeline.file_paths import sidecar_paths as sidecar_paths
from utils.settings import config as config

from utils.agent.batch_client import (
    _TERMINAL_BAD as _TERMINAL_BAD,
    _TERMINAL_OK as _TERMINAL_OK,
    NativeBatchClient as NativeBatchClient,
    _AnonymousLoopbackSession as _AnonymousLoopbackSession,
)
from utils.agent.batch_profile import (
    _NATIVE_BATCH_PROVIDERS as _NATIVE_BATCH_PROVIDERS,
    BatchProfile as BatchProfile,
    _default_protocol as _default_protocol,
    _fingerprint_base_url as _fingerprint_base_url,
    _flatten_extra as _flatten_extra,
    _is_loopback_http_url as _is_loopback_http_url,
    _local_service_enabled as _local_service_enabled,
    _url_origin as _url_origin,
    batch_profile as batch_profile,
)
from utils.agent.batch_runner import (
    BatchExecutionMixin as BatchExecutionMixin,
    run_waves as run_waves,
)
from utils.agent.batch_session import BatchSession as BatchSession
from utils.agent.batch_types import (
    TOOL_NAME as TOOL_NAME,
    AnonymousBatchRedirectBlocked as AnonymousBatchRedirectBlocked,
    BatchItem as BatchItem,
    BatchJob as BatchJob,
    BatchPending as BatchPending,
    BatchPendingGroup as BatchPendingGroup,
    BatchTimeout as BatchTimeout,
    BatchUnavailable as BatchUnavailable,
    _CURRENT_BATCH as _CURRENT_BATCH,
    agent_item_key as agent_item_key,
    agent_schema_key as agent_schema_key,
    current_session as current_session,
    item_key as item_key,
    resolve_public as resolve_public,
    schema_fingerprint as schema_fingerprint,
)

pc = prompt_cache
tu = token_usage
agent_factory = agents
tp = temperature_policy
del prompt_cache, token_usage, agents, temperature_policy
