# encoding: utf8

"""空间语义图的状态、节点适配器、序列化与注册表。

本模块保留原有公开 API、常量与图注册入口；实现按职责拆在
spatial_graph_core（状态/适配器/共享路由）、spatial_graph_flow（展开/预填充/
reality 闸门）、spatial_graph_results（结果契约/准入维度）、
spatial_graph_pair / spatial_graph_alter / spatial_graph_direct（各图节点与构建）
以及 spatial_graph_registry（GraphSpec/GRAPHS）。

正式标注图：
    pair     read_pair → feature（a/b）→ schema（a/b）→ judge → save
    synonym  read_pair → synonym → save
    all_in_one  read_pair → all_in_one → save
三者只接受 python replace 产出的合格句对；不再改写或请求语法/空间义判断。
read_pair 将两侧原有检查写入兼容的 reality/semantic 输出块，来源标记 preparation。
两侧分别使用自己的关注词、三元组与示例；旧输入必须先经过替换步骤。

single 和 alter_check 保留旧的筛选/改写接线，作为显式诊断图，不用于正式句对标注。
agent 实现见 spatial_agents.py，驱动与落盘见 spatial_runner.py。
新增图需声明 state、needs、init_states、build、serialize、plan、gate_queries 和统计接口。
"""

# 兼容导出：模块别名保留给按旧路径访问/替换属性的调用方。
from annotate import spatial_tools as st
from replace import corpus_pairs as cp
from utils.agent import batch_inference as bi
from utils.corpus.spatial_records import normalize_pair_screening
from extract.records import grammar_semantic_reason

from .spatial_graph_core import (
    AllInOneState,
    AlterCheckState,
    BaseState,
    PairState,
    SingleSentenceState,
    SynonymState,
    _log_agent_run,
    _log_context,
    _resolve,
    _save_node,
    _state_keys,
    _step,
    agent_node,
    init_state,
    route_after_alter,
    route_after_semantic,
)
from .spatial_graph_flow import (
    REALITY_CONTINUE,
    REALITY_NOT_SPATIAL,
    REALITY_OK,
    REALITY_SKIPPED,
    REALITY_UNKNOWN,
    _state_focus_word,
    alter_check_plan,
    alter_init_states,
    cache_order_key,
    no_gate_queries,
    order_states_for_cache,
    pair_plan,
    prepared_init_states,
    prepared_pair_node,
    prepared_plan,
    reality_gate,
    reality_node,
    reality_queries_alter,
    reality_queries_single,
    route_after_reality,
    single_init_states,
    single_plan,
)
from .spatial_graph_results import (
    ADMISSION_ABSENT,
    ADMISSION_CONFIRMED,
    ADMISSION_FAILED,
    ADMISSION_JUDGEMENT_LLM,
    ADMISSION_JUDGEMENT_TABLE,
    ADMISSION_NOT_APPLICABLE,
    ADMISSION_READY,
    ADMISSION_REJECTED,
    ADMISSION_SCHEMA_CONFIGURED,
    ADMISSION_SCHEMA_LLM,
    ADMISSION_UNKNOWN,
    _admission_features,
    _admission_fluency,
    _admission_judgement,
    _admission_reality,
    _admission_schema,
    _candidate_block,
    _candidate_key,
    _pair_screening_fields,
    _record_id,
    _record_source_fields,
    _serialize_pair_common,
    record_order_key,
)
from .spatial_graph_pair import (
    _feature_detail,
    _pair_feature_failure,
    _reality_label,
    _tally_admission,
    _tally_focus,
    _tally_reality,
    _tally_replacement,
    build_pair_graph,
    pair_admission,
    pair_feature_node,
    pair_feature_update,
    pair_final_status,
    pair_judge_node,
    pair_schema_node,
    pair_semantic_gate,
    pair_semantic_node,
    pair_tally,
    serialize_pair,
)
from .spatial_graph_alter import (
    _position_detail,
    alter_check_final_status,
    alter_check_tally,
    alter_node,
    build_alter_check_graph,
    serialize_alter_check,
)
from .spatial_graph_direct import (
    _single_gate,
    all_in_one_node,
    build_all_in_one_graph,
    build_single_graph,
    build_synonym_graph,
    pair_synonym_node,
    route_after_read,
    serialize_all_in_one,
    serialize_single,
    serialize_synonym,
    single_entry_node,
    single_feature_node,
    single_final_status,
    single_schema_node,
    single_semantic_node,
    single_tally,
    synonym_admission,
    synonym_final_status,
    synonym_tally,
)
from .spatial_graph_registry import GRAPHS, GraphSpec


__all__ = [
    "ADMISSION_ABSENT",
    "ADMISSION_CONFIRMED",
    "ADMISSION_FAILED",
    "ADMISSION_JUDGEMENT_LLM",
    "ADMISSION_JUDGEMENT_TABLE",
    "ADMISSION_NOT_APPLICABLE",
    "ADMISSION_READY",
    "ADMISSION_REJECTED",
    "ADMISSION_SCHEMA_CONFIGURED",
    "ADMISSION_SCHEMA_LLM",
    "ADMISSION_UNKNOWN",
    "AllInOneState",
    "AlterCheckState",
    "BaseState",
    "GRAPHS",
    "GraphSpec",
    "PairState",
    "REALITY_CONTINUE",
    "REALITY_NOT_SPATIAL",
    "REALITY_OK",
    "REALITY_SKIPPED",
    "REALITY_UNKNOWN",
    "SingleSentenceState",
    "SynonymState",
    "_admission_features",
    "_admission_fluency",
    "_admission_judgement",
    "_admission_reality",
    "_admission_schema",
    "_candidate_block",
    "_candidate_key",
    "_feature_detail",
    "_log_agent_run",
    "_log_context",
    "_pair_feature_failure",
    "_pair_screening_fields",
    "_position_detail",
    "_reality_label",
    "_record_id",
    "_record_source_fields",
    "_resolve",
    "_save_node",
    "_serialize_pair_common",
    "_single_gate",
    "_state_focus_word",
    "_state_keys",
    "_step",
    "_tally_admission",
    "_tally_focus",
    "_tally_reality",
    "_tally_replacement",
    "agent_node",
    "all_in_one_node",
    "alter_check_final_status",
    "alter_check_plan",
    "alter_check_tally",
    "alter_init_states",
    "alter_node",
    "bi",
    "build_all_in_one_graph",
    "build_alter_check_graph",
    "build_pair_graph",
    "build_single_graph",
    "build_synonym_graph",
    "cache_order_key",
    "cp",
    "get_graph",
    "grammar_semantic_reason",
    "init_state",
    "no_gate_queries",
    "normalize_pair_screening",
    "order_states_for_cache",
    "pair_admission",
    "pair_feature_node",
    "pair_feature_update",
    "pair_final_status",
    "pair_judge_node",
    "pair_plan",
    "pair_schema_node",
    "pair_semantic_gate",
    "pair_semantic_node",
    "pair_synonym_node",
    "pair_tally",
    "prepared_init_states",
    "prepared_pair_node",
    "prepared_plan",
    "reality_gate",
    "reality_node",
    "reality_queries_alter",
    "reality_queries_single",
    "record_order_key",
    "route_after_alter",
    "route_after_read",
    "route_after_reality",
    "route_after_semantic",
    "serialize_alter_check",
    "serialize_all_in_one",
    "serialize_pair",
    "serialize_single",
    "serialize_synonym",
    "single_entry_node",
    "single_feature_node",
    "single_final_status",
    "single_init_states",
    "single_plan",
    "single_schema_node",
    "single_semantic_node",
    "single_tally",
    "st",
    "synonym_admission",
    "synonym_final_status",
    "synonym_tally",
]


def get_graph(name: str) -> GraphSpec:
    try:
        return GRAPHS[name]
    except KeyError:
        raise ValueError(f"没有名为 {name!r} 的图，可用：{'、'.join(GRAPHS)}") from None
