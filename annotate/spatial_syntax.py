# encoding: utf8
"""句法证据渲染、运行级证据表与供 LLM agent 调用的工具。

包含 LTP 结果渲染、跑批前 prepare_syntax 一次性准备与只读查询、缓存预填充
辅助，以及 parse_sentence / lookup_schema_tool 两个 @tool。
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from typing import Iterable

from langchain.tools import tool

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from utils.settings import config
from utils.corpus.corpus_metadata import DEFAULT_CORPUS_TYPE, normalize_corpus_type
from annotate.spatial_identity import _cache_for, _config_identity
from annotate.spatial_schema import lookup_schema


# --------------------------------------------------------------------------
# 七、供 LLM agent 调用的工具
# --------------------------------------------------------------------------


def render_syntax(cws: list[str], pos: list[str], dep: dict) -> str:
    """把一份已算好的 LTP 结果渲染成文本形式的句法证据（纯函数，不碰模型）

    每个 token 前面都打了它从 0 开始的下标（`3:进/v`）：一是让「第 N 个词」这种说法能直接核对，
    二是分词行按空格分隔，token 本身可能含空白（实测 location 语料的 token 里约 1.2% 带尾空格，
    如 `": "`），照着空格数会整体数错一位。
    """
    dep_lines = []
    for idx, (head, label) in enumerate(zip(dep["head"], dep["label"], strict=False)):
        # LTP 的 head 是从 1 开始的下标，0 表示指向根节点（核心谓词）
        if head == 0:
            dep_lines.append(f"  {idx}:{cws[idx]} —{label}—> ROOT")
        else:
            dep_lines.append(f"  {idx}:{cws[idx]} —{label}—> {head - 1}:{cws[head - 1]}")

    return "\n".join(
        [
            f"分词/词性: {' '.join(f'{i}:{w}/{p}' for i, (w, p) in enumerate(zip(cws, pos, strict=False)))}",
            "依存句法:",
            *dep_lines,
        ]
    )


def parse_sentence_text(sentence: str, corpus_type: str | None = None) -> str:
    """对单句做 LTP 分析并渲染句法证据（**会触发单句推理**，仅供显式调用/兼容旧代码）

    LLM 标注链路不再调用本函数：消息里的句法证据一律从 prepare_syntax 建好的运行级证据表
    读取（见 syntax_text），保证每个唯一句子只推理一次、worker 内不再补算。
    """
    cache = _cache_for(corpus_type)
    cws = cache.get_task_value(sentence, config.CWS)
    pos = cache.get_task_value(sentence, config.POS)
    dep = cache.get_task_value(sentence, config.DEP)
    return render_syntax(cws, pos, dep)


_SYNTAX_EVIDENCE: dict[tuple[tuple, str], dict] = {}
"""运行级句法证据表：{(语料类型, 句子): {"text": str | None, "error": str | None}}

由 prepare_syntax 在跑批前填好，之后所有 agent 只读。它是「一次调用、处处使用」的落点：
- 多模型投票时几个模型共用同一份（LTP 是模型无关的）；
- 缓存条目被淘汰也不影响已渲染的文本；
- 未准备的句子返回 None 并降级，绝不在 worker 里补算；
- 按语料类型分开存：同一句在方位词与趋向动词下的切分可能不同，证据不能串用。
"""
_SYNTAX_LOCK = threading.Lock()
_SYNTAX_WARNED = False
"""未准备句子的告警只打一次，避免逐条刷屏"""


def _syntax_kind(corpus_type: str | None = None) -> str:
    """证据读取的类型：未显式给出时按默认类型（方位词），不依赖进程级可变状态"""
    return normalize_corpus_type(corpus_type)


def _syntax_evidence_key(corpus_type: str | None, sentence: str) -> tuple[tuple, str]:
    return (_config_identity(corpus_type), sentence)


def prepare_syntax(
    sentences: Iterable[str],
    chunk_size: int | None = None,
    corpus_type: str | None = None,
) -> dict:
    """跑批前一次性准备整批句子的句法证据（每个唯一句子只做一次 LTP 推理）

    分片预填充、**每片推理完立刻渲染并入证据表**：整批一次填进 LRU 后，超出容量时早期句子
    会被淘汰，等到拼消息再渲染就又要单句推理。分片后每片的大小不超过缓存容量，渲染发生在
    下一片预填充之前，因此不受淘汰影响。

    Args:
        sentences (Iterable[str]): 本图会让模型看到的全部句子（图自己的 plan 给出）
        chunk_size (int, optional): 每片多少句；默认 config.LTP_BATCH_CHUNK
        corpus_type (str | None): 本次跑批的语料类型；None 按默认类型（方位词）

    Returns:
        dict: {"sentences", "inferred", "cached", "failed"}
            inferred  实际送入 LTP 的句子数（其余是上次已准备/已缓存的）
            cached    证据表里原本就有、这次跳过推理的句子数
            failed    推理或渲染失败、只能降级的句子数（失败原因也记进证据表）
    """
    kind = normalize_corpus_type(corpus_type)
    identity = _config_identity(kind)
    unique = [s for s in dict.fromkeys(sentences) if isinstance(s, str) and s]
    missing = []
    for sentence in unique:
        with _SYNTAX_LOCK:
            if (identity, sentence) not in _SYNTAX_EVIDENCE:
                missing.append(sentence)
    stat = {"sentences": len(unique), "inferred": 0, "cached": len(unique) - len(missing), "failed": 0}
    size = max(1, int(chunk_size or config.LTP_BATCH_CHUNK))
    for start in range(0, len(missing), size):
        chunk = missing[start : start + size]
        stat["inferred"] += prefill_ltp(chunk, chunk_size=len(chunk), corpus_type=kind)
        for sentence in chunk:
            text, error = _render_cached_syntax(sentence, kind)
            with _SYNTAX_LOCK:
                _SYNTAX_EVIDENCE[(identity, sentence)] = {"text": text, "error": error}
            if error:
                stat["failed"] += 1
    return stat


def _render_cached_syntax(
    sentence: str, corpus_type: str | None = None
) -> tuple[str | None, str | None]:
    """从 LTP 缓存**只读**渲染句法证据；缺任何一项都返回 (None, 原因)，不触发推理"""
    cache = _cache_for(corpus_type)
    cws = cache.get_cached(sentence, config.CWS)
    pos = cache.get_cached(sentence, config.POS)
    dep = cache.get_cached(sentence, config.DEP)
    missing = [name for name, value in ((config.CWS, cws), (config.POS, pos), (config.DEP, dep)) if value is None]
    if missing:
        return None, f"预填充后缓存里缺少 {'/'.join(missing)}（句子可能超出缓存容量）"
    try:
        return render_syntax(cws, pos, dep), None
    except Exception as exc:  # noqa: BLE001 —— 渲染失败只降级，不让它决定这条记录跑不跑
        return None, f"句法证据渲染失败：{exc!r}"


def syntax_text(sentence: str, corpus_type: str | None = None) -> str | None:
    """读取已准备的句法证据（纯内存查找；未准备时返回 None，绝不触发 LTP 推理）"""
    kind = _syntax_kind(corpus_type)
    key = _syntax_evidence_key(kind, sentence)
    with _SYNTAX_LOCK:
        entry = _SYNTAX_EVIDENCE.get(key)
    if entry is None:
        global _SYNTAX_WARNED
        if not _SYNTAX_WARNED:
            _SYNTAX_WARNED = True
            print(
                "警告：有句子没有经过 prepare_syntax 准备，消息里将省略句法证据；"
                "LLM 标注链路不再在线补算 LTP"
            )
        return None
    return entry.get("text")


def syntax_error(sentence: str, corpus_type: str | None = None) -> str | None:
    """该句句法证据的准备失败原因（未准备或成功时为 None）"""
    key = _syntax_evidence_key(corpus_type, sentence)
    with _SYNTAX_LOCK:
        entry = _SYNTAX_EVIDENCE.get(key) or {}
    return entry.get("error")


def syntax_ready(sentence: str, corpus_type: str | None = None) -> bool:
    """该句的句法证据是否已准备（有文本）"""
    key = _syntax_evidence_key(corpus_type, sentence)
    with _SYNTAX_LOCK:
        entry = _SYNTAX_EVIDENCE.get(key) or {}
    return bool(entry.get("text"))


def reset_syntax_evidence(corpus_type: str | None = None) -> None:
    """清空运行级证据表（离线测试与对照实验用）

    corpus_type 为 None 时全部清空；给出类型时只清该类型。
    """
    global _SYNTAX_WARNED
    with _SYNTAX_LOCK:
        if corpus_type is None:
            _SYNTAX_EVIDENCE.clear()
        else:
            kind = normalize_corpus_type(corpus_type)
            for key in [key for key in _SYNTAX_EVIDENCE if key[0][1] == kind]:
                del _SYNTAX_EVIDENCE[key]
    _SYNTAX_WARNED = False


def prefill_ltp(
    sentences: Iterable[str],
    chunk_size: int | None = None,
    corpus_type: str | None = None,
) -> int:
    """批量预填充 LTP 原始任务缓存（只填 LRU，不渲染）

    一般应直接用 prepare_syntax：它在本函数之上把渲染结果存进运行级证据表。
    保留本函数供筛选阶段等只需要原始 LTP 结果的调用方使用。
    """
    return _cache_for(corpus_type).prefill(sentences, chunk_size=chunk_size)


def cache_ready(sentence: str, corpus_type: str | None = None) -> bool:
    """该句的 LTP 基础任务是否都还在缓存里（预填充后的自检用）"""
    return _cache_for(corpus_type).has_base_tasks(sentence)


def make_parse_sentence_tool(corpus_type: str | None = None):
    """建一个绑定指定语料类型的 parse_sentence 工具

    类型在构造期固定，模型只传句子、不能自行选择读哪一类证据；同一进程交错跑两类
    标注时也不会串用证据。None 按默认类型（方位词）。
    """
    kind = normalize_corpus_type(corpus_type)

    @tool
    def parse_sentence(sentence: str) -> str:
        """读取该句**已准备**的句法证据（分词/词性 + 依存句法）。

        本工具只读跑批前准备的证据，不会现场跑 LTP。每个 token 前面是它从 0 开始的下标
        （`3:进/v`），与「第几个词」这种说法可以逐位对上。

        Args:
            sentence (str): 待查看的单个句子（必须与消息里给出的句子逐字相同）

        Returns:
            str: 分词（词/词性）、依存句法（词 —关系—> 中心词）；未准备时返回一句说明
        """
        text = syntax_text(sentence, corpus_type=kind)
        if text:
            return text
        reason = syntax_error(sentence, corpus_type=kind)
        return "该句的句法证据未在跑批前准备，无法在线补算" + (f"（{reason}）" if reason else "") + "；请仅凭句子作答。"

    return parse_sentence


parse_sentence = make_parse_sentence_tool(DEFAULT_CORPUS_TYPE)
"""默认绑定方位词的 parse_sentence 工具；趋向动词请用 make_parse_sentence_tool(类型)"""


@tool
def lookup_schema_tool(features_json: str, focus_word: str = "") -> str:
    """按语义特征查 schema 表（纯查表，不含 LLM 判断）。

    Args:
        features_json (str): 该句的语义特征，JSON 对象字符串，如 {"area": ["[-容器内]"], "distance": ["[+近]"]}
        focus_word (str): 本次需要关注的方位词/趋向动词；给了就只在收它的那个词条里找，
            词条写了 words 时，写任一列出的词形（外面/外边）都算收进同一个词条（见 lookup_schema）

    Returns:
        str: 命中时返回 schema 名，未命中返回 "未命中"
    """
    try:
        features = json.loads(features_json)
    except json.JSONDecodeError as e:
        return f"features_json 不是合法 JSON：{e}"
    name, detail = lookup_schema(features, focus_word={"word": focus_word} if focus_word else None)
    return name if name else f"未命中（{detail.get('source')}）"
