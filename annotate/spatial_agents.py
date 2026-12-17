# encoding: utf8
# ruff: noqa: F401 —— 兼容旧模块命名空间，重新导出拆分后的全部名字

"""空间语义改写-判定用到的 agent，每个都独立构造、独立调用。

    reality_agent   输入一个句子与它的关注词，判断这个词是不是用于表达本类语料认定的空间语义
                    （is_spatial_scene）。全流程的第一道闸门：判为 False 的记录就此收尾，
                    引申用法（会上/理论上）、时间用法（三天内）、时体与结果用法
                    （笑起来/看出来）、比喻用法（走出困境）都不再往下跑。
    alter_agent     输入切片（list[str]）与关注词（dict，含 index/word/kind），按 index 定位
                    该词，用规则表里收它的那组 words 对应的 replacements 逐一替换，产出一批待选句
                    （一个词能换几个词就有几个）。纯规则、不调 LLM（实现在 spatial_tools.alter_sentence）。
    semantic_agent  输入一个句子，判断整句的句法语义是否合理（grammar_semantic：语法通顺 +
                    一般语义完整/自洽），一项判定带一段理由；is_fluent 直接取这项判定
                    （见 semantic_verdict_result）。空间义与空间自洽由筛选阶段的 extractable
                    两侧把关，不在这一步重判。
    feature_agent   输入一个句子，输出语义特征。默认单次调用直接产出全部特征字段；
                    也可建 deep agent（deep=True，每类特征一个 subagent、主 agent 汇总），
                    供质量对照用，见 FeatureAgent。
    schema_agent    输入一个句子、它的语义特征与关注词：先按关注词排除别的词条的图式（一个词条
                    可用 words 覆盖一类词形，外面/外边 都归「外」）、再按特征查表；都未命中时
                    才调 LLM，且只让它在该类的候选图式里挑一个最接近的（这一类下一条图式都没有
                    时才退化为自由命名，名字也按组名起）。
    judge_agent     输入两个句子及其 schema，先查判定表（CSV 矩阵）；表里直接给了结论（√/×）
                    就用它，标了 ○、格子留空非法、或这一对没收录进表（未命中）才交 LLM 判断。
    synonym_agent   输入两个句子与两侧各自的关注词，直接由独立 LLM 判断是否同义；
                    不抽特征、不查 schema 或判定表。system_prompt/annotate/synonym/annotate_synonym_judgement.txt 由用户填写，
                    正文未填写时不调模型，返回 same_meaning=None、source=unfilled_prompt。
    all_in_one      输入已筛选的句对，一次输出两侧特征、图式与同义关系，再用本地表覆盖。

各 agent 的输入里都有关注词（focus_word 或成对的 focus_word_a / focus_word_b）：
**本记录要替换的那个位置**上的方位词/趋向动词（index、
词本身、属哪一类），由 spatial_tools.pick_focus_words 从语料记录里取（一家语料可能有好几个
位置，每个位置各出几条记录，一条记录只认一个），图从第一个 agent 开始逐级往下传。
它是 user message 的第一行（措辞见 focus_line），各 LLM agent 都按它展开判断——一句里有多个
方位词/趋向动词时，模型否则无从知道该看哪一个。

一对句子的**两侧各看各的词**：a 侧（原句）看语料记录里那个词，b 侧（改写句）看规则表换上去的
那个词（spatial_tools.replacement_focus_word，来源记 "alter"）。措辞按 source 自动分两侧
（见 focus_role）：原句那侧说下标在原句的分词结果里；改写句那侧只说下标是**原句**上的位置，
并交代改写句要重新分词、不能拿这个下标去数（下标是照搬 a 侧的，见 FOCUS_INDEX_NOTE_ALTER）。
所以 semantic / feature / schema 三步在 a/b 两侧各跑一次时，各自收窄到的是自己那个词所属的词条
——b 侧的 schema 因此落在替换词那一组（判定表就是按两组的名字写的，见 spatial_tools）。

本模块只定义 agent：怎么接成图、单句还是成对、输出什么形状，都属于图的事，
见 spatial_graphs.py；跑批与落盘见 spatial_runner.py。所以这里不 import langgraph。

每个 agent 只依赖自己那张配置表，构造参数都带默认值（默认读默认语料类型「方位词」那一组的
标准路径，见 spatial_tools.config_path），因此既能被图按需建，也能单独建来做对照实验：

    from annotate.spatial_agents import SemanticAgent
    focus = {"index": 2, "word": "进", "kind": "趋向动词", "source": "vocab"}
    SemanticAgent().run("他走进屋里。", focus)              # 只看语义通顺性
    JudgeAgent().run(a, b, sa, sb, fa, fb, focus)          # 只做判定

跑批会把语料类型经 build_agents(corpus_type=...) **构造期**注入每个 agent：四张配置表按类型
分组（config_files/<类型>/annotate/ 与类型根部的跨模块 alter_rules.json5，见 spatial_tools.config_path），
agent 据此选目录；同一条信息也会写进 user message（见 head_block），因为模型要按本类词的表
来判断（schema 名与特征类别都与之对应）。类型不在构造后改——它是跑批级常量。

依赖关系：spatial_runner → spatial_graphs → spatial_agents → spatial_tools / agents。

每个 agent 的 system_prompt 正文外置在 system_prompt/<模块>/ 下（标注链路在 system_prompt/annotate/），
按链路和步骤命名（维护索引见 instructions/system_prompt/README.md），构造 agent 时读取（见 prompt_reading.read_prompt；
含 {{占位符}} 的模板由 prompt_reading.render_prompt 渲染）。reality / semantic 两步的判据与语料筛选共用
system_prompt/extract/judgement_criteria.txt（见 sentence_screening）；新语料直接读记录里的 screening 判定，
不重复调用模型。config_files/<类型目录>/extractable.txt 是 extractable 判据片段，由该模板的
{{extractable}} 在筛选步骤注入；正式 pair/all-in-one 不再运行 reality/semantic，仅诊断图保留这些 agent。

用法：
    .venv/bin/python -m annotate.spatial_agents --list  # 打印 agent 的输入输出契约，不调模型
    .venv/bin/python -m annotate.spatial_agents         # 纯规则冒烟测试（不调模型，不需要 GPU）
"""


import argparse
import contextvars
import copy
import json
import sys
import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, Iterable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from langchain.agents.structured_output import ToolStrategy
from langchain_core.callbacks import BaseCallbackHandler
from pydantic import BaseModel, Field, create_model

from utils.agent import agents as agent_factory
from utils.agent.structured_schema import ClosedModel, FeatureMap
from utils.agent import batch_inference as bi
from utils.agent import sync_cache
from extract.llm_screen import sentence_screening
from extract.records import extractable_reason, grammar_semantic_reason, grammar_semantic_value
from annotate import prompt_cache as pc
from annotate import token_usage as tu
from annotate import spatial_tools as st
from annotate import prompt_examples as pe
from annotate import annotation_tables as tables
from annotate.cli_constants import ALL_IN_ONE_PROMPT_FILE, DEFAULT_MODEL
from utils import prompt_reading

from annotate.spatial_agent_runtime import (
    _FIRST_ERROR_CHARS,
    _CURRENT_BUDGET,
    _CURRENT_INVOCATION_METRICS,
    _SYNC_EXECUTION,
    BatchRequestBudget,
    RequestBudgetExceeded,
    StructuredOutputMissing,
    _BudgetScope,
    _InvocationMetrics,
    _ModelStartProbe,
    _first_error_text,
    _reply_digest,
)
from annotate.spatial_agent_models import (
    FreeFeatures,
    JudgeVerdict,
    RealityVerdict,
    SchemaVerdict,
    SemanticVerdict,
    SynonymVerdict,
    _feature_model,
    _validate_feature_classes,
    semantic_blank,
    semantic_verdict_result,
    validate_feature_values,
)
from annotate.spatial_agent_prompts import (
    CORPUS_TYPE_LABEL,
    FEATURE_CLASS_PROMPT_FILE,
    FEATURE_CLASS_USAGE_FILE,
    FEATURE_CLASS_USAGE_FLAT_FILE,
    FEATURE_FLAT_PROMPT_FILE,
    FEATURE_PROMPT_FILE,
    FEATURE_UNFILLED_PROMPT_FILE,
    FOCUS_A_ABSENT,
    FOCUS_B_ABSENT,
    FOCUS_INDEX_NOTE,
    FOCUS_INDEX_NOTE_ALTER,
    FOCUS_ROLE_ORIGINAL,
    FOCUS_ROLE_RECORD,
    FOCUS_ROLE_REPLACEMENT,
    GROUNDING_LABEL,
    JUDGE_PROMPT_FILE,
    PROMPT_SOURCE_CONFIG,
    PROMPT_SOURCE_SYSTEM,
    REALITY_PROMPT_FILE,
    SCHEMA_PROMPT_FILE,
    SYNONYM_PROMPT_FILE,
    _FOCUS_TAIL,
    _FOCUS_WHERE,
    _class_prompt,
    _render_feature_prompts,
    _subagent_name,
    _subagent_specs,
    corpus_type_line,
    focus_line,
    focus_role,
    grounding_block,
    head_block,
    pair_head_block,
    render_class_blocks,
)
from annotate.spatial_agent_base import BaseAgent, _table_missing
from annotate.spatial_agent_impl import AlterAgent, RealityAgent, SemanticAgent, SynonymAgent
from annotate.spatial_agent_feature_schema import (
    FeatureAgent,
    SchemaAgent,
    _build_deep_feature_agent,
)
from annotate.spatial_agent_judge import AllInOneAgent, JudgeAgent
from annotate.spatial_agent_factory import (
    AGENTS,
    AgentSet,
    _describe_prompt_files,
    build_agent,
    build_agents,
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="独立的空间语义 agent：列出契约，或跑一次纯规则冒烟测试",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("用法：")[-1],
    )
    parser.add_argument("--list", action="store_true", help="打印 agent 的输入/输出契约，不调模型")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)

    if args.list:
        print(f"{len(AGENTS)} 个 agent（* = 会调模型；输入是 run() 的形参名）：")
        for name, cls in AGENTS.items():
            mark = "*" if cls.NEEDS_LLM else " "
            print(f"  [{mark}] {name:<9} 输入({', '.join(cls.INPUTS)})")
            print(f"{'':<16}输出({', '.join(cls.OUTPUTS)})  配置：{cls.CONFIG_NOTE}")
            print(f"{'':<16}提示语：{_describe_prompt_files(cls)}")
        print("\n组图见 spatial_graphs.py，跑批见 spatial_runner.py --list-graphs")
        return

    # 冒烟测试：全部不调模型、不需要 GPU，验证纯规则改写、关注词渲染与两张查表
    print("纯规则冒烟测试（不调模型）")
    demo_slice = ["在", "硬件", "上", "说", ",", "它", "将", "涉及", "到", "参数", "设置", "。"]
    # 图里传进来的关注词就是这个形状（spatial_tools.pick_focus_word 的返回值，不含 children）
    demo_focus = {"index": 2, "word": "上", "kind": "方位词", "source": "vocab"}
    print(f"  无类型时的开头块：{head_block(demo_focus)}")
    print(f"  带语料类型：{head_block(demo_focus, corpus_type='方位词')}")
    # 改写句那一侧的关注词：把原词换成替换词，index 不变、kind 按替换词重算（来源记 alter）
    demo_focus_b = st.replacement_focus_word(demo_focus, "中", ["root", "locality_phrase"])
    print(f"  改写句那侧的开头块：{head_block(demo_focus_b)}")
    print(f"  judge 的开头块（两份关注词 + 类型）：{pair_head_block(demo_focus, demo_focus_b, corpus_type='方位词')}")
    print(f"  关注词行（没有关注词）：{focus_line(None)}")
    # reality（第一道闸门）：这里只跑不调模型的那条路，真判「是不是现实空间」要调模型。
    # --no-llm 下它一条都不拦（source=no_llm，图据此放行），那个模式的用途正是绕开模型验纯规则
    reality = RealityAgent(llm=False)
    print(f"  reality（--no-llm，如实记 source）：{reality.run(st.join_slice(demo_slice), demo_focus)}")
    print(f"  reality（趋向动词那一组提示语）：{RealityAgent(llm=False, corpus_type='direction').describe()}")
    # 用注入的规则表演示多待选句：默认那张表读的是 config_files/localization/alter_rules.json5，
    # 本地已填内容，跑它验不出空表行为——要验空表看下面 injects 空 dict 那次
    alter = AlterAgent(
        rules={"groups": [{"words": ["上", "中", "里"], "replacements": ["上", "中", "里"]}]}
    )
    candidates, _ = alter.expand(demo_slice, demo_focus)  # expand 返回 (待选句列表, detail)
    for candidate in candidates:
        print(f"  alter：{candidate['sentence']}（{candidate['replacement']}，来自 {candidate['source']}）")
    result = alter.run(demo_slice, {**demo_focus, "replacement": "里"})
    print(f"  alter（显式指定替换词）：{result['sentences']}（applied={result['applied']}）")
    alter = AlterAgent(rules={})
    print(f"  alter（空表）：{alter.run(demo_slice, demo_focus)['detail']['reason']}")
    alter = AlterAgent()
    result = alter.run(demo_slice, demo_focus)
    print(f"  alter（默认规则表）：{len(result['sentences'])} 个待选句——{alter.describe()}")
    print(f"  alter（趋向动词那张表）：{AlterAgent(corpus_type='direction').describe()}")

    # schema：先按关注词收窄、再按特征查表（注入一张小表，免得依赖实际配置里填了什么）
    schema_table = {
        "schemas": {
            "上": {"1": {"description": "方位短语表处所", "match": [{"area": ["[+边界内]"]}]}},
            "外": {"1": {"description": "外部贴近", "match": [{"area": ["[-容器内]"], "distance": ["[+紧连]"]}]}},
        }
    }
    schema = SchemaAgent(llm=False, table=schema_table, feature_keys={"area", "distance"})
    print(f"  schema（查表命中）：{schema.run('在硬件上说话。', {'area': ['[+边界内]']}, demo_focus)}")
    print(f"  schema（收窄后未命中，--no-llm 不去猜）：{schema.run('在硬件外说话。', {'area': ['[-容器内]']}, demo_focus)}")
    print(f"  schema（表里没有这个词）：{schema.run('他走进屋里。', {}, {**demo_focus, 'word': '进'})}")
    print(f"  schema（不注入表、读实际配置）：{SchemaAgent(llm=False).describe()}")
    # judge：判定表是张 CSV 矩阵，四类符号（√/×/○/留空）各走各的路，外加「表里没这一对」的未命中。
    # 注入一张小表，不依赖实际配置填了什么；里2 那一列故意不写，(里1, 里2) 落到的就是「留空 = 非法」。
    judge_cells = {}
    for label_a, label_b, symbol in (
        ("里1", "里1", "√"),
        ("里1", "外1", "×"),
        ("里1", "未判出", "○"),
        ("外1", "外1", "√"),
        ("外1", "未判出", "○"),
        ("未判出", "未判出", "○"),
    ):
        judge_cells[(label_a, label_b)] = judge_cells[(label_b, label_a)] = symbol
    judge_table = {
        "cells": judge_cells,
        "labels": ["里1", "里2", "外1", "未判出"],
        "filled": 3,
        "problems": ["1 格留空或符号认不出（非法）：里1×里2；这些格查表时如实降级交 LLM"],
    }
    judge = JudgeAgent(llm=False, table=judge_table)
    for name_a, name_b in (("里1", "里1"), ("里1", "外1"), ("里1", "里2"), ("里1", "未判出"), ("里1", "旁1")):
        out = judge.run("甲。", "乙。", {"name": name_a}, {"name": name_b}, {}, {}, demo_focus)
        print(
            f"  judge（{name_a} × {name_b}）：source={out['source']} lookup={out['lookup']} "
            f"same={out['same_meaning']}——{out['reason']}"
        )
    print(f"  judge（不注入表、读实际配置）：{JudgeAgent(llm=False).describe()}")
    print("\n各 agent 状态：" + "；".join(a.describe() for a in build_agents(AGENTS).values()))


if __name__ == "__main__":
    main()
