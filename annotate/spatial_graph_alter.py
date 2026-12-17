# encoding: utf8

"""alter 节点与 alter_check 诊断图：改写检查、通顺判定与汇总。"""

import time
from collections import Counter
from typing import TYPE_CHECKING, Callable

from langgraph.graph import END, START, StateGraph

from annotate import spatial_tools as st
from .spatial_graph_core import AlterCheckState

if TYPE_CHECKING:  # 只为类型标注，避免与 spatial_runner 相互 import
    from annotate.spatial_runner import ResultWriter


def _sg():
    from annotate import spatial_graphs as sg

    return sg


def _position_detail(details: list[dict], focus_index) -> dict:
    """取某个位置那份改写详情（AlterAgent.expand_positions 的 details 按位置排列）

    匹配下标而不是按次序取：details 是"每个位置一份"，而候选是"每个位置好几条"，
    两者一一对不上。找不到（下标缺失、或该位置没进 details）时退到第一份——
    调用方要的只是一个能写进 reason 的详情，返回空字典会让下游读 detail["reason"] 时炸掉。
    """
    for item in details:
        if (item.get("focus_word") or {}).get("index") == focus_index:
            return item["detail"]
    return details[0]["detail"] if details else {}


def alter_node(agent) -> Callable[[dict], dict]:
    """alter 节点：原句切片 + 句内各位置 -> 待选句里由本状态负责的那一条。纯规则

    这一步不走适配器：它的入口是 record 而不是某个 sentence_* 字段，还要判 bad_record、
    把结果拆成 a/b 两侧、并从展开出的多个待选句里取出自己那一个——这些是"一对句子"
    这个概念固有的逻辑，不是 agent 的输入契约。pair、alter_check 与 synonym 图共用这一个节点。

    candidate_index 由跑批前的展开写进状态（见 alter_init_states），本节点只按它取一条。
    句内每个目标词位置各出一批候选（见 AlterAgent.expand_positions），所以"第几个待选句"
    是在**整条语料的全位置展开**上数的——一条记录只改一个位置。

    改写成功时顺手把 a 侧关注词换成"选中那条候选自己那个位置"上的词、b 侧的换成规则表换上去的
    那个词（focus_word_b）：这两件事只有这里做得成，选中了哪个位置、哪个替换词是这里才知道的。
    三个分支都会写 focus_word / focus_word_b（改写没命中则 focus_word_b 是 None），
    好让下游按侧取词时总能取到"确定没有"而不是"忘了写"。
    """

    def node(state: dict) -> dict:
        started = time.perf_counter()
        record = state["record"]
        sentence_slice = st.record_tokens(record)
        if not isinstance(sentence_slice, list) or not sentence_slice:
            focus_word = state.get("focus_word") or st.pick_focus_word(record)
            reason = "记录的 sentence 字段缺失或不是分词切片"
            _sg()._log_agent_run(
                agent,
                node="alter",
                side=None,
                state=state,
                inputs={"sentence_slice": sentence_slice, "focus_word": focus_word},
                elapsed_seconds=time.perf_counter() - started,
                status="skipped",
                source="bad_record",
                output={"stage": "bad_record", "reason": reason},
            )
            return {
                "stage": "bad_record",
                # 句子用不了，但关注词仍按 record 记上：落盘口径与正常记录一致（见 _save_node）
                "focus_word": focus_word,
                # 没改写过，b 侧自然没有替换词可看
                "focus_word_b": None,
                "status_reason": reason,
                "history": [
                    _sg()._step(
                        "alter",
                        stage="bad_record",
                        elapsed=round(time.perf_counter() - started, 2),
                    )
                ],
            }

        # 状态里没有（图被单独 invoke）就按 record 复算一次。取词只有一处真源：
        # st.pick_focus_words（focus_word 是它的首元素）——init_state / alter_init_states /
        # pair_plan / single_entry_node / reality_queries_* 都走它，口径不会分叉。
        focus_words = (
            st.pick_focus_words(record)
            if state.get("focus_words") is None
            else state["focus_words"]
        )
        # 还没选定位置时（本题记 bad_record、或候选下标越界）用最靠前的那个位置：
        # alter_missed 的记录也照常带一份关注词，落盘口径与正常记录一致
        focus_word = state.get("focus_word") or (
            focus_words[0] if focus_words else None
        )
        raw = st.raw_sentence(record)
        sentence_a = raw or st.join_slice(sentence_slice)
        elapsed = round(time.perf_counter() - started, 2)

        # 与展开同源（同一个纯函数），句内每个位置各一批候选，这里只挑本状态那一条。
        # raw 与 alter_init_states / reality_queries_alter / pair_plan 传的是同一份。
        try:
            candidates, details = agent.expand_positions(
                sentence_slice, focus_words, raw_sentence=raw
            )
        except BaseException as exc:
            _sg()._log_agent_run(
                agent,
                node="alter",
                side=None,
                state=state,
                inputs={"sentence_slice": sentence_slice, "focus_words": focus_words},
                elapsed_seconds=time.perf_counter() - started,
                status="error",
                source="error",
                error=repr(exc),
            )
            raise
        index = state.get("candidate_index") or 0
        chosen = candidates[index] if 0 <= index < len(candidates) else None
        if chosen is None:
            # 没有待选句（规则表没收录句内任何目标词）或 index 越界（图被单独 invoke 时才会
            # 出现）：产不出一对句子，如实记下原因后直接收尾，不往下走
            detail = _sg()._position_detail(details, (focus_word or {}).get("index"))
            detail["reason"] = (
                detail.get("reason")
                or f"待选句下标 {index} 越界（共 {len(candidates)} 个）"
            )
            # 与改写成功那条分支同形状：alter 块里都带 kind，免得下游按 alter["kind"] 读时
            # 在 alter_missed 的记录上取到缺失值
            detail["kind"] = (focus_word or {}).get("kind")
            _sg()._log_agent_run(
                agent,
                node="alter",
                side=None,
                state=state,
                inputs={"sentence_slice": sentence_slice, "focus_words": focus_words},
                elapsed_seconds=time.perf_counter() - started,
                status="skipped",
                source="alter_missed",
                output={
                    "stage": "alter_missed",
                    "candidate_count": len(candidates),
                    "candidate_index": index,
                    "reason": detail["reason"],
                },
            )
            return {
                "stage": "alter_missed",
                "status_reason": detail["reason"],
                "slice_a": sentence_slice,
                "sentence_a": sentence_a,
                "slice_b": sentence_slice,
                "sentence_b": sentence_a,
                "alter": detail,
                "focus_word": focus_word,
                # 没有替换词，b 侧不猜：下游按侧取词时取到 None，agent 会如实说"没有可用的关注词"
                "focus_word_b": None,
                "candidate": None,
                "candidates": candidates,
                "history": [
                    _sg()._step(
                        "alter",
                        stage="alter_missed",
                        elapsed=elapsed,
                        focus_word=focus_word,
                        detail=detail,
                    )
                ],
            }

        # 本记录改的是**选中那条候选自己那个位置**：a 侧关注词、改写详情都换成该位置的
        # （展开时每个位置各一份 detail / focus_word）。其余位置只是没被这条记录选中，
        # 不是失败——它们的候选在 candidates 里供对照。
        focus_word = chosen["focus_word"]
        detail = _sg()._position_detail(details, chosen["focus_index"])

        # alter 里既有选中的那个替换词（顶层，方便直接读），也留着全部候选词供对照
        alter = {
            **detail,
            "replacement": chosen["replacement"],
            "source": chosen["source"],
            "group": chosen["group"],
            "kind": (focus_word or {}).get("kind"),
            "candidate_index": chosen["candidate_index"],
            "candidate_total": chosen["candidate_total"],
        }
        # b 侧的关注词就是换上去的那个词：index 沿用 a 侧的（改写只动了 index 处的 token，
        # 见 st.alter_sentence 的 new_slice[index] = replacement），kind 按替换词重算——
        # 替换词若不在本语料的词表里，kind 就是空串（消息里因此没有类别标注，汇总里的
        # replacement_kinds 记 "none" 数它）。收窄看的是**词形**落在哪一组的 组名 ∪ words 里
        # （见 st._narrowed_groups），与 kind 空不空不是一回事：词形也不在 schema 表里时
        # b 侧才真的一条候选都收不到，那属于配置该补的内容。
        focus_word_b = st.replacement_focus_word(
            focus_word, chosen["replacement"], record.get("filter_methods") or []
        )
        _sg()._log_agent_run(
            agent,
            node="alter",
            side=None,
            state=state,
            inputs={"sentence_slice": sentence_slice, "focus_words": focus_words},
            elapsed_seconds=time.perf_counter() - started,
            status="ok",
            source="rule",
            output={
                "stage": "altered",
                "candidate_count": len(candidates),
                "candidate": {
                    "index": chosen["candidate_index"],
                    "total": chosen["candidate_total"],
                    "focus_index": chosen["focus_index"],
                    "word": focus_word.get("word")
                    if isinstance(focus_word, dict)
                    else None,
                    "replacement": chosen["replacement"],
                    "source": chosen["source"],
                },
            },
        )
        return {
            "stage": "altered",
            "status_reason": "",
            "slice_a": sentence_slice,
            "sentence_a": sentence_a,
            "slice_b": chosen["slice"],
            "sentence_b": chosen["sentence"],
            "alter": alter,
            "focus_word": focus_word,
            "focus_word_b": focus_word_b,
            "candidate": chosen,
            "candidates": candidates,
            "history": [
                _sg()._step(
                    "alter",
                    stage="ok",
                    elapsed=elapsed,
                    focus_word=focus_word,
                    candidate={
                        "index": chosen["candidate_index"],
                        "total": chosen["candidate_total"],
                        "focus_index": chosen["focus_index"],
                        "replacement": chosen["replacement"],
                        "source": chosen["source"],
                    },
                )
            ],
        }

    return node


def alter_check_final_status(state: AlterCheckState) -> str:
    """这张图的 status 就等于 stage

    它没有下游产物可以为跳过的闸门背书，所以不把 semantic_skipped 谎称成 ok：
    --no-llm 下就是 semantic_skipped，一眼能看出这次跑没跑模型。
    """
    return state.get("stage", "unknown")


def serialize_alter_check(state: AlterCheckState) -> dict:
    """改写检查图的结果记录：一对句子 + 各自的通顺性判断（一条语料有几个待选句就几条记录）

    两张关注词都落盘，与 pair 图同口径：这张图看的正是"改写句通不通顺"，
    而改写句那侧的通顺判断是按换上去的那个词问的（见 pair_semantic_node）。
    """
    record = state["record"]
    return {
        "status": _sg().alter_check_final_status(state),
        **_sg()._pair_screening_fields(state),
        "stage": state.get("stage", "unknown"),
        "status_reason": state.get("status_reason", ""),
        "line_no": record.get("line_no"),
        "output_file": state.get("output_file"),
        "candidate": _sg()._candidate_block(state),
        "source": _sg()._record_source_fields(record, full=True),
        "reality": state.get("reality", {}),
        "pair": {
            "a": {
                "sentence": state.get("sentence_a"),
                "slice": state.get("slice_a"),
                "alter": None,
                "role": "原句",
            },
            "b": {
                "sentence": state.get("sentence_b"),
                "slice": state.get("slice_b"),
                "alter": state.get("alter"),
                "role": "改写句",
            },
        },
        "semantic": state.get("semantic", {}),
        "context": {
            "history": state.get("history", []),
        },
    }


def alter_check_tally(record: dict, counters: dict[str, Counter]) -> None:
    """改写检查图的汇总口径：状态分布 + 闸门判定 + 两侧通顺性分布 + 两侧关注词口径

    多模型投票平票/无有效票的记录 status=discarded：代表模型的通顺性布尔值不能
    再当成正式结论统计（见 voting.combine_model_records），两侧一律记 discarded。
    """
    _sg()._tally_focus(record, counters)
    _sg()._tally_reality(record, counters)
    _sg()._tally_replacement(record, counters)
    counters["status_counts"][record.get("status", "unknown")] += 1
    discarded = record.get("status") == "discarded" or (record.get("voting") or {}).get(
        "status"
    ) in ("tie", "no_valid_votes")
    for side in ("a", "b"):
        item = (record.get("semantic") or {}).get(side) or {}
        if discarded:
            label = "discarded"
        elif not item:
            # 没走到 semantic 节点（比如改写未命中）时该侧没有判断，与"判了但失败"是两回事
            label = "absent"
        elif item.get("source") == "no_llm":
            label = "skipped"
        elif item.get("is_fluent") is True:
            label = "fluent"
        elif item.get("is_fluent") is False:
            label = "not_fluent"
        else:
            label = "error"
        counters["semantic_counts"][label] += 1


def build_alter_check_graph(agents, writer: "ResultWriter"):
    """接改写检查图：alter →（改写成功）reality →（现实空间用法）semantic → save

    这里的 semantic 不做闸门路由：这张图的目的就是看两侧是否通顺，
    无论结果如何都要落盘。reality 那一关照旧拦（它判的是这条语料值不值得判语义，
    与这张图看什么无关），拦下的记录落盘时 stage 是 not_spatial。
    """
    graph = StateGraph(AlterCheckState)
    graph.add_node("alter", _sg().alter_node(agents.need("alter")))
    graph.add_node(
        "reality",
        _sg().reality_node(
            agents.need("reality"), sentence="sentence_a", state_type=AlterCheckState
        ),
    )
    graph.add_node(
        "semantic",
        _sg().pair_semantic_node(agents.need("semantic"), state_type=AlterCheckState),
    )
    graph.add_node("save", _sg()._save_node(_sg().serialize_alter_check, writer))

    graph.add_edge(START, "alter")
    graph.add_conditional_edges(
        "alter", _sg().route_after_alter, {"reality": "reality", "save": "save"}
    )
    graph.add_conditional_edges(
        "reality", _sg().route_after_reality, {"semantic": "semantic", "save": "save"}
    )
    graph.add_edge("semantic", "save")
    graph.add_edge("save", END)
    return graph.compile()
