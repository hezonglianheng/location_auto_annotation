# encoding: utf8
"""replace 限额抽样的候选读取、统计与顺序/随机/比例策略。

本模块负责把输入语料逐行归一成“可用原句记录”，并提供 sequential / random /
proportional 三种限额策略的流式迭代器与统计壳；aligned / reference 对齐在
``limit_aligned`` 与 ``limit_reference`` 中实现，对外入口仍由 ``limit_sampler`` 暴露。
"""

from __future__ import annotations

import json
import random
from collections import Counter
from pathlib import Path
from typing import Iterator

from annotate import spatial_tools as st
from extract.llm_screen import sentence_screening as ss
from utils.corpus.corpus_metadata import normalize_corpus_type
from utils.corpus.filter_funcs import (
    SELECTION_VERSION,
    allocate_quotas,
    explicit_sentence_id,
    fingerprint,
    positive_line,
    record_content_hash,
    record_line_keys,
    remember_selected,
)

# 旧调用名保持不变：本模块（及外部脚本）仍可用私有名，行为与 filter_funcs 的实现一致。
_fingerprint = fingerprint
_positive_line = positive_line
_record_line_keys = record_line_keys
_record_content_hash = record_content_hash
_explicit_sentence_id = explicit_sentence_id
_remember_selected = remember_selected


def _base_stats(*, limit: int | None, mode: str, seed: int, corpus_type: str) -> dict:
    return {
        "version": SELECTION_VERSION,
        "mode": mode,
        "limit": limit,
        "seed": seed,
        "corpus_type": corpus_type,
        "scanned": 0,
        "blank": 0,
        "skipped_ineligible": 0,
        "skipped_bad_record": 0,
        "skipped_no_word": 0,
        "candidates": 0,
        "available": None,
        "selected": 0,
        "stopped_early": False,
        "selected_line_nos": [],
    }


def _has_usable_focus(row: dict) -> bool:
    """v3 记录在抽样限制后是否还有实际可用的关注词；旧记录保持原口径。"""
    from utils.corpus.spatial_records import is_v3_record, v3_focus_words

    if not is_v3_record(row):
        return True
    return bool(v3_focus_words(row))


def _usable_sentence(row: dict) -> bool:
    """当前 replace 能处理的句子形状：非空、每个 token 都是字符串。"""
    from utils.corpus.spatial_records import is_v3_record

    if is_v3_record(row):
        tokens = row.get("tokens")
    else:
        tokens = row.get("sentence")
    return isinstance(tokens, list) and bool(tokens) and all(isinstance(t, str) for t in tokens)


def _parse_row(line: str, line_no: int, path: Path) -> dict:
    try:
        row = json.loads(line)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path} 第 {line_no} 行不是合法 JSON：{exc}") from exc
    if not isinstance(row, dict):
        raise ValueError(f"{path} 第 {line_no} 行不是 JSON 对象，无法作为语料记录")
    if "pair_schema_version" in row:
        raise ValueError(
            f"{path} 第 {line_no} 行已是句对，请勿再次替换；"
            "将它交给 python annotate 或其 --engine all-in-one 模式"
        )
    from utils.corpus.spatial_records import is_v3_record

    if is_v3_record(row):
        from extract import records as record_schema

        record_schema.validate_record(row)
    return row


def _iter_candidates(path: Path, stats: dict | None) -> Iterator[tuple[int, dict]]:
    """流式产出可用记录及其物理行号；stats 为 None 时只读不重复计数（第二遍用）。"""
    with open(path, "r", encoding="utf-8") as reader:
        for line_no, line in enumerate(reader, start=1):
            if not line.strip():
                if stats is not None:
                    stats["blank"] += 1
                continue
            row = _parse_row(line, line_no, path)
            if stats is not None:
                stats["scanned"] += 1
            if not ss.is_judgement_eligible(row):
                if stats is not None:
                    stats["skipped_ineligible"] += 1
                continue
            if not _usable_sentence(row):
                if stats is not None:
                    stats["skipped_bad_record"] += 1
                continue
            if not _has_usable_focus(row):
                if stats is not None:
                    stats["skipped_no_word"] += 1
                continue
            if stats is not None:
                stats["candidates"] += 1
            yield line_no, row


_CANDIDATE_STAT_KEYS = (
    "scanned",
    "blank",
    "skipped_ineligible",
    "skipped_bad_record",
    "candidates",
)
"""逐个候选扫描时会累加的统计键；用于判断是否还有候选时临时回滚这次探测。"""


def _iter_sequential(path: Path, limit: int, stats: dict) -> Iterator[tuple[int, dict]]:
    selected = 0
    candidates = _iter_candidates(path, stats)
    while True:
        try:
            line_no, row = next(candidates)
        except StopIteration:
            return
        selected += 1
        _remember_selected(stats, line_no)
        yield line_no, row
        if selected >= limit:
            break

    # 再探测一个候选，仅用于区分「达到上限且还有剩余」与「恰好读到文件末尾」。
    # 探测本身不应改变本轮统计：候选数/扫描数按实际取走的前 limit 条计。
    snapshot = {key: stats.get(key, 0) for key in _CANDIDATE_STAT_KEYS}
    try:
        next(candidates)
    except StopIteration:
        return
    except Exception:  # noqa: BLE001 —— 限额之后的行不应再影响本轮结果
        return
    else:
        stats["stopped_early"] = True
    finally:
        for key, value in snapshot.items():
            stats[key] = value


def _iter_random(path: Path, limit: int, seed: int, stats: dict) -> Iterator[tuple[int, dict]]:
    # 第一遍只数可用记录，不保留行；这样 GB 级语料也不会进内存。
    snapshot = _fingerprint(path)
    for _ in _iter_candidates(path, stats):
        pass
    if _fingerprint(path) != snapshot:
        raise RuntimeError(f"{path} 在随机抽样的第一遍读取过程中发生变化；请固定语料后重跑")
    total = stats["candidates"]
    stats["available"] = total
    quota = min(limit, total)
    if quota <= 0:
        return

    rng = random.Random(seed)
    remaining = total
    need = quota
    # 即使已经选满也继续读到 EOF：这样既能核对两遍读取看到的是同一份语料，
    # 也不会因为第二遍读到追加的记录而突破 X 的硬上限。
    for line_no, row in _iter_candidates(path, None):
        if remaining <= 0:
            raise RuntimeError(f"{path} 在随机抽样的两遍读取之间变长了；请固定语料后重跑")
        take = need > 0 and rng.randrange(remaining) < need
        remaining -= 1
        if not take:
            continue
        need -= 1
        _remember_selected(stats, line_no)
        yield line_no, row
    if _fingerprint(path) != snapshot or remaining != 0 or need != 0:
        raise RuntimeError(f"{path} 在随机抽样的两遍读取之间发生变化；请固定语料后重跑")


def _layer_word(row: dict, corpus_type: str, vocab: dict[str, set[str]] | None = None) -> str | None:
    """一条记录用于比例分层的“主关注词”。

    取 ``pick_focus_words`` 中类别等于本次语料类型的第一个位置：它就是这个位置被改写的
    那个词，也代表这条记录属于哪一层。一条记录含多个词时只计一层，避免同一句被多层
    重复分配配额；replace 后续仍按原规则展开句内全部合格位置。

    找不到本类关注词（如纯防御的回退记录）时返回 None，不猜词、不把搭配动词当方位词。
    """
    expected = normalize_corpus_type(corpus_type)
    entries = st.pick_focus_words(row, vocab)
    for entry in entries:
        kind = entry.get("kind")
        if not isinstance(kind, str) or not kind.strip():
            continue
        try:
            actual = normalize_corpus_type(kind)
        except ValueError:
            continue
        if actual == expected and isinstance(entry.get("word"), str):
            return entry["word"]
    return None


def _iter_proportional(
    path: Path, limit: int, seed: int, corpus_type: str, stats: dict
) -> Iterator[tuple[int, dict]]:
    from utils.corpus.spatial_records import is_v3_record

    vocab: dict[str, set[str]] | None = None

    def layer_word(row: dict) -> str | None:
        nonlocal vocab
        if is_v3_record(row):
            return _layer_word(row, corpus_type, {})
        if vocab is None:
            vocab = st.load_focus_vocab(corpus_type)
        return _layer_word(row, corpus_type, vocab)

    snapshot = _fingerprint(path)
    counts: Counter[str] = Counter()
    for _, row in _iter_candidates(path, stats):
        word = layer_word(row)
        if word is None:
            stats["skipped_no_word"] += 1
            continue
        counts[word] += 1
    if _fingerprint(path) != snapshot:
        raise RuntimeError(f"{path} 在比例抽样的第一遍读取过程中发生变化；请固定语料后重跑")

    total = sum(counts.values())
    stats["available"] = total
    quotas = allocate_quotas(dict(counts), min(limit, total))
    stats["word_totals"] = dict(sorted(counts.items()))
    stats["word_quotas"] = dict(sorted(quotas.items()))

    # 每个词一份独立随机状态：加词/改别的词的规模不会重洗已有样本。
    states = {
        word: [counts[word], quotas[word], random.Random(f"{seed}:proportional:{word}")]
        for word in sorted(quotas)
        if quotas[word] > 0
    }
    stats["word_selected"] = {word: 0 for word in quotas}
    if not states:
        return
    pending = sum(state[1] for state in states.values())
    seen: Counter[str] = Counter()
    # 同样读到 EOF：核对逐词计数，避免“选满就 break”漏掉文件追加/删减。
    for line_no, row in _iter_candidates(path, None):
        word = layer_word(row)
        if word is None:
            continue
        seen[word] += 1
        state = states.get(word)
        if state is None:
            continue
        remaining, need, rng = state
        if remaining <= 0:
            raise RuntimeError(
                f"{path} 的「{word}」在比例抽样的两遍读取之间变多了；请固定语料后重跑"
            )
        take = rng.randrange(remaining) < need
        state[0] -= 1
        if not take:
            continue
        state[1] -= 1
        pending -= 1
        stats["word_selected"][word] += 1
        _remember_selected(stats, line_no)
        yield line_no, row
    if _fingerprint(path) != snapshot or seen != counts or pending:
        raise RuntimeError(f"{path} 在比例抽样的两遍读取之间发生变化；请固定语料后重跑")


def _checked_records(records, corpus_type: str):
    """统一校验 v3 记录的 kind 与本次语料类型。"""
    expected = st.normalize_corpus_type(corpus_type)
    for line_no, row in records:
        kind_value = row.get("kind")
        if row.get("schema_version") == "3.0" and kind_value:
            actual = st.normalize_corpus_type(kind_value)
            if actual != expected:
                raise ValueError(
                    f"第 {line_no} 行 kind={kind_value!r} 与本次语料类型 {corpus_type!r} 不一致"
                )
        yield line_no, row
