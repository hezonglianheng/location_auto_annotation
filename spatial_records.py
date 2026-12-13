# encoding: utf8
"""新旧语料角色读取与归一化。

只做纯字典操作：旧语料不重新分词、不改旧 index；发生冲突时明确报 schema 错误。
"""

from __future__ import annotations

import copy
from typing import Any

GROUNDING_BLOCK_KEYS = ("direction_grounding", "localization_grounding")
_LEGACY_TO_NEW = {
    "target": "figure",
    "reference": "ground",
    "verb": "event",
}


class SchemaConflictError(ValueError):
    """同一记录同时存在冲突的新旧角色字段。"""


def extract_schema_version(record: dict) -> str | None:
    value = record.get("extract_schema_version")
    return str(value) if value is not None else None


def _normalize_role_value(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    normalized = copy.deepcopy(value)
    if "head_index" not in normalized:
        if isinstance(normalized.get("index"), int):
            normalized["head_index"] = normalized["index"]
    if "word" not in normalized and normalized.get("text") is not None:
        normalized["word"] = normalized["text"]
    return normalized


def normalize_grounding(candidate: dict, schema_version: str | None = None) -> dict:
    """把旧角色名归一化到 figure/ground/event。

    - 输入字典不被原地修改；
    - 旧字段保留，便于下游渐进迁移；
    - 同一记录新旧字段并存且内容冲突时报错。
    """
    if not isinstance(candidate, dict):
        raise TypeError("grounding candidate 必须是字典")
    normalized = copy.deepcopy(candidate)
    for legacy, new in _LEGACY_TO_NEW.items():
        if legacy not in normalized:
            continue
        if new in normalized and normalized[new] != normalized[legacy]:
            raise SchemaConflictError(
                f"同一候选同时含冲突的 {legacy!r} 与 {new!r} 字段"
            )
        if new not in normalized:
            normalized[new] = _normalize_role_value(normalized[legacy])
    for role in ("figure", "ground", "event"):
        if role in normalized:
            normalized[role] = _normalize_role_value(normalized[role])
    return normalized


def iter_grounding_candidates(record: dict):
    for block_key in GROUNDING_BLOCK_KEYS:
        block = record.get(block_key)
        if not isinstance(block, dict):
            continue
        candidates = block.get("candidates")
        if not isinstance(candidates, list):
            continue
        for candidate in candidates:
            if isinstance(candidate, dict):
                yield block_key, candidate


def selected_anchors(record: dict) -> list[dict]:
    """返回该记录中真正进入后续步骤的锚点。

    v2 的 candidates 只放选中项；旧语料按 keep=False 排除。
    """
    record = consumer_view(record)
    result: list[dict] = []
    for block_key, candidate in iter_grounding_candidates(record):
        normalized = normalize_grounding(candidate, extract_schema_version(record))
        if normalized.get("status") == "rejected":
            continue
        if normalized.get("keep") is False:
            continue
        index = normalized.get("index")
        if index is None and isinstance(normalized.get("anchor"), dict):
            index = normalized["anchor"].get("index")
        result.append(
            {
                "index": index,
                "word": normalized.get("word"),
                "kind": "direction" if block_key == "direction_grounding" else "localization",
                "grounding": normalized,
            }
        )
    result.sort(key=lambda item: (item.get("index") is None, item.get("index")))
    return result


def selected_grounding(
    record: dict, index: int, kind: str | None = None
) -> dict | None:
    """按 index 精确取选中项；找不到返回 None，不回落第一个候选。"""
    record = consumer_view(record)
    for block_key, candidate in iter_grounding_candidates(record):
        if kind is not None:
            expected = "direction_grounding" if kind in {"direction", "趋向动词"} else "localization_grounding"
            if block_key != expected:
                continue
        normalized = normalize_grounding(candidate, extract_schema_version(record))
        if normalized.get("status") == "rejected" or normalized.get("keep") is False:
            continue
        candidate_index = normalized.get("index")
        if candidate_index is None and isinstance(normalized.get("anchor"), dict):
            candidate_index = normalized["anchor"].get("index")
        if candidate_index == index:
            return normalized
    return None


def is_v3_record(record: dict) -> bool:
    """是否为候选级 v3 记录（旧句对、旧 extract 输出、consumer 视图返回 False）。"""
    from extract import records as record_schema

    return record_schema.is_v3_record(record)


def _screening_view(candidate: dict) -> dict[str, Any]:
    from extract import records as record_schema

    block = candidate.get("screening") or {}
    status = block.get("status")
    return {
        "index": candidate.get("token_index"),
        "word": candidate.get("word"),
        "extractable": block.get("extractable"),
        # 旧块的 grammar+semantic 由契约层按原口径合并，视图只暴露合并后的新键。
        "grammar_semantic": record_schema.grammar_semantic_value(block),
        "extractable_reason": record_schema.extractable_reason(block),
        "grammar_semantic_reason": record_schema.grammar_semantic_reason(block),
        "source": block.get("source") or ("llm" if status in {"pass", "fail"} else status),
    }


def normalize_pair_screening(record: dict) -> dict:
    """只归一句对中各处的筛选副本，保留标注及其他证据的独立 reason。"""
    from extract.records import normalize_screening_reasons

    result = record.copy()
    if isinstance(record.get("screening"), dict):
        result["screening"] = normalize_screening_reasons(record["screening"])
    checks = record.get("pair_screening")
    if isinstance(checks, dict):
        result["pair_screening"] = {
            key: normalize_screening_reasons(value) if key in ("a", "b") and isinstance(value, dict) else value
            for key, value in checks.items()
        }
    for key in ("focus_word", "focus_word_b", "candidate"):
        if isinstance(record.get(key), dict):
            result[key] = normalize_pair_screening(record[key])
    if isinstance(record.get("candidates"), list):
        result["candidates"] = [
            normalize_pair_screening(item) if isinstance(item, dict) else item
            for item in record["candidates"]
        ]
    return result


def _view_status(record: dict, candidates: list[dict]) -> tuple[str, bool | None, str]:
    """把逐候选状态折成旧读取路径认得的整句状态。

    有 eligible 候选时沿用旧投影（任意 pass→true；全部 no_llm→no_llm；其余情形
    按模型判假处理）。没有 eligible 候选时不能再一律投影成 false：全 error/limit/
    全 skip 既不等于模型判假，也不能返回 true/no_llm 让 ``is_judgement_eligible``
    误放行。这里按 ``records.summary_status`` 保留 error→error、limit→limit、
    fail→false，其余（skip/no_llm/pass 但被迁移或 error 挡住）→skip。
    """
    statuses = [(item.get("screening") or {}).get("status") for item in candidates]
    if any(status == "pass" for status in statuses):
        return "true", True, "llm"
    if candidates:
        if all(status == "no_llm" for status in statuses):
            return "no_llm", None, "no_llm"
        return "false", False, "llm"

    from extract import records as record_schema

    summary = record_schema.summary_status(record)
    if summary == "error":
        return "error", None, "error"
    if summary == "limit":
        return "limit", None, "limit"
    if summary == "fail":
        return "false", False, "llm"
    return "skip", None, "screening"


def consumer_view(record: dict) -> dict:
    """把 v3 记录投影成既有下游认得的形状（仅供内存使用，不写回 extract 输出）。

    只投影可进入后续流程的候选；旧记录原样返回。投影中的 ``index`` 一律是
    ``token_index``，来源行号以 ``sources`` 为准。
    """
    if not is_v3_record(record):
        return record
    from extract import records as record_schema

    record_schema.validate_record(record)
    eligible = record_schema.eligible_candidates(record)
    tokens = list(record.get("tokens") or [])
    sources = record.get("sources") or {}
    view = {
        key: value
        for key, value in record.items()
        if key not in {"sentence", "tokens", "sources", "candidates"}
    }
    view["sentence"] = tokens
    view["raw_sentence"] = record.get("sentence")
    view["source_file"] = sources.get("source_file")
    view["source_line_no"] = sources.get("source_line_no")
    view["source_document_no"] = sources.get("source_document_no")
    view["sentence_span"] = list(sources.get("sentence_span") or ())
    view["filter_methods"] = list(record.get("filter_methods") or ())
    view["match_tree"] = [
        {
            "index": item.get("token_index"),
            "word": item.get("word"),
            "span": list(item.get("span") or ()),
            "candidate_index": item.get("index"),
            "children": [],
        }
        for item in eligible
    ]
    grounding_key = (
        "direction_grounding" if record.get("kind") == "direction" else "localization_grounding"
    )
    grounding_candidates = []
    for item in eligible:
        role = item.get("role_extract") or {}
        roles = role.get("roles") if isinstance(role.get("roles"), dict) else {}
        rule = role.get("rule") if isinstance(role.get("rule"), dict) else {}
        requirements = rule.get("requirement") if isinstance(rule.get("requirement"), dict) else {}
        grounding_candidates.append(
            {
                "index": item.get("token_index"),
                "word": item.get("word"),
                "keep": True,
                "status": "selected",
                "figure": copy.deepcopy(roles.get("figure")),
                "ground": copy.deepcopy(roles.get("ground")),
                "event": copy.deepcopy(roles.get("event")),
                "verb_optional": not bool(requirements.get("event", False)),
                "requirements": dict(requirements),
                "selected_rule": rule.get("name"),
                "selected_variant": rule.get("variant"),
                "candidate_index": item.get("index"),
            }
        )
    view[grounding_key] = {
        "source": "candidates",
        "valid": bool(eligible),
        "uncertain": any(
            record_.get("uncertain") is True
            for candidate in eligible
            for record_ in ((candidate.get("lexeme_check") or {}).get("records") or {}).values()
            if isinstance(record_, dict)
        ),
        "candidates": grounding_candidates,
    }
    status, extractable, source = _view_status(record, eligible)
    view["screening"] = {
        "kind": record.get("kind"),
        "source": source,
        "status": status,
        "extractable": extractable,
        "verdicts": [_screening_view(item) for item in eligible],
    }
    # 仅供 aligned/补判诊断：保留全部原始位置，区分“位置不存在”和“存在但不可用”。
    view["_source_candidates"] = [
        {
            "index": item.get("index"),
            "token_index": item.get("token_index"),
            "word": item.get("word"),
            "span": list(item.get("span") or ()),
            "screening_status": (item.get("screening") or {}).get("status"),
            "role_status": (item.get("role_extract") or {}).get("status"),
            "lexeme_status": (item.get("lexeme_check") or {}).get("status"),
        }
        for item in record.get("candidates") or ()
        if isinstance(item, dict)
    ]
    return view
