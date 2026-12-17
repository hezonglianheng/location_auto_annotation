# encoding: utf8
"""aligned reference 记录的读取、身份去重、目标词解析与跳过诊断。

reference 可以是 word_sampler 产物、replace 句对、annotate 结果或同源子集；
本模块只负责把 reference 读成规范化条目并解释“为什么某条没有对回源记录”，
真正的源语料对齐与 verdict 裁剪在 ``limit_aligned`` 中完成。
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from annotate import spatial_tools as st
from utils.corpus.filter_funcs import (
    REFERENCE_LEVELS,
    explicit_sentence_id,
    record_content_hash,
    record_line_keys,
)

# 与 filter_funcs 保持同名的旧调用名，供内部及外部脚本兼容使用。
_record_line_keys = record_line_keys
_record_content_hash = record_content_hash
_explicit_sentence_id = explicit_sentence_id


@dataclass
class _ReferenceEntry:
    """一条 reference 记录（已按身份去重）以及与源记录对齐所需的信息。"""

    line_keys: dict[str, set[int]]
    content_hash: str | None
    document: str | None
    sentence_id: str | None
    row_no: int
    allow_content_fallback: bool = False
    matched: bool = False
    match_count: int = 0
    matched_by: str | None = None
    target_index: int | None = None
    target_word: str | None = None

    @property
    def target_key(self) -> tuple[int, str] | None:
        if self.target_index is None or not self.target_word:
            return None
        return (self.target_index, self.target_word)


def _record_document(record: dict) -> str | None:
    """来源文档：先看 source 块，再看顶层；与 spatial_tools.source_document_id 同源。"""
    source = record.get("source")
    if isinstance(source, dict):
        document = st.source_document_id(source)
        if document:
            return document
    return st.source_document_id(record)


def _looks_like_current_file_reference(record: dict) -> bool:
    """这条 reference 的行号是否可能指向“当前 pairs 文件”而不是源语料。

    annotate 结果（含 voting 派生）顶层 sentence 常为空，原句在 pair.a.slice；它的
    line_no/input_line_no 是 pairs 文件行号。word_sampler 产物没有 pair/sentence_id，
    顶层 sentence 非空，它的 line_no 就是源语料行号。两类记录都只有 line_no 时，
    必须靠这个形状区分，否则 annotate 记录会被误当成源行号。
    """
    if "pair_schema_version" in record:
        # 旧版 replace 句对可能没有 source_line_no；此时 line_no 仍是源语料行号，
        # 不能把整份句对文件当成 annotate 的“当前文件行号”而放弃按行匹配。
        return False
    if isinstance(record.get("pair"), dict):
        return True
    if _explicit_sentence_id(record):
        return True
    from utils.corpus.spatial_records import is_v3_record

    if is_v3_record(record):
        tokens = record.get("tokens")
        return not (isinstance(tokens, list) and tokens)
    tokens = record.get("sentence")
    return not (isinstance(tokens, list) and tokens)


def _parse_reference_row(line: str, row_no: int, path: Path) -> dict:
    try:
        row = json.loads(line)
    except json.JSONDecodeError as exc:
        raise ValueError(f"reference {path} 第 {row_no} 行不是合法 JSON：{exc}") from exc
    if not isinstance(row, dict):
        raise ValueError(f"reference {path} 第 {row_no} 行不是 JSON 对象")
    from utils.corpus.spatial_records import is_v3_record

    if is_v3_record(row):
        from extract import records as record_schema

        record_schema.validate_record(row)
    return row


def _reference_identity(entry: _ReferenceEntry, *, verdict_level: bool = False) -> tuple | None:
    """去重身份：显式 sentence_id 最稳，其次行号集合+内容，最后仅内容。

    verdict 级在记录身份后再加目标词 (index, word)：同一句的不同目标位置必须
    保留成不同选择项；同一目标位置的重复 pair 行仍会合并。
    """
    if entry.sentence_id:
        base: tuple | None = ("sentence_id", entry.sentence_id)
    else:
        line_pairs = frozenset(
            (label, value) for label, values in entry.line_keys.items() for value in values
        )
        if line_pairs:
            base = ("lines", entry.document, entry.content_hash, line_pairs)
        elif entry.content_hash:
            base = ("content", entry.document, entry.content_hash)
        else:
            base = None
    if not verdict_level:
        return base
    if base is None or entry.target_key is None:
        return None
    return ("verdict", base, entry.target_index, entry.target_word)


def _reference_mismatches(
    entry: _ReferenceEntry, source_hash: str | None, source_document: str | None, source_sid: str | None
) -> list[str]:
    """reference 与某条源记录在内容/来源/ID 上的差异，用于对齐和跳过诊断。"""
    mismatches: list[str] = []
    if entry.content_hash and entry.content_hash != source_hash:
        mismatches.append("content_hash")
    if entry.document and entry.document != source_document:
        mismatches.append("document")
    if entry.sentence_id and source_sid and entry.sentence_id != source_sid:
        mismatches.append("sentence_id")
    return mismatches


def _reference_entry_matches(
    entry: _ReferenceEntry, source_hash: str | None, source_document: str | None, source_sid: str | None
) -> bool:
    """行号命中后还要过内容/来源/ID 校验；有内容的记录不能用同号不同句冒充。"""
    return not _reference_mismatches(entry, source_hash, source_document, source_sid)


def _describe_reference_entry(entry: _ReferenceEntry) -> str:
    parts = []
    for label, values in sorted(entry.line_keys.items()):
        parts.append(f"{label}={sorted(values)}")
    if entry.content_hash:
        parts.append(f"hash={entry.content_hash}")
    if entry.sentence_id:
        parts.append(f"sentence_id={entry.sentence_id}")
    if entry.target_key is not None:
        parts.append(f"target={entry.target_index}:{entry.target_word}")
    return f"第 {entry.row_no} 行（{'，'.join(parts) or '无可用键'}）"


_MISMATCH_LABELS = {
    "content_hash": "句子内容",
    "document": "来源文档",
    "sentence_id": "sentence_id",
}


def _observation_priority(observation: dict) -> tuple:
    """同一类观测只留最能解释跳过原因的一条：先无 mismatch，再不可用。"""
    return (
        0 if not observation.get("mismatches") else 1,
        0 if not observation.get("usable") else 1,
        0 if not observation.get("eligible") else 1,
        observation.get("line_no") or 0,
    )


def _remember_observation(
    observations: dict[int, dict[str, dict]],
    index: int,
    *,
    kind: str,
    line_no: int,
    source_hash: str | None,
    source_document: str | None,
    source_sid: str | None,
    status: str,
    eligible: bool,
    usable: bool,
    mismatches: list[str],
) -> None:
    """按“行号/内容 × 是否匹配”保留最多 4 条观测。

    行号观测比内容观测更权威；同一类观测中优先保留没有 mismatch、且状态不可用
    的那条，这样“同文但来源不同”的前一条不会把真正命中的后一条挤掉。
    """
    bucket = observations.setdefault(index, {})
    key = f"{kind}_{'match' if not mismatches else 'mismatch'}"
    observation = {
        "kind": kind,
        "line_no": line_no,
        "source_hash": source_hash,
        "source_document": source_document,
        "source_sid": source_sid,
        "status": status,
        "eligible": eligible,
        "usable": usable,
        "mismatches": list(mismatches),
    }
    existing = bucket.get(key)
    if existing is None or _observation_priority(observation) < _observation_priority(existing):
        bucket[key] = observation


def _describe_line_keys(entry: _ReferenceEntry) -> str:
    return (
        "，".join(
            f"{label}={sorted(values)}" for label, values in sorted(entry.line_keys.items())
        )
        or "无行号"
    )


def _detail_text(
    entry: _ReferenceEntry,
    detail: dict,
    observation: dict | None,
    extra: str = "",
) -> str:
    base = _describe_reference_entry(entry)
    reason = detail["reason"]
    status = detail.get("status")
    source_line = detail.get("source_line_no")
    if reason == "source_line_missing":
        tail = ""
        if observation is not None:
            labels = "、".join(
                _MISMATCH_LABELS.get(item, item) for item in observation.get("mismatches", [])
            )
            detail_text = f"；内容在源语料第 {source_line} 行存在"
            if labels:
                detail_text += f"，但{labels}不匹配"
            if status:
                detail_text += f"（status={status}）"
            tail = detail_text + "；reference 有权威行号，不做内容兜底"
        return f"{base}：源语料中找不到对应的行号 {_describe_line_keys(entry)}{tail}"
    if reason == "line_collision":
        labels = "、".join(
            _MISMATCH_LABELS.get(item, item) for item in detail.get("mismatches", [])
        ) or "内容"
        state = f"；源记录 status={status}" if status else ""
        return (
            f"{base}：行号命中源语料第 {source_line} 行，但{labels}不匹配"
            f"（源 hash={detail.get('source_content_hash')}，"
            f"reference hash={entry.content_hash}）{state}"
        )
    if reason == "record_unavailable":
        hit = "身份匹配" if entry.line_keys else "内容命中"
        return (
            f"{base}：源语料第 {source_line} 行{hit}，"
            f"但源记录 status={status}，不进入 replace"
        )
    if reason == "source_record_invalid":
        return f"{base}：源语料第 {source_line} 行句子形状不可用"
    if reason == "content_missing":
        return f"{base}：源语料中没有匹配的句子内容"
    if reason == "content_mismatch":
        labels = "、".join(
            _MISMATCH_LABELS.get(item, item) for item in detail.get("mismatches", [])
        ) or "内容"
        return f"{base}：句子内容命中源语料第 {source_line} 行，但{labels}不匹配"
    if reason == "content_unmatched":
        return f"{base}：句子内容命中源语料第 {source_line} 行，但无法唯一对齐"
    if reason == "verdict_missing":
        return f"{base}：源语料第 {source_line} 行找不到目标 verdict{extra}"
    if reason == "verdict_unavailable":
        return f"{base}：源语料第 {source_line} 行目标 verdict status={status}，不进入 replace"
    if reason == "screening_invalid":
        return f"{base}：源语料第 {source_line} 行 screening 块不是对象，无法读取目标 verdict"
    return f"{base}：{extra or reason}"


def _detail_from_entry(
    entry: _ReferenceEntry,
    *,
    reason: str,
    status: str | None,
    status_scope: str | None,
    observation: dict | None,
    extra: str = "",
) -> dict:
    detail = {
        "reference_row_no": entry.row_no,
        "line_keys": {
            label: sorted(values) for label, values in sorted(entry.line_keys.items())
        },
        "content_hash": entry.content_hash,
        "document": entry.document,
        "sentence_id": entry.sentence_id,
        "target_index": entry.target_index,
        "target_word": entry.target_word,
        "reason": reason,
        "status": status,
        "status_scope": status_scope,
        "source_line_no": observation.get("line_no") if observation else None,
        "source_content_hash": observation.get("source_hash") if observation else None,
        "source_document": observation.get("source_document") if observation else None,
        "mismatches": list(observation.get("mismatches", [])) if observation else [],
    }
    detail["text"] = _detail_text(entry, detail, observation, extra)
    return detail


def _classify_unmatched(
    entry: _ReferenceEntry,
    observations: dict[str, dict],
    skip_info: dict | None,
) -> tuple[str, str | None, str | None, dict | None, str]:
    """把未对齐项归到可报告的原因；优先使用 verdict 跳过信息。"""
    if skip_info is not None:
        return (
            skip_info["reason"],
            skip_info.get("status"),
            skip_info.get("status_scope"),
            skip_info.get("observation"),
            skip_info.get("extra", ""),
        )

    line_match = observations.get("line_match")
    line_mismatch = observations.get("line_mismatch")
    content_match = observations.get("content_match")
    content_mismatch = observations.get("content_mismatch")

    if entry.line_keys:
        if line_match is not None:
            if not line_match.get("usable"):
                return "source_record_invalid", line_match.get("status"), "record", line_match, ""
            if not line_match.get("eligible"):
                return "record_unavailable", line_match.get("status"), "record", line_match, ""
            # annotate 的 line_no 可能只是 pairs 文件行号；此时内容兜底才是真正的
            # 匹配依据，行号观测可用但没进入 matched 时优先看内容观测。
            if entry.allow_content_fallback and content_match is not None:
                if not content_match.get("usable"):
                    return "source_record_invalid", content_match.get("status"), "record", content_match, ""
                if not content_match.get("eligible"):
                    return "record_unavailable", content_match.get("status"), "record", content_match, ""
                return "content_unmatched", content_match.get("status"), "record", content_match, ""
            # 身份已经匹配且可用却没进入 matched，说明是结构/歧义问题；
            # 这类问题在扫描过程中会直接报错，正常不会走到这里。
            return "line_collision", line_match.get("status"), "record", line_match, ""
        if line_mismatch is not None:
            if entry.allow_content_fallback and content_match is not None:
                if not content_match.get("usable"):
                    return "source_record_invalid", content_match.get("status"), "record", content_match, ""
                if not content_match.get("eligible"):
                    return "record_unavailable", content_match.get("status"), "record", content_match, ""
                return "content_unmatched", content_match.get("status"), "record", content_match, ""
            return "line_collision", line_mismatch.get("status"), "record", line_mismatch, ""
        # 有权威行号但行号没出现；内容即使存在也不做兜底，但把内容命中状态一并报告。
        observation = content_match or content_mismatch
        status = content_match.get("status") if content_match is not None else None
        scope = "record" if status else None
        return "source_line_missing", status, scope, observation, ""

    if content_match is not None:
        if not content_match.get("usable"):
            return "source_record_invalid", content_match.get("status"), "record", content_match, ""
        if not content_match.get("eligible"):
            return "record_unavailable", content_match.get("status"), "record", content_match, ""
        return "content_unmatched", content_match.get("status"), "record", content_match, ""
    if content_mismatch is not None:
        return "content_mismatch", content_mismatch.get("status"), "record", content_mismatch, ""
    return "content_missing", None, None, None, ""


def _build_unmatched_details(
    entries: list[_ReferenceEntry],
    unmatched_indices: list[int],
    observations: dict[int, dict[str, dict]],
    skips: dict[int, dict],
) -> tuple[list[dict], dict[str, int], dict[str, int]]:
    details: list[dict] = []
    reasons: Counter = Counter()
    statuses: Counter = Counter()
    for index in sorted(unmatched_indices, key=lambda item: entries[item].row_no):
        entry = entries[index]
        reason, status, status_scope, observation, extra = _classify_unmatched(
            entry, observations.get(index, {}), skips.get(index)
        )
        detail = _detail_from_entry(
            entry,
            reason=reason,
            status=status,
            status_scope=status_scope,
            observation=observation,
            extra=extra,
        )
        details.append(detail)
        reasons[reason] += 1
        if status:
            statuses[f"{status_scope}:{status}"] += 1
    return details, dict(sorted(reasons.items())), dict(sorted(statuses.items()))


def _valid_target(index, word) -> bool:
    return (
        isinstance(index, int)
        and not isinstance(index, bool)
        and isinstance(word, str)
        and bool(word)
    )


def _reference_target_keys(
    row: dict, reference_level: str, row_no: int, path: Path
) -> list[tuple[int, str] | None]:
    """reference 行在 verdict 模式下代表哪些目标词位置。

    pair 行优先用 a 侧 ``focus_word``；普通记录则把 ``screening.verdicts[]``
    展开成多项。record 模式始终只有一项 ``None``。
    """
    if reference_level == "record":
        return [None]
    from utils.corpus.spatial_records import is_v3_record, v3_focus_words

    if is_v3_record(row):
        keys: list[tuple[int, str] | None] = []
        for focus in v3_focus_words(row):
            index, word = focus.get("index"), focus.get("word")
            if not _valid_target(index, word):
                raise ValueError(
                    f"reference {path} 第 {row_no} 行 v3 关注词缺少合法的 index/word"
                    f"（index={index!r}, word={word!r}）"
                )
            keys.append((index, word))
        return list(dict.fromkeys(keys))
    pair_like = (
        "focus_word" in row
        or "pair_schema_version" in row
        or isinstance(row.get("pair"), dict)
    )
    if pair_like:
        focus = row.get("focus_word")
        if isinstance(focus, dict):
            index, word = focus.get("index"), focus.get("word")
            if _valid_target(index, word):
                return [(index, word)]
        raise ValueError(
            f"reference {path} 第 {row_no} 行是 pair/含 focus_word 的 reference，"
            "但缺少合法的 focus_word.index/word；verdict 模式不能改用整句 verdict 展开"
        )
    screening = row.get("screening")
    if "screening" in row and not isinstance(screening, dict):
        raise ValueError(
            f"reference {path} 第 {row_no} 行 screening 块不是对象；"
            "verdict 模式无法读取目标词位置"
        )
    verdicts = screening.get("verdicts") if isinstance(screening, dict) else None
    keys: list[tuple[int, str] | None] = []
    if isinstance(verdicts, list):
        for position, verdict in enumerate(verdicts):
            if not isinstance(verdict, dict):
                raise ValueError(
                    f"reference {path} 第 {row_no} 行 screening.verdicts[{position}] "
                    "不是 JSON 对象；verdict 模式无法确定目标词位置"
                )
            index, word = verdict.get("index"), verdict.get("word")
            if not _valid_target(index, word):
                raise ValueError(
                    f"reference {path} 第 {row_no} 行 screening.verdicts[{position}] "
                    f"缺少合法的 index/word（index={index!r}, word={word!r}）"
                )
            keys.append((index, word))
    if keys:
        # 同一行里重复的 verdict 目标只算一次；真正相同的重复行交给下方按身份去重。
        return list(dict.fromkeys(keys))
    target = row.get("target")
    if isinstance(target, dict):
        index, word = target.get("index"), target.get("word")
        if _valid_target(index, word):
            return [(index, word)]
    if isinstance(row.get("_source_candidates"), list):
        # v3 投影里可能只剩不可用位置：这里返回空表，由调用方按“参考行不可用”跳过，
        # 不能因整句全失败而中止整次对齐。
        return []
    raise ValueError(
        f"reference {path} 第 {row_no} 行在 verdict 模式下没有可用的目标词 index/word；"
        "需要 focus_word、screening.verdicts[] 或 target 中至少一项"
    )


def _load_reference(
    path: Path, reference_level: str = "record"
) -> tuple[list[_ReferenceEntry], dict]:
    """读 reference，按身份去重；行号/内容/ID 都没有的记录直接报错。"""
    if reference_level not in REFERENCE_LEVELS:
        raise ValueError(f"reference_level 必须是 {REFERENCE_LEVELS} 之一，收到 {reference_level!r}")
    verdict_level = reference_level == "verdict"
    entries: list[_ReferenceEntry] = []
    identities: dict[tuple, int] = {}
    stats = {"rows": 0, "blank": 0, "duplicates": 0, "targets": 0, "skipped_unusable": 0}
    with open(path, "r", encoding="utf-8") as reader:
        for row_no, line in enumerate(reader, start=1):
            if not line.strip():
                stats["blank"] += 1
                continue
            row = _parse_reference_row(line, row_no, path)
            stats["rows"] += 1
            from utils.corpus.spatial_records import is_v3_record

            if is_v3_record(row):
                from utils.corpus.spatial_records import v3_focus_words

                if not v3_focus_words(row):
                    stats["skipped_unusable"] += 1
                    continue
            elif "_source_candidates" in row:
                status = (row.get("screening") or {}).get("status")
                if status not in {"true", "no_llm"}:
                    stats["skipped_unusable"] += 1
                    continue
            line_keys = _record_line_keys(row)
            content_hash = _record_content_hash(row)
            document = _record_document(row)
            sentence_id = _explicit_sentence_id(row)
            allow_content_fallback = (
                not line_keys
                or (
                    not line_keys.get("source_line_no")
                    and _looks_like_current_file_reference(row)
                )
            )
            for target in _reference_target_keys(row, reference_level, row_no, path):
                stats["targets"] += 1
                target_index, target_word = (None, None) if target is None else target
                entry = _ReferenceEntry(
                    line_keys=dict(line_keys),
                    content_hash=content_hash,
                    document=document,
                    sentence_id=sentence_id,
                    row_no=row_no,
                    allow_content_fallback=allow_content_fallback,
                    target_index=target_index,
                    target_word=target_word,
                )
                identity = _reference_identity(entry, verdict_level=verdict_level)
                if identity is None:
                    suffix = (
                        f"的目标词 {target_index}:{target_word} 没有可用于对齐的行号、句子内容或 sentence_id"
                        if verdict_level
                        else "没有任何可用于对齐的行号、句子内容或 sentence_id"
                    )
                    raise ValueError(
                        f"reference {path} 第 {row_no} 行{suffix}；"
                        "无法确定它对应源语料的哪一条记录"
                    )
                if identity in identities:
                    existing = entries[identities[identity]]
                    if existing.content_hash and entry.content_hash and existing.content_hash != entry.content_hash:
                        raise ValueError(
                            f"reference {path} 第 {row_no} 行与第 {existing.row_no} 行身份相同但句子不同；"
                            "请检查 reference 是否混入了不同来源的记录"
                        )
                    for label, values in entry.line_keys.items():
                        existing.line_keys.setdefault(label, set()).update(values)
                    if existing.content_hash is None:
                        existing.content_hash = entry.content_hash
                    if existing.document is None:
                        existing.document = entry.document
                    existing.allow_content_fallback = (
                        (existing.allow_content_fallback or entry.allow_content_fallback)
                        and not existing.line_keys.get("source_line_no")
                    )
                    stats["duplicates"] += 1
                    continue
                identities[identity] = len(entries)
                entries.append(entry)
    if not entries:
        if stats["rows"] == 0:
            if stats["blank"]:
                raise ValueError(
                    f"reference {path} 只有空行（{stats['blank']} 行），没有记录，"
                    "无法做平行对齐"
                )
            raise ValueError(f"reference {path} 是空文件，无法做平行对齐")
        raise ValueError(
            f"reference {path} 的 {stats['rows']} 条记录全部不可用"
            f"（skipped_unusable={stats['skipped_unusable']}）；"
            "只有筛选状态为 true/no_llm 的记录能参与对齐，"
            "请先补判这些记录或换用包含可用记录的 reference"
        )
    return entries, stats
