# encoding: utf8

"""跑批前准备：预填充、输入材料、模型 agent 构造、日志与缓存 sidecar 路径。"""

import os
import sys
from pathlib import Path

from annotate import material_paths
from annotate import spatial_agents as sa
from annotate import spatial_graphs as sg
from annotate import spatial_tools as st
from annotate import voting
from utils.agent import agent_log
from utils.agent import agents as agent_factory
from utils.agent import batch_inference as bi
from utils.agent import sync_cache
from utils.agent import temperature_policy as tp
from utils.settings import config


def _sr():
    from annotate import spatial_runner as sr

    return sr


def _prefill(
    records: list[dict],
    agents,
    spec: sg.GraphSpec,
    *,
    batch: bool = True,
    corpus_type: str | None = None,
) -> None:
    """跑批前把整批句子一次性分析好，并把**渲染后的句法证据**存进运行级证据表

    与旧的「只预热 LRU」不同：prepare_syntax 每片推理完立刻渲染入表（见
    spatial_tools.prepare_syntax），所以后面所有 agent/所有候选只读同一份文本：
    - 不会因为 LRU 淘汰而在拼消息时重新推理；
    - 多模型投票时几个模型共用同一份（LTP 与模型无关）；
    - 每个唯一句子只调用一次 LTP（后缀切分内部重跑不算在「按句调用」里）。
    哪些句子会被用到由图声明（spec.plan）。

    ``batch`` 只控制 LTP 一次前向的批大小：True 用 config.LTP_BATCH_CHUNK，
    False 用 chunk_size=1 逐句准备。两种方式都会在 worker 开跑前把证据表填好，
    因为消息侧只读 st.syntax_text，worker 里不再补算 LTP。
    """
    sentences = [s for s in spec.plan(records, agents) if s]
    if not sentences:
        return  # 正式 pair/synonym 标注没有句法输入，不能触发句法预填充
    chunk_size = config.LTP_BATCH_CHUNK if batch else 1
    stat = st.prepare_syntax(sentences, chunk_size=chunk_size, corpus_type=corpus_type)
    mode = "批量" if batch else "逐句"
    print(
        f"LTP {mode}准备：本图需 {stat['sentences']} 句，实际送入模型 {stat['inferred']} 句"
        f"（其余 {stat['cached']} 句已有证据）"
    )
    if stat["failed"]:
        print(
            f"警告：{stat['failed']} 句的句法证据准备失败，消息里将省略这些句子的证据"
        )
        # 失败原因留在证据表里（spatial_tools.syntax_error），不在这里逐句打印
    missing = [
        s for s in sentences if s and not st.syntax_ready(s, corpus_type=corpus_type)
    ]
    if missing:
        print(
            f"警告：{len(missing)} 句没有可用句法证据；worker 不会再补算 LTP（消息里省略该段）"
        )


def _prefill_reality(
    records: list[dict],
    agents,
    spec: sg.GraphSpec,
    workers: int,
    *,
    verbose: bool = True,
) -> dict:
    """跑批前把闸门要判的原句一次判完（去重），随后节点按 message 读缓存

    与 _prefill 同一套路、同一个理由：同一件判定的重复请求应当在进线程池之前去掉。闸门判的
    只是原句（a 侧那个词），而一条语料按规则表能展开出 9~11 个候选状态、每个状态都要过一遍
    ——不去重就是几倍的调用（实测 1782 条记录只对应 200 个原句，其中 1283 条记录只对应 157 个）。
    注意「原句」这里要读成「原句 + 本位置那个词」：句内两个位置（上@5 与 上@3）同一句原话
    但是两个问题，prefill 按整条 user message 去重，不会把它们并掉。

    哪些原句会走到闸门由图自己声明（spec.gate_queries）：改写未命中的记录不经过闸门，
    也就不在这里判（规则表为空时正是整批都这样，那批一条都不该发）。

    失败不入缓存（见 BaseAgent.CACHEABLE_SOURCES），所以 failed 的那几个会在各自候选上重问——
    打印里如实交代，事后对不上账时能一眼看出差在哪。
    """
    if "reality" not in spec.needs:
        return {}
    stat = agents.need("reality").prefill(
        spec.gate_queries(records, agents), workers=workers
    )
    line = (
        f"reality 预填充：本图需判 {stat['unique']} 个原句"
        f"（去重前 {stat['queries']} 个待选状态），实际发出 {stat['asked']} 次"
    )
    if stat.get("reused"):
        line += f"；另有 {stat['reused']} 个状态直接复用记录里的 screening 判定"
    if stat["failed"]:
        line += f"；其中 {stat['failed']} 次失败未入缓存，会在各自候选上重试"
    if stat["skipped"]:
        line += f"；另有 {stat['skipped']} 个状态没有可判的原句/关注词，未发出"
    if verbose:
        print(line)
    return stat


def _reference_inputs(args) -> tuple[Path, ...]:
    """本轮额外读取的输入路径（目前只有 aligned 的 --reference-file）。"""
    value = getattr(args, "reference_file", None)
    return (Path(value),) if value else ()


def _material_inputs(args, corpus_type: str) -> tuple[Path, ...]:
    """标注实际读取的配置表、示例与提示语；诊断图的 --alter-rules 也在内。"""
    paths = list(
        material_paths.annotation_material_paths(
            corpus_type, root=Path(config._PROJECT_ROOT)
        )
    )
    alter_rules = getattr(args, "alter_rules", None)
    if alter_rules:
        paths.append(Path(alter_rules))
    return tuple(paths)


def _order_states_for_run(states: list[dict], agents) -> list[dict]:
    """缓存友好排序；整批预算有限时保持原顺序，避免改变谁拿到唯一请求。"""
    if not config.PROMPT_CACHE_ENABLED:
        return states
    first = next(iter(agents.values()), None)
    budget = getattr(first, "batch_budget", None)
    if budget is not None and getattr(budget, "max_requests", None) is not None:
        return states
    return sg.order_states_for_cache(states)


def _build_overrides(args, spec: sg.GraphSpec) -> dict[str, dict]:
    """命令行里会影响 agent 构造的注入项（--alter-rules / --feature-deep）

    与具体模型无关，多模型时每个模型各建一份同口径的 agent。
    """
    overrides: dict[str, dict] = {}
    if args.alter_rules and "alter" in spec.needs:
        overrides["alter"] = {
            "rules": st.load_alter_rules(args.alter_rules),
            "rules_path": args.alter_rules,
        }
    if args.feature_deep and "feature" in spec.needs:
        overrides.setdefault("feature", {})["deep"] = True
    return overrides


def _start_agent_log(
    args,
    spec: sg.GraphSpec,
    corpus_type: str,
    corpus_path: Path,
    out_path: Path,
    *,
    model_key: str,
    extra: dict | None = None,
) -> agent_log.AgentLog:
    """为本轮跑批开一份 agent 执行日志（写不了也只是空对象，不影响标注）。

    元数据在跑批开始时就固定下来：图、模型、语料类型、输入输出、并发数、分词口径。
    多模型时 model_key 传合起来的说明，每个模型的原始输出另在 stage_start 事件里记。
    """
    meta = {
        "graph": spec.name,
        "model": model_key,
        "corpus_type": corpus_type,
        "corpus_file": str(corpus_path),
        "output_file": str(out_path),
        "workers": max(1, int(getattr(args, "workers", 1) or 1)),
        "no_llm": bool(getattr(args, "no_llm", False)),
        "schema_version": st.RESULT_SCHEMA_VERSION,
        "segmentation": config.segmentation_signature(),
        "command": " ".join(sys.argv),
        "pid": os.getpid(),
    }
    if extra:
        meta.update(extra)
    return agent_log.AgentLog(run_meta=meta)


def _attach_agent_log(agents, log: agent_log.AgentLog) -> None:
    """把同一份日志挂到一套 agent 上（每个 agent 的节点在 run 完成时写自己的记录）。"""
    for agent in agents.values():
        attach = getattr(agent, "attach_log", None)
        if callable(attach):
            attach(log)


def _build_model_agents(
    args,
    spec: sg.GraphSpec,
    corpus_type: str,
    model_key: str,
    overrides: dict[str, dict],
):
    """按模型建一套 agent 并预热：配置错在启动时就报，不留给线程池去抢着建"""
    agents = sa.build_agents(
        spec.needs,
        model_key=model_key,
        llm=not args.no_llm,
        overrides=overrides,
        corpus_type=corpus_type,
        # 请求预算（A3）：两条上限各取 config，命令行给了就以命令行为准
        max_requests=config.CANDIDATE_MAX_REQUESTS
        if args.max_requests is None
        else args.max_requests,
        batch_max_requests=(
            config.BATCH_MAX_REQUESTS
            if args.batch_max_requests is None
            else args.batch_max_requests
        ),
        allow_structured_retry=getattr(args, "allow_retry", None),
    )
    # 纯原生批处理（--batch native 且该模型确实有原生入口）时，同步客户端永远不会被
    # 用到：提前 warm() 只是白读一次同步凭据。只配了 batch.credential、没配同步凭据的
    # 模型会因此在这里失败——而这恰恰是一个完全合法的纯批处理配置。
    strict_native = (
        getattr(args, "batch", "off") == "native"
        and bi.batch_profile(model_key).enabled
    )
    if not strict_native:
        for agent in agents.values():
            agent.warm()
    return agents


def _batch_cache_path(args, out_path: str | Path, model_key: str) -> Path:
    """单/多模型共用的 Batch sidecar 路径推导（实际写入与启动预检必须同源）"""
    return bi.resolve_cache_path(
        getattr(args, "batch_cache", None),
        out_path,
        model_key=model_key,
        multi_model=bool(getattr(args, "models", None) and len(args.models) > 1),
    )


def _sync_cache_path(args, out_path: str | Path, model_key: str) -> Path | None:
    """可选的同步成功结果 sidecar；未给 --sync-cache 时返回 None。"""
    if not getattr(args, "sync_cache", None):
        return None
    multi_model = bool(getattr(args, "models", None) and len(args.models) > 1)
    return bi.resolve_cache_path(
        args.sync_cache,
        out_path,
        model_key=voting.safe_model_stem(model_key) if multi_model else model_key,
        multi_model=multi_model,
    )


def _sync_identity(model_key: str, agents) -> dict:
    """同步 sidecar 的模型身份：详细但脱敏的配置 + 提示词与配置表摘要。

    保留完整配置结构与非敏感值，便于事后排查为什么拒绝续跑；api_key、认证头与
    URL 账号/查询参数一律不落盘。Batch 与本地服务启停配置不属于同步请求身份。
    """
    cfg = agent_factory.load_model_config(model_key)
    agent_list = list(agents.values())
    policy = getattr(agent_list[0], "retry_policy", None) if agent_list else None
    return {
        "schema_version": sync_cache.SCHEMA_VERSION,
        "model": {
            "model_key": model_key,
            "model": cfg.get("model") or cfg.get("model_name"),
            "provider": cfg.get("model_provider") or cfg.get("provider"),
            "base_url": sync_cache.redact_url(cfg.get("base_url")),
            "temperature": tp.resolve(cfg, model_key=model_key),
            "generation": sync_cache.redact(agent_factory.disable_thinking_kwargs(cfg)),
            "structured_output": agent_factory.structured_output_mode(cfg, model_key),
            "prompt_cache": cfg.get("prompt_cache"),
        },
        "temperature_enabled": tp.enabled(),
        "prompt_cache_enabled": bool(config.PROMPT_CACHE_ENABLED),
        "configuration": sync_cache.redact_config(cfg),
        "policy": sync_cache.redact(policy),
        "materials": sync_cache.materials_fingerprint(agents),
    }


def _sync_sanitizer(model_key: str):
    """同步结果落盘前的脱敏器：配置里的秘密 + URL 账号/查询参数 + 常见密钥形态。"""
    cfg = agent_factory.load_model_config(model_key)
    secrets = sync_cache.sensitive_values(cfg)
    return lambda value: sync_cache.sanitize_result(value, secrets)
