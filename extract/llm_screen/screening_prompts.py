# encoding: utf8

"""筛选提示语、判据文本与消息拼接，以及模型构造入口。

提示语按语料配置目录定位，筛选与诊断/改写回退读取同一份模板与 extractable 判据；
批量请求把多条判据拼成一次 user message，单条文本同时作为缓存键的规范内容。
模型条目的 screen_workers / screen_batch_size 覆盖项也在这里校验并合并；
提示语为空时筛选器保持 disabled 状态，不会触发模型配置读取或 langchain 加载，
因此默认不填提示语的运行路径与未接入筛选前完全一致。
判据文本只依赖单条语料内容，批组合方式不会影响模型看到的单条判据与缓存键。
"""

import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from utils import prompt_reading
from utils.corpus.corpus_metadata import (
    CORPUS_TYPE_ALIASES,
    SCREEN_PROMPT_FILES,
    normalize_corpus_type,
)
from utils.settings import config

from extract.llm_screen.screening_contract import BatchExtractionVerdict

_FAMILY_HINTS: tuple[tuple[str, str], ...] = (
    ("direction", "direction"),
    ("趋向", "direction"),
    ("local", "localization"),
    ("location", "localization"),
    ("方位", "localization"),
)
_ALIAS_LOOKUP: dict[str, str] = {
    alias.casefold(): target for alias, target in CORPUS_TYPE_ALIASES.items()
}


def classify_family(family: str) -> str | None:
    """按规则配置名/文件名 hints 推断配置目录名；判断不出返回 None。

    新链路优先从规则所在配置目录与显式 ``--screen-kind`` 取配置名；本函数只保留
    旧调用/旧文件名的兼容提示（如方向词/方位词），返回值统一是规范配置目录名。
    """
    raw = str(family).strip()
    alias = _ALIAS_LOOKUP.get(raw.casefold())
    if alias is not None:
        return alias
    name = raw.casefold()
    for marker, kind in _FAMILY_HINTS:
        if marker in name:
            return kind
    return None


def _normalized_kind(kind: str, *, what: str = "词类型") -> str:
    try:
        return normalize_corpus_type(kind)
    except ValueError as exc:
        raise ValueError(f"非法的{what} {kind!r}：{exc}") from exc


def prompt_name(kind: str) -> str:
    """任意合法配置目录名共享同一份筛选模板 ``extract/judgement_criteria``。"""
    canonical = _normalized_kind(kind)
    return SCREEN_PROMPT_FILES.get(canonical, "extract/judgement_criteria")


def prompt_path(kind: str) -> Path:
    """该类语料的筛选/判定提示语路径（agent 的 a 侧回退也读这一份）

    ``prompt_name`` 自带模块子目录（extract/），所有合法配置目录共享同一份
    模板，路径相同。
    """
    return prompt_reading.prompt_path(prompt_name(kind))


def extractable_path(kind: str) -> Path:
    """该类语料的可提取判据片段（config_files/<规范目录名>/extractable.txt）

    模板里的 ``{{extractable}}`` 由它注入；筛选与诊断 agent 共用这一份判据，
    正式 pair/synonym/all_in_one 读取合格句对，不再注入判据或重新筛选。
    """
    canonical = _normalized_kind(kind)
    return Path(config._PROJECT_ROOT) / "config_files" / canonical / "extractable.txt"


def load_system_prompt(kind: str) -> str:
    """读该类语料的判定模板并渲染 extractable 判据占位符；空文件返回空串

    占位符：
        ``{{extractable}}``  本类语料的提取判据片段（config_files/<类型>/extractable.txt）
    模板本身（句法语义 grammar_semantic 一段判据）两类语料共用，只写一次；按词类不同的
    提取判据由这份配置注入。语料筛选与诊断回退读取同一份模板。

    模板或判据片段有一份为空（或只有空白）时返回空串：筛选项的「可提取」一段没有正文，
    相当于判据没填完，此时不建模型、不发请求（与 cli 帮助里「两个文件都有正文才调模型」
    的说法一致）。文件不存在仍按配置错误抛 FileNotFoundError。
    """
    template = prompt_reading.read_prompt_path(prompt_path(kind))
    if not template.strip():
        return ""
    extractable = prompt_reading.read_prompt_path(extractable_path(kind))
    if not extractable.strip():
        return ""
    return prompt_reading.render_prompt(
        template,
        {"extractable": extractable},
        source=f"{prompt_name(kind)}.txt",
    )


def build_item_content(
    kind: str,
    sentence: str,
    target: dict,
    *,
    tree: Any = None,
    filter_methods: Iterable[str] = (),
    grounding: Any = None,
    index_note: str | None = None,
) -> str:
    """单条「句子 + 目标词」的完整判据文本（筛选与 agent 回退共用这一处）

    ``index_note`` 用来改写「分词结果里的下标」那句：改写句是重新分词的，下标属于原句，
    这时传一句说明，不让模型拿旧下标去数改写句的 token。

    与系统提示语一致：只判 ``grammar_semantic``（整句句法语义）与 ``extractable``
    （本类空间信息 + 空间语义自洽）两项；``extractable_reason`` 对应 extractable，
    ``grammar_semantic_reason`` 对应句法语义。
    """
    word = (target or {}).get("word", "")
    index = (target or {}).get("index")
    tree_value = tree if tree is not None else []
    related = json.dumps(tree_value, ensure_ascii=False, sort_keys=True)
    methods = "、".join(str(item) for item in filter_methods or ()) or "（无）"
    index_text = f"（分词结果里的下标 {index}）" if index_note is None else f"（{index_note}）"
    # v3 候选记录不保存匹配树；空数组不能再被描述成“含该词及其修饰/搭配成分”，
    # 否则模型会去分析一棵并不存在的树。
    if tree_value:
        tree_line = (
            "前序步骤提取出的匹配树（JSON，只作定位线索，可能不含全部修饰/搭配成分）："
            f"{related}\n"
        )
    else:
        tree_line = "前序步骤没有提供匹配树；以句中的实际用词定位待提取的词。\n"
    role_line = ""
    if isinstance(grounding, dict):
        # 只把与当前待提取词同下标的那一条整理结果交给模型，避免同句其他词的
        # 角色信息干扰判定（多目标句子里这一点尤其重要）。
        candidates = [
            candidate
            for candidate in grounding.get("candidates") or []
            if isinstance(candidate, dict) and candidate.get("index") == index
        ]
        if not candidates and grounding.get("index") == index:
            candidates = [grounding]
        if candidates:
            role_label = "前序步骤整理的空间角色"
            if index_note is not None:
                # b 侧（改写句）没有重新做三元组整理，a 侧标注只能当参考，不能当已确认事实。
                role_label += "（属于原句；改写后未重新验证）"
            role_line = (
                f"{role_label}（JSON；新语料使用 figure/ground/event，"
                f"旧语料兼容 target/reference/verb；趋向动词的 event 允许为空）："
                + json.dumps(candidates, ensure_ascii=False, sort_keys=True)
                + "\n"
            )
    return (
        f"本次语料类型：{kind}。\n"
        f"待提取的句子：{sentence}\n"
        f"待提取的词：{word}{index_text}\n"
        f"前序步骤命中的规则：{methods}\n"
        f"{tree_line}"
        f"{role_line}"
        "请分别判断：grammar_semantic（整句的句法语义是否合理：语法通顺、语义完整自洽；"
        "不判句中空间关系是否符合现实）、"
        "extractable（这个句子里的这个待提取词是否表达本类语料认定的空间信息、"
        "空间语义是否自洽）；"
        "只按结构化输出的字段作答，extractable_reason 说明 extractable 的依据，"
        "grammar_semantic_reason 说明句法语义的依据。"
    )


def _positive_int_setting(value: Any, field: str) -> int:
    """校验模型配置里的 screen_batch_size / screen_workers。"""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{field} 必须是正整数，收到 {value!r}")
    return value


class ScreeningPromptMixin:
    """提示语相关的模型构造、批量消息拼装与启用状态描述。"""

    @property
    def enabled(self) -> bool:
        return self.llm and self.kind is not None and bool(self.system_prompt.strip())

    @property
    def disabled_reason(self) -> str:
        return self._disabled_reason

    def describe(self) -> str:
        if self.enabled:
            limit = self.budget.max_items if self.budget.max_items is not None else "不限"
            return (
                f"{self.family}（{self.kind}）：LLM 筛选已启用，提示语 {self.prompt_path}，"
                f"{self.workers} 线程，每批最多 {self.batch_size} 条，"
                f"{'自适应小批并发' if self.adaptive_batching else '固定组批'}，累计上限 {limit}"
            )
        return f"{self.family}：{self._disabled_reason}"

    def _apply_model_screen_overrides(self) -> None:
        """读取模型条目里的批处理覆盖项（CLI 已显式给出的不覆盖）。

        远程/本地模型都适用；不按 provider 猜，因为本地 vLLM 也常写 provider=openai。
        写错时在启动期报错，不把一次无效调参留到跑批中段。
        """
        if self._explicit_workers and self._explicit_batch_size:
            return
        from utils.agent import agents as agent_factory
        cfg = agent_factory.load_model_config(self.model_key)
        if not self._explicit_workers and "screen_workers" in cfg:
            self.workers = _positive_int_setting(
                cfg["screen_workers"], f"模型 {self.model_key!r} 的 screen_workers"
            )
        if not self._explicit_batch_size and "screen_batch_size" in cfg:
            self.batch_size = _positive_int_setting(
                cfg["screen_batch_size"], f"模型 {self.model_key!r} 的 screen_batch_size"
            )

    def _model(self):
        if self._agent is None:
            with self._lock:
                if self._agent is None:
                    # 延迟 import：提示语为空时连 langchain 都不需要加载
                    from langchain.agents.structured_output import ToolStrategy

                    from utils.agent import agents as agent_factory
                    self._retry_policy = agent_factory.request_policy(self.model_key)
                    if self._retry_policy_overrides:
                        self._retry_policy = {
                            **self._retry_policy,
                            **self._retry_policy_overrides,
                        }
                    self._agent = agent_factory.get_agent(
                        self.model_key,
                        [],
                        self.system_prompt,
                        response_format=ToolStrategy(BatchExtractionVerdict),
                    )
        return self._agent

    def warm(self) -> None:
        """提示语已填时提前建模型，让配置错误在启动时暴露"""
        if self.enabled:
            self._model()

    def _item_content(
        self,
        sentence: str,
        target: dict,
        tree: Any,
        filter_methods: list[str],
        grounding: Any = None,
    ) -> str:
        """单条「句子 + 目标词」的完整判据文本（同时用作缓存键，与批组合无关）"""
        return build_item_content(
            self.kind,
            sentence,
            target,
            tree=tree,
            filter_methods=filter_methods,
            grounding=grounding,
        )

    def _content_batch(self, tasks: list[tuple[int, str, dict, Any, list[str], Any]]) -> str:
        """把多条判定项拼成一次请求；每条用 item_id 标注，便于按 id 映射结果"""
        lines = [
            f"本次语料类型：{self.kind}。",
            f"本次共 {len(tasks)} 条待判断语料。每条只判断自己的“待提取的词”，相互独立。",
            "返回结果必须为每条输入各一条：item_id 原样照抄，不能漏项、重复或新增 id。",
        ]
        for item_id, (_, sentence, target, tree, methods, grounding) in enumerate(tasks):
            lines.append("")
            lines.append(f"### 语料 {item_id}（item_id={item_id}）")
            lines.append(self._item_content(sentence, target, tree, methods, grounding))
        lines.append("")
        lines.append(
            "请把上述每条语料的判断结果放进 results：每个 item_id 恰好一条；"
            "extractable、grammar_semantic 都要给布尔值，"
            "extractable_reason 说明 extractable 的依据，grammar_semantic_reason 说明句法语义的依据。"
        )
        return "\n".join(lines)

    def _task_key(self, task: tuple[int, str, dict, Any, list[str], Any]) -> str:
        """单条判定的缓存键：不含 batch 编号，批组合变化不会降低命中率"""
        _, sentence, target, tree, methods, grounding = task
        return self._item_content(sentence, target, tree, methods, grounding)
