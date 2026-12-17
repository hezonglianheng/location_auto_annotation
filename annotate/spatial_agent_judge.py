# encoding: utf8

"""句对判定与一体化标注 agent：JudgeAgent、AllInOneAgent。

从 spatial_agents.py 拆出；公开类身份与原模块一致，原模块重新导出同一对象。
"""

import copy
import json
import time
import warnings
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, create_model

from annotate import prompt_cache as pc
from annotate import prompt_examples as pe
from annotate import spatial_tools as st
from annotate import annotation_tables as tables
from annotate.cli_constants import ALL_IN_ONE_PROMPT_FILE
from annotate.spatial_agent_base import BaseAgent, _table_missing
from annotate.spatial_agent_models import (
    JudgeVerdict,
    SchemaVerdict,
    _validate_feature_classes,
    validate_feature_values,
)
from annotate.spatial_agent_prompts import (
    FEATURE_CLASS_PROMPT_FILE,
    FEATURE_CLASS_USAGE_FLAT_FILE,
    JUDGE_PROMPT_FILE,
    pair_head_block,
    render_class_blocks,
)
from annotate.spatial_agent_runtime import (
    _CURRENT_INVOCATION_METRICS,
    _InvocationMetrics,
)
from utils import prompt_reading
from utils.agent import agents as agent_factory
from utils.agent import batch_inference as bi
from utils.agent.structured_schema import ClosedModel, FeatureMap


class JudgeAgent(BaseAgent):
    """判断两句意义是否相同：先查判定表，表里没给出结论的再由 LLM 判断

    两侧的句子、schema、
    特征、关注词由 graph 合并后一起传进来，判的就是「把 a 侧那个词换成 b 侧那个词之后，
    两句意义是否还相同」。b 侧的 schema 是拿替换词重新收窄、重新定的（见 st.replacement_focus_word），
    所以判定表里 上12 × 里1 这样的格子才对得上——两侧若共用一个关注词，b 侧会退回收窄回原词
    那一组，判定就只在同一组内自比了。

    交 LLM 前按两侧图式名双向检索本语料类型的 judge 示例，仅注入命中组的句对及分析。
    不传句法证据，不绑工具。刻意不进按 message 的缓存：b 侧句子
    逐候选不同，消息也就条条不同，去重收益为零（CACHEABLE_SOURCES 留空）。
    """

    NAME = "judge"
    INPUTS = (
        "sentence_a",
        "sentence_b",
        "schema_a",
        "schema_b",
        "features_a",
        "features_b",
        "focus_word",
        "focus_word_b",
    )
    OUTPUTS = ("same_meaning", "reason", "source", "lookup")
    CONFIG_NOTE = "config_files/<语料类型>/annotate/judge_table.csv（类型见 --corpus-type，默认 localization）"
    PROMPT_FILES = (JUDGE_PROMPT_FILE,)
    VERDICT_MODEL = JudgeVerdict
    SYNC_CACHEABLE_SOURCES = ("llm",)
    """进程内不缓存（见 CACHEABLE_SOURCES），但跨进程 sidecar 可复用 llm 判定。"""

    def __init__(self, *, table: dict | None = None, examples_root: str | Path | None = None, **kwargs):
        super().__init__(**kwargs)
        self.example_groups = pe.load_examples(
            "judge", self.corpus_type or st.DEFAULT_CORPUS_TYPE, root=examples_root
        )
        if table is not None:
            self.table = table
            self.table_path = "调用方注入的判定表，无路径"
        else:
            self.table_path = str(st.config_path("judge_table", self.corpus_type))
            self.table = st.load_judge_table(self.table_path)

    def _build(self):
        return agent_factory.get_agent(
            self.model_key, self.tools(), self.system_prompt, response_format=self.response_format(),
            timeout_seconds=self.request_timeout(),
        )

    def run(
        self,
        sentence_a: str,
        sentence_b: str,
        schema_a: dict,
        schema_b: dict,
        features_a: dict,
        features_b: dict,
        focus_word: dict,
        focus_word_b: dict | None = None,
    ) -> dict:
        schema_a, schema_b = schema_a or {}, schema_b or {}
        local = tables.judgement_from_table(self.table, schema_a, schema_b)
        if local["source"] == "table" or not self.llm:
            return local
        situation = tables.judgement_situation(self.table, schema_a, schema_b)
        examples = pe.judge_example_block(self.example_groups, schema_a.get("name"), schema_b.get("name"))
        content = self._content(
            sentence_a, sentence_b, schema_a, schema_b, features_a, features_b,
            focus_word, focus_word_b, situation, examples,
        )
        # judge 不走 _cached_or_ask（b 侧逐候选不同，进程内去重收益为零），
        # 但跨进程 sidecar 仍可在中断后续跑时复用同一条 llm 判定。
        stored = self._sync_cache_lookup(content)
        if stored is not None and stored.get("source") == "llm":
            return copy.deepcopy(stored)
        with self._track_sync_execution() as marker:
            try:
                verdict: JudgeVerdict = self._invoke(content)
            except Exception as e:
                return tables.judgement_from_model(local, None, error=f"调用失败：{e!r}")
        result = tables.judgement_from_model(local, verdict.model_dump())
        if marker["used"] and result.get("source") == "llm":
            self._sync_cache_put(content, result)
        return result

    def _content(
        self,
        sentence_a: str,
        sentence_b: str,
        schema_a: dict,
        schema_b: dict,
        features_a: dict,
        features_b: dict,
        focus_word: dict,
        focus_word_b: dict | None,
        situation: str,
        examples: str,
    ) -> pc.PromptParts:
        """示例句对在前，本条两句与两侧图式、特征在后

        示例只随 (schema_a, schema_b) 变化，同一图式对的记录共用这段前缀；句子、关注词
        下标与上游判断每条都不同。示例为空时 stable 为空、整条消息与旧版逐字节一致。
        """
        stable = f"{examples}\n\n" if examples else ""
        dynamic = (
            f"{pair_head_block(focus_word, focus_word_b, corpus_type=self.corpus_type)}\n"
            f"原句：{sentence_a}\n"
            f"原句 schema：{schema_a.get('name')}（来源 {schema_a.get('source')}）\n"
            f"原句语义特征：{json.dumps(features_a or {}, ensure_ascii=False)}\n"
            f"改写句：{sentence_b}\n"
            f"改写句 schema：{schema_b.get('name')}（来源 {schema_b.get('source')}）\n"
            f"改写句语义特征：{json.dumps(features_b or {}, ensure_ascii=False)}\n"
            f"判定表情况：{situation}。\n"
            "请判断这两句话的意义是否相同。"
        )
        return pc.PromptParts(stable, dynamic)

    def describe(self) -> str:
        table = self.table or {}
        tail = "＋LLM 兜底" if self.llm else "（未调用 LLM）"
        return (
            f"judge：查表 {len(table.get('labels') or [])} 个 schema／已填 {table.get('filled') or 0} 格"
            f"{tail}（{self.table_path}）"
        )

    def config_report(self) -> dict:
        table = self.table or {}
        labels = table.get("labels") or []
        filled = table.get("filled") or 0
        counts: dict[str, int] = {}
        seen_pairs: set[tuple[str, str]] = set()
        for (label_a, label_b), symbol in (table.get("cells") or {}).items():
            # 对称的镜像格只数一遍。不能按 a>=b 跳过：读表时两把键都会注册，注入的表未必，
            # 只写了 (外1, 里1) 那一格时按 a>=b 会被跳过、进而被算进下面的「认不出」。
            if label_a == label_b:
                continue
            pair = (label_a, label_b) if label_a <= label_b else (label_b, label_a)
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            counts[symbol] = counts.get(symbol, 0) + 1
        parts = [f"{s} {counts[s]}" for s in st.JUDGE_CELLS if s in counts]
        # filled 含「写了但符号认不出」的对（那几对不在 cells 里），差额要露出来，
        # 否则「已填 5 格（√ 1、× 2、○ 1）」这种括号加起来不等于前面那个数。
        # 只在差值 > 0 时说：注入的裸表没有 filled 键（按 0 算），差值是负的，
        # 写成「（○ 1、认不出 -1）」比不写还费解。
        unreadable = filled - sum(counts.values())
        if unreadable > 0:
            parts.append(f"认不出 {unreadable}")
        counted = "、".join(parts)
        problems = table.get("problems") or []
        warnings = []
        if problems:
            body = "；".join(problems[:5]) + (f"；还有 {len(problems) - 5} 处" if len(problems) > 5 else "")
            # 只有一条就不再套「1 处：」（问题正文自己带计数，套上去会读成「1 处：149 格」）
            warnings.append(f"{len(problems)} 处：{body}" if len(problems) > 1 else body)
        return {
            "table": "judge_table",
            "path": self.table_path,
            "summary": f"{len(labels)} 个标签／已填 {filled} 格" + (f"（{counted}）" if counted else ""),
            "empty": not filled,
            "missing": _table_missing(self.table_path),
            "warnings": warnings,
            # 没有标签时（空文件/文件不存在）根本不存在对角线，别宣称自动判定过
            "degrade": "除对角线自动判定（同一个 schema 判 √、未判出的对角格交 LLM）外，"
                       "其余每对都走 LLM 兜底（judgement.source=llm）"
            if labels
            else "表里没有任何 schema 名，每一对都走 LLM 兜底（judgement.source=llm）",
        }


class AllInOneAgent(BaseAgent):
    """对一个已筛选句对做一次完整标注，随后以本地表覆盖模型的图式/判定。

    不替换、不筛选、不准备句法，也不构造 feature/schema/judge 业务 agent。
    只加载本链路主提示语、共享类别片段、两步示例及三张表。
    """

    NAME = "all_in_one"
    INPUTS = ("sentence_a", "sentence_b", "focus_word_a", "focus_word_b")
    OUTPUTS = ("feature_results", "schema", "judgement", "meta", "source", "reason")
    PROMPT_FILES = (ALL_IN_ONE_PROMPT_FILE, FEATURE_CLASS_PROMPT_FILE, FEATURE_CLASS_USAGE_FLAT_FILE)
    CONFIG_NOTE = "config_files/<语料类型>/annotate/{feature_classes.json5,schema_table.json5,judge_table.csv}"
    DEFAULT_STRUCTURED_RETRY = False
    CACHEABLE_SOURCES = ("llm",)
    SYNC_CACHEABLE_SOURCES = ()
    """原始结构化结果要等 _resolve() 完成特征/图式/判定校验后才写侧车。"""

    def __init__(self, *, feature_classes: list[dict] | None = None, schema_table: dict | None = None,
                 judge_table: dict | None = None, examples_root: str | Path | None = None, **kwargs):
        super().__init__(**kwargs)
        self.table_paths = {
            "feature_classes": "调用方注入的类别表，无路径" if feature_classes is not None
            else str(st.config_path("feature_classes", self.corpus_type)),
            "schema_table": "调用方注入的 schema 表，无路径" if schema_table is not None
            else str(st.config_path("schema_table", self.corpus_type)),
            "judge_table": "调用方注入的判定表，无路径" if judge_table is not None
            else str(st.config_path("judge_table", self.corpus_type)),
        }
        self.feature_classes = (feature_classes if feature_classes is not None
                                else st.load_feature_classes(self.table_paths["feature_classes"]))
        self.schema_table = (schema_table if schema_table is not None
                             else st.load_schema_table(self.table_paths["schema_table"]))
        self.judge_table = (judge_table if judge_table is not None
                            else st.load_judge_table(self.table_paths["judge_table"]))
        _validate_feature_classes(self.feature_classes, source=self.table_paths["feature_classes"])
        st.validate_schema_table(self.schema_table, {c["key"] for c in self.feature_classes},
                                 source=self.table_paths["schema_table"],
                                 feature_source=self.table_paths["feature_classes"])
        self.table_source = "config" if self.feature_classes else "unfilled_config"
        self.example_groups = {
            stage: pe.load_examples(stage, self.corpus_type or st.DEFAULT_CORPUS_TYPE, root=examples_root)
            for stage in ("feature", "schema")
        }
        self.system_prompt = self._render_system_prompt()
        self.VERDICT_MODEL = self._build_verdict_model(self.feature_classes)

    @staticmethod
    def _build_verdict_model(feature_classes: list[dict]) -> type[BaseModel]:
        # 保持旧 all_in_one 的字段、模型名及说明；空类别表时 features 的两侧都是自由字典。
        feature_type: Any = create_model(
            "SemanticFeatures", __config__=ClosedModel.model_config, **{
                c["key"]: (list[str], Field(default_factory=list,
                                          description=f"{c.get('name') or c['key']}：{c.get('description') or ''}"))
                for c in feature_classes
            }
        ) if feature_classes else FeatureMap
        features = create_model(
            "SideFeatures", __config__=ClosedModel.model_config,
            a=(feature_type, Field(description="原句空间特征")),
            b=(feature_type, Field(description="替换句空间特征")),
        )
        schemas = create_model(
            "SideSchema", __config__=ClosedModel.model_config,
            a=(SchemaVerdict, Field(description="原句图式")),
            b=(SchemaVerdict, Field(description="替换句图式")),
        )
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message=r'Field name "schema" in "AllInOneVerdict" shadows an attribute in parent')
            return create_model(
                "AllInOneVerdict", __config__=ClosedModel.model_config,
                features=(features, Field(description="第 1 步：两侧空间特征")),
                schema=(schemas, Field(description="第 2 步：两侧图式")),
                judgement=(JudgeVerdict, Field(description="第 3 步：句对同义关系")),
            )

    def _render_system_prompt(self) -> str:
        classes = self.feature_classes
        roster = render_class_blocks(classes, self.prompts[FEATURE_CLASS_PROMPT_FILE],
                                      usage=self.prompts[FEATURE_CLASS_USAGE_FLAT_FILE]) if classes else []
        return prompt_reading.render_prompt(self.prompts[ALL_IN_ONE_PROMPT_FILE], {
            "n": f"已填写，共 {len(classes)} 类" if classes else "尚未填写，请自行归纳空间特征维度",
            "roster": "\n\n".join(roster),
        }, source=f"{ALL_IN_ONE_PROMPT_FILE}.txt")

    def tools(self) -> list:
        return []

    def _build(self):
        return agent_factory.get_agent(
            self.model_key, [], self.system_prompt, response_format=self.response_format(),
            timeout_seconds=self.request_timeout(),
        )

    def _candidates_block(self, label: str, focus: dict | None) -> str:
        candidates = st.schema_candidates(self.schema_table, focus)
        head = f"{label}的 schema 候选："
        prefix = st.schema_group_key(self.schema_table, focus) or ((focus or {}).get("word") or "")
        if candidates:
            return f"{head}只从下面这些里挑一个最接近的，名字原样照抄：\n{st.render_schema_candidates(candidates)}"
        return f"{head}这一类下还没有编号图式，请按「{prefix or '组名'} + 编号」的格式自行命名。"

    def _preparation_note(self) -> str:
        """句对准备状态的说明；评测路径可覆盖，生产默认逐字保持不变

        这段话属于每条消息都会重复的固定说明，但它在 dynamic 段里：放在这里是为了让评测子类
        只改措辞、不重写整条消息，避免再次出现「评测自己拼旧顺序」的漂移。要把它也移进
        stable 段是另一种布局调整，会改变生产提示词逐字内容，不在本钩子的职责内。
        """
        return "两侧均已通过句法语义、空间义与空间自洽检查；本次只标注，不重复筛选。"

    def _content(self, sentence_a: str, sentence_b: str, focus_word_a: dict | None,
                 focus_word_b: dict | None) -> pc.PromptParts:
        """示例与候选名单在前，本条句对与关注词在后

        四个示例块仍按步骤、再按本侧关注词分别选择（与旧 all_in_one.prepare 同源），只是
        整段前移到消息开头：它们只随词对变化，同词对的记录可以共用这段前缀。句子、关注词
        下标与两侧候选的收窄结果仍按本条输入放在最后。
        """
        stable_parts = []
        for stage in ("feature", "schema"):
            title = "空间特征" if stage == "feature" else "空间图式"
            for label, focus in (("原句", focus_word_a), ("改写句", focus_word_b)):
                block = pe.example_block(self.example_groups[stage], focus, stage)
                if block:
                    stable_parts.append(f"{label}的{title}示例（只供本侧本步骤参考）：\n{block}")
        for label, focus in (("原句", focus_word_a), ("改写句", focus_word_b)):
            stable_parts.append(self._candidates_block(label, focus))
        stable = "\n\n".join(stable_parts) + "\n\n" if stable_parts else ""
        dynamic = "\n\n".join(
            part for part in (
                pair_head_block(focus_word_a, focus_word_b, corpus_type=self.corpus_type),
                f"原句：{sentence_a or ''}",
                f"改写句：{sentence_b or ''}",
                self._preparation_note(),
                "请依次给出两侧空间特征（features）、两侧图式（schema）及同义关系（judgement）。",
            ) if part
        )
        return pc.PromptParts(stable, dynamic)

    def _ask(self, content: str) -> dict:
        # 只缓存成功的模型输出，meta 每次 run 单独组装，回放绝不继承首发的请求计数。
        return {"raw": self._invoke(content).model_dump(), "source": "llm"}

    def _resolve(self, dumps: dict | None, focus_a: dict | None, focus_b: dict | None,
                 *, error: str | None) -> dict:
        if not self.llm:
            source, reason = "no_llm", "未调用 LLM（--no-llm）"
        elif error is not None:
            source, reason = "error", error
        else:
            source, reason = "llm", ""
        feature_results, schemas = {}, {}
        for side, focus in (("a", focus_a), ("b", focus_b)):
            features = ((dumps or {}).get("features") or {}).get(side) or {}
            if source == "llm":
                feature_results[side] = {"features": features, "source": self.table_source, "reason": "",
                                         "validation": validate_feature_values(features, self.feature_classes)}
            else:
                feature_results[side] = {"features": {}, "source": source, "reason": reason}
            local = tables.schema_from_table(self.schema_table, feature_results[side]["features"], focus)
            if local is not None:
                schemas[side] = local
            elif not self.llm:
                schemas[side] = tables.schema_without_model(self.schema_table, focus)
            elif error is not None:
                schemas[side] = {"name": None, "source": "error", "reason": error}
            else:
                verdict = ((dumps or {}).get("schema") or {}).get(side)
                schemas[side] = (tables.schema_from_model(self.schema_table, focus, verdict) if verdict is not None
                                 else {"name": None, "source": "error", "reason": "模型未给出图式"})
        local_judgement = tables.judgement_from_table(self.judge_table, schemas["a"], schemas["b"])
        judgement = tables.judgement_from_model(local_judgement, (dumps or {}).get("judgement"), error=error)
        return {"feature_results": feature_results, "schema": schemas, "judgement": judgement,
                "source": source, "reason": reason}

    def _sync_result_is_valid(self, result: dict) -> bool:
        """完整标注的成功条件：两侧特征、图式与判定都通过现有解析校验。"""
        if result.get("source") != "llm":
            return False
        features = result.get("feature_results") or {}
        schemas = result.get("schema") or {}
        judgement = result.get("judgement") or {}
        for side in ("a", "b"):
            validation = (features.get(side) or {}).get("validation") or {}
            if validation.get("ok") is not True:
                return False
            schema = schemas.get(side) or {}
            if schema.get("source") not in {"llm", "llm_free", "table"}:
                return False
            if not isinstance(schema.get("name"), str) or not schema["name"].strip():
                return False
        return (
            judgement.get("source") in {"llm", "table"}
            and isinstance(judgement.get("same_meaning"), bool)
        )

    def run(self, sentence_a: str, sentence_b: str, focus_word_a: dict, focus_word_b: dict) -> dict:
        started = time.perf_counter()
        metrics = _InvocationMetrics(self)
        token = _CURRENT_INVOCATION_METRICS.set(metrics)
        dumps, error = None, None
        content = None
        try:
            if self.llm:
                try:
                    content = self._content(sentence_a, sentence_b, focus_word_a, focus_word_b)
                    dumps = self._cached_or_ask(content, self._ask)["raw"]
                except Exception as exc:
                    error = f"调用失败：{exc!r}"
            result = self._resolve(dumps, focus_word_a, focus_word_b, error=error)
            if (
                content is not None and dumps is not None
                and bi.current_session() is None
                and self._sync_result_is_valid(result)
            ):
                self._sync_cache_put(content, {"raw": dumps, "source": "llm"}, force=True)
            result["meta"] = {
                "model": self.model_key, "corpus_type": self.corpus_type,
                **metrics.snapshot(),
                "feature_classes": [c["key"] for c in self.feature_classes],
                "prompt": {"name": ALL_IN_ONE_PROMPT_FILE, "path": self.prompt_paths[ALL_IN_ONE_PROMPT_FILE]},
                "reached": {"feature": True, "schema": True, "judgement": True}, "pair_llm_calls": 5,
                "raw": dumps, "error": error, "elapsed_seconds": round(time.perf_counter() - started, 2),
            }
            return result
        finally:
            _CURRENT_INVOCATION_METRICS.reset(token)

    def describe(self) -> str:
        tail = f"模型 {self.model_key}" if self.llm else "未调用 LLM"
        return (f"all_in_one：{tail}；一次完整标注、查表优先；特征 {len(self.feature_classes)} 类／"
                f"图式 {len(st.schema_candidates(self.schema_table))} 条／"
                f"判定表已填 {self.judge_table.get('filled') or 0} 格")
