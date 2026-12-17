# encoding: utf8

"""旧 extract 主文件迁移的字段归一与证据整理辅助。

负责 schema 2.x 旧记录的 token/span/source 校验、角色与规则字段归一、
LLM verdict 到 v3 screening 的转换，以及旧 attempts 的未归属统计。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Iterator

from extract import records
from utils.corpus.corpus_metadata import normalize_corpus_type

ROLE_ALIASES = {
    "figure": ("figure", "target"),
    "ground": ("ground", "reference"),
    "event": ("event", "verb"),
}
ROLE_NAMES = tuple(ROLE_ALIASES)
KNOWN_BACKENDS = frozenset({"stanza", "spacy", "ltp"})
KIND_LABELS = {
    "方位词": "localization",
    "趋向词": "direction",
    "趋向动词": "direction",
}
NEGATIVE_CANDIDATE_STATUSES = {"failed", "rejected", "skip", "skipped"}
NO_LLM_SCREENING = {
    "status": "no_llm",
    "grammar_semantic": None,
    "extractable": None,
    "source": "no_llm",
    "extractable_reason": "",
    "grammar_semantic_reason": "",
}


class MigrationError(Exception):
    """带输入行号的迁移失败；调用方据此阻止发布。"""

    def __init__(self, line_no: int, message: str) -> None:
        self.line_no = line_no
        self.message = message
        prefix = f"第 {line_no} 行：" if line_no else ""
        super().__init__(prefix + message)


def _error(line_no: int, message: str) -> MigrationError:
    return MigrationError(line_no, message)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _clean_tokens(raw_tokens: Any, line_no: int) -> list[str]:
    if not isinstance(raw_tokens, list) or not raw_tokens:
        raise _error(line_no, "旧记录缺少非空 sentence token 数组")
    tokens: list[str] = []
    for position, token in enumerate(raw_tokens):
        if not isinstance(token, str) or not token:
            raise _error(line_no, f"sentence[{position}] 不是非空字符串：{token!r}")
        # 旧 Stanza 输出偶见 token 尾部残留空白；空白不属于 token 本身。
        # 极少数旧 token 内部还夹着空格（分词粘连），保留内部文本以免改动候选下标。
        cleaned = token.strip()
        if not cleaned:
            raise _error(line_no, f"sentence[{position}] 去掉空白后为空")
        tokens.append(cleaned)
    return tokens


def _align_tokens(raw_sentence: str, tokens: list[str], line_no: int) -> list[list[int]]:
    """按 token 顺序在原文中定位字符 span，token 间只允许空白。"""
    spans: list[list[int]] = []
    cursor = 0
    for position, token in enumerate(tokens):
        found = raw_sentence.find(token, cursor)
        if found < 0:
            raise _error(
                line_no,
                f"无法在 raw_sentence 中从字符 {cursor} 起定位 token {position} {token!r}",
            )
        gap = raw_sentence[cursor:found]
        if gap.strip():
            raise _error(
                line_no,
                f"token {position} {token!r} 前存在非空白字符 {gap!r}，无法按顺序对齐",
            )
        spans.append([found, found + len(token)])
        cursor = found + len(token)
    tail = raw_sentence[cursor:]
    if tail.strip():
        raise _error(line_no, f"token 序列之后仍残留非空白字符 {tail!r}")
    if "".join(raw_sentence.split()) != "".join("".join(tokens).split()):
        raise _error(line_no, "拼接 tokens 与 raw_sentence 去掉空白后的文本不一致")
    return spans


def _resolve_token_index(
    tokens: list[str], raw_index: Any, word: Any, line_no: int, label: str
) -> int:
    """验证旧 token 下标；不一致时只接受按 word 唯一匹配。"""
    if word is not None and not isinstance(word, str):
        raise _error(line_no, f"{label} 的 word 不是字符串：{word!r}")
    if _is_int(raw_index) and 0 <= raw_index < len(tokens):
        if word is None or tokens[raw_index] == word:
            return raw_index
    if not isinstance(word, str) or not word:
        raise _error(line_no, f"{label} 缺少可定位的 word（index={raw_index!r}）")
    matches = [position for position, token in enumerate(tokens) if token == word]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise _error(line_no, f"{label} 的 word {word!r} 不在 tokens 中（index={raw_index!r}）")
    raise _error(
        line_no,
        f"{label} 的 index={raw_index!r} 与 word {word!r} 不一致，且该词在句中出现在多个位置 {matches}",
    )


def _walk_match_nodes(node: Any) -> Iterator[dict]:
    if isinstance(node, dict):
        if "index" in node or "word" in node:
            yield node
        children = node.get("children")
        if isinstance(children, (list, dict)):
            yield from _walk_match_nodes(children)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_match_nodes(item)


def _grounding_blocks(record: dict, line_no: int) -> list[tuple[str, dict]]:
    blocks: list[tuple[str, dict]] = []
    for key, value in record.items():
        if not key.endswith("_grounding"):
            continue
        if not isinstance(value, dict):
            raise _error(line_no, f"{key} 必须是对象")
        blocks.append((key, value))
    return blocks


def _kind_from(record: dict, blocks: list[tuple[str, dict]], line_no: int) -> str:
    kinds: set[str] = set()
    for key, _ in blocks:
        if key == "localization_grounding":
            kinds.add("localization")
        elif key == "direction_grounding":
            kinds.add("direction")
    if len(kinds) > 1:
        raise _error(line_no, f"同时存在多个 kind 的 grounding 块：{sorted(kinds)}")
    if kinds:
        return kinds.pop()
    screening = record.get("screening")
    label = screening.get("kind") if isinstance(screening, dict) else None
    if isinstance(label, str):
        if label.strip() in KIND_LABELS:
            return KIND_LABELS[label.strip()]
        if label.strip():
            try:
                return normalize_corpus_type(label)
            except ValueError:
                pass
    raise _error(line_no, "无法确定 kind：缺少 localization_grounding/direction_grounding 或 screening.kind")


def _source_paths(record: dict, source_root: Path, line_no: int) -> tuple[str, str]:
    old_source = record.get("source_file")
    if not isinstance(old_source, str) or not old_source.strip():
        raise _error(line_no, "旧记录缺少 source_file")
    old_source = old_source.strip()
    if os.path.isabs(old_source):
        return old_source, old_source
    resolved = str((source_root / old_source).resolve())
    return old_source, resolved


def _sentence_span(record: dict, sentence: str, line_no: int) -> list[int]:
    span = record.get("sentence_span")
    if (
        isinstance(span, list)
        and len(span) == 2
        and all(_is_int(value) for value in span)
        and 0 <= span[0] <= span[1]
    ):
        return [span[0], span[1]]
    # 旧主文件没有真实区间时不能拿 [0, len(sentence)] 冒充原文位置。
    raise _error(line_no, "旧记录缺少合法的 sentence_span，无法确定这句在原文中的区间")


def _role_from_item(item: dict, role: str) -> dict | None:
    for alias in ROLE_ALIASES[role]:
        value = item.get(alias)
        if isinstance(value, dict):
            return value
    return None


def _rule_from_item(item: dict) -> dict:
    rule: dict[str, Any] = {}
    if item.get("selected_rule") is not None:
        rule["name"] = item["selected_rule"]
    if item.get("selected_variant") is not None:
        rule["variant"] = item["selected_variant"]
    requirements = item.get("requirements")
    if isinstance(requirements, dict):
        rule["requirement"] = dict(requirements)
    return rule


def _roles_from_grounding(grounding: list[dict]) -> dict[str, dict | None]:
    roles: dict[str, dict | None] = {role: None for role in ROLE_NAMES}
    for item in grounding:
        for role, aliases in ROLE_ALIASES.items():
            if roles[role] is not None:
                continue
            for alias in aliases:
                value = item.get(alias)
                if isinstance(value, dict):
                    roles[role] = value
                    break
    return roles


def _rule_from_grounding(grounding: list[dict]) -> dict:
    for item in grounding:
        if not any(
            key in item for key in ("selected_rule", "selected_variant", "requirements")
        ):
            continue
        rule: dict[str, Any] = {}
        if item.get("selected_rule") is not None:
            rule["name"] = item["selected_rule"]
        if item.get("selected_variant") is not None:
            rule["variant"] = item["selected_variant"]
        requirements = item.get("requirements")
        if isinstance(requirements, dict):
            rule["requirement"] = dict(requirements)
        return rule
    return {}


def _candidate_id(item: dict) -> str | None:
    value = item.get("candidate_id")
    return value if isinstance(value, str) and value else None


def _attempts(record: dict) -> list[dict]:
    extraction = record.get("extraction")
    if isinstance(extraction, dict):
        attempts = extraction.get("attempts")
        if isinstance(attempts, list):
            return [item for item in attempts if isinstance(item, dict)]
    attempts = record.get("attempts")
    if isinstance(attempts, list):
        return [item for item in attempts if isinstance(item, dict)]
    return []


def _lexeme_status(grounding: list[dict], attempt: dict, checks: dict[str, dict]) -> str:
    """只有真正执行且未否决的检查才记为 pass；缺证据返回 skip。"""
    negative = False
    positive = False
    indeterminate = False
    for item in grounding:
        if item.get("keep") is False:
            negative = True
        if item.get("status") in NEGATIVE_CANDIDATE_STATUSES:
            negative = True
    if attempt.get("ok") is False:
        negative = True
    for value in checks.values():
        if value.get("ok") is False:
            negative = True
        elif value.get("ok") is True:
            positive = True
        elif value.get("required") is True and value.get("reason") not in {
            "optional_absent",
            "not_checked",
        }:
            indeterminate = True
    if negative:
        return "fail"
    if indeterminate or not positive:
        return "skip"
    return "pass"


def _screening_from_verdict(
    verdict: dict | None, row_source: Any
) -> dict[str, Any]:
    if verdict is None:
        if row_source in {"no_llm", "unfilled_prompt"}:
            return dict(NO_LLM_SCREENING)
        # 缺失判定不能默认成 no_llm：那会让迁移记录直接进入下游。
        return {
            "status": "error",
            "grammar_semantic": None,
            "extractable": None,
            "source": "error",
            "extractable_reason": "旧记录缺少该位置的 LLM 判定，迁移无法恢复",
            "grammar_semantic_reason": "",
        }
    # 旧 verdict 的 grammatical + semantic/spatial_coherent 经契约合并；状态推导也复用
    # 同一份实现，避免迁移与筛选/落盘对“缺键、null、脏值”的口径分叉。
    source = verdict.get("source") or (
        row_source if isinstance(row_source, str) and row_source else "screening"
    )
    block = records.screening_from_verdict({**verdict, "source": source})
    if "retry_history" in verdict:
        block["retry_history"] = verdict["retry_history"]
    return records.normalize_screening_reasons(block)


def _summarize_unassigned_attempts(
    attempts: list[dict], known_candidate_ids: set[str]
) -> dict[str, Any]:
    unassigned: list[dict] = []
    no_id = 0
    unknown_id = 0
    known = 0
    for position, attempt in enumerate(attempts):
        candidate_id = _candidate_id(attempt)
        if candidate_id is None:
            no_id += 1
        elif candidate_id in known_candidate_ids:
            known += 1
            continue
        else:
            unknown_id += 1
        unassigned.append(
            {
                "attempt_no": position + 1,
                "candidate_id": candidate_id,
                "rule_id": attempt.get("rule_id"),
                "variant_id": attempt.get("variant_id"),
                "status": attempt.get("status"),
                "reason": attempt.get("reason"),
                "role_check_roles": sorted(
                    (attempt.get("role_checks") or {}).keys()
                    if isinstance(attempt.get("role_checks"), dict)
                    else ()
                ),
            }
        )
    return {
        "total": len(attempts),
        "with_known_candidate_id": known,
        "without_candidate_id": no_id,
        "with_unknown_candidate_id": unknown_id,
        "unassigned": unassigned,
    }

