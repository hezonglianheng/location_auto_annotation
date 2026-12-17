# encoding: utf8
"""提取/替换与标注之间的句对契约，不依赖模型。"""

from __future__ import annotations

from typing import Any

from extract.llm_screen import sentence_screening as screening
from utils.corpus.corpus_metadata import normalize_corpus_type
from utils.corpus.filter_funcs import normalize, token_char_spans

PAIR_SCHEMA_VERSION = "1.0"


def _raw_span(value: Any) -> tuple[int, int] | None:
    """字符区间只认两个整数；bool/浮点/越界形态一律不当坐标。"""
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    start, end = value
    if isinstance(start, bool) or isinstance(end, bool):
        return None
    if not isinstance(start, int) or not isinstance(end, int):
        return None
    return start, end


def _focus_raw_span(tokens: list[str], raw: str, focus: dict) -> tuple[int, int] | None:
    """关注词在原文里的区间；定位不了或显式 span 与 token 位置冲突时返回 None。

    与 ``annotate.spatial_tools.raw_span_for_focus`` 同一口径，但这里**不抛异常**：
    句对读取侧用 False/None 表示“这个带 raw 的句对自相矛盾”，由
    ``pair_raw_consistency`` / ``is_prepared_pair`` 拒绝，而不是让一次读取崩掉。
    这里不 import spatial_tools（corpus_pairs 被读取侧直接使用，要保持轻量）。

    先按 token 顺序逐字定位（重复词各自对应自己的出现位置）；显式 span 必须与
    ``tokens[index]`` 的位置一致，否则返回 None。helper 失败时才退回旧口径。
    """
    if not isinstance(raw, str) or not raw or not isinstance(focus, dict):
        return None
    word = focus.get("word")
    if not isinstance(word, str) or not word:
        return None
    declared = _raw_span(focus.get("span"))

    spans = token_char_spans(raw, tokens) if isinstance(tokens, list) else None
    if spans is not None:
        index = focus.get("index")
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(spans):
            return None
        expected = spans[index]
        if tokens[index] != word or raw[expected[0]:expected[1]] != word:
            return None
        if declared is not None and declared != expected:
            return None
        return expected

    # 旧记录兼容：只有原文与无空白 token 拼接完全一致时，两种坐标才可以互换。
    if not isinstance(tokens, list) or not tokens or not all(isinstance(t, str) for t in tokens):
        return None
    if "".join(tokens) != raw:
        return None
    index = focus.get("index")
    if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(tokens):
        return None
    start = sum(len(token) for token in tokens[:index])
    end = start + len(word)
    if tokens[index] != word or raw[start:end] != word:
        return None
    if declared is not None and declared != (start, end):
        return None
    return start, end


def pair_raw_consistency(record: dict) -> bool:
    """句对原文与切片/目标位置是否一致；两侧都没有 raw 的旧句对返回 True

    校验三件事（只在句对确实带 raw 时执行，**不把 raw 变成新契约的必需项**）：

    1. a 原文的 span 能唯一对应到底层切片的目标 token（区段前后与 slice 一致）；
    2. b 原文恰好是 a 原文在 focus span 处换成 candidate.replacement 的结果；
    3. b 原文的替换位置就是 b 侧关注词，非目标部分与 b 切片一致。

    返回 False 表示带 raw 的句对自相矛盾；``is_prepared_pair`` 据此拒绝它。
    旧句对没有 raw 字段时无法验证，但也谈不上矛盾，继续按旧结构校验。
    """
    if not isinstance(record, dict):
        return False
    a_raw = record.get("raw_sentence")
    b_raw = record.get("replacement_raw_sentence")
    if a_raw is None and b_raw is None:
        return True
    if not isinstance(a_raw, str) or not a_raw or not isinstance(b_raw, str) or not b_raw:
        return False

    pair = record.get("pair")
    focus_a = record.get("focus_word")
    focus_b = record.get("focus_word_b")
    candidate = record.get("candidate")
    if not all(isinstance(item, dict) for item in (pair, focus_a, focus_b, candidate)):
        return False
    side_a = pair.get("a")
    side_b = pair.get("b")
    if not isinstance(side_a, dict) or not isinstance(side_b, dict):
        return False
    slice_a = side_a.get("slice")
    slice_b = side_b.get("slice")
    if (
        not isinstance(slice_a, list)
        or not slice_a
        or not all(isinstance(token, str) for token in slice_a)
        or not isinstance(slice_b, list)
        or not all(isinstance(token, str) for token in slice_b)
    ):
        return False

    index = focus_a.get("index")
    if (
        isinstance(index, bool)
        or not isinstance(index, int)
        or not 0 <= index < len(slice_a)
        or focus_b.get("index") != index
    ):
        return False
    word = focus_a.get("word")
    word_b = focus_b.get("word")
    replacement = candidate.get("replacement")
    if not isinstance(word, str) or not isinstance(word_b, str):
        return False
    if not isinstance(replacement, str) or not replacement:
        return False
    if len(slice_b) != len(slice_a):
        return False
    if slice_a[index] != word or slice_b[index] != replacement or word_b != replacement:
        return False
    if slice_a[:index] != slice_b[:index] or slice_a[index + 1 :] != slice_b[index + 1 :]:
        return False

    span = _focus_raw_span(slice_a, a_raw, focus_a)
    if span is None:
        return False
    start, end = span
    if a_raw[start:end] != word:
        return False
    if normalize(a_raw[:start]) != normalize("".join(slice_a[:index])):
        return False
    if normalize(a_raw[end:]) != normalize("".join(slice_a[index + 1 :])):
        return False

    if b_raw != a_raw[:start] + replacement + a_raw[end:]:
        return False
    b_end = start + len(replacement)
    if b_raw[start:b_end] != word_b:
        return False
    if normalize(b_raw[:start]) != normalize("".join(slice_b[:index])):
        return False
    if normalize(b_raw[b_end:]) != normalize("".join(slice_b[index + 1 :])):
        return False
    if _focus_raw_span(slice_b, b_raw, focus_b) != (start, b_end):
        return False
    return True


def pair_status(a: dict, b: dict) -> str:
    statuses = {screening.verdict_status(a), screening.verdict_status(b)}
    for status in ("error", "limit", "no_llm", "false"):
        if status in statuses:
            return status
    return "true"


def _valid_corpus_type(value: Any) -> bool:
    """任意非空合法配置目录名（含旧中文别名/自定义目录）都算有效标识。"""
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        normalize_corpus_type(value)
    except ValueError:
        return False
    return True


def is_prepared_pair(record: dict) -> bool:
    """不信任行级 true 标记：复核两侧逐位置判定以及切片/关注词的对应关系。"""
    if not isinstance(record, dict) or record.get("pair_schema_version") != PAIR_SCHEMA_VERSION:
        return False
    if not _valid_corpus_type(record.get("corpus_type")) or not isinstance(record.get("candidate"), dict):
        return False
    checks = record.get("pair_screening")
    pair = record.get("pair")
    if not isinstance(checks, dict) or checks.get("status") != "true" or not isinstance(pair, dict):
        return False
    for side, focus_key in (("a", "focus_word"), ("b", "focus_word_b")):
        check, data, focus = checks.get(side), pair.get(side), record.get(focus_key)
        if not all(isinstance(value, dict) for value in (check, data, focus)):
            return False
        if not screening.verdict_passes(check):
            return False
        tokens, index = data.get("slice"), focus.get("index")
        if not isinstance(tokens, list) or not tokens or not all(isinstance(t, str) for t in tokens):
            return False
        if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(tokens):
            return False
        if tokens[index] != focus.get("word") or check.get("index") != index or check.get("word") != focus.get("word"):
            return False
        if data.get("sentence") != "".join(tokens):
            return False
    a, b = pair["a"]["slice"], pair["b"]["slice"]
    index = record["focus_word"]["index"]
    if record["focus_word_b"]["index"] != index or len(a) != len(b):
        return False
    candidate = record["candidate"]
    return (record.get("sentence") == a and candidate.get("focus_index") == index
            and candidate.get("word") == a[index] and candidate.get("replacement") == b[index]
            and a[index] != b[index] and a[:index] == b[:index] and a[index + 1:] == b[index + 1:]
            # 带 raw 的新句对额外核对原文/切片/替换位置；旧句对没有 raw，原样通过。
            and pair_raw_consistency(record))


def read_prepared_pairs(path, limit=None, offset: int = 0) -> list[dict]:
    from annotate import spatial_tools

    return spatial_tools.read_corpus(path, limit=limit, offset=offset, prepared_only=True)
