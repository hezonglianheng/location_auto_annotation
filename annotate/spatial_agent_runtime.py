# encoding: utf8

"""空间语义 agent 的运行时基础设施：请求预算、调用统计、模型开始探针与异常。

从 spatial_agents.py 拆出，保持原有对象身份：原模块重新导出这里的全部名字，
ContextVar 等全局状态只在本文档定义一份。
"""

import contextvars
import threading

from langchain_core.callbacks import BaseCallbackHandler

from annotate import token_usage as tu
from utils.agent import sync_cache


_FIRST_ERROR_CHARS = 200
"""调用失败时留给第一个例外 repr 的字符数（见 BaseAgent._invoke）

与 _reply_digest 同一个口径：够认出是哪一类失败（403 区域限制、超时、连不上……），
又不至于把整个响应头搬进汇总。完整的那份仍在各条记录的 status_reason 里。
"""


def _first_error_text(exc: BaseException) -> str:
    """首个失败原因的脱敏摘要。

    ``first_error`` 会随 agent_stats 写进 .summary.json；SDK 的异常文本有时会把
    请求头连同 Bearer 令牌一起带出来，所以这里先脱敏（含本进程解析过的密钥）再截断。
    """
    return sync_cache.redact_text(repr(exc))[:_FIRST_ERROR_CHARS]


class RequestBudgetExceeded(RuntimeError):
    """请求预算用完，这一问不再发出（A3）

    预算分两层，各防一件事（见 config.CANDIDATE_MAX_REQUESTS 与 config.BATCH_MAX_REQUESTS）：
    候选预算防「同一问按候选数放大重试」，整批预算防「候选乘记录没有上限」。达到上限时
    **抛出而不是无限重试**：各 agent 的 run() 本来就兜异常，于是这条记录如实记成 error/未知
    并转入人工复核（见 spatial_graphs.pair_admission 的 review_required），而不是静默吞掉
    一批请求费。

    它与接口失败的区别只在原因，不在处置：两者都进同一条复核通道，记录里都看得见。
    """


class BatchRequestBudget:
    """整批请求预算：所有 agent 共用一份，按请求预约名额计（见 config.BATCH_MAX_REQUESTS）

    与候选预算（BaseAgent.max_requests + budget_scope）分工不同：候选预算是有作用域的，
    只在一段 graph.invoke（= 一条候选状态）内累计；整批预算没有作用域，跑批从头到尾一份。
    两者都在**发请求之前**检查，且与「占名额」在同一把锁里完成，多个 worker 同时抢最后
    一个名额时不会一起越过去。
    """

    def __init__(self, max_requests: int | None = None):
        # 与 BaseAgent.max_requests 同一套口径：0 或负数表示不限
        self.max_requests = None if not max_requests or max_requests < 0 else int(max_requests)
        self.requests = 0  # 已预约名额：同步开始前/Batch 登记时占用，不是同步开始 callback 数
        self.exceeded = 0  # 因整批预算而未发出的调用数
        self._lock = threading.Lock()

    def reserve(self, agent_name: str) -> None:
        """占一个整批名额；没有名额了就抛 RequestBudgetExceeded（调用方负责记账）"""
        with self._lock:
            if self.max_requests is not None and self.requests >= self.max_requests:
                self.exceeded += 1
                raise RequestBudgetExceeded(
                    f"整批已达请求预算 {self.max_requests} 次，本次不再发请求（{agent_name} 这一问未发出）"
                )
            self.requests += 1

    def release(self) -> None:
        """回退一次已占用的整批名额（候选预算随后拒绝时用，避免白扣整批预算）"""
        with self._lock:
            if self.requests > 0:
                self.requests -= 1


class _BudgetScope:
    """一条候选的预算作用域：按 agent 实例各记一份已发出的调用数（见 BaseAgent.budget_scope）

    计数挂在**一个跨线程共享的对象**上，而不是线程本地变量：langgraph 的同步节点并不在
    调用 graph.invoke 的那个线程里跑，而是由 BackgroundExecutor 提交到线程池（它只复制
    contextvars，不复制 threading.local）。作用域本身用 ContextVar 下发（见 _CURRENT_BUDGET），
    复制到节点线程的上下文里的是这个对象的引用，于是各节点对计数的增减彼此可见。
    同一候选的几个节点也可能并行跑，所以取名额要过 _lock。
    """

    def __init__(self):
        self.requests: dict[object, int] = {}
        self._lock = threading.Lock()

    def reserve(self, agent, limit: int | None) -> bool:
        """占一个候选名额；limit 为 None 表示不限。返回 False 表示这条候选已超预算"""
        if limit is None:
            return True
        with self._lock:
            used = self.requests.get(agent, 0)
            if used >= limit:
                return False
            self.requests[agent] = used + 1
            return True

    def release(self, agent) -> None:
        """回退一次候选名额（整批预算随后拒绝时用，避免白扣候选预算）"""
        with self._lock:
            used = self.requests.get(agent, 0)
            if used > 0:
                self.requests[agent] = used - 1


_CURRENT_BUDGET: contextvars.ContextVar[_BudgetScope | None] = contextvars.ContextVar(
    "spatial_agents_budget_scope", default=None
)
"""当前线程/节点所处的那条候选的预算作用域（None = 不在任何候选作用域内）"""


class _InvocationMetrics:
    """一次 run 的调用账，不用实例全局统计作差（并发时会串入别的记录）。"""

    def __init__(self, agent):
        self.agent = agent
        self.values = {"llm_calls": 0, "requests": 0, "cache_hits": 0, "batch_hits": 0}
        self.lock = threading.Lock()

    def add(self, **counts) -> None:
        with self.lock:
            for name, count in counts.items():
                self.values[name] += count

    def snapshot(self) -> dict:
        with self.lock:
            return dict(self.values)


_CURRENT_INVOCATION_METRICS = contextvars.ContextVar("spatial_agent_invocation_metrics", default=None)

# 一次业务调用是否真正进入了同步链路。Batch 命中只回放结果，不会翻转这个标记；
# 同步 sidecar 只允许写入 used=True 的结果，避免把原生 Batch 的答案混进同步缓存。
_SYNC_EXECUTION: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "spatial_agent_sync_execution", default=None
)


class _ModelStartProbe(BaseCallbackHandler):
    """首个模型开始使用已预留名额，内部后续调用在开始之前另约预算。

    LangChain 默认吞掉 callback 异常；raise_error 必须为 True，否则预算拒绝后仍会发请求。
    run_inline 让异步 callback 也在当前调用链内执行，不把预算检查丢到后台。

    同一次底层 invoke 的每个模型结束事件都带 usage（含工具往返与结构修复），由
    ``on_llm_end`` 按 run_id 去重后交给调用方累计。为什么不在 invoke 返回后遍历 messages：
    失败重试的那几次请求不会留在最终 messages 里，却照样计费；逐个 run_id 记账才能既覆盖
    它们、又不重复。超时/连接中断走 ``on_llm_error``，只记一条「缺用量」——回复丢了，
    拿不到 token，但这次请求可能已经计费，不能假装没发生。
    """

    raise_error = True
    run_inline = True

    def __init__(self, reserve_next, note_start, record_usage=None):
        self.reserve_next = reserve_next
        self.note_start = note_start
        self.record_usage = record_usage
        self.starts = 0
        self.lock = threading.Lock()
        self._started: set = set()
        """已真正开始的模型 run（预算拒绝发生在加入之前，不能当成「发出去没成」）"""
        self._accounted: set = set()
        """已记过用量的 run（结束事件与错误事件共用，避免同一次调用记两笔）"""

    def on_chat_model_start(self, serialized=None, messages=None, *, run_id=None, **kwargs):
        with self.lock:
            internal = self.starts > 0
            if internal:
                self.reserve_next()
            self.note_start(internal)
            self.starts += 1
            if run_id is not None:
                self._started.add(run_id)

    def _claim(self, run_id) -> bool:
        """认领一次记账；同一 run 只允许记一次（run_id 缺失时无法去重，照记）"""
        with self.lock:
            if run_id is None:
                return True
            if run_id in self._accounted:
                return False
            self._accounted.add(run_id)
            return True

    def on_llm_end(self, response, *, run_id=None, **kwargs):
        if self.record_usage is None or not self._claim(run_id):
            return
        self.record_usage(tu.from_llm_result(response))

    def on_llm_error(self, error, *, run_id=None, **kwargs):
        """发出去但没拿到回复（超时、连接中断、可恢复 5xx）：记一条缺用量

        这类调用可能已经产生服务端费用，但 reply 丢了，拿不到 usage。记成 ``usage_missing``
        而不是零，收尾时才能看出「有几次请求没有账」。请求前的预算拒绝不会走到这里：
        它发生在 ``on_chat_model_start`` 里，run_id 尚未加入 ``_started``。
        """
        if self.record_usage is None or run_id is None:
            return
        with self.lock:
            started = run_id in self._started
        if not started or not self._claim(run_id):
            return
        self.record_usage(None)


class StructuredOutputMissing(RuntimeError):
    """模型这一轮没给出结构化输出，拿不到可用的判定

    这不是「调用失败」，但在本框架里必须当成失败抛出来：langchain 的 ToolStrategy 只在模型
    这一轮**带了 tool call** 时才解析结构化输出，模型只回一段自然语言时它既不报错也不重试，
    而是让子图正常结束、把 structured_response 显式写成 None（见 factory 里 _build_commands
    的 has_structured_output 分支）。也就是说「拿不到判定」是一条**正常返回**的路径。

    而各 agent 的 run() 只兜异常（try 包住 _invoke，返回值却在 try 之外解引用），真让
    _invoke 返回 None 的话 except 永远等不到：AttributeError 会穿透图节点、经 pool.map
    冒回跑批入口，一条记录出事带走整批（见 BaseAgent._invoke）。所以在 _invoke 这一处把它
    转成异常，各个 agent 既有的兜底路径就都生效了——reality 记 error 后放行、semantic 记
    error 后被 semantic 闸门拦下、schema/judge 记 error，各自的下游都早已按 None 处理。
    """


def _reply_digest(messages: list) -> str:
    """模型最后一条回复的摘要，用作 StructuredOutputMissing 的说明

    取结构化输出的正常路径下，最后一条消息就是那次工具调用（content 为空、tool_calls 非空）；
    出岔子时它是模型用自然语言写的一段话——正常路径下这句话落不了盘（落盘的只有解析出来的
    字段），所以出岔子时它是事后唯一能查的东西，值得随异常一起记进记录。截断到 200 字：
    够认出「它在用自然语言作答」，又不至于把整段推理塞进每条记录。
    """
    if not messages:
        return "模型一条消息都没回"
    last = messages[-1]
    calls = [call.get("name") for call in (getattr(last, "tool_calls", None) or [])]
    text = " ".join(str(getattr(last, "content", "") or "").split())
    if len(text) > 200:
        text = text[:200] + "…"
    return f"最后一条回复：工具调用 {calls or '无'}，正文 {text or '（空）'}"
