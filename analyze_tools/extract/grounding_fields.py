# encoding: utf8

"""extract 分析工具的角色与 required 归一化（仅标准库）。

新语料使用 ``figure/ground/event``，旧语料仍可能使用
``target/reference/verb``。本模块只做只读投影：

- 保留旧字段作为兼容读取；不修改输入；
- 新角色字段存在时优先，显式 ``None`` 不会被旧字段回填；
- 新旧字段同时存在且词形冲突时报错；
- 区分“三项齐全”和“满足该规则 requirements”；
- 不重新分词、不重新解释 token index。

``iter_candidate_rows`` 是 JSONL 导出与比较共用的候选投影：v3 逐 candidate
（含 fail/skip）产出且偏移直接取 ``span[0]``；旧记录沿用“仅选中候选”的语义。
v3 的 roles 读取 ``role_extract.roles``，requirements 读取
``role_extract.rule.requirement``；旧格式读取行为不变。
"""

from __future__ import annotations

import json
from typing import Any, Iterator

try:
    from extract.records import extractable_reason, grammar_semantic_value
except ImportError:  # pragma: no cover - 直接执行脚本时仓库根不在 sys.path
    import sys
    from pathlib import Path

    _ROOT = Path(__file__).resolve().parents[2]
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))
    from extract.records import extractable_reason, grammar_semantic_value

ROLE_NAMES = ("figure", "ground", "event")
LEGACY_ROLE_NAMES = {"figure": "target", "ground": "reference", "event": "verb"}
V3_SCHEMA_VERSION = "3.0"


class GroundingFieldError(ValueError):
    """分析输入中的角色/requirements 形状非法。"""


def _word(node: Any) -> str:
    if isinstance(node, dict):
        value = node.get("word")
        return value if isinstance(value, str) else ""
    if isinstance(node, str):
        return node
    return ""


def is_v3_record(record: dict[str, Any]) -> bool:
    """是否为候选级 v3 记录；与 ``extract.records.is_v3_record`` 同口径。"""
    return (
        isinstance(record, dict)
        and record.get("schema_version") == V3_SCHEMA_VERSION
        and isinstance(record.get("candidates"), list)
        and isinstance(record.get("sources"), dict)
        and isinstance(record.get("tokens"), list)
        and isinstance(record.get("sentence"), str)
    )


def grounding_block_key(record: dict[str, Any]) -> str:
    """旧记录的 grounding 块名。

    优先非空 ``direction_grounding``，其次非空 ``localization_grounding``；
    两个块都没有时再看 ``screening.kind`` / 顶层 ``kind``。默认 localization。
    与 ``sentence_screening`` 旧记录读取的 ``direction_grounding or
    localization_grounding`` 语义一致。
    """
    if not isinstance(record, dict):
        return "localization_grounding"
    direction = record.get("direction_grounding")
    if isinstance(direction, dict) and direction:
        return "direction_grounding"
    localization = record.get("localization_grounding")
    if isinstance(localization, dict) and localization:
        return "localization_grounding"
    screening = record.get("screening")
    kind = screening.get("kind") if isinstance(screening, dict) else None
    if not isinstance(kind, str) or not kind:
        kind = record.get("kind")
    return "direction_grounding" if kind == "direction" else "localization_grounding"


def record_source_file(record: dict[str, Any]) -> str:
    """源文件路径：v3 取 ``sources.source_file``，旧记录取顶层 ``source_file``。"""
    if not isinstance(record, dict):
        return ""
    sources = record.get("sources")
    if isinstance(sources, dict):
        value = sources.get("source_file")
        if isinstance(value, str) and value:
            return value
    value = record.get("source_file")
    return value if isinstance(value, str) else ""


def _v3_role_extract(candidate: dict[str, Any]) -> dict[str, Any] | None:
    """v3 candidate 的 ``role_extract``；旧 candidate 没有该键时返回 None。"""
    if not isinstance(candidate, dict):
        return None
    role_extract = candidate.get("role_extract")
    return role_extract if isinstance(role_extract, dict) else None


def _candidate_role_node(candidate: dict[str, Any], role: str) -> Any:
    """新角色优先；只有新键完全不存在时才使用旧角色。"""
    legacy = LEGACY_ROLE_NAMES[role]
    if role in candidate:
        if legacy in candidate:
            new_word = _word(candidate.get(role))
            old_word = _word(candidate.get(legacy))
            if new_word and old_word and new_word != old_word:
                raise GroundingFieldError(
                    f"candidate 同时含冲突的 {role}={new_word!r} 与 {legacy}={old_word!r}"
                )
        return candidate.get(role)
    return candidate.get(legacy)


def role_words(candidate: dict[str, Any] | None) -> dict[str, str]:
    """返回规范角色词形；显式 null 保留为空串。

    v3 的角色保存在 ``role_extract.roles``；旧格式仍读候选顶层的
    ``figure/ground/event`` 或 ``target/reference/verb``。
    """
    if not isinstance(candidate, dict):
        return {name: "" for name in ROLE_NAMES}
    role_extract = _v3_role_extract(candidate)
    if role_extract is not None:
        roles = role_extract.get("roles")
        if roles is None:
            return {name: "" for name in ROLE_NAMES}
        if not isinstance(roles, dict):
            raise GroundingFieldError("candidate.role_extract.roles 必须是对象")
        return {name: _word(roles.get(name)) for name in ROLE_NAMES}
    return {name: _word(_candidate_role_node(candidate, name)) for name in ROLE_NAMES}


def roles_complete(roles: dict[str, str] | None) -> bool:
    """三项角色文本是否都非空（旧口径的“完整三元组”）。"""
    if not roles:
        return False
    return all(roles.get(name, "") for name in ROLE_NAMES)


def _normalize_requirements(value: Any) -> dict[str, bool]:
    if not isinstance(value, dict):
        raise GroundingFieldError(
            f"candidate.requirements 必须是对象，实际是 {type(value).__name__}"
        )
    result: dict[str, bool] = {}
    for key, flag in value.items():
        if key not in ROLE_NAMES:
            raise GroundingFieldError(f"candidate.requirements 含未知角色：{key!r}")
        if not isinstance(flag, bool):
            raise GroundingFieldError(
                f"candidate.requirements.{key} 必须是布尔值，实际是 {flag!r}"
            )
        result[key] = flag
    return result


def requirements(
    candidate: dict[str, Any] | None,
    *,
    schema_version: str = "",
) -> tuple[dict[str, bool] | None, str | None]:
    """返回 ``(requirements, source)``。

    - 显式 ``requirements``：source=``explicit``；空对象也是显式“无必填项”；
    - v3 candidate：读取 ``role_extract.rule.requirement``；``rule`` 为空
      （典型为 skip）时返回 ``(None, None)``，表示无法确定；
    - 纯旧 candidate（没有新角色键、不是 v2 schema）：source=``legacy``，
      按历史 target/reference 必填，event 是否必填看 ``verb_optional``；
    - v2 或同时出现新角色键但没有 requirements：``(None, None)``，表示无法确定，
      不能用旧规则替代。
    """
    if not isinstance(candidate, dict):
        return None, None
    role_extract = _v3_role_extract(candidate)
    if role_extract is not None:
        rule = role_extract.get("rule")
        if rule is None:
            return None, None
        if not isinstance(rule, dict):
            raise GroundingFieldError("candidate.role_extract.rule 必须是对象")
        if "requirement" not in rule or rule.get("requirement") is None:
            return None, None
        return _normalize_requirements(rule.get("requirement")), "explicit"
    if "requirements" in candidate:
        return _normalize_requirements(candidate.get("requirements")), "explicit"
    has_new_role = any(name in candidate for name in ROLE_NAMES)
    version = str(schema_version or "")
    if has_new_role or version.startswith("2."):
        return None, None
    has_legacy = any(
        LEGACY_ROLE_NAMES[name] in candidate for name in ROLE_NAMES
    )
    if not has_legacy:
        return None, None
    optional = candidate.get("verb_optional")
    if optional is not None and not isinstance(optional, bool):
        raise GroundingFieldError(
            f"candidate.verb_optional 必须是布尔值，实际是 {optional!r}"
        )
    return {
        "figure": True,
        "ground": True,
        "event": not bool(optional),
    }, "legacy"


def required_complete(
    roles: dict[str, str] | None,
    reqs: dict[str, bool] | None,
) -> bool | None:
    """按 requirements 判断必填角色是否齐全；无法确定时返回 None。"""
    if reqs is None:
        return None
    current = roles or {}
    required = [name for name, flag in reqs.items() if flag]
    return all(bool(current.get(name)) for name in required)


def requirements_json(reqs: dict[str, bool] | None) -> str:
    if reqs is None:
        return ""
    return json.dumps(reqs, ensure_ascii=False, sort_keys=True)


def parse_requirements_json(text: Any) -> dict[str, bool] | None:
    """解析 CSV 中的 requirements 列；空串表示无法确定。"""
    value = str(text or "").strip()
    if not value:
        return None
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise GroundingFieldError(f"requirements 不是合法 JSON：{exc}") from exc
    return _normalize_requirements(parsed)


def schema_version(record: dict[str, Any]) -> str:
    """记录结构版本：v2 用 ``extract_schema_version``，v3 用 ``schema_version``。"""
    if not isinstance(record, dict):
        return ""
    value = record.get("extract_schema_version")
    if isinstance(value, str) and value:
        return value
    fallback = record.get("schema_version")
    return fallback if isinstance(fallback, str) else ""


def _selected(candidate: dict[str, Any]) -> bool:
    if candidate.get("status") in {"rejected", "error"}:
        return False
    if candidate.get("keep") is False:
        return False
    return True


def selected_candidates(
    record: dict[str, Any],
    *,
    block_key: str = "localization_grounding",
    where: str = "",
) -> list[dict[str, Any]]:
    """按 index 返回选中候选；重复 index / 非法 index 直接报错。"""
    block = record.get(block_key)
    if not isinstance(block, dict):
        return []
    raw = block.get("candidates")
    if not isinstance(raw, list):
        return []
    result: list[dict[str, Any]] = []
    seen: set[int] = set()
    for candidate in raw:
        if not isinstance(candidate, dict) or not _selected(candidate):
            continue
        index = candidate.get("index")
        if isinstance(index, bool) or not isinstance(index, int):
            raise GroundingFieldError(
                f"{where}candidate index 必须是整数，实际是 {index!r}"
            )
        if index in seen:
            raise GroundingFieldError(f"{where}candidate index 重复：{index}")
        seen.add(index)
        result.append(candidate)
    return result


def candidate_by_index(
    record: dict[str, Any],
    index: Any,
    *,
    block_key: str = "localization_grounding",
    where: str = "",
) -> dict[str, Any] | None:
    if isinstance(index, bool) or not isinstance(index, int):
        return None
    for candidate in selected_candidates(record, block_key=block_key, where=where):
        if candidate.get("index") == index:
            return candidate
    return None


def _status_text(value: Any) -> str:
    """状态字段统一投影为字符串；缺失/null 写空串，不伪造状态。"""
    return value if isinstance(value, str) else ""


def _non_negative_int(value: Any, field: str, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise GroundingFieldError(f"{where}{field} 必须是非负整数，实际是 {value!r}")
    return value


def _candidate_span(candidate: dict[str, Any], sentence: str, where: str) -> list[int]:
    span = candidate.get("span")
    if not (
        isinstance(span, list)
        and len(span) == 2
        and all(isinstance(value, int) and not isinstance(value, bool) for value in span)
        and 0 <= span[0] < span[1] <= len(sentence)
    ):
        raise GroundingFieldError(f"{where}candidate span 非法：{span!r}")
    word = candidate.get("word")
    if not isinstance(word, str) or not word:
        raise GroundingFieldError(f"{where}candidate word 必须是非空字符串")
    if sentence[span[0] : span[1]] != word:
        raise GroundingFieldError(f"{where}candidate span 原文与 word 不一致：{span!r} / {word!r}")
    return [span[0], span[1]]


def _candidate_row(
    candidate: dict[str, Any],
    *,
    index: int | None,
    token_index: int | None,
    span: list[int] | None,
    sentence: str,
    source_file: str,
    version: str,
) -> dict[str, Any]:
    """把一个 candidate 归一化为导出/比较共用的只读投影。"""
    role_extract = candidate.get("role_extract")
    lexeme_check = candidate.get("lexeme_check")
    screening = candidate.get("screening")
    roles = role_words(candidate)
    reqs, req_source = requirements(candidate, schema_version=version)
    return {
        "candidate": candidate,
        "index": index,
        "token_index": token_index,
        "word": candidate.get("word") if isinstance(candidate.get("word"), str) else "",
        "span": span,
        "offset": span[0] if span is not None else None,
        "sentence": sentence,
        "source_file": source_file,
        "schema_version": version,
        "role_status": _status_text(role_extract.get("status"))
        if isinstance(role_extract, dict)
        else "",
        "lexeme_status": _status_text(lexeme_check.get("status"))
        if isinstance(lexeme_check, dict)
        else "",
        "screening_status": _status_text(screening.get("status"))
        if isinstance(screening, dict)
        else "",
        "grammar_semantic": grammar_semantic_value(screening),
        "extractable": screening.get("extractable") if isinstance(screening, dict) else None,
        "source": _status_text(screening.get("source")) if isinstance(screening, dict) else "",
        "extractable_reason": extractable_reason(screening),
        "roles": roles,
        "requirements": reqs,
        "requirements_source": req_source,
    }


def iter_candidate_rows(
    record: dict[str, Any],
    *,
    block_key: str = "localization_grounding",
    where: str = "",
) -> Iterator[dict[str, Any]]:
    """逐 candidate 产出只读投影，供 JSONL 导出与比较共用。

    v3 记录按 ``candidates[]`` 全部产出（含 fail/skip/error），字符偏移直接取
    ``span[0]``；旧记录沿用 ``selected_candidates`` 的“仅选中项”语义，字符偏移
    不在这里推断（为 None，由调用方按 verdict 计算）。
    """
    if not isinstance(record, dict):
        return
    version = schema_version(record)
    if is_v3_record(record):
        sentence = record.get("sentence")
        source_file = record_source_file(record)
        for expected, candidate in enumerate(record.get("candidates") or (), start=1):
            if not isinstance(candidate, dict):
                raise GroundingFieldError(f"{where}candidate {expected} 必须是对象")
            index = candidate.get("index")
            if isinstance(index, bool) or not isinstance(index, int) or index < 1:
                raise GroundingFieldError(f"{where}candidate index 必须是正整数，实际是 {index!r}")
            token_index = _non_negative_int(
                candidate.get("token_index"),
                f"candidate {index} 的 token_index",
                where,
            )
            tokens = record.get("tokens")
            if isinstance(tokens, list) and token_index >= len(tokens):
                raise GroundingFieldError(
                    f"{where}candidate {index} 的 token_index 越界："
                    f"{token_index} >= {len(tokens)}"
                )
            span = _candidate_span(candidate, sentence, where)
            yield _candidate_row(
                candidate,
                index=index,
                token_index=token_index,
                span=span,
                sentence=sentence,
                source_file=source_file,
                version=version,
            )
        return
    for candidate in selected_candidates(record, block_key=block_key, where=where):
        yield _candidate_row(
            candidate,
            index=candidate.get("index"),
            token_index=None,
            span=None,
            sentence="",
            source_file=record_source_file(record),
            version=version,
        )
