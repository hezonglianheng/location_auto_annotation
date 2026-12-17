# encoding: utf8
"""aligned 模式：把 reference 逐条对回源语料，并按需裁剪目标 verdict。

行号按命名空间分开索引（source_line_no 为权威源行号，input_line_no/line_no
仅在 reference 没有 source_line_no 且允许内容兜底时使用），行号命中后仍做内容、
来源文档与 sentence_id 校验；素材读取、reference 解析和诊断分别由
``limit_sampling`` 与 ``limit_reference`` 提供。
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Iterator

from annotate import spatial_tools as st
from extract.llm_screen import sentence_screening as ss
from utils.corpus.filter_funcs import REFERENCE_LEVELS, VERDICT_FOCUS_ORDER_KEY

from .limit_reference import (
    _ReferenceEntry,
    _build_unmatched_details,
    _describe_reference_entry,
    _load_reference,
    _record_document,
    _reference_entry_matches,
    _reference_identity,
    _reference_mismatches,
    _remember_observation,
)
from .limit_sampling import (
    _explicit_sentence_id,
    _fingerprint,
    _has_usable_focus,
    _parse_row,
    _record_content_hash,
    _record_line_keys,
    _remember_selected,
    _usable_sentence,
)


def _reference_indexes(entries: list[_ReferenceEntry]) -> tuple[dict, dict, dict, dict]:
    """行号按命名空间分开建索引，绝不把源行号和当前文件行号当成同一个整数。

    - source_line_no：源语料（或祖先语料）行号，权威。
    - input_line_no / line_no：当前输入文件行号；只有 reference 没有 source_line_no 时才用。
    """
    by_source_line: dict[int, set[int]] = {}
    by_current_line: dict[int, set[int]] = {}
    by_hash: dict[str, set[int]] = {}
    by_sid: dict[str, set[int]] = {}
    for index, entry in enumerate(entries):
        for value in entry.line_keys.get("source_line_no", ()):
            by_source_line.setdefault(value, set()).add(index)
        # annotate/内容型 reference 的 line_no 是 pairs 文件行号，不是源行号；它只允许
        # 走内容兜底，绝不能拿这个数字去源语料里“按行命中”，否则重复句会被静默误配。
        if not entry.line_keys.get("source_line_no") and not entry.allow_content_fallback:
            for label in ("input_line_no", "line_no"):
                for value in entry.line_keys.get(label, ()):
                    by_current_line.setdefault(value, set()).add(index)
        if entry.content_hash:
            by_hash.setdefault(entry.content_hash, set()).add(index)
        if entry.sentence_id:
            by_sid.setdefault(entry.sentence_id, set()).add(index)
    return by_source_line, by_current_line, by_hash, by_sid


def _iter_aligned_source(
    path: Path, stats: dict, reference_level: str
) -> Iterator[tuple[int, dict, dict]]:
    """aligned 的源语料读法：产出源行及其状态，供对齐和跳过诊断共同使用。

    record 模式仍按 ``is_judgement_eligible`` 决定能否进入匹配，但不再在这里
    静默丢弃不可用行；调用方需要这些行来报告“为什么 reference 找不到”。
    verdict 模式读到记录内部再按 verdict 判断，所以记录级状态只作诊断。
    """
    with open(path, "r", encoding="utf-8") as reader:
        for line_no, line in enumerate(reader, start=1):
            if not line.strip():
                stats["blank"] += 1
                continue
            row = _parse_row(line, line_no, path)
            stats["scanned"] += 1
            usable = _usable_sentence(row)
            status = ss.screening_status(row)
            if reference_level == "record":
                eligible = ss.is_judgement_eligible(row)
                if eligible and not _has_usable_focus(row):
                    stats["skipped_no_word"] += 1
                    eligible = False
                elif not eligible:
                    stats["skipped_ineligible"] += 1
                elif not usable:
                    stats["skipped_bad_record"] += 1
                else:
                    stats["candidates"] += 1
            else:
                eligible = True
                if not usable:
                    stats["skipped_bad_record"] += 1
                else:
                    stats["candidates"] += 1
                    stats["source_candidates"] = stats.get("source_candidates", 0) + 1
            yield line_no, row, {
                "status": status,
                "eligible": eligible,
                "usable": usable,
            }


def _prune_match_tree(nodes, index: int, word: str) -> list[dict]:
    """只保留目标词节点；若目标嵌在子节点里，也保留通向它的祖先。"""
    kept: list[dict] = []
    for node in nodes or ():
        if not isinstance(node, dict):
            continue
        if node.get("index") == index and node.get("word") == word:
            kept.append(copy.deepcopy(node))
            continue
        children = _prune_match_tree(node.get("children") or (), index, word)
        if children:
            copied = copy.deepcopy(node)
            copied["children"] = children
            kept.append(copied)
    return kept


def _prune_grounding_block(block, index: int, word: str) -> None:
    """把 grounding 候选裁到当前目标位置，绝不借用其他位置的三元组。"""
    if not isinstance(block, dict):
        return
    candidates = block.get("candidates")
    if not isinstance(candidates, list):
        return
    kept = [
        copy.deepcopy(candidate)
        for candidate in candidates
        if isinstance(candidate, dict)
        and candidate.get("index") == index
        and candidate.get("word") == word
    ]
    block["candidates"] = kept
    keeps = [candidate.get("keep") for candidate in kept]
    block["valid"] = True if True in keeps else None if None in keeps else False


def _find_source_verdict(row: dict, index: int, word: str) -> dict | None:
    screening = row.get("screening")
    if not isinstance(screening, dict):
        return None
    verdicts = screening.get("verdicts")
    if not isinstance(verdicts, list):
        return None
    for verdict in verdicts:
        if (
            isinstance(verdict, dict)
            and verdict.get("index") == index
            and verdict.get("word") == word
        ):
            return verdict
    return None


def _source_candidate_meta(row: dict, index: int, word: str) -> dict | None:
    """v3 投影里的原始位置元数据；用于区分“位置不存在”和“存在但不可用”。"""
    for item in row.get("_source_candidates") or ():
        if (
            isinstance(item, dict)
            and item.get("token_index") == index
            and item.get("word") == word
        ):
            return item
    return None


class _SkipVerdict(Exception):
    """目标 verdict 不可用：可跳过并记入报告，不视为数据损坏。"""

    def __init__(self, reason: str, *, status: str | None = None, detail: str = ""):
        super().__init__(detail)
        self.reason = reason
        self.status = status
        self.detail = detail


def _prune_v3_to_target(
    row: dict,
    line_no: int,
    entry: _ReferenceEntry,
    reference_path: Path,
    path: Path,
) -> dict:
    """v3：保留原始候选与编号，只标记 reference 选中的目标候选。"""
    from extract import records as record_schema
    from utils.corpus.spatial_records import v3_focus_words

    index, word = entry.target_key  # type: ignore[misc]
    candidates = [item for item in row.get("candidates") or () if isinstance(item, dict)]
    matching = [
        candidate
        for candidate in candidates
        if candidate.get("token_index") == index and candidate.get("word") == word
    ]
    if not matching:
        raise _SkipVerdict(
            "verdict_missing",
            detail=f"找不到目标候选 (token_index={index}, word={word!r})",
        )
    candidate = matching[0]
    eligible_ids = {
        item.get("index") for item in record_schema.eligible_candidates(row)
    }
    if candidate.get("index") not in eligible_ids:
        block = candidate.get("screening") if isinstance(candidate.get("screening"), dict) else {}
        raise _SkipVerdict(
            "verdict_unavailable",
            status=block.get("status"),
            detail=f"目标候选当前不可准入 (candidate_index={candidate.get('index')})",
        )
    # 抽样限制与准入共同决定关注词：被抽样排除的位置不能再被 reference 放回。
    focuses = v3_focus_words(row)
    selected = [
        focus
        for focus in focuses
        if focus.get("candidate_index") == candidate.get("index")
        and focus.get("index") == index
        and focus.get("word") == word
    ]
    if not selected:
        block = candidate.get("screening") if isinstance(candidate.get("screening"), dict) else {}
        raise _SkipVerdict(
            "verdict_unavailable",
            status=block.get("status"),
            detail=f"目标候选不在该记录的抽样限制内 (candidate_index={candidate.get('index')})",
        )
    pruned = copy.deepcopy(row)
    pruned[VERDICT_FOCUS_ORDER_KEY] = candidate["index"]
    return pruned


def _prune_source_to_verdict(
    row: dict,
    line_no: int,
    entry: _ReferenceEntry,
    reference_path: Path,
    path: Path,
) -> dict:
    """生成只含一个 verdict 的源记录副本，供 PairPreparer 精确展开该位置。"""
    from utils.corpus.spatial_records import is_v3_record

    if is_v3_record(row):
        return _prune_v3_to_target(row, line_no, entry, reference_path, path)
    index, word = entry.target_key  # type: ignore[misc]
    screening = row.get("screening")
    if "screening" in row and not isinstance(screening, dict):
        raise _SkipVerdict(
            "screening_invalid",
            status=ss.screening_status(row),
            detail="源记录 screening 块不是对象",
        )
    verdict = _find_source_verdict(row, index, word)
    if verdict is None:
        meta = _source_candidate_meta(row, index, word)
        if meta is not None:
            raise _SkipVerdict(
                "verdict_unavailable",
                status=meta.get("screening_status"),
                detail=(
                    f"目标位置存在但当前不可用 status={meta.get('screening_status')} "
                    f"(role={meta.get('role_status')}, lexeme={meta.get('lexeme_status')})"
                ),
            )
        raise _SkipVerdict(
            "verdict_missing",
            detail=f"找不到目标 verdict (index={index}, word={word!r})",
        )
    status = ss.verdict_status(verdict)
    if status not in ("true", "no_llm"):
        raise _SkipVerdict(
            "verdict_unavailable",
            status=status,
            detail=f"目标 verdict status={status}",
        )

    pruned = copy.deepcopy(row)
    pruned.pop("sampled_words", None)
    pruned.pop("sampled_word", None)
    pruned["match_tree"] = _prune_match_tree(row.get("match_tree") or (), index, word)
    if not pruned["match_tree"]:
        raise ValueError(
            f"reference {reference_path} 的{_describe_reference_entry(entry)}"
            f"在源语料 {path} 第 {line_no} 行的 match_tree 里找不到目标节点 "
            f"(index={index}, word={word!r})"
        )

    screening = pruned.get("screening")
    if not isinstance(screening, dict):
        raise ValueError(
            f"reference {reference_path} 的{_describe_reference_entry(entry)}"
            f"对应源记录没有 screening 块，无法裁剪 verdict"
        )
    screening["verdicts"] = [copy.deepcopy(verdict)]
    screening["status"] = status
    screening["extractable"] = (
        True if status == "true" else False if status == "false" else None
    )
    # 单 verdict 的 source 不能继承整句聚合的 mixed/error。
    screening["source"] = verdict.get("source") or "screening"

    for block_key in ("localization_grounding", "direction_grounding"):
        _prune_grounding_block(pruned.get(block_key), index, word)

    source_line_no = st.record_line_no(row)
    pruned["source_line_no"] = source_line_no if source_line_no is not None else line_no

    # 原始序号要按“不受抽样字段限制”的完整关注词序列算：裁剪副本已经去掉
    # sampled_words/sampled_word，reference 明确选中的位置不应再被旧抽样集合挡住。
    full_row = {
        key: value
        for key, value in row.items()
        if key not in ("sampled_words", "sampled_word")
    }
    full_focuses = st.pick_focus_words(full_row)
    original_orders = [
        focus.get("candidate_index", position)
        for position, focus in enumerate(full_focuses, start=1)
        if focus.get("index") == index and focus.get("word") == word
    ]
    if not original_orders:
        raise ValueError(
            f"reference {reference_path} 的{_describe_reference_entry(entry)}"
            f"在源语料 {path} 第 {line_no} 行的完整关注词序列里找不到目标 "
            f"(index={index}, word={word!r})"
        )
    pruned[VERDICT_FOCUS_ORDER_KEY] = original_orders[0]

    focuses = st.pick_focus_words(pruned)
    if (
        len(focuses) != 1
        or focuses[0].get("index") != index
        or focuses[0].get("word") != word
    ):
        raise ValueError(
            f"reference {reference_path} 的{_describe_reference_entry(entry)}"
            f"裁剪后关注词不是唯一目标 (index={index}, word={word!r})；"
            "请检查 match_tree 与 sampled_words/词表"
        )
    return pruned


def _iter_aligned(
    path: Path,
    reference_path: Path,
    limit: int | None,
    stats: dict,
    reference_level: str = "record",
) -> Iterator[tuple[int, dict]]:
    if reference_level not in REFERENCE_LEVELS:
        raise ValueError(f"reference_level 必须是 {REFERENCE_LEVELS} 之一，收到 {reference_level!r}")
    verdict_level = reference_level == "verdict"
    entries, reference_stats = _load_reference(reference_path, reference_level)
    stats["reference_file"] = str(reference_path)
    stats["reference_level"] = reference_level
    stats["reference_rows"] = reference_stats["rows"]
    stats["reference_blank"] = reference_stats["blank"]
    stats["reference_duplicates"] = reference_stats["duplicates"]
    stats["reference_skipped_unusable"] = reference_stats["skipped_unusable"]
    reference_record_keys = {
        key
        for entry in entries
        if (key := _reference_identity(entry)) is not None
    }
    stats["reference_records"] = len(reference_record_keys)
    stats["matched_reference_records"] = 0
    stats["unmatched_reference_records"] = len(reference_record_keys)
    stats["matched_source_records"] = 0
    stats["content_matches"] = 0
    stats["line_collisions"] = 0
    stats["limit_excluded"] = 0
    stats["key_counts"] = {}
    if verdict_level:
        stats["reference_verdicts"] = len(entries)
        stats["matched_reference_verdicts"] = 0
        stats["unmatched_reference_verdicts"] = len(entries)
        stats["expanded_records"] = 0
        stats["duplicate_matched_verdicts"] = 0

    by_source_line, by_current_line, by_hash, by_sid = _reference_indexes(entries)
    snapshot = _fingerprint(path)
    selected = 0
    matched_record_keys: set[tuple] = set()
    matched_verdict_keys: set[tuple[int, tuple[int, str]]] = set()
    observations: dict[int, dict[str, dict]] = {}
    skips: dict[int, dict] = {}

    for line_no, row, source_info in _iter_aligned_source(path, stats, reference_level):
        source_lines = _record_line_keys(row)
        source_hash = _record_content_hash(row)
        source_document = _record_document(row)
        source_sid = _explicit_sentence_id(row)

        source_namespace = set(source_lines.get("source_line_no", ()))
        if not source_namespace:
            # 源语料本身没有 source_line_no 时，物理行号就是它的源行号。
            source_namespace = {line_no}
        current_namespace = {line_no}
        for label in ("input_line_no", "line_no"):
            current_namespace.update(source_lines.get(label, ()))

        source_hits: set[int] = set()
        for value in source_namespace:
            source_hits.update(by_source_line.get(value, set()))
        current_hits: set[int] = set()
        for value in current_namespace:
            current_hits.update(by_current_line.get(value, set()))
        sid_hits = by_sid.get(source_sid, set()) if source_sid else set()
        hash_hits = by_hash.get(source_hash, set()) if source_hash else set()

        # 先记录所有命中，再决定能否进入匹配：被状态过滤掉的行也要能解释“为什么没对齐”。
        for index in source_hits | current_hits | sid_hits:
            _remember_observation(
                observations, index,
                kind="line",
                line_no=line_no,
                source_hash=source_hash,
                source_document=source_document,
                source_sid=source_sid,
                status=source_info["status"],
                eligible=source_info["eligible"],
                usable=source_info["usable"],
                mismatches=_reference_mismatches(
                    entries[index], source_hash, source_document, source_sid
                ),
            )
        for index in hash_hits:
            _remember_observation(
                observations, index,
                kind="content",
                line_no=line_no,
                source_hash=source_hash,
                source_document=source_document,
                source_sid=source_sid,
                status=source_info["status"],
                eligible=source_info["eligible"],
                usable=source_info["usable"],
                mismatches=_reference_mismatches(
                    entries[index], source_hash, source_document, source_sid
                ),
            )

        if not source_info["eligible"] or not source_info["usable"]:
            continue

        matched: list[int] = []
        matched_by: str | None = None
        source_good: list[int] = []
        current_good: list[int] = []
        for index in source_hits:
            entry = entries[index]
            if _reference_entry_matches(entry, source_hash, source_document, source_sid):
                source_good.append(index)
            else:
                stats["line_collisions"] += 1
        for index in current_hits | sid_hits:
            entry = entries[index]
            if _reference_entry_matches(entry, source_hash, source_document, source_sid):
                current_good.append(index)
            else:
                stats["line_collisions"] += 1

        if source_good and current_good and set(source_good) != set(current_good):
            examples = "；".join(
                _describe_reference_entry(entries[index]) for index in sorted(set(source_good) | set(current_good))[:5]
            )
            raise ValueError(
                f"源语料 {path} 第 {line_no} 行被 reference 的源行号与当前文件行号指向不同记录：{examples}"
            )
        if source_good:
            matched = source_good
            matched_by = "source_line"
        elif current_good:
            matched = current_good
            matched_by = "sentence_id" if any(index in sid_hits for index in current_good) else "line"

        # 内容兜底只用于 reference 自己标了“当前文件行号”或本来就没有行号的记录；
        # 有 source_line_no 的权威记录行号对不上就不做内容兜底。
        # verdict 模式下，同一句可能一部分 verdict 走行号、另一部分只能走内容；
        # 此时不能在已有行号命中后跳过内容兜底，否则合法的内容型 verdict 会被漏配。
        content_matched: set[int] = set()
        if source_hash and (not matched or verdict_level):
            before = len(matched)
            for index in by_hash.get(source_hash, set()):
                if index in matched:
                    continue
                entry = entries[index]
                if not entry.allow_content_fallback:
                    continue
                # 先按内容/来源/ID 校验，再判断是否已经匹配：同文但来源不同的记录
                # 不能因为遍历顺序不同被误报成“多条同文记录”歧义。
                if not _reference_entry_matches(entry, source_hash, source_document, source_sid):
                    continue
                if entry.matched and not verdict_level:
                    if entry.matched_by == "content":
                        raise ValueError(
                            f"reference {reference_path} 的{_describe_reference_entry(entry)}"
                            f"只能靠句子内容对齐，但源语料 {path} 里有多条同文记录；无法逐条对应"
                        )
                    continue
                matched.append(index)
                content_matched.add(index)
            if len(matched) > before:
                stats["content_matches"] += 1
                if matched_by is None:
                    matched_by = "content"

        if not matched:
            continue

        matched = list(dict.fromkeys(matched))
        if verdict_level:
            matched.sort(
                key=lambda index: (
                    entries[index].target_index if entries[index].target_index is not None else -1,
                    entries[index].target_word or "",
                    entries[index].row_no,
                )
            )
        matched_entries = [entries[index] for index in matched]
        if not verdict_level and len(matched_entries) > 1:
            examples = "；".join(_describe_reference_entry(entry) for entry in matched_entries[:5])
            raise ValueError(
                f"源语料 {path} 第 {line_no} 行同时对上多条 reference 记录，无法逐条一一对应：{examples}"
            )

        if verdict_level:
            missing_targets = [entry for entry in matched_entries if entry.target_key is None]
            if missing_targets:
                examples = "；".join(_describe_reference_entry(entry) for entry in missing_targets[:5])
                raise ValueError(
                    f"reference {reference_path} 在 verdict 模式下有条目没有目标词位置：{examples}"
                )
            # 同一目标可能同时以“带行号”和“仅句子内容”两种身份出现；它们指向
            # 同一个源 verdict，只能展开一次，否则 candidate_key/id 会重复。
            groups: dict[tuple[int, str], list[int]] = {}
            for index in matched:
                groups.setdefault(entries[index].target_key, []).append(index)
            ordered_groups: list[tuple[tuple[int, str], list[int], int]] = []
            for target_key, indices in groups.items():
                indices.sort(
                    key=lambda index: (
                        index in content_matched,
                        entries[index].row_no,
                    )
                )
                ordered_groups.append((target_key, indices, indices[0]))
            ordered_groups.sort(
                key=lambda item: (
                    entries[item[2]].target_index if entries[item[2]].target_index is not None else -1,
                    entries[item[2]].target_word or "",
                    entries[item[2]].row_no,
                )
            )

            any_success = False
            for target_key, group_indices, primary_index in ordered_groups:
                primary = entries[primary_index]
                try:
                    output_row = _prune_source_to_verdict(
                        row, line_no, primary, reference_path, path
                    )
                except _SkipVerdict as exc:
                    extra = f" (index={primary.target_index}, word={primary.target_word!r})"
                    current_observation = {
                        "kind": "line",
                        "line_no": line_no,
                        "source_hash": source_hash,
                        "source_document": source_document,
                        "source_sid": source_sid,
                        "status": source_info["status"],
                        "eligible": source_info["eligible"],
                        "usable": source_info["usable"],
                        "mismatches": _reference_mismatches(
                            primary, source_hash, source_document, source_sid
                        ),
                    }
                    for index in group_indices:
                        skips[index] = {
                            "reason": exc.reason,
                            "status": exc.status,
                            "status_scope": "record" if exc.reason == "screening_invalid" else "verdict",
                            "observation": current_observation,
                            "extra": extra,
                        }
                    continue

                any_success = True
                for index in group_indices:
                    entry = entries[index]
                    if entry.match_count:
                        raise ValueError(
                            f"reference {reference_path} 的{_describe_reference_entry(entry)}"
                            f"对到了多条可用源记录（又遇到 {path} 第 {line_no} 行）；"
                            "请给 reference 补上唯一行号，或确认源语料是否有重复行号"
                        )
                    entry.match_count += 1
                    if not entry.matched:
                        reason = "content" if index in content_matched else (matched_by or "content")
                        entry.matched = True
                        entry.matched_by = reason
                        record_key = _reference_identity(entry)
                        if record_key is not None:
                            matched_record_keys.add(record_key)
                        stats["key_counts"][reason] = stats["key_counts"].get(reason, 0) + 1
                matched_verdict_keys.add((line_no, target_key))
                stats["duplicate_matched_verdicts"] += len(group_indices) - 1
                if limit is not None and selected >= limit:
                    stats["limit_excluded"] += 1
                    continue
                selected += 1
                _remember_selected(stats, line_no)
                stats["expanded_records"] += 1
                yield line_no, output_row

            if any_success:
                stats["matched_source_records"] += 1
            continue

        for index, entry in zip(matched, matched_entries, strict=False):
            if entry.match_count:
                raise ValueError(
                    f"reference {reference_path} 的{_describe_reference_entry(entry)}"
                    f"对到了多条源记录（又遇到 {path} 第 {line_no} 行）；"
                    "请给 reference 补上唯一行号，或确认源语料是否有重复行号"
                )
            entry.match_count += 1
            if not entry.matched:
                reason = "content" if index in content_matched else (matched_by or "content")
                entry.matched = True
                entry.matched_by = reason
                record_key = _reference_identity(entry)
                if record_key is not None:
                    matched_record_keys.add(record_key)
                stats["key_counts"][reason] = stats["key_counts"].get(reason, 0) + 1

        stats["matched_source_records"] += 1
        for _entry in matched_entries:
            if limit is not None and selected >= limit:
                stats["limit_excluded"] += 1
                continue
            selected += 1
            _remember_selected(stats, line_no)
            yield line_no, row

    if _fingerprint(path) != snapshot:
        raise RuntimeError(f"{path} 在按 reference 对齐的读取过程中发生变化；请固定语料后重跑")

    stats["matched_reference_records"] = len(matched_record_keys)
    if verdict_level:
        stats["matched_reference_verdicts"] = len(matched_verdict_keys)
        stats["available"] = stats["matched_reference_verdicts"]
        stats["candidates"] = stats["matched_reference_verdicts"]
        stats["expanded_records"] = selected
    else:
        stats["available"] = stats["matched_source_records"]
        stats["candidates"] = stats["matched_source_records"]

    unmatched_indices = [
        index for index, entry in enumerate(entries) if not entry.matched
    ]
    unmatched_record_keys = reference_record_keys - matched_record_keys
    stats["unmatched_reference_records"] = len(unmatched_record_keys)
    if verdict_level:
        stats["unmatched_reference_verdicts"] = len(unmatched_indices)
    details, reason_counts, status_counts = _build_unmatched_details(
        entries, unmatched_indices, observations, skips
    )
    stats["unmatched_details"] = details
    stats["unmatched_reason_counts"] = reason_counts
    stats["unmatched_status_counts"] = status_counts
