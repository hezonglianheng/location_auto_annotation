# encoding: utf8

"""图注册表：GraphSpec 与 GRAPHS。"""

from typing import Any, Callable, NamedTuple

from annotate import spatial_tools as st
from .spatial_graph_core import (
    AlterCheckState,
    AllInOneState,
    PairState,
    SingleSentenceState,
    SynonymState,
)
from .spatial_graph_flow import (
    alter_check_plan,
    alter_init_states,
    no_gate_queries,
    prepared_init_states,
    prepared_plan,
    reality_queries_alter,
    reality_queries_single,
    single_init_states,
    single_plan,
)
from .spatial_graph_pair import build_pair_graph, pair_tally, serialize_pair
from .spatial_graph_alter import (
    alter_check_tally,
    build_alter_check_graph,
    serialize_alter_check,
)
from .spatial_graph_direct import (
    build_all_in_one_graph,
    build_single_graph,
    build_synonym_graph,
    serialize_all_in_one,
    serialize_single,
    serialize_synonym,
    single_tally,
    synonym_tally,
)


class GraphSpec(NamedTuple):
    """一张图的全部信息：跑批侧只认这个接口，新增图不必动驱动"""

    name: str
    """--graph 的名字"""
    prefix: str
    """默认输出目录 results/<prefix> 与输出文件名前缀"""
    doc: str
    """"这张图是干什么的"，--list-graphs 时打印"""
    state: type
    """状态类型，用于节点建的校验"""
    needs: tuple[str, ...]
    """需要哪些 agent（名字取自 spatial_agents.AGENTS）"""
    init_states: Callable[[list[dict], Any, str], list[dict]]
    """把语料展开成初始状态列表：改写有几个待选句，一条语料就展开成几个状态"""
    build: Callable[..., Any]
    serialize: Callable[[dict], dict]
    plan: Callable[[list[dict], Any], list[str]]
    """这张图会让模型看到的全部句子，用于跑批前的 LTP 预填充"""
    gate_queries: Callable[[list[dict], Any], list[tuple[str, dict | None]]]
    """这张图会让 reality 闸门判哪些原句：[(原句, 关注词), ...]，跑批前预填充用

    只列**会走到闸门**的记录（改写未命中的记录在 alter 节点就停了，闸门不跑）：预填充据此
    先把去重后的原句一次判完，节点随后按 message 读缓存（见 spatial_agents.RealityAgent.prefill）。
    图本身、serialize 与统计口径的形状都不因此改变。

    列的是「闸门总共会被问几次」而不是「有几个问题」——一条语料的每个候选都会各过一遍闸门
    （见 reality_queries_alter），去重交给 prefill，两个数都进跑批那行打印。
    """
    counter_names: tuple[str, ...]
    """汇总里输出哪几组计数"""
    tally: Callable[[dict, dict], None]
    """每写一条记录，往 counters 里累加"""
    csv_columns: tuple[tuple[str, str], ...] = ()
    """这张图的记录拍平成 csv 的列序（表头 -> 点分路径，见 st.write_pairs_csv）；空 = 不导出

    正式 pair / synonym 共用 st.PAIR_CSV_COLUMNS；synonym 的图式与查表列自然留空。
    诊断用的单句图与改写检查图不导出这份正式句对视图，由驱动跳过。
    """
    default_limit: int = 100
    """未指定 --limit 时的共同读取上限；all_in_one 保留旧默认 1。"""


GRAPHS: dict[str, GraphSpec] = {
    "pair": GraphSpec(
        name="pair",
        prefix="spatial_pairs",
        doc="已检查句对的标注：feature → schema → judge；先运行 python replace",
        state=PairState,
        needs=("feature", "schema", "judge"),
        init_states=prepared_init_states,
        build=build_pair_graph,
        serialize=serialize_pair,
        plan=prepared_plan,
        gate_queries=no_gate_queries,
        counter_names=(
            "status_counts",
            "reality_counts",
            "judge_counts",
            "judge_lookups",
            "schema_sources",
            "focus_sources",
            "focus_kinds",
            "replacement_kinds",
            # 数据准入（A1）：与 status_counts 并列，分开报「处理成功率」与「数据准入率」
            "admission_counts",
            "reality_admission",
            "fluency_admission",
            "features_admission",
            "schema_admission",
            "judgement_admission",
        ),
        tally=pair_tally,
        csv_columns=st.PAIR_CSV_COLUMNS,
    ),
    "single": GraphSpec(
        name="single",
        prefix="spatial_single",
        doc="单句抽取：reality → 语义 → 特征 → schema，只读原句、不改写、不判定",
        state=SingleSentenceState,
        needs=("reality", "semantic", "feature", "schema"),
        init_states=single_init_states,
        build=build_single_graph,
        serialize=serialize_single,
        plan=single_plan,
        gate_queries=reality_queries_single,
        counter_names=(
            "status_counts",
            "reality_counts",
            "schema_sources",
            "focus_sources",
            "focus_kinds",
        ),
        tally=single_tally,
    ),
    "alter_check": GraphSpec(
        name="alter_check",
        prefix="spatial_alter_check",
        doc="改写检查：alter → reality → semantic，只看原句与改写句各自是否通顺，不做语义闸门路由",
        state=AlterCheckState,
        needs=("alter", "reality", "semantic"),
        init_states=alter_init_states,
        build=build_alter_check_graph,
        serialize=serialize_alter_check,
        plan=alter_check_plan,
        gate_queries=reality_queries_alter,
        counter_names=(
            "status_counts",
            "reality_counts",
            "semantic_counts",
            "focus_sources",
            "focus_kinds",
            "replacement_kinds",
        ),
        tally=alter_check_tally,
    ),
    "synonym": GraphSpec(
        name="synonym",
        prefix="spatial_synonym",
        doc="已检查句对的独立同义判断：read_pair → synonym；提示语由用户填写",
        state=SynonymState,
        needs=("synonym",),
        init_states=prepared_init_states,
        build=build_synonym_graph,
        serialize=serialize_synonym,
        plan=prepared_plan,
        gate_queries=no_gate_queries,
        counter_names=(
            "status_counts",
            "reality_counts",
            "semantic_counts",
            "synonym_counts",
            "synonym_sources",
            "focus_sources",
            "focus_kinds",
            "replacement_kinds",
        ),
        tally=synonym_tally,
        csv_columns=st.PAIR_CSV_COLUMNS,
    ),
}


GRAPHS["all_in_one"] = GraphSpec(
    name="all_in_one",
    prefix="all_in_one",
    doc="已检查句对的一次完整标注：read_pair → all_in_one；图式和同义判定后置查表优先",
    state=AllInOneState,
    needs=("all_in_one",),
    init_states=prepared_init_states,
    build=build_all_in_one_graph,
    serialize=serialize_all_in_one,
    plan=prepared_plan,
    gate_queries=no_gate_queries,
    counter_names=GRAPHS["pair"].counter_names,
    tally=pair_tally,
    csv_columns=st.PAIR_CSV_COLUMNS,
    default_limit=1,
)
