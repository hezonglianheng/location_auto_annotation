# encoding: utf8

"""空间语义 agent 的公共基类 BaseAgent：构造期配置、LLM 调用、重试与缓存。

从 spatial_agents.py 拆出；公开类身份与原模块一致，原模块重新导出同一对象。
"""

import copy
import threading
import time
import warnings
from contextlib import contextmanager
from pathlib import Path

from langchain.agents.structured_output import ToolStrategy
from pydantic import BaseModel

from annotate import prompt_cache as pc
from annotate import spatial_tools as st
from annotate import token_usage as tu
from annotate.cli_constants import DEFAULT_MODEL
from annotate.spatial_agent_prompts import PROMPT_SOURCE_CONFIG, PROMPT_SOURCE_SYSTEM
from annotate.spatial_agent_runtime import (
    BatchRequestBudget,
    RequestBudgetExceeded,
    StructuredOutputMissing,
    _BudgetScope,
    _CURRENT_BUDGET,
    _CURRENT_INVOCATION_METRICS,
    _InvocationMetrics,
    _ModelStartProbe,
    _SYNC_EXECUTION,
    _first_error_text,
    _reply_digest,
)
from utils import prompt_reading
from utils.agent import agents as agent_factory
from utils.agent import batch_inference as bi


def _table_missing(path: str) -> bool:
    """这张表是「路径上确实没有文件」吗

    与「文件在、但内容是空的」分开：两者都降级，但处置不同（前者要去建/改路径，
    后者要往文件里填内容），启动打印要能一眼分清。

    只把看起来是文件路径的当路径判：注入进来的表（只给了 rules/table、没给路径）在
    table_path 里存的是一句说明，不以表文件的后缀结尾，那种情形没有文件可查。
    """
    return path.endswith((".json5", ".csv")) and not Path(path).exists()


# --------------------------------------------------------------------------
# 三、agent 基类
# --------------------------------------------------------------------------


class BaseAgent:
    """各 agent 的公共骨架：输入契约、llm 开关、惰性建模型。

    子类要给出 NAME / INPUTS / OUTPUTS，并实现 run() 与 _build()。
    INPUTS 是 run() 的形参名，图的节点适配器拿它与接线声明逐一比对（见 spatial_graphs.agent_node），
    少接一条线在建图时就报错，而不是等跑到那一步才 TypeError。
    """

    NAME: str = ""
    """注册表（AGENTS）里的键，也是 build_agent 取用的名字"""
    INPUTS: tuple[str, ...] = ()
    """run() 的形参名，按顺序"""
    OUTPUTS: tuple[str, ...] = ()
    """run() 返回值必有的键"""
    NEEDS_LLM: bool = True
    """False 表示纯规则 agent：构造与运行都不碰模型"""
    CONFIG_NOTE: str = ""
    """读哪张配置表（提示语文件见 PROMPT_FILES），--list 时打印"""
    PROMPT_FILES: tuple[str, ...] = ()
    """本 agent 的提示语文件（不含 .txt），首个是主提示语，放哪儿见 PROMPT_SOURCE

    构造期全部读进 self.prompts（实际路径记在 self.prompt_paths），主提示语进 self.system_prompt；
    缺一个就在这里报错。空元组表示不用提示语（纯规则的 AlterAgent）。需要按占位符渲染的 agent
    （FeatureAgent）在 __init__ 里覆盖 self.system_prompt——渲染要等它自己的配置表读完。
    """
    PROMPT_SOURCE: str = PROMPT_SOURCE_SYSTEM
    """提示语在哪儿：system = system_prompt/<模块>/（默认）；config = config_files/<语料类型>/

    按语料类型分两份的提示语走 config（目前只有 reality_agent）：它的判据随词类不同，
    与提取判据同一个目录、同一套分组口径（见 spatial_tools.CONFIG_PROMPT_FILES）。
    两种来源的读法与报错文案是同一套（prompt_reading.read_prompt_path），只有路径的来源不同。
    """
    VERDICT_MODEL: type[BaseModel] | None = None
    """同步与批量两条路共用的结构化输出模型（FeatureAgent 按类别表动态给）"""
    DEFAULT_STRUCTURED_RETRY: bool = True
    """结构化补发默认允许；all_in_one 覆盖为 False。传输重试独立按模型配置。"""

    CACHEABLE_SOURCES: tuple[str, ...] = ()
    """哪些 source 的 run() 结果值得按 user message 缓存（空元组 = 本 agent 不缓存）

    缓存的前提是「同一串 message ⇒ 同一答案」：同一 agent 实例意味着同一模型、同一 system
    prompt、同一语料类型（三样都在构造期定死），键就是渲染好的 user message 本身。
    只记成功的那几种 source，失败的不入缓存（一次接口抖动被缓存住，同一条语料的候选会成片
    记成同一个错；留着失败按候选重试，代价只是失败的那几个多问一次）。见 _cache_put。
    """
    SYNC_CACHEABLE_SOURCES: tuple[str, ...] | None = None
    """可写入跨进程 sidecar 的 source；None = 沿用 CACHEABLE_SOURCES。

    JudgeAgent 的进程内缓存刻意留空（b 侧逐候选不同，收益为零），但它的 llm 判定
    是 pair 图最贵的节点之一，跨进程续跑仍值得复用，所以单独覆盖为 ("llm",)。
    """

    def __init__(
        self,
        *,
        model_key: str = DEFAULT_MODEL,
        llm: bool = True,
        tools: list | None = None,
        corpus_type: str | None = None,
        max_requests: int | None = None,
        batch_budget: BatchRequestBudget | None = None,
        retry_policy: dict | None = None,
        allow_structured_retry: bool | None = None,
    ):
        self.model_key = model_key
        self.allow_structured_retry = (
            self.DEFAULT_STRUCTURED_RETRY if allow_structured_retry is None else bool(allow_structured_retry)
        )
        if retry_policy is not None:
            self.retry_policy = dict(retry_policy)
        else:
            # 生产路径由 build_agents 传入；单独构造 agent 时（测试桩、对照实验）退回不重试。
            # getattr 兜底是为了让只桩了 get_agent 的旧测试仍能构造 agent。
            request_policy = getattr(agent_factory, "request_policy", None)
            self.retry_policy = (
                request_policy(model_key)
                if request_policy is not None and llm and self.NEEDS_LLM
                else {"max_retries": 0}
            )
        """超时/重试策略（见 agents.request_policy 与 retry.call_with_retry）

        由 build_agents 按模型读一次、所有 agent 共用；模型配置里的 timeout /
        max_retries / retry_backoff_seconds 等在这里生效。--no-llm 或纯规则 agent
        不读模型配置，策略置为不重试。
        """
        # 本 agent 的请求预算（A3）：None = 不限。由 build_agents 按 config.CANDIDATE_MAX_REQUESTS
        # 注入；超预算即抛 RequestBudgetExceeded，不再把失败按候选放大成整批的倍数。
        # 它只在 budget_scope() 内累计（一条候选状态一个作用域），见 _invoke。
        self.max_requests = None if not max_requests or max_requests < 0 else int(max_requests)
        # 整批预算：所有 agent 共用 build_agents 建的那一份（None = 不限）
        self.batch_budget = batch_budget
        # 本次跑批的语料类型（规范化后的配置目录名，如 "localization" / "direction"）；
        # None = 调用方没交代类型。
        # 刻意不在这里补成默认类型：补了就没法区分「显式指定方位词」与「没指定」，
        # 而两者对提示语的要求不同——只有显式给了类型才在 user message 里交代那一行
        # （没指定就与旧版逐字节一致，离线接线测试靠这条）。选表那一侧则由 config_path 兜默认。
        self.corpus_type = st.normalize_corpus_type(corpus_type) if corpus_type else None
        self.table_path: str = ""
        """本 agent 实际读的那张配置表的路径；表由调用方注入时是一句说明（见 _table_missing）"""
        # 纯规则 agent 永远 self.llm=False：即使调用方传了 llm=True 也不会去建模型
        self.llm = bool(llm) and self.NEEDS_LLM
        self._tools = list(tools) if tools is not None else None
        # 提示语在构造期读：文件名写错、文件缺失属于配置问题，应该在启动时就报，而不是等第一次
        # 调模型（甚至跑到某一条记录）才暴露。--no-llm 下同样会读、会渲染。
        self.prompt_paths: dict[str, str] = {name: str(self._prompt_path(name)) for name in self.PROMPT_FILES}
        self.prompts: dict[str, str] = {
            name: prompt_reading.read_prompt_path(path) for name, path in self.prompt_paths.items()
        }
        self.system_prompt: str = self.prompts[self.PROMPT_FILES[0]] if self.PROMPT_FILES else ""
        self._agent = None  # 惰性：第一次 run（或 warm）才建底层 agent
        self.log = None
        """本轮跑批的日志写入器（见 agent_log.AgentLog）；None = 不记日志。

        跑批入口在建好 agent 后调用 attach_log 挂上，随后每个 graph 节点在 agent.run
        完成时写一条记录。单独构造 agent（测试、对照实验）不挂日志，行为与从前一致。
        """
        self._lock = threading.Lock()  # 多线程下避免同时建出好几份（对 deep agent 尤其重要）
        # 按 user message 的结果缓存（见 CACHEABLE_SOURCES）。键就是渲染好的 message 本身——
        # 命中即等价于「问的是逐字节相同的那一句」，所以日后改措辞不会留下陈旧命中
        # （message 变了，键就变）。换一份 agent 就是换一份缓存：模型、system prompt、语料类型
        # 都在构造期定死，这正是「同一串 message ⇒ 同一答案」成立的前提。
        self._verdicts: dict[str, dict] = {}
        self._verdict_lock = threading.Lock()  # 多线程读/写 _verdicts 都过这把锁
        self._flight: dict[str, threading.Lock] = {}
        """按 message 的在途锁：同一串 message 的首问只许一个线程发出去

        --workers N 时同一条语料的多个候选可能同时第一次问到同一句（a 侧正是这样），
        没有这把锁就会同时 miss、各发一次——去重的收益被并发吃掉一半。
        """
        self._flight_guard = threading.Lock()  # 保护 _flight 自身的建表
        # 本次跑批的调用统计：模型往返数（含工具往返）、发出去但没成的调用数、缓存命中数，
        # 跑批入口收尾时汇总。三者缺一不可——只数成功的那部分，会把「整批被接口挡下」显示成
        # 0 次往返，读起来正是一个请求都没发出去（见 _invoke 的失败分支）
        self._stats = {
            "roundtrips": 0,
            "failed": 0,
            "cache_hits": 0,
            # 跨进程同步成功结果命中的次数（见 sync_cache.SyncResultStore）
            "sync_cache_hits": 0,
            # A3：超预算而没发出的请求数。它与 failed 是两件事——failed 是发出去没成，
            # budget_exceeded 是**根本没发**；合起来看才知道「省下了多少」与「漏了多少」。
            "budget_exceeded": 0,
            # requests 是同步逻辑调用数，不是 roundtrips + failed：一个成功逻辑调用可含多次回复。
            # actual_requests 由模型开始 callback 计数，含传输重试、结构补发和工具回合。
            # Batch 的登记/回放不增加这两项；原生 Batch 提交成本看 BatchSession.summary。
            "requests": 0,
            "actual_requests": 0,
            "internal_requests": 0,  # 同一底层 invoke 的首个模型开始之后的调用，不限于结构修复
            "elapsed_seconds": 0.0,
            # 重试账：retries 是决定重发的次数（含最终成功的那几次），
            # retry_exhausted 是重试次数用完仍失败的逻辑调用数。两者与 failed 分开，
            # 才能从汇总里一眼分出「模型慢」与「一直在超时重试」。
            "retries": 0,
            "retry_exhausted": 0,
            # 批量推理（见 batch_inference）：登记进当前波次的请求数、从结果缓存回放的次数、
            # 批量结果解析/执行失败后由同步回退接手的项。同步模式下三项恒为 0。
            "batch_items": 0,
            "batch_hits": 0,
            "batch_failed": 0,
            # 提示词缓存与费用（见 annotate/token_usage.py）：只统计本进程真正拿到回复的调用。
            # 本地结果复用与 Batch 回放不产生新用量，因此不加任何 token。
            "usage_observed": 0,
            "usage_missing": 0,
            "cache_hit_requests": 0,
            "input_tokens": 0,
            "uncached_input_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
        }
        self._stats_lock = threading.Lock()
        self.sync_store = None
        """可选的跨进程成功结果缓存（sync_cache.SyncResultStore）；由跑批入口注入。"""
        self._cache_family_value: str | None = None
        """提示词缓存家族（"anthropic" / "qwen" / "explicit" / "none"），首次发请求时按模型配置算一次"""
        self._schema_key_value: str | None = None
        """结构化输出 schema 指纹（见 batch_inference.item_key），首次需要请求键时算一次"""

    # -- 子类实现 ----------------------------------------------------------
    def run(self, **kwargs) -> dict:
        """跑一次，返回可直接落盘的 dict（含 source 字段，如实标记结果来源）"""
        raise NotImplementedError

    def _build(self):
        """建底层 langchain / deepagents agent"""
        raise NotImplementedError

    def _prompt_path(self, name: str) -> Path:
        """这份提示语的实际路径：默认在 system_prompt/annotate/（模块目录）下，config 来源的按语料类型取

        路径在这里算一次、绕给 prompt_reading.read_prompt_path：读法与报错文案两种来源完全一致，
        变的只是路径怎么来（见 PROMPT_SOURCE）。路径本身也留着（self.prompt_paths），
        describe() 与 --list 要拿它说明这次读的到底是哪一份。
        """
        if self.PROMPT_SOURCE == PROMPT_SOURCE_CONFIG:
            return st.config_prompt_path(name, self.corpus_type)
        return prompt_reading.prompt_path(name)

    # -- 公共设施 ----------------------------------------------------------
    def tools(self) -> list:
        """默认无工具；特征与图式标注不提供句法工具。"""
        return list(self._tools) if self._tools is not None else []

    def response_model(self) -> type[BaseModel]:
        """本 agent 的结构化输出模型（批量请求把它转成 tool schema，同步路径用它解析）"""
        model = self.VERDICT_MODEL
        if model is None:
            raise NotImplementedError(f"{self.NAME or self.__class__.__name__} 没有声明 VERDICT_MODEL")
        return model

    def response_format(self) -> ToolStrategy:
        """所有同步构造入口共用的结构化补发策略（不是传输重试策略）。"""
        return ToolStrategy(self.response_model(), handle_errors=self.allow_structured_retry)

    def schema_key(self) -> str:
        """本 agent 输出 schema 的稳定指纹，供 Batch 请求键区分业务契约

        schema 改变意味着「同一句话问的已经不是同一个问题」：旧结果（尤其是旧 schema
        被后端拒绝后记下的失败项）不能在 `--batch-resume` 时继续回放。指纹按 agent
        实例缓存；VERDICT_MODEL 在构造期定死，运行中不会换。
        """
        if self._schema_key_value is None:
            self._schema_key_value = bi.schema_fingerprint(self.response_model())
        return self._schema_key_value

    def _invocation_metrics(self) -> _InvocationMetrics | None:
        metrics = _CURRENT_INVOCATION_METRICS.get()
        return metrics if metrics is not None and metrics.agent is self else None

    def supports_batch(self) -> bool:
        """本 agent 的一条请求能否直接交给原生 Batch API

        默认可以。deep feature agent 的「主 agent 派发 task 工具、subagent 再各跑一轮」是
        服务端批处理跑不了的多轮工具回合，只能同步回退（见 FeatureAgent）。
        """
        return True

    def _model(self):
        """惰性建底层 agent，双重检查加锁保证只建一份"""
        if self._agent is None:
            with self._lock:
                if self._agent is None:
                    self._agent = self._build()
        return self._agent

    def request_timeout(self) -> float | None:
        """本实例策略里的请求超时（秒）；None 表示沿用模型配置。

        ``self.retry_policy`` 与 ``retry.call_with_retry`` 共用一份策略；
        把它的 timeout 一并交给模型工厂，``--timeout-seconds`` 之类的
        显式覆盖才能真正作用到 SDK，而不是只改变业务层重试次数。
        """
        value = self.retry_policy.get("timeout")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value)

    def warm(self) -> None:
        """提前把底层 agent 建好：配置错在启动时就暴露，且不留给多线程去抢着建"""
        if self.llm:
            self._model()

    def attach_log(self, log) -> None:
        """挂上本轮跑批的日志写入器（跑批入口调用；None = 关闭本 agent 的日志）

        日志写入器由 spatial_runner 创建，所有 agent 共用一份；这里只保存引用，
        不主动写任何东西——真正的记录点在 agent_node / alter_node / prefill。
        """
        self.log = log

    def _log_agent_event(self, event: str, **fields) -> None:
        """写一条非 run 级事件（如 reality 预填充汇总）；没有日志或写失败都静默跳过"""
        log = getattr(self, "log", None)
        if log is None:
            return
        try:
            log.event(event, agent=self.NAME, model=self.model_key, llm=self.llm, **fields)
        except Exception:  # noqa: BLE001 —— 日志是附属产物，不能反过来中断标注
            pass

    @contextmanager
    def budget_scope(self):
        """把这一圈调用算作**同一条候选**的请求预算（见 _invoke）

        跑批入口在每次 graph.invoke 外面套一层（见 AgentSet.budget_scope）：一条候选状态
        展开出的 a/b 两侧、以及失败后的重试，共用 max_requests 这份预算，而不是让每个候选
        各拿一份、再被候选数放大成整批的倍数。

        作用域用 ContextVar 下发而不是 threading.local：langgraph 把同步节点提交到线程池
        执行，threading.local 不会跟过去（见 _BudgetScope）。ContextVar 也不跨候选串联：
        --workers N 时每条候选在各自的 run_state 里进入/退出，互不干扰。

        已在某个作用域内（AgentSet 逐个 agent 进入）就复用那一份，不另起炉灶——计数按
        agent 实例分开，同一条候选里各 agent 的预算各算各的。

        不在作用域内的调用（直接 run()、单独建 agent 做对照实验）不套候选预算——那时没有
        「一条候选」可言，按实例累计反而会误伤一次性调用。整批预算不受作用域影响，始终生效。
        """
        if _CURRENT_BUDGET.get() is not None:
            yield
            return
        token = _CURRENT_BUDGET.set(_BudgetScope())
        try:
            yield
        finally:
            _CURRENT_BUDGET.reset(token)

    def _invoke(self, content: str):
        """取一条结构化输出：批量会话在跑时走登记/回放，否则走同步调用

        批量波次的约定见 batch_inference：结果已回来就直接回放；还没发就登记进当前波次，
        抛 BatchPending 让图重放。`BatchPending` 继承 BaseException，各 run() 的
        `except Exception` 不会把它误记成一条 error 结果。
        """
        already_reserved = False
        session = bi.current_session()
        if session is not None:
            hit = session.lookup(self, content)
            if hit is not None:
                dumps, error = hit
                metrics = self._invocation_metrics()
                if metrics is not None:
                    metrics.add(batch_hits=1)
                if error is not None:
                    with self._stats_lock:
                        self._stats["batch_failed"] += 1
                    raise RuntimeError(f"批量推理失败：{error}")
                with self._stats_lock:
                    self._stats["batch_hits"] += 1
                return self.response_model().model_validate(dumps)
            if session.collecting:
                if not self.supports_batch():
                    # deep feature 的多轮工具回合不能进服务端批处理；只让这一条同步跑，
                    # 不把整个会话打成回退模式（后面的 schema/judge 仍可原生批量）。
                    if session.strict_native:
                        raise RuntimeError(
                            "该 agent 不支持原生批量（通常是 --feature-deep 的工具回合），"
                            "但 --batch native 要求全部走原生批量"
                        )
                    verdict = self._invoke_sync(content)
                    # 局部同步的结果也写进 sidecar：后续波次/续跑可直接回放，
                    # 不会因为下游 batch 超时又把这一条 deep 请求重跑一遍。
                    session.remember(self, content, verdict.model_dump())
                    return verdict
                key = session.add(self, content)
                with self._stats_lock:
                    self._stats["batch_items"] += 1
                raise bi.BatchPending(self.NAME, key)
            # 同步回退：这一条在登记时已经扣过预算，别再扣第二次
            already_reserved = session.consume_reservation(self, content)
        return self._invoke_sync(content, check_budget=not already_reserved)

    def reserve_batch_request(self) -> None:
        """批量登记一条请求时先占预算（候选作用域 + 整批），口径与 _invoke_sync 一致

        原生批量不发同步请求，所以预算检查不能等 _invoke_sync；但候选预算仍是
        「一条候选最多问几次」的承诺，必须在这一层扣。同步回退时 _invoke_sync 会以
        check_budget=False 调用，避免同一项被扣两次。
        """
        self._reserve_request(_CURRENT_BUDGET.get())

    def _reserve_request(self, scope: _BudgetScope | None) -> None:
        """两层预算共用的原子预约；scope 显式传入，callback 在线程间也用原候选预算。"""
        with self._stats_lock:
            candidate_reserved = False
            if scope is not None:
                if not scope.reserve(self, self.max_requests):
                    self._stats["budget_exceeded"] += 1
                    raise RequestBudgetExceeded(
                        f"{self.NAME or self.__class__.__name__} 本候选已达请求预算 "
                        f"{self.max_requests} 次，本次不再发请求"
                    )
                candidate_reserved = True
            if self.batch_budget is not None:
                try:
                    self.batch_budget.reserve(self.NAME or self.__class__.__name__)
                except RequestBudgetExceeded:
                    if candidate_reserved:
                        scope.release(self)
                    self._stats["budget_exceeded"] += 1
                    raise

    def _invoke_sync(self, content: str, *, check_budget: bool = True):
        """跑一次底层 agent 并取结构化输出。异常不吞，由 run() 决定怎么如实记 source

        取不到结构化输出时抛 StructuredOutputMissing 而不是返回 None——这一处是 LLM agent
        共用的关口，理由见该异常类。顺带把模型的原始回复带进异常：它平时落不了盘，出岔子时
        是事后唯一能查的东西（见 _reply_digest）。

        用 .get 而不是 []：键缺失同样该走这条兜底，而不是让 run() 的兜底把 KeyError 记成
        一句「调用失败」——那样就看不出到底是模型没给判定、还是返回形状变了。

        顺带数模型往返数（见 stats）：返回的 messages 里有几条 AI 消息就是几次往返（工具调用
        与结构化输出各算一次）。替身返回形状（只有 structured_response、没有 messages）按 1 次
        算——它毕竟顶替了一次调用。

        注意这是**本层可见**的往返数：deep agent 的 subagent 在 task 工具调用内部各跑各的，
        它们的往返不在主 agent 的 messages 里，这里数不到（deep 路径的数字因此偏小）。

        失败（请求抛异常）另外记一次 failed：往返数只数拿到了回复的那些，而抛异常说明这一问
        发出去了、没成（403、超时、连不上都算）。漏记这一笔的话，一整批被接口挡下时 stats 会
        报「0 次往返」，与事实正好相反——收尾的调用账要能一眼分出「没发过请求」与「发过、
        全被拒」，见 spatial_runner._print_agent_stats。首次失败的原因也留一份（截断），
        免得为了看这一句还得去翻某条记录的 status_reason。
        """
        # 每次传输尝试先预约首发；框架内部的结构修复/工具往返由 callback 在模型开始前预约。
        # callback 的第一次开始只消费这次预约，不再扣一次。Batch 同步回退则复用登记时的首发预约。
        attempt_no = 0
        scope = _CURRENT_BUDGET.get()
        metrics = self._invocation_metrics()
        marker = _SYNC_EXECUTION.get()
        if marker is not None:
            marker["used"] = True
        sent_any = False
        last_error = None

        def note_start(internal: bool) -> None:
            with self._stats_lock:
                self._stats["actual_requests"] += 1
                self._stats["internal_requests"] += int(internal)
            if metrics is not None:
                metrics.add(requests=1)

        gate_key = pc.warmup_key(
            self.model_key, self.system_prompt, content, self._cache_family()
        )

        def invoke_once():
            nonlocal attempt_no, sent_any, last_error
            if check_budget or attempt_no > 0:
                self._reserve_request(scope)
            attempt_no += 1
            probe = _ModelStartProbe(
                lambda: self._reserve_request(scope), note_start, self._note_usage
            )
            payload = pc.user_content(content, self._cache_family())
            sent_any = True

            def call():
                return self._model().invoke(
                    {"messages": [{"role": "user", "content": payload}]}, config={"callbacks": [probe]}
                )

            try:
                # 只门控首个真实请求：缓存写入发生在响应之后，先让 leader 完成；
                # 一旦首次尝试失败就立即放行等待者，后续重试/退避不再占着同前缀。
                if attempt_no == 1 and gate_key:
                    with pc.warmup_gate(gate_key):
                        return call()
                return call()
            except Exception as exc:
                last_error = exc
                raise

        started = time.perf_counter()
        call_with_retry = getattr(agent_factory, "call_with_retry", None)
        is_retryable_error = getattr(agent_factory, "is_retryable_error", lambda exc: False)

        def on_retry(exc, attempt, delay):
            # retry 的传输错误识别会检查异常链。预算拒绝若发生在处理 TimeoutError 的 callback
            # 中，也会带那个上下文，但预算拒绝本身绝不重试；在重发/记 retries 之前原样抛出。
            if isinstance(exc, RequestBudgetExceeded):
                raise exc
            self._note_retry()

        try:
            # 重试只覆盖可恢复错误（超时/连接/限流/5xx），鉴权与参数错误直接抛出。
            # SDK 层的 max_retries 已在 agents.get_model 里置 0，避免两层重试相乘。
            if call_with_retry is None:
                result = invoke_once()
            else:
                result = call_with_retry(
                    invoke_once,
                    policy=self.retry_policy,
                    on_retry=on_retry,
                )
        except RequestBudgetExceeded as e:
            # 如果被拦下的是首发，什么都没发出，只记 budget_exceeded；
            # 如果此前已经发过并失败过（例如超时后重试被预算拦下），那一次逻辑调用
            # 确实发生过，必须保留 failed/requests/elapsed 与首个失败原因，不能整笔漏记。
            if sent_any:
                with self._stats_lock:
                    self._stats["failed"] += 1
                    self._stats["requests"] += 1
                    self._stats["elapsed_seconds"] += time.perf_counter() - started
                    if self._stats.get("first_error") is None:
                        cause = last_error or e
                        self._stats["first_error"] = _first_error_text(cause)
            raise
        except Exception as e:  # 记账后原样抛出：怎么处理失败由各 run() 决定（见 RealityAgent._ask）
            if sent_any:
                with self._stats_lock:
                    self._stats["failed"] += 1
                    self._stats["requests"] += 1
                    self._stats["elapsed_seconds"] += time.perf_counter() - started
                    if self.retry_policy.get("max_retries", 0) > 0 and is_retryable_error(e):
                        self._stats["retry_exhausted"] += 1
                    if self._stats.get("first_error") is None:
                        # 只留第一条，避免响应头等巨大异常搬进汇总。策略校验等调用前失败不记请求。
                        self._stats["first_error"] = _first_error_text(e)
            raise
        finally:
            if sent_any and metrics is not None:
                metrics.add(llm_calls=1)
        roundtrips = sum(1 for m in (result.get("messages") or []) if getattr(m, "type", "") == "ai") or 1
        with self._stats_lock:
            self._stats["roundtrips"] += roundtrips
            self._stats["requests"] += 1
            self._stats["elapsed_seconds"] += time.perf_counter() - started
        verdict = result.get("structured_response")
        if verdict is None:
            raise StructuredOutputMissing(_reply_digest(result.get("messages") or []))
        return verdict

    # -- 按 message 的缓存 --------------------------------------------------
    def _cache_get(self, content: str) -> dict | None:
        """命中就回一份深拷贝：调用方把它交给落盘与统计，缓存里那一份谁都不许改写

        用 deepcopy 而不是 dict(...)：feature 的结果是嵌套 dict（features 底下还有各类的
        取值列表），浅拷贝会让调用方与缓存共享同一批内层对象。
        """
        with self._verdict_lock:
            hit = self._verdicts.get(content)
        return copy.deepcopy(hit) if hit is not None else None

    def _cache_put(self, content: str, result: dict) -> None:
        """只记成功的结果（见 CACHEABLE_SOURCES 里各 agent 的名单）"""
        if result.get("source") not in self.CACHEABLE_SOURCES:
            return
        with self._verdict_lock:
            self._verdicts[content] = copy.deepcopy(result)

    @contextmanager
    def _track_sync_execution(self):
        """标记本次业务调用是否真的走到了同步模型链路。

        BatchSession 活跃时同步 sidecar 不参与读写；但 Batch 的同步回退仍会调用
        `_invoke_sync`，那部分结果属于真正同步执行，可以在允许时写入。用 ContextVar
        而不是实例布尔值，避免并发线程互相串标记。
        """
        marker = {"used": False}
        token = _SYNC_EXECUTION.set(marker)
        try:
            yield marker
        finally:
            _SYNC_EXECUTION.reset(token)

    def _sync_cache_key(self, content: str) -> str:
        """跨进程 sidecar 的键；与 Batch 结果键共用同一套 agent/system/schema/content 口径。"""
        return bi.agent_item_key(self, content)

    def _sync_cache_lookup(self, content: str) -> dict | None:
        store = getattr(self, "sync_store", None)
        if store is None or bi.current_session() is not None:
            # Batch 会话优先：先让 session.lookup 处理已受理/已回放的结果，
            # 同步缓存不能在这里抢先返回，否则会跳过 Batch job 的续收。
            return None
        dumps = store.lookup(self._sync_cache_key(content))
        if dumps is None:
            return None
        with self._stats_lock:
            self._stats["sync_cache_hits"] += 1
        return dumps

    def _sync_cache_eligible(self, result: dict) -> bool:
        """持久化前的业务成功判定；子类可收紧（见 FeatureAgent / AllInOneAgent）。"""
        allowed = (
            self.CACHEABLE_SOURCES
            if self.SYNC_CACHEABLE_SOURCES is None
            else self.SYNC_CACHEABLE_SOURCES
        )
        return result.get("source") in allowed

    def _sync_cache_put(self, content: str, result: dict, *, force: bool = False) -> None:
        """只把现有 CACHEABLE_SOURCES 认定的成功结果写进 sidecar；失败不落盘。

        ``force`` 只给 AllInOne 这类在解析完成后自行判定成功的调用方使用。
        """
        store = getattr(self, "sync_store", None)
        if store is None or (not force and not self._sync_cache_eligible(result)):
            return
        try:
            store.put(self._sync_cache_key(content), result)
        except Exception as exc:  # noqa: BLE001 —— sidecar 是可选降费设施，写失败不能中断标注
            if not getattr(self, "_sync_cache_warned", False):
                self._sync_cache_warned = True
                warnings.warn(
                    f"同步 sidecar 写入失败，续跑可能重复计费：{exc!r}",
                    RuntimeWarning,
                    stacklevel=2,
                )

    def _cached_or_ask(self, content: str, ask):
        """查缓存 → 未命中则问一次并（按 source 决定是否）入缓存

        并发保护是两层的：查缓存走 _verdict_lock；未命中时先取该 message 的在途锁再问，
        锁内二次查缓存——同一条语料的多个候选同时首问时，只有一个线程真发请求。
        进程内未命中时再查可选的跨进程 sidecar；sidecar 只存已通过业务校验的成功结果。
        """
        cached = self._cache_get(content)
        if cached is not None:
            self._note_cache_hit()
            return cached
        stored = self._sync_cache_lookup(content)
        if stored is not None:
            self._cache_put(content, stored)
            return stored
        with self._flight_guard:
            lock = self._flight.setdefault(content, threading.Lock())
        with lock:
            cached = self._cache_get(content)  # 等锁期间别人可能已经问完
            if cached is not None:
                self._note_cache_hit()
                return cached
            stored = self._sync_cache_lookup(content)
            if stored is not None:
                self._cache_put(content, stored)
                return stored
            with self._track_sync_execution() as marker:
                result = ask(content)
            self._cache_put(content, result)
            if marker["used"] or bi.current_session() is None:
                # 纯同步运行没有 Batch 会话，结果天然是同步执行；Batch 会话内则
                # 只有真正走过 _invoke_sync 的回退结果才写 sidecar，回放不算。
                self._sync_cache_put(content, result)
            return result

    def _note_cache_hit(self) -> None:
        with self._stats_lock:
            self._stats["cache_hits"] += 1
        metrics = self._invocation_metrics()
        if metrics is not None:
            metrics.add(cache_hits=1)

    def _note_retry(self) -> None:
        """记一次“决定重发”（含最终成功的那几次），不改变 roundtrips/failed 口径"""
        with self._stats_lock:
            self._stats["retries"] += 1

    def _cache_family(self) -> str:
        """本 agent 的提示词缓存家族（只按实际模型标识判断，不看 provider）

        标注链路的 agent 都用结构化输出（``response_format``），因此
        ``disable_thinking`` 会生效，家族必须按可能被其覆盖后的模型判断。
        """
        if self._cache_family_value is None:
            self._cache_family_value = pc.family_for_model_key(
                self.model_key, disable_thinking=True)
        return self._cache_family_value

    def _note_usage(self, usage: dict | None) -> None:
        """累计一次模型调用的 token 用量；拿不到 usage 只记缺失，不猜数字

        回调在 LangChain 内部触发，这里绝不能抛异常：记账失败不该让一条已经成功的标注
        变成失败记录。
        """
        with self._stats_lock:
            if not isinstance(usage, dict):
                self._stats["usage_missing"] += 1
                return
            self._stats["usage_observed"] += 1
            for name in tu.TOKEN_FIELDS:
                value = usage.get(name)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    self._stats[name] += max(int(value), 0)
            if usage.get("cache_hit"):
                self._stats["cache_hit_requests"] += 1

    def stats(self) -> dict:
        """本次跑批的调用统计（跑批入口收尾汇总用）：往返数、失败数、缓存命中数

        roundtrips 只数本层可见的往返（见 _invoke：deep agent 的 subagent 往返不在主 agent
        的 messages 里，数不到）；cache_hits 是被按 message 缓存省下的重复问，不花往返。

        requests 是进入同步 invoke 的逻辑调用数（多次传输尝试合一）；failed 是其中最终抛异常的
        调用数。roundtrips 是正常返回的 messages 中可见 AI 回复数，无消息的测试替身按 1 计。
        没有 structured_response 仍已正常收到回复，因此计入 requests/roundtrips，而非 failed。
        三者不是加法关系。first_error 留首个异常摘要，首发即被预算拒绝不算逻辑调用。

        actual_requests 只计同步模型开始 callback，包含传输重试及框架内部往返；不根据返回消息
        猜请求数（无 callback 的替身/输出回放为 0）。internal_requests 是单次底层 invoke 内
        首次开始以后的次数，可能是结构修复或工具回合，不冒称全部为结构修复。
        batch_items 是登记/挂起次数，batch_hits/batch_failed 是结果回放次数，不是同步模型开始；
        原生 Batch 实际提交项数/批次数由 BatchSession.summary 单独报告。

        A5 另给两项成本口径：elapsed_seconds（这些调用花掉的墙上时间之和）与
        budget_exceeded（因超预算而没发出的请求数）。拿它们与有效句对数一起看，才能算出
        「每个唯一且可用句对的成本」——只比「往返数」时，不同模式的口径并不可比
        （deep 的子 agent 往返不在主 agent 的 messages 里，见 _invoke）。

        retries 是超时/连接/限流/5xx 的重发次数（含最终成功的那几次），
        retry_exhausted 是重试用完仍失败的逻辑调用数；failed 仍按**逻辑调用**计数，
        不把每次补发都算成一条新失败。

        token 字段（input/output/cache_read/cache_write/reasoning 等，见 token_usage）只累计
        **本进程真正拿到回复的模型调用**：本地结果复用、Batch 回放与 --batch-resume 收旧结果
        都不增加。cache_hit_requests 是「观测到缓存读 token > 0」的请求数，与本地复用无关；
        usage_missing 是没拿到用量（如超时）的调用数。
        """
        with self._stats_lock:
            stats = dict(self._stats)
        stats["elapsed_seconds"] = round(stats.get("elapsed_seconds", 0.0), 2)
        return stats

    def describe(self) -> str:
        """启动时打印用的一句话"""
        return f"{self.NAME}：模型 {self.model_key}" if self.llm else f"{self.NAME}：未调用 LLM"

    def config_report(self) -> dict | None:
        """启动时逐张打印配置表用；不读任何配置表的 agent（semantic）返回 None

        由 agent 自己报读了哪张表，而不是跑批入口按语料类型自己算路径：--alter-rules 会把
        改写那张表换掉，只有 agent 知道它实际读了哪张。

        Returns:
            dict | None: {"table", "path", "summary", "empty", "missing", "degrade", "warnings"}
                table    逻辑表名（spatial_tools.TABLE_FILES 的键）
                path     实际路径；表由调用方注入时是一句说明
                summary  内容摘要（一句话）
                empty    表里没有已填内容（空文件、文件不存在，或判定表只写了表头）
                missing  路径上确实没有文件（注入的表给 False）
                degrade  为空时这一环节会怎样（如实交代，便于判断能不能接着跑）
                warnings 表自己报出来的配置诊断（判定表的非法格等）；跑批入口一律按「警告」打印，
                         与 empty 无关——表填了一半时也要看得见，不能静悄悄过去
        """
        return None
