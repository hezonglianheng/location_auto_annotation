# encoding: utf8

"""agent 注册表、按需构建工厂与 --list 提示语路径描述。

从 spatial_agents.py 拆出；AGENTS 注册表与 AgentSet 预算作用域保持唯一一份。
"""

from contextlib import ExitStack, contextmanager
from typing import Iterable

from annotate import spatial_tools as st
from annotate.cli_constants import DEFAULT_MODEL
from annotate.spatial_agent_base import BaseAgent
from annotate.spatial_agent_feature_schema import FeatureAgent, SchemaAgent
from annotate.spatial_agent_impl import AlterAgent, RealityAgent, SemanticAgent, SynonymAgent
from annotate.spatial_agent_judge import AllInOneAgent, JudgeAgent
from annotate.spatial_agent_prompts import PROMPT_SOURCE_CONFIG
from annotate.spatial_agent_runtime import (
    BatchRequestBudget,
    _BudgetScope,
    _CURRENT_BUDGET,
)
from utils import prompt_reading
from utils.agent import agents as agent_factory


# --------------------------------------------------------------------------
# 五、注册表与工厂
# --------------------------------------------------------------------------

AGENTS: dict[str, type[BaseAgent]] = {
    # 顺序即 --list 的打印顺序，也即流水线的先后（reality 是第一步的闸门）
    cls.NAME: cls
    for cls in (RealityAgent, AlterAgent, SemanticAgent, FeatureAgent, SchemaAgent, JudgeAgent, SynonymAgent, AllInOneAgent)
}


def build_agent(name: str, **config) -> BaseAgent:
    """按名字建一个 agent，额外配置用关键字参数透传（如 feature_classes=...）"""
    try:
        cls = AGENTS[name]
    except KeyError:
        raise ValueError(f"没有名为 {name!r} 的 agent，可用：{'、'.join(AGENTS)}") from None
    return cls(**config)


class AgentSet(dict):
    """一套按名字取用的 agent。图只声明它需要的那几个（见 spatial_graphs.GraphSpec.needs）"""

    def need(self, name: str) -> BaseAgent:
        if name not in self:
            raise KeyError(f"这套 agent 里没有 {name!r}：请在所属 GraphSpec.needs 里声明它")
        return self[name]

    @contextmanager
    def budget_scope(self):
        """整张图跑一条候选状态期间，所有 agent 都处在各自的候选预算作用域里

        跑批入口按状态套这一层（见 spatial_runner）：一个 graph.invoke 里可能依次走
        reality → semantic → feature → …，每个 agent 的候选预算各算各的；退出时全部清零。
        """
        with ExitStack() as stack:
            for agent in self.values():
                stack.enter_context(agent.budget_scope())
            yield

    @staticmethod
    def new_budget_scope():
        """建一份候选预算作用域（批量波次要在**多条 graph.invoke** 之间保留同一份）"""
        return _BudgetScope()

    @contextmanager
    def use_budget_scope(self, scope):
        """把给定作用域下发给当前调用栈（run_waves 每条状态各用自己那一份）"""
        token = _CURRENT_BUDGET.set(scope)
        try:
            yield
        finally:
            _CURRENT_BUDGET.reset(token)


def build_agents(
    needs: Iterable[str],
    *,
    model_key: str = DEFAULT_MODEL,
    llm: bool = True,
    overrides: dict[str, dict] | None = None,
    corpus_type: str | None = None,
    max_requests: int | None = None,
    batch_max_requests: int | None = None,
    allow_structured_retry: bool | None = None,
) -> AgentSet:
    """按需建 agent —— 只建 needs 里声明的那些，用不到的不建（deep agent 尤其贵）

    Args:
        needs (Iterable[str]): 需要的 agent 名
        model_key (str): 模型配置名
        llm (bool): 是否允许调模型。纯规则的 AlterAgent 不受影响，照建不误
        overrides (dict, optional): 逐个 agent 的额外构造参数，形如
            {"feature": {"feature_classes": [...]}}，供实验注入非默认的配置表。
            不要写 model_key / llm / corpus_type（与这里的同名参数撞车，会 TypeError）
        corpus_type (str, optional): 语料类型（中文名或别名，见 st.normalize_corpus_type）。
            构造期注入给每个 agent：agent 据此选四张配置表的目录，也据此在 user message 里
            交代本次跑批的类型。None = 调用方没交代类型：表仍按默认类型（方位词）解析，
            但提示语里不加那一行（保持与旧版逐字节一致，离线接线测试靠这条）
        max_requests (int, optional): 每个 agent **每条候选**的请求预算（A3）。None = 不限；
            给了就由 BaseAgent._invoke 在 budget_scope 内检查，超预算抛 RequestBudgetExceeded。
            一条候选的失败重试不该被候选数放大，这条预算就是那个上限。
        batch_max_requests (int, optional): 整批共用的请求预算（A3）。None = 不限；
            所有 agent 共用一份 BatchRequestBudget，不受候选作用域影响，超了整批余下的调用
            都不再发（记录照常落盘、转入人工复核）。
        allow_structured_retry (bool, optional): 显式覆盖结构化补发；None 保留各 agent 默认值，
            与传输重试配置独立。overrides 里该 agent 的同名配置优先于此公共值。

    Returns:
        AgentSet: {名字: agent 实例}
    """
    overrides = overrides or {}
    batch_budget = BatchRequestBudget(batch_max_requests)
    request_policy = getattr(agent_factory, "request_policy", None)
    retry_policy = (
        request_policy(model_key)
        if llm and request_policy is not None
        else {"max_retries": 0}
    )
    return AgentSet(
        (
            name,
            build_agent(
                name,
                model_key=model_key,
                llm=llm,
                corpus_type=corpus_type,
                max_requests=max_requests,
                batch_budget=batch_budget,
                retry_policy=retry_policy,
                **{"allow_structured_retry": allow_structured_retry, **overrides.get(name, {})},
            ),
        )
        for name in needs
    )


def _describe_prompt_files(cls: type[BaseAgent]) -> str:
    """--list 用：把类上声明的提示语文件列成实际路径（两种来源见 PROMPT_SOURCE）

    顺带标出缺失的：--list 只读类属性、不构造 agent，不这样查一遍就跟「构造期读文件」脱节了。
    只查文件是否存在，不渲染——占位符写错由构造期兜住（任何真正建 agent 的入口都会报）。
    """
    if not cls.PROMPT_FILES:
        return "无"
    prefix = ""
    if getattr(cls, "USES_SCREENING_PROMPT", False):
        prefix = (
            "system_prompt/extract/judgement_criteria.txt"
            "（与语料筛选共用；extractable 判据按 --corpus-type 注入）；"
        )
    if cls.PROMPT_SOURCE == PROMPT_SOURCE_CONFIG:
        # 按配置目录分两份，两份都列：跑哪一类由 --corpus-type 定，缺哪一份就在那一份后面标出来。
        # 这里只读类属性、不构造 agent，所以路径得自己拼（与 _prompt_path 同一处真源：
        # 目录名直接用规范目录名，文件名取自 st.CONFIG_PROMPT_FILES）
        return prefix + "、".join(
            f"config_files/{kind}/{st.CONFIG_PROMPT_FILES[name]}"
            + ("" if st.config_prompt_path(name, kind).exists() else "（缺失！）")
            for name in cls.PROMPT_FILES
            for kind in st.CORPUS_TYPE_DIRS
        )
    return prefix + "、".join(
        f"system_prompt/{name}.txt" + ("" if prompt_reading.prompt_path(name).exists() else "（缺失！）")
        for name in cls.PROMPT_FILES
    )
