# encoding: utf8

"""特征抽取与图式选择 agent：FeatureAgent、SchemaAgent 及其 deep 构造辅助。

从 spatial_agents.py 拆出；公开类身份与原模块一致，原模块重新导出同一对象。
"""

import json
from pathlib import Path
from typing import Iterable

from langchain.agents.structured_output import ToolStrategy
from pydantic import BaseModel

from annotate import prompt_cache as pc
from annotate import prompt_examples as pe
from annotate import spatial_tools as st
from annotate import annotation_tables as tables
from annotate.spatial_agent_base import BaseAgent, _table_missing
from annotate.spatial_agent_models import (
    FreeFeatures,
    SchemaVerdict,
    _feature_model,
    _validate_feature_classes,
    validate_feature_values,
)
from annotate.spatial_agent_prompts import (
    FEATURE_CLASS_PROMPT_FILE,
    FEATURE_CLASS_USAGE_FILE,
    FEATURE_CLASS_USAGE_FLAT_FILE,
    FEATURE_FLAT_PROMPT_FILE,
    FEATURE_PROMPT_FILE,
    FEATURE_UNFILLED_PROMPT_FILE,
    SCHEMA_PROMPT_FILE,
    _render_feature_prompts,
    _subagent_specs,
    head_block,
)
from utils.agent import agents as agent_factory


def _build_deep_feature_agent(
    model_key: str,
    feature_classes: list[dict],
    main_tools: list,
    subagent_tools: list,
    head_prompt: str,
    class_prompts: list[str],
    *,
    allow_structured_retry: bool = True,
    timeout_seconds: float | None = None,
):
    """建特征抽取用的 deep agent：每类特征一个 subagent，主 agent 汇总成结构化特征对象

    head_prompt 与 class_prompts 由 FeatureAgent 构造期按 system_prompt/ 下的模板渲染好传进来
    （本函数是模块级函数，拿不到 agent 实例），class_prompts 与 feature_classes 一一对应。

    主 agent 只负责派发与汇总，subagent 做实际抽取；两者都不提供句法分析工具。
    """
    subagents = [
        {
            "name": spec["name"],
            "description": spec["description"],
            "system_prompt": prompt,
            "tools": subagent_tools,
        }
        for spec, prompt in zip(_subagent_specs(feature_classes), class_prompts, strict=True)
    ]

    return agent_factory.get_deep_agent(
        model_key,
        tools=main_tools,
        system_prompt=head_prompt,
        subagents=subagents,
        response_format=ToolStrategy(_feature_model(feature_classes), handle_errors=allow_structured_retry),
        timeout_seconds=timeout_seconds,
    )


class FeatureAgent(BaseAgent):
    """抽取单句的语义特征

    类别表填了默认走**单次调用**：把各类的判据拼进一份系统提示语，一次调用直接产出全部特征字段
    （每类一个列表字段，见 _feature_model）。deep=True 时改用原来的 deep agent（每类一个 subagent
    各自抽取、主 agent 汇总）——每次约 13 次模型往返，只在需要对照或 flat 抽得不好时开。

    表为空则退化成单个 agent 自由抽取，并把 source 标成 unfilled_config，
    提醒这不是按既定类别抽的（这种情形 deep 无效，一条老路走到底）。

    __init__ 只读表、校验与渲染提示语，不建模型（deep agent 建起来尤其贵）；--no-llm 下一次都不建。
    """

    NAME = "feature"
    INPUTS = ("sentence", "focus_word")
    OUTPUTS = ("features", "source", "reason")
    CONFIG_NOTE = "config_files/<语料类型>/annotate/feature_classes.json5（类型见 --corpus-type，默认 localization）"
    PROMPT_FILES = (
        FEATURE_FLAT_PROMPT_FILE,
        FEATURE_PROMPT_FILE,
        FEATURE_UNFILLED_PROMPT_FILE,
        FEATURE_CLASS_PROMPT_FILE,
        FEATURE_CLASS_USAGE_FILE,
        FEATURE_CLASS_USAGE_FLAT_FILE,
    )
    """都在这构造期读入，表为空时用不上的那几份也顺带校验（配置错早暴露）"""
    CACHEABLE_SOURCES = ("config", "unfilled_config")
    """成功抽到的特征按 user message 缓存：a 侧输入只由语料决定，原样复用（b 侧句子不同、键不同）"""

    def __init__(self, *, feature_classes: list[dict] | None = None, deep: bool = False,
                 examples_root: str | Path | None = None, **kwargs):
        # deep 必须在这里显式声明：build_agents 的 overrides（--feature-deep）按构造参数注入，
        # 让 **kwargs 原样落到 BaseAgent.__init__ 会因未知参数直接 TypeError。
        super().__init__(**kwargs)
        self.deep = bool(deep)
        self.example_groups = pe.load_examples("feature", self.corpus_type or st.DEFAULT_CORPUS_TYPE, root=examples_root)
        if feature_classes is not None:
            self.feature_classes = feature_classes
            self.table_path = "调用方注入的类别表，无路径"
        else:
            self.table_path = str(st.config_path("feature_classes", self.corpus_type))
            self.feature_classes = st.load_feature_classes(self.table_path)
        _validate_feature_classes(self.feature_classes, source=self.table_path)
        self.table_source = "config" if self.feature_classes else "unfilled_config"
        # 渲染放构造期而不是 _build()：llm=False 时 _build() 永不调用，放里面就没有任何不碰模型的
        # 路径能覆盖它；而且占位符写错属于配置错误，与「表填错」同一口径，应该启动时就报。
        if self.feature_classes:
            mode = "deep" if self.deep else "flat"
            self.system_prompt, self.class_prompts = _render_feature_prompts(
                self.feature_classes,
                self.prompts[FEATURE_PROMPT_FILE if mode == "deep" else FEATURE_FLAT_PROMPT_FILE],
                self.prompts[FEATURE_CLASS_PROMPT_FILE],
                mode=mode,
                usage=self.prompts[
                    FEATURE_CLASS_USAGE_FILE if mode == "deep" else FEATURE_CLASS_USAGE_FLAT_FILE
                ],
            )
        else:
            self.system_prompt = self.prompts[FEATURE_UNFILLED_PROMPT_FILE]
            self.class_prompts = []
        self._verdict_model: type[BaseModel] | None = None

    def response_model(self) -> type[BaseModel]:
        """特征输出模型：类别表已填 -> 按 key 建字段；未填 -> FreeFeatures

        建一次就缓存：批量请求与同步路径必须拿到同一个 schema；每次重建会让 pydantic
        类对象不同，既浪费也难排查。
        """
        if not self.feature_classes:
            return FreeFeatures
        if self._verdict_model is None:
            self._verdict_model = _feature_model(self.feature_classes)
        return self._verdict_model

    def supports_batch(self) -> bool:
        """deep 模式的主 agent 会派发 task 工具、subagent 在服务端批处理里跑不起来

        默认 flat（单次调用）可以原生批处理；deep 保留为同步回退，启动时会明确说明。
        """
        return not (self.feature_classes and self.deep)

    def _build(self):
        if not self.feature_classes:
            return agent_factory.get_agent(
                self.model_key, self.tools(), self.system_prompt,
                response_format=self.response_format(),
                timeout_seconds=self.request_timeout(),
            )
        if not self.deep:
            return agent_factory.get_agent(
                self.model_key,
                self.tools(),
                self.system_prompt,
                response_format=self.response_format(),
                timeout_seconds=self.request_timeout(),
            )
        return _build_deep_feature_agent(
            self.model_key,
            self.feature_classes,
            self.tools(),
            self._subagent_tools(),
            self.system_prompt,
            self.class_prompts,
            allow_structured_retry=self.allow_structured_retry,
            timeout_seconds=self.request_timeout(),
        )

    def _subagent_tools(self) -> list:
        """特征负责人直接按句意判断，不提供句法分析工具。"""
        return []

    def tools(self) -> list:
        return []

    def _content(self, sentence: str, focus_word: dict) -> pc.PromptParts:
        """各模式共用：按关注词选中的示例在前，本条句子与关注词在后，不传句法证据

        示例只随关注词变化，同一组关注词的记录可以共用这段前缀；句子与下标每条都不同，
        所以放在最后。提示语里对「用户消息中那段关注词」的指代已按这个顺序改过。
        """
        examples = pe.example_block(self.example_groups, focus_word, "feature")
        stable = f"{examples}\n" if examples else ""
        dynamic = (
            f"{head_block(focus_word, corpus_type=self.corpus_type)}\n"
            f"句子：{sentence}\n"
            f"请抽取这个句子的语义特征。"
        )
        return pc.PromptParts(stable, dynamic)

    def _ask(self, content: str) -> dict:
        """发一次请求，转成与 run() 同形的结果 dict（成功与失败两种形状）"""
        try:
            data = self._invoke(content).model_dump()
        except Exception as e:
            return {"features": {}, "source": "error", "reason": f"调用失败：{e!r}"}

        # 类别表已填时 data 直接就是特征字段；未填（FreeFeatures）时特征装在 features 键下
        features = data.get("features") if set(data) == {"features"} else data
        features = features or {}
        # 结构化输出之后的业务校验（A2）：形状对了不代表取值对，闭集越界与未定义键都要留痕。
        # 校验结果只**记录**不改值——要不要纠正由人工/复核流程决定，这里不猜模型的意思。
        validation = validate_feature_values(features, self.feature_classes)
        return {
            "features": features,
            "source": self.table_source,
            "reason": "",
            "validation": validation,
        }

    def _sync_cache_eligible(self, result: dict) -> bool:
        """闭集越界/缺失的特征结果不能跨进程复用，否则续跑会跳过人工复核。"""
        if not super()._sync_cache_eligible(result):
            return False
        validation = result.get("validation")
        return not isinstance(validation, dict) or validation.get("ok") is True

    def run(self, sentence: str, focus_word: dict) -> dict:
        if not self.llm:
            return {"features": {}, "source": "no_llm", "reason": "未调用 LLM（--no-llm）"}
        return self._cached_or_ask(self._content(sentence, focus_word), self._ask)

    def describe(self) -> str:
        n = len(self.feature_classes)
        tail = "" if n else "（未填写，自由抽取）"
        mode = "deep" if (n and self.deep) else "单次调用"
        # 模式两种都印（--no-llm 也印）：flat / deep 渲染的是两份不同的 system prompt，
        # 启动时看不出这次读的是哪一份，对照实验就说不清跑的是哪条路
        if not self.llm:
            return f"feature：未调用 LLM；特征类别 {n} 类（{mode}）{tail}（{self.table_path}）"
        return f"feature：模型 {self.model_key}；特征类别 {n} 类（{mode}）{tail}（{self.table_path}）"

    def config_report(self) -> dict:
        n = len(self.feature_classes)
        return {
            "table": "feature_classes",
            "path": self.table_path,
            "summary": f"{n} 类特征",
            "empty": not n,
            "missing": _table_missing(self.table_path),
            "warnings": [],
            "degrade": "feature_agent 退化为自由抽取，结果的 features_source 记成 unfilled_config",
        }


class SchemaAgent(BaseAgent):
    """取单句的 schema：先按关注词收窄、再查表；都未命中时由 LLM 从该类的候选里挑一个最接近的

    schema 名是「组名 + 编号」（如「上12」「下1」），所以选图式的两步顺序是固定的：

    1. 按上游传下来的关注词排除别的**词条**的图式（见 st.schema_candidates）。词条可以用
       words 声明自己覆盖哪些词形（外面/外边/外头 都归「外」），关注词落在
       {组名} ∪ words 里就取这一组，名字仍用组名——判定表因此只需按类写一份；
    2. 在剩下的图式里按语义特征匹配（见 st.lookup_schema），命中即用，不再调模型。

    两步都没命中才动用 LLM，且**只让它在候选里挑**（source="llm"）：名字落在两套编号之间
    的话，判定环节按名字查表就再也对不上，schema 也就白抽了。

    唯一例外是该关注词所属的词条下一条图式都没有（表还没填、或这个词还没开始收，只有 words
    占位）：没有候选可挑，退化为自由命名（source="llm_free"，旧口径），名字仍要求符合
    「组名 + 编号」的格式——自由命名与候选名单共用 class_word 这一个前缀（见 run），两处不同源
    的话，别名那一路（关注词「外面」归「外」）的自由命名会全被拒成 llm_invalid；
    合不上格式、或挑了候选名单外的名字，记 source="llm_invalid" 并让 name 为 None——
    宁可如实留空，也不把一个下游对不上的名字写进结果。空表曾长期是本仓库的常态，
    这条退路保证它照旧跑得出可看的 schema，而不是整栏皆空。
    """

    NAME = "schema"
    INPUTS = ("sentence", "features", "focus_word")
    OUTPUTS = ("name", "reason", "source")
    CONFIG_NOTE = "config_files/<语料类型>/annotate/schema_table.json5（match 的键取自同目录的 feature_classes.json5）"
    PROMPT_FILES = (SCHEMA_PROMPT_FILE,)
    VERDICT_MODEL = SchemaVerdict
    CACHEABLE_SOURCES = ("llm", "llm_free")
    """成功选出的名字按 user message 缓存：a 侧输入只由语料决定，原样复用
    （查表命中在缓存之前就返回、不进缓存；llm_invalid 与 error 不入缓存，留待各候选重试）"""

    def __init__(
        self,
        *,
        table: dict | None = None,
        feature_keys: Iterable[str] | None = None,
        examples_root: str | Path | None = None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.example_groups = pe.load_examples("schema", self.corpus_type or st.DEFAULT_CORPUS_TYPE, root=examples_root)
        if table is not None:
            self.table = table
            self.table_path = "调用方注入的 schema 表，无路径"
        else:
            self.table_path = str(st.config_path("schema_table", self.corpus_type))
            self.table = st.load_schema_table(self.table_path)
        # 特征键用来校验 match 里没有写错的键：写错一个键不会报错，只会让那条图式永远匹配不上。
        # 类别表为空（feature_agent 自由抽特征、键名不定）时给空集，该项校验自动跳过。
        # 取类别表必须带上同一个 corpus_type：否则趋向动词的 schema 表会拿方位词的键去校验，
        # 轻则误报「键不存在」、重则把 feature_classes 为空当理由静默跳过校验。
        if feature_keys is not None:
            self.feature_keys = set(feature_keys)
            self.feature_table_path = "调用方给的特征键，无路径"
        else:
            self.feature_table_path = str(st.config_path("feature_classes", self.corpus_type))
            self.feature_keys = {c["key"] for c in st.load_feature_classes(self.feature_table_path)}
        st.validate_schema_table(
            self.table,
            self.feature_keys,
            source=self.table_path,
            feature_source=self.feature_table_path,
        )

    @property
    def schema_names(self) -> list[str]:
        """表里已有的全部 schema 名（平铺口径，describe/--list 用）"""
        return list(st.schema_candidates(self.table))

    def _build(self):
        return agent_factory.get_agent(
            self.model_key, [], self.system_prompt, response_format=self.response_format(),
            timeout_seconds=self.request_timeout(),
        )

    def run(self, sentence: str, features: dict, focus_word: dict) -> dict:
        # 适配器取不到状态里的值时会给 None，这里兜一下，避免查表时 TypeError
        features = features or {}
        word = (focus_word or {}).get("word") or ""
        # 关注词归属的词条（组名）。收窄、候选名单、自由命名的格式校验三处必须同源：
        # 别名那一路（关注词「外面」归「外」）要是各算各的，名字就会对不上。
        class_word = st.schema_group_key(self.table, focus_word)
        local = tables.schema_from_table(self.table, features, focus_word)
        if local is not None:
            return local

        candidates = st.schema_candidates(self.table, focus_word)
        miss = self._miss_note(word, class_word, candidates)
        if not self.llm:
            return tables.schema_without_model(self.table, focus_word)

        content = self._content(sentence, features, focus_word, word, class_word, miss, candidates)
        return self._cached_or_ask(content, lambda c: self._ask(c, word, class_word, candidates))

    def _ask(self, content: str, word: str, class_word: str | None, candidates: dict) -> dict:
        """发一次请求并把名字校验成 run() 的同形结果（成功与失败两种形状）

        校验挡掉的是「名字下游对不上」：候选名单外的名字、自由命名时不合格式的名字都记成
        llm_invalid 并不入缓存（见 CACHEABLE_SOURCES）——同一句话换个候选重试时还能再问一次。
        """
        try:
            verdict: SchemaVerdict = self._invoke(content)
        except Exception as e:
            return {"name": None, "source": "error", "reason": f"调用失败：{e!r}"}

        # 保留私有 _ask 的调用形状；本侧词形由原参数还原，校验与 all_in_one 共用纯函数。
        return tables.schema_from_model(self.table, {"word": word}, verdict.model_dump())

    def _miss_note(self, word: str, class_word: str | None, candidates: dict) -> str:
        """没走成查表这一步的原因，写进 reason 与提示语（三种情形的下一步动作完全不同）

        class_word 是关注词归属的词条名：关注词是别名（「里面」归「里」）时，两者措辞不能混用
        ——说成「表里还没有关注词「里面」的图式」是错的，表里有「里面」，它是「里」的词形。
        """
        return tables.schema_miss_note(word, class_word, candidates)

    def _content(
        self,
        sentence: str,
        features: dict,
        focus_word: dict,
        word: str,
        class_word: str | None,
        miss: str,
        candidates: dict,
    ) -> pc.PromptParts:
        """按关注词选出的示例与候选名单在前，本条句子、特征与关注词在后

        示例与候选名单只随关注词所属词条变化：同一词条的记录共用同一段前缀。句子、关注词
        下标和上游特征每条都不同，放在最后。提示语里「消息第一行」「消息开头」这类指代
        已改成「关注词那一段」，与这里的顺序一致。
        """
        examples = pe.example_block(self.example_groups, focus_word, "schema")
        head = (
            f"{head_block(focus_word, corpus_type=self.corpus_type)}\n"
            f"句子：{sentence}\n"
            f"语义特征：{json.dumps(features, ensure_ascii=False)}\n"
            f"{miss}。"
        )
        if not candidates:
            # 前缀与候选名单同源（class_word），否则「外面」这一类自由命名出的名字与查表路径对不上
            prefix = class_word or word
            style = f"，格式为「{prefix} + 编号」（如 {prefix}1）" if prefix else ""
            stable = f"{examples}\n" if examples else ""
            return pc.PromptParts(stable, head + f"请自行给出一个 schema 名{style}。")
        note = f"这些候选属于关注词所属的「{class_word}」这一类。" if class_word and class_word != word else ""
        stable = "\n".join(
            part
            for part in (
                examples,
                note
                + "本侧可选的图式候选如下；只能从中挑一个最接近的，名字原样照抄"
                "（不要自造名字、不要改编号）：\n"
                + st.render_schema_candidates(candidates)
                + "\n一个候选的命中条件有多组（用「／」分开）时，命中任意一组即可；"
                "都不完全吻合时挑差别最小的那个，并在 reason 里说明差在哪。",
            )
            if part
        ) + "\n"
        dynamic = head + "请从上面的候选名单里选一个最接近的图式。"
        return pc.PromptParts(stable, dynamic)

    def _group_summary(self) -> str:
        """「M 个词条（覆盖 K 个词形…）」这段摘要：词条数 + 它们声明的词形数

        顺带核对一次词表：words 里写了本语料类型词表外的词形（多半是错字）时，那个词形永远
        当不成关注词、这条配置静默失效，这里把它点出来（不在词表里只作提示，不改动其他部分，
        也不给 config_report 加键——那边逐个 agent 断言了键集合）。
        """
        schemas = self.table.get("schemas") or {}
        forms = st.schema_forms(self.table)
        vocab = st.load_focus_vocab(self.corpus_type or st.DEFAULT_CORPUS_TYPE).get(
            self.corpus_type or st.DEFAULT_CORPUS_TYPE, set()
        )
        unknown = [form for form in forms if form not in vocab]
        tail = f"，其中 {len(unknown)} 个不在本语料类型词表里：{'、'.join(unknown)}" if unknown else ""
        return f"{len(schemas)} 个词条（覆盖 {len(forms)} 个词形{tail}）"

    def describe(self) -> str:
        count = len(self.schema_names)
        groups = len(self.table.get("schemas") or {})
        if not self.llm:
            return f"schema：查表 {count} 条（{self.table_path}；未调用 LLM）"
        tail = f"＋LLM 在候选里挑：{self._group_summary()}" if groups else "＋LLM 自由命名（表为空）"
        return f"schema：查表 {count} 条{tail}（{self.table_path}）"

    def config_report(self) -> dict:
        groups = len(self.table.get("schemas") or {})
        count = len(self.schema_names)
        return {
            "table": "schema_table",
            "path": self.table_path,
            "summary": f"{count} 条图式／{self._group_summary()}",
            "empty": not groups,
            "missing": _table_missing(self.table_path),
            "warnings": [],
            "degrade": "查表必然未命中，schema 交由 LLM 自由命名（source=llm_free）",
        }
