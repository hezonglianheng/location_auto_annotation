# encoding: utf8
"""replace 阶段的输入限额抽样：顺序 / 随机 / 按关注词比例。

X 的口径是**送入 PairPreparer 之前的原句记录数**，不是句子位置、候选项或最终句对数：
replace 仍会把一条原句展开成多个位置、多个替换句，本模块只决定哪些原句进入这一轮。

三种模式（``--limit-mode``）：

1. ``sequential``：按文件顺序取前 X 条可用记录，读够即停，单遍流式读取。
2. ``random``：从全部可用记录中等概率抽取 X 条；首遍只统计条数，次遍用
   Algorithm S（无放回、均匀）按 ``--seed`` 抽取。额外内存 O(1)，与语料大小无关。
3. ``proportional``：按每条记录的**主关注词**（方位词/趋向动词）分层，先统计各词条数，
   再用最大余数法把 min(X, 可分层记录数) 个配额按比例分给各词，次遍在每层内用由
   ``--seed`` 派生的独立随机种子抽取。额外内存只与词种数有关，不随语料大小增长。
   只有取得到本类关注词的记录进入比例池；取不到词的可用记录计入 ``skipped_no_word``，
   不占配额，因此这类记录存在时实际选中可能少于 X（真实语料实测为 0 条）。
   配额描述的是**选中记录按主关注词的分层**；replace 后续仍会展开句内其他合格位置，
   所以最终句对的逐词分布不直接等于这里的配额。
4. ``aligned``：不按 X 随机抽，而是读一份“已筛选文件”（reference），把其中每条记录
   按行号/内容对回同一份源语料，选出对应的源记录。``--limit`` 可省略（表示全部），
   给了则只取源文件顺序中的前 X 条匹配记录。reference 在源语料里找不到、源行状态不可用
   （false/error/limit 等）或目标 verdict 缺失/不可用时，会跳过并在消费完时汇总到
   ``unmatched_details``；真正的歧义（一条 reference 对到多条可用源记录、内容兜底多条
   可用同文记录、一条源记录对多条不同 reference 等）仍报错。
   reference 可以是 word_sampler 产物、replace 句对、annotate 结果或同源子集；行号字段
   （source_line_no / input_line_no / line_no，含 source 块）和句子内容都会参与校验。

“可用记录”沿用 replace 的口径：非空行、合法 JSON 对象、不是句对、``sentence`` 为非空
字符串列表，且 ``sentence_screening.screening_status`` 为 ``true``/``no_llm``（即
``is_judgement_eligible``）。不可判定或坏记录不占 X，但会计入统计，避免静默吞掉。

内存：三种模式都不把语料读入内存；random/proportional 需要重复读一遍文件（第一遍
只计数），用 I/O 换内存。语料再大也只是逐行处理 + 与词种数/批次大小相关的少量对象。

复现：random 的随机序列只由 ``seed`` 与文件行序决定；proportional 的每个词用
``Random(f"{seed}:proportional:{word}")``，与词的遍历顺序和其他词的规模无关。
"""

from __future__ import annotations

from pathlib import Path

from annotate import spatial_tools as st
from utils.corpus.corpus_metadata import normalize_corpus_type
from utils.corpus.filter_funcs import (
    DEFAULT_MODE,
    DEFAULT_SEED,
    REFERENCE_LEVELS,
    SAMPLE_MODES,
    SELECTION_VERSION as SELECTION_VERSION,
    Selection,
    allocate_quotas as allocate_quotas,
    explicit_sentence_id as explicit_sentence_id,
    fingerprint as fingerprint,
    positive_line as positive_line,
    record_content_hash as record_content_hash,
    record_line_keys as record_line_keys,
    remember_selected as remember_selected,
)

from .limit_aligned import (
    _SkipVerdict as _SkipVerdict,
    _find_source_verdict as _find_source_verdict,
    _iter_aligned as _iter_aligned,
    _iter_aligned_source as _iter_aligned_source,
    _prune_grounding_block as _prune_grounding_block,
    _prune_match_tree as _prune_match_tree,
    _prune_source_to_verdict as _prune_source_to_verdict,
    _prune_v3_to_target as _prune_v3_to_target,
    _reference_indexes as _reference_indexes,
    _source_candidate_meta as _source_candidate_meta,
)
from .limit_reference import (
    _MISMATCH_LABELS as _MISMATCH_LABELS,
    _ReferenceEntry as _ReferenceEntry,
    _build_unmatched_details as _build_unmatched_details,
    _classify_unmatched as _classify_unmatched,
    _describe_line_keys as _describe_line_keys,
    _describe_reference_entry as _describe_reference_entry,
    _detail_from_entry as _detail_from_entry,
    _detail_text as _detail_text,
    _load_reference as _load_reference,
    _looks_like_current_file_reference as _looks_like_current_file_reference,
    _observation_priority as _observation_priority,
    _parse_reference_row as _parse_reference_row,
    _record_document as _record_document,
    _reference_entry_matches as _reference_entry_matches,
    _reference_identity as _reference_identity,
    _reference_mismatches as _reference_mismatches,
    _reference_target_keys as _reference_target_keys,
    _remember_observation as _remember_observation,
    _valid_target as _valid_target,
)
from .limit_sampling import (
    _CANDIDATE_STAT_KEYS as _CANDIDATE_STAT_KEYS,
    _base_stats as _base_stats,
    _checked_records as _checked_records,
    _explicit_sentence_id as _explicit_sentence_id,
    _fingerprint as _fingerprint,
    _has_usable_focus as _has_usable_focus,
    _iter_candidates as _iter_candidates,
    _iter_proportional as _iter_proportional,
    _iter_random as _iter_random,
    _iter_sequential as _iter_sequential,
    _layer_word as _layer_word,
    _parse_row as _parse_row,
    _positive_line as _positive_line,
    _record_content_hash as _record_content_hash,
    _record_line_keys as _record_line_keys,
    _remember_selected as _remember_selected,
    _usable_sentence as _usable_sentence,
)


def select_aligned_records(
    path: str | Path,
    *,
    reference_file: str | Path,
    limit: int | None = None,
    corpus_type: str = st.DEFAULT_CORPUS_TYPE,
    reference_level: str = "record",
) -> Selection:
    """按已筛选文件从源语料中逐条取回对应记录。

    Args:
        path: 未筛选的源语料 JSONL
        reference_file: 已筛选文件 JSONL；支持 word_sampler 产物、replace 句对、annotate 结果或同源子集
        limit: 可选上限；None 表示 reference 能对上的记录全部取出，否则只取源文件顺序中的前 X 条。
            verdict 级表示最多展开多少个 verdict。
        corpus_type: 仅用于统计字段，不参与对齐
        reference_level: ``record``（默认）按整条源记录对齐；``verdict`` 按单个目标词
            verdict 对齐，并把源记录裁剪成只含该目标位置的副本。

    Returns:
        Selection: 按源文件顺序产出匹配记录；找不到或状态不可用的 reference 项会跳过，
        其明细、原因和状态分布写入 ``stats["unmatched_details"]`` 等字段

    Raises:
        ValueError: reference 为空/有坏行/无身份/非法 target，或存在真正的对齐歧义
    """
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0):
        raise ValueError(f"limit 必须是大于 0 的整数或 None，收到 {limit!r}")
    if reference_level not in REFERENCE_LEVELS:
        raise ValueError(f"reference_level 必须是 {REFERENCE_LEVELS} 之一，收到 {reference_level!r}")
    reference = Path(reference_file)
    if not reference.is_file():
        raise FileNotFoundError(f"找不到 reference 文件 {reference}")
    corpus_type = normalize_corpus_type(corpus_type)
    stats = _base_stats(limit=limit, mode="aligned", seed=DEFAULT_SEED, corpus_type=corpus_type)
    records = _iter_aligned(Path(path), reference, limit, stats, reference_level)
    return Selection(records=_checked_records(records, corpus_type), stats=stats)


def select_records(
    path: str | Path,
    *,
    limit: int,
    mode: str = DEFAULT_MODE,
    seed: int = DEFAULT_SEED,
    corpus_type: str = st.DEFAULT_CORPUS_TYPE,
) -> Selection:
    """构造一次限额抽样；返回惰性 Selection，消费 records 后才完成统计。

    Args:
        path: 输入语料 JSONL
        limit: 正整数 X，表示本轮最多送入 replace 的可用原句数
        mode: ``sequential`` / ``random`` / ``proportional``
        seed: random 与 proportional 的随机种子；sequential 忽略但仍记录
        corpus_type: 比例分层用的关注词类别（方位词/趋向动词），已由入口规范化

    Raises:
        ValueError: limit/mode/seed 非法，或语料中出现坏 JSON/句对记录
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValueError(f"limit 必须是大于 0 的整数，收到 {limit!r}")
    if mode not in SAMPLE_MODES:
        raise ValueError(
            f"limit_mode 必须是 {SAMPLE_MODES} 之一，收到 {mode!r}；"
            "aligned 模式请用 select_aligned_records 并传入 reference_file"
        )
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
        raise ValueError(f"seed 必须是大于等于 0 的整数，收到 {seed!r}")

    corpus = Path(path)
    corpus_type = normalize_corpus_type(corpus_type)
    stats = _base_stats(limit=limit, mode=mode, seed=seed, corpus_type=corpus_type)
    if mode == "sequential":
        records = _iter_sequential(corpus, limit, stats)
    elif mode == "random":
        records = _iter_random(corpus, limit, seed, stats)
    else:
        records = _iter_proportional(corpus, limit, seed, corpus_type, stats)
    return Selection(records=_checked_records(records, corpus_type), stats=stats)
