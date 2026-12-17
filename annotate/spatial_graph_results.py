# encoding: utf8

"""结果记录契约、记录标识/排序键与数据准入维度常量。"""

from utils.corpus.spatial_records import normalize_pair_screening
from annotate import spatial_tools as st


def _sg():
    from annotate import spatial_graphs as sg

    return sg


ADMISSION_CONFIRMED = "confirmed"
"""准入维度：这一项**已经确认**（如闸门判 True、两句都判通顺）"""
ADMISSION_REJECTED = "rejected"
"""准入维度：这一项明确不成立（闸门判 False、句子不通顺）"""
ADMISSION_UNKNOWN = "unknown"
"""准入维度：这一项没得出结论（没调 LLM、调用失败、判不出来）"""
ADMISSION_FAILED = "failed"
"""准入维度：这一项执行出错（特征提取失败）"""
ADMISSION_ABSENT = "absent"
"""准入维度：这条记录压根没走到这一步（改写未命中、提前收尾）"""
ADMISSION_NOT_APPLICABLE = "not_applicable"
"""准入维度：本任务不执行这一项（仅 synonym 的特征与图式）"""

ADMISSION_SCHEMA_CONFIGURED = "configured"
"""schema 那一维：名字来自配置表（查表命中）"""
ADMISSION_SCHEMA_LLM = "llm"
"""schema 那一维：名字由模型给出（含自由命名 llm_free）"""
ADMISSION_JUDGEMENT_TABLE = "table"
"""判定那一维：结论来自判定表（表里写了 √/×）"""
ADMISSION_JUDGEMENT_LLM = "llm"
"""判定那一维：结论来自模型（○ 交 LLM、表未收录、非法空格）"""

ADMISSION_READY = {
    # 各维度「算数」的取值：进了定版集合的记录，这些维度必须都有实质结论
    "reality": (ADMISSION_CONFIRMED,),
    "fluency": (ADMISSION_CONFIRMED,),
    "features": (ADMISSION_CONFIRMED,),
    "schema": (ADMISSION_SCHEMA_CONFIGURED, ADMISSION_SCHEMA_LLM),
    "judgement": (ADMISSION_JUDGEMENT_TABLE, ADMISSION_JUDGEMENT_LLM),
}
"""每个维度哪些取值算「已确认」——is_admitted 就是逐个维度查这张表"""


def _admission_reality(state: dict) -> str:
    """闸门那一维：空间性有没有确认

    True -> confirmed；False -> rejected；判不出来（no_llm / error / 没有关注词）-> unknown；
    没走到这一步 -> absent。三档「判不出来」都是 unknown，绝不能并进 rejected——那等于
    拿「没问过模型」当「不是空间用法」（见 reality_gate）。
    """
    reality = state.get("reality")
    if not reality:
        return ADMISSION_ABSENT
    verdict = reality.get("is_spatial_scene")
    if verdict is True:
        return ADMISSION_CONFIRMED
    if verdict is False:
        return ADMISSION_REJECTED
    return ADMISSION_UNKNOWN


def _admission_fluency(state: dict) -> str:
    """通顺性那一维：两句都判通顺才算确认，跳过闸门是 unknown（不是 confirmed）"""
    stage = state.get("stage", "unknown")
    if stage == "semantic_ok":
        return ADMISSION_CONFIRMED
    if stage.startswith("semantic_failed") or stage == "semantic_error":
        return ADMISSION_REJECTED
    if stage == "semantic_skipped":
        return ADMISSION_UNKNOWN
    return ADMISSION_ABSENT


def _admission_features(state: dict) -> str:
    """两侧都抽出来才确认；error 为 failed，no_llm 或试图标成不适用均为 unknown。"""
    details = state.get("features_detail") or {}
    if not details:
        return ADMISSION_ABSENT
    statuses = [(details.get(side) or {}).get("status") for side in ("a", "b")]
    if "error" in statuses:
        return ADMISSION_FAILED
    sources = [state.get("features_source")] + [
        (details.get(side) or {}).get("source") for side in ("a", "b")
    ]
    if "skipped" in statuses or ADMISSION_NOT_APPLICABLE in statuses + sources:
        return ADMISSION_UNKNOWN
    return ADMISSION_CONFIRMED


def _admission_schema(state: dict) -> str:
    """图式那一维：查表命中 -> configured；模型给出（含自由命名）-> llm；其余 unknown/absent"""
    schema = state.get("schema") or {}
    sources = [(schema.get(side) or {}).get("source") for side in ("a", "b")]
    sources = [s for s in sources if s]
    if not sources:
        return ADMISSION_ABSENT
    if "table" in sources:
        return ADMISSION_SCHEMA_CONFIGURED
    if any(s in ("llm", "llm_free") for s in sources):
        return ADMISSION_SCHEMA_LLM
    return ADMISSION_UNKNOWN


def _admission_judgement(state: dict) -> str:
    """判定那一维：来自判定表还是模型；没结论（no_llm / error / 缺判定）一律 unknown"""
    judge = state.get("judge") or {}
    if judge.get("same_meaning") is None:
        return ADMISSION_ABSENT if not judge else ADMISSION_UNKNOWN
    return (
        ADMISSION_JUDGEMENT_TABLE
        if judge.get("source") == "table"
        else ADMISSION_JUDGEMENT_LLM
    )


def _record_id(state: dict) -> str | None:
    """记录 id：`来源文档编号-源行号-第几个目标词位置-该位置第几个替换句`（各段从 1 起）

    四段各回答一个问题：
        来源文档编号 这条语料出自本次输入里第几篇来源文档（st.read_corpus 按首次出现顺序
                    写入的 source_document_no，口径见 st.record_document_no）
        源行号      这句在**原来文件**里的行号，优先 source_line_no，其次 input_line_no，
                    最后 line_no（口径见 st.record_line_no）
        目标词位置  句内第几个目标词位置（AlterAgent.expand_positions 的 focus_order）；
                    展开不出候选的位置也占号，所以同句 id 会跳号
        替换句      该位置自己的第几个替换句（candidate_order，按规则表顺序）

    没有替换句的记录（bad_record / alter_missed，candidate 为 None）记成
    `<文档号>-<行号>-0-0`：这类记录每句至多一条（见 alter_init_states）。
    没有可用文档号或行号时返回 None——不编造。

    与 sentence_id 的分工：id 只表达位置，**不再全局唯一**——来源文档编号只在一次跑批的
    输入内有效（--offset 从中间起跑会重排），跨文件溯源与查重仍看顶层 sentence_id /
    content_hash / candidate_key。id 是拼出来的**字符串**，字典序不等于数值序，别拿它
    当排序键（排序仍走 record_order_key）。
    """
    record = state.get("record") or {}
    document_no = st.record_document_no(record)
    line_no = st.record_line_no(record)
    if document_no is None or line_no is None:
        return None
    chosen = state.get("candidate")
    if not chosen:
        return f"{document_no}-{line_no}-0-0"
    focus_order = chosen.get("focus_order")
    candidate_order = chosen.get("candidate_order")
    if (
        not isinstance(focus_order, int)
        or isinstance(focus_order, bool)
        or not isinstance(candidate_order, int)
        or isinstance(candidate_order, bool)
        or focus_order < 1
        or candidate_order < 1
    ):
        return None
    return f"{document_no}-{line_no}-{focus_order}-{candidate_order}"


def _candidate_key(state: dict) -> str | None:
    """本条记录的候选唯一键 (sentence_id, focus 位置, replacement)（D1）

    与 id 是两套编号：id 里的后两段是"第几个词/第几个替换句"的次序，换了规则表就会错位；
    candidate_key 用的是**位置下标与替换词本身**，于是两份产物可以拿它直接对账——
    「同一个 (句子, 位置, 替换词) 是不是被重复生成了」正是 D1 要回答的问题。

    没有候选（bad_record / alter_missed）时返回 None：那类记录不是候选，没有键。
    """
    chosen = state.get("candidate")
    if not chosen:
        return None
    return st.candidate_key(
        st.sentence_id(state.get("record") or {}),
        chosen.get("focus_index"),
        chosen.get("replacement"),
    )


def _candidate_block(state: dict) -> dict | None:
    """结果记录里的 candidate 块：这条记录是哪个待选句、共几个、改的哪个位置、换成哪个词

    一条语料有几个待选句就落几条记录，靠这个块区分它们；没展开出待选句（alter_missed）时为 None。

    focus_index 是"本记录改的是句内第几个 token"：句内可能有同一个词的多个位置（上@3 与 上@5），
    光看 word 分不开；index 是待选句的序号（整条语料的全位置展开上数的），两者不是一回事。
    """
    chosen = state.get("candidate")
    if not chosen:
        return None
    return {
        "index": chosen.get("candidate_index"),
        "total": chosen.get("candidate_total"),
        "focus_index": chosen.get("focus_index"),
        "word": chosen.get("word"),
        "replacement": chosen.get("replacement"),
        "source": chosen.get("source"),
        "group": chosen.get("group"),
    }


def record_order_key(record: dict) -> tuple[int, int]:
    """结果记录的排序键：(line_no, candidate.index)

    「同一位置」在一份输出里唯一：line_no 是语料文件里的真实行号（st.read_corpus 写入，
    不受 --offset/--limit 影响），同一句展开出的多条记录再按 candidate.index 分先后。

    没展开出待选句的记录（bad_record / alter_missed）candidate 为 None，落在该行的 0 位——
    这类记录每行至多一条（见 alter_init_states），不会与第 0 个待选句相撞。

    键只由记录算出、**不写进记录**（记录形状不随排序而变）：落盘侧（ResultWriter.finish）
    与对账脚本（compare_runs.py）共用这一份，要改「什么算同一位置」只改这里。
    缺 line_no 的坏记录排到最前，而不是抛异常打断收尾。
    """
    line_no = record.get("line_no")
    index = (record.get("candidate") or {}).get("index")
    return (
        line_no if isinstance(line_no, int) else -1,
        index if isinstance(index, int) else 0,
    )


def _pair_screening_fields(state: dict) -> dict:
    return normalize_pair_screening(
        {
            "pair_screening": state["record"].get("pair_screening", {}),
            "focus_word": state.get("focus_word"),
            "focus_word_b": state.get("focus_word_b"),
        }
    )


def _record_source_fields(record: dict, *, full: bool = False) -> dict:
    """结果记录 source 块：原始 v3 的 sources 与旧记录顶层字段用同一套读取口径。"""
    fields = {
        "source_file": st.source_value(record, "source_file"),
        "filter_methods": record.get("filter_methods"),
        "match_tree": record.get("match_tree"),
    }
    if full:
        fields.update(
            {
                "source_document_id": st.source_document_id(record),
                "source_document_no": st.record_document_no(record),
                "source_line_no": st.record_line_no(record),
                "input_line_no": st.source_value(record, "input_line_no"),
                "sentence_span": st.sentence_span(record),
                "raw_sentence": st.raw_sentence(record),
            }
        )
    return fields


def _serialize_pair_common(
    state: dict, *, mode: str, status: str, admission: dict
) -> dict:
    """装配正式句对结果的公共身份、来源、句对及上下文，不执行任务判断。

    status 与 admission 由各任务给出；特征、图式和判定由各自的序列化器补入。

    focus_word（a 侧）与 focus_word_b（b 侧）都落盘：两侧的 schema 是各按自己那侧的关注词收窄出来的，
    事后要核对"这一对落在判定表哪一格、为什么"就得两份都在。

    id（见 _record_id）刻意放在第一个键上：它同时是成对信息 csv 的首列（st.PAIR_CSV_COLUMNS），
    事后按 id 认记录、回查不用再拼 (line_no, candidate.index)。id 是
    `来源文档编号-源行号-第几个目标词位置-第几个替换句`，只在同一次跑批的输入内唯一；
    文档编号随 --offset 重排，跨文件身份仍看 sentence_id。source 块顺带记下这个编号
    （source_document_no），迁移旧结果时才能按同一口径重算。

    sentence_id / candidate_key / schema_version / admission 四块是数据契约（D1、D2、D3、A1）：
    前两者给出「与文件顺序无关的稳定来源」与「候选唯一键」，schema_version 让读取侧不靠猜字段，
    admission 把「流程跑完了」与「数据够不够格入库」分开。source 一块顺带把三级行号都记上。
    """
    record = state["record"]
    return {
        "id": _sg()._record_id(state),
        "status": status,
        "stage": state.get("stage", "unknown"),
        "status_reason": state.get("status_reason", ""),
        "schema_version": st.RESULT_SCHEMA_VERSION,
        "annotation_mode": mode,
        **_sg()._pair_screening_fields(state),
        "sentence_id": st.sentence_id(record),
        "content_hash": st.content_hash(record.get("sentence") or [])
        if record.get("sentence")
        else None,
        "candidate_key": _sg()._candidate_key(state),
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
                "grounding": (state.get("focus_word") or {}).get("grounding"),
            },
            "b": {
                "sentence": state.get("sentence_b"),
                "slice": state.get("slice_b"),
                "alter": state.get("alter"),
                "role": "改写句",
                "grounding": (state.get("focus_word_b") or {}).get("grounding"),
            },
        },
        "semantic": state.get("semantic", {}),
        # 数据准入与流程状态分开，由具体任务决定哪些维度适用。
        "admission": admission,
        "context": {
            "history": state.get("history", []),
        },
    }
