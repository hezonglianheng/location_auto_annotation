# encoding: utf8

"""single 诊断图与 synonym / all_in_one 直接句对图。"""

import time
from collections import Counter
from typing import TYPE_CHECKING, Callable

from langgraph.graph import END, START, StateGraph

from annotate import spatial_tools as st
from .spatial_graph_core import AllInOneState, SingleSentenceState, SynonymState
from .spatial_graph_results import (
    ADMISSION_ABSENT,
    ADMISSION_JUDGEMENT_LLM,
    ADMISSION_NOT_APPLICABLE,
    ADMISSION_READY,
    ADMISSION_UNKNOWN,
)

if TYPE_CHECKING:  # 只为类型标注，避免与 spatial_runner 相互 import
    from annotate.spatial_runner import ResultWriter


def _sg():
    from annotate import spatial_graphs as sg

    return sg


def single_entry_node(state: dict) -> dict:
    """入口节点：从语料记录里取出原句（这张图不改写，只读原句）"""
    started = time.perf_counter()
    record = state["record"]
    sentence_slice = st.record_tokens(record)
    if not isinstance(sentence_slice, list) or not sentence_slice:
        return {
            "stage": "bad_record",
            # 同 alter_node：句子用不了也照样记下关注词，落盘口径与正常记录一致
            "focus_word": state.get("focus_word") or st.pick_focus_word(record),
            "status_reason": "记录的 sentence 字段缺失或不是分词切片",
            "history": [
                _sg()._step(
                    "read",
                    stage="bad_record",
                    elapsed=round(time.perf_counter() - started, 2),
                )
            ],
        }
    return {
        "stage": "read",
        "status_reason": "",
        # slice 保持 token 列表，模型读的是原文（旧记录没有原文才拼接）。
        "slice": sentence_slice,
        "sentence": st.raw_sentence(record) or st.join_slice(sentence_slice),
        # 这张图不改写，但语义/特征/schema 仍要知道这一句是为哪个词抽的，理由同 alter_node
        "focus_word": state.get("focus_word") or st.pick_focus_word(record),
        "history": [
            _sg()._step(
                "read", stage="read", elapsed=round(time.perf_counter() - started, 2)
            )
        ],
    }


def route_after_read(state: dict) -> str:
    """读到句子才往下走（进 reality 闸门），否则直接落盘"""
    return "reality" if state.get("stage") == "read" else "save"


def single_semantic_node(
    agent, state_type=SingleSentenceState
) -> Callable[[dict], dict]:
    """semantic 节点：判这一句是否通顺。只有一句，所以不写 {a, b} 而是直接写结果"""

    def update(state: dict, value: dict) -> dict:
        stage, reason = _sg()._single_gate(agent, value)
        return {"stage": stage, "status_reason": reason}

    def detail(state: dict, value: dict, wrote: dict) -> dict:
        return {
            "stage": wrote["stage"],
            "verdict": value["is_fluent"],
            "reason": wrote["status_reason"],
        }

    return _sg().agent_node(
        agent,
        node="semantic",
        inputs={"sentence": "sentence", "focus_word": "focus_word"},
        output="semantic",
        update=update,
        detail=detail,
        state_type=state_type,
    )


def _single_gate(agent, value: dict) -> tuple[str, str]:
    """单句版的语义闸门，与 pair 图同一套取值（failed 时不分 a/b）"""
    if not agent.llm:
        return "semantic_skipped", "未调用 LLM（--no-llm），跳过语义闸门"
    if value["is_fluent"] is True:
        return "semantic_ok", ""
    if value["is_fluent"] is None:
        return "semantic_error", value["reason"]
    return "semantic_failed", f"不通顺：{value['reason']}"


def single_feature_node(
    agent, state_type=SingleSentenceState
) -> Callable[[dict], dict]:
    """feature 节点：抽这一句的语义特征"""

    def update(state: dict, value: dict) -> dict:
        changes = {
            "features": value["features"],
            "features_source": value["source"],
            "features_detail": _sg()._feature_detail(value),
        }
        if value["source"] == "error":
            reason = f"特征提取失败：{value.get('reason') or '未提供原因'}"
            changes["status_reason"] = "；".join(
                filter(None, (state.get("status_reason"), reason))
            )
        return changes

    def detail(state: dict, value: dict, wrote: dict) -> dict:
        return {**wrote["features_detail"], "features": value["features"]}

    return _sg().agent_node(
        agent,
        node="feature",
        inputs={"sentence": "sentence", "focus_word": "focus_word"},
        update=update,
        detail=detail,
        state_type=state_type,
    )


def single_schema_node(agent, state_type=SingleSentenceState) -> Callable[[dict], dict]:
    """schema 节点：定这一句的 schema——先按关注词收窄、再查表，未命中才由 LLM 从候选里挑"""

    def detail(state: dict, value: dict, wrote: dict) -> dict:
        return {"result": {"name": value["name"], "source": value["source"]}}

    return _sg().agent_node(
        agent,
        node="schema",
        inputs={
            "sentence": "sentence",
            "features": "features",
            "focus_word": "focus_word",
        },
        output="schema",
        detail=detail,
        state_type=state_type,
    )


def single_final_status(state: SingleSentenceState) -> str:
    """单句图的 status：这张图没有判定环节，schema 取不到就不能算跑完"""
    stage = state.get("stage", "unknown")
    if stage not in ("semantic_ok", "semantic_skipped"):
        return stage
    if state.get("features_source") == "error":
        return "feature_error"
    if (state.get("schema") or {}).get("name") is None:
        return "schema_unknown"
    return "ok" if stage == "semantic_ok" else "ok_no_semantic_gate"


def serialize_single(state: SingleSentenceState) -> dict:
    """单句图的结果记录：一个句子、它的语义特征、对应的 schema 与逐节点历史"""
    record = state["record"]
    return {
        "status": _sg().single_final_status(state),
        "stage": state.get("stage", "unknown"),
        "status_reason": state.get("status_reason", ""),
        "line_no": record.get("line_no"),
        "output_file": state.get("output_file"),
        "focus_word": state.get("focus_word"),
        "source": _sg()._record_source_fields(record, full=True),
        "reality": state.get("reality", {}),
        "sentence": state.get("sentence"),
        "slice": state.get("slice"),
        "semantic": state.get("semantic", {}),
        "features": state.get("features", {}),
        "features_source": state.get("features_source"),
        "features_detail": state.get("features_detail", {}),
        "schema": state.get("schema", {}),
        "context": {
            "history": state.get("history", []),
        },
    }


def single_tally(record: dict, counters: dict[str, Counter]) -> None:
    """单句图的汇总口径：状态分布 + 闸门判定 + schema 来源（只有一句，不分两侧）+ 关注词口径"""
    _sg()._tally_focus(record, counters)
    _sg()._tally_reality(record, counters)
    counters["status_counts"][record.get("status", "unknown")] += 1
    counters["schema_sources"][(record.get("schema") or {}).get("source", "none")] += 1


def build_single_graph(agents, writer: "ResultWriter"):
    """接单句图：read →（读到句子）reality →（现实空间用法）semantic →（通顺）feature → schema → save"""
    graph = StateGraph(SingleSentenceState)
    graph.add_node("read", _sg().single_entry_node)
    graph.add_node(
        "reality",
        _sg().reality_node(
            agents.need("reality"), sentence="sentence", state_type=SingleSentenceState
        ),
    )
    graph.add_node("semantic", _sg().single_semantic_node(agents.need("semantic")))
    graph.add_node("feature", _sg().single_feature_node(agents.need("feature")))
    graph.add_node("schema", _sg().single_schema_node(agents.need("schema")))
    graph.add_node("save", _sg()._save_node(_sg().serialize_single, writer))

    graph.add_edge(START, "read")
    graph.add_conditional_edges(
        "read", _sg().route_after_read, {"reality": "reality", "save": "save"}
    )
    graph.add_conditional_edges(
        "reality", _sg().route_after_reality, {"semantic": "semantic", "save": "save"}
    )
    graph.add_conditional_edges(
        "semantic", _sg().route_after_semantic, {"feature": "feature", "save": "save"}
    )
    graph.add_edge("feature", "schema")
    graph.add_edge("schema", "save")
    graph.add_edge("save", END)
    return graph.compile()


def all_in_one_node(agent) -> Callable[[dict], dict]:
    def update(state: dict, value: dict) -> dict:
        return {
            **_sg().pair_feature_update(state, value["feature_results"]),
            "schema": value["schema"],
            "judge": value["judgement"],
            "all_in_one": value["meta"],
        }

    def detail(state: dict, value: dict, wrote: dict) -> dict:
        meta = value["meta"]
        return {
            "source": value["source"],
            "error": meta.get("error"),
            "llm_calls": meta.get("llm_calls", 0),
            "requests": meta.get("requests", 0),
        }

    return _sg().agent_node(
        agent,
        node="all_in_one",
        inputs={
            "sentence_a": "sentence_a",
            "sentence_b": "sentence_b",
            "focus_word_a": "focus_word",
            "focus_word_b": "focus_word_b",
        },
        update=update,
        detail=detail,
        state_type=AllInOneState,
    )


def serialize_all_in_one(state: AllInOneState) -> dict:
    """与 pair 同一正式结果契约，保留 agent 的旧诊断字段（不据此推算请求）。"""
    return {
        **_sg().serialize_pair(state, annotation_mode="all_in_one"),
        "all_in_one": state.get("all_in_one", {}),
    }


def build_all_in_one_graph(agents, writer: "ResultWriter"):
    """read_pair → 一次完整标注及后置查表 → save；由共同 runner 驱动。"""
    graph = StateGraph(AllInOneState)
    graph.add_node("read_pair", _sg().prepared_pair_node)
    graph.add_node("all_in_one", _sg().all_in_one_node(agents.need("all_in_one")))
    graph.add_node("save", _sg()._save_node(_sg().serialize_all_in_one, writer))
    graph.add_edge(START, "read_pair")
    graph.add_conditional_edges(
        "read_pair",
        _sg().route_after_semantic,
        {"feature": "all_in_one", "save": "save"},
    )
    graph.add_edge("all_in_one", "save")
    graph.add_edge("save", END)
    return graph.compile()


def pair_synonym_node(agent, state_type=SynonymState) -> Callable[[dict], dict]:
    """把两个句子与各自的关注词一次交给独立的同义 agent。"""

    def update(state: dict, value: dict) -> dict:
        if value.get("same_meaning") is not None:
            return {}
        reason = value.get("reason") or "同义 agent 未给出判定"
        return {
            "status_reason": "；".join(
                filter(None, (state.get("status_reason"), reason))
            )
        }

    def detail(state: dict, value: dict, wrote: dict) -> dict:
        return {
            "source": value.get("source"),
            "same_meaning": value.get("same_meaning"),
            "reason": value.get("reason", ""),
        }

    return _sg().agent_node(
        agent,
        node="synonym",
        inputs={
            "sentence_a": "sentence_a",
            "sentence_b": "sentence_b",
            "focus_word_a": "focus_word",
            "focus_word_b": "focus_word_b",
        },
        output="synonym",
        update=update,
        detail=detail,
        state_type=state_type,
    )


def synonym_final_status(state: SynonymState) -> str:
    """保留前三步的早停状态；未填提示语或未得到结论时记为未知。"""
    stage = state.get("stage", "unknown")
    if stage not in ("semantic_ok", "semantic_skipped"):
        return stage
    if (state.get("synonym") or {}).get("same_meaning") is None:
        return "judgement_unknown"
    return "ok" if stage == "semantic_ok" else "ok_no_semantic_gate"


def synonym_admission(state: dict) -> dict:
    """独立同义任务只要求空间性、通顺性与有效的模型判定；不要求特征或图式。

    True / False 都是有效结论；未判定、未调用、提示语未填、调用失败（含预算拒绝）
    都不能准入，且必须进入复核通道，不能因为 status 不是 ok 而遗漏。
    """
    judgement = state.get("synonym") or {}
    valid = (
        isinstance(judgement.get("same_meaning"), bool)
        and judgement.get("source") == "llm"
    )
    dimensions = {
        "reality": _sg()._admission_reality(state),
        "fluency": _sg()._admission_fluency(state),
        "features": ADMISSION_NOT_APPLICABLE,
        "schema": ADMISSION_NOT_APPLICABLE,
        "judgement": ADMISSION_JUDGEMENT_LLM
        if valid
        else ADMISSION_UNKNOWN
        if judgement
        else ADMISSION_ABSENT,
    }
    reasons = [
        name
        for name in ("reality", "fluency", "judgement")
        if dimensions[name] not in ADMISSION_READY[name]
    ]
    return {
        **dimensions,
        "source": judgement.get("source") or "",
        "status": _sg().synonym_final_status(state),
        "is_admitted": not reasons,
        "review_required": bool(reasons),
        "reasons": reasons,
    }


def serialize_synonym(state: SynonymState) -> dict:
    """独立同义判定复用公共句对契约，不携带无关的特征、图式或查表结论。"""
    return {
        **_sg()._serialize_pair_common(
            state,
            mode="synonym",
            status=_sg().synonym_final_status(state),
            admission=_sg().synonym_admission(state),
        ),
        "judgement": state.get("synonym", {}),
    }


def synonym_tally(record: dict, counters: dict[str, Counter]) -> None:
    """沿用前三步的统计，并区分同义、不同义和未判定及其来源。"""
    _sg().alter_check_tally(record, counters)
    judgement = record.get("judgement") or {}
    same_meaning = judgement.get("same_meaning")
    label = (
        "unknown" if same_meaning is None else "same" if same_meaning else "different"
    )
    counters["synonym_counts"][label] += 1
    counters["synonym_sources"][judgement.get("source") or "absent"] += 1


def build_synonym_graph(agents, writer: "ResultWriter"):
    """已检查句对 → 独立同义判定，不重复替换或筛选。"""
    graph = StateGraph(SynonymState)
    graph.add_node("read_pair", _sg().prepared_pair_node)
    graph.add_node("synonym", _sg().pair_synonym_node(agents.need("synonym")))
    graph.add_node("save", _sg()._save_node(_sg().serialize_synonym, writer))

    graph.add_edge(START, "read_pair")
    graph.add_conditional_edges(
        "read_pair", _sg().route_after_semantic, {"feature": "synonym", "save": "save"}
    )
    graph.add_edge("synonym", "save")
    graph.add_edge("save", END)
    return graph.compile()
