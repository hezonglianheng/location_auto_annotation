# encoding: utf8

"""评测推理身份与公开摘要：模型信息白名单、配置指纹、续跑身份和生成策略。

这里只输出固定白名单与不可逆摘要；敏感凭据只参与脱敏后的配置摘要，
绝不复制到公开报告，也不把 Batch payload 当成同步传输后端。
"""

from __future__ import annotations

from utils.settings import config
from utils.agent import sync_cache
from utils.agent import temperature_policy as tp
from credentials_manage import model_config as model_config_module
from evaluate.evaluate_infer_core import (
    ModelSpec,
    _digest,
    redact_url,
    sanitize_text,
)

_SAFE_GENERATION_PATHS = frozenset({
    "max_tokens", "max_completion_tokens", "max_output_tokens",
    "reasoning_max_tokens", "top_p", "top_k", "seed", "stop",
    "reasoning_effort", "effort", "enable_thinking", "thinking_budget",
    "reasoning.max_tokens", "reasoning.effort", "reasoning.enabled",
    "extra_body.max_tokens", "extra_body.max_completion_tokens",
    "extra_body.max_output_tokens", "extra_body.thinking.type",
    "extra_body.thinking.budget_tokens",
    "extra_body.chat_template_kwargs.enable_thinking",
    "extra_body.reasoning.effort",
})
"""完整点分路径白名单；不按叶子键名判断，避免未知祖先夹带秘密。"""


def _scalar(value) -> bool:
    if isinstance(value, (str, bool, int, float)) or value is None:
        return True
    return isinstance(value, list) and all(
        isinstance(item, (str, bool, int, float)) or item is None for item in value)


def _flatten_generation(value: dict, prefix: str = "") -> tuple[dict, bool]:
    result, unpublished = {}, False
    for key, item in value.items():
        name = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(item, dict):
            nested, hidden = _flatten_generation(item, name)
            result.update(nested)
            unpublished = unpublished or hidden
        elif name in _SAFE_GENERATION_PATHS and _scalar(item):
            result[name] = item
        else:
            unpublished = True
    return result, unpublished


def public_generation(cfg: dict) -> dict:
    """把实际生效的思考/生成策略压缩成固定安全字段；未知参数只标记存在。"""
    from utils.agent.agents import disable_thinking_kwargs

    configured = cfg.get("disable_thinking")
    source = "default" if configured is None else "explicit_empty" if configured == {} else "override"
    fields, unpublished = _flatten_generation(tp.strip_temperature(disable_thinking_kwargs(cfg)))
    return {
        **fields,
        "thinking_policy_source": source,
        "has_unpublished_parameters": unpublished,
    }


def public_request_policy(policy: dict) -> dict:
    """请求策略固定白名单；不把任意扩展字段带入公开结果。"""
    return {
        "timeout_seconds": policy.get("timeout"),
        "max_retries": policy.get("max_retries"),
        "backoff_seconds": policy.get("backoff_seconds"),
        "backoff_max_seconds": policy.get("backoff_max_seconds"),
        "jitter_seconds": policy.get("jitter_seconds"),
    }


def actual_mode(batch_mode: str, outcome) -> str:
    if outcome is None or not outcome.plan.requests:
        return "not_executed"
    if outcome.batch is None:
        return "sync"
    return str(outcome.batch.get("mode") or "native")


def public_model_info(
    spec: ModelSpec, *, batch_mode: str, actual_mode: str | None = None,
) -> dict:
    """报告中的模型/调用摘要：固定字段，不复制 cfg 或 batch.extra。"""
    cfg, batch = spec.cfg, spec.batch
    use_native = batch is not None and batch.enabled and (
        actual_mode in ("native", "mixed")
        or (actual_mode is None and batch_mode != "off")
    )
    model = (batch.model if use_native and batch.model else
             cfg.get("model") or cfg.get("model_name") or "")
    provider = (batch.provider if use_native and batch.provider else
                cfg.get("model_provider") or cfg.get("provider") or "")
    # 同步链路与原生请求都会在基础 kwargs 之后合并额外调用参数；复现摘要取最终值。
    if use_native:
        override = batch.extra
    else:
        from utils.agent.agents import disable_thinking_kwargs

        override = disable_thinking_kwargs(cfg)
    # 报告只展示“实际发送”的温度：总开关关闭时一律 None；开启时取与请求相同的
    # 单一来源（同步=顶层配置，原生=BatchProfile），不在这里重复告警。
    temperature: float | None = None
    if tp.enabled():
        if use_native and batch is not None:
            temperature = batch.temperature
        else:
            temperature = tp.coerce(cfg.get("temperature"))
    if isinstance(override.get("model"), str) and override["model"].strip():
        model = override["model"]
    # 只有同步构造会合并 model_provider；native extra 仅是请求体字段，
    # 不能把 payload 里的 provider 当成实际传输后端。
    if not use_native and isinstance(override.get("model_provider"), str):
        provider = override["model_provider"]
    batch_endpoint = ""
    if batch is not None and batch.enabled:
        batch_endpoint = f"{redact_url(batch.base_url).rstrip('/')}/batches"
    return {
        "config_key": spec.key,
        "provider": str(provider),
        "model_name": str(model),
        "endpoint": redact_url(cfg.get("base_url")),
        "temperature": temperature,
        "temperature_enabled": tp.enabled(),
        "proxy_mode": spec.proxy_mode,
        "request": public_request_policy(spec.policy),
        "batch": {
            "enabled": bool(batch.enabled) if batch is not None else False,
            "protocol": batch.protocol if batch is not None else None,
            "endpoint": batch_endpoint,
            "disabled_reason": sanitize_text(batch.disabled_reason, cfg) if batch is not None else "",
        },
    }


def _batch_profile_identity(profile) -> str:
    return _digest({
        "model_key": profile.model_key, "provider": profile.provider, "model": profile.model,
        "base_url": profile.base_url, "protocol": profile.protocol,
        "temperature": profile.temperature, "temperature_enabled": tp.enabled(),
        "completion_window": profile.completion_window,
        "extra": profile.extra, "enabled": profile.enabled,
        "proxy_mode": profile.proxy_mode, "proxy_url": profile.proxy_url,
    })


def safe_batch_meta(profile, cfg: dict | None = None) -> dict:
    """共享 BatchSession 的 .meta.json：只留公开摘要和不可逆签名。"""
    return {
        "schema_version": 1,
        "model_key": profile.model_key,
        "provider": profile.provider,
        "model": profile.model,
        "endpoint": redact_url(profile.base_url),
        "protocol": profile.protocol,
        "temperature": profile.temperature,
        "temperature_enabled": tp.enabled(),
        "completion_window": profile.completion_window,
        "enabled": bool(profile.enabled),
        "disabled_reason": sanitize_text(profile.disabled_reason, cfg),
        "signature": _batch_profile_identity(profile),
    }


class SafeBatchProfile:
    """把写 .meta.json 时调用的 fingerprint() 换成安全摘要，其余参数原样代理。"""

    def __init__(self, profile, cfg: dict | None = None):
        self._profile = profile
        self._cfg = cfg

    def __getattr__(self, name):
        return getattr(self._profile, name)

    def fingerprint(self) -> dict:
        return safe_batch_meta(self._profile, self._cfg)


def private_model_identity(spec: ModelSpec) -> str:
    """不可见的运行配置摘要：用于续跑校验，不写回报告。

    认证字段（``api_key`` / ``credential`` / ``batch.credential``）整体剔除：
    换密钥、换凭据名都不该让旧评测快照失效；换模型、端点、生成参数仍会拒绝续跑。
    """
    cfg = model_config_module.strip_credentials(spec.cfg)
    batch = None
    if spec.batch is not None:
        batch = {
            "model_key": spec.batch.model_key, "provider": spec.batch.provider,
            "model": spec.batch.model, "base_url": spec.batch.base_url,
            "protocol": spec.batch.protocol, "temperature": spec.batch.temperature,
            "temperature_enabled": tp.enabled(),
            "completion_window": spec.batch.completion_window,
            "extra": spec.batch.extra, "enabled": spec.batch.enabled,
            "proxy_mode": spec.batch.proxy_mode, "proxy_url": spec.batch.proxy_url,
        }
    return _digest({
        "cfg": cfg,
        "policy": spec.policy,
        "proxy_mode": spec.proxy_mode,
        "temperature_enabled": tp.enabled(),
        "batch": batch,
    })


def pipeline_private_identity(pipeline, spec: ModelSpec) -> str:
    return _digest({"pipeline": pipeline, "configuration": private_model_identity(spec)})


def _sync_structured_output(spec: ModelSpec) -> str:
    """同步链路实际使用的结构化输出策略；与 agents 工厂共用同一份配置规则。"""
    try:
        from utils.agent.agents import structured_output_mode
        return f"{structured_output_mode(spec.cfg, spec.key)}_strategy"
    except Exception:  # noqa: BLE001 —— 配置错误会在模型调用处另行报告
        return "unknown"


def sync_model_identity(spec: ModelSpec, agents) -> dict:
    """同步 sidecar 的身份：不掺入 Batch 或本地服务启停配置。

    身份保留脱敏后的详细配置结构（键名、非敏感值、生成参数、请求策略都能逐字段
    对比），敏感值统一为 ``<redacted>``，base_url 去掉账号与查询参数。因此换密钥
    不会让旧结果失效；换模型、端点、温度、结构化输出策略或提示材料会拒绝续跑。
    """
    from utils.agent.agents import disable_thinking_kwargs

    cfg = spec.cfg
    return {
        "schema_version": sync_cache.SCHEMA_VERSION,
        "model": {
            "model_key": spec.key,
            "model": cfg.get("model") or cfg.get("model_name"),
            "provider": cfg.get("model_provider") or cfg.get("provider"),
            "base_url": sync_cache.redact_url(cfg.get("base_url")),
            "temperature": tp.resolve(cfg, model_key=spec.key),
            "generation": sync_cache.redact(disable_thinking_kwargs(cfg)),
            "structured_output": _sync_structured_output(spec),
            "prompt_cache": cfg.get("prompt_cache"),
        },
        "temperature_enabled": tp.enabled(),
        "prompt_cache_enabled": bool(config.PROMPT_CACHE_ENABLED),
        "configuration": sync_cache.redact_config(cfg),
        "policy": sync_cache.redact(spec.policy),
        "proxy_mode": spec.proxy_mode,
        "materials": sync_cache.materials_fingerprint(agents),
    }


def public_reproducibility(
    spec: ModelSpec, pipeline: dict | None, *, batch_mode: str, workers: int,
    poll_seconds: float, timeout_seconds: float, chunk_size: int, outcome,
) -> dict:
    """执行与调用参数：让外部知道实际走的是同步、回退还是原生 Batch。"""
    actual = actual_mode(batch_mode, outcome)
    fallback_reason = None
    if outcome is not None and actual in ("fallback", "mixed") and outcome.batch_error:
        fallback_reason = sanitize_text(outcome.batch_error, spec.cfg)
    agents = ((pipeline or {}).get("materials") or {}).get("agents") or {}
    retry_flags = {name: item.get("policy", {}).get("allow_structured_retry")
                   for name, item in agents.items()}
    budgets = {name: {"max_requests": item.get("policy", {}).get("max_requests"),
                      "batch_max_requests": item.get("policy", {}).get("batch_max_requests")}
               for name, item in agents.items()}
    sync_output = _sync_structured_output(spec)
    if actual == "native":
        structured_output = "native_batch_tool"
    elif actual == "mixed":
        # mixed 里原生 Batch 项仍用工具 schema；同步回退项的实际情况另记。
        structured_output = "native_batch_tool"
    elif actual == "not_executed":
        structured_output = None
    else:
        structured_output = sync_output
    invocation = {
        "structured_output": structured_output,
        "strict_native": actual in ("native", "mixed"),
        "allow_structured_retry": retry_flags,
        "request_budget": budgets,
    }
    if actual == "mixed":
        invocation["structured_output_components"] = {
            "native": "native_batch_tool",
            "sync": sync_output,
        }
    return {
        "execution": {
            "requested_batch_mode": batch_mode,
            "actual_mode": actual,
            "fallback_reason": fallback_reason,
            "workers": workers,
            "batch_poll_seconds": poll_seconds,
            "batch_timeout_seconds": timeout_seconds,
            "batch_chunk_size": chunk_size,
        },
        "invocation": invocation,
        "generation": public_generation(spec.cfg),
        "configuration_fingerprint": private_model_identity(spec),
    }
