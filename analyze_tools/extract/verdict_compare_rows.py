#!/usr/bin/env python3
# encoding: utf8
"""extract 逐词投影的构造、键编号与 CSV 读取/校验。"""

from __future__ import annotations

import csv
import sys
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any, Sequence

if __package__:
    from .candidate_stats import (
        CandidateStatsAccumulator,
        validate_csv_candidate_row,
    )

    try:
        from extract.records import grammar_semantic_value
    except ImportError:  # pragma: no cover - 直接执行脚本时仓库根不在 sys.path
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from extract.records import grammar_semantic_value
    from .grounding_fields import (
        parse_requirements_json,
        required_complete as required_complete_value,
        roles_complete as roles_complete_value,
    )
    from .verdict_status import (
        CANDIDATE_SCREENING_STATUSES,
        screening_status_state,
        strict_verdict_state,
    )
    from .verdict_compare_common import (
        CSV_REQUIRED,
        CSV_STRICT_GROUPS,
        CSV_STRICT_REQUIRED,
    )
    from .verdict_compare_models import VerdictRow
else:
    from candidate_stats import (
        CandidateStatsAccumulator,
        validate_csv_candidate_row,
    )

    try:
        from extract.records import grammar_semantic_value
    except ImportError:  # pragma: no cover - 直接执行脚本时仓库根不在 sys.path
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from extract.records import grammar_semantic_value
    from grounding_fields import (
        parse_requirements_json,
        required_complete as required_complete_value,
        roles_complete as roles_complete_value,
    )
    from verdict_status import (
        CANDIDATE_SCREENING_STATUSES,
        screening_status_state,
        strict_verdict_state,
    )
    from verdict_compare_common import (
        CSV_REQUIRED,
        CSV_STRICT_GROUPS,
        CSV_STRICT_REQUIRED,
    )
    from verdict_compare_models import VerdictRow

def sentence_text(value: Any) -> str:
    """还原原句：新结果存 token 列表，旧结果可能直接存字符串。"""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(token for token in value if isinstance(token, str))
    if value is None:
        return ""
    return str(value)


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(value)


def _bool_cell(value: Any) -> str:
    """布尔字段写成小写 true/false；None 写空串，非布尔值明确标出。

    JSONL 里可能混入字符串 "false" 之类的脏值。生产 ``verdict_status`` 不会把它
    当成 False（最终归 error）；明细也不能按 Python 真值写成 true/false，否则会与
    严格结论自相矛盾。
    """
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value is None:
        return ""
    return f"非布尔:{value!r}"


def _offset_value(value: Any) -> int:
    """把字符偏移规范化为非负整数；bool 不能冒充整数。"""
    if isinstance(value, bool):
        raise ValueError(f"方位词字符偏移非法：{value!r}")
    if isinstance(value, int):
        offset = value
    else:
        text = _cell(value).strip()
        if not text:
            raise ValueError("方位词字符偏移为空；请用新版导出脚本重新生成 CSV")
        try:
            offset = int(text)
        except ValueError as exc:
            raise ValueError(f"方位词字符偏移非法：{text!r}（只接受非负整数）") from exc
    if offset < 0:
        raise ValueError(f"方位词字符偏移非法：{offset}（只接受非负整数）")
    return offset


def _node_word(node: Any) -> str:
    if isinstance(node, dict):
        return _cell(node.get("word"))
    return ""


def _make_row(
    *,
    line_no: Any,
    source_file: Any,
    sentence: Any,
    locative: Any,
    locative_index: Any,
    locative_offset: Any,
    target: Any,
    reference: Any,
    verb: Any,
    verdict: bool | None,
    extractable_reason: Any = "",
    status: Any = "",
    grammar_semantic: bool | None = None,
    verdict_source: Any = "",
    record_status: Any = "",
    strict_state: str | None = None,
    strict_available: bool = False,
    roles: dict[str, str] | None = None,
    requirements: dict[str, bool] | None = None,
    requirements_source: str = "",
    roles_complete: bool | None = None,
    required_complete: bool | None = None,
    schema_version: str = "",
    candidate_index: Any = "",
    token_index: Any = "",
    role_status: Any = "",
    lexeme_status: Any = "",
    screening_status: Any = "",
    candidate_error_stage: Any = "",
    candidate_error_reason: Any = "",
    migration_incomplete: bool | None = None,
) -> VerdictRow:
    source = _cell(source_file)
    text = sentence_text(sentence)
    loc = _cell(locative)
    index = _cell(locative_index)
    offset = _offset_value(locative_offset)
    # 候选序号只作辅助列，不进入身份键：前部增删锚点不应让同一原文位置失配。
    candidate_key = _cell(candidate_index)
    base = (source, text, loc, offset)
    role_map = roles or {
        "figure": _cell(target),
        "ground": _cell(reference),
        "event": _cell(verb),
    }
    if roles_complete is None:
        roles_complete = all(role_map.get(name, "") for name in ("figure", "ground", "event"))
    if required_complete is None and requirements is not None:
        required_complete = required_complete_value(role_map, requirements)
    return VerdictRow(
        key=(*base, 0),
        base=base,
        line_no=_cell(line_no),
        source_file=source,
        sentence=text,
        locative=loc,
        locative_index=index,
        locative_offset=offset,
        target=_cell(target),
        reference=_cell(reference),
        verb=_cell(verb),
        verdict=verdict,
        extractable_reason=_cell(extractable_reason),
        status=_cell(status),
        grammar_semantic=grammar_semantic,
        verdict_source=_cell(verdict_source),
        record_status=_cell(record_status) or _cell(status),
        strict_state=strict_state,
        strict_available=strict_available,
        roles=role_map,
        requirements=requirements,
        requirements_source=_cell(requirements_source),
        roles_complete=roles_complete,
        required_complete=required_complete,
        schema_version=_cell(schema_version),
        candidate_index=candidate_key,
        token_index=_cell(token_index),
        role_status=_cell(role_status),
        lexeme_status=_cell(lexeme_status),
        screening_status=_cell(screening_status),
        candidate_error_stage=_cell(candidate_error_stage),
        candidate_error_reason=_cell(candidate_error_reason),
        migration_incomplete=migration_incomplete,
    )


def assign_keys(rows: Sequence[VerdictRow]) -> list[VerdictRow]:
    """给同一 base 的多行按原始顺序编号，保证 key 在文件内唯一。"""
    seen: Counter[tuple[str, str, str, int]] = Counter()
    result = []
    for row in rows:
        ordinal = seen[row.base]
        seen[row.base] += 1
        result.append(replace(row, key=(*row.base, ordinal)))
    return result


def _progress(stream, every: int, count: int, unit: str) -> None:
    if every and count % every == 0:
        print(f"已读取 {count} {unit}…", file=stream or sys.stderr, flush=True)


def _csv_bool(value: Any, field: str, source: Path, line_no: int) -> bool | None:
    """CSV 里的布尔字段：空串表示 None，只接受 true/false（大小写不敏感）。"""
    text = _cell(value).strip().lower()
    if not text:
        return None
    if text == "true":
        return True
    if text == "false":
        return False
    raise ValueError(
        f"{source} 第 {line_no} 行「{field}」非法：{text!r}（只接受 true/false/空串）"
    )


def _strict_column_group(
    fieldnames: Sequence[str], source: Path
) -> tuple[bool, str | None]:
    """识别 CSV 的严格状态列组；返回 ``(是否可复算, 合并列组长)``。

    支持三种完整列组：新 ``grammar_semantic``、旧 ``grammatical`` +
    ``spatial_coherent``、旧 v3 ``grammar`` + ``semantic``。三组严格列全无时返回
    ``(False, None)``；只出现一组的一半、或同时出现多组（含别名冲突）直接报错。
    """
    fieldset = set(fieldnames)
    complete: list[tuple[str, frozenset[str]]] = []
    partial: list[tuple[str, tuple[str, ...]]] = []
    for group, syntax_fields, required in CSV_STRICT_GROUPS:
        present = [name for name in syntax_fields if name in fieldset]
        if not present:
            continue
        if len(present) == len(syntax_fields):
            complete.append((group, required))
        else:
            partial.append((group, tuple(syntax_fields)))

    groups = [group for group, _ in complete] + [group for group, _ in partial]
    if not groups:
        stray = sorted(CSV_STRICT_REQUIRED & fieldset)
        if stray:
            missing = sorted(CSV_STRICT_REQUIRED - fieldset)
            raise ValueError(
                f"{source} 严格状态列不完整，缺：{', '.join(missing)}"
                f"（已出现 {', '.join(stray)}）；"
                "请用新版 export_extract_verdicts_csv.py 重新导出，"
                "或删除全部严格状态列后按旧版 CSV 比较"
            )
        return False, None
    if len(groups) > 1:
        new_present = "grammar_semantic" in groups
        old_present = [group for group in groups if group != "grammar_semantic"]
        if new_present and old_present:
            raise ValueError(
                f"{source} 同时含新旧严格状态列组"
                f"（grammar_semantic 与 {', '.join(old_present)} 对应列）；"
                "两组不能混用，请重新导出或删除其中一组"
            )
        raise ValueError(
            f"{source} 同时含多组旧严格状态列组（{' / '.join(groups)}）；"
            "列组别名不能混用，请重新导出或删除其中一组"
        )
    group = groups[0]
    for partial_group, syntax_fields in partial:
        if partial_group != group:
            continue
        missing = sorted(name for name in syntax_fields if name not in fieldset)
        raise ValueError(
            f"{source} 严格状态列不完整，缺：{', '.join(missing)}"
            f"（{group} 列组只出现一部分）；"
            "请用新版 export_extract_verdicts_csv.py 重新导出，"
            "或删除全部严格状态列后按旧版 CSV 比较"
        )
    required = next(req for name, req in complete if name == group)
    missing = sorted(required - fieldset)
    if missing:
        raise ValueError(
            f"{source} 严格状态列不完整，缺：{', '.join(missing)}；"
            "请用新版 export_extract_verdicts_csv.py 重新导出，"
            "或删除全部严格状态列后按旧版 CSV 比较"
        )
    return True, group


def read_csv_rows(
    path: str | Path,
    *,
    progress_every: int = 50_000,
    progress_stream=None,
    capabilities: dict | None = None,
    stats_accumulator: CandidateStatsAccumulator | None = None,
) -> list[VerdictRow]:
    """读新版或旧版逐词 CSV。

    ``capabilities["strict_available"]`` 会写回严格状态是否可复算：
    三种完整列组之一齐全 = True；全无 = 旧版 False；只出现一组的一部分、
    同时出现多组、或表头有重复列名时直接报错。
    """
    source = Path(path)
    if not source.is_file():
        raise FileNotFoundError(f"找不到输入文件：{source}")
    rows: list[VerdictRow] = []
    with source.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        try:
            fieldnames = list(reader.fieldnames or [])
            # DictReader 对重复表头静默保留最后一列的值；手工合表出现两个
            # grammar_semantic 时可能直接反转严格结论，必须在读行前拒绝。
            duplicates = sorted(
                name for name, count in Counter(fieldnames).items() if count > 1
            )
            if duplicates:
                raise ValueError(
                    f"{source} 表头存在重复列名：{', '.join(duplicates)}；"
                    "重复列会被静默覆盖，严格结论不可信，"
                    "请重新导出或删除重复列"
                )
            missing = sorted(CSV_REQUIRED - set(fieldnames))
            if missing:
                hint = (
                    "；旧版 CSV 不含字符偏移，请用新版 "
                    "export_extract_verdicts_csv.py 重新导出"
                    if "方位词字符偏移" in missing
                    else ""
                )
                raise ValueError(f"{source} 缺列：{', '.join(missing)}{hint}")
            strict_available, strict_group = _strict_column_group(fieldnames, source)
            if capabilities is not None:
                capabilities["strict_available"] = strict_available
                capabilities["strict_group"] = strict_group
            for raw in reader:
                # DictReader 对行尾缺失字段返回 None，对多余字段用 None 作键。
                # 合法空单元格是空串；None 说明这一行的物理列数与表头不一致，
                # 不能把它当成“来源缺失/字段缺失”继续算严格状态。
                if None in raw or any(value is None for value in raw.values()):
                    raise ValueError(
                        f"{source} 第 {reader.line_num} 行字段数与表头不一致"
                        "（行被截短或有多余列）"
                    )
                raw_verdict = _cell(raw.get("模型判定")).strip().lower()
                if raw_verdict == "true":
                    verdict = True
                elif raw_verdict == "false":
                    verdict = False
                elif raw_verdict == "unknown":
                    verdict = None
                else:
                    raise ValueError(
                        f"{source} 第 {reader.line_num} 行「模型判定」非法："
                        f"{_cell(raw.get('模型判定'))!r}"
                        "（只接受 true/false/unknown）"
                    )
                try:
                    offset = _offset_value(raw.get("方位词字符偏移"))
                except ValueError as exc:
                    raise ValueError(
                        f"{source} 第 {reader.line_num} 行：{exc}"
                    ) from exc
                sentence_value = _cell(raw.get("原句"))
                locative_value = _cell(raw.get("方位词"))
                if (
                    offset + len(locative_value) > len(sentence_value)
                    or sentence_value[offset : offset + len(locative_value)]
                    != locative_value
                ):
                    raise ValueError(
                        f"{source} 第 {reader.line_num} 行「方位词字符偏移」"
                        f"与「原句/方位词」不一致：offset={offset}, "
                        f"方位词={locative_value!r}"
                    )
                grammar_semantic = None
                verdict_source = ""
                strict_state = None
                candidate_index = (
                    _cell(raw.get("candidate_index"))
                    if "candidate_index" in fieldnames
                    else ""
                )
                token_index = (
                    _cell(raw.get("token_index")) if "token_index" in fieldnames else ""
                )
                screening_status = (
                    _cell(raw.get("screening_status"))
                    if "screening_status" in fieldnames
                    else ""
                )
                candidate_error_stage = (
                    _cell(raw.get("candidate_error_stage"))
                    if "candidate_error_stage" in fieldnames
                    else ""
                )
                candidate_error_reason = (
                    _cell(raw.get("candidate_error_reason"))
                    if "candidate_error_reason" in fieldnames
                    else ""
                )
                migration_incomplete = (
                    _csv_bool(
                        raw.get("migration_incomplete"),
                        "migration_incomplete",
                        source,
                        reader.line_num,
                    )
                    if "migration_incomplete" in fieldnames
                    else None
                )
                if strict_available:
                    csv_extractable = _csv_bool(
                        raw.get("extractable"),
                        "extractable",
                        source,
                        reader.line_num,
                    )
                    if csv_extractable != verdict:
                        raise ValueError(
                            f"{source} 第 {reader.line_num} 行「extractable」与"
                            f"「模型判定」不一致：{csv_extractable!r} != {verdict!r}"
                        )
                    if strict_group == "grammar_semantic":
                        merge_block = {
                            "grammar_semantic": _csv_bool(
                                raw.get("grammar_semantic"),
                                "grammar_semantic",
                                source,
                                reader.line_num,
                            )
                        }
                    elif strict_group == "grammatical":
                        # 旧四列组：grammatical + spatial_coherent。
                        merge_block = {
                            "grammatical": _csv_bool(
                                raw.get("grammatical"),
                                "grammatical",
                                source,
                                reader.line_num,
                            ),
                            "spatial_coherent": _csv_bool(
                                raw.get("spatial_coherent"),
                                "spatial_coherent",
                                source,
                                reader.line_num,
                            ),
                        }
                    else:
                        # 旧 v3 四列组：grammar + semantic。
                        merge_block = {
                            "grammar": _csv_bool(
                                raw.get("grammar"),
                                "grammar",
                                source,
                                reader.line_num,
                            ),
                            "semantic": _csv_bool(
                                raw.get("semantic"),
                                "semantic",
                                source,
                                reader.line_num,
                            ),
                        }
                    # 合并语义只走共享契约（任一明确 False 即 False，两者都 True
                    # 才 True），三个列组不各写一套。
                    grammar_semantic = grammar_semantic_value(merge_block)
                    # 不 strip：生产 verdict_status 按精确字符串判断 limit/error/no_llm，
                    # " limit " 与 "limit" 不是同一状态；往返必须保真。
                    verdict_source = _cell(raw.get("逐词判定来源"))
                    if screening_status:
                        # v3：严格状态由候选 screening.status 决定，skip 不并入 fail。
                        if screening_status not in CANDIDATE_SCREENING_STATUSES:
                            raise ValueError(
                                f"{source} 第 {reader.line_num} 行「screening_status」非法："
                                f"{screening_status!r}"
                            )
                        strict_state = screening_status_state(screening_status)
                    elif candidate_index:
                        # 是 v3 候选行但 screening.status 缺失：按 unknown 处理，
                        # 不能退回旧字段推导成 error。
                        strict_state = screening_status_state(None)
                    else:
                        # 旧 CSV（或旧记录行）仍从两项原始字段复算。
                        strict_state = strict_verdict_state(
                            {
                                "extractable": verdict,
                                "grammar_semantic": grammar_semantic,
                                "source": verdict_source or None,
                            }
                        )

                roles = {
                    "figure": (
                        _cell(raw.get("figure"))
                        if "figure" in fieldnames
                        else _cell(raw.get("目标物"))
                    ),
                    "ground": (
                        _cell(raw.get("ground"))
                        if "ground" in fieldnames
                        else _cell(raw.get("参照物"))
                    ),
                    "event": (
                        _cell(raw.get("event"))
                        if "event" in fieldnames
                        else _cell(raw.get("动词"))
                    ),
                }
                for new_name, old_name in (
                    ("figure", "目标物"),
                    ("ground", "参照物"),
                    ("event", "动词"),
                ):
                    if new_name not in fieldnames or old_name not in fieldnames:
                        continue
                    new_value = _cell(raw.get(new_name))
                    old_value = _cell(raw.get(old_name))
                    if new_value != old_value:
                        raise ValueError(
                            f"{source} 第 {reader.line_num} 行「{new_name}」与"
                            f"「{old_name}」不一致：{new_value!r} != {old_value!r}"
                        )
                requirements = None
                requirements_source = ""
                if "requirements" in fieldnames:
                    requirements = parse_requirements_json(raw.get("requirements"))
                if "requirements_source" in fieldnames:
                    requirements_source = _cell(raw.get("requirements_source"))
                roles_complete = None
                if "roles_complete" in fieldnames:
                    roles_complete = _csv_bool(
                        raw.get("roles_complete"),
                        "roles_complete",
                        source,
                        reader.line_num,
                    )
                recomputed_roles_complete = roles_complete_value(roles)
                if (
                    roles_complete is not None
                    and roles_complete != recomputed_roles_complete
                ):
                    raise ValueError(
                        f"{source} 第 {reader.line_num} 行「roles_complete」与"
                        f"角色列不一致：{roles_complete!r} != {recomputed_roles_complete!r}"
                    )
                required_complete = None
                if "required_complete" in fieldnames:
                    required_complete = _csv_bool(
                        raw.get("required_complete"),
                        "required_complete",
                        source,
                        reader.line_num,
                    )
                recomputed_required = required_complete_value(roles, requirements)
                if required_complete is not None and requirements is None:
                    raise ValueError(
                        f"{source} 第 {reader.line_num} 行「required_complete」存在，"
                        "但 requirements 缺失或为空，无法复算；请重新导出"
                    )
                if (
                    required_complete is not None
                    and recomputed_required is not None
                    and required_complete != recomputed_required
                ):
                    raise ValueError(
                        f"{source} 第 {reader.line_num} 行「required_complete」与"
                        f"requirements/角色列不一致：{required_complete!r} != {recomputed_required!r}"
                    )
                if required_complete is None:
                    required_complete = recomputed_required
                csv_schema = (
                    _cell(raw.get("extract_schema_version"))
                    if "extract_schema_version" in fieldnames
                    else ""
                )
                rows.append(
                    _make_row(
                        line_no=raw.get("JSONL行号"),
                        source_file=raw.get("源文件"),
                        sentence=raw.get("原句"),
                        locative=raw.get("方位词"),
                        locative_index=raw.get("方位词下标"),
                        locative_offset=offset,
                        target=roles["figure"],
                        reference=roles["ground"],
                        verb=roles["event"],
                        verdict=verdict,
                        extractable_reason=raw.get("判定理由"),
                        status=raw.get("整句筛选状态"),
                        grammar_semantic=grammar_semantic,
                        verdict_source=verdict_source,
                        record_status=raw.get("整句筛选状态"),
                        strict_state=strict_state,
                        strict_available=strict_available,
                        roles=roles,
                        requirements=requirements,
                        requirements_source=requirements_source,
                        roles_complete=recomputed_roles_complete,
                        required_complete=required_complete,
                        schema_version=csv_schema,
                        candidate_index=candidate_index,
                        token_index=token_index,
                        role_status=(
                            _cell(raw.get("role_status"))
                            if "role_status" in fieldnames
                            else ""
                        ),
                        lexeme_status=(
                            _cell(raw.get("lexeme_status"))
                            if "lexeme_status" in fieldnames
                            else ""
                        ),
                        screening_status=screening_status,
                        candidate_error_stage=candidate_error_stage,
                        candidate_error_reason=candidate_error_reason,
                        migration_incomplete=migration_incomplete,
                    )
                )
                if stats_accumulator is not None:
                    stats_accumulator.add_csv_row(raw)
                else:
                    validate_csv_candidate_row(raw)
                _progress(progress_stream, progress_every, len(rows), "行判定")
        except csv.Error as exc:
            raise ValueError(
                f"{source} 第 {reader.line_num} 行 CSV 解析失败：{exc}"
            ) from exc
    return assign_keys(rows)
