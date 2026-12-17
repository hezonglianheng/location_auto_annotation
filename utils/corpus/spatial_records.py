# encoding: utf8
"""新旧语料角色读取与归一化。

只做纯字典操作：旧语料不重新分词、不改旧 index；发生冲突时明确报 schema 错误。
"""

from __future__ import annotations

import copy
from typing import Any

from utils.corpus.corpus_metadata import normalize_corpus_type

GENERIC_GROUNDING_KEY = "grounding"
"""v3 记录内部统一使用的通用 grounding 块键；旧的两种按类型块键仅作历史读取。"""
GROUNDING_BLOCK_KEYS = ("direction_grounding", "localization_grounding")
_LEGACY_TO_NEW = {
    "target": "figure",
    "reference": "ground",
    "verb": "event",
}


class SchemaConflictError(ValueError):
    """同一记录同时存在冲突的新旧角色字段。"""


def _canonical_kind(value: Any) -> str | None:
    """把记录里的 kind 规范成配置目录名；空值/非法值返回 None。"""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return normalize_corpus_type(value)
    except ValueError:
        return None


def grounding_key_for_kind(kind: Any) -> str | None:
    """kind -> 旧 grounding 块键；未知/自定义目录不默认归到 localization。"""
    canonical = _canonical_kind(kind)
    if canonical is None:
        return None
    if canonical == "direction":
        return "direction_grounding"
    if canonical == "localization":
        return "localization_grounding"
    return f"{canonical}_grounding"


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


def _grounding_block_keys(record: dict) -> list[str]:
    keys = [GENERIC_GROUNDING_KEY] if GENERIC_GROUNDING_KEY in record else []
    keys.extend(key for key in GROUNDING_BLOCK_KEYS if key in record and key not in keys)
    keys.extend(
        key for key in record
        if isinstance(key, str) and key.endswith("_grounding") and key not in keys
    )
    return keys


def iter_grounding_candidates(record: dict):
    for block_key in _grounding_block_keys(record):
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
        if block_key == GENERIC_GROUNDING_KEY:
            kind = _canonical_kind(record.get("kind")) or "grounding"
        else:
            kind = block_key.removesuffix("_grounding")
        result.append(
            {
                "index": index,
                "word": normalized.get("word"),
                "kind": kind,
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
    expected = grounding_key_for_kind(kind) if kind is not None else None
    if kind is not None and expected is None:
        return None
    expected_kind = _canonical_kind(kind) if kind is not None else None
    record_kind = _canonical_kind(record.get("kind"))
    for block_key, candidate in iter_grounding_candidates(record):
        if kind is not None and block_key != expected:
            if block_key != GENERIC_GROUNDING_KEY:
                continue
            if expected_kind is not None and record_kind is not None and expected_kind != record_kind:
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


def _lexeme_uncertain(candidate: dict) -> bool:
    block = candidate.get("lexeme_check")
    records = block.get("records") if isinstance(block, dict) else None
    return any(
        isinstance(item, dict) and item.get("uncertain") is True
        for item in (records or {}).values()
    )


def v3_grounding_candidate(candidate: dict) -> dict:
    """把 v3 候选的 role_extract / lexeme_check 映射成通用内部 grounding 候选。"""
    role = candidate.get("role_extract") if isinstance(candidate.get("role_extract"), dict) else {}
    roles = role.get("roles") if isinstance(role.get("roles"), dict) else {}
    rule = role.get("rule") if isinstance(role.get("rule"), dict) else {}
    requirements = rule.get("requirement") if isinstance(rule.get("requirement"), dict) else {}
    lexeme = candidate.get("lexeme_check") if isinstance(candidate.get("lexeme_check"), dict) else {}
    return {
        "index": candidate.get("token_index"),
        "word": candidate.get("word"),
        "keep": True,
        "status": "selected",
        "figure": copy.deepcopy(roles.get("figure")),
        "ground": copy.deepcopy(roles.get("ground")),
        "event": copy.deepcopy(roles.get("event")),
        "verb_optional": not bool(requirements.get("event", False)),
        "requirements": copy.deepcopy(requirements),
        "selected_rule": rule.get("name"),
        "selected_variant": rule.get("variant"),
        "candidate_index": candidate.get("index"),
        "uncertain": _lexeme_uncertain(candidate),
        "lexeme_check": copy.deepcopy(lexeme),
        "role_extract": copy.deepcopy(role),
    }


def _public_grounding_from_v3(candidate: dict, *, ambiguous: bool = False) -> dict:
    raw = v3_grounding_candidate(candidate)
    figure = raw["figure"]
    ground = raw["ground"]
    event = raw["event"]
    return {
        "index": raw["index"],
        "word": raw["word"],
        "keep": raw["keep"],
        "status": raw["status"],
        "target": figure,
        "reference": ground,
        "verb": event,
        "figure": figure,
        "ground": ground,
        "event": event,
        "verb_optional": raw["verb_optional"],
        "requirements": raw["requirements"],
        "selected_rule": raw["selected_rule"],
        "selected_variant": raw["selected_variant"],
        "candidate_index": raw["candidate_index"],
        "uncertain": raw["uncertain"],
        "lexeme_check": raw["lexeme_check"],
        "ambiguous": ambiguous,
    }


def _record_sampled_words(record: dict) -> set[str] | None:
    words = record.get("sampled_words")
    if isinstance(words, (list, tuple)):
        return {str(word) for word in words if isinstance(word, str) and word} or None
    word = record.get("sampled_word")
    if isinstance(word, str) and word:
        return {word}
    return None


def _admitted_v3_candidates(record: dict) -> list[dict]:
    """v3 实际进入消费的候选：eligible_candidates 准入后叠加词级抽样限制。"""
    from extract import records as record_schema

    eligible = record_schema.eligible_candidates(record)
    sampled_words = _record_sampled_words(record)
    if sampled_words is None:
        return eligible
    return [
        candidate
        for candidate in eligible
        if isinstance(candidate.get("word"), str) and candidate["word"] in sampled_words
    ]


def v3_grounding_for(record: dict, index, word: str | None = None) -> dict | None:
    """在原始 v3 记录里按 token_index 精确取实际选中候选的 grounding。"""
    for candidate in _admitted_v3_candidates(record):
        if candidate.get("token_index") != index:
            continue
        if word and candidate.get("word") and candidate.get("word") != word:
            continue
        return _public_grounding_from_v3(candidate)
    return None


def v3_screening_for(record: dict, index, word: str | None = None) -> dict | None:
    """在原始 v3 记录里按 token_index 精确取实际选中候选的 screening 视图。"""
    for candidate in _admitted_v3_candidates(record):
        if candidate.get("token_index") != index:
            continue
        if word and candidate.get("word") and candidate.get("word") != word:
            continue
        return _screening_view(candidate)
    return None


def v3_focus_words(record: dict) -> list[dict]:
    """原始 v3 记录 -> 现有关注词输出接口（不经过 consumer_view 投影）。

    ``eligible_candidates`` 是唯一准入来源；随后才施加词级抽样限制。
    ``index`` 是 token 下标（0 起），``candidate_index`` 是候选原始编号（1 起）。
    """
    from extract import records as record_schema

    if not is_v3_record(record):
        raise ValueError("v3_focus_words 只接受 v3 记录")
    record_schema.validate_record(record)
    eligible = _admitted_v3_candidates(record)
    raw_kind = record.get("kind")
    kind = _canonical_kind(raw_kind) or (str(raw_kind).strip() if raw_kind is not None else "")
    result: list[dict] = []
    for candidate in eligible:
        result.append(
            {
                "index": candidate.get("token_index"),
                "word": candidate.get("word"),
                "kind": kind,
                "source": "candidates",
                "span": list(candidate.get("span") or ()),
                "candidate_index": candidate.get("index"),
                "grounding": _public_grounding_from_v3(candidate),
                "screening": _screening_view(candidate),
            }
        )
    return result


def consumer_view(record: dict) -> dict:
    """把 v3 记录投影成既有下游认得的形状（仅供内存使用，不写回 extract 输出）。

    只投影可进入后续流程的候选；旧记录原样返回。投影中的 ``index`` 一律是
    ``token_index``，来源行号以 ``sources`` 为准。v3 的角色/词汇证据统一放在
    通用 ``grounding`` 块；旧的 ``direction_grounding`` / ``localization_grounding``
    仍由读取侧兼容。
    """
    if not is_v3_record(record):
        return record
    from extract import records as record_schema

    record_schema.validate_record(record)
    eligible = _admitted_v3_candidates(record)
    tokens = list(record.get("tokens") or [])
    sources = record.get("sources") or {}
    view = {
        key: value
        for key, value in record.items()
        if key not in {"sentence", "tokens", "sources", "candidates"}
    }
    canonical_kind = _canonical_kind(record.get("kind"))
    if canonical_kind is not None:
        view["kind"] = canonical_kind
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
    view[GENERIC_GROUNDING_KEY] = {
        "source": "candidates",
        "valid": bool(eligible),
        "uncertain": any(_lexeme_uncertain(candidate) for candidate in eligible),
        "candidates": [v3_grounding_candidate(item) for item in eligible],
    }
    status, extractable, source = _view_status(record, eligible)
    view["screening"] = {
        "kind": view.get("kind", record.get("kind")),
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
