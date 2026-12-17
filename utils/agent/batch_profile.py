# encoding: utf8

"""BatchProfile 与模型配置解析：判断某个模型是否/如何走原生 Batch API。

只负责把模型配置规范化成一个不可变的 BatchProfile，校验凭据引用、loopback 匿名
边界、协议与缓存家族；不发网络请求，也不在启动期解析真实密钥。
"""

from __future__ import annotations

import ipaddress
import json
from dataclasses import dataclass, field
from urllib.parse import urlsplit, urlunsplit

from annotate import prompt_cache as pc
from credentials_manage import model_config
from utils.agent import agents as agent_factory
from utils.agent import temperature_policy as tp
from utils.agent.batch_types import resolve_public

_NATIVE_BATCH_PROVIDERS = frozenset({"openai", "openrouter"})
"""默认支持 OpenAI 兼容 Batch API 的 provider 名。

不在表里的 provider（例如 deepseek）不会凭 provider 名猜测能力：要启用原生批处理，
必须在模型配置里显式写 `"batch": {...}`。猜错的代价是整批跑不起来，而不是慢一点。
"""


@dataclass
class BatchProfile:
    """一个模型配置对应的批处理能力与请求参数"""

    model_key: str
    provider: str
    model: str
    base_url: str
    api_key: str = field(default="", repr=False)
    """**已解析**的密钥，只在内存里短暂存在（``repr`` 不显示它）。

    正常路径留空：真实密钥由 ``credential`` 在第一次发请求时才解析（环境变量 >
    系统 Keyring），这样启动期预检、身份摘要和日志都接触不到它。仅过渡期的旧配置
    （只写了明文 ``api_key``）会把它填进来。
    """
    credential: str | None = None
    """凭据名引用（``credential`` / ``batch.credential``）。

    ``None`` 表示免认证端点，或旧配置改用了 ``api_key``。它不进 fingerprint：
    换密钥、换凭据名都不该让已提交的批次或同步缓存失效。
    """
    temperature: float | None = None
    """实际要发送的温度；None 表示不发送该字段（总开关关闭或配置缺失/非法）。

    默认不再补 0：0 是一个真实的采样值，把它当成“没配置”的占位会让关闭开关时
    仍然发出 temperature=0。
    """
    completion_window: str = "24h"
    protocol: str = "openai"
    """批量协议：openai = 上传 JSONL 文件再建批；openrouter = 直接内联 requests 数组

    两者的差别不只是请求体：OpenAI 从 `/files/{id}/content` 下载结果，OpenRouter 的
    `GET /batches/{id}` 直接返回 results。把协议显式记在 profile 上，客户端不按 provider
    名猜。
    """
    enabled: bool = False
    disabled_reason: str = ""
    extra: dict = field(default_factory=dict)
    proxy_mode: str = "env"
    """原生 Batch 的代理口径，与 agents.get_model 的 proxy 字段同一套语义：

    env = 沿用 requests 的环境代理；direct = 强制直连；url = 使用 proxy_url。
    原生 Batch 走裸 requests，不经过 langchain 的 http_client，所以必须在这里显式带上。
    """
    proxy_url: str | None = None
    cache_family: str = "none"
    """提示词缓存家族（见 prompt_cache.family_for_config）

    Batch 可以覆盖模型（``batch.model``），所以这一项按**实际送批的 model** 判断，
    不能沿用同步链路的模型配置名。只有 ``"anthropic"`` 才会在稳定前缀末尾加断点。
    """
    anonymous: bool = False
    """是否已在 ``batch_profile`` 里验证过「显式匿名 + loopback http(s)」端点。

    默认 False；只为 True 时客户端才直接使用 ``credentials.ANONYMOUS_KEY``，
    不在发请求时重新读取配置或解析凭据，避免后来添加的凭据/Keyring 改变匿名身份。
    它也不进 fingerprint：身份仍由冻结在 profile 里的模型与端点决定。
    """

    def describe(self) -> str:
        if self.enabled:
            return f"{self.model_key}（{self.provider}，{self.protocol}，{self.base_url}/batches）"
        return f"{self.model_key}：原生批处理不可用（{self.disabled_reason or '未配置'}）"

    def fingerprint(self) -> dict:
        """跨进程续跑要核对的模型身份（不含 api_key 与 credential）"""
        return {
            "model_key": self.model_key,
            "provider": self.provider,
            "model": self.model,
            "base_url": _fingerprint_base_url(self.base_url),
            "protocol": self.protocol,
            "temperature": self.temperature,
            "temperature_enabled": tp.enabled(),
            "completion_window": self.completion_window,
            "extra": json.dumps(self.extra, ensure_ascii=False, sort_keys=True),
        }


def _fingerprint_base_url(value: str) -> str:
    """身份签名里的 base_url：去掉账号、密码与查询参数

    `.meta.json` 会落盘这份签名，用于 --batch-resume 时核对是否同一模型；
    它只需要「同一个端点」的判断依据，不需要把 URL 里的凭据一起写进 sidecar。
    比对口径随之变成忽略账号/查询参数；地址真正换了主机或路径仍会拒绝续跑。
    """
    text = str(value or "")
    try:
        parts = urlsplit(text)
    except ValueError:
        return "<invalid-url>"
    if not parts.scheme or not parts.hostname:
        return text.split("?", 1)[0]
    netloc = parts.hostname
    try:
        if parts.port:
            netloc = f"{netloc}:{parts.port}"
    except ValueError:
        pass
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def _default_protocol(provider: str) -> str:
    """按 provider 选默认批量协议；显式 batch.protocol 可覆盖

    OpenAI 是文件式 Batch API；OpenRouter 是内联 requests 数组（没有文件上传）。
    把两者分开而不是硬套一种，是因为请求体与结果获取方式都不同。
    """
    return "openrouter" if provider == "openrouter" else "openai"


def _is_loopback_http_url(value: str) -> bool:
    """是否为合法 http/https URL 且主机是 localhost 或 loopback IP（含 IPv6）。

    显式匿名 Batch 的安全判定只看最终生效的 ``batch.base_url``：0.0.0.0 / ::、
    远端域名、非 http(s) scheme、带 userinfo、非法端口以及含空白/控制字符/反斜杠
    的 URL 都不算免认证本机端点。
    """
    text = str(value or "")
    if not text or text != text.strip():
        return False
    if "\\" in text or any(
        ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text
    ):
        return False
    try:
        parts = urlsplit(text)
        scheme = parts.scheme.lower()
        if scheme not in ("http", "https"):
            return False
        host = parts.hostname
        if not host:
            return False
        # 访问 port 触发非法端口校验（例如 :bad 或越界端口）。
        _ = parts.port
    except ValueError:
        return False
    if parts.username is not None or parts.password is not None:
        return False
    host = host.lower()
    if "%" in host:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _url_origin(value: str) -> tuple[str, str, int | None] | None:
    """规范化 URL 的 (scheme, host, port)，供匿名会话校验重定向是否同源。"""
    try:
        parts = urlsplit(str(value or ""))
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return None
    if not scheme or not host:
        return None
    if port is None:
        if scheme == "http":
            port = 80
        elif scheme == "https":
            port = 443
    return scheme, host, port


def _local_service_enabled(cfg: dict) -> bool:
    """模型条目是否声明了启用中的本地服务（见 extract/llm_screen/local_model_service.py）。"""
    raw = cfg.get("local_service")
    if raw is True:
        return True
    if isinstance(raw, dict):
        return bool(raw.get("enabled", True))
    return False


def batch_profile(model_key: str) -> BatchProfile:
    """读取并规范化某个模型的批处理配置（写错在启动时抛，不把错误留到跑批中段）

    优先级：
        1. 模型配置里的 `"batch"` 字段（false = 明确关闭；dict = 覆盖端点/模型等）；
        2. 启用中的 local_service 默认关闭：本地 vLLM 没有 /files、/batches；
        3. provider 属于 OpenAI/OpenRouter 时默认启用，端点取 base_url；
        4. 其余 provider 默认关闭，理由写进 disabled_reason。
    """
    factory = resolve_public("agent_factory", agent_factory)
    cfg = factory.load_model_config(model_key)
    # 与 agents.get_model 同一套取法：优先 model_provider，其次 provider。
    provider = str(cfg.get("model_provider") or cfg.get("provider") or "")
    # 原生 Batch 不走 langchain，必须把模型的 proxy 口径显式带过来，否则
    # models.json 里的 proxy=false / 显式代理不会作用于批量请求。
    proxy_mode, proxy_url = factory.proxy_policy(cfg, model_key)
    # 认证在这里只保留**引用**：启动预检、身份摘要和日志都拿不到真实密钥，
    # 真值由 NativeBatchClient 第一次发请求时才解析（环境变量 > 系统 Keyring）。
    ref = model_config.credential_ref(cfg, batch=True)
    credential = ref if isinstance(ref, str) else None
    legacy_key = ""
    if ref is model_config.UNSET:
        # 过渡期兼容：旧配置只有明文 api_key（batch.api_key 优先于模型 api_key）
        batch_cfg = cfg.get("batch")
        batch_key = batch_cfg.get("api_key") if isinstance(batch_cfg, dict) else None
        legacy_key = str(batch_key or cfg.get("api_key") or "")
    batch = cfg.get("batch")
    if batch is None and _local_service_enabled(cfg):
        # 本地 vLLM 只提供同步 OpenAI 兼容接口，没有 /files、/batches；
        # 不按 provider=openai 误探原生 Batch。需要时仍可显式写 "batch": {...}。
        return BatchProfile(
            model_key=model_key,
            provider=provider,
            model=str(cfg.get("model") or cfg.get("model_name") or ""),
            base_url=str(cfg.get("base_url") or ""),
            api_key=legacy_key,
            credential=credential,
            protocol=_default_protocol(provider),
            disabled_reason="本地 local_service 不提供原生 Batch API，改用同步并发",
            proxy_mode=proxy_mode,
            proxy_url=proxy_url,
        )
    if batch is False:
        return BatchProfile(
            model_key=model_key,
            provider=provider,
            model=str(cfg.get("model") or cfg.get("model_name") or ""),
            base_url=str(cfg.get("base_url") or ""),
            api_key=legacy_key,
            credential=credential,
            protocol=_default_protocol(provider),
            disabled_reason="模型配置里 batch 显式关闭",
            proxy_mode=proxy_mode,
            proxy_url=proxy_url,
        )
    if (
        batch is None
        and ref is None
        and not legacy_key
        and _is_loopback_http_url(str(cfg.get("base_url") or ""))
    ):
        # 免认证的本机端点（credential: null、指向 loopback、又没声明 local_service）：
        # 默认不走原生 Batch。provider=openai 时下面的默认分支会启用 Batch，但匿名端点
        # 没有可配置的凭据，强行要求配凭据会让「自己起一个本地 OpenAI 兼容服务」这种
        # 正常用法在 BATCH_MODE=auto 下直接启动失败。要真用匿名 Batch 就显式写
        # batch（最终生效的 batch.base_url 也必须是合法 loopback http(s) 端点）。
        return BatchProfile(
            model_key=model_key,
            provider=provider,
            model=str(cfg.get("model") or cfg.get("model_name") or ""),
            base_url=str(cfg.get("base_url") or ""),
            api_key="",
            credential=None,
            protocol=_default_protocol(provider),
            disabled_reason="免认证的本机端点默认不走原生 Batch（需要时显式配置 batch）",
            proxy_mode=proxy_mode,
            proxy_url=proxy_url,
        )
    if isinstance(batch, dict):
        enabled = bool(batch.get("enabled", True))
        base_url = str(batch.get("base_url") or cfg.get("base_url") or "")
        model = str(batch.get("model") or cfg.get("model") or cfg.get("model_name") or "")
        reason = "" if enabled else str(batch.get("reason") or "batch.enabled=false")
        completion = str(batch.get("completion_window") or "24h")
        protocol = str(batch.get("protocol") or _default_protocol(provider))
    elif provider in _NATIVE_BATCH_PROVIDERS:
        enabled = True
        base_url = str(cfg.get("base_url") or "")
        model = str(cfg.get("model") or cfg.get("model_name") or "")
        reason = ""
        completion = "24h"
        protocol = _default_protocol(provider)
    else:
        return BatchProfile(
            model_key=model_key,
            provider=provider,
            model=str(cfg.get("model") or cfg.get("model_name") or ""),
            base_url=str(cfg.get("base_url") or ""),
            api_key=legacy_key,
            credential=credential,
            protocol=_default_protocol(provider),
            disabled_reason=f"provider {provider!r} 未声明 batch 配置；如该端点兼容 OpenAI Batch，"
            '请在模型配置里加 "batch": {"enabled": true, "base_url": ...}',
            proxy_mode=proxy_mode,
            proxy_url=proxy_url,
        )
    base_url = base_url.rstrip("/")
    if enabled and not base_url:
        raise ValueError(f"模型 {model_key!r} 启用了批处理但 base_url 为空")
    anonymous = False
    if enabled and not (credential or legacy_key):
        # 显式 credential:null（顶层继承或 batch.credential:null 覆盖）且最终生效的
        # batch.base_url 是合法 loopback http(s) 端点时，才允许匿名 Batch；只看最终
        # URL，远端覆盖、0.0.0.0/::、local_service 标记或非法 scheme 都不能放行。
        # UNSET 表示字段缺失而不是显式匿名，走下面的报错分支。
        if ref is None and _is_loopback_http_url(base_url):
            anonymous = True
        else:
            # 不在这里解析密钥：那会把「凭据缺失」提前到启动预检，也会让 --help / 只读
            # 预检去读 Keyring。这里只校验配置里声明了认证方式；真解不出来时
            # NativeBatchClient 会带着修复建议明确报错。
            raise ValueError(
                f"模型 {model_key!r} 启用了批处理但没有配置凭据；请在模型配置或 batch 里写 "
                '"credential": "<凭据名>"'
            )
    if protocol not in ("openai", "openrouter"):
        raise ValueError(
            f"模型 {model_key!r} 的 batch.protocol 只能是 openai 或 openrouter，收到 {protocol!r}"
        )
    if enabled and protocol == "openrouter" and completion != "24h":
        raise ValueError(
            f"模型 {model_key!r} 用 OpenRouter 批量接口时 completion_window 只能是 24h，"
            f"收到 {completion!r}"
        )
    raw_extra = factory.disable_thinking_kwargs(cfg)
    # 同步链路会把 disable_thinking 合并进调用参数，原生 Batch 也会把摊平后的
    # extra 覆盖到请求体；其中 extra_body.model 同样能改变实际模型。先把参数摊平，
    # 再把 model 从 extra 中取出（避免请求体用未规范化的旧值二次覆盖），得到一个
    # 最终模型，供批次顶层、单项请求和缓存家族共同使用。
    extra = _flatten_extra(tp.strip_temperature(raw_extra))
    extra_model = extra.pop("model", None)
    if isinstance(extra_model, str) and extra_model.strip():
        model = extra_model.strip()
    cache_family = pc.family_for_config(cfg, model_override=model)
    if cache_family in ("qwen", "explicit") and pc.is_qwen_explicit_model(model):
        # 千问官方文档明确：Batch File 折扣不与上下文缓存折扣叠加。批处理请求里
        # 不带 cache_control，避免一个不会生效的断点；同步回退仍按 agent 的家族注入。
        cache_family = "none"
    return BatchProfile(
        model_key=model_key,
        provider=provider,
        model=model,
        base_url=base_url,
        api_key=legacy_key,
        credential=credential,
        anonymous=anonymous,
        temperature=tp.resolve(cfg, model_key=model_key),
        completion_window=completion,
        protocol=protocol,
        enabled=enabled,
        disabled_reason=reason,
        extra=extra,
        proxy_mode=proxy_mode,
        proxy_url=proxy_url,
        # Batch 可能把模型换成 batch.model；缓存家族必须按真正送批的那个标识判断。
        cache_family=cache_family,
    )


def _flatten_extra(raw: dict | None) -> dict:
    """把 disable_thinking 的 {extra_body: {...}} / {reasoning: {...}} 摊平进请求体

    原生 HTTP 请求没有 langchain 的 extra_body 包装：deepseek 要 `{"thinking": ...}`，
    OpenRouter 要 `{"reasoning": ...}`，都直接放在 body 顶层。
    """
    out: dict = {}
    for key, value in (raw or {}).items():
        if key == "extra_body" and isinstance(value, dict):
            out.update(value)
        else:
            out[key] = value
    return out
