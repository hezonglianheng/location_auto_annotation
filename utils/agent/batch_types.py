# encoding: utf8

"""批量推理的共享类型：异常、常量、请求键与数据模型。

这里只放与 provider 协议无关、且被配置解析/客户端/会话共同引用的定义，避免
``BatchPending`` 等类型在不同模块各有一份、导致 ``except`` 匹配不上或状态双份。
"""

from __future__ import annotations

import hashlib
import json
import sys
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

from pydantic import BaseModel

from annotate import prompt_cache as pc
from annotate import token_usage as tu
from utils.agent import temperature_policy as tp

if TYPE_CHECKING:
    from utils.agent.batch_profile import BatchProfile
    from utils.agent.batch_session import BatchSession

TOOL_NAME = "submit_verdict"
"""原生 Batch 请求里强制调用的结构化输出工具名（与 ToolStrategy 的机制对齐）"""


def resolve_public(name: str, default):
    """优先取 ``batch_inference`` 门面上的同名属性，保留 monkeypatch 兼容语义。

    测试/调用方可能 ``patch.object(batch_inference, "NativeBatchClient", ...)`` 或
    替换 ``TOOL_NAME``/``agent_factory``；内部模块若只引用自己模块里的副本就看不到
    这些补丁。在运行期从已加载的门面模块取属性即可保证只有一处公开状态。
    """
    module = sys.modules.get("utils.agent.batch_inference")
    if module is not None and hasattr(module, name):
        return getattr(module, name)
    return default


class BatchUnavailable(RuntimeError):
    """当前模型/端点没有可用的原生批量入口，调用方应回退同步执行"""


class BatchTimeout(RuntimeError):
    """等待原生 batch 完成超时；batch ID 已落盘，可带 --batch-resume 继续收"""

    def __init__(self, message: str, job: "BatchJob | None" = None):
        super().__init__(message)
        self.job = job


class AnonymousBatchRedirectBlocked(RuntimeError):
    """匿名 Batch 的 loopback 会话拒绝跨源重定向，避免把请求体/提示词发往远端"""


class BatchPending(BaseException):
    """图重放到需要模型的节点时抛出：这一问已登记进当前波次，等整批结果回来再重放

    刻意继承 BaseException：各 agent 的 run() 用 `except Exception` 兜底单条失败，
    BatchPending 若被它们吞掉，就会变成一条假的 error 结果，图也走不到下一波。
    """

    def __init__(self, agent_name: str, key: str):
        super().__init__(f"{agent_name} 的请求已进入批处理波次（{key}）")
        self.agent_name = agent_name
        self.key = key


class BatchPendingGroup(BatchPending):
    """一次节点里 a/b 两侧都待发时，把两个 pending 一起抛出去

    agent_node 用它对两侧各跑一次：只收集、不返回结果，避免「先 pending 的那一侧
    把另一侧挡住」，否则 semantic/feature/schema 每个节点都要多花一波。
    """

    def __init__(self, pending: list[BatchPending]):
        super().__init__(pending[0].agent_name if pending else "batch", pending[0].key if pending else "")
        self.items = list(pending)


_CURRENT_BATCH: ContextVar["BatchSession | None"] = ContextVar("spatial_batch_session", default=None)
"""当前波次使用的 BatchSession（None = 不在批处理里，走同步调用）"""


def current_session() -> "BatchSession | None":
    return _CURRENT_BATCH.get()


def schema_fingerprint(model: type[BaseModel] | None) -> str:
    """结构化输出模型的稳定指纹；没有模型时返回空串

    用规范化的 JSON Schema（键排序、固定分隔符）求和，而不是类名或对象地址：
    同一份业务契约必须得到同一个键，字段顺序或运行进程变化都不该影响续跑命中。
    """
    if model is None:
        return ""
    schema = model.model_json_schema()
    canonical = json.dumps(schema, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def agent_schema_key(agent) -> str:
    """取 agent 当前结构化输出模型的指纹；没有输出模型的替身返回空串"""
    key_fn = getattr(agent, "schema_key", None)
    if callable(key_fn):
        return str(key_fn())
    model_fn = getattr(agent, "response_model", None)
    return schema_fingerprint(model_fn()) if callable(model_fn) else ""


def item_key(
    agent_name: str, content: str, system_prompt: str = "", schema: str = ""
) -> str:
    """一条请求的稳定键：agent 名 + system prompt + 输出 schema 指纹 + 完整 user message

    system prompt 与输出 schema 都进键，是为了让 `--batch-resume` 在提示语/类别表/
    结构化输出模型改过之后不会把旧结果回放进来：同一句话配不同的业务契约，本来就不是
    同一个问题。尤其是旧 schema 被后端拒绝后写下的失败项，若不换键就会在升级后续跑时
    被永久复用。模型名由会话隔离（一个模型一个 BatchSession），所以不重复放进键里。

    ``schema`` 为空时省略该段，三参调用仍与旧版逐字节同键（供没有输出模型的替身/
    旧调用方使用）；真实 agent 都经 ``agent_item_key`` 传入非空指纹。
    """
    parts = [agent_name, system_prompt]
    if schema:
        parts.append(schema)
    parts.append(content)
    digest = hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()
    return digest[:32]


def agent_item_key(agent, content: str) -> str:
    """按 agent 当前的 system prompt 与输出 schema 计算请求键（所有调用点共用）"""
    return item_key(
        str(getattr(agent, "NAME", type(agent).__name__)),
        content,
        str(getattr(agent, "system_prompt", "") or ""),
        agent_schema_key(agent),
    )


@dataclass
class BatchItem:
    """一条待发请求（与具体 provider 无关）"""

    key: str
    agent_name: str
    system_prompt: str
    content: str
    response_model: type[BaseModel] | None = None
    sync_call: Callable[[], tuple[dict | None, str | None]] | None = None
    native: bool = True
    """False = 这条只能同步跑（例如 deep feature agent 的工具回合），不送原生 Batch"""
    on_usage: Callable[[dict | None], None] | None = None
    """收到批量结果时把 usage 交给所属 agent 累计（见 BatchSession.add）

    解析失败也可能已经计费，所以必须在 parse_response 校验之前调用。同步回退的用量由
    ``_invoke_sync`` 的回调记账，这里不再重复。
    """

    def request_body(self, profile: "BatchProfile") -> dict:
        """OpenAI 兼容 chat.completions 请求体（结构与同步链路的 ToolStrategy 对齐）

        user content 与同步链路共用 ``prompt_cache.user_content``，system 共用
        ``prompt_cache.system_blocks``：Claude 模型在稳定前缀与 system 末尾各得到一个
        ``cache_control`` 断点，其余模型仍是普通字符串。两条链路各写一份的话，迟早出现
        「同步命中了、Batch 没命中」。
        """
        tool_name = resolve_public("TOOL_NAME", TOOL_NAME)
        body: dict[str, Any] = {
            "model": profile.model,
            "messages": [
                {"role": "system", "content": pc.system_blocks(self.system_prompt, profile.cache_family)},
                {"role": "user", "content": pc.user_content(self.content, profile.cache_family)},
            ],
        }
        # 总开关关闭时任何来源都不写；开启时只写已经解析出的有效数值。
        if tp.enabled() and profile.temperature is not None:
            body["temperature"] = profile.temperature
        if self.response_model is not None:
            schema = self.response_model.model_json_schema()
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool_name,
                        "description": "按给定的结构化字段返回本次判断结果",
                        "parameters": schema,
                    },
                }
            ]
            body["tool_choice"] = {"type": "function", "function": {"name": tool_name}}
        body.update(tp.strip_temperature(profile.extra))
        return body

    def parse_response(self, body: dict, *, record_usage: bool = True) -> dict:
        """从一条 chat.completion 结果里取出结构化判定并校验

        优先读强制工具调用的 arguments（与同步 ToolStrategy 同一形状）；
        个别兼容网关会忽略 tool_choice 而把 JSON 放在 content 里，也接受。

        用量先记、解析后做：批量项可能因为结构化输出不合格而失败，但这次请求的 token
        已经花掉了。只记成功项的用量会把失败重试的成本从账上抹掉。

        ``record_usage=False`` 用于 ``--batch-resume`` 收**上一次进程已受理**的旧批：
        那些 token 属于上一轮，计进本轮会把「本次新增花费」说多。
        """
        if not isinstance(body, dict):
            raise ValueError(f"批量结果不是 JSON 对象：{body!r}")
        if record_usage and self.on_usage is not None:
            self.on_usage(tu.normalize_usage(body.get("usage")))
        if body.get("error"):
            raise RuntimeError(f"接口返回错误：{body['error']}")
        choices = body.get("choices") or []
        if not choices:
            raise ValueError("批量结果里没有 choices")
        message = choices[0].get("message") or {}
        payload: Any = None
        calls = message.get("tool_calls") or []
        if calls:
            function = (calls[0] or {}).get("function") or {}
            payload = function.get("arguments")
        if payload is None:
            legacy = message.get("function_call") or {}
            payload = legacy.get("arguments")
        if payload is None:
            payload = message.get("content")
        if isinstance(payload, str):
            text = payload.strip()
            if text.startswith("```"):
                text = text.strip("`")
                if text.lower().startswith("json"):
                    text = text[4:]
                text = text.strip()
            payload = json.loads(text)
        if not isinstance(payload, dict):
            raise ValueError(f"结构化输出不是 JSON 对象：{payload!r}")
        if self.response_model is None:
            return payload
        return self.response_model.model_validate(payload).model_dump()


@dataclass
class BatchJob:
    """一个已受理的原生 batch（落盘时只存这几个字段，不存 API key）"""

    batch_id: str
    keys: list[str]
    input_file_id: str = ""
    output_file_id: str = ""
    error_file_id: str = ""
    status: str = "submitted"
    created_at: float = 0.0
    protocol: str = "openai"
    results: list | None = field(default=None, repr=False)
    """OpenRouter 的 results 内联在 GET /batches/{id} 里；不落盘（可能很大），续跑时重新拉"""

    def to_dict(self) -> dict:
        return {
            "batch_id": self.batch_id,
            "keys": list(self.keys),
            "input_file_id": self.input_file_id,
            "output_file_id": self.output_file_id,
            "error_file_id": self.error_file_id,
            "status": self.status,
            "created_at": self.created_at,
            "protocol": self.protocol,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "BatchJob":
        return cls(
            batch_id=str(data.get("batch_id") or ""),
            keys=[str(key) for key in data.get("keys") or []],
            input_file_id=str(data.get("input_file_id") or ""),
            output_file_id=str(data.get("output_file_id") or ""),
            error_file_id=str(data.get("error_file_id") or ""),
            status=str(data.get("status") or "submitted"),
            created_at=float(data.get("created_at") or 0.0),
            protocol=str(data.get("protocol") or "openai"),
        )
