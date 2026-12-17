# encoding: utf8

"""规则改写与诊断类 agent：RealityAgent、AlterAgent、SemanticAgent、SynonymAgent。

从 spatial_agents.py 拆出；公开类身份与原模块一致，原模块重新导出同一对象。
"""

from concurrent.futures import ThreadPoolExecutor
from typing import Iterable

from extract.llm_screen import sentence_screening
from extract.records import extractable_reason, grammar_semantic_reason, grammar_semantic_value

from annotate import spatial_tools as st
from annotate.spatial_agent_base import BaseAgent, _table_missing
from annotate.spatial_agent_models import (
    SynonymVerdict,
    semantic_blank,
    semantic_verdict_result,
)
from annotate.spatial_agent_prompts import (
    FOCUS_A_ABSENT,
    FOCUS_B_ABSENT,
    FOCUS_ROLE_ORIGINAL,
    FOCUS_ROLE_REPLACEMENT,
    PROMPT_SOURCE_CONFIG,
    REALITY_PROMPT_FILE,
    SYNONYM_PROMPT_FILE,
    _FOCUS_TAIL,
    pair_head_block,
)
from utils.agent import agents as agent_factory


# --------------------------------------------------------------------------
# 四、独立 agent
# --------------------------------------------------------------------------


class RealityAgent(BaseAgent):
    """判断句中的关注词是否表达本类语料认定的空间语义——全流程的第一道闸门

    方位词/趋向动词有一大批用法根本不指空间：「会议上」「理论上」「三天内」是引申与时间用法，
    「笑起来」「看出来」「走出困境」是时体、结果与比喻用法。那些句子照旧往下走的话，抽出的语义
    特征与 schema 只是把引申义硬套进空间框架，白跑一遍后面四个 agent。本 agent 只答一件事：
    关注词在**这一句**里是不是在说空间里的位置、方向或位移。

    **判据与语料筛选完全同一份实现**：新语料直接读 ``focus_word["screening"]``（由
    ``sentence_screening`` 写进记录，见 ``spatial_tools.pick_focus_words``），不发请求；只有旧语料
    没有 screening 时，才用同一份 ``system_prompt/extract/judgement_criteria.txt`` 与
    ``sentence_screening.build_item_content`` 回退问一次。筛选提示语缺失时本 agent 不另起一套
    判据，直接按 no_llm 放行；``config_files/<类型>/extractable.txt`` 仍由筛选模板注入，
    正式 all_in_one 不读取这份筛选判据。

    只判关注词，不判整句：句中没有别的空间信息、只有这一个引申用法时也判 False；反过来，
    句中别处在讲空间也不改变结论——判的是这个词。

    输出 is_spatial_scene（bool）与 reason；判不出来时 is_spatial_scene 为 None，并如实记 source：
    未调 LLM（no_llm）、没有关注词可判（no_focus）、没有句子（no_sentence）、调用失败（error）。
    这些情形都由**图**放行（见 spatial_graphs.reality_gate）：闸门只拦 is_spatial_scene=False
    这一种，它的错法只能是「漏掉几句引申用法」，不能是「把整批记录挡在门外」。

    不问重复的问题：同一位置同一句的 screening 判定直接复用；没有 screening 的旧语料才按
    user message 去重、预填充（见 prefill），节点读缓存。
    """

    NAME = "reality"
    INPUTS = ("sentence", "focus_word")
    OUTPUTS = ("is_spatial_scene", "reason", "source")
    CONFIG_NOTE = (
        "system_prompt/extract/judgement_criteria.txt（与语料筛选共用）；"
        "config_files/<语料类型>/extractable.txt 是提取判据片段（由该模板注入，正式标注不重筛）"
    )
    PROMPT_FILES = (REALITY_PROMPT_FILE,)
    PROMPT_SOURCE = PROMPT_SOURCE_CONFIG
    USES_SCREENING_PROMPT = True
    VERDICT_MODEL = sentence_screening.ExtractionVerdict
    CACHEABLE_SOURCES = ("llm",)
    """成功的判定按 user message 缓存：预填充整批判一次，节点按 message 读（见 prefill）"""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        # extractable.txt 既是筛选模板的注入源，也作为诊断信息保留在这里；
        # 它不是独立的 LLM 回退提示语。
        self.criteria_prompt = self.prompts.get(REALITY_PROMPT_FILE, "")
        self.screening_prompt_path: str | None = None
        kind = self.corpus_type or st.DEFAULT_CORPUS_TYPE
        try:
            path = sentence_screening.prompt_path(kind)
            prompt = sentence_screening.load_system_prompt(kind)
        except Exception:  # noqa: BLE001 —— 提示语没配好时不另判一套，下面按 no_llm 处理
            path, prompt = None, ""
        if prompt.strip():
            self.screening_prompt_path = str(path)
            self.prompt_paths["screen"] = str(path)
            self.prompts["screen"] = prompt
            self.system_prompt = prompt
        else:
            # 筛选提示语没填时不再拿 extractable.txt 另判一套：两份判据必然分叉。
            # criteria_prompt 保留作诊断信息；本 agent 只复用已有 screening，
            # 没有 screening 就按 no_llm 放行（与筛选器“提示语为空则不调模型”一致）。
            self.llm = False

    def screening_result(self, focus_word: dict | None) -> dict | None:
        """从关注词上取已记录的筛选判定；没有（旧语料/no_llm）时返回 None"""
        screening = (focus_word or {}).get("screening")
        if not isinstance(screening, dict):
            return None
        value = screening.get("extractable")
        reason = extractable_reason(screening)
        if value is True:
            return {"is_spatial_scene": True, "reason": reason, "source": "screening"}
        if value is False:
            return {"is_spatial_scene": False, "reason": reason, "source": "screening"}
        return {
            "is_spatial_scene": None,
            "reason": reason or "筛选阶段未给出可用的空间判定",
            "source": screening.get("source") or "screening_error",
        }

    def _build(self):
        return agent_factory.get_agent(
            self.model_key,
            self.tools(),
            self.system_prompt,
            response_format=self.response_format(),
        )

    def _content(self, sentence: str, focus_word: dict) -> str:
        """本 agent 的 user message：与语料筛选逐字同一份拼装

        单独抽出来是为了让缓存键与真正发出去的请求**同源**：预填充按它去重、run() 按它查缓存，
        两处拼出不同的串就意味着缓存永远不命中（多花的那份钱还看不出来）。
        """
        focus_word = focus_word or {}
        return sentence_screening.build_item_content(
            self.corpus_type or st.DEFAULT_CORPUS_TYPE,
            sentence,
            focus_word,
            tree=focus_word.get("match_tree") or [],
            filter_methods=focus_word.get("filter_methods") or (),
            grounding=focus_word.get("grounding"),
        )

    def _ask(self, content: str) -> dict:
        """发一次请求，转成与 run() 同形的结果 dict（成功与失败两种形状）"""
        try:
            verdict = self._invoke(content)
        except Exception as e:  # 单条记录失败不该带走整批，如实记下原因（图会放行，见 reality_gate）
            return {"is_spatial_scene": None, "source": "error", "reason": f"调用失败：{e!r}"}
        return {
            "is_spatial_scene": bool(verdict.extractable),
            "reason": verdict.extractable_reason,
            "source": "llm",
        }

    def prefill(self, queries: Iterable[tuple[str, dict | None]], workers: int = 1) -> dict:
        """跑批前把整批原句判一遍（去重），节点随后按 message 读缓存

        与 spatial_tools.prefill_ltp 同一套做法、同一个理由：同一件判定的重复请求应当在进入
        线程池之前去掉。一条语料按规则表展开成多个候选状态、每个状态都要过这道闸门，而它们
        问的是**逐字相同**的一句原话——不去重就是几倍的调用（实测 1782 条记录只对应 200 个原句，
        其中 1283 条记录只对应 157 个原句）。

        queries 是 [(原句, 关注词), ...]，由图自己声明哪些记录会走到闸门（见
        spatial_graphs.GraphSpec.gate_queries）：改写未命中的记录不经过闸门，就不该判。

        Args:
            queries (Iterable[tuple[str, dict | None]]): 去重前的待判清单
            workers (int): 并发数，取跑批的 --workers（模型由跑批入口提前 warm 好）

        Returns:
            dict: {"queries", "unique", "asked", "failed", "skipped", "reused"}
                queries  传进来多少条（= 会走到闸门的状态数）
                unique   去重后真正要判的原句数
                asked    实际发出去的请求数（已判过的那部分不再问）
                failed   失败且未入缓存的数量（这些会在各自候选上再问一次）
                skipped  没有句子/关注词、无从判断因而未发的数量
                reused   直接复用了记录里 screening 判定、未发请求的数量
        """
        stat = {"queries": len(queries), "unique": 0, "asked": 0, "failed": 0,
                "skipped": 0, "reused": 0, "cache_reused": 0}
        contents: dict[str, None] = {}  # 去重且保序（dict 自 3.7 起保插入序）
        for sentence, focus_word in queries:
            if not sentence or not (focus_word or {}).get("word"):
                # run() 对这两种情形本来就不发请求（无句子 / 无关注词），这里也别算进待判清单
                stat["skipped"] += 1
                continue
            if self.screening_result(focus_word) is not None:
                # 新语料已有筛选判定：同一份实现、同一个结论，不再问模型。
                stat["reused"] += 1
                continue
            contents[self._content(sentence, focus_word)] = None
        stat["unique"] = len(contents)
        if not self.llm:
            self._log_agent_event("prefill_finished", **stat)
            return stat
        todo = []
        for content in contents:
            if self._cache_get(content) is not None:
                continue
            stored = self._sync_cache_lookup(content)
            if stored is not None:
                self._cache_put(content, stored)
                stat["cache_reused"] += 1
                continue
            todo.append(content)
        stat["asked"] = len(todo)
        if todo:
            # 先报「开始」再进线程池：下面的汇总行要等全部判完才打印，而单条请求
            # 卡住时（接口超时/重试）屏幕上会只剩 LTP 预填充那一行，看不出已经
            # 进到闸门阶段。这条把「卡在 reality 预填充」与「根本没走到」分开。
            print(f"  reality 预填充开始：{len(todo)} 个请求（workers={max(1, workers)}）", flush=True)
        done = 0
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            for content, result in zip(todo, pool.map(self._ask, todo), strict=False):
                self._cache_put(content, result)
                self._sync_cache_put(content, result)
                if result.get("source") != "llm":
                    stat["failed"] += 1
                done += 1
                if done == 1 or done % 10 == 0:
                    print(f"  reality 预填充已判 {done}/{len(todo)}", flush=True)
        self._log_agent_event("prefill_finished", **stat)
        return stat

    def run(self, sentence: str, focus_word: dict) -> dict:
        """判这一句里的关注词是不是在说现实空间；判不了就给 None 并记下是哪种判不了

        四种 source 分开记而不是都回 None：汇总里要能看出「这一批有多少条压根没判」
        （见 spatial_graphs._tally_reality），混成一种就分不清「没问模型」与「模型说判不了」了。

        先看记录里有没有 screening 判定（与语料筛选同一份实现，见 screening_result）：有就直接
        复用，不发请求。没有时再查预填充缓存（见 prefill）；缓存也没有才发请求。``--no-llm``
        只禁止发请求，不会把已有的 screening 判定作废。
        """
        screening = self.screening_result(focus_word)
        if screening is not None:
            return screening
        if not self.llm:
            return {"is_spatial_scene": None, "source": "no_llm", "reason": "未调用 LLM（--no-llm）"}
        word = (focus_word or {}).get("word")
        if not sentence:
            return {
                "is_spatial_scene": None,
                "source": "no_sentence",
                "reason": "没有可判的句子（语料记录的 sentence 字段不可用）",
            }
        if not word:
            return {
                "is_spatial_scene": None,
                "source": "no_focus",
                "reason": "这条记录没有取到关注词，无从判断是哪个词在表达空间",
            }
        return self._cached_or_ask(self._content(sentence, focus_word), self._ask)

    def describe(self) -> str:
        tail = f"模型 {self.model_key}" if self.llm else "未调用 LLM"
        prompt = self.screening_prompt_path or self.prompt_paths[REALITY_PROMPT_FILE]
        note = "；有 screening 判定时直接复用" if self.llm else ""
        return f"reality：{tail}（提示语 {prompt}{note}）"


class AlterAgent(BaseAgent):
    """按 index 定位切片中的关注词，用规则表里各组的 replacements 逐一替换，得到一批待选句。

    规则表每组形如 {"words": [...], "replacements": [...]}：关注词落在某组的 words 里，
    就用该组的 replacements 替换（排除关注词本身），见 spatial_tools.alter_sentence。

    句内**每个**目标词位置各出一批候选（见 expand_positions）：一条记录只改一个位置，其余目标词
    原样保留作参照。哪个词算目标词由 spatial_tools.pick_focus_words 定；位置之间不组合。

    纯规则，不调 LLM。rules 可由构造参数注入，于是同一个类能按不同规则表建多份供对照实验
    （spatial_runner.py --alter-rules 走的就是这条路）。构造时按 st.validate_alter_rules 校验，
    填错当场抛错。

    规则表按语料类型取：config_files/<类型目录>/alter_rules.json5（见 st.config_path），
    由 --corpus-type 决定、构造期注入。不给 --alter-rules 时读的就是本组那张表；
    --alter-rules 给了路径则以它为准（换表跑对照实验）。本组表为空（文件缺失或 groups 空）
    时一条都不改写，跑批启动时会打一条告警（见 spatial_runner._print_config_tables）。
    """

    NAME = "alter"
    INPUTS = ("sentence_slice", "focus_word")
    OUTPUTS = ("slices", "sentences", "applied", "detail")
    NEEDS_LLM = False
    CONFIG_NOTE = "config_files/<语料类型>/alter_rules.json5（类型见 --corpus-type，默认 localization）；--alter-rules 可另行指定路径"

    def __init__(self, *, rules: dict | None = None, rules_path: str | None = None, **kwargs):
        super().__init__(**kwargs)
        if rules is not None:
            # 规则表来源只用于 describe() 与启动期告警：注入了非默认的表时，能一眼看出这次跑的是哪张。
            # 只给了 rules 没给 rules_path 时（注入通道，见 build_agents 的 overrides）不能说成默认路径
            # ——那个文件多半既不存在、也不是这份规则的来处。
            self.rules = rules
            self.table_path = rules_path or "调用方注入的规则表，无路径"
        else:
            self.table_path = str(rules_path or st.config_path("alter_rules", self.corpus_type))
            self.rules = st.load_alter_rules(self.table_path)
        # 表填错要在构造 agent（启动）时当场报，不能等跑到某条记录才吞掉——两条分支都走这里，
        # 默认读表、--alter-rules 注入、verify 注入规则一并覆盖（见 st.validate_alter_rules）。
        st.validate_alter_rules(self.rules, source=self.table_path)

    @property
    def rules_path(self) -> str:
        """兼容旧名（spatial_runner 的告警、文档里都这么叫）：与 table_path 同一个值"""
        return self.table_path

    def _replacement_sentence(
        self,
        sentence_slice: list[str],
        focus_word: dict,
        replacement: str,
        raw_block: str | None,
        replacement_slice: list[str],
    ) -> str:
        """生成一个候选的 b 侧句子：有原文时按 focus span 替换，否则拼接改写后的切片

        ``raw_block`` 传入的是**保留空白的原句**；有它就必须在原文里定位成功，定位
        失败时由 ``st.raw_span_for_focus`` / ``st.replace_raw`` 明确报错，而不是让 a
        侧看原文、b 侧看拼接结果。旧记录没有原文时用 ``replacement_slice`` 拼接——
        不能拼回原切片，否则 b 侧会原样重复 a 句、替换词根本不出现。
        """
        if raw_block is None:
            return st.join_slice(replacement_slice)
        span = st.raw_span_for_focus(sentence_slice, raw_block, focus_word)
        if span is None:
            raise ValueError(
                f"改写句无法按原文定位目标词 {focus_word.get('word')!r}"
                f"（index={focus_word.get('index')!r}，span={focus_word.get('span')!r}）"
            )
        return st.replace_raw(raw_block, span, replacement, focus_word.get("word"))

    def run(
        self, sentence_slice: list[str], focus_word: dict, raw_sentence: str | None = None
    ) -> dict:
        """按**一个**位置改写出全部待选句：slices 是"词的列表的列表"，sentences 是对应的句子字符串

        句内多个位置各出一批候选是 expand_positions 的事，本方法只管一个位置（口径见
        spatial_tools.alter_sentence：只动 index 处的那个 token）。

        ``raw_sentence`` 是保留空白的原文：给了就用它生成 b 侧句子，a 侧也应由调用方
        原样传入同一份原文；没给（旧记录）才退回 ``join_slice(改写后的切片)``，保证 b
        侧仍是替换后的句子而不是 a 句的副本。
        """
        slices, detail = st.alter_sentence(sentence_slice, focus_word or {}, self.rules)
        focus = focus_word or {}
        return {
            "slices": slices,
            "sentences": [
                self._replacement_sentence(
                    sentence_slice,
                    focus,
                    candidate["replacement"],
                    raw_sentence,
                    slice_,
                )
                for candidate, slice_ in zip(detail["candidates"], slices, strict=False)
            ],
            "applied": bool(detail["applied"]),
            "detail": detail,
        }

    def expand_positions(
        self,
        sentence_slice: list[str],
        focus_words: list[dict],
        raw_sentence: str | None = None,
    ) -> tuple[list[dict], list[dict]]:
        """把句内**每个**目标词位置各展开成一批待选句，摊平成一条待选句一项

        位置之间**不组合**：一条记录只改一个位置，句里其余目标词原样保留作参照。所以
        "一条语料展开成几个待选句"= 各位置的候选数之和，`candidate_index` 在这份**全展开**上
        连续编号——排序键 (line_no, candidate.index) 要求同一行内唯一（见
        spatial_graphs.record_order_key），按位置重新从 0 编号会撞键。

        每项形如：
            {"candidate_index": 0, "candidate_total": 4, "word": "上", "span": [2],
             "focus_index": 2, "focus_order": 1, "candidate_order": 3,
             "focus_word": {"index": 2, "word": "上", "kind": "方位词", ...},
             "slice": [...], "sentence": "在硬件中说…", "replacement": "中",
             "source": "groups[0]", "group": ["上", "中", "里"]}   # group 是该组的 words 命中集

        ``raw_sentence`` 是保留空白的原文：给了它，每项的 ``sentence`` 就是原文在
        focus span 处替换后的字符串，``slice`` 仍是 token 列表；没给（旧记录）时
        ``sentence`` 退回 ``join_slice(slice)``。图、预规划与 PairPreparer 必须传同一份
        原文，否则预填充看到的是另一批字符串。

        focus_index / focus_word 标明"这一条改的是哪个位置上的哪个词"：同一条语料里
        `上@3` 与 `上@5` 会有各自的一批候选，只有带着位置才分得开（见 spatial_graphs.alter_node）。

        focus_order / candidate_order 是拼记录 id 用的两个**从 1 起**的层级序号（见
        spatial_graphs._record_id）：前者是"句内第几个目标词位置"（按本方法的循环顺序，
        展开不出候选的位置也占号，所以同句 id 会跳号），后者是"该位置自己的第几个替换句"
        （按规则表顺序）。四个编号各是各的口径，别混：candidate_index 是全展开上从 0 起的
        连续号（排序键用），focus_index 是句内第几个 token（0 基下标，"是不是同一位置"看它）
        ——后两个只用来拼 id（候选 dict 上的这两个键不直接落盘，落盘的是它们拼出的顶层 id）。

        returns 的 details 与**位置**一一对应（不是与候选一一对应），形如
        [{"focus_word": ..., "detail": ...}]，detail 是 spatial_tools.alter_sentence 的原样
        改写详情；某位置展开不出候选时它照样在 details 里（调用方靠 detail["reason"] 记原因），
        只是不进候选表——它没有可写的记录，一个坏位置不连坐其它位置。

        跑批前的展开（spatial_graphs.alter_init_states）、节点里取自己那一条、预填充清点句子
        三处都走本方法，保证"这条语料展开成几个待选句"与"记录里选中的是哪个候选"不会对不上。
        """
        candidates: list[dict] = []
        details: list[dict] = []
        focus_order = 0
        used_orders: set[int] = set()
        for focus_word in focus_words or []:
            if not isinstance(focus_word, dict):
                continue
            # 每个目标词位置都占一个号：第二段要回答「句内第几个目标词位置」，
            # 不是「第几个展开出候选的位置」。空位置照样占号，所以同句 id 会出现跳号。
            # v3 候选自带原始候选编号（candidate_index，1 起）；优先使用它，
            # 旧 match_tree 没有该编号时仍按遍历顺序从 1 递增。
            source_order = focus_word.get("candidate_index")
            if (
                isinstance(source_order, int)
                and not isinstance(source_order, bool)
                and source_order >= 1
                and source_order not in used_orders
            ):
                focus_order = source_order
            else:
                focus_order += 1
                while focus_order in used_orders:
                    focus_order += 1
            used_orders.add(focus_order)
            result = self.run(sentence_slice, focus_word, raw_sentence)
            detail = result["detail"]
            details.append({"focus_word": focus_word, "detail": detail})
            if not detail["candidates"]:
                # 这个位置展开不出候选：不进候选表，但上面已经占过号了
                continue
            for candidate_order, (candidate, slice_, sentence) in enumerate(
                zip(detail["candidates"], result["slices"], result["sentences"], strict=False), start=1
            ):
                candidates.append(
                    {
                        "candidate_index": len(candidates),
                        # 全展开完才知道总数，循环后统一回填（只此一处，免得就地算错）
                        "candidate_total": None,
                        "word": detail["word"],
                        "span": detail["span"],
                        "focus_index": focus_word.get("index"),
                        # 从 1 起的两个层级序号，只用来拼记录 id（见 spatial_graphs._record_id）
                        "focus_order": focus_order,
                        "candidate_order": candidate_order,
                        "focus_word": focus_word,
                        "slice": slice_,
                        "sentence": sentence,
                        **candidate,
                    }
                )
        for candidate in candidates:
            candidate["candidate_total"] = len(candidates)
        return candidates, details

    def expand(
        self,
        sentence_slice: list[str],
        focus_word: dict,
        raw_sentence: str | None = None,
    ) -> tuple[list[dict], dict]:
        """只按一个位置改写（expand_positions 的单位置薄包装）

        保留给"只关心一个关注词"的调用点；跑批链路走 expand_positions（句内每个位置各一批）。
        返回 (待选句列表, 该位置的 detail)；没有待选句时列表为空，原因在 detail["reason"]。
        """
        candidates, details = self.expand_positions(
            sentence_slice, [focus_word or {}], raw_sentence=raw_sentence
        )
        return candidates, (details[0]["detail"] if details else {})

    def plan_all_positions(
        self,
        sentence_slice: list[str],
        focus_words: list[dict],
        raw_sentence: str | None = None,
    ) -> list[str]:
        """只算出全部位置的全部待选句、无任何副作用

        供图在跑批之前统计"整批会出现哪些句子"，以便一次性预填充 LTP（见 spatial_graphs.*_plan）。
        与 run()/expand_positions() 同源，保证预填充的句子和图里真正会用到的一致：漏掉任何一个
        待选句，它就会在线程池里第一次遇到时才做句法分析，而推理在锁外，多线程下就是并发调同一份 LTP。
        传入的原文也必须与节点里使用的那一份相同，否则预规划看到的是另一批字符串。
        """
        candidates, _ = self.expand_positions(
            sentence_slice, focus_words, raw_sentence=raw_sentence
        )
        return [candidate["sentence"] for candidate in candidates]

    def plan_all(
        self,
        sentence_slice: list[str],
        focus_word: dict,
        raw_sentence: str | None = None,
    ) -> list[str]:
        """只算出一个位置的全部待选句（plan_all_positions 的单位置薄包装）"""
        return self.plan_all_positions(
            sentence_slice, [focus_word or {}], raw_sentence=raw_sentence
        )

    def describe(self) -> str:
        groups = self.rules.get("groups") or []
        return f"alter：替换规则 {len(groups)} 组（{self.rules_path}）"

    def config_report(self) -> dict:
        groups = self.rules.get("groups") or []
        return {
            "table": "alter_rules",
            "path": self.rules_path,
            "summary": f"{len(groups)} 组替换规则",
            "empty": not groups,
            "missing": _table_missing(self.table_path),
            "warnings": [],
            "degrade": "所有记录都会在改写环节停下（alter_missed），包括本闸门在内的五个 LLM agent 一次都不调",
        }


class SemanticAgent(BaseAgent):
    """判断单句的句法语义是否合理（整句语法通顺 + 一般语义完整/自洽）——与语料筛选同一份实现

    is_fluent 直接就是合并后的 grammar_semantic，闸门只读它（见 sg.pair_semantic_gate）；
    空间义与空间自洽由筛选阶段的 extractable 两侧把关，本 agent 不再重判。

    **判据与语料筛选完全同一份实现**：新语料直接读 ``focus_word["screening"]`` 的
    ``grammar_semantic``（缺这个键时按 ``grammar_semantic_value`` 兼容旧的
    ``grammatical`` + ``semantic``/``spatial_coherent`` 视图），不发请求；旧语料没有 screening 时，
    才用同一份 ``system_prompt/extract/judgement_criteria.txt`` 与
    ``sentence_screening.build_item_content`` 回退问一次。
    b 侧（改写句）没有语料筛选结果，走同一份提示语的 LLM 回退；消息里会说明下标属于原句。

    落盘与返回形状由 semantic_verdict_result / semantic_blank 一处合成；正式 pair、synonym、
    all_in_one 只读取已合格句对，不执行这里的诊断回退。
    """

    NAME = "semantic"
    INPUTS = ("sentence", "focus_word")
    OUTPUTS = ("is_fluent", "reason", "source")
    CONFIG_NOTE = "system_prompt/extract/judgement_criteria.txt（与语料筛选共用；semantic.txt 已并入该文件）"
    PROMPT_FILES = ("extract/judgement_criteria",)
    """两类语料共用同一份模板；--list 也据此显示路径。"""
    VERDICT_MODEL = sentence_screening.ExtractionVerdict
    CACHEABLE_SOURCES = ("llm",)
    """成功的判定按 user message 缓存：a 侧输入只由语料决定，原样复用（b 侧句子不同、键不同）"""

    def __init__(self, **kwargs):
        # 模板两类语料共用，按类型不同的 extractable 判据在 load_system_prompt 里注入。
        kind = st.normalize_corpus_type(kwargs.get("corpus_type"))
        self.PROMPT_FILES = (sentence_screening.prompt_name(kind),)
        super().__init__(**kwargs)
        self.screening_prompt_path: str | None = None
        # 模板里的 {{extractable}} 要在这里渲染；
        # 直接拿 BaseAgent 读到的 raw 模板会让模型看到占位符。
        prompt = sentence_screening.load_system_prompt(kind)
        if prompt.strip():
            path = str(sentence_screening.prompt_path(kind))
            self.screening_prompt_path = path
            self.system_prompt = prompt
            self.prompt_paths["screen"] = path
            self.prompts["screen"] = prompt
        else:
            # 与 RealityAgent 同一口径：筛选提示语为空时不另起一套 semantic.txt 判据，
            # 避免两条链路的“合法/自洽”定义再次分叉。
            self.llm = False

    def screening_result(self, focus_word: dict | None) -> dict | None:
        """从关注词上取已记录的句法语义判定；没有（旧语料/无筛选）时返回 None"""
        screening = (focus_word or {}).get("screening")
        if not isinstance(screening, dict):
            return None
        # 新 screening 直接给 grammar_semantic；旧视图的 grammatical + semantic 由共享契约合并。
        grammar_semantic = grammar_semantic_value(screening)
        if grammar_semantic is None:
            # 旧筛选结果可能没有这一项；不把“没判”当成 false，交给 run() 走同实现的回退。
            return None
        return semantic_verdict_result(
            grammar_semantic,
            # 只取句法语义理由：screening 的 extractable_reason（旧键 reason）不是这一项的依据。
            grammar_semantic_reason(screening),
            source="screening",
        )

    def _build(self):
        return agent_factory.get_agent(
            self.model_key,
            self.tools(),
            self.system_prompt,
            response_format=self.response_format(),
        )

    def _content(self, sentence: str, focus_word: dict) -> str:
        """本 agent 的 user message：与语料筛选逐字同一份拼装

        b 侧（改写句）的下标来自原句，传 index_note 说明按词本身定位；a 侧不提这一句，
        与筛选消息保持一致。
        """
        focus_word = focus_word or {}
        index_note = None
        if focus_word.get("source") == st.FOCUS_SOURCE_ALTER:
            index_note = "下标属于原句，改写句请按词本身定位"
        return sentence_screening.build_item_content(
            self.corpus_type or st.DEFAULT_CORPUS_TYPE,
            sentence,
            focus_word,
            tree=focus_word.get("match_tree") or [],
            filter_methods=focus_word.get("filter_methods") or (),
            grounding=focus_word.get("grounding"),
            index_note=index_note,
        )

    def _ask(self, content: str) -> dict:
        """发一次请求，转成与 run() 同形的结果 dict（成功与失败两种形状）"""
        try:
            verdict = self._invoke(content)
        except Exception as e:  # 单条记录失败不该带走整批，如实记下原因
            return semantic_blank("error", f"调用失败：{e!r}")
        if verdict.grammar_semantic is None:
            return semantic_blank("error", "模型没有给出 grammar_semantic")
        return semantic_verdict_result(
            verdict.grammar_semantic,
            # 不回退到 verdict.extractable_reason（那是 extractable 的依据）。
            verdict.grammar_semantic_reason,
            source="llm",
        )

    def run(self, sentence: str, focus_word: dict) -> dict:
        screening = self.screening_result(focus_word)
        if screening is not None:
            return screening
        if not self.llm:
            return semantic_blank("no_llm", "未调用 LLM（--no-llm）")
        if not sentence:
            return semantic_blank("error", "没有可判的句子（语料记录的 sentence 字段不可用）")
        if not (focus_word or {}).get("word"):
            return semantic_blank("error", "这条记录没有取到关注词，无从判断句法语义")
        return self._cached_or_ask(self._content(sentence, focus_word), self._ask)


class SynonymAgent(BaseAgent):
    """直接比较两句是否同义，不依赖特征抽取、图式或判定表。

    提示语只从 system_prompt/annotate/synonym/annotate_synonym_judgement.txt 读取，正文留给用户填写。读取空文件沿用
    prompt_reading.read_prompt_path 的规则（返回空字符串）；空提示语下 run() 不调用模型，
    warm() 不预热，返回 same_meaning=None、source=unfilled_prompt。

    两侧各带自己的关注词，消息开头复用 pair_head_block 的定位信息；后面只附两句文本。
    成功的判定按完整 user message 缓存，失败不缓存，沿用 BaseAgent 的并发保护与调用统计。
    """

    NAME = "synonym"
    INPUTS = ("sentence_a", "sentence_b", "focus_word_a", "focus_word_b")
    OUTPUTS = ("same_meaning", "reason", "source")
    CONFIG_NOTE = f"无配置表；system_prompt/{SYNONYM_PROMPT_FILE}.txt 由用户填写，空提示语不调模型"
    PROMPT_FILES = (SYNONYM_PROMPT_FILE,)
    VERDICT_MODEL = SynonymVerdict
    CACHEABLE_SOURCES = ("llm",)

    def _build(self):
        if not self.system_prompt.strip():
            raise ValueError(f"同义判断提示语尚未填写：{self.prompt_paths[SYNONYM_PROMPT_FILE]}")
        return agent_factory.get_agent(
            self.model_key, self.tools(), self.system_prompt, response_format=self.response_format(),
            timeout_seconds=self.request_timeout(),
        )

    def warm(self) -> None:
        if self.system_prompt.strip():
            super().warm()

    def _content(
        self, sentence_a: str, sentence_b: str, focus_word_a: dict, focus_word_b: dict
    ) -> str:
        head = pair_head_block(focus_word_a, focus_word_b, corpus_type=self.corpus_type)
        # 保留两侧首行的定位信息，去掉旧 agent 的任务说明，判断标准全部留给用户提示语。
        for role in (FOCUS_ROLE_ORIGINAL, FOCUS_ROLE_REPLACEMENT):
            head = head.replace(_FOCUS_TAIL[role], "")
        head = head.replace(FOCUS_A_ABSENT, "原句关注词：未提供。")
        head = head.replace(FOCUS_B_ABSENT, "改写句关注词：未提供。")
        head = "\n".join(line for line in head.splitlines() if line)
        return (
            f"{head}\n"
            f"原句：{sentence_a}\n"
            f"改写句：{sentence_b}"
        )

    def _ask(self, content: str) -> dict:
        try:
            verdict: SynonymVerdict = self._invoke(content)
            return {"same_meaning": verdict.same_meaning, "reason": verdict.reason, "source": "llm"}
        except Exception as e:
            return {"same_meaning": None, "reason": f"调用失败：{e!r}", "source": "error"}

    def run(
        self, sentence_a: str, sentence_b: str, focus_word_a: dict, focus_word_b: dict
    ) -> dict:
        if not self.llm:
            return {"same_meaning": None, "reason": "未调用 LLM（--no-llm）", "source": "no_llm"}
        if not self.system_prompt.strip():
            return {
                "same_meaning": None,
                "reason": f"同义判断提示语尚未填写：{self.prompt_paths[SYNONYM_PROMPT_FILE]}，未调用 LLM",
                "source": "unfilled_prompt",
            }
        return self._cached_or_ask(
            self._content(sentence_a, sentence_b, focus_word_a, focus_word_b), self._ask
        )

    def describe(self) -> str:
        if not self.llm:
            status = "未调用 LLM（--no-llm）"
        elif not self.system_prompt.strip():
            status = "提示语尚未填写，未调用 LLM"
        else:
            status = f"独立同义判断，模型 {self.model_key}"
        return f"synonym：{status}（{self.prompt_paths[SYNONYM_PROMPT_FILE]}）"
