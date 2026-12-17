# encoding: utf8

"""pair 图：正式句对的语义闸门、特征、图式、判定、准入与汇总。"""

from collections import Counter
from typing import TYPE_CHECKING, Callable

from langgraph.graph import END, START, StateGraph

from .spatial_graph_core import PairState
from .spatial_graph_results import (
    ADMISSION_FAILED,
    ADMISSION_READY,
    ADMISSION_UNKNOWN,
)

if TYPE_CHECKING:  # 只为类型标注，避免与 spatial_runner 相互 import
    from annotate.spatial_runner import ResultWriter


def _sg():
    from annotate import spatial_graphs as sg

    return sg


def pair_semantic_gate(agent, state: dict, value: dict) -> tuple[str, str]:
    """语义闸门：由两句的通顺性判断推出 (stage, reason)

    取值与拆分前逐字一致：semantic_ok / semantic_skipped / semantic_failed_a|b|both / semantic_error。
    --no-llm 下闸门无从判断，记为 semantic_skipped 放行——这一模式的用途正是在不调模型的前提下
    验证改写规则与两张查表，若在此处停下就什么也验证不了。
    """
    verdicts = {side: result["is_fluent"] for side, result in value.items()}
    failed = [side for side, ok in verdicts.items() if ok is not True]
    if not agent.llm:
        return "semantic_skipped", "未调用 LLM（--no-llm），跳过语义闸门"
    if not failed:
        return "semantic_ok", ""
    if verdicts["a"] is None or verdicts["b"] is None:
        return "semantic_error", "；".join(
            f"{side}: {value[side]['reason']}" for side in failed
        )
    return (
        "semantic_failed_" + ("both" if len(failed) == 2 else failed[0]),
        "；".join(
            f"{'原句' if side == 'a' else '改写句'}不通顺：{value[side]['reason']}"
            for side in failed
        ),
    )


def pair_semantic_node(agent, state_type=PairState) -> Callable[[dict], dict]:
    """semantic 节点：对原句与改写句各判一次语义是否通顺，并按下闸门"""

    def update(state: dict, value: dict) -> dict:
        stage, reason = _sg().pair_semantic_gate(agent, state, value)
        return {"stage": stage, "status_reason": reason}

    def detail(state: dict, value: dict, wrote: dict) -> dict:
        return {
            "stage": wrote["stage"],
            "verdicts": {side: result["is_fluent"] for side, result in value.items()},
            "reason": wrote["status_reason"],
        }

    return _sg().agent_node(
        agent,
        node="semantic",
        # 两侧各看各的词：原句看记录里的词，改写句看换上去的那个词
        inputs={
            "sentence": "sentence_{side}",
            "focus_word": {"a": "focus_word", "b": "focus_word_b"},
        },
        output="semantic",
        sides=("a", "b"),
        update=update,
        detail=detail,
        state_type=state_type,
    )


def _feature_detail(result: dict) -> dict:
    """保留抽取结果的来源和原因；空特征本身不能证明失败。"""
    source = result.get("source")
    return {
        "status": "error"
        if source == "error"
        else "skipped"
        if source == "no_llm"
        else "ok",
        "source": source,
        "reason": result.get("reason", ""),
    }


def _pair_feature_failure(state: dict) -> tuple[str, str]:
    """从两侧元数据取失败状态和原因，兼容尚未记录元数据的旧状态。"""
    details = state.get("features_detail") or {}
    failed = [
        side
        for side in ("a", "b")
        if (details.get(side) or {}).get("source") == "error"
    ]
    if failed:
        return (
            "feature_error_" + ("both" if len(failed) == 2 else failed[0]),
            "；".join(
                f"{'原句' if side == 'a' else '改写句'}特征提取失败："
                f"{details[side].get('reason') or '未提供原因'}"
                for side in failed
            ),
        )
    if state.get("features_source") == "error":
        return "feature_error", "特征提取失败（旧状态未保存各侧原因）"
    return "", ""


def pair_feature_update(state: dict, value: dict) -> dict:
    """pair 图与 all_in_one 共用的特征装配，保留两侧状态及失败原因。"""
    sources = {result["source"] for result in value.values()}
    changes = {
        "features": {side: result["features"] for side, result in value.items()},
        "features_source": "error"
        if "error" in sources
        else next(iter(sources))
        if len(sources) == 1
        else "mixed",
        "features_detail": {
            side: _sg()._feature_detail(result) for side, result in value.items()
        },
    }
    _, reason = _sg()._pair_feature_failure(changes)
    if reason:
        changes["status_reason"] = "；".join(
            filter(None, (state.get("status_reason"), reason))
        )
    return changes


def pair_feature_node(agent, state_type=PairState) -> Callable[[dict], dict]:
    """feature 节点：对原句与改写句各抽一次语义特征

    特征与抽取元数据分开保存，供下游抽取使用，同时保证单侧失败也能在历史和最终状态中看见。
    """

    def detail(state: dict, value: dict, wrote: dict) -> dict:
        statuses = [item["status"] for item in wrote["features_detail"].values()]
        errors = statuses.count("error")
        return {
            "status": "error"
            if errors == 2
            else "partial_error"
            if errors
            else "skipped"
            if "skipped" in statuses
            else "ok",
            "features": wrote["features"],
            "source": wrote["features_source"],
            "details": wrote["features_detail"],
        }

    return _sg().agent_node(
        agent,
        node="feature",
        # 同 semantic：两侧各看各的词，改写句那侧看的是换上去的那个词
        inputs={
            "sentence": "sentence_{side}",
            "focus_word": {"a": "focus_word", "b": "focus_word_b"},
        },
        sides=("a", "b"),
        update=_sg().pair_feature_update,
        detail=detail,
        state_type=state_type,
    )


def pair_schema_node(agent, state_type=PairState) -> Callable[[dict], dict]:
    """schema 节点：定两句各自的 schema——先按关注词收窄、再查表，未命中才由 LLM 从候选里挑

    两句各跑一次，关注词**按侧取**：a 侧用记录里的原词，b 侧用规则表换上去的那个词。
    这正是这张判定表要的——表里的格子按两组名字写（如 上12 × 里1），两侧都得收窄到
    自己那一组才有意义；两侧共用一个词的话，b 侧只会收窄回原词组，判定退化成同组自比
    （见 spatial_tools.replacement_focus_word 与 _narrowed_groups）。
    """

    def detail(state: dict, value: dict, wrote: dict) -> dict:
        return {
            "result": {
                side: {"name": item["name"], "source": item["source"]}
                for side, item in value.items()
            }
        }

    return _sg().agent_node(
        agent,
        node="schema",
        inputs={
            "sentence": "sentence_{side}",
            "features": "features.{side}",
            "focus_word": {"a": "focus_word", "b": "focus_word_b"},
        },
        output="schema",
        sides=("a", "b"),
        detail=detail,
        state_type=state_type,
    )


def pair_judge_node(agent, state_type=PairState) -> Callable[[dict], dict]:
    """judge 节点：先查表，未命中再由 LLM 判断两句意义是否相同

    这是 pair 图中**同时**看到两份关注词的节点，也是两侧合并的地方：查表要的是两侧的 schema 名，
    而 schema 是各自按自己那侧的关注词收窄出来的，所以 LLM 分支也得知道两侧各在看哪个词
    （user message 开头两份、各占 2 行，见 spatial_agents.pair_head_block）。这里不按侧跑，
    两份关注词各接一条线、各是一个形参。
    """

    def detail(state: dict, value: dict, wrote: dict) -> dict:
        return {
            "source": value["source"],
            "lookup": value.get("lookup"),
            "same_meaning": value["same_meaning"],
            "reason": value["reason"],
        }

    return _sg().agent_node(
        agent,
        node="judge",
        inputs={
            "sentence_a": "sentence_a",
            "sentence_b": "sentence_b",
            "schema_a": "schema.a",
            "schema_b": "schema.b",
            "features_a": "features.a",
            "features_b": "features.b",
            "focus_word": "focus_word",
            "focus_word_b": "focus_word_b",
        },
        output="judge",
        detail=detail,
        state_type=state_type,
    )


def pair_final_status(state: PairState) -> str:
    """由最终状态推出记录里的 status

    stage 记的是"走到哪一步停下"，status 记的是这条记录最终成不成立：
        ok                       语义闸门通过、judge 也给出了判定，一条完整链路
        ok_no_semantic_gate      --no-llm 下跳过语义闸门但走完了后续查表
        judgement_unknown        走到了 judge 却没能判定（无 LLM 或调用失败）
        feature_error_a|b|both    特征提取失败，即使下游给出判定也不能算完整成功
        alter_missed 等其余取值   等于停下时的 stage，原因见 status_reason
    """
    stage = state.get("stage", "unknown")
    if stage not in ("semantic_ok", "semantic_skipped"):
        return stage
    feature_status, _ = _sg()._pair_feature_failure(state)
    if feature_status:
        return feature_status
    if (state.get("judge") or {}).get("same_meaning") is None:
        return "judgement_unknown"
    return "ok" if stage == "semantic_ok" else "ok_no_semantic_gate"


def pair_admission(state: PairState) -> dict:
    """数据准入：这条记录够不够格进「空间性已确认」的定版集合（A1）

    status（见 pair_final_status）只回答「流程有没有跑完」，而**流程跑完了不等于空间性已确认**：
    闸门判不出来时链路照往下走，后续都成功就会得到 status=ok、reality 却是 unknown——
    把两种成功混成一类，等于让一批没确认空间性的记录不声不响地进了定版集合。

    所以这里把六个维度**分开记**，不把它们压成一个通过/不通过：
        reality    空间性（闸门）
        fluency    通顺性（语义闸门）
        features   特征提取是否成功
        schema     图式来自配置表还是模型
        judgement  判定来自判定表还是模型
        source     结论的最终来源（= judgement 的 source，缺判定时为空串）

    is_admitted 是「所有维度都取到了实质结论」，即 ADMISSION_READY 里列的那些取值。
    它**只看有没有确认，不看结论是什么**：判成不同义（rejected/不同义）的记录照样准入，
    那是研究要的负例；被拦的是「根本没判出来」的那些。

    review_required 标出需要人工复核的记录：维度里有 unknown / failed、但流程已经跑完
    （status 以 ok 开头）——这类正是最容易被当成可用语料放行的。超预算停下来的记录也在这里
    标记（见 spatial_agents.RequestBudgetExceeded），与「判不出来」同一条复核通道。
    """
    dimensions = {
        "reality": _sg()._admission_reality(state),
        "fluency": _sg()._admission_fluency(state),
        "features": _sg()._admission_features(state),
        "schema": _sg()._admission_schema(state),
        "judgement": _sg()._admission_judgement(state),
    }
    admitted = all(
        dimensions[name] in values for name, values in ADMISSION_READY.items()
    )
    unknown_or_failed = [
        name
        for name, value in dimensions.items()
        if value in (ADMISSION_UNKNOWN, ADMISSION_FAILED)
    ]
    # 需要复核的：有维度没结论、但流程已经跑完（status 以 ok 开头）
    status = _sg().pair_final_status(state)
    return {
        **dimensions,
        "source": (state.get("judge") or {}).get("source") or "",
        "status": status,
        "is_admitted": admitted,
        "review_required": bool(unknown_or_failed) and status.startswith("ok"),
        "reasons": unknown_or_failed,
    }


def serialize_pair(state: PairState, *, annotation_mode: str = "pair") -> dict:
    """完整句对标注：公共字段 + 两侧特征/图式与最终判定，准入要求保持 pair 口径。

    annotation_mode 允许单次完整标注复用同一结果契约，不改变 pair 的状态与准入计算。
    """
    return {
        **_sg()._serialize_pair_common(
            state,
            mode=annotation_mode,
            status=_sg().pair_final_status(state),
            admission=_sg().pair_admission(state),
        ),
        "features": state.get("features", {}),
        "features_source": state.get("features_source"),
        "features_detail": state.get("features_detail", {}),
        "schema": state.get("schema", {}),
        "judgement": state.get("judge", {}),
    }


def _tally_focus(record: dict, counters: dict[str, Counter]) -> None:
    """汇总里记一笔关注词的口径：取到的是哪一级（sampled_word/vocab/match_tree）、属哪一类

    这两组计数是排查「这一轮跑的口径对不对」的第一现场：source 全是 match_tree 就说明词表没推出来；
    kind 里趋向动词占比高时，alter_missed 多多半是替换规则表里还没有收趋向动词的组
    （规则表缺内容是配置问题，代码不兜底，见 spatial_tools.alter_sentence）。

    这里记的是 **a 侧**（原句）的关注词；改写句那侧（替换词）另有一组，见 _tally_replacement。
    """
    focus = record.get("focus_word") or {}
    counters["focus_sources"][focus.get("source") or "none"] += 1
    counters["focus_kinds"][focus.get("kind") or "none"] += 1


def _tally_replacement(record: dict, counters: dict[str, Counter]) -> None:
    """汇总里记一笔改写句那侧关注词（替换词）的口径：属哪一类，或压根没有

    它是 focus_kinds 的对照面：focus_kinds 记的是原词属哪一类，这一组记的是换上去的词属哪一类。
    替换词不在本语料的词表里时 kind 是空串（记 "none"）——这类记录值得单独看：消息里没有类别标注，
    而且多半意味着替换规则表里放进了本类型词表之外的词形（词形也不在 schema 表的 组名 ∪ words 里时，
    b 侧会一条候选都收不到，直接落到 judge 的 miss）。"absent" 是还没改写过（改写未命中、
    记录本身不可用），与"换上去的词不在表里"是两回事。
    """
    focus_b = record.get("focus_word_b") or {}
    if not focus_b.get("word"):
        counters["replacement_kinds"]["absent"] += 1
        return
    counters["replacement_kinds"][focus_b.get("kind") or "none"] += 1


def _reality_label(item: dict) -> str:
    """一条记录闸门判定的桶名：真判过的按结论分两桶，判不出来的按 source 分（no_llm / error …）

    桶名就是「为什么没判」，与 RealityAgent.OUTPUTS 里的 source 一一对应，外加没走到闸门
    （bad_record、改写未命中）时的 "absent"。
    """
    if item.get("is_spatial_scene") is True:
        return "spatial"
    if item.get("is_spatial_scene") is False:
        return "not_spatial"
    return item.get("source") or "absent"


def _tally_reality(record: dict, counters: dict[str, Counter]) -> None:
    """汇总里记一笔闸门的判定：现实空间用法 / 引申用法 / 各类「判不了」

    这组计数是「闸门开得对不对」的第一现场：status_counts 只能看到停在闸门上的那些，
    看不到放行的那部分判的到底是什么。它一条都不拦（not_spatial 为 0）或几乎全拦（not_spatial
    接近总数）都说明提示语或语料要调，而 no_llm / error 那几桶涨起来就说明这批压根没判
    （见 reality_gate：它们一律放行，不会以 not_spatial 的名义把记录吞掉）。
    """
    counters["reality_counts"][_sg()._reality_label(record.get("reality") or {})] += 1


def _tally_admission(record: dict, counters: dict[str, Counter]) -> None:
    """汇总里记一笔数据准入（A1）：各维度的取值分布 + 准入数 + 待复核数

    status_counts 只能看到「流程有没有跑完」，看不到跑完的那些里有多少其实没确认空间性。
    这一组与 status_counts 一起看才分得开**处理成功率**与**数据准入率**：
    `admission_counts[admitted/not_admitted]` 是分母为记录数的准入率，
    各 `*_admission` 组则说明卡在哪个维度（reality/fluency/features/schema/judgement）。
    """
    admission = record.get("admission") or {}
    for name in ("reality", "fluency", "features", "schema", "judgement"):
        counters[f"{name}_admission"][admission.get(name) or "absent"] += 1
    counters["admission_counts"][
        "admitted" if admission.get("is_admitted") else "not_admitted"
    ] += 1
    if admission.get("review_required"):
        counters["admission_counts"]["review_required"] += 1


def pair_tally(record: dict, counters: dict[str, Counter]) -> None:
    """pair 图的汇总口径：状态分布、闸门判定、判定分布、判定表的查表分布、两侧 schema 的来源、两侧关注词口径、数据准入"""
    _sg()._tally_focus(record, counters)
    _sg()._tally_reality(record, counters)
    _sg()._tally_replacement(record, counters)
    _sg()._tally_admission(record, counters)
    counters["status_counts"][record.get("status", "unknown")] += 1
    for side in ("a", "b"):
        counters["schema_sources"][
            (record.get("schema") or {}).get(side, {}).get("source", "none")
        ] += 1
    judge = record.get("judgement") or {}
    if judge.get("same_meaning") is not None:
        counters["judge_counts"]["same" if judge["same_meaning"] else "different"] += 1
    # 查表分布：same+different 是表里写了 √/× 直接判掉的，llm/miss/illegal 是走 LLM 的三种由头。
    # 跟 judge_counts 一起看才知道「这一轮有多少是手工裁定、多少是模型兜的」——把 miss（表没管）
    # 与 illegal（表该填没填）分开记，是为了让后者的数量成为补表的依据。
    lookup = judge.get("lookup")
    if lookup:
        counters["judge_lookups"][lookup] += 1


def build_pair_graph(agents, writer: "ResultWriter"):
    """句对已筛选：read_pair → feature → schema → judge → save。"""
    graph = StateGraph(PairState)
    graph.add_node("read_pair", _sg().prepared_pair_node)
    graph.add_node("feature", _sg().pair_feature_node(agents.need("feature")))
    graph.add_node("schema", _sg().pair_schema_node(agents.need("schema")))
    graph.add_node("judge", _sg().pair_judge_node(agents.need("judge")))
    graph.add_node("save", _sg()._save_node(_sg().serialize_pair, writer))

    graph.add_edge(START, "read_pair")
    graph.add_conditional_edges(
        "read_pair", _sg().route_after_semantic, {"feature": "feature", "save": "save"}
    )
    graph.add_edge("feature", "schema")
    graph.add_edge("schema", "judge")
    graph.add_edge("judge", "save")
    graph.add_edge("save", END)
    return graph.compile()
