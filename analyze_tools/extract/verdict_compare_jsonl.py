#!/usr/bin/env python3
# encoding: utf8
"""extract JSONL 结果流式读取与 v3 候选/旧 verdict 投影。"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Iterator

if __package__:
    from .candidate_stats import CandidateStatsAccumulator, validate_v3_record

    try:
        from extract.records import extractable_reason, grammar_semantic_value
    except ImportError:  # pragma: no cover - 直接执行脚本时仓库根不在 sys.path
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from extract.records import extractable_reason, grammar_semantic_value
    from .grounding_fields import (
        GroundingFieldError,
        candidate_by_index,
        grounding_block_key,
        is_v3_record,
        iter_candidate_rows,
        record_source_file,
        required_complete as required_complete_value,
        requirements as role_requirements,
        role_words,
        roles_complete as roles_complete_value,
        schema_version,
    )
    from .verdict_status import (
        judgement_eligible,
        record_screening_status,
        strict_verdict_state,
    )
    from .verdict_compare_models import SentenceRecord, VerdictRow
    from .verdict_compare_rows import (
        _cell,
        _make_row,
        _progress,
        assign_keys,
        sentence_text,
    )
else:
    from candidate_stats import CandidateStatsAccumulator, validate_v3_record

    try:
        from extract.records import extractable_reason, grammar_semantic_value
    except ImportError:  # pragma: no cover - 直接执行脚本时仓库根不在 sys.path
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from extract.records import extractable_reason, grammar_semantic_value
    from grounding_fields import (
        GroundingFieldError,
        candidate_by_index,
        grounding_block_key,
        is_v3_record,
        iter_candidate_rows,
        record_source_file,
        required_complete as required_complete_value,
        requirements as role_requirements,
        role_words,
        roles_complete as roles_complete_value,
        schema_version,
    )
    from verdict_status import (
        judgement_eligible,
        record_screening_status,
        strict_verdict_state,
    )
    from verdict_compare_models import SentenceRecord, VerdictRow
    from verdict_compare_rows import (
        _cell,
        _make_row,
        _progress,
        assign_keys,
        sentence_text,
    )

def _jsonl_locative_offset(
    sentence: Any, index: Any, word: Any, source: Path, line_no: int
) -> int:
    """从 JSONL 的 token 列表计算方位词字符偏移，并校验下标/词形。"""
    if isinstance(sentence, list):
        if (
            isinstance(index, bool)
            or not isinstance(index, int)
            or not 0 <= index < len(sentence)
        ):
            raise ValueError(
                f"{source} 第 {line_no} 行 verdict index 非法：{index!r}"
            )
        token = sentence[index]
        if not isinstance(token, str):
            raise ValueError(
                f"{source} 第 {line_no} 行 index={index} 的 token 不是字符串：{token!r}"
            )
        if token != _cell(word):
            raise ValueError(
                f"{source} 第 {line_no} 行 index={index} 的 token={token!r} "
                f"与 verdict.word={_cell(word)!r} 不一致"
            )
        return sum(len(item) for item in sentence[:index] if isinstance(item, str))
    if isinstance(sentence, str):
        text = sentence
        needle = _cell(word)
        positions = []
        start = 0
        while needle:
            found = text.find(needle, start)
            if found < 0:
                break
            positions.append(found)
            start = found + 1
        if len(positions) == 1:
            return positions[0]
        raise ValueError(
            f"{source} 第 {line_no} 行无法从字符串原句确定方位词字符偏移："
            f"word={needle!r} 出现 {len(positions)} 次；请提供 token 列表或字符偏移"
        )
    raise ValueError(
        f"{source} 第 {line_no} 行 sentence 类型非法：{type(sentence).__name__}"
    )


def _jsonl_v3_rows(
    record: dict[str, Any], line_no: int, source: Path
) -> Iterator[VerdictRow]:
    """v3 记录：逐 candidate 产出（全部候选），偏移直接取 ``span[0]``。"""
    try:
        items = list(
            iter_candidate_rows(record, where=f"{source} 第 {line_no} 行 ")
        )
    except ValueError as exc:
        raise ValueError(f"{exc}") from exc
    sentence = record.get("sentence")
    source_file = record_source_file(record)
    record_status = record_screening_status(record)
    record_schema = schema_version(record)
    for item in items:
        candidate = item["candidate"]
        screening = candidate.get("screening")
        if isinstance(screening, dict):
            extractable = screening.get("extractable")
        else:
            extractable = None
        # 缺 screening / None 都是“未判”，保留 unknown；非布尔脏值必须报错。
        if extractable is True:
            verdict_value: bool | None = True
        elif extractable is False:
            verdict_value = False
        elif extractable is None:
            verdict_value = None
        else:
            raise ValueError(
                f"{source} 第 {line_no} 行 candidate {item['index']} 的"
                f"screening.extractable 非法：{extractable!r}（只接受 true/false/None）"
            )
        roles = item["roles"]
        reqs = item["requirements"]
        error = candidate.get("error") if isinstance(candidate.get("error"), dict) else {}
        migration = candidate.get("migration")
        migration_incomplete = (
            isinstance(migration, dict) and migration.get("incomplete") is True
        )
        yield _make_row(
            line_no=line_no,
            source_file=source_file,
            sentence=sentence,
            locative=item["word"],
            locative_index=item["token_index"],
            locative_offset=item["offset"],
            target=roles["figure"],
            reference=roles["ground"],
            verb=roles["event"],
            verdict=verdict_value,
            extractable_reason=item["extractable_reason"],
            status=record_status,
            grammar_semantic=item["grammar_semantic"],
            verdict_source=item["source"],
            record_status=record_status,
            strict_state=strict_verdict_state(candidate),
            strict_available=True,
            roles=roles,
            requirements=reqs,
            requirements_source=item["requirements_source"] or "",
            roles_complete=roles_complete_value(roles),
            required_complete=required_complete_value(roles, reqs),
            schema_version=record_schema,
            candidate_index=item["index"],
            token_index=item["token_index"],
            role_status=item["role_status"],
            lexeme_status=item["lexeme_status"],
            screening_status=item["screening_status"],
            candidate_error_stage=error.get("stage", ""),
            candidate_error_reason=error.get("reason", ""),
            migration_incomplete=migration_incomplete,
        )


def _jsonl_verdict_rows(
    record: dict[str, Any], line_no: int, source: Path
) -> Iterator[VerdictRow]:
    if "pair_schema_version" in record or "pair_screening" in record:
        raise ValueError(
            f"{source} 第 {line_no} 行是 replace 句对，不能按 extract 原句比较；"
            "请使用 analyze_tools/replace/compare_replace_pairs.py"
        )
    if is_v3_record(record):
        yield from _jsonl_v3_rows(record, line_no, source)
        return
    screening = record.get("screening")
    if not isinstance(screening, dict):
        return
    verdicts = screening.get("verdicts")
    if not isinstance(verdicts, list):
        return
    record_status = record_screening_status(record)
    record_schema = schema_version(record)
    block_key = grounding_block_key(record)
    for verdict in verdicts:
        if not isinstance(verdict, dict):
            continue
        extractable = verdict.get("extractable")
        # None 表示这个实际存在的 verdict 没拿到判定（典型 limit/error；旧数据里
        # 可能有逐词 no_llm），按 unknown 保留并参与统计。真实 annotate_no_llm 记录
        # 的 verdicts 为空，不会走到这里。其余非布尔值属于损坏数据，必须报错。
        if extractable is True:
            extractable_value = True
        elif extractable is False:
            extractable_value = False
        elif extractable is None:
            extractable_value = None
        else:
            raise ValueError(
                f"{source} 第 {line_no} 行 verdict extractable 非法："
                f"{extractable!r}（只接受 true/false/None）"
            )
        index = verdict.get("index")
        offset = _jsonl_locative_offset(
            record.get("sentence"), index, verdict.get("word"), source, line_no
        )
        try:
            candidate = candidate_by_index(
                record,
                index,
                block_key=block_key,
                where=f"{source} 第 {line_no} 行 ",
            )
        except GroundingFieldError as exc:
            raise ValueError(f"{exc}") from exc
        if not isinstance(candidate, dict):
            candidate = {}
        roles = role_words(candidate)
        reqs, req_source = role_requirements(candidate, schema_version=record_schema)
        verdict_source = verdict.get("source")
        yield _make_row(
            line_no=line_no,
            source_file=record.get("source_file"),
            sentence=record.get("sentence"),
            locative=verdict.get("word"),
            locative_index=index,
            locative_offset=offset,
            target=roles["figure"],
            reference=roles["ground"],
            verb=roles["event"],
            verdict=extractable_value,
            extractable_reason=extractable_reason(verdict),
            status=record_status,
            grammar_semantic=grammar_semantic_value(verdict),
            verdict_source=_cell(verdict_source),
            record_status=record_status,
            strict_state=strict_verdict_state(verdict),
            strict_available=True,
            roles=roles,
            requirements=reqs,
            requirements_source=req_source or "",
            roles_complete=roles_complete_value(roles),
            required_complete=required_complete_value(roles, reqs),
            schema_version=record_schema,
        )


def read_jsonl_rows(
    path: str | Path,
    *,
    progress_every: int = 50_000,
    progress_stream=None,
    sentence_index: dict[tuple[str, str, int], SentenceRecord] | None = None,
    stats_accumulator: CandidateStatsAccumulator | None = None,
) -> list[VerdictRow]:
    """流式读取 JSONL；只保留判定投影，不把整份记录留在内存里。

    传入 ``sentence_index`` 时同时收集**每条记录**（含 ``verdicts=[]`` 的 no_llm）
    的整句状态与准入标志。句键是 ``(源文件, 原句, 同句出现序号)``，与逐词对齐
    同一套“重复按出现顺序编号”的思路；同句重复时仍存在配对歧义。
    """
    source = Path(path)
    if not source.is_file():
        raise FileNotFoundError(f"找不到输入文件：{source}")
    rows: list[VerdictRow] = []
    records = 0
    sentence_seen: Counter[tuple[str, str]] = Counter()
    with source.open("r", encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{source} 第 {line_no} 行不是合法 JSON：{exc}") from exc
            if not isinstance(record, dict):
                raise ValueError(f"{source} 第 {line_no} 行不是 JSON 对象")
            records += 1
            if stats_accumulator is not None:
                stats_accumulator.add_record(record, line_no=line_no)
            elif record.get("schema_version") == "3.0":
                validate_v3_record(record, f"{source} 第 {line_no} 行")
            if sentence_index is not None:
                text = sentence_text(record.get("sentence"))
                document = record_source_file(record)
                base = (document, text)
                occurrence = sentence_seen[base]
                sentence_seen[base] += 1
                sentence_index[(*base, occurrence)] = SentenceRecord(
                    status=record_screening_status(record),
                    eligible=judgement_eligible(record),
                )
            rows.extend(_jsonl_verdict_rows(record, line_no, source))
            _progress(progress_stream, progress_every, records, "条记录")
    return assign_keys(rows)
