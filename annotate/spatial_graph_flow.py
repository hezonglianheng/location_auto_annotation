# encoding: utf8

"""跑批前的状态展开、预填充计划、缓存排序与 reality 闸门。"""

from typing import Callable

from extract.records import grammar_semantic_reason
from utils.corpus.spatial_records import normalize_pair_screening
from replace import corpus_pairs as cp
from annotate import spatial_tools as st


def _sg():
    from annotate import spatial_graphs as sg

    return sg


def alter_init_states(records: list[dict], agents, output_file: str) -> list[dict]:
    """pair / alter_check 两张图的展开：一条语料按它的待选句展开成多个初始状态

    改写在跑批前先算一遍（纯规则、无副作用，见 AlterAgent.expand_positions）：句内每个目标词
    位置各出一批候选、位置之间不组合，所以"一个原句有几个待选句"= 各位置候选数之和，就展开成
    几个状态，每个状态跑一条完整链路、落一条记录（一条记录只改一个位置）。没有待选句
    （规则表没收录句内任何目标词）或 sentence 字段本身不合法时仍展开一个状态，好让 alter 节点
    照旧如实记下 alter_missed / bad_record。

    节点里还会再调一次同一个纯函数（微秒级），换来的是图能脱离本函数单独 invoke。
    """
    alter = agents.need("alter")
    states: list[dict] = []
    for record in records:
        sentence_slice = st.record_tokens(record)
        candidates = []
        if isinstance(sentence_slice, list) and sentence_slice:
            candidates, _ = alter.expand_positions(
                sentence_slice,
                st.pick_focus_words(record),
                raw_sentence=st.raw_sentence(record),
            )

        if not candidates:
            # 展开不出待选句也得跑一个状态，否则这条语料不会留下任何记录
            state = _sg().init_state(record, output_file)
            state.update(candidates=[], candidate_index=0)
            states.append(state)
            continue
        for candidate in candidates:
            state = _sg().init_state(record, output_file)
            state.update(
                candidates=candidates, candidate_index=candidate["candidate_index"]
            )
            states.append(state)
    return states


def single_init_states(records: list[dict], agents, output_file: str) -> list[dict]:
    """单句图的展开：这张图不改写，一条语料就是一个状态"""
    return [_sg().init_state(record, output_file) for record in records]


def prepared_init_states(records: list[dict], agents, output_file: str) -> list[dict]:
    """标注阶段一条输入句对就是一个状态，绝不再次展开替换词。"""
    return [
        {
            "record": record,
            "output_file": str(output_file),
            "stage": "unknown",
            "status_reason": "",
            "history": [],
            "focus_word": record.get("focus_word"),
            "candidate_index": (record.get("candidate") or {}).get(
                "candidate_index", 0
            ),
        }
        for record in map(normalize_pair_screening, records)
    ]


def _state_focus_word(state: dict, key: str) -> str:
    """取调度用的关注词：优先 state，其次 record；只读，不触发任何模型或查表。"""
    focus = state.get(key)
    if not isinstance(focus, dict):
        record = state.get("record") or {}
        focus = record.get(key) if isinstance(record, dict) else None
    if not isinstance(focus, dict):
        return ""
    word = focus.get("word")
    return word if isinstance(word, str) else ""


def cache_order_key(state: dict) -> tuple:
    """按稳定前缀的主要来源（两侧关注词）排序，原顺序作稳定兜底。

    feature 示例只随关注词精确变化；schema 示例与候选随关注词所属词条变化。
    把同一关注词的记录连续提交，能让同一条 5 分钟缓存前缀在冷启动后连续命中。
    judge 的示例还依赖模型生成的 schema 对，初始状态阶段无法预知，因此这里只做
    能确定的部分，不改图、不提前推断下游结果。
    """
    record = state.get("record") if isinstance(state.get("record"), dict) else {}
    candidate = (
        record.get("candidate") if isinstance(record.get("candidate"), dict) else {}
    )
    line_no = record.get("line_no")
    candidate_index = record.get("candidate_index", candidate.get("candidate_index", 0))
    return (
        _sg()._state_focus_word(state, "focus_word"),
        _sg()._state_focus_word(state, "focus_word_b"),
        line_no if isinstance(line_no, int) else -1,
        candidate_index if isinstance(candidate_index, int) else 0,
    )


def order_states_for_cache(states: list[dict]) -> list[dict]:
    """稳定排序后的调度视图；不修改原始列表，也不改变最终落盘顺序。

    ResultWriter.finish() 会按 (line_no, candidate.index) 重排正式结果，因此调度
    顺序与最终 JSONL/CSV 顺序解耦。排序只影响请求发送次序，不改变状态集合。
    """
    return [
        state
        for _, state in sorted(
            enumerate(states),
            key=lambda pair: (_sg().cache_order_key(pair[1]), pair[0]),
        )
    ]


def prepared_pair_node(state: dict) -> dict:
    """读取已在替换阶段检查好的句对，筛选结论只作来源证据，不再请求 LLM。"""
    record = state["record"]
    if not cp.is_prepared_pair(record):
        return {
            "stage": "bad_pair",
            "status_reason": "不是两侧均通过检查的句对；请先运行 python replace",
            "history": [_sg()._step("read_pair", stage="bad_pair")],
        }
    pair, checks = record["pair"], record["pair_screening"]
    semantic = {}
    for side in ("a", "b"):
        check = checks[side]
        # 两侧在准备阶段已通过句法语义、空间义与空间自洽检查；这里只是转写证据。
        # check["extractable_reason"] 是 extractable 的依据，不能拿来当句法语义理由：
        # 走共享契约取合并后的句法语义理由（旧句对会拼接旧 grammar/spatial 两段）。
        semantic[side] = {
            "is_fluent": True,
            "reason": grammar_semantic_reason(check),
            "source": "preparation",
        }
    return {
        "stage": "semantic_ok",
        "status_reason": "",
        # slice 仍是 token 列表；进入模型的是保留空白的原文，旧句对没有 raw 才回退。
        "slice_a": pair["a"]["slice"],
        "sentence_a": st.pair_raw_sentence(record, "a") or pair["a"]["sentence"],
        "slice_b": pair["b"]["slice"],
        "sentence_b": st.pair_raw_sentence(record, "b") or pair["b"]["sentence"],
        "focus_word": record["focus_word"],
        "focus_word_b": record["focus_word_b"],
        "candidate": record["candidate"],
        "alter": pair["b"].get("alter") or {},
        "reality": {
            "is_spatial_scene": True,
            "source": "preparation",
            "reason": "原句和替换句已在语料构造阶段通过空间义检查",
        },
        "semantic": semantic,
        "history": [_sg()._step("read_pair", stage="semantic_ok")],
    }


def prepared_plan(records: list[dict], agents) -> list[str]:
    """正式标注不需要句法预填充或原句闸门查询。"""
    return []


def no_gate_queries(records: list[dict], agents) -> list:
    return []


def reality_queries_alter(records: list[dict], agents) -> list[tuple[str, dict | None]]:
    """pair / alter_check 两张图会让 reality 闸门判哪些原句：[(原句, 关注词), ...]

    与 alter_init_states 同源：用同一个纯函数（AlterAgent.expand_positions）算出这条语料有没有
    待选句，**有候选才产出**——没有候选的状态在 alter 节点就停下、经 save 收尾（见
    route_after_alter），闸门根本不会跑。照抄这个条件而不是「每条语料都判」，是为了让预填充与图
    真正发出的请求严格一致：多判的那些既没人读，又白花钱（规则表为空时正好整批都是这样）。

    一条语料展开出几个候选，就有几个状态过闸门：它们共用同一句原话，但**各问各的位置词**
    （闸门判的就是"这个词在这一句里是不是说现实空间"，同一位置的候选问的是同一个问题，不同位置
    问的是不同的问题）。所以这里**逐候选各出一项**（与 alter_init_states 展开出的状态一一对应），
    去重交给 prefill——返回的是「闸门总共会被问几次」，不是「有几个问题」；两个数都进跑批那行
    打印（见 _prefill_reality）。
    """
    alter = agents.need("alter")
    queries: list[tuple[str, dict | None]] = []
    for record in records:
        sentence_slice = st.record_tokens(record)
        if not isinstance(sentence_slice, list) or not sentence_slice:
            continue  # bad_record：a 侧句子都拼不出来，闸门无从判起
        raw = st.raw_sentence(record)
        candidates, _ = alter.expand_positions(
            sentence_slice, st.pick_focus_words(record), raw_sentence=raw
        )
        if not candidates:
            continue
        # 同一条语料只取一次原句，几个候选共用同一份：有原文用原文，旧记录才拼接。
        sentence = raw or st.join_slice(sentence_slice)
        queries.extend((sentence, candidate["focus_word"]) for candidate in candidates)
    return queries


def reality_queries_single(
    records: list[dict], agents
) -> list[tuple[str, dict | None]]:
    """single 图会让 reality 闸门判哪些原句：这张图不改写，句子可用的记录都过闸门

    与 route_after_read 同源：sentence 字段不可用的记录在 read 节点就停下，不进闸门。
    """
    queries: list[tuple[str, dict | None]] = []
    for record in records:
        sentence_slice = st.record_tokens(record)
        if not isinstance(sentence_slice, list) or not sentence_slice:
            continue
        queries.append(
            (
                st.raw_sentence(record) or st.join_slice(sentence_slice),
                st.pick_focus_word(record),
            )
        )
    return queries


REALITY_OK = "spatial_ok"
"""闸门放行的 stage：关注词满足本类语料的空间场景与空间自洽要求（extractable=true）"""
REALITY_NOT_SPATIAL = "not_spatial"
"""闸门停下（记录 status 也是它）的 stage：关注词在本句不满足空间场景或空间自洽要求"""
REALITY_SKIPPED = "spatial_skipped"
"""闸门放行的 stage：没调 LLM（--no-llm），无从判断"""
REALITY_UNKNOWN = "spatial_unknown"
"""闸门放行的 stage：判不了（没有关注词、调用失败），不拿它当「不是空间用法」"""

REALITY_CONTINUE = (REALITY_OK, REALITY_SKIPPED, REALITY_UNKNOWN)
"""放行的那三个 stage（三档判不出来的一律在里面，理由见 reality_gate）"""


def reality_gate(value: dict) -> tuple[str, str]:
    """由 reality_agent 的判定推出 (stage, reason)

    True -> 放行；False -> 停下（唯一会拦的值）；判不出来 -> 放行，但三档各记一个 stage
    （汇总里的 reality_counts 据此分桶，见 _tally_reality）。

    「判不出来」绝不能当成「不是空间用法」：没问过模型（--no-llm）、这条记录没有关注词可判、
    模型调用失败，三件事都不是「这一句不在说现实空间」的证据。按后者处理的话，一次接口抖动
    就会把整批记录拦在闸门上，而 --no-llm 的用途恰恰是绕开模型去验纯规则环节。代价是这些
    记录会照旧往下走一遍（白跑几步），比静默丢掉一批语料划算得多。
    """
    if value.get("is_spatial_scene") is True:
        return REALITY_OK, ""
    if value.get("is_spatial_scene") is False:
        return (
            REALITY_NOT_SPATIAL,
            f"关注词在本句不满足本类语料的空间场景与空间自洽要求：{value.get('reason')}",
        )
    if value.get("source") == "no_llm":
        return REALITY_SKIPPED, "未调用 LLM（--no-llm），跳过空间场景闸门"
    return REALITY_UNKNOWN, value.get(
        "reason"
    ) or "没有判出是否表达本类语料认定的空间语义"


def reality_node(agent, *, sentence: str, state_type) -> Callable[[dict], dict]:
    """闸门节点：判这一句里的关注词是不是在说现实空间，并按下闸门

    sentence 是「这一句」在哪：pair / alter_check / synonym 读 sentence_a（语料记录里那个句子，
    alter 成功与否都写下了它），single 读 sentence（read 节点拼好的）。各图的位置一致
    ——各自的入口节点之后、后续 LLM agent 之前（理由见模块 docstring）。

    只看 a 侧：闸门判的是**本记录要替换的那个位置**上的词（alter 节点已把 focus_word 换成
    选中候选自己那一份），与改写句那侧换上去的词无关，所以它接的 focus_word 是原词、不按侧取
    （见 pair_head_block 那一路只管 judge）。句内另一个位置在本记录里没被选中，也就不进闸门。
    """

    def update(state: dict, value: dict) -> dict:
        stage, reason = _sg().reality_gate(value)
        return {"stage": stage, "status_reason": reason}

    def detail(state: dict, value: dict, wrote: dict) -> dict:
        return {
            "stage": wrote["stage"],
            "is_spatial_scene": value.get("is_spatial_scene"),
            "reason": wrote["status_reason"],
        }

    return _sg().agent_node(
        agent,
        node="reality",
        inputs={"sentence": sentence, "focus_word": "focus_word"},
        output="reality",
        update=update,
        detail=detail,
        state_type=state_type,
    )


def route_after_reality(state: dict) -> str:
    """判为「不是现实空间用法」才停下（经 save 落盘后结束）；判不出来的照旧往下走"""
    return "semantic" if state.get("stage") in REALITY_CONTINUE else "save"


def pair_plan(records: list[dict], agents) -> list[str]:
    """这张图会让模型看到的全部句子：原句 + 规则算出的全部待选句

    待选句由 alter_agent.plan_all_positions 算（纯规则、无副作用），与节点里真正用到的句子同源。
    没有它，待选句就会在节点里第一次遇到时才做句法分析——那是在线程池里，而推理在锁外，
    多线程下就是并发调同一份 LTP 模型（见 sentenceTable.SentenceTaskCache.get_task_value）。
    一个都不能漏：这条记录展开出几个待选句，这里就得算出几个（句内每个目标词位置各一批）。
    """
    alter = agents.need("alter")
    sentences = []
    for record in records:
        sentence_slice = st.record_tokens(record)
        if not sentence_slice:
            continue
        raw = st.raw_sentence(record)
        sentences.append(raw or st.join_slice(sentence_slice))
        sentences.extend(
            alter.plan_all_positions(
                sentence_slice, st.pick_focus_words(record), raw_sentence=raw
            )
        )
    return sentences


def single_plan(records: list[dict], agents) -> list[str]:
    """这张图只把原句喂给模型（有原文用原文，旧记录才拼接）"""
    return [
        st.raw_sentence(r) or st.join_slice(st.record_tokens(r))
        for r in records
        if st.record_tokens(r)
    ]


def alter_check_plan(records: list[dict], agents) -> list[str]:
    """与 pair 图一样：原句与改写句都要看语义，两句都预填充"""
    return _sg().pair_plan(records, agents)
